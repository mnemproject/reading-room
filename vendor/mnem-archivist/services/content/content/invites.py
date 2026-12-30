"""Pre-approved invites — the custodian's decision about a joiner, made once, when they invite.

An invite names WHAT the seat will create and grant: projects (a `content.whoami.WHOAMI_ROLES` role each), books
(read or write each) and namespaces (O17: a seat on the namespace's CHANNEL, `actant` or `listener`, and the
namespace book's key). Names and an email are OPTIONAL (1.2.0): the person is the record the custodian made in Add
person, so an invite usually carries no name at all. It is one of two KINDS (1.2.0, docs/actants-and-invites-design.md
§6 and §7):

* `kind: "person"` (the default): the joiner becomes a person. With `attach_handle` (the custodian-only handle of a
  person `directory_add_person` made before they had any address) the joiner's address is bound to that person, as
  their first (or, after every machine was lost, their recovery) address; without it, a new person is made as before.
* `kind: "machine"`: the joiner is ONE MORE MACHINE of the existing person `machine_of` names (a self-invite, or the
  custodian's "Add a machine"). The seat adds the address to that person and files a `machine` record; it REFUSES
  unless a valid confirmation names the joining address (`content.machine_confirm`). `machine_kind` is what the
  machine is asked to be (`unclassified`, `cloud_vm` or `cloud_run`), NEVER `workstation`: only the custodian's tick
  at admit writes that (§7.7). A machine invite grants namespaces only, and never binds a person
  (`attach_handle`). It is filed SEALED in the
deployment's DIRECTORY book at `/invites/<aa>/<invite id>.yobj`, beside the people it will become one of,
and matched to a join by the intake invite's id (the token's `jti`, which the intake records per deposit).

Why a record of its own and not a directory person yet: a person in the directory is keyed by their chain
address (`directory_identity.derive_handle`), which an invitee does not have until they mint one. The seat
(`custodian_toolbox.tools.onboarding.join_accept`) reads the open invite, creates the person with the
invite's names, applies every grant in the same run, and marks the invite `used` with the address, the
person's handle and what each grant came to. The record stays as the history of how they came in.

An invite is not a standing rule (`physical.policy`): it is one decision about one named person, a listed
set of projects and books, single-use, expiring, and the seat that applies it is still approved by a human.

Pure: no I/O. The toolbox reads and writes the bytes (docs/preapproved-invites-plan.md)."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from uuid import UUID, uuid5

from .directory_common import NAMESPACE_MAX_DEPTH, _NS_SEGMENT_RE, check_namespace_path  # noqa: F401 — their home is the leaf
from .invite_prefill import check_invite_id

INVITE_YTYPE = "/ytypes/invite/"
INVITES_FOLDER = "/invites"
INVITE_STATES = ("open", "used", "revoked")
BOOK_ACCESS = ("read", "write")
ACCESS_TIER = {"read": "reader", "write": "writer"}
#: O17: the only access there is is a chain seat. A namespace grant seats the joiner on the namespace's channel as
#: an ACTANT (read and write; under runtime 108 an actant of a namespace governs every channel below it) or a
#: LISTENER (read).
NAMESPACE_SEATS = ("actant", "listener")
SEAT_TIER = {"actant": "writer", "listener": "reader"}
APPLIED_OUTCOMES = ("granted", "seated_no_key", "failed")
MAX_INVITE_DAYS = 30          # the intake's own ceiling (intake.app.MAX_INVITE_TTL); an invite never outlives its link
#: 1.3.0: an invite that binds a person (Add person, recovery: `attach_handle`) lives at most 7 days
#: (docs/actants-and-invites-design.md Q5); one a person ASKED for (`request_uuid`, a self-invite) at most 72 hours.
ATTACH_INVITE_MAX_DAYS = 7
REQUESTED_INVITE_MAX_HOURS = 72
#: 1.5.0: an invite for ONE ADDRESS (`for_address`, an `invite_address` request) lives at most 7 days.
ADDRESS_INVITE_MAX_DAYS = 7
#: 1.2.0: what the seat creates. A person (the default) or one more machine of an existing person (`machine_of`).
INVITE_KINDS = ("person", "machine")
#: 1.2.0: what a machine invite may ask the machine to be. Never `workstation` (only the custodian's tick writes it).
INVITE_MACHINE_KINDS = ("unclassified", "cloud_vm", "cloud_run")
_ISO = "%Y-%m-%dT%H:%M:%SZ"

_UUID_NAMESPACE = UUID("8b0f6f5e-3c55-4a43-9a61-2f1d2c0e7a11")
_GENESIS_RE = re.compile(r"^0x[0-9a-f]{64}\Z")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_HANDLE_RE = re.compile(r"^[0-9a-hjkmnp-tv-z]{8}\Z")     # content.directory_identity: 8 Crockford base32

INVITE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.1.0: `grants.namespaces` ([{path, seat, channel, book_uuid}], O17) and `attach_handle` (the person
    #        directory_add_person made, bound to the joiner at the seat).
    # 1.2.0: `kind` (person | machine), `machine_of` (the handle of the person a machine invite adds a machine to),
    #        `machine_kind` (unclassified | cloud_vm | cloud_run; never workstation); `first_name` no longer required.
    # 1.3.0: `request_uuid` (the invite_machine / invite_actant request a machine invite fulfils), `cool_off_until`
    #        (no seat before it: the 24-hour cool-off, Q5) and `confirmation` (the asking machine's confirm_machine,
    #        `{invite_id, address, confirmer, signature}`, stored for the seat). An `attach_handle` invite lives at
    #        most 7 days, a requested one at most 72 hours.
    # 1.4.0: `grants.namespaces[].ends_at` (optional, additive): when that seat ENDS, a UTC instant
    #        (docs/seat-expiry-design.md §2 in mnem-reading-room). The seat writes a `seat_term`
    #        (`content.seat_terms`) for it; an invite without it, and every 1.3.0 invite, seats with no end.
    # 1.5.0: `for_address` (optional, additive): the one address this invite is for. Someone in the archive asked for
    #        it (`invite_address`, so `request_uuid` is set) and `invited_by` is the asker. A join from any other
    #        address is refused. It grants namespaces only, binds no person and adds no machine.
    #        `invited_by_name` (optional, beside it): the name the directory held for the asker when the custodian
    #        approved. The joiner is shown it.
    # 1.6.0: `auto_seat` (optional, additive; only with `for_address`): `{by, at, declines, machine_kind?}`. The custodian said, when
    #        approving the ask by hand, that this address may be let in without a second approval, and the chain permission
    #        and funds it needs are in place. `machine_kind` is "workstation", the custodian's own tick, exactly when the
    #        invite names an actant seat.
    "$version": "1.6.0",
    "$role": "type-definition",
    "name": "invite",
    "label": "Invite",
    "description": ("A custodian's pre-approved invite: who is invited and which projects (a role each), books "
                    "(read or write each) and namespaces (an actant or listener seat on the namespace channel "
                    "each) they get when seated, and optionally the directory person they are. Sealed in the "
                    "directory book; book-local (no YIP)."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "invite_id": {"type": "string"},
            "state": {"type": "string", "enum": list(INVITE_STATES)},
            "genesis": {"type": "string"}, "deployment": {"type": "string"},
            "first_name": {"type": "string"}, "last_name": {"type": "string"}, "email": {"type": "string"},
            "invited_by": {"type": "string"}, "invited_at": {"type": "string"}, "expires_at": {"type": "string"},
            "grants": {"type": "object", "properties": {
                "projects": {"type": "array", "items": {"type": "object", "properties": {
                    "project_id": {"type": "string"}, "project_uuid": {"type": "string"},
                    "role": {"type": "string"}}, "required": ["project_id", "role"]}},
                "books": {"type": "array", "items": {"type": "object", "properties": {
                    "book_uuid": {"type": "string"}, "channel": {"type": "integer"}, "label": {"type": "string"},
                    "access": {"type": "string", "enum": list(BOOK_ACCESS)}},
                    "required": ["book_uuid", "channel", "access"]}},
                "namespaces": {"type": "array", "items": {"type": "object", "properties": {
                    "path": {"type": "string"}, "seat": {"type": "string", "enum": list(NAMESPACE_SEATS)},
                    "channel": {"type": "integer"}, "book_uuid": {"type": "string"},
                    "ends_at": {"type": "string"}},
                    "required": ["path", "seat"]}}}},
            "attach_handle": {"type": "string"}, "for_address": {"type": "string"}, "invited_by_name": {"type": "string"},
            "auto_seat": {"type": "object", "properties": {
                "by": {"type": "string"}, "at": {"type": "string"}, "declines": {"type": "integer", "minimum": 0},
                "machine_kind": {"type": "string", "enum": ["workstation"]}}, "required": ["by", "at", "declines"]},
            "kind": {"type": "string", "enum": list(INVITE_KINDS)},
            "machine_of": {"type": "string"},
            "machine_kind": {"type": "string", "enum": list(INVITE_MACHINE_KINDS)},
            "request_uuid": {"type": "string"}, "cool_off_until": {"type": "string"},
            "confirmation": {"type": "object", "properties": {
                "invite_id": {"type": "string"}, "address": {"type": "string"}, "confirmer": {"type": "string"},
                "signature": {"type": "string"}}, "required": ["invite_id", "address", "confirmer", "signature"]},
            "address": {"type": "string"}, "handle": {"type": "string"},
            "used_at": {"type": "string"}, "revoked_at": {"type": "string"}, "revoked_by": {"type": "string"},
            "applied": {"type": "array"},
        },
        "required": ["invite_id", "state", "genesis", "deployment", "invited_by", "invited_at", "expires_at",
                     "grants"],
    },
}


def _utc(value: Any, field: str) -> datetime:
    """An ISO 8601 instant (any offset) as an aware UTC datetime; anything else is refused."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required (ISO 8601)")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} is not an ISO 8601 instant") from None
    if dt.tzinfo is None:
        raise ValueError(f"{field} must carry a timezone (Z or an offset)")
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime(_ISO)


