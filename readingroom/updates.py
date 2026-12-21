"""The desktop program's UPDATER (docs/desktop-app-plan.md §10, R6; docs/auto-updater-plan.md U1): a stable signed
SHELL, and a swappable room PAYLOAD it runs.

Ported from an earlier dashboard's updater, written by Rodrigo Marques: the signed feed, the checks on the bundle,
the safe unpack and the swap with a health deadline and a switch-back are his. What differs is what is swapped.
That dashboard swapped a source folder and told a packaged copy to download a new installer; here the packaged
program itself updates, because what it swaps is never inside the signed app:

    Reading Room.app            the SHELL: the menu-bar program, Python and every native library. Rarely changes.
    <data dir>/payload/
        current/                the PAYLOAD the shell runs: `readingroom/` + the vendored archivist, pure Python
        previous/               kept to switch back to
        next/                   staged by Update
        bad.json                `line:version`s that failed their self-test here: never offered or run again
        floor.json              per line, the highest version installed here: nothing older is ever offered

A payload is only `.py` and data files, so running it never loads an unsigned Mach-O or DLL. Without a good
`current/` the shell runs the room it was built with.

**TWO LINES, ONE KEY EACH.** Builds come on a release LINE (docs/auto-updater-plan.md, Q4): `stable` is signed by
the release key, only on the operator's word; `nightly` is signed unattended by the nightly's download key. The program
follows ONE line at a time (a setting, `stable` unless the person picks `nightly`) and reads that line's feed,
`https://get.mnem.com/reading-room/<line>/latest.json`: the newest `release` record (yettagam `release` 1.1.0) of
the `mnem-releases` book, as get.mnem.com projects it. A record is believed only when it names THAT line and this
product, and its `signature` (Ed25519 over `SIGNING_DOMAIN` + `signing_payload`, the latter exactly
`content.release_book`'s; a record cut before `CUTOVER` may be signed over `signing_payload` alone, YIP-0036
"The cutover") verifies against the key pinned for THAT line in `PUBLIC_KEYS`. So a nightly-signed record is never taken as stable: its `channel`
is inside the signed bytes and its key is not the stable key.

**WHAT A RECORD MUST CARRY** (all inside the signed bytes; the names are `release` 1.1.0's, yettagam YIP #43):
`version` (`M.N.P`; the old `YYYY.MM.DD-n` still parses and sorts below every `M.N.P`), `released_at`, `expires_at`
(after it the feed is stale: whoever serves it may be holding newer builds back; a record without one never
expires, so it is refused), `min_host_version` (the oldest shell generation the payload runs on, a string read as
this program's integer `shell_min`), and the payload artifact
`reading-room-payload-<version>.zip` with its size, sha256 and `files_sha256` (the hash of the payload's
FILES.json, so every file is re-checked at each start). Each of these, and `channel`, must be listed in the record's
`signed_fields` (YIP-0036; the default list when it has none). Files are fetched from the line's dated routes beside the
feed, `<line>/<YYYY-MM>/<DD>/<name>` by `released_at`, and believed only under the signed size and sha256. A
record's `notes` are not signed, so they are never shown.

While a line's feed or key is empty the updater checks nothing and offers nothing on it. A dry run passes its own
feed and key on the program's command line; whoever can start this program with arguments already owns the machine.

**A SHELL UPDATE** is needed only when a release's `shell_min` is newer than this shell's `SHELL`. The offer then
names the signed installer artifact of the same record; the program downloads it, checks its sha256 and its Apple
signature (the Team ID pinned in `TEAM_ID`), and opens it for the person to run. Until a Team ID is pinned
(plan Q1) a shell update is only described, never downloaded.

**NOTHING HAPPENS UNTIL THE PERSON PRESSES UPDATE**, unless they turned on "update automatically" (a setting, off by
default: #980 D15), which applies a payload update at the program's next start. A shell update always asks. A run
from source (a developer checkout) is never updated by this: it updates with git. The vault and the room's data
are never touched.
"""
from __future__ import annotations

import binascii
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

#: The `format` of a payload's own PAYLOAD.json (the shell's record of what a payload folder holds).
FORMAT = "reading-room-release-v1"
#: The product folder of the release book (`/<product>/<line>/…`) and the record's signed `product`.
PRODUCT = "reading-room"
#: The release lines, and the one a program follows until the person picks another.
LINES = ("stable", "nightly")
DEFAULT_LINE = "stable"
#: Where each line's feed lives: get.mnem.com serves `/<product>/<line>/latest.json` from the release book.
FEED_BASE = "https://get.mnem.com/reading-room/"
FEEDS = {line: f"{FEED_BASE}{line}/latest.json" for line in LINES}
#: Each line's signing key, its public half (64 hex characters). Empty: that line is off in this build.
PUBLIC_KEYS = {
    # the release key, made 2026-11-29 (`ops/release.py keygen`; its private half never leaves the keychain)
    "stable": "9c1bb9efa861b8c3fec826326ed8ddb8ff5cf4f838e4ea656cedc866b3d834a2",
    # the nightly's download key, made 2026-12-05; replaces a lost one that never signed a build (`ops/nightly.py keygen`, docs/nightly-publish.md "The key")
    "nightly": "abfe1a37a7744464812e0a2abd69c093fd56fba50c863f10b95c36e3e467ee08",
}
#: The Apple Team ID a shell installer must be signed by (plan Q1). Empty: shell updates are only described.
TEAM_ID = ""
#: This shell's generation: bumped whenever the shell's native libraries or its contract with a payload change.
#: A payload names the oldest shell it runs on (`shell_min`).
#: 2: the shell carries mnem-core (since archivist #1340 the vendored `content` modules are aliases of `mnem_core`,
#: and the payload cannot carry it: it is an installed wheel, `vendor/mnem-archivist/services/_wheels`). A shell-1
#: program has no `mnem_core`, so a payload from then on needs shell 2. `build/shell-modules.json` records the
#: mnem-core version a shell froze, and `ops/release.py` refuses a payload whose vendored pin is another one.
#: 3: the shell carries mnem-core 0.16.0 (shell 2 froze 0.12.0). The room calls the operator flows as
#: `mnem_core.ops.<module>` (B11 wave d moved them out of the archivist's ops/ scripts, core 0.15.0), so a payload
#: from then on cannot run on a shell-2 program's core: a new core is a new shell.
#: 4: the shell carries mnem-core 0.17.1, the first public release (github.com/mnemproject/mnem-core v0.17.1; shell 3
#: froze 0.16.0). The vendored archivist (65c88acd) carries Actants PR C, which needs core 0.17, and `ops/release.py`
#: refuses a payload whose vendored pin differs from the shell's frozen core.
#: Since R5 (mnem-archivist docs/auto-update-build-plan.md) a payload CARRIES the mnem-core it pins, unpacked from
#: the vendored wheel at its root and loaded before the shell's own (`selftest` checks it), so a new core is no
#: longer a new shell: `ops/release.py` refuses one only when core, or a module its code imports, needs a module
#: this shell does not carry. The notes above say why each generation was cut, before that.
SHELL = 4

