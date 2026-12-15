#!/usr/bin/env python3
"""ops/bench-worktree.py (WK14): how fast does a machine get a working checkout of a codebook? READ-ONLY.

    python ops/bench-worktree.py --book mnembyte/ch48 --book-uuid <uuid> --runs 3
    python ops/bench-worktree.py --dry-run            # a throwaway local book of invented files, no chain

It does what an agent does: `git clone mnem::<deployment>/ch<N>` through `git-remote-mnem`, then reads the
first file and a few more. Run 1 is COLD (an empty cache), later runs are WARM (the cache kept). Each run is
timed and counted:

    create_s       wall time of `git clone` until a usable checkout
    first_read_s   wall time from checkout ready to reading one file (local disk after a clone: see the docs)
    bytes_pulled   the clone's .git plus the cache files that are new or rewritten during the run
    requests       helper protocol commands git sent (list + fetch batches), counted by a proxy helper; a clone
                   sends about two either way, so it cannot tell cold from warm
    push_attempts_refused   push commands that reached the proxy (it REFUSES them and the script then fails);
                   this counts refused push commands, not chain transactions

No keys are read or printed by this script; the helper binds the person's seat itself, in memory, as for any
`git fetch`. It never calls push. The JSON report holds numbers, the book label you passed and a date: no keys,
no vault paths, no host names, no folders. Read docs/bench-worktree.md before running it against a live book.
Exit codes: 0 ok, 2 bad arguments, 3 a chain write was attempted or the benchmark failed.
"""
from __future__ import annotations

import argparse
import atexit
import datetime
import glob
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