def invite_path(invite_id: str) -> str:
    check_invite_id(invite_id)
    return f"{INVITES_FOLDER}/{invite_id[:2]}/{invite_id}.yobj"


def invite_uuid(genesis: str, invite_id: str) -> str:
    return str(uuid5(_UUID_NAMESPACE, f"{genesis}:invite:{invite_id}"))


def _name(value: Any, field: str, *, required: bool) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(value, str) or len(value.strip()) > 120 or any(c in value for c in "\r\n\t"):
        raise ValueError(f"{field} is not a usable name")
    return value.strip()


def check_projects(projects: Iterable[Any]) -> list:
    """The project grants, normalised: `[{project_id, role, project_uuid?}]`. Raises naming what is wrong."""
    from .whoami import WHOAMI_ROLES  # noqa: PLC0415

    out: list = []
    seen: set = set()
    for p in projects or ():
        if not isinstance(p, dict):
            raise ValueError("a project grant is an object {project_id, role}")
        pid = p.get("project_id")
        if not isinstance(pid, str) or not _PROJECT_ID_RE.match(pid):
            raise ValueError(f"project grant names no usable project_id: {pid!r}")
        role = p.get("role")
        if role not in WHOAMI_ROLES:
            raise ValueError(f"project {pid}: role {role!r} is not one of {list(WHOAMI_ROLES)}")
        if pid in seen:
            raise ValueError(f"project {pid} is listed twice")
        seen.add(pid)
        entry = {"project_id": pid, "role": role}
        if p.get("project_uuid"):
            entry["project_uuid"] = str(p["project_uuid"])
        out.append(entry)
    return out


