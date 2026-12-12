"""People by department (`readingroom.departments`): read only.

    GET /departments/<archive>                          the page
    GET /api/archives/<a>/departments                   each active department's people and machines, the
                                                        people-by-department matrix, and `may_connect` for the person
                                                        the room acts as
    GET /api/archives/<a>/departments/archived          the same for ARCHIVED departments; the page asks only when its
                                                        Archived tab is opened
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .departments import DepartmentService
from .session import JoinError


def mount_departments(app: FastAPI, svc: DepartmentService) -> None:
    @app.get("/departments/{archive}", response_class=HTMLResponse)
    def departments_page(archive: str) -> HTMLResponse:
        return app.state.render("departments.html", archive=archive)

    @app.get("/api/archives/{archive}/departments")
    def departments(archive: str):
        try:
            return svc.view(archive)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})

    @app.get("/api/archives/{archive}/departments/archived")
    def departments_archived(archive: str):
        try:
            return svc.view(archive, archived=True)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
