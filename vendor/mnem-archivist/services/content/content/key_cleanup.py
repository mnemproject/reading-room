"""The cleanup command (Q12): the custodian tells a REMOVED machine to drop its copy of some books' keys, and the
machine signs back what it did (docs/actants-and-invites-design.md §3, "The cleanup command (Q12), specified";
§7.7 item 4; §10 rows C and D).

PR C builds the custodian's half (`custodian_toolbox.tools.key_cleanup`); the Reading Room obeys it (PR D). This
module is the format both sides share. PURE: no I/O; the signer, the verifier and the keys are handed in.

**The command, `key_cleanup` (book-local, no YIP).** Exactly `{command_id, target, book_uuids, seq, issued_at,
expires_at, custodian, genesis, deployment, signature}`:

* `target`: the removed address (the machine);
* `book_uuids`: the books whose keys it should drop, and NOTHING ELSE (no path, no name, no channel, no free text);
* `seq`: a per-address sequence number, 1, 2, 3… The room keeps the highest it has acted on and refuses a lower one;
* `issued_at` and `expires_at` (7 days later);
* `custodian`: the address that signed; the room checks it is the custodian its OWN whoami names;
* `signature`: that custodian's sr25519 signature over `command_message(...)` (the domain line, then canonical JSON of
  every other field), so a command for another archive, address, sequence or book list does not verify.

**Where it goes.** Into the removed machine's OWN principal book, as a PUBLIC leaf at
`/cleanup/<YYYY-MM>/<DD>/<command_id>.yobj` (`command_path`) whose `sealed` field is the signed command sealed to
that address's verified enc_key (`envelope`; the custodian's message path, the shape of `content.correspondence`).
Only the seq, the times and the ids ride in the clear; which books are named is sealed.

**What the room checks before acting (PR D).** (1) the signature is the custodian its own whoami names; (2) the
target is its own address; (3) it has not expired; (4) the CHAIN, read then, shows no seat of this address that
still reaches the book (directly or through a namespace above it). Check 4 makes a replay harmless. When the seats
cannot be read (a relay-door archive), it deletes nothing and reports `cannot_verify`. `command_refusal` here makes
checks 1 to 3 and the sequence check; check 4 is the room's chain read.

**The answer, `key_cleanup_done`.** The machine files `{command_id, target, outcome, dropped, at, signature}` at
`/cleanup/done/<command_id>.yobj` in the same principal book: `outcome` is `done` (it dropped `dropped` key
entries), `cannot_verify`, `expired_not_verified` or `refused` (with an optional short `reason`); the signature is
the TARGET address's own, over `done_message(...)`. Only a count rides the answer, never the book uuids. The
custodian reads it back (`done_refusal`, `cleanup_status`): an unanswered command whose expiry has passed is
flagged "cleanup not confirmed", and the custodian may rotate the book's key (Q18).

**Who may trigger it.** Only the custodian's own acts, from the custodian toolbox's tool paths (remove from a
namespace, a custodian's revoke or retire). Never a request, the autoapprover, or a retire filed by the person's
own machine: so a thief holding one machine can retire the person's others, but cannot wipe their keys."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid5

KEY_CLEANUP_YTYPE = "/ytypes/key_cleanup/"
KEY_CLEANUP_DONE_YTYPE = "/ytypes/key_cleanup_done/"
CLEANUP_FOLDER = "/cleanup"
DONE_FOLDER = "/cleanup/done"
COMMAND_DOMAIN = b"mnem/key_cleanup/v1\n"
DONE_DOMAIN = b"mnem/key_cleanup_done/v1\n"
COMMAND_TTL = timedelta(days=7)
#: The most books one command names; a removal reaching more is split by the caller.
MAX_BOOKS = 1000
COMMAND_FIELDS = ("command_id", "target", "book_uuids", "seq", "issued_at", "expires_at", "custodian", "genesis",
                  "deployment")
DONE_OUTCOMES = ("done", "cannot_verify", "expired_not_verified", "refused")
DONE_FIELDS = ("command_id", "target", "outcome", "dropped", "at")
DONE_REASON_MAX = 200
#: What `cleanup_status` answers for one command, as the custodian's card shows it.
STATUSES = ("confirmed", "answered", "pending", "unanswered")

_NS = UUID("0c1ea5e0-7b2a-4d6e-9c31-8f5a2b4d6e70")
_ISO = "%Y-%m-%dT%H:%M:%SZ"
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_UUIDISH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_GENESIS_RE = re.compile(r"^0x[0-9a-f]{64}\Z")
_SIG_RE = re.compile(r"^(?:0x)?[0-9a-f]{128}\Z")

#: `(ss58_address, message, signature_hex) -> bool`.
Verifier = Callable[[str, bytes, str], bool]

KEY_CLEANUP_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.1.0",
    "$role": "type-definition", "name": "key_cleanup", "label": "Key cleanup command",
    "description": "Book-local: the custodian's signed command to a removed machine to drop its copy of the named "
                   "books' keys, delivered into that machine's own principal book. Cleartext envelope (command_id, "
                   "target, seq, issued_at, expires_at); `sealed` carries the signed command, sealed to the "
                   "target's enc_key (v2, X25519 + ML-KEM-1024, to its PQ-seed hybrid key when it publishes one; "
                   "`scheme` names a v2 seal and is absent for v1).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"command_id": {"type": "string"}, "target": {"type": "string"},
                              "seq": {"type": "integer"}, "issued_at": {"type": "string"},
                              "expires_at": {"type": "string"}, "sealed": {"type": "string"},
                              "scheme": {"type": "string"}},
               "required": ["command_id", "target", "seq", "issued_at", "expires_at", "sealed"]},
}

KEY_CLEANUP_DONE_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "key_cleanup_done", "label": "Key cleanup answer",
    "description": "Book-local: a machine's signed answer to a key_cleanup command (done, cannot_verify, "
                   "expired_not_verified or refused, and how many key entries it dropped), filed by that machine in "
                   "its own principal book. No book uuid rides it.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"command_id": {"type": "string"}, "target": {"type": "string"},
                              "outcome": {"type": "string", "enum": list(DONE_OUTCOMES)},
                              "dropped": {"type": "integer"}, "at": {"type": "string"},
                              "reason": {"type": "string"}, "signature": {"type": "string"}},
               "required": ["command_id", "target", "outcome", "dropped", "at", "signature"]},
}


def _utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not _ISO_RE.match(value):
        raise ValueError(f"{field} is a UTC instant YYYY-MM-DDTHH:MM:SSZ")
    return datetime.strptime(value, _ISO).replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO)


def _canon(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def command_id_for(genesis: str, target: str, seq: int) -> str:
    """The command's id: one per (archive, address, sequence number)."""
    return str(uuid5(_NS, f"{genesis}:{target}:{int(seq)}"))


