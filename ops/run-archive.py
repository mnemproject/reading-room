#!/usr/bin/env python3
"""Run one archive's Reading Room in isolation: its own folders under ~/mnem-archives/<archive>/ and its own port.

    ops/run-archive.py start <archive> --port N     create the folders, start the room detached
    ops/run-archive.py stop  <archive>              stop the room THIS script started (by its recorded pid)
    ops/run-archive.py status <archive>             one archive: port, pid, running or not
    ops/run-archive.py list                         every archive under the root with its port and state

Layout (each folder mode 0700):  ~/mnem-archives/<archive>/{data,vault,operator-vault,agents}, plus archive.json (name, port,
created), run.pid and run.log. The room gets MNEM_ROOM_DATA_DIR=<data>, MNEM_VAULT=<vault>,
MNEM_OPERATOR_VAULT=<operator-vault>, MNEM_AGENTS_DIR=<agents> and runs with --no-mdns. run.lock is an flock held
only while a start runs. A room that never answered is not signalled by `stop`: the message names its pid to kill by hand. One archive per port, one identity at a time per IP.

Nothing here reads, prints or copies anything inside the vault folders: they are only created (and chmod'ed).
Default root is ~/mnem-archives (NOT ~/mnem, which is the archivist's key vault); change it with MNEM_ARCHIVES_HOME.
A root that is, is inside, or contains $MNEM_VAULT, $MNEM_OPERATOR_VAULT, $MNEM_ROOM_DATA_DIR, $MNEM_AGENTS_DIR, ~/mnem,
~/.mnem-vault, ~/.mnem-reading-room or ~/.mnem-agents is refused. The room is started with a scrubbed environment.
Stdlib only.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import stat as stat_mod
import subprocess
import sys
import time
from datetime import datetime, timezone

NAME_RE = re.compile(r"[a-z0-9-]{2,32}")
RESERVED_PORTS = (8377, 8380, 8381, 8382)  # the person's own rooms
SUBDIRS = ("data", "vault", "operator-vault", "agents")
#: what a launched room keeps from this process; everything else (every MNEM_*, ARANN_HOME, PYTHONPATH, ...) is
#: dropped, as readingroom/environments.py does (ENV_KEEP). Copied: this script is stdlib only.
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "SSL_CERT_FILE")
MAX_SMALL = 64 * 1024
LSOF = "/usr/sbin/lsof"
PS = "/bin/ps"
PS_LOCALE = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
_resolve = os.path.realpath
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Refused(Exception):
    """A refusal the person should read; main() prints it and exits 1."""


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def vault_paths() -> list[str]:
    """Every folder that holds keys or a person's room state (as readingroom/drafts.py _off_limits)."""
    out = []
    for v in (os.environ.get("MNEM_VAULT"), os.environ.get("MNEM_OPERATOR_VAULT"),
              os.environ.get("MNEM_ROOM_DATA_DIR"), os.environ.get("MNEM_AGENTS_DIR"),
              "~/.mnem-vault", "~/mnem", "~/.mnem-reading-room", "~/.mnem-agents"):
        if v:
            out.append(_resolve(os.path.expanduser(v)))
    return list(dict.fromkeys(out))


def _stat(p: str):
    try:
        return os.stat(p)
    except OSError:
        return None


def _chain(p: str) -> list[str]:
    out = []
    while True:
        out.append(p)
        up = os.path.dirname(p)
        if up == p:
            return out
        p = up


def touches_vault(path: str, vault: str) -> bool:
    """True when `path` is, is inside, or contains `vault`: by name (case-folded: APFS is case-insensitive) and by
    identity (os.path.samestat over the path, the vault and every ancestor)."""
    ps, vs = _resolve(path), _resolve(vault)
    a, b = ps.casefold(), vs.casefold()
    if _inside(a, b) or _inside(b, a):
        return True
    vst, pst = _stat(vs), _stat(ps)
    if vst:
        for p in _chain(ps):
            st = _stat(p)
            if st and os.path.samestat(st, vst):
                return True
    if pst:
        for v in _chain(vs):
            st = _stat(v)
            if st and os.path.samestat(st, pst):
                return True
    return False