def check_books(books: Iterable[Any]) -> list:
    """The book grants, normalised: `[{book_uuid, channel, access, label?}]`. Raises naming what is wrong."""
    out: list = []
    seen: set = set()
    for b in books or ():
        if not isinstance(b, dict):
            raise ValueError("a book grant is an object {book_uuid, channel, access}")
        try:
            buuid = str(UUID(str(b.get("book_uuid"))))
        except (ValueError, TypeError):
            raise ValueError(f"book grant names no usable book_uuid: {b.get('book_uuid')!r}") from None
        try:
            channel = int(b.get("channel"))
        except (TypeError, ValueError):
            channel = 0
        if channel <= 0:
            raise ValueError(f"book {buuid}: channel must be a real channel, got {b.get('channel')!r}")
        access = b.get("access")
        if access not in BOOK_ACCESS:
            raise ValueError(f"book {buuid}: access must be one of {list(BOOK_ACCESS)}, got {access!r}")
        if buuid in seen:
            raise ValueError(f"book {buuid} is listed twice")
        seen.add(buuid)
        entry = {"book_uuid": buuid, "channel": channel, "access": access}
        if b.get("label"):
            entry["label"] = _name(b["label"], "book label", required=False) or ""
        out.append(entry)
    return out


def check_namespaces(namespaces: Iterable[Any], *, after: Optional[str] = None) -> list:
    """The namespace grants, normalised: `[{path, seat, channel?, book_uuid?, ends_at?}]` (`channel` and
    `book_uuid` are what the toolbox resolved from the ledger when it filed the invite; `ends_at`, 1.4.0, when the
    seat ends, stored as a UTC instant and, with `after`, later than it). Raises naming what is wrong."""
    out: list = []
    seen: set = set()
    for n in namespaces or ():
        if not isinstance(n, dict):
            raise ValueError("a namespace grant is an object {path, seat}")
        path = check_namespace_path(n.get("path"))
        seat = n.get("seat")
        if seat not in NAMESPACE_SEATS:
            raise ValueError(f"namespace {path}: seat must be one of {list(NAMESPACE_SEATS)}, got {seat!r}")
        if path in seen:
            raise ValueError(f"namespace {path} is listed twice")
        seen.add(path)
        entry: dict = {"path": path, "seat": seat}
        if n.get("channel") is not None:
            ch = n.get("channel")
            if isinstance(ch, bool) or not isinstance(ch, int) or ch <= 0:
                raise ValueError(f"namespace {path}: channel must be a real channel, got {ch!r}")
            entry["channel"] = ch
        if n.get("book_uuid") is not None:
            try:
                entry["book_uuid"] = str(UUID(str(n["book_uuid"])))
            except (ValueError, TypeError):
                raise ValueError(f"namespace {path}: book_uuid is not a uuid") from None
        if n.get("ends_at") is not None:
            try:
                end = _utc(n["ends_at"], "ends_at")
            except ValueError as exc:
                raise ValueError(f"namespace {path}: {exc}") from None
            if after is not None and end <= _utc(after, "invited_at"):
                raise ValueError(f"namespace {path}: ends_at must be after invited_at")
            if end.microsecond:                          # rounded UP: a seat never ends earlier than granted
                end = end.replace(microsecond=0) + timedelta(seconds=1)
            entry["ends_at"] = _iso(end)
        out.append(entry)
    return out


