"""No test reaches the person's own vaults. `arm()` makes this process refuse to open, make, move or delete anything in them; it is
armed by `readingroom/__init__.py` when pytest runs this process, and by `tests/__init__.py`.

WHY. Without `MNEM_OPERATOR_VAULT` the vault is `~/.mnem-vault`, which is right for a person and wrong for a test. The suite's fixture
(`conftest._sandboxed_vaults`) sets it, but a test that runs outside `tests/`, imports the fixtures with `*` (which leaves out names
that begin with `_`), or undoes its own monkeypatch, has no setting, and a throwaway key was once written to a real vault that way.

HOW. An audit hook: Python calls it BEFORE the act, for the standard library's file calls, and it cannot be taken off again. It refuses
with `VaultGuardError`, which is not an `Exception`, so no `except Exception` turns it into a quiet sentence on a page. Nothing is
redirected: a test without a sandbox fails and says what is missing.

WHAT IS GUARDED. The defaults `~/.mnem-vault` and `~/mnem` (unless this checkout is in there), in the account's home folder and in `$HOME`,
and the vaults that the two settings named when pytest was started, unless they are in the temporary folder. A folder that holds one of
them may not be moved or removed either; a thing may be moved into such a folder, beside the vault.

CHILD PROCESSES of a test are armed as soon as they import the package, because they inherit `PYTEST_VERSION` (set by pytest 8.2 and
later, the least this repository asks for) and `ENV`, which carries the list. A child that is given an environment without both is not.

WHAT IT CANNOT STOP, since Python says nothing about it, or not enough:
- `os.open` with a `dir_fd` and a relative name (the event does not carry the `dir_fd`); `os.mkfifo` and `os.mknod`;
- SQL that opens another file (`ATTACH`, `VACUUM INTO`), and C libraries that open files themselves (`dbm.ndbm`, `dbm.gnu`);
- reading through a link whose own name is elsewhere: only a change follows links, because every import is a read;
- programs that are not Python, and Python programs that import neither `readingroom` nor `tests`;
- a script that is not run by pytest and does not import `tests`: it is the Reading Room itself, as far as this code can tell."""
from __future__ import annotations

import os
import sys
import tempfile
from urllib.parse import unquote

ENV = "MNEM_TEST_GUARDED_VAULTS"                            # the guarded folders, for child processes
SETTINGS = ("MNEM_OPERATOR_VAULT", "MNEM_VAULT")
DEFAULTS = (".mnem-vault", "mnem")                        # content.operator_vault, content.vault
#: event -> `((which argument is a path, which one is its dir_fd), …)`. `open` is every open, also for reading: no test has business there.
EVENTS = {"open": ((0, None),), "os.mkdir": ((0, 2),), "os.rename": ((0, 2), (1, 3)), "os.remove": ((0, 1),), "os.rmdir": ((0, 1),),
          "os.link": ((0, 2), (1, 3)), "os.symlink": ((0, None), (1, 2)), "os.truncate": ((0, None),), "os.chmod": ((0, 2),),
          "os.chown": ((0, 3),), "os.utime": ((0, 3),), "os.chflags": ((0, None),), "os.lchflags": ((0, None),),
          "os.listdir": ((0, None),), "os.scandir": ((0, None),), "os.setxattr": ((0, None),), "os.removexattr": ((0, None),),
          "sqlite3.connect": ((0, None),), "shutil.rmtree": ((0, 1),), "shutil.move": ((0, None), (1, None)),
          "shutil.copytree": ((0, None), (1, None))}
#: these take everything below the folder along: of a move, that is the first path, and the second is only where it goes
WHOLE = ("os.rename", "os.rmdir", "shutil.rmtree", "shutil.move")

_guarded: tuple = ()                                        # as they are spelled, for children and for the disk
_compared: tuple = ()                                       # the same, for comparing


class VaultGuardError(BaseException):
    """A test reached for a real vault. Nothing was opened or written."""


def _spellings(path: str) -> set:
    p = os.path.abspath(os.path.expanduser(path))
    return {p, os.path.realpath(p)}


