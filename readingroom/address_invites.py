"""Invite someone, or ask for yourself: ask the custodian to let ONE ADDRESS into namespaces (request kind `invite_address`).

The new person makes their own identity first and sends you their address. You ask here for that address to be invited to
one or more namespaces. The custodian decides, once, by hand. The link comes back sealed to YOUR book, and only this page
shows it; you pass it on. Nobody but that address can join through it, once. The custodian's side checks everything again
when it acts and when the person joins, so what this room knows never widens what is given.

The address may be one already in the archive, or your own. Then there is no link: the custodian's yes gives the access.
This room does not say whether an address or a namespace exists there: it sends the ask, and the custodian answers.

ONLY WHERE THE ARCHIVE CAN. An older archive cannot carry this ask out. Unless the archive itself says it can
(`readingroom/archive_can.py`), the page offers no form and neither the sheet nor the ask is made. What was asked before,
and its link, stay readable.

    GET  /invite/<a>                                 the page (it alone carries the write token)
    GET  /api/archives/<a>/invite-address/can        whether the archive says it can carry this out: `{can: yes|no|unknown, says}`
    GET  /api/archives/<a>/invite-address            the namespaces you can name, and the asks you filed with their answers
    POST /api/archives/<a>/invite-address/plan       `{address, namespaces: [{path, seat}], days?}`: the sheet; signs nothing
    POST /api/archives/<a>/invite-address/confirm    `{digest}`: files the ask, signed by the identity the room acts as
    POST /api/archives/<a>/invite-address/<uuid>/link   the link for one ask, and words to send with it (no-store)

An invite is taken back with the machine page's own cancel (`…/machines/cancel/plan` and `/confirm`): it is the same request."""
from __future__ import annotations

import re
import secrets
from datetime import timedelta
from typing import Any, Optional

from fastapi import Body, FastAPI, Header
from fastapi.responses import HTMLResponse, JSONResponse

from .actants import (INVITE_FIELDS, KIND_CANCEL, NEVER_OFFERED, ActantError, ActantService, _iso, _parse_iso,
                      digest_of, short)
from .archive_can import SAYS, ArchiveCannot
from .session import JoinError

KIND = "invite_address"
SEATS = {"actant": "read and write", "listener": "read"}
MAX_DAYS = 7
MAX_NAMESPACES = 32
REASON_MAX = 500
#: seven days, less a little: the custodian's clock may be behind this one, and past seven days the ask is refused
_FULL = timedelta(days=MAX_DAYS) - timedelta(minutes=10)
#: the custodian toolbox's sealed messages to the asker (`address_invites.invite_address`, `joined_notice`)
_LINK_RE = re.compile(r"^Address invite (?P<invite>[A-Za-z0-9_-]{8,64}): your custodian approved your invite for "
                      r"(?P<address>[A-Za-z0-9]{40,60})\. It can be used once, by that address only, until "
                      r"(?P<exp>[0-9TZ:-]+)\. Send this link to the person who holds it: (?P<link>https?://\S+)$")
_JOINED_RE = re.compile(r"^Address invite (?P<invite>[A-Za-z0-9_-]{8,64}): (?P<address>[A-Za-z0-9]{40,60}) has joined\. "
                        r"(?P<what>.*)$", re.S)


def known_here() -> bool:
    """Whether this room's own copy of the archivist knows the kind (one installed before it cannot file the ask)."""
    try:
        from physical.requests import REQUEST_KINDS
        return KIND in REQUEST_KINDS
    except ImportError:
        return False


