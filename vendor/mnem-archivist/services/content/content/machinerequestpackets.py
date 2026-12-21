"""The machine-requests ask: a seated person's machine asks the custodian "which machines are waiting to join as me?"

docs/design/admit-this-address.md §3 (the machine-requests lane). It copies the address-kind lane
(`addresskindpackets`): the Reading Room cannot read the directory (sealed to the custodian) and must never hold the
custodian token, so it signs an ask with the key of the address it holds, deposits it at the public intake
(`POST /machine-requests/<deployment>`), and polls for the custodian's answer. This module is the intake's half: the
ask's shape, its signature, the refusal words and the CLOSED shape of the answer. The custodian-side answerer that
fills the answer is a separate step (VA2).

The asker signs, with its sr25519 key:

    mnem-machine-requests:<deployment>:<genesis>:<asker>:<created_at>:<nonce>

There is no parameter naming a person or an invite: the answer is about the asker's OWN person and nothing else, so
there is nothing to enumerate. The answer is signed by the custodian and sealed to the asker's verified `enc_key`
(design §3.3a, 1); the intake stores and relays an opaque envelope, and `build_answer` is the only way anything leaves
the respond route: `{uuid, deployment, status, sealed, signature, signer, created_at}` or a refusal with a fixed code.

Stdlib-only, like `addresskindpackets`, so the keyless intake and the offline tests import it without substrate.
`verify(address, msg, sig_hex) -> bool` is injected."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

from .addresskindpackets import RateLimiter  # noqa: F401 — re-exported: the same per-asker wall
from .restorepackets import (RESTORE_MAX_SKEW_SECONDS, RESTORE_WINDOW_SECONDS, iso,  # noqa: F401 — re-exported
                             parse_ts)

MACHINE_REQUEST_KIND = "machine_request"
_UUID_NAMESPACE = UUID("7e4b2c90-1d35-4a8f-b6e1-0c9a53d2f478")

#: the same window as a restore and an address-kind ask
WINDOW_SECONDS = RESTORE_WINDOW_SECONDS
MAX_SKEW_SECONDS = RESTORE_MAX_SKEW_SECONDS
#: asks per asker per window (design §3.5): past it the intake answers 429 and the custodian answers `rate_limited`
RATE_LIMIT = 12
RATE_WINDOW_SECONDS = 60
#: the intake's nonce-claim prefix: distinct from the address-kind lane's `ak-`, so one nonce is one ask per lane
NONCE_PREFIX = "mr-"
#: the largest sealed envelope the respond route stores (20 rows of a few hundred bytes, sealed, with headroom)
MAX_SEALED_CHARS = 128 * 1024

#: the most asks of this lane the intake holds unanswered per deployment (a bound on fresh-key floods; past it: 503)
MAX_PENDING_ASKS = 500

#: the exact fields a deposit may carry (closed shape; the deployment is the URL's, and signed)
FIELDS = ("asker", "genesis", "created_at", "nonce", "signature")

#: the fixed words a refusal carries (never a value, never the directory's reason; design §3.2)
REFUSALS = {
    "bad_request": "this ask is malformed, outside its time window, or not signed by its asker",
    "not_active": "the asking address is not an active identity here",
    "not_interactive": "the asking address is not an interactive workstation of its person",
    "rate_limited": "too many asks from this address: ask again in a minute",
    "unavailable": "the custodian cannot answer this ask now: cannot tell",
    "too_old": "this ask is too old: sign a fresh one",
}
# said at the door (503), never a poll status and never a custodian's refusal code: the inbox holds as many asks as it
# will, and the earlier ones are KEPT (a new asker is turned away rather than an old one evicted)
INBOX_FULL = "this inbox is holding as many machine requests as it will: try again later"
STATUSES = ("answered", "refused")

_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_ADDRESS_RE = re.compile(r"^(0x[0-9a-fA-F]{64}|[A-Za-z0-9]{1,128})$")
_GENESIS_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SIG_RE = re.compile(r"^(0x)?[0-9a-fA-F]{2,512}$")
#: an opaque sealed envelope: printable, no whitespace games, no markup; the intake never opens it
_SEALED_RE = re.compile(r"^[A-Za-z0-9+/=_:.\-]{1,%d}$" % MAX_SEALED_CHARS)


def asker_key(address: str) -> str:
    """One key per asker whatever the spelling (0x hex, or ss58 under any prefix, of one key), else the string itself."""
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        if re.fullmatch(r"[0-9a-fA-F]{64}", address):
            address = "0x" + address                       # a bare 64-hex key is the same key as its 0x spelling
        return str(address_key(address))
    except Exception:  # noqa: BLE001
        return address


def claim_msg(deployment: str, genesis: str, asker: str, created_at: str, nonce: str) -> bytes:
    """The bytes the asker's sr25519 key signs."""
    return f"mnem-machine-requests:{deployment}:{genesis}:{asker}:{created_at}:{nonce}".encode("utf-8")


