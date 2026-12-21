"""The one sealed container for the person's handover package, the agent's move package and the custodian's environment package (HO2).

Machine-agents design §6.2 and §6.6: ONE container format, ONE sealing code, three contents (`kind`).

    header (public)   format, version, kind (person-handover | agent-move | custodian-env), the Argon2id parameters and salt,
                      the cipher and nonce, the creation time
    ciphertext        {manifest, backup} sealed with a key derived from a passphrase THE PERSON CHOSE

* WHERE THIS RUNS. The design says the package is built in the person's own browser. This module is the Python side: the room's
  local server seals and opens with it, so the passphrase reaches the local server process (this computer, 127.0.0.1) and no
  further. That is acceptable because the room is local and the person's own, the passphrase is held only for the call and never
  logged, stored or returned, and no AI session handles it. A browser-side counterpart (Argon2id in WASM; WebCrypto has none) is
  REMAINING work; it must match the byte rules below.
* The key comes from the passphrase alone (Argon2id, memory-hard, parameters named in the header and floored AND capped when read,
  so a header edited to cheapen or to blow up the derivation is refused). The package opens BEFORE any identity exists.
* The AEAD (ChaCha20-Poly1305) binds the whole header as additional data: an edited header or ciphertext does not open. A wrong
  passphrase and a tampered file fail the SAME way (`CannotOpen`). BYTE RULE, for any other implementation: the additional data is
  `json.dumps(header_without_ciphertext, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")`; the package
  fingerprint is sha256 of the same rule applied to the WHOLE container (ciphertext included), lowercase hex.
* The manifest is public data only and an ALLOWLIST of fields per kind. The backup is the ENCRYPTED backup file the room already
  makes: an allowlist of its keys, nothing else. Both are checked at seal AND again at open (a package made elsewhere, e.g. in a
  browser, must not smuggle plaintext into what the room then uses). A recovery-phrase scan over every value is a best-effort
  backstop (BIP-39 checksum windows after one level of base64/hex decoding), not the control: the allowlist is.
* The passphrase has a long minimum (`MIN_PASSPHRASE_CHARS`); `generate_passphrase()` is the optional generator. The rule is a
  floor, not a strength meter (`abcdefghabcdefgh` passes it): the generator is the recommended path.
* Opening names the DOOR it is opened at (`door`): a package of another kind is refused before any derivation.
* No mention here of wiping memory: Python cannot promise that. This module never prints, logs or stores the passphrase or the
  opened contents, and its errors never carry either. One open derives at a time (a lock), because a crafted header may ask for
  the ceiling's memory.
"""
from __future__ import annotations

import base64
import binascii
import codecs
import hashlib
import json
import logging
import os
import re
import stat
import secrets
import tempfile
import threading
from contextlib import contextmanager
import unicodedata
import urllib.parse
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

try:  # the room's dependencies bring it (substrate libraries); without it the backstop scan is stricter, never off
    from bip39 import bip39_validate as _bip39_validate
except Exception:  # noqa: BLE001
    _bip39_validate = None

FORMAT = "mnem-sealed-package"
VERSION = 1
KINDS = ("person-handover", "agent-move", "custodian-env")
CIPHER = "chacha20poly1305"
KDF = "argon2id"

MIN_PASSPHRASE_CHARS = 16          # "5 random words or 16 characters equivalent" (design §6.2); the minimum, never a ceiling
MIN_DISTINCT_CHARS = 8
MAX_PLAINTEXT_BYTES = 8 * 1024 * 1024
MAX_CONTAINER_BYTES = 12 * 1024 * 1024

# "Set high" (design §6.4). Opening accepts nothing below the floor and nothing above the ceiling (twice the default).
DEFAULT_PARAMS = {"memory_kib": 262144, "iterations": 3, "lanes": 4}   # 256 MiB
FLOOR_PARAMS = {"memory_kib": 65536, "iterations": 2, "lanes": 1}      # 64 MiB: below this a file is refused
CEILING_PARAMS = {"memory_kib": 524288, "iterations": 6, "lanes": 8}   # 512 MiB

_GENERATOR_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"                # no l, o, 0, 1, i
_DERIVE_LOCK = threading.Lock()
#: a derivation waits at most this long for its turn, and at most MAX_WAITING may queue: a pile-up becomes `PackageBusy`
DERIVE_WAIT_SECONDS = 60.0
MAX_WAITING = 4
_WAITING = [0]
_WAITING_LOCK = threading.Lock()
MAX_PASSPHRASE_CHARS = 1024
MAX_BACKUP_CIPHERTEXT_BYTES = 4096
_ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
HEADER_KEYS = {"format", "version", "kind", "kdf", "cipher", "created_at", "ciphertext"}
KDF_KEYS = {"name", "salt", "memory_kib", "iterations", "lanes"}
CIPHER_KEYS = {"name", "nonce"}


