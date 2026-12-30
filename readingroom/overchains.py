"""OVER THE CHAINS: what changed in an archive since this person last looked, namespace by namespace.

`look(archive)` answers from this computer alone. It joins two things the room already keeps: the commits the feed has
read (`feed.py`) and where each book is (`front.py`). It signs, files, pushes and marks NOTHING; only `seen` moves the mark, and only `fill` reads the archive.

ONLY BOOKS HELD NOW. The feed's cache can still hold commits of a book whose key is gone. A book is in the answer only when
this identity holds its key today, so a person never sees a change, a title or a folder of a book they cannot open.

SINCE WHEN. The room keeps WHICH commits this identity was shown, by their own hashes, not a time or a number: a commit
signed long ago and read today, one whose book had no key for a while, one numbered wrongly, one read again after the cache
was deleted, are each news exactly once. `look` gives a `mark` that says what it covered; `seen` takes it back, so what arrives
while an update is being written is in the next one. A mark is one identity's: another's is refused.

A book never shown before (a new seat, say) brings its history with it: its last `FIRST_DAYS` days before the last look and
all since are news, the rest is a count (`earlier`). How far back a book was owed, and whether it had been read in full, is
kept with what was shown: what `fill` reads later from within that time is still news.

WHAT IS NOT COMPLETE IS SAID. The feed reads only the newest commits of a book it meets, and a walk can stop at a commit it
cannot read. Such a book is `cut`, its totals are "at least", and `fill` reads the rest, back to the `since` of its `cut` entry.
Two rooms of different versions must not share one cache: the older one keeps no ends, so what it skips cannot be told.
A record of what was seen that cannot be read is said too (`lost`), never taken for a first look in silence.

IT DOES NOT FEED ITSELF. A commit that only touches `/.memory/` (the filed updates, the concierge's notes) is `quiet`:
counted, never listed as a change.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from .feed import when as _when
from .session import JoinError

MARK_FILE = "over-the-chains.json"
FIRST_DAYS = 7              #: how far back the first look goes
LINES = 12                  #: lines shown for one book; the totals always cover every commit
PATHS = 5
QUIET = "/.memory/"
#: what differs between two runs of the same job: addresses and hashes, then numbers with the dots, dashes and colons in them
_HEX = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,}\b", re.I)
_NUMBER = re.compile(r"\d+(?:[.,:/-]\d+)*")


def _z(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _short(kuri: Any) -> str:
    """Enough of a commit's hash to know it by."""
    return str(kuri).rsplit("/", 1)[-1][:20]


def _int(x: Any) -> int:
    return x if isinstance(x, int) else 0


def _docs(text: Any) -> list:
    """The documents of a kept row. One written before `FeedService._row` checked them may hold anything."""
    try:
        got = json.loads(text or "[]")
    except (ValueError, TypeError):
        return []
    return [{"change": d.get("change") if isinstance(d.get("change"), str) else None,
             "path": d["path"].encode("utf-8", "replace").decode() if isinstance(d.get("path"), str) else ""}
            for d in got if isinstance(d, dict)] if isinstance(got, list) else []


def _sane(s: Any) -> bool:
    t = _when(s)
    return t is not None and 2020 <= t.year < 9000


class _Damaged(Exception):
    pass


def pattern(title: str) -> str:
    """Two titles with the same pattern are the same job run again."""
    return " ".join(_NUMBER.sub("#", _HEX.sub("#", str(title or ""))).split()).lower()


