"""The feed: a timeline of commits across every book the operator holds, poll-based.

Commit yObjs are CLEARTEXT, so the feed can show who changed what, when, and why across
channels without unsealing a single leaf. Per book: the index `/head` (or root) detects
movement for free; on change, `content.commit_root.stable_commit_head` (never the raw
head — the split-intermediate trap) names the head and `content.commit.walk_commit_chain`
replays newest→oldest until the cache's high-water mark. Rows land in an app-local sqlite
and page out merged by `(committed_at, book, seq)` — the composite cursor, because two
books committing in the same second would break a time-only keyset (the /public/feed
lesson). Today the poll covers the books you hold KEYS for (the stack build reads the
keyring); commit yObjs themselves are cleartext, so a keys-optional poll is possible later. Ordering is writer-asserted `committed_at`, chosen deliberately: which book's
anchor landed first is an artifact of scheduling. The cache is a derived view — delete it
and re-poll freely.

NOTHING CHANGED MEANS NOTHING READ (docs/channel-feed-plan.md §3). Before a book's stacks are built or its
commit head is read, its channel's custodian metadata (the root) is read from the chain, through one chain
client per archive, and compared with the root this cache saw when it last finished that book (read before
that walk's head, so the head was at least as new). Equal: the book is "unchanged" and costs nothing more. Different: the
commit thread is walked back only to the newest cached commit. A book seen for the first time shows its
newest `FIRST_WALK` commits; older history is not loaded (the row says so).

ONE STREAM. `poll_all` / `page_all` do the same across every archive this room holds an identity on, and
`sync_start` runs `poll_all` in the background (one at a time) so the page can show progress per book.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
from typing import Any, Optional

import threading
import time
from datetime import datetime, timezone

from .books import BookService
from .session import JoinError, _call

FIRST_WALK = 40           # a book seen for the first time: its newest commits only (each is a remote read)
OLD_IN_A_ROW = 3          # so many commits in a row from before a date: what is below them is older too
ROW_DOCS = 12             # documents carried per row for the media strip (the counts cover all of them)


class _Told(dict):
    """A poll's per-book results, which also tell `progress(book, result)` as each one lands."""

    def __init__(self, progress=None):
        super().__init__()
        self._progress = progress

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if self._progress:
            try:
                self._progress(key, value)
            except Exception:  # noqa: BLE001 — a progress report never fails the poll
                pass


_TIME = re.compile(r"\d{4}-\d\d-\d\d(T\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)?)?")


def when(s: Any) -> Optional[datetime]:
    """A written time, in UTC; None when it is not one."""
    if not isinstance(s, str) or not _TIME.fullmatch(s):
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _low(dates: list) -> Optional[str]:
    """The newest of the last `OLD_IN_A_ROW` dates of a walk: one old date proves nothing (a wrong clock), several in a row do."""
    got = [when(d) for d in dates[-OLD_IN_A_ROW:]]
    return max(got).isoformat().replace("+00:00", "Z") if len(got) == OLD_IN_A_ROW and all(got) else None


