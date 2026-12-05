"""Routes for bookmarks: file the bookmark + located types into a book (docs/bookmark-build-plan.md, B1).

A bookmark record itself is uploaded like any record (a `.yobj` upload is staged as-is); the types must be staged
FIRST in the same batch, or the stage gate refuses the record as having no schema."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .bookmark import BookmarkError, BookmarkTypes
from .session import JoinError


def mount_bookmark(app: FastAPI, types: BookmarkTypes) -> None:
    @app.post("/api/archives/{archive}/books/{book}/bookmark-types")
    def ensure_types(archive: str, book: str):
        try:
            return {"staged": types.ensure(archive, book)}
        except (JoinError, BookmarkError) as e:
            return JSONResponse({"error": str(e)}, status_code=409)
