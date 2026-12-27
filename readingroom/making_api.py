"""Routes for the making record (making.py, docs/making-record.md). Writes need the room's same-origin signal.

    GET  /making                          the makings on this computer          GET /making/<id>    what one used
    GET  /api/making                      the list                              GET /api/making/<id>
    POST /api/making                      title, folder, for_sale?              start one
    POST /api/making/<id>/look            a work                                open it: the record and what is allowed
    POST /api/making/<id>/use             a work, kind (in|with), what_for      check the license, write it down, copy it
    POST /api/making/<id>/declare         a work or outside_title, outside_creator…, kind, what_for, files[]
    POST /api/making/<id>/correct         use, why, kind?, what_for?, removed?
    POST /api/making/<id>/set-aside       file, why
    POST /api/making/<id>/settings        for_sale?, closed?
    GET  /api/making/<id>/check           compare the folder with every work that was opened
    GET  /api/making/destinations         the private books a record can be kept in
    POST /api/archives/<a>/books/<b>/save-making   making, not_compared_why?     STAGE the record; needs that book's X-Mnem-Target

A WORK is `uri` (metarium://…), or `archive`, `book` and `path`. `mine=yes` on use or declare is the PERSON saying the work
is their own; it is refused when the record says otherwise.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .making import MakingError, MakingService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=getattr(e, "status", 409), content={**getattr(e, "extra", {}), "error": str(e)})


def _yes(v: Optional[str]) -> Optional[bool]:
    if v is None or not v.strip():
        return None
    if v.strip().lower() not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        raise MakingError("answer yes or no", 400)
    return v.strip().lower() in ("1", "true", "yes", "on")


def mount_making(app: FastAPI, svc: MakingService) -> None:
    app.state.making = svc

    def run(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except JoinError as e:
            return _err(e)

    @app.get("/making", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        return app.state.render("making.html", making="")

    @app.get("/making/{mid}", response_class=HTMLResponse)
    def one(mid: str):
        try:
            svc.get(mid)
        except JoinError as e:
            return HTMLResponse(app.state.render("making.html", making="", missing=str(e)).body, status_code=404)
        return app.state.render("making.html", making=mid)

    @app.get("/api/making")
    def listing():
        return {"makings": svc.list()}

    @app.get("/api/making/destinations")
    def destinations():
        return run(lambda: {"books": svc.destinations()})

    @app.get("/api/making/{mid}")
    def get(mid: str):
        return run(svc.get, mid)

    @app.post("/api/making")
    def start(title: str = Form(""), folder: str = Form(""), for_sale: str = Form("")):
        return run(lambda: svc.start(title, folder, for_sale=bool(_yes(for_sale))))

    @app.post("/api/making/{mid}/look")
    def look(mid: str, archive: str = Form(""), book: str = Form(""), path: str = Form(""), uri: str = Form("")):
        return run(svc.look, mid, archive, book, path, uri)

    @app.post("/api/making/{mid}/use")
    def use(mid: str, kind: str = Form(""), what_for: str = Form(""), archive: str = Form(""), book: str = Form(""),
            path: str = Form(""), uri: str = Form(""), mine: str = Form("")):
        return run(lambda: svc.use(mid, kind, what_for, archive=archive, book=book, path=path, uri=uri, mine=bool(_yes(mine))))

    @app.post("/api/making/{mid}/declare")
    def declare(mid: str, kind: str = Form(""), what_for: str = Form(""), archive: str = Form(""), book: str = Form(""),
                path: str = Form(""), uri: str = Form(""), outside_title: str = Form(""), outside_creator: str = Form(""),
                outside_url: str = Form(""), outside_license: str = Form(""), mine: str = Form(""), files: Optional[List[str]] = Form(None)):
        outside = None
        if outside_title or outside_creator or outside_url:
            outside = {"title": outside_title, "creator": outside_creator, "url": outside_url, "license": outside_license}
        return run(lambda: svc.declare(mid, kind, what_for, archive=archive, book=book, path=path, uri=uri, outside=outside,
                                       files=[f for f in files or [] if f], mine=bool(_yes(mine))))

    @app.post("/api/making/{mid}/correct")
    def correct(mid: str, use: str = Form(""), why: str = Form(""), kind: str = Form(""), what_for: str = Form(""),
                removed: str = Form("")):
        return run(lambda: svc.correct(mid, use, why, kind=kind, what_for=what_for, removed=_yes(removed)))

    @app.post("/api/making/{mid}/set-aside")
    def set_aside(mid: str, file: str = Form(""), why: str = Form("")):
        return run(svc.set_aside, mid, file, why)

    @app.post("/api/making/{mid}/settings")
    def settings(mid: str, for_sale: str = Form(""), closed: str = Form("")):
        return run(lambda: svc.settings(mid, for_sale=_yes(for_sale), closed=_yes(closed)))

    @app.get("/api/making/{mid}/check")
    def check(mid: str):
        return run(svc.check, mid)

    @app.post("/api/archives/{archive}/books/{book}/save-making")
    def save(archive: str, book: str, request: Request, making: str = Form(""),
             not_compared_why: str = Form("")):
        # the origin guard has already checked a fingerprint that is there; one that is missing is refused here
        if not request.headers.get("x-mnem-target"):
            return JSONResponse(status_code=409, content={"target_required": True, "error": (
                f"show the target card for {book} on {archive} first and send its fingerprint as X-Mnem-Target. "
                "Nothing was saved")})
        return run(svc.save, making, archive, book, not_compared_why=not_compared_why)
