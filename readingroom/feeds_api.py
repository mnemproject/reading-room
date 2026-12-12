"""Routes for feeds and stores for visitors (feeds.py; design §11h). The visitor pages are GET only.

    GET /feeds                       the six free feeds        GET /stores                      the five stores
    GET /feeds/<feed>                a page of a feed          GET /stores/<store>              a page of a store
        ?archive=&book=  narrow to one book   ?genre= &tag=  filter   ?cursor=  next page   ?limit=
    GET /api/feeds/<feed>, /api/stores/<store>      the same page as JSON

    GET  …/books/<book>/market/publish-choices      each channel with its publish choice
    POST …/books/<book>/market/publish-choices      form: channel, feeds (repeated), stores (repeated). STAGES
                                                    /market/publish/<channel-slug>.yobj; needs the same-origin signal
                                                    (the route requires X-Mnem-Target, and the middleware holds it to the target card).

No route buys, signs or pushes. Pushing the choice is `/approve`, on the person's word.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import market as M
from .feeds import PublishChoiceService, VisitorService
from .market_api import _many
from .session import JoinError


def _err(e: Exception, status: int = 409) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": str(e)})


def mount_feeds(app: FastAPI, visitors: VisitorService, choices: PublishChoiceService) -> None:
    app.state.visitors = visitors
    app.state.publish_choices = choices

    def page(kind: str, name: str, q: dict):
        return visitors.page(kind, name, archive=q.get("archive") or None, book=q.get("book") or None,
                             cursor=q.get("cursor") or "", limit=int(q.get("limit") or 0) or 24,
                             genre=q.get("genre") or "", tag=q.get("tag") or "")

    for kind, plural, names, labels in (("feed", "feeds", M.FEEDS, M.FEED_LABELS),
                                        ("store", "stores", M.STORES, M.STORE_LABELS)):
        def index(kind=kind, plural=plural, names=names, labels=labels):
            return app.state.render("feeds.html", kind=kind, plural=plural, names=names, labels=labels, page=None,
                                    which="", query={})

        def html(request: Request, name: str, kind=kind, plural=plural, names=names, labels=labels):
            if name not in names:
                return _err(M.MarketError(f"{name!r} is not a {kind}"), 404)
            q = dict(request.query_params)
            try:
                got = page(kind, name, q)
            except (JoinError, ValueError) as e:
                return _err(e, 400 if "cursor" in str(e) or isinstance(e, ValueError) else 409)
            return app.state.render("feeds.html", kind=kind, plural=plural, names=names, labels=labels, page=got,
                                    which=name, query=q)

        def js(request: Request, name: str, kind=kind, names=names):
            if name not in names:
                return _err(M.MarketError(f"{name!r} is not a {kind}"), 404)
            try:
                return page(kind, name, dict(request.query_params))
            except (JoinError, ValueError) as e:
                return _err(e, 400 if "cursor" in str(e) or isinstance(e, ValueError) else 409)

        app.add_api_route(f"/{plural}", index, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route(f"/{plural}/{{name}}", html, methods=["GET"], response_class=HTMLResponse)
        app.add_api_route(f"/api/{plural}/{{name}}", js, methods=["GET"])

    base = "/api/archives/{archive}/books/{book}/market/publish-choices"

    @app.get(base)
    def list_choices(archive: str, book: str):
        try:
            return choices.choices(archive, book)
        except JoinError as e:
            return _err(e)

    @app.post(base)
    def set_choice(request: Request, archive: str, book: str, channel: str = Form(...),
                   feeds: Optional[List[str]] = Form(None), stores: Optional[List[str]] = Form(None)):
        if not request.headers.get("x-mnem-target"):
            # the middleware checks a fingerprint that is sent; this route will not stage without one at all
            return _err("show the target card first: send its fingerprint as X-Mnem-Target — nothing was staged",
                        428)
        try:
            return choices.set(archive, book, channel, _many(feeds), _many(stores))
        except (JoinError, ValueError) as e:
            return _err(e)