CHECK_EVERY = 6 * 3600
CHECK_TIMEOUT = 10.0
DOWNLOAD_TIMEOUT = 120.0
HEALTH_DEADLINE = 60.0
MAX_FEED_BYTES = 64 * 1024
MAX_PAYLOAD_BYTES = 512 * 1024 ** 2
MAX_UNPACKED_BYTES = 1024 ** 3
MAX_INSTALLER_BYTES = 1024 ** 3
PAYLOAD_RECORD = "PAYLOAD.json"
#: In the zip: every file's sha256, whose own sha256 the signed record's payload artifact names (`files_sha256`).
FILES_RECORD = "FILES.json"
#: Kept beside a staged payload: the signed release record, so the shell re-checks the payload's every file
#: against the line's key at each start, not just once at download.
RELEASE_COPY = ".release.json"
#: Written into a payload once this shell has self-tested it: the shell generation it was checked on.
CHECKED = ".checked.json"
#: `M.N.P`, three plain integers (no leading zeros, no suffix): the versions cut from 2026-12-03 on.
SEMVER_RE = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")
#: `YYYY.MM.DD-n`: the versions before that. They still parse, and sort below every `M.N.P` (Q1).
DATED_RE = re.compile(r"(\d{4})\.(\d{2})\.(\d{2})-(\d{1,6})")
#: YIP-0036's default signed-field list, equal to the vendored `content.release_book.SIGNED_FIELDS` (mnem-archivist
#: #1093; a test keeps them equal; the shell does not import the archivist): what a record's signature covers when
#: it carries no `signed_fields` of its own.
SIGNED_FIELDS = ("product", "channel", "version", "released_at", "kuri", "artifacts", "source_revision",
                 "install_instructions", "publisher", "signature_scheme", "expires_at", "min_host_version")
#: What this program reads from a record, so each MUST be inside the signature (in its `signed_fields`): anything
#: outside the signed payload is unauthenticated and is never relied on.
MUST_BE_SIGNED = ("product", "channel", "version", "released_at", "artifacts", "publisher", "signature_scheme",
                  "expires_at", "min_host_version")
_HOST_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")     # release 1.1.0's min_host_version
_SHELL_RE = re.compile(r"[1-9]\d{0,5}")                                   # ... as this program's shell generation
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX_SIG = re.compile(r"[0-9a-f]{128}")
#: In the data dir: what the desktop program last found, written by it, read by the room's page and `mnem doctor`.
STATUS_FILE = "update-status.json"
#: In the data dir: a press of Update on the room's page, naming the desktop program's pid; that program consumes it.
APPLY_FILE = "desktop-update"
#: In the data dir: the person's update settings, `{"line": "stable"|"nightly", "auto": false|true}`.
SETTINGS_FILE = "update-settings.json"


class UpdateError(Exception):
    """A refusal with a sentence a person can read."""


class PayloadBroken(UpdateError):
    """The payload itself is wrong (not a failure to fetch it): it is marked bad and never offered again."""


class ShellNeeded(UpdateError):
    """The payload needs a module this program's shell does not carry (for an install from the zip: its `.venv`).
    Not the payload's fault, so it is never marked bad: the person needs a new program (`./setup.sh` again)."""


# ── versions and signatures ────────────────────────────────────────────────────────────────────────────────

def parse_version(v) -> Optional[tuple]:
    """A sortable key for a version, else None: `M.N.P` → `(1, M, N, P, 0)`; the older `YYYY.MM.DD-n` →
    `(0, Y, M, D, n)`, so every dated version sorts below every `M.N.P` (`0.0.1` included)."""
    if not isinstance(v, str):
        return None
    m = SEMVER_RE.fullmatch(v)
    if m:
        return (1, *(int(x) for x in m.groups()), 0)
    m = DATED_RE.fullmatch(v)
    return (0, *(int(x) for x in m.groups())) if m else None


def is_semver(v) -> bool:
    return isinstance(v, str) and SEMVER_RE.fullmatch(v) is not None


def newer(candidate: str, running: str) -> bool:
    """`candidate` is a version and sorts above `running` (anything sorts above an unknown `running`)."""
    c, r = parse_version(candidate), parse_version(running)
    return bool(c and (r is None or c > r))


def release_json(obj) -> bytes:
    """The exact bytes PAYLOAD.json and FILES.json are written as."""
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def signed_names(record: dict) -> list:
    """The fields the record's signature covers: its `signed_fields` (SIGNED_FIELDS when it has none). UpdateError
    for a `signed_fields` that is not a list of names, names one twice (YIP-0036: unique), or names a field this
    program does not know (one of SIGNED_FIELDS)."""
    names = record.get("signed_fields", SIGNED_FIELDS)
    if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) for n in names):
        raise UpdateError("the release record's signed_fields is not a list of field names")
    if len(set(names)) != len(names):
        raise UpdateError("the release record's signed_fields names a field twice")
    unknown = sorted(set(names) - set(SIGNED_FIELDS))
    if unknown:
        raise UpdateError(f"the release record's signed_fields names fields this program does not know: {unknown}")
    return list(names)