class PackageError(Exception):
    """Base: the message is fixed text, never the passphrase and never content."""


class InvalidPassphrase(PackageError):
    pass


class PassphraseTooShort(InvalidPassphrase):
    pass


class ForbiddenContent(PackageError):
    pass


class UnsupportedContainer(PackageError):
    pass


class PackageBusy(PackageError):
    """Too many derivations waiting (or one waited too long): try again."""


class WrongDoor(PackageError):
    pass


class CannotOpen(PackageError):
    """A wrong passphrase and an edited file are the same answer."""

    def __init__(self) -> None:
        super().__init__("this package does not open (wrong passphrase, or the file was changed)")


# ---------------------------------------------------------------- the passphrase

def normalise_passphrase(passphrase: Any) -> bytes:
    """NFKC so the same typed text derives the same key on any keyboard, then UTF-8. Text only, at most MAX_PASSPHRASE_CHARS
    before AND after NFKC; a lone surrogate or any non-str is refused with a fixed error. The refusal is raised AFTER leaving
    the `except`, so no exception object (which would hold the passphrase) is chained to it."""
    if not isinstance(passphrase, str) or len(passphrase) > MAX_PASSPHRASE_CHARS:
        raise InvalidPassphrase("the passphrase must be text of a sensible length")
    raw = None
    try:
        text = unicodedata.normalize("NFKC", passphrase)
        if len(text) <= MAX_PASSPHRASE_CHARS:
            raw = text.encode("utf-8")
    except UnicodeError:
        raw = None
    if raw is None:
        raise InvalidPassphrase("the passphrase must be valid text of a sensible length")
    return raw


def check_passphrase(passphrase: Any) -> None:
    """Refuse a short passphrase. The error states the rule, never the value."""
    raw = normalise_passphrase(passphrase)
    text = raw.decode("utf-8")
    if len(text) < MIN_PASSPHRASE_CHARS or len(set(text)) < MIN_DISTINCT_CHARS:
        raise PassphraseTooShort(
            f"the passphrase must be at least {MIN_PASSPHRASE_CHARS} characters with at least "
            f"{MIN_DISTINCT_CHARS} different ones: it is the whole defence of the package")


def generate_passphrase(groups: int = 5, size: int = 5) -> str:
    """The optional generator: `groups` groups of `size` random characters (5x5 of 31 = about 124 bits). The caller shows it
    to the person once; nothing here keeps it."""
    if type(groups) is not int or type(size) is not int or groups < 1 or size < 1 or groups * size < MIN_PASSPHRASE_CHARS \
            or groups * size > 256:
        raise ValueError("too short to be a passphrase here")
    return "-".join("".join(secrets.choice(_GENERATOR_ALPHABET) for _ in range(size)) for _ in range(groups))


# ---------------------------------------------------------------- what may go in: allowlists

_MAXSTR = 512
_URL = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?\Z")   # no userinfo, no query, no fragment

# a spec is: "str" | "url" | ("list", spec) | ("dict", {key: spec}) | ("any", spec, spec)
_COMMON = {
    "handle": "str", "room_version": "str", "deployments": ("list", "str"), "namespaces": ("list", "str"),
    "machines": ("list", ("any", "str", ("dict", {"nickname": "str"}))),
    "archives": ("list", ("dict", {"name": "str", "url": "url", "deployment": "str", "intake_url": "url"})),
}
MANIFEST_FIELDS = {
    "person-handover": dict(_COMMON),
    "agent-move": {**_COMMON, "address": "str", "archive": "str", "intake_url": "url", "role": "str", "department": "str",
                   "path": "str", "slug": "str", "seats": ("list", ("any", "str", ("dict", {"namespace": "str", "kind": "str"})))},
    "custodian-env": {**_COMMON, "custodian": "str", "tenant": "str", "environment": "str", "services": ("list", "str")},
}
# The backup's constants are PINNED to what readingroom/ui/static/keyfile.js itself writes ("const"), and its iterations to
# keyfile.js's accepted range ("range"). Pinned and exact-format values hold no free text, so they are left out of the word streams.
_KDF_FIELDS = {"name": ("const", "PBKDF2"), "hash": ("const", "SHA-256"), "iterations": ("range", 100000, 10000000),
               "salt": "b64salt16"}
_CIPHER_FIELDS = {"name": ("const", "AES-GCM"), "iv": "b64iv12"}
BACKUP_FIELDS = {
    "format": ("const", "mnem-identity-backup"), "version": ("const", 1), "archive": "str?", "label": "str?",
    "address": "str", "enc_public_hex": "hex64?", "created_at": "iso", "signer": ("const", "extension"), "ciphertext": "b64ct",
    "kdf": ("dict", _KDF_FIELDS), "cipher": ("dict", _CIPHER_FIELDS),
    # a born-post-quantum-native identity's file (build plan N5): its PQ words are INSIDE the ciphertext; the header says so
    "pq": ("const", True),
}
#: header fields a backup file may leave out
_OPTIONAL_BACKUP_FIELDS = {"signer", "pq"}
#: specs whose values are not scanned as free text: exact formats, pinned constants, numbers
_NO_TEXT_SPECS = {"hex64?", "b64salt16", "b64iv12", "b64ct", "iso", "int"}


