"""Room routes (lists plan, L2): the room page, every list on it, the starred set, and star / un-star.
Star and un-star only STAGE into the principal book; pushing is `/approve`, on the person's word."""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .room import RoomService
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_room(app: FastAPI, svc: RoomService) -> None:
    @app.get("/room/{archive}", response_class=HTMLResponse)
    def room_page(archive: str) -> HTMLResponse:
        return app.state.render("room.html", archive=archive)

    @app.get("/api/archives/{archive}/room")
    def room(archive: str):
        try:
            return svc.page(archive)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/room/starred")
    def starred(archive: str, book: str = ""):
        """The starred set; with `?book=<uuid>`, that one book's star only (one read, for browse's header)."""
        try:
            return svc.is_starred(archive, book) if book else svc.starred(archive)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/room/star-namespace")
    def star_namespace(archive: str, path: str = Form(...), on: str = Form("1")):
        """Star a NAMESPACE (the same `/lists/starred/<key>.yobj`, keyed by its channel). Stages only."""
        try:
            return svc.star_namespace(archive, path, on=on not in ("0", "false", "off", ""))
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/room/timeline")
    def start_timeline(archive: str, item_ytype: str = Form(...), label: str = Form(""), name: str = Form("")):
        """Start a timeline in the principal book (the room page's form). STAGES the marker only."""
        try:
            book = svc.lists.resolve_book(archive)
            return {**app.state.timelines.start(archive, book, item_ytype, label=label, name=name), "book": book}
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/room/star")
    def star(archive: str, book: str = Form(...), on: str = Form("1")):
        try:
            return svc.star(archive, book, on=on not in ("0", "false", "off", ""))
        except (JoinError, ValueError) as e:
            return _err(e)
