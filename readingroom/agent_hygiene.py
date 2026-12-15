"""AGENT HYGIENE and CODEBOOK WIRING (machine-agents design §3.5, WK2 and WK3): the agent leaves nothing behind.

An agent's environment is `<MNEM_AGENTS_DIR>/<slug>/` (readingroom/environments.py). Inside it:

    runs/<ref>/     ONE piece of work (a PR or an issue): fresh clone, local draft branches, caches, logs, downloads.
                    Kept while the work spans runs, removed on EVERY exit when it ends. Summaries (`runs/<date>.md`)
                    are files and are never touched here.
    codebooks.json  the codebooks this environment is wired to (and ONLY those): name, `mnem::<deployment>/ch<N>` remote
    revoked.json    a tombstone, written when the seat is revoked: no content; the environment then refuses to work

What this module does NOT do: read a vault, a keyring or a key (it deletes the vault on revocation without opening it),
talk to the chain (revocation and seating are answered by callables the caller passes), or run git itself.

WHAT IS GUARANTEED about deleting and writing (and what is not):
  * every operation that deletes or writes first checks the folder IS an agent environment (a real directory directly under the
    agents root, `environment.json` carrying its own slug), and `runs/` is a real directory inside it;
  * removal and every write then go through a directory file descriptor opened with O_NOFOLLOW, one entry at a time, never
    following a symlink: a symlink planted inside `runs/<ref>/` (which holds untrusted checkout content) or swapped in for
    `runs/` or `runs/<ref>` DURING the work is unlinked or refused, never followed, and nothing outside the environment is
    deleted, truncated or chmodded through it;
  * NOT guaranteed: a swap of the environment folder itself or of the agents root (those are the person's, outside the agent's
    reach), and, on a platform without O_NOFOLLOW/dir_fd, nothing here runs (it refuses).

The plain limit (§3.5): if the machine's owner copied something, no code here can know or undo that.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

_LOG = logging.getLogger("readingroom.agent_hygiene")

RUNS = "runs"
STATE = ".work.json"
CODEBOOKS = "codebooks.json"
REVOKED = "revoked.json"
ENV_JSON = "environment.json"
#: one piece of work: `issue-7`, `pr-12`, `issue-7-wire-up` (never a path, never a summary's date name, never a leading zero)
_REF_RE = re.compile(r"^(?:issue|pr)-[1-9][0-9]{0,8}(?:-[a-z0-9][a-z0-9-]{0,40})?\Z")
_REMOTE_RE = re.compile(r"^mnem::[a-z0-9][a-z0-9._-]{0,62}/ch[0-9]{1,9}(?:/(?!\.+(?:/|\Z))[A-Za-z0-9._-]{1,64}){0,8}\Z")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")
#: a directory kept across runs for work that never ended is swept after this many days
MAX_KEPT_DAYS = 30
#: everything under an environment that holds the agent's local copies, in the order they are deleted (vault LAST)
LOCAL_COPIES = ("runs", "checkouts", "cache", "downloads", "room", "custody", "vault")
#: the small JSON files read here are regular files of at most this many bytes
MAX_JSON_BYTES = 64 * 1024

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_SAFE_OS = bool(_NOFOLLOW and _DIRECTORY and os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd
                and os.rmdir in os.supports_dir_fd and os.mkdir in os.supports_dir_fd and os.rename in os.supports_dir_fd
                and os.stat in os.supports_dir_fd and os.chmod in os.supports_dir_fd and os.listdir in os.supports_fd)


class HygieneError(RuntimeError):
    """A refusal, with the reason in words. Never carries content or a key."""


def _need_safe_os() -> None:
    if not _SAFE_OS:
        raise HygieneError("this platform cannot do symlink-safe removal: nothing is deleted")


# ───────────────────────────────────────────────────────────────────────────── descriptor-based file operations

def _open_dir(path: str, *, dir_fd: Optional[int] = None) -> int:
    """Open a directory without following a symlink at the last component. Raises HygieneError on a symlink or a non-directory."""
    _need_safe_os()
    try:
        return os.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError:
        raise HygieneError("not a plain directory: " + os.path.basename(path)) from None


class _MountRefused(HygieneError):
    """A mount point deeper inside a tree being removed: refused alone; its siblings are still removed."""


def _rm_at(dirfd: int, name: str, depth: int = 0) -> None:
    """Remove `name` inside `dirfd`: a symlink or file is unlinked (never followed), a directory is emptied through its own
    descriptor (made writable first: git objects, mode-000 folders) and removed. A mount point DEEPER than the folder asked for is
    refused alone (everything around it is still removed, then `_MountRefused` is raised); the folder asked for is removed even
    when it is itself a mount: it is the agent's copy."""
    if depth > 200:
        raise HygieneError("a folder is nested too deeply to remove")
    try:
        st = os.lstat(name, dir_fd=dirfd)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=dirfd)
        return
    if depth > 0 and st.st_dev != os.fstat(dirfd).st_dev:
        raise _MountRefused("a mount point is not crossed: " + name)       # a DEEPER mount is not ours to empty (the folder being removed IS)
    try:
        sub = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=dirfd)
    except PermissionError:
        # a mode-000 folder: we own it; confirmed a real directory above. NEVER follow: the name may have been swapped for a
        # symlink since the lstat, and chmod through it would change someone else's file. Where the OS cannot chmod without
        # following (some Linux), refuse: the leftover is reported by remove_tree.
        try:
            os.chmod(name, 0o700, dir_fd=dirfd, follow_symlinks=False)
        except NotImplementedError:
            raise PermissionError("cannot make a folder writable without following links on this system") from None
        sub = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=dirfd)
    mount: Optional[Exception] = None
    try:
        if depth > 0 and os.fstat(sub).st_dev != os.fstat(dirfd).st_dev:  # compared on the opened folder: a mount that appeared since the lstat
            raise _MountRefused("a mount point is not crossed: " + name)
        os.fchmod(sub, 0o700)
        for child in os.listdir(sub):
            try:
                _rm_at(sub, child, depth + 1)
            except (_MountRefused, OSError) as e:                         # refuse only what cannot go (a mount, or a parent that could not be emptied):
                mount = mount or e                                        # every sibling is still removed, and the failure is raised after
        if mount is not None:
            raise mount                                                   # the parent's rmdir could not succeed anyway
    finally:
        os.close(sub)
    os.rmdir(name, dir_fd=dirfd)