def _safe_name(k: Any) -> str:
    """Name a refused field only when it LOOKS like a field name (never echo arbitrary text: it may be a recovery phrase)."""
    return repr(k) if isinstance(k, str) and re.fullmatch(r"[a-z_]{1,32}", k) else "an unknown field"


_HEX64 = re.compile(r"^(?:[0-9a-f]{64})?\Z")


def _b64_exact(value: Any, n: int) -> bool:
    if not isinstance(value, str) or len(value) > 64:
        return False
    ok = False
    try:
        ok = len(base64.b64decode(value, validate=True)) == n
    except (ValueError, binascii.Error):
        ok = False
    return ok


def _b64_len(value: Any, lo: int, hi: int) -> bool:
    if not isinstance(value, str) or len(value) > (hi * 4) // 3 + 8:
        return False
    ok = False
    try:
        ok = lo <= len(base64.b64decode(value, validate=True)) <= hi
    except (ValueError, binascii.Error):
        ok = False
    return ok


def _check_spec(value: Any, spec: Any, where: str) -> None:
    if spec == "str?":                           # the backup file writes String(x || ''): empty is legitimate there
        if not isinstance(value, str) or len(value) > _MAXSTR:
            raise ForbiddenContent(f"{where}: expected short text")
    elif spec == "iso":
        if not isinstance(value, str) or not _ISO.match(value):
            raise ForbiddenContent(f"{where}: expected a UTC time like 2026-12-13T00:00:00Z")
    elif spec == "hex64?":
        if not isinstance(value, str) or not _HEX64.match(value):
            raise ForbiddenContent(f"{where}: expected 64 lowercase hex characters (or empty)")
    elif spec == "b64salt16" or spec == "b64iv12":
        if not _b64_exact(value, 16 if spec == "b64salt16" else 12):
            raise ForbiddenContent(f"{where}: expected base64 of exactly {16 if spec == 'b64salt16' else 12} bytes")
    elif spec == "b64ct":
        ok = False
        try:
            ok = isinstance(value, str) and 16 <= len(base64.b64decode(value, validate=True)) <= MAX_BACKUP_CIPHERTEXT_BYTES
        except (ValueError, binascii.Error):
            ok = False
        if not ok:
            raise ForbiddenContent(f"{where}: the ciphertext is missing, unreadable or too large")
    elif spec == "str" or spec == "url":
        if not isinstance(value, str) or not value or len(value) > _MAXSTR:
            raise ForbiddenContent(f"{where}: expected short text")
        if spec == "url" and not _URL.match(value):
            raise ForbiddenContent(f"{where}: a plain address without a query, fragment or login")
    elif spec == "int":
        if type(value) is not int:
            raise ForbiddenContent(f"{where}: expected a number")
    elif isinstance(spec, tuple) and spec[0] == "const":
        if type(value) is not type(spec[1]) or value != spec[1]:
            raise ForbiddenContent(f"{where}: not the value the backup file format has")
    elif isinstance(spec, tuple) and spec[0] == "range":
        if type(value) is not int or not spec[1] <= value <= spec[2]:
            raise ForbiddenContent(f"{where}: a number outside the backup file format's range")
    elif spec[0] == "list":
        if not isinstance(value, list) or len(value) > 256:
            raise ForbiddenContent(f"{where}: expected a list")
        for i, v in enumerate(value):
            _check_spec(v, spec[1], f"{where}[{i}]")
    elif spec[0] == "dict":
        if not isinstance(value, dict):
            raise ForbiddenContent(f"{where}: expected an object")
        for k, v in value.items():
            if k not in spec[1]:
                raise ForbiddenContent(f"{where}: field {_safe_name(k)} is not allowed")
            _check_spec(v, spec[1][k], f"{where}.{k}")
    elif spec[0] == "any":
        errs = 0
        for s in spec[1:]:
            try:
                _check_spec(value, s, where)
                return
            except ForbiddenContent:
                errs += 1
        raise ForbiddenContent(f"{where}: not an allowed shape")
    else:
        raise ForbiddenContent(f"{where}: unknown rule")


_HEXSEED = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")
_B64KEY = re.compile(r"^[A-Za-z0-9+/_-]{43}=?\Z")          # 32 bytes as base64 (standard or url-safe alphabet)


