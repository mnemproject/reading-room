"""Archived books and namespaces: what the room hides by default, and the Archived tab that lists them on request
(mnem-archivist docs/organization-build-plan.md O10, O11, O17; archivist R3 #1257, R3b #1272 / #1277).

WHERE THE STATE IS. Archiving changes only a book's or a namespace's STATUS and where it shows; every seat stays as it
was and nothing is deleted. The ledger registration is the source, and R3b copies the state where the namespace's
MEMBERS can read it:

- a BOOK's state is its entry in its HOLDING namespace's own book, `/children/<channel>.yobj` (`namespace_child`
  1.1.0: `lifecycle` active|archived, absent = active; `lifecycle_change {status, at, reason}`);
- a NAMESPACE's own state is `/lifecycle.yobj` in its OWN book (`namespace_lifecycle` 1.0.0), and its parent's book
  lists it as a child too (`role: namespace`).

The room reads ONLY the namespace books it holds a key for (`BookService.namespace_book_states`). A namespace's own
book sits on the namespace channel itself.

ONE PREDICATE. `is_archived(record)` is True exactly when `lifecycle == "archived"`. No lifecycle, an unknown one, or
something that is not a record is NOT archived: the room never hides what it cannot tell is archived. A book whose
state cannot be read shows as active.

THE TRUST RULE (kept from room #308 in spirit, now on books). Only an entry read from the HOLDING namespace's own book
may hide a book: the chain's nearest namespace above the book (`namespace_ancestors(ch)[0]`) is the holding one, and
the entry must be filed at `/children/<ch>.yobj` in the book on THAT channel, name `channel_id == ch` and
`namespace_channel ==` that channel, and (when the room knows the book's uuid) name that same `book_uuid`. A writer of some
other namespace book cannot hide a book by filing an entry for it. A namespace is hidden by its own `/lifecycle.yobj`
(read from the book on its own channel, `channel_id ==` that channel); when that is not readable, by its PARENT's
children entry under the same rule. An archived namespace hides what is below it only where the CHAIN places it
there: a book or namespace only a record places is never hidden by a prefix. When the chain was not read (the relay
door), the holding namespace is not known, so nothing is hidden.

The Archived tab is a separate read (`NamespaceService.archived`, `GET /api/archives/<a>/archived`), made only when
the tab is opened.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterable, Optional

ARCHIVED = "archived"
ACTIVE = "active"
CHILD_YTYPE = "/ytypes/namespace_child/"
LIFECYCLE_YTYPE = "/ytypes/namespace_lifecycle/"
CHILDREN_FOLDER = "/children"
LIFECYCLE_PATH = "/lifecycle.yobj"


def is_archived(record: Any) -> bool:
    """THE predicate: a `namespace_child` or `namespace_lifecycle` record is archived exactly when its `lifecycle` is
    `"archived"`."""
    return isinstance(record, dict) and record.get("lifecycle") == ARCHIVED


def _ch(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def trusted_child(states: dict, holder: Optional[int], channel: Optional[int],
                  book_uuid: Optional[str] = None) -> Optional[dict]:
    """The `children/<channel>.yobj` entry that may speak for `channel`, read from the HOLDING namespace's book
    (`holder`), or None. `states` is `{namespace channel: {"children": {path: record}, "lifecycle": record|None}}`
    as `BookService.namespace_book_states` returns it."""
    holder, channel = _ch(holder), _ch(channel)
    if holder is None or channel is None:
        return None
    rec = ((states.get(holder) or {}).get("children") or {}).get(f"{CHILDREN_FOLDER}/{channel}.yobj")
    if not isinstance(rec, dict) or rec.get("ytype") not in (None, CHILD_YTYPE):
        return None
    if _ch(rec.get("channel_id")) != channel or _ch(rec.get("namespace_channel")) != holder:
        return None
    if book_uuid and rec.get("book_uuid") != book_uuid:
        return None                      # the room knows the book: the entry must name the same one
    return rec


def trusted_lifecycle(states: dict, channel: Optional[int]) -> Optional[dict]:
    """A namespace's own `/lifecycle.yobj`, read from the book on its own channel and naming that channel."""
    channel = _ch(channel)
    if channel is None:
        return None
    rec = (states.get(channel) or {}).get("lifecycle")
    if not isinstance(rec, dict) or rec.get("ytype") not in (None, LIFECYCLE_YTYPE):
        return None
    if _ch(rec.get("channel_id")) != channel:
        return None
    return rec


def namespace_state(states: dict, channel: Optional[int], parent: Optional[int]) -> Optional[dict]:
    """The record that says whether a namespace is archived: its own `/lifecycle.yobj` first, else its parent's
    children entry for it. None when neither is readable (shown as active)."""
    return trusted_lifecycle(states, channel) or trusted_child(states, parent, channel)


def change_of(record: Any) -> dict:
    """`{archived_at, reason}` from a record's `lifecycle_change`, when that change is the archive it is in now."""
    ch = record.get("lifecycle_change") if isinstance(record, dict) else None
    if not isinstance(ch, dict) or ch.get("status") != ARCHIVED:
        return {"archived_at": None, "reason": None}
    return {"archived_at": ch.get("at"), "reason": ch.get("reason")}


def under(namespace: Optional[str], path: str) -> bool:
    """Is `namespace` the namespace `path` or one below it? `/` holds everything."""
    if path in ("", "/", None):
        return True
    if not isinstance(namespace, str):
        return False
    return namespace == path or namespace.startswith(path.rstrip("/") + "/")


class LifecycleStates:
    """The namespace books' archive state the room can read, per (archive, acting identity), cached briefly: the ONE
    cache of it (the namespace tree keeps no copy; it asks here every time it answers).

    `read(archive, channels)` is `BookService.namespace_book_states`. A read that fails gives `{}`: an unreadable
    namespace book hides nothing. `forget(archive)` drops what was read: the mailbox calls it when a reply names a
    namespace, so an archive or activate shows on the next read."""

    def __init__(self, read: Callable[[str, tuple], dict], *, identity: Optional[Callable[[str], Any]] = None,
                 ttl: float = 30.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._read = read
        self._identity = identity or (lambda archive: None)
        self._ttl = ttl
        self._clock = clock
        self._cache: dict = {}
        self._generation = 0
        self._lock = threading.Lock()

    @staticmethod
    def _ints(channels: Iterable) -> frozenset:
        return frozenset(c for c in (_ch(x) for x in channels or ()) if c)

    def states(self, archive: str, channels: Iterable = ()) -> dict:
        key = (archive, self._identity(archive))
        want = self._ints(channels)
        if not want:
            return {}
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and self._ttl > 0 and now - hit[0] < self._ttl and want <= hit[1]:
                return hit[2]
            gen = self._generation
        try:
            got = self._read(archive, tuple(sorted(want))) or {}
        except Exception:  # noqa: BLE001 — an unreadable namespace book hides nothing
            got = {}
        with self._lock:
            if self._generation == gen:
                self._cache[key] = (now, want, got)
        return got

    def forget(self, archive: Optional[str] = None) -> None:
        with self._lock:
            self._generation += 1
            if archive is None:
                self._cache.clear()
            else:
                for k in [k for k in self._cache if k[0] == archive]:
                    self._cache.pop(k, None)
