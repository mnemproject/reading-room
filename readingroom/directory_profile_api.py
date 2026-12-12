"""The directory profile (`readingroom.directory_profile`) and this machine's ID check (`readingroom.machine_id`).

    GET  /me/<archive>                              the page
    GET  /api/archives/<a>/me                       the identity document's profile fields (editable), the names and
                                                    email (read-only), the current sheet, and the latest
                                                    `update_whoami`'s status. Files nothing.
    POST /api/archives/<a>/me/plan                  form: `edits` (JSON of PROFILE_FIELDS) and an optional `photo`.
                                                    STAGES the proposal (and the photo) in the principal book and
                                                    returns the sheet with its digest. Signs nothing.
    POST /api/archives/<a>/me/confirm               `{digest}`: the person's yes — pushes exactly the staged sheet and
                                                    files ONE `update_whoami` (chain writes under their key)
    POST /api/archives/<a>/me/discard               unstages the sheet's own items
    GET  /api/archives/<a>/machine                  this machine's fingerprint on this chain (and its first 8 characters;
                                                    the raw ID never leaves), and the check against the machine record
"""
from __future__ import annotations

import json
from typing import Optional

from fastapi import Body, FastAPI, File, Form, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

from .directory_profile import DirectoryProfileError, DirectoryProfileService, DirectoryProfileStale, PHOTO_MAX
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, DirectoryProfileStale):
        return JSONResponse(status_code=409, content={"error": str(e), "filed": False})
    if isinstance(e, DirectoryProfileError):
        return JSONResponse(status_code=400, content={"error": str(e), "filed": False})
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_directory_profile(app: FastAPI, svc: DirectoryProfileService, machine=None) -> None:
    @app.get("/me/{archive}", response_class=HTMLResponse)
    def me_page(archive: str) -> HTMLResponse:
        reg = getattr(app.state, "machine_register", None)
        # the machine-register confirmation lives ONLY in the page (never in a JSON answer)
        return app.state.render("directory_profile.html", archive=archive,
                                register_token=reg.tokens.issue(archive) if reg is not None else "")

    @app.get("/api/archives/{archive}/me")
    def me(archive: str):
        try:
            return svc.read(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/me/plan")
    async def me_plan(archive: str, edits: str = Form("{}"), photo: Optional[UploadFile] = File(None)):
        try:
            parsed = json.loads(edits or "{}")
        except json.JSONDecodeError as e:
            return _err(DirectoryProfileError(f"edits are not valid JSON: {e}"))
        pic = None
        if photo is not None and photo.filename:
            data = await photo.read(PHOTO_MAX + 1)
            pic = (photo.filename, data)
        try:
            return svc.plan(archive, parsed, pic)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/me/confirm")
    def me_confirm(archive: str, b: Optional[dict] = Body(default=None)):
        try:
            return svc.confirm(archive, (b or {}).get("digest"))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/me/discard")
    def me_discard(archive: str):
        try:
            return svc.discard(archive)
        except JoinError as e:
            return _err(e)

    if machine is not None:
        @app.get("/api/archives/{archive}/machine")
        def machine_view(archive: str):
            try:
                return machine.view(archive)
            except Exception as e:  # noqa: BLE001 — a machine ID file that is not one is said, not hidden
                return JSONResponse(status_code=409, content={"error": f"{type(e).__name__}: {e}"})
