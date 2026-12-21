"""Post-quantum native identities in the room (post-quantum design PD1, PD2, PD6; build plan N5).

An identity the room creates from now on is BORN PQ-NATIVE: beside its account words (which sign) it holds a separate
24-word PQ seed, and its whole encryption identity (the X25519 `enc_key` and the ML-KEM-1024 key) comes from that seed
alone (`mnem_core.pq_seed`). The identity record carries the born-native marker (`pq_native: {since}`), written only by a
minting path, and its join keys record `enc_derivation` = the PQ-seed label.

This module is the room's one place for that rule:

- `born_native(rec, keys)`: the marker, or keys that say their enc key comes from the PQ seed (never inferred from whether
  PQ words exist: a bound operator identity has PQ words and an account-seed enc key);
- `new_pq_keys(account_public)`: mint a PQ seed for a new identity and derive its enc key and hybrid entry from it;
- `reader_private(keys, pq_words, born)`: the private key grants are opened with. A born-native identity opens with the
  96-byte bundle from its PQ seed ALONE (checked to give its enc key), and refuses without it;
- `v1_keyring_entries(resp)`: Packet 2's keyring entries that were not sealed v2 (fail closed for a born-native joiner).

Words are handled in process only: no function here logs, prints or returns them in a message, and every refusal is a
fixed sentence raised outside the `except` that caught a library error (no exception text rides along).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

#: The `enc_derivation` of an enc key derived from the PQ seed, and the label of its `enc_keys[]` entry. Frozen in
#: `mnem_core.pq_seed.ENC_DERIVATION_PQ_SEED`; literal here so a room module imports light (tests pin them equal).
PQ_LABEL = "hkdf-sha256(pq-seed)/mnem-pq-enc-hybrid/v1"
#: The backup kind a born-native identity's ack must cover beside the account seed and the enc key.
PQ_SEED_KIND = "pq_seed"
PQ_WORDS = 24

#: The backup gate's warning (design PD6), shown before the PQ words and again before anything is sent.
PD6_WARNING = ("These 24 words are the only key to this identity's protected books from today, and to its signature. "
               "If you lose them, nothing can recover them: you could not open those books, and from about a day after "
               "they are bound you could not sign anything the archive accepts. You would need a new identity. Keep "
               "your old words too: they still open everything from before today.")

#: What a born-native identity restored from its account words ALONE can and cannot do (build plan N5).
ACCOUNT_WORDS_ONLY = ("restored from your account words alone: your signing is back. Your encryption key came from your "
                      "24 PQ words, so the grants sealed to it stay closed until you give them (restore again with both "
                      "phrases, or from your encrypted backup file, which carries both). Until then this identity opens "
                      "only what was sealed to the key your account words make, which for an identity made with PQ "
                      "words is usually nothing.")

#: Packet 2's refusal for a born-native identity (design PD1, the fail-closed rule).
V1_PACKET2 = ("the custodian's answer seals {n} book key(s) to this identity without the post-quantum (v2) scheme "
              "({books}). This identity was born post-quantum native, so a v1 seal is refused: nothing was stored. "
              "Ask your custodian to seat you again with a toolbox that seals v2.")


class PqRefused(Exception):
    """A plain refusal (no word, no key in the message)."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _words(text) -> str:
    return " ".join(str(text or "").split()).lower()


def pq_derived(keys) -> bool:
    """True when the join keys record their enc key as derived from the PQ seed."""
    return isinstance(keys, dict) and keys.get("enc_derivation") == PQ_LABEL


def born_native(rec, keys=None) -> bool:
    """The identity record's born-native marker, or join keys whose enc key comes from the PQ seed."""
    try:
        from mnem_core import operator_vault as ov
        if isinstance(rec, dict) and ov.is_pq_native(rec):
            return True
    except Exception:  # noqa: BLE001 — a record that does not read is judged by its keys alone
        pass
    return pq_derived(keys)


def pq_identity_for(pq_words: str, enc_public_hex: Optional[str] = None):
    """`mnem_core.pq_seed.PqIdentity` of `pq_words`, or None when they are not a PQ seed or (with `enc_public_hex`) do
    not give that enc key. Never raises, never echoes."""
    ident = None
    try:
        from mnem_core.pq_seed import derive_pq_identity
        ident = derive_pq_identity(_words(pq_words))
    except Exception:  # noqa: BLE001 — the reason may quote the words
        ident = None
    if ident is None:
        return None
    if enc_public_hex is not None and ident.x25519_public.hex() != str(enc_public_hex).lower():
        return None
    return ident