def check_attach_handle(handle: Any) -> Optional[str]:
    """None, or a directory handle (`content.directory_identity` format: 8 lowercase Crockford base32)."""
    if handle is None or (isinstance(handle, str) and not handle.strip()):
        return None
    if not isinstance(handle, str) or not _HANDLE_RE.match(handle.strip()):
        raise ValueError("attach_handle is not a directory handle")
    return handle.strip()


def check_invite_kind(kind: Any, *, attach_handle: Optional[str], machine_of: Any, machine_kind: Any,
                      projects: list, books: list) -> tuple:
    """`(kind, machine_of | None, machine_kind | None)` checked together, else ValueError naming the rule. A machine
    invite names `machine_of` and nothing that binds a person; a person invite names no `machine_of`."""
    kind = "person" if kind is None else kind
    if kind not in INVITE_KINDS:
        raise ValueError(f"kind must be one of {list(INVITE_KINDS)}")
    mo = check_attach_handle(machine_of) if machine_of is not None else None
    if machine_of is not None and mo is None:
        raise ValueError("machine_of is not a directory handle")
    if kind == "person":
        if mo is not None or machine_kind is not None:
            raise ValueError("a person invite names no machine_of and no machine_kind (kind \"machine\" adds a "
                             "machine to a person)")
        return kind, None, None
    if mo is None:
        raise ValueError("a machine invite names the person it adds a machine to (machine_of)")
    if attach_handle:
        raise ValueError("a machine invite never binds a person (attach_handle); it adds a machine to machine_of")
    mk = "unclassified" if machine_kind is None else machine_kind
    if mk == "workstation":
        raise ValueError("an invite never asks for a workstation: only the custodian's tick at admit writes it "
                         "(ask for unclassified, or a headless cloud_vm or cloud_run)")
    if mk not in INVITE_MACHINE_KINDS:
        raise ValueError(f"machine_kind must be one of {list(INVITE_MACHINE_KINDS)}")
    if projects or books:
        raise ValueError("a machine invite grants namespaces only (no project or book grants)")
    return kind, mo, mk


def check_for_address(value: Any) -> Optional[str]:
    """None, or a full chain address in its one accepted spelling (prefix 42, checksum checked)."""
    from mnem_core.namespace_design import _is_address  # noqa: PLC0415
    if value is None:
        return None
    if not _is_address(value):
        raise ValueError("for_address is not a full chain address")
    return value


def inviter_name(value: Any) -> Optional[str]:
    """The name an invite for one address may SAY its asker has, or None (then nothing is said, never a guess): what the
    directory holds, when it is a name and reads as one. Nothing holding an email, a web address or a chain address (whole or cut
    in two), whatever characters it is written with, no line break, control or direction character. The person may have typed it
    themselves when they joined, so it is short. The two joiners are kept: names in Indic scripts are written with them."""
    name = value.strip() if isinstance(value, str) else ""
    plain = unicodedata.normalize("NFKC", name)
    if not name or max(len(name), len(plain)) > 60 or any(c in plain for c in "@/\\"):
        return None
    if any(len(w) >= 30 or (len(w) >= 20 and any(c.isdigit() for c in w)) or re.search(r"[^.]{2}\.[^.]{2}", w) for w in plain.split()):
        return None
    if not all(c.isprintable() or c in "\u200c\u200d" for c in name) or not any(c.isalnum() for c in name):
        return None
    return " ".join(name.split())


def _check_address_invite(for_address: Optional[str], *, kind: str, attach_handle: Optional[str], request_uuid: Any,
                          projects: list, books: list, namespaces: list, at: datetime, until: datetime) -> None:
    """The shape of an invite for one address (1.5.0), else ValueError. The same at build and on every read."""
    if for_address is None:
        return
    if kind != "person" or attach_handle:
        raise ValueError("an invite for one address (for_address) binds no person and adds no machine")
    if not isinstance(request_uuid, str) or not _PROJECT_ID_RE.match(request_uuid):
        raise ValueError("an invite for one address fulfils a request (request_uuid)")
    if projects or books or not namespaces:
        raise ValueError("an invite for one address grants namespaces only, at least one")
    if until > at + timedelta(days=ADDRESS_INVITE_MAX_DAYS):
        raise ValueError(f"an invite for one address expires at most {ADDRESS_INVITE_MAX_DAYS} days after invited_at")


def _check_auto_seat(doc: dict) -> None:
    """The shape of `auto_seat` (1.6.0), else ValueError. The same when it is added and on every read."""
    auto = doc.get("auto_seat")
    if not doc.get("for_address"):
        raise ValueError("auto_seat is only for an invite for one address")
    if not isinstance(auto, dict) or not {"by", "at", "declines"} <= set(auto) <= {"by", "at", "declines", "machine_kind"}:
        raise ValueError("auto_seat is {by, at, declines, machine_kind?}")
    if not isinstance(auto["by"], str) or not auto["by"]:
        raise ValueError("auto_seat.by says who approved it")
    _utc(auto["at"], "auto_seat.at")
    if type(auto["declines"]) is not int or auto["declines"] < 0:
        raise ValueError("auto_seat.declines is how many joins from the address had been declined at the approval")
    writes = any(n.get("seat") == "actant" for n in doc["grants"].get("namespaces") or ())
    if auto.get("machine_kind") != ("workstation" if writes else None) or ("machine_kind" in auto) != writes:
        raise ValueError("auto_seat.machine_kind is \"workstation\" when a namespace is read and write, else absent")


