"""Over the chains: its page and routes (`overchains.py`).

    GET  /over/<archive>                       → the page
    GET  /api/archives/<archive>/over          → `?since=`: what changed, by namespace. Reads this computer, marks nothing
    POST /api/archives/<archive>/over/seen     → the `mark` of the update the person has seen
    POST /api/archives/<archive>/over/fill     → `{book, since}`: read the rest of a book the look called `cut`
    GET  /api/archives/<archive>/over/custodian → the chain's health and the books in no namespace
"""
from __future__ import annotations

from typing import Callable, Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .overchains import OverChains
from .session import JoinError


def mount_overchains(app: FastAPI, svc: OverChains) -> None:
    def said(fn: Callable):
        try:
            return fn()
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})

    @app.get("/over/{archive}", response_class=HTMLResponse)
    def over_page(archive: str) -> HTMLResponse:
        return app.state.render("over.html", archive=archive)

    @app.get("/api/archives/{archive}/over")
    def over(archive: str, since: str = ""):
        return said(lambda: svc.look(archive, since or None))

    @app.post("/api/archives/{archive}/over/seen")
    def over_seen(archive: str, b: Optional[dict] = Body(default=None)):
        return said(lambda: svc.seen(archive, b))

    @app.post("/api/archives/{archive}/over/fill")
    def over_fill(archive: str, b: Optional[dict] = Body(default=None)):
        b = b or {}
        return said(lambda: svc.fill(archive, str(b.get("book") or ""), b.get("since")))

    @app.get("/api/archives/{archive}/over/custodian")
    def over_custodian(archive: str):
        return said(lambda: svc.custodian(archive))
