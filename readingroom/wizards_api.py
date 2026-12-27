"""The agent wizard's routes (`readingroom.wizards`). Files on this machine only: no key, no chain write, no request.

    GET  /wizards/<a>                              the page (?run=<id> opens one run)

    GET  /api/archives/<a>/wizards                 {wizards: each with this identity's runs, problems: unreadable runs}
    POST /api/archives/<a>/wizards/<wizard>/start  a run, or the unfinished one there is ({existing, run}); accepts nothing
    GET  /api/archives/<a>/wizard-runs             one line per run
    GET  /api/archives/<a>/wizard-runs/<run>       one run: every conversation, its prompt, state and outcome
    GET  /api/archives/<a>/wizard-next             the accepted prompt a chat should work on (?run=<id>)

  THE PERSON'S, from the page (`POST /api/archives/<a>/wizard-runs/<run>/<conversation>/…`): `click: true` in the body and a
  browser's own `Sec-Fetch-Site: same-origin`. A chat never calls these.
    …/accept     {digest, click}            the digest of the prompt text that was shown
    …/edit       {prompt, digest, click}    the person's text (null: back to the original); offered again, not accepted
    …/skip       {click}
    …/reopen     {click}
    …/take-back  {click}                    free a chat's claim; it stays accepted

  THE CHAT'S (same prefix):
    …/claim      {session}                  → {claim, stale_after_seconds, task: {prompt, done_when, notes, …}}
    …/alive      {claim}                    the claim's clock starts again
    …/release    {claim}                    give it back; without `claim`, frees a stale one
    …/done       {claim, outcome, links}

Runs belong to the archive's acting identity. 400 a bad value, 403 not the person's click, 404 no such thing here, 409 the
state does not allow it; every refusal is one sentence in `error`.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .session import JoinError
from .wizards import WizardConflict, WizardError, WizardNotFound, WizardService

PERSON = ("accept", "edit", "skip", "reopen", "take-back")
CHAT = ("claim", "alive", "release", "done")
_MAX_BODY = 200_000


def _err(e: Exception) -> JSONResponse:
    code = 404 if isinstance(e, WizardNotFound) else 409 if isinstance(e, (WizardConflict, JoinError)) else 400
    return JSONResponse(status_code=code, content={"error": str(e)})


def _persons_click(request: Request, body: dict) -> bool:
    """A click on the room's own page: the browser says same-origin (a page's script cannot forge that header) and the page
    says it was a click. A local program could forge both; the skill forbids it and docs/agent-wizard.md says so."""
    return (body.get("click") is True and request.headers.get("sec-fetch-site") == "same-origin"
            and getattr(request.state, "room_processor", None) is None)


async def body_of(request: Request) -> Optional[dict]:
    """The JSON object that was sent ({} for nothing), or None."""
    raw = await request.body()
    try:
        b = {} if not raw else json.loads(raw) if len(raw) <= _MAX_BODY else None
    except (ValueError, RecursionError):
        b = None
    return b if isinstance(b, dict) else None


def chat_act(svc: WizardService, act: str, at: tuple, b: dict) -> dict:
    """One of the chat's acts (`CHAT`) on `at`: archive, run, conversation."""
    return {"claim": lambda: svc.claim(*at, b.get("session")),
            "alive": lambda: svc.alive(*at, b.get("claim")),
            "release": lambda: svc.release(*at, b.get("claim")),
            "done": lambda: svc.done(*at, b.get("claim"), b.get("outcome"), b.get("links"))}[act]()


def mount_wizards(app: FastAPI, svc: WizardService) -> None:
    def answer(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except (WizardError, JoinError) as e:
            return _err(e)

    @app.get("/wizards/{archive}", response_class=HTMLResponse)
    def page(archive: str) -> HTMLResponse:
        return app.state.render("wizards.html", archive=archive)

    @app.get("/api/archives/{archive}/wizards")
    def wizards(archive: str):
        return answer(lambda: {"archive": archive, **svc.wizards(archive)})

    @app.post("/api/archives/{archive}/wizards/{wizard}/start")
    def start(archive: str, wizard: str):
        return answer(lambda: svc.start(archive, wizard))

    @app.get("/api/archives/{archive}/wizard-runs")
    def runs(archive: str):
        return answer(lambda: {"archive": archive, "runs": svc.runs(archive)})

    @app.get("/api/archives/{archive}/wizard-next")
    def next_prompt(archive: str, run: Optional[str] = None):
        return answer(lambda: {**svc.next(archive, run), "page": f"/wizards/{archive}"})

    @app.get("/api/archives/{archive}/wizard-runs/{run}")
    def one_run(archive: str, run: str):
        return answer(lambda: svc.run(archive, run))

    @app.post("/api/archives/{archive}/wizard-runs/{run}/{conversation}/{act}")
    async def act_on(archive: str, run: str, conversation: str, act: str, request: Request):
        if act not in PERSON and act not in CHAT:
            return JSONResponse(status_code=404, content={"error": "no such action"})
        b = await body_of(request)
        if b is None:
            return JSONResponse(status_code=400, content={"error": "send a JSON object"})
        if act in PERSON and not _persons_click(request, b):
            return JSONResponse(status_code=403, content={
                "error": f"only the person may do this, with a click on the room's page /wizards/{archive}. "
                         "A chat never does it for them"})
        at = (archive, run, conversation)
        if act in CHAT:
            return await run_in_threadpool(answer, lambda: chat_act(svc, act, at, b))
        if act == "edit" and "prompt" not in b:
            return JSONResponse(status_code=400, content={"error": "send the prompt (null goes back to the original)"})
        do = {
            "accept": lambda: svc.accept(*at, b.get("digest")),
            "edit": lambda: svc.edit(*at, b["prompt"], b.get("digest")),
            "skip": lambda: svc.skip(*at),
            "reopen": lambda: svc.reopen(*at),
            "take-back": lambda: svc.take_back(*at),
        }[act]
        return await run_in_threadpool(answer, do)
