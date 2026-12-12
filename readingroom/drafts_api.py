"""Draft routes: the JSON API behind /drafts. Lists of paths travel as newline-separated form fields.

Nothing here signs or pushes. Pull runs in the background (a disk walk or a Photos dump can take a while);
its job is read back from `GET /api/drafts/jobs`.
"""
from __future__ import annotations

import json
import os
from html import escape
import re

from fastapi import FastAPI, Form
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .drafts import DraftError, DraftService, Jobs
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def _lines(v: str) -> list:
    return [x.strip() for x in (v or "").split("\n") if x.strip()]


def _origin(kind: str, path: str, uri: str, mount: str) -> dict:
    o = {"kind": kind}
    if path:
        o["path"] = path
    if uri:
        o["uri"] = uri
    if mount:
        o["mount"] = mount
    return o


def thumb_file(svc: DraftService, did: str, path: str):
    """The thumbnail a source left for one item: `views/thumbs/<id8>.jpg`, id8 being the first 8 characters of
    its Photos id, lowercased. The file name is COMPUTED and checked, never taken from the request, so nothing
    outside the draft's own views/thumbs can be named. None when there is no such picture."""
    try:
        node = svc.item(did, path)
    except DraftError:
        return None
    id8 = str((node.get("meta") or {}).get("photos_id") or "")[:8].lower()
    if node.get("t") != "item" or not re.fullmatch(r"[0-9a-z]{8}", id8):
        return None
    f = os.path.join(svc._dir(did), "views", "thumbs", id8 + ".jpg")
    return f if os.path.isfile(f) else None


