"""The restore request (Packet R): an operator who kept only their words asks for their keyring back.

docs/intake-restore-lane-plan.md. The operator signs, with the sr25519 key their recovery words give, a claim that
binds the archive, its chain, their address, the time and a one-use nonce:

    mnem-restore:<deployment>:<genesis>:<address>:<created_at>:<nonce>

and deposits it at the public intake (`POST /restore/<deployment>`). The custodian's processor answers with a
re-issued Packet 2 (`content.joinpackets.build_join_response`), every book key sealed to the enc key ON RECORD
for the address. The request carries NO enc key: nothing the requester says decides where a key is sealed.

Binding the deployment and the genesis stops a request made for one archive being replayed at another; the
time and the nonce stop it being replayed at the same one (the intake claims each nonce once, and both sides
refuse a request outside the window).

Like `joinpackets`, this module is stdlib-only, so the keyless intake and the offline tests import it without
substrate. `verify(address, msg, sig_hex) -> bool` is injected (sr25519 live, ed25519 in tests).
"""
from __future__ import annotations

import calendar
import re
import time
from typing import Callable, Optional
from uuid import UUID, uuid5

RESTORE_REQUEST_KIND = "restore_request"
_RESTORE_UUID_NAMESPACE = UUID("9a4b5c6d-7e8f-4a91-b2a3-4d5e6f708192")

#: The intake's poll lifecycle for a restore (mirrors JOIN_REQUEST_STATUSES).
RESTORE_REQUEST_STATUSES = ("pending", "accepted", "rejected")

#: A request older than this (by the receiver's clock) is refused; so is one dated further ahead than
#: RESTORE_MAX_SKEW_SECONDS (a client clock a little fast is normal, one far ahead is a stockpiled request).
RESTORE_WINDOW_SECONDS = 10 * 60
RESTORE_MAX_SKEW_SECONDS = 2 * 60

#: The exact fields a deposit may carry. Anything else is refused at the door (closed shape).
RESTORE_FIELDS = ("address", "genesis", "created_at", "nonce", "signature")

_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9]{1,128}$")
_GENESIS_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SIG_RE = re.compile(r"^(0x)?[0-9a-fA-F]{2,512}$")
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def restore_claim_msg(deployment: str, genesis: str, address: str, created_at: str, nonce: str) -> bytes:
    """The bytes the operator's sr25519 key signs. Every field is in it, so a stored request cannot be edited
    on the public intake without breaking the signature."""
    return f"mnem-restore:{deployment}:{genesis}:{address}:{created_at}:{nonce}".encode("utf-8")


def restore_uuid(deployment: str, address: str, nonce: str) -> str:
    """Deterministic in (deployment, address, nonce): a re-drain of the same request lands on the same leaf,
    and a replayed request (same nonce) can never be a second one."""
    return str(uuid5(_RESTORE_UUID_NAMESPACE, f"restore:{deployment}:{address}:{nonce}"))


def parse_ts(value: str) -> Optional[int]:
    """`YYYY-MM-DDTHH:MM:SSZ` → epoch seconds, or None for anything else (one spelling, so the signed bytes
    and the parsed time cannot disagree)."""
    try:
        return calendar.timegm(time.strptime(value, _TS_FORMAT))
    except (TypeError, ValueError):
        return None


def iso(ts: int) -> str:
    return time.strftime(_TS_FORMAT, time.gmtime(ts))


def restore_window_refusal(created_at: str, *, now: int) -> Optional[str]:
    """Why `created_at` is outside the window at `now` (epoch seconds), or None when it is inside."""
    t = parse_ts(created_at)
    if t is None:
        return "created_at must be YYYY-MM-DDTHH:MM:SSZ"
    if t > now + RESTORE_MAX_SKEW_SECONDS:
        return "created_at is in the future — check this machine's clock"
    if now - t > RESTORE_WINDOW_SECONDS:
        return "created_at is too old — sign a fresh request"
    return None


def build_restore_request(deployment: str, packet: dict, *, received_at: str) -> dict:
    """Rebuild a deposited restore server-side — never store a client-shaped dict verbatim. Closed field set,
    shapes checked, uuid derived, `status` forced to pending, `received_at` stamped by the receiver. Raises
    ValueError naming the first problem (never echoing a value)."""
    if not isinstance(packet, dict):
        raise ValueError("a restore request is a JSON object")
    extra = sorted(set(packet) - set(RESTORE_FIELDS))
    if extra:
        raise ValueError(f"unexpected field(s): {', '.join(extra)}")
    for field in RESTORE_FIELDS:
        if not isinstance(packet.get(field), str) or not packet[field]:
            raise ValueError(f"{field} is required")
    if not _ADDRESS_RE.match(packet["address"]):
        raise ValueError("address is not an address")
    if not _GENESIS_RE.match(packet["genesis"]):
        raise ValueError("genesis must be 0x and 64 hex digits")
    if parse_ts(packet["created_at"]) is None:
        raise ValueError("created_at must be YYYY-MM-DDTHH:MM:SSZ")
    if not _NONCE_RE.match(packet["nonce"]):
        raise ValueError("nonce must be 16 to 64 characters of A-Z a-z 0-9 _ -")
    if not _SIG_RE.match(packet["signature"]):
        raise ValueError("signature must be hex")
    if parse_ts(received_at) is None:
        raise ValueError("received_at must be YYYY-MM-DDTHH:MM:SSZ")
    return {
        "kind": RESTORE_REQUEST_KIND,
        "uuid": restore_uuid(deployment, packet["address"], packet["nonce"]),
        "deployment": deployment,
        "address": packet["address"],
        "genesis": packet["genesis"],
        "created_at": packet["created_at"],
        "nonce": packet["nonce"],
        "signature": packet["signature"],
        "received_at": received_at,
        "status": "pending",
    }


def verify_restore_request(req: dict, *, verify: Callable[[str, bytes, str], bool]) -> bool:
    """True iff the signature checks out under the request's own address over every bound field. A verifier
    that raises counts as a failure."""
    try:
        msg = restore_claim_msg(req["deployment"], req["genesis"], req["address"], req["created_at"],
                                req["nonce"])
        return bool(verify(req["address"], msg, req["signature"]))
    except Exception:  # noqa: BLE001 — a malformed request or a verifier error is a refusal, not a crash
        return False
