"""Identity + join: a thin service over the archivist's own join flows, called verbatim.

Every step is an existing function from mnem_core.ops.join_request (the archivist's ops/join-request.py until B11 wave d) — mint (key-vault deposit +
backup gate + operator-vault recording), intake discovery, packet deposit (gated on BOTH
halves of the release gate: the workspace marker and the vault's backed_up record), poll —
plus content.keygrants for the Packet-2 keyring unwrap. The archivist's refusal shape is
SystemExit with the remedy in the message; we surface every failure as JoinError so routes
render states, never stack traces.

ONE IDENTITY TREE (identity plan C2). The operator vault (`~/.mnem-vault/deployments/<archive>/identities/
<label>--<addr8>/`) holds every identity: its keys, its content keyring, its records. The room keeps only its
WORKING state, in one folder per identity under <data_dir>/join/<archive>/<the vault's name for it>/: the
seat (`seat.json`, which vault identity this is), the backup marker, the intake receipt and Packet 2 the
room collected, book coordinates, lanes, worktrees and mailbox cursors. Keys are read from the vault when they
are needed (`keys()`, `keyring_path()`), never copied in. A folder from before I3 that still holds its own
`join-keys.json` is read as it is until the migration (I4) moves it.

ONE POINTER. The machine's `<vault>/deployments/<archive>/active-identity.json` is the active identity for the
room and for mnem operator alike; a switch in either is a switch in both. When it names the custodian (custodian
mode), the room binds nothing.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import os
import re
import secrets as _secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Iterator, Optional

from . import archivist


#: EVERY VALUE `JoinService.state()["step"]` CAN TAKE. Declared because a reader that keys on this
#: vocabulary — the CLI's "what advances this step", the wizard's next-button — has no other way to know
#: what the set is, and guessing it is not hypothetical: `mnem join status` shipped a map with two keys
#: that could never be produced (`backup`, `poll`, which are WIZARD steps, not states) and no entry for
#: `waiting`, the one an operator sits in while a custodian decides. `state()` asserts its own answer is
#: in here, so a new step cannot be added without this tuple and its readers being confronted.
JOIN_STEPS = ("mint", "deposit", "waiting", "register", "done", "rejected", "misconfigured", "choose",
              "custodian")

#: The room's OWN pointer beside the identity folders, before identity plan I3. Read once, folded into the
#: machine's pointer and removed (`_adopt_legacy_pointer`); nothing else reads it.
LEGACY_ACTIVE_NAME = "active-identity.json"
#: THE active identity for a deployment, shared with mnem operator: `<vault>/deployments/<dep>/active-identity.json`.
#: It names the ADDRESS — the room's folder and the vault's may be named differently for one seat (a workspace
#: migrated before the vault knew it is `operator--…`) — plus the vault's name for it, so a person can read it and
#: overwrite it by hand. The room keeps no pointer of its own.
SHARED_ACTIVE_NAME = "active-identity.json"
#: An identity folder minted or added since identity plan I3 holds THIS instead of keys: which operator-vault
#: identity it is (`mnem_core.ops.vault_cli` SEAT_NAME). Its keys are read from the vault, never copied here.
SEAT_NAME = "seat.json"
#: A headless machine's workspace mark (`actants.HEADLESS_MARK`; literal here, actants imports this module).
HEADLESS_MARK_NAME = "headless.json"
#: The vault record's field a headless join writes (`JoinService.mark_headless`): `{since, nickname}`.
HEADLESS_FIELD = "headless"
#: Key files a folder may NOT be read for through `_read` — keys go through `keys()`, which follows a seat.
_KEY_FILES = ("join-keys.json", "pq-words.json")
#: Who signs for an identity (docs/extension-identity-plan.md): the vault (it holds the recovery words) or a browser
#: extension (it holds the chain key; the vault holds the generated encryption key and the keyring).
VAULT = "vault"
EXTENSION = "extension"


def _ss58(address) -> str:
    """`address` when it is a valid ss58 address (any network prefix), written in the room's own (42)."""
    from substrateinterface.utils.ss58 import ss58_decode, ss58_encode
    try:
        return ss58_encode(ss58_decode(str(address)), ss58_format=42)
    except Exception:  # noqa: BLE001
        raise JoinError(f"{str(address)[:64]!r} is not an address") from None


def _verify_sr25519(address: str, message: str, signature: str) -> bool:
    """An sr25519 signature by `address` over `message` (hex, `0x` optional). substrateinterface also accepts a
    signature over `<Bytes>message</Bytes>`, the wrapping browser extensions add to raw signing."""
    from substrateinterface import Keypair
    try:
        sig = bytes.fromhex(str(signature)[2:] if str(signature).startswith("0x") else str(signature))
        return bool(Keypair(ss58_address=address).verify(message, sig))
    except Exception:  # noqa: BLE001 — anything that is not a clean verify is a no
        return False


#: Records a seated identity's folder may leave to the vault's `state/` (an identity added from the vault).
_VAULT_STATE = ("join-response.json", "intake-receipt.json")
#: what a restore repeats of the key collection it ran (`BrowseService.collect_keys`)
_KEYRING_SAID = ("collected", "errors", "note", "v1_for_born_native")
#: An identity folder: the operator vault's `identity_dirname` — a slugged label, `--`, the first eight
#: characters of the address, lowercased. Strict on purpose: it is what tells an identity folder apart
#: from a legacy workspace's `worktrees/` and `lanes/`, a `.minting-…` staging folder, and a
#: `….migrating` folder half way through a move.
#: `\w` and not `[a-z0-9_]`: the vault slugs a label with `str.isalnum()`, which keeps non-ASCII letters.
_IDENT_RE = re.compile(r"\w+(?:-\w+)*--[a-z0-9]{8}\Z")
#: The label a mint was asked for, written into its staging folder BEFORE the mint: neither
#: `join-keys.json` nor the backup marker records it, and a crashed mint finished without it would be
#: named differently from the vault record the same mint writes.
_LABEL_NAME = ".identity-label"
_MIGRATING = ".migrating"
#: the staging folders a mint, an adopt and a reuse build an identity in before renaming it into place
_STAGING = (".minting-", ".adopting-", ".reusing-")


def machine_mark(rec) -> Optional[dict]:
    """The non-secret `machine` block of a vault identity record (organization plan O16): the mark of a MACHINE identity,
    which is not a recovery-word identity and never leaves the machine it was minted on. Written inside the
    record's `profile` by the same call that records the identity, so there is no unmarked moment. Test it with
    `is not None`: the mark is the block, and an EMPTY block (`"machine": {}`) still marks a machine."""
    if not isinstance(rec, dict):
        return None
    for src in (rec, rec.get("profile")):
        m = src.get("machine") if isinstance(src, dict) else None
        if isinstance(m, dict):
            return m
    return None


NO_BACKUP_NOTE = "not a recovery-word identity"
UNREADABLE_RECORD = "this identity's record could not be read, so its key material is not served"


def is_disposable_agent(rec) -> bool:
    """Whether a vault identity record is a DISPOSABLE AGENT (a scheduled task's or a cloud session's own wallet,
    docs/agent-environments.md): its seed is never backed up, so the room neither nags for a backup nor hands the
    seed out. mnem-core's own test when it has one (0.20.0+), else the record's kind and flag. A person's identity
    is never one."""
    if not isinstance(rec, dict):
        return False
    try:
        from mnem_core.operator_vault import is_disposable_agent as core_test
    except ImportError:
        # mnem-core 0.20's predicate, restated: the kind, the flag, and WHO set it WHEN
        dec = rec.get("disposable_decision")
        return (rec.get("kind") == "agent" and rec.get("disposable") is True and isinstance(dec, dict)
                and isinstance(dec.get("set_by"), str) and bool(dec["set_by"].strip())
                and isinstance(dec.get("set_at"), str) and bool(dec["set_at"].strip()))
    try:
        return bool(core_test(rec))
    except Exception:  # noqa: BLE001 — a record the test cannot read is not an agent
        return False


def agent_seed_withheld(rec) -> bool:
    """Whether the room refuses to hand this identity's seed out: a disposable agent, or an agent the room recorded
    before mnem-core had the kind (`profile.agent.disposable`, readingroom/environments.py). Wider than
    `is_disposable_agent` on purpose: it only ever refuses more, and never hides a backup nag."""
    if is_disposable_agent(rec):
        return True
    prof = rec.get("profile") if isinstance(rec, dict) else None
    agent = prof.get("agent") if isinstance(prof, dict) else None
    return isinstance(agent, dict) and agent.get("disposable") is True


def not_a_persons(rec) -> bool:
    """Whether a vault identity record carries ANY mark of a machine or an agent: what is never offered for another
    archive, nor brought back as a person's identity. Wider than the seed guards on purpose: an agent block that lacks
    the `disposable` flag is still an agent's, and this only decides what is offered."""
    prof = rec.get("profile") if isinstance(rec, dict) else None
    return (JoinService._machine_record(rec) or agent_seed_withheld(rec)
            or (isinstance(rec, dict) and (rec.get(HEADLESS_FIELD) is not None or rec.get("kind") in ("machine", "agent")))
            or any(isinstance(src, dict) and src.get("agent") is not None for src in (rec, prof)))


def _holds_identity(path: str) -> bool:
    """A folder holds an identity once it has its seat, or a legacy key file."""
    return os.path.exists(os.path.join(path, SEAT_NAME)) or os.path.exists(os.path.join(path, "join-keys.json"))

#: WHICH IDENTITY THIS REQUEST ACTS AS, per archive. A request resolves the workspace many times — the
#: response, the keys, the keyring, a worktree — and a switch landing between two of those reads would
#: make the first half of one request read one identity's files and the second half another's. So the
#: server opens a pin per request (`request_pin`) and the active identity of each archive is read once,
#: on first use, and then held for the rest of that request. Starlette copies the context into the
#: threadpool a sync route runs on, and the pinned dict is shared by reference, so the route sees it.
#: `JoinService.acting` overrides one archive's entry for work that is not the active identity's.
_PIN: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("readingroom_identity_pin",
                                                                        default=None)


@contextlib.contextmanager
def request_pin() -> Iterator[None]:
    """Hold each archive's active identity fixed for the duration of one request."""
    token = _PIN.set({})
    try:
        yield
    finally:
        _PIN.reset(token)


class JoinError(Exception):
    """A refusal or failure, user-facing — the message carries the remedy."""


class NotSeated(JoinError):
    """Restoring from words found the address NOT seated on the archive. Not a dead end: the same words can
    file an ordinary join request (`restore(..., join=True)`). Carries the PUBLIC address only."""

    def __init__(self, message: str, address: str, words_alone: bool = False):
        super().__init__(message)
        self.address = address
        self.words_alone = words_alone      # the account words came alone: no join request goes out with them


class TooManyAttempts(JoinError):
    """Too many wrong recovery-word checks for one identity in a short while (answered 429)."""


#: How many of the recovery words the backup check asks for, by position.
WORD_CHECKS = 3

#: At most this many WRONG word checks per KEY (its address) in `WORD_FAIL_WINDOW` seconds (in memory, per process): a check
#: answers only "match" or "no match", and this keeps guessing even that slow.
WORD_FAIL_LIMIT = 10
WORD_FAIL_WINDOW = 600.0

#: The one refusal a wrong word check gets: it never says WHICH typed word is wrong, so a check cannot be walked
#: word by word into the phrase (one position at a time is 2048 guesses each).
WORDS_DO_NOT_MATCH = "those words do not match the ones you were shown — check what you wrote down"

#: How many BIP39 words a recovery phrase may have. Every identity minted since 2026-12-05 has 24; an older one
#: keeps its 12 (and its address), and both must keep working.
PHRASE_LENGTHS = (12, 24)   # deliberately the two lengths mnem mints; an imported 15/18/21-word phrase restores
                            # through the backup FILE, not the words form

#: Past this position the paper is its SECOND half: a 24-word check must ask at least one word from there, or a
#: person who copied only the first 12 rows would pass and lose the seat.
FIRST_HALF = 12


def _check_positions(n: int) -> list:
    """`WORD_CHECKS` positions to ask back from an `n`-word phrase. A phrase longer than `FIRST_HALF` gets one from
    each half (the rest anywhere), so the check covers the whole paper."""
    rnd = _secrets.SystemRandom()
    if n <= FIRST_HALF:
        return sorted(rnd.sample(range(1, n + 1), WORD_CHECKS))
    first, second = rnd.randint(1, FIRST_HALF), rnd.randint(FIRST_HALF + 1, n)
    rest = rnd.sample([p for p in range(1, n + 1) if p not in (first, second)], WORD_CHECKS - 2)
    return sorted([first, second, *rest])


def _words_of(text: str) -> str:
    """The person's typed words as the one canonical phrase: lower case, single spaces, numbering dropped
    (`1. apple 2. banana` and `apple, banana` are what people copy from paper)."""
    parts = re.split(r"[\s,;]+", str(text or "").strip().lower())
    return " ".join(p for p in (re.sub(r"^\d+[.)]?", "", w) for w in parts) if p)


def _derive_from_words(phrase: str) -> tuple:
    """`(address, enc_private, enc_public)` from a 12- or 24-word phrase: the sr25519 address the room signs with and
    the X25519 enc key DERIVED from the same seed (`keywrap.derive_recipient_keypair`, what a mint since the
    key-recovery audit's R2 uses). A refusal never carries the words."""
    n = len(phrase.split())
    if n not in PHRASE_LENGTHS:
        raise JoinError(f"type all your recovery words (12 or 24) — that was {n}")
    from content.keywrap import derive_recipient_keypair
    from substrateinterface import Keypair
    try:
        kp = Keypair.create_from_mnemonic(phrase, ss58_format=42)
        enc_priv, enc_pub = derive_recipient_keypair(bytes(kp.seed_hex))
    except Exception:  # noqa: BLE001 — the library's message may quote the phrase; never pass it on
        raise JoinError(f"those are not {n} valid recovery words — a word is misspelt or out of order") from None
    return kp.ss58_address, enc_priv, enc_pub


def _channel_of(v):
    """A Packet-2 keyring entry's channel as the room keeps it (an int). mnem-core 0.24's `seal_keyring_entry`, which
    a custodian's v2 seal goes through, writes it as a string (`"3"`); an older sealer wrote the int."""
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return v


def _address_from_words(phrase: str) -> Optional[str]:
    """The sr25519 address the account words give, or None. Never raises, never echoes."""
    try:
        from substrateinterface import Keypair
        return Keypair.create_from_mnemonic(" ".join(str(phrase or "").split()), ss58_format=42).ss58_address
    except Exception:  # noqa: BLE001 — the library's message may quote the phrase
        return None


def _enc_from_words(phrase: str, enc_public_hex: Optional[str]) -> bool:
    """Whether the recovery words alone give back this enc key — true for a mint since R2, false for an older identity
    whose enc key was generated beside its words (then the words are NOT the whole backup)."""
    if not phrase or not enc_public_hex:
        return False
    try:
        return _derive_from_words(phrase)[2].hex() == enc_public_hex
    except JoinError:
        return False


# the mnem exception families, plus the CHAIN TRANSPORT and CODEC libraries under them: a fresh dial that
# cannot decode a storage value (scalecodec's "Decoder class for Compact<u32> not found" on a metadata
# hiccup) is a chain read that failed — a refusal the page can show, never a 500 over the request list
# (`mnem_core`: since archivist #1340 the content modules are aliases of mnem-core's, so their exceptions are its)
_MNEM_MODULES = ("mnem_core", "content", "mnembook", "bootstrap", "physical", "index", "httpx",
                 "scalecodec", "substrateinterface", "websocket", "websockets")


INVITE_NEEDED = ("This archive only takes joins with an invite link. Ask its custodian for one "
                 "(console → Add seat / invite) and paste that link above.")


def _invite_refusal(e: BaseException) -> bool:
    """True for an intake's 403 whose body says `invite required: …` (the body is read here, never logged)."""
    import urllib.error
    if not (isinstance(e, urllib.error.HTTPError) and e.code == 403):
        return False
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        return False
    return "invite required" in body.lower()


def _discover_dict(discover, base: str, name: Optional[str]) -> dict:
    """The intake's discovery answer as a dict, or a refusal that repeats NOTHING of the link: the vendored text carries
    the base and the archive name it was asked for, and an answer that is not an object (an intake answering `[]`)
    would otherwise be an AttributeError further on. The invite-needed refusal passes through, as it is a fixed text."""
    bad = object()
    try:
        got = _call(discover, base, name)
        got = {} if got is None else got
    except JoinError as e:
        if str(e) == INVITE_NEEDED:
            raise
        got = bad
    except Exception:  # noqa: BLE001
        got = bad
    if got is bad or not isinstance(got, dict):
        raise JoinError("the intake did not answer for the archive named in that link — check the link, or try "
                        "again when it is reachable") from None
    return got


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except SystemExit as e:  # the ops scripts' refusal shape
        raise JoinError(str(e)) from e
    except OSError as e:
        if _invite_refusal(e):
            raise JoinError(INVITE_NEEDED) from None
        raise JoinError(f"{type(e).__name__}: {e}") from e
    except (OSError, ValueError, KeyError) as e:  # URLError/HTTPError/JSON/workspace shapes
        raise JoinError(f"{type(e).__name__}: {e}") from e
    except Exception as e:
        # the mnem exception families (NotInTree/ContentError/DecryptionError/ChainError…)
        # derive straight from Exception — surface them as refusals, never 500 tracebacks
        if type(e).__module__.split(".")[0] in _MNEM_MODULES:
            raise JoinError(f"{type(e).__name__}: {e}") from e
        raise


_PREFIX_SEG = re.compile(r"[A-Za-z0-9._~-]{1,64}\Z")
_DEP_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
#: the person's own identities, made before any archive (own_identity.py). `OWN` stands where a route or `reuse` names an
#: archive, and can never be one's name (`_DEP_RE`); `OWN_SLOT` is their slot's name inside the vault root `<vault>/own`
OWN, OWN_SLOT = "@own", "own_identities"

# AN ARCHIVE'S NAME (docs/archive-name-build-plan.md). The name an archive is held under on this machine is the
# folder name: the room's `join/<name>/` and the operator vault's `deployments/<name>/` are the same string. It
# comes from the archive's intake link, never from a typed box, and it is the host of every permalink the room
# mints for it: `https://<name>.local/<channel>/<path>`. The rule is mnem.com's slug rule, which is also a DNS label, so every name a mnem.com intake hands out is usable as is.
# Older folders that are not slugs still load; they just have no permalink host until re-joined under one.
_NAME_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")


def permalink_host(name: str) -> Optional[str]:
    """`<name>.local` for an archive name that is a slug, else None."""
    return f"{name}.local" if isinstance(name, str) and len(name) <= 63 and _NAME_RE.match(name) else None


# a hostname or a bare IP; deliberately strict, since this string decides where a join packet goes
_HOSTNAME = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9_]([A-Za-z0-9_-]{0,62})?(\.[A-Za-z0-9_]([A-Za-z0-9_-]{0,62})?)*$")


def parse_intake_url(pasted: str) -> tuple[str, Optional[str], Optional[str]]:
    """One pasted URL -> `(intake_base, deployment, invite)`.

    An invite is a LINK, not three fields to copy apart: the custodian hands out
    `https://intake.example/join/<archive>?invite=<token>`, and the intake's own deposit route is
    `<base>/join/<deployment>?invite=<token>` — so the archive name and the token are already in the URL
    the operator pasted. Asking for them again beside it invites exactly the transcription mistake the
    link exists to avoid, and the form marked the token "when invite-only" without being able to say
    whether this intake is.

    Everything is optional but the base: a bare `https://intake.example` still works (discovery names the
    single deployment it fronts), and a path prefix is preserved (`https://host/mnem/join/dep` -> base
    `https://host/mnem`). `invite` is read from the query under any of the spellings an intake link has
    used (`invite`, `token`, `invite_token`); other query fields are ignored rather than guessed at."""
    from urllib.parse import parse_qs, urlsplit, urlunsplit

    raw = (pasted or "").strip()
    if not raw:
        raise JoinError("paste the archive's invite link (from its custodian: console → Add seat / invite), "
                        "or its intake URL if it takes joins without an invite")
    if "://" not in raw:
        raw = "https://" + raw          # a pasted host is a URL with the scheme left off
    try:
        parts = urlsplit(raw)
    except ValueError:      # its text repeats the pasted netloc, and would land in the log
        raise JoinError("that is not a URL — paste the intake or invite link") from None
    # a host with whitespace in it is prose, not a URL: without this check any typed sentence becomes a
    # netloc once the scheme is prepended, and the deposit fails later with a DNS error instead of here
    if not parts.netloc or any(c.isspace() for c in parts.netloc):
        raise JoinError("that is not a URL — paste the intake or invite link")
    # USERINFO IS REFUSED. This link is now the sole authority for where the join packet is deposited,
    # which archive it names, and the invite token that goes with it — and `https://real.example@evil.example`
    # reads as the real host while resolving to the attacker's. There is no legitimate intake URL with
    # credentials in it, so the ambiguity is refused rather than resolved.
    if "@" in parts.netloc:
        raise JoinError("that link carries credentials before the host (@) — the part AFTER the @ is the server this "
                        "would actually reach. Paste the plain intake or invite link.")
    if parts.scheme not in ("http", "https"):
        raise JoinError("that is not an http(s) link — an intake is reached over https")
    # A HOSTNAME, checked as one. `javascript:alert(1)` has no `://`, so prepending the scheme turns the
    # whole thing into a netloc with a nonsense port and the refusal would otherwise arrive as a DNS
    # failure at deposit time instead of here, where the operator can see what they pasted.
    try:
        host, port_ok = parts.hostname or "", (parts.port, True)[1]
    except ValueError:                  # a non-numeric "port" — `javascript:alert(1)` parses as one
        host, port_ok = "", False
    if not port_ok or not _HOSTNAME.match(host):
        raise JoinError("that link does not name a host — paste the intake or invite link "
                        "(e.g. https://join.example.net/join/archive?invite=…)")
    q = parse_qs(parts.query)
    # a STATED precedence, so two spellings in one link resolve the same way every time rather than by
    # whatever order the query happened to be written in
    invite = next((v[0].strip() for k in ("invite", "invite_token", "token")
                   for v in [q.get(k) or []] if v and v[0].strip()), None)
    segs = [seg for seg in parts.path.split("/") if seg]
    deployment = None
    if "join" in segs:                  # …/join/<deployment> — the intake's own deposit path
        # the LAST occurrence: a base whose own path prefix contains a `join` segment
        # (`https://host/join/portal/join/dep`) would otherwise split at the prefix and get both the base
        # and the archive name wrong
        i = len(segs) - 1 - segs[::-1].index("join")
        deployment = segs[i + 1] if len(segs) > i + 1 else None
        segs = segs[:i]                 # everything before /join is the base's path prefix
    if deployment is not None and not _DEP_RE.match(deployment):
        # refused WITHOUT repeating it: the slug is the one part of a link the page shows back, and a token pasted
        # into the path (a mail app that encodes the `?`) would be shown with it
        raise JoinError("the archive name in that link is not a valid name (letters, digits, `-`, `_` and `.`) — "
                        "paste the intake link without anything after the archive name")
    if not all(_PREFIX_SEG.match(seg) for seg in segs):
        # the path BEFORE /join: refused without repeating it (a token lands here when a mail app encodes the `?`)
        raise JoinError("that link's path holds something an intake link does not (only letters, digits, `.`, `_`, "
                        "`~` and `-`) — paste the intake link without anything extra")
    base = urlunsplit((parts.scheme, parts.netloc, "/" + "/".join(segs) if segs else "", "", ""))
    return base.rstrip("/"), deployment, invite


# WHAT AN INVITE BRINGS, BEFORE THE DEPOSIT (archivist A1; OAR room-layer plan R3). The custodian publishes, at the
# intake, what a pre-approved invite will grant: each project with its role, each book's label, channel and access.
# The room asks for it with the token in a POST BODY (`POST <base>/join/<archive>/preview {"invite": …}`), never a
# URL, so the token lands in no log on either side. The answer is the intake's writing, so it is rebuilt field by
# field; anything else is dropped. An intake without A1, a revoked, used or expired invite, or any failure is
# simply "nothing to show" — the join goes on as before, and Packet 2 still says what came of each grant.
_PREVIEW_TIMEOUT = 5          # per socket operation
_PREVIEW_DEADLINE = 10        # the whole answer, however slowly the intake trickles it
_PREVIEW_MAX = 64 * 1024
_PREVIEW_ACCESS = ("read", "write")
_PREVIEW_UNSAFE = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _safe_text(v: str, n: int) -> str:
    """Control and direction characters dropped: the page shows the intake's words as they are."""
    return _PREVIEW_UNSAFE.sub("", v).strip()[:n]


def _same_key(a, b) -> bool:
    """Are these two addresses one chain key? Never the text: one key has a spelling per network."""
    try:
        return _ss58(a) == _ss58(b)
    except JoinError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is refused, not followed: the token is in the body, and it goes to the intake the link names and
    nowhere else (a 307 would re-send the body to wherever the intake pointed)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 — the handler's contract
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


_NS_SEATS = ("actant", "listener")
_NS_PATH_RE = re.compile(r"^(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63}){1,16}\Z")


def clean_brings(raw) -> Optional[dict]:
    """The intake's `brings`, rebuilt: `{projects: [{project_id, role}], books: [{label, channel, access}],
    namespaces?: [{path, seat}]}`, or None when there is nothing usable to show. `namespaces` (an invite that grants
    namespace seats, `content.invites.joiner_preview`) is kept: the join page shows what a seat it brings is, and the
    headless join refuses a link that would seat an actant (an interactive link)."""
    if not isinstance(raw, dict):
        return None
    projects, books, namespaces = [], [], []
    # a project or book row that is dropped is SAID (`unreadable`), so a page never shows a short list as the whole one
    bad = any(v is not None and (not isinstance(v, list) or len(v) > 64) for v in (raw.get("projects"), raw.get("books")))
    raw_ns = raw.get("namespaces")
    # a namespace row that fails its checks is never silently dropped: the headless join reads this list to refuse an
    # interactive (actant) link, and a dropped actant row would let such a link pass. `namespaces_unreadable` says
    # some row was not read, and `headless_join.interactive_refusal` refuses the whole link on it.
    ns_bad = raw_ns is not None and not isinstance(raw_ns, list)
    for n in (raw_ns if isinstance(raw_ns, list) else [])[:64]:
        if (isinstance(n, dict) and isinstance(n.get("path"), str) and _NS_PATH_RE.match(n["path"])
                and n.get("seat") in _NS_SEATS):
            namespaces.append({"path": n["path"], "seat": n["seat"]})
        else:
            ns_bad = True
    if isinstance(raw_ns, list) and len(raw_ns) > 64:
        ns_bad = True
    for p in (raw.get("projects") if isinstance(raw.get("projects"), list) else [])[:64]:
        if isinstance(p, dict) and _str(p.get("project_id")) and _str(p.get("role")):
            pid, role = _safe_text(p["project_id"], 128), _safe_text(p["role"], 64)
            if pid and role:
                projects.append({"project_id": pid, "role": role})
                continue
        bad = True
    for b in (raw.get("books") if isinstance(raw.get("books"), list) else [])[:64]:
        ch = b.get("channel") if isinstance(b, dict) else None
        if (isinstance(b, dict) and _str(b.get("label")) and isinstance(ch, int) and not isinstance(ch, bool)
                and ch > 0 and b.get("access") in _PREVIEW_ACCESS and _safe_text(b["label"], 120)):
            books.append({"label": _safe_text(b["label"], 120), "channel": ch, "access": b["access"]})
        else:
            bad = True
    # an invite for ONE address (archivist invite 1.5.0): the address, and the asker's name when the archive has one. The
    # name is another person's words, so it is shown as plain text on one line, and only beside an address
    wanted = who = None
    if raw.get("for_address") is not None:
        try:
            wanted = _ss58(raw["for_address"])
        except JoinError:
            bad = True
        name = raw.get("invited_by_name")
        if wanted and isinstance(name, str) and len(name) <= 120:
            name = " ".join(_safe_text(name, 120).split())
            who = name if any(c.isalnum() for c in name) and all(c.isprintable() or c in "\u200c\u200d" for c in name) else None
    if not projects and not books and not namespaces and not ns_bad and not bad and not wanted:
        return None
    out = {"projects": projects, "books": books}
    if wanted:
        out["for_address"] = wanted
    if who:
        out["invited_by_name"] = who
    if namespaces:
        out["namespaces"] = namespaces
    if ns_bad:
        out["namespaces_unreadable"] = True
    if bad:
        out["unreadable"] = True
    return out


