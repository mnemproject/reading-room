"""Routes for the target card (readingroom/target.py, docs/target-card-plan.md).

    GET /api/archives/<a>/books/<book>/target-card[?path=&action=]      JSON + `markdown` for chat
    GET /api/archives/<a>/books/<book>/target-card.svg[?path=&action=]  the card as an image
    GET /api/archives/<a>/books/<book>/target-card.png[?path=&action=]  the same, as a PNG (needs Pillow)
    GET /target/<a>/<book>[?path=&action=]                               the card as a page

All read-only. A POST under /api/archives/<a>/books/<book>/… carrying `X-Mnem-Target: <fingerprint>` is checked by
`target_refusal` (called from the server's origin guard) and refused with 409 when it resolves elsewhere.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .session import JoinError
from .target import TargetService, markdown, png, svg

_BOOK_WRITE = re.compile(r"^/api/archives/(?P<archive>[^/]+)/books/(?P<book>[^/]+)/")


async def target_refusal(request, svc: Optional[TargetService]) -> Optional[JSONResponse]:
    """None when the write may go on, else the 409 that stops it. A fingerprint on a route that names no book, or
    one this room cannot check, is refused too: the caller asked for a check, and an unchecked write is not one."""
    from urllib.parse import unquote

    from starlette.concurrency import run_in_threadpool
    claimed = request.headers.get("x-mnem-target") or ""
    m = _BOOK_WRITE.match(request.url.path)
    if svc is None or m is None:
        return JSONResponse(status_code=409, content={
            "error": "X-Mnem-Target names a book target, and this write names no book — nothing was done"})
    try:
        why = await run_in_threadpool(svc.check, unquote(m["archive"]), unquote(m["book"]), claimed)
    except JoinError as e:
        why = f"the confirmed target could not be checked ({e}) — nothing was done"
    return None if why is None else JSONResponse(status_code=409, content={"error": why, "target_mismatch": True})


def mount_targets(app: FastAPI, svc: TargetService) -> None:
    app.state.targets = svc

    def _card(archive, book, path, action):
        return svc.card(archive, book, path=path, action=action)

    @app.get("/api/archives/{archive}/books/{book}/target-card")
    def card_json(archive: str, book: str, path: Optional[str] = None, action: Optional[str] = None):
        try:
            c = _card(archive, book, path, action)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        base = f"/api/archives/{archive}/books/{book}/target-card"
        return {**c, "markdown": markdown(c), "svg": f"{base}.svg", "png": f"{base}.png",
                "page": f"/target/{archive}/{book}"}

    @app.get("/api/archives/{archive}/books/{book}/target-card.svg")
    def card_svg(archive: str, book: str, path: Optional[str] = None, action: Optional[str] = None):
        try:
            c = _card(archive, book, path, action)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        return Response(svg(c), media_type="image/svg+xml",
                        headers={"Content-Disposition": 'inline; filename="target-card.svg"',
                                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                                 "Cache-Control": "no-store"})

    @app.get("/api/archives/{archive}/books/{book}/target-card.png")
    def card_png(archive: str, book: str, path: Optional[str] = None, action: Optional[str] = None):
        try:
            c = _card(archive, book, path, action)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        try:
            body = png(c)
        except ImportError:
            return JSONResponse(status_code=501, content={
                "error": "the PNG needs Pillow (pip install 'mnem-reading-room[png]'); the SVG and markdown work"})
        return Response(body, media_type="image/png",
                        headers={"Content-Disposition": 'inline; filename="target-card.png"',
                                 "Cache-Control": "no-store"})

    @app.get("/target/{archive}/{book}", response_class=HTMLResponse)
    def card_page(archive: str, book: str, path: Optional[str] = None, action: Optional[str] = None):
        try:
            c = _card(archive, book, path, action)
        except JoinError as e:
            resp = app.state.render("target.html", card=None, error=str(e), archive=archive, book=book)
            resp.status_code = 404
            return resp
        return app.state.render("target.html", card=c, error=None, archive=archive, book=book)