def _looks_like_b64_seed(text: str) -> bool:
    """43 characters that look RANDOM, not a name or a path: both an uppercase and a lowercase letter, not both alphabets' extra
    symbols, and EITHER a digit OR at least four case changes (a lower letter then an upper one, or two uppercase in a row), which
    a name in Title-Case or lowercase never has by chance but a random string almost always does. MEASURED miss rate (13 Dec 2026):
    0 of 200,000 random 32-byte seeds missed in the standard alphabet and 0 of 200,000 in the url-safe one. (A digit-only rule
    missed 127 of 200,000; an earlier comment claiming 1e-10 was wrong.) 95% upper bound on the true rate: about 1.5e-5 per alphabet.
    A lowercase slug or path of the same length (`projects/portkey/archives/2026/12/notes-abc`) is never flagged; a mixed-case
    name WITH a digit is, which is the safe side."""
    t = text.strip()
    if not _B64KEY.match(t):
        return False
    std, url = bool(re.search(r"[+/]", t)), bool(re.search(r"[-_]", t))
    return (not (std and url) and re.search(r"[A-Z]", t) is not None and re.search(r"[a-z]", t) is not None
            and (re.search(r"[0-9]", t) is not None or len(re.findall(r"(?=[a-z][A-Z]|[A-Z]{2})", t)) >= 4))
_MAX_VIEWS = 48
#: Latin lookalikes in Cyrillic and Greek (a best-effort fold, not a full confusables table)
_HOMOGLYPHS = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ѕ": "s", "ј": "j", "ԁ": "d", "һ": "h",
    "А": "A", "Е": "E", "О": "O", "Р": "P", "С": "C", "У": "Y", "Х": "X", "І": "I",
    "α": "a", "ο": "o", "ρ": "p", "ν": "v", "ι": "i", "κ": "k", "τ": "t", "Ο": "O", "Α": "A", "Ε": "E"})


