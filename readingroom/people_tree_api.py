"""The acting person's people tree (`readingroom.people_tree`): read only.

    GET /api/archives/<a>/people-tree    the acting address's person, their machines and each machine's agents
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .people_tree import PeopleTreeService
from .session import JoinError


def mount_people_tree(app: FastAPI, svc: PeopleTreeService) -> None:
    @app.get("/api/archives/{archive}/people-tree")
    def people_tree(archive: str):
        try:
            return svc.view(archive)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
