"""Updates on the room's page (and for Claude): what the desktop program found, and Update on the person's word.

The desktop program (readingroom/desktop.py) does the checking, verifying and swapping. It writes what it found
to `<data dir>/update-status.json`. This module only READS that and, when the person presses Update, asks that
same program to press its own Update (`<data dir>/desktop-update`, naming its pid). Nothing here fetches, verifies
or installs, so a page cannot make the program take anything the signed feed did not offer.

An install from the zip has no desktop program: `readingroom serve` itself checks and updates
(readingroom/update_loop.py) and writes the same status with `program: serve`. Its Update is that loop's, in this
same process, for exactly the version the person was shown.

    GET  /api/updates          {state, line, version?, notes?, running?, can_apply, can_check, build, failed?,
                               settings}: `build` is the room answering ({version, line, commit}); `failed` the
                               last update that failed here and was switched back ({version, why, at}), while it
                               is newer than what runs
    GET  /api/updates/unfinished {unsaved: {changes, archives}, running, unread}: what an update's restart would come upon.
                               The new front page asks it on the press of Update, and says it before it goes on. From this
                               computer only
    POST /api/updates/check    ask `serve`'s updater to read the feed now (an install from the zip; the desktop
                               program checks from its menu): 202, then GET shows what it found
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

`state` is one of `source` (no update status: a git checkout updates with git, an unzipped build is told how to get
the next build; `updates.install_kind` picks the words, never the behaviour), `off`, `current`, `available`, `installer`
(the desktop program needs a new installer), `shell` (an install from the zip needs a new install: download it and
run ./setup.sh), `updating`, `stale` (the program that wrote the status is gone).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import updates


#: How long a confirmation token for a change that trusts more stays good.
CONFIRM_SECONDS = 300


def _serve(status: dict) -> bool:
    """The status was written by `serve`'s own updater (an install from the zip), not the desktop program."""
    return status.get("program") == "serve"


def _alive(data_dir: str, pid, status: dict = None) -> bool:
    """The program that wrote the status still runs: its pid is alive AND is the one in the desktop program's
    own run file (a pid reused by another process after a crash is not it). `serve`'s updater runs in the room's
    own process: this one (the page), or a live one (`mnem doctor`, asking from beside it)."""
    from .desktop import pid_alive, run_file
    if _serve(status or {}):
        return isinstance(pid, int) and (pid == os.getpid() or pid_alive(pid))
    try:
        with open(run_file(data_dir), encoding="utf-8") as f:
            running = int(json.load(f).get("pid", 0))
        return running == int(pid) and pid_alive(running)
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def view(data_dir: str) -> dict:
    from . import BUILD
    out = {**_view(data_dir), "settings": updates.read_settings(data_dir),
           "build": {k: BUILD[k] for k in ("version", "line", "commit")}, "can_check": False}
    failed = _failed(data_dir, BUILD["version"])
    if failed:
        out["failed"] = failed
    return out


def _failed(data_dir: str, running: str) -> dict:
    """The last update that failed here (written by `serve`'s updater, readingroom/update_loop.py), while it is
    newer than the build answering (`running`, this process's own BUILD: never a status file another install may
    have left in a shared data dir). Once a later update has landed it says nothing about this room any more; a run
    from source (a version that does not parse) is never told about an install's failure."""
    from .update_loop import read_failed
    if not updates.parse_version(running):
        return {}
    got = read_failed(data_dir)
    v = got.get("version")
    if not (isinstance(v, str) and updates.parse_version(v) and updates.newer(v, running)):
        return {}
    return {"version": v, "why": str(got.get("why") or "")[:300], "at": got.get("at") if type(got.get("at")) is int
            else None}


