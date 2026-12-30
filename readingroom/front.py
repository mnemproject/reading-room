"""THE FRONT PAGE'S ONE LOCAL ANSWER (docs/plans/2026/12/29/front-page/plan-v1.md).

`view(archive)` is everything the page shows, for the whole archive, from this computer alone: it asks the index, the
relay and the chain NOTHING. `check(archive)` asks the one question (`readingroom.asker`) when it is time to, and reads
again only a book that answer says has changed:

- the person's own (principal) book: their custodian's replies and keys, the whoami, the services, the stars;
- a namespace's own book: what is archived in it;
- a request book, while an ask of theirs is open: that ask's status.

Who is seated where is read the first time, on Refresh, when new mail may have changed it, and after a day.

What was read is kept beside the identity (`front-facts.json`, `front-folders/`), with when. WHAT COULD NOT BE READ KEEPS
WHAT WAS KNOWN, and the answer says so: a failed read is never shown as "none", and a book whose place could not be read
is in `loose` with those words, never under a claim about its seats. Each part that failed has its own `retry`: it is
tried again later and later, stays named until it is read, and never holds another part back.

The tree itself is `NamespaceService`'s, given the kept answers instead of live ones, so the two pages cannot disagree
about where a book is.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from . import archivist, my_seats, your_folder
from .asker import EVERY, EVERY_WAITING, LONGEST_WAIT, Asker
from .lifecycle import CHILDREN_FOLDER, LIFECYCLE_PATH
from .namespaces import SOURCE_CHAIN, UNSORTED, NamespaceService, _is_code, may_of, normalize, requestable, unnamed
from .session import JoinError

_LOG = logging.getLogger("readingroom.front")

FACTS_FILE = "front-facts.json"
FOLDERS_DIR = "front-folders"
FACTS_V = 1
TRIES = 10                 #: after so many failed tries, a part is tried once a day, or when its book changes
SEATS_STAND = 86400        #: seconds the seats read from the chain stand
FOLDERS_KEPT = 3000        #: how many folder pages are kept on disk, the newest

CAME_AFTER = "it came after the folders were last read"
SETTLED = frozenset({"closed", "done", "rejected", "failed", "answered"})


def _came_after(b: dict, facts: dict) -> bool:
    """This book only waits for the next look. Not when the last look failed and an older answer stands: that one was tried."""
    return b.get("why") == CAME_AFTER and (facts["chain"] or {}).get("unread_again") is None


# ---------------------------------------------------------------- what the readers are given instead of the live services

class _Quiet:
    """The book service, except that nothing is read over the network for `holdings`: the whoami the vault keeps is the
    one last read (`live` puts it there)."""

    def __init__(self, real: Any):
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def live_whoami(self, archive: str) -> None:
        return None

    def holdings(self, archive: str) -> dict:
        return type(self._real).holdings(self, archive)


class _Live(_Quiet):
    """The same, for the round that found the person's own book changed: the whoami is read once, `whoami_read` says
    whether it was, and `head` answers from the question already asked instead of asking twice more."""

    def __init__(self, real: Any, known: dict):
        super().__init__(real)
        self._known = known
        self.whoami_read, self.whoami = False, None

    def live_whoami(self, archive: str) -> Optional[tuple]:
        got = self._real.live_whoami(archive)
        self.whoami_read, self.whoami = got is not None, got
        return got

    def head(self, archive: str, book: str) -> dict:
        rec = self._known["books"].get(book) or {}
        return {"book": book, "root_kuri": rec["root"]} if rec.get("state") == "known" else {"book": book}


class _Watched:
    """The browse service, remembering that a listing failed: several of its callers take a failed one for an empty one."""

    def __init__(self, real: Any):
        self._real = real
        self.failed: list = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def _noted(self, fn: Callable, *a: Any, **k: Any) -> Any:
        try:
            return fn(*a, **k)
        except JoinError as e:
            self.failed.append(str(e))
            raise

    def list_folder(self, *a: Any, **k: Any) -> dict:
        return self._noted(self._real.list_folder, *a, **k)

    def list_all(self, *a: Any, **k: Any) -> list:
        return self._noted(self._real.list_all, *a, **k)


class _Noting:
    """A chain reader, remembering each question it did not answer: the tree goes on without them, and does not say."""

    def __init__(self, real: Any, missed: list):
        self._real, self._missed = real, missed

    def __getattr__(self, name: str) -> Any:
        got = getattr(self._real, name)
        if not callable(got) or name == "close":
            return got

        def ask(*a: Any, **k: Any) -> Any:
            try:
                return got(*a, **k)
            except Exception:
                self._missed.append((name, *a))
                raise
        return ask


class _KeptTree(NamespaceService):
    """The namespace tree over what was kept. With `ask`, the chain is read once: `chain` is the new answer, `missed` the
    questions it did not answer, and `given` whether there was a reader at all."""

    def __init__(self, *a: Any, facts: dict, ask: bool = False, mine: Optional[Callable] = None, **k: Any):
        super().__init__(*a, ttl=3600, **k)     # one object answers one request, so its tree is built once
        self.chain, self._ask, self._mine = facts.get("chain"), ask, mine
        self.missed: list = []
        self.given = False

    def _read_chain(self, archive: str, channels: list, namespaces_also: tuple = (), told: tuple = (),
                    address: Optional[str] = None) -> tuple:
        if self._ask:
            self._ask, door = False, self._chain

            def noting(archive: str) -> tuple:
                reader, why = door(archive)
                self.given = reader is not None
                return (_Noting(reader, self.missed) if self.given else None), why
            self._chain = noting if door is not None else None
            got = self._from_relay(archive, channels, namespaces_also, told, address)
            if got is None:
                got = super()._read_chain(archive, channels, namespaces_also, told, address)
            got = _pack(got, address)
            self.chain = _merged(self.chain, got, self.missed)
        kept = self.chain
        if kept is None or kept["address"] != address:
            why = "who can open what has not been read yet"
            return {}, {}, why, {}, set(), set(), {"known": False, "why": why, "books": {}, "only": set()}
        got = _unpack(kept)
        if got[2] is None:                      # a book that came since then: not looked at, which is not "in no folder"
            for ch in channels:
                if ch not in got[0] and ch not in got[1]:
                    got[1][ch] = CAME_AFTER
        return got


    def _from_relay(self, archive: str, channels: list, also: tuple, told: tuple, address: Optional[str]) -> Optional[tuple]:
        """The relay's one answer, or None when it has none to give (`my_seats`)."""
        if self._mine is None or not address:
            return None
        try:
            got = self._mine(archive)
        except my_seats.NotNow as e:
            self.given = True                   # it can be asked: tried again soon, not after a day
            return {}, {}, str(e), {}, set(), set(), {"known": False, "why": str(e), "books": {}, "only": set()}
        if got is None:
            return None
        if got["address"] != address:
            self.given, why = True, "the room began to act as someone else meanwhile"
            return {}, {}, why, {}, set(), set(), {"known": False, "why": why, "books": {}, "only": set()}
        self.given = True
        return my_seats.as_read(got, channels, also, told)