def with_auto_seat(doc: dict, *, by: str, now: str, workstation: bool, declines: int) -> dict:
    """The open invite for one address with the custodian's word that it needs no second approval (1.6.0). `declines`: how many
    joins from this address the custodian had declined when they approved. One more after that is a "no" to this approval."""
    if doc.get("state") != "open":
        raise ValueError("only an open invite takes auto_seat")
    out = {**doc, "auto_seat": {"by": by, "at": now, "declines": declines, **({"machine_kind": "workstation"} if workstation is True else {})}}
    _check_auto_seat(out)
    return out


def address_refusal(doc: dict, joiner: Any) -> Optional[str]:
    """None when `joiner` may use this invite as far as `for_address` goes, else why not. Compared by the chain's
    address KEY, never the text. An invite for no address in particular: None."""
    from mnem_core.directory_machine import address_key, is_key_address  # noqa: PLC0415
    wanted = doc.get("for_address")
    if wanted is None:
        return None
    if is_key_address(wanted) and is_key_address(joiner) and address_key(wanted) == address_key(joiner):
        return None
    return f"invite {doc.get('invite_id')} is for another address; only the address it was made for can join through it"


def attach_refusal(identity: Optional[dict], handle: str, *, joiner: Optional[str] = None) -> Optional[str]:
    """None when the person `handle` names (`identity`: their identity document, None when the directory does
    not know them) may have an invite's joiner bound to them, else why not. A person who is not active, or who
    already has an ACTIVE address other than `joiner`, conflicts: they are already in, and a further address of
    theirs is a machine they add themselves, never a second person's link."""
    if identity is None:
        return f"attach_handle {handle} names no one in the directory"
    status = identity.get("status", "active")
    if status != "active":
        return f"the person {handle} is {status} in the directory"
    others = [a for a in identity.get("addresses") or () if a.get("status") == "active" and a.get("address") != joiner]
    if others:
        return (f"the person {handle} already has an active address; an invite binds a person's first address, "
                f"and their further machines are added by their own request")
    return None


