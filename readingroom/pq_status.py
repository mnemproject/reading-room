"""What a room identity holds, post-quantum wise: the wrap scheme of every key delivered to it. Metadata only.

The question this answers is the one the rollout left open: after an identity joins, are its keys and its book grants
PQ all the way down, or is a v1 (X25519-only) wrap still in the path? Nothing in the room said. This module reads the
two places a wrap scheme is written, in the room's own process, and reports which scheme each one really is:

- the join response's `keyring` (Packet 2): the first key per book, delivered inline, each entry `{bookUUID, book_label,
  sealed_key_b64[, scheme]}`. These have NO grants leaf: the first key rides only in the join response;
- each book's grants envelope under `/keyring` in the principal book: `grants` (recipient X25519 public key hex ->
  sealed key hex) and `schemes` (recipient -> scheme label; absent = v1).

A scheme LABEL is a claim; the sealed bytes are the fact (a v2 wrap starts `MKW\\x02`). Both are read and compared, and a
label that disagrees with its bytes, or names a scheme this room cannot open, is a failure of its own, never averaged
away. The matching rules follow `mnem_core.keygrants` (a grant is found by the recipient's lowercase hex EXACTLY).

What it never returns: a private or public key, a recovery word, a sealed blob, a recipient's key, or any value that
could open a book. It returns counts, scheme names, book names and one-line verdicts. The unit tests scan a whole
response for key-shaped hex and for the field names that carry secrets, and fail if either appears.

This module is pure: it takes the parsed records in and gives a plain dict out. `readingroom/pq_status_api.py` does the
reading (as the named identity, through the services the room already has) and calls it.
"""
from __future__ import annotations

import base64
import binascii
from typing import Any, Iterable, Optional

#: Literal here so the module imports light; the tests pin these equal to `mnem_core`'s.
MAGIC_V2 = b"MKW\x02"
SCHEME_V1 = "x25519/v1"
SCHEME_V2 = "x25519+ml-kem-1024/v2"
#: An `enc_keys[]` entry's own scheme and the two derivations a custodian will seal v2 to, first tier first
#: (`mnem_core.keydelivery.HYBRID_DELIVERY_TIERS`).
ENTRY_SCHEME = "x25519+ml-kem-1024"
DERIVATION_PQ_SEED = "hkdf-sha256(pq-seed)/mnem-pq-enc-hybrid/v1"
DERIVATION_OWN_SEED = "hkdf-sha256(sr25519-mini-secret)/mnem-enc-mlkem1024/v1"
HYBRID_KEY_HEX_LEN = 3200      # 1600 bytes: the 32-byte X25519 half then the 1568-byte ML-KEM half


def kind_of_bytes(sealed: bytes) -> str:
    """The scheme a sealed key REALLY is, from its bytes: v2 carries the magic, everything else is a v1 sealed box."""
    return "v2" if bytes(sealed).startswith(MAGIC_V2) else "v1"


def kind_of_label(label: Any) -> str:
    """The scheme a leaf CLAIMS. No label means v1 (every leaf written before schemes were recorded). A label this
    room does not know is `unknown`: `unwrap_key_scheme` refuses it, so such a grant cannot be opened."""
    if label is None or label == SCHEME_V1:
        return "v1"
    if label == SCHEME_V2:
        return "v2"
    return "unknown"


def _hex_bytes(value: Any) -> Optional[bytes]:
    try:
        return bytes.fromhex(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


def _b64_bytes(value: Any) -> Optional[bytes]:
    """Decoded the way `unwrap_keyring_entry` does (`base64.b64decode`, not strict), so a value it opens reads here."""
    try:
        raw = base64.b64decode(value) if isinstance(value, str) and value else b""
        return raw or None             # non-strict decode drops junk characters: nothing left is nothing to read
    except (binascii.Error, ValueError, TypeError):
        return None


def entry_book(e: Any) -> str:
    """The book a delivered keyring entry names (`bookUUID`, or `book_uuid` as `unwrap_keyring_entry` also accepts)."""
    return str((e.get("bookUUID") or e.get("book_uuid") or "") if isinstance(e, dict) else "")


def packet2_rows(join_response: Any) -> list:
    """One row per keyring entry the custodian delivered inline in the join response."""
    entries = join_response.get("keyring") if isinstance(join_response, dict) else None
    rows = []
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict):
            continue
        sealed = _b64_bytes(e.get("sealed_key_b64"))
        claimed = kind_of_label(e.get("scheme"))
        actual = kind_of_bytes(sealed) if sealed is not None else "unreadable"
        rows.append({"book": entry_book(e)[:8], "label": str(e.get("book_label") or "")[:80],
                     "claimed": claimed, "actual": actual,
                     "match": sealed is not None and claimed == actual})
    return rows


