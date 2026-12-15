"""Routes: connect this room to mnembyte as an agent, and act as that agent.

Every writer is a POST behind the app's same-origin guard: pairing and claiming SIGN with the operator's
identity, so a cross-site page must never be able to drive them."""
from __future__ import annotations

import json

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse

from .mnembyte_link import DEFAULT_SITE, MnembyteLinkService, check_site
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_mnembyte_link(app: FastAPI, svc: MnembyteLinkService, *, site: str = DEFAULT_SITE) -> None:
    """`site` is the one mnembyte this room may pair with; the form cannot name another, so a page cannot
    point the operator's signed pairing at a server of its own choosing."""
    app.state.mnembyte_link = svc
    pinned = check_site(site)

    @app.get("/api/archives/{archive}/mnembyte")
    def status(archive: str):
        try:
            return svc.status(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mnembyte/pair")
    def pair(archive: str, code: str = Form(...), site: str = Form(""),
             label: str = Form("Reading Room")):
        if site.strip() and site.strip().rstrip("/") != pinned:
            return JSONResponse(status_code=400, content={"error": f"this room pairs only with {pinned}"})
        try:
            return svc.pair(archive, code, site=pinned, label=label)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mnembyte/claim")
    def claim(archive: str):
        try:
            return svc.claim(archive)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/mnembyte/drives")
    def drives(archive: str):
        try:
            return svc.drives(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mnembyte/drives/{drive_id}/request")
    def request_access(archive: str, drive_id: str, access: str = Form("read")):
        try:
            return svc.request_access(archive, drive_id, access)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mnembyte/record")
    def save_record(archive: str, path: str = Form(...), record: str = Form(...), drive_id: str = Form("")):
        try:
            rec = json.loads(record)
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "record must be JSON"})
        try:
            return svc.save_record(archive, path, rec, drive_id=drive_id or None)
        except JoinError as e:
            return _err(e)
