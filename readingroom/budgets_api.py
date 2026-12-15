"""This machine's token budgets (`readingroom.budgets`, MC5): the person types, sees the exact text, approves.

    GET  /api/archives/<a>/budgets           the approved budgets (or null) and the limits
    POST /api/archives/<a>/budgets/preview   `{budget_5h_tokens, budget_week_tokens, buffer_percent}` -> the sheet (text, digest).
                                             Keeps nothing.
    POST /api/archives/<a>/budgets/approve   `{draft, digest, click: true}`: keeps exactly the draft whose digest was shown.
    GET  /budgets/<a>                        the page

Settings on this machine only: no chain write and no key. The writes are same-origin like every other POST.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import budgets as b
from .session import JoinError


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mount_budgets(app: FastAPI, store: b.BudgetStore, *, address: Callable[[str], Optional[str]],
                  now: Callable[[], str] = _now) -> None:
    def bad(msg: str, code: int = 400) -> JSONResponse:
        return JSONResponse(status_code=code, content={"error": msg})

    async def body(request: Request) -> Any:
        try:
            return await request.json()
        except ValueError:
            return None

    @app.get("/budgets/{archive}", response_class=HTMLResponse)
    def page(archive: str) -> HTMLResponse:
        return app.state.render("budgets.html", archive=archive)

    @app.get("/api/archives/{archive}/budgets")
    def read(archive: str):
        try:
            got = store.get(archive)
        except b.BudgetError as e:
            return bad(str(e))
        return {"archive": archive, "budgets": got,
                "limits": {"tokens": [1, b.MAX_TOKENS], "buffer_percent": [0, b.MAX_BUFFER]}}

    @app.post("/api/archives/{archive}/budgets/preview")
    async def preview(archive: str, request: Request):
        try:
            b._archive(archive)
            return b.sheet(await body(request), archive)
        except b.BudgetError as e:
            return bad(str(e))

    @app.post("/api/archives/{archive}/budgets/approve")
    async def approve(archive: str, request: Request):
        data = await body(request)
        if not isinstance(data, dict) or data.get("click") is not True:
            return bad("approving needs the person's click on the sheet that was shown")
        try:
            b._archive(archive)                                  # the name first, before anything asks the join service
            who = address(archive) or "unknown"
            return {"archive": archive, "budgets": store.approve(archive, data.get("draft"), data.get("digest"),
                                                                 set_by=who, now=now())}
        except b.BudgetStale as e:
            return bad(str(e), 409)
        except JoinError as e:                                   # the acting address cannot be read: say so, never a 500
            return bad(str(e), 409)
        except b.BudgetError as e:
            return bad(str(e))
