"""Namespace routes (docs/namespaces-ui-plan.md, U1): the overview, one level at a time, and one namespace.

    GET /api/archives/<archive>/namespaces?parent=/acme        → the namespaces directly under `parent`
    GET /api/archives/<archive>/namespaces/<path:path>         → one namespace: repos, volumes, children
    GET /api/archives/<archive>/archived?namespace=/acme       → the Archived tab: archived books and namespaces
    POST /api/archives/<archive>/seats/plan                    → STAGE a seat action (seat me / seat someone / leave)
    POST /api/archives/<archive>/seats/<plan>/run              → the person's Confirm, with the plan's digest: signs
                                                                 ONE extrinsic and reads it back (readingroom.seats)
    POST /api/archives/<archive>/seats/<plan>/discard          → drop a staged plan

The first two leave archived books and namespaces out (organization plan O11, O17). The Archived tab's read is its own
route, which the pages call ONLY when the tab is opened; it is not a sub-path of a namespace, so no namespace's name
can collide with it. The reads answer 404 for a path this identity cannot see, and 400 for one no namespace can be
called. The seat routes are writes (the same-origin signal applies); only `run` signs, and only the staged plan whose
digest it is sent.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .namespaces import BadNamespacePath, NamespaceError, NamespaceService, normalize
from .seats import SeatError, SeatNotFound, SeatStale
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, SeatNotFound):
        return JSONResponse(status_code=404, content={"error": str(e)})
    if isinstance(e, SeatStale):
        return JSONResponse(status_code=409, content={"error": str(e), "signed": False})
    if isinstance(e, SeatError):
        return JSONResponse(status_code=400, content={"error": str(e)})
    if isinstance(e, BadNamespacePath):
        return JSONResponse(status_code=400, content={"error": str(e)})
    if isinstance(e, NamespaceError):
        return JSONResponse(status_code=404, content={"error": str(e)})
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_namespaces(app: FastAPI, svc: NamespaceService, seats=None) -> None:
    @app.get("/n/{archive}", response_class=HTMLResponse)
    def overview_page(archive: str) -> HTMLResponse:
        return app.state.render("namespaces.html", archive=archive, path="/")

    @app.get("/n/{archive}/{path:path}", response_class=HTMLResponse)
    def focus_page(archive: str, path: str) -> HTMLResponse:
        try:
            p = normalize(path)
        except NamespaceError:
            p = "/"
        return app.state.render("namespaces.html", archive=archive, path=p)

    @app.get("/api/archives/{archive}/namespaces")
    def namespaces(archive: str, parent: Optional[str] = "/"):
        try:
            return svc.children(archive, normalize(parent))
        except (NamespaceError, JoinError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/archived")
    def archived(archive: str, namespace: Optional[str] = "/"):
        try:
            return svc.archived(archive, normalize(namespace))
        except (NamespaceError, JoinError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/seats/plan")
    def seat_plan(archive: str, b: Optional[dict] = Body(default=None)):
        if seats is None:
            return JSONResponse(status_code=404, content={"error": "this room has no seat service"})
        try:
            return seats.plan(archive, b or {})
        except (NamespaceError, JoinError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/seats/{plan_id}/run")
    def seat_run(archive: str, plan_id: str, b: Optional[dict] = Body(default=None)):
        if seats is None:
            return JSONResponse(status_code=404, content={"error": "this room has no seat service"})
        try:
            # the digest the sheet showed: only that exact plan is signed
            return seats.run(archive, plan_id, (b or {}).get("digest"))
        except (NamespaceError, JoinError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/seats/{plan_id}/discard")
    def seat_discard(archive: str, plan_id: str):
        if seats is None:
            return JSONResponse(status_code=404, content={"error": "this room has no seat service"})
        try:
            return seats.discard(archive, plan_id)
        except (NamespaceError, JoinError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/namespaces/{path:path}")
    def namespace(archive: str, path: str):
        try:
            return svc.get(archive, normalize(path))
        except (NamespaceError, JoinError) as e:
            return _err(e)
