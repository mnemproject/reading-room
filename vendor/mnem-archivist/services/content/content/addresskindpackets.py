"""The address-kind ask: a seated address asks the custodian what a few addresses ARE (person, machine, agent...).

docs/directory.md, "Asking from outside the custodian". The Reading Room (or any client holding an address) cannot
read the directory databook: it is sealed to the custodian. So it signs an ask, with the key of the address it holds,
and deposits it at the public intake (`POST /address-kind/<deployment>`); the custodian's loop answers it through the
toolbox's read-only `directory_address_kind`, scoped so that no signer can enumerate the directory, and posts the
answer back for the asker to poll. Nothing about the directory is in the ask or in the intake.

The asker signs, with its sr25519 key:

    mnem-address-kind:<deployment>:<genesis>:<asker>:<created_at>:<nonce>:<digest>

`digest` is the sha256 (hex) of the asked addresses, de-duplicated, sorted and joined with newlines, so the list cannot
be swapped on the public intake without breaking the signature. Binding the deployment and genesis stops an ask made
for one archive being replayed at another; the time and the one-use nonce stop it being replayed at the same one.

Like `restorepackets` this module is stdlib-only, so the keyless intake and the offline tests import it without
substrate. `verify(address, msg, sig_hex) -> bool` is injected."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

from .restorepackets import (RESTORE_MAX_SKEW_SECONDS, RESTORE_WINDOW_SECONDS, iso,  # noqa: F401 — re-exported
                             parse_ts)

ADDRESS_KIND_REQUEST_KIND = "address_kind_request"
_UUID_NAMESPACE = UUID("3c1d7a52-8e0b-4f6a-9d44-5b2e61f0a7c9")

#: the most addresses one ask names (the toolbox tool's own batch cap)
MAX_ADDRESSES = 200
#: the answer's kinds: exactly the toolbox tool's, never anything richer
KINDS = ("person", "machine", "agent", "department_machine", "unknown", "conflict")
#: the answer's statuses: the tool's, plus `conflict` and `unknown`
STATUSES = ("active", "pending", "revoked", "rotated", "retired", "conflict", "unknown")

#: a request older than this (by the receiver's clock) is refused; the same window as a restore
WINDOW_SECONDS = RESTORE_WINDOW_SECONDS
MAX_SKEW_SECONDS = RESTORE_MAX_SKEW_SECONDS
#: asks per asker per window: past it the intake answers 429 and the custodian answers `rate_limited`
RATE_LIMIT = 30
RATE_WINDOW_SECONDS = 60

#: the exact fields a deposit may carry (closed shape; the deployment is the URL's, and signed)
FIELDS = ("asker", "genesis", "created_at", "nonce", "addresses", "signature")

#: the fixed words a refusal carries (never a value, never the directory's reason)
REFUSALS = {
    "bad_request": "this ask is malformed, outside its time window, or not signed by its asker",
    "not_active": "the asking address is not an active identity here",
    "rate_limited": "too many asks from this address: ask again in a minute",
    "unavailable": "the custodian cannot answer this ask now: cannot tell",
    "too_old": "this ask is too old: sign a fresh one",
}

_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_ADDRESS_RE = re.compile(r"^(0x[0-9a-fA-F]{64}|[A-Za-z0-9]{1,128})$")
_GENESIS_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SIG_RE = re.compile(r"^(0x)?[0-9a-fA-F]{2,512}$")


def addresses_digest(addresses: list) -> str:
    """The sha256 (hex) of the de-duplicated, sorted addresses joined with newlines: what the signature binds."""
    return hashlib.sha256("\n".join(sorted(set(addresses))).encode("utf-8")).hexdigest()


def claim_msg(deployment: str, genesis: str, asker: str, created_at: str, nonce: str, addresses: list) -> bytes:
    """The bytes the asker's sr25519 key signs."""
    return (f"mnem-address-kind:{deployment}:{genesis}:{asker}:{created_at}:{nonce}:"
            f"{addresses_digest(addresses)}").encode("utf-8")


def request_uuid(deployment: str, asker: str, nonce: str) -> str:
    """Deterministic in (deployment, asker, nonce): a replayed nonce is the same request, never a second one."""
    return str(uuid5(_UUID_NAMESPACE, f"address-kind:{deployment}:{asker}:{nonce}"))


def window_refusal(created_at: str, *, now: int) -> Optional[str]:
    """Why `created_at` is outside the window at `now` (epoch seconds), or None when it is inside."""
    t = parse_ts(created_at)
    if t is None:
        return "created_at must be YYYY-MM-DDTHH:MM:SSZ"
    if t > now + MAX_SKEW_SECONDS:
        return "created_at is in the future — check this machine's clock"
    if now - t > WINDOW_SECONDS:
        return "created_at is too old — sign a fresh request"
    return None