def check_book_uuids(book_uuids: Iterable[Any]) -> list:
    """The book list, checked: 1..MAX_BOOKS distinct book ids, sorted. Nothing but ids."""
    out = sorted({b for b in (book_uuids or ())})
    if not out:
        raise ValueError("a cleanup command names at least one book")
    if len(out) > MAX_BOOKS:
        raise ValueError(f"a cleanup command names at most {MAX_BOOKS} books")
    for b in out:
        if not isinstance(b, str) or not _UUIDISH_RE.match(b):
            raise ValueError("a cleanup command names book uuids only")
    return out


def build_command(*, genesis: str, deployment: str, target: str, book_uuids: Iterable[str], seq: int,
                  issued_at: str, custodian: str) -> dict:
    """The command's body, unsigned (sign `command_message(body)`, then `signed(body, signature)`)."""
    if not _GENESIS_RE.match(genesis or ""):
        raise ValueError("genesis must be 0x + 64 lowercase hex")
    if not isinstance(deployment, str) or not deployment:
        raise ValueError("deployment is required")
    for name, v in (("target", target), ("custodian", custodian)):
        if not isinstance(v, str) or not v:
            raise ValueError(f"{name} is required")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValueError("seq is a positive integer")
    at = _utc(issued_at, "issued_at")
    return {"command_id": command_id_for(genesis, target, seq), "target": target,
            "book_uuids": check_book_uuids(book_uuids), "seq": seq, "issued_at": _iso(at),
            "expires_at": _iso(at + COMMAND_TTL), "custodian": custodian, "genesis": genesis,
            "deployment": deployment}


def command_message(cmd: dict) -> bytes:
    """The exact bytes the custodian signs: the domain line, then canonical JSON of every field but the signature."""
    return COMMAND_DOMAIN + _canon({k: cmd[k] for k in COMMAND_FIELDS})


def signed(cmd: dict, signature: str) -> dict:
    if not isinstance(signature, str) or not _SIG_RE.match(signature):
        raise ValueError("the signature is a 64-byte hex signature")
    return {**{k: cmd[k] for k in COMMAND_FIELDS}, "signature": signature}


