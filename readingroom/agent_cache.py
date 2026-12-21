"""AGENT CACHE (machine-agents design §3.8, WK10): bounded, purged on revocation and on demand, evicted a WHOLE codebook at a time.

The git helper keeps a content-addressed copy of what the seat may already read so the next worktree costs nothing. For an agent
that cache lives INSIDE its environment, `<MNEM_AGENTS_DIR>/<slug>/cache/` (WK9 points the helper there), laid out as the helper lays it:
`<deployment>/ch<N>/{.mnem-git-cache, .lock, store/...}`. It obeys three rules:

  1. it is inside the environment: deleting the environment deletes it;
  2. it is BOUNDED: `bound_cache()` evicts whole codebook folders (`<deployment>/ch<N>`), oldest first, until it fits the cap;
  3. it is PURGED on revocation (`agent_hygiene.delete_local_copies` removes `cache/`) and on demand (`purge_cache()`, `readingroom cache purge`).

WHY WHOLE UNITS, NEVER SINGLE FILES, AND NEVER THE MARKER OR THE LOCK. (a) The helper's `.mnem-git-cache` marker and `.lock` are written once and are
always the oldest files: evicting singly takes them first, and the next claim refuses a non-empty folder it did not make. (b) The content store relies on
"a present node implies its whole subtree is present" (`mnem_core.replicate.sync_tree`): leaves missing under a present root are never repaired by the
sequential sync. (c) The `.lock` INODE must stay: a helper waiting on it must not wake on an orphaned inode while the next helper takes a fresh one. So a unit
the helper made is EMPTIED, never removed: under its flock everything but `.lock` and `.mnem-git-cache` is renamed aside atomically (`.evicted-<n>`, so the
store is all-or-nothing) and then deleted; leftovers (a removal that failed partway) are cleaned by the next bound or by the helper's own
fresh_worktree_dir. A folder with neither file is nobody's and is removed whole. A unit whose `.lock` another helper holds (flock, non-blocking) is SKIPPED,
and so is the cleanup of links inside it.

WHAT "OLDEST" MEANS TODAY. A unit's last use is the newest modification time of its `.mnem-git-cache` or `.lock`; with neither, of anything in it.
Reading does not change access times on every filesystem (APFS) and the helper never rewrites a blob it already holds, so until the helper touches its
marker at each session (a follow-up for the archivist half of WK10) this is **first in, first out**, not least recently used. `mark_used()` touches a file
(pass `<deployment>/ch<N>/.mnem-git-cache`).

THE CAP is the person's setting, never a number in the design: `cache_max_bytes` in the environment's `environment.json` (0 to 1 TiB; absent means
`DEFAULT_MAX_BYTES`). A present but invalid value falls back to the default AND is reported (`setting_ok: False`).

SAFETY (the same rules as agent_hygiene): the folder must be a real agent environment and `cache/` a real directory inside it; every scan, removal
and creation goes through no-follow directory descriptors, one entry at a time. A symlink or other non-regular file in the cache is removed, never
followed, never counted. A folder swapped for a link while this runs is skipped. A unit too big to scan (entries or depth, or past the total scan budget) is ESTIMATED at
one block per entry seen and sorted by age like any other, so it is never a reason to wipe the rest; a run is never refused for its size. Not guaranteed: a swap of the environment folder itself, and a
platform without `O_NOFOLLOW`/`dir_fd` (it refuses to run). The plain limit stands: a copy the machine's owner made is theirs and cannot be undone.

This module never reads a vault, a keyring or a key, and never opens a cached file (only the `.lock` of a unit, to take its flock).
"""
from __future__ import annotations

import errno
import os
import logging
import secrets
import stat
import time
from typing import Optional

try:
    import fcntl  # POSIX only; on Windows hyg._SAFE_OS is False and the cache code refuses before it is used
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from . import agent_hygiene as hyg

