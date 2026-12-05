"""Graph studio routes (docs/graph-studio-plan.md). S1: the scene, read-only."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .session import JoinError
from .studio import DEFAULT_HOPS, DEFAULT_NODES, StudioService


def mount_studio(app: FastAPI, svc: StudioService) -> None:
    @app.get("/api/archives/{archive}/books/{book}/studio/scene")
    def scene(archive: str, book: str, focus: str = "", hops: int = DEFAULT_HOPS,
              limit: int = DEFAULT_NODES):
        """One record and what it stands on, as `studio-scene/1` — the data every studio renderer draws."""
        if not focus:
            return JSONResponse(status_code=400, content={"error": "focus (a record's path) is required"})
        try:
            return svc.scene(archive, book, focus, hops=hops, max_nodes=limit)
        except (JoinError, ValueError) as e:     # ValueError: a malformed coordinate (e.g. ConversationError)
            return JSONResponse(status_code=409, content={"error": str(e)})