def check_command(obj: Any) -> dict:
    """A signed command REBUILT with exactly its fields, each checked; ValueError naming the rule."""
    if not isinstance(obj, dict) or set(obj) != set(COMMAND_FIELDS) | {"signature"}:
        raise ValueError(f"a cleanup command is exactly {list(COMMAND_FIELDS) + ['signature']}")
    rebuilt = build_command(genesis=obj["genesis"], deployment=obj["deployment"], target=obj["target"],
                            book_uuids=obj["book_uuids"], seq=obj["seq"], issued_at=obj["issued_at"],
                            custodian=obj["custodian"])
    for k in ("command_id", "expires_at", "book_uuids"):
        if rebuilt[k] != obj[k]:
            raise ValueError(f"the command's {k} is not the one its other fields give")
    return signed(rebuilt, obj["signature"])


def command_refusal(obj: Any, *, own_address: str, custodian: str, now: str, verify: Optional[Verifier],
                    highest_seq: Optional[int] = None) -> Optional[str]:
    """Checks 1 to 3 of the room's four, and the sequence: None when the room may go on to check 4 (the chain read
    of its seats), else why it deletes nothing. FAILS CLOSED."""
    try:
        cmd = check_command(obj)
    except (ValueError, KeyError, TypeError) as exc:
        return f"not a well-formed cleanup command ({exc}); nothing deleted"
    if cmd["target"] != own_address:
        return "the command names another address; nothing deleted"
    if cmd["custodian"] != custodian:
        return "the command is not signed by the custodian this machine's whoami names; nothing deleted"
    if verify is None:
        return "no signature verifier; nothing deleted"
    try:
        ok = bool(verify(cmd["custodian"], command_message(cmd), cmd["signature"]))
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return "the command's signature does not verify; nothing deleted"
    try:
        if _utc(now, "now") >= _utc(cmd["expires_at"], "expires_at"):
            return "the command has expired; nothing deleted"
    except ValueError:
        return "the time could not be read; nothing deleted"
    if highest_seq is not None and cmd["seq"] < int(highest_seq):
        return f"sequence {cmd['seq']} is below {highest_seq}, which this machine already acted on; nothing deleted"
    return None


# ---- the envelope: the signed command, sealed to the removed address ------------------------------------------

def _ctx(command_id: str) -> bytes:
    return f"mnem-key-cleanup:{command_id}".encode("utf-8")


def command_path(issued_at: str, command_id: str) -> str:
    """The leaf in the removed machine's principal book: `/cleanup/<YYYY-MM>/<DD>/<command_id>.yobj`."""
    return f"{CLEANUP_FOLDER}/{issued_at[:7]}/{issued_at[8:10]}/{command_id}.yobj"


def envelope(cmd: dict, recipient: Any, *, hybrid: bool = True) -> dict:
    """The PUBLIC leaf for `cmd` (a signed command): the ids, the seq and the times in the clear, the signed command
    sealed to `recipient` under a context bound to the command id.

    `recipient` is the target's verified principal RECORD (`enc_key`, `enc_keys[]`): sealed v2 to its PQ-seed hybrid
    key, never v1 when it carries a PQ-seed entry (`KeyDeliveryError`, nothing built), else by the tier rule
    (`content.recipient_seal`). Raw 32-byte X25519 bytes are sealed v1 [transition]. A v2 leaf records `scheme`."""
    from .recipient_seal import seal_to  # noqa: PLC0415

    c = check_command(cmd)
    sealed, scheme = seal_to(_canon(c), recipient, context=_ctx(c["command_id"]), hybrid=hybrid,
                             what=f"key cleanup command {c['command_id']}")
    leaf = {"ytype": KEY_CLEANUP_YTYPE, "ytype_label": "Key cleanup command",
            "name": f"key-cleanup-{c['command_id'][:8]}", "label": f"key cleanup {c['seq']}",
            "description": f"key cleanup command {c['command_id']}", "uuid": c["command_id"], "graph": [],
            "command_id": c["command_id"], "target": c["target"], "seq": c["seq"], "issued_at": c["issued_at"],
            "expires_at": c["expires_at"], "sealed": sealed.hex()}
    if scheme is not None:
        leaf["scheme"] = scheme
    return leaf


def open_envelope(leaf: dict, recipient_enc_priv: bytes) -> dict:
    """The signed command inside `leaf`, checked, and agreeing with every cleartext field; ValueError otherwise
    (`KeyUnwrapError` for a wrong key or a tampered seal)."""
    from .keywrap import unwrap_key_scheme  # noqa: PLC0415

    raw = unwrap_key_scheme(bytes.fromhex(leaf["sealed"]), recipient_enc_priv, scheme=leaf.get("scheme"),
                            context=_ctx(leaf["command_id"]))
    cmd = check_command(json.loads(raw.decode("utf-8")))
    for k in ("command_id", "target", "seq", "issued_at", "expires_at"):
        if leaf.get(k) != cmd[k]:
            raise ValueError(f"the envelope's {k} is not the sealed command's")
    return cmd


# ---- the answer -------------------------------------------------------------------------------------------------

