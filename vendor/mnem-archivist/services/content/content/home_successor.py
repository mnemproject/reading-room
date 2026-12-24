"""The SUCCESSOR of the keyring-escrow home book (post-quantum design PD7, build plan PQ4). The pure half.

On an archive founded before the post-quantum work, the home key (`content.escrow`) is the content key of the
custodian's principal book, and it was granted v1 (X25519 only). Whoever harvests that one grant can one day open
every book key escrowed under it. The home key cannot be changed in place (mnem-core holds one key per book), so the
escrow moves to a SUCCESSOR book whose content key is the new home key, granted v2 to one recipient, the custodian's
PQ seed, and never v1. The principal book stays the custodian's principal book; only the escrow role moves.

Three things name the move, for different readers:

  * THE PIN, for every service that mints. The new home key sits in the custodian's keyring under
    `escrow-home:<book_uuid>`, NOT under the bare book uuid. That is a guard, not a style: a service still running
    code from before PQ4 converges its WHOLE keyring into the old home (`Stack.flush_escrow`), picking entries whose
    name is the uuid of a book on this chain. Under its bare uuid it would seal the NEW home key under the OLD one,
    on chain, for good. Under the pin's name old code never sees it as a book key. The pin comes from the custodian's
    own keyring, so nothing written on chain can redirect where new keys are escrowed.
  * THE MARKER, for a service whose keyring has no pin. One arikuri on the principal channel, with a kuri anyone can
    compute (`moved_marker`): "the escrow left this book". A stack that finds it and holds no pin REFUSES to escrow.
    It is a chain entry and not a leaf because a leaf of that busy book can be dropped by any writer, on purpose or
    by anchoring an older copy; only the channel's configurator (or root) can delete an arikuri, and a deleted one is
    never taken again. A writer can add the marker falsely, which stops the escrow loudly and is signed on chain; it
    can never redirect it. The answer to a false marker is to MOVE, not to delete it.
  * THE LINK, for recovery, which has no keyring. One signed `book_successor` record, filed at `/_successor.yobj` in
    the predecessor and `/_predecessor.yobj` in the successor. If the first copy is lost, the second is found by
    looking through the custodian's channels.

The record is signed by the custodian twice, sr25519 and ML-DSA-87 (the PQ seed's key), over the same bytes, and
carries the recipient of the home grant, so a minting service can check that recipient without holding the PQ words.
A reader that knows the custodian's ML-DSA key passes it as `pq_public`; one that does not still requires a valid
signature by the key in the record, which shows the record is whole but not whose that key is.

Nothing here logs or returns a private key.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable, Optional

from content.escrow import ESCROW_FOLDER, EscrowError, home_grant_path

PIN_PREFIX = "escrow-home:"
SUCCESSOR_PATH = "/_successor.yobj"          # in the predecessor: where the escrow went
PREDECESSOR_PATH = "/_predecessor.yobj"      # in the successor: where it came from
SWITCH_PATH = "/_switch.yobj"                # in the successor: the predecessor's root when the escrow left it
ESCROW_SWITCH_YTYPE = "/ytypes/escrow_switch/"
CONTEXT = b"mnem/book-successor/v1"
REASON_HOME_KEY = "home-key-pq"
BOOK_SUCCESSOR_YTYPE = "/ytypes/book_successor/"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SIGNED = ("genesis", "custodian", "predecessor_book_uuid", "predecessor_channel", "successor_book_uuid",
           "successor_channel", "home_grant_recipient", "reason", "created_at")
_SIGNATURES = ("sr25519_signature", "ml_dsa_87_public", "ml_dsa_87_signature")

BOOK_SUCCESSOR_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "book_successor", "label": "Book Successor",
    "description": "Book-local: links a book to the book that succeeds it. The same record is filed in both. Signed "
                   "by the custodian with sr25519 and ML-DSA-87 under the context mnem/book-successor/v1.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {**{k: {"type": "string"} for k in (*_SIGNED, *_SIGNATURES)},
                              "predecessor_channel": {"type": "integer"},
                              "successor_channel": {"type": "integer"}},
               "required": [*_SIGNED, *_SIGNATURES]},
}


ESCROW_SWITCH_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "escrow_switch", "label": "Escrow Switch",
    "description": "Book-local: the predecessor's root when the keyring escrow left it. An escrow entry filed there "
                   "later was sealed under the retired home key.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object", "properties": {"predecessor_root": {"type": "string"},
                                                "switched_at": {"type": "string"}},
               "required": ["predecessor_root", "switched_at"]},
}


class SuccessorError(EscrowError):
    """The escrow home's successor is missing, malformed, unsigned, or not post-quantum only. Always a refusal."""