def _no_floats(value, where: str) -> None:
    if isinstance(value, float):
        raise UpdateError(f"the release record's {where} holds a number with a fraction: refused")
    if isinstance(value, dict):
        for k, v in value.items():
            _no_floats(v, f"{where}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _no_floats(v, f"{where}[{i}]")


# YIP-0036 "The signing payload", step 5: the message a release signature covers is this domain, then the
# canonical JSON (`signing_payload`). The domain keeps a release signature from being read as any other message.
SIGNING_DOMAIN = b"yettagam-release/v1\n"
# YIP-0036 "The cutover": a record whose signed `released_at` is strictly before this may also be signed over the
# canonical JSON alone (the first releases were); any other record verifies only over the domained message.
CUTOVER = datetime(2027, 1, 1, tzinfo=timezone.utc)


#: The one form the cutover reads `released_at` in (YIP-0036 "The cutover"): `YYYY-MM-DDTHH:MM:SS[.fraction]Z`.
CUTOVER_FORM = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z")


def cut_before_cutover(record: dict) -> bool:
    """True when the record's (signed) `released_at` is a `Z` date-time strictly before CUTOVER. Never raises:
    anything else (absent, not a string, an offset, a date alone, unparseable) counts as absent, so False."""
    raw = record.get("released_at")
    if not (isinstance(raw, str) and CUTOVER_FORM.fullmatch(raw)):
        return False
    try:
        return datetime.fromisoformat(raw[:-1] + "+00:00") < CUTOVER
    except ValueError:
        return False


def signature_holds(record: dict, sig_hex, pubkey_hex) -> bool:
    """`sig_hex` is `pubkey_hex`'s Ed25519 signature over this record's message (SIGNING_DOMAIN + its canonical
    JSON), or, for a record cut before the cutover only, over the canonical JSON alone (YIP-0036 "The cutover").
    The domained form is tried first. Raises only what `signing_payload` raises (UpdateError)."""
    payload = signing_payload(record)
    if verify(SIGNING_DOMAIN + payload, sig_hex, pubkey_hex):
        return True
    return cut_before_cutover(record) and verify(payload, sig_hex, pubkey_hex)


def signing_payload(record: dict) -> bytes:
    """The bytes a release signature covers (YIP-0036): the fields `signed_names` lists that the record carries,
    plus `signed_fields` itself when present, as canonical JSON (sorted keys, no whitespace, UTF-8, non-ASCII as
    itself). Byte for byte `content.release_book.signing_payload` (mnem-archivist #1093)."""
    signed = {k: record[k] for k in signed_names(record) if k in record and k != "signed_fields"}
    if "signed_fields" in record:
        signed["signed_fields"] = record["signed_fields"]
    _no_floats(signed, "signed fields")     # a float has no one canonical text across encoders
    try:
        return json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError) as e:
        raise UpdateError(f"the release record's signed fields are not encodable text ({e.__class__.__name__})") \
            from None


def _seed(seed_hex: str) -> bytes:
    raw = binascii.unhexlify(seed_hex.strip())
    if len(raw) != 32:
        raise UpdateError("an Ed25519 signing key is 32 bytes (64 hex characters)")
    return raw


def public_key_hex(seed_hex: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    pub = Ed25519PrivateKey.from_private_bytes(_seed(seed_hex)).public_key()
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def sign_hex(data: bytes, seed_hex: str) -> str:
    """A release record's `signature`: hex of the 64-byte Ed25519 signature."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.from_private_bytes(_seed(seed_hex)).sign(data).hex()


def sign_record(record: dict, seed_hex: str) -> dict:
    """`record` with `publisher` (the key's public half), `signature_scheme`, `signed_fields` (the default list,
    unless the record names its own) and `signature` set. Tests and dry runs only: a real record is signed by
    `ops/release.py` (stable) or `ops/nightly.py` (nightly)."""
    out = dict(record, publisher=public_key_hex(seed_hex), signature_scheme="ed25519")
    out.setdefault("signed_fields", list(SIGNED_FIELDS))
    out["signature"] = sign_hex(signing_payload(out), seed_hex)
    return out


def verify(data: bytes, sig_hex, pubkey_hex) -> bool:
    """`sig_hex` is an Ed25519 signature over `data` by `pubkey_hex`. Never raises for a bad input."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not (isinstance(sig_hex, str) and _HEX_SIG.fullmatch(sig_hex)
            and isinstance(pubkey_hex, str) and _HEX64.fullmatch(pubkey_hex)):
        return False
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex)).verify(bytes.fromhex(sig_hex), data)
        return True
    except (InvalidSignature, ValueError):
        return False


def line_of(line) -> str:
    """`line` when it is a release line, else UpdateError."""
    if line not in LINES:
        raise UpdateError(f"{line!r} is not a release line (the lines are {', '.join(LINES)})")
    return line


def verify_record(raw: bytes, *, keys: dict, line: Optional[str] = None) -> dict:
    """The record in `raw` when it is this product's release record for `line` (None: for whichever line it names),
    signed by the key `keys` pins for THAT line; else UpdateError (always UpdateError: a hostile record nested too
    deep to walk is refused the same way)."""
    try:
        return _verify_record(raw, keys=keys, line=line)
    except RecursionError:
        raise UpdateError("the release record is nested too deeply") from None


def _verify_record(raw: bytes, *, keys: dict, line: Optional[str] = None) -> dict:
    """The record in `raw` when it is this product's release record for `line` (None: for whichever line it names),
    signed by the key `keys` pins for THAT line; else UpdateError. Nothing else in it is looked at here."""
    if line is not None:
        line_of(line)
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise UpdateError(f"the release record is not JSON ({e})") from None
    if not isinstance(rec, dict):
        raise UpdateError("the release record is not a JSON object")
    channel = rec.get("channel")
    if line is not None and channel != line:
        raise UpdateError(f"the {line} feed served a record of the {channel!r} line: refused")
    line_of(channel)
    key = (keys or {}).get(channel) or ""
    if not key:
        raise UpdateError(f"no key is pinned for the {channel} line in this program")
    if rec.get("product") != PRODUCT:
        raise UpdateError(f"the release record is for {rec.get('product')!r}, not {PRODUCT}")
    if rec.get("signature_scheme") != "ed25519" or rec.get("publisher") != key:
        raise UpdateError(f"the release record is not published by the {channel} line's pinned key")
    names = signed_names(rec)
    if not signature_holds(rec, rec.get("signature"), key):
        raise UpdateError(f"the release record is not signed by the {channel} line's pinned key")
    unsigned = [k for k in MUST_BE_SIGNED if k not in names or k not in rec]
    if unsigned:
        raise UpdateError(f"the release record does not carry {', '.join(unsigned)} inside its signature")
    return rec


def _when(rec: dict, name: str) -> datetime:
    """The record's date-time `name`, as an aware UTC datetime (RFC 3339 with `Z` or an offset)."""
    raw = rec.get(name)
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00")) if isinstance(raw, str) else None
    except ValueError:
        t = None
    if t is None or t.tzinfo is None:
        raise UpdateError(f"the release record names no valid {name} ({raw!r})")
    try:
        return t.astimezone(timezone.utc)
    except OverflowError:                 # 9999-12-31T23:59:59-14:00 does not fit in UTC
        raise UpdateError(f"the release record names no valid {name} ({raw!r})") from None


def released_at(rec: dict) -> datetime:
    return _when(rec, "released_at")


def expires_at(rec: dict) -> datetime:
    return _when(rec, "expires_at")


def min_host_version(rec: dict) -> int:
    """The oldest shell generation the record's payload runs on: release 1.1.0's `min_host_version`, a version
    string, read as this program's integer `shell_min` ("3" → 3). Anything else is refused."""
    v = rec.get("min_host_version")
    if not (isinstance(v, str) and _HOST_VERSION_RE.fullmatch(v) and _SHELL_RE.fullmatch(v)):
        raise UpdateError(f"the release record names no min_host_version this program can read ({v!r})")
    return int(v)