def done_path(command_id: str) -> str:
    return f"{DONE_FOLDER}/{command_id}.yobj"


def build_done(*, command_id: str, target: str, outcome: str, dropped: int, at: str,
               reason: Optional[str] = None) -> dict:
    """The answer's body, unsigned (the TARGET signs `done_message(body)`)."""
    if outcome not in DONE_OUTCOMES:
        raise ValueError(f"outcome must be one of {list(DONE_OUTCOMES)}")
    if isinstance(dropped, bool) or not isinstance(dropped, int) or dropped < 0:
        raise ValueError("dropped is a count")
    if outcome != "done" and dropped:
        raise ValueError("only a done answer drops anything")
    out = {"command_id": command_id, "target": target, "outcome": outcome, "dropped": dropped,
           "at": _iso(_utc(at, "at"))}
    if reason is not None:
        if not isinstance(reason, str) or len(reason) > DONE_REASON_MAX:
            raise ValueError(f"reason is text of at most {DONE_REASON_MAX} characters")
        out["reason"] = reason
    return out


def done_message(done: dict) -> bytes:
    body = {k: done[k] for k in DONE_FIELDS}
    if "reason" in done:
        body["reason"] = done["reason"]
    return DONE_DOMAIN + _canon(body)


def done_refusal(done: Any, *, command: dict, verify: Optional[Verifier]) -> Optional[str]:
    """None when `done` is a valid answer to `command` (the target's own signature, the same command id and
    target, a known outcome, never more entries dropped than books named), else why it is not trusted."""
    if not isinstance(done, dict):
        return "no answer"
    try:
        body = build_done(command_id=done.get("command_id"), target=done.get("target"),
                          outcome=done.get("outcome"), dropped=done.get("dropped"), at=done.get("at"),
                          reason=done.get("reason"))
    except (ValueError, TypeError) as exc:
        return f"the answer is not well formed ({exc})"
    if set(done) - (set(DONE_FIELDS) | {"reason", "signature", "ytype", "ytype_label", "name", "label",
                                        "description", "uuid", "graph", "ytype_version"}):
        return "the answer carries fields it may not"
    if body["command_id"] != command.get("command_id") or body["target"] != command.get("target"):
        return "the answer is for another command or another address"
    if body["dropped"] > len(command.get("book_uuids") or ()):
        return "the answer says more entries were dropped than the command named"
    sig = done.get("signature")
    if verify is None or not isinstance(sig, str) or not _SIG_RE.match(sig):
        return "the answer is not signed"
    try:
        ok = bool(verify(body["target"], done_message(body), sig))
    except Exception:  # noqa: BLE001
        ok = False
    return None if ok else "the answer's signature does not verify for the removed address"


def cleanup_status(command: dict, done: Any, *, now: str, verify: Optional[Verifier]) -> dict:
    """What the custodian's card shows for one command: `confirmed` (a valid `done`), `answered` (a valid answer
    that is not `done`: cannot_verify, expired_not_verified, refused), `pending` (no valid answer yet, not expired)
    or `unanswered` (expired with no valid answer: FLAGGED "cleanup not confirmed"; the custodian may rotate the
    books' keys, Q18)."""
    why = done_refusal(done, command=command, verify=verify) if done is not None else "no answer"
    if why is None:
        out = {"status": "confirmed" if done["outcome"] == "done" else "answered", "outcome": done["outcome"],
               "dropped": done["dropped"], "answered_at": done["at"]}
        if done.get("reason"):
            out["reason"] = done["reason"]
        if done["outcome"] != "done":
            out["flag"] = "cleanup not confirmed"
        return out
    try:
        expired = _utc(now, "now") >= _utc(command["expires_at"], "expires_at")
    except (ValueError, KeyError):
        expired = True
    out = {"status": "unanswered" if expired else "pending"}
    if done is not None:
        out["ignored_answer"] = why
    if expired:
        out["flag"] = "cleanup not confirmed"
    return out


__all__ = ["KEY_CLEANUP_YTYPE", "KEY_CLEANUP_DONE_YTYPE", "KEY_CLEANUP_TYPE_DOC", "KEY_CLEANUP_DONE_TYPE_DOC",
           "CLEANUP_FOLDER", "DONE_FOLDER", "COMMAND_DOMAIN", "DONE_DOMAIN", "COMMAND_TTL", "COMMAND_FIELDS",
           "DONE_OUTCOMES", "MAX_BOOKS", "STATUSES", "command_id_for", "check_book_uuids", "build_command",
           "command_message", "signed", "check_command", "command_refusal", "command_path", "envelope",
           "open_envelope", "done_path", "build_done", "done_message", "done_refusal", "cleanup_status"]
