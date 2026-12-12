"""Keys on request: the routes (`readingroom.keyrequests`).

    GET  /api/archives/<a>/books/<book>/keys            where this book's key stands for the acting address: the
                                                        key is held / no seat / can ask (with the sheet) / pending /
                                                        delivered / refused (with the reason). A `done` request is
                                                        collected here, so polling this picks the key up.
    POST /api/archives/<a>/books/<book>/keys/request    the person's yes to the sheet's `digest`: files ONE
                                                        `request_keys` from the acting address (a chain write under
                                                        their key; the same-origin signal applies)
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI
from fastapi.responses import JSONResponse

from .keyrequests import KeyRequestError, KeyRequestService, KeyRequestStale
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, KeyRequestStale):
        return JSONResponse(status_code=409, content={"error": str(e), "filed": False})
    if isinstance(e, KeyRequestError):
        return JSONResponse(status_code=400, content={"error": str(e), "filed": False})
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_keyrequests(app: FastAPI, svc: KeyRequestService) -> None:
    @app.get("/api/archives/{archive}/books/{book}/keys")
    def key_state(archive: str, book: str):
        try:
            return svc.state(archive, book)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/keys/request")
    def key_request(archive: str, book: str, b: Optional[dict] = Body(default=None)):
        try:
            return svc.file(archive, book, (b or {}).get("digest"))
        except JoinError as e:
            return _err(e)
