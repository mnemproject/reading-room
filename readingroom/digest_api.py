"""Digest routes: the page that plays a book's videos as a short reel, and the cut list behind it."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .digest import DigestService, LENGTHS
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_digest(app: FastAPI, svc: DigestService) -> None:
    @app.get("/digest/{archive}/{book}", response_class=HTMLResponse)
    def digest_page(archive: str, book: str) -> HTMLResponse:
        return app.state.render("digest.html", archive=archive, book=book, lengths=list(LENGTHS))

    @app.get("/api/archives/{archive}/books/{book}/digest")
    def digest(archive: str, book: str, seconds: int = 60, folder: str = "/", since: str = ""):
        """The cut list: {videos, cuts:[{video, title, media_kuri, mime, start, end, text, lang}]}.
        Read-only — a digest is played from the archived media, never written."""
        try:
            return svc.digest(archive, book, seconds=seconds, folder=folder, since=since)
        except JoinError as e:
            return _err(e)
