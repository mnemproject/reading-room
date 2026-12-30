"""Browse routes: listings, record detail, the raw-yObj read, the media/download route
(Range-capable)."""
from __future__ import annotations

import re

from typing import Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .browse import BrowseService
from .channel_viewer.media import media_response
from .session import JoinError

# the whole grammar of a content address, and the only thing the yobj route reads
_KURI = re.compile(r"^blake3://[0-9a-f]{64}$")


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_browse(app: FastAPI, svc: BrowseService, code=None) -> None:
    @app.get("/browse", response_class=HTMLResponse)
    def browse_link() -> HTMLResponse:
        """The archive browser's DEEP LINK (R3): `/browse#archive=…&book=…&path=…[&mint=1]`. The fragment never
        reaches the server, so the page reads it, checks this identity can read the record, and goes to the
        book's browse page at it (with the Mint sheet open for `mint=1`), or says plainly why it cannot."""
        return app.state.render("browse_link.html")

    @app.get("/browse/{archive}/{book}", response_class=HTMLResponse)
    def browse_page(archive: str, book: str, view: str = "") -> HTMLResponse:
        """One page, TWO views. A CODEBOOK (a book carrying kilai's `/repo/meta/repo.yobj`) opens
        in the code view; every other book opens in the folder view. `?view=code|folder` is the
        deep link, and it wins over the book's kind.

        The default is decided HERE rather than in the browser so the served HTML is already the
        right view: a page that rendered folder tiles and then swapped to code on load would flash
        the wrong surface on every open of a repository, and nothing in the HTML would say which
        view the book belongs in."""
        try:
            svc.books.mark_seen(archive, book)      # opening a newly granted book is reading the news
        except Exception:  # noqa: BLE001 — a badge must never take the book's own page down
            pass
        is_code = bool(code and code.is_codebook(archive, book))
        try:
            incomplete = bool(is_code and code.incomplete_repo(archive, book))
        except Exception:  # noqa: BLE001 — the same rule as the badge above: never take the book's own page down
            incomplete = False
        if incomplete:
            is_code = False          # no branch to read: the code view would only say "unknown branch main"
        chosen = view if view in ("code", "folder") else ("code" if is_code else "folder")
        if incomplete:
            chosen = "folder"
        identity = svc.books.book_identity(archive, book)
        return app.state.render("browse.html", archive=archive, book=book,
                                is_codebook=is_code, incomplete_repo=incomplete, view=chosen, identity=identity)

    @app.post("/api/archives/{archive}/books/{book}/seen")
    def seen(archive: str, book: str):
        """Dismiss a book's "new" badge without opening it — for the acting identity only."""
        try:
            return {"book": book, "cleared": svc.books.mark_seen(archive, book)}
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/list")
    def list_folder(archive: str, book: str, folder: str = "/", cursor: str = ""):
        try:
            return svc.list_folder(archive, book, folder, cursor or None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/records")
    def records(archive: str, book: str, kuris: str = Form("")):
        """The folder's records in ONE batch (newline-separated listing kuris) → {records, errors}; warms
        the thumbnails behind them so the tiles' <img> requests are cache hits."""
        try:
            return svc.read_records(archive, book, [k.strip() for k in kuris.split("\n") if k.strip()])
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/record")
    def record(archive: str, book: str, path: str, kuri: Optional[str] = None):
        # `kuri` = the leaf's address from the index listing → a store-only read (no chain, no walk)
        try:
            return svc.read_record(archive, book, path, kuri)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/collect-keys")
    def collect_keys(archive: str, identity: str = ""):
        """Unwrap every content key the custodian sealed to this operator (the `/keyring/**` grants leaves
        in their principal book) into the room's keyring — the half of a grant the CLI's collect-keys did.
        `?identity=` collects for that identity rather than the active one (the join wizard names its own).
        `v1_for_born_native` in the answer lists the books collected from a v1 (not post-quantum) grant although the
        identity was born post-quantum native; the keys are kept, and the pages say so."""
        try:
            if identity.strip():
                with svc.books.join.acting(archive, identity.strip()):
                    return svc.collect_keys(archive)
            return svc.collect_keys(archive)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/yobj")
    def yobj(archive: str, book: str, kuri: str = ""):
        """The raw stored object a listing entry names — the one place the operator sees what
        is IN the book rather than the panel's rendering of it. The shape is checked here so a
        typo comes back as a refusal the panel can print, never a store error."""
        if not _KURI.match(kuri or ""):
            return _err(JoinError("a content address is required, of the form "
                                  "blake3://<64 hex characters>"))
        try:
            return svc.read_yobj(archive, book, kuri)
        except JoinError as e:
            return _err(e)

    @app.get("/media/{archive}/{book}")
    def media(archive: str, book: str, request: Request, path: str = "", kuri: str = "",
              download: int = 0, type_hint: str = "", leaf: str = ""):
        """Unsealed bytes for the browser: content-type from the path, Range/206 for
        seeking, attachment disposition on download=1. Never an executable type inline;
        nosniff + a no-op CSP + same-origin resource policy on every response.

        `type_hint` — a yObj's `source.mime_type`. The media a record points at lives under a
        content-addressed, opaque name (`files/blake3/…/<hash>.ydata`), so a guess from the path
        is always octet-stream; the record knows what it is. The hint feeds the SAME inline gate
        in `channel_viewer.media`, so a hinted `text/html` still ships as an octet-stream download."""
        # `kuri=` reads the media a record points at by content address (its `source.ypath` is the
        # store's object name, not a tree path); `path=` reads a tree leaf. One or the other.
        # `leaf=` beside `path=` is that leaf's address as a listing gave it, which saves walking the tree to it.
        if leaf and not _KURI.match(leaf):
            return _err(JoinError("a content address is required, of the form blake3://<64 hex characters>"))
        try:
            if kuri:
                data, ctype = svc.read_kuri_bytes(archive, book, kuri, name_hint=path)
            elif path:
                data, ctype = svc.read_bytes(archive, book, path, leaf)
            else:
                return JSONResponse(status_code=400, content={"error": "path or kuri is required"})
        except JoinError as e:
            return _err(e)
        making = getattr(app.state, "making", None)
        if making is not None:
            making.note_served(archive, book, kuri=kuri, path=path, data=data)   # what a project's check compares with (making.py)
        if not path:
            path = kuri.replace("blake3://", "") or "download.bin"
        # the gate, the type, Range and the headers: the shared channel viewer's response (one code base, §6b)
        return media_response(data, ctype, name=path, download=download, type_hint=type_hint,
                              range_header=request.headers.get("range"))

    app.state.serve_media = media      # a share link serves its files through this same gate (share_links_api)