def fetch_invite_preview(base: str, deployment: str, invite: str, *, opener=None) -> Optional[dict]:
    """What the invite brings, from the intake (`clean_brings`), or None. NEVER raises and never puts the token in
    a URL, an exception text or a log line: every failure is just None."""
    if not (base and deployment and invite) or not _DEP_RE.match(deployment):
        return None
    url = f"{base.rstrip('/')}/join/{urllib.parse.quote(deployment, safe='')}/preview"
    req = urllib.request.Request(url, data=json.dumps({"invite": invite}).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        op = opener or urllib.request.build_opener(_NoRedirect())
        with op.open(req, timeout=_PREVIEW_TIMEOUT) as resp:  # noqa: S310 — the intake the person's link names
            if resp.status != 200:
                return None
            end, raw = time.monotonic() + _PREVIEW_DEADLINE, b""
            while len(raw) <= _PREVIEW_MAX:
                if time.monotonic() > end:
                    return None                      # an intake trickling its answer holds no worker for long
                chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
                if not chunk:
                    break
                raw += chunk
            if len(raw) > _PREVIEW_MAX:
                return None
            body = json.loads(raw or b"{}")
    except Exception:  # noqa: BLE001 — an old intake (404/405), a refused or expired invite, a network fault
        return None
    return clean_brings(body.get("brings")) if isinstance(body, dict) else None


# A PRE-APPROVED INVITE'S GRANTS (archivist docs/preapproved-invites-plan.md): the custodian's seat applied every
# grant the invite recorded, in the same run, and Packet 2 says what came of each — `{kind: project, project_id,
# role, outcome, books: [{purpose, book_uuid, channel, tier, key}]}` / `{kind: book, book_uuid, channel, access,
# outcome}`, `outcome` granted | seated_no_key | failed (with `reason`). The packet is the custodian's writing, so
# every row is CHECKED and copied field by field — an unknown field or a non-string is dropped, never passed on —
# and a row of neither kind is not a grant. No key material is in a row (`key` is only whether one was sealed).
INVITE_GRANTS_FILE = "invite-grants.json"
_GRANT_OUTCOMES = ("granted", "seated_no_key", "failed")


def _str(v) -> Optional[str]:
    return v if isinstance(v, str) and v else None


def _int(v) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return None


def _invite_grant_rows(raw) -> Optional[list]:
    """The checked rows of a Packet 2 `grants` list, or None when the packet carries none (a plain join)."""
    if not isinstance(raw, list):
        return None
    out: list = []
    for r in raw:
        if not isinstance(r, dict) or r.get("kind") not in ("project", "book", "namespace"):
            continue
        outcome = r.get("outcome") if r.get("outcome") in _GRANT_OUTCOMES else "failed"
        row: dict = {"kind": r["kind"], "outcome": outcome}
        if _str(r.get("reason")):
            row["reason"] = r["reason"][:300]
        if r["kind"] == "project":
            if not _str(r.get("project_id")):
                continue
            row.update(project_id=r["project_id"], role=_str(r.get("role")))
            books = []
            for b in r.get("books") or []:
                if not isinstance(b, dict) or not _str(b.get("book_uuid")):
                    continue
                books.append({"purpose": _str(b.get("purpose")), "book_uuid": b["book_uuid"],
                              "channel": _int(b.get("channel")),
                              "tier": b.get("tier") if b.get("tier") in ("reader", "writer") else None,
                              "key": b.get("key") is True})
            row["books"] = books
        elif r["kind"] == "namespace":
            # the `namespace` invite grant (design: namespaces-and-services §3, archivist PR 2): the channel the invite
            # seats this address on, its path (the only place the room learns the NAME) and the seat. Checked field by
            # field; a row with no usable channel or path names nothing and is dropped.
            path = _str(r.get("path"))
            if _int(r.get("channel")) is None or not path or not path.startswith("/") or path == "/":
                continue
            seat = r.get("seat")
            if seat not in ("actant", "listener"):
                continue
            row.update(channel=_int(r.get("channel")), path=path[:300], seat=seat)
        else:
            if not _str(r.get("book_uuid")):
                continue
            row.update(book_uuid=r["book_uuid"], channel=_int(r.get("channel")),
                       access=r.get("access") if r.get("access") in ("read", "write") else None)
        out.append(row)
    return out


def _grant_book_labels(grants: list) -> dict:
    """`{book_uuid: label}` an invite's rows imply, for a granted book whose keyring entry named none."""
    out: dict = {}
    for g in grants:
        if g["kind"] == "project":
            for b in g.get("books") or []:
                purpose = f" {b['purpose']}" if b.get("purpose") else ""
                out[b["book_uuid"]] = f"{g['project_id']}{purpose} book"
        elif g["kind"] == "book" and g.get("channel") is not None:
            out[g["book_uuid"]] = f"book on channel {g['channel']}"
    return out


# THE IDENTITY'S LABEL RIDES IN THE JOIN PACKET as `profile.device` (actant-address plan R-1, 2026-11-30): when
# a custodian adds this address to a person the directory already holds, the label is what tells that
# person's addresses apart ("releaser", "laptop-1"). `profile` is advisory and unsigned, so the custodian
# sees it on the seat card and can change it; the toolbox drops a non-string and cuts it to 64 characters,
# and so does this. Set where the profile is WRITTEN (mint, reuse, restore), since the deposit sends the
# stored profile as it is: a reused identity carries its own label on this archive, not its source's.
_DEVICE_MAX = 64


def _with_device(profile: dict, label: Optional[str]) -> dict:
    out = dict(profile or {})
    label = (label or "").strip()[:_DEVICE_MAX]
    if label:
        out["device"] = label
    return out


def _principal_label(label) -> bool:
    from .books import is_principal_label        # lazy: books imports this module
    return is_principal_label(label)


class JoinService:
    def __init__(self, data_dir: str):
        self.root = os.path.expanduser(data_dir)
        # ONE lock over every change to an archive's identity folders — the migration, finishing a crashed
        # mint, and a mint itself. Re-entrant because a mint asks `identities()`, which migrates. Held
        # with a file lock as well (`_identity_lock`), because the `mnem` CLI builds the same services in
        # another process and its first touch of a legacy workspace migrates too.
        self._migrate_lock = threading.RLock()
        self._own = None
        self._lock_depth = 0
        self._poll_guard, self._poll_locks = threading.Lock(), {}      # one lock for each identity's folder (`poll`)
        self._challenge_lock = threading.Lock()
        self._challenges: dict = {}         # nonce -> (archive, expires, address, text): extension sign-ins
        self._word_fail_lock = threading.Lock()
        self._word_fails: dict = {}         # ("address", ss58) -> [monotonic times of wrong (or in-flight) checks]

    def _jr(self):
        # every POST the join deposit makes carries this machine's per-chain fingerprint (readingroom/machine_id.py);
        # the wrapper adds the header only inside `_machine_sending`, so nothing else the module posts carries it
        from .machine_id import install
        return install(archivist.core_ops("join_request"))

    def _machine_sending(self, disco: dict):
        """The fingerprint of THIS machine on the chain the intake named (`disco['genesis']`), scoped to one send.
        Never a reason a deposit fails: a machine ID that cannot be made or read sends no header."""
        from .machine_id import MachineId, sending
        genesis = (disco or {}).get("genesis")
        fp = None
        if genesis:
            try:
                fp = MachineId(self.root).fingerprint(genesis)
            except Exception:  # noqa: BLE001 — the header is additive; the deposit goes without it
                fp = None
        return sending(fp)

    def _load(self):
        return _call(self._jr)

    def _ns(self, dep: str, identity: Optional[str] = None,
            dep_dir: Optional[str] = None) -> argparse.Namespace:
        """The argparse shape the vault helpers bind with (mnem_core.ops.vault_cli.add_vault_args)."""
        return argparse.Namespace(vault=self._vault_arg(), deployment=dep, identity=identity,
                                  dep=dep_dir if dep_dir is not None else self.workspace(dep))

    # ------------------------------------------------------------------ identities

    def archive_dir(self, dep: str) -> str:
        """`<data_dir>/join/<archive>/` — the identity folders and the active pointer live here."""
        if not dep or not _DEP_RE.match(dep):
            raise JoinError("archive name must be a simple label (letters, digits, - _ .)")
        return os.path.join(self.root, "join", dep)

    def identities(self, dep: str) -> list[str]:
        """The identity folders this room holds for `dep`, sorted. A folder counts once it holds its seat
        (`seat.json`, every identity minted or added since identity plan I3, whose keys are only in the
        operator vault) or, until the migration moves it, a legacy `join-keys.json` — a mint lands in a
        staging folder and is renamed in only after that."""
        self._migrate(dep)
        base = self.archive_dir(dep)
        if not os.path.isdir(base):
            return []
        return sorted(e.name for e in os.scandir(base)
                      if e.is_dir() and _IDENT_RE.match(e.name) and _holds_identity(e.path))

    def active_identity(self, dep: str) -> Optional[str]:
        """The identity routes act as: the request's pin when one is open, else the machine's pointer.
        An archive with exactly one identity and no pointer needs none; one with several and no pointer
        has NO active identity (`state()` says `choose`) rather than whichever sorted first. A pointer that
        names a seat this room does not hold — the custodian above all (custodian mode) — is no active
        identity either, never a fallback to another seat."""
        pin = _PIN.get()
        if pin is not None and dep in pin:
            return pin[dep]
        ident = self._active_on_disk(dep)
        if pin is not None:
            pin[dep] = ident
        return ident

    def _active_on_disk(self, dep: str) -> Optional[str]:
        idents = self.identities(dep)
        # ONE POINTER (identity plan C2): the machine's `active-identity.json` in the operator vault, which
        # mnem operator reads and writes too. A switch made there (or by hand) is the room's switch, with no
        # restart, and a switch made here is mnem operator's.
        self._adopt_legacy_pointer(dep, idents)
        try:
            rec = self._read_pointer(dep)
        except JoinError:
            return None             # a pointer nobody can read decides nothing, and nothing is guessed past it
        if rec is None:
            return idents[0] if len(idents) == 1 else None
        for i in idents:
            try:
                if self.address(dep, i) == rec["address"]:
                    return i
            except JoinError:
                continue
        return None

    def set_active(self, dep: str, identity: str) -> str:
        """Make `identity` the archive's active identity — the machine's, so mnem operator follows. Takes
        effect for the NEXT request — the one in flight keeps the identity it started with, except this
        request itself, which now acts as it. The pointer is the only record of the choice, so a pointer
        that cannot be written is a refusal, never a switch the room alone believes in."""
        if identity not in self.identities(dep):
            raise JoinError(f"{dep}: this room holds no identity {identity!r}")
        self._write_active(dep, identity)
        pin = _PIN.get()
        if pin is not None:
            pin[dep] = identity
        self._refresh_local_md(dep)
        return identity

    def _refresh_local_md(self, dep: str) -> None:
        """The operator vault's LOCAL.md (C11) names the active identity: regenerate it after a switch. Only when
        the vault has a folder for this deployment; never a reason the switch fails."""
        try:
            from content import operator_vault as ov
            root = self._vault_root()
            if hasattr(ov, "refresh_local_md") and os.path.isdir(ov.deployment_dir(root, dep)):
                ov.refresh_local_md(root)
        except Exception:  # noqa: BLE001
            pass

    def _write_active(self, dep: str, identity: str) -> None:
        """Point the machine at `identity`: its ADDRESS, plus the vault's name for it when the vault knows
        the seat (a legacy room-only seat is named by its room folder), in the vault's own file and mode."""
        from content import operator_vault as ov
        from content.keyring import atomic_write_text
        addr = self.address(dep, identity)
        if not addr:
            raise JoinError(f"{dep}: {identity} names no address, so the machine cannot be pointed at it")
        root = self._vault_root()
        try:
            vault_name = ov.identity_for_address(root, dep, addr)
        except ov.VaultError:
            vault_name = None
        try:
            # the vault's own constructors, so its folders get the vault's modes (and a cloud-synced root is
            # refused here as it is at a mint)
            ov.init_deployment(ov.init_vault(root), dep)
            atomic_write_text(self._shared_active_path(dep),
                              json.dumps({"address": addr, "identity": vault_name or identity,
                                          "set_by": "reading-room",
                                          "set_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
                                         indent=2), mode=0o600)
        except (OSError, ov.VaultError) as e:
            raise JoinError(f"{dep}: the machine's active identity could not be recorded in the operator vault "
                            f"at {root} ({type(e).__name__}: {e}) — nothing was switched") from e

    def _adopt_legacy_pointer(self, dep: str, idents: list) -> None:
        """The room's OWN pointer (`join/<archive>/active-identity.json`, before identity plan I3) is folded
        into the machine's once, when the machine has none yet, and then removed. A machine choice that
        already exists wins: it is the newer record of the two tools' shared choice."""
        legacy = os.path.join(self.archive_dir(dep), LEGACY_ACTIVE_NAME)
        if not os.path.exists(legacy):
            return
        try:
            with open(legacy, encoding="utf-8") as f:
                name = (json.load(f) or {}).get("identity")
        except (OSError, ValueError, AttributeError):
            name = None
        try:
            # THE NEWER OF THE TWO, as the room decided before I3 — once. A room switch whose shared write failed
            # left the room's pointer newer than the machine's, and that switch is the person's last choice.
            if name in idents and (self._read_pointer(dep) is None or self._newer_than_machine(dep, legacy)):
                self._write_active(dep, name)
        except JoinError:
            return                  # left in place: the next touch retries, and nothing reads it meanwhile
        try:
            os.remove(legacy)
        except OSError:
            pass

    def _newer_than_machine(self, dep: str, legacy: str) -> bool:
        try:
            return os.stat(legacy).st_mtime_ns > os.stat(self._shared_active_path(dep)).st_mtime_ns
        except OSError:
            return False

    def shareable(self, dep: str) -> bool:
        """Whether a switch here can be recorded as the machine's choice: a vault root that is not cloud-synced,
        whose deployment folder (or nearest existing parent) this process may write."""
        from content import operator_vault as ov
        try:
            root = self._vault_root()
            if ov.is_synced_location(root):
                return False
            p = ov.deployment_dir(root, dep)
        except Exception:  # noqa: BLE001
            return False
        while not os.path.exists(p):
            parent = os.path.dirname(p)
            if parent == p:
                return False
            p = parent
        return os.access(p, os.W_OK)

    def _shared_active_path(self, dep: str) -> str:
        from content import operator_vault as ov
        return ov.active_identity_path(self._vault_root(), dep)

    def _read_pointer(self, dep: str) -> Optional[dict]:
        """The machine's pointer for `dep` — `{address, identity, set_by, set_at}` — or None when there is no
        file. One that exists and does not read (not JSON, no address) is a JoinError naming it."""
        from content import operator_vault as ov
        try:
            return ov.read_active_identity(self._vault_root(), dep)
        except ov.VaultError as e:
            raise JoinError(f"{dep}: {e}") from e

    def shared_active(self, dep: str) -> Optional[dict]:
        """The machine's choice for `dep` — `{address, identity, set_by, set_at}` — or None (absent or
        unreadable)."""
        try:
            return self._read_pointer(dep)
        except Exception:  # noqa: BLE001
            return None

    def custodian_mode(self, dep: str) -> Optional[dict]:
        """When the machine's pointer names the deployment's CUSTODIAN identity (custodian mode, set with
        `ops/identity.py use`): who it is and its recorded context — names and coordinates only, read through
        the vault's own validator. The room binds nothing in custodian mode. None otherwise."""
        from content import operator_vault as ov
        rec = self.shared_active(dep)
        if not rec:
            return None
        root = self._vault_root()
        try:
            name = ov.identity_for_address(root, dep, rec["address"])
            ident = ov.read_identity_safe(root, dep, name) or {}
            if ov.identity_kind(ident) != ov.CUSTODIAN:
                return None
        except ov.VaultError:
            return None         # unreadable, or a kind nobody knows: not custodian mode, and nothing is bound
        out = {"identity": name, "address": rec["address"], "label": ident.get("label") or name.split("--")[0],
               "set_by": rec.get("set_by"), "set_at": rec.get("set_at")}
        try:
            block = ov.custodian_block(ident)
            out.update({"seed_secret": block.get("seed_secret"), "secret_project": block.get("secret_project"),
                        "inventory": block.get("inventory"), "sudo": bool(block.get("sudo_seed_secret"))})
        except ov.VaultError as e:
            # a record that does not validate is shown as broken and nothing of it is copied out
            out["broken"] = type(e).__name__
        return out

    @contextlib.contextmanager
    def acting(self, dep: str, identity: str) -> Iterator[None]:
        """Act as `identity` on `dep` for the block, whatever the active pointer says — for work that
        belongs to one identity and outlives the request that started it (a lane's landed window, the
        start-up sweep of an identity that is not the active one)."""
        if identity not in self.identities(dep):
            raise JoinError(f"{dep}: this room holds no identity {identity!r}")
        pin = dict(_PIN.get() or {})
        pin[dep] = identity
        token = _PIN.set(pin)
        try:
            yield
        finally:
            _PIN.reset(token)

    def workspace(self, dep: str, identity: Optional[str] = None) -> str:
        """The identity's folder; `identity=None` is the archive's active identity. Refuses when there is
        none, rather than handing back a path that would silently read as an empty workspace."""
        base = self.archive_dir(dep)
        if identity is not None:
            if identity not in self.identities(dep):
                raise JoinError(f"{dep}: this room holds no identity {identity!r}")
            return os.path.join(base, identity)
        ident = self.active_identity(dep)
        if ident is None:
            if self.identities(dep):
                raise JoinError(f"{dep}: this room holds several identities and none is active — "
                                "choose one")
            raise JoinError(f"{dep}: no identity for this archive yet — mint one with the join wizard")
        return os.path.join(base, ident)

    def _read(self, dep: str, name: str, identity: Optional[str] = None, *, secrets: bool = True) -> Optional[dict]:
        """A working-state file of the identity's folder, or None. KEYS ARE NOT READ HERE: `keys()` reads
        them, from the operator vault for a seated identity. Packet 2 and the intake receipt fall back to the
        vault's own copy (`state/`) for a seated identity whose folder has none — an identity added from the
        vault keeps them there, with Packet 2's relay token in `keys/relay.token`."""
        if name in _KEY_FILES:
            raise JoinError(f"internal: {name} is read through keys(), never as a workspace file")
        if identity is None and self.active_identity(dep) is None:
            return None     # nothing minted (or nothing chosen) yet: every workspace file is absent
        d = self.workspace(dep, identity)
        p = os.path.join(d, name)
        if not os.path.exists(p):
            if name in _VAULT_STATE:
                seat = self._any_seat(d)
                if seat is not None:
                    from content import operator_vault as ov
                    try:
                        return ov.read_state(seat["vault"], seat["deployment"], seat["identity"], name,
                                             with_secrets=secrets)
                    except ov.VaultError as e:
                        raise JoinError(f"{dep}: the vault's {name} for {seat['identity']} does not read "
                                        f"({type(e).__name__})") from e
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    # ------------------------------------------------------------------ keys (from the vault)

    def _seat(self, folder: str) -> Optional[dict]:
        """The seat of an identity folder, checked: it must be this room's vault, this archive's
        deployment, and an OPERATOR identity there. None for a legacy folder (its keys are beside it)."""
        if os.path.exists(os.path.join(folder, "join-keys.json")) or not os.path.exists(
                os.path.join(folder, SEAT_NAME)):
            return None
        return self._seat_unchecked(folder)

    def _any_seat(self, folder: str) -> Optional[dict]:
        """The folder's checked seat whether or not a legacy key file is still beside it; None with no seat."""
        if not os.path.exists(os.path.join(folder, SEAT_NAME)):
            return None
        return self._seat_unchecked(folder)

    def _seat_unchecked(self, folder: str) -> dict:
        """`_seat`'s checks on a folder's seat whether or not a legacy key file sits beside it (a migration cut
        short leaves both)."""
        return self._seat_and_record(folder)[0]

    @staticmethod
    def _record_shape_problem(rec: dict) -> Optional[str]:
        """What makes a vault identity record's guard fields unreadable, or None. The guards in front of key
        material read `kind`, the machine mark, the agent mark and `backed_up`; a field of the wrong type there
        cannot say whether the identity is a custodian, a machine or an agent, so it is refused rather than read
        as "none of those". A `null` is read as absent (mnem-core itself tolerates `"backed_up": null`)."""
        kind = rec.get("kind")
        if kind is not None and not isinstance(kind, str):
            return f"its kind is a {type(kind).__name__}"
        if isinstance(kind, str) and not kind.strip():
            # mnem-core reads `kind or OPERATOR`, so an emptied kind would read as an operator: it is refused instead
            return "its kind is empty"
        if rec.get("custodian") is not None and kind != "custodian":
            # a custodian block on a record of another kind: the kind field is the part that is broken
            return f"it carries a custodian block but its kind is {kind!r}"
        prof = rec.get("profile")
        if prof is not None and not isinstance(prof, dict):
            return f"its profile is a {type(prof).__name__}"
        for where, src in (("record", rec), ("profile", prof or {})):
            for mark in ("machine", "agent"):
                m = src.get(mark)
                if m is not None and not isinstance(m, dict):
                    return f"its {where}'s {mark} mark is a {type(m).__name__}"
        acks = rec.get("backed_up")
        if acks is not None and not (isinstance(acks, list) and all(isinstance(a, dict) for a in acks)):
            return "its backed_up is not a list of acknowledgements"
        return None

    @classmethod
    def _shaped_record(cls, ov, root: str, dep: str, name: str) -> Optional[dict]:
        """A vault identity record for a LISTING (what the room offers to adopt or carry), or None when it does not
        read as an object or its guard fields are unreadable (`_record_shape_problem`) — such a record is not
        offered, the same way the key guards refuse it (an emptied kind must not read as an operator here either)."""
        rec = ov.read_identity_safe(root, dep, name)
        if not isinstance(rec, dict) or cls._record_shape_problem(rec):
            return None
        return rec

    def _seat_and_record(self, folder: str) -> tuple:
        """The folder's checked seat and the vault record behind it, read STRICTLY: this check stands in front of
        key material, so it FAILS CLOSED. A seated folder whose record is missing, not JSON, not an object, not
        readable (permissions, a directory in its place) or carries guard fields of the wrong type is refused —
        the custodian kind, the machine mark or the agent mark may be in exactly the part that is broken. A
        missing record is refused too: a seated identity was recorded by its mint (`_ensure_vault_record`
        repairs only unseated folders). A LEGACY folder with no seat never reaches here; it keeps its keys beside
        it and has no vault record to consult, so its keys are still served, by design, until it migrates."""
        seat = _call(self._load().vcli.read_workspace_seat, folder)
        if seat is None:
            raise JoinError(f"{os.path.basename(folder)} has no seat that reads — {UNREADABLE_RECORD}")
        return self._check_seat(folder, seat)

    def _check_seat(self, folder: str, seat: dict) -> tuple:
        """`_seat_and_record`'s checks on a seat ALREADY READ (once) from the folder: `(seat, record)`. Nothing here
        reads seat.json again — the vault it names is compared with this room's on this one dict."""
        from content import operator_vault as ov
        mine = self._vault_root()
        if os.path.realpath(os.path.expanduser(seat["vault"])) != os.path.realpath(os.path.expanduser(mine)):
            raise JoinError(f"the workspace {folder} belongs to the operator vault at {seat['vault']}, and this room "
                            f"uses {mine} — refusing to act with another vault's identity")
        dep = os.path.basename(os.path.dirname(folder))
        if seat["deployment"] != dep:
            raise JoinError(f"{dep}: {os.path.basename(folder)} is seated on {seat['deployment']!r}, not this "
                            "archive — refusing to act with another archive's identity")
        try:
            rec = ov.read_identity(seat["vault"], dep, seat["identity"])
        except (ov.VaultError, OSError, ValueError) as e:
            raise JoinError(f"{dep}: the vault's record for {seat['identity']} does not read "
                            f"({type(e).__name__}) — {UNREADABLE_RECORD}") from e
        if not isinstance(rec, dict):
            raise JoinError(f"{dep}: the operator vault has no record for {seat['identity']} — {UNREADABLE_RECORD}")
        problem = self._record_shape_problem(rec)
        if problem:
            raise JoinError(f"{dep}: the vault's record for {seat['identity']} does not read ({problem}) — "
                            f"{UNREADABLE_RECORD}")
        ss58 = rec.get("ss58")
        if not isinstance(ss58, str) or not ss58 or ss58 != seat["address"]:
            # the record must be THIS seat's: a record copied or linked over from another identity would otherwise
            # open this folder's keys under that other identity's kind
            raise JoinError(f"{dep}: the vault records {seat['identity']} as {ss58!r}, and its seat here names "
                            f"{seat['address']} — refusing to guess which seat this is; {UNREADABLE_RECORD}")
        try:
            # a disposable agent acts in its OWN room as an operator does (docs/agent-environments.md)
            kind = ov.OPERATOR if is_disposable_agent(rec) else ov.identity_kind(rec)
        except ov.VaultError as e:
            raise JoinError(f"{dep}: the vault's record for {seat['identity']} does not read "
                            f"({type(e).__name__}) — {UNREADABLE_RECORD}") from e
        if kind != ov.OPERATOR:
            raise JoinError(f"{dep}: {seat['identity']} is the {kind} in the vault — the room acts only as "
                            "an operator")
        return seat, rec

    def keys(self, dep: str, identity: Optional[str] = None) -> Optional[dict]:
        """The identity's join keys (mnemonic, enc private key) for THIS process to sign or unseal with —
        from the operator vault for a seated identity, from a legacy folder's own file until the migration.
        Never returned to a caller outside the process, never logged. None when nothing is minted."""
        if identity is None and self.active_identity(dep) is None:
            return None
        return self._checked_keys(self.workspace(dep, identity))[1]

    def _checked_keys(self, folder: str, guard=None) -> tuple:
        """`(record, keys)` for a room identity folder, with seat.json and the vault record read ONCE
        (`_check_seat`) and the keys opened from THAT checked seat: no later read of seat.json decides whose
        keys these are, so a seat swapped after the checks cannot hand out another identity's keys. `guard(rec)`
        runs on the checked record BEFORE any key is opened. The record is None for a LEGACY folder (no seat: its
        keys are beside it, and there is no vault record to consult); its keys are read as they always were."""
        from content import operator_vault as ov
        # seat.json is read ONCE, and that one read decides both the branch and whose keys open: a seat that
        # appears after it is never followed, and a seat swapped after it is never re-read
        seat = _call(self._load().vcli.read_workspace_seat, folder)
        legacy = os.path.join(folder, "join-keys.json")
        if seat is None:
            if guard is not None:
                guard(None)
            try:
                with open(legacy, encoding="utf-8") as f:
                    keys = json.load(f)
            except FileNotFoundError:
                return None, None          # nothing minted here
            except (OSError, ValueError) as e:
                raise JoinError(f"the join keys beside {os.path.basename(folder)} do not read "
                                f"({type(e).__name__})") from None
            if not isinstance(keys, dict):
                raise JoinError(f"the join keys beside {os.path.basename(folder)} do not read (not an object)")
            return None, keys
        # the seat's checks, before any key is opened — also for a folder a migration left with both a seat and
        # its legacy key file (`_seat` would skip that one as legacy)
        seat, rec = self._check_seat(folder, seat)
        if guard is not None:
            guard(rec)
        if os.path.exists(legacy):
            try:
                with open(legacy, encoding="utf-8") as f:
                    keys = json.load(f)
            except (OSError, ValueError) as e:
                raise JoinError(f"the join keys beside {os.path.basename(folder)} do not read "
                                f"({type(e).__name__})") from None
            where = "the join-keys.json beside it"
        else:
            try:
                keys = ov.read_join_keys(seat["vault"], seat["deployment"], seat["identity"])
            except (ov.VaultError, OSError, ValueError) as e:
                raise JoinError(f"{seat['deployment']}: the vault's keys for {seat['identity']} do not read "
                                f"({type(e).__name__})") from None
            if not keys:
                raise JoinError(f"{seat['deployment']}: the vault holds no keys for {seat['identity']}")
            where = "the vault's keys"
        if not isinstance(keys, dict) or str(keys.get("sr25519_address") or "") != seat["address"]:
            # bound to the seat that was CHECKED, not to whatever seat.json says by now
            raise JoinError(f"{seat['deployment']}: {where} for {seat['identity']} are not {seat['address']}'s "
                            "(the seat that was checked); refusing to act with another seat's keys")
        return rec, keys

    # ------------------------------------------------------------------ post-quantum native (build plan N5)

    def _pq_words_in(self, folder: str) -> Optional[str]:
        """The PQ words of the identity in `folder`, IN PROCESS ONLY (never returned to a caller outside it, never
        logged): the vault's `keys/pq-words.json` for a seated identity, the legacy `<folder>/pq-words.json` else."""
        jr = self._load()
        try:
            return _call(jr.read_pq_words, folder)
        except JoinError:
            return None

    def born_native(self, dep: str, identity: Optional[str] = None) -> bool:
        """Whether the identity was born post-quantum native (its vault record's marker, or join keys that say their
        enc key comes from the PQ seed). Nothing secret leaves; a seat that does not read says False here."""
        from . import pqnative
        if identity is None and self.active_identity(dep) is None:
            return False
        try:
            rec, keys = self._checked_keys(self.workspace(dep, identity))
        except JoinError:
            return False
        return pqnative.born_native(rec, keys)

    def _heal_one_phrase(self, addr: str) -> None:
        """`_heal_record` for every record of `addr` in this vault, each under its archive's lock."""
        from content import operator_vault as ov

        from . import wrong_copies
        root = self._vault_root()
        for d, n, rec in list(wrong_copies._records(ov, root)):
            if str(rec.get("ss58") or "") == addr and not rec.get(wrong_copies.ONE_PHRASE_FIELD) and _DEP_RE.match(d):
                with self._identity_lock(d):
                    self._heal_record(d, n)

    def _heal_record(self, dep: str, identity: str) -> None:
        """Put the one-phrase mark back on a vault record that lost it: the room stopped between writing the keys, which
        carry it, and the record. Only an identity that nothing says the origin of is looked at, and only its mark is read.
        The caller holds the archive's identity lock."""
        from content import operator_vault as ov

        from . import wrong_copies
        root = self._vault_root()
        rec = wrong_copies._record(ov, root, dep, identity)
        if not rec or rec.get(wrong_copies.ONE_PHRASE_FIELD) or rec.get("pq_native") or not_a_persons(rec) \
                or any(os.path.exists(os.path.join(ov.state_dir(root, dep, identity), s))
                       for s in ("restored-from-words.json", "reused-from.json")):
            return
        try:
            mark = (ov.read_join_keys(root, dep, identity) or {}).get(wrong_copies.ONE_PHRASE_FIELD)
            if mark:
                ov.write_identity(root, dep, identity, dict(rec, **{wrong_copies.ONE_PHRASE_FIELD: mark}))
        except (ov.VaultError, OSError, ValueError, AttributeError):
            return              # it stays as it is; its send gate reads the key file too

    def one_phrase(self, dep: str, identity: Optional[str] = None) -> bool:
        """Is it the identity of a person who said they never had a second phrase (wrong_copies.py)?"""
        from . import wrong_copies
        if identity is None and self.active_identity(dep) is None:
            return False
        try:
            return any(wrong_copies.one_phrase(x) for x in self._checked_keys(self.workspace(dep, identity)))
        except JoinError:
            return False

    def pq_words_missing(self, dep: str, identity: Optional[str] = None) -> bool:
        """A born-native identity whose PQ words are not on this machine (restored from its account words alone)."""
        from . import pqnative
        if identity is None and self.active_identity(dep) is None:
            return False
        try:
            folder = self.workspace(dep, identity)
            rec, keys = self._checked_keys(folder)
        except JoinError:
            return False
        return pqnative.born_native(rec, keys) and not self._pq_words_in(folder)

    def reader_private(self, dep: str, identity: Optional[str] = None) -> bytes:
        """The private key this identity's grants are opened with, in process only. A born-native identity opens with
        the 96-byte bundle from its PQ seed ALONE (checked to give its enc key); one restored from its account words
        alone opens only what is sealed to the account words' own key, and its PQ-seed grants stay closed. Every other
        identity: `recipient_keys.recipient_private`, as before. Raises JoinError (plain, no word or key in it)."""
        from . import pqnative
        folder = self.workspace(dep, identity)
        rec, keys = self._checked_keys(folder)
        if not keys or not keys.get("enc_private_hex"):
            raise JoinError(f"{dep}: no X25519 keypair for this identity — a grant is sealed to the key the join minted")
        born = pqnative.born_native(rec, keys)
        words = self._pq_words_in(folder) if born else None
        if born and not words and not pqnative.pq_derived(keys):
            # restored from the account words alone: their own key opens the old content, nothing sealed to the PQ seed
            born = False
        try:
            return pqnative.reader_private(keys, born=born, pq_words=words)
        except pqnative.PqRefused as e:
            raise JoinError(f"{dep}: {e}") from None
        finally:
            del words, keys

    def hybrid_enc_key_entry(self, dep: str, identity: Optional[str] = None) -> Optional[dict]:
        """The principal `enc_keys[]` entry (YIP-0038) publishing this identity's hybrid X25519+ML-KEM-1024 PUBLIC key,
        derived on demand from the words in the vault (PQ plan Q1.2). Opens the keys inside this process, returns only the
        public entry, and never keeps or logs the words. None when nothing is minted, there are no words, the enc key was
        not derived from them (an older identity: its enc key must be rotated first), or ML-KEM is unavailable here."""
        if identity is None and self.active_identity(dep) is None:
            return None
        try:
            rec, keys = self._checked_keys(self.workspace(dep, identity))
        except JoinError:
            return None
        if not keys or not keys.get("sr25519_mnemonic") or not keys.get("enc_public_hex"):
            return None
        from . import pqnative
        if pqnative.born_native(rec, keys):
            # a BORN-NATIVE identity (N5) never builds the old-seed entry (design PD1): its hybrid key is the PQ-seed one.
            # By the MARKER too, not only by its keys: one restored from its account words alone has account-word keys
            return None
        try:
            from content.keywrap import hybrid_enc_key_entry
            from substrateinterface import Keypair
            seed = bytes(Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format=42).seed_hex)
            return hybrid_enc_key_entry(seed, enc_key_hex=keys["enc_public_hex"])
        except Exception:  # noqa: BLE001 — never let a phrase reach a message
            return None

    def public(self, dep: str, identity: Optional[str] = None) -> Optional[dict]:
        """The identity's PUBLIC facts — `{sr25519_address, enc_public_hex}` — without opening a key: a
        seated identity's come from its seat and its vault record. None when nothing is minted."""
        if identity is None and self.active_identity(dep) is None:
            return None
        d = self.workspace(dep, identity)
        seat = self._seat(d)
        if seat is None:
            p = os.path.join(d, "join-keys.json")
            if not os.path.exists(p):
                return None
            try:
                with open(p, encoding="utf-8") as f:
                    keys = json.load(f) or {}
            except (OSError, ValueError) as e:
                raise JoinError(f"{dep}: {os.path.basename(d)}'s join-keys.json does not read "
                                f"({type(e).__name__})") from e
            if not isinstance(keys, dict):
                raise JoinError(f"{dep}: {os.path.basename(d)}'s join-keys.json is not a key file")
            return {"sr25519_address": keys.get("sr25519_address"), "enc_public_hex": keys.get("enc_public_hex")}
        from content import operator_vault as ov
        rec = ov.read_identity_safe(seat["vault"], dep, seat["identity"]) or {}
        if rec.get("ss58") and rec["ss58"] != seat["address"]:
            raise JoinError(f"{dep}: the vault records {seat['identity']} as {rec['ss58']}, and its seat here names "
                            f"{seat['address']} — refusing to guess which seat this is")
        return {"sr25519_address": seat["address"], "enc_public_hex": rec.get("enc_public_hex")}

    def address(self, dep: str, identity: Optional[str] = None) -> Optional[str]:
        return (self.public(dep, identity) or {}).get("sr25519_address")

    _address_of = address

    def keyring_path(self, dep: str, identity: Optional[str] = None) -> Optional[str]:
        """Where the identity's content keyring is: the vault identity's `keys/content-keyring.json` for a
        seated identity, a legacy folder's `<archive>-keyring.json`. The file may not exist yet."""
        if identity is None and self.active_identity(dep) is None:
            return None
        d = self.workspace(dep, identity)
        # WHICHEVER SIDE HOLDS IT: a legacy folder's own file while it is there (a migration that has not moved
        # it yet included), else the vault's for a folder with a seat — so a migration cut short at any step
        # still reads the keyring wherever it is at that moment
        legacy = os.path.join(d, f"{dep}-keyring.json")
        seat = self._any_seat(d)
        if seat is None:
            return legacy
        from content import operator_vault as ov
        vault = ov.keyring_path(seat["vault"], dep, seat["identity"])
        # the room's own file wins only while the folder still holds its join keys (a migration that has not moved
        # the keyring yet). In a seated folder a room keyring is a stray, and the vault's is the identity's.
        if (os.path.exists(os.path.join(d, "join-keys.json")) and os.path.exists(legacy)
                and not (os.path.exists(vault) and os.path.samefile(legacy, vault))):
            return legacy
        return vault

    def join_response(self, dep: str, identity: Optional[str] = None) -> dict:
        """The parsed join response (Packet 2) or {} — the public, TOLERANT read the status bar
        uses to find a deployment's genesis/rpc: an absent OR hand-corrupted workspace file reads
        as {}, never an exception that would 500 a page that only wanted to show an address."""
        try:
            return self._read(dep, "join-response.json", identity) or {}
        except (ValueError, OSError, JoinError):
            return {}

    # ------------------------------------------------------------------ migration

    @contextlib.contextmanager
    def _identity_lock(self, dep: str) -> Iterator[None]:
        """The in-process lock plus an advisory lock on `join/.<archive>.lock`, so the server and a CLI
        run cannot both move one workspace. The file sits OUTSIDE the archive folder, so no migration
        ever moves it. Where `fcntl` does not exist (Windows) only the in-process half holds."""
        with self._migrate_lock:
            if self._lock_depth:
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return
            try:
                import fcntl
            except ImportError:
                fcntl = None
            f = None
            if fcntl is not None:
                os.makedirs(os.path.join(self.root, "join"), mode=0o700, exist_ok=True)
                f = open(os.path.join(self.root, "join", f".{dep}.lock"), "a")
                fcntl.flock(f, fcntl.LOCK_EX)
            self._lock_depth = 1
            try:
                yield
            finally:
                self._lock_depth = 0
                if f is not None:
                    fcntl.flock(f, fcntl.LOCK_UN)
                    f.close()

    def _migrate(self, dep: str) -> None:
        """Move a single-identity workspace (`join/<archive>/join-keys.json` and everything beside it)
        into its identity folder. Nothing is copied and nothing is lost: each entry is `os.rename`d into
        `<name>.migrating/`, and the folder is renamed to `<name>` only once it is whole. The
        `.migrating` folder is created BEFORE anything moves and is the whole record of a migration in
        progress — its name is the decision, so a resumed run never re-decides it — and a crash anywhere
        is finished by the next call: whatever is still at the root moves in, then the rename. (The
        order the entries move in does not matter; a test cuts the run short before every step.) Worktrees and lanes rebuild every path from their folder, so a moved
        staged batch or an owed anchoring window is found where it now lives."""
        base = self.archive_dir(dep)
        if not os.path.isdir(base):
            return
        if not os.path.exists(os.path.join(base, "join-keys.json")) and not any(
                n.endswith(_MIGRATING) or n.startswith(_STAGING) for n in os.listdir(base)):
            return
        with self._identity_lock(dep):
            self._finish_crashed_mints(dep, base)
            names = os.listdir(base)
            moving = sorted(n for n in names if n.endswith(_MIGRATING)
                            and _IDENT_RE.match(n[:-len(_MIGRATING)]))
            legacy = os.path.join(base, "join-keys.json")
            if moving:
                target = os.path.join(base, moving[0])
            elif os.path.exists(legacy):
                try:
                    with open(legacy, encoding="utf-8") as f:
                        keys = json.load(f)
                except (OSError, ValueError) as e:
                    raise JoinError(f"{dep}: the workspace's join-keys.json does not parse "
                                    f"({type(e).__name__}) — it cannot be moved into an identity "
                                    "folder until it is repaired; nothing has been moved") from e
                target = os.path.join(base, self._legacy_identity_name(dep, keys) + _MIGRATING)
                os.makedirs(target, mode=0o700, exist_ok=True)
            else:
                return
            if not os.path.exists(legacy) and not os.path.exists(os.path.join(target, "join-keys.json")):
                return      # a `.migrating` folder with no keys anywhere: not ours to finish
            entries = [n for n in os.listdir(base)
                       # `.adopting-…` is excluded as defence in depth: today the sweep above has
                       # already removed any stale one under this same lock, and a live adopt holds it
                       if not (n.endswith(_MIGRATING) or n == LEGACY_ACTIVE_NAME or _IDENT_RE.match(n)
                               or n.startswith(_STAGING))]
            for n in sorted(entries):
                dst = os.path.join(target, n)
                if os.path.lexists(dst):
                    raise JoinError(f"{dep}: cannot move {n} into {os.path.basename(target)} — it is "
                                    "already there; the workspace needs a look by hand")
                os.rename(os.path.join(base, n), dst)
            final = target[:-len(_MIGRATING)]
            if os.path.lexists(final):
                raise JoinError(f"{dep}: cannot finish moving the workspace into "
                                f"{os.path.basename(final)} — a folder of that name already exists")
            os.rename(target, final)

    def _finish_crashed_mints(self, dep: str, base: str) -> None:
        """A `.minting-…` folder that holds its seat (or, from before identity plan I3, `join-keys.json`) is
        a mint that crashed between the archivist's write and the room's rename: the identity exists, so the
        folder is finished into its identity folder — a seated one under the vault identity its seat names,
        a legacy one exactly as a legacy workspace is named. One with NEITHER is an aborted mint's empty
        scaffolding, left for the next mint to ignore. Caller holds `_migrate_lock`."""
        for n in sorted(os.listdir(base)):
            src = os.path.join(base, n)
            if n.startswith((".adopting-", ".reusing-")):
                # an adopt (or a reuse) killed before its rename: everything in it is rebuilt from the vault,
                # and a live one holds this lock from its staging folder to its rename — so a stale one is
                # removed rather than left lying unseen. A reuse's vault identity stays, and "Add from vault"
                # offers it.
                import shutil
                shutil.rmtree(src, ignore_errors=True)
                continue
            if not n.startswith(".minting-"):
                continue
            if (os.path.exists(os.path.join(src, SEAT_NAME))
                    and not os.path.exists(os.path.join(src, "join-keys.json"))):
                seat = _call(self._load().vcli.read_workspace_seat, src)
                final = os.path.join(base, seat["identity"])
                if not _IDENT_RE.match(seat["identity"]) or os.path.lexists(final):
                    raise JoinError(f"{dep}: a crashed mint in {n} would become {seat['identity']}, which "
                                    "cannot be used or already exists — the workspace needs a look by hand")
                os.rename(src, final)
                continue
            if not os.path.exists(os.path.join(src, "join-keys.json")):
                # NO KEYS: an aborted mint's scaffolding. Found under the identity lock, which a live mint
                # holds from its staging folder to its rename, so nothing is minting into it — removed, or
                # every later `identities()` would take the slow path over it forever.
                import shutil
                shutil.rmtree(src, ignore_errors=True)
                continue
            try:
                with open(os.path.join(src, "join-keys.json"), encoding="utf-8") as f:
                    keys = json.load(f)
            except (OSError, ValueError) as e:
                raise JoinError(f"{dep}: a mint that was cut short left keys in {n} that do not parse "
                                f"({type(e).__name__}) — the workspace needs a look by hand; nothing has "
                                "been removed") from e
            try:
                with open(os.path.join(src, _LABEL_NAME), encoding="utf-8") as f:
                    label = f.read().strip()
            except OSError:
                label = ""
            if label:
                from content.operator_vault import identity_dirname
                final = os.path.join(base, identity_dirname(label, keys.get("sr25519_address")))
            else:
                final = os.path.join(base, self._legacy_identity_name(dep, keys))
            if os.path.lexists(final):
                raise JoinError(f"{dep}: a crashed mint in {n} would become {os.path.basename(final)}, "
                                "which already exists — the workspace needs a look by hand")
            os.rename(src, final)
            self._repoint_pending_marker(self._load(), final)

    def _vault_arg(self) -> Optional[str]:
        """`--vault` for the archivist's vault helpers: None is the machine's own vault."""
        return None

    @property
    def own(self):
        """The person's identities that belong to no archive yet (own_identity.py)."""
        if self._own is None:
            from .own_identity import OwnIdentities
            self._own = OwnIdentities(self)
        return self._own

    def _vault_root(self) -> str:
        return self._load().vcli.resolve_root(argparse.Namespace(vault=None))

    def _legacy_identity_name(self, dep: str, keys: dict) -> str:
        """The identity name for a single-identity workspace: the ACTIVE operator-vault identity whose
        ADDRESS matches (never a label match — two seats may share a label; a retired record is not
        this seat; several matches are an ambiguity this does not guess through), else the name the
        vault would give it (`vault_label` → `identity_dirname`)."""
        from content import operator_vault as ov
        addr = str(keys.get("sr25519_address") or "")
        if not addr:
            raise JoinError(f"{dep}: the workspace's join-keys.json names no address — it cannot be "
                            "placed in an identity folder")
        jr = self._load()
        try:
            root = self._vault_root()
            hits = [n for n in ov.list_identities(root, dep, include_retired=False)
                    if _IDENT_RE.match(n)
                    and str((ov.read_identity_safe(root, dep, n) or {}).get("ss58") or "") == addr]
            if len(hits) == 1:
                return hits[0]
        except Exception:  # noqa: BLE001 — an unreadable vault falls back to the name it would give
            pass
        try:
            return ov.identity_dirname(jr.vault_label(argparse.Namespace(identity=None), keys), addr)
        except ValueError as e:
            raise JoinError(f"{dep}: the workspace cannot be named as an identity ({e})") from e

    # ------------------------------------------------------------------ the operator vault

    def held_addresses(self, dep: str) -> set:
        """The addresses of the identities this room holds for `dep` — what "already held" means. Never
        the folder name: a workspace migrated with no vault record is named `operator--…`, and the vault
        may call the same seat something else."""
        out = set()
        for i in self.identities(dep):
            try:
                addr = self.address(dep, i)
            except (OSError, ValueError, JoinError):
                continue
            if addr:
                out.add(addr)
        return out

    def vault_identities(self, dep: str) -> list[dict]:
        """The operator vault's OPERATOR identities for `dep` whose ADDRESS this room does not hold yet —
        what "Add from vault" offers. The custodian is never offered: it is custodian mode, chosen with
        `ops/identity.py use`, and the room acts as no custodian. Public facts only: the dir name, label,
        address, status, whether a backup is recorded and whether the vault holds keys for it. No key file
        is opened here."""
        from content import operator_vault as ov
        root = self._vault_root()
        held = self.held_addresses(dep)
        out = []
        for n in ov.list_identities(root, dep):
            # a folder the room could not use as a name is not offered — and it is not READ, because
            # the vault's own path gate refuses names like `x..y`, and one such folder must not hide
            # every other identity behind a 500
            if not _IDENT_RE.match(n):
                continue
            try:
                rec = self._shaped_record(ov, root, dep, n)
                if rec is None:
                    continue        # a record whose guard fields do not read is not offered
                has_keys = os.path.exists(os.path.join(ov.keys_dir(root, dep, n), "join-keys.json"))
                # one record with a kind nobody knows is that record's problem: skipped, never every row's
                if not is_disposable_agent(rec) and ov.identity_kind(rec) != ov.OPERATOR:
                    continue        # an agent's own room adopts its disposable agent identity like an operator's
            except ov.VaultError:
                continue
            ss58 = str(rec.get("ss58") or "")
            if not ss58 or ss58 in held or machine_mark(rec) is not None:
                continue            # a machine identity is never offered back (it is not adopted or carried)
            out.append({"identity": n, "label": rec.get("label") or n.split("--")[0],
                        "address": ss58, "status": str(rec.get("status") or "active"),
                        "backed_up": ov.is_backed_up(rec), "has_keys": has_keys, "adoptable": True,
                        "kind": "agent" if is_disposable_agent(rec) else ov.OPERATOR})
        return out

    SET_ASIDE_DIR = ".set-aside"

    def set_aside(self, dep: str, identity: str) -> dict:
        """Set aside an identity that was minted here but NEVER SENT a join request — it holds no seat, and being the
        active one made every screen act as a throwaway. Nothing is deleted:

        - the vault record is marked `status: "retired"` with `set_aside_at` and a reason; its keys stay in the
          vault, listed and backed up as before;
        - the room's folder moves to `join/<archive>/.set-aside/<identity>/`, so the room stops holding it;
        - the machine's active pointer is cleared when it named this identity (no other identity is chosen for
          the person).

        Refused for an identity that ever filed a join request (a receipt or a custodian's answer) or came back
        from its words: those name a seat, or a request a custodian may still answer. Undo: “Add from vault”
        (`adopt(..., allow_retired=True)`), which makes the record active again."""
        from content import operator_vault as ov
        root = self._vault_root()
        with self._identity_lock(dep):
            if identity not in self.identities(dep):
                raise JoinError(f"{dep}: this room holds no identity {identity!r}")
            with self.acting(dep, identity):
                st = self.state(dep)
            if st.get("deposited") or st.get("receipt") or st.get("response_status") or st.get("restored"):
                raise JoinError(f"{dep}: {identity} has filed a join request (or holds a seat) — only an identity "
                                "that was never sent can be set aside")
            if st.get("step") not in ("mint", "deposit"):
                raise JoinError(f"{dep}: {identity} is at step {st.get('step')!r} — only an identity that was never "
                                "sent can be set aside")
            addr = st.get("address")
            try:
                vault_name = ov.identity_for_address(root, dep, addr) if addr else None
            except ov.VaultError:
                vault_name = None
            if not vault_name:
                raise JoinError(f"{dep}: the operator vault has no record for {identity}'s address — nothing was "
                                "set aside (run `mnem migrate-identities` first if this is an older identity)")
            base = self.archive_dir(dep)
            aside = os.path.join(base, self.SET_ASIDE_DIR)
            os.makedirs(aside, mode=0o700, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            dest = os.path.join(aside, identity)
            if os.path.exists(dest):
                dest = os.path.join(aside, f"{identity}.{stamp.replace(':', '')}")
            # the folder first (a rename, undone below if the vault refuses), then the vault, then the pointer
            os.rename(os.path.join(base, identity), dest)
            try:
                rec = ov.read_identity(root, dep, vault_name) or {}
                rec.update({"status": "retired", "set_aside_at": stamp, "set_aside_by": "reading-room",
                            "retired_reason": "never sent — set aside from the join screen"})
                ov.write_identity(root, dep, vault_name, rec)
            except (ov.VaultError, OSError) as e:
                os.rename(dest, os.path.join(base, identity))
                raise JoinError(f"{dep}: the vault record for {identity} could not be updated "
                                f"({type(e).__name__}: {e}) — nothing was set aside") from e
            cleared = False
            ptr = self.shared_active(dep)
            if ptr and ptr.get("address") == addr:
                try:
                    os.remove(self._shared_active_path(dep))
                    cleared = True
                except OSError:
                    pass
            pin = _PIN.get()
            if pin is not None and pin.get(dep) == identity:
                pin.pop(dep, None)
            self._refresh_local_md(dep)
        return {"archive": dep, "identity": identity, "address": addr, "vault_identity": vault_name,
                "status": "retired", "moved_to": dest, "active_cleared": cleared,
                "undo": "Add from vault (the identity switcher), which makes it active again"}

    def adopt(self, dep: str, identity: str, *, allow_retired: bool = False) -> dict:
        """Bring an identity the operator vault already holds into the room, and make it active.

        NOTHING SECRET IS COPIED (identity plan C2). The room's folder is a SEAT — `seat.json` naming the vault
        identity — plus the room's own working state, built in an `.adopting-…` staging folder that is renamed
        in only once it is whole: the coordinates of every book the vault knows, and the pending-backup marker
        when the vault does not record a backup, so the room keeps reminding. Keys, the content keyring and
        Packet 2 (with its relay token) are read from the vault each time they are needed. The keys are opened
        here only to prove they are the seat's, in this process, and never returned."""
        from content import operator_vault as ov
        from content.keyring import atomic_write_text
        jr = self._load()
        root = self._vault_root()
        with self._identity_lock(dep):
            offered = {v["identity"]: v for v in self.vault_identities(dep)}
            if identity in self.identities(dep):
                raise JoinError(f"{dep}: this room already holds {identity}")
            v = offered.get(identity)
            if v is None:
                raise JoinError(f"{dep}: the operator vault offers no operator identity {identity!r} that this "
                                "room does not already hold (an identity is held by its address)")
            self._heal_record(dep, identity)
            if not v["adoptable"]:
                raise JoinError(f"{dep}: {identity!r} is not a name the room can use as a folder")
            if v["status"] != "active" and not allow_retired:
                raise JoinError(f"{dep}: {identity} is {v['status']} in the vault — adopt it only on "
                                "purpose (allow_retired)")
            try:
                keys = ov.read_join_keys(root, dep, identity)
            except ov.VaultError as e:
                raise JoinError(f"{dep}: the vault's keys for {identity} do not read ({e})") from e
            extension = bool(keys) and keys.get("signer") == EXTENSION and not keys.get("sr25519_mnemonic")
            if not keys or not (keys.get("sr25519_mnemonic") or extension):
                raise JoinError(f"{dep}: the vault holds no keys for {identity} — nothing to adopt")
            if extension:
                # an identity held in a browser extension: the vault has no words to derive the address from;
                # the key file, the record and the offer must name the same address
                if not (keys.get("sr25519_address") == v["address"] and keys.get("enc_private_hex")):
                    raise JoinError(f"{dep}: the vault's keys for {identity} do not belong to the address its "
                                    "record names — refusing to adopt a mismatched identity")
            # THE ADDRESS IS DERIVED, NOT READ. The room SIGNS with the mnemonic, while "held", the
            # switcher and the backup binding all go by the recorded address — so a key file whose
            # field and record agree but whose mnemonic is another seat's would show one address and sign
            # as another, and a later backup ack would cover a seed nobody backed up. All three must agree.
            from substrateinterface import Keypair
            try:
                derived = keys["sr25519_address"] if extension else \
                    Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format=42).ss58_address
            except Exception:  # noqa: BLE001 — the message would carry nothing useful, and never the words
                derived = None
            if not (derived and derived == keys.get("sr25519_address") == v["address"]):
                raise JoinError(f"{dep}: the vault's keys for {identity} do not belong to the address its "
                                "record names — refusing to adopt a mismatched identity")
            del keys
            base = self.archive_dir(dep)
            os.makedirs(base, mode=0o700, exist_ok=True)
            staging = os.path.join(base, f".adopting-{_secrets.token_hex(4)}")
            os.makedirs(staging, mode=0o700)
            try:
                def put(name: str, data) -> None:
                    atomic_write_text(os.path.join(staging, name), json.dumps(data, indent=2), mode=0o600)

                jr.vcli.write_workspace_seat(staging, deployment=dep, identity=identity, address=v["address"],
                                             root=root)
                resp = ov.read_state(root, dep, identity, "join-response.json")
                coords = self._vault_coords(ov, root, dep, identity, resp or {})
                if coords:
                    put("books.json", coords)
                rec = ov.read_identity_safe(root, dep, identity) or {}
                disposable = is_disposable_agent(rec)
                if not ov.is_backed_up(rec) and not disposable:     # an agent's seed is never backed up: no nag
                    put(jr.PENDING_NAME, {
                        "name": dep,
                        "keyfile": os.path.join(ov.keys_dir(root, dep, identity), ov.JOIN_KEYS_NAME),
                        "kinds": list(ov.required_backup_kinds(rec)),       # a born-native one's PQ seed too
                        "fingerprint": {"sr25519_address": v["address"],
                                        "enc_public_hex": rec.get("enc_public_hex")}})
                from . import wrong_copies
                if wrong_copies.from_first_phrase(ov, root, dep, identity, v["address"]):
                    # a request may have been sent from the folder this one replaces, its receipt gone with it
                    was = wrong_copies.join_state(root, base, dep, identity)
                    put(wrong_copies.REBUILT_NAME, {"sent": "no" if was == "no" else "unknown"})
                os.rename(staging, os.path.join(base, identity))
            except BaseException as e:
                # nothing here is the only copy of anything (it is all rebuilt from the vault), so an
                # aborted adopt is undone by removing it
                import shutil
                shutil.rmtree(staging, ignore_errors=True)
                if isinstance(e, ov.VaultError):
                    # the vault's own refusal (a corrupt record, a secret conflict, an unsafe name) is a
                    # sentence about a path, never a secret — say it rather than 500
                    raise JoinError(f"{dep}: the vault's records for {identity} could not be read "
                                    f"({type(e).__name__}: {e}) — nothing was added") from e
                if isinstance(e, SystemExit):
                    raise JoinError(f"{dep}: {e} — nothing was added") from e
                raise
            # TAKING BACK A SET-ASIDE IDENTITY (`set_aside`): adopting it is the undo, so its vault record is
            # active again — only one the room set aside, never a retirement someone made by hand
            if v["status"] != "active":
                try:
                    rec = ov.read_identity(root, dep, identity) or {}
                    if rec.get("set_aside_at"):
                        rec["status"] = "active"
                        rec["taken_back_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        ov.write_identity(root, dep, identity, rec)
                except ov.VaultError:
                    pass
            # its old room folder in `.set-aside/` is now a stale copy of the seat just rebuilt from the vault (it
            # never held a key), so it goes — else `who()` would still count the identity as set aside
            self._drop_set_aside_copies(base, v["address"])
            self._write_active(dep, identity)
            pin = _PIN.get()
            if pin is not None:
                pin[dep] = identity
        return {"identity": identity, "address": v["address"], "active": True,
                "backup_pending": not v["backed_up"] and not disposable}

    # ------------------------------------------------------------------ an identity held in a browser extension

    #: How long a challenge the page asks the extension to sign stays good.
    EXTENSION_CHALLENGE_TTL = 300.0

    def extension_challenge(self, dep: str, address: str) -> str:
        """The text the page asks the browser extension to sign, proving the person holds `address`
        (docs/extension-identity-plan.md, E1). One use, five minutes, this archive and this address only."""
        self.archive_dir(dep)                    # a name that is an archive's, not text for the extension to show
        address = _ss58(address)
        nonce = _secrets.token_hex(16)
        text = (f"Reading Room: use this identity on the archive {dep}\n"
                f"address: {address}\nnonce: {nonce}")
        with self._challenge_lock:
            now = time.monotonic()
            self._challenges = {k: v for k, v in self._challenges.items() if v[1] > now}
            if len(self._challenges) >= 64:
                raise JoinError("too many sign-in requests are open — wait a few minutes and try again")
            self._challenges[nonce] = (dep, now + self.EXTENSION_CHALLENGE_TTL, address, text)
        return text

    def _take_challenge(self, dep: str, address: str, text: str) -> None:
        nonce = next((line[len("nonce: "):] for line in str(text or "").splitlines() if line.startswith("nonce: ")),
                     "")
        with self._challenge_lock:
            row = self._challenges.pop(nonce, None)
        if row is None or row[1] < time.monotonic() or row[0] != dep or row[2] != address or row[3] != text:
            raise JoinError("that sign-in request is unknown or has expired — ask the extension again")

    def add_extension_identity(self, dep: str, *, address: str, label: str, source: str, challenge: str,
                               signature: str) -> dict:
        """Add an identity whose CHAIN KEY stays in a browser extension. The extension signed `challenge`
        (issued by `extension_challenge`); the signature is checked against `address` (substrateinterface accepts
        the `<Bytes>` wrapping extensions add). The vault records the identity with `signer: extension`, and holds
        what must stay local: a GENERATED encryption key (it cannot be derived from words the room never sees) and,
        as for every identity, its content keyring. The room never sees or stores the extension's secret."""
        from content import operator_vault as ov
        from content.keyring import atomic_write_text

        from . import pqnative
        address = _ss58(address)
        source = re.sub(r"[^A-Za-z0-9._ -]", "", str(source or ""))[:60] or "browser extension"
        label = (label or "").strip()
        if not label:
            raise JoinError("give the identity a label, so you can tell it apart")
        try:
            ident = ov.identity_dirname(label, address)
        except ValueError as e:
            raise JoinError(f"that label cannot name an identity ({e})") from e
        jr = self._load()
        _call(jr.vault_preflight, self._ns(dep, label, dep_dir=self.archive_dir(dep)))   # a synced vault: refused
        # the label is checked BEFORE the challenge is spent, so a bad label costs no second signature
        # THE BROWSER'S FORM UPLOAD TURNS EVERY \n INTO \r\n (multipart/form-data normalises line breaks), so the
        # challenge comes back with different bytes from the ones the room issued and the wallet signed. Compared
        # as issued: every sign-in from a real browser read "unknown or has expired" (2026-12-03).
        challenge = str(challenge or "").replace("\r\n", "\n")
        self._take_challenge(dep, address, challenge)
        if not _verify_sr25519(address, challenge, signature):
            raise JoinError("the extension's signature does not belong to that address")
        root = self._vault_root()
        with self._identity_lock(dep):
            if address in self.held_addresses(dep):
                raise JoinError(f"{dep}: this room already holds the identity {address}")
            # NOTHING IN THE VAULT IS EVER OVERWRITTEN: an address the vault already records (minted by mnem
            # operator or another room, with its words and its encryption key) is ITS identity, brought in with
            # "Add from the operator vault"; `init_identity` would otherwise merge into it and the key file
            # would be replaced. A label the vault already uses (at any address) is refused too.
            try:
                existing = ov.identity_for_address(root, dep, address)
            except ov.VaultError:
                existing = None
            if existing or os.path.lexists(ov.identity_dir(root, dep, ident)):
                raise JoinError(f"{dep}: the operator vault already records {existing or ident} — add it with "
                                "“Add from the operator vault” instead; nothing was changed")
            slug = ident.split("--")[0]
            vault_labels = set()
            for n in ov.list_identities(root, dep):
                rec0 = ov.read_identity_safe(root, dep, n) or {}
                vault_labels.add(n.split("--")[0])
                if rec0.get("label"):
                    vault_labels.add(str(rec0["label"]))
            if slug in {h.split("--")[0] for h in self.identities(dep)} or slug in vault_labels or label in vault_labels:
                raise JoinError(f"{dep}: an identity labelled {slug!r} is already here or in the vault — give "
                                "this one a label of its own")
            # BORN POST-QUANTUM NATIVE (design PD2, build plan N5): the encryption key the room holds for this identity
            # comes from a SEPARATE 24-word PQ seed minted here (it used to be a random X25519 key), kept in the vault at
            # 0600 beside the join keys; the record carries the born-native marker. The wallet holds the chain key only.
            from substrateinterface.utils.ss58 import ss58_decode
            pq = pqnative.new_pq_keys(bytes.fromhex(ss58_decode(address)))
            priv, pub = bytes.fromhex(pq["enc_private_hex"]), bytes.fromhex(pq["enc_public_hex"])
            vdir = ov.identity_dir(root, dep, ident)
            base = self.archive_dir(dep)
            staging = None
            try:
                name = ov.init_identity(root, dep, label=label, ss58=address, enc_public_hex=pub.hex(),
                                        pq_native_since=pq["pq_native"]["since"])
                rec = ov.read_identity(root, dep, name) or {}
                rec["signer"] = {"kind": EXTENSION, "source": source}
                ov.write_identity(root, dep, name, rec)
                ov.write_join_keys(root, dep, name, {
                    "name": dep, "sr25519_address": address, "sr25519_mnemonic": None,
                    "enc_public_hex": pub.hex(), "enc_private_hex": priv.hex(), "profile": {},
                    "signer": EXTENSION, "enc_derivation": pq["enc_derivation"],
                    "pq_native": dict(pq["pq_native"])})
                ov.write_pq_words(root, dep, name, pq["pq_words"], for_address=address)
                os.makedirs(base, mode=0o700, exist_ok=True)
                staging = os.path.join(base, f".adding-{_secrets.token_hex(4)}")
                os.makedirs(staging, mode=0o700)
                jr.vcli.write_workspace_seat(staging, deployment=dep, identity=name, address=address, root=root)
                atomic_write_text(os.path.join(staging, jr.PENDING_NAME), json.dumps({
                    "name": dep, "keyfile": os.path.join(ov.keys_dir(root, dep, name), ov.JOIN_KEYS_NAME),
                    # the chain key is the extension's to back up; the enc key AND the PQ seed it comes from are the room's
                    "kinds": ["x25519_enc_key", pqnative.PQ_SEED_KIND],
                    "fingerprint": {"sr25519_address": address, "enc_public_hex": pub.hex()}}, indent=2),
                    mode=0o600)
                os.rename(staging, os.path.join(base, name))
            except BaseException as e:
                # undone WHOLE: the vault dir is this call's own (it did not exist a moment ago, checked above)
                import shutil
                if staging:
                    shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(vdir, ignore_errors=True)
                if isinstance(e, ov.VaultError):
                    raise JoinError(f"{dep}: the vault refused the identity ({e}) — nothing was added") from e
                if isinstance(e, (OSError, ValueError, SystemExit)):
                    raise JoinError(f"{dep}: the identity could not be written ({type(e).__name__}) — nothing "
                                    "was added") from e
                raise
            finally:
                del priv
                pq.clear()
            switched = True
            try:
                self._write_active(dep, name)
            except JoinError:
                switched = False
            pin = _PIN.get()
            if pin is not None:
                pin[dep] = name
        if switched:
            try:
                self._refresh_local_md(dep)
            except Exception:  # noqa: BLE001 — the identity is added; the projection catches up later
                pass
        # the backup IS asked for now (N5): the room holds this identity's PQ seed, which nothing can recover. Its
        # backup is the encrypted file (it carries the enc key and the PQ words), on the join page, before the request
        return {"identity": name, "address": address, "active": switched, "signer": EXTENSION, "source": source,
                "backup_pending": True, "born_native": True}

    def chain_signer(self, dep: str, identity: Optional[str] = None, *, what: str = ""):
        """What signs as this identity: a `Keypair` from the vault's words, or, for an identity held in a browser
        extension, a `signing.BrowserSigner` that asks the extension through the open page (E2/E3). Both have the
        two members vendored code uses (`ss58_address`, `sign`); the second also `sign_payload` for extrinsics."""
        keys = self.keys(dep, identity) or {}
        if keys.get("sr25519_mnemonic"):
            from substrateinterface import Keypair
            return Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format=42)
        if keys.get("signer") == EXTENSION and keys.get("sr25519_address"):
            from .signing import QUEUE, BrowserSigner
            ident = identity or self.active_identity(dep) or ""
            return BrowserSigner(QUEUE, archive=dep, identity=ident, address=keys["sr25519_address"],
                                 source=self.signer_of(dep, ident).get("source") or "",
                                 what=what or f"the Reading Room, for {dep}")
        raise JoinError(f"{dep}: no minted identity in this workspace")

    def _signer_kind(self, dep: str) -> Optional[str]:
        try:
            return self.signer_of(dep).get("kind")
        except Exception:  # noqa: BLE001 — a seat that does not read says nothing here; state() must not fail
            return None

    @staticmethod
    def _machine_record(rec) -> bool:
        """Whether a vault identity record is a MACHINE identity's (`machine_mark`, or a no-recovery-words ack)."""
        return bool(isinstance(rec, dict) and (machine_mark(rec) is not None or any(
            NO_BACKUP_NOTE in str(a.get("where") or "") for a in (rec.get("backed_up") or [])
            if isinstance(a, dict))))

    def signer_of(self, dep: str, identity: Optional[str] = None) -> dict:
        """`{"kind": "vault"}` for an identity whose words the vault holds; `{"kind": "extension", "source": …}`
        for one whose chain key is in a browser extension."""
        from content import operator_vault as ov
        d = self.workspace(dep, identity)
        seat = self._any_seat(d)
        if seat is None:
            return {"kind": VAULT}
        rec = ov.read_identity_safe(seat["vault"], dep, seat["identity"]) or {}
        sig = rec.get("signer") if isinstance(rec.get("signer"), dict) else {}
        return {"kind": EXTENSION, "source": str(sig.get("source") or "")} if sig.get("kind") == EXTENSION \
            else {"kind": VAULT}

    def _drop_set_aside_copies(self, base: str, address: str) -> None:
        """Remove every `.set-aside/` folder whose seat names `address` (one per set-aside, timestamped when
        repeated). A folder whose seat does not read is left alone."""
        import shutil
        aside = os.path.join(base, self.SET_ASIDE_DIR)
        if not os.path.isdir(aside):
            return
        for e in os.scandir(aside):
            if not e.is_dir(follow_symlinks=False):
                continue
            try:
                with open(os.path.join(e.path, SEAT_NAME), encoding="utf-8") as f:
                    seat = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(seat, dict) and seat.get("address") == address:
                shutil.rmtree(e.path, ignore_errors=True)

    # ------------------------------------------------------------------ one identity, many archives

    @staticmethod
    def _carryable_ack(ov, rec: dict, addr: str, enc_pub_hex: Optional[str]) -> Optional[dict]:
        """The newest backup ack on `rec` that covers BOTH keys, says where, and fingerprints exactly this
        address and enc key (an ack for an earlier enc key on the same seat covers nothing now) — the same
        test `is_backed_up` applies, old ack shape included. None when there is none."""
        best = None
        acks = (rec or {}).get("backed_up") if isinstance(rec, dict) else None
        for ack in acks if isinstance(acks, list) else []:
            if not isinstance(ack, dict) or not isinstance(ack.get("kinds"), (list, tuple)):
                continue
            kinds = {str(k) for k in ack["kinds"]}
            try:
                where = str(ov._ack_where(ack) or "").strip()
            except (AttributeError, TypeError, ValueError):
                where = ""
            # a born-native identity's ack must cover its PQ seed too (`required_backup_kinds`, design PD6)
            if not set(ov.required_backup_kinds(rec)).issubset(kinds) or not where or NO_BACKUP_NOTE in where:
                continue            # "none kept" (a machine identity) is not a backup that carries
            fp = ack.get("fingerprint") or {}
            if not isinstance(fp, dict):
                continue
            if fp.get("sr25519_address") and fp["sr25519_address"] != addr:
                continue
            if fp.get("enc_public_hex") and enc_pub_hex and fp["enc_public_hex"] != enc_pub_hex:
                continue
            best = ack
        return best

    def portable_identities(self, dep: Optional[str]) -> list[dict]:
        """Identities the operator vault holds on OTHER archives that could join `dep` with the same keys —
        what "Join with an identity you already have" offers. One person, one address, many archives. The ones made
        before any archive (own_identity.py) are offered with them, `from_archive` being `OWN`; an address that is
        both has one row, and `own_identity` names the copy that belongs to no archive. `dep=None` excludes no
        archive: everything this computer could join a new one with.

        Public facts only, one row per ADDRESS (an identity already on three archives is offered once, with
        the archives it is on, and `sources`, the exact (archive, identity) pairs that passed). Offered: an
        ACTIVE OPERATOR identity whose keys the vault holds AND that this room holds on that archive — one
        the person joined or added here, never a seat the vault keeps for someone else. Not offered: an address this room already holds
        for `dep`, or one the vault already records under `dep` (that is "Add from vault", `adopt`). One
        record the vault cannot read is skipped, never every row behind a 500. No key file is opened here."""
        from content import operator_vault as ov
        root = self._vault_root()
        held = self.held_addresses(dep) if dep else set()

        def names(d: str, at: str = root) -> list:
            try:
                return [n for n in ov.list_identities(at, d) if _IDENT_RE.match(n)]
            except (ov.VaultError, OSError):
                return []

        try:
            listed = ov.list_deployments(root)
        except (ov.VaultError, OSError):
            listed = []
        deps = []
        for d in listed:
            try:
                if _DEP_RE.match(d) and ov.check_name(d, what="archive") == d:
                    deps.append(d)
            except ov.VaultError:
                continue
        on_dep = set()
        if dep in deps:
            for n in names(dep):
                try:
                    on_dep.add(str((ov.read_identity_safe(root, dep, n) or {}).get("ss58") or ""))
                except (ov.VaultError, OSError, AttributeError):
                    continue
        rows: dict = {}
        places = [(root, other, other, self) for other in deps if other != dep]
        from . import wrong_copies
        both = (root,) + ((self.own._vault_root(),) if self.own is not None else ())
        if self.own is not None:
            places.append((self.own._vault_root(), OWN_SLOT, OWN, self.own))
        for at, other, said, holder in places:
            # AVAILABLE means joined in THIS room: the vault may also hold seats a custodian provisioned for
            # other people, and those are not this person's to carry to another archive
            try:
                mine = holder.held_addresses(other)
            except (JoinError, OSError):
                mine = set()
            if not mine:
                continue
            for n in names(other, at):
                try:
                    rec = self._shaped_record(ov, at, other, n)
                    if rec is None or ov.identity_kind(rec) != ov.OPERATOR or not ov.is_active(rec):
                        continue
                    if wrong_copies.superseded(at, other, n, rec, tuple(r for r in both if r != at)):
                        continue        # the real identity is back: this copy serves its own archive alone
                    if not_a_persons(rec):
                        continue        # a machine's key stays on its machine and its archive; an agent's seed is never
                        #                 handed out (also one recorded as an operator)
                    has_keys = os.path.exists(os.path.join(ov.keys_dir(at, other, n), ov.JOIN_KEYS_NAME))
                    if isinstance(rec.get("signer"), dict) and rec["signer"].get("kind") == EXTENSION:
                        continue        # its chain key is in a browser extension: carrying it is not built yet
                    ss58 = str(rec.get("ss58") or "")
                    carried = self._carryable_ack(ov, rec, ss58, rec.get("enc_public_hex")) is not None
                except (ov.VaultError, OSError, AttributeError, TypeError):
                    continue
                if not ss58 or ss58 not in mine or not has_keys or ss58 in held or ss58 in on_dep:
                    continue
                row = rows.setdefault(ss58, {"identity": n, "label": str(rec.get("label") or n.split("--")[0]),
                                             "address": ss58, "from_archive": said, "archives": [],
                                             "sources": [], "backed_up": False, "kind": ov.OPERATOR,
                                             "own_identity": None})
                if said == OWN:
                    row["own_identity"] = n
                else:
                    row["archives"].append(other)
                row["sources"].append([said, n])
                # prefer, as the source, an archive whose backup ack carries over
                if carried and not row["backed_up"]:
                    row.update(identity=n, from_archive=said, backed_up=True,
                               label=str(rec.get("label") or n.split("--")[0]))
        return sorted(rows.values(), key=lambda r: (r["label"], r["address"]))

    def reuse(self, dep: str, from_archive: str, identity: str, label: Optional[str] = None) -> dict:
        """Join `dep` with the keys of an identity the operator vault already holds on `from_archive` — the
        SAME recovery words, so the SAME address, on another chain. The person asked for exactly this: one identity,
        many archives. The consequence is theirs and permanent: anyone can see the two seats are one person.

        WHAT IS WRITTEN. The vault gains an identity under `dep` (same label, same address, so the same folder
        name) with the same join keys — vault to vault, in this process; the room's own folder gets only the
        SEAT, exactly as a mint. Nothing secret is returned, logged or written outside the vault.

        WHAT IS CHECKED, before anything is written. The words must derive the address the source's record
        names, and the enc key's private half must give the public half the vault records — a key file that
        disagrees with itself would sign as one seat while showing another.

        THE BACKUP. The words are the backup: if the source records a backup covering both keys, the new
        identity records an ack that says so — WHERE the same words are, with the new seat's own fingerprint
        (the same address and enc key). Otherwise the new seat gets the pending marker and the page keeps
        asking, as after a mint.

        THE LABEL. The source's label, unless `label` names another: two identities on one archive under
        one label make every vault lookup by label ambiguous, so a clash is refused, as a mint refuses it.

        Then the join goes on as after a mint: paste the archive's intake link, wait for the custodian."""
        from content import operator_vault as ov
        from content.keyring import atomic_write_text
        jr = self._load()
        root = self._vault_root()
        with self._identity_lock(dep):
            if from_archive == dep or not _IDENT_RE.match(identity or ""):
                raise JoinError(f"{dep}: name an identity on another archive to join with")
            # the vault root and slot the keys come from: another archive's, or the person's own (made with no archive)
            src_root, src_dep = (self.own._vault_root(), OWN_SLOT) if from_archive == OWN and self.own is not None \
                else (root, from_archive)
            try:
                ov.check_name(dep, what="archive")
                ov.check_name(src_dep, what="archive")
            except ov.VaultError as e:
                raise JoinError(f"{dep}: {e}") from e
            try:
                src = ov.read_identity_safe(src_root, src_dep, identity)
            except (ov.VaultError, OSError) as e:
                raise JoinError(f"{dep}: {from_archive}/{identity} could not be read from the vault ({e})") from e
            src = src if isinstance(src, dict) else {}      # no record: the offer check below refuses it
            problem = self._record_shape_problem(src)
            if problem:
                raise JoinError(f"{dep}: the vault's record for {from_archive}/{identity} does not read ({problem}) — "
                                f"{UNREADABLE_RECORD}")
            # the SAME offer the page showed, by the exact (archive, identity) pair that passed its filters
            offered = next((r for r in self.portable_identities(dep)
                            if [from_archive, identity] in r["sources"]), None)
            if offered is None:
                raise JoinError(f"{dep}: the operator vault offers no identity {identity!r} on {from_archive!r} "
                                "that could join this archive (it must be an active operator identity with its "
                                "keys in the vault, and not already here)")
            try:
                keys = ov.read_join_keys(src_root, src_dep, identity)
            except ov.VaultError as e:
                raise JoinError(f"{dep}: the vault's keys for {from_archive}/{identity} do not read ({e})") from e
            if not keys or not keys.get("sr25519_mnemonic"):
                raise JoinError(f"{dep}: the vault holds no keys for {from_archive}/{identity}")
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from substrateinterface import Keypair
            try:
                derived = Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format=42).ss58_address
            except Exception:  # noqa: BLE001 — the message would carry nothing useful, and never the words
                derived = None
            addr = offered["address"]
            if not (derived and derived == keys.get("sr25519_address") == addr):
                raise JoinError(f"{dep}: the vault's keys for {from_archive}/{identity} do not belong to the "
                                "address its record names — refusing to reuse a mismatched identity")
            # THE ENC KEY IS CARRIED AS IT IS (an older identity's was generated, not derived from its words),
            # so it is checked for what matters: its private half opens what is sealed to its public half, and
            # that public half is the one the vault records for this seat
            try:
                enc_pub_hex = X25519PrivateKey.from_private_bytes(bytes.fromhex(keys["enc_private_hex"])) \
                    .public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
            except Exception:  # noqa: BLE001 — never echo the key material
                enc_pub_hex = None
            if not enc_pub_hex or enc_pub_hex != keys.get("enc_public_hex") \
                    or (src.get("enc_public_hex") and src.get("enc_public_hex") != enc_pub_hex):
                raise JoinError(f"{dep}: the enc key the vault holds for {from_archive}/{identity} does not match "
                                "its recorded public key — refusing to reuse it")
            label = (label or "").strip() or str(src.get("label") or identity.split("--")[0])
            from content.operator_vault import identity_dirname
            try:
                folder = identity_dirname(label, addr)
            except ValueError as e:
                raise JoinError(f"that label cannot name an identity ({e})") from e
            try:
                in_vault = ov.list_identities(root, dep) if dep in ov.list_deployments(root) else []
            except (ov.VaultError, OSError):
                in_vault = []
            if folder.split("--")[0] in {h.split("--")[0] for h in list(self.identities(dep)) + list(in_vault)}:
                raise JoinError(f"{dep}: an identity labelled {folder.split('--')[0]!r} is already here — give "
                                "this one a label of its own on this archive")
            if os.path.lexists(ov.identity_dir(root, dep, folder)):
                raise JoinError(f"{dep}: the vault already has a folder {folder} on this archive — nothing was "
                                "added; it needs a look by hand")
            carried = self._carryable_ack(ov, src, addr, enc_pub_hex)
            # BORN POST-QUANTUM NATIVE (design PD1/PD2, N5): the source's enc key comes from its PQ seed. The new seat
            # carries the PQ words, the born-native marker and `enc_derivation` with it, as core's `--same-key-as` does;
            # without them it would read as an older identity and send a 1.1.0 packet carrying a PQ-seed key (a PD1
            # downgrade). Its PQ words must be in the vault and must give the enc key, or nothing is carried.
            from . import pqnative
            born = pqnative.born_native(src, keys)
            pq_words = None
            if born:
                pq_words = (ov.read_pq_words(src_root, src_dep, identity) or {}).get("pq_mnemonic") or None
                if not pq_words or pqnative.pq_identity_for(pq_words, enc_pub_hex) is None:
                    raise JoinError(f"{dep}: {from_archive}/{identity} was born post-quantum native and its PQ words are "
                                    "not in the vault, or do not give its enc key — refusing to reuse it without them")
            # the wording of the carried ack depends on whether the recovery words alone recover the enc key —
            # checked, not taken from the key file's say-so
            try:
                from content.keywrap import derive_recipient_keypair
                _, from_words = derive_recipient_keypair(
                    bytes(Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format=42).seed_hex))
                enc_from_words = from_words.hex() == enc_pub_hex
            except Exception:  # noqa: BLE001 — never echo key material
                enc_from_words = False
            secrets = {"name": dep, "sr25519_address": addr, "sr25519_mnemonic": keys["sr25519_mnemonic"],
                       "enc_public_hex": enc_pub_hex, "enc_private_hex": keys["enc_private_hex"],
                       "profile": _with_device(keys.get("profile") or src.get("profile") or {}, label)}
            if keys.get("enc_derivation") and enc_from_words:
                secrets["enc_derivation"] = keys["enc_derivation"]
            if born:
                since = ov.pq_native_since(src) or ((keys.get("pq_native") or {}).get("since")
                                                    if isinstance(keys.get("pq_native"), dict) else None)
                secrets["enc_derivation"] = pqnative.PQ_LABEL
                secrets["pq_native"] = {"since": since or pqnative.now_iso()}
            from . import wrong_copies
            mark = None         # one phrase: the mark goes where the key goes, for its gate, its file and its way back
            if not born and (wrong_copies.one_phrase(src) or wrong_copies.one_phrase(keys)):
                mark = src.get(wrong_copies.ONE_PHRASE_FIELD) or keys.get(wrong_copies.ONE_PHRASE_FIELD)
                secrets[wrong_copies.ONE_PHRASE_FIELD] = mark
            n_words = len(str(keys["sr25519_mnemonic"]).split())   # the record states the real count
            del keys
            base = self.archive_dir(dep)
            os.makedirs(base, mode=0o700, exist_ok=True)
            staging = os.path.join(base, f".reusing-{_secrets.token_hex(4)}")
            os.makedirs(staging, mode=0o700)
            sink = jr.VaultSink(self._ns(dep, label, dep_dir=staging), dep)
            kinds = list(ov.REQUIRED_BACKUP_KINDS) + ([pqnative.PQ_SEED_KIND] if born else [])
            try:
                vroot, ident = _call(sink, secrets, pq_words=pq_words)
                del secrets, pq_words
                final = os.path.join(base, ident)
                if not _IDENT_RE.match(ident) or os.path.lexists(final):
                    raise JoinError(f"{dep}: the identity {ident!r} cannot be placed in the room (its folder "
                                    "cannot be used or already exists) — nothing was added")
                jr.vcli.write_workspace_seat(staging, deployment=dep, identity=ident, address=addr, root=vroot)
                fingerprint = {"sr25519_address": addr, "enc_public_hex": enc_pub_hex}
                if mark:
                    rec = ov.read_identity(vroot, dep, ident) or {}
                    rec[wrong_copies.ONE_PHRASE_FIELD] = mark
                    ov.write_identity(vroot, dep, ident, rec)
                if carried is not None:
                    what = (f"the same {n_words} words and 24 PQ words" if born
                            else f"the same {n_words} words" if enc_from_words
                            else f"the same key file ({n_words} words and enc key)")
                    ov.record_backup(vroot, dep, ident, kinds=kinds, fingerprint=fingerprint,
                                     where=f"{what} as {from_archive}/{identity}, backed up at: "
                                           f"{ov._ack_where(carried).strip()}")
                else:
                    atomic_write_text(os.path.join(staging, jr.PENDING_NAME), json.dumps({
                        "name": dep, "keyfile": os.path.join(ov.keys_dir(vroot, dep, ident), ov.JOIN_KEYS_NAME),
                        "kinds": kinds, "fingerprint": fingerprint}, indent=2), mode=0o600)
                # where these keys came from — public facts, so the vault can answer "why is this address here
                # too" a year from now
                ov.write_state(vroot, dep, ident, "reused-from.json",
                               {"archive": from_archive, "identity": identity, "address": addr})
                os.rename(staging, final)
            except BaseException as e:
                import shutil
                shutil.rmtree(staging, ignore_errors=True)
                sink.rollback()
                if isinstance(e, ov.VaultError):
                    raise JoinError(f"{dep}: the vault refused ({type(e).__name__}: {e}) — nothing was added") from e
                if isinstance(e, SystemExit):
                    raise JoinError(f"{dep}: {e} — nothing was added") from e
                if isinstance(e, OSError):
                    raise JoinError(f"{dep}: {type(e).__name__}: {e.strerror or e} — nothing was added") from e
                raise
            pin = _PIN.get()
            if pin is not None:
                pin[dep] = ident
        switched = True
        try:
            self._write_active(dep, ident)
        except JoinError:
            switched = False
        return {"identity": ident, "address": addr, "active": switched, "reused_from": from_archive,
                "backup_pending": carried is None}

    # ------------------------------------------------------------------ back from the recovery words

    #: Packet 2's PUBLIC fields — what an archive's endpoints are. A relay token is a bearer for one seat and is
    #: never carried from one identity to another.
    _PUBLIC_ENDPOINTS = ("rpc", "genesis", "content_index", "media", "relay_url", "ss58_format")

    def _archive_endpoints(self, dep: str, intake_url: Optional[str], intake_name: Optional[str] = None) -> tuple:
        """`(endpoints, source)` for `dep`: the public fields of a Packet 2 this machine already holds for the
        archive (any identity, room or vault), with a pasted link's own discovery WINNING for the chain's address
        (a link the person pastes now is newer than a response filed long ago). Two sources that name different
        chains are a refusal. A link that does not read is refused without repeating what was pasted."""
        from content import operator_vault as ov
        out: dict = {}
        source = None
        root = self._vault_root()
        names = []
        try:
            if dep in ov.list_deployments(root):
                names = [n for n in ov.list_identities(root, dep) if _IDENT_RE.match(n)]
        except (ov.VaultError, OSError):
            names = []
        for n in names:
            try:
                resp = ov.read_state(root, dep, n, "join-response.json") or {}
            except (ov.VaultError, OSError, ValueError):
                continue
            if resp.get("rpc") or resp.get("content_index"):
                out = {k: resp[k] for k in self._PUBLIC_ENDPOINTS if resp.get(k) is not None}
                source = f"the join response {dep}/{n} holds"
                break
        if not out:
            for i in self.identities(dep):
                resp = self.join_response(dep, i)
                if resp.get("rpc") or resp.get("content_index"):
                    out = {k: resp[k] for k in self._PUBLIC_ENDPOINTS if resp.get(k) is not None}
                    source = f"the join response {dep}/{i} holds"
                    break
        if intake_url and intake_url.strip():
            try:
                url, url_dep, _ = parse_intake_url(intake_url)
            except JoinError:
                raise JoinError("the archive's link is not a link — paste the intake or invite link your "
                                "custodian sent") from None
            # a link names the INTAKE's name for the archive; a machine that holds it under an alias (D3) sends that
            # name along, and `_check_name` below applies the same alias rule a deposit does
            aliased = bool(url_dep and url_dep != dep and intake_name and url_dep == intake_name)
            if url_dep and url_dep != dep and not aliased:
                raise JoinError(f"that link is for {url_dep!r}, not {dep!r}")
            disco = _discover_dict(self._load().discover, url, url_dep or dep)
            if aliased:
                self._check_name(dep, url_dep, disco.get("genesis"))
            if out.get("genesis") and disco.get("genesis") and disco["genesis"] != out["genesis"]:
                raise JoinError(f"{dep}: the archive's link names chain {disco['genesis'][:12]}…, and this machine "
                                f"knows {dep} as {out['genesis'][:12]}… — refusing to guess which is right")
            for k in ("rpc", "genesis", "ss58_format"):
                if disco.get(k) is not None and (k == "rpc" or out.get(k) is None):
                    out[k] = disco[k]
                    source = f"the archive's intake at {url}" if k == "rpc" else (source or f"the intake at {url}")
        return out, source

    def _chain_seat(self, rpc: str, address: str, genesis: Optional[str] = None) -> dict:
        """Ask the archive's chain whether `address` holds a seat there: its `PrincipalChannelOf`, the seat a
        custodian gives an operator (and the scribe set, reported beside it). A chain that cannot be asked, or
        cannot show it is the archive's chain, is a refusal — an unknown is never read as "not seated", or a
        seated person would be sent to join again."""
        from mnembook.transport import probe_reachable
        rj = self._ops_register_join()
        mc, cur = _call(rj.read_principal_channel, rpc, address, reachable=probe_reachable(rpc))
        try:
            if mc is None or cur is rj.UNKNOWN:
                raise JoinError(f"the chain at {rpc} could not be asked whether {address} is seated — try again "
                                "where it is reachable (unknown is not the same as not seated)")
            if genesis:
                try:
                    got = mc.genesis_hash()
                except Exception:  # noqa: BLE001
                    raise JoinError(f"the chain at {rpc} did not say which chain it is — refusing to trust its "
                                    "answer about your seat") from None
                if str(got) != str(genesis):
                    raise JoinError(f"the chain at {rpc} is not the archive's chain (genesis {str(got)[:12]}…)")
            try:
                scribe = bool(mc.is_node_in_scribe_set(address))
            except Exception:  # noqa: BLE001 — reported as unknown; the principal channel decides the seat
                scribe = None
        finally:
            if mc is not None:
                try:
                    mc.close()
                except Exception:  # noqa: BLE001
                    pass
        return {"principal_channel": int(cur) if cur is not None else None, "scribe": scribe}

    def _vault_knows(self, root: str, addr: str, enc_pub_hex: str, dep: str, allow=frozenset()) -> None:
        """Refuse when this machine's vault already knows `addr`: on `dep` it is "Add from vault"; anywhere, with
        another enc key it is an older identity the words alone do not bring back. A machine's or an agent's address is
        never brought back as a person's, on any archive. `allow`: the wrong copies (wrong_copies.py) the caller found, as
        `(vault, archive, identity)`; they stand in no one's way."""
        from content import operator_vault as ov
        try:
            listed = [d for d in ov.list_deployments(root) if _DEP_RE.match(d)]
        except (ov.VaultError, OSError):
            listed = []
        for d in listed:
            try:
                names = [n for n in ov.list_identities(root, d) if _IDENT_RE.match(n)]
            except (ov.VaultError, OSError):
                continue
            for n in names:
                try:
                    rec = ov.read_identity_safe(root, d, n) or {}
                except (ov.VaultError, OSError):
                    continue
                if str(rec.get("ss58") or "") != addr:
                    continue
                if d != dep and (not_a_persons(rec) or self._record_shape_problem(rec)):
                    raise JoinError(f"{addr} is a machine's or an agent's on {d}, or its record there does not read; it "
                                    "is not brought back as a person's identity")
                if (root, d, n) in allow:
                    continue
                if rec.get("enc_public_hex") and rec["enc_public_hex"] != enc_pub_hex:
                    raise JoinError(f"{addr} is recorded on {d} with another enc key than the one given here — "
                                    "an older identity's enc key was generated beside its words; bring it back "
                                    "from its encrypted backup file, which carries that key")
                if d == dep:
                    raise JoinError(f"{dep}: the operator vault already holds {addr} as {n} — add it from the "
                                    "vault (the identities switcher) instead")

    def _archives(self) -> "JoinService":
        """The store of the archives' identities: this one, or (own_identity.py) the one it belongs to."""
        return self

    def restore(self, dep: str, words: str, **kw) -> dict:
        """`_restore`, and with it the WRONG COPIES of the same address (wrong_copies.py): one on `dep` moves aside before
        the real identity is written and comes back if that fails; the others move only once it is here."""
        from . import wrong_copies
        archives, found, moves, forget = self._archives(), [], [], kw.get("forget")
        here = self._vault_root()

        def keeper(copy: dict) -> "JoinService":
            """The store a copy is in: the archives', or the person's own, which no archive has seen."""
            return archives if copy["at"] == archives._vault_root() else archives.own

        def drop(copy: dict) -> None:
            """What is cached under the copy's name must not be read as the real identity's, which may take that name."""
            keeper(copy)._refresh_local_md(copy["archive"])
            if forget is not None:
                try:
                    forget(copy["archive"], copy["identity"])
                except Exception:  # noqa: BLE001 — a stale cache entry is no reason to stop here
                    pass

        def aside(copy: dict, *, replaced: bool = False) -> bool:
            """Move it, unless its join turns out to be sent (asked again under the lock: another tab may have sent it)."""
            d, store = copy["archive"], keeper(copy)
            with store._identity_lock(d):
                if copy.get("left") and not wrong_copies.is_leftover(copy["at"], store, d, copy["identity"],
                                                                     copy["addr"], copy["encs"]):
                    copy["state"] = "unknown"       # it was not left behind: another tab was just writing it
                    return False
                copy["state"] = "no" if store is archives.own or copy.get("left") else \
                    wrong_copies.join_state(copy["at"], store.archive_dir(d), d, copy["identity"])
                if copy["state"] not in wrong_copies.FREE and not replaced:
                    return False
                moves.extend(wrong_copies.set_aside(copy["at"], store.archive_dir(d), copy))
            drop(copy)
            return True
        try:
            out = self._restore(dep, words, found=found, aside=aside, **kw)
        except BaseException:
            wrong_copies.put_back(moves)
            if moves:
                for c in found:
                    if (c["at"], c["archive"]) == (here, dep):
                        drop(c)
            raise
        gone, stay = [c for c in found if (c["at"], c["archive"]) == (here, dep)], []
        for c in found:
            if (c["at"], c["archive"]) != (here, dep):
                try:
                    (gone if aside(c) else stay).append(c)
                except OSError:        # it stays where it is, in no one's way; said as neither moved nor kept
                    continue
        # a leftover was never an identity anyone used: nothing to say about it
        note = wrong_copies.said(dep, [c for c in gone if not c.get("left")], stay, OWN_SLOT)
        return dict(out, copies_note=note) if note else out

    def _restore(self, dep: str, words: str, *, found: list, aside, enc_private_hex: Optional[str] = None,
                 pq_words: Optional[str] = None,
                 intake_url: Optional[str] = None, label: Optional[str] = None,
                 join: bool = False, collect=None, forget=None, intake_name: Optional[str] = None,
                 published=None, one_phrase: Optional[str] = None, pair_ok: bool = False) -> dict:
        """Bring an identity back from its recovery words (12 or 24) — or from the encrypted backup file, which the PAGE opens with
        its password and which gives the words AND the enc private key (`enc_private_hex`) — on `dep`.

        WHAT IS CHECKED, before anything is written. The words give the address (and, for a mint since R2, the
        enc key). The archive's chain must give that address a principal channel; an address it does not seat
        is refused (`NotSeated`), and only `join=True` goes on, with the same keys, to an ordinary join request; the
        account words ALONE do not (they may not be the whole identity): both phrases, or the file. `one_phrase` is the
        one way past that (wrong_copies.py; `pair_ok` answers its `UncheckedPair`): "said", the person's word that there never was a second phrase, taken with no
        archive named only (`own.bring_back`); "file", a backup file that carries that mark.
        Any record this machine's vault keeps of the address must name the same enc key.

        WHAT IS WRITTEN. The identity into the operator vault, exactly as a reuse writes one (`VaultSink`), and
        the room's seat beside it; a backup ack; and for a seated address the archive's PUBLIC endpoints plus the
        principal channel the chain names, so the room can read the principal book.

        PROOF, before it counts. The keyring is rebuilt by `collect` — the custodian's grants in the principal
        book, sealed to the enc key. A grant that OPENS is the proof that this enc key is the seat's. From the
        words alone nothing else proves it (an older identity's enc key was not made from its words), so a
        words-only restore with no grant that opens — none filed, or the book could not be read — is undone and
        refused, and so is any restore whose grants all refuse the key. A restore from the FILE carries the seat's
        own enc key, so it stands without a grant, and says the keyring is still to be collected.

        BOTH PHRASES (design PD1/PD6, build plan N5). A born-native identity's enc key comes from its separate 24-word
        PQ seed. Given `pq_words`, they must not be the account's own (compared by key), must give the file's enc key
        when there is a file, and, for a seated address, must give the PQ-seed key the identity's PUBLISHED principal
        carries (`published(dep)`, read as the restored identity) — or the restore is undone; a published match is the
        proof, so it stands without a grant. The identity is written born-native, with its PQ words in the vault.
        Given the account words ALONE for an identity whose published principal carries a PQ-seed key, it is restored
        for SIGNING and old content only (what is sealed to the account words' own key): it is written born-native
        WITHOUT PQ words, no grant sealed to the PQ seed opens, and the answer says so (`pq_words_missing`). Giving the
        PQ words later (a restore with both phrases) completes it in place.

        The network is asked BEFORE the identity lock is taken, so a slow chain never holds up a mint elsewhere.
        The words never leave this process except into the vault; no response and no log line carries them."""
        from content import operator_vault as ov
        from content.keywrap import ENC_DERIVATION

        from . import pqnative
        if not _DEP_RE.match(dep or ""):
            raise JoinError("name the archive to restore on")
        phrase = _words_of(words)
        addr, enc_priv, enc_pub = _derive_from_words(phrase)
        n_words = len(phrase.split())   # 12 for an older identity, 24 for a mint since 2026-12-05
        pq_phrase = _words_of(pq_words) if str(pq_words or "").strip() else None
        # the words pasted into the WRONG box would become a folder name, a URL and a refusal's text
        mine = set(phrase.split()) | set((pq_phrase or "").split())
        for what, text in (("link", intake_url), ("label", label)):
            if len(mine & set(_words_of(text or "").split())) >= 2:
                raise JoinError(f"the {what} box holds some of your words — they go only in the words box")
        pq_ident = pq_entry = None
        if pq_phrase is not None:
            if len(pq_phrase.split()) != pqnative.PQ_WORDS:
                raise JoinError(f"your PQ words are {pqnative.PQ_WORDS} words — that was {len(pq_phrase.split())}")
            pq_ident = pqnative.pq_identity_for(pq_phrase)
            if pq_ident is None:
                raise JoinError("those are not 24 valid PQ words — a word is misspelt or out of order")
            from substrateinterface import Keypair
            pq_entry = pqnative.entry_for(pq_phrase, account_public=bytes(Keypair(ss58_address=addr).public_key),
                                          enc_public_hex=pq_ident.x25519_public.hex())
            if pq_entry is None:
                raise JoinError("those PQ words are your account words: the PQ words are your OTHER 24-word phrase")
        from_file = bool((enc_private_hex or "").strip())
        if from_file:
            # THE FILE'S enc key, which for an older identity is not the one the words make
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            try:
                enc_priv = bytes.fromhex(enc_private_hex.strip())
                enc_pub = X25519PrivateKey.from_private_bytes(enc_priv).public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            except Exception:  # noqa: BLE001 — never echo key material
                raise JoinError("the backup file's enc key is not a key — the file is damaged") from None
            if pq_ident is not None and enc_priv != pq_ident.x25519_private:
                raise JoinError("the backup file's enc key is not the one its PQ words make — the file is damaged")
        derived_enc = (not from_file) or _derive_from_words(phrase)[2] == enc_pub
        if pq_ident is not None:
            enc_priv, enc_pub, derived_enc = pq_ident.x25519_private, pq_ident.x25519_public, True
        elif not derived_enc and n_words == pqnative.PQ_WORDS:
            # A SECOND PHRASE IS MISSING. Account words have been 24 since 2026-12-05, after enc keys were made from words
            # (2026-11): so beside 24 account words, an enc key they do not make came from the PQ words. Taken without
            # them it would count as backed up while its second phrase is nowhere. A 12-word identity's own older key stays:
            # nothing here can tell it from a 12-word identity given a PQ seed since, which no mint makes today.
            raise JoinError("that encryption key is not made by these 24 words: this identity has a second phrase. Give "
                            "your 24 PQ words too, or open your encrypted backup file again. Nothing was added")
        jr = self._load()
        root = self._vault_root()
        from . import wrong_copies
        roots = (self._archives()._vault_root(), self._archives().own._vault_root())
        self._archives()._heal_one_phrase(addr)
        self._archives().own._heal_one_phrase(addr)
        said_so = one_phrase == "said"
        if one_phrase is not None:
            if pq_phrase is not None or not derived_enc or said_so == from_file or (said_so and root != roots[1]):
                raise JoinError("an identity with one phrase has the key its recovery words make, and nothing else. Nothing was "
                                "added")
            if wrong_copies.has_second_phrase(addr, enc_pub.hex(), roots):
                raise JoinError("this computer knows this identity with its second phrase, or with its own key file. Use that "
                                "one: this copy was made from its recovery words alone. Nothing was added")
        words_enc = _derive_from_words(phrase)[2].hex()
        copies = wrong_copies.find(roots, addr, words_enc=words_enc, given_enc=enc_pub.hex())
        encs = (words_enc,)         # a record with the real key keeps its own way back: "add it from the vault"
        found += copies + [dict(c, addr=addr, encs=encs) for c in wrong_copies.leftovers(
            tuple(zip(roots, (self._archives(), self._archives().own))), addr, encs)]
        allow = frozenset((c["at"], c["archive"], c["identity"]) for c in found)
        here = [c for c in found if (c["at"], c["archive"]) == (root, dep)]
        if addr in self.held_addresses(dep) and not here:
            held = self._held_missing_pq(dep, addr) if pq_phrase is not None else None
            if held is not None:
                # the PQ words given LATER, for an identity restored from its account words alone: completed in place
                return self._give_pq_words(dep, held, addr, pq_phrase, pq_entry, collect=collect,
                                           published=published)
            raise JoinError(f"{dep}: this room already holds {addr} — nothing to restore")
        self._vault_knows(root, addr, enc_pub.hex(), dep, allow)
        endpoints, source = self._archive_endpoints(dep, intake_url, intake_name)
        if endpoints.get("rpc"):
            seat = self._chain_seat(endpoints["rpc"], addr, endpoints.get("genesis"))
        elif join:
            # an ordinary join request needs no chain: the person chose it, and the intake takes the deposit
            seat = {"principal_channel": None, "scribe": None}
        else:
            raise JoinError(f"{dep}: this machine does not know where {dep}'s chain is — paste the archive's "
                            "link (the intake or invite link) so the room can ask it")
        seated = seat["principal_channel"] is not None
        proven = from_file or not copies or wrong_copies.known_whole(addr, enc_pub.hex(), roots)
        if not proven and all(c["said"] for c in copies):
            # nothing but the person's word said there was no second phrase, so their second phrase takes it back. It may be
            # from another paper: they are asked first. (An archive that knows the address checks the pair itself, below.)
            if not seated and join and not pair_ok:
                raise wrong_copies.UncheckedPair(wrong_copies.UNCHECKED)
            proven = True
        if not proven and not seated:
            raise JoinError(wrong_copies.UNPROVEN)          # two typed phrases, and nothing here to check them against
        replaced = False
        for c in here:
            c["state"] = "no" if root == roots[1] or c.get("left") else \
                wrong_copies.join_state(root, self.archive_dir(dep), dep, c["identity"])
            if c["state"] in wrong_copies.FREE:
                continue
            # KEPT, unless the archive's own record of this address now names the key given: then the custodian changed it
            try:
                with self.acting(dep, c["identity"]):
                    now = published(dep) if seated and published is not None else None
            except Exception:  # noqa: BLE001 — unknown is not "changed"
                now = None
            if not isinstance(now, dict) or str(now.get("enc_key") or "").lower() != enc_pub.hex():
                raise JoinError(wrong_copies.kept(dep, c["state"]) + " You can bring this identity back from its backup file "
                                "without naming an archive, or on another one that knows it. Nothing was changed")
            replaced = True
        words_alone = not from_file and pq_phrase is None
        if not seated and not join:
            raise NotSeated(f"{addr} is not seated on {dep} — its chain names no principal channel for it. " + (
                "To send an ordinary join request with the same keys, give your 24 PQ words too, or your encrypted backup "
                "file." if words_alone else "The same keys can send an ordinary join request instead."), addr, words_alone)
        if not seated and words_alone and not said_so:
            # THE ACCOUNT WORDS ALONE, and nothing here to say they are the whole identity: it may have a second phrase, or
            # (12 words, before 2026-11) an enc key made beside them. Guessed, it would join with another enc key, count as
            # backed up, and then stand in the way of its own real restore.
            raise JoinError(f"this room cannot see this address on {dep}, so it cannot check that these words are your whole "
                            "identity. Give your 24 PQ words too, or your encrypted backup file. If you have neither, "
                            "bring it back on an archive you are in, then join this one with it. Nothing was added or sent")
        if seated and not (endpoints.get("content_index") and endpoints.get("genesis")) and not from_file:
            raise JoinError(f"{dep}: {addr} is seated, but this machine does not know where {dep}'s index is, so "
                            "the room cannot prove these words make your enc key. Restore on a machine that has "
                            f"joined {dep} before, or from your encrypted backup file.")
        label = (label or "").strip() or "restored"
        try:
            folder = ov.identity_dirname(label, addr)
        except ValueError as e:
            raise JoinError(f"that label cannot name an identity ({e})") from e
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        base_secrets = {"name": dep, "sr25519_address": addr, "sr25519_mnemonic": phrase,
                        "enc_public_hex": enc_pub.hex(), "enc_private_hex": enc_priv.hex(),
                        "profile": _with_device({}, label)}
        if pq_ident is not None:
            base_secrets["enc_derivation"] = pqnative.PQ_LABEL
            base_secrets["pq_native"] = {"since": pqnative.now_iso()}
        elif derived_enc:
            base_secrets["enc_derivation"] = ENC_DERIVATION
        if one_phrase is not None:
            base_secrets[wrong_copies.ONE_PHRASE_FIELD] = wrong_copies.one_phrase_mark(from_file)   # in one step with the keys
        del enc_priv, pq_ident
        placed: dict = {}

        def place(secrets: dict, *, account_only: bool = False) -> None:
            """Write the identity (vault + room seat) under the identity lock; `placed` holds what to undo."""
            with self._identity_lock(dep):
                # AGAIN, under the lock: nothing above held it
                if addr in self.held_addresses(dep):
                    raise JoinError(f"{dep}: this room already holds {addr} — nothing to restore")
                self._vault_knows(root, addr, enc_pub.hex(), dep, allow)
                try:
                    in_vault = ov.list_identities(root, dep) if dep in ov.list_deployments(root) else []
                except (ov.VaultError, OSError):
                    in_vault = []
                if folder.split("--")[0] in {h.split("--")[0] for h in list(self.identities(dep)) + list(in_vault)}:
                    raise JoinError(f"{dep}: an identity labelled {folder.split('--')[0]!r} is already here — give "
                                    "this one a label of its own")
                if os.path.lexists(ov.identity_dir(root, dep, folder)):
                    raise JoinError(f"{dep}: the vault already has a folder {folder} on this archive — nothing was "
                                    "added; it needs a look by hand")
                base = self.archive_dir(dep)
                os.makedirs(base, mode=0o700, exist_ok=True)
                staging = os.path.join(base, f".reusing-{_secrets.token_hex(4)}")
                os.makedirs(staging, mode=0o700)
                sink = jr.VaultSink(self._ns(dep, label, dep_dir=staging), dep)
                from content.keyring import atomic_write_text
                try:
                    vroot, ident = _call(sink, dict(secrets), pq_words=pq_phrase)
                    final = os.path.join(base, ident)
                    if not _IDENT_RE.match(ident) or os.path.lexists(final):
                        raise JoinError(f"{dep}: the identity {ident!r} cannot be placed in the room — nothing was added")
                    jr.vcli.write_workspace_seat(staging, deployment=dep, identity=ident, address=addr, root=vroot)
                    # THE ACK FOLLOWS WHAT WAS GIVEN: the PQ seed is covered only when its words were typed (or the file
                    # carried them); account words alone back up the account seed and the key they make
                    kinds = list(ov.REQUIRED_BACKUP_KINDS) + ([pqnative.PQ_SEED_KIND] if pq_phrase else [])
                    what = (f"the {n_words} recovery words and the 24 PQ words" if pq_phrase
                            else f"the {n_words} recovery words")
                    fingerprint = {"sr25519_address": addr, "enc_public_hex": enc_pub.hex()}
                    if secrets.get(wrong_copies.ONE_PHRASE_FIELD):
                        rec = ov.read_identity(vroot, dep, ident) or {}
                        rec[wrong_copies.ONE_PHRASE_FIELD] = secrets[wrong_copies.ONE_PHRASE_FIELD]
                        ov.write_identity(vroot, dep, ident, rec)
                    if said_so:
                        # NOT BACKED UP: the words alone do not bring this identity back without the same statement
                        atomic_write_text(os.path.join(staging, jr.PENDING_NAME), json.dumps({
                            "name": dep, "keyfile": os.path.join(ov.keys_dir(vroot, dep, ident), ov.JOIN_KEYS_NAME),
                            "kinds": kinds, "fingerprint": fingerprint}, indent=2), mode=0o600)
                    else:
                        ov.record_backup(vroot, dep, ident, kinds=kinds, fingerprint=fingerprint,
                                         where=(f"the encrypted backup file (opened to restore this seat, {when})"
                                                if from_file else
                                                f"{what} (typed in to restore this seat, {when})"))
                    if seated:
                        pch = seat["principal_channel"]
                        # the INTAKE's name for the archive, which an alias restore keeps (`archive_record` and the
                        # machine confirmation send it to the intake, which knows the archive only under it)
                        named = intake_name if (intake_name and intake_name != dep and intake_url
                                                and parse_intake_url(intake_url)[1] == intake_name) else dep
                        ov.write_state(vroot, dep, ident, "join-response.json", {
                            "status": "accepted", "deployment": named, "principal_channel": pch, "keyring": [],
                            "restored_from_words": True, **endpoints})
                        if endpoints.get("genesis"):
                            from content.book_id import book_uuid
                            atomic_write_text(os.path.join(staging, "books.json"), json.dumps(
                                {book_uuid(endpoints["genesis"], pch): {"channel": pch, "label": "principal book"}},
                                indent=2), mode=0o600)
                    restored = {"address": addr, "at": when, "seated": seated,
                                "principal_channel": seat["principal_channel"], "scribe": seat["scribe"],
                                "endpoints_from": source, "from": "file" if from_file else "words"}
                    if account_only:
                        restored["pq_words"] = "missing"
                    elif pq_phrase:
                        restored["pq_words"] = "given"
                    if one_phrase is not None:
                        restored["one_phrase"] = one_phrase
                    ov.write_state(vroot, dep, ident, "restored-from-words.json", restored)
                    os.rename(staging, final)
                except BaseException as e:
                    import shutil
                    shutil.rmtree(staging, ignore_errors=True)
                    sink.rollback()
                    if isinstance(e, ov.VaultError):
                        raise JoinError(f"{dep}: the vault refused ({type(e).__name__}) — nothing was added") from None
                    if isinstance(e, SystemExit):
                        raise JoinError(f"{dep}: the vault refused the identity — nothing was added") from None
                    if isinstance(e, OSError):
                        raise JoinError(f"{dep}: {type(e).__name__}: {e.strerror or 'could not write'} — nothing was "
                                        "added") from None
                    raise
                placed.update(ident=ident, sink=sink)

        def teardown() -> None:
            with self._identity_lock(dep):
                import shutil
                shutil.rmtree(os.path.join(self.archive_dir(dep), placed["ident"]), ignore_errors=True)
                placed["sink"].rollback()
            if forget is not None:
                try:
                    forget(dep, placed["ident"])
                except Exception:  # noqa: BLE001 — a stale cache entry is not worth hiding the refusal for
                    pass

        def undo(why: str):
            teardown()
            raise JoinError(why)

        for c in here:
            if not aside(c, replaced=replaced):
                raise JoinError(wrong_copies.kept(dep, c["state"]) + " Nothing was changed")
        place(base_secrets)
        ident = placed["ident"]

        # THE PUBLISHED KEY (N5), read as the restored identity: what its principal says its enc key is
        principal = None
        if seated and published is not None:
            try:
                with self.acting(dep, ident):
                    principal = published(dep)
            except BaseException as e:  # noqa: BLE001 — unknown is None; an interrupt undoes the write
                if not isinstance(e, Exception):
                    undo(f"{dep}: the restore was interrupted — nothing was added")
                principal = None
        pq_proven = account_only = False
        if pq_phrase is not None and principal is not None:
            pe = pqnative.published_pq_entry(principal)
            if pe is None or str(pe.get("key") or "").lower() != pq_entry["key"] \
                    or str(principal.get("enc_key") or "").lower() != enc_pub.hex():
                undo(f"{dep}: these PQ words do not give the post-quantum key {addr}'s principal publishes — nothing "
                     "was added. Check them against your paper: the PQ words are your second 24-word phrase.")
            pq_proven = True
        elif pq_phrase is None and pqnative.carries_pq_entry(principal):
            # BORN-NATIVE, ACCOUNT WORDS ALONE: placed again, as born-native WITHOUT its PQ words — signing and the old
            # content only. The marker is written when an identity is created, never added, so the first write goes.
            teardown()
            again = dict(base_secrets, pq_native={"since": pqnative.now_iso()})
            again.pop(wrong_copies.ONE_PHRASE_FIELD, None)          # the archive shows that there is a second phrase
            if again.get("enc_derivation") == pqnative.PQ_LABEL:      # never: no PQ words were given
                again.pop("enc_derivation")
            place(again, account_only=True)
            ident = placed["ident"]
            account_only = True
        del base_secrets

        # THE KEYRING, and with it the proof — before the identity becomes the active one, so a refusal can
        # still be undone as if nothing happened
        rebuilt: Optional[dict] = None
        if seated:
            try:
                if collect is None:
                    raise JoinError("the room has no way to collect keys here")
                with self.acting(dep, ident):
                    rebuilt = collect(dep) or {}
            except BaseException as e:  # noqa: BLE001 — ANY failure: the refusal below undoes the write
                if not isinstance(e, Exception):
                    undo(f"{dep}: the restore was interrupted — nothing was added")
                rebuilt = {"collected": [], "errors": {},
                           "note": str(e) if isinstance(e, JoinError) else f"{type(e).__name__} while collecting"}
            collected = rebuilt.get("collected") or []
            errs = rebuilt.get("errors") or {}
            pq_hint = ("" if pq_phrase is not None else
                       " If this identity was made with 24 PQ words too, give them as well: its grants are sealed to "
                       "the key they make.")
            if not (pq_proven or account_only):
                if not collected and errs and all("did not unwrap" in str(v) for v in errs.values()):
                    undo(f"{dep}: the grants in {addr}'s principal book are sealed to another enc key — nothing was "
                         "added. Bring this seat back from its encrypted backup file, which carries that key." + pq_hint)
                if not collected and not from_file:
                    undo(f"{dep}: no grant in {addr}'s principal book opened with the enc key these words make "
                         f"({rebuilt.get('note') or 'none was found'}), so nothing proves they are this seat's whole "
                         "identity — nothing was added. Restore from your encrypted backup file, or try again once "
                         "your custodian has filed your grants." + pq_hint)
        if replaced and not (rebuilt or {}).get("collected"):
            undo(f"{dep} has this identity's key now, but none of your books could be opened with it yet. The copy made from "
                 "your recovery words alone stays in use there. Try again later, or ask the custodian. Nothing was changed")
        if not proven and not pq_proven and not (rebuilt or {}).get("collected"):
            undo(wrong_copies.UNPROVEN)
        pin = _PIN.get()
        if pin is not None:
            pin[dep] = ident
        switched = True
        try:
            self._write_active(dep, ident)
        except JoinError:
            switched = False
        out = {"identity": ident, "address": addr, "active": switched, "seated": seated,
               "principal_channel": seat["principal_channel"], "scribe": seat["scribe"],
               "endpoints_from": source, "from": "file" if from_file else "words",
               "keyring": {k: rebuilt.get(k) for k in _KEYRING_SAID} if rebuilt else None,
               "next": "keys" if seated else "deposit",
               "born_native": pq_phrase is not None or account_only, "pq_words_missing": account_only,
               "one_phrase": one_phrase is not None and not account_only, "backup_pending": said_so}
        if account_only:
            out["note"] = pqnative.ACCOUNT_WORDS_ONLY
        return out

    def _held_missing_pq(self, dep: str, addr: str) -> Optional[str]:
        """The identity this room holds for `addr` on `dep` when it is born-native and its PQ words are missing, else
        None."""
        for h in self.identities(dep):
            try:
                if self.address(dep, h) == addr and self.pq_words_missing(dep, h):
                    return h
            except JoinError:
                continue
        return None

    def _give_pq_words(self, dep: str, ident: str, addr: str, pq_phrase: str, pq_entry: dict, *, collect=None,
                       published=None) -> dict:
        """Complete a born-native identity restored from its account words alone: its PQ words are checked against
        the key its PUBLISHED principal carries (required: unreadable is a refusal, never a guess), then written to the
        vault (0600), its enc key moves to the PQ-seed one, and the account words' own key is KEPT beside it for its
        old content (design PD6). Then its keyring is collected again."""
        from content import operator_vault as ov

        from . import pqnative
        if published is None:
            raise JoinError(f"{dep}: the room cannot read {addr}'s published key here, so the PQ words cannot be checked")
        principal = None
        try:
            with self.acting(dep, ident):
                principal = published(dep)
        except Exception:  # noqa: BLE001
            principal = None
        pe = pqnative.published_pq_entry(principal)
        if principal is None or pe is None:
            raise JoinError(f"{dep}: {addr}'s principal could not be read, so these PQ words cannot be checked against "
                            "its published key — nothing was changed; try again where the archive is reachable")
        if str(pe.get("key") or "").lower() != pq_entry["key"] \
                or str(principal.get("enc_key") or "").lower() != pq_entry["key"][:64]:
            raise JoinError(f"{dep}: these PQ words do not give the post-quantum key {addr}'s principal publishes — "
                            "nothing was changed. The PQ words are your second 24-word phrase.")
        ident_pq = pqnative.pq_identity_for(pq_phrase, pq_entry["key"][:64])
        if ident_pq is None:
            raise JoinError(f"{dep}: these PQ words do not give the published key — nothing was changed")
        with self._identity_lock(dep):
            folder = self.workspace(dep, ident)
            seat = self._seat(folder)
            if seat is None or self._pq_words_in(folder):
                raise JoinError(f"{dep}: {ident} is not waiting for its PQ words — nothing was changed")
            vroot, vident = seat["vault"], seat["identity"]
            keys = ov.read_join_keys(vroot, dep, vident) or {}
            if str(keys.get("sr25519_address") or "") != addr:
                raise JoinError(f"{dep}: the vault's keys for {ident} are not {addr}'s — nothing was changed")
            new = dict(keys, enc_public_hex=ident_pq.x25519_public.hex(), enc_private_hex=ident_pq.x25519_private.hex(),
                       enc_derivation=pqnative.PQ_LABEL,
                       # the retired key (PD6), KEPT in the vault: the room does not open grants with it today
                       retired_enc_private_hex=keys.get("enc_private_hex"),
                       retired_enc_derivation=keys.get("enc_derivation"))
            rec_before = ov.read_identity(vroot, dep, vident) or {}
            pq_path = os.path.join(ov.keys_dir(vroot, dep, vident), ov.PQ_WORDS_NAME)
            pq_existed = os.path.lexists(pq_path)
            step = "pq"
            # ALL OR NOTHING: the PQ words, the keys, the record and the ack go together, or each step already taken is
            # undone (the PQ words removed, the keys and the record put back), so a failure leaves the identity exactly
            # as it was: still waiting for its PQ words, and a restore with both phrases can try again
            try:
                ov.write_pq_words(vroot, dep, vident, pq_phrase, for_address=addr)
                step = "keys"
                ov.write_join_keys(vroot, dep, vident, new)
                step = "record"
                rec = dict(rec_before)
                rec["enc_public_hex"] = ident_pq.x25519_public.hex()
                ov.write_identity(vroot, dep, vident, rec)
                when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                ov.record_backup(vroot, dep, vident, kinds=list(ov.REQUIRED_BACKUP_KINDS) + [pqnative.PQ_SEED_KIND],
                                 fingerprint={"sr25519_address": addr, "enc_public_hex": ident_pq.x25519_public.hex()},
                                 where=f"the recovery words and the 24 PQ words (typed in to restore this seat, {when})")
                state = ov.read_state(vroot, dep, vident, "restored-from-words.json") or {}
                ov.write_state(vroot, dep, vident, "restored-from-words.json", dict(state, pq_words="given"))
            except BaseException as e:
                if step == "pq" and not pq_existed:
                    # a write that created the file and then failed leaves a partial one: it was not there before
                    # (checked under this lock), so it goes, and a retry is not stuck on "already has PQ words"
                    try:
                        os.remove(pq_path)
                    except OSError:
                        pass
                if step in ("keys", "record"):
                    # each undo is tried on its own: one that fails must not stop the next (the PQ words go last,
                    # so the identity reads as waiting for them, never as holding words its keys do not match)
                    undo = ([lambda: ov.write_identity(vroot, dep, vident, rec_before)] if step == "record" else []) \
                        + [lambda: ov.write_join_keys(vroot, dep, vident, keys), lambda: os.remove(pq_path)]
                    for fn in undo:
                        try:
                            fn()
                        except Exception:  # noqa: BLE001 — best effort; the refusal below is what the person sees
                            pass
                if isinstance(e, (ov.VaultError, OSError, ValueError)):
                    raise JoinError(f"{dep}: the vault refused the PQ words ({type(e).__name__}) — nothing was "
                                    "changed; the identity still waits for them") from None
                raise
            finally:
                del new
            del keys, ident_pq
        rebuilt = None
        if collect is not None:
            try:
                with self.acting(dep, ident):
                    rebuilt = collect(dep) or {}
            except Exception as e:  # noqa: BLE001 — the words are in; the keys can be collected again
                rebuilt = {"collected": [], "errors": {},
                           "note": str(e) if isinstance(e, JoinError) else f"{type(e).__name__} while collecting"}
        return {"identity": ident, "address": addr, "pq_words": "given", "born_native": True,
                "pq_words_missing": False,
                "keyring": {k: rebuilt.get(k) for k in _KEYRING_SAID} if rebuilt else None,
                "next": "keys"}

    @staticmethod
    def _vault_coords(ov, root: str, dep: str, identity: str, resp: dict) -> dict:
        """`books.json` for an adopted identity: the custodian's labels from Packet 2's keyring (the room
        recognises its principal and request books by them), the vault's `books/` coordinates over them
        for the channel, and a purpose-derived label where neither names the book."""
        coords: dict = {}
        for entry in resp.get("keyring") or []:
            b = entry.get("bookUUID") or entry.get("book_uuid")
            # a book uuid becomes a path component later (`worktrees/<book>`), and Packet 2 is the
            # custodian's text: the vault's own gate decides what may be one
            try:
                b = ov.check_name(b, what="book uuid") if b else None
            except ov.VaultError:
                b = None
            if b:
                coords[b] = {"channel": _channel_of(entry.get("channel")), "label": entry.get("book_label") or b}
        for b in ov.list_books(root, dep, identity):
            rec = ov.read_book(root, dep, identity, b) or {}
            prior = coords.get(b) or {}
            ch = rec.get("channel_id", rec.get("channel"))
            purpose = str(rec.get("purpose") or "")
            label = (prior.get("label") if prior.get("label") not in (None, b) else None) \
                or rec.get("label") or {"request": "request book", "principal": "principal book"}.get(purpose) \
                or b
            # THE VAULT'S PURPOSE WINS over a free-text label: the room recognises its request book and
            # its principal book by the label alone, and a request book shown as an ordinary book is
            # every operator's correspondence on the home page
            if purpose == "request" and not str(label).lower().startswith("request book"):
                label = f"request book · {label}"
            # the SAME test the room recognises it by (books.principal_book, mailbox.principal): a label
            # that merely mentions "principal" somewhere would not be found there
            elif purpose == "principal" and not _principal_label(label):
                label = f"principal book · {label}"
            coords[b] = {"channel": ch if ch is not None else prior.get("channel"), "label": label}
        return coords

    # ------------------------------------------------------------------ state

    def deployments(self) -> list[str]:
        """The archives this room holds at least one identity for."""
        base = os.path.join(self.root, "join")
        if not os.path.isdir(base):
            return []
        return sorted(e.name for e in os.scandir(base)
                      if e.is_dir() and _DEP_RE.match(e.name) and self._listed(e.name))

    def vault_archives(self) -> list[dict]:
        """Archives the operator vault holds an identity for that this room does not hold yet — what "On this
        machine" offers. The person's own archive made by `arann begin` is one: arann files its seat and the
        local join response (Packet 2) in the vault, and the room joins it by adopting that seat, exactly as
        it adds any vault identity ("Add from vault", `adopt`). No room code path is special to arann.

        Public facts only: each row's adoptable identities (`vault_identities`), whether the vault holds
        endpoints for it (a Packet 2 with an rpc or an index), and `local` when that Packet 2 says the archive
        runs on this machine (`target: local`). One deployment the vault cannot read is skipped, never every
        row behind a 500. No key file is opened here."""
        from content import operator_vault as ov
        root = self._vault_root()
        try:
            listed = ov.list_deployments(root)
        except (ov.VaultError, OSError):
            return []
        held = set(self.deployments())
        out = []
        for dep in sorted(listed):
            try:
                if not _DEP_RE.match(dep) or ov.check_name(dep, what="archive") != dep or dep in held:
                    continue
                offered = [v for v in self.vault_identities(dep) if v.get("adoptable") and v.get("has_keys")]
            except (ov.VaultError, OSError, JoinError):
                continue
            if not offered:
                continue
            endpoints, local = {}, False
            for v in offered:
                try:
                    resp = ov.read_state(root, dep, v["identity"], "join-response.json") or {}
                except (ov.VaultError, OSError, ValueError):
                    continue
                if resp.get("rpc") or resp.get("content_index"):
                    endpoints = {k: resp[k] for k in ("rpc", "genesis", "content_index", "media")
                                 if isinstance(resp.get(k), str)}
                    local = resp.get("target") == "local"
                    break
            out.append({"archive": dep, "identities": offered, "endpoints": endpoints,
                        "endpoints_known": bool(endpoints), "local": local})
        return out

    def held_summary(self) -> list[dict]:
        """The archives this room holds, each with how many identities it has here and which one is active —
        what the join screen lists before anything is chosen. An archive that does not read is still listed
        (with `error`), so it never silently disappears."""
        out = []
        for d in self.deployments():
            try:
                idents = self.identities(d)
                active = self.active_identity(d) if idents else None
                out.append({"name": d, "count": len(idents), "active": active,
                            "active_label": active.split("--")[0] if active else None})
            except JoinError as e:
                out.append({"name": d, "count": 0, "active": None, "active_label": None, "error": str(e)})
        return out

    def who(self, dep: str) -> dict:
        """Who this room is on `dep`, for the join screen: whether it holds that archive, and each identity it
        holds there (public facts only: label, address, step, whether it is the active one). Each row is read
        AS that identity, so nothing of one seat is shown in another's row.

        An archive this room does not hold answers `held: False` with no identities — never the state of another
        archive or of the machine's active seat elsewhere. That is the screen's promise: a pasted link for a new
        archive shows that archive, and the choice to mint or reuse, and nothing else."""
        idents = self.identities(dep)          # refuses a name that is not a simple label
        active = self.active_identity(dep) if idents else None
        rows = []
        for i in idents:
            try:
                with self.acting(dep, i):
                    st = self.state(dep)
                rows.append({"identity": i, "label": i.split("--")[0], "address": st.get("address"),
                             "step": st.get("step"), "backup_pending": bool(st.get("backup_pending")),
                             "active": i == active})
            except Exception as e:  # noqa: BLE001 — one unreadable seat is its own row, never a 500 for all
                rows.append({"identity": i, "label": i.split("--")[0], "address": None, "step": "misconfigured",
                             "backup_pending": False, "active": i == active,
                             "error": f"{type(e).__name__} — this identity's folder does not read"})
        aside = os.path.join(self.archive_dir(dep), self.SET_ASIDE_DIR)
        set_aside = sorted(e.name for e in os.scandir(aside) if e.is_dir()) if os.path.isdir(aside) else []
        return {"archive": dep, "held": bool(idents), "active": active, "identities": rows,
                "set_aside": len(set_aside), "permalink_host": permalink_host(dep)}

    def unfinished(self) -> list:
        """The joins that were sent from this room and are not finished: waiting for the custodian (`waiting`), accepted with
        the keys still to unwrap (`register`), or answered with anything else (`rejected`). Every page asks, so that a person
        who left the join page is led back to it. Read from the request, its answer and the keyring alone: the full `state`
        opens the identity's keys, which no page load needs. One that does not read is left out: the join screen says why."""
        from content.keyring import KeyRing
        out = []
        for dep in self.deployments():
            try:
                idents = self.identities(dep)
            except Exception:  # noqa: BLE001 — one unreadable archive never hides the others
                continue
            for i in idents:
                try:
                    with self.acting(dep, i):
                        if self._read(dep, "intake-receipt.json") is None:        # nothing was sent from here
                            continue
                        answer = self._read(dep, "join-response.json") or {}
                        status, ring = answer.get("status"), self.keyring_path(dep)
                        if answer.get("restored_from_words"):
                            continue
                        step = ("waiting" if status in (None, "pending") else "rejected" if status != "accepted" else
                                "done" if os.path.exists(ring) and KeyRing.load(ring).book_uuids() else "register")
                except Exception:  # noqa: BLE001 — nor does one unreadable identity
                    continue
                if step != "done":
                    out.append({"archive": dep, "identity": i, "label": i.split("--")[0], "step": step})
        return out

    def has_joined(self) -> bool:
        """Whether an archive ever let one of this room's identities in: its answer was `accepted` (a restored seat's record
        says so too), or its keys are here. Made, or sent and waiting, is not joined. What does not read counts as
        joined, so a page never treats someone with an archive as new."""
        from content.keyring import KeyRing
        for dep in self.deployments():
            try:
                for i in self.identities(dep):
                    with self.acting(dep, i):
                        if (self._read(dep, "join-response.json", secrets=False) or {}).get("status") == "accepted":
                            return True
                        ring = self.keyring_path(dep)
                        if os.path.exists(ring) and KeyRing.load(ring).book_uuids():
                            return True
            except Exception:  # noqa: BLE001 — see above
                return True
        return False

    def _listed(self, dep: str) -> bool:
        """An archive is listed when it holds an identity — or when its workspace could not be moved
        into one, so the page can show WHY (`state` reads `misconfigured`) instead of the archive
        silently disappearing with the keys still on disk."""
        try:
            return bool(self.identities(dep))
        except JoinError:
            return True

    def state(self, dep: str) -> dict:
        """The wizard's one source of truth — the step derived from the workspace files
        exactly as the CLI would read them."""
        try:
            jr = self._load()
        except JoinError as e:
            return {"deployment": dep, "step": "misconfigured", "error": str(e)}
        try:
            idents = self.identities(dep)
            ident = self.active_identity(dep)
        except JoinError as e:
            return {"deployment": dep, "identity": None, "identities": [], "step": "misconfigured",
                    "error": str(e)}
        custodian = self.custodian_mode(dep) if ident is None else None
        if custodian is not None:
            # CUSTODIAN MODE: the machine acts as the deployment's custodian (`ops/identity.py use`). The room
            # acts as no custodian, so it binds nothing until the machine is switched back to an operator.
            return {"deployment": dep, "identity": None, "identities": idents, "step": "custodian",
                    "custodian": custodian,
                    "error": f"custodian mode: this machine acts as {custodian['identity']}, the custodian of "
                             f"{dep} — the room acts only as an operator; switch to one of your identities "
                             "(here, or with `ops/identity.py use`)"}
        if ident is None and idents:
            ptr = self.shared_active(dep)
            why = (f"this machine acts as {ptr.get('identity') or ptr['address']}, which this room has not added "
                   "— add it from the operator vault, or choose one of yours" if ptr else
                   "this room holds several identities for this archive and none is active — choose one")
            return {"deployment": dep, "identity": None, "identities": idents, "step": "choose", "error": why}
        d = self.workspace(dep) if ident else None
        keys = self.public(dep)
        receipt = self._read(dep, "intake-receipt.json")
        response = self._read(dep, "join-response.json")
        ring_path = self.keyring_path(dep) if d else None
        ring_books: list = []
        if ring_path and os.path.exists(ring_path):
            from content.keyring import KeyRing
            try:
                ring_books = sorted(KeyRing.load(ring_path).book_uuids())
            except Exception:  # noqa: BLE001 — a corrupt ring reads as "not collected"
                ring_books = []
        status = (response or {}).get("status")
        # the LAST KNOWN bind outcome. Read from disk rather than re-queried: `state` is the wizard's cheap
        # per-render read and a chain probe here would make every page load wait on a node.
        bind = self._read(dep, "principal-channel.json")
        signer = self._signer_kind(dep) if d else None
        born = bool(d) and self.born_native(dep)
        state = {
            "deployment": dep,
            "identity": ident,
            "identities": idents,
            # the room's WORKING folder for this identity — no key is in it; the keys and the keyring are the
            # vault's (`keyring_path`)
            "workspace": d,
            "minted": keys is not None,
            "address": (keys or {}).get("sr25519_address"),
            "enc_public": (keys or {}).get("enc_public_hex"),
            # A BROWSER-WALLET IDENTITY NEEDS NO BACKUP HERE (the operator, 2026-12-03): its chain key is the wallet's, backed
            # up there. Saving the room's encryption key as a file stays on offer, never asked for.
            # A BORN-NATIVE wallet identity is the exception (N5): the room holds its PQ seed, the only source of its
            # enc key, so its backup is asked for and gates the join like any other born-native identity's.
            "backup_pending": bool(d) and (signer != EXTENSION or born) and jr.is_backup_pending(d),
            # BORN POST-QUANTUM NATIVE (design PD2, N5): its enc key comes from a separate 24-word PQ seed; its backup is
            # BOTH phrases and the join request is not sent before it is recorded
            "born_native": born,
            # ONE PHRASE, on the person's word: its new backup is the encrypted file, and nothing is sent before it
            "one_phrase": self.one_phrase(dep) if d else False,
            "backup_pq_words_n": (24 if born and d and jr.is_backup_pending(d) else None),
            "pq_words_missing": bool(d) and born and self.pq_words_missing(dep),
            "pq_warning": None,
            # how many words the pending backup is (12 or 24) — the COUNT only, so a reloaded page can say it and ask
            # back positions across the whole phrase; the words themselves never leave the mint's answer
            "backup_words_n": self._backup_words_n(dep, d, signer, jr),
            # WHAT SIGNS as this identity: `vault` (its words are in the operator vault) or `extension` (its chain key
            # is in a browser wallet — its join request is signed in the wallet)
            "signer": signer,
            # an identity brought back from its recovery words was seated long ago: its join is behind it, and the
            # receipt went with the machine it was filed from
            "restored": bool((response or {}).get("restored_from_words")),
            # AN ACCEPTED ANSWER IS PROOF OF A DEPOSIT, receipt or not: a seat the vault already holds (added from
            # the vault, or the person's own archive that `arann` founded, where they are the custodian) has no
            # intake receipt on this machine, and must not read as "deposit your join request"
            "deposited": receipt is not None or bool((response or {}).get("restored_from_words"))
                         or status == "accepted",
            "receipt": {k: receipt.get(k) for k in ("intake_url", "deployment", "uuid")}
                       if receipt else None,
            "response_status": status,
            "response_reason": (response or {}).get("reason"),
            # collected means a NON-EMPTY ring — a file holding zero keys is not a seat
            "keyring_collected": bool(ring_books),
            "keyring_books": ring_books,
            "keyring_path": ring_path if ring_books else None,
            # REACHABILITY is part of "are you registered". Holding every key while
            # `PrincipalChannelOf` is unset means the custodian cannot resolve your principal book, so
            # replies, relays and curated shares all fail — and the failure surfaces in THEIR console, not
            # here. Absent means nobody has looked, which is not the same as unset.
            "principal_channel": bind,
            "reachable": (bool(bind.get("set")) if isinstance(bind, dict) else None),
            # what a pre-approved invite brought (projects with a role, books with read/write, and any that
            # failed, with why) — empty for a plain join
            "grants": self.invite_grants(dep) if d else [],
        }
        # THE BACKUP IS A REMINDER, NOT A WALL (2026-09-11). It used to be a STEP between
        # mint and deposit, so an operator who wanted to get on with joining was held at a form. Losing an
        # un-backed key still loses the seat, so `backup_pending` stays in this state and the page keeps
        # saying so — loudly, on every step, until it is done — but it no longer decides where you are.
        state["step"] = ("mint" if not state["minted"]
                         else "deposit" if not state["deposited"]
                         else "waiting" if status in (None, "pending")
                         else ("done" if state["keyring_collected"] else "register")
                         if status == "accepted"
                         else "rejected")   # rejected/deferred/anything else: show the answer
        assert state["step"] in JOIN_STEPS, f"undeclared join step {state['step']!r} — see JOIN_STEPS"
        if born and state["step"] == "deposit":
            from . import pqnative
            state["pq_warning"] = pqnative.PD6_WARNING      # PD6: said again before anything is sent
        return state

    # ------------------------------------------------------------------ steps

    def mint(self, dep: str, name: str, *, new: bool = False, expect: Optional[int] = None) -> dict:
        """Mint into the ARCHIVE's vault slot (`dep`), with `name` as THIS MACHINE'S NICKNAME — the join's one field
        (actants design §6, Q11). It is checked by the one nickname validator (`content.nickname`: 2 to 32 letters,
        digits, single spaces, `-`, `_`, `.`, no control, bidi or invisible character), stored NFKC-normalised, and
        becomes both the vault label and the join packet's `profile.device`, which the seat writes as the address
        row's label. No full name or email is asked or sent: the custodian entered the person's details when creating
        them. It must differ (case- and look-alike-folded) from the nickname of every other identity this room holds
        on the archive; the custodian's directory holds the rest of the person's machines.

        THE KEYS GO ONLY TO THE OPERATOR VAULT (identity plan C2): the archivist's own `VaultSink` records
        the identity and writes its keys there (after the key-custody copy), and rolls both back if the mint
        fails; the room's folder gets the SEAT (`seat.json`) and the backup marker, never a key. The folder is
        named by the address, which does not exist until the mint, so the archivist mints into a staging
        folder (`.minting-…`) and the room renames it into the vault's own name for the identity (the seat
        names it) and makes it active.

        A FURTHER identity is asked for explicitly: `new=True`, its own label, and `expect` — how many
        identities the page saw when the person pressed the button. A double click's second request
        then finds one more than it expected and is refused, so a click never mints twice; the identity
        lock makes the count and the mint one step."""
        from content.nickname import NicknameError, check_nickname, check_unique_among
        from content.operator_vault import identity_dirname
        try:
            name = check_nickname((name or "").strip())
        except NicknameError as e:
            raise JoinError(f"this machine's nickname: {e}") from None
        jr = self._load()
        profile: dict = {}            # the one field rides as `profile.device` (`_with_device` below)
        base = self.archive_dir(dep)
        _call(jr.vault_preflight, self._ns(dep, name or None, dep_dir=base))   # refuse BEFORE the mint
        # HELD from the check to the rename: two concurrent mints would otherwise both pass the check,
        # and a migration pass in another request would "finish" this staging folder under our feet
        with self._identity_lock(dep):
            held = self.identities(dep)
            if held and not new:
                raise JoinError(f"{dep}: this room already holds an identity for this archive "
                                f"({', '.join(held)}) — it is not minted twice; a further identity is "
                                "minted with “New identity”")
            if new:
                if expect is None:
                    raise JoinError("a new identity needs the count of identities you saw (expect) — "
                                    "it is what stops a double click minting two")
                if len(held) != int(expect):
                    raise JoinError(f"{dep}: you saw {expect} identit{'y' if expect == 1 else 'ies'} and "
                                    f"this room now holds {len(held)} — nothing was minted; reload and "
                                    "try again if you still want another")
                if held and not (name or "").strip():
                    raise JoinError("a further identity needs its own label, so you can tell it apart")
                # ITS OWN label, not merely a label: the folders would differ by address, but the vault
                # tooling resolves an identity by label too, and two seats under one label make every
                # such lookup an AmbiguousChoice
                try:
                    slug = identity_dirname(name, "x" * 8).split("--")[0] if (name or "").strip() else ""
                except ValueError as e:
                    raise JoinError(f"that label cannot name an identity ({e})") from e
                if slug and slug in {h.split("--")[0] for h in held}:
                    raise JoinError(f"{dep}: an identity labelled {slug!r} is already here — give the new "
                                    "one a label of its own")
                others = []
                for h in held:
                    try:
                        others.append(((self.keys(dep, h) or {}).get("profile") or {}).get("device"))
                    except JoinError:
                        continue
                try:
                    check_unique_among(name, others)
                except NicknameError:
                    raise JoinError(f"{dep}: another identity here already has that nickname (or one that reads "
                                    "the same) — give this machine a nickname of its own") from None
            os.makedirs(base, mode=0o700, exist_ok=True)
            staging = os.path.join(base, f".minting-{_secrets.token_hex(4)}")
            os.makedirs(staging, mode=0o700)
            label = jr.vault_label(self._ns(dep, name or None, dep_dir=staging), {"profile": profile})
            with open(os.path.join(staging, _LABEL_NAME), "w", encoding="utf-8") as f:
                f.write(label)
            try:
                out = _call(jr.generate_join_request, staging, dep, _with_device(profile, name), identity=(name or None),
                            keys_sink=jr.VaultSink(self._ns(dep, name or None, dep_dir=staging), dep))
            except BaseException:
                # the archivist rolls its own writes back on failure (the vault identity included), so a
                # staging folder without a seat is empty scaffolding; one WITH a seat is never removed
                if not _holds_identity(staging):
                    import shutil
                    shutil.rmtree(staging, ignore_errors=True)
                raise
            seat = _call(jr.vcli.read_workspace_seat, staging)
            if seat is None:
                raise JoinError(f"{dep}: the mint left no seat in {staging} — the workspace needs a look by hand")
            ident = seat["identity"]
            final = os.path.join(base, ident)
            if not _IDENT_RE.match(ident) or os.path.lexists(final):
                raise JoinError(f"{dep}: the new identity {ident!r} cannot be placed in the room (its folder "
                                f"cannot be used or already exists); it is in the operator vault, and the mint "
                                f"is left in {staging}")
            os.rename(staging, final)
            pin = _PIN.get()
            if pin is not None:
                pin[dep] = ident
        # the vault holds the identity now, so it can become the machine's choice. A failure here is not a
        # failed mint — the identity exists — so it is reported, and the switcher offers the switch again.
        switched = True
        try:
            self._write_active(dep, ident)
        except JoinError:
            switched = False
        # THE WORDS (24 for a new mint), ON THIS ONE RESPONSE ONLY. The backup a person can actually make is the words on paper,
        # and since R2 they are the whole identity: the address, and the enc key derived from them. They are read
        # from the vault the mint just wrote, checked to give back BOTH keys, and handed to the page that asked
        # for the mint — never logged, never written anywhere new, never returned by any other route. When they
        # do not give back the enc key, the page offers only the encrypted backup file, which carries both keys.
        #
        # BORN POST-QUANTUM NATIVE (design PD1/PD2/PD6, build plan N5): the mint also made a SEPARATE 24-word PQ seed, and
        # the enc key comes from it, not from the account words. Both phrases are the backup, so both go to this one
        # response (the page shows them, each once, then asks some of each back), read from the vault the mint wrote
        # and checked: the account words give the address, the PQ words give the enc key.
        from . import pqnative
        words, positions, pq_words, pq_positions = None, None, None, None
        try:
            rec, keys = self._checked_keys(self.workspace(dep, ident))
            keys = keys or {}
        except JoinError:
            rec, keys = None, {}  # the identity exists: a seat check failing here costs the words panel, not the mint
        born = pqnative.born_native(rec, keys)
        phrase = keys.get("sr25519_mnemonic") or ""
        if born:
            pq_phrase = self._pq_words_in(self.workspace(dep, ident)) or ""
            if phrase and pq_phrase and _address_from_words(phrase) == out["sr25519_address"] \
                    and keys.get("enc_public_hex") == out["enc_public_hex"] \
                    and pqnative.pq_identity_for(pq_phrase, out["enc_public_hex"]) is not None:
                words, pq_words = phrase.split(), pq_phrase.split()
                positions, pq_positions = _check_positions(len(words)), _check_positions(len(pq_words))
            del pq_phrase
        elif phrase and _enc_from_words(phrase, keys.get("enc_public_hex")) \
                and keys.get("enc_public_hex") == out["enc_public_hex"]:
            words = phrase.split()
            positions = _check_positions(len(words))
        del keys, phrase
        res = {"address": out["sr25519_address"], "enc_public": out["enc_public_hex"],
               "vault_copy": out.get("vault_copy"), "identity": ident, "label": name, "active": switched,
               "words": words, "check_positions": positions, "backup": "words" if words else "file",
               "born_native": born}
        if born:
            res.update(pq_words=pq_words, pq_check_positions=pq_positions, pq_warning=pqnative.PD6_WARNING)
        return res

    @staticmethod
    def _repoint_pending_marker(jr, folder: str) -> None:
        """The backup marker records the key file's path, which was the staging folder's (a legacy mint: a
        seated one's marker names the vault's key file, which no rename moves)."""
        p = jr._pending_path(folder)
        if not os.path.exists(p) or not os.path.exists(os.path.join(folder, "join-keys.json")):
            return
        with open(p, encoding="utf-8") as f:
            marker = json.load(f)
        marker["keyfile"] = os.path.join(folder, "join-keys.json")
        from content.keyring import atomic_write_text
        atomic_write_text(p, json.dumps(marker, indent=2), mode=0o600)

    def confirm_backup(self, dep: str, location: str, identity: Optional[str] = None) -> dict:
        """Both halves of the gate, in the CLI's order: verify the vault seat matches the
        pending fingerprint BEFORE the workspace marker is consumed, then record the ack in
        the workspace AND the vault."""
        jr = self._load()
        d = self.workspace(dep, identity)
        marker = _call(jr.read_pending, d)
        # BOUND BY ADDRESS. With no identity named, the vault defaults silently only when the deployment
        # holds exactly one active identity — a second one makes `choose` raise AmbiguousChoice, and the
        # backup could not be recorded at all. The full ss58 matches exactly one identity dir whatever
        # either side's folder is called.
        addr = self.address(dep, identity)
        self._ensure_vault_record(jr, dep, d, addr)
        vctx = _call(jr.vault_bind, argparse.Namespace(vault=self._vault_arg(), deployment=dep, identity=addr,
                                                       dep=d), dep)
        if vctx is not None and marker:
            _call(jr.check_backup_identity, vctx, marker)
        ack = _call(jr.confirm_backup, d, location)
        if vctx is not None:
            _call(jr.record_backup_for, vctx, ack, location)
        return ack

    def _backup_words_n(self, dep: str, d, signer, jr) -> Optional[int]:
        if not d or signer == EXTENSION or not jr.is_backup_pending(d):
            return None
        try:
            n = len(str((self.keys(dep) or {}).get("sr25519_mnemonic") or "").split())
        except JoinError:
            return None
        return n or None

    def confirm_words(self, dep: str, checks: dict, identity: Optional[str] = None,
                      pq_checks: Optional[dict] = None) -> dict:
        """The backup is the recovery words (12 or 24) on paper: the person types back `WORD_CHECKS` of them by position
        (`{position: word}`), the room compares them with the vault's words in this process, and only then is the
        ack recorded — the SAME `confirm_backup` record, covering both keys, saying the words were written down.
        A mismatch says only that the words do not match — never which position, never a word — and at most
        `WORD_FAIL_LIMIT` wrong checks per key (its address) per `WORD_FAIL_WINDOW` are answered (`TooManyAttempts`). A
        MACHINE or disposable AGENT identity is refused before its words are opened (`_no_seed_out`), with the seat
        read once (`_checked_keys`). An identity whose enc key is not derived from its words is refused here: for it
        the words are half a backup, and the key file is the backup.

        A BORN-NATIVE identity (design PD6, build plan N5) has TWO phrases, and both are the backup: `pq_checks`
        (`{position: word}` of its 24 PQ words) are checked too, with the same rules (`WORD_CHECKS` of them, one from
        each half), against the vault's PQ words, which must give its enc key. A wallet identity has no account words
        here: only its PQ words are checked. Every typed word is compared and the answer is still ONE bit."""
        import hmac

        from . import pqnative, wrong_copies

        def numbered(raw) -> dict:
            try:
                return {int(k): str(v) for k, v in (raw or {}).items() if str(v).strip()}
            except (TypeError, ValueError):
                raise JoinError("each check is a word's number and the word") from None
        picked, pq_picked = numbered(checks), numbered(pq_checks)
        if identity is None:
            identity = self.active_identity(dep)
        if identity is None:
            raise JoinError(f"{dep}: no minted identity here — nothing to check the words against")
        folder = self.workspace(dep, identity)
        rec, keys = self._checked_keys(folder, guard=lambda rec: self._no_seed_out(dep, rec))
        keys = keys or {}
        born = pqnative.born_native(rec, keys)
        wallet = keys.get("signer") == EXTENSION
        if not born and (wrong_copies.one_phrase(rec) or wrong_copies.one_phrase(keys)):
            raise JoinError("the recovery words alone do not bring this identity back: this room would ask for a second "
                            "phrase again. Save a new encrypted backup file instead")
        if born and not wallet and len(picked) < WORD_CHECKS:
            raise JoinError(f"type {WORD_CHECKS} of your account words, each beside its number")
        if not born and len(picked) < WORD_CHECKS:
            raise JoinError(f"type {WORD_CHECKS} of your words, each beside its number")
        if born and len(pq_picked) < WORD_CHECKS:
            raise JoinError(f"type {WORD_CHECKS} of your 24 PQ words too, each beside its number — they are the other "
                            "half of this identity's backup")
        if born:
            return self._confirm_both_phrases(dep, identity, folder, keys, picked, pq_picked, wallet)
        # the throttle's bucket is the KEY being checked (its address), not the room folder: the same key seated in
        # several archives, or one folder reached under two spellings, shares one count
        addr = str(keys.get("sr25519_address") or "")
        who = ("address", addr) if addr else (dep, identity)
        # the slot is RESERVED before any slow work, under the lock: parallel checks cannot all pass a count that
        # each of them reads before any adds to it. Only a mismatch keeps its slot; every other outcome frees it.
        slot = self._word_fails_reserve(who, identity)
        mismatch = False
        try:
            phrase = keys.get("sr25519_mnemonic") or ""
            if not phrase:
                raise JoinError(f"{dep}: no minted identity here — nothing to check the words against")
            if not _enc_from_words(phrase, keys.get("enc_public_hex")):
                raise JoinError("this identity's enc key was not made from its recovery words, so the words alone do "
                                "not bring it back — save an encrypted backup file instead (it carries both keys)")
            words = phrase.split()
            n_words = len(words)
            del keys, phrase
            for pos in sorted(picked):
                if not 1 <= pos <= len(words):
                    raise JoinError(f"there is no word {pos} — the words are numbered 1 to {len(words)}")
            # every typed word is compared, and the answer is one bit: which of them is wrong is never said
            ok = True
            for pos in sorted(picked):
                ok &= hmac.compare_digest(_words_of(picked[pos]).encode(), words[pos - 1].encode())
            del words
            if not ok:
                mismatch = True
                raise JoinError(WORDS_DO_NOT_MATCH)
        finally:
            if not mismatch:
                self._word_fails_release(who, slot)
        if n_words > FIRST_HALF and not any(p > FIRST_HALF for p in picked):
            raise JoinError(f"type at least one word numbered {FIRST_HALF + 1} to {n_words} — the second half of "
                            "your paper is part of the backup too")
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.confirm_backup(
            dep, f"the {n_words} recovery words, written down (words {', '.join(map(str, sorted(picked)))} checked "
                 f"{when})", identity)

    def _confirm_both_phrases(self, dep: str, identity: str, folder: str, keys: dict, picked: dict, pq_picked: dict,
                              wallet: bool) -> dict:
        """`confirm_words` for a born-native identity: the account words (none for a wallet identity) AND the PQ words,
        compared in one pass, answered with one bit, throttled per key like any check."""
        import hmac

        from . import pqnative
        addr = str(keys.get("sr25519_address") or "")
        who = ("address", addr) if addr else (dep, identity)
        slot = self._word_fails_reserve(who, identity)
        mismatch = False
        try:
            phrase = "" if wallet else (keys.get("sr25519_mnemonic") or "")
            if not wallet and (not phrase or _address_from_words(phrase) != addr):
                raise JoinError(f"{dep}: no minted identity here — nothing to check the words against")
            pq_phrase = self._pq_words_in(folder) or ""
            if not pq_phrase or pqnative.pq_identity_for(pq_phrase, keys.get("enc_public_hex")) is None:
                raise JoinError(f"{dep}: this identity's PQ words are not on this machine, or do not give its enc key — "
                                "they cannot be checked here")
            words, pq_words = phrase.split(), pq_phrase.split()
            n_words = len(words)
            del keys, phrase, pq_phrase
            for got, have, what in ((picked, words, "word"), (pq_picked, pq_words, "PQ word")):
                if not have:
                    continue
                for pos in sorted(got):
                    if not 1 <= pos <= len(have):
                        raise JoinError(f"there is no {what} {pos} — they are numbered 1 to {len(have)}")
            ok = True
            for got, have in ((picked if words else {}, words), (pq_picked, pq_words)):
                for pos in sorted(got):
                    ok &= hmac.compare_digest(_words_of(got[pos]).encode(), have[pos - 1].encode())
            del words, pq_words
            if not ok:
                mismatch = True
                raise JoinError(WORDS_DO_NOT_MATCH)
        finally:
            if not mismatch:
                self._word_fails_release(who, slot)
        for got, n, what in ((picked if not wallet else {}, n_words, "account word"), (pq_picked, 24, "PQ word")):
            if got and n > FIRST_HALF and not any(p > FIRST_HALF for p in got):
                raise JoinError(f"type at least one {what} numbered {FIRST_HALF + 1} to {n} — the second half of your "
                                "paper is part of the backup too")
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        acct = "" if wallet else (f"the {n_words} account words (words {', '.join(map(str, sorted(picked)))}) and ")
        return self.confirm_backup(
            dep, f"{acct}the 24 PQ words (words {', '.join(map(str, sorted(pq_picked)))}), written down, checked {when}",
            identity)

    def _word_fails_recent(self, who: tuple) -> list:
        cut = time.monotonic() - WORD_FAIL_WINDOW
        fails = [t for t in self._word_fails.get(who, ()) if t > cut]
        if fails:
            self._word_fails[who] = fails
        else:
            self._word_fails.pop(who, None)
        return fails

    def _word_fails_reserve(self, who: tuple, identity: str) -> float:
        """Take one slot in `who`'s window, or refuse (`TooManyAttempts`) when it is full — check and take under ONE
        hold of the lock. The slot counts as a wrong check until `_word_fails_release` gives it back."""
        with self._word_fail_lock:
            fails = self._word_fails_recent(who)
            if len(fails) >= WORD_FAIL_LIMIT:
                raise TooManyAttempts(f"too many words that did not match for {identity} — wait "
                                      f"{int(WORD_FAIL_WINDOW // 60)} minutes, then check what you wrote down")
            slot = time.monotonic()
            self._word_fails[who] = fails + [slot]
            return slot

    def _word_fails_release(self, who: tuple, slot: float) -> None:
        """Give back a reserved slot: the check it held did not end in a mismatch."""
        with self._word_fail_lock:
            fails = self._word_fails.get(who) or []
            try:
                fails.remove(slot)
            except ValueError:
                pass
            if not fails:
                self._word_fails.pop(who, None)

    def _no_seed_out(self, dep: str, rec) -> None:
        """The guard in front of handing out or checking an identity's words: a MACHINE identity has none to back
        up, and a disposable AGENT's seed is never handed out — nor confirmed word by word, which would leak it."""
        if self._machine_record(rec):
            raise JoinError(f"{dep}: this is this machine's own identity — it has no recovery words or backup file; "
                            "it is retired with the machine")
        if agent_seed_withheld(rec):
            raise JoinError(f"{dep}: this is a disposable agent's identity — its seed is never backed up or handed "
                            "out; if it is lost, make a new agent")

    def backup_material(self, dep: str, identity: Optional[str] = None) -> dict:
        """The identity's keys, for the page to ENCRYPT into a backup file with a password the server never sees.
        This is the one step the plaintext keys reach the page for: the route is a same-origin POST answered
        `no-store`, nothing here is logged, and the file is made, sealed and saved in the browser."""
        if identity is None:
            identity = self.active_identity(dep)
        if identity is None:
            raise JoinError(f"{dep}: no minted identity here — nothing to back up")
        # FAIL CLOSED: a seat whose record does not read is refused here, before any key is opened; and the keys are
        # opened from the SAME seat read the guard checked (`_checked_keys`)
        from . import pqnative, wrong_copies
        folder = self.workspace(dep, identity)
        rec, keys = self._checked_keys(folder, guard=lambda rec: self._no_seed_out(dep, rec))
        keys = keys or {}
        # A BORN-NATIVE identity's file carries its 24 PQ words too (N5): they are the only source of its enc key, and a
        # file without them would record a `pq_seed` backup that backs nothing up
        pq = {}
        if pqnative.born_native(rec, keys):
            words = self._pq_words_in(folder)
            if not words or pqnative.pq_identity_for(words, keys.get("enc_public_hex")) is None:
                raise JoinError(f"{dep}: this identity's PQ words are not on this machine, or do not give its enc key — "
                                "a backup file without them would not bring it back")
            pq = {"pq_mnemonic": words, "born_native": True}
            del words
        if keys.get("signer") == EXTENSION and keys.get("enc_private_hex"):
            # the chain key is the extension's to back up; what the room holds is the encryption key (and its PQ seed)
            ident = identity or self.active_identity(dep) or ""
            return {"archive": dep, "label": ident.split("--")[0], "identity": ident,
                    "address": keys.get("sr25519_address"), "enc_public_hex": keys.get("enc_public_hex"),
                    "sr25519_mnemonic": None, "enc_private_hex": keys["enc_private_hex"],
                    "words_restore": False, "signer": EXTENSION, **pq}
        if not keys.get("sr25519_mnemonic") or not keys.get("enc_private_hex"):
            raise JoinError(f"{dep}: no minted identity here — nothing to back up")
        pub = self.public(dep, identity) or {}
        if pub.get("sr25519_address") and pub["sr25519_address"] != keys.get("sr25519_address"):
            raise JoinError(f"{dep}: the vault's keys are not this seat's — refusing to back them up")
        ident = identity or self.active_identity(dep) or ""
        return {"archive": dep, "label": ident.split("--")[0], "identity": ident,
                "address": keys.get("sr25519_address"), "enc_public_hex": keys.get("enc_public_hex"),
                "sr25519_mnemonic": keys["sr25519_mnemonic"], "enc_private_hex": keys["enc_private_hex"],
                "words_restore": bool(pq) or _enc_from_words(keys["sr25519_mnemonic"], keys.get("enc_public_hex")),
                **({"one_phrase": True} if not pq and (wrong_copies.one_phrase(rec) or wrong_copies.one_phrase(keys)) else {}), **pq}

    def confirm_file(self, dep: str, filename: str, address: str, enc_public_hex: str,
                     identity: Optional[str] = None, pq_words: bool = False) -> dict:
        """The encrypted backup file was saved: the page sends the file's PUBLIC fingerprint and the name it was
        saved under — never the password, never the file. The fingerprint must be this seat's (an old file of
        another seat backs up nothing here), then the SAME backup ack is recorded.

        THE ACK FOLLOWS WHAT WAS BACKED UP (N5): a born-native identity's ack covers its PQ seed, so the page must say
        the file carries the PQ words (`pq_words`, the format's `pq` flag, set only when the file opened again to
        them). A file that does not (an older page, an older file) is refused here and records nothing."""
        name = os.path.basename(str(filename or "").replace("\\", "/")).strip()[:160]
        if not name:
            raise JoinError("name the file the backup was saved as")
        pub = self.public(dep, identity) or {}
        if not pub.get("sr25519_address"):
            raise JoinError(f"{dep}: no minted identity here — nothing to back up")
        if address != pub["sr25519_address"] or (pub.get("enc_public_hex") and
                                                   enc_public_hex != pub["enc_public_hex"]):
            raise JoinError("that backup file is not this identity's — make a new one here")
        if self.born_native(dep, identity) and not pq_words:
            raise JoinError("this backup file does not carry your 24 PQ words, so it is not a backup of this identity "
                            "(its enc key comes from them) — nothing was recorded; reload the page and save the file "
                            "again")
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.confirm_backup(dep, f"an encrypted backup file ({name}), saved {when}", identity)

    def _ensure_vault_record(self, jr, dep: str, folder: str, addr: Optional[str]) -> None:
        """Record this identity in the operator vault when the vault does not know its address — the
        repair a mint whose vault record failed promises. Without it the backup could never be confirmed:
        binding by address answers "no such identity", and minting again is refused (the room already
        holds it). `vault_record_mint` is idempotent and merges, so it writes nothing an existing record
        would lose. The label is the one the mint recorded, else the folder's own."""
        if not addr or self._seat(folder) is not None:
            return          # a seated identity was recorded in the vault by its mint: nothing to repair
        from content import operator_vault as ov
        root = self._vault_root()
        try:
            ov.resolve_identity(root, dep, addr)
            return
        except ov.UnknownChoice:
            pass
        except ov.VaultError:
            return          # ambiguous or unreadable: the bind below reports it
        try:
            with open(os.path.join(folder, _LABEL_NAME), encoding="utf-8") as f:
                label = f.read().strip()
        except OSError:
            label = ""
        label = label or os.path.basename(folder).split("--")[0]
        secrets = _call(jr._read_secrets, folder)
        # a born-native legacy folder's PQ words go with it (the vault would otherwise hold a marker and no seed)
        _call(jr.vault_record_mint, self._ns(dep, label, dep_dir=folder), dep, secrets,
              pq_words=self._pq_words_in(folder))

    # ------------------------------------------------------------------ the archive's name

    def _held_genesis(self, name: str) -> Optional[str]:
        """The chain this machine already holds `name` as, from the vault's `deployment.json` (the endpoint
        projection) or any identity's Packet 2 in the room. None when nothing here names a chain for it."""
        from content import operator_vault as ov
        try:
            g = (ov.read_deployment(self._vault_root(), name) or {}).get("genesis")
        except (ov.VaultError, OSError, ValueError):
            g = None
        if g:
            return g
        try:
            idents = self.identities(name) if os.path.isdir(os.path.join(self.root, "join", name)) else []
        except JoinError:
            idents = []
        for i in idents:
            g = self.join_response(name, i).get("genesis")
            if g:
                return g
        return None

    def _preview(self, base: str, name: str, invite: str) -> Optional[dict]:
        """The seam tests replace: what the invite brings, from the intake. Never raises."""
        return fetch_invite_preview(base, name, invite)

    def lookup_link(self, link: str) -> dict:
        """What an intake or invite link names, read-only: the intake's own name for the archive, its chain,
        and the LOCAL name this room would hold it under. The local name is the intake's name, unless this
        machine already holds that name for ANOTHER chain (D3): then `clash` is set and the person picks an
        alias. Nothing is written."""
        base, url_name, invite = parse_intake_url(link)
        disco = _discover_dict(self._load().discover, base, url_name)
        name = disco.get("deployment") or url_name
        if not name:
            raise JoinError("the intake did not say which archive it is")
        if url_name and disco.get("deployment") and disco["deployment"] != url_name:
            raise JoinError(f"the link names {url_name!r} but its intake answers as {disco['deployment']!r} — "
                            "refusing to guess which is right")
        genesis = disco.get("genesis")
        held = self._held_genesis(name) if _DEP_RE.match(name) else None
        clash = bool(held and genesis and held != genesis)
        # what the invite brings, shown before the deposit (A1/R3); None when there is nothing to show
        brings = self._preview(base, name, invite) if invite else None
        return {"intake": base, "intake_name": name, "genesis": genesis, "invite": bool(invite), "brings": brings,
                "name": None if clash else name, "held": bool(held) and not clash, "clash": clash,
                "permalink_host": None if clash else permalink_host(name),
                "note": (f"this machine already holds an archive called {name!r} on another chain — choose "
                         "another name for this one" if clash else None)}

    def _check_name(self, dep: str, intake_name: str, genesis: Optional[str]) -> None:
        """The deposit's name checks. `dep` (the local name) must be the intake's name for the archive. It may
        differ only as an ALIAS, when this machine already holds the intake's name for another chain (D3). The
        local name must not already belong to another chain either."""
        held_here = self._held_genesis(dep)
        if held_here and genesis and held_here != genesis:
            raise JoinError(f"{dep!r} is already an archive on this machine, on chain {held_here[:12]}… — this "
                            f"link is chain {genesis[:12]}…; choose another name for it")
        if dep == intake_name:
            return
        held_there = self._held_genesis(intake_name) if _DEP_RE.match(intake_name) else None
        if not (held_there and genesis and held_there != genesis):
            raise JoinError(f"this link is for {intake_name!r} — join it under that name (a different local "
                            f"name is only for when this machine already holds {intake_name!r} on another chain)")
        if not _NAME_RE.match(dep) or len(dep) > 63:
            raise JoinError(f"{dep!r} cannot be an archive name — lowercase letters, digits and single hyphens, "
                            "starting with a letter (it becomes the archive's permalink host, <name>.local)")

    def archive_record(self, dep: str) -> dict:
        """The one local record of an archive, as the room reads it: its name (the folder), the intake's name for
        it, its chain, the intake it was joined through, and the permalink host `<name>.local`."""
        receipt = None
        try:
            receipt = self._read(dep, "intake-receipt.json")
        except (ValueError, OSError, JoinError):
            receipt = None
        receipt = receipt or {}
        resp = self.join_response(dep)
        return {"name": dep,
                "intake_name": receipt.get("deployment") or resp.get("deployment") or dep,
                "intake": receipt.get("intake_url"),
                "genesis": self._held_genesis(dep) or receipt.get("genesis"),
                "permalink_host": permalink_host(dep)}

    def deposit(self, dep: str, intake_url: str, deployment: Optional[str] = None,
                invite: Optional[str] = None, identity: Optional[str] = None,
                full_name: Optional[str] = None) -> dict:
        """File the join request. `full_name` is for a NAMED invite (the custodian made the person in the directory
        first and invited them to attach): the custodian refuses the seat unless the name the joiner declares here is
        the person's own, so the room says it in the request's `profile.full_name`. It is left out when empty, and
        a machine-only join sends nothing more than its nickname, as before."""
        from .machine_id import clean_name, declaring
        try:
            full_name = clean_name(full_name)
        except ValueError as e:
            raise JoinError(f"your name: {e}") from None
        with declaring(full_name, headless=self._nobody_here(dep)):
            return self._deposit(dep, intake_url, deployment, invite, identity)

    def _nobody_here(self, dep: str) -> bool:
        """Whether the identity that joins is one nobody sits at: a headless join's, a disposable agent's or a machine's own.
        Either mark of a headless join counts: saying so only ever makes the custodian look. It is about the IDENTITY: False is
        "not known", never "a person is here" (an ordinary identity on a server says nothing)."""
        d = self.workspace(dep)
        if os.path.exists(os.path.join(d, HEADLESS_MARK_NAME)):
            return True
        rec, _keys = self._checked_keys(d)
        return isinstance(rec, dict) and bool(isinstance(rec.get(HEADLESS_FIELD), dict) or agent_seed_withheld(rec)
                                              or self._machine_record(rec))

    def _deposit(self, dep: str, intake_url: str, deployment: Optional[str] = None,
                 invite: Optional[str] = None, identity: Optional[str] = None) -> dict:
        # the pasted link carries the archive name and the invite token when it has them; an explicit
        # argument still wins, so a caller who knows better than the URL is never overruled by it
        intake_url, url_dep, url_invite = parse_intake_url(intake_url)
        deployment = deployment or url_dep
        invite = invite or url_invite
        # A WALLET IDENTITY SIGNS BEFORE THE LOCK. Its two signatures wait on the person in the wallet (up to two
        # minutes each); the identity lock is room-wide, so holding it through that wait would hang every other
        # archive's register, mint and key collection. The packet needs only public facts and the intake's answer;
        # the lock below covers what must not race — the address re-check, the send and the receipt.
        self._backup_before_send(dep)          # a born-native identity: no signature is asked for before the backup
        self._invite_is_for(dep, intake_url, deployment, invite)
        signed = None
        if (self.keys(dep) or {}).get("signer") == EXTENSION and self.address(dep):
            jr0 = self._load()
            disco0 = self._discover_checked(jr0, dep, intake_url, deployment)
            signed = (disco0, self._extension_signed_packet(dep, disco0))
        # UNDER THE IDENTITY LOCK, like `set_aside`: "Send request" and "Set aside" racing on one identity must
        # never move its folder while the packet is being built and posted from it
        # and never while a poll for the same identity is filing the answer to the request this one replaces
        with self._answer_lock(dep), self._identity_lock(dep):
            jr = self._load()
            d = self.workspace(dep)
            # no outbound fetch for a workspace with no identity (and no packet without keys)
            if not self.address(dep):
                raise JoinError("mint an identity first — nothing to deposit")
            # THE BACKUP DOES NOT BLOCK THE DEPOSIT (2026-09-11). The CLI keeps its hard gate
            # — `--confirm-backup` before the packet leaves that machine — because a terminal user can act on a
            # refusal immediately. Here the operator wanted to paste the archive's link and get on with it, and
            # being held at a form is what made the wizard feel like a wall. The RISK is unchanged and is the
            # operator's to carry: a key lost before it is backed up loses the seat, and no custodian can
            # restore it. So the deposit REPORTS the outstanding ack rather than refusing it, and the page
            # keeps the confirm form in front of them until it is done.
            # ...EXCEPT FOR A BORN-NATIVE IDENTITY (design PD6, build plan N5). Its PQ seed is the only source of its enc
            # key and has no recovery at all, so nothing is sent until the person has confirmed an off-machine copy of
            # BOTH phrases. Checked again here, under the lock, for the identity acting now.
            self._backup_before_send(dep)
            wallet = (self.keys(dep) or {}).get("signer") == EXTENSION
            pending = not wallet and bool(jr.is_backup_pending(d))     # a wallet identity needs no backup here
            if wallet:
                if signed is None:
                    raise JoinError(f"{dep}: this identity changed while the request was being signed — send it again")
                disco, packet = signed
                with self._machine_sending(disco):
                    receipt = self._extension_send(jr, dep, d, intake_url, disco, packet, invite=invite)
            else:
                disco = self._discover_checked(jr, dep, intake_url, deployment)
                with self._machine_sending(disco):
                    receipt = dict(_call(jr.post_packet, d, intake_url, disco, invite=invite))
            self._forget_old_answer(dep)
            if pending:
                receipt["backup_pending"] = True
                receipt["warning"] = (
                    "filed — but your key is still not backed up anywhere. Lose it before "
                    "you record a backup and this seat cannot be recovered, by you or by "
                    "your custodian. Write down your recovery words, or save an encrypted backup file, above.")
            return receipt

    def _invite_is_for(self, dep: str, intake_url: str, deployment: Optional[str], invite: Optional[str]) -> None:
        """Refuse to send a request through an invite made for ANOTHER address, when the intake says whose it is. The archive
        refuses it too; this says so before anything leaves. An intake that says nothing changes nothing."""
        if not invite:
            return
        # the token goes to an intake only once it has answered as this archive, as in `lookup_link`
        self._discover_checked(self._load(), dep, intake_url, deployment)
        wanted = (self._preview(intake_url, deployment or dep, invite) or {}).get("for_address")
        mine = self.address(dep)
        if wanted and mine and not _same_key(wanted, mine):
            raise JoinError(f"This invite is for another address: {wanted}. You are joining with {mine}. Nothing was sent. "
                            "Join with the address it was made for, or ask for an invite for yours.")

    def _backup_before_send(self, dep: str) -> None:
        """The backup gate of a born-native identity (PQ13): refuse to send anything until its backup is RECORDED.

        Recorded means an ack in the vault record that covers what this identity's backup must cover (the account
        seed, the enc key and the PQ seed; a wallet identity's chain key is the wallet's, so its ack covers the enc key
        and the PQ seed), AND no pending marker. The marker alone is not the gate: a deleted marker opens nothing.

        The identities with no human take no gate here and record NO backup (build plan N5): a HEADLESS machine (its
        workspace carries the headless mark, written before its deposit; it printed both phrases once to its owner's
        console), a disposable agent and a machine identity. None of them is ever counted as backed up."""
        from . import pqnative
        jr = self._load()
        d = self.workspace(dep)
        rec, keys = self._checked_keys(d)
        from . import wrong_copies
        born = pqnative.born_native(rec, keys)
        if not born and (wrong_copies.one_phrase(rec) or wrong_copies.one_phrase(keys)):
            archives = self._archives()
            if wrong_copies.has_second_phrase(str(keys.get("sr25519_address") or ""), str(keys.get("enc_public_hex") or ""),
                                              (archives._vault_root(), archives.own._vault_root())):
                raise JoinError("this identity does have a second phrase, or its own key file: this computer knows it from "
                                "another archive. Give both phrases there, or use the backup file. Nothing is sent with this copy")
            if not jr.is_backup_pending(d) and self._born_native_backed_up(rec, keys, d):
                return
            raise JoinError("back up this identity first: it came back with one recovery phrase, so nothing is sent before you "
                            "have saved a new encrypted backup file")
        if not born:
            return
        if isinstance(rec, dict) and isinstance(rec.get(HEADLESS_FIELD), dict):
            # the headless machine path: no browser gate, and no backup recorded. Bound to the VAULT RECORD, written by
            # `mark_headless` on a fresh mint only: a bare `headless.json` in the room folder opens nothing
            return
        if isinstance(rec, dict):
            from content import operator_vault as ov
            if ov.is_disposable_agent(rec) or self._machine_record(rec):
                return
        if not jr.is_backup_pending(d) and self._born_native_backed_up(rec, keys, d):
            return
        raise JoinError("back up this identity first: nothing is sent before you have confirmed an off-machine copy "
                        "of BOTH your account words and your 24 PQ words (or saved the encrypted backup file, which "
                        "carries both). " + pqnative.PD6_WARNING)

    def mark_headless(self, dep: str, nickname: str) -> None:
        """Record that the ACTIVE identity is a headless machine's (`readingroom join --headless`, build plan N5): in its
        vault record (`headless: {since, nickname}`), which is what lets its join request past the born-native backup
        gate with no backup recorded, and in the room folder (`headless.json`, which the actants code reads). Only a
        FRESH mint can be marked: seated in the vault, its backup still pending and never recorded, nothing sent."""
        from content import operator_vault as ov
        from content.keyring import atomic_write_text
        jr = self._load()
        with self._identity_lock(dep):
            d = self.workspace(dep)
            seat = self._seat(d)
            if seat is None:
                raise JoinError(f"{dep}: only an identity seated in the operator vault can be marked headless")
            rec = ov.read_identity(seat["vault"], dep, seat["identity"]) or {}
            if rec.get("backed_up") or not jr.is_backup_pending(d) \
                    or os.path.exists(os.path.join(d, jr.RECEIPT_NAME)) or self._read(dep, "intake-receipt.json"):
                raise JoinError(f"{dep}: only a fresh mint, never backed up and never sent, is marked headless")
            if not isinstance(rec.get(HEADLESS_FIELD), dict):
                rec[HEADLESS_FIELD] = {"since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                       "nickname": str(nickname or "")[:64]}
                ov.write_identity(seat["vault"], dep, seat["identity"], rec)
            atomic_write_text(os.path.join(d, HEADLESS_MARK_NAME),
                              json.dumps({"headless": True, "nickname": nickname}), mode=0o600)

    def _born_native_backed_up(self, rec, keys: dict, folder: str) -> bool:
        """A recorded ack, for THESE keys, covering a born-native identity's backup: in the vault record, or (a legacy
        folder with no record) in the workspace's own ack file."""
        from content import operator_vault as ov

        from . import pqnative
        wallet = (keys or {}).get("signer") == EXTENSION
        need = {"x25519_enc_key"} | ({pqnative.PQ_SEED_KIND} if pqnative.born_native(rec, keys) else set()) \
            | (set() if wallet else {"sr25519_seed"})
        if isinstance(rec, dict):
            acks = rec.get("backed_up") or []
        else:
            acks = [self._load().last_workspace_ack(folder) or {}]
        for ack in acks if isinstance(acks, list) else []:
            if not isinstance(ack, dict):
                continue
            kinds = {str(k) for k in (ack.get("kinds") or ())}
            fp = ack.get("fingerprint") or {}
            try:
                where = str(ov._ack_where(ack) or "").strip()
            except (AttributeError, TypeError, ValueError):
                where = ""
            if not need.issubset(kinds) or not where or NO_BACKUP_NOTE in where:
                continue
            if isinstance(fp, dict) and fp.get("enc_public_hex") and fp["enc_public_hex"] != keys.get("enc_public_hex"):
                continue
            return True
        return False

    def _discover_checked(self, jr, dep: str, intake_url: str, deployment: Optional[str]) -> dict:
        """The intake's answer, with the archive's name checked against the link's and the local one."""
        disco = _discover_dict(jr.discover, intake_url, deployment)
        # THE NAME COMES FROM THE LINK. The intake's own name for the archive must agree with the link's, and the
        # local name must be it (or an alias, when this machine already holds that name for another chain).
        intake_name = disco.get("deployment") or deployment
        if deployment and disco.get("deployment") and disco["deployment"] != deployment:
            raise JoinError(f"the link names {deployment!r} but its intake answers as {disco['deployment']!r} — "
                            "refusing to guess which is right")
        if not intake_name:
            raise JoinError("the intake did not say which archive it is")
        self._check_name(dep, intake_name, disco.get("genesis"))
        return disco

    def _extension_signed_packet(self, dep: str, disco: dict) -> dict:
        """The join_request `ops/join-request.py post_packet` would send, for an identity held in a browser wallet:
        built from the vault's public facts, with BOTH its signatures (self and principal) made in the wallet (two
        approvals, through the open page). Called OUTSIDE the identity lock — it waits on the person. The intake and
        the custodian verify the signatures with substrateinterface's `Keypair.verify`, which accepts the `<Bytes>`
        wrapping wallets add."""
        from datetime import datetime, timezone

        from content.joinpackets import build_join_request, sign_join_request
        from substrateinterface.utils.ss58 import ss58_decode, ss58_encode

        from .signing import SigningError
        keys = self.keys(dep) or {}
        try:
            name = disco["deployment"]
            signer = self.chain_signer(dep, what=f"Ask to join {name}: prove you hold this identity")
            address = ss58_encode(ss58_decode(keys["sr25519_address"]), ss58_format=int(disco.get("ss58_format", 42)))
            # a born-native wallet identity (N5): the PQ-seed hybrid entry rides in Packet 1 under the signed 1.2.0
            # claim; FAIL CLOSED, never a 1.1.0 packet for it
            enc_keys = self._wallet_packet_enc_keys(dep, keys)
            packet = build_join_request(name, address, keys["enc_public_hex"],
                                        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                        profile={}, enc_keys=enc_keys)
        except (KeyError, TypeError, ValueError) as e:
            raise JoinError(f"{dep}: the request to join could not be built ({type(e).__name__}: {e})") from e
        try:
            sign_join_request(packet, lambda m: signer.sign(m).hex())
        except SigningError as e:
            raise JoinError(f"{dep}: the request to join was not sent — {e}") from e
        packet["_signed_for"] = keys["sr25519_address"]          # dropped before sending; re-checked under the lock
        return packet

    def _wallet_packet_enc_keys(self, dep: str, keys: dict) -> Optional[list]:
        """Packet 1's `enc_keys` for a wallet identity: the ONE PQ-seed entry for a born-native one, None otherwise."""
        from . import pqnative
        if not pqnative.pq_derived(keys):
            return None
        from substrateinterface.utils.ss58 import ss58_decode
        words = self._pq_words_in(self.workspace(dep))
        entry = pqnative.entry_for(words or "", account_public=bytes.fromhex(ss58_decode(keys["sr25519_address"])),
                                   enc_public_hex=keys["enc_public_hex"]) if words else None
        del words
        if entry is None:
            raise JoinError(f"{dep}: this identity's enc key comes from its PQ seed, and its PQ words are missing or do "
                            "not give it; refusing to send a join request without its post-quantum key")
        return [entry]

    def _extension_send(self, jr, dep: str, folder: str, intake_url: str, disco: dict, packet: dict, *,
                        invite: Optional[str] = None) -> dict:
        """Send a wallet-signed join_request and record its receipt — under the identity lock, after checking the
        identity acting now is the one that signed it."""
        from urllib.parse import quote

        from content.keyring import atomic_write_text
        packet = dict(packet)
        signed_for = packet.pop("_signed_for", None)
        if signed_for != (self.keys(dep) or {}).get("sr25519_address"):
            raise JoinError(f"{dep}: the identity changed while the request was being signed — nothing was sent")
        url = f"{intake_url.rstrip('/')}/join/{disco['deployment']}"
        if invite:
            url += f"?invite={quote(invite, safe='')}"
        out = _call(jr._http_json, "POST", url, packet)
        try:
            receipt = {"intake_url": intake_url.rstrip("/"), "deployment": disco["deployment"],
                       "genesis": disco.get("genesis", ""), "uuid": out["uuid"], "poll_token": out["poll_token"]}
        except (KeyError, TypeError) as e:
            raise JoinError(f"{dep}: the intake answered the request without a receipt ({type(e).__name__}: {e}) — "
                            "ask your custodian whether it arrived") from e
        try:
            atomic_write_text(os.path.join(folder, jr.RECEIPT_NAME), json.dumps(receipt, indent=2), mode=0o600)
        except OSError as e:
            raise JoinError(f"{dep}: the request was sent (receipt {receipt['uuid']}) but its receipt could not be "
                            f"saved here ({type(e).__name__})") from e
        return receipt

    def poll(self, dep: str) -> dict:
        """One at a time for each identity: the join page and the line on every other page both ask, and an answer that is being
        filed by one must not be read half done by the other. Not the room's own lock, which a slow intake would hold."""
        with self._answer_lock(dep):
            return self._poll(dep)

    def _answer_lock(self, dep: str) -> threading.Lock:
        with self._poll_guard:
            return self._poll_locks.setdefault(self.workspace(dep), threading.Lock())

    def _forget_old_answer(self, dep: str) -> None:
        """A request sent again starts over at the intake, so an answer to the earlier one (a refusal, a question) goes from
        here too: it would stand in front of the new request for good. An acceptance is final and stays."""
        from content import operator_vault as ov
        old = self._read(dep, "join-response.json")
        if old is None or old.get("status") == "accepted":
            return
        folder = self.workspace(dep)
        places, seat = [os.path.join(folder, "join-response.json")], self._seat(folder)
        if seat is not None:
            places.append(os.path.join(ov.state_dir(seat["vault"], dep, seat["identity"]), "join-response.json"))
        for p in places:
            with contextlib.suppress(FileNotFoundError):
                os.remove(p)

    def _poll(self, dep: str) -> dict:
        jr = self._load()
        d = self.workspace(dep)
        if not os.path.exists(os.path.join(d, "intake-receipt.json")):
            # an identity added from the vault while its join was still waiting: the receipt is in the vault's
            # state/, and the archivist's poll reads it from the folder it polls. It holds no key (an intake
            # uuid and its poll token), so it is placed beside the room's other request state.
            receipt = self._read(dep, "intake-receipt.json")
            if receipt is not None:
                from content.keyring import atomic_write_text
                atomic_write_text(os.path.join(d, "intake-receipt.json"), json.dumps(receipt, indent=2), mode=0o600)
        _call(jr.poll_inbox, d)
        resp = os.path.join(d, "join-response.json")
        answered = os.path.exists(resp)
        if answered:
            self._check_answer(dep, d, resp)
            self._refuse_v1_answer(dep, resp)
            os.chmod(resp, 0o600)   # Packet 2 can carry relay_token — a bearer capability
            self._file_packet2_in_vault(dep, d, resp)
        st = self.state(dep)
        if not answered and st.get("step") == "waiting":
            # WHERE THE CUSTODIAN IS ON THIS SEAT (archivist #1456): only while waiting, only from this poll
            st["seat"] = self.seat_progress(dep)
        return st

    SEAT_STATES = ("approved", "delayed", "resending")

    def seat_progress(self, dep: str, *, timeout: float = 4.0) -> Optional[dict]:
        """The custodian's word on a seat that is taking time, as the intake's poll gives it: `{"state", "since"}`
        or None. None means NO WORD (an older intake, a request not yet touched, an unreachable intake): it is never
        read as "nothing is happening". One read of the same poll URL `poll_inbox` used, so when the intake is slow
        a Poll can take about `timeout` seconds longer (the limit applies to each socket wait, and DNS is outside it).
        The poll token goes in that URL and nowhere else, and no failure text carries it. Never raises."""
        try:
            receipt = self._read(dep, "intake-receipt.json")
            if not receipt:
                return None
            base, name, uuid, token = (receipt.get(k) for k in ("intake_url", "deployment", "uuid", "poll_token"))
            if not (base and name and uuid and token):
                return None
            url = (f"{str(base).rstrip('/')}/join/{urllib.parse.quote(str(name), safe='')}/"
                   f"{urllib.parse.quote(str(uuid), safe='')}?token={urllib.parse.quote(str(token), safe='')}")
            with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                        timeout=timeout) as r:
                body = json.loads(r.read(65536).decode("utf-8"))
            seat = body.get("seat") if isinstance(body, dict) else None
            if not isinstance(seat, dict) or seat.get("state") not in self.SEAT_STATES:
                return None
            since = seat.get("since")
            return {"state": seat["state"],
                    "since": since if isinstance(since, str) and len(since) <= 40 else None}
        except Exception:  # noqa: BLE001 — a progress word is a courtesy; any failure is "no word", and says nothing
            return None

    def _check_answer(self, dep: str, folder: str, path: str) -> None:
        """Packet 2 must answer for the archive this room asked to join: its `deployment` is the intake's name
        the receipt recorded. One that names another archive is set aside (renamed, kept for the record) and
        refused, so its endpoints never become this archive's."""
        try:
            with open(path, encoding="utf-8") as f:
                answer = json.load(f)
            with open(os.path.join(folder, "intake-receipt.json"), encoding="utf-8") as f:
                asked = json.load(f).get("deployment")
        except (OSError, ValueError):
            return          # nothing to compare against: the archivist's own genesis check still stands
        got = answer.get("deployment") if isinstance(answer, dict) else None
        if asked and got and got != asked:
            os.replace(path, path + ".refused")
            raise JoinError(f"the custodian's answer is for {got!r}, not {asked!r} — it was set aside as "
                            "join-response.json.refused and not used; ask your custodian")

    def _refuse_v1_packet2(self, dep: str, resp) -> None:
        """FAIL CLOSED (design PD1, build plan N5): a born-native identity refuses a Packet 2 whose keyring entries are not
        all sealed v2 (`scheme`). A v1 seal went to the X25519 half alone, which PD1 forbids for a PQ-seed recipient."""
        from . import pqnative
        if not self.born_native(dep):
            return
        bad = pqnative.v1_keyring_entries(resp)
        if bad:
            raise JoinError(pqnative.V1_PACKET2.format(n=len(bad), books=", ".join(bad[:5])))

    def _refuse_v1_answer(self, dep: str, path: str) -> None:
        """`_refuse_v1_packet2` on the answer a poll just collected. A refused answer is NOT stored: the file the
        poll wrote is removed (it carries a relay token and sealed keys, and none of it may be used), nothing goes to
        the vault, and the refusal is what the page shows."""
        try:
            with open(path, encoding="utf-8") as f:
                answer = json.load(f)
        except (OSError, ValueError):
            answer = None
        try:
            self._refuse_v1_packet2(dep, answer if isinstance(answer, dict) else {"keyring": "?"})
        except JoinError:
            try:
                os.remove(path)
            except OSError:
                pass
            raise

    def _file_packet2_in_vault(self, dep: str, folder: str, path: str) -> None:
        """A SEATED identity's Packet 2 belongs to the vault: written to its `state/` (the vault moves the relay
        token into `keys/relay.token`), and the room's copy removed, so `_read` finds it there. A vault that
        refuses (a different relay token already recorded, say) leaves the room's copy where it is: nothing is
        lost, and the room keeps reading it."""
        seat = self._seat(folder)
        if seat is None:
            return
        from content import operator_vault as ov
        try:
            with open(path, encoding="utf-8") as f:
                packet2 = json.load(f)
            ov.write_state(seat["vault"], dep, seat["identity"], "join-response.json", packet2)
        except (OSError, ValueError, ov.VaultError):
            return
        os.remove(path)

    def principal_channel_state(self, dep: str) -> dict:
        """Whether the operator's address resolves to their principal book ON CHAIN — the one fact that
        decides whether anything can ever be delivered to them.

        `PrincipalChannelOf[address]` is the FIRST step the custodian takes to answer a request, relay
        one, or share a curated discovery (`bootstrap.correspondence_delivery._open_principal_book`), so
        while it is unset all three lanes fail — and they fail with a message about an unverified
        principal or a missing enc_key, which sends the reader looking at a record that is perfectly fine.
        This surfaces the real state so the room can say it plainly.

        TRI-STATE, deliberately, and the middle one is the reason this reuses `register-join`'s own reader
        rather than a fresh query: an int, `None` when the chain ANSWERED "unset", and unknown when nobody
        could ask. Reading an unanswered query as "not set" is how an operator comes to re-submit a seat
        they already hold."""
        rj = self._ops_register_join()
        resp = self._read(dep, "join-response.json") or {}
        addr, pchan = self.address(dep), resp.get("principal_channel")
        rpc = resp.get("rpc")
        if not addr or pchan is None:
            return {"known": False, "set": False, "channel": pchan,
                    "note": "no minted identity or no principal channel in Packet 2 yet"}
        from mnembook.transport import probe_reachable
        reachable = probe_reachable(rpc) if rpc else False
        mc, cur = _call(rj.read_principal_channel, rpc, addr, reachable=reachable)
        if mc is not None:
            try:
                mc.close()
            except Exception:  # noqa: BLE001 — a probe socket that will not close is not a failure here
                pass
        if cur is rj.UNKNOWN:
            # `channel` is what the CHAIN says; filling it from Packet 2 here would make an unanswered
            # read indistinguishable from a confirmed binding
            return {"known": False, "set": False, "channel": None, "expected": int(pchan),
                    "note": rj.describe_current_channel(cur, rpc_url=rpc, reachable=reachable)}
        return {"known": True, "set": bool(cur) and int(cur) == int(pchan),
                "channel": int(cur) if cur else None, "expected": int(pchan),
                "note": rj.describe_current_channel(cur, rpc_url=rpc, reachable=reachable)}

    def bind_principal_channel(self, dep: str) -> dict:
        """Point the operator's address at their principal book on chain — `set_principal_channel`, the
        joiner's ONE self-keyed act, submitted through `register-join`'s own routing.

        This belongs to registration and the room used to skip it: `register_keys` unwrapped the delivered
        keys and stopped, so an operator finished the wizard holding every key and still unreachable. The
        transport choice is the tool's, not a re-implementation — a join RPC is frequently a private
        `ws://10.x` the operator cannot reach, so it probes with a short timeout and otherwise signs
        LOCALLY and relays the signed payload; keys never leave the machine either way. Idempotent:
        re-setting the same channel is a no-op migration, never a second seat."""
        rj = self._ops_register_join()
        resp = self._read(dep, "join-response.json") or {}
        keys = self.keys(dep) or {}
        if (resp.get("status") or "") != "accepted":
            raise JoinError(f"the join was not accepted (status: {resp.get('status')}) — nothing to bind")
        addr, pchan = keys.get("sr25519_address"), resp.get("principal_channel")
        if not addr:
            raise JoinError("no minted identity in this workspace")
        if pchan is None:
            raise JoinError("Packet 2 names no principal channel — the custodian has not seated a "
                            "principal book for you yet; ask them before binding")
        state = self.principal_channel_state(dep)
        if state.get("known") and state.get("set"):
            return dict(state, submitted=False, note="already pointed at your principal book on chain")

        from substrateinterface import Keypair
        from mnembook.transport import probe_reachable
        kp = self.chain_signer(dep, what=f"Point your address at your principal book (channel {pchan})")
        rpc = resp.get("rpc")
        reachable = probe_reachable(rpc) if rpc else False
        mc, cur = _call(rj.read_principal_channel, rpc, addr, reachable=reachable)
        if mc is not None:
            try:
                _call(mc.set_principal_channel, channel_id=int(pchan), signer=kp)
            finally:
                # a websocket + its thread per bind, in a long-lived server: closed on the failure path
                # too, since that is the path a retry loop takes
                try:
                    mc.close()
                except Exception:  # noqa: BLE001
                    pass
            via = "rpc"
        else:
            relayer = resp.get("relay_url") or resp.get("relayer")
            token = resp.get("relay_token")
            from content import operator_vault as _ov
            if token == getattr(_ov, "SECRET_PLACEHOLDER", None):
                token = None            # a vault-stored Packet 2 relocates its token and leaves a marker
            if not relayer:
                raise JoinError(f"the join RPC {rpc} is unreachable from here and Packet 2 names no relay "
                                f"— there is no path to set_principal_channel({pchan}). Ask the custodian "
                                "for a relay endpoint, or run ops/register-join.py where the RPC is reachable.")
            if not token:
                # the relay is bearer-gated in production, so this would 401 far from its cause
                raise JoinError(f"the join RPC {rpc} is unreachable and Packet 2 carries no relay token, so "
                                f"the relay at {relayer} would refuse the write (401). Ask your custodian "
                                "to re-send the token, or run ops/register-join.py where the RPC is reachable.")
            _call(rj.relay_set_principal_channel, relayer, token, kp, int(pchan))
            via = "relay"
        return {"known": True, "set": True, "channel": int(pchan), "expected": int(pchan),
                "submitted": True, "via": via,
                "was": "UNKNOWN" if cur is rj.UNKNOWN else cur,
                "note": f"set_principal_channel({pchan}) submitted via {via} — the custodian can now "
                        "resolve your principal book, so replies, relays and curated shares can reach you"}


    def _ops_register_join(self):
        return archivist.core_ops("register_join")

    def invite_grants(self, dep: str) -> list:
        """What a pre-approved invite brought this identity: the rows register kept (`invite-grants.json`), or,
        before register, the ones the accepted Packet 2 carries. Each book is given the label books.json holds
        for it, so the page names "<project> code" rather than a uuid. Empty for a plain join."""
        kept = self._read(dep, INVITE_GRANTS_FILE)
        if isinstance(kept, dict):
            rows = _invite_grant_rows(kept.get("grants")) or []
        else:
            resp = self._read(dep, "join-response.json") or {}
            rows = (_invite_grant_rows(resp.get("grants")) or []) if resp.get("status") == "accepted" else []
        if not rows:
            return []
        coords = self._read(dep, "books.json") or {}
        implied = _grant_book_labels(rows)

        def label(b: str) -> str:
            got = (coords.get(b) or {}).get("label")
            return got if isinstance(got, str) and got and got != b else implied.get(b) or b

        for g in rows:
            if g["kind"] == "project":
                for b in g["books"]:
                    b["label"] = label(b["book_uuid"])
            elif g["kind"] == "book":
                g["label"] = label(g["book_uuid"])
        return rows

    def invite_grants_pending(self, dep: str) -> bool:
        """True only while the invite's rows still come from the ACCEPTED Packet 2 (register has not yet kept
        `invite-grants.json`): the window "joined, the invite names a folder, the custodian's seat is not given yet". Once
        register has written the file it is permanent, and "read, no seat" can no longer tell "not yet" from "removed"
        (the person left), so after that nothing may promise a folder is being made."""
        try:
            if isinstance(self._read(dep, INVITE_GRANTS_FILE), dict):
                return False
            resp = self._read(dep, "join-response.json") or {}
            return resp.get("status") == "accepted" and bool(_invite_grant_rows(resp.get("grants")))
        except (JoinError, OSError, ValueError, AttributeError):
            return False

    def invited_projects(self, dep: str) -> dict:
        """`{project_id: {role, books: [book_uuid]}}` for every project an invite seated this identity on (a
        `failed` row seated nothing, so it is not here). The room learns these the way a fulfilment reply's
        `project_learned` teaches it a project: the books group under the project on the holdings."""
        try:
            rows = self.invite_grants(dep)
        except (JoinError, OSError, ValueError):
            return {}
        return {g["project_id"]: {"role": g.get("role"), "books": [b["book_uuid"] for b in g["books"]]}
                for g in rows if g["kind"] == "project" and g["outcome"] != "failed"}

    def register_keys(self, dep: str) -> dict:
        """Register: bind the principal channel ON CHAIN, then unwrap the Packet-2 inline keyring and
        MERGE it into the deployment keyring — a keyring that loses a key is a book lost forever, so this
        never replaces: a book already held keeps its key, and one whose answer carries another is named in
        `different_key`. An empty inline keyring (a re-join whose keys were already delivered) is a refusal
        pointing at collect-keys, never a hollow success.

        BOTH HALVES, because registration is both. This used to unwrap the keys and stop, so an operator
        finished the wizard holding every key and still unreachable: with `PrincipalChannelOf` unset the
        custodian cannot resolve their principal book, and replies, relays and curated shares all fail —
        reporting an unverified principal, which sends the reader to inspect a record that is fine. The
        bind is reported separately and never aborts the unwrap: the keys are the irreplaceable half, and
        a chain hiccup must not cost them."""
        from content.keygrants import unwrap_join_keyring

        from .books import ring_to_add_to

        resp = self._read(dep, "join-response.json")
        if not resp:
            raise JoinError("no join response yet — poll until the custodian answers")
        if resp.get("status") != "accepted":
            raise JoinError(f"the join was not accepted (status: {resp.get('status')})")
        keys = self.keys(dep)
        if not keys:
            raise JoinError("no minted identity in this workspace")
        del keys
        self._refuse_v1_packet2(dep, resp)        # FAIL CLOSED for a born-native identity (design PD1, N5)
        private = self.reader_private(dep)        # the PQ-seed bundle for a born-native identity, else as before
        try:
            unwrapped = _call(unwrap_join_keyring, resp, private)   # v1 + v2 entries
        except Exception as e:  # KeyUnwrapError: a tampered/mis-sealed entry is a refusal
            raise JoinError(f"keyring unwrap failed: {e}") from e
        if not unwrapped:
            if resp.get("restored_from_words"):
                raise JoinError("this identity was brought back from its recovery words: its keys come from the grants "
                                "in your principal book — use Collect my keys")
            raise JoinError("this join response carries no inline keys (already delivered on a "
                            "prior join) — collect them with ops/collect-keys.py")
        # the identity's OWN keyring: the vault's for a seated identity, so the keys never land in the room.
        # Under the identity lock, which `mnem migrate-identities` holds while it moves keyrings: a key written
        # to a path a migration is moving would otherwise land beside a folder nothing reads again.
        with self._identity_lock(dep):
            path = self.keyring_path(dep)
            ring, different = ring_to_add_to(path), []
            for book, k in unwrapped.items():
                if book not in ring.book_uuids():
                    ring.set(book, k)
                elif ring.key_for(book) != k:
                    different.append(book)
            ring.save(path)
        # persist the coordinates the keyring entries carry (book -> channel/label) — the
        # home page needs coords, not just keys; MERGED like the ring, never replaced
        from content.keyring import atomic_write_text
        coords = self._read(dep, "books.json") or {}
        # an invite's grants: every book it seated rides `keyring` like any other, and the rows name the
        # channel and what the book is for, so a granted book never lands with a bare uuid for a label
        grants = _invite_grant_rows(resp.get("grants"))
        implied = _grant_book_labels(grants or [])
        for entry in resp.get("keyring", []) or []:
            b = entry.get("bookUUID") or entry.get("book_uuid")
            if b in unwrapped:
                # FIELD-wise merge: a re-join entry that omits a field never erases a
                # previously good coordinate
                prior = coords.get(b) or {}
                if b in different and prior.get("channel") is not None:
                    continue                    # the kept key opens the book where it was: its coordinates stay with it
                ch = _channel_of(entry.get("channel"))
                coords[b] = {"channel": ch if ch is not None else prior.get("channel"),
                             "label": entry.get("book_label") or prior.get("label") or implied.get(b) or b}
                if coords[b]["label"] == b and b in implied:   # a bare uuid is no label; the invite names it
                    coords[b]["label"] = implied[b]
        atomic_write_text(os.path.join(self.workspace(dep), "books.json"),
                          json.dumps(coords, indent=2), mode=0o600)
        # KEPT, because the done step is visited again and the register answer is shown once: what the invite
        # brought is in the identity's working folder (no key in it), beside books.json. A plain join writes
        # nothing, and a later plain re-answer leaves an earlier invite's record where it is.
        if grants is not None:
            atomic_write_text(os.path.join(self.workspace(dep), INVITE_GRANTS_FILE),
                              json.dumps({"request_uuid": resp.get("request_uuid"), "grants": grants},
                                         indent=2), mode=0o600)
        # THE OTHER HALF, and it runs AFTER the keys are safely on disk: the keys are irreplaceable and a
        # chain hiccup must not cost them, so a bind failure is REPORTED rather than raised. The operator
        # is told plainly, because until this lands nothing the custodian sends can reach them.
        bind: dict
        try:
            bind = self.bind_principal_channel(dep)
        except Exception as e:  # noqa: BLE001 — EVERYTHING, not just a JoinError. `_call` deliberately
            # re-raises anything outside the mnem module families, and the commonest failure here is
            # exactly that: an unfunded join key answers `set_principal_channel` with substrate's
            # "Inability to pay some fees", which escaped this endpoint as a bodiless 500 — AFTER the keys
            # were written. The keys are the irreplaceable half; nothing below them may take the response.
            bind = {"known": False, "set": False, "submitted": False,
                    "error": f"{type(e).__name__}: {e}",
                    "note": "your keys are saved, but your address does not point at your principal book "
                            "on chain yet — until it does, the custodian cannot deliver replies, relayed "
                            "requests or curated shares to you. Retry Register, or run "
                            "ops/register-join.py where the join RPC is reachable."}
        # PERSISTED, because a report nobody stores is a report nobody reads: the register response is
        # shown once, and an operator who missed it had no way to learn they were unreachable. `/state`
        # reads this back, so the wizard can say so on every visit.
        atomic_write_text(os.path.join(self.workspace(dep), "principal-channel.json"),
                          json.dumps(bind, indent=2), mode=0o600)
        return {"books": sorted(unwrapped), "different_key": sorted(different), "keyring_path": path,
                "principal_channel": bind,
                "grants": self.invite_grants(dep),
                "endpoints": {k: resp.get(k) for k in
                              ("content_index", "media", "relay_url", "rpc", "genesis")
                              if resp.get(k)}}
