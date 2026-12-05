"""Routes for conversation records in the operators' principal books (readingroom/conversation.py).

The conversation as a whole: kept once, saved to the principal book of every chain it worked on

    GET  /api/conversation/where           every chain this room holds + the principal book a record would go to
    POST /api/conversation/propose-path    {at?, title, parent?} → a date-sharded path to SHOW the person (parent: a sub-session's)
    POST /api/conversation/draft           {record} → checked and kept (no seal, no send) + its key + where a save goes
    GET  /api/conversation/drafts          the kept conversations
    GET  /api/conversation/draft?key=      one, whole, with its route
    POST /api/conversation/discard         {key}
    POST /api/conversation/stage           {key, path, closed_at?} → one record per chain, staged ONCE in each
                                           chain's principal book; refused when it worked on no chain the room holds
    POST /api/conversation/done            {key} → after every push is anchored, retire the drafts

One archive's principal book (what `stage` above uses for each chain):

    GET  /api/archives/{a}/conversation/where           the principal book + the metarium:// base it is named by
    POST /api/archives/{a}/conversation/propose-path    {at?, title, parent?} → a date-sharded path to SHOW the person (parent: a sub-session's)
    POST /api/archives/{a}/conversation/draft           {path, record} → checked and kept locally (no seal, no send)
    GET  /api/archives/{a}/conversation/drafts          the drafts on this machine
    GET  /api/archives/{a}/conversation/draft?path=     one draft, whole
    POST /api/archives/{a}/conversation/discard         {path} → drop a local draft
    POST /api/archives/{a}/conversation/stage           {path, closed_at?} → close + stage ONCE in the principal book
    POST /api/archives/{a}/conversation/done            {path} → after the push is anchored, retire the draft

The push stays the person's: the room's own approve route on the principal book, `expect_paths` = `staged`.

Token usage the saved records carry (read only, so no same-origin signal is needed):

    GET  /api/archives/{a}/usage?by=&since=&until=   one chain: its principal book's records summed by actant
                                                     (default), agent, model, month or day; names no other chain
    GET  /api/usage?by=&since=&until=                every chain this room holds, added up on this machine (a
                                                     shared exchange once); never written to any book
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .conversation import ConversationError, ConversationService, format_uri, propose_path, worked_on
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=409)


# Plain `def` routes, never `async def`: the service seals and writes through to origin storage, and FastAPI runs a
# sync route on its threadpool, where an async one would hold the event loop and stall every other request.


def _one_chain_only(svc: ConversationService, archive: str, record) -> None:
    """The per-archive routes predate routing by chain: they keep a record in THIS archive's principal book as is.
    A record that worked on another chain, or on several, would bypass the split, so it goes through
    /api/conversation instead."""
    if not isinstance(record, dict):
        return
    chains = set(worked_on(record))
    if not chains:
        raise ConversationError("this record worked on no chain, so it is not saved (a conversation is kept only "
                                "by the chains it did room work on)")
    if chains != {svc.here(archive)["genesis"]}:
        raise ConversationError("this record worked on another chain (or on several), so it is saved through "
                                "/api/conversation/draft and /api/conversation/stage, which keep each chain's "
                                "part in that chain's principal book")


def _propose(b: dict) -> dict:
    at = datetime.fromisoformat(str(b["at"]).replace("Z", "+00:00")) if b.get("at") else datetime.now(timezone.utc)
    return {"path": propose_path(at, str(b.get("title") or ""), parent=str(b.get("parent") or "") or None)}


def mount_conversation(app: FastAPI, svc: ConversationService) -> None:
    # -- the conversation as a whole
    @app.get("/api/conversation/where")
    def chains():
        return {"chains": svc.chains(), "root": "/conversations"}

    @app.post("/api/conversation/propose-path")
    def propose_any(b: dict = Body(...)):
        try:
            return _propose(b)
        except (ConversationError, ValueError) as e:
            return _err(e)

    @app.post("/api/conversation/draft")
    def keep(b: dict = Body(...)):
        try:
            return svc.keep(b.get("record"))
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.get("/api/conversation/drafts")
    def kept():
        return {"drafts": svc.kept()}

    @app.get("/api/conversation/draft")
    def kept_one(key: str):
        try:
            return svc.kept_one(key)
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/conversation/discard")
    def forget(b: dict = Body(...)):
        try:
            return svc.forget(str(b.get("key") or ""))
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/conversation/stage")
    def save(b: dict = Body(...)):
        try:
            return svc.save(str(b.get("key") or ""), str(b.get("path") or ""), closed_at=b.get("closed_at"))
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/conversation/done")
    def saved(b: dict = Body(...)):
        try:
            return svc.saved(str(b.get("key") or ""))
        except (JoinError, ConversationError) as e:
            return _err(e)

    # -- token usage the saved records carry
    @app.get("/usage/{archive}", response_class=HTMLResponse)
    def usage_page(archive: str) -> HTMLResponse:
        return app.state.render("usage.html", archive=archive)

    @app.get("/api/archives/{archive}/usage")
    def usage_one(archive: str, by: str = "actant", since: str = "", until: str = ""):
        from .usage import UsageError
        try:
            return svc.usage(archive, by=by, since=since or None, until=until or None)
        except (JoinError, ConversationError, UsageError) as e:
            return _err(e)

    @app.get("/api/usage")
    def usage_all(by: str = "actant", since: str = "", until: str = ""):
        from .usage import UsageError
        try:
            return svc.usage_all(by=by, since=since or None, until=until or None)
        except (JoinError, ConversationError, UsageError) as e:
            return _err(e)

    # -- one archive's principal book
    @app.get("/api/archives/{archive}/conversation/where")
    def where(archive: str):
        try:
            h = svc.here(archive)
            base = format_uri(h["genesis"], h["channel"], "/conversations") if h.get("genesis") else None
            from .permalink import permalink_for
            return {**h, "root": "/conversations", "uri_base": base,
                    "permalink_base": permalink_for(archive, h["channel"], "/conversations")}
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/conversation/propose-path")
    def propose(archive: str, b: dict = Body(...)):
        try:
            return _propose(b)
        except (ConversationError, ValueError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/conversation/draft")
    def draft(archive: str, b: dict = Body(...)):
        try:
            _one_chain_only(svc, archive, b.get("record"))
            return svc.save_draft(archive, str(b.get("path") or ""), b.get("record"))
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/conversation/drafts")
    def drafts(archive: str):
        try:
            return {"drafts": svc.drafts(archive)}
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.get("/api/archives/{archive}/conversation/draft")
    def one(archive: str, path: str):
        try:
            return svc.draft(archive, path)
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/conversation/discard")
    def discard(archive: str, b: dict = Body(...)):
        try:
            return svc.discard(archive, str(b.get("path") or ""))
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/conversation/stage")
    def stage(archive: str, b: dict = Body(...)):
        try:
            _one_chain_only(svc, archive, svc.draft(archive, str(b.get("path") or "")).get("record"))
            return svc.stage(archive, str(b.get("path") or ""), closed_at=b.get("closed_at"))
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/conversation/done")
    def done(archive: str, b: dict = Body(...)):
        try:
            return svc.done(archive, str(b.get("path") or ""))
        except (JoinError, ConversationError) as e:
            return _err(e)
