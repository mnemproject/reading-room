"""Me and my machines: the self-invite, its cancel, and the confirmation card (docs/actants-and-invites-design.md
§7.1 to §7.5, §13; Q6, Q10, Q15; §10 row D).

THE MODEL (§0). An actant is an address, always a machine; a person is the directory's identity record, which lists
their machines. There is no root and no person-level key: ANY active, interactive machine of the person may ask for an
invite for ONE MORE MACHINE of their own (Q6), scoped to the namespaces where THIS machine is an actant on the
namespace's OWN channel (a seat inherited from a parent does not count, §7.1). The room only ASKS: the custodian side
mints the door (it holds the capability the room never does, §7.6), seals the link to this machine's enc_key in its
own principal book (`/correspondence/…`, the mailbox reads it) and tells the person's other machines and each
namespace's actants. A seat is made by the custodian, by hand, after the 24-hour cool-off when the person has another
active machine; any of their machines can cancel in that window (`revoke_machine_invite`).

THE CONFIRMATION (§7.3). A link alone seats nobody: the seat refuses a `machine_of` invite until one of the person's
OTHER interactive machines signs a confirmation of the EXACT address that joined (`content.machine_confirm`). This
module builds that card from the address the new machine shows (its first 8 and last 4 characters are on both
screens), signs the confirmation with THIS machine's key, and files `confirm_machine`. The card is bound to the
address it showed: a confirm that names any other address is refused here, before anything is signed, and the seat
refuses it again.

EVERY CHAIN WRITE IS THE PERSON'S CLICK. Each verb is a plan (a sheet with a digest, nothing signed) and a confirm (the
digest the page showed, carried back with the page-only token, `X-Mnem-Confirm`): the request is filed through the
room's request lane (`BookService.file_request`), signed by the acting identity, exactly as every other ask. Nothing
here reads, prints or copies a key; the confirmation's signature is made by the acting identity's signer, which the
room already holds for its own requests.

WHAT THE ROOM CANNOT SEE. The intake's pending list (which address deposited through a door) is the custodian's, so
the card is built from the address the person reads off the new machine, not from a deposit the room observed. The
person's handle (which the confirmation is signed over) is read from the custodian's notice for that invite, which
the person's machines receive at request time (`content.machine_invite.notice_text`)."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from .session import JoinError

KIND_INVITE = "invite_machine"
KIND_INVITE_HEADLESS = "invite_actant"
KIND_CONFIRM = "confirm_machine"
KIND_CANCEL = "revoke_machine_invite"
HEADLESS_KINDS = ("cloud_vm", "cloud_run")
#: Q5: a self-invite expires in 24 hours by default and in 72 at most (the custodian refuses beyond).
DEFAULT_HOURS = 24
MAX_HOURS = 72
#: namespaces a self-invite is never offered for (§7.1): the system and directory trees.
NEVER_OFFERED = ("/system", "/directory")
#: the working-state file the headless CLI writes beside `seat.json` (`readingroom join --headless`): a machine joined
#: without a browser never creates an invite (§7.1, §8).
HEADLESS_MARK = "headless.json"
PLAN_TTL = 30 * 60
_INVITE_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
#: the custodian's notice (content.machine_invite.notice_text, phase "request")
_NOTICE_RE = re.compile(r"^Machine invite (?P<invite>[A-Za-z0-9_-]{8,64}): (?P<asker>\S+), a machine of person "
                        r"(?P<handle>[A-Za-z0-9_-]{1,64}), asked at (?P<at>\S+) for an invite for (?P<what>.+?), to be "
                        r"seated as (?P<seat>actant|listener) on (?P<where>.+?)\. The invite expires (?P<exp>[0-9TZ:-]+)")
#: the cool-off's end, as the request notice ("; no seat is made before <t>.") and the sealed reply ("No seat is made
#: before <t>.") both write it
_COOL_RE = re.compile(r"[Nn]o seat is made before (?P<cool>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")
#: the seat notice (phase "seat")
_SEAT_NOTICE_RE = re.compile(r"^Machine invite (?P<invite>[A-Za-z0-9_-]{8,64}): (?P<joiner>\S+) was seated at "
                             r"(?P<at>\S+) as a machine of person (?P<handle>[A-Za-z0-9_-]{1,64})")
#: the sealed reply to the asker (the custodian toolbox's `_fulfil_invite_ask`)
_REPLY_RE = re.compile(r"invite (?P<invite>[A-Za-z0-9_-]{8,64}), expires (?P<exp>[0-9TZ:-]+)\. Open this link on the "
                       r"NEW machine only, and share it with no one: (?P<url>https?://\S+)")


class ActantError(JoinError):
    """Refused (an API 400). Nothing was signed or filed by this call."""


class ActantStale(ActantError):
    """The sheet confirmed is not what would be acted on now (an API 409)."""


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def short(address: Optional[str]) -> str:
    """The first 8 and last 4 characters of an address: what both machines show so the person can compare them."""
    a = str(address or "")
    return f"{a[:8]}…{a[-4:]}" if len(a) > 12 else a


def digest_of(sheet: dict, fields: tuple) -> str:
    body = {k: sheet.get(k) for k in fields}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def parse_notice(text: str) -> Optional[dict]:
    """A custodian's machine-invite notice, read: `{phase, invite_id, handle, …}`, or None for any other text."""
    t = str(text or "")
    m = _NOTICE_RE.match(t)
    if m:
        return {"phase": "request", "invite_id": m["invite"], "asker": m["asker"], "handle": m["handle"],
                "at": m["at"], "seat": m["seat"], "namespaces": [p.strip() for p in m["where"].split(",")
                                                                if p.strip().startswith("/")],
                "expires_at": m["exp"], "headless": "headless" in m["what"], "cool_off_until": _cool(t)}
    m = _SEAT_NOTICE_RE.match(t)
    if m:
        return {"phase": "seat", "invite_id": m["invite"], "joiner": m["joiner"], "handle": m["handle"],
                "at": m["at"]}
    return None