def _pack(got: tuple, address: Optional[str]) -> dict:
    anc, failed, note, members, spaces, ended, seated = got
    return {"address": address, "anc": {str(c): list(a) for c, a in anc.items()},
            "failed": {str(c): w for c, w in failed.items()}, "note": note,
            "members": {str(c): {k: sorted(v) for k, v in m.items()} for c, m in members.items()},
            "namespaces": sorted(spaces), "ended": sorted(ended),
            "seated": {"known": seated["known"], "why": seated["why"], "only": sorted(seated["only"]),
                       "books": {str(c): u for c, u in seated["books"].items()}}}


def _unpack(k: dict) -> tuple:
    s = k["seated"]
    return ({int(c): list(a) for c, a in k["anc"].items()}, {int(c): w for c, w in k["failed"].items()}, k["note"],
            {int(c): {x: set(v) for x, v in m.items()} for c, m in k["members"].items()}, set(k["namespaces"]),
            set(k["ended"]), {"known": s["known"], "why": s["why"], "only": set(s["only"]),
                              "books": {int(c): u for c, u in s["books"].items()}})


def _merged(old: Optional[dict], new: dict, missed: Iterable = ()) -> dict:
    """`new`, with what it could not read taken from `old`. `unread_again` says that something was. `missed` are the
    questions the chain did not answer."""
    if old is None or old["address"] != new["address"]:
        return new
    if new["note"] is not None:                 # the chain was not read at all: everything known before stands
        return {**old, "unread_again": new["note"]} if old["note"] is None else new
    out = copy.deepcopy(new)
    kept = False
    unplaced = {str(m[1]) for m in missed if m[0] == "namespace_ancestors"}
    missed = list(missed)
    # the folders the list of seats alone told of are not gone because it, or anything after it, was not answered this time
    if not out["seated"]["known"] and (old["seated"]["known"] or missed):
        unplaced |= set(old["anc"])
        out["seated"].update(books={**old["seated"]["books"], **out["seated"]["books"]},
                             only=sorted({*old["seated"]["only"], *out["seated"]["only"]}))
        kept = bool(missed)                     # a list that is only cut short says so itself (`seated.why`)
    spaces = set(out["namespaces"])
    for ch in unplaced:
        if ch in old["anc"] and ch not in out["anc"] and int(ch) not in out["ended"]:
            out["anc"][ch] = old["anc"][ch]
            out["failed"].pop(ch, None)
            if int(ch) in old["namespaces"]:
                spaces.add(int(ch))
            kept = True
    for ch in (m[1] for m in missed if m[0] == "is_namespace"):
        if ch in old["namespaces"] and str(ch) in out["anc"] and ch not in out["ended"]:
            spaces.add(ch)
            kept = True
    out["namespaces"] = sorted(spaces)
    for ch in {*out["anc"], *(str(c) for a in out["anc"].values() for c in a)}:
        if ch not in out["members"] and ch in old["members"]:
            out["members"][ch] = old["members"][ch]
            kept = True
    if kept:
        out["unread_again"] = "the chain did not answer for some of them"
    return out


# ---------------------------------------------------------------- the service

def _no_facts() -> dict:
    """`roots`: the version of the person's own book each part of it was read at. `states`: `{namespace book: {root,
    channel, state}}`. `asks`: `{uuid: {status, response, result, book, root}}`. `replies`: the messages known when the
    seats were last read. `retry`: `{part: {n, at, why, mark}}`, what failed at `mark` and when it is tried again. `read_of`: when the index gave
    the answer that was last read through; another page's question may have brought a newer one."""
    return {"v": FACTS_V, "chain": None, "chain_tried": None, "chain_at": None, "states": {}, "services": None,
            "stars": None, "roots": {}, "asks": {}, "replies": [], "retry": {}, "read_of": None}


def _number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _facts_of(got: Any) -> dict:
    """The facts file as this module writes it, or nothing known: a half-right file is not guessed at."""
    def dicts(x: Any, **want: Any) -> bool:
        return isinstance(x, dict) and all(isinstance(v, dict) and all(ok(v.get(k)) for k, ok in want.items())
                                           for v in x.values())

    def text(x: Any) -> bool:
        return isinstance(x, str)
    try:
        ok = (got["v"] == FACTS_V and set(got) == set(_no_facts())
              and all(got[k] is None or _number(got[k]) for k in ("chain_tried", "chain_at", "read_of"))
              and dicts(got["states"], root=text, channel=lambda c: type(c) is int, state=lambda x: (
                  isinstance(x, dict) and isinstance(x.get("children"), dict)
                  and isinstance(x.get("lifecycle"), (dict, type(None)))))
              and (got["services"] is None or (isinstance(got["services"], list)
                                               and all(isinstance(x, dict) for x in got["services"])))
              and (got["stars"] is None or (isinstance(got["stars"], list) and all(type(c) is int for c in got["stars"])))
              and isinstance(got["roots"], dict) and dicts(got["asks"])
              and isinstance(got["replies"], list) and all(text(k) for k in got["replies"])
              and dicts(got["retry"], n=lambda n: type(n) is int, at=_number, why=text)
              and all("mark" in r for r in got["retry"].values()))
        if got["chain"] is not None:
            _unpack(got["chain"])
            ok = ok and "address" in got["chain"] and all({"actants", "listeners"} <= set(m) for m in got["chain"]["members"].values())
    except (KeyError, ValueError, TypeError, AttributeError):
        ok = False
    return got if ok else _no_facts()