def mount_drafts(app: FastAPI, svc: DraftService, jobs: Jobs) -> None:
    app.state.drafts = svc

    @app.get("/drafts", response_class=HTMLResponse)
    def drafts_page() -> HTMLResponse:
        return app.state.render("drafts.html")

    @app.get("/drafts/{did}", response_class=HTMLResponse)
    def draft_page(did: str) -> HTMLResponse:
        try:
            d = svc.get(did)
        except DraftError as e:
            return HTMLResponse(f"<p>{escape(str(e))}. <a href=\"/drafts\">All drafts</a></p>", status_code=404)
        return app.state.render("draft.html", draft=d)

    @app.get("/api/drafts/{did}/thumb")
    def thumb(did: str, path: str = ""):
        f = thumb_file(svc, did, path)
        if not f:
            return JSONResponse(status_code=404, content={"error": "no thumbnail"})
        return FileResponse(f, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    def guard(fn):
        try:
            return fn()
        except (DraftError, JoinError) as e:
            return _err(e)

    @app.get("/api/drafts")
    def drafts():
        return {"drafts": svc.list(), "jobs": jobs.list()}

    @app.get("/api/drafts/jobs")
    def all_jobs(draft: str = ""):
        return {"jobs": jobs.list(draft or None)}

    @app.post("/api/drafts")
    def create(name: str = Form(...), kind: str = Form(""), path: str = Form(""), uri: str = Form(""),
               mount: str = Form("")):
        """A new draft, optionally with its first origin; the first pull runs as a background job."""
        def go():
            origins = [_origin(kind, path, uri, mount)] if kind else []
            d = svc.create(name, origins, pull=False)
            job = jobs.start("pull", lambda: svc.pull(d["id"])["pull"], draft=d["id"]) if origins else None
            return {**d, "job": job}
        return guard(go)

    @app.get("/api/drafts/{did}")
    def get(did: str):
        return guard(lambda: svc.get(did))

    @app.get("/api/drafts/{did}/children")
    def children(did: str, folder: str = "/"):
        return guard(lambda: svc.children(did, folder))

    @app.get("/api/drafts/{did}/history")
    def history(did: str, limit: int = 500):
        return guard(lambda: {"history": svc.history(did, limit)})

    @app.post("/api/drafts/{did}/origins")
    def add_origin(did: str, kind: str = Form(...), path: str = Form(""), uri: str = Form(""),
                   mount: str = Form("")):
        """Checked now (a refusal is a 409 here, not a failed job later); the pull runs as a job."""
        def go():
            o = _origin(kind, path, uri, mount)
            svc.check_origin(did, o)
            return jobs.start("pull", lambda: svc.add_origin(did, o)["pull"], draft=did)
        return guard(go)

    @app.post("/api/drafts/{did}/origins/remove")
    def remove_origin(did: str, index: int = Form(...)):
        return guard(lambda: svc.remove_origin(did, index)["rebuild"])

    @app.post("/api/drafts/{did}/pull")
    def pull(did: str):
        def go():
            svc._open_meta(did)
            return jobs.start("pull", lambda: svc.pull(did)["pull"], draft=did)
        return guard(go)

    @app.post("/api/drafts/{did}/reapply")
    def reapply(did: str):
        return guard(lambda: svc.reapply(did)["reapply"])

    @app.post("/api/drafts/{did}/mkdir")
    def mkdir(did: str, path: str = Form(...)):
        return guard(lambda: svc.mkdir(did, path))

    @app.post("/api/drafts/{did}/move")
    def move(did: str, paths: str = Form(...), into: str = Form(...)):
        return guard(lambda: svc.move(did, _lines(paths), into))

    @app.post("/api/drafts/{did}/rename")
    def rename(did: str, path: str = Form(...), name: str = Form(...)):
        return guard(lambda: svc.rename(did, path, name))

    @app.post("/api/drafts/{did}/drop")
    def drop(did: str, paths: str = Form(...)):
        return guard(lambda: svc.drop(did, _lines(paths)))

    @app.post("/api/drafts/{did}/select")
    def select(did: str, ticked: str = Form(""), rounds: str = Form("")):
        """`ticked`: newline-separated paths; `rounds`: JSON list of lists (the filter rounds)."""
        def go():
            try:
                r = json.loads(rounds) if rounds.strip() else []
            except json.JSONDecodeError as e:
                raise DraftError(f"rounds is not valid JSON: {e}") from None
            return svc.select(did, _lines(ticked), r)
        return guard(go)

    @app.get("/api/drafts/{did}/under")
    def under(did: str, paths: str = ""):
        return guard(lambda: {"items": svc.under(did, _lines(paths))})

    @app.get("/api/drafts/{did}/collections/{name}")
    def collection(did: str, name: str):
        return guard(lambda: svc.collection(did, name))

    @app.post("/api/drafts/{did}/collections")
    def save_collection(did: str, name: str = Form(...), label: str = Form(""), items: str = Form(""),
                        children: str = Form(""), note: str = Form("")):
        return guard(lambda: svc.save_collection(did, name, label=label, items=_lines(items),
                                                 children=_lines(children), note=note))

    @app.post("/api/drafts/{did}/connections")
    def connect(did: str, uri: str = Form(...), label: str = Form("")):
        return guard(lambda: svc.connect(did, uri, label))

    @app.post("/api/drafts/{did}/connections/remove")
    def disconnect(did: str, uri: str = Form(...)):
        return guard(lambda: svc.disconnect(did, uri))

    @app.post("/api/drafts/{did}/close")
    def close(did: str):
        return guard(lambda: svc.close(did))

    @app.post("/api/drafts/{did}/reopen")
    def reopen(did: str):
        return guard(lambda: svc.reopen(did))


def mount_draft_push(app: FastAPI, push) -> None:
    """Plan → stage → confirm (signs, on the person's word) → or cancel."""
    app.state.draft_push = push

    def guard(fn):
        from .staging import UnlinkedItems
        try:
            return fn()
        except UnlinkedItems as e:          # the soft gate: the sheet asks a second time, naming the items
            return JSONResponse(status_code=409, content=e.payload())
        except (DraftError, JoinError) as e:
            return _err(e)

    @app.get("/api/draft-actions")
    def actions(since: str = ""):
        """The room actions drafts did, for the conversation record (`converse.py actions`)."""
        return {"actions": push.actions(since)}

    @app.get("/api/drafts/{did}/pushes")
    def pushes(did: str):
        return guard(lambda: {"pushes": push.pushes(did)})

    @app.post("/api/drafts/{did}/push/plan")
    def plan(did: str, uri: str = Form(...), what: str = Form("selection")):
        return guard(lambda: push.plan(did, uri, what))

    @app.get("/api/drafts/{did}/push/{pid}")
    def show(did: str, pid: str):
        return guard(lambda: push._load(did, pid))

    @app.post("/api/drafts/{did}/push/{pid}/stage")
    def stage(did: str, pid: str):
        return guard(lambda: push.stage(did, pid))

    @app.post("/api/drafts/{did}/push/{pid}/confirm")
    def confirm(did: str, pid: str, message: str = Form(""), confirm_unlinked: str = Form("")):
        """SIGNS with the person's key: one commit per book. Only on their word. `confirm_unlinked` (one path per
        line) is the second confirmation for items with no edges (E3's soft gate)."""
        named = [p for p in confirm_unlinked.split("\n") if p.strip()]
        return guard(lambda: push.confirm(did, pid, message, confirm_unlinked=named or None))

    @app.post("/api/drafts/{did}/push/{pid}/cancel")
    def cancel(did: str, pid: str):
        return guard(lambda: push.cancel(did, pid))
