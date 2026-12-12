"""Routes for typed media lists and their players (media_lists.py; design §11b).

- `GET /player/<player>/<archive>/<book>/<path-to-list.yobj>` is a PLAYER page: `audio`, `video`, `gif` or
  `gallery`. Each opens its ONE list kind (audio_playlist, video_playlist, gif_playlist, image_gallery) and refuses
  any other record with a 409 page that says what the record is.
- `GET /api/archives/<archive>/books/<book>/media-list?path=&player=` is the same reading as JSON.
- `POST …/media-items`, `POST …/media-lists`, `POST …/media-lists/items` STAGE an item, a list, and a list's
  items (set in order, or add at the end). Pushing is `/approve`, on the person's word.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .media_lists import PLAYERS, MediaListService
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def _many(values: Optional[List[str]]) -> list:
    """Repeated form fields, or one field of lines / commas."""
    out: list = []
    for v in values or []:
        for part in str(v).replace(",", "\n").splitlines():
            if part.strip():
                out.append(part.strip())
    return out


def mount_media_lists(app: FastAPI, svc: MediaListService) -> None:
    app.state.media_lists = svc

    @app.get("/player/{player}/{archive}/{book}/{path:path}")
    async def player_page(player: str, archive: str, book: str, path: str):
        record = "/" + path
        folder = record.rsplit("/", 1)[0] + "/"
        try:
            info = await run_in_threadpool(svc.open, archive, book, record, player)
        except JoinError as e:
            resp = app.state.render("media_player.html", archive=archive, book=book, player=player,
                                    record=record, folder=folder, error=str(e), info=None)
            resp.status_code = 409 if player in PLAYERS else 404
            return resp
        return app.state.render("media_player.html", archive=archive, book=book, player=player,
                                record=record, folder=folder, error="", info=info)

    @app.get("/api/archives/{archive}/books/{book}/media-list")
    async def media_list(archive: str, book: str, path: str, player: str):
        try:
            return await run_in_threadpool(svc.open, archive, book, path, player)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/media-items")
    def create_item(archive: str, book: str, medium: str = Form(...), title: str = Form(...),
                    files: List[str] = Form(...), creator: str = Form(""), license_ref: str = Form(""),
                    cover: str = Form("")):
        try:
            return svc.create_item(archive, book, medium, title, _many(files), creator=creator,
                                   license_ref=license_ref or None, cover=cover)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/media-lists")
    def create_list(archive: str, book: str, kind: str = Form(...), label: str = Form(...),
                    layout: str = Form(""), file_types: Optional[List[str]] = Form(None),
                    items: Optional[List[str]] = Form(None)):
        try:
            return svc.create_list(archive, book, kind, label, layout=layout, file_types=_many(file_types),
                                   items=_many(items))
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/media-lists/items")
    def list_items(archive: str, book: str, path: str = Form(...), items: Optional[List[str]] = Form(None),
                   mode: str = Form("add")):
        try:
            if mode == "set":
                return svc.set_items(archive, book, path, _many(items))
            if mode == "add":
                return svc.add_items(archive, book, path, _many(items))
            raise JoinError("mode is add (at the end) or set (the whole list, in order)")
        except (JoinError, ValueError) as e:
            return _err(e)