def parse_reply(text: str) -> Optional[dict]:
    """The sealed reply to this machine's own invite ask: `{invite_id, expires_at, link}`, or None."""
    m = _REPLY_RE.search(str(text or ""))
    if not m:
        return None
    return {"invite_id": m["invite"], "expires_at": m["exp"], "link": m["url"], "cool_off_until": _cool(text)}


def _cool(text: str) -> Optional[str]:
    m = _COOL_RE.search(str(text or ""))
    return m["cool"] if m else None


class PageTokens:
    """The page-only confirmation token (`X-Mnem-Confirm`), as `machine_register.PageTokens`: issued only into the
    rendered page, so a script that has only the JSON API cannot drive a write. The person's yes is the digest."""
    TTL = 30 * 60

    def __init__(self) -> None:
        self._t: dict = {}
        self._lock = threading.Lock()

    def issue(self, archive: str) -> str:
        tok = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._t = {k: v for k, v in self._t.items() if v[1] > now}
            self._t[tok] = (archive, now + self.TTL)
        return tok

    def check(self, archive: str, tok: Optional[str]) -> bool:
        with self._lock:
            v = self._t.get(tok or "")
            return bool(v) and v[0] == archive and v[1] >= time.time()


INVITE_FIELDS = ("archive", "identity", "address", "kind", "target", "params")
CONFIRM_FIELDS = ("archive", "identity", "confirmer", "invite_id", "address", "handle", "genesis", "deployment")
CANCEL_FIELDS = ("archive", "identity", "address", "invite_id", "params")