CACHE = "cache"
DEFAULT_MAX_BYTES = 2 * 1024 ** 3
MAX_SETTING_BYTES = 1024 ** 4
SETTING = "cache_max_bytes"
MARKER = ".mnem-git-cache"
LOCK = ".lock"
EVICTED = ".evicted-"                        # what an eviction moves out of a unit, to the deployment folder, before deleting it
_MAX_DEPTH = 64
_MAX_ENTRIES = 500_000                       # per unit; a bigger unit is evicted unsized, never refused
_MAX_TOTAL_ENTRIES = 5_000_000              # across ALL units: past this the rest are not scanned, only estimated
_ORPHAN_GRACE_NS = 60 * 10**9                    # an unmarked, lockless folder younger than this may be a helper mid-claim: left alone
_BLOCK = 4096                                # an unscannable unit is ESTIMATED at one block per entry seen, so it sorts by age like any other
_LOG = logging.getLogger("readingroom.agent_cache")


def _setting(env_dir: str) -> tuple[int, bool]:
    """(the cap, whether the setting was valid or absent). An invalid value falls back to the default and says so."""
    d = hyg._read_small_json(os.path.join(env_dir, hyg.ENV_JSON)) or {}
    if SETTING not in d:
        return DEFAULT_MAX_BYTES, True
    v = d[SETTING]
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_SETTING_BYTES:
        return v, True
    return DEFAULT_MAX_BYTES, False


def _env(env_dir: str, agents_dir: Optional[str]) -> str:
    hyg._need_safe_os()
    return hyg._check_is_environment(env_dir, agents_dir)


def _cache_path(env_dir: str, *, create: bool) -> Optional[str]:
    path = os.path.join(env_dir, CACHE)
    if os.path.lexists(path):
        if not hyg._real_dir(path) or os.path.realpath(path) != os.path.join(os.path.realpath(env_dir), CACHE):
            raise hyg.HygieneError("cache/ is not a plain directory inside this environment")
        return path
    if not create:
        return None
    os.mkdir(path, 0o700)
    return path


def cache_dir(env_dir: str, *, agents_dir: Optional[str] = None) -> str:
    """The folder the git helper's cache setting points at (WK9), made 0700 if absent. A REVOKED environment has no cache and gets none."""
    env_dir = _env(env_dir, agents_dir)
    hyg.assert_may_work(env_dir)
    path = _cache_path(env_dir, create=True)
    try:
        fd = os.open(path, os.O_RDONLY | hyg._DIRECTORY | hyg._NOFOLLOW)  # no-follow: a link swapped in after _cache_path is refused, never chmod'ed
    except OSError:
        raise hyg.HygieneError("cache/ is not a plain directory inside this environment") from None
    try:
        os.fchmod(fd, 0o700)                    # an existing 0755 cache/ is tightened
    finally:
        os.close(fd)
    return path  # type: ignore[return-value]


class _Unit:
    """One thing evicted whole: a codebook folder `<deployment>/ch<N>`, or any other entry (a stray) under the cache."""
    __slots__ = ("parts", "is_dir", "size", "newest", "marker", "unsized")

    def __init__(self, parts: tuple, is_dir: bool):
        self.parts, self.is_dir, self.size, self.newest, self.marker, self.unsized = parts, is_dir, 0, 0, None, False

    @property
    def used(self) -> int:
        return self.marker if self.marker is not None else self.newest


class _Scan:
    def __init__(self):
        self.units: list[_Unit] = []
        self.foreign: list[tuple] = []        # symlinks, FIFOs, devices: removed whatever the cap
        self.leftovers: list[tuple] = []      # `<deployment>/.evicted-<n>`: what an eviction moved out of a unit and could not delete yet
        self.unreadable = 0
        self.total = 0                        # entries seen across every unit
        self.dev = None                       # st_dev of cache/: a folder on another device (a mount point) is left alone
        self.seen_links: set = set()          # (st_dev, st_ino) of files with several links: counted once


