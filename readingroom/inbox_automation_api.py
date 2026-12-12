"""Inbox automation routes.

The person's overview (room-wide):
    GET  /inbox-automation                         the page: every processor, its name, cadence, wallets, last run
    GET  /api/inbox-automation                     status: processors, blocked list, migration report, the prompt
    POST /api/inbox-automation                     the blocked list (cadence, enabled, push are per processor now)
    POST /api/inbox-automation/run                 the room's part for every inbox, now
    POST /api/inbox-automation/migrate             map the old room-wide settings to processors, and stage them
    GET  /api/inbox-automation/tasks               every inbox's tasks
    POST /api/inbox-automation/tasks/mark          settle one (the person's)

One processor (as the identity the request acts as: `X-Room-Identity`; an agent also sends
`X-Room-Processor-Token`, which the room's guard maps to its processor):
    GET  /api/archives/<a>/inbox-processor                         the processor and its own prompt
    POST /api/archives/<a>/books/<principal>/inbox-processor       the AGENT's: name, every_hours, scans (staged)
    POST /api/archives/<a>/books/<principal>/inbox-processor/settings
                                                                   the PERSON's: enabled, push, scanned_by,
                                                                   may_act_for (and the agent's fields), staged;
                                                                   needs the target card's X-Mnem-Target and is
                                                                   refused to a call naming a processor
    POST /api/archives/<a>/inbox-processor/run                     its own inbox, now
    GET  /api/archives/<a>/inbox-processor/tasks                   its own tasks and its consenting wallets'
    POST /api/archives/<a>/inbox-processor/tasks/mark              settle one, as the task's identity
    POST /api/archives/<a>/inbox-processor/tasks/route             read and route another wallet's task
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .inbox_automation import InboxAutomation
from .session import JoinError


def _err(e: JoinError, status: int = 409) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": str(e)})


def _flag(v: Optional[str]) -> Optional[bool]:
    if v is None or v == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def _processor_of(request: Request) -> Optional[str]:
    """The processor this call is from, as the room's guard resolved it from the call's TOKEN (server.py,
    `_processor_check`); None for a call that names no processor (the person)."""
    return getattr(request.state, "room_processor", None)


def mount_inbox_automation(app: FastAPI, svc: InboxAutomation) -> None:
    join = svc.join

    def acting(archive: str) -> str:
        ident = join.active_identity(archive)
        if not ident:
            raise JoinError(f"{archive}: no identity to act as — send X-Room-Identity")
        return ident

    def principal_of(archive: str, ident: str, book: str) -> None:
        with join.acting(archive, ident):
            pb = svc.mailbox.principal(archive)["book"]
        if pb != book:
            raise JoinError(f"an inbox processor's record lives in its own identity's principal book ({pb}), "
                            f"not {book}")

    @app.get("/inbox-automation", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        return app.state.render("inbox_automation.html")

    @app.get("/api/inbox-automation")
    def status():
        return svc.status()

    @app.post("/api/inbox-automation")
    async def configure(request: Request):
        # the raw form, not Form() params: an EMPTY `blocked` means "clear the list", and a declared
        # optional form field reads an empty value as absent — the list could never be emptied
        form = await request.form()
        try:
            return svc.configure(blocked=form.get("blocked") if "blocked" in form else None,
                                 **{k: form.get(k) or None for k in ("enabled", "every_hours", "push")})
        except JoinError as e:
            return _err(e)

    @app.post("/api/inbox-automation/run")
    def run():
        return svc.run()

    @app.post("/api/inbox-automation/migrate")
    def migrate():
        return svc.migrate()

    @app.get("/api/inbox-automation/tasks")
    def tasks():
        return svc.tasks()

    @app.post("/api/inbox-automation/tasks/mark")
    async def mark(request: Request):
        form = await request.form()
        if _processor_of(request) is not None:
            return _err(JoinError("a processor settles through /api/archives/<archive>/inbox-processor/tasks/mark, "
                                  "where the room checks whose task it is"), 403)
        try:
            return svc.mark(form.get("archive") or "", form.get("identity") or "", form.get("kuri") or "",
                            form.get("outcome") or "", form.get("note") or "", form.get("commit") or "")
        except JoinError as e:
            return _err(e)

    # ------------------------------------------------------------------ one processor

    @app.get("/api/archives/{archive}/inbox-processor")
    def processor(archive: str, request: Request):
        try:
            ident = acting(archive)
            # the prompt carries the processor's token only for the person: a processor's own calls never read one
            return {**svc.processor(archive, ident),
                    "prompt": svc.processor_prompt(archive, ident, with_token=_processor_of(request) is None)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/inbox-processor")
    async def agent_set(archive: str, book: str, request: Request):
        form = await request.form()
        try:
            ident = acting(archive)
            if _processor_of(request) != ident:
                raise JoinError("the agent names its own processor: send its X-Room-Processor-Token (from its prompt), "
                                "acting as that identity (X-Room-Identity)")
            principal_of(archive, ident, book)
            return svc.agent_set(archive, ident, name=form.get("name") if "name" in form else None,
                                 every_hours=form.get("every_hours") or None,
                                 scans=form.get("scans") if "scans" in form else None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/inbox-processor/settings")
    async def person_set(archive: str, book: str, request: Request):
        # THE PERSON'S, never a processor's (design §5): a call that names a processor is refused, and the target
        # card the person said yes to must come with it (checked by the server's guard before this route runs)
        if _processor_of(request) is not None:
            return _err(JoinError("enabled, push, scanned_by and may_act_for are the person's: a processor never "
                                  "changes them, its own or another's"), 403)
        if not request.headers.get("x-mnem-target"):
            return _err(JoinError("show the person the target card for this principal book "
                                  "(GET …/books/<book>/target-card) and send its fingerprint as X-Mnem-Target"))
        form = await request.form()
        try:
            ident = acting(archive)
            principal_of(archive, ident, book)
            return svc.person_set(
                archive, ident, enabled=_flag(form.get("enabled")), push=_flag(form.get("push")),
                every_hours=form.get("every_hours") or None,
                **{k: form.get(k) for k in ("scans", "scanned_by", "may_act_for") if k in form})
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/inbox-processor/run")
    def processor_run(archive: str):
        try:
            return svc.run_processor(archive, acting(archive))
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/inbox-processor/tasks")
    def processor_tasks(archive: str):
        try:
            return svc.processor_tasks(archive, acting(archive))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/inbox-processor/tasks/mark")
    async def processor_mark(archive: str, request: Request):
        form = await request.form()
        try:
            owner = acting(archive)
            proc = _processor_of(request) or owner
            return svc.processor_mark(archive, proc, owner, form.get("kuri") or "", form.get("outcome") or "",
                                      form.get("note") or "", form.get("commit") or "")
        except JoinError as e:
            return _err(e, 403 if "only read and route" in str(e) else 409)

    @app.post("/api/archives/{archive}/inbox-processor/tasks/route")
    async def processor_route(archive: str, request: Request):
        form = await request.form()
        try:
            proc = _processor_of(request) or acting(archive)
            return svc.route(archive, proc, form.get("owner") or "", form.get("kuri") or "", form.get("note") or "")
        except JoinError as e:
            return _err(e, 403 if "has not consented" in str(e) else 409)
