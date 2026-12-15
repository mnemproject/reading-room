"""Minting this machine's identity and registering it (`readingroom.machine_register`; organization plan O16).

    GET  /api/archives/<a>/machine/register           where it stands: no machine identity (and whether the acting identity
                                                      may mint) / minted / sheet staged / pending / registered / refused,
                                                      and `can_activate`. A read: it changes nothing.
    POST /api/archives/<a>/machine/mint               `{name, click: true}`: mints this machine's key into the operator
                                                      vault. Returns the public facts only (never a key or words).
    POST /api/archives/<a>/machine/register/describe  `{good_at}`: MC3, a pure check of the optional description with
                                                      mnem-core's own wall; returns exactly the text that would be sent.
                                                      Reads and writes nothing (so it needs no confirmation token).
    POST /api/archives/<a>/machine/register/plan      `{name?, good_at?}`: STAGES the bundle in the principal book and returns the
                                                      sheet with its digest. Signs nothing on the chain.
    POST /api/archives/<a>/machine/register/confirm   `{digest}`: the person's yes: pushes exactly the staged bundle and
                                                      files ONE request, signed with the root (a chain write; same-origin)
    POST /api/archives/<a>/machine/register/discard   unstages the sheet's own bundle
    POST /api/archives/<a>/machine/register/activate  the person's click after "registered": the room acts as the machine
                                                      identity (once). The GET above never switches anything.
    POST /api/archives/<a>/machine/retire             `{click: true}`: retires a machine identity never registered (or refused)

Every POST but `describe` needs `X-Mnem-Confirm`, a token the server puts only in the rendered page `/me/<a>` (30 minutes; `confirm`
consumes it); `confirm` also needs `X-Mnem-Target`, the sheet's `target_fingerprint` (the target-card rule).
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI, Header
from fastapi.responses import JSONResponse

from .machine_register import describe, MachineRegisterError, MachineRegisterService, MachineRegisterStale
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, MachineRegisterStale):
        return JSONResponse(status_code=409, content={"error": str(e), "filed": False})
    if isinstance(e, MachineRegisterError):
        return JSONResponse(status_code=400, content={"error": str(e), "filed": False})
    return JSONResponse(status_code=409, content={"error": str(e)})


def _guard(svc: MachineRegisterService, archive: str, tok: Optional[str], *, consume: bool = False):
    if not svc.tokens.check(archive, tok, consume=consume):
        return JSONResponse(status_code=403, content={
            "error": ("this write needs the confirmation the page itself carries (X-Mnem-Confirm): open "
                      f"/me/{archive} in the room and use the buttons there. Nothing was done."), "filed": False})
    return None


def mount_machine_register(app: FastAPI, svc: MachineRegisterService) -> None:
    @app.get("/api/archives/{archive}/machine/register")
    def reg_status(archive: str):
        try:
            return svc.status(archive)           # a read: it changes nothing (activation is its own POST)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine/mint")
    def reg_mint(archive: str, b: Optional[dict] = Body(default=None),
                 x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := _guard(svc, archive, x_mnem_confirm)) is not None:
            return bad
        try:
            return svc.mint(archive, (b or {}).get("name"), click=(b or {}).get("click"))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine/register/describe")
    def reg_describe(archive: str, b: Optional[dict] = Body(default=None)):
        """MC3: check a description and show exactly what would be sent. Pure: reads nothing, writes nothing."""
        return describe((b or {}).get("good_at"))

    @app.post("/api/archives/{archive}/machine/register/plan")
    def reg_plan(archive: str, b: Optional[dict] = Body(default=None),
                 x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := _guard(svc, archive, x_mnem_confirm)) is not None:
            return bad
        try:
            return svc.plan(archive, (b or {}).get("name"), (b or {}).get("good_at"))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine/register/confirm")
    def reg_confirm(archive: str, b: Optional[dict] = Body(default=None),
                    x_mnem_confirm: Optional[str] = Header(default=None),
                    x_mnem_target: Optional[str] = Header(default=None)):
        if (bad := _guard(svc, archive, x_mnem_confirm, consume=True)) is not None:
            return bad
        try:
            return svc.confirm(archive, (b or {}).get("digest"), target=x_mnem_target)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine/register/discard")
    def reg_discard(archive: str, x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := _guard(svc, archive, x_mnem_confirm)) is not None:
            return bad
        try:
            return svc.discard(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine/register/activate")
    def reg_activate(archive: str, x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := _guard(svc, archive, x_mnem_confirm)) is not None:
            return bad
        try:
            return svc.activate(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine/retire")
    def reg_retire(archive: str, b: Optional[dict] = Body(default=None),
                   x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := _guard(svc, archive, x_mnem_confirm)) is not None:
            return bad
        try:
            return svc.retire(archive, click=(b or {}).get("click"))
        except JoinError as e:
            return _err(e)
