"""FR1: the start page and its prompt. Read-only: nothing here writes a book, a file or the chain.

    GET /start                 the page (a copy-able prompt; no button launches anything)
    GET /api/start/prompts     [{id, title, blurb, prompt, does[], will_not[], destination}]   ?archive=<name> (optional)

A refused prompt (it would carry key material) is a 409 with its sentence; an archive the room does not hold is a 404.
"""
from __future__ import annotations

from typing import Callable, Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import starters
from .room_env import PromptRefused


def mount_starters(app: FastAPI, env: Callable[[], object], archives: Callable[[], list]) -> None:
    @app.get("/start", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        return app.state.render("start.html")

    @app.get("/api/start/prompts")
    def prompts(archive: Optional[str] = None):
        room_env = env()
        if room_env is None:
            return JSONResponse(status_code=409, content={"error": "this room cannot say which room it is yet"})
        names = [a.get("name") if isinstance(a, dict) else a for a in archives()]
        if archive and archive not in names:
            return JSONResponse(status_code=404, content={"error": "this room holds no archive by that name"})
        try:
            return {"archives": names, "archive": archive or None, "starters": starters.starters(room_env, archive or None)}
        except PromptRefused as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
