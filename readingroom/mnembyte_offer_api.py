"""Routes for "Try mnembyte" (readingroom/mnembyte_offer.py, hosting design §1a).

    GET  /api/mnembyte-offer?where=home|save   the offer as a page draws it ({show, why, text, button, url, links,
                                               has_invite, dismissed}). `home` here knows no seats, so it shows only
                                               through GET /api/archives/<a>/holdings (`mnembyte_offer`); `save` is
                                               the "where should this go?" step and shows unless dismissed.
    POST /api/mnembyte-offer/dismiss {dismissed?}   "not now" (default true); false shows it again
    POST /api/mnembyte-offer/invite  {has_invite}   the person says an invite has arrived (or not)

Bodies are form fields or JSON. The writes touch only the room's own working state, never a book or a chain, and
they need the same-origin signal like every write here. Nothing in this module fetches mnembyte.net.
"""
from __future__ import annotations

import json
from typing import Optional

from fastapi import FastAPI, Request

from . import mnembyte_offer

_TRUE = ("1", "true", "yes", "on")


async def _flag(request: Request, name: str, default: bool) -> bool:
    ctype = request.headers.get("content-type", "")
    val = None
    if "json" in ctype:
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = {}
        val = body.get(name) if isinstance(body, dict) else None
    else:
        form = await request.form()
        val = form.get(name)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in _TRUE


def mount_mnembyte_offer(app: FastAPI, data_dir: str, base: Optional[str]) -> None:
    @app.get("/api/mnembyte-offer")
    def offer_view(where: str = "save"):
        return mnembyte_offer.view(data_dir, base, None, where="home" if where == "home" else "save")

    @app.post("/api/mnembyte-offer/dismiss")
    async def offer_dismiss(request: Request):
        mnembyte_offer.set_dismissed(data_dir, await _flag(request, "dismissed", True))
        return mnembyte_offer.view(data_dir, base, None, where="save")

    @app.post("/api/mnembyte-offer/invite")
    async def offer_invite(request: Request):
        mnembyte_offer.set_has_invite(data_dir, await _flag(request, "has_invite", True))
        return mnembyte_offer.view(data_dir, base, None, where="save")
