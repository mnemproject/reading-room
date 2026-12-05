"""Updates on the room's page (and for Claude): what the desktop program found, and Update on the person's word.

The desktop program (readingroom/desktop.py) does the checking, verifying and swapping. It writes what it found
to `<data dir>/update-status.json`. This module only READS that and, when the person presses Update, asks that
same program to press its own Update (`<data dir>/desktop-update`, naming its pid). Nothing here fetches, verifies
or installs, so a page cannot make the program take anything the signed feed did not offer.

    GET  /api/updates          {state, line, version?, notes?, running?, can_apply, settings}
    POST /api/updates/apply    {version}: asks the desktop program to update to exactly that version (409 when
                               nothing is offered, or the offer is now another version)
    POST /api/updates/settings {line?, auto?}: the release line to follow (`stable`, or `nightly`: builds signed
                               unattended by the nightly's download key) and whether a payload update applies by
                               itself at the program's next start (off by default). Returns the settings.
                               A change that TRUSTS MORE (moving to `nightly`, turning `auto` on) is not applied
                               at once: the answer is 202 with a one-time `confirm` token, valid 5 minutes, and
                               the change applies only on a second POST {confirm}. A page of another origin
                               cannot read that answer, so it cannot confirm. Show the person what it does first.

`line` in the view is the one-line description; the release line is `settings.line`.

`state` is one of `source` (a run from source: update with git), `off`, `current`, `available`, `installer`,
`updating`, `stale` (the program that wrote the status is gone).
"""
from __future__ import annotations

import json
import secrets
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import updates


#: How long a confirmation token for a change that trusts more stays good.
CONFIRM_SECONDS = 300


def _alive(data_dir: str, pid) -> bool:
    """The program that wrote the status still runs: its pid is alive AND is the one in the desktop program's
    own run file (a pid reused by another process after a crash is not it)."""
    from .desktop import pid_alive, run_file
    try:
        with open(run_file(data_dir), encoding="utf-8") as f:
            running = int(json.load(f).get("pid", 0))
        return running == int(pid) and pid_alive(running)
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def view(data_dir: str) -> dict:
    return {**_view(data_dir), "settings": updates.read_settings(data_dir)}


def _view(data_dir: str) -> dict:
    status = updates.read_status(data_dir)
    if not status:
        return {"state": "source", "line": updates.describe({}), "can_apply": False}
    offer = status.get("offer") if isinstance(status.get("offer"), dict) else None
    out = {"line": updates.describe(status), "running": status.get("running") or "", "can_apply": False}
    if not _alive(data_dir, status.get("pid")):
        return {**out, "state": "stale", "line": "the desktop program that checked is not running"}
    if status.get("busy"):
        return {**out, "state": "updating"}
    if offer:
        out.update(version=str(offer.get("version") or ""), notes=str(offer.get("notes") or "")[:2000])
        if offer.get("kind") == "payload":
            return {**out, "state": "available", "can_apply": True}
        return {**out, "state": "installer"}
    return {**out, "state": "current" if status.get("enabled") else "off"}


def mount_updates(app: FastAPI, data_dir: str) -> None:
    @app.get("/api/updates")
    def updates_view():
        return view(data_dir)

    @app.post("/api/updates/apply")
    async def updates_apply(request: Request):
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = None
        asked = body.get("version") if isinstance(body, dict) else None
        if not isinstance(asked, str) or not updates.parse_version(asked):
            return JSONResponse(status_code=400, content={"error": "say which version: {\"version\": \"…\"}"})
        v = view(data_dir)
        if not v["can_apply"]:
            return JSONResponse(status_code=409, content={"error": f"nothing to update: {v['line']}"})
        if v["version"] != asked:
            return JSONResponse(status_code=409, content={
                "error": f"the offer is now {v['version']}, not {asked}: show it to the person again",
                "version": v["version"]})
        updates.request_apply(data_dir, int(updates.read_status(data_dir)["pid"]), asked)
        return {"asked": True, "version": v["version"],
                "line": f"updating to {v['version']}: the room restarts on it shortly"}

    pending: dict = {}                       # confirm token -> (the change, when it was asked)

    @app.post("/api/updates/settings")
    async def updates_settings(request: Request):
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = None
        if isinstance(body, dict) and set(body) == {"confirm"}:
            asked = pending.pop(str(body["confirm"]), None) if isinstance(body["confirm"], str) else None
            for k, (_, at) in list(pending.items()):
                if time.monotonic() - at > CONFIRM_SECONDS:
                    pending.pop(k, None)
            if asked is None or time.monotonic() - asked[1] > CONFIRM_SECONDS:
                return JSONResponse(status_code=409, content={"error": "that confirmation is unknown, used or "
                                                                       "expired: ask again"})
            return updates.write_settings(data_dir, **asked[0])
        if not isinstance(body, dict) or not set(body) <= {"line", "auto"}:
            return JSONResponse(status_code=400, content={"error": "say {\"line\": \"stable\"|\"nightly\"} and/or "
                                                                   "{\"auto\": true|false}"})
        change = {"line": body.get("line"), "auto": body.get("auto")}
        if change["line"] is not None and change["line"] not in updates.LINES:
            return JSONResponse(status_code=400, content={"error": f"{change['line']!r} is not a release line"})
        if change["auto"] is not None and not isinstance(change["auto"], bool):
            return JSONResponse(status_code=400, content={"error": "auto is true or false"})
        now = updates.read_settings(data_dir)
        more_trust = ((change["line"] == "nightly" and now["line"] != "nightly")
                      or (change["auto"] is True and not now["auto"]))
        if more_trust:
            token = secrets.token_urlsafe(18)
            pending[token] = (change, time.monotonic())
            what = []
            if change["line"] == "nightly":
                what.append("follow the nightly line: builds signed unattended by the nightly's download key")
            if change["auto"] is True:
                what.append("apply a payload update by itself at the program's next start")
            return JSONResponse(status_code=202, content={
                "confirm": token, "asks": change,
                "line": "This would " + " and ".join(what) + ". Ask the person; on their yes, POST "
                        "{\"confirm\": \"<token>\"} within 5 minutes."})
        try:
            return updates.write_settings(data_dir, **change)
        except updates.UpdateError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})
