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
    POST /api/conversation/outputs         JSON {key, command, text | cast, exit?, duration_s?, cwd?} → one terminal
                                           output, gated on the server (refused outright if it touched key
                                           material) and kept for the draft; returns its id, `[output <id>]`
    POST /api/conversation/outputs/panel   JSON {key, text, prompt?} → a Terminal-panel tab the person named: refused
                                           WHOLE if any line touched key material, else one output per command
    GET  /api/conversation/outputs?key=    the outputs kept for a draft (id, gated command, size, redactions)
    DELETE /api/conversation/outputs/{id}?key=   drop one (refused while the draft is being saved or is staged)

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

import json
from datetime import datetime, timezone

from fastapi import Body, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import termout
from .conversation import ConversationError, ConversationService, format_uri, propose_path, worked_on
from .session import JoinError


#: A JSON body may carry RAW_CAP characters of output, and JSON escaping can inflate a character sixfold.
BODY_LIMIT = 6 * termout.RAW_CAP + 64 * 1024


async def _capped_body(request: Request, limit: int = 0) -> bytes:
    limit = limit or BODY_LIMIT
    n = request.headers.get("content-length")
    if n is None or not n.isdigit():
        raise ConversationError("send a Content-Length: the body is read only up to a limit")
    if int(n) > limit:
        raise ConversationError(f"the body is larger than {limit // (1024 * 1024)} MB; none of it was read")
    chunks, total = [], 0
    async for c in request.stream():
        total += len(c)
        if total > limit:
            raise ConversationError(f"the body is larger than {limit // (1024 * 1024)} MB")
        chunks.append(c)
    return b"".join(chunks)


def _json_dict(raw: bytes) -> dict:
    try:
        b = json.loads(raw)
    except ValueError:
        raise ConversationError("the body is not JSON") from None
    if not isinstance(b, dict):
        raise ConversationError("the body is a JSON object")
    return b


def _add_output(svc, raw: bytes) -> dict:
    b = _json_dict(raw)
    def field(k):                       # only a missing or null field defaults: `[]` or `0` is a wrong type, refused
        return "" if b.get(k) is None else b[k]
    return svc.add_output(str(b.get("key") or ""), command=field("command"), text=b.get("text"),
                          cast=b.get("cast"), exit_code=b.get("exit"), duration_s=b.get("duration_s"),
                          cwd=field("cwd"))


def _add_panel(svc, raw: bytes) -> dict:
    b = _json_dict(raw)
    text = b.get("text")
    if not isinstance(text, str):
        raise ConversationError("text is the tab's text, a string")
    return svc.add_panel(str(b.get("key") or ""), text, prompt=b.get("prompt"))


def _err(e: Exception) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=409)


# Plain `def` routes, never `async def`: the service seals and writes through to origin storage, and FastAPI runs a
# sync route on its threadpool, where an async one would hold the event loop and stall every other request.
# The one exception is the terminal-output upload (`POST /api/conversation/outputs`): it is `async` only to check the
# Content-Length and read the body up to a limit, and then runs the parse and the gate on the threadpool.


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

    # JSON bodies, not form fields: Starlette caps every non-file form field at 1 MB, and a test run is often more
    # than that. The gate reads up to RAW_CAP, refuses on the whole output, and only then cuts to 200+200 lines.
    # The body is read only up to a limit (checked on Content-Length BEFORE any of it is read), and the parse and the
    # gate run on the threadpool, so a big output never holds the event loop.
    @app.post("/api/conversation/outputs")
    async def add_output(request: Request):
        try:
            raw = await _capped_body(request)
            return await run_in_threadpool(_add_output, svc, raw)
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.post("/api/conversation/outputs/panel")
    async def add_panel(request: Request):
        try:
            raw = await _capped_body(request)
            return await run_in_threadpool(_add_panel, svc, raw)
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.get("/api/conversation/outputs")
    def outputs(key: str):
        try:
            return {"key": key, "outputs": svc.outputs(key)}
        except (JoinError, ConversationError) as e:
            return _err(e)

    @app.delete("/api/conversation/outputs/{oid}")
    def drop_output(oid: str, key: str):
        try:
            return svc.drop_output(key, oid)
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