def grant_summary(grants: Any, own_public_hex: Optional[str]) -> dict:
    """Counts for ONE merged grants envelope. `own` is this identity's own grant: v1, v2, none, unreadable, mismatch
    (label and bytes disagree) or unknown_label (a scheme this room cannot open). Matching is EXACT on lowercase hex,
    as `keygrants.grant_for` does: a grant keyed by an uppercase key is not this identity's grant."""
    entries = grants.get("grants") if isinstance(grants, dict) else None
    schemes = grants.get("schemes") if isinstance(grants, dict) and isinstance(grants.get("schemes"), dict) else {}
    out = {"recipients": 0, "v2": 0, "v1": 0, "unreadable": 0, "mismatch": 0, "unknown_label": 0, "other_v1": 0,
           "own": "none"}
    own = str(own_public_hex or "").lower()
    for recipient, wrapped in (entries.items() if isinstance(entries, dict) else []):
        if not wrapped:                      # an empty value is "no grant" (`grant_for` reads it so)
            continue
        out["recipients"] += 1
        mine = bool(own) and recipient == own
        raw = _hex_bytes(wrapped)
        if raw is None:
            out["unreadable"] += 1
            if mine:
                out["own"] = "unreadable"
            continue
        actual = kind_of_bytes(raw)
        claimed = kind_of_label(schemes.get(recipient))
        if claimed == "unknown":
            out["unknown_label"] += 1
        elif claimed != actual:
            out["mismatch"] += 1
        out[actual] += 1
        if actual == "v1" and not mine:
            out["other_v1"] += 1
        if mine:
            out["own"] = "unknown_label" if claimed == "unknown" else (actual if claimed == actual else "mismatch")
    return out


def own_grant_is_v1(grants: Any, own_public_hex: str) -> bool:
    """Whether ONE leaf holds v1 bytes for this identity, whatever its label says. False for a leaf that has no
    readable grant to it. Never raises on a malformed leaf."""
    entries = grants.get("grants") if isinstance(grants, dict) else None
    raw = _hex_bytes(entries.get(own_public_hex)) if isinstance(entries, dict) else None
    return raw is not None and kind_of_bytes(raw) == "v1"


def hybrid_entry_status(principal: Any, own_public_hex: Optional[str]) -> Optional[str]:
    """What a custodian would find when it looks up this identity's published hybrid key, by the rule
    `keydelivery.deliverable_hybrid_key` applies: a candidate is an `enc_keys[]` entry of scheme `x25519+ml-kem-1024`,
    a derivation in the delivery tiers, a 1600-byte key whose X25519 half equals the identity's enc key. The FIRST tier
    holding any candidate decides and must hold exactly one distinct key.

    The paths that actually seal (`join_keyring_entry`, `deliver_key`) go through `_sealing_choice`, which FAILS CLOSED:
    a principal carrying ANY entry on the PQ-seed derivation, qualifying or not, is sealed v2 to its single qualifying
    PQ-seed key or not at all (`KeyDeliveryError`), never v1 and never to an own-seed key. That state is `refused`.

    Returns `pq_seed`, `own_seed` (the transition tier), `ambiguous` (an own-seed tier with two keys: sealed v1),
    `refused` (delivery to this identity is blocked), `none`, or None when the principal could not be read at all."""
    if not isinstance(principal, dict):
        return None
    entries = principal.get("enc_keys")
    own = str(own_public_hex or "").lower()
    carries_pq = any(isinstance(e, dict) and e.get("derivation") == DERIVATION_PQ_SEED
                     for e in (entries if isinstance(entries, list) else []))
    for tier, label in (("pq_seed", DERIVATION_PQ_SEED), ("own_seed", DERIVATION_OWN_SEED)):
        keys = set()
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict) or e.get("scheme") != ENTRY_SCHEME or e.get("derivation") != label:
                continue
            k = e.get("key")
            if isinstance(k, str) and len(k) == HYBRID_KEY_HEX_LEN and own and k[:64].lower() == own \
                    and _hex_bytes(k) is not None:
                keys.add(k.lower())
        if keys:
            if carries_pq and (tier != "pq_seed" or len(keys) != 1):
                return "refused"
            return tier if len(keys) == 1 else "ambiguous"
    return "refused" if carries_pq else "none"