def check_root(path: str) -> str:
    for v in vault_paths():
        if touches_vault(path, v):
            raise Refused(f"{_resolve(path)} is, is inside, or contains a key vault or room folder ({v}): "
                          "choose another root with MNEM_ARCHIVES_HOME")
    return _resolve(path)


def home() -> str:
    return check_root(os.path.expanduser(os.environ.get("MNEM_ARCHIVES_HOME") or "~/mnem-archives"))


def check_name(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise Refused(f"archive name {name!r}: use 2 to 32 characters from a-z, 0-9 and '-'")
    return name


def archive_dir(name: str) -> str:
    root = home()
    if os.path.lexists(root) and not os.path.isdir(root):
        raise Refused(f"{root} exists and is not a folder")
    d = os.path.join(root, check_name(name))
    check_root(d)
    return d


def port_listening(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def owns_listener(pid: int, port: int) -> bool | None:
    """Does this pid hold the LISTEN socket on `port`? None when lsof cannot say."""
    try:
        r = subprocess.run([LSOF if os.path.exists(LSOF) else "lsof", "-a", "-p", str(pid), f"-iTCP:{port}",
                            "-sTCP:LISTEN", "-t"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(r, "returncode", 0) not in (0, 1):          # lsof exits 1 for "nothing found"; anything else: unknown
        return None
    return bool(r.stdout.strip())


def classify(pid: int, port: int | None, binpath: str | None) -> str:
    """'match' (the recorded absolute program appears as its own argv word, with `serve` and `--port <port>` after
    it), 'no', or 'unknown' (ps itself failed: an error, a nonzero exit or a timeout; or the recorded program is
    non-ASCII (only from an older version or by hand) and a live process is running `serve --port <port>`).
    Compared in BYTES (the recorded path as UTF-8 against ps's raw output), so this process's locale is irrelevant."""
    if port is None:
        return "no"
    if not binpath or not os.path.isabs(binpath) or binpath == os.sep:
        # the recorded program is unreadable (a hand-edited or legacy marker): we cannot tell, so a live pid is
        # treated as possibly the room, never as a confirmed different process
        return "unknown" if pid_alive(pid) else "no"
    try:
        # -ww: never truncate the line; a UTF-8 locale for ps, which prints non-ASCII bytes as escapes otherwise
        r = subprocess.run([PS if os.path.exists(PS) else "ps", "-ww", "-p", str(pid), "-o", "command="],
                           capture_output=True, timeout=5, env={**os.environ, "LC_ALL": PS_LOCALE})
        if getattr(r, "returncode", 0) != 0:
            return "unknown" if pid_alive(pid) else "no"
        out = r.stdout if isinstance(r.stdout, bytes) else str(r.stdout).encode("utf-8")
        out = out.strip()
        if not out:
            return "unknown" if pid_alive(pid) else "no"
        return _match(out, port, binpath)
    except (OSError, subprocess.SubprocessError, ValueError):
        return "unknown"


def _match(out: bytes, port: int, binpath: str) -> str:
    bp = binpath.encode("utf-8")
    want = str(port).encode()
    start = out.find(bp)
    while start != -1:                       # the program, as its own argv word (it may contain spaces)
        end = start + len(bp)
        if (start == 0 or out[start - 1:start] == b" ") and (end == len(out) or out[end:end + 1] == b" "):
            words = out[end:].split()
            ported = any(a == b"--port=" + want or (a == b"--port" and i + 1 < len(words) and words[i + 1] == want)
                         for i, a in enumerate(words))
            if b"serve" in words and ported:
                return "match"
        start = out.find(bp, start + 1)
    if not binpath.isascii():
        # a RECORDED non-ASCII program (a room from an earlier version or by hand): ps may have escaped or masked
        # the path in ways that differ by OS and locale, so do not try to read it. A live process that is running
        # `serve --port <port>` is treated as the room (unknown: fail closed), anything else is not.
        words = out.split()
        if b"serve" in words and any(a == b"--port=" + want or (a == b"--port" and i + 1 < len(words)
                                                              and words[i + 1] == want)
                                     for i, a in enumerate(words)):
            return "unknown"
    return "no"


def pid_is_room(pid: int, port: int | None, binpath: str | None = None, allow_unverified: bool = False) -> bool:
    """Two questions. To REFUSE a start (allow_unverified=True) a live pid that matches the command line, or whose
    command line cannot be read, is a room whether or not it listens yet. To SIGNAL it (the default), the command
    line must match AND the pid must own the LISTEN socket on the port; anything undeterminable is a no."""
    c = classify(pid, port, binpath)
    if c == "no":
        return False
    if allow_unverified:
        return True
    return c == "match" and owns_listener(pid, port) is True


def read_small(path: str) -> str | None:
    """Read a small REGULAR file without following a symlink; None for anything else (never raises)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)   # NONBLOCK: a FIFO must not hang us
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size > MAX_SMALL:
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            return f.read(MAX_SMALL)
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def read_marker(d: str) -> dict | None:
    """The archive.json marker, only if it is a regular file with a valid name and port; else None."""
    txt = read_small(os.path.join(d, "archive.json"))
    try:
        m = json.loads(txt) if txt else None
    except ValueError:
        return None
    if not (isinstance(m, dict) and isinstance(m.get("name"), str) and NAME_RE.fullmatch(m["name"])
            and isinstance(m.get("port"), int) and not isinstance(m["port"], bool)
            and 1 <= m["port"] <= 65535 and m["port"] not in RESERVED_PORTS):
        return None
    out = {k: (v if isinstance(v, (str, int)) else None) for k, v in m.items()}
    if not (isinstance(out.get("bin"), str) and os.path.isabs(out["bin"]) and out["bin"] != os.sep
            and out["bin"].isprintable()):
        out["bin"] = None
    return out


def read_pid(d: str) -> int | None:
    txt = read_small(os.path.join(d, "run.pid"))
    try:
        pid = int((txt or "").strip())
    except ValueError:
        return None
    return pid if pid > 1 else None


def running_pid(d: str, marker: dict | None = None) -> int | None:
    pid = read_pid(d)
    m = marker if marker is not None else (read_marker(d) or {})
    # unverified (lsof cannot say) counts as RUNNING here: starting a second room on the same folders is the worse error
    return pid if (pid and pid_alive(pid)
                   and pid_is_room(pid, m.get("port"), m.get("bin"), allow_unverified=True)) else None


def safe_chmod(path: str, mode: int) -> None:
    """chmod a folder without following a symlink (fchmod on an O_NOFOLLOW|O_DIRECTORY descriptor)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    except OSError as e:
        raise Refused(f"{path} is a symlink or not a folder ({e.strerror}): not using it")
    try:
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def refuse_symlinks(*paths: str) -> None:
    for p in paths:
        if os.path.islink(p):
            raise Refused(f"{p} is a symlink: not following it")


def open_private(path: str, extra: int = 0, truncate: bool = False) -> int:
    """Open a regular, singly-linked file for writing, mode 0600, never following a symlink, blocking on a FIFO
    or writing through a hard link. Nothing is truncated or chmod'ed before those checks pass."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | extra, 0o600)
    except OSError as e:
        raise Refused(f"cannot open {path}: {e.strerror}")
    st = os.fstat(fd)
    if not stat_mod.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise Refused(f"{path} is not a regular file with a single link")
    os.fchmod(fd, 0o600)
    if truncate:
        os.ftruncate(fd, 0)
    return fd


def write_private(path: str, text: str) -> None:
    fd = open_private(path, truncate=True)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def room_command(room_bin: str | None) -> list[str]:
    given = room_bin or os.environ.get("READINGROOM_BIN")
    if given:        # an explicit program is used or refused, never swapped for another one on PATH
        cand = os.path.abspath(os.path.expanduser(given))
        if not (os.path.isfile(cand) and os.access(cand, os.X_OK)):
            raise Refused(f"--room-bin {given!r} is not an executable file")
    else:
        cand = os.path.join(REPO, ".venv", "bin", "readingroom")
        if not os.path.exists(cand):
            cand = shutil.which("readingroom") or ""
        if not cand:
            raise Refused("cannot find the `readingroom` program: run ./setup.sh, or pass --room-bin PATH")
        cand = os.path.abspath(cand)
    if not (cand.isascii() and cand.isprintable()):
        raise Refused(f"the program path {cand!r} is not plain printable ASCII: `ps` shows such paths in escaped, "
                      "locale-dependent forms, so `stop` and `status` could not recognise the room later. Use an "
                      "ASCII path, e.g. a symlink such as ~/bin/readingroom pointing at the real program, and pass "
                      "--room-bin <that path>")
    return [cand]


def child_env(paths: dict) -> dict:
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update(MNEM_ROOM_DATA_DIR=paths["data"], MNEM_VAULT=paths["vault"],
               MNEM_OPERATOR_VAULT=paths["operator-vault"],
               MNEM_AGENTS_DIR=paths["agents"])
    return env


def _preflight(name: str, d: str) -> dict | None:
    """Every refusal that needs no write. Symlinks are refused BEFORE anything is read."""
    refuse_symlinks(d, *(os.path.join(d, x) for x in SUBDIRS + ("archive.json", "run.pid", "run.log", "run.lock")))
    if os.path.lexists(d) and not os.path.isdir(d):
        raise Refused(f"{d} exists and is not a folder")
    for f in ("archive.json", "run.pid", "run.log", "run.lock"):
        p = os.path.join(d, f)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if not stat_mod.S_ISREG(st.st_mode):
            raise Refused(f"{p} exists and is not a regular file")
    if not os.path.isdir(d):
        return None
    for sub in SUBDIRS:
        p = os.path.join(d, sub)
        if os.path.lexists(p) and not os.path.isdir(p):
            raise Refused(f"{p} exists and is not a folder")
    marker = read_marker(d)
    if marker and marker["name"] != name:
        raise Refused(f"{d} belongs to archive {marker['name']!r}, not {name!r}")
    if not marker and set(os.listdir(d)) - {"run.lock"}:
        raise Refused(f"{d} exists and has no valid archive.json marker: not touching it")
    return marker


def _take_lock(name: str, lock: str) -> int:
    """flock(LOCK_EX|LOCK_NB) on run.lock; the kernel drops it when the holder dies, so nothing is ever 'cleared'.
    The pid written in it is information only. The caller holds the fd for the whole start and only closes it."""
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as e:
        raise Refused(f"cannot open {lock}: {e.strerror}")
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise Refused(f"{lock} is not a regular file with a single link")
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = (read_small(lock) or "").strip() or "?"
            raise Refused(f"another start of {name} is in progress (last start pid {holder})")
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except BaseException:
        os.close(fd)
        raise
    return fd


def lock_held(d: str) -> bool:
    """Is run.lock locked by a live start? Never creates it."""
    try:
        fd = os.open(os.path.join(d, "run.lock"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if not stat_mod.S_ISREG(os.fstat(fd).st_mode):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def start(name: str, port: int, room_bin: str | None = None, wait: float = 15.0) -> dict:
    if not 1 <= port <= 65535:
        raise Refused(f"port {port} is not a valid port")
    if port in RESERVED_PORTS:
        raise Refused(f"port {port} is reserved for the person's own rooms")
    d = archive_dir(name)
    _preflight(name, d)
    cmd = room_command(room_bin) + ["serve", "--port", str(port), "--no-mdns"]
    os.makedirs(d, mode=0o700, exist_ok=True)
    safe_chmod(d, 0o700)
    lock = os.path.join(d, "run.lock")
    lockfd = _take_lock(name, lock)
    try:
        marker = _preflight(name, d)          # every check again, now that nobody else can be between check and launch
        pid = running_pid(d, marker) if marker else None
        if pid:
            raise Refused(f"{name} is already running (pid {pid}, port {marker.get('port')})")
        if port_listening(port):
            raise Refused(f"port {port} is already in use")
        return _launch(name, port, d, marker, cmd, wait)
    finally:
        os.close(lockfd)           # closing releases the flock; the file is never unlinked


def _launch(name, port, d, marker, cmd, wait) -> dict:
    stale = read_pid(d)
    paths = {}
    for sub in SUBDIRS:
        p = os.path.join(d, sub)
        try:
            os.makedirs(p, mode=0o700, exist_ok=True)
        except OSError as e:
            raise Refused(f"cannot make {p}: {e.strerror}")
        safe_chmod(p, 0o700)
        paths[sub] = p
    refuse_symlinks(*paths.values())
    for sub, p in paths.items():
        if _resolve(p) != os.path.join(_resolve(d), sub):
            raise Refused(f"{p} does not resolve to itself: not using it")
    created = (marker or {}).get("created") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    info = {"name": name, "port": port, "created": created, "bin": cmd[0]}
    write_private(os.path.join(d, "archive.json"), json.dumps(info, indent=2) + "\n")
    pidfd = logfd = -1
    try:     # every file the room needs is opened (and known writable) BEFORE it is launched
        logfd = open_private(os.path.join(d, "run.log"), os.O_APPEND)
        pidfd = open_private(os.path.join(d, "run.pid"), truncate=True)
        try:
            proc = subprocess.Popen(cmd, env=child_env(paths), cwd=REPO, stdin=subprocess.DEVNULL, stdout=logfd,
                                    stderr=logfd, start_new_session=True)
        except OSError as e:
            raise Refused(f"cannot start {cmd[0]}: {e.strerror}")
        try:
            os.write(pidfd, f"{proc.pid}\n".encode())
        except OSError as e:
            proc.kill()
            raise Refused(f"cannot record the pid ({e.strerror}); the room was stopped again")
    finally:
        for fd in (logfd, pidfd):
            if fd >= 0:
                os.close(fd)
    end = time.time() + wait
    while True:
        if proc.poll() is not None:
            _rm(os.path.join(d, "run.pid"))
            raise Refused(f"the room exited (code {proc.returncode}); see {os.path.join(d, 'run.log')}")
        if port_listening(port):
            break
        if time.time() >= end:
            raise Refused(f"pid {proc.pid} started but port {port} did not answer within {wait:.0f}s; "
                          f"see {os.path.join(d, 'run.log')}. It is not confirmed as listening, so `stop` will not signal it: "
                          f"stop it by hand with: kill {proc.pid}")
        time.sleep(0.25)
    return {**info, "pid": proc.pid, "log": os.path.join(d, "run.log"),
            "cleared_stale_pid": stale if stale and stale != proc.pid else None}


def stop(name: str, wait: float = 10.0) -> str:
    d = archive_dir(name)
    refuse_symlinks(d, os.path.join(d, "run.pid"), os.path.join(d, "archive.json"))
    pid = read_pid(d)
    if not pid:
        raise Refused(f"{name}: no recorded pid, nothing started by this script")
    m = read_marker(d)
    if not m or m["name"] != name:
        raise Refused(f"{name}: archive.json is missing, invalid or names another archive; signalled nothing")
    if not pid_alive(pid):
        _rm(os.path.join(d, "run.pid"))
        return f"{name}: pid {pid} was not running (cleared the record)"
    if classify(pid, m.get("port"), m.get("bin")) == "no":
        _rm(os.path.join(d, "run.pid"))
        return f"{name}: pid {pid} is a different process (not this archive's room): cleared the record, signalled nothing"
    if not pid_is_room(pid, m.get("port"), m.get("bin")):
        return (f"{name}: pid {pid} is alive but is not confirmed as this archive's room (command line, or the "
                f"listening port on {m.get('port')}, does not match, or lsof cannot say); signalled nothing and left the "
                f"record. If it is your room that never answered, stop it by hand with: kill {pid}")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        raise Refused(f"{name}: not allowed to signal pid {pid}; nothing was stopped")
    end = time.time() + wait
    while time.time() < end and pid_alive(pid):
        time.sleep(0.1)
    if pid_alive(pid):
        raise Refused(f"{name}: pid {pid} did not exit within {wait:.0f}s; it was sent SIGTERM only")
    _rm(os.path.join(d, "run.pid"))
    return f"{name}: stopped pid {pid}"


def _rm(p: str) -> None:
    try:
        os.remove(p)
    except OSError:
        pass


def entry(name: str) -> dict:
    d = archive_dir(name)
    m = None if os.path.islink(d) else read_marker(d)
    m = m if m and m["name"] == name else {}
    pid = running_pid(d, m) if m else None
    verified = bool(pid) and pid_is_room(pid, m.get("port"), m.get("bin"))
    note = ""
    if pid and not verified:
        listening = owns_listener(pid, m["port"]) if classify(pid, m["port"], m.get("bin")) == "match" else None
        note = "not listening yet" if listening is False else "listener unverified"
    return {"name": name, "port": m.get("port"), "pid": pid, "running": bool(pid), "verified": verified, "note": note,
            "created": m.get("created"), "locked": (not os.path.islink(d)) and lock_held(d)}


def list_archives() -> list[dict]:
    root, out = home(), []
    if os.path.isdir(root):
        for n in sorted(os.listdir(root)):
            if NAME_RE.fullmatch(n) and not os.path.islink(os.path.join(root, n)):
                try:
                    e = entry(n)
                except Exception:                  # one broken archive must not fail the listing
                    out.append({"name": n, "port": None, "pid": None, "running": False, "unreadable": True})
                    continue
                if e["port"] is not None:
                    out.append(e)
    return out


def _fmt(e: dict) -> str:
    if e.get("unreadable"):
        return f"{e['name']:<32} unreadable (could not check it)"
    return f"{e['name']:<32} port {e['port']!s:<6} {('running pid ' + str(e['pid']) + ('' if e.get('verified', True) else ' (' + (e.get('note') or 'listener unverified') + ')')) if e['running'] else 'stopped'}" \
        + ("  (a start is in progress: run.lock is held)" if e.get("locked") else "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("archive")
    s.add_argument("--port", type=int, required=True)
    s.add_argument("--room-bin", default=None, help="the readingroom program (default: .venv/bin/readingroom)")
    for c in ("stop", "status"):
        sub.add_parser(c).add_argument("archive")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "start":
            r = start(a.archive, a.port, a.room_bin)
            if r["cleared_stale_pid"]:
                print(f"cleared stale pid record {r['cleared_stale_pid']}")
            print(f"started {r['name']} on http://127.0.0.1:{r['port']} (pid {r['pid']}); log {r['log']}")
        elif a.cmd == "stop":
            print(stop(a.archive))
        elif a.cmd == "status":
            e = entry(check_name(a.archive))
            if e["port"] is None:
                raise Refused(f"{a.archive}: no archive.json under {home()}")
            print(_fmt(e))
        else:
            rows = list_archives()
            print("\n".join(_fmt(e) for e in rows) if rows else f"no archives under {home()}")
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
