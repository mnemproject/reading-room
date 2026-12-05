"""Archive-card routes (experiment, WIP): create, place, read, the grid page."""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .card import CardService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_card(app: FastAPI, svc: CardService) -> None:
    @app.get("/card/{archive}/{book}", response_class=HTMLResponse)
    def card_page(archive: str, book: str) -> HTMLResponse:
        return app.state.render("card.html", archive=archive, book=book)

    @app.get("/api/archives/{archive}/books/{book}/cards")
    def list_cards(archive: str, book: str):
        try:
            return svc.list_cards(archive, book)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/cards")
    def create(archive: str, book: str, name: str = Form(...)):
        try:
            return svc.create(archive, book, name)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/card")
    def read(archive: str, book: str, path: str):
        try:
            return svc.read(archive, book, path)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/card/cell")
    def set_cell(archive: str, book: str, path: str = Form(...), index: int = Form(...),
                 content: str = Form(""), image: str = Form(""), label: str = Form("")):
        try:
            return svc.set_cell(archive, book, path, index,
                                content or None, image or None, label or None)
        except JoinError as e:
            return _err(e)