def _open_sub(dirfd: int, name: str, *, mutate: bool, scan: _Scan) -> Optional[int]:
    """Open a sub-folder with no follow. None = skip it (it vanished, or cannot be made readable without mutating)."""
    flags = os.O_RDONLY | hyg._DIRECTORY | hyg._NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=dirfd)
    except FileNotFoundError:
        return None                                              # a helper removed it meanwhile
    except PermissionError:
        if not mutate:
            scan.unreadable += 1
            return None
        try:
            os.chmod(name, 0o700, dir_fd=dirfd, follow_symlinks=False)
            return os.open(name, flags, dir_fd=dirfd)
        except NotImplementedError:
            scan.unreadable += 1                                 # cannot chmod without following a link here (some Linux)
            return None
        except FileNotFoundError:
            return None
        except OSError:
            scan.unreadable += 1
            return None
    except OSError:
        scan.unreadable += 1                       # swapped for a link (ELOOP/ENOTDIR) or otherwise unopenable: skipped and counted, never followed
        return None


def _disk(st, scan: "_Scan") -> int:
    """Bytes a file really takes: allocated blocks (a sparse file is small, 3000 tiny files are 3000 blocks), a hard-linked file once."""
    if st.st_nlink > 1:
        key = (st.st_dev, st.st_ino)
        if key in scan.seen_links:
            return 0
        scan.seen_links.add(key)
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def _lstat(dirfd: int, name: str, *, mutate: bool, scan: _Scan):
    try:
        return os.lstat(name, dir_fd=dirfd)
    except FileNotFoundError:
        return None
    except PermissionError:                                      # a folder with read but no search permission (0o400)
        if mutate:
            try:
                os.fchmod(dirfd, 0o700)
                return os.lstat(name, dir_fd=dirfd)
            except (OSError, NotImplementedError):
                pass
        scan.unreadable += 1
        return None


def _measure(dirfd: int, parts: tuple, unit: _Unit, root_parts_len: int, scan: _Scan, counter: list, *, mutate: bool) -> None:
    """Size what is under `dirfd` into `unit`. Entries beyond the cap or the depth limit mark the unit unsized (evicted without sizing)."""
    if unit.unsized:
        return
    if len(parts) - root_parts_len > _MAX_DEPTH:
        unit.unsized = True
        return
    try:
        names = os.listdir(dirfd)
    except OSError:
        scan.unreadable += 1
        return
    for name in names:
        counter[0] += 1
        scan.total += 1
        if counter[0] > _MAX_ENTRIES or scan.total > _MAX_TOTAL_ENTRIES:
            unit.unsized = True
            return
        st = _lstat(dirfd, name, mutate=mutate, scan=scan)
        if st is None:
            continue
        here = parts + (name,)
        if stat.S_ISDIR(st.st_mode):
            sub = _open_sub(dirfd, name, mutate=mutate, scan=scan)
            if sub is None:
                continue
            try:
                _measure(sub, here, unit, root_parts_len, scan, counter, mutate=mutate)
            finally:
                os.close(sub)
            if unit.unsized:
                return
        elif stat.S_ISREG(st.st_mode):
            unit.newest = max(unit.newest, st.st_mtime_ns)
            if not (len(parts) == root_parts_len and name in (MARKER, LOCK)):       # the helper's own two files are not evictable bytes
                unit.size += _disk(st, scan)
            if len(parts) == root_parts_len and name in (MARKER, LOCK):
                unit.marker = max(unit.marker or 0, st.st_mtime_ns)
        else:
            scan.foreign.append(here)