SCHEMA = "bench-worktree/1"
MARKER = ".bench-worktree-cache"          # ours, at the cache root
CACHE_MARKER = ".mnem-git-cache"            # the HELPER's own, in <cache>/<deployment>/ch<N>: our proof it used the cache
MAX_RUNS = 20
BOOK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/ch[0-9]+$")
NAME_RE = re.compile(r"^mnem::[A-Za-z0-9][A-Za-z0-9._/-]*$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
GIT_BASE = dict(GIT_AUTHOR_NAME="bench", GIT_AUTHOR_EMAIL="bench@example.invalid",
                GIT_COMMITTER_NAME="bench", GIT_COMMITTER_EMAIL="bench@example.invalid")


class BenchError(Exception):
    """The benchmark cannot go on (exit 3)."""


class UsageError(Exception):
    """A bad argument or setting (exit 2)."""


# ---- the proxy helper: counts requests, REFUSES every push ----------------------------------------------------

_SHIM = r'''#!{python}
import json, os, subprocess, sys, threading
REAL, TRACE, VIA = {real!r}, {trace!r}, {via!r}


def note(c):
    with open(TRACE, "a") as f:
        f.write(json.dumps({{"c": c}}) + "\n")


# the real helper runs through ITS OWN shebang, exactly as `git clone` would run it
p = subprocess.Popen(([VIA] if VIA else []) + [REAL] + sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def pump():
    while True:
        b = os.read(p.stdout.fileno(), 65536)
        if not b:
            os._exit(p.wait())      # the helper is gone: end now, so git is not left waiting on a dead helper
        os.write(1, b)


def violation(kind):
    note(kind)
    p.kill()
    os._exit(1)


t = threading.Thread(target=pump)
t.start()
in_fetch = False
src = sys.stdin.buffer
while True:
    raw = src.readline()
    if not raw:
        break
    line = raw.decode("utf-8", "replace").rstrip("\n")
    if in_fetch and line != "" and not line.startswith("fetch "):
        violation("push" if line.startswith("push ") else "other")       # a command inside a fetch batch
    if line == "capabilities":
        # ONLY what a read needs: no push, export, connect or anything a helper may grow later
        os.write(1, b"fetch\noption\n\n")
        continue
    if line.startswith("push "):
        note("push")
        dsts = [line[5:].lstrip("+").split(":", 1)[-1]]
        while True:
            more = src.readline().decode("utf-8", "replace").rstrip("\n")
            if more == "":
                break
            dsts.append(more[5:].lstrip("+").split(":", 1)[-1])
        os.write(1, "".join("error %s read-only benchmark: push refused\n" % d for d in dsts).encode() + b"\n")
        continue
    if line.startswith("option "):
        if line in ("option verbosity 0", "option verbosity 1", "option verbosity 2", "option progress true",
                    "option progress false") or line.startswith("option verbosity "):
            pass                     # forwarded below
        else:
            os.write(1, b"unsupported\n")             # push-option and everything else: never reaches the helper
            continue
    elif line in ("list", "list for-push"):
        note("list")
    elif line.startswith("fetch "):
        if not in_fetch:
            in_fetch = True
            note("fetch")
    elif line != "":
        violation("other")                              # export, connect, stateless-connect, import, ...
    ended_batch = line == "" and in_fetch
    if ended_batch:
        in_fetch = False
    p.stdin.write(raw)
    p.stdin.flush()
    if line == "" and not ended_batch:
        break                    # a blank line outside a fetch batch ends the session
try:
    p.stdin.close()
except OSError:
    pass
t.join()
'''


def write_shim(bin_dir: str, real: str, trace: str, via: str | None = None) -> str:
    """`<bin_dir>/git-remote-mnem`: relays to `real`, counting commands into `trace` and refusing pushes."""
    if not (os.path.isfile(real) and os.access(real, os.R_OK | os.X_OK)):
        raise UsageError(f"the helper {real} is not a readable, executable file")
    path = os.path.join(bin_dir, "git-remote-mnem")
    with open(path, "w") as f:
        f.write(_SHIM.format(python=sys.executable, real=real, trace=trace, via=via))
    os.chmod(path, 0o755)
    return path


def read_trace(trace: str) -> dict:
    out = {"list": 0, "fetch": 0, "push": 0, "other": 0}
    try:
        with open(trace) as f:
            for line in f:
                c = json.loads(line)["c"]
                out[c] = out.get(c, 0) + 1
    except FileNotFoundError:
        pass
    return out


# ---- helpers ---------------------------------------------------------------------------------------------------

def find_helper(explicit: str | None) -> str:
    if explicit:                 # an explicit helper is the only candidate: never a silent fallback
        c = os.path.abspath(os.path.expanduser(explicit))
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
        raise UsageError("--helper is not an executable file (nothing else was tried)")
    cands = []
    if os.environ.get("MNEM_GIT_REMOTE_HELPER"):
        cands.append(os.environ["MNEM_GIT_REMOTE_HELPER"])
    w = shutil.which("git-remote-mnem")
    if w:
        cands.append(w)
    if os.environ.get("MNEM_ARCHIVIST_ROOT"):
        cands.append(os.path.join(os.environ["MNEM_ARCHIVIST_ROOT"], "ops", "git-remote-mnem"))
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cands.append(os.path.join(os.path.dirname(here), "mnem-archivist", "ops", "git-remote-mnem"))
    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.realpath(c)
    raise UsageError("git-remote-mnem not found: pass --helper, set MNEM_GIT_REMOTE_HELPER or MNEM_ARCHIVIST_ROOT, "
                     "or put it on PATH")


def scrub(text: str, *paths: str) -> str:
    """Make a tool's stderr safe to print: the home folder becomes ~, named paths become <...>."""
    for p, name in paths:
        if p:
            text = text.replace(p, name)
    home = os.path.expanduser("~")
    return text.replace(home, "~") if home not in ("", "/") else text


def snapshot(path: str) -> dict:
    """{file: (inode, mtime_ns, size)} for the regular files under `path` (links not followed)."""
    out = {}
    for base, _d, files in os.walk(path):
        for f in files:
            q = os.path.join(base, f)
            try:
                st = os.lstat(q)
            except OSError:
                continue
            out[q] = (st.st_ino, st.st_mtime_ns, st.st_size)
    return out


def new_bytes(before: dict, after: dict) -> int:
    """Bytes of the files that are new or were rewritten since `before`: a store that was cleared and refilled
    counts in full, which net growth would hide."""
    return sum(v[2] for k, v in after.items() if before.get(k) != v)


def dir_size(path: str) -> int:
    total = 0
    for base, _d, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(base, f)).st_size
            except OSError:
                pass
    return total


