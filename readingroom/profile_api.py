"""Profile routes: the page, the read, and the staged save."""
from __future__ import annotations

import json

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .profile import ProfileService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_profile(app: FastAPI, svc: ProfileService) -> None:
    @app.get("/profile/{archive}", response_class=HTMLResponse)
    def profile_page(archive: str) -> HTMLResponse:
        return app.state.render("profile.html", archive=archive)

    @app.get("/api/archives/{archive}/profile")
    def profile(archive: str):
        try:
            return svc.read(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/profile")
    def save_profile(archive: str, edits: str = Form(...)):
        try:
            return svc.save(archive, json.loads(edits))
        except json.JSONDecodeError as e:
            return _err(JoinError(f"edits are not valid JSON: {e}"))
        except JoinError as e:
            return _err(e)
