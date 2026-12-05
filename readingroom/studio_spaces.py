"""Studio: the Reading Room in X, Y, Z + T — the one thing the page cannot read from existing routes.

Studio (`/studio`) draws every chain this room holds as a space, its projects as houses and its books as
pettagams (data) and ledgers (code), and lets a T slider replay when each body was INTRODUCED. Everything
else it needs is already a read route (`/api/archives`, `…/holdings`, `…/list`, `…/history`); what is
missing is a cheap answer to "when did this book begin, and does its history point into another chain?".

`introduced(archive, book)` walks the commit chain from the stable head back to seq 0 through
`HistoryService._commit` (commits are immutable and cached by kuri forever) and remembers the answer by
book: the first commit's `committed_at`, and every `metarium://` reference the walk met, each with the date
of the OLDEST commit that carried it. A later call walks only the commits above the head it last saw.

Read only: nothing here signs, stages or writes to a chain. The only write is the room's own cache.
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import time
from typing import Optional

from .history import MAX_COMMITS, HistoryService
from .session import JoinError

# a metarium URI as the room writes it: metarium://<0x genesis>/<channel>[/<path>]
_METARIUM = re.compile(r"metarium://(0x[0-9a-fA-F]{64})/(\d+)(/[^\s\"'<>\\)]*)?", re.IGNORECASE)
MAX_REFS = 200
DEPOSIT_MIN = 20      # a commit that ADDS at least this many files is a deposit (records arriving in bulk)
MAX_DEPOSITS = 400


def deposit_of(commit: dict) -> Optional[dict]:
    """A bulk arrival: the deepest folder holding every file the commit added, and the files per top-level
    folder. Studio draws a deposit into a parann book as a chest coming to rest in the parann house; its
    origin is a project ONLY when a top-level folder carries that project's name (decided by the renderer)."""
    added = [str(d.get("path") or "") for d in commit.get("documents") or [] if d.get("change") == "added"]
    added = [p for p in added if p.startswith("/")]
    if len(added) < DEPOSIT_MIN:
        return None
    parts = [p.split("/")[1:-1] for p in added]          # each file's folders
    common = parts[0]
    for f in parts[1:]:
        n = 0
        while n < len(common) and n < len(f) and common[n] == f[n]:
            n += 1
        common = common[:n]
    tops: dict = {}
    for f in parts:
        name = f[0] if f else "/"
        tops[name] = tops.get(name, 0) + 1
    summary = commit.get("summary") or {}
    return {"seq": commit.get("seq"), "at": commit.get("committed_at"),
            "title": (summary.get("title") or commit.get("description") or "")[:200],
            "files": len(added), "folder": "/" + "/".join(common),
            "tops": [{"name": k, "files": v} for k, v in sorted(tops.items(), key=lambda kv: -kv[1])[:5]]}


HEAD_TTL = 60.0   # seconds a book's head is trusted before the chain is asked again (one page load asks for all)