def _view(data_dir: str) -> dict:
    status = updates.read_status(data_dir)
    if not status:
        return {"state": "source", "line": updates.describe({}), "can_apply": False}
    offer = status.get("offer") if isinstance(status.get("offer"), dict) else None
    out = {"line": updates.describe(status), "running": status.get("running") or "", "can_apply": False}
    if not _alive(data_dir, status.get("pid"), status):
        who = "the room that checked" if _serve(status) else "the desktop program that checked"
        return {**out, "state": "stale", "line": f"{who} is not running"}
    if status.get("busy"):
        return {**out, "state": "updating"}
    if offer:
        out.update(version=str(offer.get("version") or ""), notes=str(offer.get("notes") or "")[:2000])
        if _serve(status) and (offer.get("kind") != "payload" or status.get("needs_setup") == out["version"]):
            return {**out, "state": "shell", "line": str(status.get("note") or
                    f"Reading Room {out['version']} needs a new install: download it and run ./setup.sh")}
        if offer.get("kind") == "payload":
            return {**out, "state": "available", "can_apply": True}
        return {**out, "state": "installer"}
    return {**out, "state": "current" if status.get("enabled") else "off"}


#: every request that is not a plain read counts as work a restart would break off, except these: what pages send by themselves,
#: and what only looks. So a new route counts without anybody thinking of it
LOOKS = re.compile(r"^/api/updates/|^/api/signing/|/front/check/?$|/(?:poll|request-poll|preview|plan|peek|lookup|look|seen|read|resolve|records)/?$")


class AtWork:
    """Pure ASGI: how many requests that change something are being served now, from whichever tab or program they came."""

    def __init__(self, app, here: dict) -> None:
        self.app, self.here = app, here

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS") or LOOKS.search(scope.get("path") or ""):
            await self.app(scope, receive, send)
            return
        self.here["n"] += 1                 # on the event loop only
        try:
            await self.app(scope, receive, send)
        finally:
            self.here["n"] -= 1


def unfinished(app: FastAPI, here: dict) -> dict:
    changes = archives = 0
    running, unread = here["n"], False
    try:
        names = app.state.join.deployments()
    except Exception:  # noqa: BLE001 — what could not be read is said, never "nothing"
        names, unread = [], True
    for archive in names:
        try:
            n = sum(len(rows) for rows in app.state.front._unsaved(archive).values())          # noqa: SLF001
            changes, archives = changes + n, archives + bool(n)
        except Exception:  # noqa: BLE001 — as above; and the other archives are still counted
            unread = True
    try:
        running += sum(1 for j in app.state.draft_jobs.list() if j["state"] == "running")
        running += sum(1 for p in list(app.state.residents._progress.values()) if p.get("state") == "uploading")     # noqa: SLF001
    except Exception:  # noqa: BLE001
        unread = True
    return {"unsaved": {"changes": changes, "archives": archives}, "running": running, "unread": unread}


def mount_updates(app: FastAPI, data_dir: str) -> None:
    here = {"n": 0}
    app.add_middleware(AtWork, here=here)

    def loop():
        return getattr(app.state, "update_loop", None)

    @app.get("/api/updates")
    def updates_view():
        v = view(data_dir)
        return {**v, "can_check": loop() is not None and v["state"] not in ("stale", "updating")}

    @app.get("/api/updates/unfinished")
    def updates_unfinished():
        return unfinished(app, here)

    @app.post("/api/updates/check")
    def updates_check():
        if loop() is None:
            why = ("the desktop program checks from its menu-bar icon" if updates.read_status(data_dir)
                   else "a run from source updates with git" if updates.install_kind() == "checkout"
                   else "this unzipped build is not checking for updates itself: download the next build from "
                   + updates.FEED_BASE.split("/")[2] + " and run setup again")
            return JSONResponse(status_code=409, content={"error": why})
        loop().check_now()
        return JSONResponse(status_code=202, content={"asked": True, "line": "checking for updates…"})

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
        if _serve(updates.read_status(data_dir)):
            loop = getattr(app.state, "update_loop", None)
            if loop is None:
                return JSONResponse(status_code=409, content={"error": "this room is not updating itself"})
            loop.apply_later(asked)
        else:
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
            got = updates.write_settings(data_dir, **asked[0])
            if getattr(app.state, "update_loop", None) is not None:
                app.state.update_loop.settings_changed()
            return got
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
            got = updates.write_settings(data_dir, **change)
            if getattr(app.state, "update_loop", None) is not None:
                app.state.update_loop.settings_changed()
            return got
        except updates.UpdateError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})
