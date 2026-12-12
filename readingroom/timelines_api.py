"""Timeline routes (readingroom/timelines.py; design §4.3).

- `POST /api/archives/<a>/books/<b>/timelines` STARTS a timeline: stages the `room_list` type doc and the marker.
  It never stages an entry and never pushes; the push is the person's step on the review sheet.
- `GET  /api/archives/<a>/books/<b>/timeline?folder=&cursor=&limit=` is one page of a timeline, newest first.
- `GET  /timeline/<a>/<b>?folder=&cursor=` is the room's plain timeline view (the built-in player): dated entries
  in order, 50 a page, each opening in its existing viewer.
"""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .session import JoinError
from .timelines import PAGE, TimelineService


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_timelines(app: FastAPI, svc: TimelineService) -> None:
    app.state.timelines = svc

    @app.post("/api/archives/{archive}/books/{book}/timelines")
    def start(archive: str, book: str, item_ytype: str = Form(...), label: str = Form(""), name: str = Form("")):
        try:
            return svc.start(archive, book, item_ytype, label=label, name=name)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/timeline")
    async def page(archive: str, book: str, folder: str = "/timeline/", cursor: str = "", limit: int = PAGE):
        try:
            return await run_in_threadpool(svc.page, archive, book, folder, cursor, limit)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.get("/timeline/{archive}/{book}", response_class=HTMLResponse)
    async def view(archive: str, book: str, folder: str = "/timeline/", cursor: str = ""):
        try:
            info = await run_in_threadpool(svc.page, archive, book, folder, cursor, PAGE)
        except (JoinError, ValueError) as e:
            resp = app.state.render("timeline.html", archive=archive, book=book, folder=folder, cursor=cursor,
                                    info=None, error=str(e))
            resp.status_code = 409
            return resp
        return app.state.render("timeline.html", archive=archive, book=book, folder=folder, cursor=cursor,
                                info=info, error="")