class StudioSpacesService:
    def __init__(self, history: HistoryService):
        self.history = history
        self._heads: dict = {}            # (archive, book) -> (monotonic time, head kuri)

    def _db(self) -> sqlite3.Connection:
        con = self.history._db()
        con.execute("CREATE TABLE IF NOT EXISTS studio_introduced (archive TEXT, book TEXT, body TEXT NOT NULL, "
                    "PRIMARY KEY (archive, book))")
        return con

    def _cached(self, archive: str, book: str) -> Optional[dict]:
        with contextlib.closing(self._db()) as con:
            row = con.execute("SELECT body FROM studio_introduced WHERE archive=? AND book=?",
                              (archive, book)).fetchone()
        return json.loads(row[0]) if row else None

    def _keep(self, archive: str, book: str, body: dict) -> None:
        with contextlib.closing(self._db()) as con, con:
            con.execute("INSERT OR REPLACE INTO studio_introduced VALUES (?,?,?)",
                        (archive, book, json.dumps(body)))

    def _head(self, archive: str, book: str) -> Optional[str]:
        """The stable head, asked of the chain at most once a minute per book: a Studio load asks for every
        book in every archive, and each ask stands up a deployment directory."""
        now = time.monotonic()
        hit = self._heads.get((archive, book))
        if hit and now - hit[0] < HEAD_TTL:
            return hit[1]
        head, _root = self.history._head(archive, book)
        self._heads[(archive, book)] = (now, head)
        return head

    @staticmethod
    def refs_in(commit: dict) -> list:
        """Every metarium:// URI a commit carries — in its summary refs or anywhere in its text."""
        found = []
        # ensure_ascii=False: an escaped non-ASCII path (\\u0ba4…) would end the match at its backslash
        for m in _METARIUM.finditer(json.dumps(commit, ensure_ascii=False)):
            path = (m.group(3) or "").rstrip(".,;:!?")      # a ref ending a sentence keeps no punctuation
            uri = f"metarium://{m.group(1).lower()}/{m.group(2)}{path if path != '/' else ''}"
            if uri not in found:
                found.append(uri)
        return found

    def introduced(self, archive: str, book: str) -> dict:
        """`{anchored, first_at, first_seq, exact, head_seq, head_at, refs: [{uri, genesis, channel, at}]}`.

        `exact` is true when the walk reached the commit with no predecessor (seq 0 in every chain kilai
        writes). A walk cut short by the MAX_COMMITS bound reports the oldest commit it read, with
        `exact: false`: the book was introduced on or before that date. A walk cut short by an UNREADABLE
        commit answers the same way but is not remembered, so the next ask tries again."""
        head = self._head(archive, book)
        if not head:
            return {"anchored": False, "note": "no commits yet: the book has not been anchored"}
        cached = self._cached(archive, book)
        if cached and cached.get("head") == head:
            return cached["out"]
        prior = cached["out"] if cached and cached["out"].get("exact") else None
        stop = cached["head"] if prior else None
        store, _kl = self.history._store(archive, book)
        refs: dict = {}
        deposits: list = []
        kuri, n, top, oldest, note = head, 0, None, None, None
        while kuri and kuri != stop and n < MAX_COMMITS:
            try:
                c = self.history._commit(store, kuri)
            except Exception as e:  # noqa: BLE001 — an unreadable ancestor truncates the walk, never fails it
                note = f"history stops at an unreadable commit ({type(e).__name__})"
                break
            n += 1
            top = top or c
            oldest = c
            for uri in self.refs_in(c):
                m = _METARIUM.match(uri)
                # newest → oldest: the last write wins, so `at` ends as the OLDEST commit (of this walk) carrying it
                refs[uri] = {"uri": uri, "genesis": m.group(1), "channel": int(m.group(2)),
                             "at": c.get("committed_at")}
            dep = deposit_of(c)
            if dep:
                deposits.append({**dep, "kuri": kuri})
            kuri = c.get("previous_commit_kuri")
        joined = bool(stop) and kuri == stop
        if joined:
            # the new commits sit on top of the walk already made: its first commit and its refs stand, and a
            # ref it already had keeps its (older) date
            first = {k: prior[k] for k in ("first_at", "first_seq", "exact")}
            for r in prior.get("refs") or []:
                refs[r["uri"]] = r
            deposits += prior.get("deposits") or []
        elif prior and kuri is not None:
            # cut short above an exact walk (bound or unreadable): a worse first date must not replace it
            first = {k: prior[k] for k in ("first_at", "first_seq", "exact")}
        else:
            # a fresh walk, or a head that does not descend from the old one: only what this walk read counts
            first = {"first_at": (oldest or {}).get("committed_at"), "first_seq": (oldest or {}).get("seq"),
                     "exact": kuri is None and note is None}
        out = {"anchored": True, **first,
               "head_seq": (top or {}).get("seq"), "head_at": (top or {}).get("committed_at"),
               "head_kuri": head,
               "refs": sorted(refs.values(), key=lambda r: (r["at"] or "", r["uri"]))[:MAX_REFS],
               "deposits": deposits[:MAX_DEPOSITS]}          # newest first
        if note:
            out["note"] = note
        elif not out["exact"]:
            out["note"] = f"history walked to its bound ({MAX_COMMITS} commits)"
        if not note:              # an unreadable commit may read next time: do not remember a partial answer
            self._keep(archive, book, {"head": head, "out": out})
        return out


def mount_studio_spaces(app, svc: StudioSpacesService) -> None:
    from fastapi.responses import JSONResponse

    #: The 3D view's module, by content hash like every other page asset (tests/test_static_cache.py). The template
    #: is one {% raw %} block (ops/studio_offline.py embeds it as is, and an offline page never loads the 3D view),
    #: so the live route fills the placeholder instead of a Jinja tag.
    XR_PLACEHOLDER = "__STUDIO_XR_URL__"

    @app.get("/studio")
    def studio_page():
        from fastapi.responses import HTMLResponse
        from .server import static_url
        r = app.state.render("studio_spaces.html")
        body = r.body.decode("utf-8").replace(XR_PLACEHOLDER, static_url("studio-xr.js"), 1)
        return HTMLResponse(body, status_code=r.status_code,
                            headers={k: v for k, v in r.headers.items() if k.lower() != "content-length"})

    @app.get("/api/archives/{archive}/books/{book}/studio/introduced")
    def introduced(archive: str, book: str):
        try:
            return svc.introduced(archive, book)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
