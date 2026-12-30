"""THE ONE ASKER: which books of an archive changed, for as few questions to its index as possible (the front page
plan, "Few questions to the archive").

One question covers every book (`POST /books/versions`), and its answer is kept on disk with the identity's folder, so
a page draws from here first and says when it was last checked. The rules:

- An answer stands for `every` seconds (5 minutes; 1 minute while a request waits). Asking sooner costs nothing.
- One at a time for each archive and identity: whoever comes while a question is out waits for it and shares the answer.
- After a failure the next try waits longer each time, up to an hour. Only the person's own Refresh asks sooner, once.
- A book the index could not answer for keeps what was known of it. Unknown is never turned into empty.
- An index too old for the one question is asked book by book, and only about the books it is given as `open_books`
  (decision D5). It is offered the one question again after a day.
- The one question is always about EVERY book held (`all_books`), never a caller's own list: two callers with different
  lists would ask in turns and forget each other's answers. An archive of more than 1000 books takes one question for
  each 1000, the most one may name.

Nothing here reads a key or a book's content: the state file holds book ids, versions and times.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from typing import Callable, Iterable, Optional
from urllib.parse import quote

from .session import JoinError

_LOG = logging.getLogger("readingroom.asker")

EVERY = 300                #: seconds an answer stands
EVERY_WAITING = 60         #: the same, while a request waits on the custodian
LONGEST_WAIT = 3600        #: the longest wait between tries after failures
OLD_INDEX_RETRY = 86400    #: how long an index is taken to be too old for the one question
SAVE_SEEN = 1800           #: how long the index may lag behind a save of this room before its word stands
MAX_BOOKS = 1000           #: the most books one question may name (the index's own limit)
TIMEOUT = 20.0             #: the one question covers every book, so it gets longer than a listing does
ROUND_SECONDS = 30.0       #: how long one round may go on starting questions (an older index gets one for each open book)
MAX_ID = 64                #: the longest book id the index takes: one longer would have it refuse the whole question

STATE_FILE = "front-versions.json"
STATE_V = 1

_ROUTE = "/books/versions"


class _Older(Exception):
    """This index does not have the one question."""


class _Failed(Exception):
    """The index could not be reached, or did not answer the question. The message is for the person."""


class _Refused(_Failed):
    """It was reached, and answered this one question with an error."""


PAST_KEPT = 8               #: how many earlier versions of a book are remembered


def _empty() -> dict:
    return {"v": STATE_V, "checked_at": None, "tried_at": None, "failures": 0, "next_try": 0, "error": None,
            "older_index_at": None, "index": None, "asked": [], "refused": {}, "books": {}}


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


class Asker:
    """`index_client(archive)` gives the HTTP client of the archive's index (`BookService._index_client`), and
    `all_books(archive)` the ids of every book the acting identity holds there. It must raise when it cannot read them:
    a book left out is taken for one no longer held, and what was known of it is dropped."""

    def __init__(self, join, index_client: Callable, all_books: Callable[[str], Iterable[str]],
                 clock: Callable[[], float] = time.time):
        self.join = join
        self._client = index_client
        self._books = all_books
        self._clock = clock
        self._guard = threading.Lock()
        self._locks: dict = {}         # state file -> the lock its questions are asked under
        self._rounds: dict = {}        # state file -> (how many rounds have ended, the books the last one asked about)
        self._saves: dict = {}         # state file -> this room's own saves, not in the state yet
        self._mem: dict = {}           # state file -> the state, so a disk that refuses writes never makes us ask again

    # ------------------------------------------------------------------ what is known, without asking

    def known(self, archive: str) -> dict:
        """What was last known. Never asks anything. `books[<uuid>]` is `{state, root, checked_at, changed_after,
        changed_by}`: `state` is `known`, `none` (the index has no version of it: nothing saved yet), `gone` (it had
        one, and does not now) or `elsewhere` (another index serves it). A book that is not there was never answered for.
        `changed_after` and `changed_by` are the two checks between which its version moved; None when it has not moved
        since it was first seen. `past` has the versions before, `[root, changed_by, the last check that still saw it]`. `saved_at` is there while a save of this room is not confirmed by the index.

        The `checked_at` beside `books` is when the index last answered at all: what a page says of a book comes from
        the book's own, which stays old when the index could not answer for it."""
        return self._seen(self._path(archive))

    def _seen(self, path: str) -> dict:
        kept = self._load(path)
        with self._guard:                   # both at once, or a save on its way from the one to the other is in neither
            kept, saves = self._mem.get(path, kept), list(self._saves.get(path) or ())
        state = copy.deepcopy(kept)
        for save in saves:
            self._put_save(state, *save)
        return state

    def due(self, archive: str, *, every: float = EVERY, open_books: Iterable[str] = ()) -> bool:
        """Whether `check` would ask now."""
        return self._due(self._load(self._path(archive)), _ids(self._books(archive)), _ids(open_books), every)

    # ------------------------------------------------------------------ asking

    def check(self, archive: str, *, force: bool = False, every: float = EVERY, open_books: Iterable[str] = ()) -> dict:
        """Ask if it is time to, or if `force` (the person pressed Refresh); then what is known, with `asked_now` and
        `moved`, the books whose version this call found to be another one. A caller that waited for someone else's
        question gets the answer but no `moved`: to know what to read again, compare each `root` with the one last read.
        Never raises for an index that fails: that is `error`, with everything known before still there."""
        path = self._path(archive)          # all taken once, before any wait: an identity switched meanwhile never
        books, open_books = _ids(self._books(archive)), _ids(open_books)       # gets this one's answer, nor its index
        client, refusal = None, None
        try:
            client = self._client(archive)
        except Exception as e:  # noqa: BLE001 — no index to ask: a reason to show, and no question was made
            refusal = str(e) if isinstance(e, JoinError) else f"the archive's index is not set up ({type(e).__name__})"
        with self._guard:
            lock = self._locks.setdefault(path, threading.Lock())
            before = self._rounds.get(path, (0, None))[0]
        with lock:
            state = copy.deepcopy(self._load(path))
            if self._same_index(state, client) or self._saves.get(path):
                self._keep(path, state)     # before anything is asked: the answer is judged knowing our own saves
            if client is not None and not state["failures"] and state["error"]:
                state["error"] = None       # there is an index again
                self._keep(path, state)
            rounds, tried = self._rounds.get(path, (0, frozenset()))
            if force and rounds != before and set(open_books if self._old(state) else books) <= tried:
                force = False               # someone's round ended while this one waited, answered or not: it is ours too
            moved: list = []
            asked = bool(open_books if self._old(state) else books) and (
                force or self._due(state, books, open_books, every))
            if client is None:
                asked, state["error"] = False, refusal
                self._keep(path, state)
            elif asked:
                try:
                    self._ask(client, state, books, open_books, every, force, moved)
                finally:
                    self._keep(path, state)
                    self._rounds[path] = (rounds + 1, frozenset(open_books if self._old(state) else books))
            got = {**self._seen(path), "asked_now": asked, "moved": moved}
        self._keep_saves(path)
        return got

    def note_read(self, archive: str, book: str, root: str) -> None:
        """The index was just asked about this one book by somebody who had to know it now: every page then knows it too."""
        path = self._path(archive)
        with self._guard:
            lock = self._locks.setdefault(path, threading.Lock())
        with lock:
            state = copy.deepcopy(self._load(path))
            if (state["books"].get(book) or {}).get("root") != root:
                self._learn(state, book, "known", root, [])
                self._keep(path, state)
        self._keep_saves(path)

    def note_saved(self, archive: str, book: str, root: str, from_root: Optional[str] = None) -> None:
        """This room itself just saved `root` to `book`, over `from_root` when that is known. Nothing is asked, and it
        never waits for a question that is out. The index follows the chain, so for a while its answer may still be a
        version from before: that is not a change made by someone else (`_learn`)."""
        path = self._path(archive)
        with self._guard:
            self._saves.setdefault(path, []).append((book, root, from_root, self._clock()))
        self._keep_saves(path)

    def _keep_saves(self, path: str) -> None:
        """Put the saves that wait into the state, unless a round holds it: that one does this itself when it ends."""
        with self._guard:
            lock = self._locks.setdefault(path, threading.Lock())
        while self._saves.get(path) and lock.acquire(blocking=False):
            try:
                self._keep(path, copy.deepcopy(self._load(path)))
            finally:
                lock.release()

    def _keep(self, path: str, state: dict) -> None:
        with self._guard:
            for save in self._saves.pop(path, None) or ():
                self._put_save(state, *save)
            self._mem[path] = copy.deepcopy(state)
        self._save(path, state)

    @staticmethod
    def _put_save(state: dict, book: str, root: str, from_root: Optional[str], at: float) -> None:
        was = state["books"].get(book)
        # the versions this save is known to come after; None when nothing says which: then none of them is taken for news
        over = [*(was.get("saved_over") or []), was["root"]] if was else []
        over = [*over, from_root] if from_root else over
        if (not was and not from_root) or (was and "saved_at" in was and was["saved_over"] is None):
            over = None
        state["books"][book] = {"state": "known", "root": root, "checked_at": at, "changed_after": at, "changed_by": at,
                                "past": _past(was),
                                "saved_over": over[:1] + over[1:][-20:] if over is not None else None, "saved_at": at}

    @staticmethod
    def _same_index(state: dict, client) -> bool:
        """Another index than the one last asked: how that one failed, or how old it was, says nothing of this one."""
        base = str(getattr(client, "base_url", "") or "") or None
        if not base or base == state["index"]:
            return False
        if state["index"] is not None:
            state.update(failures=0, next_try=0, older_index_at=None, error=None, checked_at=None)
        state["index"] = base
        return True

    # ------------------------------------------------------------------ the rules

    def _old(self, state: dict) -> bool:
        at = state["older_index_at"]
        return at is not None and 0 <= self._clock() - at < OLD_INDEX_RETRY

    def _due(self, state: dict, books: list, open_books: list, every: float) -> bool:
        now = self._clock()
        if state["failures"] and 0 < state["next_try"] - now <= LONGEST_WAIT:
            return False                    # further off than the longest wait: the clock was changed
        if self._old(state):
            return bool(self._stale(state, open_books, every))
        if not books:
            return False
        at = state["checked_at"]
        return at is None or not 0 <= now - at < every or not set(books) <= set(state["asked"])

    def _stale(self, state: dict, books: list, every: float) -> list:
        now = self._clock()

        def asked(b: str) -> float:         # a time still to come is a clock that was set back: it says nothing
            times = ((state["books"].get(b) or {}).get("checked_at") or 0, state["refused"].get(b) or 0)
            return max((t for t in times if t <= now), default=0)
        # the ones never asked about first, so that books the index refuses cannot keep the others from their turn
        return sorted((b for b in books if not now - asked(b) < every), key=asked)

    def _ask(self, client, state: dict, books: list, open_books: list, every: float, force: bool, moved: list) -> None:
        state["tried_at"] = self._clock()
        try:
            if not self._old(state):
                try:
                    if books:
                        self._ask_all(client, state, books, moved)
                    state["older_index_at"], state["refused"] = None, {}
                    state["asked"] = books
                    state["books"] = {b: r for b, r in state["books"].items() if b in set(books)}
                except _Older:
                    state["older_index_at"] = self._clock()
            if self._old(state):
                now = self._clock()
                recent = any(0 <= now - r["checked_at"] < 2 * EVERY for b in open_books if (r := state["books"].get(b)))
                self._ask_each(client, state, self._stale(state, open_books, 0 if force else every), recent, moved)
            state.update(checked_at=self._clock(), failures=0, next_try=0, error=None)
        except Exception as e:  # noqa: BLE001 — whatever went wrong, it is a failure that waits, never a loop
            if not isinstance(e, _Failed):
                _LOG.warning("asking the index failed: %s", type(e).__name__)
            state["failures"] = min(int(state["failures"]) + 1, 32)
            state["next_try"] = self._clock() + min(LONGEST_WAIT, every * 2 ** (state["failures"] - 1))
            state["error"] = str(e) if isinstance(e, _Failed) else f"the archive's index did not answer ({type(e).__name__})"

    def _ask_all(self, client, state: dict, books: list, moved: list) -> None:
        for i in range(0, len(books), MAX_BOOKS):
            part = books[i:i + MAX_BOOKS]
            r = self._send(client, "POST", _ROUTE, json={"books": part})
            answer = _json(r)
            # the index's own words for "I have no such route": a page some other host puts in front is not that
            # (`error` is what an older network door in front of a friend's index says)
            if (r.status_code, answer.get("detail")) in ((404, "Not Found"), (405, "Method Not Allowed")) or (
                    r.status_code == 404 and answer.get("error") == "not through this door"):
                raise _Older()
            versions, unknown, elsewhere, unread = (answer.get(k) for k in ("versions", "unknown", "misdirected", "unread"))
            if r.status_code != 200 or not isinstance(versions, dict) or not isinstance(unknown, list) \
                    or not isinstance(elsewhere, dict) or not isinstance(unread, list):
                raise _Refused(f"the archive's index did not answer the question ({r.status_code})")
            none = {b for b in unknown if isinstance(b, str)}
            for b in part:                  # only what was asked, and a book it did not answer for keeps what was known
                if isinstance(versions.get(b), str) and versions[b]:
                    self._learn(state, b, "known", versions[b], moved)
                elif b in elsewhere:
                    self._learn(state, b, "elsewhere", None, moved)
                elif b in none:
                    self._learn(state, b, "none", None, moved)

    def _ask_each(self, client, state: dict, books: list, recent: bool, moved: list) -> None:
        """One question for each. A book refused is that book's trouble; two in a row end the
        round, and are the index's when it answered nothing; so is one, when nothing here was answered lately (`recent`)."""
        start, answered, refused, last = time.monotonic(), 0, 0, None
        for b in books:
            if time.monotonic() - start > ROUND_SECONDS:
                break                       # the rest are still unknown or old, and are asked next time
            try:
                self._ask_one(client, state, b, moved)
                answered, refused = answered + 1, 0
                state["refused"].pop(b, None)
            except _Refused as e:
                state["refused"][b] = self._clock()     # asked, and not again until it is its turn
                refused, last = refused + 1, e
                if refused == 2:
                    break
        if last is not None and not answered and (refused == 2 or not recent):
            raise last

    def _ask_one(self, client, state: dict, book: str, moved: list) -> None:
        r = self._send(client, "GET", f"/books/{quote(book, safe='')}/root_kuri")
        answer = _json(r)
        root = answer.get("root_kuri") if r.status_code == 200 else None
        if isinstance(root, str) and root:
            self._learn(state, book, "known", root, moved)
        elif r.status_code == 404 and answer.get("detail") == "unknown book":
            self._learn(state, book, "none", None, moved)
        elif r.status_code == 421:
            self._learn(state, book, "elsewhere", None, moved)
        else:
            raise _Refused(f"the archive's index did not answer the question ({r.status_code})")

    @staticmethod
    def _send(client, method: str, path: str, **kw):
        import httpx
        if type(client) is httpx.Client:
            kw["timeout"] = TIMEOUT
        try:
            return client.request(method, path, **kw)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError) as e:       # RuntimeError: closed under us
            raise _Failed(f"the archive's index could not be reached ({type(e).__name__})") from e

    def _learn(self, state: dict, book: str, kind: str, root: Optional[str], moved: list) -> None:
        now, was = self._clock(), state["books"].get(book)
        if was and "saved_at" in was and root != was["root"] and kind in ("known", "none"):
            # our own save: until the index shows it, a version it was saved over (or none) is the index being behind.
            # So is any version when nothing told us what it was saved over
            behind = was["saved_over"] is None or root is None or root in was["saved_over"]
            if behind and 0 <= now - was["saved_at"] < SAVE_SEEN:
                was["checked_at"] = now
                return
        if kind == "none" and was and was["state"] in ("known", "gone"):
            kind = "gone"                   # it had a version: an index that lost it does not make the book empty
        rec = {"state": kind, "root": root, "checked_at": now, "changed_after": None, "changed_by": None}
        if was:
            if (was["state"], was["root"]) == (kind, root):
                rec.update(changed_after=was["changed_after"], changed_by=was["changed_by"], past=was.get("past") or [])
            else:
                rec.update(changed_after=was["checked_at"], changed_by=now, past=_past(was))
        if not was or (was["state"], was["root"]) != (kind, root):
            moved.append(book)
        state["books"][book] = rec

    # ------------------------------------------------------------------ the state file

    def _path(self, archive: str) -> str:
        return os.path.join(self.join.workspace(archive), STATE_FILE)

    def _load(self, path: str) -> dict:
        got = self._mem.get(path)
        if got is None:
            try:
                with open(path, encoding="utf-8") as f:
                    got = _checked(json.load(f))
            except (OSError, ValueError):
                got = _empty()              # not there, or damaged: nothing is known, and the next check asks once
            got = self._mem.setdefault(path, got)       # a round may have ended meanwhile: its state is the later one
        return got

    def _save(self, path: str, state: dict) -> None:
        from content.keyring import atomic_write_text
        try:
            atomic_write_text(path, json.dumps(state, indent=1), mode=0o600)
        except OSError as e:
            _LOG.warning("what the index said could not be kept on disk: %s", type(e).__name__)