# ---- the pin (in the custodian's keyring) ----------------------------------------------------------------

def pin_name(book_uuid: str) -> str:
    if not _UUID.fullmatch(str(book_uuid)):
        raise ValueError(f"{book_uuid!r} is not a canonical book uuid")
    return PIN_PREFIX + book_uuid


def pinned_home(keyring: Any, here: "Optional[Callable[[str], bool]]" = None) -> Optional[str]:
    """The book uuid of the escrow home this keyring pins, or None. `here(book_uuid)` = is that book on this chain: a
    keyring may hold several chains' keys, and another chain's pin is not this one's. Two pins, or a malformed one,
    REFUSE: which home is current is never guessed."""
    names = getattr(keyring, "book_uuids", None)
    pins = [str(n)[len(PIN_PREFIX):] for n in (names() if callable(names) else ()) if str(n).startswith(PIN_PREFIX)]
    for home in pins:
        if not _UUID.fullmatch(home):
            raise SuccessorError(f"the keyring's escrow-home pin {home!r} does not name a book uuid")
    pins = [home for home in pins if here is None or here(home)]
    if len(pins) > 1:
        raise SuccessorError(f"the keyring pins {len(pins)} escrow homes; exactly one can be current")
    return pins[0] if pins else None


class NoSuccessor(SuccessorError):
    """The channel is marked as moved and no successor signed by the custodian exists: the marker is false, or the
    successor is not to be seen from here."""


# ---- the marker (an arikuri on the principal channel) ----------------------------------------------------

def moved_marker(genesis: str, principal_book_uuid: str) -> bytes:
    """The marker's content. Its kuri is what goes on chain, so every reader computes the same one."""
    return json.dumps({"about": "the keyring escrow left this book (mnem PQ4)", "book_uuid": principal_book_uuid,
                       "genesis": str(genesis).lower()}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def moved_marker_kuri(genesis: str, principal_book_uuid: str) -> str:
    from content.store import blake3_kuri
    return blake3_kuri(moved_marker(genesis, principal_book_uuid))


# ---- the link record -------------------------------------------------------------------------------------

def signed_bytes(record: dict) -> bytes:
    """The bytes both signatures cover: the context, then the canonical JSON of every signed field."""
    missing = [k for k in _SIGNED if record.get(k) in (None, "")]
    if missing:
        raise SuccessorError(f"the book_successor record lacks {', '.join(missing)}")
    body = {k: record[k] for k in _SIGNED}
    return CONTEXT + b"\n" + json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def successor_record(*, genesis: str, custodian: str, predecessor: "tuple[int, str]", successor: "tuple[int, str]",
                     home_grant_recipient: bytes, created_at: str, signer: Any, pq_private: bytes,
                     reason: str = REASON_HOME_KEY) -> dict:
    """The signed record. `predecessor` / `successor` are `(channel, book_uuid)`; `signer` is the custodian's
    sr25519 keypair and `pq_private` its ML-DSA-87 private seed (from the PQ words)."""
    from content import pqkeys
    if getattr(signer, "ss58_address", None) != custodian:
        raise ValueError("the book_successor record is signed by the custodian it names")
    rec = {
        "ytype": BOOK_SUCCESSOR_YTYPE, "ytype_label": "Book Successor",
        "name": f"book-successor-{successor[1][:8]}", "label": f"successor of {predecessor[1][:8]}…",
        "description": f"book {successor[1]} succeeds {predecessor[1]} ({reason})",
        "uuid": successor[1], "graph": [],
        "genesis": str(genesis).lower(), "custodian": custodian,
        "predecessor_book_uuid": predecessor[1], "predecessor_channel": int(predecessor[0]),
        "successor_book_uuid": successor[1], "successor_channel": int(successor[0]),
        "home_grant_recipient": bytes(home_grant_recipient).hex(), "reason": reason, "created_at": created_at,
    }
    msg = signed_bytes(rec)
    sig = signer.sign(msg)
    rec["sr25519_signature"] = (sig if isinstance(sig, str) else bytes(sig).hex()).removeprefix("0x")
    rec["ml_dsa_87_public"] = pqkeys.public_from_private(pq_private).hex()
    rec["ml_dsa_87_signature"] = pqkeys.sign(pq_private, msg, context=CONTEXT).hex()
    return rec


def _sr25519_verify(address: str, msg: bytes, sig_hex: str) -> bool:
    from substrateinterface import Keypair  # noqa: PLC0415 (the chain extra; every minting service has it)
    try:
        return bool(Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig_hex)))
    except Exception:  # noqa: BLE001 (a malformed signature is a bad signature)
        return False


