"""Seal a short secret to a RECIPIENT RECORD by the post-quantum delivery rule (build plan N3b, design PD1).

The archivist's sealers that are not key grants (a cleanup command, a push capability, an app secret, a live
stream key, a machine-ask answer) seal small payloads with `keywrap.seal_key_to`. This module is their ONE scheme
choice, over mnem-core's `keydelivery.seal_to_recipient`:

  - a recipient RECORD (a verified principal, or any record with `enc_key` and `enc_keys[]`) is sealed v2
    (X25519 + ML-KEM-1024, `keywrap.seal_key_to_v2`) to its single qualifying PQ-seed hybrid key, and is NEVER
    sealed v1 when it carries a PQ-seed entry (`KeyDeliveryError`: the caller defers, as for an unverified
    principal); a record without one gets v2 to an old-label key [transition], else v1;
  - raw 32-byte X25519 bytes (the pre-N3b shape) are sealed v1. Core cannot see a raw key's entries, so callers
    pass the record; raw bytes stay only for recipients that have no record (a key read from a file).

`seal_to(...)` returns `(blob, scheme)`: `scheme` is `keywrap.WRAP_SCHEME_V2` for a v2 seal and None for v1, so a
leaf records `scheme` only when it is v2 and a v1 leaf keeps its earlier, byte-compatible shape. Readers open with
`keywrap.unwrap_key_scheme(blob, private, scheme=leaf.get("scheme"), context=...)`.
"""
from __future__ import annotations

from typing import Any, Optional, Tuple

from mnem_core import keywrap   # the module itself (content.keywrap is a re-export copy)
from .keydelivery import KeyDeliveryError, carries_pq_seed_entry, seal_to_recipient
from .keywrap import WRAP_SCHEME_V2


def recipient_enc_key(recipient: Any) -> bytes:
    """The recipient's 32-byte X25519 `enc_key` (raw bytes, or a record's `enc_key` hex). ValueError if none."""
    if isinstance(recipient, (bytes, bytearray)):
        return bytes(recipient)
    if isinstance(recipient, dict) and isinstance(recipient.get("enc_key"), str):
        return bytes.fromhex(recipient["enc_key"])
    raise ValueError("the recipient is neither a 32-byte X25519 key nor a record carrying an enc_key")


def seal_to(payload: bytes, recipient: Any, *, context: bytes = b"", hybrid: bool = True,
            what: str = "the payload") -> Tuple[bytes, Optional[str]]:
    """`(sealed blob, scheme or None)` for `payload` sealed to `recipient` (a record, or raw X25519 bytes: v1).
    Raises `KeyDeliveryError` rather than sealing v1 to a record carrying a PQ-seed entry."""
    if isinstance(recipient, (bytes, bytearray)):
        return keywrap.seal_key_to(payload, bytes(recipient), context=context), None
    enc = recipient_enc_key(recipient)
    return seal_to_recipient(
        enc.hex(), recipient,
        seal_v1=lambda: (keywrap.seal_key_to(payload, enc, context=context), None),
        seal_v2=lambda hybrid_public: (keywrap.seal_key_to_v2(payload, hybrid_public, context=context),
                                       WRAP_SCHEME_V2),
        hybrid=hybrid, what=what)


__all__ = ["KeyDeliveryError", "carries_pq_seed_entry", "recipient_enc_key", "seal_to"]
