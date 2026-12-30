"""The front page's routes (docs/plans/2026/12/29/front-page/plan-v1.md).

    GET  /, /front                                      → the page, which goes on to the archive last worked in
    GET  /front/<archive>[/<place…>]                    → the page at a place (the page before it: /old)
    GET  /api/archives/<archive>/front                  → everything it shows, from this computer: asks nothing
    POST /api/archives/<archive>/front/check            → `{force, place}`: ask the one question when it is time to
    GET  /api/archives/<archive>/front/folder           → `?book=&folder=&cursor=&fresh=`: one page of a folder's list
    GET  /api/archives/<archive>/front/place?path=      → one place's people and seat, from this computer
    GET  /api/archives/<archive>/front/archived?path=   → what is archived there, from this computer
    GET  /api/archives/<archive>/front/ask              → `?what=&place=&book=`: a ready request as text. Files nothing
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import front_ask
from .front import FrontService
from .namespaces import NamespaceError, normalize
from .room_env import PromptRefused
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=404 if isinstance(e, NamespaceError) else 409, content={"error": str(e)})


def mount_front(app: FastAPI, svc: FrontService) -> None:
    def page(archive: str, path: str) -> HTMLResponse:
        return app.state.render("front.html", archive=archive, path=path)

    @app.get("/", response_class=HTMLResponse)
    @app.get("/front", response_class=HTMLResponse)
    def front_root() -> HTMLResponse:
        return page("", "/")

    @app.get("/front/{archive}", response_class=HTMLResponse)
    def front_archive(archive: str) -> HTMLResponse:
        return page(archive, "/")

    @app.get("/front/{archive}/{path:path}", response_class=HTMLResponse)
    def front_place(archive: str, path: str) -> HTMLResponse:
        try:
            return page(archive, normalize(path))
        except NamespaceError:
            return page(archive, "/")

    @app.get("/api/archives/{archive}/front")
    def view(archive: str):
        try:
            return svc.view(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/front/check")
    def check(archive: str, b: Optional[dict] = Body(default=None)):
        b = b or {}
        place = b.get("place")
        try:
            return svc.check(archive, force=b.get("force") is True, place=place if isinstance(place, str) else None)
        except (JoinError, NamespaceError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/front/ask")
    def ask(archive: str, what: str, place: str = "/", book: str = ""):
        env = getattr(app.state, "room_env", None)
        try:
            if env is None:
                raise PromptRefused("this room cannot say which room it is yet")
            v = svc.view(archive)
            place = normalize(place)
            if place != "/" and place not in {p["path"] for p in v["places"]}:
                raise NamespaceError("this room knows no place by that name")
            if book and book not in v["books"]:
                raise NamespaceError("this room does not hold that book")
            return {"text": front_ask.build(env, what, archive, place, v["books"][book] if book else None)}
        except (JoinError, NamespaceError, PromptRefused) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/front/folder")
    def folder(archive: str, book: str, folder: str = "/", cursor: str = "", fresh: int = 0):
        try:
            return svc.folder(archive, book, folder, cursor or None, fresh=bool(fresh))
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/front/place")
    def place(archive: str, path: str = "/"):
        try:
            return svc.place(archive, path)
        except (JoinError, NamespaceError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/front/archived")
    def archived(archive: str, path: str = "/"):
        try:
            return svc.archived(archive, path)
        except (JoinError, NamespaceError) as e:
            return _err(e)