def verify_record(record: Any, *, genesis: str, custodian: str, predecessor: "tuple[int, str]",
                  successor: "Optional[tuple[int, str]]" = None, pq_public: Optional[bytes] = None,
                  verify: "Optional[Callable[[str, bytes, str], bool]]" = None) -> dict:
    """The record, or `SuccessorError`. `custodian`, `genesis` and `predecessor` are what the CALLER knows from the
    chain, never read out of the record; `successor` likewise when the caller knows it."""
    from content import pqkeys
    if not isinstance(record, dict) or record.get("ytype") != BOOK_SUCCESSOR_YTYPE:
        raise SuccessorError("not a book_successor record")
    msg = signed_bytes(record)
    want = {"genesis": str(genesis).lower(), "custodian": custodian, "reason": REASON_HOME_KEY,
            "predecessor_channel": int(predecessor[0]), "predecessor_book_uuid": predecessor[1]}
    if successor is not None:
        want.update(successor_channel=int(successor[0]), successor_book_uuid=successor[1])
    for k, v in want.items():
        if record[k] != v:
            raise SuccessorError(f"the book_successor record's {k} is {record[k]!r}, not {v!r}")
    if not (verify or _sr25519_verify)(custodian, msg, str(record.get("sr25519_signature") or "")):
        raise SuccessorError("the book_successor record is not signed by the custodian (sr25519)")
    try:
        pub = bytes.fromhex(record["ml_dsa_87_public"])
        good = pqkeys.verify(pub, bytes.fromhex(record["ml_dsa_87_signature"]), msg, context=CONTEXT)
    except Exception as exc:  # noqa: BLE001 (absent, not hex, wrong length: all one answer)
        raise SuccessorError("the book_successor record carries no readable ML-DSA-87 signature") from exc
    if not good:
        raise SuccessorError("the book_successor record's ML-DSA-87 signature does not verify")
    if pq_public is not None and pub != bytes(pq_public):
        raise SuccessorError("the book_successor record's ML-DSA-87 key is not the custodian's")
    return record


# ---- the successor home itself ---------------------------------------------------------------------------

