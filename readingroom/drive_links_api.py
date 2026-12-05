"""Routes for "Share this folder": the drive URL per archive, asking the drive for a read or an upload link into
a folder, the folder's live links, revoking one the person made, whether a book is on the drive, and asking the
custodian to connect it (`connect_drive`).

Every writer here is a POST behind the app's same-origin guard (server.local_origin_only): each one SIGNS with the
person's identity, so a cross-site page must never be able to drive it. The minted URL is in the mint's response
and nowhere else."""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse

from .drive_links import DriveLinksService, DriveRefused, file_type_choices, parse_types
from .session import JoinError

_NO_STORE = {"Cache-Control": "no-store"}


def _err(e: JoinError) -> JSONResponse:
    extra = e.payload if isinstance(e, DriveRefused) else {}
    return JSONResponse(status_code=409, content={**extra, "error": str(e)}, headers=_NO_STORE)


def _no_identity(what: str) -> JSONResponse:
    """An ask signed or filed in the person's name names the identity they were shown — never the room's
    guess at it."""
    return JSONResponse(status_code=400, headers=_NO_STORE, content={
        "error": f"this {what} names no identity — say which identity you are acting as (the `identity` "
                 f"field: the one the sheet showed); nothing was asked"})


def _off() -> JSONResponse:
    from .drive_links import UNAVAILABLE
    return JSONResponse(status_code=501, content={"error": UNAVAILABLE})


def mount_drive_links(app: FastAPI, svc: DriveLinksService) -> None:
    app.state.drive_links = svc

    @app.get("/api/archives/{archive}/drive")
    def drive(archive: str, about: int = 1):
        """The setting, and — when one is set and the lane is available — what the drive says about itself.
        `about=0` skips asking the drive (the home page only needs to know whether a drive is set)."""
        out = {**svc.drive(archive), "available": svc.available(), "connect_supported": svc.connect_supported(), "held_supported": svc.held_supported(), "scan_supported": svc.scan_supported(),
               "file_types": file_type_choices()}
        if out["url"] and out["available"] and about:
            try:
                out["about"] = svc.about(archive)
            except JoinError as e:
                out["about_error"] = str(e)
            except Exception:  # noqa: BLE001 — an unreachable drive is a sentence on the sheet, never a 500
                out["about_error"] = f"{out['url']} could not be reached"
        return out

    @app.post("/api/archives/{archive}/drive")
    def set_drive(archive: str, url: str = Form("")):
        try:
            return svc.set_drive(archive, url.strip() or None)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/drive/status")
    def status(archive: str, book: str):
        """Is this book on the drive — the drive's own word (cached a minute) and this room's ask, if any."""
        try:
            return JSONResponse(svc.status(archive, book), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/drive/connect")
    def connect(archive: str, book: str, reason: str = Form(""), identity: str = Form("")):
        """File `connect_drive` for this book in the person's name — the custodian approves it. `identity` is the
        identity the sheet showed, and is required: an ask in someone's name says whose."""
        if not identity.strip():
            return _no_identity("ask")
        try:
            return JSONResponse(svc.connect(archive, book, reason=reason.strip() or None,
                                            expect_identity=identity.strip()), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/drive/links")
    def links(archive: str, book: str, folder: str = "/"):
        if not svc.available():
            return _off()
        try:
            return JSONResponse(svc.links(archive, book, folder), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/drive/links")
    def mint(archive: str, book: str, mode: str = Form(...), folder: str = Form(...), who: str = Form(...),
             ttl_days: int = Form(30), identity: str = Form(""), types: str = Form("")):
        """`types`: an upload link's file-type categories, comma-separated (`images,video,documents`); empty or
        `any` takes any file. The Share sheet sends the default choice unless the person changes it."""
        if not svc.available():
            return _off()
        if not identity.strip():
            return _no_identity("link")
        try:
            return JSONResponse(svc.mint(archive, book, mode=mode, folder=folder, who=who.strip(),
                                         ttl_days=ttl_days, expect_identity=identity.strip(),
                                         types=parse_types(types)),
                                headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/drive/links/{jti}/revoke")
    def revoke(archive: str, book: str, jti: str, reason: str = Form("")):
        if not svc.available():
            return _off()
        try:
            return svc.revoke(archive, book, jti, reason.strip() or None)
        except JoinError as e:
            return _err(e)

    # ---- files mnemdrive's threat scan held (mnemdrive security S5b) ---------------------------------------

    @app.get("/api/archives/{archive}/books/{book}/drive/held")
    def held(archive: str, book: str, folder: str = "/"):
        """The files held at or under `folder`, for a writer of the book to release or discard."""
        if not svc.held_supported():
            return JSONResponse(status_code=501, content={"error": "held files need an updated room"})
        try:
            return JSONResponse(svc.held(archive, book, folder), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/drive/held/decide")
    def decide(archive: str, book: str, path: str = Form(...), held_object: str = Form(...),
               action: str = Form(...), identity: str = Form("")):
        """Release or discard one held file — signed with the person's key, so the page confirms first and sends
        the identity it showed."""
        if not svc.held_supported():
            return JSONResponse(status_code=501, content={"error": "held files need an updated room"})
        if not identity.strip():
            return _no_identity("decision")
        try:
            return JSONResponse(svc.decide(archive, book, path=path, held_object=held_object, action=action,
                                           expect_identity=identity.strip()), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/drive/scan")
    def scan_status(archive: str, book: str, folder: str = "/"):
        """How this folder's last scan-on-request went (mnemdrive security S6)."""
        if not svc.scan_supported():
            return JSONResponse(status_code=501, content={"error": "a folder scan needs an updated room"})
        try:
            return JSONResponse(svc.scan_status(archive, book, folder), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/drive/scan")
    def scan(archive: str, book: str, folder: str = Form(...), identity: str = Form("")):
        """Ask mnemdrive to scan this folder again now — in the person's name, so the page confirms first."""
        if not svc.scan_supported():
            return JSONResponse(status_code=501, content={"error": "a folder scan needs an updated room"})
        if not identity.strip():
            return _no_identity("scan")
        try:
            return JSONResponse(svc.scan(archive, book, folder, expect_identity=identity.strip()), headers=_NO_STORE)
        except JoinError as e:
            return _err(e)