class FeedService:
    def __init__(self, books: BookService):
        self.books = books
        self._db_path = os.path.join(books.root, "feed-cache.db")
        self._sync_lock = threading.Lock()
        self._sync: dict = {"running": False}

    def _scope(self, archive: str) -> str:
        """The value the cache's `archive` column holds: `<archive>/<identity>`. The cache is ONE file for
        the whole room and holds commit titles, paths and signers from private books, so a row written
        while one identity polled must never be paged to another — two identities on one archive hold
        different books. Rows under an older scope are simply never read again (the cache is
        disposable)."""
        return f"{archive}/{self.books.join.active_identity(archive)}"

    def _db(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        try:
            con = sqlite3.connect(self._db_path, timeout=30)
            con.execute("PRAGMA journal_mode=WAL")
            os.chmod(self._db_path, 0o600)   # commit metadata from private books
            con.execute("""CREATE TABLE IF NOT EXISTS commits (
                archive TEXT, book TEXT, channel INTEGER, kuri TEXT,
                seq INTEGER, committed_at TEXT, signer TEXT, title TEXT,
                documents TEXT, size_delta INTEGER,
                PRIMARY KEY (archive, book, kuri))""")
            con.execute("""CREATE TABLE IF NOT EXISTS marks (
                archive TEXT, book TEXT, head TEXT, PRIMARY KEY (archive, book))""")
            # the chain root each book was last finished at, in its OWN table: `marks` keeps its three columns,
            # so a room still running the code before this (the cache file is shared) keeps writing it
            con.execute("""CREATE TABLE IF NOT EXISTS roots (
                archive TEXT, book TEXT, root TEXT, PRIMARY KEY (archive, book))""")
            con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            # where a walk of a book's history stopped with more below it: `kuri` is the last commit it read. `bottom`: older
            # than all that is kept. `middle`: between two kept parts, so commits are missing. `start`: nothing is below it.
            # `head`: the newest commit could not be read. `recheck`: `fill` is walking the whole thread again. `low`: the newest
            # date of the last `OLD_IN_A_ROW` commits read there, in the order of the thread (NULL when one has no date)
            con.execute("""CREATE TABLE IF NOT EXISTS ends (
                archive TEXT, book TEXT, kuri TEXT, kind TEXT, low TEXT, PRIMARY KEY (archive, book, kuri))""")
            # the commits `fill` read below a `bottom`: a book's history, read later on
            con.execute("""CREATE TABLE IF NOT EXISTS filled (
                archive TEXT, book TEXT, kuri TEXT, PRIMARY KEY (archive, book, kuri))""")
            return con
        except (sqlite3.Error, OSError) as e:
            raise JoinError(f"feed cache unavailable ({type(e).__name__}) — delete "
                            f"{self._db_path} and re-poll; the cache is disposable") from e

    # ------------------------------------------------------------------ poll

    def poll(self, archive: str, progress=None) -> dict:
        """One pass over the archive's keyed books: walk each moved commit thread into the
        cache. Books that refuse (no key, chain unreachable) are reported, never fatal."""
        from content.commit_root import stable_commit_head

        out = {"books": _Told(progress), "new_rows": 0}
        scope = self._scope(archive)
        # ONE chain client for the archive, from the first book's stacks: every channel's custodian metadata
        # (its root) is read through it, so a book that has not moved costs one chain read and nothing more
        chain: dict = {}

        def chain_root(book: str, channel: int):
            if "client" not in chain:
                chain["client"] = None              # tried once per poll: a failure is not retried per book
                chain["dir"] = self.books._fresh_dep_dir(archive, "feedchain-")
                origin, _l, _k, _s = _call(self.books._stacks_for, archive, book, channel, chain["dir"])
                chain["client"] = origin.mnembook
            if chain["client"] is None:
                raise JoinError("no chain client for this archive in this poll")
            return chain["client"].channel_custodian_metadata(channel) or None

        with self.books._build_lock(("feedpoll", archive)):   # polls serialize
            try:
                for row in self.books.books(archive):
                    book = row["uuid"]
                    if not row.get("has_key") or row.get("channel") is None:
                        out["books"][book] = "skipped (no key or coords)"
                        continue
                    root, asked = None, False
                    try:
                        root = chain_root(book, int(row["channel"]))
                        asked = True
                    except Exception:  # noqa: BLE001 — no chain answer: fall through to the full read below
                        root = None
                    if asked and not root:
                        out["books"][book] = "no commits"   # the chain holds no root for this channel yet
                        continue
                    if root:
                        with contextlib.closing(self._db()) as con:
                            seen = con.execute("SELECT root FROM roots WHERE archive=? AND book=?",
                                               (scope, book)).fetchone()
                        if seen and seen[0] == root:
                            self._head_end(scope, book, None)
                            out["books"][book] = "unchanged"   # the chain's root is the one we finished: nothing read
                            continue
                    dep_dir = self.books._fresh_dep_dir(archive, "feed-")
                    try:
                        channel = int(row["channel"])
                        origin, _local, _key, _signer = _call(self.books._stacks_for, archive,
                                                              book, channel, dep_dir)
                        # commits are read through the room's read-through store, so each one is fetched once
                        # and kept locally (the "copy only what is new" half of §3); the head comes off origin
                        # (only a worktree the room already has open: building one per moved book would be a
                        # second stacks build, a clone and a lock behind any staging)
                        store = origin.book_store(book)
                        try:
                            wt = self.books._worktrees.get((archive, self.books._ident(archive), book))
                            if wt is not None:
                                store = wt[0]._proxy_store()
                        except Exception:  # noqa: BLE001 — read origin directly
                            store = origin.book_store(book)
                        head = _call(stable_commit_head, origin.mnembook, channel, store)
                        if not head:
                            self._head_end(scope, book, None)
                            out["books"][book] = "no commits"
                            continue
                        with contextlib.closing(self._db()) as con:
                            mark = con.execute(
                                "SELECT head FROM marks WHERE archive=? AND book=?",
                                (scope, book)).fetchone()
                        # the mark records the chain root read BEFORE this head: the head read after it is at least as
                        # new, so an equal root next time means nothing landed that this walk did not see
                        if mark and mark[0] == head:
                            self._head_end(scope, book, None)
                            if root:
                                with contextlib.closing(self._db()) as con, con:
                                    con.execute("INSERT OR REPLACE INTO roots VALUES (?,?,?)",
                                                (scope, book, root))
                            out["books"][book] = "unchanged"
                            continue
                        added, truncated = self._ingest(scope, book, channel, store, head)
                        if truncated is None:
                            # the mark advances ONLY on a complete walk. A truncated walk is walked again next time,
                            # but that walk stops at the newest commit it kept, so the gap BELOW an unreadable commit
                            # (or below a first look) is not filled later: the row's note says so when it happens
                            with contextlib.closing(self._db()) as con, con:
                                con.execute("INSERT OR REPLACE INTO marks VALUES (?,?,?)",
                                            (scope, book, head))
                                if root:
                                    con.execute("INSERT OR REPLACE INTO roots VALUES (?,?,?)",
                                                (scope, book, root))
                            out["books"][book] = f"{added} new commit(s)"
                        else:
                            out["books"][book] = f"{added} new commit(s); {truncated}"
                        out["new_rows"] += added
                    except (JoinError, sqlite3.Error) as e:
                        out["books"][book] = f"unreachable: {e}"
                        if root:
                            with contextlib.suppress(JoinError, sqlite3.Error):
                                self._head_end(scope, book, "")
                    except Exception as e:  # noqa: BLE001 - what one book's writer wrote never stops the other books
                        out["books"][book] = f"unreachable: it could not be read ({type(e).__name__})"
                        if root:                    # the chain says that it moved
                            with contextlib.suppress(JoinError, sqlite3.Error):
                                self._head_end(scope, book, "")
                    finally:
                        shutil.rmtree(dep_dir, ignore_errors=True)
            finally:
                if chain.get("dir"):
                    shutil.rmtree(chain["dir"], ignore_errors=True)
        return out

    def _ingest(self, scope: str, book: str, channel: int, store, head: str):
        """Walk OUTSIDE any transaction (the walk does network reads), then insert the
        collected rows in one short transaction. An unreadable ancestor (a drained/
        remote commit blob — stable_commit_head's own docstring anticipates it)
        truncates THIS walk with a note; it never fails the poll."""
        from content.commit import walk_commit_chain
        with contextlib.closing(self._db()) as con:
            known = {r[0] for r in con.execute(
                "SELECT kuri FROM commits WHERE archive=? AND book=?", (scope, book))}
        rows: list = []
        truncated = None
        first = not known
        it = walk_commit_chain(store, head)
        while True:
            try:
                kuri, commit = next(it)
            except StopIteration:
                break
            except Exception as e:  # noqa: BLE001 — unreadable ancestor: keep the prefix
                truncated = f"history truncated at an unreadable commit ({type(e).__name__})"
                break
            if kuri in known:
                break                          # the high-water mark: history below is cached
            if not isinstance(commit, dict):
                truncated = "history truncated at an unreadable commit (not a record)"
                break
            if first and len(rows) >= FIRST_WALK:
                truncated = f"first look: the newest {FIRST_WALK} commits; older history is not loaded"
                break
            rows.append(self._row(scope, book, channel, kuri, commit))
        with contextlib.closing(self._db()) as con, con:
            con.executemany("INSERT OR IGNORE INTO commits VALUES (?,?,?,?,?,?,?,?,?,?)",
                            rows)
            con.execute("DELETE FROM ends WHERE archive=? AND book=? AND kind='head'", (scope, book))
            if rows and (truncated or first):
                con.execute("INSERT OR REPLACE INTO ends VALUES (?,?,?,?,?)",
                            (scope, book, rows[-1][3], "start" if not truncated else "bottom" if first else "middle",
                             _low([r[5] for r in rows])))
            elif truncated:
                con.execute("INSERT OR REPLACE INTO ends VALUES (?,?,?,'head',NULL)", (scope, book, head))
        return len(rows), truncated

    def _head_end(self, scope: str, book: str, kuri: Optional[str]) -> None:
        """Keep that the newest commit of a book could not be read, or (None) that nothing is waiting there any more."""
        with contextlib.closing(self._db()) as con:
            had = con.execute("SELECT kuri FROM ends WHERE archive=? AND book=? AND kind='head'", (scope, book)).fetchall()
            if had != ([] if kuri is None else [(kuri,)]):
                with con:
                    con.execute("DELETE FROM ends WHERE archive=? AND book=? AND kind='head'", (scope, book))
                    if kuri is not None:
                        con.execute("INSERT OR REPLACE INTO ends VALUES (?,?,?,'head',NULL)", (scope, book, kuri))

    def ends(self, con: sqlite3.Connection, scope: str) -> dict:
        """`{book: [(kuri, kind, low)]}`. A book cached before the ends were kept is judged by its numbers: unbroken from 0 it is
        whole, unbroken from later its oldest is a `bottom`, and with a gap or a repeat its thread must be walked again."""
        out: dict = {}
        for book, kuri, kind, low in con.execute("SELECT book, kuri, kind, low FROM ends WHERE archive=?", (scope,)):
            out.setdefault(book, []).append((kuri, kind, low))
        kept: dict = {}
        for book, kuri, seq, at in con.execute("SELECT book, kuri, seq, committed_at FROM commits WHERE archive=?", (scope,)):
            if not any(kind in ("start", "bottom", "recheck") for _k, kind, _l in out.get(book, [])):
                kept.setdefault(book, []).append((seq if isinstance(seq, int) else -1, kuri, at))
        for book, rows in kept.items():
            rows.sort(key=lambda r: r[0])
            first = rows[0][0]
            whole = first >= 0 and [r[0] for r in rows] == list(range(first, first + len(rows)))
            out.setdefault(book, []).append((None, "recheck", None) if not whole else
                                            (rows[0][1], "bottom" if first else "start", _low([r[2] for r in reversed(rows)])))
        return out

    def fill(self, archive: str, book: str, since: str, most: int = 400, until: Any = None) -> dict:
        """Read the commits a walk left out: every missing one in the middle, and below the oldest kept back to `since` (until
        `OLD_IN_A_ROW` in a row are older: a commit's time is its writer's clock). At most `most` for each. `{added, left}`; `left`
        says that some may still be missing. With `until` (a test of a commit's kuri) the older history is read down to the first
        commit it accepts, whatever the dates say. A poll never comes here again: its walk stops at the newest commit it knows."""
        from content.commit import walk_commit_chain
        from content.commit_root import stable_commit_head
        row = next((b for b in self.books.books(archive) if b["uuid"] == book), None)
        if row is None or not row.get("has_key") or row.get("channel") is None:
            raise JoinError("this room holds no key for that book")
        scope, channel, added, left = self._scope(archive), int(row["channel"]), 0, False
        back_to = when(since)
        if back_to is None:
            raise JoinError("say back to when")
        with self.books._build_lock(("feedpoll", archive)):
            with contextlib.closing(self._db()) as con:
                open_ends = [e[:2] for e in self.ends(con, scope).get(book, []) if e[1] != "start"]
                known = {r[0] for r in con.execute("SELECT kuri FROM commits WHERE archive=? AND book=?", (scope, book))}
            if not known:
                raise JoinError("nothing of that book was read yet; check for changes first")
            dep_dir = self.books._fresh_dep_dir(archive, "feedfill-")
            try:
                origin, _local, _key, _signer = _call(self.books._stacks_for, archive, book, channel, dep_dir)
                store = origin.book_store(book)
                for end, kind in open_ends:
                    if kind == "head":
                        left = True                             # the next poll tries it again
                        continue
                    rows, stop, old, steps, last, dates = [], "stopped", 0, 0, end, []
                    try:
                        walk = walk_commit_chain(store, end or _call(stable_commit_head, origin.mnembook, channel, store))
                    except Exception:  # noqa: BLE001 - its newest commit cannot be read now
                        left = True
                        continue
                    while steps <= most:
                        try:
                            kuri, commit = next(walk)
                            if kuri == end:
                                continue
                            if kuri in known and kind != "recheck":
                                stop = "joined"
                                break
                            got = self._row(scope, book, channel, kuri, commit)
                        except StopIteration:
                            stop = "start"
                            break
                        except Exception:  # noqa: BLE001 - an unreadable ancestor: what was read is kept, `left` says it
                            break
                        steps, last = steps + 1, kuri
                        dates.append(got[5])
                        if kuri not in known:
                            rows.append(got)
                        t = when(got[5])
                        old = old + 1 if t is not None and t < back_to else 0
                        if until(kuri) if until and kind == "bottom" else kind != "middle" and old >= OLD_IN_A_ROW:
                            stop = "far enough"
                            break
                    left = left or stop == "stopped"
                    known |= {r[3] for r in rows}
                    added += len(rows)
                    with contextlib.closing(self._db()) as con, con:
                        con.executemany("INSERT OR IGNORE INTO commits VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
                        if kind != "middle":
                            con.executemany("INSERT OR IGNORE INTO filled VALUES (?,?,?)", [r[:2] + (r[3],) for r in rows])
                        if stop == "stopped" and last == end:
                            continue                            # nothing more could be read: the end stays as it is
                        con.execute("DELETE FROM ends WHERE archive=? AND book=? AND kuri=?", (scope, book, end))
                        if stop != "joined" and last is not None:
                            con.execute("INSERT OR REPLACE INTO ends VALUES (?,?,?,?,?)",
                                        (scope, book, last, {"start": "start", "far enough": "bottom"}.get(stop, kind), _low(dates)))
            finally:
                shutil.rmtree(dep_dir, ignore_errors=True)
        return {"added": added, "left": left}

    @staticmethod
    def _row(scope: str, book: str, channel: int, kuri: str, commit: dict) -> tuple:
        """What is kept of a commit. Any writer of the book wrote it, so nothing in it is trusted to have the right shape."""
        def text(x) -> Optional[str]:
            return clean(x) if isinstance(x, str) else None

        def number(x) -> Optional[int]:
            return x if isinstance(x, int) and not isinstance(x, bool) and abs(x) < 2 ** 62 else None

        def clean(x: str) -> str:
            return x.encode("utf-8", "replace").decode()        # a lone surrogate can be neither stored nor sent
        summary, docs = commit.get("summary"), commit.get("documents")
        docs = [{k: v for k, v in d.items() if k not in ("path", "change", "kuri") or isinstance(v, str)}
                for d in docs if isinstance(d, dict)] if isinstance(docs, list) else []
        return (scope, book, channel, kuri, number(commit.get("seq")), text(commit.get("committed_at")), text(commit.get("signer")),
                text((summary if isinstance(summary, dict) else {}).get("title")) or text(commit.get("description")) or "",
                clean(json.dumps(docs, ensure_ascii=False)), number(commit.get("size_delta_bytes")))

    # ------------------------------------------------------------------ page

    def page(self, archive: str, cursor: Optional[str] = None, limit: int = 50) -> dict:
        return self._page({self._scope(archive): archive}, cursor, limit)

    def _page(self, scopes: dict, cursor: Optional[str], limit: int) -> dict:
        """`scopes` maps each cache scope (`<archive>/<identity>`) to its archive name."""
        limit = max(1, min(int(limit), 200))
        if not scopes:
            return {"rows": [], "next_cursor": None}
        args: list = list(scopes)
        where = f"archive IN ({','.join('?' * len(scopes))})"
        if cursor:
            try:
                c_at, c_book, c_seq = json.loads(cursor)
                if not (isinstance(c_at, str) and isinstance(c_book, str)
                        and isinstance(c_seq, int)):
                    raise ValueError("cursor is (committed_at, book, seq)")
            except (ValueError, TypeError) as e:
                raise JoinError(f"bad cursor: {e}") from e
            where += (" AND (committed_at < ? OR (committed_at = ? AND (book > ? OR "
                      "(book = ? AND seq < ?))))")
            args += [c_at, c_at, c_book, c_book, c_seq]
        with contextlib.closing(self._db()) as con:
            rows = con.execute(
                f"SELECT book, channel, kuri, seq, committed_at, signer, title, documents, "
                f"size_delta, archive FROM commits WHERE {where} "
                f"ORDER BY committed_at DESC, book ASC, seq DESC LIMIT ?",
                (*args, limit + 1)).fetchall()
        labels: dict = {}
        out = []
        for r in rows[:limit]:
            docs = json.loads(r[7] or "[]")
            counts: dict = {}
            for d in docs:
                counts[d.get("change", "?")] = counts.get(d.get("change", "?"), 0) + 1
            arch = scopes.get(r[9]) or str(r[9]).split("/")[0]
            if arch not in labels:
                labels[arch] = self._labels(arch)
            out.append({"archive": arch, "book": r[0], "book_label": labels[arch].get(r[0]) or r[0],
                        "channel": r[1], "kuri": r[2], "seq": r[3],
                        "committed_at": r[4], "signer": r[5], "title": r[6],
                        "changes": counts, "paths": [d.get("path") for d in docs[:5]],
                        "documents": [{"path": d.get("path"), "kuri": d.get("kuri"), "change": d.get("change")}
                                      for d in docs if d.get("change") in ("added", "modified")][:ROW_DOCS],
                        "size_delta": r[8]})
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = json.dumps([last[4], last[0], last[3]])
        return {"rows": out, "next_cursor": next_cursor}

    def _labels(self, archive: str) -> dict:
        try:
            return {b["uuid"]: b.get("label") for b in self.books.books(archive)}
        except Exception:  # noqa: BLE001 — a label is a nicety; the uuid still shows
            return {}

    # ------------------------------------------------------------------ every archive, one stream

    def _held(self) -> list:
        """The archives this room holds an identity on, by name."""
        out = []
        for a in self.books.archives():
            if a.get("identity"):
                out.append(a["name"])
        return out

    def page_all(self, cursor: Optional[str] = None, limit: int = 50) -> dict:
        scopes = {}
        for a in self._held():
            try:
                scopes[self._scope(a)] = a
            except Exception:  # noqa: BLE001 — an archive whose identity does not read is left out of the stream
                continue
        return self._page(scopes, cursor, limit)

    def names(self) -> dict:
        """{ss58: name} for the identities this room holds, so a row says who by name. A signer this room does
        not hold shows as its address (the page shortens it)."""
        out: dict = {}
        for a in self._held():
            try:
                for i in (self.books.join.who(a).get("identities") or []):
                    if i.get("address"):
                        out[i["address"]] = i.get("label") or i.get("identity")
            except Exception:  # noqa: BLE001
                continue
        return out

    def visit(self) -> Optional[str]:
        """The time of the previous visit to the feed page, then mark this one. The page draws a divider there."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with contextlib.closing(self._db()) as con, con:
            row = con.execute("SELECT value FROM meta WHERE key='visited_at'").fetchone()
            con.execute("INSERT OR REPLACE INTO meta VALUES ('visited_at', ?)", (now,))
        return row[0] if row else None

    def sync_start(self) -> dict:
        """Poll every held archive in the background; one sync at a time. The status says how far it got."""
        with self._sync_lock:
            if self._sync.get("running"):
                return dict(self._sync)
            archives = self._held()
            # each archive's identity is fixed NOW and the poll acts as it: a switch made while the sync runs
            # must not read one identity's books into another's scope
            idents = {}
            for a in archives:
                try:
                    idents[a] = self.books.join.active_identity(a)
                except Exception:  # noqa: BLE001
                    idents[a] = None
            self._sync = {"running": True, "started_at": time.time(), "finished_at": None,
                          "archives": {a: {"state": "waiting", "identity": idents[a]} for a in archives},
                          "new_rows": 0}
        threading.Thread(target=self._sync_run, args=(archives, idents), daemon=True, name="feed-sync").start()
        return self.sync_status()

    def _sync_run(self, archives: list, idents: dict) -> None:
        for a in archives:
            with self._sync_lock:
                self._sync["archives"][a] = {"state": "reading", "books": {}, "identity": idents.get(a)}

            def told(book, result, a=a):
                with self._sync_lock:
                    self._sync["archives"][a].setdefault("books", {})[book] = result
            try:
                if not idents.get(a):
                    raise JoinError("no active identity")
                with self.books.join.acting(a, idents[a]):
                    res = self.poll(a, progress=told)
                entry = {"state": "done", "books": dict(res["books"]), "new_rows": res["new_rows"],
                         "identity": idents[a]}
            except Exception as e:  # noqa: BLE001 — one archive's failure is its own line
                entry = {"state": "error", "error": f"{type(e).__name__}: {e}"}
            with self._sync_lock:
                self._sync["archives"][a] = entry
                self._sync["new_rows"] += entry.get("new_rows", 0)
        with self._sync_lock:
            self._sync["running"] = False
            self._sync["finished_at"] = time.time()

    def sync_status(self) -> dict:
        with self._sync_lock:
            return json.loads(json.dumps(self._sync))