class FrontService:
    """`namespaces` is the room's own `NamespaceService` (its readers are used, never its answers), `browse` and `books`
    the room's services, `room()` its `RoomService` (the stars) or None."""

    def __init__(self, books: Any, browse: Any, namespaces: NamespaceService, *, room: Optional[Callable] = None,
                 asker: Optional[Asker] = None, mine: Optional[Callable] = None, clock: Callable[[], float] = time.time):
        self.books, self.browse, self._ns = books, browse, namespaces
        self.join = books.join
        self._room = room or (lambda: None)
        self._mine = mine or (lambda archive: my_seats.ask(books, archive))
        self._clock = clock
        self.asker = asker or Asker(books.join, books._index_client, self._all_books, clock)
        self._guard = threading.Lock()
        self._locks: dict = {}
        self._forced: dict = {}        # facts file -> how many Refreshes have ended
        self._mem: dict = {}

    # ---------------------------------------------------------------- the page's two questions

    def view(self, archive: str) -> dict:
        """Everything the page shows, from this computer. Asks nothing over the network."""
        return self._view(archive, self._facts(archive), self.asker.known(archive))

    def check(self, archive: str, *, force: bool = False, place: Optional[str] = None) -> dict:
        """Ask if it is time to (or `force`, the person's Refresh), read again what changed, and answer the view, with
        `asked_now` and `news` (what the custodian's new mail did). One round at a time for each archive and identity."""
        if (self.join.join_response(archive) or {}).get("status") != "accepted":
            # still joining: a try now could only fail, and its waiting time would outlast the join
            return {**self.view(archive), "asked_now": False, "news": []}
        path = self._path(archive)
        with self._guard:
            lock = self._locks.setdefault(path, threading.Lock())
            before = self._forced.get(path, 0)
        with lock:
            force = force and self._forced.get(path, 0) == before     # a Refresh that ended while we waited is ours too
            facts = copy.deepcopy(self._facts(archive))
            known = self.asker.check(archive, force=force, every=self._every(archive, facts),
                                     open_books=self._open_books(archive, facts, place))
            news: list = []
            if self._time_to_read(facts, known, force):
                try:
                    news = self._read_again(archive, facts, known, force)
                finally:
                    facts["read_of"] = known["checked_at"]
                    self._keep(path, facts)
            if force:
                self._forced[path] = self._forced.get(path, 0) + 1
            return {**self._view(archive, facts, known), "asked_now": known["asked_now"], "news": news}

    # ---------------------------------------------------------------- which books are asked about

    def _coords(self, archive: str) -> dict:
        got = self.join._read(archive, "books.json") or {}
        return {u: i for u, i in got.items() if isinstance(i, dict)}

    def _all_books(self, archive: str) -> list:
        return sorted({*self._coords(archive), *self.books._request_lanes_held(archive)})

    def _principal(self, archive: str) -> Optional[str]:
        return (self.books.principal_book(archive) or {}).get("book")

    def _open_books(self, archive: str, facts: dict, place: Optional[str]) -> list:
        """For an index too old for the one question: the books of the open place, and the ones that bring news."""
        out = {self._principal(archive)}
        if self._open_asks(archive, facts):
            out |= set(self.books._request_lanes_held(archive))
        if place and place != "/":
            node = self._tree(archive, facts)._tree(archive)["nodes"].get(normalize(place)) or {}
            out |= {b.get("uuid") for b in node.get("books") or []}
        return sorted(b for b in out if b)

    def _every(self, archive: str, facts: dict) -> int:
        return EVERY_WAITING if self._open_asks(archive, facts) else EVERY

    # ---------------------------------------------------------------- reading again what changed

    def _time_to_read(self, facts: dict, known: dict, force: bool) -> bool:
        return (force or known["asked_now"] or facts["read_of"] != known["checked_at"] or any(not self._waits(facts, part, r["mark"]) for part, r in facts["retry"].items())
                or (facts["chain"] is None and "seats" not in facts["retry"]))

    def _waits(self, facts: dict, part: str, mark: Any, force: bool = False) -> bool:
        """Whether `part` failed at this same `mark` and it is not its turn yet. Another mark is news, and never waits."""
        was = facts["retry"].get(part)
        return bool(was) and not force and was["mark"] == mark and 0 < was["at"] - self._clock() <= SEATS_STAND

    def _failed(self, facts: dict, part: str, why: str, mark: Any, first: float = EVERY) -> None:
        was = facts["retry"].get(part)
        n = was["n"] + 1 if was and was["mark"] == mark else 1
        wait = min(LONGEST_WAIT, first * 2 ** (n - 1)) if n < TRIES else SEATS_STAND
        facts["retry"][part] = {"n": min(n, TRIES), "at": self._clock() + wait, "why": why, "mark": mark}

    def _read_part(self, facts: dict, part: str, what: str, mark: Any, force: bool, fn: Callable) -> bool:
        """Run `fn` unless `part` waits its turn. It answers None when everything was read; else the words for what was
        not, or "" when there is only more to do. True when it is done."""
        if self._waits(facts, part, mark, force):
            return False
        try:
            why = fn()
        except Exception as e:  # noqa: BLE001 — one part that cannot be read never costs the others
            _LOG.warning("front page: %s could not be read: %s", what, type(e).__name__)
            why = f"{what} could not be read"
        if why is None:
            facts["retry"].pop(part, None)
            return True
        self._failed(facts, part, why, mark)
        return False

    def _read_again(self, archive: str, facts: dict, known: dict, force: bool) -> list:
        """Only what the one question says has changed, and what failed before and has its turn."""
        news: list = []
        own = self._principal(archive)
        root = _settled(known, own)
        # another reader of the mailbox may know a newer version than this round does, when the round could not say this book's
        walked = (self._mail_state(archive) or {}).get("walked_root")
        said_now = (known["books"].get(own) or {}).get("checked_at") == known["checked_at"]
        mail_again = walked != root if said_now else not walked
        for part, what, fn in (("mail", "your messages", lambda: self._read_mail(archive, facts, known, news)),
                               ("record", "your own record", lambda: self._read_record(archive)),
                               ("services", "your services", lambda: self._read_services(archive, facts)),
                               ("stars", "your stars", lambda: self._read_stars(archive, facts))):
            if root and (facts["roots"].get(part) != root or part in facts["retry"]
                         or (part == "mail" and mail_again)):
                if self._read_part(facts, part, what, root, force, fn):
                    facts["roots"][part] = root
        self._read_seats(archive, facts, force)
        for name, fn2 in (("states", self._read_states), ("asks", self._read_asks)):
            try:
                fn2(archive, facts, known, force)
                facts["retry"].pop(name, None)
            except Exception as e:  # noqa: BLE001 — as above
                _LOG.warning("front page: %s could not be read: %s", name, type(e).__name__)
                self._failed(facts, name, {"states": "what is archived", "asks": "your requests"}[name] + " could not be read", None)
        return news

    def _read_mail(self, archive: str, facts: dict, known: dict, news: list) -> Optional[str]:
        from .mailbox import MailboxService
        live, watched = _Live(self.books, known), _Watched(self.browse)
        got = MailboxService(live, watched, on_namespace_reply=self._ns.forget).apply(archive, collect=self.browse.collect_keys)
        news += got.get("effects") or []
        keys = got.get("collected") or {}
        if not keys and "mail" in facts["retry"]:       # the mailbox collects when its book moves; a failed one is ours to repeat
            keys = self.browse.collect_keys(archive)
            if keys.get("collected"):
                news.append({"kind": "keys_collected", "books": list(keys["collected"])})
        if watched.failed or any(m.get("kind") == "unreadable" for m in self._mail(archive)):
            return "some of your messages could not be read"
        if keys.get("error") or keys.get("retry") or any(str(w).startswith("could not read") for w in (keys.get("errors") or {}).values()):
            return "some of the keys sent to you could not be read"
        return "" if keys.get("unchecked") else None    # more held keys to compare: the next round does some

    def _read_record(self, archive: str) -> Optional[str]:
        live = _Live(self.books, {"books": {}})
        live.holdings(archive)                  # this keeps the whoami in the vault, where the view reads it
        if not live.whoami_read:
            return "your own record could not be read" if self._has_whoami(archive) else None
        from content import operator_vault as ov
        root, ident = self.books._vault_identity(archive)
        kept, stamp = ov.read_whoami(root, archive, ident) if ident else live.whoami[:1] + (None,)
        # the vault keeps it only when the index says that it is the latest (vault_copy.py)
        return None if kept == live.whoami[0] or (stamp or {}).get("principal_root") == live.whoami[1] else \
            "your own record changed, and which version is the latest could not be read"

    def _read_services(self, archive: str, facts: dict) -> Optional[str]:
        from .mailbox import MailboxService
        code = frozenset(b["uuid"] for b in NamespaceService._flat_books(_Quiet(self.books).holdings(archive)) if _is_code(b))
        watched, unread = _Watched(self.browse), []
        services = MailboxService(self.books, watched).delivered_services(archive, code, unread) if code else []
        old = {s.get("path"): s for s in facts["services"] or []}
        if not watched.failed:                  # one copy that never opens does not hide the others
            facts["services"] = services + [old[p] for p in unread if p in old]
        return "your services could not be read" if watched.failed or unread else None

    def _read_stars(self, archive: str, facts: dict) -> Optional[str]:
        room = self._room()
        if room is None:
            return None
        stars = room.starred_channels(archive)
        if stars is None:
            return "your stars could not be read"
        facts["stars"] = sorted(stars)
        return None

    def _has_whoami(self, archive: str) -> bool:
        """Whether there is a record to read: before the custodian files the first one there is none, and that is no
        fault. A list that cannot be read raises, and is one."""
        top = self.browse.list_folder(archive, self._principal(archive), "/", limit=1000)
        return any("/" + str(e.get("path") or "").strip("/") == "/whoami.yobj" for e in top["entries"])

    def _read_seats(self, archive: str, facts: dict, force: bool) -> None:
        """The first time, on Refresh, after a day, for a book that came since, and when there is a message that was not there the last time, whoever
        read it first (the inbox processor and the old home read the same mailbox)."""
        replies = sorted({str(m["kuri"]) for m in self._mail(archive) if m.get("kuri")})
        at = facts["chain_tried"]
        due = at is None or not 0 <= self._clock() - at < SEATS_STAND or not set(replies) <= set(facts["replies"])
        if not (force or due or "seats" in facts["retry"]) and not any(
                _came_after(b, facts) for b in self._tree(archive, facts)._tree(archive)["unread"]):
            return

        def read() -> Optional[str]:
            tree = self._tree(archive, facts, ask=True)
            tree._tree(archive)
            facts["chain"], facts["replies"] = tree.chain, replies
            if tree.missed or (tree.chain["note"] is not None or tree.chain.get("unread_again") is not None) and (
                    tree.given or self.books.chain_door(archive).get("chain_door") == "rpc"):
                return "who can open what could not be read"
            facts["chain_tried"] = self._clock()        # read, or this way to the chain cannot say (the relay)
            if tree.chain["note"] is None and tree.chain.get("unread_again") is None:
                facts["chain_at"] = self._clock()
            return None
        self._read_part(facts, "seats", "who can open what", hashlib.sha256(json.dumps(replies).encode()).hexdigest(), force, read)

    def _state_books(self, archive: str, spaces: Iterable) -> dict:
        """`{namespace channel: its own book}` for the ones this room can open: the first by id, where two claim one."""
        held, out = self.books._held(archive), {}
        for uuid, info in sorted(self._coords(archive).items()):
            ch = int(info["channel"]) if str(info.get("channel") or "").isdigit() else None
            if ch in spaces and uuid in held:
                out.setdefault(ch, uuid)
        return out

    def _read_states(self, archive: str, facts: dict, known: dict, force: bool) -> None:
        """What is archived, from each namespace's own book that changed since it was last read."""
        spaces = set(self._tree(archive, facts)._tree(archive).get("ns_channels") or ())
        books, row = self._state_books(archive, spaces), 0
        for part in [p for p in facts["retry"] if p.startswith("states:") and p[7:] not in books.values()]:
            facts["retry"].pop(part)
        for ch, uuid in books.items():
            part, root = "states:" + uuid, _settled(known, uuid)
            if not root or (facts["states"].get(uuid) or {}).get("root") == root:
                if root:
                    facts["retry"].pop(part, None)
                continue
            if self._waits(facts, part, root, force) or row >= 3:       # three in a row: the rest would fail the same way
                continue

            def read(ch: int = ch, uuid: str = uuid, root: str = root) -> Optional[str]:
                was = facts["states"].get(uuid) or {"root": "", "state": {}}
                state, whole = self._namespace_state(archive, uuid, was["state"])
                if whole or state["children"] or state["lifecycle"]:
                    facts["states"][uuid] = {"root": root if whole else was["root"] if state == was["state"] else "",
                                             "channel": ch, "state": state}
                return None if whole else "what is archived could not be read"
            row = 0 if self._read_part(facts, part, "what is archived", root, force, read) else row + 1

    def _namespace_state(self, archive: str, uuid: str, was: dict) -> tuple:
        """`(state, all of it was read)`: what `BookService.namespace_book_states` reads. It leaves out a record it could
        not fetch, and an archived book would show as active for it: here that record is the one known before."""
        paths: dict = {}
        for folder in (CHILDREN_FOLDER, "/"):
            for e in self.browse.list_all(archive, uuid, folder):
                p = "/" + str(e.get("path") or "").strip("/")
                child = p.endswith(".yobj") and p.startswith(CHILDREN_FOLDER + "/") and p.count("/") == 2
                if not e.get("is_folder") and e.get("kuri") and (child if folder != "/" else p == LIFECYCLE_PATH):
                    paths[p] = e["kuri"]
        recs = self.browse.read_records(archive, uuid, sorted(set(paths.values())))["records"] if paths else {}
        old = {**(was.get("children") or {}), LIFECYCLE_PATH: was.get("lifecycle")}
        got = {p: recs[k] if k in recs else old.get(p) for p, k in paths.items()}
        got = {p: r for p, r in got.items() if isinstance(r, dict)}
        return ({"lifecycle": got.pop(LIFECYCLE_PATH, None), "children": got, "book": uuid},
                all(k in recs for k in paths.values()))

    def _read_asks(self, archive: str, facts: dict, known: dict, force: bool) -> None:
        """The status of the asks still open, from a request book that changed. One still on its way to the chain is not
        looked for. An old one that does not say which book it is in is looked for in each, and is unread only when none
        has it."""
        opened = [a for a in self._open_asks(archive, facts) if a.get("path") and a.get("uuid") and a.get("anchor") != "pending"]
        lanes, tried, found = self.books._request_lanes_held(archive), {}, set()
        for part in [p for p in facts["retry"] if p.startswith("asks:") and p[5:] not in lanes]:
            facts["retry"].pop(part)
        for book, channel in lanes.items():
            root, part = _settled(known, book), "asks:" + book
            if not root or channel is None:
                continue
            asks = []
            for a in opened:
                was = facts["asks"].get(a["uuid"]) or {}
                if (a.get("book") or was.get("book")) in (None, book) and was.get("root") != root:
                    asks.append({k: v for k, v in a.items() if k != "status_source"})
            mark = [root, sorted(str(a["uuid"]) for a in asks)]
            if not asks:
                facts["retry"].pop(part, None)
            elif not self._waits(facts, part, mark, force):
                self.books._read_asks(archive, book, int(channel), asks)
                for a in asks:
                    if a.get("status_source") == "live":
                        found.add(a["uuid"])
                        facts["asks"][a["uuid"]] = {**{k: a.get(k) for k in ("status", "response", "result")},
                                                    "book": book, "root": root}
                tried[part] = mark
        for part, mark in tried.items():
            if set(mark[1]) <= found:
                facts["retry"].pop(part, None)
            else:           # one just filed may not be in the version the index shows: not a fault the first time
                self._failed(facts, part, "one of your requests could not be read" if facts["retry"].get(part) else "", mark,
                             first=EVERY_WAITING)

    # ---------------------------------------------------------------- the asks and the mail, from this computer

    def _asks(self, archive: str, facts: dict) -> list:
        """The asks this identity filed, newest first, each with the last status known: the one read from the request
        book, else the custodian's reply; `anchoring` while it is on its way. None known is `status: None`, never
        "pending"."""
        replies: dict = {}
        for m in self._mail(archive):
            if m.get("kind") == "response" and m.get("request_uuid"):
                replies.setdefault(m["request_uuid"], m)
        out = []
        for e in self.books._filed_log(archive):
            got = facts["asks"].get(e.get("uuid")) or {}
            reply = replies.get(e.get("uuid")) or {}
            status = got.get("status") if isinstance(got.get("status"), str) else None
            if status not in SETTLED and isinstance(reply.get("status"), str) and reply["status"]:
                status = reply["status"]
            if status is None and e.get("anchor") == "pending":
                status = "anchoring"            # on its way to the chain: this room itself knows that
            result = got.get("result") if isinstance(got.get("result"), dict) else {}
            out.append({**{k: e.get(k) for k in ("uuid", "kind", "target", "label", "description", "filed_at", "path",
                                                 "book", "channel", "anchor")},
                        "status": status, "settled": status in SETTLED,
                        "response": got.get("response"), "host": result.get("host"),
                        "answer": {k: reply.get(k) for k in ("lane", "kuri", "path", "preview", "at")} if reply else None})
        return sorted(out, key=lambda a: str(a.get("filed_at") or ""), reverse=True)

    def _open_asks(self, archive: str, facts: dict) -> list:
        return [a for a in self._asks(archive, facts) if not a["settled"]]

    def _mail_state(self, archive: str) -> Optional[dict]:
        """The mailbox as the room last read it, or None when there is none or it is damaged: then it is read again."""
        from .mailbox import mail_state_ok
        try:
            with open(os.path.join(self.join.workspace(archive), "mailbox-state.json"), encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            return None
        return state if mail_state_ok(state) else None

    def _mail(self, archive: str) -> list:
        """The person's messages as the room last read them, newest first, each with `read`."""
        from .mailbox import _seen_key
        state = self._mail_state(archive) or {}
        cache, seen = state.get("cache") or {}, set(state.get("seen") or [])
        out = [{**m, "read": _seen_key(m.get("lane"), m.get("uuid")) in seen}
               for m in (cache.get(e.get("kuri")) for e in state.get("listing") or []) if m]
        return sorted(out, key=lambda m: (str(m.get("at") or ""), str(m.get("path") or "")), reverse=True)

    def _unsaved(self, archive: str) -> dict:
        """`{book: [{path, kind}]}`: what is staged on this computer and not pushed yet."""
        out: dict = {}
        base = os.path.join(self.join.workspace(archive), "worktrees")
        ops = None
        for book in sorted(os.listdir(base)) if os.path.isdir(base) else ():
            if not os.path.exists(os.path.join(base, book, "pending-log.json")):
                continue
            ops = ops or archivist.core_ops("kilai")
            try:
                rows = [{"path": a.path, "kind": a.kind} for a in ops.load_pending_log(os.path.join(base, book)).actions]
            except Exception:  # noqa: BLE001 — a log that cannot be read is said, never "nothing waits"
                rows = [{"path": None, "kind": "unreadable"}]
            if rows:
                out[book] = rows
        return out

    # ---------------------------------------------------------------- the view

    def _tree(self, archive: str, facts: dict, ask: bool = False) -> _KeptTree:
        ns = self._ns
        states = {s["channel"]: s["state"] for _, s in sorted(facts["states"].items(), reverse=True)}

        def services(_archive: str, code_books: Any = None) -> list:
            if facts["services"] is None:
                raise JoinError("the services have not been read yet")
            return facts["services"]
        return _KeptTree(_Quiet(self.books).holdings, ns._chain, facts=facts, ask=ask, mine=self._mine, identity=ns._identity,
                         address=ns._address, grants=ns._grants, grants_pending=ns._grants_pending, services=services,
                         states=_States(states))

    def _view(self, archive: str, facts: dict, known: dict) -> dict:
        svc = self._tree(archive, facts)
        holdings = svc._holdings(archive)
        tree = svc._tree(archive, holdings)
        nodes, hidden = tree["nodes"], svc._hidden(archive, tree)
        rows = {b["uuid"]: b for b in svc._flat_books(holdings)}
        unsaved, stars = self._unsaved(archive), set(facts["stars"] or ())
        books: dict = {}
        memo: dict = {}
        now, chain_read = self._clock(), tree["source"] == SOURCE_CHAIN

        def add(b: dict, path: Optional[str], why: Optional[str] = None, unread: Optional[str] = None) -> str:
            full = {**{k: v for k, v in rows.get(b["uuid"], {}).items() if not k.startswith("_")}, **b}
            full = svc._with_services(archive, tree, [full], memo)[0]
            if "services" in full and full.get("services_known") and b["uuid"] not in tree["svc_ok"]:
                full["services_known"] = False      # shown to one who writes there: none shown is not none running
                full["services_told"] = not full.get("seat_known")
            waits = unsaved.get(b["uuid"]) or []
            state, words = book_state(full, known["books"].get(b["uuid"]), waits, now)
            rec = known["books"].get(b["uuid"]) or {}
            if why is None and path and chain_read and b.get("placed") == "record":
                why = "A record says it is here. The chain was not read for it."
            books[b["uuid"]] = {
                **{k: full.get(k) for k in ("uuid", "label", "channel", "kind", "purpose", "role", "has_key", "new", "seat",
                                            "seat_known", "can_seat", "services", "services_known", "services_told", "project_uuid")},
                "label": label_of(full), "unnamed": is_unnamed(full), "place": path, "why": why, "unread": unread, "unsaved": len(waits), "state": state, "words": words,
                "starred": full.get("channel") in stars, "root": rec.get("root"), "checked_at": rec.get("checked_at")}
            return b["uuid"]
        places, loose = [], []
        for path, n in sorted(nodes.items(), key=lambda kv: kv[0].lower()):
            shown = [b for b in n["books"] if not svc._book_hidden(nodes, path, b, hidden)]
            if path == "/" + UNSORTED:
                loose += [add(b, None, "The archive keeps it in no folder.") for b in shown]
                continue
            if svc._inside(nodes, path, hidden[1]) is not None:
                # archived. A book only a record puts there is not known to be archived with it
                loose += [add(b, None, "A record puts it in an archived folder. Where it is now could not be read.") for b in shown]
                continue
            inside = [add(b, path) for b in shown]
            places.append({"path": path, **name_of(n, [books[u] for u in inside]), "parent": path.rsplit("/", 1)[0] or "/",
                           **{k: n.get(k) for k in ("channel", "named", "seat", "can_seat", "ask_key", "recorded_as",
                                                    "invited_as", "granted_as")},
                           "seat_known": bool(n.get("seat_known")), "may": may_of(n), "requestable": requestable(path),
                           "starred": n.get("channel") in stars, "by_record": not n.get("chain"),
                           "books": sorted(inside, key=lambda u: _order(books[u]))})
        never = facts["chain"] is None and "seats" not in facts["retry"]
        for b in tree["unread"]:
            later = never or _came_after(b, facts)
            loose.append(add(b, None, "Which folder it is in has not been looked up yet." if later else
                             "Which folder it is in could not be read.", unread="not yet" if later else "failed"))
        chain = facts["chain"] or {}
        groups = svc.home_groups(archive, holdings, facts["stars"])
        return {
            "archive": archive, "identity": self.join.active_identity(archive), "address": tree.get("address"),
            "checked_at": known["checked_at"], "error": known["error"], "next_try": known["next_try"] or None,
            "every": self._every(archive, facts), "older_index": known["older_index_at"] is not None,
            "read_once": facts["chain"] is not None,
            "problems": sorted({x["why"] for x in facts["retry"].values() if x["why"]}),
            "seats": {"read": tree["source"] == SOURCE_CHAIN, "at": facts["chain_at"], "note": chain.get("note"),
                      "unread_again": chain.get("unread_again") is not None,
                      "unread_why": chain["unread_again"] if isinstance(chain.get("unread_again"), str) else None, "all_known": tree["seated"]["known"],
                      "why": tree["seated"]["why"]},
            "stars_known": facts["stars"] is not None, "renamed": svc._renamed(tree),
            "places": places, "books": books, "loose": sorted(loose, key=lambda u: _order(books[u])),
            "offered": holdings.get("offered") or {}, "your_folder": your_folder.view(archive, groups),
            "v1_grants": self.books.v1_grants(archive), "different_keys": self.books.different_keys(archive),
            "waiting": self._waiting(archive, facts, unsaved, books)}

    def _waiting(self, archive: str, facts: dict, unsaved: dict, books: dict) -> dict:
        """Files not saved yet, asks with the custodian, and unread answers. `count` is what needs the person: an ask
        that waits on the custodian does not."""
        coords = self._coords(archive)
        rows = [{"book": u, "label": books[u]["label"] if u in books else label_of({**(coords.get(u) or {}), "uuid": u}), "count": len(w),
                 "readable": all(x["kind"] != "unreadable" for x in w)} for u, w in unsaved.items()]
        asks = self._asks(archive, facts)
        mail = self._mail(archive)
        unread = [{k: m.get(k) for k in ("lane", "uuid", "kind", "title", "preview", "status", "at", "kuri", "path",
                                         "request_uuid")} for m in mail if not m["read"]]
        return {"count": len(rows) + len(unread), "unsaved": rows, "asks": [a for a in asks if not a["settled"]],
                "settled": [a for a in asks if a["settled"]], "answers": unread, "read": len(mail) - len(unread)}

    # ---------------------------------------------------------------- a place's details, and what is archived

    def place(self, archive: str, path: str) -> dict:
        """One place's people and seat, for its Details. From this computer."""
        return self._tree(archive, self._facts(archive)).get(archive, path)

    def archived(self, archive: str, path: str = "/") -> dict:
        """What is archived there, and `unread`: the places whose own record of it has not been read, or not all of it."""
        facts = self._facts(archive)
        svc = self._tree(archive, facts)
        out = svc.archived(archive, path)
        paths = {n.get("channel"): p for p, n in svc._tree(archive)["nodes"].items()}
        books = self._state_books(archive, svc._tree(archive).get("ns_channels") or ())
        for b in out["books"]:
            b["label"] = label_of(b)
        return {**out, "unread": sorted(paths[c] for c, b in books.items() if c in paths and (not (facts["states"].get(b) or {}).get("root") or "states:" + b in facts["retry"])
                                        and (out["path"] == "/" or (paths[c] + "/").startswith(out["path"] + "/")))}

    # ---------------------------------------------------------------- folders inside a book

    def folder(self, archive: str, book: str, folder: str = "/", cursor: Optional[str] = None,
               fresh: bool = False) -> dict:
        """One page of a folder's list. Kept with the folder's own version, so the index is asked only for a folder that
        is new or changed: once for each page, and once more when the book changed before the first check after the list
        was read (`_sure`). If it does not answer, the page last kept is given, with `stale`.
        `fresh` is the person's Refresh with this folder open: asked again whatever is kept."""
        folder = "/" + (folder or "/").strip("/")
        if book not in self._coords(archive):
            raise JoinError("this room does not hold that book")
        known = self.asker.known(archive)
        if book not in known["books"] or known["older_index_at"] is not None:
            known = self.asker.check(archive, open_books=[book], every=self._every(archive, self._facts(archive)))
        rec = known["books"].get(book) or {}
        waits = [w for w in self._unsaved(archive).get(book, []) if w["path"] and _parent(w["path"]) == folder]
        out = {"archive": archive, "book": book, "folder": folder, "unsaved": waits, "stale": False, "entries": [],
               "next_cursor": None, "state": rec.get("state"), "at": None}
        if rec.get("state") == "none":
            return out
        if rec.get("state") == "elsewhere":
            raise JoinError("another index serves this book, so its files cannot be listed here")
        path = self._folder_file(archive, book, folder, cursor)
        with self._guard:
            lock = self._locks.setdefault(path, threading.Lock())
        with lock:
            # our own save the index may not show yet: its list may be the one before, so it is not kept as this version's
            version = _version(rec)
            had = _page(path)
            own, own_at = self._own_version(archive, book, folder, rec) if version else (None, None)
            if had and not fresh and version and (had["version"] == version or (own and had["own"] == own and _sure(had, rec))):
                if had["version"] != version or had["own"] is None and own:
                    sure = had["version"] != version
                    had = {**had, "version": version, "own": own or had["own"], "sure": sure or had["sure"],
                           "own_at": own_at if had["own"] is None else had["own_at"]}
                    self._keep_page(path, had)
                return {**out, "entries": had["entries"], "next_cursor": had["next_cursor"], "at": had["at"]}
            try:
                got = self.browse.list_folder(archive, book, folder, cursor, limit=200)
                entries, after = got["entries"], got.get("next_cursor")
            except (JoinError, KeyError, TypeError) as e:
                if had is None:
                    raise e if isinstance(e, JoinError) else JoinError("the index did not answer with a list") from e
                return {**out, "entries": had["entries"], "next_cursor": had["next_cursor"], "at": had["at"], "stale": True}
            page = {"version": version, "own": own, "own_at": own_at, "sure": False, "at": self._clock(),
                    "entries": entries, "next_cursor": after, "folder": folder}
            self._keep_page(path, page)
            return {**out, "entries": entries, "next_cursor": after, "at": page["at"]}

    def _folder_file(self, archive: str, book: str, folder: str, cursor: Optional[str]) -> str:
        name = hashlib.sha256(json.dumps([book, folder, cursor or ""]).encode()).hexdigest()
        return os.path.join(self.join.workspace(archive), FOLDERS_DIR, name + ".json")

    def _own_version(self, archive: str, book: str, folder: str, rec: dict) -> tuple:
        """`(the folder's own version, when that was read)`: its address in its parent's list, when that list is kept and
        is itself current. A folder that did not change keeps it when the book moves on. `(None, None)` when not known."""
        if folder == "/":
            return None, None
        up, cursor = _parent(folder), None
        own = self._own_version(archive, book, up, rec)[0] if up != "/" else None
        for _ in range(1000):
            page = _page(self._folder_file(archive, book, up, cursor))
            if page is None or not (page["version"] == _version(rec) or (own and page["own"] == own and _sure(page, rec))):
                break
            for e in page["entries"]:
                if e.get("is_folder") and "/" + str(e.get("path") or "").strip("/") == folder and e.get("kuri"):
                    return str(e["kuri"]), page["at"]
            cursor = page["next_cursor"]
            if not cursor:
                break
        return None, None

    def _keep_page(self, path: str, page: dict) -> None:
        from content.keyring import atomic_write_text
        base = os.path.dirname(path)
        try:
            os.makedirs(base, mode=0o700, exist_ok=True)
            atomic_write_text(path, json.dumps(page), mode=0o600)
            kept = [e for e in os.scandir(base) if e.name.endswith(".json")]
            for e in sorted(kept, key=lambda e: e.stat().st_mtime)[:-FOLDERS_KEPT] if len(kept) > FOLDERS_KEPT else ():
                os.unlink(e.path)
        except OSError as e:
            _LOG.warning("a folder's list could not be kept on disk: %s", type(e).__name__)

    # ---------------------------------------------------------------- the facts file

    def _path(self, archive: str) -> str:
        return os.path.join(self.join.workspace(archive), FACTS_FILE)

    def _facts(self, archive: str) -> dict:
        path = self._path(archive)
        got = self._mem.get(path)
        if got is None:
            try:
                with open(path, encoding="utf-8") as f:
                    got = _facts_of(json.load(f))
            except (OSError, ValueError):
                got = _no_facts()               # not there, or damaged: nothing is known, and the next check reads it
            with self._guard:
                got = self._mem.setdefault(path, got)   # a round may have ended meanwhile: its facts are the later ones
        return got

    def _keep(self, path: str, facts: dict) -> None:
        with self._guard:
            self._mem[path] = facts
        from content.keyring import atomic_write_text
        try:
            atomic_write_text(path, json.dumps(facts), mode=0o600)
        except OSError as e:
            _LOG.warning("what the front page read could not be kept on disk: %s", type(e).__name__)


class _States:
    """The kept archive states, in the shape the tree asks for them."""

    def __init__(self, states: dict):
        self._states = states

    def states(self, archive: str, channels: Iterable = ()) -> dict:
        return {c: self._states[c] for c in channels if c in self._states}

    def forget(self, archive: Optional[str] = None) -> None:
        return None


def is_unnamed(book: dict) -> bool:
    """Whether what the room calls the book is only a stand-in: the custodian's name for it never came."""
    label = str(book.get("label") or "")
    return label.startswith("granted book " + str(book.get("uuid") or "")[:8]) or label in ("", "content-key", book.get("uuid"))


def label_of(book: dict) -> str:
    """The book's name. One without a name says so, with the start of its id, which tells two of them apart."""
    return f"Unnamed book ({str(book.get('uuid') or '')[:8]})" if is_unnamed(book) else str(book["label"])


def name_of(node: dict, books: list) -> dict:
    """`{name, unnamed, hint}` of a place. The chain knows a folder by its number only: one whose name no record brought is
    called that, with what is known of it, and never by a name that could be taken for its own."""
    ch = node.get("channel")
    if ch is None or node["name"] != unnamed(ch):
        return {"name": node["name"], "unnamed": False, "hint": None}
    known = sorted((b["label"] for b in books if not b["unnamed"]), key=str.lower)
    more = f" and {len(known) - 2} more" if len(known) > 2 else ""
    return {"name": "Unnamed folder", "unnamed": True, "hint": "with " + ", ".join(known[:2]) + more if known else f"channel {ch}"}


def _order(book: dict) -> tuple:
    return book["unnamed"], str(book["label"]).lower()


def _settled(known: dict, book: Optional[str]) -> Optional[str]:
    """The version of `book` that the index itself has said, so what is read now is that version or a later one."""
    return _version(known["books"].get(book) or {})


def _parent(path: str) -> str:
    return "/" + path.strip("/").rsplit("/", 1)[0] if "/" in path.strip("/") else "/"


def _page(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        return None
    ok = (isinstance(got, dict) and {"version", "own", "own_at", "sure", "at", "entries", "next_cursor"} <= set(got)
          and isinstance(got["entries"], list) and all(isinstance(e, dict) for e in got["entries"])
          and _number(got["at"]) and (got["own_at"] is None or _number(got["own_at"])))
    return got if ok else None


def _version(rec: dict) -> Optional[str]:
    """The version the index says a book is at; None while our own save is not confirmed there."""
    return rec.get("root") if rec.get("state") == "known" and "saved_at" not in rec else None


def _sure(page: dict, rec: dict) -> bool:
    """Whether a kept list is known to be of the version it was kept for. The list says no version of its own, and the
    book may have moved between the check and the list: it is sure once a check AFTER the list still saw that version."""
    at = max(page["at"], page["own_at"] or 0)
    return page["sure"] or (_version(rec) == page["version"] and rec["checked_at"] > at) or any(
        p[0] == page["version"] and p[2] > at for p in rec.get("past") or [])


def book_state(book: dict, version: Optional[dict], unsaved: list, now: float) -> tuple:
    """`(state, words)`: the one short thing a book's row says. The first that holds: files waiting here, no key, read
    only, then when it was last saved. A date is said only when it is known: a change seen between two checks."""
    if unsaved:
        if any(u["kind"] == "unreadable" for u in unsaved):
            return "unsaved", "What waits here could not be read"
        return "unsaved", f"{len(unsaved)} not saved yet"
    if not book.get("has_key"):
        return "no-key", "No key yet"
    if book.get("seat_known") and book.get("seat") == "listener" and not book.get("can_seat"):
        return "read-only", "You can only read"
    if version is None:
        return "not-checked", "Not checked yet"
    if version["state"] == "none":
        return "empty", "Nothing saved yet"
    if version["state"] == "gone":
        return "gone", "The index does not list it now"
    if version["state"] == "elsewhere":
        return "elsewhere", "Another index keeps it"
    if version["changed_by"] is None:
        return "saved", "Saved"
    today, after = datetime.fromtimestamp(now).date(), datetime.fromtimestamp(version["changed_after"]).date()
    by = datetime.fromtimestamp(version["changed_by"]).date()
    if after == today:
        return "saved", "Saved today"
    if after == by:
        return "saved", f"Saved {by.day} {by:%b}" + ("" if by.year == today.year else f" {by.year}")
    return "saved", f"Saved since {after.day} {after:%b}" + ("" if after.year == today.year else f" {after.year}")