class ActantService:
    """The room's half of row D's self-invite, cancel and confirmation. `chain(archive)` is
    `BookService.namespace_reader` (`(reader, None)` or `(None, why)`); `snapshot(archive)` is
    `NamespaceService.snapshot`; `inbox(archive)` / `open_item(...)` are the mailbox's."""

    def __init__(self, join: Any, books: Any, *, chain: Callable[[str], tuple], snapshot: Callable[[str], dict],
                 mailbox: Any = None, clock: Callable[[], datetime] = _now_dt, machine_requests: Any = None) -> None:
        self.join = join
        self.machine_requests = machine_requests       # `readingroom.machine_requests.IntakeMachineRequests` or None
        self.books = books
        self._chain = chain
        self._snapshot = snapshot
        self.mailbox = mailbox
        self._clock = clock
        self.tokens = PageTokens()
        self._plans: dict = {}
        self._spent_mem: dict = {}      # spent-file path (one per archive AND identity) -> {deposit_uuid: iso}: what this process knows, whatever the file says
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ who acts

    def _me(self, archive: str) -> tuple:
        ident = self.join.active_identity(archive)
        address = self.join.address(archive) if ident else None
        if not ident or not address:
            raise ActantError(f"{archive}: no identity acts here yet: join first")
        return ident, address

    def is_headless(self, archive: str) -> bool:
        import os
        try:
            return os.path.exists(os.path.join(self.join.workspace(archive), HEADLESS_MARK))
        except JoinError:
            return False

    def nickname(self, archive: str) -> Optional[str]:
        """This machine's nickname: the label it joined with (`profile.device`). Read from the public profile the
        mint wrote; no key is read for it."""
        try:
            prof = (self.join.keys(archive) or {}).get("profile") or {}
        except JoinError:
            return None
        nick = prof.get("device")
        return nick if isinstance(nick, str) and nick else None

    # ------------------------------------------------------------------ direct seats (§7.1)

    def direct_seats(self, archive: str) -> dict:
        """`{seats: [{path, channel}], note}`: the namespaces where THIS address is an actant on the namespace's own
        channel, read from the chain now. A seat only inherited from a parent is not offered, nor `/system`,
        `/directory` or a path the room names by a channel number. When the chain cannot be read (the relay door),
        nothing is offered and the note says why: the custodian re-reads the chain at the request and the seat."""
        from .namespaces import requestable
        _ident, address = self._me(archive)
        try:
            snap = self._snapshot(archive) or {}
        except Exception as exc:  # noqa: BLE001
            return {"seats": [], "note": f"the namespace tree could not be read ({type(exc).__name__}: {exc})"}
        rows = [r for r in snap.get("namespaces") or [] if isinstance(r, dict) and r.get("channel")
                and r.get("named") and not r.get("archived") and requestable(r.get("path") or "")
                and not any(r["path"] == p or r["path"].startswith(p + "/") for p in NEVER_OFFERED)]
        reader, why = self._chain(archive)
        if reader is None:
            return {"seats": [], "note": f"your direct seats cannot be read here: {why}"}
        out, failed = [], []
        try:
            for r in rows:
                try:
                    if address in set(reader.channel_actants(int(r["channel"]))):
                        out.append({"path": r["path"], "channel": int(r["channel"])})
                except Exception as exc:  # noqa: BLE001 — a seat not read is not offered
                    failed.append(f"{r['path']}: {type(exc).__name__}")
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        note = None
        if failed:
            note = "some seats could not be read and are not offered: " + ", ".join(failed[:4])
        return {"seats": sorted(out, key=lambda s: s["path"]), "note": note}

    # ------------------------------------------------------------------ what arrived (the mailbox)

    def _responses(self, archive: str, starts: tuple = ("Machine invite ", "Your invite for one more machine")) -> list:
        """Every reply in the principal book's correspondence lane that begins with one of `starts`, opened:
        `[(item, text)]`. Empty when the mailbox cannot be read."""
        if self.mailbox is None:
            return []
        try:
            box = self.mailbox.inbox(archive)
        except Exception:  # noqa: BLE001 — no mailbox read: nothing arrived as far as this page can tell
            return []
        out = []
        for s in box.get("items") or []:
            if s.get("kind") != "response":
                continue
            prev = str(s.get("preview") or "")
            if not prev.startswith(starts):
                continue
            try:
                item = self.mailbox.open_item(archive, s.get("lane") or "correspondence", s.get("kuri"), s.get("path"))
            except Exception:  # noqa: BLE001
                continue
            text = str((item.get("payload") or {}).get("response") or "")
            out.append((item, text))
        return out

    def notices(self, archive: str) -> list:
        """The custodian's notices about machine invites of this person (and of namespaces this machine is an actant
        of), newest first. No link rides a notice."""
        out = []
        for _item, text in self._responses(archive):
            n = parse_notice(text)
            if n:
                out.append(n)
        out.sort(key=lambda n: str(n.get("at") or ""), reverse=True)
        return out

    def handle_for(self, archive: str, invite_id: str) -> Optional[str]:
        for n in self.notices(archive):
            if n.get("invite_id") == invite_id and n.get("handle"):
                return n["handle"]
        return None

    def my_invites(self, archive: str) -> list:
        """This machine's own invite asks, from the room's filed log with their live status, each with the invite id
        once the sealed reply has arrived (never the link: `link()` hands that to the page alone)."""
        try:
            reqs = self.books.my_requests(archive)
        except Exception:  # noqa: BLE001
            reqs = []
        if isinstance(reqs, dict):
            reqs = reqs.get("requests") or []
        replies = {}
        for item, text in self._responses(archive):
            r = parse_reply(text)
            if r and item.get("request_uuid"):
                replies[item["request_uuid"]] = r
            elif r and item.get("uuid"):
                replies[item["uuid"]] = r
        cools = {n["invite_id"]: n.get("cool_off_until") for n in self.notices(archive)
                 if n.get("phase") == "request" and n.get("cool_off_until")}
        out = []
        for e in reqs:
            if not isinstance(e, dict) or e.get("kind") not in (KIND_INVITE, KIND_INVITE_HEADLESS):
                continue
            r = replies.get(e.get("uuid")) or {}
            out.append({"uuid": e.get("uuid"), "kind": e.get("kind"), "status": e.get("status") or "pending",
                        "filed_at": e.get("filed_at"), "reason": e.get("reason"),
                        "invite_id": r.get("invite_id"), "expires_at": r.get("expires_at"),
                        "link_arrived": bool(r.get("link")),
                        # the cool-off's real end, as the custodian wrote it (None: no cool-off, or not arrived yet)
                        "cool_off_until": r.get("cool_off_until") or cools.get(r.get("invite_id"))})
        return out

    def link(self, archive: str, request_uuid: str) -> dict:
        """The link the custodian sealed to THIS machine for its own ask: shown only to the page that asks, never
        stored or logged by the room. Open it on the NEW machine only."""
        self._me(archive)
        for item, text in self._responses(archive):
            if request_uuid in (item.get("request_uuid"), item.get("uuid")):
                r = parse_reply(text)
                if r:
                    return r
        raise ActantError("no link has arrived for that ask yet: the custodian seals it to this machine when the "
                          "invite is made")

    # ------------------------------------------------------------------ plans

    def _keep(self, archive: str, sheet: dict) -> dict:
        with self._lock:
            now = time.time()
            self._plans = {k: v for k, v in self._plans.items() if v[1] > now}
            self._plans[(archive, sheet["digest"])] = (sheet, now + PLAN_TTL)
        return sheet

    def _take(self, archive: str, digest: Optional[str], flow: str, *, pop: bool = False) -> dict:
        return self._take_exp(archive, digest, flow, pop=pop)[0]

    def _take_exp(self, archive: str, digest: Optional[str], flow: str, *, pop: bool = False) -> tuple:
        """`(sheet, expiry)`. With `pop` the sheet is REMOVED under the lock, so only one taker ever gets it."""
        with self._lock:
            v = self._plans.get((archive, str(digest or "")))
            if pop and v and v[1] >= time.time() and v[0].get("flow") == flow:
                self._plans.pop((archive, str(digest or "")), None)
        if not v or v[1] < time.time() or v[0].get("flow") != flow:
            raise ActantStale("that sheet is not the one this room is holding (it expired, or was never shown): "
                              "nothing was filed; plan it again")
        sheet = v[0]
        ident = self.join.active_identity(archive)
        if ident != sheet.get("identity"):
            if pop:
                self._restore(archive, sheet, v[1])
            raise ActantStale(f"the sheet was for {sheet.get('identity')} and the room now acts as {ident}: nothing "
                              "was filed")
        return sheet, v[1]

    def _drop(self, archive: str, digest: str) -> None:
        with self._lock:
            self._plans.pop((archive, digest), None)

    def _file(self, archive: str, sheet: dict, label: str) -> dict:
        try:
            entry = self.books.file_request(archive, sheet["kind"], sheet["target"],
                                            json.dumps(sheet["params"], sort_keys=True), label=label)
        except JoinError as e:
            raise ActantError(f"the request was not filed: {e}") from e
        self._drop(archive, sheet["digest"])
        return {"filed": True, "request": entry, "kind": sheet["kind"]}

    # ------------------------------------------------------------------ the self-invite (§7.1)

    def plan_invite(self, archive: str, namespaces: Any = None, hours: Any = None, *,
                    machine_kind: Optional[str] = None) -> dict:
        """The sheet for an invite for one more machine of this person: `invite_machine` (an interactive
        workstation, seat actant) or, with `machine_kind` `cloud_vm`/`cloud_run`, `invite_actant` (a headless
        machine, seat listener). Signs nothing.

        WHO MAY CREATE ONE. §7.1: an ACTIVE INTERACTIVE machine of the person. The room refuses here only what it can
        see itself: a machine that joined headless (its `headless.json` mark). Whether this machine's directory record
        is active and interactive is enforced by the custodian's handler when it reads the ask (archivist C,
        `machine_invite`), which re-reads the directory and the chain; the room does not read the directory record for
        it, so a stale room cannot widen what the custodian allows."""
        ident, address = self._me(archive)
        if self.is_headless(archive):
            raise ActantError("this machine joined headless: only an interactive machine of the person creates an "
                              "invite (§7.1); ask from one of your workstations")
        if machine_kind not in (None, "", *HEADLESS_KINDS):
            raise ActantError(f"a headless machine is {' or '.join(HEADLESS_KINDS)}; an interactive one is asked for "
                              "without a kind, and only the custodian's tick makes it a workstation")
        try:
            h = DEFAULT_HOURS if hours in (None, "") else int(hours)
        except (TypeError, ValueError):
            raise ActantError("hours is a whole number of hours") from None
        if not 1 <= h <= MAX_HOURS:
            raise ActantError(f"a self-invite lasts 1 to {MAX_HOURS} hours (default {DEFAULT_HOURS})")
        if isinstance(namespaces, str):
            namespaces = [p.strip() for p in namespaces.split(",") if p.strip()]
        want = list(namespaces or [])
        if len(set(want)) != len(want):
            raise ActantError("a namespace is named twice")
        seats = self.direct_seats(archive)
        held = {s["path"] for s in seats["seats"]}
        extra = [p for p in want if p not in held]
        if extra:
            why = f" ({seats['note']})" if seats.get("note") else ""
            raise ActantError(f"not a namespace where this machine is directly an actant now: {', '.join(extra)}"
                              f"{why}; a self-invite grants only what the asking machine holds directly")
        kind = KIND_INVITE_HEADLESS if machine_kind else KIND_INVITE
        expires = _iso(self._clock() + timedelta(hours=h))
        params = {"namespaces": sorted(want), "expires_at": expires, "nonce": secrets.token_urlsafe(18)}
        if machine_kind:
            params["machine_kind"] = machine_kind
        sheet = {"flow": "invite", "archive": archive, "identity": ident, "address": address, "short": short(address),
                 "kind": kind, "target": address, "params": params, "hours": h,
                 "seat": "listener" if machine_kind else "actant",
                 "machine": f"a headless machine ({machine_kind})" if machine_kind else "an interactive workstation",
                 "cool_off": "no seat is made before 24 hours after the request when you have another active "
                             "machine; any of your machines can cancel in that window",
                 "notice": "your other machines, your custodian and every other actant of each namespace are told",
                 "link": "the link is sealed to this machine, in your mailbox; open it on the NEW machine only"}
        sheet["digest"] = digest_of(sheet, INVITE_FIELDS)
        return self._keep(archive, sheet)

    def confirm_invite(self, archive: str, digest: Optional[str]) -> dict:
        sheet = self._take(archive, digest, "invite")
        # §7.1, "read from the chain when the request is made": the scope is re-read before the ask leaves
        held = {s["path"] for s in self.direct_seats(archive)["seats"]}
        lost = [p for p in sheet["params"]["namespaces"] if p not in held]
        if lost:
            self._drop(archive, sheet["digest"])
            raise ActantStale(f"this machine is no longer directly an actant of {', '.join(lost)}: nothing was filed")
        return self._file(archive, sheet, f"invite for one more machine of mine ({sheet['machine']})")

    # ------------------------------------------------------------------ cancel (§7.5, the cool-off)

    def plan_cancel(self, archive: str, invite_id: Any, reason: Any = None) -> dict:
        ident, address = self._me(archive)
        inv = str(invite_id or "").strip()
        if not _INVITE_ID_RE.fullmatch(inv):
            raise ActantError("an invite id is 8 to 64 of A-Z a-z 0-9 _ -")
        params: dict = {"invite_id": inv}
        r = str(reason or "").strip()
        if r:
            if len(r) > 500:
                raise ActantError("a reason is at most 500 characters")
            params["reason"] = r
        sheet = {"flow": "cancel", "archive": archive, "identity": ident, "address": address, "short": short(address),
                 "kind": KIND_CANCEL, "target": inv, "invite_id": inv, "params": params,
                 "effect": "the invite seats nobody once your custodian closes it; while this cancel is open, no "
                           "seat is made through it"}
        sheet["digest"] = digest_of(sheet, CANCEL_FIELDS)
        return self._keep(archive, sheet)

    def confirm_cancel(self, archive: str, digest: Optional[str]) -> dict:
        sheet = self._take(archive, digest, "cancel")
        return self._file(archive, sheet, f"cancel machine invite {sheet['invite_id']}")

    # ------------------------------------------------------------------ the confirmation card (§7.3)

    def plan_confirm(self, archive: str, invite_id: Any, address: Any, handle: Any = None) -> dict:
        """The card for the TYPED form: "a machine asks to join as yours": the invite, the person it binds to, the
        joining address (first 8 and last 4, to compare with what the new machine shows) and this machine as the
        confirmer. Signs nothing. A machine never confirms itself. Here the person typed the address themselves."""
        return self._confirm_sheet(archive, invite_id, address, handle)

    def _confirm_sheet(self, archive: str, invite_id: Any, address: Any, handle: Any = None, *,
                       extra: Optional[dict] = None) -> dict:
        from content import directory_machine as dm
        ident, me = self._me(archive)
        if self.is_headless(archive):
            raise ActantError("a headless machine never confirms another (only an interactive machine of the person "
                              "does)")
        inv = str(invite_id or "").strip()
        if not _INVITE_ID_RE.fullmatch(inv):
            raise ActantError("an invite id is 8 to 64 of A-Z a-z 0-9 _ -")
        addr = str(address or "").strip()
        if not dm.is_canonical_address(addr):
            raise ActantError("the joining address is a prefix-42 address, as the new machine shows it")
        if dm.same_address(addr, me) or addr in (self.join.held_addresses(archive) or set()):
            raise ActantError("a machine cannot confirm itself: that address is held by this room; confirm from one "
                              "of your OTHER machines")
        h = str(handle or "").strip() or self.handle_for(archive, inv)
        if not h:
            raise ActantError(f"no notice for invite {inv} has reached this machine yet, so the room cannot name the "
                              "person it binds to; wait for it in your mailbox")
        rec = self.join.archive_record(archive)
        if not rec.get("genesis") or not rec.get("intake_name"):
            raise ActantError(f"{archive}: the archive's chain or intake name is not known here")
        sheet = {"flow": "confirm", "archive": archive, "identity": ident, "confirmer": me, "invite_id": inv,
                 "address": addr, "short": short(addr), "handle": h, "genesis": rec["genesis"],
                 "deployment": rec["intake_name"], "kind": KIND_CONFIRM, "target": inv,
                 "check": "compare the first 8 and last 4 characters with what the NEW machine shows; if they differ, "
                          "do not confirm"}
        sheet.update(extra or {})
        sheet["digest"] = digest_of(sheet, CONFIRM_FIELDS)
        return self._keep(archive, sheet)

    def confirm_machine(self, archive: str, digest: Optional[str], address: Any) -> dict:
        """The person's yes to the card. `address` is the address the page showed; any other address than the
        card's is refused before anything is signed (§7.3: a different address than the one confirmed)."""
        from content import directory_machine as dm
        from content.machine_confirm import check_confirmation, confirm_machine_message
        sheet, expiry = self._take_exp(archive, digest, "confirm", pop=True)
        try:
            return self._confirm_taken(archive, sheet, address, dm, check_confirmation, confirm_machine_message)
        except BaseException:
            self._restore(archive, sheet, expiry)          # nothing was filed: the sheet stays usable, same expiry
            raise

    def _restore(self, archive: str, sheet: dict, expiry: float) -> None:
        with self._lock:
            if expiry > time.time():                      # a sheet that has run out is not brought back
                self._plans[(archive, sheet["digest"])] = (sheet, expiry)

    def _confirm_taken(self, archive, sheet, address, dm, check_confirmation, confirm_machine_message):
        if sheet.get("checked_at"):          # a sheet from the custodian's list is only as fresh as that list
            at = _parse_iso(sheet["checked_at"])
            if at is None or self._clock() - at > self.WAITING_MAX_AGE:
                raise ActantStale("your custodian's list of waiting machines is out of date: check again, then "
                                  "admit; nothing was signed")
        if sheet.get("deposit_uuid") and sheet["deposit_uuid"] in self._spent(archive):
            raise ActantStale("an admission for this machine was already sent: nothing was signed")
        addr = str(address or "").strip()
        if not addr or not dm.same_address(addr, sheet["address"]) or addr != sheet["address"]:
            raise ActantError(f"the card confirmed {sheet['short']} and this names {short(addr) or 'no address'}: a "
                              "different address than the card showed is refused; nothing was signed")
        _ident, me = self._me(archive)
        if me != sheet["confirmer"]:
            raise ActantStale("the confirming address changed since the card was shown: nothing was signed")
        msg = confirm_machine_message(genesis=sheet["genesis"], deployment=sheet["deployment"],
                                      invite_id=sheet["invite_id"], machine_of=sheet["handle"],
                                      address=sheet["address"])
        signer = self.join.chain_signer(archive, what="confirm a machine of yours")
        if getattr(signer, "ss58_address", me) != me:
            raise ActantError("this room's signer is not the acting identity: nothing was signed")
        sig = signer.sign(msg)
        sig = (sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)).removeprefix("0x")
        conf = check_confirmation({"invite_id": sheet["invite_id"], "address": sheet["address"],
                                   "confirmer": me, "signature": sig})
        filed = dict(sheet, params=conf)
        out = self._file(archive, filed, f"confirm {sheet['short']} as a machine of mine (invite {sheet['invite_id']})")
        if sheet.get("source") and sheet.get("deposit_uuid"):    # the row is spent: this machine will not sign it twice
            self._remember_spent(archive, sheet["deposit_uuid"])        # in memory first: it cannot fail
            try:
                self._mark_spent(archive, sheet["deposit_uuid"])
            except Exception as exc:  # noqa: BLE001 — filed already: never report a failure that would put the sheet back
                import logging
                logging.getLogger("readingroom").warning(
                    "the admission was filed but could not be recorded in %s (%s): this room still refuses to plan it "
                    "again until it restarts", "machines-admitted.json", type(exc).__name__)
        return out

    # ------------------------------------------------------------------ machines waiting to be admitted (VA4)

    #: a sheet is built only from a lane answer no older than this; an older one means "check again"
    WAITING_MAX_AGE = timedelta(minutes=5)
    MAX_DISMISSED = 200

    def _dismissed_path(self, archive: str) -> str:
        import os
        return os.path.join(self.join.workspace(archive), "machines-dismissed.json")

    def _dismissed(self, archive: str) -> dict:
        try:
            with open(self._dismissed_path(archive), encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError, JoinError):
            return {}

    def _spent_path(self, archive: str) -> str:
        import os
        return os.path.join(self.join.workspace(archive), "machines-admitted.json")

    def _mem_key(self, archive: str) -> Any:
        """The memory of spent rows is kept per spent FILE, which is per archive and per acting identity: an identity
        switch neither wipes nor leaks another identity's entries."""
        try:
            return self._spent_path(archive)
        except Exception:  # noqa: BLE001
            return (archive, None)

    def _spent(self, archive: str) -> dict:
        try:
            with open(self._spent_path(archive), encoding="utf-8") as f:
                d = json.load(f)
            d = d if isinstance(d, dict) else {}
        except (OSError, ValueError, JoinError):
            d = {}
        with self._lock:
            return {**d, **self._spent_mem.get(self._mem_key(archive), {})}

    def _remember_spent(self, archive: str, deposit_uuid: str) -> None:
        with self._lock:
            self._spent_mem.setdefault(self._mem_key(archive), {})[str(deposit_uuid)] = _iso(self._clock())

    def _write_spent(self, archive: str, spent: dict) -> None:
        from content.keyring import atomic_write_text
        if len(spent) > self.MAX_DISMISSED:
            for k in sorted(spent, key=lambda k: spent[k])[:len(spent) - self.MAX_DISMISSED]:
                spent.pop(k, None)
        atomic_write_text(self._spent_path(archive), json.dumps(spent, indent=1, sort_keys=True), mode=0o600)

    def _mark_spent(self, archive: str, deposit_uuid: str) -> None:
        """This machine filed its `confirm_machine` for this deposit: it will not plan or sign it again while the lane
        still lists the deposit as waiting (the custodian may not have approved yet)."""
        spent = self._spent(archive)
        spent[str(deposit_uuid)] = _iso(self._clock())
        self._write_spent(archive, spent)

    def waiting(self, archive: str, *, fresh: bool = False) -> dict:
        """The machines waiting to be admitted, for the page and the badge. NEVER BLOCKS and never raises: no source, a
        headless machine, or any failure of the lane is `cannot_tell`, which the page shows as "could not check" and
        which a badge shows as nothing, never as "none". Rows the person pressed "It isn't mine" on are left out of
        `rows` and counted in `hidden`."""
        if self.machine_requests is None:
            return {"state": "cannot_tell", "rows": [], "count": 0, "hidden": 0,
                    "why": "this room has no machine-requests source"}
        try:
            self._me(archive)
            if self.is_headless(archive):
                return {"state": "cannot_tell", "rows": [], "count": 0, "hidden": 0,
                        "why": "a headless machine does not admit others"}
            res = dict(self.machine_requests.waiting(archive, fresh=fresh))
        except Exception as exc:  # noqa: BLE001
            return {"state": "cannot_tell", "rows": [], "count": 0, "hidden": 0,
                    "why": f"could not check ({type(exc).__name__})"}
        res.setdefault("rows", [])
        if res.get("state") == "answered":
            hid = self._dismissed(archive)
            try:
                known = {n["invite_id"]: n["handle"] for n in self.notices(archive) if n.get("handle")}
            except Exception:  # noqa: BLE001 — notices are a cross-check only
                known = {}
            rows = []
            for r in res["rows"]:
                r = dict(r)
                k = known.get(r["invite_id"])
                if k and res.get("handle") and k != res["handle"]:
                    r["handle_warning"] = (f"the custodian's answer names person {res['handle']} and the notice for "
                                           f"this invite named {k}: do not admit until you know why")
                rows.append(r)
            spent = self._spent(archive)
            if spent and not res.get("stale"):           # forget a spent deposit once the lane stops listing it
                listed = {r.get("deposit_uuid") for r in rows}
                dropped = {k for k in spent if k not in listed}
                if dropped:
                    with self._lock:                       # take out only what the lane stopped listing, nothing else
                        mem = self._spent_mem.get(self._mem_key(archive))
                        for k in dropped:
                            if mem is not None:
                                mem.pop(k, None)
                    try:
                        fresh = {k: v for k, v in self._spent(archive).items() if k not in dropped}   # a fresh read
                        self._write_spent(archive, fresh)
                    except Exception:  # noqa: BLE001
                        pass
                    spent = {k: v for k, v in spent.items() if k not in dropped}
            for r in rows:
                if r.get("deposit_uuid") in spent and r.get("admittable"):
                    r["admittable"], r["sent"] = False, True       # "admission sent": nothing to sign again
            res["hidden"] = sum(1 for r in rows if r.get("deposit_uuid") in hid)
            res["rows"] = [r for r in rows if r.get("deposit_uuid") not in hid]
        else:
            res["hidden"] = 0
        res["count"] = sum(1 for r in res["rows"] if r.get("admittable"))
        return res

    def _row(self, archive: str, invite_id: Any, address: Any, deposit_uuid: Any = None, *,
             check_age: bool = True) -> tuple:
        """`(answer, row)` for a row of the latest verified answer that is still waiting. Nothing else may be signed
        from the lane: a script that has only this API cannot name an address the custodian did not list."""
        if self.machine_requests is None:
            raise ActantError("this room has no machine-requests source: use the typed form")
        res = self.machine_requests.last_answered(archive)
        if not res:
            raise ActantError("the room has no verified answer from your custodian yet: check again, or use the typed "
                              "form")
        if check_age:
            at = _parse_iso(res.get("checked_at"))
            if at is None or self._clock() - at > self.WAITING_MAX_AGE:
                raise ActantStale("the list of waiting machines is out of date: check again before admitting")
        inv, addr = str(invite_id or "").strip(), str(address or "").strip()
        spent = self._spent(archive)
        for r in res.get("rows") or []:
            if (r.get("invite_id") == inv and r.get("address") == addr
                    and (deposit_uuid in (None, "") or r.get("deposit_uuid") == deposit_uuid)):
                if r.get("deposit_uuid") in spent:
                    raise ActantStale(f"Admission sent for {short(addr)}: this machine already signed it and is "
                                      "waiting for your custodian to approve the seat")
                if r.get("admittable"):
                    return res, r
        raise ActantStale("that machine is no longer in your custodian's list of machines waiting: check again")

    def plan_admit(self, archive: str, invite_id: Any, address: Any, last4: Any, deposit_uuid: Any = None) -> dict:
        """The admission card for a row of the lane. The person must TYPE the last 4 characters the NEW machine shows:
        a mismatch with the address of the row is refused here, so a script that has only this API cannot skip the
        compare (design §3.3a, 2). It builds the same card as the typed form and signs nothing."""
        # the cheap checks FIRST, against the answer the room already holds, so a wrong tail or a spent row costs no
        # signed ask (the intake allows 12 a minute). NO age check here: a person who opened the page a while ago (setting
        # up the new machine) is re-asked below, and the full check runs on that fresh answer.
        _res0, row0 = self._row(archive, invite_id, address, deposit_uuid, check_age=False)
        typed = str(last4 or "").strip()
        if len(typed) != 4 or typed != row0["address"][-4:]:
            raise ActantError("These do not match. Do not admit this address. Type the last 4 characters the NEW "
                              "machine shows, as it shows them.")
        # then a fresh ask right before the sheet is built (design §3.5): a row the custodian no longer lists is not
        # offered
        if self.machine_requests is not None:
            fresh = self.machine_requests.check_now(archive)
            if fresh.get("state") != "answered":
                raise ActantStale("the room could not re-check with your custodian just now, so nothing is offered "
                                  f"for signing ({fresh.get('why') or fresh.get('state')}): try again")
        res, row = self._row(archive, invite_id, address, deposit_uuid)
        handle = res.get("handle")
        known = self.handle_for(archive, row["invite_id"])
        if known and handle and known != handle:
            raise ActantError(f"the custodian's answer names person {handle} and the notice for this invite named "
                              f"{known}: nothing is offered for signing until you know why")
        extra = {"source": "your custodian's list of waiting machines", "typed_tail": typed,
                 "deposit_uuid": row.get("deposit_uuid"), "nickname_claim": row.get("nickname"),
                 "deposits_on_invite": row.get("deposits_on_invite"),
                 "several": (row.get("deposits_on_invite") or 0) > 1, "checked_at": res.get("checked_at")}
        return self._confirm_sheet(archive, row["invite_id"], row["address"], handle, extra=extra)

    def dismiss(self, archive: str, invite_id: Any, address: Any, deposit_uuid: Any = None) -> dict:
        """"It isn't mine". Admits nothing, closes nothing and files nothing: it hides this deposit's row on this
        machine and hands back the words to tell the custodian (the per-deposit decline, VA8, does not exist yet). The
        invite stays open on purpose: a revoke is per invite, and closing it would also close the door for a machine
        that really is the person's."""
        from content.keyring import atomic_write_text
        _res, row = self._row(archive, invite_id, address, deposit_uuid)
        if not row.get("deposit_uuid"):
            raise ActantError("this row names no deposit, so it cannot be hidden")
        hid = self._dismissed(archive)
        hid[row["deposit_uuid"]] = _iso(self._clock())
        if len(hid) > self.MAX_DISMISSED:
            for k in sorted(hid, key=lambda k: hid[k])[:len(hid) - self.MAX_DISMISSED]:
                hid.pop(k, None)
        atomic_write_text(self._dismissed_path(archive), json.dumps(hid, indent=1, sort_keys=True), mode=0o600)
        short_ = short(row["address"])
        return {"hidden": True, "invite_id": row["invite_id"], "address": row["address"], "short": short_,
                "invite_closed": False,
                "message": (f"This address is not one of my machines: {row['address']} (it deposited through invite "
                            f"{row['invite_id']}). I did not admit it. Please decline it and do not seat it."),
                "note": (f"Not admitted. Tell your custodian this address ({short_}) is not yours, and ask them to "
                         "Decline it. The invite is still open, so a machine that really is yours can still join.")}

    # ------------------------------------------------------------------ the page's read

    def overview(self, archive: str) -> dict:
        """Me and my machines (§13): this machine, the namespaces it may invite into, its invite asks, the notices
        about this person's invites (each one a cancel the person may file), and nothing secret."""
        ident, address = self._me(archive)
        seats = self.direct_seats(archive)
        notices = self.notices(archive)
        handle = next((n["handle"] for n in notices if n.get("handle")), None)
        return {"archive": archive, "identity": ident, "address": address, "short": short(address),
                "nickname": self.nickname(archive), "headless": self.is_headless(archive), "handle": handle,
                "direct_seats": seats["seats"], "seats_note": seats.get("note"),
                "limits": {"default_hours": DEFAULT_HOURS, "max_hours": MAX_HOURS},
                "invites": self.my_invites(archive), "notices": notices}


__all__ = ["ActantService", "ActantError", "ActantStale", "PageTokens", "parse_notice", "parse_reply", "short",
           "KIND_INVITE", "KIND_INVITE_HEADLESS", "KIND_CONFIRM", "KIND_CANCEL", "HEADLESS_MARK"]
