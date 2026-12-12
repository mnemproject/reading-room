"""Routes for share links and "Save to my mnembyte" (share_links.py; mnembyte-hosting-design §11c).

The owner, on their book (writes STAGE; pushing is `/approve`, on the person's word, after the target card):
    POST /api/archives/<a>/books/<b>/share-links          path, rights (stream[, save]), expires_at?, note?
                                                          → {url, secret, link_id, path, …}: the URL is shown ONCE
    POST /api/archives/<a>/books/<b>/share-links/revoke   link_id
    GET  /api/archives/<a>/books/<b>/share-links          the book's links (no secrets: none are stored)

Whoever holds the URL (read-only, over the book as PUSHED; each item checked against its license):
    GET  /s/<a>/<b>/<link_id>?k=<secret>                  the matching player
    GET  /api/share/<a>/<b>/<link_id>?k=<secret>          the same reading as JSON
    GET  /media/share/<a>/<b>/<link_id>?k=&kuri=…         the bytes of an item the link plays, and nothing else

The visitor, into THEIR OWN book. The page shows that book's target card first, and the write must carry its
fingerprint as `X-Mnem-Target` (checked by the server's origin guard); without one it is refused:
    POST /api/archives/<dest a>/books/<dest b>/save-shared   archive_from, book_from, link_id, k

The secret rides in the URL's `k=`: every share response says `Referrer-Policy: no-referrer`, so it never leaves
in a Referer, and uvicorn's access log is filtered (share_links.RedactSecrets) so it is never written down.
    GET  /api/share/destinations                             the books this room can save into
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .session import JoinError
from .share_links import ShareLinkError, ShareLinkService


NO_REFERRER = {"Referrer-Policy": "no-referrer"}


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=getattr(e, "status", 409), content={"error": str(e)}, headers=NO_REFERRER)


def _quiet(resp):
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _many(values: Optional[List[str]]) -> list:
    out: list = []
    for v in values or []:
        out += [p.strip() for p in str(v).replace(",", "\n").splitlines() if p.strip()]
    return out


def mount_share_links(app: FastAPI, svc: ShareLinkService) -> None:
    app.state.share_links = svc

    @app.post("/api/archives/{archive}/books/{book}/share-links")
    def create(archive: str, book: str, path: str = Form(...), rights: Optional[List[str]] = Form(None),
               expires_at: str = Form(""), note: str = Form("")):
        try:
            return svc.create(archive, book, path, rights=_many(rights) or ["stream"], expires_at=expires_at or None,
                              note=note)
        except (JoinError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/share-links/revoke")
    def revoke(archive: str, book: str, link_id: str = Form(...)):
        try:
            return svc.revoke(archive, book, link_id)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/share-links")
    def links(archive: str, book: str):
        try:
            return svc.links(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get("/s/{archive}/{book}/{link_id}")
    async def share_page(archive: str, book: str, link_id: str, k: str = ""):
        try:
            info = await run_in_threadpool(svc.open, archive, book, link_id, k)
        except JoinError as e:
            resp = app.state.render("media_player.html", archive=archive, book=book, player="",
                                    record="", folder="/", error=str(e), info=None, share=True)
            resp.status_code = getattr(e, "status", 409)
            return _quiet(resp)
        from urllib.parse import quote
        media_url = f"/media/share/{quote(archive, safe='')}/{quote(book, safe='')}/{link_id}"
        return _quiet(app.state.render("media_player.html", archive=archive, book=book, player=info["player"],
                                       record=info["path"], folder="/", error="", info=info, share=True,
                                       share_ctx={"media_url": media_url, "k": k, "link_id": link_id,
                                                  "save": info["share"]["save"]}))

    @app.get("/api/share/destinations")
    def destinations():
        out = []
        for a in svc.books.archives():
            if not a.get("identity"):
                continue
            try:
                rows = svc.books.books(a["name"])
            except (JoinError, ValueError, OSError):
                continue
            for b in rows:
                if b.get("has_key"):
                    out.append({"archive": a["name"], "book": b["uuid"], "label": b.get("label") or b["uuid"]})
        return {"destinations": out}

    @app.get("/api/share/{archive}/{book}/{link_id}")
    async def share_json(archive: str, book: str, link_id: str, k: str = ""):
        try:
            return JSONResponse(await run_in_threadpool(svc.open, archive, book, link_id, k), headers=NO_REFERRER)
        except JoinError as e:
            return _err(e)

    @app.get("/media/share/{archive}/{book}/{link_id}")
    def share_media(archive: str, book: str, link_id: str, request: Request, k: str = "", kuri: str = "",
                    path: str = "", type_hint: str = ""):
        try:
            if not svc.media_allowed(archive, book, link_id, k, kuri):
                return JSONResponse(status_code=404, content={"error": "this link does not play that"},
                                    headers=NO_REFERRER)
        except JoinError as e:
            return _err(e)
        return _quiet(app.state.serve_media(archive=archive, book=book, request=request, path=path, kuri=kuri,
                                            download=0, type_hint=type_hint))

    @app.post("/api/archives/{archive}/books/{book}/save-shared")
    def save_shared(request: Request, archive: str, book: str, from_archive: str = Form(..., alias="archive_from"),
                    from_book: str = Form(..., alias="book_from"), link_id: str = Form(...), k: str = Form(...)):
        # the target card for the visitor's book, said yes to: the origin guard has already checked a fingerprint
        # that is there; one that is missing is refused here
        if not request.headers.get("x-mnem-target"):
            return JSONResponse(status_code=409, content={
                "error": f"show the target card for {book} on {archive} first (GET /api/archives/{archive}/books/"
                         f"{book}/target-card) and send its fingerprint as X-Mnem-Target — nothing was saved",
                "target_required": True}, headers=NO_REFERRER)
        try:
            return svc.save(archive, book, from_archive, from_book, link_id, k)
        except ShareLinkError as e:
            return _err(e)
        except (JoinError, ValueError) as e:
            return _err(e)
