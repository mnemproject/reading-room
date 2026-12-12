"""List routes (lists plan, L1): find the lists in a book, read one folder's marker, create and edit a marker.
Writes only stage; pushing is `/approve`."""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse

from .lists import ListService
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_lists(app: FastAPI, svc: ListService) -> None:
    @app.get("/api/archives/{archive}/lists")
    def find(archive: str, book: Optional[str] = None):
        try:
            used = svc.resolve_book(archive, book or None)
            return {"archive": archive, "book": used, "lists": svc.find(archive, used)}
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/list-marker")
    def marker(archive: str, book: str, folder: str):
        try:
            return {"folder": folder, "marker": svc.marker(archive, book, folder)}
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/lists")
    def create(archive: str, book: str, folder: str = Form(...), label: str = Form(""),
               role: str = Form("custom"), view: str = Form("folder"), sort: str = Form(""),
               source: str = Form(""), item_ytype: str = Form("")):
        try:
            return svc.create(archive, book, folder, label, role=role, view=view, sort=sort, source=source,
                              item_ytype=item_ytype.strip())
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/lists/edit")
    def edit(archive: str, book: str, folder: str = Form(...), label: Optional[str] = Form(None),
             role: Optional[str] = Form(None), view: Optional[str] = Form(None),
             sort: Optional[str] = Form(None), source: Optional[str] = Form(None)):
        try:
            return svc.edit(archive, book, folder, label=label, role=role, view=view, sort=sort,
                            source=source)
        except (JoinError, ValueError) as e:
            return _err(e)
