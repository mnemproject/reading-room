"""Crossings routes: the tray page and its API (add, remove, stage all, commit all)."""
from __future__ import annotations

import json

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .crossings import CrossingService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def _on(v: str) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def mount_crossings(app: FastAPI, svc: CrossingService) -> None:
    @app.get("/crossings/{archive}", response_class=HTMLResponse)
    def crossings_page(archive: str) -> HTMLResponse:
        return app.state.render("crossings.html", archive=archive)

    @app.get("/api/archives/{archive}/crossings")
    def tray(archive: str):
        try:
            return svc.list(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/crossings")
    def add(archive: str, src_book: str = Form(...), dst_book: str = Form(...), dst_list: str = Form(...),
            items: str = Form(...), times: str = Form(""), clips: str = Form(""), title: str = Form("")):
        """`items`: newline-separated paths in src_book. `clips`: JSON {item: [{start, end, text}]}."""
        try:
            c = json.loads(clips) if clips.strip() else {}
            if not isinstance(c, dict):
                raise JoinError("clips is a JSON object of item → clips")
            return svc.add(archive, src_book, items.split("\n"), dst_book, dst_list,
                           times=_on(times), clips=c, title=title)
        except json.JSONDecodeError as e:
            return _err(JoinError(f"clips is not valid JSON: {e}"))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/crossings/{cid}/remove")
    def remove(archive: str, cid: str):
        try:
            return svc.remove(archive, cid)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/crossings/stage")
    def stage_all(archive: str):
        try:
            return svc.stage_all(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/crossings/commit")
    def commit_all(archive: str, message: str = Form(""), include_others: str = Form(""),
                   confirm_unlinked: str = Form("")):
        """Signs: one commit per destination book, with the person's key. Only on their word. `confirm_unlinked`
        (one path per line) is the second confirmation for OTHER staged items with no edges (E3's soft gate)."""
        try:
            return svc.commit_all(archive, message=message, include_others=_on(include_others),
                                  confirm_unlinked=[p for p in confirm_unlinked.split("\n") if p.strip()] or None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/crossings/clear")
    def clear(archive: str):
        try:
            return svc.clear_committed(archive)
        except JoinError as e:
            return _err(e)
