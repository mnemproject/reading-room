"""The namespace designer's routes (readingroom/namespace_design.py). Mounted BEFORE the namespace pages: `/n/<archive>/design`
is the designer, and `/n/{archive}/{path:path}` would swallow it. A real namespace called `design` opens at
`/n/<archive>/design/` (the trailing slash), and everything below it as always.

    GET  /n/<archive>/design[?draft=<id>][&base=<folder>]
    GET  /api/archives/<archive>/namespace-designs            this identity's designs
    POST /api/archives/<archive>/namespace-designs            {base, title?, note?} → a draft from the live tree
    GET  …/namespace-designs/bases                            where this identity may start one, and why not elsewhere
    GET  …/namespace-designs/<id>[?since=<revision>]
    POST …/namespace-designs/<id>/edit                        {revision, edits: [{action, …}]}: all of them, or none
    POST …/namespace-designs/<id>/preview                     {revision}: ordered changes, access, digest
    POST …/namespace-designs/<id>/send                        {revision, digest, confirm: true}: files ONE request
    POST …/namespace-designs/<id>/settle                      was a send that was cut off filed, or not?
    POST …/namespace-designs/<id>/discard                     {revision}, or {may_be_filed: true} for an unsure one
    GET  …/namespace-designs/<id>/reply                       the reply, and which book keys are open
    POST …/namespace-designs/<id>/reply/open                  {book?}: open every key, or retry one
    POST …/namespace-designs/<id>/reopen                      a design the custodian rejected is a draft again

Only `send` signs. 400 is a refusal with its reason (`blockers`, `problems`), 404 no such design, 409 a design or an archive
that changed since it was last read (`current` is the design as it is now).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import namespace_contract as contract
from .namespace_design import DesignError, DesignNotFound, DesignStale
from .namespaces import NamespaceError
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    body: dict = {"error": str(e)}
    if isinstance(e, DesignError):
        body.update({k: v for k, v in (("blockers", e.blockers), ("problems", e.problems), ("moving", e.moving),
                                       ("current", getattr(e, "current", None))) if v})
    code = (404 if isinstance(e, DesignNotFound) else 409 if isinstance(e, DesignStale)
            else 400 if isinstance(e, (DesignError, NamespaceError)) else 409)
    return JSONResponse(status_code=code, content=body)


def mount_namespace_design(app: FastAPI, designs: Any, replies: Callable[[], Any]) -> None:
    api = "/api/archives/{archive}/namespace-designs"

    def answer(fn: Callable, *a: Any) -> Any:
        ok, too_old = contract.can_file()
        if not ok:
            return _err(DesignError(too_old))
        try:
            return fn(*a)
        except (NamespaceError, JoinError) as e:
            return _err(e)

    @app.get("/n/{archive}/design", response_class=HTMLResponse)
    def design_page(archive: str) -> HTMLResponse:
        return app.state.render("namespace_design.html", archive=archive)

    @app.get(api)
    def designs_list(archive: str):
        return answer(designs.list, archive)

    @app.post(api)
    def design_create(archive: str, b: Optional[dict] = Body(default=None)):
        return answer(designs.create, archive, b or {})

    @app.get(api + "/bases")
    def design_bases(archive: str):
        return answer(designs.bases, archive)

    @app.get(api + "/{did}")
    def design_get(archive: str, did: str, since: Optional[int] = None, names: bool = False):
        return answer(designs.get, archive, did, since, names)

    @app.get(api + "/{did}/reply")
    def design_reply(archive: str, did: str):
        return answer(lambda: replies().get(archive, did))

    @app.post(api + "/{did}/reply/open")
    def design_reply_open(archive: str, did: str, b: Optional[dict] = Body(default=None)):
        return answer(lambda: replies().open(archive, did, b or {}))

    @app.post(api + "/{did}/reopen")
    def design_reopen(archive: str, did: str):
        return answer(lambda: replies().reopen(archive, did))

    def act(name: str) -> None:
        def route(archive: str, did: str, b: Optional[dict] = Body(default=None)):
            return answer(getattr(designs, name), archive, did, b or {})
        app.post(f"{api}/{{did}}/{name}", name=f"design_{name}")(route)

    for name in ("edit", "preview", "send", "settle", "discard"):
        act(name)