def build_invite(invite_id: str, *, genesis: str, deployment: str, first_name: Optional[str] = None,
                 last_name: Optional[str] = None, email: Optional[str] = None, invited_by: str,
                 invited_at: str, expires_at: str, projects: Iterable[dict] = (),
                 books: Iterable[dict] = (), namespaces: Iterable[dict] = (),
                 attach_handle: Optional[str] = None, kind: Optional[str] = None,
                 machine_of: Optional[str] = None, machine_kind: Optional[str] = None,
                 request_uuid: Optional[str] = None, cool_off_until: Optional[str] = None,
                 for_address: Optional[str] = None, invited_by_name: Optional[str] = None) -> dict:
    """A new, `open` invite yObj (1.5.0). Names and email are optional. Errors name the field, never a personal
    value. An `attach_handle` invite expires within 7 days; a requested machine invite (`request_uuid`) within 72
    hours, and only it may carry a cool-off (`cool_off_until`, between invited_at and expires_at). An invite for one
    address (`for_address`) fulfils a request, grants namespaces only and expires within 7 days; `invited_by_name` is the
    name the directory holds for its asker, which its joiner is shown (`inviter_name`; left out when it is not usable)."""
    from .directory_actant import normalize_email  # noqa: PLC0415

    check_invite_id(invite_id)
    if not _GENESIS_RE.match(genesis or ""):
        raise ValueError("genesis must be 0x + 64 lowercase hex")
    if not deployment:
        raise ValueError("deployment is required")
    if not invited_by:
        raise ValueError("invited_by is required")
    at, until = _utc(invited_at, "invited_at"), _utc(expires_at, "expires_at")
    if until <= at:
        raise ValueError("expires_at must be after invited_at")
    if until > at + timedelta(days=MAX_INVITE_DAYS, hours=1):     # an hour of slack for the intake's own clock
        raise ValueError(f"expires_at is more than {MAX_INVITE_DAYS} days after invited_at")
    if attach_handle and until > at + timedelta(days=ATTACH_INVITE_MAX_DAYS):    # exactly 7 days, no slack (Q5)
        raise ValueError(f"an invite that binds a person (attach_handle) expires at most {ATTACH_INVITE_MAX_DAYS} "
                         f"days after invited_at")
    if request_uuid is not None:
        if not isinstance(request_uuid, str) or not _PROJECT_ID_RE.match(request_uuid):
            raise ValueError("request_uuid is not a request id")
        if kind != "machine" and for_address is None:
            raise ValueError("only a machine invite, or one for an address, fulfils a request (request_uuid)")
        if for_address is None and until > at + timedelta(hours=REQUESTED_INVITE_MAX_HOURS):
            raise ValueError(f"a requested machine invite expires at most {REQUESTED_INVITE_MAX_HOURS} hours after "
                             f"invited_at")
    cool = None
    if cool_off_until is not None:
        if request_uuid is None or for_address is not None:
            raise ValueError("only a requested machine invite carries a cool-off")
        c = _utc(cool_off_until, "cool_off_until")
        if not at <= c < until:
            raise ValueError("cool_off_until falls between invited_at and expires_at")
        cool = _iso(c)
    invited_at, expires_at = _iso(at), _iso(until)
    first = _name(first_name, "first_name", required=False)
    last = _name(last_name, "last_name", required=False)
    projects, books = check_projects(projects), check_books(books)
    handle = check_attach_handle(attach_handle)
    kind, machine_of, machine_kind = check_invite_kind(kind, attach_handle=handle, machine_of=machine_of,
                                                       machine_kind=machine_kind, projects=projects, books=books)
    mail = None
    if email is not None and str(email).strip():
        try:
            normalize_email(email)
        except Exception:  # noqa: BLE001
            raise ValueError("email is not a single address") from None
        mail = str(email).strip()
    label = (f"Invite for {first}" if first else
             f"Invite for a machine of {machine_of}" if machine_of else f"Invite {invite_id}")
    doc = {
        "ytype": INVITE_YTYPE, "ytype_label": "Invite", "name": f"invite-{invite_id}",
        "label": label, "description": f"pre-approved invite {invite_id} on {deployment}",
        "uuid": invite_uuid(genesis, invite_id), "graph": [],
        "invite_id": invite_id, "state": "open", "genesis": genesis, "deployment": deployment,
        "invited_by": invited_by, "invited_at": invited_at, "expires_at": expires_at,
        "grants": {"projects": projects, "books": books},
        "kind": kind,
    }
    ns = check_namespaces(namespaces, after=invited_at)
    for_address = check_for_address(for_address)
    _check_address_invite(for_address, kind=kind, attach_handle=handle, request_uuid=request_uuid, projects=projects,
                          books=books, namespaces=ns, at=at, until=until)
    if ns:                                   # absent when none: an invite without namespaces reads as before
        doc["grants"]["namespaces"] = ns
    if handle:
        doc["attach_handle"] = handle
    if for_address:
        doc["for_address"] = for_address
        if inviter_name(invited_by_name):
            doc["invited_by_name"] = inviter_name(invited_by_name)
    if machine_of:
        doc["machine_of"], doc["machine_kind"] = machine_of, machine_kind
    if request_uuid is not None:
        doc["request_uuid"] = request_uuid
    if cool:
        doc["cool_off_until"] = cool
    if first:
        doc["first_name"] = first
    if last:
        doc["last_name"] = last
    if mail:
        doc["email"] = mail
    return doc


