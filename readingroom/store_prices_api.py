"""Routes for "Your store prices" (readingroom/store_prices.py; design §11h): one price per store per creator.

    GET  /store-prices/<archive>                            redirects to the page for the principal book
    GET  /store-prices/<archive>/<book>                     the settings page: the target card first, then one row
                                                            per store (Music, Book, Video, Digital image, Photography)
    GET  /api/archives/<a>/books/<book>/store-prices        the rows as JSON (read only)
    POST /api/archives/<a>/books/<book>/store-prices        form: store, amount (as typed: "1.99"), currency, rights
                                                            (repeated), effective_from (optional, not in the past).
                                                            STAGES /licenses/store-prices/<store>.yobj. Needs the
                                                            same-origin signal AND `X-Mnem-Target`, the fingerprint of
                                                            the target card the person was shown (the middleware
                                                            refuses a mismatch; this route refuses its absence).

Nothing here signs. Pushing is the review sheet's /approve, on the person's word, after the target card.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .licenses import LicenseError
from .session import JoinError
from .store_prices import StorePriceService


def _err(e: Exception, status: int = 409) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": str(e)})


def mount_store_prices(app: FastAPI, svc: StorePriceService) -> None:
    app.state.store_prices = svc

    @app.get("/store-prices/{archive}")
    def store_prices_home(archive: str):
        try:
            pb = svc.books.principal_book(archive)
        except JoinError as e:
            return _err(e, 404)
        if not pb:
            return _err("no principal book known for this archive; open /store-prices/<archive>/<book>", 404)
        from urllib.parse import quote
        return RedirectResponse(f"/store-prices/{quote(archive)}/{quote(str(pb['book']))}", status_code=303)

    @app.get("/store-prices/{archive}/{book}", response_class=HTMLResponse)
    def store_prices_page(archive: str, book: str) -> HTMLResponse:
        card = None
        targets = getattr(app.state, "targets", None)
        if targets is not None:
            try:
                card = targets.card(archive, book, path="/licenses/store-prices/", action="set your store prices")
            except Exception:  # noqa: BLE001 — without a card the page shows why and offers no Stage button
                card = None
        return app.state.render("store_prices.html", archive=archive, book=book, card=card)

    @app.get("/api/archives/{archive}/books/{book}/store-prices")
    async def store_prices(archive: str, book: str):
        try:
            return await run_in_threadpool(svc.list, archive, book)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/store-prices")
    def stage_store_price(request: Request, archive: str, book: str, store: str = Form(...),
                          amount: str = Form(...), currency: str = Form(...),
                          rights: Optional[List[str]] = Form(None), effective_from: str = Form(""),
                          notes: str = Form("")):
        if not request.headers.get("x-mnem-target"):
            # the middleware checks a fingerprint that is sent; this route will not stage without one at all
            return _err("show the target card first: send its fingerprint as X-Mnem-Target — nothing was staged",
                        428)
        try:
            return svc.stage(archive, book, store, amount=amount, currency=currency, rights=rights or [],
                             effective_from=effective_from or None, notes=notes)
        except LicenseError as e:
            return _err(e, 400)
        except (JoinError, ValueError) as e:
            return _err(e)
