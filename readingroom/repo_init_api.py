"""Make an existing book a kilai repo (readingroom/repo_init.py): a plan, then a run on the person's yes.

    POST /api/archives/<a>/books/<book>/repo/plan   `{message?}`: checks the seat, the book key and the book's state and
                                                    returns the sheet (acts, target fingerprint, digest). Signs nothing.
                                                    A book that already is a repo answers `already_a_repo: true`.
    POST /api/archives/<a>/books/<book>/repo/run    `{digest}` + `X-Mnem-Target` (the sheet's `target_fingerprint`): signs
                                                    vcs_init + the first commit (and the import, if the files are not yet
                                                    under /worktrees/main/), then reads the repo back. A moved book is 409.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI, Header
from fastapi.responses import JSONResponse

from .repo_init import RepoInitError, RepoInitPartial, RepoInitService, RepoInitStale
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, RepoInitPartial):
        return JSONResponse(status_code=500, content={
            "error": str(e), "landed": e.done, "unknown": e.unknown,
            # True when an act landed; null (not false) when the act that raised may still have reached the chain
            "anchored": True if e.done else (None if e.unknown else False)})
    code = 409 if isinstance(e, RepoInitStale) else 400
    return JSONResponse(status_code=code, content={"error": str(e), "anchored": False})


def mount_repo_init(app: FastAPI, svc: RepoInitService) -> None:
    @app.post("/api/archives/{archive}/books/{book}/repo/plan")
    def repo_plan(archive: str, book: str, b: Optional[dict] = Body(default=None)):
        try:
            return svc.plan(archive, book, (b or {}).get("message"))
        except (RepoInitError, JoinError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/repo/run")
    def repo_run(archive: str, book: str, b: Optional[dict] = Body(default=None),
                 x_mnem_target: Optional[str] = Header(default=None)):
        if not x_mnem_target:
            return JSONResponse(status_code=409, content={
                "error": ("show the target card first (GET …/books/<book>/target-card) and send its fingerprint as "
                          "X-Mnem-Target: nothing was signed"), "anchored": False})
        try:
            return svc.run(archive, book, (b or {}).get("digest"), target=x_mnem_target)
        except (RepoInitError, JoinError) as e:
            return _err(e)
