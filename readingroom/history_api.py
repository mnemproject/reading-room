"""Statistics + history routes."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .history import HistoryService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_history(app: FastAPI, svc: HistoryService) -> None:
    @app.get("/api/archives/{archive}/books/{book}/history")
    def history(archive: str, book: str, before: str = "", limit: int = 30):
        try:
            return svc.commits(archive, book, before or None, limit)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/history/commit")
    def history_commit(archive: str, book: str, kuri: str):
        try:
            return svc.commit(archive, book, kuri)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/stats")
    def stats(archive: str, book: str):
        try:
            return svc.stats(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/folder-stats")
    def folder_stats(archive: str, book: str, kuri: str):
        try:
            return svc.folder_stats(archive, book, kuri)
        except JoinError as e:
            return _err(e)