def _same(path: str) -> str:
    return path.casefold()                                  # the usual disk of a Mac does not tell capitals apart


def _homes() -> set:
    homes = {os.path.expanduser("~")}
    try:
        import pwd
        homes.add(pwd.getpwuid(os.getuid()).pw_dir)          # a test that moved $HOME has not moved the person
    except (ImportError, KeyError, AttributeError):
        pass
    return {h for h in homes if os.path.isabs(h)}


def _inside(path: str, folders) -> bool:
    path = _same(path)
    return any(path == f or path.startswith(f.rstrip(os.sep) + os.sep) for f in map(_same, folders))


def _folder_of(fd) -> str:
    """The folder a descriptor stands for; "" when this system does not say."""
    try:
        import fcntl
        if hasattr(fcntl, "F_GETPATH"):
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0])
        return os.readlink(f"/proc/self/fd/{fd}")
    except (ImportError, OSError, ValueError, TypeError):
        return ""


def _paths(event: str, args: tuple):
    """`(which argument, path)` for every path the event is about, absolute, links not followed."""
    for i, at in EVENTS[event]:
        path = args[i] if i < len(args) else None
        if isinstance(path, os.PathLike):
            path = os.fspath(path)
        if isinstance(path, bytes):
            path = os.fsdecode(path)
        if not isinstance(path, str):
            continue                                        # a descriptor: its opening was already seen
        if event == "sqlite3.connect" and path.startswith("file:"):
            uri = unquote(path[5:].split("?", 1)[0].split("#", 1)[0])
            if uri.startswith("//"):                        # file://localhost/…, file:///…
                uri = "/" + uri[2:].partition("/")[2]
            yield i, os.path.abspath(uri)
        fd = args[at] if at is not None and at < len(args) else None
        if isinstance(fd, int) and fd >= 0 and not os.path.isabs(path):
            path = os.path.join(_folder_of(fd), path)
        yield i, os.path.abspath(path)


def _find() -> set:
    out: set = set()
    for home in _homes():
        for name in DEFAULTS:
            folder = _spellings(os.path.join(home, name))
            if not any(_inside(here, folder) for here in _spellings(__file__)):
                out |= folder
    known = os.environ.get(ENV)
    if known is not None:                                   # a child: the settings it was given are its test's own
        return out | {p for p in known.split(os.pathsep) if p}
    tmp: set = set()
    for t in (tempfile.gettempdir(), "/tmp", os.environ.get("TMPDIR") or "/tmp"):
        tmp |= _spellings(t)
    for name in SETTINGS:
        got = _spellings(os.environ[name]) if os.environ.get(name) else set()
        if not any(_inside(p, tmp) for p in got):
            out |= got
    return out


def _hook(event: str, args: tuple) -> None:
    if event not in EVENTS:
        return
    writes = event != "open" or not (len(args) > 2 and isinstance(args[2], int) and args[2] & 3 == os.O_RDONLY)
    for i, path in _paths(event, args):
        # a link that leads there is followed before a change; a mere read is judged by its name, since each import is one
        hit = _inside(path, _compared) or (writes and _inside(os.path.realpath(path), _compared))
        if not hit and event in WHOLE and i == 0:           # the thing itself is moved, not what it links to
            itself = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
            hit = any(_inside(g, (path, itself)) and os.path.lexists(g) for g in _guarded)
        if hit:
            raise VaultGuardError(
                f"a test reached for a real vault, {path!r} ({event}), and was stopped before anything happened. Its sandbox is missing: "
                "MNEM_OPERATOR_VAULT and MNEM_VAULT must name a temporary folder (tests/conftest.py, _sandboxed_vaults)")


def arm() -> None:
    """Guard this process and its children. Once is enough; later calls change nothing."""
    global _guarded, _compared
    if _guarded:
        return
    _guarded = tuple(sorted(_find()))
    _compared = tuple(map(_same, _guarded))
    _folder_of(-1)                                          # its import is done before the hook is on
    os.environ[ENV] = os.pathsep.join(_guarded)
    sys.addaudithook(_hook)