def request_uuid(deployment: str, asker: str, nonce: str) -> str:
    """Deterministic in (deployment, asker, nonce): a replayed nonce is the same request, never a second one."""
    return str(uuid5(_UUID_NAMESPACE, f"machine-requests:{deployment}:{asker}:{nonce}"))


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
        raise ValueError("a machine-requests ask is a JSON object")
    extra = sorted(set(packet) - set(FIELDS))
    if extra:
        raise ValueError(f"unexpected field(s): {', '.join(extra)}")
    for field in FIELDS:
        if not isinstance(packet.get(field), str) or not packet[field]:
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
    if parse_ts(received_at) is None:
        raise ValueError("received_at must be YYYY-MM-DDTHH:MM:SSZ")
    return {
        "kind": MACHINE_REQUEST_KIND,
        "uuid": request_uuid(deployment, packet["asker"], packet["nonce"]),
        "deployment": deployment,
        "asker": packet["asker"],
        "genesis": packet["genesis"],
        "created_at": packet["created_at"],
        "nonce": packet["nonce"],
        "signature": packet["signature"],
        "received_at": received_at,
        "status": "pending",
    }


def verify_request(req: dict, *, verify: Callable[[str, bytes, str], bool]) -> bool:
    """True iff the signature checks out under the ask's own asker address over every bound field. A verifier
    that raises counts as a failure."""
    try:
        msg = claim_msg(req["deployment"], req["genesis"], req["asker"], req["created_at"], req["nonce"])
        return bool(verify(req["asker"], msg, req["signature"]))
    except Exception:  # noqa: BLE001 — a malformed ask or a verifier error is a refusal, not a crash
        return False


def build_answer(request_uuid_: str, deployment: str, *, sealed: Optional[str] = None,
                 signature: Optional[str] = None, signer: Optional[str] = None, refusal: Optional[str] = None,
                 created_at: str) -> dict:
    """The closed answer shape (design §3.3a, 1). Answered: `{uuid, deployment, status: "answered", sealed,
    signature, created_at}`; refused: `{uuid, deployment, status: "refused", reason, reason_code, created_at}` with
    a fixed reason word. Nothing else leaves through here, whatever the caller held: the envelope is opaque (the
    intake never opens it) and is checked only for shape and size. Raises ValueError for a malformed envelope or
    signature, so a bad answer is refused by the route and never stored."""
    if refusal is not None:
        code = refusal if refusal in REFUSALS else "unavailable"
        return {"uuid": request_uuid_, "deployment": deployment, "status": "refused",
                "reason": REFUSALS[code], "reason_code": code, "created_at": created_at}
    if not isinstance(sealed, str) or not _SEALED_RE.fullmatch(sealed):
        raise ValueError("sealed must be an opaque envelope of at most %d characters" % MAX_SEALED_CHARS)
    if not isinstance(signature, str) or not _SIG_RE.fullmatch(signature):
        raise ValueError("signature must be hex")
    if not isinstance(signer, str) or not _ADDRESS_RE.fullmatch(signer):
        raise ValueError("signer must be the address that signed")
    return {"uuid": request_uuid_, "deployment": deployment, "status": "answered", "sealed": sealed,
            "signature": signature, "signer": signer, "created_at": created_at}


# ---- what the custodian signs and seals (design §3.3a, 1) ----------------------------------------------------------
#: the pad bucket: `seal_key_to` preserves length, so the payload is padded to a multiple of this (blank space, which
#: JSON ignores) and the number of waiting machines is not readable from the size of the envelope
PAD_BUCKET = 2048
ANSWER_DOMAIN = "mnem-machine-requests-answer/v1"