def git(cwd, *args, env, check=True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise BenchError(f"git {args[0]} failed: {scrub(p.stderr.strip())[-300:]}")
    return p.stdout


def book_url(book: str) -> str:
    if BOOK_RE.match(book):
        return f"mnem::{book}"
    if NAME_RE.match(book) and not book.startswith("mnem::dir:"):
        return book
    raise UsageError(f"--book {book!r}: use <archive>/ch<N> (for example mnembyte/ch48) or a mnem::<name> URL")


def _is_helper_cache(p: str, entries: list) -> bool:
    """True when every entry is a folder the helper made (`<deployment>/ch<N>` with its own marker): what an
    interrupted run's orphan can leave behind."""
    for e in entries:
        q = os.path.join(p, e)
        if os.path.islink(q) or not os.path.isdir(q) or not glob.glob(os.path.join(glob.escape(q), "ch*",
                                                                                   CACHE_MARKER)):
            return False
    return bool(entries)


def validate_cache(path: str | None) -> str | None:
    """Check `--cache` WITHOUT creating anything; returns the absolute path (None for a temp folder). Refuses a
    folder that holds files this script did not make."""
    if path is None:
        return None
    p = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(os.path.dirname(p)):
        raise UsageError(f"--cache {path!r}: its parent folder does not exist (nothing was created)")
    if p in (os.path.abspath(os.sep), os.path.expanduser("~")) or os.path.dirname(p) == p:
        raise UsageError(f"--cache {path!r}: refusing a folder that large; name a new, empty folder")
    if os.path.lexists(p):
        if not os.path.isdir(p) or os.path.islink(p):
            raise UsageError(f"--cache {path!r} exists and is not a plain folder")
        entries = os.listdir(p)
        if entries and MARKER not in entries and not _is_helper_cache(p, entries):
            raise UsageError(f"--cache {path!r} already holds files that this script did not make; "
                             f"name a new or empty folder (nothing was changed)")
    return p


def prepare_cache(path: str | None) -> tuple[str, bool]:
    """(absolute cache dir, created_by_us)."""
    p = validate_cache(path)
    if p is None:
        return tempfile.mkdtemp(prefix="bench-cache-"), True
    if os.path.lexists(p):
        return p, False
    os.mkdir(p)
    return p, True


def empty_dir(p: str) -> None:
    for name in os.listdir(p):
        q = os.path.join(p, name)
        if os.path.isdir(q) and not os.path.islink(q):
            shutil.rmtree(q, ignore_errors=True)
        else:
            try:
                os.unlink(q)
            except OSError:
                pass


# ---- the local throwaway book (--dry-run) -----------------------------------------------------------------------

def build_fixture(root: str, helper: str, files: int = 40) -> tuple[str, str]:
    """A local origin built the way the archivist's tests build one: a git repo of invented files pushed
    through the REAL helper to `mnem::dir:<book>`. Returns (book url, book dir)."""
    book = os.path.join(root, "book")
    plain_bin = os.path.join(root, "setup-bin")
    os.makedirs(plain_bin)
    shim = os.path.join(plain_bin, "git-remote-mnem")
    with open(shim, "w") as f:
        first = open(helper, "rb").readline(200)
        f.write(f"#!/bin/sh\nexec {sys.executable if b'python' in first else ''} '{helper}' \"$@\"\n")
    os.chmod(shim, 0o755)
    env = dict(os.environ, **GIT_BASE, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               PATH=plain_bin + os.pathsep + os.environ.get("PATH", ""))
    work = os.path.join(root, "seed")
    os.makedirs(work)
    git(work, "init", "-q", "-b", "main", env=env)
    for i in range(files):
        d = os.path.join(work, f"docs/part{i % 5}")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"note-{i:03d}.md"), "w") as f:
            f.write(f"# Invented note {i}\n" + "lorem ipsum invented text\n" * (20 + i))
    with open(os.path.join(work, "README.md"), "w") as f:
        f.write("# Invented codebook\nNot a real book.\n")
    with open(os.path.join(work, "data.bin"), "wb") as f:
        f.write(os.urandom(64 * 1024))
    git(work, "add", "-A", env=env)
    git(work, "commit", "-q", "-m", "invented first commit", env=env)
    url = f"mnem::dir:{book}"
    git(work, "remote", "add", "origin", url, env=env)
    git(work, "push", "-q", "origin", "main", env=env)
    return url, book