def _entry_unit(dirfd: int, name: str, parts: tuple, st, scan: _Scan, *, mutate: bool) -> None:
    if stat.S_ISREG(st.st_mode):
        u = _Unit(parts, False)
        u.size, u.newest = _disk(st, scan), st.st_mtime_ns
        scan.units.append(u)
    elif stat.S_ISDIR(st.st_mode):
        if scan.dev is not None and st.st_dev != scan.dev:
            scan.unreadable += 1                           # a mount point: not ours to measure or empty
            return
        sub = _open_sub(dirfd, name, mutate=mutate, scan=scan)
        if sub is None:
            return
        u = _Unit(parts, True)
        u.newest = st.st_mtime_ns                          # with no marker and no lock, the folder's own age (an unscanned unit is not "oldest")
        for nm in (MARKER, LOCK):                          # looked at BEFORE measuring, so a unit past the scan budget still has its real age
            try:
                mt = os.lstat(nm, dir_fd=sub).st_mtime_ns
                u.marker = max(u.marker or 0, mt)
            except OSError:
                pass
        counter = [0]
        try:
            if scan.total > _MAX_TOTAL_ENTRIES:              # the scan budget is spent: this unit is not scanned at all
                u.unsized = True
            else:
                _measure(sub, parts, u, len(parts), scan, counter, mutate=mutate)
        finally:
            os.close(sub)
        if u.unsized:
            u.size = max(counter[0], 1) * _BLOCK          # an ESTIMATE (a lower bound): never "bigger than everything"
        scan.units.append(u)
    else:
        scan.foreign.append(parts)


def _open_cache(path: str, *, mutate: bool, scan: _Scan) -> Optional[int]:
    """Open `cache/` itself with no follow. A mode-000/0o100/0o300 folder is made readable (never through a link) when this scan may change
    things, and counted as unreadable when it may not. None = nothing to scan."""
    flags = os.O_RDONLY | hyg._DIRECTORY | hyg._NOFOLLOW
    try:
        return os.open(path, flags)
    except FileNotFoundError:
        return None
    except PermissionError:
        if mutate:
            try:
                os.chmod(path, 0o700, follow_symlinks=False)
                return os.open(path, flags)
            except (OSError, NotImplementedError):
                pass
        scan.unreadable += 1
        return None
    except OSError:
        raise hyg.HygieneError("not a plain directory: " + os.path.basename(path)) from None


def _scan_cache(env_dir: str, *, mutate: bool):
    path = _cache_path(env_dir, create=False)
    if path is None:
        return None, _Scan()
    scan = _Scan()
    fd = _open_cache(path, mutate=mutate, scan=scan)
    if fd is None:
        return None, scan
    try:
        scan.dev = os.fstat(fd).st_dev
        for name in os.listdir(fd):
            st = _lstat(fd, name, mutate=mutate, scan=scan)
            if st is None:
                continue
            if not stat.S_ISDIR(st.st_mode):
                _entry_unit(fd, name, (name,), st, scan, mutate=mutate)
                continue
            sub = _open_sub(fd, name, mutate=mutate, scan=scan)       # a <deployment> folder: its children are the units
            if sub is None:
                continue
            try:
                for child in os.listdir(sub):
                    if child.startswith(EVICTED):                         # an eviction's leftover: not a unit, never listed by a helper
                        scan.leftovers.append((name, child))
                        continue
                    cst = _lstat(sub, child, mutate=mutate, scan=scan)
                    if cst is not None:
                        _entry_unit(sub, child, (name, child), cst, scan, mutate=mutate)
            finally:
                os.close(sub)
    except BaseException:
        os.close(fd)
        raise
    return fd, scan


def _walk_to(root_fd: int, parts: tuple) -> tuple[int, list]:
    """The descriptor of `parts[:-1]` under `root_fd`, opened one no-follow step at a time. Returns (fd, opened) so the caller
    closes them. Raises OSError when a step is not a plain directory any more (swapped during the run): that entry is skipped."""
    opened: list = []
    fd = root_fd
    try:
        for p in parts[:-1]:
            fd = os.open(p, os.O_RDONLY | hyg._DIRECTORY | hyg._NOFOLLOW, dir_fd=fd)
            opened.append(fd)
        return fd, opened
    except OSError:
        for o in opened:
            os.close(o)
        raise