def _verdicts(*, born_native: bool, pq_words_present: Optional[bool], hybrid: Optional[str],
              packet2: list, books: list, grants_notes: Iterable = ()) -> list:
    v: list = []

    def add(level: str, text: str) -> None:
        v.append({"level": level, "text": text})

    if not born_native:
        add("warn", "This identity was not born post-quantum native: its encryption key comes from its account words, "
                    "so what is sealed to it is v1 unless it was re-granted with a hybrid key.")
    elif not pq_words_present:
        add("warn", "Born post-quantum native, but its PQ words are not on this machine: grants sealed to its PQ key "
                    "stay closed until it is restored with both phrases.")
    else:
        add("ok", "Born post-quantum native, with its PQ words on this machine.")
    if hybrid == "pq_seed":
        add("ok", "Its principal record publishes one hybrid public key on the PQ-seed derivation, which matches its "
                  "encryption key: a custodian seals v2 to it.")
    elif hybrid == "own_seed":
        add("warn", "Its principal record publishes a hybrid key on the older own-seed derivation (the transition "
                    "tier): a custodian still seals v2 to it, but it is not on the PQ-seed derivation.")
    elif hybrid == "refused":
        add("fail", "Its principal record carries a PQ-seed encryption entry but no single PQ-seed key qualifies "
                    "(scheme, 1600 bytes, X25519 half equal to its encryption key): a custodian refuses to deliver "
                    "keys to it, never sealing v1. New grants to this identity are blocked until it is fixed.")
    elif hybrid == "ambiguous":
        add("warn", "Its principal record publishes more than one distinct hybrid key in the deciding tier: a "
                    "custodian then seals v1, never guessing.")
    elif hybrid == "none":
        add("warn", "Its principal record publishes no usable hybrid key (scheme, derivation, 1600 bytes, X25519 half "
                    "equal to its encryption key): a custodian looking it up seals v1.")
    else:
        add("unknown", "Its principal record could not be read, so the published hybrid key was not checked.")
    inline_books = {r["book"] for r in packet2}
    if not packet2:
        add("unknown", "No inline keyring in the join response: nothing to check there.")
    else:
        v1 = sum(1 for r in packet2 if r["actual"] == "v1")
        bad = sum(1 for r in packet2 if not r["match"])
        if bad:
            add("fail", f"{bad} delivered keyring entr{'y' if bad == 1 else 'ies'} where the scheme label disagrees "
                        f"with the sealed bytes, names a scheme this room cannot open, or does not read.")
        if v1 and born_native:
            add("fail", f"A born-native identity holds {v1} v1 keyring entr{'y' if v1 == 1 else 'ies'}: the room "
                        f"refuses these on join, so this should be 0.")
        elif v1:
            add("warn", f"{v1} of {len(packet2)} delivered keyring entries are v1 (X25519 only).")
        elif not bad:
            add("ok", f"All {len(packet2)} delivered keyring entries are v2 (X25519 + ML-KEM-1024), by label and bytes.")
    if list(grants_notes):
        add("unknown", "The grants could not all be read (see grants_notes): an own grant that is v1, mislabelled or "
                       "unreadable could sit in the part that was not read, so this is not a clean bill.")
    if not books and not packet2:
        add("unknown", "No books were visible to check.")
    for b in books:
        g = b.get("grants")
        name = b["label"] or b["book"]
        if g is None:
            # the first key per book rides only in the join response and has no grants leaf: nothing to read is not
            # "not visible", and its scheme is already judged above
            if b["book"] not in inline_books:
                add("unknown", f"{name}: its grants are not visible to this identity.")
            continue
        if g["mismatch"] or g["unreadable"]:
            add("fail", f"{name}: {g['mismatch']} grant label(s) disagree with their bytes, {g['unreadable']} unreadable.")
        if g["own"] == "v2":
            add("ok", f"{name}: this identity's own grant is v2.")
        elif g["own"] == "v1":
            add("warn", f"{name}: this identity's own grant is v1.")
        elif g["own"] == "unknown_label":
            add("fail", f"{name}: this identity's own grant names a wrap scheme this room cannot open, so it cannot be "
                        f"read.")
        elif g["own"] == "none":
            add("unknown", f"{name}: no grant to this identity is visible in the grants leaf.")
        elif g["own"] not in ("mismatch", "unreadable"):
            add("warn", f"{name}: this identity's own grant is {g['own']}.")
        if g["unknown_label"] and g["own"] != "unknown_label":
            add("warn", f"{name}: {g['unknown_label']} other grant(s) name a wrap scheme this room cannot open.")
        if g["other_v1"] > 0:
            add("warn", f"{name}: {g['other_v1']} other recipient(s) hold this book's key under v1 (X25519 only); a "
                        f"chain's home key escrow is one, and that path is not post-quantum until PQ4.")
    return v


def build(*, born_native: bool, pq_words_present: bool, hybrid: Optional[str],
          join_response: Any, grants_by_book: Iterable, own_public_hex: Optional[str],
          grants_notes: Iterable = ()) -> dict:
    """The status for one identity. `grants_by_book` is `(book_uuid, label, merged_grants_or_None)` triples."""
    p2 = packet2_rows(join_response)
    books = []
    for book, label, merged in grants_by_book:
        books.append({"book": str(book)[:8], "label": str(label or "")[:80],
                      "grants": None if merged is None else grant_summary(merged, own_public_hex)})
    words = bool(pq_words_present) if born_native else None     # PQ words only mean something for a born-native one
    notes = [str(n) for n in grants_notes]
    verdicts = _verdicts(born_native=born_native, pq_words_present=words, hybrid=hybrid, packet2=p2, books=books,
                         grants_notes=notes)
    worst = "fail" if any(x["level"] == "fail" for x in verdicts) else (
        "warn" if any(x["level"] == "warn" for x in verdicts) else (
            "unknown" if any(x["level"] == "unknown" for x in verdicts) else "ok"))
    return {"born_native": bool(born_native), "pq_words_present": words,
            "published_hybrid_key": hybrid,
            "delivered_keyring": p2, "books": books, "verdicts": verdicts, "overall": worst,
            "note": "Structure only: this reads scheme labels and the first bytes of sealed keys. It does not prove "
                    "the ML-KEM cryptography is correct, and a book whose grants this identity cannot read is "
                    "reported as not visible, never guessed."}