class OverChains:
    def __init__(self, feed: Any, view: Callable[[str], dict], index: Callable[[str], Any],
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        """`view(archive)` is the front page's local answer (`FrontService.view`); `index(archive)` a client of its index."""
        self.feed, self._view, self._index, self._clock = feed, view, index, clock
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- what changed

    def look(self, archive: str, since: Optional[str] = None) -> dict:
        start = None
        if since:
            start = _when(since)
            if start is None:
                raise JoinError("the date must be written like 2026-12-23 or 2026-12-23T09:00:00Z")
        scope, view = self.feed._scope(archive), self._view(archive)
        me = view.get("identity")
        if me != self.feed.books.join.active_identity(archive):
            raise JoinError("the identity was switched meanwhile; look again")
        now = self._clock()
        with contextlib.closing(self.feed._db()) as con:
            cache = self._cache(con)
            rows = self._rows(con, scope)
            ends = self.feed.ends(con, scope)
            filled = {r[0] for r in con.execute("SELECT kuri FROM filled WHERE archive=?", (scope,))}
        lost = False
        try:
            kept = self._kept(archive)
        except (_Damaged, OSError):
            kept, lost = None, True
        first, dated = kept is None, start is not None
        before = {} if first or dated else kept["books"]
        held = {u: b for u, b in view["books"].items() if b.get("has_key")}
        new_floor = start if dated else (now if first else _when(kept["at"])) - timedelta(days=FIRST_DAYS)
        by_book: dict = {}
        for r in rows:
            by_book.setdefault(r[1], []).append(r)
        told, cut, covers, unlisted = {}, [], {}, 0
        for u, mine in by_book.items():
            was = before.get(u)
            settled = set(was["settled"]) if was else set()
            shown, floor = (settled | set(was["shown"]), _when(was["from"])) if was else (set(), new_floor)
            out = {"rows": [], "quiet": 0, "earlier": 0}
            for r in mine:
                if _short(r[3]) in shown:
                    continue
                t = _when(r[5])
                # of a book shown before, only its history read later on is old; anything else that was never shown is news
                if t is not None and t < floor and (was is None or r[3] in filled):
                    out["earlier"] += 0 if dated else 1                 # with a start date, older is simply not asked for
                    continue
                docs = _docs(r[8])
                if docs and all(d["path"].startswith(QUIET) for d in docs):
                    out["quiet"] += 1
                    continue
                out["rows"].append((r, docs))
            if u not in held:
                recent = floor if first or dated else _when(kept["at"])     # it can never be shown, so it is counted once, not for good
                unlisted += u not in view["books"] and any((_when(r[5]) or now) >= recent for r, _d in out["rows"])
                continue
            # below a commit shown when the book was read in full nothing is missing; above it everything is owed
            reached = any(_short(r[3]) in settled for r in mine) if settled else None
            part = self._is_cut(ends.get(u, []), floor, reached)
            if part:
                cut.append({"book": u, "label": held[u].get("label") or u, "since": _z(floor)})
            covers[u] = {"from": _z(floor), "whole": not part}
            told[u] = self._book(u, held[u], out, view.get("address"), was is not None)
        for u in held:
            if u not in by_book and any(kind != "start" for _k, kind, _l in ends.get(u, [])):      # not one commit could be read
                cut.append({"book": u, "label": held[u].get("label") or u, "since": _z(new_floor)})
        news = {u: b for u, b in told.items() if b["commits"]}
        return {
            "archive": archive, "identity": me, "first": first, "lost": lost,
            "since": _z(new_floor) if first or dated else kept["at"],
            # nothing read yet, or a look back at a date: there is nothing to mark
            "mark": {"identity": me, "cache": cache, "through": rows[-1][0], "at": _z(now), "books": covers}
                    if covers and not dated else None,
            "namespaces": self._grouped(view, news),
            "quiet": sum(b["quiet"] for b in told.values()),
            "earlier": [{"book": u, "label": b["label"], "commits": b["earlier"]} for u, b in told.items() if b["earlier"]],
            "cut": cut, "unlisted": unlisted,
            "totals": {k: sum(b[k] for b in news.values()) for k in ("commits", "added", "modified", "removed")} | {"books": len(news)},
            "new_books": [{"book": u, "label": b["label"], "channel": b["channel"], "place": b["place"]}
                          for u, b in news.items() if b["starts_here"]],
            "no_key": sorted(str(b["label"]) for b in view["books"].values() if not b.get("has_key")),
            "places_known": bool(view.get("read_once")),
        }

    @staticmethod
    def _rows(con: Any, scope: str) -> list:
        return con.execute("SELECT rowid, book, channel, kuri, seq, committed_at, signer, title, documents, size_delta "
                           "FROM commits WHERE archive=? ORDER BY rowid", (scope,)).fetchall()

    @staticmethod
    def _is_cut(ends: list, floor: datetime, reached: Optional[bool]) -> bool:
        """Whether commits that belong in the answer may be missing. `reached`: whether what is kept goes down to a commit already
        shown; None when that says nothing, and then only the dates do."""
        for _kuri, kind, low in ends:
            if kind == "bottom":
                t = _when(low)
                if not reached if reached is not None else t is None or t >= floor:
                    return True
            elif kind != "start":
                return True
        return False

    def _book(self, uuid: str, held: dict, got: dict, me: Optional[str], known: bool) -> dict:
        lines: dict = {}
        total = {"added": 0, "modified": 0, "removed": 0}
        for r, docs in got["rows"]:
            _id, _b, _ch, kuri, seq, at, signer, title, _d, _s = r
            ln = lines.setdefault((pattern(title), signer), {"commits": 0, "added": 0, "modified": 0, "removed": 0, "first_at": at, "_t": None})
            ln["commits"] += 1
            for d in docs:
                k = d.get("change")
                if k in total:
                    total[k] += 1
                    ln[k] += 1
            ln["first_at"] = min(ln["first_at"] or "", at or "")
            if ln["_t"] is None or (at or "", _int(seq)) >= ln["_t"]:     # the newest commit speaks for the line
                ln.update(_t=(at or "", _int(seq)), title=title or "", kuri=kuri, at=at, 
                          who="you" if me and signer == me else signer,         # as the commit says it; never another local identity's name
                          paths=[d.get("path") for d in docs if d.get("change") != "removed"][:PATHS])
        ordered = sorted(lines.values(), key=lambda x: x["_t"], reverse=True)
        for ln in ordered:
            ln.pop("_t")
        return {"book": uuid, "label": held.get("label") or uuid, "channel": held.get("channel"), "place": held.get("place"),
                "why": held.get("why"), "commits": len(got["rows"]), **total, "quiet": got["quiet"], "earlier": got["earlier"],
                "starts_here": not known and not got["earlier"] and any(r[4] == 0 for r, _d in got["rows"]),
                "lines": ordered[:LINES], "more_lines": max(0, len(ordered) - LINES)}

    @staticmethod
    def _grouped(view: dict, news: dict) -> list:
        """One entry for each namespace with a change, in the tree's order; the books in none come last."""
        def rank(b: dict) -> tuple:
            return (-b["commits"], str(b["label"]).lower())
        out = []
        for p in view["places"]:
            mine = sorted((b for b in news.values() if b["place"] == p["path"]), key=rank)
            if mine:
                out.append({"path": p["path"], "name": p.get("name") or p["path"], "books": mine})
        rest = sorted((b for b in news.values() if b["place"] is None), key=rank)
        return out + ([{"path": None, "name": None, "books": rest}] if rest else [])

    def fill(self, archive: str, book: str, since: Optional[str]) -> dict:
        """Read the rest of a `cut` book, back to `since` (the `since` of its `cut` entry)."""
        start = _when(since)
        if start is None:
            raise JoinError("say back to when: the `since` of its `cut` entry")
        try:
            was = ((self._kept(archive) or {}).get("books") or {}).get(book)
        except (_Damaged, OSError):
            was = None
        until = None
        if was and was["settled"] and start >= _when(was["from"]):
            settled = set(was["settled"])
            with contextlib.closing(self.feed._db()) as con:
                if not any(r[1] == book and _short(r[3]) in settled for r in self._rows(con, self.feed._scope(archive))):
                    def until(kuri: str) -> bool:
                        return _short(kuri) in settled
        return self.feed.fill(archive, book, _z(start), until=until)

    # ---------------------------------------------------------------- the mark

    def seen(self, archive: str, mark: Any) -> dict:
        """The person has seen what `look` gave, by the `mark` it gave. Only ever adds to what was seen."""
        m = mark if isinstance(mark, dict) else {}
        books = m.get("books")
        if not (type(m.get("through")) is int and isinstance(m.get("cache"), str) and _sane(m.get("at")) and isinstance(books, dict)
                and all(isinstance(b, dict) and _when(b.get("from")) and isinstance(b.get("whole"), bool) for b in books.values())):
            raise JoinError("say which update was seen: its `mark`, as it was given")
        if m.get("identity") != self.feed.books.join.active_identity(archive):
            raise JoinError("that update was made for another identity; look again")
        scope = self.feed._scope(archive)
        with contextlib.closing(self.feed._db()) as con:
            if m["cache"] != self._cache(con):
                raise JoinError("that update is from before this room read the archive again; look again first")
            got: dict = {}
            for r in self._rows(con, scope):
                if r[0] <= m["through"] and r[1] in books:
                    got.setdefault(r[1], set()).add(_short(r[3]))
        at, path = _z(min(_when(m["at"]), self._clock())), self._path(archive)
        with self._lock:
            try:
                kept = self._kept(archive)
            except OSError as e:
                raise JoinError(f"what you saw before could not be read ({type(e).__name__}), so nothing was marked: {path}") from e
            except _Damaged:
                os.replace(path, path + ".damaged")             # kept beside it; `look` said that it was lost
                kept = None
            kept = kept or {"at": at, "books": {}}
            out = dict(kept["books"])
            for u, new in got.items():
                was = out.get(u) or {"settled": [], "shown": [], "from": books[u]["from"]}
                settled, shown = set(was["settled"]), new | set(was["shown"])
                if books[u]["whole"] and at >= kept["at"]:                  # an old page settles nothing
                    settled = settled | new
                out[u] = {"settled": sorted(settled), "shown": sorted(shown - settled), "from": _z(min(_when(was["from"]), _when(books[u]["from"])))}
            from content.keyring import atomic_write_text
            atomic_write_text(path, json.dumps({"at": max(kept["at"], at), "books": out}), mode=0o600)
        return {"at": max(kept["at"], at)}

    def _path(self, archive: str) -> str:
        return os.path.join(self.feed.books.join.workspace(archive), MARK_FILE)

    def _kept(self, archive: str) -> Optional[dict]:
        """`{at, books: {uuid: {settled, shown, from}}}`: the commits shown when the book was read in full, those shown since
        while it was not, and how far back it is owed; None before the first `seen`. OSError when it cannot be read,
        `_Damaged` when it does not hold that."""
        try:
            with open(self._path(archive), encoding="utf-8") as f:
                m = json.load(f)
        except FileNotFoundError:
            return None
        except ValueError as e:
            raise _Damaged from e
        if not (isinstance(m, dict) and _sane(m.get("at")) and isinstance(m.get("books"), dict) and all(
                isinstance(b, dict) and _when(b.get("from")) and all(
                    isinstance(b.get(k), list) and all(isinstance(x, str) for x in b[k]) for k in ("settled", "shown"))
                for b in m["books"].values())):
            raise _Damaged
        return m

    @staticmethod
    def _cache(con: Any) -> str:
        """The cache file's own id: a cache that was deleted and read again gets another one."""
        with con:
            con.execute("INSERT OR IGNORE INTO meta VALUES ('cache_id', ?)", (secrets.token_hex(8),))
        return con.execute("SELECT value FROM meta WHERE key='cache_id'").fetchone()[0]

    # ---------------------------------------------------------------- what a custodian also looks at

    def custodian(self, archive: str) -> dict:
        """The chain's health as the index tells it, and the books this person holds that are in no namespace."""
        view = self._view(archive)
        loose = [view["books"][u] for u in view["loose"] if u in view["books"]]
        try:
            r = self._index(archive).get("/acl/status", timeout=15)
            got = r.json() if r.status_code == 200 else {}
            health = {k: got.get(k) for k in ("ok", "reason", "chain_head", "finalized_head", "finality_lag")} \
                if isinstance(got, dict) and isinstance(got.get("ok"), bool) else None
        except Exception:  # noqa: BLE001 - an index that does not answer is said, never "healthy"
            health = None
        return {"archive": archive, "health": health,
                "loose": [{"book": b["uuid"], "label": b["label"], "channel": b.get("channel"), "why": b.get("why"),
                           "unread": b.get("unread")} for b in loose]}