def new_pq_keys(account_public: bytes) -> dict:
    """Mint a PQ seed for a new identity: `{pq_words, enc_private_hex, enc_public_hex, enc_derivation, entry,
    pq_native}`. The account's own words are refused as the PQ seed by public key (`pq_seed_enc_key_entry`)."""
    from mnem_core.pq_seed import derive_pq_identity, pq_seed_enc_key_entry
    from mnem_core.seed_words import new_mnemonic
    words = new_mnemonic()
    if len(words.split()) != PQ_WORDS:
        raise PqRefused("the PQ seed must be a separate 24-word phrase")
    ident = derive_pq_identity(words)
    entry = pq_seed_enc_key_entry(words, account_public=bytes(account_public), enc_key_hex=ident.x25519_public.hex())
    out = {"pq_words": words, "enc_private_hex": ident.x25519_private.hex(),
           "enc_public_hex": ident.x25519_public.hex(), "enc_derivation": PQ_LABEL, "entry": entry,
           "pq_native": {"since": now_iso()}}
    del ident, words
    return out


def entry_for(pq_words: str, *, account_public: bytes, enc_public_hex: str) -> Optional[dict]:
    """The PQ-seed `enc_keys[]` entry of `pq_words` for this account and enc key, or None (not a PQ seed, the account's
    own seed, or another enc key). Never raises, never echoes."""
    entry = None
    try:
        from mnem_core.pq_seed import pq_seed_enc_key_entry
        entry = pq_seed_enc_key_entry(_words(pq_words), account_public=bytes(account_public),
                                      enc_key_hex=str(enc_public_hex).lower())
    except Exception:  # noqa: BLE001
        entry = None
    return entry


def reader_private(keys: dict, *, born: bool, pq_words: Optional[str]) -> bytes:
    """The private key the identity's grants open with. A born-native identity: the 96-byte bundle from its PQ seed
    ALONE, after checking that the seed gives its enc key (`PqRefused` when the words are missing or do not). Otherwise
    `mnem_core.recipient_keys.recipient_private`, as before (the account-seed bundle when it derives, else 32 bytes)."""
    if not born:
        from content.recipient_keys import recipient_private
        return recipient_private(keys)
    if not pq_words:
        raise PqRefused("this identity was born post-quantum native and its PQ words are not on this machine: the "
                        "grants sealed to its PQ-seed key stay closed until its 24 PQ words are given")
    ident = pq_identity_for(pq_words, keys.get("enc_public_hex"))
    if ident is None:
        raise PqRefused("this identity's PQ words do not give its enc key; refusing to open its keys with them")
    return ident.private_bundle


def v1_keyring_entries(resp) -> list:
    """The book ids of Packet 2's keyring entries that are NOT sealed v2 (`scheme`), for a born-native joiner."""
    from mnem_core.keywrap import WRAP_SCHEME_V2
    ring = resp.get("keyring") if isinstance(resp, dict) else None
    if ring is not None and not isinstance(ring, list):
        return ["?"]                    # a keyring that is not a list is not a v2 keyring: fail closed
    bad = []
    for e in ring if isinstance(ring, list) else []:
        if not isinstance(e, dict):
            bad.append("?")
        elif e.get("scheme") != WRAP_SCHEME_V2:
            bad.append(str(e.get("bookUUID") or e.get("book_uuid") or "?"))
    return bad


def published_pq_entry(principal) -> Optional[dict]:
    """The ONE PQ-seed `enc_keys[]` entry a published principal carries (`{scheme, key, derivation}`), or None."""
    entries = principal.get("enc_keys") if isinstance(principal, dict) else None
    found = [e for e in entries or [] if isinstance(e, dict) and e.get("derivation") == PQ_LABEL] \
        if isinstance(entries, list) else []
    return found[0] if len(found) == 1 else None


def carries_pq_entry(principal) -> bool:
    entries = principal.get("enc_keys") if isinstance(principal, dict) else None
    return isinstance(entries, list) and any(isinstance(e, dict) and e.get("derivation") == PQ_LABEL for e in entries)
