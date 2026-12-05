"""Key handoff for the read boundary — seal a content key TO a recipient principal.

Content is sealed once with a symmetric content key. To let a LISTENER read it, that content
key is sealed to the listener's encryption public key — only the holder of the matching
private key can unwrap it. This is the read-boundary handoff that makes Eval-2 ("download content
uploaded by another user") work: granting read == handing over a key only the recipient can open.

Scheme — a sealed box (anonymous sender, recipient-only-open): a fresh **ephemeral** X25519 keypair
per seal → ECDH with the recipient's public key → HKDF-SHA256 → ChaCha20-Poly1305 over the secret,
with the ephemeral public key (+ optional `context`) as AAD. Substrate principals *sign* with
sr25519/ed25519; for encryption a principal advertises an X25519 key (principal.keys[], open
schemes) — this wraps to that.

Security properties (audited): this provides **confidentiality to the recipient only** — NOT sender
authentication and NOT, by itself, binding to a specific content object. Anyone who knows a listener's
public key can seal *some* key to them. To bind a wrapped key to the content/channel it unlocks, pass
that identity (e.g. the channel id or kuri) as `context`; to prove WHO granted read, have the granting
actant sign the grant on-chain. The content itself is independently bound to its channel by the C2
`seal(..., context=...)` AAD, so a substituted key can't silently decrypt the wrong content.
"""
from __future__ import annotations

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_LEN = 32
NONCE_LEN = 12
INFO = b"mnem-archivist/keywrap/v1"


class KeyUnwrapError(Exception):
    """Wrong recipient key, malformed input, or a tampered wrapped key."""


def _raw_priv(p: X25519PrivateKey) -> bytes:
    return p.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                           serialization.NoEncryption())


def _raw_pub(p: X25519PublicKey) -> bytes:
    return p.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


#: How an identity's X25519 key is derived from its 12 words (key-recovery-audit R2). `seed` is the
#: substrate sr25519 MINI SECRET of the mnemonic (what `subkey inspect` prints as "Secret seed"; py
#: `Keypair.create_from_mnemonic(m).seed_hex`), so the key can be rebuilt with any substrate tool + HKDF.
ENC_DERIVATION = "hkdf-sha256(sr25519-mini-secret)/mnem-enc-x25519/v1"
_ENC_SALT = b"mnem/identity"
_ENC_INFO = b"mnem/enc-x25519/v1"


def derive_recipient_keypair(seed: bytes) -> tuple[bytes, bytes]:
    """An identity's X25519 keypair DERIVED from its sr25519 mini secret → (private, public), raw 32 bytes
    each. Deterministic: the same 12 words give the same key, so the words alone recover the identity.
    Domain-separated from signing (own salt + info), so the enc key reveals nothing about the signer."""
    if not isinstance(seed, (bytes, bytearray)) or len(seed) != 32:
        raise ValueError("seed must be the 32-byte sr25519 mini secret")
    raw = HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=_ENC_SALT, info=_ENC_INFO).derive(bytes(seed))
    priv = X25519PrivateKey.from_private_bytes(raw)
    return _raw_priv(priv), _raw_pub(priv.public_key())


def generate_recipient_keypair() -> tuple[bytes, bytes]:
    """A recipient (listener) X25519 encryption keypair → (private, public), raw 32 bytes each."""
    priv = X25519PrivateKey.generate()
    return _raw_priv(priv), _raw_pub(priv.public_key())


def _derive(shared: bytes, eph_pub: bytes, recipient_pub: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=None,
                info=INFO + eph_pub + recipient_pub).derive(shared)


def seal_key_to(secret: bytes, recipient_public: bytes, *, context: bytes = b"") -> bytes:
    """Seal `secret` (e.g. a 32-byte content key) to a recipient's X25519 public key. Only the holder
    of the matching private key can unwrap, and only with the same `context` (AAD — bind the wrap to
    its content/channel id). Returns ``ephemeral_pub(32) || nonce(12) || ct+tag``."""
    if len(recipient_public) != KEY_LEN:
        raise ValueError(f"recipient_public must be {KEY_LEN} bytes, got {len(recipient_public)}")
    recipient = X25519PublicKey.from_public_bytes(recipient_public)
    eph = X25519PrivateKey.generate()
    eph_pub = _raw_pub(eph.public_key())
    key = _derive(eph.exchange(recipient), eph_pub, recipient_public)
    nonce = os.urandom(NONCE_LEN)
    ct = ChaCha20Poly1305(key).encrypt(nonce, bytes(secret), eph_pub + context)  # AAD: ephemeral pub + context
    return eph_pub + nonce + ct


def unwrap_key(wrapped: bytes, recipient_private: bytes, *, context: bytes = b"") -> bytes:
    """Unwrap a sealed key with the recipient's X25519 private key (and matching `context`). Raises
    ``KeyUnwrapError`` on a wrong key, malformed/attacker-supplied input, or tampering."""
    if len(recipient_private) != KEY_LEN:
        raise ValueError(f"recipient_private must be {KEY_LEN} bytes, got {len(recipient_private)}")
    if len(wrapped) < KEY_LEN + NONCE_LEN:
        raise KeyUnwrapError("wrapped key too short")
    eph_pub, nonce, ct = wrapped[:KEY_LEN], wrapped[KEY_LEN:KEY_LEN + NONCE_LEN], wrapped[KEY_LEN + NONCE_LEN:]
    priv = X25519PrivateKey.from_private_bytes(recipient_private)
    # eph_pub is attacker-controlled (it rides the wrapped blob): a low-order point / bad input makes
    # from_public_bytes or exchange() raise ValueError — surface it as the documented KeyUnwrapError.
    try:
        shared = priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
        key = _derive(shared, eph_pub, _raw_pub(priv.public_key()))
        return ChaCha20Poly1305(key).decrypt(nonce, ct, eph_pub + context)
    except (InvalidTag, ValueError) as exc:
        raise KeyUnwrapError("unwrap failed (wrong recipient key, malformed input, or tampered)") from exc