def _unlink(root_fd: int, parts: tuple) -> bool:
    try:
        fd, opened = _walk_to(root_fd, parts)
    except OSError:
        return False
    try:
        try:
            os.unlink(parts[-1], dir_fd=fd)
        except PermissionError:
            os.fchmod(fd, 0o700)               # a read-only folder: ours, opened no-follow, so safe to make writable
            os.unlink(parts[-1], dir_fd=fd)
        return True
    except OSError:
        return False
    finally:
        for o in opened:
            os.close(o)


def _rm_in(dirfd: int, name: str) -> None:
    """Remove `name` inside `dirfd` (no-follow, read-only and mode-000 children handled); a read-only PARENT is made writable once."""
    try:
        hyg._rm_at(dirfd, name, 1)               # depth 1: nothing inside cache/ is a copy root, so a mount there is refused too
    except PermissionError:
        os.fchmod(dirfd, 0o700)                # ours, opened no-follow: safe to make writable
        hyg._rm_at(dirfd, name, 1)               # depth 1: nothing inside cache/ is a copy root, so a mount there is refused too


def _hold_lock(ufd: int):
    """Take the unit's `.lock` (flock, non-blocking) on the SAME inode a helper uses. ('none', None) when there is no lock file,
    ('held', fd) with the lock taken, ('locked', None) when a helper holds it, ('skipped', None) when it cannot be opened for another reason."""
    try:
        # NONBLOCK: a FIFO planted as `.lock` must not stall the run (opening one for reading blocks until a writer comes)
        fd = os.open(LOCK, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | hyg._NOFOLLOW, dir_fd=ufd)
    except FileNotFoundError:
        return "none", None
    except OSError:
        return "skipped", None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):                       # not a lock file: not ours to take, not ours to remove here
            os.close(fd)
            return "skipped", None
    except OSError:
        os.close(fd)
        return "skipped", None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return "locked", None
    except OSError:
        os.close(fd)
        return "skipped", None
    return "held", fd


def _move_out(ufd: int, depfd: int, name: str) -> str:
    """Rename `name` out of the unit into its deployment folder (the helper never lists that level). Returns the new name."""
    new = EVICTED + secrets.token_hex(4)
    try:
        os.rename(name, new, src_dir_fd=ufd, dst_dir_fd=depfd)
    except PermissionError:
        os.fchmod(depfd, 0o700)                 # ours, opened no-follow: safe to make writable
        os.rename(name, new, src_dir_fd=ufd, dst_dir_fd=depfd)
    return new


def _evict(root_fd: int, u: _Unit, stuck: Optional[list] = None) -> str:
    """Empty one unit. 'evicted', 'locked' (another helper holds its .lock), or 'skipped' (it changed under us or could not be fully emptied).

    A helper's folder (it has `.mnem-git-cache` or `.lock`) is NEVER removed and its marker and lock are NEVER touched: the lock inode must stay
    stable (a waiter on the old inode would otherwise share the folder with the next helper) and the marker must stay (the next claim refuses a
    non-empty folder without it). Everything else is renamed atomically OUT of the unit to `<deployment>/.evicted-<n>` (so the store is
    all-or-nothing and the helper never sees a half-deleted tree) and then deleted. A leftover that cannot be deleted (an immutable or
    root-owned file) stays at that level, where a helper never looks, is appended to `stuck`, and is retried by every bound."""
    try:
        fd, opened = _walk_to(root_fd, u.parts)
    except OSError:
        return "skipped"
    lock_fd = None
    try:
        if not u.is_dir:
            return "evicted" if _unlink(root_fd, u.parts) else "skipped"
        try:
            ufd = os.open(u.parts[-1], os.O_RDONLY | hyg._DIRECTORY | hyg._NOFOLLOW, dir_fd=fd)
        except FileNotFoundError:
            return "evicted"                                     # already gone
        except OSError:
            return "skipped"
        try:
            state, lock_fd = _hold_lock(ufd)
            if state in ("locked", "skipped"):
                return state
            try:
                names = os.listdir(ufd)
            except OSError:
                return "skipped"
            if state == "none" and LOCK in names:                # a helper made its lock between our look and our listing: it is mid-claim
                return "skipped"
            if state == "none" and not names:                    # an empty folder blocks no claim, and a helper may be writing its marker into it right now
                return "empty"
            if MARKER in names or state == "held":
                try:
                    os.fchmod(ufd, 0o700)
                    moved = [_move_out(ufd, fd, n) for n in names if n not in (LOCK, MARKER)]
                except (OSError, hyg.HygieneError):
                    return "skipped"
                for m in moved:
                    try:
                        _rm_in(fd, m)
                    except (OSError, hyg.HygieneError):
                        if stuck is not None:
                            stuck.append((u.parts[0], m))
                return "evicted"
        finally:
            os.close(ufd)
        try:
            _rm_in(fd, u.parts[-1])                              # no marker, no lock: nobody's folder, removed whole
        except (OSError, hyg.HygieneError):
            return "skipped"
        return "evicted"
    finally:
        if lock_fd is not None:
            os.close(lock_fd)                                    # releases the flock; the lock file itself was never touched
        for o in opened:
            os.close(o)