def remove_tree(path: str) -> None:
    """Remove `path` (a file, a symlink itself, or a directory tree) through a no-follow descriptor on its parent. RAISES
    `HygieneError` when anything is left: a leftover is never silent."""
    _need_safe_os()
    parent, name = os.path.split(os.path.abspath(path))
    try:
        fd = _open_dir(parent)
    except FileNotFoundError:
        return
    try:
        try:
            _rm_at(fd, name)
        except (OSError, RecursionError, HygieneError):
            pass
        try:
            os.lstat(name, dir_fd=fd)
        except FileNotFoundError:
            return
        raise HygieneError("something could not be removed: " + name)
    finally:
        os.close(fd)


def _read_small_json(path: str, *, dir_fd: Optional[int] = None) -> Optional[dict]:
    """A small JSON object from a REGULAR file (not a symlink, FIFO or device), capped in size; anything else reads as None."""
    try:
        st = os.lstat(path, dir_fd=dir_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON_BYTES:
            return None
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            d = json.loads(f.read(MAX_JSON_BYTES + 1))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write_private(dir_fd: int, name: str, obj: dict, *, indent: Optional[int] = None) -> None:
    """Write `name` inside `dir_fd`: a temp file made fresh (any existing one, including a planted symlink, is unlinked first;
    O_EXCL|O_NOFOLLOW so it is never followed), mode 0600 on the descriptor, fsync, then an atomic rename."""
    tmp = name + ".part"
    try:
        st = os.lstat(tmp, dir_fd=dir_fd)
        if stat.S_ISDIR(st.st_mode):
            _rm_at(dir_fd, tmp)
        else:
            os.unlink(tmp, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump(obj, f, indent=indent, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


# ───────────────────────────────────────────────────────────────────────────── is it an agent environment

def _real_dir(path: str) -> bool:
    """A real directory: not a symlink, not a file."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _safe_env(env_dir: str) -> str:
    """The environment folder itself must be a real directory (never a symlink)."""
    env_dir = os.path.abspath(env_dir)
    if not _real_dir(env_dir):
        raise HygieneError("the environment folder is not a real directory")
    return env_dir


def agents_root(root: Optional[str] = None) -> str:
    return os.path.realpath(os.path.expanduser(root or os.environ.get("MNEM_AGENTS_DIR") or "~/.mnem-agents"))


def _check_is_environment(env_dir: str, root: Optional[str] = None) -> str:
    """Only a real agent environment is ever deleted from or written to: a real directory directly under the agents root whose
    environment.json (a regular file, small) carries its own slug. A wrong argument (a project, a home folder) is refused."""
    env_dir = _safe_env(env_dir)
    if os.path.dirname(os.path.realpath(env_dir)) != agents_root(root):
        raise HygieneError("that folder is not under the agents folder")
    d = _read_small_json(os.path.join(env_dir, ENV_JSON))
    slug = d.get("slug") if d else None
    if not isinstance(slug, str) or not slug or slug != os.path.basename(env_dir):
        raise HygieneError("that folder is not an agent environment")
    return env_dir


def _safe_runs(env_dir: str, *, create: bool = False) -> Optional[str]:
    """`<env>/runs` only if it is a real directory directly inside the environment. Returns None when absent and not created."""
    env_dir = _safe_env(env_dir)
    runs = os.path.join(env_dir, RUNS)
    if os.path.lexists(runs):
        if not _real_dir(runs) or os.path.realpath(runs) != os.path.join(os.path.realpath(env_dir), RUNS):
            raise HygieneError("runs/ is not a plain directory inside this environment")
        return runs
    if not create:
        return None
    os.mkdir(runs, 0o700)
    return runs


def check_ref(ref: str) -> str:
    if not isinstance(ref, str) or not _REF_RE.match(ref):
        raise HygieneError("a work reference looks like issue-7 or pr-12")
    return ref


def _finite(v, default: float) -> float:
    """`v` as a finite float (not a bool, not NaN or Infinity), else `default`: a state file cannot make a run young forever."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return default
    return float(v)


def _now() -> float:
    return time.time()


# ───────────────────────────────────────────────────────────────────────────── a piece of work

class Work:
    """The handle `work_dir` yields. `path` is the fresh directory; everything the work makes goes inside it."""

    def __init__(self, env_dir: str, ref: str, path: str) -> None:
        self.env_dir, self.ref, self.path = env_dir, ref, path
        self.outcome: Optional[str] = None      # pushed | declined | handed-over | continuing

    def end(self, outcome: str) -> None:
        """The work is over (pushed and handed over, declined, or given to a person): the directory goes on exit."""
        if outcome not in ("pushed", "declined", "handed-over"):
            raise HygieneError("an ended piece of work is pushed, declined or handed-over")
        self.outcome = outcome

    def keep_for_next_run(self) -> None:
        """The work spans runs: keep the directory (and its local draft branches) until it ends."""
        self.outcome = "continuing"


def _remove_run(env_dir: str, name: str) -> None:
    """Remove `runs/<name>`, re-checking `runs/` is still a plain directory right now (it is opened without following a link)."""
    _safe_runs(env_dir)
    remove_tree(os.path.join(os.path.abspath(env_dir), RUNS, name))


@contextmanager
def work_dir(env_dir: str, ref: str, *, agents_dir: Optional[str] = None) -> Iterator[Work]:
    """`runs/<ref>/`, fresh or continued. Removed on EVERY exit (normal, exception, KeyboardInterrupt) unless the work called
    `keep_for_next_run()` and the exit is normal, or this run RESUMED a multi-run draft (then a failure, even a failed push,
    keeps the draft: only pushed, declined, handed-over or revoked end work, §3.2 step 3). A fresh piece of work that raises is
    removed: unpushed work is redone, never half-kept (§3.7)."""
    check_ref(ref)
    env_dir = _check_is_environment(env_dir, agents_dir)
    assert_may_work(env_dir)
    runs = _safe_runs(env_dir, create=True)
    path = os.path.join(runs, ref)
    rfd = _open_dir(runs)
    try:
        resumed = False
        try:
            rd = _open_dir(ref, dir_fd=rfd)
        except (FileNotFoundError, HygieneError):
            rd = -1
        if rd >= 0:
            try:
                resumed = (_read_small_json(STATE, dir_fd=rd) or {}).get("state") == "continuing"
            finally:
                os.close(rd)
        if not resumed:
            _rm_at(rfd, ref)                    # a half-made, symlinked or foreign leftover is never reused (no-op if absent)
            os.mkdir(ref, 0o700, dir_fd=rfd)
            _with_state(rfd, ref, "active", _now())
        started = _state_started(rfd, ref)
    finally:
        os.close(rfd)
    w = Work(env_dir, ref, path)
    ok = False
    try:
        yield w
        ok = True
    finally:
        if ok and w.outcome == "continuing":
            rfd = _open_dir(os.path.join(os.path.abspath(env_dir), RUNS))      # a swapped-in runs/ is refused here
            try:
                _with_state(rfd, ref, "continuing", started)
            finally:
                os.close(rfd)
        elif not ok and resumed:
            pass                                 # a failure on a resumed draft keeps it, still marked continuing
        else:
            _remove_run(env_dir, ref)


def _with_state(runs_fd: int, ref: str, state: str, started: float) -> None:
    rd = _open_dir(ref, dir_fd=runs_fd)
    try:
        _write_private(rd, STATE, {"state": state, "started": started})     # no content: a state and a time
    finally:
        os.close(rd)


def _state_started(runs_fd: int, ref: str):
    try:
        rd = _open_dir(ref, dir_fd=runs_fd)
    except (FileNotFoundError, HygieneError):
        return _now()
    try:
        return _finite((_read_small_json(STATE, dir_fd=rd) or {}).get("started"), _now())
    finally:
        os.close(rd)


def _read_state(runs_fd: int, name: str) -> dict:
    try:
        rd = _open_dir(name, dir_fd=runs_fd)
    except (FileNotFoundError, HygieneError):
        return {}
    try:
        return _read_small_json(STATE, dir_fd=rd) or {}
    finally:
        os.close(rd)


def sweep_orphans(env_dir: str, *, still_open: Optional[Callable[[str], bool]] = None, now: Optional[float] = None,
                  agents_dir: Optional[str] = None) -> list[str]:
    """The first act of every run: remove every `runs/<ref>/` directory an earlier run left (a crash, a kill), except
    one that is deliberately `continuing` AND named like a work reference AND whose work is still open (`still_open(ref)`,
    default: yes) AND younger than MAX_KEPT_DAYS. Directories only; summary files are left. A corrupt state file means not
    kept. Returns the refs removed."""
    env_dir = _check_is_environment(env_dir, agents_dir)
    runs = _safe_runs(env_dir)
    removed: list[str] = []
    if runs is None:
        return removed
    t = _now() if now is None else now
    rfd = _open_dir(runs)
    try:
        names = sorted(os.listdir(rfd))
        for name in names:
            try:
                kind = os.lstat(name, dir_fd=rfd).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(kind) and not stat.S_ISLNK(kind):
                continue                                    # a summary file
            st = _read_state(rfd, name) if stat.S_ISDIR(kind) else {}
            try:
                young = t - _finite(st.get("started"), 0.0) < MAX_KEPT_DAYS * 86400
            except (TypeError, ValueError, OverflowError):
                young = False
            keep = (stat.S_ISDIR(kind) and st.get("state") == "continuing" and _REF_RE.match(name) is not None and young
                    and (still_open(name) if still_open else True))
            if not keep:
                _remove_run(env_dir, name)
                removed.append(name)
    finally:
        os.close(rfd)
    return removed


# ───────────────────────────────────────────────────────────────────────────── revocation

def revoked(env_dir: str) -> bool:
    return os.path.lexists(os.path.join(env_dir, REVOKED))      # fail closed: even a planted link counts


def assert_may_work(env_dir: str) -> None:
    if revoked(env_dir):
        raise HygieneError("this agent's seat was revoked: it does no work and keeps nothing")


def delete_local_copies(env_dir: str, *, agents_dir: Optional[str] = None) -> list[str]:
    """Revocation (§3.5): delete the checkouts, the working area, the cached book content, the room data and then the
    vault, and leave a tombstone. No refusing, deferring or copying first. The vault is removed WITHOUT being opened.
    EVERY folder is attempted (vault last) and the tombstone is written even when some removal fails; the failures are
    then raised together, so the environment stops working whatever happened. `environment.json`, AGENT.md and bin/ stay: they
    hold no key and let the person see what was removed. Names are matched case-EXACTLY (a case-insensitive filesystem must
    not take `Vault`); a repeat call deletes again whatever came back (a recreated `room/`) and keeps the first record.
    NOTE for AG2: stop the environment's own room process first; a running room can recreate `room/`."""
    env_dir = _check_is_environment(env_dir, agents_dir)
    present = set(os.listdir(env_dir))
    gone: list[str] = []
    failed: list[str] = []
    for sub in LOCAL_COPIES + (CODEBOOKS,):
        if sub in present:
            try:
                remove_tree(os.path.join(env_dir, sub))
                gone.append(sub)
            except HygieneError:
                failed.append(sub)
    if not revoked(env_dir):
        efd = _open_dir(env_dir)
        try:
            _write_private(efd, REVOKED, {"revoked": True, "at": int(_now()), "removed": gone, "failed": failed})
        finally:
            os.close(efd)
    if failed:
        raise HygieneError("revoked, but these could not be removed: " + ", ".join(failed))
    return gone


def begin_run(env_dir: str, *, is_revoked: Callable[[], bool],
              still_open: Optional[Callable[[str], bool]] = None, agents_dir: Optional[str] = None) -> list[str]:
    """What every run does first. Revoked already, or told so now (`is_revoked()` reads the chain, the caller's job): delete
    everything local (again, if a tombstone already exists) and refuse. Otherwise sweep the orphans of an earlier run."""
    env_dir = _check_is_environment(env_dir, agents_dir)
    if revoked(env_dir) or is_revoked():
        delete_local_copies(env_dir, agents_dir=agents_dir)
        raise HygieneError("this agent's seat was revoked: it does no work and keeps nothing")
    swept = sweep_orphans(env_dir, still_open=still_open, agents_dir=agents_dir)
    from . import agent_cache      # WK10: every run starts with the cache within its cap (lazy: agent_cache imports this module)
    line = agent_cache.note(agent_cache.bound_cache(env_dir, agents_dir=agents_dir))
    if line:                                      # the run's note goes to the log (counters, never a path); the return stays the swept run folders
        _LOG.warning("%s", line)
    return swept


# ───────────────────────────────────────────────────────────────────────────── wiring (WK3)

def wired(env_dir: str) -> dict[str, str]:
    """name -> remote, for the codebooks this environment is wired to. Nothing wired, or anything malformed, reads as empty."""
    d = _read_small_json(os.path.join(os.path.abspath(env_dir), CODEBOOKS)) or {}
    books = d.get("codebooks")
    if not isinstance(books, dict):
        return {}
    return {k: v for k, v in books.items() if isinstance(k, str) and isinstance(v, str)
            and _NAME_RE.match(k) and _REMOTE_RE.match(v)}


def wire(env_dir: str, name: str, remote: str, *, agents_dir: Optional[str] = None) -> None:
    """Record that this environment holds ONE more codebook (`codebook-remote.py wire` runs inside a `runs/<ref>/`
    checkout; this is the environment's own list of what it may touch). Refuses a malformed name or remote, and any folder
    that is not an agent environment (a project folder is never written to)."""
    env_dir = _check_is_environment(env_dir, agents_dir)
    assert_may_work(env_dir)
    if not _NAME_RE.match(name or ""):
        raise HygieneError("a codebook name is lowercase letters, digits, dots, dashes")
    if not _REMOTE_RE.match(remote or ""):
        raise HygieneError("a codebook remote looks like mnem::<deployment>/ch<N>/<path>")
    cur = wired(env_dir)
    cur[name] = remote
    efd = _open_dir(_safe_env(env_dir))
    try:
        _write_private(efd, CODEBOOKS, {"codebooks": cur}, indent=1)
    finally:
        os.close(efd)


def require_wired(env_dir: str, remote: str) -> str:
    """The wired name of `remote`, or a refusal. Checked BEFORE anything is cloned, written or pushed."""
    assert_may_work(env_dir)
    for name, r in wired(env_dir).items():
        if r == remote:
            return name
    raise HygieneError("this environment is not wired to that codebook")


def guarded_push(env_dir: str, ref: str, remote: str, push: Callable[[str], object], *,
                 has_seat: Callable[[str], bool], agents_dir: Optional[str] = None) -> object:
    """Run `push(checkout_path)` for `remote` inside `runs/<ref>/` only when the environment is wired to it AND the agent holds
    a seat on it (`has_seat(remote)`, the caller's chain read). A refusal happens before anything is made, so it leaves
    nothing behind; a failure inside `push` removes the directory (work_dir). A push that succeeds ends the work."""
    require_wired(env_dir, remote)
    if not has_seat(remote):
        raise HygieneError("this agent holds no seat on that codebook: the chain would refuse the write")
    with work_dir(env_dir, ref, agents_dir=agents_dir) as w:
        out = push(w.path)
        w.end("pushed")
        return out
