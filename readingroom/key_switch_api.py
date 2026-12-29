"""The routes of `key_switch.py`: compare the held and the delivered key of a book, and switch to the delivered one."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .key_switch import KeySwitch
from .session import JoinError


def mount_key_switch(app: FastAPI, svc: KeySwitch, stage_lock) -> None:
    @app.get("/api/archives/{archive}/books/{book}/key-check")
    def key_check(archive: str, book: str):
        """Which key opens the book: the one held here or the one the custodian delivered. Reads only."""
        try:
            return svc.check(archive, book)
        except JoinError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})

    @app.post("/api/archives/{archive}/books/{book}/use-delivered-key")
    def use_delivered_key(archive: str, book: str):
        """The person's word: use the custodian's key for this book. Both are tried again first; refused unless only
        the custodian's opens it. The keyring as it was is kept beside the new one."""
        try:
            return svc.switch(archive, book, stage_lock)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