def answer_payload(body: dict) -> bytes:
    """The sealed plaintext: the closed body as canonical JSON, padded with spaces to a multiple of `PAD_BUCKET`."""
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return raw + b" " * (-len(raw) % PAD_BUCKET)


def answer_body(payload: bytes) -> dict:
    """The body back out of an unsealed payload (the asker's side): strips the padding. Raises ValueError."""
    doc = json.loads(payload.decode("utf-8").rstrip(" "))
    if not isinstance(doc, dict):
        raise ValueError("the answer body is a JSON object")
    return doc


def seal_context(uuid: str) -> bytes:
    """The AEAD context of the seal: an answer for ask A cannot be unwrapped as the answer to ask B."""
    return f"mnem-machine-requests:{uuid}".encode("utf-8")


def answer_msg(deployment: str, genesis: str, uuid: str, asker: str, created_at: str, body: dict,
               signer: str = "") -> bytes:
    """The bytes the CUSTODIAN's sr25519 key signs: the archive, the ask it answers, who asked, when, and the sha256
    of the closed body, and the signer's own address (named in the answer). The signer named in an answer is only a CLAIM until
    the asker checks it against the custodian address it already trusts (the archive record, never the intake): an answer
    signed by anyone else is refused. The asker unseals, recomputes this and checks it against the custodian's address."""
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                            .encode("utf-8")).hexdigest()
    return f"{ANSWER_DOMAIN}:{deployment}:{genesis}:{uuid}:{asker}:{signer}:{created_at}:{digest}".encode("utf-8")


def verify_answer(answer: dict, body: dict, trusted_custodian: str, *, genesis: str, asker: str,
                  verify: Callable[[str, bytes, str], bool], expected_uuid: str) -> bool:
    """The ASKER's check of an answer it has unsealed (`body` is the closed body it found inside). True only when the
    answer names the custodian address the asker already TRUSTS (`trusted_custodian`: from the archive record, never from
    the intake or from the answer itself) AND its signature verifies under THAT address over `answer_msg`. An answer
    signed by any other key, even one that names itself as signer, is False. `expected_uuid` is REQUIRED: the uuid of the
    ask the asker made. An answer (and its body) for any other ask is False, so a replayed, genuinely signed answer to an
    older ask is refused. Fails closed on any malformed field. VA4
    (the room) calls this before it shows anything from an answer."""
    from .directory_machine import same_address  # noqa: PLC0415
    try:
        signer, signature = answer.get("signer"), answer.get("signature")
        if not (isinstance(signer, str) and isinstance(signature, str) and isinstance(trusted_custodian, str)):
            return False
        if not same_address(signer, trusted_custodian):
            return False
        if not (isinstance(expected_uuid, str) and answer.get("uuid") == expected_uuid == body.get("uuid")):
            return False
        msg = answer_msg(answer["deployment"], genesis, answer["uuid"], asker, answer["created_at"], body, signer)
        return bool(verify(trusted_custodian, msg, signature))
    except Exception:  # noqa: BLE001
        return False


#: of ONE invite's pending deposits, this many are told (the room is told, sealed) and kept in the listing
TOLD_PER_INVITE = 3


def told_deposits(deposits_of_one_invite: list) -> tuple:
    """`(told, folded)` for one invite: the deposits the custodian tells the person about, chosen by the INTAKE's receipt
    time (`deposited_at`) and never the depositor's claim. The first `TOLD_PER_INVITE - 1` by receipt keep their places,
    and the LAST place goes to the newest deposit, so a link holder who flooded the invite before the real machine came
    cannot take every place, and one who floods after cannot push the real machine out of the first ones. The listing
    keeps exactly this set before it fills the rest newest-first, so what is told is always listed. (The same rule as
    `machine_invite.deposits_to_tell`; the two are tested against each other.)"""
    rows = sorted((d for d in deposits_of_one_invite if isinstance(d, dict)),
                  key=lambda d: (str(d.get("deposited_at")), str(d.get("uuid"))))
    if len(rows) <= TOLD_PER_INVITE:
        return rows, 0
    told = rows[:TOLD_PER_INVITE - 1] + [rows[-1]]
    return told, len(rows) - len(told)