def _remove_foreign(root_fd: int, parts: tuple) -> str:
    """Remove a symlink/FIFO/device. Inside a unit, the unit's lock is honoured: a helper that holds it is not disturbed."""
    if len(parts) < 3:
        return "evicted" if _unlink(root_fd, parts) else "skipped"
    try:
        fd, opened = _walk_to(root_fd, parts[:2])
    except OSError:
        return "skipped"
    try:
        try:
            ufd = os.open(parts[1], os.O_RDONLY | hyg._DIRECTORY | hyg._NOFOLLOW, dir_fd=fd)
        except OSError:
            return "skipped"
        try:
            state, lock_fd = _hold_lock(ufd)
            if state in ("locked", "skipped"):
                return state
            try:
                return "evicted" if _unlink(root_fd, parts) else "skipped"
            finally:
                if lock_fd is not None:
                    os.close(lock_fd)
        finally:
            os.close(ufd)
    finally:
        for o in opened:
            os.close(o)


def _remove_leftover(root_fd: int, parts: tuple) -> bool:
    """Delete one `<deployment>/.evicted-<n>`. Never raises: False when it cannot be removed (it is counted and tried again next time)."""
    try:
        fd, opened = _walk_to(root_fd, parts)
    except OSError:
        return False
    try:
        _rm_in(fd, parts[-1])
        return True
    except (OSError, hyg.HygieneError):
        return False
    finally:
        for o in opened:
            os.close(o)


def _rmdir_empty(root_fd: int, parts: tuple) -> None:
    try:
        fd, opened = _walk_to(root_fd, parts)
    except OSError:
        return
    try:
        try:
            os.rmdir(parts[-1], dir_fd=fd)
        except PermissionError:
            os.fchmod(fd, 0o700)
            os.rmdir(parts[-1], dir_fd=fd)
    except OSError:
        pass                                   # not empty, or gone: both are fine
    finally:
        for o in opened:
            os.close(o)


def cache_usage(env_dir: str, *, agents_dir: Optional[str] = None) -> dict:
    """What the cache holds now. Read-only: it changes no permission and removes nothing (a folder it cannot read is counted in
    `unreadable`). `bytes` (regular files; an unscannable unit is not counted and shows in `unsized`), `units`, `files` is not
    tracked, the `cap` that applies and whether its setting was valid."""
    env_dir = _env(env_dir, agents_dir)
    fd, scan = _scan_cache(env_dir, mutate=False)
    if fd is not None:
        os.close(fd)
    cap, ok = _setting(env_dir)
    sized = [u for u in scan.units if not u.unsized]
    return {"bytes": sum(u.size for u in sized), "units": len(scan.units), "cap": cap, "setting_ok": ok,
            "foreign": len(scan.foreign), "unsized": len(scan.units) - len(sized), "unreadable": scan.unreadable,
            "leftover": len(scan.leftovers)}