def payload_name(version: str) -> str:
    return f"reading-room-payload-{version}.zip"


def installer_name(version: str, platform: str) -> str:
    return f"reading-room-installer-{version}-{platform}.pkg"


def artifact(rec: dict, name: str, *, media_type: Optional[str] = None, platform: Optional[str] = None,
             required: bool = True, files: bool = False) -> Optional[dict]:
    """The one artifact called `name` in the record, with a valid size and sha256 (and the media type and
    platform asked for, and with `files`, a valid `files_sha256`); None when it is not there and not `required`.
    UpdateError otherwise."""
    arts = rec.get("artifacts")
    if not isinstance(arts, list):
        raise UpdateError("the release record has no artifacts list")
    found = [a for a in arts if isinstance(a, dict) and a.get("name") == name]
    if not found:
        if required:
            raise UpdateError(f"the release carries no {name}")
        return None
    if len(found) > 1:
        raise UpdateError(f"the release names {name} twice")
    a = found[0]
    if not (type(a.get("size")) is int and a["size"] > 0 and isinstance(a.get("sha256"), str)
            and _HEX64.fullmatch(a["sha256"])):
        raise UpdateError(f"the release's {name} has no valid size and sha256")
    if (media_type is not None and a.get("media_type") != media_type) or \
            (platform is not None and a.get("platform") != platform):
        raise UpdateError(f"the release's {name} is not {media_type or 'a file'} for {platform or 'this program'}")
    if files and not (isinstance(a.get("files_sha256"), str) and _HEX64.fullmatch(a["files_sha256"])):
        raise UpdateError(f"the release's {name} names no valid files_sha256")
    return a


def matches(data: bytes, art: dict) -> bool:
    return len(data) == art["size"] and hashlib.sha256(data).hexdigest() == art["sha256"]


# ── the feed ───────────────────────────────────────────────────────────────────────────────────────────────

def _allowed_url(url: str, feed: str) -> bool:
    scheme = urllib.parse.urlsplit(url).scheme
    if scheme == "https":
        return True
    return scheme == "file" and urllib.parse.urlsplit(feed).scheme == "file"     # a file:// feed: dry runs, tests


