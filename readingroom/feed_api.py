"""Feed routes: the timeline page, the merged commit page, the poll trigger."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .feed import FeedService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_feed(app: FastAPI, svc: FeedService) -> None:
    # every archive this room holds, one stream (docs/channel-feed-plan.md §4)
    @app.get("/feed", response_class=HTMLResponse)
    def feed_all_page() -> HTMLResponse:
        return app.state.render("feed.html", archive="")

    @app.get("/api/feed")
    def page_all(cursor: str = "", limit: int = 25, visit: int = 0):
        try:
            out = svc.page_all(cursor or None, limit)
            if visit and not cursor:            # the page's first read marks the visit, and says when the last was
                out["last_visit"] = svc.visit()
                out["names"] = svc.names()
            return out
        except JoinError as e:
            return _err(e)

    @app.post("/api/feed/sync")
    def sync_start():
        """Read every book's root, and walk only the books that moved — in the background."""
        return svc.sync_start()

    @app.get("/api/feed/sync")
    def sync_status():
        return svc.sync_status()

    @app.get("/feed/{archive}", response_class=HTMLResponse)
    def feed_page(archive: str) -> HTMLResponse:
        return app.state.render("feed.html", archive=archive)

    @app.get("/api/archives/{archive}/feed")
    def page(archive: str, cursor: str = "", limit: int = 50, visit: int = 0):
        try:
            out = svc.page(archive, cursor or None, limit)
            if visit and not cursor:
                out["last_visit"] = svc.visit()
                out["names"] = svc.names()
            return out
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/feed/poll")
    def poll(archive: str):
        try:
            return svc.poll(archive)
        except JoinError as e:
            return _err(e)