def invite_bytes(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def read_invite(raw: bytes, *, invite_id: str) -> Optional[dict]:
    """The invite for `invite_id` from its stored bytes, or None when they are not a well-formed invite for
    THAT id (a misfiled or tampered leaf is ignored, never trusted)."""
    try:
        doc = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(doc, dict) or doc.get("ytype") != INVITE_YTYPE or doc.get("invite_id") != invite_id:
        return None
    if doc.get("state") not in INVITE_STATES or not isinstance(doc.get("grants"), dict):
        return None
    if not all(isinstance(doc.get(k), str) and doc[k] for k in ("invited_by", "genesis", "deployment")):
        return None
    if doc.get("first_name") is not None and not (isinstance(doc["first_name"], str) and doc["first_name"]):
        return None
    try:
        at, until = _utc(doc.get("invited_at"), "invited_at"), _utc(doc.get("expires_at"), "expires_at")
        projects = check_projects(doc["grants"].get("projects") or ())
        books = check_books(doc["grants"].get("books") or ())
        namespaces = check_namespaces(doc["grants"].get("namespaces") or ())
        handle = check_attach_handle(doc.get("attach_handle"))
        # a 1.1.0 invite has no `kind`: it is a person invite
        check_invite_kind(doc.get("kind"), attach_handle=handle, machine_of=doc.get("machine_of"),
                          machine_kind=doc.get("machine_kind"), projects=projects, books=books)
        if "for_address" in doc:
            if doc["for_address"] is None:
                return None
            _check_address_invite(check_for_address(doc["for_address"]), kind=doc.get("kind") or "person",
                                  attach_handle=handle, request_uuid=doc.get("request_uuid"), projects=projects,
                                  books=books, namespaces=namespaces, at=at, until=until)
        if "auto_seat" in doc:
            _check_auto_seat(doc)
        if "for_address" not in doc and doc.get("request_uuid") is not None and doc.get("kind") != "machine":
            return None         # only a machine's or one address's invite answers a request: this one lost whom it is for
    except ValueError:
        return None
    return doc


def invite_kind(doc: dict) -> str:
    """`person` or `machine`, as READ (a 1.1.0 invite, with no `kind`, is a person invite)."""
    return "machine" if doc.get("kind") == "machine" and doc.get("machine_of") else "person"


def status_of(doc: dict, now: str) -> str:
    """`open` | `used` | `revoked` | `expired` (an open invite past its expiry)."""
    state = doc.get("state")
    if state == "open":
        try:
            if _utc(doc.get("expires_at"), "expires_at") <= _utc(now, "now"):
                return "expired"
        except ValueError:
            return "expired"                       # cannot tell when it ends → it has ended (fail closed)
    return state


def prefill_of(doc: dict) -> Optional[dict]:
    """The invite's names and email in the shape the seat's prefill takes (`content.invite_prefill`), or None when
    the invite carries no name (1.2.0): the seat then records what it records without a prefill."""
    if not doc.get("first_name"):
        return None
    out = {"invite_id": doc["invite_id"], "first_name": doc["first_name"], "issued_by": doc["invited_by"],
           "issued_at": doc["invited_at"]}
    for k in ("last_name", "email"):
        if doc.get(k):
            out[k] = doc[k]
    return out


def grants_summary(doc: dict) -> list:
    """What the invite grants, one line each, for the approval card and Packet 2 — no personal values."""
    g = doc.get("grants") or {}
    out = [{"kind": "project", "project_id": p["project_id"], "role": p["role"]} for p in g.get("projects") or ()]
    out += [{"kind": "book", "book_uuid": b["book_uuid"], "channel": b["channel"], "access": b["access"],
             **({"label": b["label"]} if b.get("label") else {})} for b in g.get("books") or ()]
    out += [{"kind": "namespace", "path": n["path"], "seat": n["seat"],
             **({"channel": n["channel"]} if n.get("channel") else {}),
             **({"ends_at": n["ends_at"]} if n.get("ends_at") else {})} for n in g.get("namespaces") or ()]
    return out


def mark_used(doc: dict, *, address: str, handle: Optional[str], applied: list, now: str) -> dict:
    out = {**doc, "state": "used", "address": address, "used_at": now, "applied": list(applied)}
    if handle:
        out["handle"] = handle
    return out


def with_confirmation(doc: dict, confirmation: dict) -> dict:
    """The open machine invite with the asking machine's `confirm_machine` stored (1.3.0), for the seat to check
    (`content.machine_confirm.confirmation_refusal`). Only an open machine invite takes one."""
    if doc.get("state") != "open" or invite_kind(doc) != "machine":
        raise ValueError("only an open machine invite takes a confirmation")
    keys = ("invite_id", "address", "confirmer", "signature")
    if not isinstance(confirmation, dict) or set(confirmation) != set(keys):
        raise ValueError(f"a confirmation is exactly {list(keys)}")
    if confirmation["invite_id"] != doc.get("invite_id"):
        raise ValueError("the confirmation is for another invite")
    return {**doc, "confirmation": {k: confirmation[k] for k in keys}}


def mark_revoked(doc: dict, *, by: str, now: str) -> dict:
    if doc.get("state") == "used":
        raise ValueError("this invite was already used; revoke the person's access instead")
    return {**doc, "state": "revoked", "revoked_at": now, "revoked_by": by}


def public_view(doc: dict, now: str) -> dict:
    """The invite as the custodian's console lists it: names and email included (the console is the
    custodian's own surface), status computed, its kind, and the person it binds (`attach_handle`) or adds a machine
    to (`machine_of`), which the joiner's preview never shows."""
    keys = ("invite_id", "first_name", "last_name", "email", "invited_by", "invited_at", "expires_at",
            "attach_handle", "for_address", "auto_seat", "machine_of", "machine_kind", "request_uuid", "cool_off_until",
            "address", "handle", "used_at", "revoked_at", "applied")
    view = {k: doc[k] for k in keys if doc.get(k) is not None}
    view["kind"] = invite_kind(doc)
    view["status"] = status_of(doc, now)
    view["grants"] = grants_summary(doc)
    return view


# ---- what the JOINER may see before they deposit (A1 of the OAR room-layer plan) ----------------------------
#
# The joiner's Reading Room asks the intake "what does this invite bring?" before the deposit. The intake is
# keyless and cannot open the directory book, so the custodian's side publishes this preview to it when the
# invite is made, and withdraws it when the invite is revoked. It carries ONLY what the invite grants, in the
# words the joiner needs: each project with its role, each book's label, channel and access, each namespace's path
# and seat. Never an email, an address of who invited, a book or project uuid, the directory handle it binds, or
# anything else from the directory. One name, on one kind only: an invite for ONE ADDRESS says who asked for it
# (`invited_by_name`: the name the directory held when the custodian approved), when the directory has one.

MAX_PREVIEW_GRANTS = 64
# control characters and bidi overrides: a label is shown to the joiner as it is, so it must read as it is
_UNSAFE_LABEL = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def joiner_preview(doc: dict, now: str) -> Optional[dict]:
    """What an OPEN, unexpired invite brings, for the joiner: `{invite_id, expires_at, projects: [{project_id,
    role}], books: [{label, channel, access}], namespaces?: [{path, seat}]}` (`namespaces` only when the invite
    names any). None for a used, revoked or expired invite (it brings nothing)."""
    if status_of(doc, now) != "open":
        return None
    g = doc.get("grants") or {}
    preview = {
        "invite_id": doc["invite_id"], "expires_at": doc["expires_at"],
        "projects": [{"project_id": p["project_id"], "role": p["role"]} for p in g.get("projects") or ()],
        "books": [{"label": b.get("label") or f"the book on channel {int(b['channel'])}",
                   "channel": int(b["channel"]), "access": b["access"]} for b in g.get("books") or ()]}
    if g.get("namespaces"):
        preview["namespaces"] = [{"path": n["path"], "seat": n["seat"]} for n in g["namespaces"]]
    if doc.get("for_address"):               # the joiner's room says "not for this identity" before they deposit
        preview["for_address"] = doc["for_address"]
        if doc.get("invited_by_name"):
            preview["invited_by_name"] = doc["invited_by_name"]
    return check_joiner_preview(preview)


def check_joiner_preview(obj: Any) -> dict:
    """A joiner preview REBUILT from `obj` with exactly its allowed fields (anything else is dropped, never
    passed on), each checked: the intake stores only what this returns. Raises ValueError naming the field,
    never echoing a value."""
    from .whoami import WHOAMI_ROLES  # noqa: PLC0415

    if not isinstance(obj, dict):
        raise ValueError("a preview is an object")
    invite_id = check_invite_id(obj.get("invite_id"))
    expires_at = _iso(_utc(obj.get("expires_at"), "expires_at"))
    raw_projects, raw_books = obj.get("projects") or [], obj.get("books") or []
    raw_ns = obj.get("namespaces") or []
    if (not isinstance(raw_projects, list) or not isinstance(raw_books, list) or not isinstance(raw_ns, list)
            or len(raw_projects) + len(raw_books) + len(raw_ns) > MAX_PREVIEW_GRANTS):
        raise ValueError(f"projects, books and namespaces are lists of at most {MAX_PREVIEW_GRANTS} grants")
    projects, books, seen = [], [], set()
    for p in raw_projects:
        pid = p.get("project_id") if isinstance(p, dict) else None
        if not isinstance(pid, str) or not _PROJECT_ID_RE.match(pid) or pid in seen:
            raise ValueError("a project in the preview names no usable project_id")
        seen.add(pid)
        if p.get("role") not in WHOAMI_ROLES:
            raise ValueError(f"project {pid}: role is not one of {list(WHOAMI_ROLES)}")
        projects.append({"project_id": pid, "role": p["role"]})
    for b in raw_books:
        if not isinstance(b, dict):
            raise ValueError("a book in the preview is an object {label, channel, access}")
        ch = b.get("channel")
        if isinstance(ch, bool) or not isinstance(ch, int) or ch <= 0:
            raise ValueError("a book in the preview names no real channel")
        if b.get("access") not in BOOK_ACCESS:
            raise ValueError(f"book on channel {ch}: access must be one of {list(BOOK_ACCESS)}")
        label = _name(b.get("label"), "book label", required=True)
        if _UNSAFE_LABEL.search(label):
            raise ValueError(f"book on channel {ch}: the label holds a control or direction character")
        books.append({"label": label, "channel": ch, "access": b["access"]})
    namespaces, seen_ns = [], set()
    for n in raw_ns:
        if not isinstance(n, dict):
            raise ValueError("a namespace in the preview is an object {path, seat}")
        path = check_namespace_path(n.get("path"))
        if path in seen_ns:
            raise ValueError(f"namespace {path} is listed twice in the preview")
        seen_ns.add(path)
        if n.get("seat") not in NAMESPACE_SEATS:
            raise ValueError(f"namespace {path}: seat must be one of {list(NAMESPACE_SEATS)}")
        namespaces.append({"path": path, "seat": n["seat"]})
    out = {"invite_id": invite_id, "expires_at": expires_at, "projects": projects, "books": books}
    if namespaces:
        out["namespaces"] = namespaces
    if obj.get("for_address") is not None:
        out["for_address"] = check_for_address(obj["for_address"])
        if inviter_name(obj.get("invited_by_name")):        # only beside an address: no other invite says who made it
            out["invited_by_name"] = inviter_name(obj["invited_by_name"])
    return out


__all__ = ["INVITE_YTYPE", "INVITE_LOCAL_TYPE", "INVITE_STATES", "INVITE_KINDS", "INVITE_MACHINE_KINDS",
           "check_invite_kind", "invite_kind", "BOOK_ACCESS", "ACCESS_TIER", "NAMESPACE_SEATS",
           "SEAT_TIER", "check_namespace_path", "check_namespaces", "check_attach_handle", "attach_refusal",
           "check_for_address", "address_refusal", "with_auto_seat", "inviter_name", "ADDRESS_INVITE_MAX_DAYS",
           "invite_path",
           "invite_uuid", "build_invite", "invite_bytes", "read_invite", "status_of", "prefill_of",
           "grants_summary", "mark_used", "mark_revoked", "with_confirmation", "public_view", "check_projects", "check_books",
           "joiner_preview", "check_joiner_preview", "MAX_PREVIEW_GRANTS"]
