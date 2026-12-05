"""HTTP for your archive's services (readingroom/arann.py): read through `arann status --json`, brought up or
down through `arann up|down`. The room starts no process itself; the writes are guarded by the app's
same-origin check like every other POST."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .arann import ArannService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_arann(app: FastAPI, svc: ArannService) -> None:
    @app.get("/api/arann")
    def local_archives():
        """The archives this room holds that run on this machine, and whether an arann CLI is set up."""
        return {"archives": svc.archives(), "cli": svc.cli()}

    @app.get("/api/archives/{archive}/arann")
    def view(archive: str):
        try:
            return svc.view(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/arann/{action}")
    def act(archive: str, action: str):
        try:
            return svc.start(archive, action)
        except JoinError as e:
            return _err(e)