def sole_v2_recipient(paths: Iterable[str], read: "Callable[[str], bytes]", home_book_uuid: str) -> str:
    """The hex X25519 key of the ONE recipient of the home key, or `SuccessorError`. The successor holds exactly one
    grant leaf, with exactly one grant, sealed v2: by its recorded scheme AND by the wrapped bytes, since a record
    alone could be a label on a v1 blob. Any other leaf under `/keyring/` but the escrow entries is a second way in."""
    from content.keygrants import KEYGRANTS_YTYPE
    from content.keywrap import MAGIC_V2, WRAP_SCHEME_V2
    grant_path = home_grant_path(home_book_uuid)
    held = sorted(p for p in paths if p.startswith("/keyring/") and not p.startswith(ESCROW_FOLDER + "/"))
    if held != [grant_path]:
        raise SuccessorError(f"the escrow home {home_book_uuid} must hold exactly one key grant ({grant_path}); it "
                             f"holds {held or 'none'}")
    leaf = json.loads(read(grant_path))
    grants = leaf.get("grants") if isinstance(leaf, dict) else None
    if leaf.get("ytype") != KEYGRANTS_YTYPE or leaf.get("book_uuid") != home_book_uuid \
            or not isinstance(grants, dict) or len(grants) != 1:
        raise SuccessorError(f"the home grant of {home_book_uuid} must name exactly one recipient")
    (recipient, wrapped), = grants.items()
    try:
        v2_bytes = bytes.fromhex(str(wrapped)).startswith(MAGIC_V2)
    except ValueError:
        v2_bytes = False
    schemes = leaf.get("schemes")
    if not v2_bytes or not isinstance(schemes, dict) or schemes != {recipient: WRAP_SCHEME_V2}:
        raise SuccessorError(f"the home grant of {home_book_uuid} is not post-quantum (v2)")
    return recipient


def check_successor_home(book: Any, *, genesis: str, custodian: str, predecessor: "tuple[int, str]",
                         successor: "tuple[int, str]", actants: Iterable[str],
                         recovery_public: Optional[bytes] = None, pq_public: Optional[bytes] = None,
                         verify: "Optional[Callable[[str, bytes, str], bool]]" = None) -> dict:
    """Is this LOADED book fit to have keys escrowed into it? Returns its signed record, or raises `SuccessorError`.
    Only the custodian may write it; the home key has one recipient, v2; and the custodian signed for that recipient.
    `recovery_public` = the PQ seed's X25519 key when the caller has it (a config from the PQ seed)."""
    writers = set(actants)
    if writers != {custodian}:
        raise SuccessorError(f"the escrow home {successor[1]} may be written by the custodian only; its writers are "
                             f"{sorted(writers)}")
    paths = set(book.leaf_map())
    recipient = sole_v2_recipient(paths, book.read_public, successor[1])
    if PREDECESSOR_PATH not in paths:
        raise SuccessorError(f"the escrow home {successor[1]} carries no {PREDECESSOR_PATH} record")
    rec = verify_record(json.loads(book.read_public(PREDECESSOR_PATH)), genesis=genesis, custodian=custodian,
                        predecessor=predecessor, successor=successor, pq_public=pq_public, verify=verify)
    if rec["home_grant_recipient"] != recipient:
        raise SuccessorError(f"the home key of {successor[1]} is granted to a key the custodian did not sign for")
    if recovery_public is not None and bytes(recovery_public).hex() != recipient:
        raise SuccessorError(f"the home key of {successor[1]} is not granted to this custodian's PQ seed")
    return rec


__all__ = ["BOOK_SUCCESSOR_TYPE_DOC", "BOOK_SUCCESSOR_YTYPE", "CONTEXT", "ESCROW_SWITCH_TYPE_DOC",
           "ESCROW_SWITCH_YTYPE", "NoSuccessor", "PIN_PREFIX", "PREDECESSOR_PATH", "REASON_HOME_KEY", "SUCCESSOR_PATH",
           "SWITCH_PATH", "SuccessorError", "check_successor_home", "moved_marker", "moved_marker_kuri", "pin_name",
           "pinned_home",
           "signed_bytes", "sole_v2_recipient", "successor_record", "verify_record"]