def add_fixture_commit(root: str, book: str) -> None:
    """One more invented commit on the throwaway origin (setup, not part of any measured run)."""
    plain_bin = os.path.join(root, "setup-bin")
    env = dict(os.environ, **GIT_BASE, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               PATH=plain_bin + os.pathsep + os.environ.get("PATH", ""))
    work = os.path.join(root, "seed")
    with open(os.path.join(work, "docs", "later.md"), "w") as f:
        f.write("# Added later\n")
    git(work, "add", "-A", env=env)
    git(work, "commit", "-q", "-m", "invented second commit", env=env)
    git(work, "push", "-q", "origin", "main", env=env)


# ---- one measured run ------------------------------------------------------------------------------------------

def one_run(n: int, state: str, url: str, env: dict, cache: str, trace: str, first_file: str | None,
            book_uuid: str | None, book_dir: str | None, check_cache: bool = False,
            deployment_channel: tuple | None = None) -> dict:
    work = tempfile.mkdtemp(prefix="bench-wt-")
    try:
        dest = os.path.join(work, "wt")
        open(trace, "w").close()
        cache_before = snapshot(cache)
        version_before = _version(book_dir)
        # the remote's own setting beats the environment in the helper, so the cache is pinned HERE, and the cap
        # is blanked (a small cap clears the store on every clone, and warm would equal cold)
        cfg = ["-c", f"remote.origin.mnemcache={cache}", "-c", "remote.origin.mnemcachemax="]
        if book_uuid:
            cfg += ["-c", f"remote.origin.mnembook={book_uuid}"]
        t0 = time.perf_counter()
        p = _run_group(["git", *cfg, "clone", "-q", url, dest], env)
        t1 = time.perf_counter()
        counts = read_trace(trace)
        if counts["push"]:
            raise BenchError(f"a push was attempted ({counts['push']}); it was refused, but a read must make none")
        if counts["other"]:
            raise BenchError("the helper was sent a command a read never needs (refused); stopped")
        if p.returncode != 0:
            raise BenchError("git clone failed: " + scrub(p.stderr.strip(), (cache, "<cache>"))[-300:])
        if check_cache:
            _require_helper_marker(cache, deployment_channel)
        bytes_pulled = dir_size(os.path.join(dest, ".git")) + new_bytes(cache_before, snapshot(cache))
        files = [x for x in git(dest, "ls-files", env=env).split("\n") if x]
        if not files:
            raise BenchError("the checkout holds no files")
        target = first_file or files[0]
        if target not in files:
            raise BenchError("the named file is not in the checkout")
        t2 = time.perf_counter()
        with open(os.path.join(dest, target), "rb") as f:
            f.read()
        t3 = time.perf_counter()
        # a small read-only work session: more local reads, never a push
        git(dest, "log", "-1", "--format=%H", env=env)
        git(dest, "status", "--porcelain", env=env)
        for extra in files[1:4]:
            with open(os.path.join(dest, extra), "rb") as f:
                f.read()
        counts = read_trace(trace)
        if counts["push"]:
            raise BenchError("a push was attempted during the work session")
        if _version(book_dir) != version_before:
            raise BenchError("the origin changed during a run (something wrote to it)")
        return {"n": n, "state": state, "create_s": round(t1 - t0, 4), "first_read_s": round(t3 - t2, 9),
                "bytes_pulled": bytes_pulled, "requests": counts["list"] + counts["fetch"],
                "lists": counts["list"], "fetches": counts["fetch"], "push_attempts_refused": counts["push"],
                "files": len(files)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run_group(cmd: list, env: dict):
    """Run `cmd` in its OWN process group and, on any exit (an interrupt included), kill the whole group and wait
    for it, so no helper grandchild outlives the run and re-creates files in the cache after cleanup."""
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        out, err = proc.communicate()
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.05)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            proc.wait(timeout=5)
        except Exception:      # noqa: BLE001
            pass


