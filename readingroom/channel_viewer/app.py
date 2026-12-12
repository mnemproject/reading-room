"""The single-channel viewer: a read-only web app over ONE channel (mnembyte-hosting-design §6b).

    create_viewer_app(reader) -> FastAPI

It serves the browse view — the folder listing with breadcrumbs and paging, and each item in its viewer by type
(markdown Rendered | Raw, images, the audio and video players, PDFs, text, a reading of a record, a download) — and
nothing else. Its routes, all GET (HEAD too):

    /                 the page: ?folder=/a/b/&cursor=…&select=/a/b/x.md
    /api/list         one page of a folder: ?folder=…&cursor=…
    /api/item         what an item opens as: ?path=…
    /media            an item's bytes (Range, download): ?path=…&download=1
    /static/<file>    the page's own scripts and styles (an allowlist)
    /healthz

There is NO write route, and every other method is refused before routing (405). The channel limit is
`paths.py`: a folder, path or `select=` that names anything outside this one channel is a 400, and every read goes
through the reader by a path the index resolves in this book; a client never hands the viewer a content address.

Hosting it — who may open it (public, or private behind a room-signed ticket and a seat check, §6a), its URL, the
drive behind its reader — is the host's: this module is the app the host mounts.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .media import media_response
from .paths import OutsideChannel, confine_folder, confine_path, confine_select, parent_folder, within
from .reader import MAX_PAGE, ChannelReader, NotFound, ReaderError
from .render import breadcrumbs, entry_row, guess_mime, human_size, media_of_record, view_of

log = logging.getLogger("readingroom.channel_viewer")

_HERE = os.path.dirname(os.path.abspath(__file__))
_TEMPLATES = os.path.join(_HERE, "templates")
_OWN_STATIC = os.path.join(_HERE, "static")
_ROOM_STATIC = os.path.join(os.path.dirname(_HERE), "ui", "static")

#: The only files `/static/` serves: the viewer's own, and the room's dependency-free renderers it shares.
STATIC_FILES = {
    "viewer.js": _OWN_STATIC, "viewer.css": _OWN_STATIC,
    "tokens.css": _ROOM_STATIC, "markdown.js": _ROOM_STATIC,
}
_STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}

#: Methods the viewer answers. Anything else is a 405 before routing: a read-only app has no other verb.
READ_METHODS = frozenset({"GET", "HEAD"})

#: The page's own policy: its scripts and styles from this origin only, media and images from /media, no frames
#: but the PDF viewer's, nothing posted anywhere.
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; media-src 'self'; "
            "frame-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")

DEFAULT_PAGE = 100


def create_viewer_app(reader: ChannelReader, *, title: Optional[str] = None, page_size: int = DEFAULT_PAGE):
    """The viewer over `reader`'s one channel. `page_size` entries per folder page (at most `MAX_PAGE`)."""
    page_size = max(1, min(int(page_size), MAX_PAGE))
    name = title or getattr(reader, "label", "") or reader.book
    env = Environment(loader=FileSystemLoader(_TEMPLATES), autoescape=select_autoescape(["html"]))

    app = FastAPI(title=f"{name} · channel viewer", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.reader = reader

    @app.middleware("http")
    async def read_only(request: Request, call_next):
        if request.method not in READ_METHODS:
            return JSONResponse(status_code=405, content={"error": "this viewer is read only"},
                                headers={"Allow": "GET, HEAD"})
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    def refuse(status: int, msg: str):
        return JSONResponse(status_code=status, content={"error": msg})

    def failed(e: Exception):
        """A reader failure as an answer: not found is 404; anything else is a 502 that names no internals
        (a public viewer must not echo an index's or a store's error text)."""
        if isinstance(e, NotFound):
            return refuse(404, "nothing at that path in this channel")
        log.warning("channel viewer read failed: %s: %s", type(e).__name__, e)
        return refuse(502, "this channel could not be read just now")

    def listing(folder: str, cursor: Optional[str]) -> dict:
        page = reader.list_folder(folder, cursor or None, page_size)
        rows = []
        for e in page.get("entries") or []:
            row = entry_row(e)
            # defence in depth: a row the index lists outside this folder is not shown, nor is the folder itself
            if not within(folder, row["path"]):
                continue
            try:
                confine_path(row["path"])
            except OutsideChannel:
                continue
            row["size_label"] = "" if row["is_folder"] else human_size(row["size"])
            rows.append(row)
        # the INDEX's order (path order, which its keyset cursor pages by), kept as it is: a folders-first sort here
        # could only sort one page, so a folder on page 3 would sit below page 1's files. Bounded and consistent.
        return {"folder": folder, "entries": rows, "next_cursor": page.get("next_cursor") or None}

    def leaf(path: str) -> bytes:
        kuri = reader.resolve(path)
        if not kuri:
            raise NotFound(path)
        return reader.read_leaf(kuri)

    def item(path: str) -> dict:
        view = view_of(path, leaf(path), reader.book)
        view.pop("record", None)            # the JSON form rides in "json"
        view["path"] = path
        view["name"] = path.rsplit("/", 1)[-1]
        return view

    @app.api_route("/healthz", methods=["GET", "HEAD"])
    def healthz():
        return {"ok": True, "book": reader.book}

    @app.api_route("/static/{fname}", methods=["GET", "HEAD"])
    def static(fname: str):
        root = STATIC_FILES.get(fname)
        if not root:
            return refuse(404, "no such file")
        return FileResponse(os.path.join(root, fname), media_type=_STATIC_TYPES[os.path.splitext(fname)[1]],
                            headers={"Cache-Control": "no-cache"})

    @app.api_route("/api/list", methods=["GET", "HEAD"])
    def api_list(folder: str = "/", cursor: str = ""):
        try:
            folder = confine_folder(folder)
        except OutsideChannel as e:
            return refuse(400, str(e))
        try:
            return listing(folder, cursor)
        except ReaderError as e:
            return failed(e)
        except Exception as e:  # noqa: BLE001 — a host's reader may raise its own; never a 500 with a trace
            return failed(e)

    @app.api_route("/api/item", methods=["GET", "HEAD"])
    def api_item(path: str = ""):
        try:
            path = confine_select(path, genesis=reader.genesis, channel=reader.channel)
        except OutsideChannel as e:
            return refuse(400, str(e))
        try:
            return item(path)
        except Exception as e:  # noqa: BLE001
            return failed(e)

    @app.api_route("/media", methods=["GET", "HEAD"])
    def media(request: Request, path: str = "", download: int = 0):
        try:
            path = confine_select(path, genesis=reader.genesis, channel=reader.channel)   # one parser, all routes
        except OutsideChannel as e:
            return refuse(400, str(e))
        try:
            data = leaf(path)
            ctype = guess_mime(path)
            if path.endswith(".yobj"):
                # a record that points at media in THIS book opens as that media (the room's read_bytes rule)
                try:
                    found = media_of_record(json.loads(data), reader.book, path)
                except (ValueError, UnicodeDecodeError):
                    found = None
                if found:
                    data, ctype = reader.read_media(found[0]), found[1]
                else:
                    ctype = "application/json"
        except Exception as e:  # noqa: BLE001
            return failed(e)
        if ctype == "text/markdown":
            ctype = "text/plain"            # shown as text inline; the page renders it, never the browser
        return media_response(data, ctype, name=path, download=download,
                              range_header=request.headers.get("range"))

    @app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def page(request: Request, folder: str = "", cursor: str = "", select: str = ""):
        base = request.scope.get("root_path", "") or ""
        error = None
        status = 200
        selected = None
        try:
            folder_c = confine_folder(folder or "/")
            if select:
                sel = confine_select(select, genesis=reader.genesis, channel=reader.channel)
                if not folder:
                    folder_c = parent_folder(sel)
                try:
                    selected = item(sel)
                except Exception as e:  # noqa: BLE001
                    r = failed(e)
                    status, error = r.status_code, ("Nothing at that path in this channel." if r.status_code == 404
                                                    else "This item could not be read just now.")
        except OutsideChannel as e:
            return HTMLResponse(env.get_template("viewer.html").render(
                name=name, base=base, folder="/", crumbs=breadcrumbs("/", name), listing=None,
                selected=None, error=f"Not in this channel: {e}", cursor=""),
                status_code=400, headers={"Content-Security-Policy": PAGE_CSP})
        try:
            lst = listing(folder_c, cursor)
        except Exception as e:  # noqa: BLE001
            r = failed(e)
            lst, status = None, r.status_code if status == 200 else status
            error = error or ("No such folder in this channel." if r.status_code == 404
                              else "This folder could not be read just now.")
        html = env.get_template("viewer.html").render(
            name=name, base=base, folder=folder_c, crumbs=breadcrumbs(folder_c, name), listing=lst,
            selected=selected, error=error, cursor=cursor)
        return HTMLResponse(html, status_code=status, headers={"Content-Security-Policy": PAGE_CSP,
                                                                "Cache-Control": "no-store"})

    return app
