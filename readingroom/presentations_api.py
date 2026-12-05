"""Routes for presentations (see presentations.py; the plan is docs/presentations-plan.md).

- `GET /present/<archive>/<book>/<folder…>/` is the PLAYER, a page on the room's origin. It frames the deck from
  the deck's own host (`http://s-<id>.localhost:<port>/<entry>`) and holds the slide list, the notes and the
  presenter window. `?view=presenter` is the presenter's window, which frames nothing.
- `GET /api/archives/<archive>/books/<book>/presentation?folder=` is the same reading as JSON, for the browse
  panel's card and for a script.
- `POST /api/archives/<archive>/books/<book>/deck-types` stages the `deck` type, before a deck.yobj is uploaded.
"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .presentations import PresentationService
from .session import JoinError
from .sites_api import _site_url


def _local_hosts(request: Request) -> list:
    """The `<name>.local` names THIS room answers: the only permalink hosts a slide's link may open (review
    finding 4: anyone on the network can announce some other `.local` name)."""
    from .server import permalink_hosts
    try:
        return sorted(permalink_hosts(request.app))
    except Exception:  # noqa: BLE001 — no names is a safe answer: such links are then just not opened
        return []


def _info(request: Request, archive: str, book: str, got: dict) -> dict:
    site, deck = got["site"], got["deck"]
    origin = _site_url(request, site.label).rstrip("/")
    return {"archive": archive, "book": book, "folder": site.folder, "label": site.label,
            "deck_origin": origin, "deck_url": origin + "/" + quote(deck["entry"]),
            "cover_path": (site.folder + deck["cover"]) if deck["cover"] else "",
            "local_hosts": _local_hosts(request), "deck": deck}


def mount_presentations(app: FastAPI, svc: PresentationService, types=None) -> None:
    app.state.presentations = svc

    @app.post("/api/archives/{archive}/books/{book}/deck-types")
    def ensure_deck_type(archive: str, book: str):
        """Stage the `deck` type into the book's /.ytypes/ when absent or older. A deck.yobj is validated against
        it when it is uploaded, so the type goes FIRST, in the same batch (the bookmark types' rule)."""
        try:
            return {"staged": types.ensure(archive, book)}
        except (JoinError, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=409)

    @app.get("/present/{archive}/{book}/{folder:path}")
    async def present(archive: str, book: str, folder: str, request: Request, view: str = ""):
        try:
            got = await run_in_threadpool(svc.open, archive, book, "/" + folder)
        except JoinError as e:
            resp = app.state.render("present.html", archive=archive, book=book, error=str(e), info=None,
                                    view="", folder="/" + folder)
            resp.status_code = 404
            return resp
        info = _info(request, archive, book, got)
        return app.state.render("present.html", archive=archive, book=book, error="", info=info,
                                view="presenter" if view == "presenter" else "", folder=info["folder"])

    @app.get("/api/archives/{archive}/books/{book}/presentation")
    async def presentation(archive: str, book: str, request: Request, folder: str = "/"):
        try:
            got = await run_in_threadpool(svc.open, archive, book, folder)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        return _info(request, archive, book, got)
