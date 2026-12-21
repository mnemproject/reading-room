"""`GET /api/archives/{archive}/identities/{identity}/pq-status`: which wrap scheme each key held by one identity uses.

Read-only in what it returns, and it returns only what `pq_status.build` returns: counts, scheme names, book names,
one-line verdicts. The identity's keys are opened inside this process the way the room already opens them for every
read, and nothing secret is put in the response, a log line or an exception message (a failure is reported as its TYPE
only). Reading a principal book builds the same worktree any read of it builds; that is the room's existing pattern.

SCOPE: the route acts as the identity the PATH names, which no other GET does. An inbox processor is checked by the
server only against the identity pinned for the request, so a processor call is refused here unless the path names
that same identity."""
from __future__ import annotations

import json
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import pq_status
from .books import BookService
from .browse import BrowseService
from .session import JoinError, JoinService

#: Bounds on a walk of the principal book's /keyring tree, so a hostile or huge listing cannot hang a worker:
#: leaves read, folders visited, pages per folder. Hitting any of them is SAID in the response, never silent.
MAX_GRANT_LEAVES = 500
MAX_FOLDERS = 400
MAX_PAGES = 20
PAGE = 200


def _grant_envelopes(browse: BrowseService, books: BookService, archive: str) -> tuple:
    """`({book_uuid: merged grants envelope}, [notes])` from the PUBLIC grants leaves under `/keyring` in the acting
    identity's principal book (flat `/keyring/<book>.yobj` and the role-grouped layout both). A folder or leaf that will
    not read is skipped, and every way the walk can be incomplete adds a note."""
    from content.keygrants import keyring_book_of, merge_grants
    notes: list = []
    pb = books.principal_book(archive)
    if not pb:
        return {}, ["no principal book is known for this identity, so no grants leaves were read"]
    leaves: list = []
    seen: set = set()
    stack = ["/keyring"]
    folders = 0
    while stack:
        folder = stack.pop()
        if folder in seen:
            continue
        seen.add(folder)
        folders += 1
        if folders > MAX_FOLDERS:
            notes.append(f"stopped after {MAX_FOLDERS} folders under /keyring: later grants were not read")
            break
        cursor, pages = None, 0
        while True:
            try:
                listing = browse.list_folder(archive, pb["book"], folder, cursor, PAGE)
            except JoinError:
                notes.append("the principal book's /keyring could not be listed (it may not exist yet)"
                             if folder == "/keyring" else f"one folder under /keyring could not be listed")
                break
            for e in listing.get("entries") or []:
                path = e.get("path")
                if not path or path == folder:
                    continue
                if e.get("is_folder"):
                    stack.append(path)
                elif str(path).endswith(".yobj"):
                    leaves.append(path)
            pages += 1
            cursor = listing.get("next_cursor")
            if not cursor:
                break
            if pages >= MAX_PAGES:
                notes.append(f"stopped after {MAX_PAGES} pages of one folder under /keyring: later grants were not read")
                break
        if len(leaves) >= MAX_GRANT_LEAVES:
            notes.append(f"stopped after {MAX_GRANT_LEAVES} grants leaves: later grants were not read")
            leaves = leaves[:MAX_GRANT_LEAVES]
            break
    by_book: dict = {}
    kl, _ = books.worktree(archive, pb["book"])
    skipped = 0
    for path in leaves:
        try:
            book = keyring_book_of(path)
            by_book.setdefault(book, []).append(json.loads(browse._leaf_bytes(kl, path)))
        except Exception:  # noqa: BLE001 — one unreadable leaf must not hide the others; counted, never quoted
            skipped += 1
    if skipped:
        notes.append(f"{skipped} grants leaf(s) could not be read")
    merged = {}
    for book, recs in by_book.items():
        env = merge_grants(recs, book)
        if env is not None:
            merged[book] = env
    return merged, notes


def status_for(join: JoinService, books: BookService, browse: BrowseService, archive: str, identity: str) -> dict:
    """The status of `identity`, read AS that identity. Raises JoinError when the room holds no such identity."""
    with join.acting(archive, identity):
        born = join.born_native(archive, identity)
        words_missing = join.pq_words_missing(archive, identity)
        public = join.public(archive, identity) or {}
        own_pub = public.get("enc_public_hex")
        principal = browse.published_principal(archive)
        hybrid = pq_status.hybrid_entry_status(principal, own_pub)
        response = join.join_response(archive, identity)
        if not isinstance(response, dict):
            response = {}
        notes: list = []
        try:
            grants, notes = _grant_envelopes(browse, books, archive)
        except Exception as e:  # noqa: BLE001 — the TYPE only: the text may come from reading a key file
            grants, notes = {}, [f"the grants leaves could not be read ({type(e).__name__})"]
        try:
            coords = join._read(archive, "books.json") or {}
        except Exception:  # noqa: BLE001 — labels are a courtesy; a corrupt books.json must not fail the status
            coords = {}
        if not isinstance(coords, dict):
            coords = {}
    inline = {pq_status.entry_book(r) for r in (response.get("keyring") or []) if isinstance(r, dict)}
    triples = []
    for book in sorted((set(grants) | inline) - {""}):
        info = coords.get(book)
        label = info.get("label") if isinstance(info, dict) else None
        triples.append((book, label, grants.get(book)))
    out = pq_status.build(born_native=born, pq_words_present=not words_missing, hybrid=hybrid,
                          join_response=response, grants_by_book=triples, own_public_hex=own_pub,
                          grants_notes=notes)
    if notes:
        out["grants_notes"] = notes
    return out


def mount_pq_status(app: FastAPI, join: JoinService, books: BookService, browse: BrowseService) -> None:
    @app.get("/api/archives/{archive}/identities/{identity}/pq-status")
    def pq_status_route(request: Request, archive: str, identity: str):
        try:
            if identity not in join.identities(archive):
                return JSONResponse(status_code=404, content={"error": f"{archive}: this room holds no identity "
                                                                        f"{identity!r}"})
            if getattr(request.state, "room_processor", None) and identity != join.active_identity(archive):
                # the server checked this processor only against the identity pinned for the request
                return JSONResponse(status_code=403, content={"error": "an inbox processor may read the PQ status of "
                                                                       "the identity it acts for, not another one"})
            return status_for(join, books, browse, archive, identity)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
