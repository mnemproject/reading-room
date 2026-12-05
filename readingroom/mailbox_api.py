"""Mailbox routes: the inbox (root-watched, seen-set), one opened envelope, mark-read, and the page."""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .mailbox import MailboxService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_mailbox(app: FastAPI, svc: MailboxService, collect=None) -> None:
    """`collect` is the key-collection seam (`BrowseService.collect_keys`) the machine read drives."""
    @app.get("/mailbox/{archive}", response_class=HTMLResponse)
    def mailbox_page(archive: str) -> HTMLResponse:
        return app.state.render("mailbox.html", archive=archive)

    @app.get("/api/archives/{archive}/mailbox")
    def inbox(archive: str, force: int = 0):
        try:
            return svc.inbox(archive, force=bool(force))
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/deployments")
    def deployments(archive: str):
        """What is RUNNING for this operator, keyed `"<project_uuid>/<code_book>"`.

        SEPARATE from `/holdings` on purpose. Holdings is the page's spine and must stay fast; this walks
        the `/deployments` tree and opens a leaf per service, so folding it in would make every home load
        wait on it — and a deployments read that fails would take the whole page's book list with it.
        Asked for alongside, rendered onto the row when it answers."""
        try:
            return svc.deployments(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mailbox/apply")
    def apply(archive: str):
        """The ROOM reads the mail: acts on what arrived (a new project's books, offered coordinates, keys
        sealed to the operator) on its own cursor, which never touches the operator's read state."""
        try:
            return svc.apply(archive, collect=collect)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/mailbox/item")
    def item(archive: str, lane: str, kuri: str, path: str):
        try:
            return svc.open_item(archive, lane, kuri, path)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/mailbox/actions")
    def envelope_actions(archive: str, lane: str, kuri: str, path: str = ""):
        try:
            return svc.actions_for(archive, lane, kuri, path)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mailbox/read")
    def mark_read(archive: str, uuids: str = Form(...), lane: str = Form("")):
        try:
            return svc.mark_read(archive, [u.strip() for u in uuids.split(",") if u.strip()], lane)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/mailbox/seen")
    def seen(archive: str):
        try:
            return svc.seen_root(archive)
        except JoinError as e:
            return _err(e)