def _require_helper_marker(cache: str, deployment_channel: tuple | None) -> None:
    """The helper's OWN proof that it used this cache: `<cache>/<deployment>/ch<N>/.mnem-git-cache`. Without it
    the helper kept its cache somewhere else (a config or environment beat ours) and 'cold' meant nothing."""
    if deployment_channel:
        found = os.path.isfile(os.path.join(cache, deployment_channel[0], f"ch{deployment_channel[1]}",
                                            CACHE_MARKER))
    else:
        found = bool(glob.glob(os.path.join(glob.escape(cache), "*", "ch*", CACHE_MARKER)))
    if not found:
        raise BenchError(f"the helper did not use the cache folder (no {CACHE_MARKER} in it): its cache is "
                         f"somewhere else, so cold and warm would be meaningless. Nothing was reported")


def _version(book_dir: str | None):
    if not book_dir:
        return None
    try:
        return open(os.path.join(book_dir, "VERSION")).read().strip()
    except FileNotFoundError:
        return None


STATES = ("cold", "warm", "first", "repeat", "incremental")


def summarise(runs: list[dict]) -> dict:
    out = {}
    for state in STATES:
        rs = [r for r in runs if r["state"] == state]
        if rs:
            out[state] = {"runs": len(rs),
                          "create_s": round(statistics.median(r["create_s"] for r in rs), 4),
                          "first_read_s": round(statistics.median(r["first_read_s"] for r in rs), 9),
                          "bytes_pulled": int(statistics.median(r["bytes_pulled"] for r in rs)),
                          "requests": int(statistics.median(r["requests"] for r in rs)),
                          "push_attempts_refused": sum(r["push_attempts_refused"] for r in rs)}
    return out


def table(runs: list[dict]) -> str:
    head = ("run", "state", "create_s", "first_read_s", "bytes_pulled", "requests", "push_attempts_refused")
    rows = [head] + [(str(r["n"]), r["state"], f"{r['create_s']:.3f}", f"{r['first_read_s']:.6f}",
                      str(r["bytes_pulled"]), str(r["requests"]), str(r["push_attempts_refused"])) for r in runs]
    w = [max(len(row[i]) for row in rows) for i in range(len(head))]
    return "\n".join("  ".join(c.rjust(w[i]) for i, c in enumerate(row)) for row in rows)