class AddressInvites:
    """The ask, over the machine page's own sheet keeper, token and request lane (`ActantService`)."""

    def __init__(self, actants: ActantService) -> None:
        self.a = actants

    def _need_kind(self, archive: str) -> None:
        if not known_here():
            raise ActantError("this Reading Room is too old to ask for this: update it first")
        try:
            self.a.books.archive_can.need(archive, KIND)
        except ArchiveCannot as e:
            raise ActantError(str(e)) from None

    def can(self, archive: str) -> dict:
        """What the archive says, for the page. Its own question, so a slow intake never holds up what was asked before."""
        self.a._me(archive)
        if not known_here():
            return {"can": "no", "says": "This Reading Room is too old to ask for this. Update it first."}
        got = self.a.books.archive_can.answer(archive, KIND)
        return {"can": got, "says": SAYS[got]}

    def namespaces(self, archive: str) -> dict:
        """The namespaces this room can name. You need no seat of your own there: the custodian sees what you hold."""
        from .namespaces import requestable
        try:
            rows = (self.a._snapshot(archive) or {}).get("namespaces") or []
        except Exception as exc:  # noqa: BLE001
            return {"paths": [], "note": f"the namespaces could not be read ({type(exc).__name__}); type a path instead"}
        return {"note": None, "paths": sorted(
            r["path"] for r in rows if isinstance(r, dict) and r.get("named") and not r.get("archived")
            and requestable(r.get("path") or "") and not self._founding(r["path"]))}

    @staticmethod
    def _founding(path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in NEVER_OFFERED)

    def plan(self, archive: str, address: Any, namespaces: Any, days: Any = None, reason: Any = None) -> dict:
        """The sheet. Signs nothing, files nothing."""
        from content import directory_machine as dm
        self._need_kind(archive)
        ident, me = self.a._me(archive)
        if self.a.is_headless(archive):
            raise ActantError("a machine that joined by itself invites nobody: ask from one of your own computers")
        addr = str(address or "").strip()
        if not dm.is_canonical_address(addr):
            raise ActantError("that is not a whole address. Ask the person to press Copy beside their address and send you that")
        mine = addr == me
        why = " ".join(str(reason or "").split())        # one line: a pasted tab or line break is a space
        if len(why) > REASON_MAX:
            raise ActantError(f"the reason is at most {REASON_MAX} characters")
        try:
            d = MAX_DAYS if days in (None, "") else int(days)
        except (TypeError, ValueError):
            raise ActantError("days is a whole number") from None
        if not 1 <= d <= MAX_DAYS:
            raise ActantError(f"an invite lasts 1 to {MAX_DAYS} days")
        want = self._wanted(namespaces)
        sheet = {"flow": KIND, "archive": archive, "identity": ident, "address": me, "kind": KIND, "target": addr,
                 "params": {"address": addr, "namespaces": want, "nonce": secrets.token_urlsafe(18),
                            "expires_at": _iso(self.a._clock() + min(timedelta(days=d), _FULL)),
                            **({"reason": why} if why else {})},
                 "for_yourself": mine, "reason": why or None,
                 "short": short(me), "days": d,
                 "access": [{"path": n["path"], "seat": n["seat"], "words": SEATS[n["seat"]]} for n in want],
                 "effect": ("Your custodian decides within 24 hours, or you ask again. If they say yes, you have the access. "
                            "What you have already is never lowered.") if mine else
                           ("Your custodian decides within 24 hours, or you ask again. If they say yes and the address is new, a "
                            "link comes to this page. Only this address can use it, once, and you send it to them. If the "
                            "address is already in the archive, it gets the access at once and there is no link. You are told.")}
        sheet["digest"] = digest_of(sheet, INVITE_FIELDS)
        return self.a._keep(archive, sheet)

    def _wanted(self, namespaces: Any) -> list:
        if not isinstance(namespaces, list) or not namespaces:
            raise ActantError("choose at least one namespace")
        if len(namespaces) > MAX_NAMESPACES:
            raise ActantError(f"one invite names at most {MAX_NAMESPACES} namespaces")
        out: dict = {}
        for n in namespaces:
            path = n.get("path") if isinstance(n, dict) else None
            if not isinstance(path, str) or not re.fullmatch(r"(/[a-z0-9][a-z0-9-]*)+", path):
                raise ActantError(f"{path!r} is not a namespace path such as /team")
            if n.get("seat") not in list(SEATS):
                raise ActantError(f"say for {path} whether they can read (listener), or read and write (actant)")
            if self._founding(path):
                raise ActantError(f"nobody is invited to {path}: it belongs to the archive itself")
            if path in out:
                raise ActantError(f"{path} is named twice")
            out[path] = {"path": path, "seat": n["seat"]}
        return [out[p] for p in sorted(out)]

    def confirm(self, archive: str, digest: Optional[str]) -> dict:
        """File exactly the ask on the sheet. Taken off the shelf first, so two clicks file once."""
        sheet, expiry = self.a._take_exp(archive, digest, KIND, pop=True)
        try:
            return self.a._file(archive, sheet, f"invite {short(sheet['target'])}")
        except ActantError:                # not filed, as far as the room could tell (a lost answer from the chain reads the same)
            self.a._restore(archive, sheet, expiry)
            raise

    # ---- what came back

    def _answers(self, archive: str) -> tuple:
        """`({request uuid: link message}, {invite id: joined message})`, from this identity's own sealed mail."""
        links, joined = {}, {}
        for item, text in self.a._responses(archive, ("Address invite ",)):
            m = _LINK_RE.match(text.strip())
            if m:
                links[item.get("request_uuid") or item.get("uuid")] = m.groupdict()
                continue
            m = _JOINED_RE.match(text.strip())
            if m:
                joined[m["invite"]] = m.groupdict()
        return links, joined

    def asks(self, archive: str) -> list:
        """The asks this room filed, each with what came back. Never the link. One whose status was not read says `unknown`."""
        try:
            reqs = self.a.books.my_requests(archive)
        except Exception as exc:  # noqa: BLE001 — never "none": they would ask twice
            raise ActantError(f"your asks could not be read ({type(exc).__name__}): try again before you ask anew") from exc
        if isinstance(reqs, dict):
            reqs = reqs.get("requests") or []
        links, joined = self._answers(archive)
        me = self.a._me(archive)[1]
        back = {e.get("target") for e in reqs if isinstance(e, dict) and e.get("kind") == KIND_CANCEL
                and e.get("status") not in ("rejected", "failed", "closed")}
        out = []
        for e in reqs:
            if not isinstance(e, dict) or e.get("kind") != KIND:
                continue
            got = links.get(e.get("uuid"))
            got = got if got and got["address"] == e.get("target") else {}
            done = joined.get(got.get("invite")) or {}
            # just sent and not on the chain yet: waiting, not unreadable
            status = e.get("status") or ("pending" if e.get("status_source") == "pending-anchor" else "unknown")
            result = e.get("result") if isinstance(e.get("result"), dict) else {}
            out.append({"uuid": e.get("uuid"), "address": e.get("target"), "short": short(e.get("target")),
                        "status": status, "filed_at": e.get("filed_at"),
                        "reason": e.get("response") or result.get("reason"),
                        "too_old": status == "pending" and self._too_old(e.get("filed_at")),
                        "invite_id": got.get("invite"), "expires_at": got.get("exp"), "link_arrived": bool(got),
                        "for_yourself": e.get("target") == me, "outcome": result.get("outcome"),
                        "given": [{"path": n.get("path"), "seat": n.get("seat"), "outcome": n.get("outcome")}
                                  for n in result.get("namespaces") or () if isinstance(n, dict)],
                        "joined": bool(done), "has": done.get("what"),
                        "taken_back": bool(got) and not done and got["invite"] in back})
        return out

    def _too_old(self, filed_at: Any) -> bool:
        """The custodian's side refuses an ask more than 24 hours old, so one still open then needs asking again."""
        at = _parse_iso(filed_at)
        return at is not None and self.a._clock() - at > timedelta(hours=24)

    def link(self, archive: str, request_uuid: str) -> dict:
        """The link sealed to this identity for its own ask, with words to send it with. Never kept or logged here."""
        self.a._me(archive)
        ask = next((r for r in self.asks(archive) if r["uuid"] == request_uuid and r["link_arrived"]), None)
        got = self._answers(archive)[0].get(request_uuid) if ask else None
        if not got:
            raise ActantError("no link has come back for that ask yet")
        if ask["joined"]:
            raise ActantError("they have joined already, so the link is spent")
        if ask["taken_back"]:
            raise ActantError("you asked for this invite to be taken back, so its link is not shown")
        return {"link": got["link"], "address": got["address"], "expires_at": got["exp"],
                "message": (f"You are invited to {archive}. Open the Reading Room where you made the identity "
                            f"{short(got['address'])} and join with this link. It works once, for that address only, until "
                            f"{got['exp']}: {got['link']}")}

    def overview(self, archive: str) -> dict:
        ident, me = self.a._me(archive)
        ns = self.namespaces(archive)
        return {"archive": archive, "identity": ident, "address": me, "short": short(me), "supported": known_here(),
                "namespaces": ns["paths"], "note": ns["note"], "max_days": MAX_DAYS, "asks": self.asks(archive)}


