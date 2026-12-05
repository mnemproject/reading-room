"""THE NAME REGISTRY: every `<name>.local` the room answers, in one table (docs/desktop-app-plan.md §3, R2).

    family.local      chain   the permalinks of the archive `family` (derived: one per archive the room holds)
    work.local        chain
    lighthouse.local  app     an installed artwork or application (stored: added by installing it, R3)

The routing middleware, the https certificates (readingroom/localca.py) and the mDNS publisher (readingroom/mdns.py)
all read THIS table, so the three can never disagree about which names exist.

- **Chain rows are derived**, never stored: one per archive this room holds whose name is a permalink host. Joining
  adds one, leaving removes one.
- **App rows are stored** in `<data dir>/hosts.json`, written only by this room (the one writer), atomically and
  durably (fsync, then rename). Memory changes only after the file is safely written, so a failed save changes
  nothing. Entries this version does not understand are kept verbatim.
- **One namespace.** An app may not take an archive's name, another app's name, or a reserved name; the archives
  are re-read right before a claim, so an archive joined a moment ago is seen. If the person later joins an archive
  whose name an app holds, **the archive wins**: the app's row stays, marked `conflict`, and is not served (no
  certificate, no mDNS, its requests answered by the archive) until it is given another name.

THE EVENT LOOP NEVER WAITS ON THIS. Reading the archives touches several files per archive, so the chain names are
a snapshot refreshed at most every `ttl` seconds, in a thread, by one refresher at a time (the others keep reading
the last snapshot). `resolve()`, which the middleware calls on the loop, takes no lock: it reads two immutable
references that writers swap whole.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Callable, Iterable, Optional

log = logging.getLogger("readingroom.hosts")

#: a label the room can publish as `<label>.local`: the archive-name rule (session._NAME_RE), at most 63 long
_LABEL = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")
#: names no app may take: the room's own words, and names a person would read as the room or the machine
RESERVED = frozenset({"localhost", "local", "room", "readingroom", "reading-room", "mnem", "www", "api",
                      "admin", "home", "app", "apps", "services", "metarium"})
TTL = 5.0

CHAIN, APP = "chain", "app"
SERVING, CONFLICT = "serving", "conflict"


class HostError(ValueError):
    """A name an app cannot take (the person's to fix: a 4xx). The message says why."""


class HostSaveError(HostError):
    """The table could not be read or written (the machine's problem: a 5xx). The message says why."""


@dataclass(frozen=True)
class HostRow:
    name: str                      # the label: `<name>.local`
    kind: str                      # chain | app
    target: str                    # the archive name, or the app's id
    state: str = SERVING           # serving | conflict

    @property
    def host(self) -> str:
        return f"{self.name}.local"

    def to_dict(self) -> dict:
        return {**asdict(self), "host": self.host}


def valid_label(name: str) -> bool:
    return isinstance(name, str) and 0 < len(name) <= 63 and bool(_LABEL.match(name))


def _servable(name, entry) -> bool:
    return valid_label(name) and isinstance(entry, dict) and isinstance(entry.get("app"), str) and bool(entry["app"])


class HostRegistry:
    """The table. `chains()` returns the archive names this room holds (re-read at most every `ttl` seconds)."""

    def __init__(self, data_dir: str, chains: Callable[[], Iterable[str]], *, ttl: float = TTL,
                 clock: Callable[[], float] = time.monotonic):
        self.path = os.path.join(os.path.expanduser(data_dir), "hosts.json")
        self._chains_fn = chains
        self.ttl = ttl
        self._clock = clock
        self._write_lock = threading.Lock()          # claim / release (writers only; readers never take it)
        self._refreshing = threading.Lock()          # one refresher at a time
        self._chains: frozenset = frozenset()        # swapped whole, read lock-free
        self._read_at: Optional[float] = None
        self._read_ok = False                        # have the archives ever been read successfully?
        self.last_error: Optional[str] = None        # why the last read of the archives failed, if it did
        self.load_error: Optional[str] = None        # why hosts.json was not loaded at start, if it was not
        self._no_save: Optional[str] = None          # set when saving could overwrite a table we could not read
        self._apps = MappingProxyType(self._load())  # swapped whole, read lock-free

    # ── storage ────────────────────────────────────────────────────────────────────────────────────────────

    def _load(self) -> dict:
        try:
            with open(self.path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return {}
        except OSError as e:
            # the file is there but could not be READ (locked by another program, permissions): it may be fine, so
            # it is neither moved nor overwritten; the room starts with no apps and refuses to save until restart
            self.load_error = f"{self.path} could not be read ({e}); apps are off until the room restarts"
            self._no_save = self.load_error
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))       # a UnicodeDecodeError is a ValueError: set aside too
            apps = data.get("apps") if isinstance(data, dict) else None
            if not isinstance(apps, dict):
                raise ValueError("no apps table")
        except ValueError as e:
            return self._set_aside(str(e))
        return dict(apps)

    def _set_aside(self, why: str) -> dict:
        """A DAMAGED table must not stop the room starting, and must not be overwritten by the next install: it is
        moved aside (kept for the person) and the room starts with no apps."""
        aside = f"{self.path}.broken-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"
        try:
            os.replace(self.path, aside)
        except OSError as e:
            self.load_error = f"{self.path} is damaged ({why}) and could not be moved aside ({e}); apps are off"
            self._no_save = self.load_error
            return {}
        self.load_error = f"{self.path} was damaged ({why}); it was moved to {aside} and the room started with no apps"
        return {}

    def _save(self, apps: dict) -> None:
        """Write `apps` durably: a temp file, fsync, rename over, fsync the folder. Raises HostError, leaving the
        file as it was, when it cannot."""
        if self._no_save:
            raise HostSaveError(self._no_save)
        folder = os.path.dirname(self.path)
        tmp = f"{self.path}.{secrets.token_hex(4)}.tmp"
        try:
            os.makedirs(folder, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"apps": apps}, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError as e:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise HostSaveError(f"could not save {self.path}: {e}") from None
        # the table IS saved now; making the rename itself durable is best effort (a failure here must not make the
        # caller think nothing changed)
        if hasattr(os, "O_DIRECTORY"):
            try:
                fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as e:
                log.warning("hosts: saved %s, but could not sync its folder: %s", self.path, e)

    # ── the chain snapshot ─────────────────────────────────────────────────────────────────────────────────

    def stale(self) -> bool:
        return self._read_at is None or self._clock() - self._read_at >= self.ttl

    def refresh(self, *, wait: bool = False) -> frozenset:
        """Re-read the archive names (call it off the event loop). One refresher at a time: with `wait=False` a
        caller that finds a refresh under way returns the current snapshot instead of reading again; `wait=True`
        always reads (a claim needs today's names). A failed read keeps the last snapshot, records why (logged once
        per distinct failure) and is retried after `ttl`."""
        if not self._refreshing.acquire(blocking=wait):
            return self._chains
        try:
            if not wait and not self.stale():
                return self._chains                      # refreshed by someone else just now
            try:
                names = frozenset(n for n in self._chains_fn() if valid_label(n))
            except Exception as e:  # noqa: BLE001 — keep serving what was served
                if str(e) != self.last_error:
                    log.warning("hosts: could not read the archives' names: %s", e)
                self.last_error = str(e)
                self._read_at = self._clock()
                return self._chains
            self._chains = names
            self._read_at = self._clock()
            self._read_ok = True
            self.last_error = None
            return names
        finally:
            self._refreshing.release()

    def _fresh_chains(self) -> frozenset:
        return self.refresh() if self.stale() else self._chains

    # ── reading ────────────────────────────────────────────────────────────────────────────────────────────

    def resolve(self, name: str) -> Optional[HostRow]:
        """The row a `<name>.local` request is for, from the current snapshot. Lock-free and reads no file: it is
        called on the event loop. None when the name is not a served app and not a known archive: the permalink
        resolver then answers it, reading the archives afresh."""
        if name in self._chains:
            return HostRow(name, CHAIN, name)
        entry = self._apps.get(name)
        if entry is not None and _servable(name, entry):
            return HostRow(name, APP, entry["app"])
        return None

    def rows(self) -> list:
        """Every name, chains first then apps, by name; an app whose name an archive now holds is `conflict`."""
        chains = self._fresh_chains()
        apps = self._apps
        out = [HostRow(n, CHAIN, n) for n in sorted(chains)]
        out += [HostRow(n, APP, a["app"], CONFLICT if n in chains else SERVING)
                for n, a in sorted(apps.items()) if _servable(n, a)]
        return out

    def hosts(self) -> frozenset:
        """The `<name>.local` hosts served right now: what gets a certificate and an mDNS name."""
        return frozenset(r.host for r in self.rows() if r.state == SERVING)

    def labels(self) -> list:
        return sorted(h[: -len(".local")] for h in self.hosts())

    def apps(self) -> dict:
        return {n: dict(a) for n, a in self._apps.items() if _servable(n, a)}

    # ── apps (written by installing one, R3) ───────────────────────────────────────────────────────────────

    def _check(self, name: str, app: str, chains: frozenset) -> None:
        if not valid_label(name):
            raise HostError(f"{name!r} cannot be a .local name: lower-case letters, digits and single hyphens, "
                            "starting with a letter, at most 63")
        if name in RESERVED:
            raise HostError(f"{name!r} is reserved for the room")
        if not self._read_ok or self.last_error:
            raise HostSaveError("the room cannot read its archives' names right now, so it cannot check that "
                                f"{name!r} is free" + (f" ({self.last_error})" if self.last_error else ""))
        if name in chains:
            raise HostError(f"{name}.local is the archive {name!r}; give the app another name")
        held = self._apps.get(name)
        if held is not None and (not isinstance(held, dict) or held.get("app") != app):
            other = held.get("app") if isinstance(held, dict) else "?"
            raise HostError(f"{name}.local is already the app {other!r}")

    def check(self, name: str, app: str) -> None:
        """Raise HostError unless `app` may take `name` now (re-claiming its own name is fine). Reads the archives
        afresh, so call it off the event loop."""
        self._check(name, app, self.refresh(wait=True))

    def claim(self, name: str, app: str) -> HostRow:
        """Give `app` the name `name`. Raises HostError (nothing changed, in memory or on disk) when it may not or
        the table cannot be saved. Reads the archives afresh first, outside any lock the loop could wait on."""
        if not isinstance(app, str) or not app:
            raise HostError("an app needs an id")
        chains = self.refresh(wait=True)
        with self._write_lock:
            self._check(name, app, chains)
            apps = dict(self._apps)
            apps[name] = {"app": app, "added": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            self._save(apps)
            self._apps = MappingProxyType(apps)
            return HostRow(name, APP, app)

    def move(self, old: str, new: str, app: str, *, check: bool = True) -> HostRow:
        """Move `app` from name `old` to `new` in ONE save: either both happen or neither does, so a failure can
        never leave the app holding two names, or a name holding nothing. `check=False` is only for putting a name
        BACK after a failed step (it was this app's a moment ago); it still refuses a name another app holds."""
        if old == new:
            return self.claim(new, app)
        chains = self.refresh(wait=True) if check else self._chains
        with self._write_lock:
            if check:
                self._check(new, app, chains)
            else:
                held_new = self._apps.get(new)
                if held_new is not None and (not isinstance(held_new, dict) or held_new.get("app") != app):
                    raise HostError(f"{new}.local is already another app's")
            apps = dict(self._apps)
            held = apps.get(old)
            if not isinstance(held, dict) or held.get("app") != app:
                raise HostError(f"{old}.local is not the app {app!r}")
            del apps[old]
            apps[new] = {"app": app, "added": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            self._save(apps)
            self._apps = MappingProxyType(apps)
            return HostRow(new, APP, app)

    def reconcile(self, owners: dict) -> list:
        """Release the app names their apps no longer hold. `owners` is {app id: the name its install record gives,
        or None when the app is gone}; an app NOT in `owners` (its record could not be read just now, or an id this
        caller does not know) keeps its names. Run at start, so a crash between an app's two writes never leaves a
        name held by nothing. Returns the names released."""
        with self._write_lock:
            apps = dict(self._apps)
            stale = [n for n, a in apps.items()
                     if _servable(n, a) and a["app"] in owners and owners[a["app"]] != n]
            if not stale:
                return []
            for n in stale:
                del apps[n]
            self._save(apps)
            self._apps = MappingProxyType(apps)
            return stale

    def release(self, name: str) -> bool:
        """Free an app's name. True when there was one; raises HostError (nothing changed) when it cannot save."""
        with self._write_lock:
            if name not in self._apps:
                return False
            apps = dict(self._apps)
            del apps[name]
            self._save(apps)
            self._apps = MappingProxyType(apps)
            return True


def mount_hosts(app, registry: HostRegistry) -> None:
    """`GET /api/hosts`: every name the room answers, its kind and state (read-only; installing an app is what
    claims a name, R3)."""
    from starlette.concurrency import run_in_threadpool

    @app.get("/api/hosts")
    async def list_hosts():
        rows = await run_in_threadpool(registry.rows)
        return {"hosts": [r.to_dict() for r in rows], "error": registry.last_error, "load_error": registry.load_error}
