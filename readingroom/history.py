"""Statistics and history — the book as the records already describe it.

NOTHING HERE COUNTS BY READING LEAVES. Two record types carry the numbers, and both are the archivist's
universal shapes (the same ones kilai writes and mnem archives are built from):

- the **commit** (`/ytypes/commit/` 2.3.0): `size_bytes` (the book's total after this commit),
  `size_delta_bytes`, `documents[]` (added / modified / removed paths with their kuris), `changed[]` (the
  folders whose kuri moved), `actions_count`, `signer` + `signature`, `summary` (title/body/refs), `policy`.
  Walked newest → oldest by `previous_commit_kuri` (`content.commit.walk_commit_chain`).
- the **folder** (`/ytypes/list/` 2.1.0): `leaf_count` (the subtree's non-folder total, a materialized fold),
  and per item `size` + `ytype`. A folder written before 2.1.0 omits `leaf_count` and item sizes — ABSENT
  MEANS UNKNOWN, never zero, and every total here says which it is.

Commits are immutable, so they cache by kuri forever; the tree census caches by root kuri. Folder yObjs and
commits are cleartext in the store, so a walk over folders is a walk over folder yObjs only — O(folders),
not O(leaves) — and it never needs the book key.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import threading
from typing import Any, Optional

from .books import BookService
from .browse import BrowseService
from .session import JoinError, _call

LIST_YTYPE = "/ytypes/list/"
MAX_COMMITS = 5000           # `path_history`'s own bound — past any real audit view, still a bound
MAX_FOLDERS = 20000          # a census walks folder yObjs; a tree past this is reported as partial
MAX_DEDUP_READS = 5000       # unique bytes reads each leaf record once; a bigger tree reports it unknown


class HistoryService:
    def __init__(self, books: BookService, browse: BrowseService):
        self.books, self.browse = books, browse
        self._db_path = os.path.join(books.root, "history-cache.db")

    # ------------------------------------------------------------------ plumbing

    def _db(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        con = sqlite3.connect(self._db_path, timeout=30)
        con.execute("CREATE TABLE IF NOT EXISTS commits (kuri TEXT PRIMARY KEY, body TEXT NOT NULL)")
        con.execute("CREATE TABLE IF NOT EXISTS census (book TEXT, root TEXT, body TEXT NOT NULL, "
                    "PRIMARY KEY (book, root))")
        return con

    def _store(self, archive: str, book: str):
        """The book's content store through the room's worktree — folder and commit yObjs are cleartext
        there, so no key is involved in a statistics read."""
        kl, _ = self.books.worktree(archive, book)
        return kl._proxy_store(), kl

    def _head(self, archive: str, book: str) -> tuple:
        """`(head_commit_kuri, root_kuri)` — the stable commit head (never a split intermediate) and the
        live root, the way the feed resolves them."""
        from content.commit_root import stable_commit_head
        coords = self.books.coords(archive, book)
        channel = int(coords["channel"])
        dep_dir = self.books._fresh_dep_dir(archive, "hist-")
        try:
            origin, _l, _k, _s = _call(self.books._stacks_for, archive, book, channel, dep_dir)
            store = origin.book_store(book)
            head = _call(stable_commit_head, origin.mnembook, channel, store)
        finally:
            shutil.rmtree(dep_dir, ignore_errors=True)
        # the live root as the index projects it; the head commit's own `root_kuri` is the authority for
        # the census and this is only the fallback when there is no commit yet
        root = (self.books.head(archive, book) or {}).get("root_kuri")
        return head, root

    def _commit(self, store, kuri: str, con: Optional[sqlite3.Connection] = None) -> dict:
        """A commit yObj, from the local cache or the store. `con`: one connection held across a walk."""
        own = con is None
        con = con or self._db()
        try:
            row = con.execute("SELECT body FROM commits WHERE kuri=?", (kuri,)).fetchone()
            if row:
                return json.loads(row[0])
            commit = json.loads(bytes(store.get(kuri)).decode("utf-8"))
            if commit.get("ytype") != "/ytypes/commit/":
                raise JoinError(f"{kuri} is not a commit yObj")
            with con:
                con.execute("INSERT OR IGNORE INTO commits VALUES (?,?)", (kuri, json.dumps(commit)))
            return commit
        finally:
            if own:
                con.close()

    @staticmethod
    def _folder_path(item: dict) -> str:
        """A subfolder ITEM names the folder's list yObj (`/media/.list.yobj`); the folder it stands for is
        the directory above that — what a reader navigates to."""
        y = str(item.get("yobj") or item.get("yobj_name") or "")
        if y.endswith("/.list.yobj"):
            y = y[: -len("/.list.yobj")] or "/"
        return y

    @staticmethod
    def _folder(store, kuri: str) -> Optional[dict]:
        try:
            rec = json.loads(bytes(store.get(kuri)).decode("utf-8"))
        except Exception:  # noqa: BLE001 — absent or not a folder
            return None
        return rec if isinstance(rec, dict) and rec.get("ytype") == LIST_YTYPE else None

    # ------------------------------------------------------------------ commits

    @staticmethod
    def _row(kuri: str, c: dict) -> dict:
        """One commit as the history list shows it — its own statistics, from its own fields."""
        counts = {"added": 0, "modified": 0, "removed": 0}
        for d in c.get("documents") or []:
            k = d.get("change")
            if k in counts:
                counts[k] += 1
        summary = c.get("summary") or {}
        return {"kuri": kuri, "seq": c.get("seq"), "committed_at": c.get("committed_at"),
                "signer": c.get("signer"), "signed": bool(c.get("signature")),
                "title": summary.get("title") or c.get("description") or "",
                "body": summary.get("body"), "refs": summary.get("refs") or [],
                "policy": c.get("policy"), "actions_count": c.get("actions_count"),
                "size_bytes": c.get("size_bytes"), "size_delta_bytes": c.get("size_delta_bytes"),
                "documents": counts, "folders_changed": len(c.get("changed") or []),
                "root_kuri": c.get("root_kuri"), "from_root_kuri": c.get("from_root_kuri"),
                "previous_commit_kuri": c.get("previous_commit_kuri"),
                "audit": bool(summary.get("audit"))}

    def commits(self, archive: str, book: str, before: Optional[str] = None, limit: int = 30) -> dict:
        """A page of the chain, newest first. `before` is a commit kuri: the page starts at ITS previous
        commit (the cursor the last page handed back). An unreadable ancestor ends the page with a note
        rather than an error — the prefix is still history."""
        store, _kl = self._store(archive, book)
        limit = max(1, min(int(limit or 30), 200))
        start = None
        if before:
            start = self._commit(store, before).get("previous_commit_kuri")
            if not start:
                return {"rows": [], "next": None, "head": None, "exhausted": True}
        else:
            start, _root = self._head(archive, book)
            if not start:
                return {"rows": [], "next": None, "head": None, "exhausted": True,
                        "note": "no commits yet — the book has not been anchored"}
        rows, kuri, note = [], start, None
        while kuri and len(rows) < limit:
            try:
                c = self._commit(store, kuri)
            except Exception as e:  # noqa: BLE001 — an unreadable ancestor truncates, never fails
                note = f"history truncated at an unreadable commit ({type(e).__name__})"
                kuri = None
                break
            rows.append(self._row(kuri, c))
            kuri = c.get("previous_commit_kuri")
        out = {"rows": rows, "head": start if not before else None,
               "next": rows[-1]["kuri"] if rows and rows[-1].get("previous_commit_kuri") else None,
               "exhausted": not (rows and rows[-1].get("previous_commit_kuri"))}
        if note:
            out["note"] = note
        return out

    #: commits walked back from the head to find who filed a record; further back is said, not guessed
    FILED_BY_LIMIT = 500

    def filed_by(self, archive: str, book: str, path: str) -> dict:
        """Who filed the record now at `path`: the signer of the NEWEST commit whose documents ADDED it (a later
        edit by someone else does not make it theirs), taken only when that commit's sr25519 signature verifies
        against its signer (a co-writer can type any address into `signer`). `{known: True, signer, commit,
        committed_at, head}`, or `{known: False, why, head}`. Kept per (book, head, path): a head names fixed
        history, so the answer never goes stale."""
        from content.cascade import normalize_path
        path = normalize_path(path)
        store, _kl = self._store(archive, book)
        head, _root = self._head(archive, book)
        key = (archive, book, head, path)
        cache = self.__dict__.setdefault("_filed_by_cache", {})
        if key in cache:
            return cache[key]
        out = self._walk_filed_by(store, head, path)
        out["head"] = head
        if len(cache) > 256:
            cache.clear()
        cache[key] = out
        return out

    def _walk_filed_by(self, store, head: Optional[str], path: str) -> dict:
        from content.cascade import normalize_path
        from content.commit import verify_commit_signature
        kuri, seen = head, 0
        with contextlib.closing(self._db()) as con:
            while kuri and seen < self.FILED_BY_LIMIT:
                try:
                    c = self._commit(store, kuri, con=con)
                except Exception as e:  # noqa: BLE001 — an unreadable ancestor ends the walk, said as such
                    return {"known": False, "why": f"the book's history is unreadable at {kuri} ({type(e).__name__})"}
                seen += 1
                for d in c.get("documents") or []:
                    if not (isinstance(d, dict) and d.get("change") == "added" and isinstance(d.get("path"), str)
                            and normalize_path(d["path"]) == path):
                        continue
                    signer = c.get("signer")
                    if not isinstance(signer, str) or not signer:
                        return {"known": False, "commit": kuri, "why": "the commit that added it names no signer"}
                    if verify_commit_signature(c, _sr25519_verify) is not True:
                        return {"known": False, "commit": kuri,
                                "why": "the commit that added it is not verifiably signed by the address it names"}
                    return {"known": True, "signer": signer, "commit": kuri, "committed_at": c.get("committed_at")}
                kuri = c.get("previous_commit_kuri")
        why = (f"no commit among the newest {self.FILED_BY_LIMIT} added it" if kuri else
               "no commit in the book's history added it")
        return {"known": False, "why": why}

    def last_writer(self, archive: str, book: str, path: str) -> dict:
        """Who wrote the record now at `path` AS IT IS: the signer of the NEWEST commit whose documents added or
        modified it, taken only when that commit's sr25519 signature verifies against its signer. Unlike
        `filed_by`, a later edit by someone else makes it theirs: this is the authorship a license check leans on
        (share_links.py), where a holder re-writing a grant the licensor filed must not keep the licensor's name.
        `{known: True, signer, commit, head}`, or `{known: False, why, head}`. Cached per (book, head, path)."""
        from content.cascade import normalize_path
        path = normalize_path(path)
        store, _kl = self._store(archive, book)
        head, _root = self._head(archive, book)
        key = (archive, book, head, path)
        cache = self.__dict__.setdefault("_last_writer_cache", {})
        if key in cache:
            return cache[key]
        out = self._walk_last_writer(store, head, path)
        out["head"] = head
        if len(cache) > 1024:
            cache.clear()
        cache[key] = out
        return out

    def _walk_last_writer(self, store, head: Optional[str], path: str) -> dict:
        from content.cascade import normalize_path
        from content.commit import verify_commit_signature
        kuri, seen = head, 0
        with contextlib.closing(self._db()) as con:
            while kuri and seen < self.FILED_BY_LIMIT:
                try:
                    c = self._commit(store, kuri, con=con)
                except Exception as e:  # noqa: BLE001 — an unreadable ancestor ends the walk, said as such
                    return {"known": False, "why": f"the book's history is unreadable at {kuri} ({type(e).__name__})"}
                seen += 1
                for d in c.get("documents") or []:
                    if not (isinstance(d, dict) and isinstance(d.get("path"), str)
                            and normalize_path(d["path"]) == path):
                        continue
                    if d.get("change") not in ("added", "modified"):
                        return {"known": False, "commit": kuri, "why": "the newest commit that touched it removed it"}
                    signer = c.get("signer")
                    if not isinstance(signer, str) or not signer:
                        return {"known": False, "commit": kuri, "why": "the commit that wrote it names no signer"}
                    if verify_commit_signature(c, _sr25519_verify) is not True:
                        return {"known": False, "commit": kuri,
                                "why": "the commit that wrote it is not verifiably signed by the address it names"}
                    return {"known": True, "signer": signer, "commit": kuri}
                kuri = c.get("previous_commit_kuri")
        why = (f"no commit among the newest {self.FILED_BY_LIMIT} wrote it" if kuri else
               "no commit in the book's history wrote it")
        return {"known": False, "why": why}

    # ------------------------------------------------------------------ the ancestry index
    #: a safety stop for one indexing walk (a book's whole history, once); content-addressed commits cannot cycle
    INDEX_WALK_LIMIT = 2_000_000

    def _index_db(self, con: sqlite3.Connection) -> None:
        con.execute("CREATE TABLE IF NOT EXISTS anc (book TEXT, kuri TEXT, idx INTEGER, signer TEXT, "
                    "verified INTEGER, PRIMARY KEY (book, kuri))")
        con.execute("CREATE TABLE IF NOT EXISTS anc_head (book TEXT PRIMARY KEY, head TEXT, top INTEGER)")
        con.execute("CREATE TABLE IF NOT EXISTS anc_docs (book TEXT, path TEXT, idx INTEGER, doc_kuri TEXT, "
                    "change TEXT)")
        con.execute("CREATE INDEX IF NOT EXISTS anc_docs_path ON anc_docs (book, path, idx)")

    def _book_lock(self, key: str):
        """One lock PER BOOK, so a big book's first index never stalls another book's lookups."""
        with self.__dict__.setdefault("_locks_guard", threading.Lock()):
            return self.__dict__.setdefault("_index_locks", {}).setdefault(key, threading.Lock())

    def index(self, archive: str, book: str) -> tuple:
        """Bring this book's ANCESTRY INDEX up to its head and return `(book_key, head)`. Every commit reachable
        from the head is recorded once, numbered from the oldest (`idx`), with its signer and whether its sr25519
        signature verifies, and the documents it wrote. A call walks only the commits that are new since the last
        one (it stops at the head it indexed before); the first call walks the whole history once. A head that does
        not descend from the indexed one (a replaced history) rebuilds the index from scratch. So "is this commit in
        this book's history" and "who last wrote this path" are lookups, never a bounded walk that a busy book
        outgrows."""
        from content.cascade import normalize_path
        from content.commit import verify_commit_signature
        key = f"{archive}/{book}"
        store, _kl = self._store(archive, book)
        head, _root = self._head(archive, book)
        with self._book_lock(key), contextlib.closing(self._db()) as con:
            self._index_db(con)
            while True:
                row = con.execute("SELECT head, top FROM anc_head WHERE book=?", (key,)).fetchone()
                if row and row[0] == head:
                    return key, head
                new, kuri, met = [], head, False
                while kuri:
                    if row and kuri == row[0]:
                        met = True
                        break
                    if len(new) >= self.INDEX_WALK_LIMIT:
                        raise JoinError(f"the history of {book} is longer than {self.INDEX_WALK_LIMIT} commits")
                    c = self._commit(store, kuri, con=con)
                    new.append((kuri, c))
                    kuri = c.get("previous_commit_kuri")
                rows = []
                for i, (k, c) in enumerate(reversed(new)):
                    signer = c.get("signer") if isinstance(c.get("signer"), str) else ""
                    ok = bool(signer) and verify_commit_signature(c, _sr25519_verify) is True
                    docs = [(normalize_path(d["path"]), d.get("kuri") or "", d.get("change") or "")
                            for d in (c.get("documents") or [])
                            if isinstance(d, dict) and isinstance(d.get("path"), str)]
                    rows.append((k, signer, int(ok), docs))
                # the write: take the write lock FIRST, then re-read what was indexed. Another process (the CLI, a
                # second server) may have indexed since this walk began; then its numbering is the one to extend,
                # so start again from it rather than write an `idx` order built on a stale head.
                con.execute("BEGIN IMMEDIATE")
                try:
                    now = con.execute("SELECT head, top FROM anc_head WHERE book=?", (key,)).fetchone()
                    if (now or (None, None)) != (row or (None, None)):
                        con.rollback()
                        continue
                    if row and not met:          # not a descendant of what was indexed: start again
                        con.execute("DELETE FROM anc WHERE book=?", (key,))
                        con.execute("DELETE FROM anc_docs WHERE book=?", (key,))
                    base = row[1] if (row and met) else -1
                    for i, (k, signer, ok, docs) in enumerate(rows):
                        idx = base + 1 + i
                        con.execute("INSERT OR REPLACE INTO anc VALUES (?,?,?,?,?)", (key, k, idx, signer, ok))
                        for path, dk, change in docs:
                            con.execute("INSERT INTO anc_docs VALUES (?,?,?,?,?)", (key, path, idx, dk, change))
                    top = base + len(rows) if rows else (row[1] if row else -1)
                    con.execute("INSERT OR REPLACE INTO anc_head VALUES (?,?,?)", (key, head, top))
                    con.commit()
                except BaseException:
                    con.rollback()
                    raise
                break
        return key, head

    def writer_of(self, archive: str, book: str, path: str) -> dict:
        """Who wrote the record now at `path`, from the ancestry index (no bounded walk): the signer of the newest
        commit in the book's history that touched it, when that commit added or modified it and its signature
        verifies. `{known: True, signer, commit}` or `{known: False, why}`."""
        from content.cascade import normalize_path
        key, _head = self.index(archive, book)
        with contextlib.closing(self._db()) as con:
            row = con.execute("SELECT d.change, a.kuri, a.signer, a.verified FROM anc_docs d JOIN anc a "
                              "ON a.book=d.book AND a.idx=d.idx WHERE d.book=? AND d.path=? "
                              "ORDER BY d.idx DESC LIMIT 1", (key, normalize_path(path))).fetchone()
        if not row:
            return {"known": False, "why": "no commit in the book's history wrote it"}
        change, commit, signer, ok = row
        if change not in ("added", "modified"):
            return {"known": False, "commit": commit, "why": "the newest commit that touched it removed it"}
        if not ok:
            return {"known": False, "commit": commit, "why": "the commit that wrote it is not verifiably signed"}
        return {"known": True, "signer": signer, "commit": commit}

    def written_under(self, archive: str, book: str, prefix: str) -> list:
        """Every write in this book's history to a path that starts with `prefix`, oldest first, from the ancestry index:
        `{path, kuri, change, commit, signer, verified, staged}`. `staged`: the commit says how many staged changes it was
        made from, so it is its signer's own word; one without that (a merge) may carry what somebody else wrote."""
        key, _head = self.index(archive, book)
        store, _kl = self._store(archive, book)
        with contextlib.closing(self._db()) as con:
            rows = con.execute("SELECT d.path, d.doc_kuri, d.change, a.kuri, a.signer, a.verified FROM anc_docs d JOIN anc a "
                               "ON a.book=d.book AND a.idx=d.idx WHERE d.book=? AND d.path>=? AND d.path<? ORDER BY d.idx",
                               (key, prefix, prefix + "\U0010ffff")).fetchall()
            staged = {c: bool(self._commit(store, c, con=con).get("actions_count")) for c in {r[3] for r in rows}}
        return [{"path": p, "kuri": k, "change": ch, "commit": c, "signer": s, "verified": bool(v), "staged": staged[c]}
                for p, k, ch, c, s, v in rows]

    def version_at(self, archive: str, book: str, path: str, uuid: str, commit: str) -> dict:
        """The record with `uuid` AS COMMIT `commit` WROTE IT at `path`. The commit must be in THIS book's history
        (the ancestry index: a commit of another book or of a branch the head does not descend from is refused),
        verifiably signed, and must have added or modified `path`; the document's own kuri in it is read, so a
        later edit or delete of the path changes nothing. `{known: True, record, signer, commit}` or
        `{known: False, why}`. A verified answer is kept (history does not change)."""
        from content.cascade import normalize_path
        path = normalize_path(path)
        memo = self.__dict__.setdefault("_version_memo", {})
        key, head = self.index(archive, book)
        mk = (archive, book, head, commit, path, uuid)     # keyed on the tip: a rewind past the commit must not hit
        if mk in memo:
            return memo[mk]
        with contextlib.closing(self._db()) as con:
            row = con.execute("SELECT idx, signer, verified FROM anc WHERE book=? AND kuri=?", (key, commit)).fetchone()
            if not row:
                return {"known": False, "why": "that commit is not in this book's history"}
            idx, signer, ok = row
            if not ok:
                return {"known": False, "why": "that commit is not verifiably signed by the address it names"}
            docs = con.execute("SELECT doc_kuri, change FROM anc_docs WHERE book=? AND idx=? AND path=?",
                               (key, idx, path)).fetchall()
        _store, kl = self._store(archive, book)
        for doc_kuri, change in docs:
            if change not in ("added", "modified") or not doc_kuri:
                continue
            try:
                rec = json.loads(BrowseService._bytes_at_kuri(kl, doc_kuri).decode("utf-8"))
            except Exception:  # noqa: BLE001 — an unreadable document is not this version
                continue
            if isinstance(rec, dict) and rec.get("uuid") == uuid:
                out = {"known": True, "record": rec, "signer": signer, "commit": commit}
                if len(memo) > 4096:
                    memo.clear()
                memo[mk] = out
                return out
        return {"known": False, "why": "that commit did not write this version at this path"}

    def commit(self, archive: str, book: str, kuri: str) -> dict:
        """ONE commit with what it changed, sized: for each document the leaf's bytes at the new root and
        at the previous root (read off the parent folder yObjs — the item carries `size`), and for each
        changed folder its `leaf_count` before and after. Absent sizes read as unknown, never zero."""
        store, _kl = self._store(archive, book)
        c = self._commit(store, kuri)
        row = self._row(kuri, c)
        row["full"] = c
        new_root, old_root = c.get("root_kuri"), c.get("from_root_kuri")
        folder_cache: dict = {}

        def item_at(root: Optional[str], path: str) -> Optional[dict]:
            """The parent folder's item for `path` at `root`, or None."""
            if not root:
                return None
            from content import navigate
            parent = path.rsplit("/", 1)[0] or "/"
            key = (root, parent)
            if key not in folder_cache:
                try:
                    fk = navigate.resolve(store, root, parent)
                    folder_cache[key] = self._folder(store, fk)
                except Exception:  # noqa: BLE001 — a folder gone in this root
                    folder_cache[key] = None
            fol = folder_cache[key]
            if not fol:
                return None
            for it in fol.get("items") or []:
                if it.get("yobj") == path:
                    return it
            return None

        docs = []
        for d in c.get("documents") or []:
            path = d.get("path")
            now, before = item_at(new_root, path), item_at(old_root, path)
            size_now = (now or {}).get("size") if d.get("change") != "removed" else None
            size_before = (before or {}).get("size") if d.get("change") != "added" else None
            delta = None
            if d.get("change") == "added" and size_now is not None:
                delta = size_now
            elif d.get("change") == "removed" and size_before is not None:
                delta = -size_before
            elif size_now is not None and size_before is not None:
                delta = size_now - size_before
            docs.append({"path": path, "kuri": d.get("kuri"), "change": d.get("change"),
                         "ytype": (now or before or {}).get("ytype"),
                         "size": size_now, "size_before": size_before, "size_delta": delta,
                         "folder": path.rsplit("/", 1)[0] or "/"})
        folders = []
        for ch in c.get("changed") or []:
            after = self._folder(store, ch.get("kuri")) if ch.get("kuri") else None
            before = self._folder(store, ch.get("previous_kuri")) if ch.get("previous_kuri") else None
            folders.append({"path": ch.get("path"), "kuri": ch.get("kuri"), "previous_kuri": ch.get("previous_kuri"),
                            "leaf_count": (after or {}).get("leaf_count"),
                            "leaf_count_before": (before or {}).get("leaf_count"),
                            "items": len((after or {}).get("items") or []) if after else None,
                            "items_before": len((before or {}).get("items") or []) if before else None,
                            "new_folder": ch.get("previous_kuri") is None})
        folders.sort(key=lambda f: (f["path"] or "").count("/"))
        row["documents_detail"] = docs
        row["folders_detail"] = folders
        return row

    # ------------------------------------------------------------------ the tree census

    def census(self, archive: str, book: str, root: str) -> dict:
        """The current tree as its folder yObjs describe it — walked over FOLDERS ONLY (each folder yObj lists
        its children with ytype, size, and a subfolder's leaf_count). The counts read no leaf; only `unique_bytes`
        reads each record once (`_unique_bytes`). Cached by root kuri:
        a root is immutable, so its census is too."""
        with contextlib.closing(self._db()) as con:
            row = con.execute("SELECT body FROM census WHERE book=? AND root=?", (book, root)).fetchone()
        if row and "unique_bytes" in json.loads(row[0]):
            return json.loads(row[0])
        store, kl = self._store(archive, book)
        by_ytype: dict = {}
        sized: list = []             # (leaf kuri, size) for every sized leaf — unique bytes reads these
        folders_seen = 0
        leaves = 0
        bytes_known = 0
        unsized = 0
        tops: dict = {}
        partial = False
        root_folder = self._folder(store, root)
        if not root_folder:
            raise JoinError("the root is not a folder yObj — nothing to count")

        # depth-first over folder yObjs; each subtree's (leaves, bytes, unsized) folds upward so the root's
        # direct subfolders get subtree totals without a second walk
        def walk(kuri: str, depth: int) -> tuple:
            nonlocal folders_seen, leaves, bytes_known, unsized, partial
            fol = self._folder(store, kuri)
            if fol is None:
                partial = True
                return 0, 0, 0
            folders_seen += 1
            if folders_seen > MAX_FOLDERS:
                partial = True
                return 0, 0, 0
            sub_leaves = sub_bytes = sub_unsized = 0
            for it in fol.get("items") or []:
                if it.get("ytype") == LIST_YTYPE:
                    if it.get("kuri"):
                        a, b, u = walk(it["kuri"], depth + 1)
                        sub_leaves += a; sub_bytes += b; sub_unsized += u
                    else:
                        partial = True
                else:
                    sub_leaves += 1
                    leaves += 1
                    name = it.get("ytype_name") or (it.get("ytype") or "?").strip("/").split("/")[-1]
                    slot = by_ytype.setdefault(name, {"records": 0, "bytes": 0, "unsized": 0})
                    slot["records"] += 1
                    if isinstance(it.get("size"), int):
                        slot["bytes"] += it["size"]; sub_bytes += it["size"]; bytes_known += it["size"]
                        sized.append((it.get("kuri"), it["size"]))
                    else:
                        slot["unsized"] += 1; sub_unsized += 1; unsized += 1
            return sub_leaves, sub_bytes, sub_unsized

        for it in root_folder.get("items") or []:
            if it.get("ytype") == LIST_YTYPE and it.get("kuri"):
                a, b, u = walk(it["kuri"], 1)
                tops[self._folder_path(it)] = {
                    "path": self._folder_path(it), "leaf_count": it.get("leaf_count"), "leaves_walked": a,
                    "bytes": b, "unsized": u,
                    "items": len((self._folder(store, it["kuri"]) or {}).get("items") or [])}
        # the root's own direct leaves
        for it in root_folder.get("items") or []:
            if it.get("ytype") != LIST_YTYPE:
                leaves += 1
                name = it.get("ytype_name") or (it.get("ytype") or "?").strip("/").split("/")[-1]
                slot = by_ytype.setdefault(name, {"records": 0, "bytes": 0, "unsized": 0})
                slot["records"] += 1
                if isinstance(it.get("size"), int):
                    slot["bytes"] += it["size"]; bytes_known += it["size"]
                    sized.append((it.get("kuri"), it["size"]))
                else:
                    slot["unsized"] += 1; unsized += 1
        folders_seen += 1   # the root itself
        unique = self._unique_bytes(kl, sized)
        out = {"root": root, "leaf_count": root_folder.get("leaf_count"), "leaves_walked": leaves,
               "folders": folders_seen, "bytes_known": bytes_known, "unsized_leaves": unsized,
               "unique_bytes": unique["bytes"], "shared_records": unique["shared_records"],
               "unique_note": unique["note"],
               "by_ytype": dict(sorted(by_ytype.items(), key=lambda kv: -kv[1]["records"])),
               "top_folders": sorted(tops.values(), key=lambda t: t["path"] or ""), "partial": partial,
               "note": ("absent counts and sizes are UNKNOWN, not zero — a folder written before "
                        "list 2.1.0 carries neither; it fills in the next time that folder is touched. "
                        "Bytes here are TREE bytes (the leaves a folder holds); media a record points at by "
                        "address lives in the store and is counted on the record, not the folder")}
        with contextlib.closing(self._db()) as con, con:
            con.execute("INSERT OR REPLACE INTO census VALUES (?,?,?)", (book, root, json.dumps(out)))
        return out

    @staticmethod
    def _unique_bytes(kl, sized: list) -> dict:
        """The tree's bytes with each piece of content counted ONCE.

        `bytes_known` sums every leaf's size, and a record's size is the media it holds (its source plus
        derivatives). Two records over the same media — the same video filed under two themes — both carry
        it, so the per-record sum counts it twice although the store keeps it once. Here records are keyed
        by `source.ypath` (the store address of what they point at): the first record of each key counts,
        later ones are `shared_records`. A record with no source is its own key. This reads each leaf
        record once, so it is bounded; past the bound, or on an unreadable leaf, it reports UNKNOWN (None),
        never a guess."""
        if len(sized) > MAX_DEDUP_READS:
            return {"bytes": None, "shared_records": None,
                    "note": f"not computed — more than {MAX_DEDUP_READS} records to read"}
        seen: set = set()
        total = shared = 0
        for kuri, size in sized:
            key = kuri
            if kuri:
                try:
                    raw = BrowseService._bytes_at_kuri(kl, kuri)
                except Exception as e:  # noqa: BLE001 — reported, never folded in as a guess
                    return {"bytes": None, "shared_records": None,
                            "note": f"not computed — a record could not be read ({type(e).__name__})"}
                try:
                    rec = json.loads(raw)
                except ValueError:
                    rec = None           # a plain file leaf, not a record: its bytes are its own content
                key = ((rec.get("source") or {}).get("ypath") if isinstance(rec, dict) else None) or kuri
            if key in seen:
                shared += 1
                continue
            seen.add(key)
            total += size
        return {"bytes": total, "shared_records": shared,
                "note": "each piece of content counted once, by the store address its record points at"}

    def folder_stats(self, archive: str, book: str, kuri: str) -> dict:
        """ONE folder's statistics off its own yObj (direct) plus its subtree (a bounded walk) — what the
        context panel shows for a selected folder."""
        store, _kl = self._store(archive, book)
        fol = self._folder(store, kuri)
        if not fol:
            raise JoinError(f"{kuri} is not a folder yObj")
        items = fol.get("items") or []
        direct_leaves = [i for i in items if i.get("ytype") != LIST_YTYPE]
        subfolders = [i for i in items if i.get("ytype") == LIST_YTYPE]
        by_ytype: dict = {}
        direct_bytes, unsized = 0, 0
        for it in direct_leaves:
            name = it.get("ytype_name") or (it.get("ytype") or "?").strip("/").split("/")[-1]
            slot = by_ytype.setdefault(name, {"records": 0, "bytes": 0})
            slot["records"] += 1
            if isinstance(it.get("size"), int):
                slot["bytes"] += it["size"]; direct_bytes += it["size"]
            else:
                unsized += 1
        return {"kuri": kuri, "label": fol.get("label"), "leaf_count": fol.get("leaf_count"),
                "items": len(items), "direct_leaves": len(direct_leaves), "subfolders": len(subfolders),
                "direct_bytes": direct_bytes, "unsized": unsized, "by_ytype": by_ytype,
                "subfolder_counts": [{"path": self._folder_path(s), "leaf_count": s.get("leaf_count")}
                                     for s in subfolders]}

    # ------------------------------------------------------------------ the book-wide view

    def stats(self, archive: str, book: str) -> dict:
        """Book-wide statistics: the whole commit chain folded (commits, signers, documents by change, the
        size series) beside the latest commit and the current tree's census."""
        store, _kl = self._store(archive, book)
        head, live_root = self._head(archive, book)
        out: dict = {"book": book, "head": head, "root": live_root}
        if not head:
            out["history"] = None
            out["note"] = "no commits yet — the book has not been anchored"
            return out
        totals = {"commits": 0, "added": 0, "modified": 0, "removed": 0, "actions": 0, "signed": 0}
        signers: dict = {}
        series: list = []
        first_at = last_at = None
        kuri, latest, truncated = head, None, None
        while kuri and totals["commits"] < MAX_COMMITS:
            try:
                c = self._commit(store, kuri)
            except Exception as e:  # noqa: BLE001
                truncated = f"chain truncated at an unreadable commit ({type(e).__name__})"
                break
            row = self._row(kuri, c)
            if latest is None:
                latest = row
            totals["commits"] += 1
            for k in ("added", "modified", "removed"):
                totals[k] += row["documents"][k]
            totals["actions"] += int(c.get("actions_count") or 0)
            totals["signed"] += 1 if c.get("signature") else 0
            if c.get("signer"):
                signers[c["signer"]] = signers.get(c["signer"], 0) + 1
            if isinstance(c.get("size_bytes"), int):
                series.append([c.get("seq"), c["size_bytes"], c.get("committed_at")])
            last_at = last_at or c.get("committed_at")
            first_at = c.get("committed_at") or first_at
            kuri = c.get("previous_commit_kuri")
        series.reverse()
        out["history"] = {"totals": totals, "signers": signers, "first_at": first_at, "last_at": last_at,
                          "size_series": series, "truncated": truncated,
                          "bounded": totals["commits"] >= MAX_COMMITS}
        out["latest"] = latest
        root = (latest or {}).get("root_kuri") or live_root
        try:
            out["tree"] = self.census(archive, book, root) if root else None
        except JoinError as e:
            out["tree"] = None
            out["tree_error"] = str(e)
        return out


def _sr25519_verify(address: str, message: bytes, signature: str) -> bool:
    """`verify(address, message, signature_hex)` for `content.commit.verify_commit_signature`."""
    try:
        from substrateinterface import Keypair
        sig = bytes.fromhex(str(signature).removeprefix("0x"))      # build_commit stores bare hex
        return bool(Keypair(ss58_address=address).verify(message, sig))
    except Exception:  # noqa: BLE001 — a malformed address or signature does not verify
        return False