def _fold(text: str) -> str:
    """What a reader would see: NFKC (fullwidth), invisible format characters (zero-width, soft hyphen) removed, combining marks
    dropped, Cyrillic/Greek lookalikes mapped to Latin."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Cf")
    t = "".join(ch for ch in unicodedata.normalize("NFKD", t) if unicodedata.category(ch) != "Mn")
    return unicodedata.normalize("NFKC", t).translate(_HOMOGLYPHS)


class _Breaks(str):
    """The bad-bytes-as-breaks view: scanned for a phrase, never decoded further (its decodings repeat the ignore view's, and
    decoding them spends the shared view budget the deeper encodings need)."""


def _bytes_texts(raw: bytes):
    """Readable text a byte string may hold: UTF-8, UTF-16 (either order), UTF-8 with NULs stripped, or zlib of any of them."""
    blobs = [raw]
    try:
        d = zlib.decompressobj().decompress(raw, 1 << 20)
        if d:
            blobs.append(d)
    except zlib.error:
        pass
    for blob in blobs:
        for enc, data in (("utf-8", blob), ("utf-16-le", blob), ("utf-16-be", blob), ("utf-8", blob.replace(b"\x00", b""))):
            try:
                yield data.decode(enc)
            except (UnicodeError, ValueError):
                continue
        # one stray non-text byte must not hide the rest: also read it leniently. Dropping the bad bytes glues a stray
        # byte pair that happens to be a valid letter onto the last word (about one in ten), so the phrase's checksum
        # window fails: read it a second way where each bad byte is a word break instead.
        yield blob.decode("utf-8", errors="ignore")
        yield _Breaks(blob.decode("utf-8", errors="replace").replace("�", " "))


def _decoded_views(text: str, depth: int = 3, budget: Optional[list] = None):
    """What `text` decodes to through up to `depth` levels of base64 (either alphabet), base32 or hex (also with `0x`), each
    possibly UTF-16 or zlib-compressed."""
    budget = budget if budget is not None else [_MAX_VIEWS]
    t = text.strip()
    if depth <= 0 or len(t) < 16:
        return
    t2 = t[2:] if t[:2].lower() == "0x" else t
    decoders = (lambda x: base64.b64decode(x + "=" * (-len(x) % 4), validate=True),
                lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4)), bytes.fromhex,
                lambda x: base64.b32decode(x.upper() + "=" * (-len(x) % 8)))
    for dec in decoders:
        raw = None
        try:
            raw = dec(t2)
        except (ValueError, binascii.Error):
            raw = None
        if not raw:
            continue
        for out in _bytes_texts(raw):
            if budget[0] <= 0:
                return
            budget[0] -= 1
            yield out
            if not isinstance(out, _Breaks):
                yield from _decoded_views(out, depth - 1, budget)


def _views(text: str):
    """Every reading of one value worth scanning: folded, rot13, reversed, %XX- and \\uXXXX-decoded, and the encodings above."""
    base = _fold(text)
    seen = {base}
    forms = [base, _fold(codecs.encode(base, "rot13")), base[::-1]]
    if "%" in base:
        forms.append(_fold(urllib.parse.unquote(base)))
    if "\\u" in base:
        forms.append(_fold(re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), base)))
    for f in forms:
        if f not in seen or f is base:
            seen.add(f)
            yield f
    budget = [_MAX_VIEWS]
    for f in (base, base[::-1]):
        for v in _decoded_views(f, 3, budget):
            yield _fold(v)


def _tokens(text: str, camel: bool = True, keep_short: bool = True) -> list[str]:
    """Lowercase letter-runs; CamelCase split on request; short ones (under 3 letters) dropped when not `keep_short`."""
    if camel:
        text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    toks = [t for t in re.split(r"[^a-z]+", text.lower()) if t]
    return toks if keep_short else [t for t in toks if len(t) >= 3]


_WORDS: Optional[frozenset] = None
_WARNED = False


def _wordlist() -> frozenset:
    """The English BIP-39 list from the vendored `content` package; empty when it cannot be read (the edge rule is then off and
    the scan is exactly what it was)."""
    global _WORDS
    if _WORDS is None:
        try:
            import content
            with open(os.path.join(os.path.dirname(content.__file__), "wordlists", "bip39_english.txt"), encoding="utf-8") as f:
                _WORDS = frozenset(w.strip() for w in f if w.strip())
        except (ImportError, OSError):
            _WORDS = frozenset()
    return _WORDS


def _edge_words(tok: str, words: frozenset, last: bool) -> list[str]:
    """What an EDGE token of a candidate window may stand for: itself, plus every BIP-39 word it STARTS with (the window's last
    token) or ENDS with (its first token). Stray ASCII bytes next to a phrase glue onto its outer words ('about' + 'l'); the
    checksum still has to hold, and a token that already is a BIP-39 word is never relaxed, so a plain run of words
    matches exactly as before. Interior tokens are never relaxed."""
    out = [tok]
    if tok in words:
        return out                      # a whole word is already itself: only a token that is not a word can carry glue
    for n in range(3, min(8, len(tok) - 1) + 1):
        w = tok[:n] if last else tok[-n:]
        if w in words:
            out.append(w)
    return out


def has_phrase(text: str, skip_short: bool = False, edges: bool = False) -> bool:
    """Best-effort backstop: a 12/15/18/21/24-word BIP-39 phrase in `text` however it is separated (whitespace, commas, full
    stops, newlines), anywhere inside it, with CamelCase split and unsplit. Only runs of >= 12 consecutive 3-8 letter words are
    checked. With `skip_short`, words under 3 letters are skipped instead of ending a run. With `edges` (text read out of
    BINARY, where stray ASCII bytes glue onto a phrase's outer words) the first and last token of a candidate window may carry
    stray letters: see `_edge_words`. It is off for ordinary text, where it would only add false matches. Without the BIP-39
    library any such run of 12 counts (stricter, never off)."""
    global _WARNED
    words = _wordlist() if edges else frozenset()
    if edges and not words and not _WARNED:
        _WARNED = True
        logging.getLogger(__name__).warning("sealed package scan: the BIP-39 word list could not be read, so the edge rule "
                                            "(a phrase with stray letters glued on in binary) is OFF")
    for camel in (True, False):
        tokens = _tokens(text, camel, keep_short=not skip_short)
        i = 0
        while i < len(tokens):
            if not 3 <= len(tokens[i]) <= 8:
                i += 1
                continue
            j = i
            while j < len(tokens) and 3 <= len(tokens[j]) <= 8:
                j += 1
            lo, hi = i, j
            i = j
            if _bip39_validate is not None and words:
                # the token just outside the run (any length) may hold a phrase's outer word at its near end
                lo = lo - 1 if lo > 0 and len(tokens[lo - 1]) >= 4 else lo
                hi = hi + 1 if hi < len(tokens) and len(tokens[hi]) >= 4 else hi
            run = tokens[lo:hi]
            if len(run) < 12:
                continue
            if _bip39_validate is None:
                return True
            for n in (12, 15, 18, 21, 24):
                for k in range(len(run) - n + 1):
                    if words:
                        firsts = _edge_words(run[k], words, last=False)
                        lasts = _edge_words(run[k + n - 1], words, last=True)
                    else:
                        firsts, lasts = [run[k]], [run[k + n - 1]]
                    mid = " ".join(run[k + 1:k + n - 1])
                    for a in firsts:
                        for b in lasts:
                            try:
                                if _bip39_validate(a + " " + mid + " " + b):
                                    return True
                            except Exception:  # noqa: BLE001
                                continue
    return False


def _strings(value: Any, spec: Any, out: list, where: str = "") -> None:
    """The free-text values of `value`, in canonical (sorted-key) order. Pinned constants, ranges and exact-format fields are left
    out: they hold no free text, and must not sit between two halves of a split phrase."""
    if isinstance(spec, str) and spec in _NO_TEXT_SPECS or isinstance(spec, tuple) and spec[0] in ("const", "range"):
        return
    if isinstance(value, dict):
        sub = spec[1] if isinstance(spec, tuple) and spec[0] == "dict" else {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            _strings(v, sub.get(k), out, f"{where}.{k}")
    elif isinstance(value, list):
        sub = spec[1] if isinstance(spec, tuple) and spec[0] == "list" else None
        for i, v in enumerate(value):
            _strings(v, sub, out, f"{where}[{i}]")
    elif isinstance(value, str):
        out.append((where, value))


def _dangerous(text: str, binary: bool = False) -> bool:
    """Key material or a recovery phrase in `text`, under any reading `_views` knows. `binary`: `text` was read out of raw
    bytes (the backup ciphertext), so a phrase may sit glued to stray letters (`has_phrase(edges=True)`)."""
    folded = _fold(text)
    for view in _views(text):
        compact = re.sub(r"[\s:,.\-_]", "", view)
        if (_HEXSEED.search(view) or _HEXSEED.search(compact) or (view != folded[::-1] and _looks_like_b64_seed(view))
                or has_phrase(view, edges=binary) or has_phrase(view, skip_short=True, edges=binary)):
            return True
    return False


def _scan_values(value: Any, spec: Any, where: str) -> None:
    """Every free-text value on its own; then ALL of them as one word stream in canonical order (short words skipped, so a split
    phrase survives "my-laptop" between its halves); then only the values made purely of ordinary words, in order (so a phrase
    split across two fields survives any field with punctuation or digits between them)."""
    items: list = []
    _strings(value, spec, items, where)
    seen_texts: set = set()
    for w, text in items:
        if text in seen_texts:
            continue
        seen_texts.add(text)
        if _dangerous(text):
            raise ForbiddenContent(f"{w}: recovery words or key material are not allowed here")
    folded = [_fold(t) for _, t in items]
    if len(items) > 1:
        if has_phrase("\n".join(folded), skip_short=True):
            raise ForbiddenContent(f"{where}: recovery words are not allowed here (split across values)")
        pure = [f for f in folded if (tk := _tokens(f, False)) and all(3 <= len(x) <= 8 for x in tk)
                and not re.search(r"[^A-Za-z\s]", f)]
        if len(pure) > 1 and has_phrase("\n".join(pure)):
            raise ForbiddenContent(f"{where}: recovery words are not allowed here (split across values)")


def check_manifest(manifest: Any, kind: str = "person-handover") -> None:
    """Public data only: an allowlist of fields for this kind, a URL shape without query/login, and the phrase backstop on
    every value. An ordinary lowercase note passes. A list of 12 or more ordinary dictionary words can pass the BIP-39 checksum by
    chance and be refused (a known false positive: see docs/sealed-package.md)."""
    if kind not in MANIFEST_FIELDS:
        raise UnsupportedContainer("unknown package kind")
    if not isinstance(manifest, dict) or not manifest:
        raise ForbiddenContent("the manifest must be a non-empty object")
    spec = ("dict", MANIFEST_FIELDS[kind])
    _check_spec(manifest, spec, "manifest")
    _scan_values(manifest, spec, "manifest")


def check_backup(backup: Any) -> None:
    """The inner key backup must be the room's ENCRYPTED backup file: exactly its known keys (header, `kdf`, `cipher`,
    `ciphertext`) in exactly the formats keyfile.js writes, and nothing else, so no plaintext key can ride along under any name.
    What is checkable about the ciphertext is that it is base64 of 16..4096 bytes and is NOT readable text holding a phrase
    or a key (an AES-GCM blob is random bytes); beyond that it is the user's own encrypted key and opaque by design."""
    if not isinstance(backup, dict) or backup.get("format") != "mnem-identity-backup":
        raise ForbiddenContent("the package carries the encrypted backup file, nothing else")
    missing = set(BACKUP_FIELDS) - _OPTIONAL_BACKUP_FIELDS - set(backup)
    if missing:
        raise ForbiddenContent("backup: not the encrypted backup file (fields missing)")
    spec = ("dict", BACKUP_FIELDS)
    _check_spec(backup, spec, "backup")
    raw = base64.b64decode(backup["ciphertext"], validate=True)
    for text in _bytes_texts(raw):
        if _dangerous(text, binary=True):
            raise ForbiddenContent("backup: the ciphertext is readable text, not an encrypted blob")
    _scan_values(backup, spec, "backup")