def bound_cache(env_dir: str, *, max_bytes: Optional[int] = None, agents_dir: Optional[str] = None) -> dict:
    """Bring the cache within the cap by removing whole units, oldest first. A symlink or other non-regular entry is removed whatever the
    cap. Returns `{before, after, cap, setting_ok, evicted_units, evicted_bytes, removed_foreign, locked, skipped, unreadable}`. `locked` units
    (a helper holds their flock) and `skipped` ones (changed under us) are left, so `after` may exceed the cap; the next call finishes."""
    env_dir = _env(env_dir, agents_dir)
    cap, ok = _setting(env_dir) if max_bytes is None else (max_bytes, True)
    if not isinstance(cap, int) or isinstance(cap, bool) or not 0 <= cap <= MAX_SETTING_BYTES:
        raise hyg.HygieneError("the cache cap must be a whole number of bytes, 0 to 1 TiB")
    fd, scan = _scan_cache(env_dir, mutate=True)
    r = {"before": 0, "after": 0, "cap": cap, "setting_ok": ok, "evicted_units": 0, "evicted_bytes": 0, "removed_foreign": 0, "removed_unmarked": 0,
         "locked": 0, "skipped": 0, "unreadable": scan.unreadable, "unsized": sum(1 for u in scan.units if u.unsized), "leftover": 0}
    if fd is None:
        return r
    try:
        total = sum(u.size for u in scan.units)
        r["before"] = r["after"] = total
        locked_units: set = set()                                 # units, not paths: one held unit with a link inside is ONE locked unit
        skipped_units: set = set()
        gone: set = set()
        stuck: list = []
        for parts in scan.leftovers:                                   # earlier evictions' leftovers, whatever the cap
            if not _remove_leftover(fd, parts):
                stuck.append(parts)
        for parts in scan.foreign:
            out = _remove_foreign(fd, parts)
            if out == "evicted":
                r["removed_foreign"] += 1
            elif out == "locked":
                locked_units.add(parts[:2])
            else:
                skipped_units.add(parts[:2] if len(parts) >= 3 else parts)
        touched: set = set()
        now = time.time_ns()
        for u in scan.units:                                                    # a folder nobody owns (no marker, no lock): removed whatever the cap
            if not (u.is_dir and u.marker is None and now - u.newest > _ORPHAN_GRACE_NS):
                continue                                                        # (a purge under a running helper leaves its store/ like this)
            out = _evict(fd, u, stuck)
            if out == "empty":
                continue
            if out == "evicted":
                gone.add(u.parts)
                r["after"] -= u.size
                r["removed_unmarked"] += 1
                touched.add(u.parts[:1])
            elif out == "locked":
                locked_units.add(u.parts)
            else:
                skipped_units.add(u.parts)
        for u in sorted(scan.units, key=lambda x: (x.used, x.parts)):          # oldest first; ties by path
            if r["after"] <= cap:
                break
            if u.parts in gone:
                continue
            if u.size == 0 and not u.unsized:
                continue                                                        # nothing in it (a helper's empty folder): leave it
            out = _evict(fd, u, stuck)
            if out == "empty":
                continue
            if out == "locked":
                locked_units.add(u.parts)
            elif out == "evicted":
                r["after"] -= u.size
                r["evicted_units"] += 1
                r["evicted_bytes"] += u.size if not u.unsized else 0
                if len(u.parts) == 2:
                    touched.add(u.parts[:1])
            else:
                skipped_units.add(u.parts)
        r["locked"] = len(locked_units)
        r["skipped"] = len(skipped_units)
        r["leftover"] = len(stuck)
        for d in touched:                                                       # only the folders that lost a unit
            _rmdir_empty(fd, d)
    finally:
        os.close(fd)
    if not ok or r["locked"] or r["skipped"] or r["unreadable"] or r["leftover"] or r["unsized"]:
        _LOG.warning("agent cache: setting_ok=%s locked=%d skipped=%d unreadable=%d unsized=%d leftover=%d evicted_units=%d", ok, r["locked"],
                     r["skipped"], r["unreadable"], r["unsized"], r["leftover"], r["evicted_units"])               # counters only, never a path or content
    return r


