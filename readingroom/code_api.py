"""Code-view routes: the repository reading of a codebook.

Every route is a READ and every failure is a refusal the page can print — `JoinError` → 409 with
`{"error": …}`, the shape the rest of this API speaks. A book that is not a codebook refuses here
with a sentence naming what it lacks, rather than 500-ing somewhere inside a tree walk.
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .code import CodeService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_code(app: FastAPI, svc: CodeService) -> None:
    base = "/api/archives/{archive}/books/{book}/code"

    @app.get(base + "/meta")
    def code_meta(archive: str, book: str):
        """Is this a repository, and what does its repo record say? Never refuses on the KIND
        question — a data book answers `is_codebook: false`, which is what the view toggle needs."""
        out: dict = {"book": book, "is_codebook": svc.is_codebook(archive, book)}
        if not out["is_codebook"]:
            return out
        try:
            out["repo"] = svc.repo_meta(archive, book)
        except JoinError as e:
            out["error"] = str(e)
            return out
        if svc.incomplete_repo(archive, book):
            # `vcs_init` landed but `vcs_commit` did not (a door run that stopped between them): tree and log would
            # answer 409 "unknown branch", so say what it is instead of calling it a finished code book
            out.update(is_codebook=False, incomplete_repo=True, resumable=True,
                       note="a repo that was started but has no commit yet (its first commit did not land): plan "
                            "and run 'make this book a repo' again to finish it; only the missing act is signed")
        return out

    @app.get(base + "/branches")
    def code_branches(archive: str, book: str):
        try:
            return svc.branches(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/tree")
    def code_tree(archive: str, book: str, refish: str = "", path: str = "/"):
        try:
            return svc.tree(archive, book, refish, path)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/file")
    def code_file(archive: str, book: str, path: str, refish: str = ""):
        try:
            return svc.file(archive, book, refish, path)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/log")
    def code_log(archive: str, book: str, branch: str = "", limit: int = 30, cursor: str = ""):
        try:
            return svc.log(archive, book, branch, limit, cursor)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/commit")
    def code_commit(archive: str, book: str, kuri: str = ""):
        try:
            return svc.commit(archive, book, kuri)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/diff")
    def code_diff(archive: str, book: str, from_refish: str = "", to_refish: str = ""):
        try:
            return svc.diff(archive, book, from_refish, to_refish)
        except JoinError as e:
            return _err(e)

    @app.get(base + "/file-diff")
    def code_file_diff(archive: str, book: str, path: str, from_refish: str = "",
                       to_refish: str = ""):
        try:
            return svc.file_diff(archive, book, from_refish, to_refish, path)
        except JoinError as e:
            return _err(e)
