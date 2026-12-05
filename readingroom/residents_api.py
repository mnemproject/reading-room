"""Routes for review: the review service URL per archive, "send for
review" from a bookmark, the jobs this room sent, and "accept" an approved one (staged, never pushed).

Every writer here is a POST behind the app's same-origin guard (server.local_origin_only): each one SIGNS with the
operator's identity, so a cross-site page must never be able to drive it."""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse

from .residents import ResidentsService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def _off() -> JSONResponse:
    """The vendored archivist is too old for review: the routes say so plainly instead of failing late."""
    from .residents import UNAVAILABLE
    return JSONResponse(status_code=501, content={"error": UNAVAILABLE})


def mount_residents(app: FastAPI, svc: ResidentsService) -> None:
    app.state.residents = svc

    @app.get("/api/archives/{archive}/residents/hands")
    def hands(archive: str):
        return {**svc.hands(archive), "available": svc.available()}

    @app.post("/api/archives/{archive}/residents/hands")
    def set_hands(archive: str, url: str = Form("")):
        try:
            return svc.set_hands(archive, url.strip() or None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/residents/send")
    def send(archive: str, book: str, path: str = Form(...), assignees: str = Form(...),
             reviewers: str = Form(...), instructions: str = Form(""), due: Optional[str] = Form(None)):
        if not svc.available():
            return _off()
        try:
            return svc.send(archive, book, path, assignees=assignees, reviewers=reviewers,
                            instructions=instructions, due=(due or "").strip() or None)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/residents/uploads/{job_id}")
    def upload_progress(archive: str, job_id: str):
        """How far the background upload of a job's copy has got — the page polls this after Send."""
        if not svc.available():
            return _off()
        try:
            return svc.progress(archive, job_id)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})

    @app.post("/api/archives/{archive}/residents/uploads/{job_id}/resume")
    def upload_resume(archive: str, job_id: str):
        if not svc.available():
            return _off()
        try:
            return svc.resume(archive, job_id)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/residents/jobs")
    def jobs(archive: str):
        if not svc.available():
            return _off()
        try:
            return svc.jobs(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/residents/jobs/{job_id}/accept")
    def accept(archive: str, job_id: str):
        if not svc.available():
            return _off()
        try:
            return svc.accept(archive, job_id)
        except JoinError as e:
            return _err(e)