# ---------------------------------------------------------------- seal and open
# Every refusal below is raised OUTSIDE any `except`, from a flag, so no exception object (which could hold the passphrase, the
# decrypted plaintext or the package text) is ever chained to a PackageError: `__context__` and `__cause__` are None.

def _canon(obj: Any) -> bytes:
    out = None
    try:
        out = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (UnicodeError, ValueError, TypeError, RecursionError):
        out = None
    if out is None:
        raise UnsupportedContainer("not a mnem sealed package")
    return out


def package_fingerprint(container: Any) -> str:
    """sha256 over the WHOLE container (header and ciphertext), a fixed set of header fields (see `_load`): what a QR carries and
    the new room compares. It says nothing about the contents, so holding the file does not let anyone test a guessed owner."""
    return hashlib.sha256(_canon(_load(container))).hexdigest()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: Any) -> bytes:
    out = None
    try:
        out = base64.b64decode(str(text), validate=True)
    except Exception:  # noqa: BLE001
        out = None
    if out is None:
        raise UnsupportedContainer("the package header is not readable")
    return out


def _aad(header: dict) -> bytes:
    """Every header field except the ciphertext, canonical: no field can change unseen."""
    return _canon({k: v for k, v in header.items() if k != "ciphertext"})


@contextmanager
def _one_derivation_at_a_time():
    """One Argon2id at a time (a crafted header may ask for the ceiling's memory); a short queue, a bounded wait."""
    with _WAITING_LOCK:
        too_many = _WAITING[0] >= MAX_WAITING
        if not too_many:
            _WAITING[0] += 1
    if too_many:
        raise PackageBusy("too many packages are being opened: try again")
    got = False
    try:
        got = _DERIVE_LOCK.acquire(timeout=DERIVE_WAIT_SECONDS)
    finally:
        with _WAITING_LOCK:
            _WAITING[0] -= 1
    if not got:
        raise PackageBusy("another package is still being opened: try again")
    try:
        yield
    finally:
        _DERIVE_LOCK.release()