def run_bench(url: str, helper: str, cache: str, runs: int, *, dry_run_root: str | None = None,
              book_dir: str | None = None, first_file: str | None = None, book_uuid: str | None = None,
              home: str | None = None, deployment_channel: tuple | None = None) -> list[dict]:
    """Live runs are `cold` then `warm`. A dry run's `mnem::dir:` book never reads the cache, so its runs are
    `first`, `repeat` (process and page-cache warm-up only) and `incremental`."""
    dry = home is not None
    bin_dir = tempfile.mkdtemp(prefix="bench-bin-")
    trace = os.path.join(bin_dir, "trace.jsonl")
    try:
        # live: the helper runs through its own shebang, as `git clone` would run it. A dry run has no stack of
        # its own to time, so it borrows this interpreter (the room's, which has what the helper imports).
        write_shim(bin_dir, helper, trace, via=sys.executable if dry else None)
        env = dict(os.environ, MNEM_GIT_CACHE=cache, PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""))
        env.pop("MNEM_GIT_CACHE_MAX", None)     # a cap would clear the store every run: warm would equal cold
        if dry:        # nothing of the person's (no vault, no git config) is in reach
            env.update(GIT_BASE, HOME=home, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        open(os.path.join(cache, MARKER), "w").close()
        out = []
        for i in range(1, runs + 1):
            first = i == 1
            state = ("first" if first else "repeat") if dry else ("cold" if first else "warm")
            out.append(one_run(i, state, url, env, cache, trace, first_file, book_uuid, book_dir,
                               check_cache=first and not dry, deployment_channel=deployment_channel))
        if dry_run_root and book_dir:
            add_fixture_commit(dry_run_root, book_dir)
            out.append(one_run(runs + 1, "incremental", url, env, cache, trace, first_file, book_uuid, book_dir))
        return out
    finally:
        shutil.rmtree(bin_dir, ignore_errors=True)


# ---- command line ----------------------------------------------------------------------------------------------

def parse(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true",
                    help="required with --book: this reads the real book with YOUR seat. You will be shown the "
                    "target and must type yes at a terminal; it refuses when stdin is not a terminal")
    ap.add_argument("--book", help="the codebook: <archive>/ch<N>, e.g. mnembyte/ch48 (or a mnem::<name> URL)")
    ap.add_argument("--book-uuid", help="the codebook's uuid, when the helper has not been wired for it")
    ap.add_argument("--cache", help="a NEW or empty folder (its parent must exist) for the helper's cache "
                    "(default: a temp folder). A folder this script made earlier with --keep (it holds "
                    f"{MARKER}) is accepted and EVERYTHING in it is deleted first; any other non-empty folder is refused")
    ap.add_argument("--keep", action="store_true", help="keep the cache folder at the end (default: remove it)")
    ap.add_argument("--runs", type=int, default=2, help=f"measured runs, 1..{MAX_RUNS}: the first is cold, "
                    f"the rest warm (dry run: first, repeat) (default 2)")
    ap.add_argument("--file", help="the file to read first (default: the first one in the checkout)")
    ap.add_argument("--report", help="where to write the JSON report (default: ./bench-worktree-<date>.json)")
    ap.add_argument("--helper", help="path to git-remote-mnem (default: $MNEM_GIT_REMOTE_HELPER, PATH, "
                    "$MNEM_ARCHIVIST_ROOT/ops); when given, ONLY this path is used")
    ap.add_argument("--dry-run", action="store_true", help="measure a local throwaway book of invented files; "
                    "no chain, no keys")
    return ap.parse_args(argv)


def validate(a: argparse.Namespace) -> None:
    if not 1 <= a.runs <= MAX_RUNS:
        raise UsageError(f"--runs must be between 1 and {MAX_RUNS}")
    if a.dry_run and a.book:
        raise UsageError("--dry-run builds its own local book: do not pass --book")
    if not a.dry_run and not a.book:
        raise UsageError("pass --book <archive>/ch<N> --live, or --dry-run")
    if a.book and not a.live:
        raise UsageError("--book reads the real book with your seat: add --live to say so")
    if a.live and not a.book:
        raise UsageError("--live needs --book")
    if a.live and not (a.book_uuid or os.environ.get("MNEM_GIT_BOOK")):
        raise UsageError("a fresh clone has no wiring: pass --book-uuid <uuid> (or set MNEM_GIT_BOOK) so the helper "
                         "knows which codebook this channel holds")
    if os.environ.get("MNEM_GIT_BOOK") and not UUID_RE.match(os.environ["MNEM_GIT_BOOK"]) and a.live:
        raise UsageError("MNEM_GIT_BOOK is not a uuid")
    if a.book_uuid and not UUID_RE.match(a.book_uuid):
        raise UsageError("--book-uuid must be a uuid")
    if a.file and (os.path.isabs(a.file) or ".." in a.file.split("/")):
        raise UsageError("--file is a path inside the book, relative, without ..")
    if a.book:
        book_url(a.book)


def check_report_path(path: str) -> None:
    """Before any run: refuse an existing file or link (a dangling symlink included) and a missing folder."""
    if os.path.lexists(path):
        raise UsageError(f"{path} already exists; pass another --report (nothing was overwritten)")
    if not os.path.isdir(os.path.dirname(os.path.abspath(path))):
        raise UsageError(f"--report {path!r}: its folder does not exist")


def write_report(path: str, report: dict) -> None:
    try:
        with open(path, "x") as f:           # exclusive: never writes through a link or over a file
            json.dump(report, f, indent=2)
            f.write("\n")
    except OSError as e:
        raise BenchError(f"the report could not be written ({e.strerror}); the table above is the result") from None


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):          # a closed stdin
        return False


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except (EOFError, OSError):
        raise UsageError("no answer was given (end of input); nothing was read") from None


