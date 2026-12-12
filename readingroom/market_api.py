"""Routes for marketplace channels and listings (market.py; design §11d, §11f, §11h).

- `GET /market/<archive>/<book>` is the page: a person's channels and their listings, a form to make a channel, and
  the publish flow (pick a channel, pick or make the license, set the category and destinations, stage).
- `GET …/market/vocabulary` the mediums, their kinds, and the feeds and stores each kind may go to.
- `GET …/market/channels` the channels with their listings; `GET …/market/licenses` the licenses to pick from.
- `POST …/market/channels`, `…/market/channels/edit`, `…/market/publish`, `…/market/listings/state` STAGE only, and
  need the same-origin signal like every write. Pushing is `/approve`, on the person's word, after the target card.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .market import MarketService
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def _many(values: Optional[List[str]]) -> list:
    """Repeated form fields, or one field of lines / commas."""
    out: list = []
    for v in values or []:
        for part in str(v).replace(",", "\n").splitlines():
            if part.strip():
                out.append(part.strip())
    return out


def mount_market(app: FastAPI, svc: MarketService) -> None:
    app.state.market = svc
    base = "/api/archives/{archive}/books/{book}/market"

    @app.get("/market/{archive}/{book}", response_class=HTMLResponse)
    def page(archive: str, book: str):
        return app.state.render("market.html", archive=archive, book=book)

    @app.get(base + "/vocabulary")
    def vocabulary(archive: str, book: str):
        return svc.vocabulary()

    @app.get(base + "/channels")
    def channels(archive: str, book: str):
        try:
            return svc.channels(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/licenses")
    def licenses(archive: str, book: str):
        try:
            return {"licenses": svc.licenses(archive, book)}
        except JoinError as e:
            return _err(e)

    @app.post(base + "/channels")
    def create_channel(archive: str, book: str, medium: str = Form(...), title: str = Form(...),
                       kinds: Optional[List[str]] = Form(None), about: str = Form("")):
        try:
            return svc.create_channel(archive, book, medium, title, kinds=_many(kinds), about=about)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post(base + "/channels/edit")
    def edit_channel(archive: str, book: str, path: str = Form(...), title: Optional[str] = Form(None),
                     kinds: Optional[List[str]] = Form(None), about: Optional[str] = Form(None),
                     medium: str = Form("")):
        try:
            return svc.edit_channel(archive, book, path, title=title, kinds=_many(kinds) or None, about=about,
                                    medium=medium or None)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post(base + "/publish")
    def publish(archive: str, book: str, channel: str = Form(...), item: str = Form(...), kind: str = Form(...),
                title: str = Form(""), license_ref: str = Form(""), license_preset: str = Form(""),
                attribution: str = Form(""), license_rights: Optional[List[str]] = Form(None),
                genre: str = Form(""), tags: Optional[List[str]] = Form(None),
                feeds: Optional[List[str]] = Form(None), stores: Optional[List[str]] = Form(None),
                state: str = Form("listed")):
        try:
            return svc.publish(archive, book, channel=channel, item=item, kind=kind, title=title,
                               license_ref=license_ref, license_preset=license_preset, attribution=attribution,
                               license_rights=_many(license_rights) or None, genre=genre, tags=_many(tags),
                               feeds=_many(feeds), stores=_many(stores), state=state)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post(base + "/listings/state")
    def listing_state(archive: str, book: str, path: str = Form(...), state: str = Form(...)):
        try:
            return svc.set_state(archive, book, path, state)
        except (JoinError, ValueError) as e:
            return _err(e)