def _derive(passphrase: Any, salt: bytes, params: dict) -> bytes:
    pw = normalise_passphrase(passphrase)
    with _one_derivation_at_a_time():
        return Argon2id(salt=salt, length=32, iterations=params["iterations"], lanes=params["lanes"],
                        memory_cost=params["memory_kib"]).derive(pw)


def _params_ok(p: Any) -> dict:
    ok = isinstance(p, dict)
    out = {}
    if ok:
        for k in ("memory_kib", "iterations", "lanes"):
            v = p.get(k)
            if type(v) is not int or not FLOOR_PARAMS[k] <= v <= CEILING_PARAMS[k]:
                ok = False
            out[k] = v
    if not ok:
        raise UnsupportedContainer("the package asks for settings this room does not accept")
    return out


def seal(kind: str, manifest: dict, backup: dict, passphrase: str, *, params: dict | None = None,
         created_at: str | None = None) -> dict:
    """Seal {manifest, backup} under the passphrase. Returns the container (a JSON-able dict); nothing is written."""
    if kind not in KINDS:
        raise UnsupportedContainer("unknown package kind")
    check_passphrase(passphrase)
    check_manifest(manifest, kind)
    check_backup(backup)
    p = _params_ok(params or DEFAULT_PARAMS)
    if set(params or ()) - set(DEFAULT_PARAMS):
        raise UnsupportedContainer("unknown key sealing setting")
    created = created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not isinstance(created, str) or not _ISO.match(created):
        raise UnsupportedContainer("the creation time must look like 2026-12-13T00:00:00Z")
    plain = _canon({"manifest": manifest, "backup": backup})
    if len(plain) > MAX_PLAINTEXT_BYTES:
        raise UnsupportedContainer("the package is too large")
    salt, nonce = os.urandom(16), os.urandom(12)
    header = {
        "format": FORMAT, "version": VERSION, "kind": kind,
        "kdf": {"name": KDF, "salt": _b64(salt), **p},
        "cipher": {"name": CIPHER, "nonce": _b64(nonce)},
        "created_at": created,
    }
    ct = ChaCha20Poly1305(_derive(passphrase, salt, p)).encrypt(nonce, plain, _aad(header))
    return {**header, "ciphertext": _b64(ct)}


def peek_header(container: Any) -> dict:
    """The public header, validated (exact fields, parameters in range) WITHOUT a passphrase: kind, created_at, the package
    fingerprint and the named settings. The manifest is not here: it is sealed."""
    c = _load(container)
    p = _params_ok(c["kdf"])
    return {"kind": c["kind"], "package_fingerprint": package_fingerprint(c), "created_at": c["created_at"],
            "kdf": {"name": KDF, **p}, "cipher": c["cipher"]["name"]}


@dataclass(frozen=True)
class Opened:
    kind: str
    manifest: dict
    backup: dict
    fingerprint: str          # the PACKAGE fingerprint
    created_at: str