def confirm_live(book: str, book_uuid: str | None, helper: str, cache_text: str) -> None:
    """Show WHAT will be read and with whose seat, then need a typed yes at a terminal. A script or an agent
    (stdin not a terminal) can never get past this."""
    print("About to READ a live book with your seat (no writes; every push is refused):\n"
          f"  book:    {book}\n"
          f"  uuid:    {book_uuid or os.environ.get('MNEM_GIT_BOOK', '')}\n"
          f"  helper:  {helper}\n"
          f"  cache:   {cache_text}", flush=True)
    if not _stdin_is_tty():
        raise UsageError("stdin is not a terminal: a live run needs a person typing yes (nothing was read)")
    if _ask("Type yes to read it: ").strip().lower() != "yes":
        raise UsageError("not confirmed (nothing was read)")


def main(argv=None) -> int:
    cleanup: list = []

    def run_cleanup() -> None:
        while cleanup:
            cleanup.pop()()

    atexit.register(run_cleanup)

    def on_signal(signum, _frame):
        raise SystemExit(128 + signum)

    old = {sg: signal.getsignal(sg) for sg in (signal.SIGINT, signal.SIGTERM)}
    for sg in old:
        signal.signal(sg, on_signal)
    try:
        a = parse(argv)
        validate(a)
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        report_path = a.report or f"bench-worktree-{today}.json"
        check_report_path(report_path)
        helper = find_helper(a.helper)
        url = book_url(a.book) if a.book else ""
        dc = None
        if a.book and BOOK_RE.match(a.book):
            dc = (a.book.split("/")[0], int(a.book.split("/ch")[1]))
        validate_cache(a.cache)                # refuse a bad cache BEFORE the person is asked to type yes
        if a.live:
            confirm_live(a.book, a.book_uuid, helper,
                         os.path.abspath(os.path.expanduser(a.cache)) if a.cache else "a new temporary folder")
        cache, created = prepare_cache(a.cache)

        def drop_cache() -> None:
            if a.keep:
                return
            if created:
                shutil.rmtree(cache, ignore_errors=True)
            else:
                empty_dir(cache)

        cleanup.append(drop_cache)
        empty_dir(cache)                       # cold means empty
        root = home = book_dir = None
        if a.dry_run:
            root = tempfile.mkdtemp(prefix="bench-fixture-")
            cleanup.append(lambda: shutil.rmtree(root, ignore_errors=True))
            home = os.path.join(root, "home")
            os.makedirs(home)
            url, book_dir = build_fixture(root, helper)
        runs = run_bench(url, helper, cache, a.runs, dry_run_root=root, book_dir=book_dir, first_file=a.file,
                         book_uuid=a.book_uuid, home=home, deployment_channel=dc)
        writes = sum(r["push_attempts_refused"] for r in runs)
        if writes:
            raise BenchError(f"{writes} push attempts during a read-only benchmark")
        report = {"schema": SCHEMA, "date": today, "mode": "dry-run" if a.dry_run else "live",
                  "book": "invented-local-book" if a.dry_run else a.book, "runs_requested": a.runs,
                  "cache_marker_seen": None if a.dry_run else True,
                  "push_attempts_refused_total": writes, "runs": runs, "summary": summarise(runs),
                  "notes": ["live: cold = empty cache, warm = cache kept; dry run: first / repeat / incremental "
                            "measure NOTHING about the helper cache (a local dir book never reads it)",
                            "bytes_pulled = the clone's .git plus the cache files new or rewritten in the run (a cleared and refilled store counts in full)",
                            "requests = helper commands git sent (list + fetch batches), not origin objects",
                            "push_attempts_refused counts refused push commands, not chain transactions"]}
        print(table(runs))
        print(f"\npush attempts refused: {writes} (must be 0)")
        write_report(report_path, report)
        print(f"report: {report_path}")
        if a.keep:
            print(f"cache kept: {cache}")
        return 0
    except UsageError as e:
        print(f"bench-worktree: {e}", file=sys.stderr)
        return 2
    except BenchError as e:
        print(f"bench-worktree: FAILED: {e}", file=sys.stderr)
        return 3
    finally:
        for sg, h in old.items():
            signal.signal(sg, h)
        run_cleanup()


if __name__ == "__main__":
    sys.exit(main())