class _NoDowngrade(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never from https to anything else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(req.full_url).scheme == "https" and urllib.parse.urlsplit(newurl).scheme != "https":
            raise UpdateError(f"refusing a redirect from https to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, timeout: float):
    # the machine's proxy settings are honoured (a network that needs a proxy must still get updates); what is
    # fetched is believed only under the signature and the signed hashes, never because of where it came from
    opener = urllib.request.build_opener(_NoDowngrade())
    return opener.open(urllib.request.Request(url, headers={"User-Agent": "reading-room-updater"}), timeout=timeout)


def artifact_url(feed: str, rec: dict, name: str) -> str:
    """Where get.mnem.com serves a record's file: `<line>/<YYYY-MM>/<DD>/<name>` beside the line's `latest.json`,
    dated by the record's signed `released_at`. (Every part is a fixed shape: the name was matched exactly.)"""
    t = released_at(rec)
    parts = urllib.parse.urlsplit(feed)
    folder = parts.path.rsplit("/", 1)[0]
    return urllib.parse.urlunsplit(parts._replace(path=f"{folder}/{t:%Y-%m}/{t:%d}/{name}", query="", fragment=""))


def fetch(url: str, *, limit: int, feed: str, timeout: float = CHECK_TIMEOUT) -> bytes:
    if not _allowed_url(url, feed):
        raise UpdateError(f"refusing to fetch {url!r}: only https (or file:// from a file:// feed)")
    with _open(url, timeout) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise UpdateError(f"{url} is larger than {limit} bytes")
    return data


@dataclass
class Offer:
    version: str
    notes: str
    record: dict
    kind: str                     # "payload": Update swaps it in; "shell": a new installer is needed
    asset: Optional[dict]         # {name, url, size, sha256} of the payload zip or the installer (None: no installer)
    running: str
    shell_min: int
    line: str = DEFAULT_LINE
    raw: bytes = b""              # the signed record, kept with the staged payload


def evaluate(record_bytes: bytes, *, line: str, keys: dict, running: str, feed: str, shell: int = SHELL,
             bad: tuple = (), floor: str = "", platform: str = sys.platform,
             now: Optional[float] = None) -> Optional[Offer]:
    """The offer the line's newest record makes this program, or None when it is not newer than `running` (or that
    version already failed here). Raises UpdateError for anything that is not a correctly signed, well-formed,
    current release of `line`, and for one older than `floor`, the highest version this machine has installed from
    that line (a feed handing back an old, still-unexpired record: a rollback, refused even on the built-in room)."""
    line_of(line)
    if not (keys or {}).get(line):
        raise UpdateError(f"no release key is pinned for the {line} line in this program")
    rec = verify_record(record_bytes, keys=keys, line=line)
    version = rec.get("version")
    if not parse_version(version):
        raise UpdateError(f"the release record names no valid version ({version!r})")
    released_at(rec)
    expires = expires_at(rec)
    when = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now, timezone.utc)
    if when > expires:
        raise UpdateError(f"the {line} feed is stale (its newest release, {version}, expired on "
                          f"{expires:%Y-%m-%d})")
    shell_min = min_host_version(rec)
    pay = artifact(rec, payload_name(version), media_type="application/zip", platform="any", files=True)
    if floor and parse_version(floor) and parse_version(version) < parse_version(floor):
        raise UpdateError(f"the {line} feed offers {version}, older than {floor} already installed here: refused "
                          "(a rollback)")
    if not newer(version, running) or is_bad(bad, line, version):
        return None
    where = lambda a: {"name": a["name"], "url": artifact_url(feed, rec, a["name"]),     # noqa: E731
                       "size": a["size"], "sha256": a["sha256"]}
    common = dict(running=running, shell_min=shell_min, line=line, raw=record_bytes)
    if shell_min > shell:
        inst = artifact(rec, installer_name(version, platform), platform=platform, required=False)
        return Offer(version, "", rec, "shell", where(inst) if inst else None, **common)
    return Offer(version, "", rec, "payload", where(pay), **common)


def check(*, line: str, running: str, feeds: Optional[dict] = None, keys: Optional[dict] = None, bad: tuple = (),
          floor: str = "", timeout: float = CHECK_TIMEOUT) -> Optional[Offer]:
    """Read `line`'s feed and judge it (`evaluate`)."""
    feeds = FEEDS if feeds is None else feeds
    keys = PUBLIC_KEYS if keys is None else keys
    line_of(line)
    feed = feeds.get(line) or ""
    if not feed or not keys.get(line):
        raise UpdateError(f"updates are off in this build: no feed or key is set for the {line} line")
    raw = fetch(feed, limit=MAX_FEED_BYTES, feed=feed, timeout=timeout)
    return evaluate(raw, line=line, keys=keys, running=running, feed=feed, bad=bad, floor=floor)


def download(asset: dict, dest: str, *, feed: str, limit: int, timeout: float = DOWNLOAD_TIMEOUT) -> str:
    """Fetch `asset` to `dest`, refusing any byte past the signed size and any hash but the signed one."""
    url, size, want = asset["url"], int(asset["size"]), asset["sha256"]
    if size > limit:
        raise UpdateError(f"{url} is {size} bytes, over the {limit} limit")
    if not _allowed_url(url, feed):
        raise UpdateError(f"refusing to download {url!r}: only https (or file:// from a file:// feed)")
    h, got = hashlib.sha256(), 0
    with _open(url, timeout) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            got += len(chunk)
            if got > size:
                raise UpdateError("the download is larger than the release record says")
            h.update(chunk)
            out.write(chunk)
    if got != size:
        raise UpdateError(f"the download is {got} bytes; the release record says {size}")
    if h.hexdigest() != want:
        raise UpdateError("the download's sha256 does not match the release record")
    return dest


# ── the payload ────────────────────────────────────────────────────────────────────────────────────────────

def payload_root(data_dir: str) -> str:
    return os.path.join(data_dir, "payload")


def read_record(folder: str) -> dict:
    try:
        with open(os.path.join(folder, PAYLOAD_RECORD), encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


def is_bad(bad: tuple, line, version) -> bool:
    """`version` of `line` failed here: marked as `line:version` (or, from before lines, as a bare version, which
    counts for every line)."""
    return version in bad or (line is not None and f"{line}:{version}" in bad)


def payload_line(folder: str) -> Optional[str]:
    """The line a staged payload came from, by its kept record (not verified here: `verify_payload` does that)."""
    try:
        with open(os.path.join(folder, RELEASE_COPY), "rb") as f:
            line = json.loads(f.read()).get("channel")
    except (OSError, ValueError, AttributeError):
        return None
    return line if line in LINES else None


def read_floor(data_dir: str) -> dict:
    """`{line: version}`: the highest version this machine has installed (and run healthy) from each line.

    No file is no floor (a fresh install). A file that is there but cannot be read, or holds anything but
    `{line: "M.N.P"}`, raises UpdateError: the floor is what stops a rollback, so a damaged one must stop the
    check (the menu says "Could not check") rather than quietly let every older signed release through."""
    path = os.path.join(payload_root(data_dir), "floor.json")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise UpdateError(f"the update floor {path} cannot be read ({e}); remove it only if you know why") from None
    try:
        got = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        got = None
    if not isinstance(got, dict) or any(k in LINES and not (isinstance(v, str) and parse_version(v))
                                        for k, v in got.items()):
        raise UpdateError(f"the update floor {path} is damaged: updates are refused until it is repaired")
    return {k: v for k, v in got.items() if k in LINES}


def raise_floor(data_dir: str, line: str, version: str) -> None:
    """Remember that `version` of `line` is installed here; the floor only ever rises. A damaged floor file is
    never overwritten (read_floor raises), so no line's floor is lost to a rewrite."""
    line_of(line)
    floors = read_floor(data_dir)
    if parse_version(version) and (line not in floors or newer(version, floors[line])):
        floors[line] = version
        _write_private(os.path.join(payload_root(data_dir), "floor.json"), json.dumps(floors, sort_keys=True).encode())


def bad_versions(data_dir: str) -> tuple:
    try:
        with open(os.path.join(payload_root(data_dir), "bad.json"), encoding="utf-8") as f:
            rows = json.load(f)
        return tuple(str(v) for v in rows if isinstance(v, str))
    except (OSError, ValueError, TypeError):
        return ()


def mark_bad(data_dir: str, version: str, line: Optional[str] = None) -> None:
    """Never offer or run `version` of `line` here again (with no line: of any line)."""
    rows = sorted(set(bad_versions(data_dir)) | {f"{line}:{version}" if line in LINES else version})
    root = payload_root(data_dir)
    os.makedirs(root, mode=0o700, exist_ok=True)
    tmp = os.path.join(root, ".bad.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f)
    os.replace(tmp, os.path.join(root, "bad.json"))


def usable(folder: str, *, shell: int = SHELL, bad: tuple = ()) -> bool:
    """A payload folder this shell may run, by its own record: a valid version not marked bad, a shell it runs on,
    and the room's package inside. (Whether its files are the signed ones is `verify_payload`.)"""
    if os.path.islink(folder):
        return False
    rec = read_record(folder)
    return (bool(parse_version(rec.get("version"))) and not is_bad(bad, payload_line(folder), rec.get("version"))
            and type(rec.get("shell_min")) is int and rec["shell_min"] <= shell
            and os.path.isfile(os.path.join(folder, "readingroom", "__init__.py"))
            and os.path.isdir(os.path.join(folder, "vendor", "mnem-archivist", "services")))


def file_hashes(folder: str) -> dict:
    """`{relative path: sha256}` of every entry under `folder`, leaving out the shell's own notes in it. Anything
    that is not a plain file or folder (a link, a FIFO, a device) is recorded as such, never followed or read, so
    it can only fail the comparison. A `__pycache__` is listed like any other folder's files: the program never
    writes bytecode into a payload, so one there is planted, and fails the comparison too."""
    out = {}
    for d, dirs, files in os.walk(folder, followlinks=False):
        for name in sorted(dirs):
            path = os.path.join(d, name)
            if os.path.islink(path):
                out[os.path.relpath(path, folder).replace(os.sep, "/")] = "link"
                dirs.remove(name)
        for f in files:
            path = os.path.join(d, f)
            rel = os.path.relpath(path, folder).replace(os.sep, "/")
            if rel in (RELEASE_COPY, RELEASE_COPY + ".sig", CHECKED):
                continue
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                out[rel] = "link" if stat.S_ISLNK(st.st_mode) else "special"
                continue
            with open(path, "rb") as fh:
                out[rel] = hashlib.sha256(fh.read()).hexdigest()
    return out


def verify_payload(folder: str, keys: dict) -> Optional[str]:
    """None when every file in `folder` is exactly what the signed release says; else why not. The shell asks this
    before it runs a payload, at every start. The chain: the kept release record verifies under the key `keys`
    pins for the line it names (`verify_record`) and names this folder's version and `shell_min`
    (`min_host_version`); its payload artifact's `files_sha256` is the hash of FILES.json, which lists every file
    and nothing else."""
    if not isinstance(keys, dict) or not any(keys.values()):
        return "no release key to check it with"
    try:
        raw = open(os.path.join(folder, RELEASE_COPY), "rb").read()
        files_raw = open(os.path.join(folder, FILES_RECORD), "rb").read()
    except OSError:
        return "it carries no signed release record"
    own = read_record(folder)
    try:
        rec = verify_record(raw, keys=keys)
        version = rec.get("version")
        if version != own.get("version") or not parse_version(version):
            return "its version is not the signed release's"
        if min_host_version(rec) != own.get("shell_min"):
            return "its shell_min is not the signed one"
        pay = artifact(rec, payload_name(version), files=True)
    except UpdateError as e:
        return f"its release record does not hold: {e}"
    try:
        files = json.loads(files_raw)
    except ValueError:
        return "its file list is not JSON"
    if hashlib.sha256(files_raw).hexdigest() != pay["files_sha256"] or not isinstance(files, dict):
        return "its file list is not the signed one"
    have = file_hashes(folder)
    want = dict(files, **{FILES_RECORD: hashlib.sha256(files_raw).hexdigest()})
    if have != want:
        extra = sorted(set(have) - set(want))[:3]
        changed = sorted(k for k in set(have) & set(want) if have[k] != want[k])[:3]
        missing = sorted(set(want) - set(have))[:3]
        return f"its files are not the signed ones (extra {extra}, changed {changed}, missing {missing})"
    return None


def checked_on(folder: str) -> Optional[int]:
    try:
        v = json.load(open(os.path.join(folder, CHECKED), encoding="utf-8")).get("shell")
        return v if type(v) is int else None
    except (OSError, ValueError, AttributeError):
        return None


def mark_checked(folder: str, shell: int = SHELL) -> None:
    with open(os.path.join(folder, CHECKED), "w", encoding="utf-8") as f:
        json.dump({"shell": shell}, f)


def tidy(data_dir: str) -> None:
    """Remove what an interrupted swap left aside (`*.old-*`, `*.failed-*`, an unfinished download)."""
    root = payload_root(data_dir)
    try:
        names = os.listdir(root)
    except OSError:
        return
    for n in names:
        if ".old-" in n or ".failed-" in n or n.startswith(".download-"):
            p = os.path.join(root, n)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass


def current_payload(data_dir: str, *, builtin: str = "", keys: Optional[dict] = None,
                    shell: int = SHELL) -> Optional[str]:
    """The payload folder the shell runs, or None for the room it was built with. A payload runs only when it is
    newer than the built-in room, was self-tested on THIS shell generation, and every file is the signed one
    (under the key pinned for the line its record names: a payload taken from the nightly line keeps running after
    the person moves to stable, until stable passes it).
    (The check runs in the menu-bar process before the room starts; another program running as the same person
    could still change files in between, as it could change anything else this person runs.)"""
    root = payload_root(data_dir)
    cur, prev = os.path.join(root, "current"), os.path.join(root, "previous")
    if not os.path.isdir(cur) and os.path.isdir(prev) and not os.path.islink(prev):
        try:
            os.rename(prev, cur)                       # a swap that stopped between its two renames
        except OSError:
            pass
    if not usable(cur, shell=shell, bad=bad_versions(data_dir)):
        return None
    if builtin and not newer(read_record(cur).get("version", ""), builtin):
        return None                                    # the program itself is newer: its own room wins
    if checked_on(cur) != shell:
        return None                                    # checked on another shell: not trusted on this one
    if verify_payload(cur, keys or {}) is not None:
        return None
    return cur


def running_version(data_dir: str, builtin: str, keys: Optional[dict] = None) -> str:
    cur = current_payload(data_dir, builtin=builtin, keys=keys)
    return read_record(cur).get("version", builtin) if cur else builtin


def _entry_problem(info: zipfile.ZipInfo) -> str:
    name = info.filename
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        return "a symlink"
    if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return "an absolute path"
    parts = [p for p in name.split("/") if p]
    if any(p == ".." for p in parts):
        return "a path climbing out with '..'"
    if not parts or any(p in (".", ".git") for p in parts):
        return "a .git or empty path"
    if any(p.endswith((".so", ".dylib", ".dll", ".pyd", ".exe")) for p in parts):
        return "native code (a payload is pure Python)"
    return ""


def safe_extract(zip_path: str, dest: str) -> list:
    """Unpack `zip_path` into the NEW folder `dest`; refuse it whole, writing nothing, on any unsafe entry."""
    if os.path.exists(dest):
        raise UpdateError(f"{dest} already exists")
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        total = 0
        for info in infos:
            why = _entry_problem(info)
            if why:
                raise UpdateError(f"the payload holds {why}: {info.filename!r}")
            total += info.file_size
        if total > MAX_UNPACKED_BYTES:
            raise UpdateError("the payload unpacks to more than the limit")
        os.makedirs(dest, mode=0o700)
        root = os.path.realpath(dest)
        names = []
        for info in infos:
            target = os.path.realpath(os.path.join(dest, info.filename))
            if target != root and not target.startswith(root + os.sep):
                raise UpdateError(f"the payload writes outside its folder: {info.filename!r}")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o644)
            names.append(info.filename)
    return names


def stage(offer: Offer, data_dir: str, *, feed: str, keys: dict, shell: int = SHELL) -> str:
    """Download, verify and unpack the offered payload to `payload/next`. Returns that folder."""
    if offer.kind != "payload" or offer.asset is None:
        raise UpdateError("this release needs a new program, not a payload swap")
    root = payload_root(data_dir)
    os.makedirs(root, mode=0o700, exist_ok=True)
    nxt = os.path.join(root, "next")
    shutil.rmtree(nxt, ignore_errors=True)
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".download-", suffix=".zip")
    os.close(fd)
    try:
        download(offer.asset, tmp, feed=feed, limit=MAX_PAYLOAD_BYTES)
        safe_extract(tmp, nxt)
    except BaseException:
        shutil.rmtree(nxt, ignore_errors=True)
        raise
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    rec = read_record(nxt)
    if rec.get("version") != offer.version or not usable(nxt, shell=shell):
        shutil.rmtree(nxt, ignore_errors=True)
        raise PayloadBroken(f"the unpacked payload is not {offer.version} for this program")
    with open(os.path.join(nxt, RELEASE_COPY), "wb") as f:
        f.write(offer.raw)
    why = verify_payload(nxt, keys)
    if why:
        shutil.rmtree(nxt, ignore_errors=True)
        raise PayloadBroken(f"the payload {offer.version} is not the signed release: {why}")
    return nxt


def _aside(path: str) -> None:
    """Move `path` out of the way at once (one rename), then delete it: never a half-deleted folder in place."""
    if not os.path.lexists(path):
        return
    trash = f"{path}.old-{os.getpid()}-{int.from_bytes(os.urandom(4), 'big')}"
    os.rename(path, trash)
    shutil.rmtree(trash, ignore_errors=True)


def swap_in(data_dir: str) -> str:
    """`current` → `previous`, `next` → `current`. Returns the new current's version."""
    root = payload_root(data_dir)
    cur, prev, nxt = (os.path.join(root, n) for n in ("current", "previous", "next"))
    if not os.path.isdir(nxt):
        raise UpdateError("nothing is staged")
    _aside(prev)
    if os.path.isdir(cur):
        os.rename(cur, prev)
    try:
        os.rename(nxt, cur)
    except OSError:
        if os.path.isdir(prev) and not os.path.exists(cur):
            os.rename(prev, cur)
        raise
    return read_record(cur).get("version", "")


def swap_back(data_dir: str) -> None:
    """Undo `swap_in`: the failed payload is moved aside, then the previous one (if any) is current again; with
    none, the shell runs the room it was built with."""
    root = payload_root(data_dir)
    cur, prev = os.path.join(root, "current"), os.path.join(root, "previous")
    failed = f"{cur}.failed-{os.getpid()}"
    if os.path.lexists(cur):
        os.rename(cur, failed)
    if os.path.isdir(prev):
        os.rename(prev, cur)
    shutil.rmtree(failed, ignore_errors=True)


# ── applying a payload: one sequence for every program that updates (the desktop shell, `readingroom serve`) ──

@dataclass
class Applied:
    """What `apply_payload` did. `ok`: `version` runs now and the floor is raised. Otherwise `why` says what
    stopped it; `broken`: the payload is proven wrong and is marked bad (never offered or run again);
    `swapped`: it had been swapped in, and was switched back; `quit`: the program is quitting, which says nothing
    about the payload, so nothing is marked or switched back; `shell`: the self-test found a module the shell does
    not carry (`ShellNeeded`), so the person needs a new program, and nothing is marked."""
    ok: bool
    version: str
    why: str = ""
    broken: bool = False
    swapped: bool = False
    quit: bool = False
    shell: bool = False


def _no_note(_: str) -> None:
    pass


def apply_payload(offer: Offer, data_dir: str, *, feed: str, keys: dict, selftest, stop, start, healthy,
                  quitting=lambda: False, note=_no_note, shell: int = SHELL, log=print) -> Applied:
    """Update to `offer`'s payload: stage it (download, sha256, safe unpack, every file signed: `stage`), self-test
    it in a child (`selftest(folder)`, raising on failure; `subprocess.TimeoutExpired` and `ShellNeeded` are not the
    payload's fault),
    mark it checked on this shell, then `stop()` the room, `swap_in`, `start(swapped)` the room again and wait for
    `healthy()`. A room that does not come up is switched back (`stop()`, `swap_back`, `start(False)`) and the
    payload marked bad. On success the line's floor is raised, so nothing older is offered again.

    The caller owns the room: `start(swapped)` runs whatever is current now (`swapped` is False when the swap did not
    happen or was undone, so a program that restarts by re-exec can skip a pointless restart). `quitting()` is asked
    between steps; `note(text)` is told each step for the menu or page. A failed download, self-test, swap or
    health check is an `Applied`, not an exception (the disk work of a switch-back can still raise). `log` is called
    like `print`, with `flush=True`."""
    if offer is None or offer.kind != "payload":
        return Applied(False, getattr(offer, "version", ""), "nothing to swap in")
    version = offer.version

    def failed(why: str, *, broken: bool, swapped: bool) -> Applied:
        # Only a payload PROVEN broken (it failed its self-test, or the room did not come up on it) is marked
        # bad; a download, disk or timing failure keeps the offer for another try.
        log(f"reading-room: the update to {version} failed: {why}", flush=True)
        if broken:
            mark_bad(data_dir, version, offer.line)
        if swapped and not quitting():
            stop()
            swap_back(data_dir)
            start(False)
        shutil.rmtree(os.path.join(payload_root(data_dir), "next"), ignore_errors=True)
        return Applied(False, version, why, broken=broken, swapped=swapped)

    note(f"Downloading {version}…")
    log(f"reading-room: updating {offer.running or 'built in'} -> {version}", flush=True)
    try:
        nxt = stage(offer, data_dir, feed=feed, keys=keys, shell=shell)
    except PayloadBroken as e:
        return failed(str(e), broken=True, swapped=False)
    except Exception as e:  # noqa: BLE001 — the network, the disk: try again later, nothing is marked
        return failed(str(e), broken=False, swapped=False)
    note(f"Checking {version}…")
    try:
        selftest(nxt)
    except ShellNeeded as e:
        done = failed(str(e), broken=False, swapped=False)
        done.shell = True
        return done
    except Exception as e:  # noqa: BLE001
        import subprocess
        if isinstance(e, subprocess.TimeoutExpired):
            return failed("its self-test took too long", broken=False, swapped=False)
        return failed(str(e), broken=True, swapped=False)
    mark_checked(nxt, shell)
    if quitting():
        return failed("quitting", broken=False, swapped=False)
    note(f"Starting {version}…")
    stop()
    try:
        swap_in(data_dir)
    except Exception as e:  # noqa: BLE001 — the room must not be left stopped
        start(False)
        return failed(f"the swap failed ({e})", broken=False, swapped=False)
    start(True)
    ok = healthy()
    if quitting():
        return Applied(False, version, "quitting", quit=True)   # Quit stopped it: that says nothing of the payload
    if not ok:
        return failed("the room did not come up on it", broken=True, swapped=True)
    log(f"reading-room: now running {version}", flush=True)
    try:
        raise_floor(data_dir, offer.line, version)              # nothing older is offered again
    except Exception as e:  # noqa: BLE001 — the swap stands; a floor that cannot be written stops checks
        log(f"reading-room: recording the update floor: {e}", flush=True)
    return Applied(True, version)


# ── the shell's installer ──────────────────────────────────────────────────────────────────────────────────

def check_installer_signature(path: str, team_id: str = TEAM_ID) -> None:
    """A downloaded `.pkg` is opened only when Apple's tools say it is signed by the pinned Team ID and accepted
    by Gatekeeper. Raises UpdateError otherwise."""
    import subprocess
    if not team_id:
        raise UpdateError("no Team ID is pinned in this program yet, so a new installer cannot be checked; "
                          "download it from the release page")
    out = subprocess.run(["pkgutil", "--check-signature", path], capture_output=True, text=True, timeout=60)
    first = re.search(r"^\s*1\.\s*Developer ID Installer: .*\(([A-Z0-9]{10})\)\s*$", out.stdout, re.M)
    if out.returncode != 0 or not first or first.group(1) != team_id:
        raise UpdateError("the installer is not signed by the expected developer")
    gk = subprocess.run(["spctl", "--assess", "--type", "install", path], capture_output=True, text=True,
                        timeout=60)
    if gk.returncode != 0:
        raise UpdateError("macOS does not accept the installer (spctl)")


# ── the payload's self-test (run by the shell, in a child, before the swapped-in room serves) ────────────

def selftest(payload: str, data_dir: str) -> dict:
    """What the shell asks of a payload before trusting it: the room's package, the vendored archivist and (when the
    payload carries it) mnem-core all load FROM THE PAYLOAD, the archivist's services import, and the data dir can
    be written. Raises on failure."""
    import importlib
    payload = os.path.realpath(payload)
    rr = importlib.import_module("readingroom")
    if not os.path.realpath(rr.__file__).startswith(payload + os.sep):
        raise UpdateError(f"the room loaded from {rr.__file__}, not from the payload")
    from readingroom import archivist
    root = os.path.realpath(archivist.root())
    if not root.startswith(payload + os.sep):
        raise UpdateError(f"the archivist resolved to {root}, not the payload's")
    archivist.ensure_services_importable()
    for name in ("content", "mnembook", "bootstrap", "physical", "index", "intake"):
        mod = importlib.import_module(name)
        if not os.path.realpath(mod.__file__).startswith(payload + os.sep):
            raise UpdateError(f"{name} loaded from {mod.__file__}, not from the payload")
    if os.path.isfile(os.path.join(payload, "mnem_core", "__init__.py")):
        # a payload carries the mnem-core it pins (ops/release.py, R5): that copy, never the shell's, must load
        core = importlib.import_module("mnem_core")
        if not os.path.realpath(core.__file__).startswith(payload + os.sep):
            raise UpdateError(f"mnem_core loaded from {core.__file__}, not from the payload")
    importlib.import_module("readingroom.server")
    os.makedirs(data_dir, mode=0o700, exist_ok=True)
    fd, probe = tempfile.mkstemp(dir=data_dir, prefix=".selftest-")
    os.close(fd)
    os.remove(probe)
    return {"ok": True, "version": read_record(payload).get("version"), "room": rr.__version__}


# ── what the desktop program tells the room (and Claude) ───────────────────────────────────────────────────

def _write_private(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def write_status(data_dir: str, status: dict) -> None:
    """The desktop program's own words about updates, for the room's page and `mnem doctor` (never a key)."""
    _write_private(os.path.join(data_dir, STATUS_FILE), json.dumps(status, sort_keys=True).encode())


def read_status(data_dir: str) -> dict:
    """What the desktop program last wrote, or {} (a run from source writes nothing)."""
    try:
        with open(os.path.join(data_dir, STATUS_FILE), encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


#: The room's own folder: the one holding `readingroom/` (a git checkout's root, or the unzipped download's folder).
ROOM_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def install_kind(root: Optional[str] = None) -> str:
    """`checkout` when the room runs from a git checkout (a `.git` folder, or a worktree's `.git` file, beside
    `readingroom/`), else `unzipped` (the download zip, unzipped: there is no git here to update with). Wording only:
    nothing about how an update happens depends on it."""
    return "checkout" if os.path.lexists(os.path.join(root or ROOM_ROOT, ".git")) else "unzipped"


#: What a room with no update status says, by `install_kind`.
NO_STATUS_LINE = {
    "checkout": "run from source: update with git",
    "unzipped": ("an unzipped Reading Room build that has not checked for updates yet: use Check now if it is shown, "
                 f"or download the next build from {FEED_BASE.split('/')[2]} and run setup again"),
}


def describe(status: dict, *, kind: Optional[str] = None) -> str:
    """One line a person (or Claude, saying it to them) can read. `kind` is `install_kind()` (read when not given);
    it only changes the words for a room with no status."""
    if not status:
        return NO_STATUS_LINE.get(kind or install_kind(), NO_STATUS_LINE["checkout"])
    offer = status.get("offer") if isinstance(status.get("offer"), dict) else None
    if status.get("busy"):
        return str(status.get("note") or "updating…")
    on = f" on the {status['line']} line" if status.get("line") in LINES else ""
    if offer and offer.get("kind") == "payload":
        return f"update available: {offer.get('version')}{on} (running {status.get('running') or 'built in'})"
    if offer:
        return f"Reading Room {offer.get('version')} needs a new installer"
    if not status.get("enabled"):
        return f"updates are off in this build (no feed or key{on})"
    if not status.get("checked"):
        return "not checked yet"
    return str(status.get("note") or f"up to date ({status.get('running') or 'built in'})")


def request_apply(data_dir: str, pid: int, version: str) -> None:
    """The room's page asks the desktop program `pid` to press its own Update, for exactly `version`: the one
    the person was shown (a newer offer that arrived meanwhile is not what they said yes to)."""
    _write_private(os.path.join(data_dir, APPLY_FILE),
                   json.dumps({"pid": int(pid), "version": str(version)}).encode())


def apply_requested(data_dir: str, pid: int) -> Optional[str]:
    """The version Update was pressed for on the page, when the request is for THIS program (`pid`), else None.
    Consumes the request either way."""
    path = os.path.join(data_dir, APPLY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            asked = json.load(f)
    except (OSError, ValueError):
        asked = None
    try:
        os.remove(path)
    except OSError:
        pass
    if not isinstance(asked, dict) or asked.get("pid") != pid or not parse_version(asked.get("version")):
        return None
    return str(asked["version"])


def clear_status(data_dir: str) -> None:
    """The desktop program is ending: nothing it said about updates stays to be believed."""
    for name in (STATUS_FILE, APPLY_FILE):
        try:
            os.remove(os.path.join(data_dir, name))
        except OSError:
            pass


# ── the person's settings: which line, and whether to update by itself ─────────────────────────────────────

def read_settings(data_dir: str) -> dict:
    """`{"line", "auto"}`: the line this program follows (`stable` unless the person chose `nightly`) and whether
    a payload update applies by itself at the program's next start (off unless the person turned it on, #980 D15).
    A missing or unreadable file, or a value that is not one of these, reads as the default."""
    try:
        with open(os.path.join(data_dir, SETTINGS_FILE), encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        got = {}
    got = got if isinstance(got, dict) else {}
    return {"line": got["line"] if got.get("line") in LINES else DEFAULT_LINE,
            "auto": got.get("auto") is True}


def write_settings(data_dir: str, *, line=None, auto=None) -> dict:
    """Change the settings (None keeps a value). UpdateError on a line that is not one, or `auto` not a bool."""
    now = read_settings(data_dir)
    if line is not None:
        now["line"] = line_of(line)
    if auto is not None:
        if not isinstance(auto, bool):
            raise UpdateError("auto is true or false")
        now["auto"] = auto
    _write_private(os.path.join(data_dir, SETTINGS_FILE), json.dumps(now, sort_keys=True).encode())
    return now