def mount_address_invites(app: FastAPI, svc: AddressInvites) -> None:
    from .actants_api import _err

    def write(archive: str, tok: Optional[str], fn, *a) -> Any:
        if not svc.a.tokens.check(archive, tok):
            return JSONResponse(status_code=403, content={
                "error": f"this needs the page's own confirmation (X-Mnem-Confirm): open /invite/{archive} in the room and "
                         "use the buttons there. Nothing was done.", "filed": False})
        return run(fn, archive, *a)

    def run(fn, *a) -> Any:
        try:
            return fn(*a)
        except JoinError as e:
            return _err(e)

    @app.get("/invite/{archive}", response_class=HTMLResponse)
    def page(archive: str) -> HTMLResponse:
        return app.state.render("invite_address.html", archive=archive, invite_token=svc.a.tokens.issue(archive))

    @app.get("/api/archives/{archive}/invite-address")
    def overview(archive: str):
        return run(svc.overview, archive)

    @app.get("/api/archives/{archive}/invite-address/can")
    def can(archive: str):
        return run(svc.can, archive)

    @app.post("/api/archives/{archive}/invite-address/plan")
    def plan(archive: str, b: Optional[dict] = Body(default=None), x_mnem_confirm: Optional[str] = Header(default=None)):
        b = b or {}
        return write(archive, x_mnem_confirm, svc.plan, b.get("address"), b.get("namespaces"), b.get("days"), b.get("reason"))

    @app.post("/api/archives/{archive}/invite-address/confirm")
    def confirm(archive: str, b: Optional[dict] = Body(default=None), x_mnem_confirm: Optional[str] = Header(default=None)):
        return write(archive, x_mnem_confirm, svc.confirm, (b or {}).get("digest"))

    @app.post("/api/archives/{archive}/invite-address/{request_uuid}/link")
    def link(archive: str, request_uuid: str, x_mnem_confirm: Optional[str] = Header(default=None)):
        out = write(archive, x_mnem_confirm, svc.link, request_uuid)
        return out if isinstance(out, JSONResponse) else JSONResponse(out, headers={"Cache-Control": "no-store",
                                                                                     "Pragma": "no-cache"})


__all__ = ["AddressInvites", "mount_address_invites", "known_here", "KIND"]
