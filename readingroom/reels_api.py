"""Routes for the AI-session player (see reels.py; docs/ai-session-player.md).

- `GET /play/<archive>/<book>/<path-to-record.yobj>[?version=<version.yobj path>]` is the PLAYER, a page on the
  room's origin. It frames the version's entry from the version folder's own host
  (`http://s-<id>.localhost:<port>/<entry>`), with play/pause, scrub, loop and a picker of the session's versions.
- `GET /api/archives/<archive>/books/<book>/reel?path=[&version=]` is the same reading as JSON.
"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .reels import ReelService
from .session import JoinError
from .sites_api import _site_url


def _info(request: Request, archive: str, book: str, got: dict) -> dict:
    site, reel = got["site"], got["reel"]
    origin = _site_url(request, site.label).rstrip("/")
    return {"archive": archive, "book": book, "label": site.label, "reel_origin": origin,
            "reel_url": origin + "/" + "/".join(quote(s) for s in reel["entry"].split("/")), "reel": reel}


def mount_reels(app: FastAPI, svc: ReelService) -> None:
    app.state.reels = svc

    @app.get("/play/{archive}/{book}/{path:path}")
    async def play(archive: str, book: str, path: str, request: Request, version: str = ""):
        try:
            got = await run_in_threadpool(svc.open, archive, book, "/" + path, version)
        except JoinError as e:
            parent = ("/" + path).rsplit("/", 1)[0] + "/"
            resp = app.state.render("play.html", archive=archive, book=book, error=str(e), info=None,
                                    record="/" + path, folder=parent)
            resp.status_code = 404
            return resp
        info = _info(request, archive, book, got)
        rec = info["reel"]["record"]
        return app.state.render("play.html", archive=archive, book=book, error="", info=info,
                                record=rec, folder=rec.rsplit("/", 1)[0] + "/")

    @app.get("/api/archives/{archive}/books/{book}/reel")
    async def reel(archive: str, book: str, request: Request, path: str = "", version: str = ""):
        try:
            got = await run_in_threadpool(svc.open, archive, book, path, version)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        return _info(request, archive, book, got)
