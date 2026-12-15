"""Me and my machines (`readingroom.actants`, `readingroom.cleanup`; actants design §7, §13, Q12).

    GET  /me/<a>/machines                                   the page (it alone carries the write token)
    GET  /api/archives/<a>/machines                         this machine, its direct seats, its invite asks, the notices
    GET  /api/archives/<a>/machines/cleanup                 the cleanup commands received, each with its verdict now
    POST /api/archives/<a>/machines/invite/plan             `{namespaces, hours, machine_kind?}`: the sheet (signs nothing)
    POST /api/archives/<a>/machines/invite/confirm          `{digest}`: files `invite_machine` / `invite_actant`
    POST /api/archives/<a>/machines/invites/<uuid>/link     the link sealed to this machine for its ask (no-store)
    POST /api/archives/<a>/machines/cancel/plan             `{invite_id, reason?}`
    POST /api/archives/<a>/machines/cancel/confirm          `{digest}`: files `revoke_machine_invite`
    GET  /api/archives/<a>/machines/waiting                 the machines waiting to be admitted (the custodian's signed answer)
    POST /api/archives/<a>/machines/admit/plan              `{invite_id, address, last4, deposit_uuid?}`: the card for a waiting row
    POST /api/archives/<a>/machines/waiting/dismiss         `{invite_id, address, deposit_uuid?}`: "It isn't mine" (hides, files nothing)
    POST /api/archives/<a>/machines/confirm/plan            `{invite_id, address, handle?}`: the confirmation card
    POST /api/archives/<a>/machines/confirm/confirm         `{digest, address}`: signs and files `confirm_machine`;
                                                            any other address than the card's is refused
    POST /api/archives/<a>/machines/cleanup/<id>/plan       the obey sheet: the books named, the entries that would leave
    POST /api/archives/<a>/machines/cleanup/<id>/obey       `{digest}`: drops exactly those entries, stages "done"
    POST /api/archives/<a>/machines/cleanup/<id>/answer     stages the answer of a command that is not obeyed

Every POST needs `X-Mnem-Confirm`, the token only the rendered page carries, and the same-origin signal every write
needs. A filing is the person's click on a sheet whose digest they saw; a cleanup answer is staged and reaches the
chain only when they push the principal book's batch."""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI, Header
from fastapi.responses import HTMLResponse, JSONResponse

from .actants import ActantError, ActantService, ActantStale
from .cleanup import CleanupError, CleanupService, CleanupStale
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    if isinstance(e, (ActantStale, CleanupStale)):
        return JSONResponse(status_code=409, content={"error": str(e), "filed": False})
    if isinstance(e, (ActantError, CleanupError)):
        return JSONResponse(status_code=400, content={"error": str(e), "filed": False})
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_actants(app: FastAPI, svc: ActantService, cleanup: CleanupService) -> None:
    def guard(archive: str, tok: Optional[str]):
        if not svc.tokens.check(archive, tok):
            return JSONResponse(status_code=403, content={
                "error": ("this write needs the confirmation the page itself carries (X-Mnem-Confirm): open "
                          f"/me/{archive}/machines in the room and use the buttons there. Nothing was done."),
                "filed": False})
        return None

    def run(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except JoinError as e:
            return _err(e)

    @app.get("/me/{archive}/machines", response_class=HTMLResponse)
    def machines_page(archive: str) -> HTMLResponse:
        return app.state.render("machines.html", archive=archive, machines_token=svc.tokens.issue(archive))

    @app.get("/api/archives/{archive}/machines")
    def overview(archive: str):
        return run(svc.overview, archive)

    @app.get("/api/archives/{archive}/machines/cleanup")
    def cleanup_list(archive: str):
        return run(cleanup.commands, archive)

    @app.post("/api/archives/{archive}/machines/invite/plan")
    def invite_plan(archive: str, b: Optional[dict] = Body(default=None),
                    x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        b = b or {}
        return run(svc.plan_invite, archive, b.get("namespaces"), b.get("hours"), machine_kind=b.get("machine_kind"))

    @app.post("/api/archives/{archive}/machines/invite/confirm")
    def invite_confirm(archive: str, b: Optional[dict] = Body(default=None),
                       x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        return run(svc.confirm_invite, archive, (b or {}).get("digest"))

    @app.post("/api/archives/{archive}/machines/invites/{request_uuid}/link")
    def invite_link(archive: str, request_uuid: str, x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        out = run(svc.link, archive, request_uuid)
        if isinstance(out, JSONResponse):
            return out
        # a bearer secret: never cached
        return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.post("/api/archives/{archive}/machines/cancel/plan")
    def cancel_plan(archive: str, b: Optional[dict] = Body(default=None),
                    x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        b = b or {}
        return run(svc.plan_cancel, archive, b.get("invite_id"), b.get("reason"))

    @app.post("/api/archives/{archive}/machines/cancel/confirm")
    def cancel_confirm(archive: str, b: Optional[dict] = Body(default=None),
                       x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        return run(svc.confirm_cancel, archive, (b or {}).get("digest"))

    @app.post("/api/archives/{archive}/machines/confirm/plan")
    def confirm_plan(archive: str, b: Optional[dict] = Body(default=None),
                     x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        b = b or {}
        return run(svc.plan_confirm, archive, b.get("invite_id"), b.get("address"), b.get("handle"))

    @app.post("/api/archives/{archive}/machines/confirm/confirm")
    def confirm_confirm(archive: str, b: Optional[dict] = Body(default=None),
                        x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        b = b or {}
        return run(svc.confirm_machine, archive, b.get("digest"), b.get("address"))

    @app.get("/api/archives/{archive}/machines/waiting")
    def waiting(archive: str, fresh: int = 0):
        """The machines waiting to be admitted, from the custodian's signed answer (never blocks; a failure is
        `state: cannot_tell`, never an empty list)."""
        return run(svc.waiting, archive, fresh=bool(fresh))

    @app.post("/api/archives/{archive}/machines/admit/plan")
    def admit_plan(archive: str, b: Optional[dict] = Body(default=None),
                   x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        b = b or {}
        return run(svc.plan_admit, archive, b.get("invite_id"), b.get("address"), b.get("last4"),
                   b.get("deposit_uuid"))

    @app.post("/api/archives/{archive}/machines/waiting/dismiss")
    def waiting_dismiss(archive: str, b: Optional[dict] = Body(default=None),
                        x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        b = b or {}
        return run(svc.dismiss, archive, b.get("invite_id"), b.get("address"), b.get("deposit_uuid"))

    @app.post("/api/archives/{archive}/machines/cleanup/{command_id}/plan")
    def cleanup_plan(archive: str, command_id: str, x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        return run(cleanup.plan_obey, archive, command_id)

    @app.post("/api/archives/{archive}/machines/cleanup/{command_id}/obey")
    def cleanup_obey(archive: str, command_id: str, b: Optional[dict] = Body(default=None),
                     x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        return run(cleanup.obey, archive, command_id, (b or {}).get("digest"))

    @app.post("/api/archives/{archive}/machines/cleanup/{command_id}/answer")
    def cleanup_answer(archive: str, command_id: str, x_mnem_confirm: Optional[str] = Header(default=None)):
        if (bad := guard(archive, x_mnem_confirm)) is not None:
            return bad
        return run(cleanup.answer, archive, command_id)
