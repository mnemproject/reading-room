"""The balance watch's routes (`readingroom.topup`). Nothing here files or signs: a yes from the person files the
ask through the ordinary request route (`POST /api/archives/<a>/requests`).

    GET  /api/archives/<a>/top-up            what the sheet shows (state, balance, the exact ask when low); `?kept=1`: what
                                             was last read, while that stands; `?fresh=1`: read now
    POST /api/archives/<a>/top-up/settings   enabled, below_mai, fund_to_mai
    POST /api/archives/<a>/top-up/snooze     "not now": ask again after a day
"""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse

from .session import JoinError
from .topup import TopUpService


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_topup(app: FastAPI, svc: TopUpService) -> None:
    @app.get("/api/archives/{archive}/top-up")
    def top_up_check(archive: str, fresh: int = 0, kept: int = 0):
        try:
            return svc.check(archive, fresh=bool(fresh), kept=bool(kept))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/top-up/settings")
    def top_up_settings(archive: str, enabled: str = Form("1"), below_mai: str = Form(...),
                        fund_to_mai: str = Form(...)):
        try:
            return svc.set_settings(archive, enabled=enabled.strip().lower() not in ("0", "false", "off", ""),
                                    below_mai=below_mai, fund_to_mai=fund_to_mai)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/top-up/snooze")
    def top_up_snooze(archive: str, hours: int = Form(24)):
        try:
            return svc.snooze(archive, hours)
        except JoinError as e:
            return _err(e)
