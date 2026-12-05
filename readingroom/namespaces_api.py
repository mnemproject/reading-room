"""Namespace routes (docs/namespaces-ui-plan.md, U1): the overview, one level at a time, and one namespace.

    GET /api/archives/<archive>/namespaces?parent=/acme        → the namespaces directly under `parent`
    GET /api/archives/<archive>/namespaces/<path:path>         → one namespace: repos, volumes, children

Reads only. Both answer 404 for a path this identity cannot see, and 400 for one no namespace can be called.
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .namespaces import BadNamespacePath, NamespaceError, NamespaceService, normalize
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, BadNamespacePath):
        return JSONResponse(status_code=400, content={"error": str(e)})
    if isinstance(e, NamespaceError):
        return JSONResponse(status_code=404, content={"error": str(e)})
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_namespaces(app: FastAPI, svc: NamespaceService) -> None:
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

    @app.get("/api/archives/{archive}/namespaces/{path:path}")
    def namespace(archive: str, path: str):
        try:
            return svc.get(archive, normalize(path))
        except (NamespaceError, JoinError) as e:
            return _err(e)