def build_request(deployment: str, packet: Any, *, received_at: str) -> dict:
    """Rebuild a deposited ask server-side (never store a client-shaped dict verbatim): closed field set, shapes
    checked, uuid derived, `status` forced to pending, `received_at` stamped by the receiver. Raises ValueError
    naming the first problem (never echoing a value)."""
    if not isinstance(packet, dict):
        raise ValueError("an address-kind ask is a JSON object")
    extra = sorted(set(packet) - set(FIELDS))
    if extra:
        raise ValueError(f"unexpected field(s): {', '.join(extra)}")
    for field in FIELDS:
        if field not in packet:
            raise ValueError(f"{field} is required")
    for field in ("asker", "genesis", "created_at", "nonce", "signature"):
        if not isinstance(packet[field], str) or not packet[field]:
            raise ValueError(f"{field} is required")
    if not _ADDRESS_RE.fullmatch(packet["asker"]):
        raise ValueError("asker is not an address")
    if not _GENESIS_RE.fullmatch(packet["genesis"]):
        raise ValueError("genesis must be 0x and 64 hex digits")
    if parse_ts(packet["created_at"]) is None:
        raise ValueError("created_at must be YYYY-MM-DDTHH:MM:SSZ")
    if not _NONCE_RE.fullmatch(packet["nonce"]):
        raise ValueError("nonce must be 16 to 64 characters of A-Z a-z 0-9 _ -")
    if not _SIG_RE.fullmatch(packet["signature"]):
        raise ValueError("signature must be hex")
    addresses = packet["addresses"]
    if not isinstance(addresses, list) or not addresses or not all(isinstance(a, str) for a in addresses):
        raise ValueError("addresses must be a non-empty list of strings")
    addresses = list(dict.fromkeys(addresses))
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"at most {MAX_ADDRESSES} addresses per ask")
    if not all(_ADDRESS_RE.fullmatch(a) for a in addresses):
        raise ValueError("addresses must be addresses")
    if parse_ts(received_at) is None:
        raise ValueError("received_at must be YYYY-MM-DDTHH:MM:SSZ")
    return {
        "kind": ADDRESS_KIND_REQUEST_KIND,
        "uuid": request_uuid(deployment, packet["asker"], packet["nonce"]),
        "deployment": deployment,
        "asker": packet["asker"],
        "genesis": packet["genesis"],
        "created_at": packet["created_at"],
        "nonce": packet["nonce"],
        "addresses": addresses,
        "signature": packet["signature"],
        "received_at": received_at,
        "status": "pending",
    }


def verify_request(req: dict, *, verify: Callable[[str, bytes, str], bool]) -> bool:
    """True iff the signature checks out under the ask's own asker address over every bound field. A verifier
    that raises counts as a failure."""
    try:
        msg = claim_msg(req["deployment"], req["genesis"], req["asker"], req["created_at"], req["nonce"],
                        req["addresses"])
        return bool(verify(req["asker"], msg, req["signature"]))
    except Exception:  # noqa: BLE001 — a malformed ask or a verifier error is a refusal, not a crash
        return False


#: the kinds whose answer may carry a `slug` and a `nickname` (a person or a machine; never an agent, a conflict, an
#: unknown): the room gets labels only for the addresses it shares a seat with (docs/actants-and-invites-design.md §3)
LABELLED_KINDS = ("person", "machine")

def clean_slug(value: Any) -> Optional[str]:
    """The person's slug, by mnem-core's own rule (`valid_slug`, the one `identity_admin` writes with), else None."""
    from mnem_core.directory_identity import valid_slug  # noqa: PLC0415
    return value if valid_slug(value) else None


def clean_nickname(value: Any) -> Optional[str]:
    """A machine's nickname by the §3 rule of docs/actants-and-invites-design.md: the ONE validator
    (`content.nickname`, mnem-core's). Anything that is not already a nickname exactly as written is dropped, never
    repaired: an old free-text `device` label (an email, a phone number, a full name) must not reach a co-seated
    peer."""
    from content.nickname import NicknameError, check_nickname  # noqa: PLC0415

    if not isinstance(value, str):
        return None
    try:
        return value if check_nickname(value) == value else None
    except NicknameError:
        return None


def build_answer(request_uuid_: str, deployment: str, *, results: Optional[dict] = None, refusal: Optional[str] = None,
                 created_at: str) -> dict:
    """The answer the custodian posts: `{uuid, deployment, status: "answered", results: {address: {kind, status}}}` or
    `{uuid, deployment, status: "refused", reason}` with a fixed reason word. ONLY `kind` and `status` of each
    result are kept, whatever `results` carried, plus, for an ACTIVE person or machine, a `slug` and a `nickname` when they
    pass `clean_slug` / `clean_nickname`: nothing else of the directory can leave through this function."""
    if refusal is not None:
        return {"uuid": request_uuid_, "deployment": deployment, "status": "refused",
                "reason": REFUSALS.get(refusal, REFUSALS["unavailable"]), "reason_code": refusal,
                "created_at": created_at}
    clean = {}
    for address, answer in (results or {}).items():
        kind = answer.get("kind") if isinstance(answer, dict) else None
        status = answer.get("status") if isinstance(answer, dict) else None
        if kind not in KINDS:
            kind, status = "unknown", "unknown"
        clean[address] = {"kind": kind, "status": status if status in STATUSES else "unknown"}
        if kind in LABELLED_KINDS and clean[address]["status"] == "active" and isinstance(answer, dict):
            for field, check in (("slug", clean_slug), ("nickname", clean_nickname)):
                value = check(answer.get(field))
                if value is not None:
                    clean[address][field] = value
    return {"uuid": request_uuid_, "deployment": deployment, "status": "answered", "results": clean,
            "created_at": created_at}


class RateLimiter:
    """At most `limit` asks per `window` seconds per asker, in this process. A seam for the intake (which is
    stateless across instances, so this is a soft first wall) and for the custodian's drain."""

    def __init__(self, limit: int = RATE_LIMIT, window: int = RATE_WINDOW_SECONDS) -> None:
        self._limit, self._window = limit, window
        self._seen: dict = {}

    def allow(self, key: str, now: float) -> bool:
        recent = [t for t in self._seen.get(key, []) if now - t < self._window]
        if len(recent) >= self._limit:
            self._seen[key] = recent
            return False
        recent.append(now)
        self._seen[key] = recent
        if len(self._seen) > 10000:                       # bounded: drop askers with nothing recent
            self._seen = {k: v for k, v in self._seen.items() if v and now - v[-1] < self._window}
        return True
