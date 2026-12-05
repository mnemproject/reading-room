"""A decision signed by a phone, carried on the request it decided.

When a custodian approves or rejects a request from a mobile custodian app, the phone signs the exact
console call it makes, with its own on-device sr25519 key. The web BFF verifies that signature before
anything happens and passes it on; the answered request then records

    decided_by      = the phone's ss58 address
    decision_proof  = {"format": "arann-req-v1", "message": <the signed text>, "signature": <hex>,
                       "body": <the call's JSON body, verbatim>}

so anyone who can read the request book can check which KEY signed a call deciding this request.

What a recorded proof does NOT show on its own: that the key was an enrolled, active device of an
owner/admin of this archive at that moment (that is the hosted control plane's device registry), that the
`device_id` in the text belongs to that key (it is the phone's own claim), or that the console accepted the
call. The custodian files it only after the console verified all of that; a reader re-checks the signature.

The signed text is the hosted control plane's device-auth request message (the byte format is defined
there; this module only reads it):

    arann-req-v1\\n<device_id>\\n<METHOD>\\n<path>\\n<sha256 hex of body>\\n<ts>\\n<nonce>

`check_decision` refuses a proof unless ALL hold: the signature verifies for `decided_by`; the method is
POST; the path is `/api/v1/requests/<this uuid>/<approve|reject>`; the body hashes to the signed hash; and
the verb agrees with the status being written (reject ⇔ `rejected`). A proof for another request, another
verb, or another body cannot be pasted onto this one.

Pure apart from the sr25519 verifier and ss58 decoder, which are imported lazily (substrate-interface)
and injectable for tests.
"""

from __future__ import annotations

import hashlib
import re
from typing import Callable, Optional

FORMAT = "arann-req-v1"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX128 = re.compile(r"[0-9a-f]{128}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_DEVICE = re.compile(r"dev_[A-Za-z0-9_-]{8,40}")
_UUID = re.compile(r"[A-Za-z0-9_-]{1,80}")
MAX_BODY = 8192


class BadDecisionProof(ValueError):
    """The proof does not show that this phone made this decision on this request."""


def _sr25519_verify(address: str, message: bytes, signature: bytes) -> bool:
    try:
        # Inside the try: an image without the binding cannot check a proof, which is "does not verify",
        # never an ImportError escaping into the caller's close.
        from substrateinterface.utils.ss58 import ss58_decode  # noqa: PLC0415 — live-only
        import sr25519  # noqa: PLC0415

        pub = bytes.fromhex(ss58_decode(address, valid_ss58_format=42))
        return bool(sr25519.verify(signature, message, pub))
    except Exception:  # noqa: BLE001 — a malformed address or signature does not verify
        return False


def check_decision(decision: dict, *, request_uuid: str, status: str,
                   verify: Optional[Callable[[str, bytes, bytes], bool]] = None) -> dict:
    """Return the `{decided_by, decision_proof}` to write onto the answered request, or raise
    `BadDecisionProof`. `decision` is `{"decided_by": ss58, "decision_proof": {...}}`."""
    verify = verify or _sr25519_verify
    if not isinstance(decision, dict):
        raise BadDecisionProof("decision must be an object")
    by = decision.get("decided_by")
    proof = decision.get("decision_proof")
    if not isinstance(by, str) or not 40 <= len(by) <= 56 or not isinstance(proof, dict):
        raise BadDecisionProof("decision needs decided_by (an ss58 address) and decision_proof")
    message, sig, body = proof.get("message"), proof.get("signature"), proof.get("body", "")
    if proof.get("format") != FORMAT or not isinstance(message, str) or not isinstance(body, str):
        raise BadDecisionProof(f"decision_proof must be format {FORMAT} with a message and a body")
    if not isinstance(sig, str) or not _HEX128.fullmatch(sig):
        raise BadDecisionProof("signature must be 64 bytes of lowercase hex")
    if len(body.encode()) > MAX_BODY:
        raise BadDecisionProof("body is too large")
    lines = message.split("\n")
    if len(lines) != 7 or lines[0] != FORMAT:
        raise BadDecisionProof("message is not an arann-req-v1 request")
    _, device_id, method, path, body_hash, ts, nonce = lines
    if not (_DEVICE.fullmatch(device_id) and _HEX64.fullmatch(body_hash) and ts.isdigit()
            and _NONCE.fullmatch(nonce)):
        raise BadDecisionProof("message fields are malformed")
    if not isinstance(request_uuid, str) or not _UUID.fullmatch(request_uuid):
        raise BadDecisionProof("request uuid is malformed")
    if method != "POST":
        raise BadDecisionProof("a decision is a POST")
    verb = {f"/api/v1/requests/{request_uuid}/approve": "approve",
            f"/api/v1/requests/{request_uuid}/reject": "reject"}.get(path)
    if verb is None:
        raise BadDecisionProof("the signed call was not a decision on this request")
    if (verb, status) not in (("reject", "rejected"), ("approve", "closed")):
        raise BadDecisionProof(f"a signed {verb} cannot record status {status!r}")
    if hashlib.sha256(body.encode()).hexdigest() != body_hash:
        raise BadDecisionProof("body does not match the signed body hash")
    if not verify(by, message.encode(), bytes.fromhex(sig)):
        raise BadDecisionProof("signature does not verify for decided_by")
    return {"decided_by": by,
            "decision_proof": {"format": FORMAT, "message": message, "signature": sig, "body": body}}


def verify_recorded(request_yobj: dict, *,
                    verify: Optional[Callable[[str, bytes, bytes], bool]] = None) -> bool:
    """For a READER: does this answered request's recorded phone decision check out? False when absent."""
    if "decision_proof" not in request_yobj:
        return False
    try:
        check_decision({"decided_by": request_yobj.get("decided_by"),
                        "decision_proof": request_yobj.get("decision_proof")},
                       request_uuid=request_yobj.get("uuid", ""), status=request_yobj.get("status", ""),
                       verify=verify)
        return True
    except BadDecisionProof:
        return False
