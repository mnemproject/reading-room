"""Route for archived articles: file the archived_article type into a book (readingroom/web_archive.py).

An archived_article record is uploaded like any record (a `.yobj` upload is staged as-is); the type must be staged
FIRST in the same batch, or the stage gate refuses the record as having no schema. Staging only: the push is the
person's, through the review sheet or `save-folder.py --push`."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .bookmark import BookmarkError, BookmarkTypes
from .session import JoinError


def mount_web_archive(app: FastAPI, types: BookmarkTypes) -> None:
    @app.post("/api/archives/{archive}/books/{book}/archived-article-types")
    def ensure_types(archive: str, book: str):
        try:
            return {"staged": types.ensure(archive, book)}
        except (JoinError, BookmarkError) as e:
            return JSONResponse({"error": str(e)}, status_code=409)