NOTE_KEYS = ("unsized", "locked", "skipped", "unreadable", "leftover")


def note(result: dict) -> str:
    """One line for a run's log when the cache could not be fully bounded: counters only, never a path. Empty when all is well."""
    trouble = [f"{result[k]} {k}" for k in NOTE_KEYS if result.get(k)]
    return ("agent cache not fully bounded: " + ", ".join(trouble)) if trouble else ""


def purge_cache(env_dir: str, *, agents_dir: Optional[str] = None) -> dict:
    """On demand: delete the whole cache (read-only and mode-000 folders included, links unlinked never followed) and, for an
    environment that may still work, leave an empty 0700 `cache/` for the helper. RAISES `HygieneError` when anything is left. This
    deletes a unit even while a helper holds its lock: it is the person's explicit order. Returns `{freed, units}`."""
    env_dir = _env(env_dir, agents_dir)
    path = _cache_path(env_dir, create=False)
    freed = units = 0
    if path is not None:
        try:
            fd, scan = _scan_cache(env_dir, mutate=False)
            if fd is not None:
                os.close(fd)
            units = len(scan.units)
            freed = sum(u.size for u in scan.units if not u.unsized)
        except (hyg.HygieneError, OSError):
            pass                                               # not scannable: the removal below still runs
        hyg.remove_tree(path)
    if not hyg.revoked(env_dir):
        _cache_path(env_dir, create=True)
    return {"freed": freed, "units": units}


def mark_used(env_dir: str, rel: str, *, agents_dir: Optional[str] = None) -> bool:
    """Touch one cached regular file (a unit's `.mnem-git-cache` marks the unit used: `<deployment>/ch<N>/.mnem-git-cache`). `rel` is a plain
    relative path inside `cache/`; a link, a missing file or a path that escapes is False. Opens nothing and never follows a link."""
    env_dir = _env(env_dir, agents_dir)
    parts = tuple(p for p in rel.split("/") if p)
    if not parts or any(p in (".", "..") for p in parts) or rel.startswith("/") or "\x00" in rel:
        return False
    path = _cache_path(env_dir, create=False)
    if path is None:
        return False
    try:
        fd = hyg._open_dir(path)
    except (OSError, hyg.HygieneError):
        return False
    try:
        d, opened = _walk_to(fd, parts)
    except OSError:
        os.close(fd)
        return False
    try:
        st = os.lstat(parts[-1], dir_fd=d)
        if not stat.S_ISREG(st.st_mode):
            return False
        os.utime(parts[-1], dir_fd=d, follow_symlinks=False)
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        for o in opened:
            os.close(o)
        os.close(fd)


# ───────────────────────────────────────────────────────────────────────────── the terminal: `readingroom cache …`

def add_parser(sub) -> None:
    c = sub.add_parser("cache", help="an agent environment's git cache: how big it is, bound it to its cap, or purge it")
    c.add_argument("what", choices=["usage", "bound", "purge"])
    c.add_argument("slug", help="the agent environment's name under MNEM_AGENTS_DIR (like mike-3ui2)")


def main(args) -> int:
    import sys

    from . import environments
    try:
        slug = environments.check_slug(args.slug)
        env_dir = os.path.join(hyg.agents_root(), slug)
        out = {"usage": cache_usage, "bound": bound_cache, "purge": purge_cache}[args.what](env_dir)
    except (hyg.HygieneError, environments.EnvironmentError_, OSError) as e:
        print(f"readingroom cache: {e}", file=sys.stderr)
        return 1
    print(" ".join(f"{k}={v}" for k, v in out.items()))
    return 0
