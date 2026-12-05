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
import shutil
import sqlite3
from typing import Optional

import threading
import time
from datetime import datetime, timezone

from .books import BookService
from .session import JoinError, _call

FIRST_WALK = 40           # a book seen for the first time: its newest commits only (each is a remote read)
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
                            out["books"][book] = "no commits"
                            continue
                        with contextlib.closing(self._db()) as con:
                            mark = con.execute(
                                "SELECT head FROM marks WHERE archive=? AND book=?",
                                (scope, book)).fetchone()
                        # the mark records the chain root read BEFORE this head: the head read after it is at least as
                        # new, so an equal root next time means nothing landed that this walk did not see
                        if mark and mark[0] == head:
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
            if first and len(rows) >= FIRST_WALK:
                truncated = f"first look: the newest {FIRST_WALK} commits; older history is not loaded"
                break
            summary = commit.get("summary") or {}
            rows.append((scope, book, channel, kuri, commit.get("seq"),
                         commit.get("committed_at"), commit.get("signer"),
                         summary.get("title") or commit.get("description") or "",
                         json.dumps(commit.get("documents") or []),
                         commit.get("size_delta_bytes")))
        with contextlib.closing(self._db()) as con, con:
            con.executemany("INSERT OR IGNORE INTO commits VALUES (?,?,?,?,?,?,?,?,?,?)",
                            rows)
        return len(rows), truncated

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