def open_package(container: Any, passphrase: str, *, door: str) -> Opened:
    """Open it at `door` (a kind): a package of another kind is refused before any derivation. A wrong passphrase, a changed
    header and a changed ciphertext all raise `CannotOpen`. What comes out is checked again like what goes in."""
    if door not in KINDS:
        raise UnsupportedContainer("unknown package kind")
    c = _load(container)
    if c["kind"] != door:
        raise WrongDoor("this package is for a different door")
    p = _params_ok(c["kdf"])
    salt, nonce, ct = _unb64(c["kdf"]["salt"]), _unb64(c["cipher"]["nonce"]), _unb64(c["ciphertext"])
    if len(ct) > MAX_PLAINTEXT_BYTES + 16:
        raise UnsupportedContainer("the package header is not readable")
    if not isinstance(passphrase, str):
        raise CannotOpen()
    key, bad = None, False
    try:
        key = _derive(passphrase, salt, p)
    except InvalidPassphrase:
        bad = True
    if bad:
        raise CannotOpen()
    plain = None
    try:
        plain = ChaCha20Poly1305(key).decrypt(nonce, ct, _aad(c))
    except (InvalidTag, ValueError):
        plain = None
    if plain is None:
        raise CannotOpen()
    body = None
    try:
        body = json.loads(plain)
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict) or "manifest" not in body or "backup" not in body:
        raise CannotOpen()
    if set(body) != {"manifest", "backup"}:
        raise ForbiddenContent("the package carries a manifest and a backup, nothing else")
    check_manifest(body["manifest"], c["kind"])
    check_backup(body["backup"])
    return Opened(c["kind"], body["manifest"], body["backup"], package_fingerprint(c), c["created_at"])


def _load(container: Any) -> dict:
    """Parse and validate the container: EXACT key sets for the header, `kdf` and `cipher`, integer version, a plain UTC
    time, salt and nonce of exactly 16 and 12 bytes. Anything else is not a package: a free-text header field would let
    a recovery phrase ride in the public part."""
    c, ok = None, False
    try:
        if isinstance(container, (str, bytes)):
            raw = container if isinstance(container, bytes) else container.encode("utf-8")
            if len(raw) <= MAX_CONTAINER_BYTES:
                c = json.loads(raw.decode("utf-8-sig"))   # strictly UTF-8 (a BOM is fine); UTF-16/32 are refused
        elif isinstance(container, dict) and len(json.dumps(container)) <= MAX_CONTAINER_BYTES:
            c = container
    except Exception:  # noqa: BLE001
        c = None
    if isinstance(c, dict) and set(c) == HEADER_KEYS:
        kdf, cipher = c["kdf"], c["cipher"]
        ok = (c["format"] == FORMAT and type(c["version"]) is int and c["version"] == VERSION and c["kind"] in KINDS
              and isinstance(kdf, dict) and set(kdf) == KDF_KEYS and kdf["name"] == KDF
              and isinstance(cipher, dict) and set(cipher) == CIPHER_KEYS and cipher["name"] == CIPHER
              and isinstance(c["created_at"], str) and bool(_ISO.match(c["created_at"]))
              and _b64_exact(kdf["salt"], 16) and _b64_exact(cipher["nonce"], 12)
              and _b64_len(c["ciphertext"], 16, MAX_PLAINTEXT_BYTES + 16))
        if ok:
            _params_ok(kdf)                      # the values, not only the names: no free text in memory_kib, iterations, lanes
    if not ok:
        raise UnsupportedContainer("not a mnem sealed package")
    return c


# ---------------------------------------------------------------- the file

def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _mkdir_0700(folder: Path) -> None:
    """Create `folder` and any missing parents, EVERY new one 0700."""
    missing = []
    f = folder
    while not f.exists():
        missing.append(f)
        f = f.parent
    for d in reversed(missing):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            pass


def write_container(path: str | os.PathLike, container: dict) -> Path:
    """Validate the container, then write it atomically (fsync, rename, fsync the folder), readable by its owner only; every
    folder it has to create is 0700."""
    _load(container)
    dest = Path(path)
    _mkdir_0700(dest.parent)
    fd, tmp = tempfile.mkstemp(prefix=dest.name + ".", suffix=".part", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(container, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(dest.parent)
    return dest


def read_container(path: str | os.PathLike) -> dict:
    """Read a container file. Only a regular file is read (a FIFO or device is refused without blocking), at most
    MAX_CONTAINER_BYTES + 1 bytes. The bytes go straight to `_load` (never decoded here), so a non-UTF-8 file is a `PackageError`
    and no exception carries the file's bytes."""
    data = None
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                with os.fdopen(fd, "rb", closefd=False) as f:
                    data = f.read(MAX_CONTAINER_BYTES + 1)
        finally:
            os.close(fd)
    except FileNotFoundError:
        raise
    except OSError:
        data = None
    if data is None or len(data) > MAX_CONTAINER_BYTES:
        raise UnsupportedContainer("not a mnem sealed package")
    return _load(data)
