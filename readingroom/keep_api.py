"""Routes for "Keep this" (keep.py, docs/keep-this.md). Writes need the room's same-origin signal.

    GET  /keep                                  every project          GET /keep/<archive>/<project>    its versions
    GET  /api/keep                              homes and projects    GET /api/keep/<archive>/<project>
    GET  /api/keep/<archive>/waiting            what a push would send, what it costs, and `batch`, its name
    GET  /api/keep/<archive>/<project>/render/<n>
    POST /api/keep/<archive>/<project>/bring-back      number, to?      into a new folder on this computer
    POST /api/archives/<a>/books/<b>/keep              folder, title?, notes?, tool?, render?, full_render?, leave_out[]?, not_secret[]?
    POST /api/archives/<a>/books/<b>/keep-push         batch            one commit, signed: on the person's yes only

The first save of a project needs the target card's fingerprint as X-Mnem-Target. It is remembered with the project, and every later
save is checked against it, so the person says once where their versions go. A push asks for it each time.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .keep import KeepError, KeepService
from .making_api import _err, _yes
from .session import JoinError


def mount_keep(app: FastAPI, svc: KeepService) -> None:
    app.state.keep = svc

    def run(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except JoinError as e:
            return _err(e)

    def no_target(archive: str, book: str, what: str) -> JSONResponse:
        return JSONResponse(status_code=409, content={"target_required": True, "archive": archive, "book": book, "error": (
            f"show the target card for {book} on {archive} first and send its fingerprint as X-Mnem-Target. {what}")})

    @app.get("/keep", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        return app.state.render("keep.html", archive="", project="")

    @app.get("/keep/{archive}/{project}", response_class=HTMLResponse)
    def one(archive: str, project: str) -> HTMLResponse:
        return app.state.render("keep.html", archive=archive, project=project)

    @app.get("/api/keep")
    def projects():
        return run(svc.projects)

    @app.get("/api/keep/{archive}/waiting")
    def waiting(archive: str):
        return run(svc.waiting, archive)

    @app.get("/api/keep/{archive}/{project}")
    def project_(archive: str, project: str):
        return run(svc.project, archive, project)

    @app.get("/api/keep/{archive}/{project}/render/{n}")
    def render(archive: str, project: str, n: int, request: Request):
        from .channel_viewer.media import media_response
        try:
            data, mime = svc.render(archive, project, n)
        except JoinError as e:
            return _err(e)
        r = media_response(data, mime, name=f"version-{n}", type_hint=mime, range_header=request.headers.get("range"))
        r.headers["Cache-Control"] = "private, no-store"
        return r

    @app.post("/api/keep/{archive}/{project}/bring-back")
    def bring_back(archive: str, project: str, number: int = Form(...), to: str = Form("")):
        return run(svc.bring_back, archive, project, number, to)

    @app.post("/api/archives/{archive}/books/{book}/keep")
    def keep(archive: str, book: str, request: Request, folder: str = Form(""), title: str = Form(""), notes: str = Form(""),
             tool: str = Form(""), render: str = Form(""), full_render: str = Form(""), leave_out: Optional[List[str]] = Form(None),
             not_secret: Optional[List[str]] = Form(None)):
        def go():
            target = request.headers.get("x-mnem-target") or ""      # the origin guard has checked it when it is there
            if not target:
                target = svc.target_of(folder)
                why = app.state.targets.check(archive, book, target) if target else "none"
                if why:
                    return no_target(archive, book, "Nothing was kept" if why == "none" else f"{why}. Nothing was kept")
            return svc.save(archive, book, folder, title=title, notes=notes, tool=tool, render=render, full_render=bool(_yes(full_render)),
                            leave_out=leave_out, not_secret=not_secret, target=target)
        return run(go)

    @app.post("/api/archives/{archive}/books/{book}/keep-push")
    def push(archive: str, book: str, request: Request, batch: str = Form("")):
        if not request.headers.get("x-mnem-target"):
            return no_target(archive, book, "Nothing was sent")
        return run(svc.push, archive, book, batch)


__all__ = ["KeepError", "mount_keep"]