def _past(was: Optional[dict]) -> list:
    """The versions a book had, with the one it has now moved from."""
    if not was or not was["root"] or "saved_at" in was:
        return (was or {}).get("past") or []
    return [*(was.get("past") or []), [was["root"], was["changed_by"], was["checked_at"]]][-PAST_KEPT:]


def _ids(books: Iterable[str]) -> list:
    return sorted({b for b in books if isinstance(b, str) and 0 < len(b) <= MAX_ID})


def _json(r) -> dict:
    try:
        got = r.json()
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _checked(got) -> dict:
    """A state file as this module writes it, or nothing known: a half-right file is not guessed at."""
    if not isinstance(got, dict) or got.get("v") != STATE_V:
        return _empty()
    out = {**_empty(), **got}
    ok = (isinstance(out["books"], dict) and isinstance(out["asked"], list) and isinstance(out["refused"], dict)
          and all(_number(t) for t in out["refused"].values())
          and all(isinstance(b, str) for b in out["asked"]) and type(out["failures"]) is int and _number(out["next_try"])
          and all(out[k] is None or _number(out[k]) for k in ("checked_at", "tried_at", "older_index_at"))
          and all(isinstance(r, dict) and {"state", "root", "checked_at", "changed_after", "changed_by"} <= set(r)
                  and all(r[k] is None or _number(r[k]) for k in ("changed_after", "changed_by")) and _number(r["checked_at"])
                  and isinstance(r.get("past", []), list)
                  and all(isinstance(p, list) and len(p) == 3 and _number(p[2]) for p in r.get("past", []))
                  and ("saved_at" not in r or (_number(r["saved_at"]) and isinstance(r.get("saved_over"), (list, type(None)))))
                  for r in out["books"].values()))
    return out if ok else _empty()
