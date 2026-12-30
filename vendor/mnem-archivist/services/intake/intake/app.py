"""The onboarding intake — a PUBLIC-but-INVITE-GATED, KEYLESS front door.

The chicken-and-egg the request book can't solve: a brand-new joiner has no ch4 seat, so their FIRST
contact (Packet 1) can't ride the seated-member ingest path and can't reach the custodian's local machine.
This service is the one public surface strangers can reach — it accepts a `join_request`, stores it, hands
back a poll token, and later serves the custodian's `join_response`. That's ALL it does.

INVITE-GATED (not an infinite public link). The custodian mints a **short-TTL invite** (`POST /invites`)
and shares `…/join/{deployment}?invite=<token>`. The invite is a stateless HMAC over `{deployment, exp,
jti}` — the intake verifies it with O(1) crypto and NO storage lookup, so:
  - a link EXPIRES (default a week; custodian-set) — no permanent open deposit endpoint;
  - the JOIN SKILL + the DEPOSIT are only served/accepted for a valid, unexpired invite;
  - the COLD surface (missing/expired/forged invite) is a light, **cacheable** gate page — a flood of
    junk never reaches storage or schema validation, it bounces on a hash compare (DDoS shape below).

Why it is safe to expose publicly:
  - **Keyless.** It holds no signing keys, verifies no authority, signs nothing, decides nothing. A
    compromise leaks pending join requests (self-announced identities — low value) + the invite HMAC
    secret (lets someone mint invites — still can't join without the custodian ADMITTING), never keys.
  - **Rebuild-don't-trust.** A deposited packet is rebuilt server-side via `build_join_request` (closed
    vocab, deterministic uuid, `status` FORCED to pending) — a client-shaped yObj is never stored verbatim.
  - **Schema-gated at the door**, AFTER the cheap invite check.
  - **Signature is the loop's job.** The intake MAY verify the self-signature (a spam gate); the
    custodian's loop ALWAYS re-verifies on the trusted side.

DDoS posture (defence in depth, cheapest-first):
  1. The cold gate page + discovery are static + `Cache-Control: public` → a CDN/Cloudflare edge serves
     them; the origin is barely touched. Front the service at `*.<your-domain>` behind a CDN/WAF for WAF + rate
     limiting — the raw `run.app` has only Cloud Run's autoscale/concurrency caps.
  2. Every mutating/actionable path (`GET /join/{d}` skill, `POST /join/{d}` deposit) first does an O(1)
     HMAC invite check with NO I/O — invalid traffic bounces before storage/schema/signature work.
  3. Body capped hard (`_MAX_BODY`); `--max-instances` bounds blast-radius cost.
  4. (Hardening, not yet on) single-use invites: consume the `jti` in the store AFTER the HMAC passes, so
     only already-authenticated requests ever touch the store.

RESTORE LANE (docs/intake-restore-lane-plan.md): `POST /restore/{d}` takes a request signed by an address's
sr25519 key (no invite — the signature is the gate, and without a verifier wired the lane is CLOSED), checks a
replay window + a one-use nonce, stores it, and hands back a poll token. The custodian's processor pulls
`/restores/pending/{d}`, decides, and posts a re-issued Packet 2 to `/restores/respond/{d}`. Still keyless.

The only privileged credential gating `/invites` + `/pending` + `/respond` is the custodian capability
token (bearer). `create_app(store, ...)` is a factory (tests inject a fake store + omit `invite_secret`
to run the door open); `live_app()` wires the GCS store + sr25519 verify + the invite secret from env.
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import secrets
import time
from hashlib import sha256
from typing import Callable, Mapping, Optional

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse

from content import addresskindpackets as akp
from content import machinerequestpackets as mrp
from content.code_channels import validate_code_block
from content.invite_prefill import check_invite_id
from content.invites import address_refusal, check_joiner_preview
from content.joinpackets import (build_join_request, standalone_resolver, verify_join_request)
from content.restorepackets import (build_restore_request, iso as _restore_iso, parse_ts as _parse_ts,
                                    restore_window_refusal, verify_restore_request)
from content.schema import YObjValidationError, validate_yobj
from content.seed_words import MNEMONIC_WORDS

from .store import Store

_MAX_BODY = 64 * 1024          # a join packet is a few hundred bytes; cap hard against abuse
_SEP = "\x1f"                  # unit separator — safe delimiter inside the signed invite payload
DEFAULT_INVITE_TTL = 7 * 24 * 3600   # a shared link expires in a week unless the custodian sets otherwise
MAX_INVITE_TTL = 30 * 24 * 3600
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")   # the room's `X-Mnem-Machine`: sha256 hex, nothing else is kept
_COLD_CACHE = {"Cache-Control": "public, max-age=300"}   # the invite-less gate page is static + edge-cacheable
_MAX_MR_ASK_BODY = 4 * 1024      # five short fields: nothing in a machine-requests ask needs more
_MAX_ASK_BODY = 64 * 1024      # 200 addresses of at most 128 characters, pretty-printed, and framing
_MAX_RESTORE_BODY = 2 * 1024   # a restore request is five short strings
_MAX_LOOKUP_BODY = 4 * 1024    # an invite lookup is one token
_MAX_PREVIEW_BODY = 16 * 1024  # a joiner preview is at most MAX_PREVIEW_GRANTS short rows
_NO_STORE = {"Cache-Control": "private, no-store"}
RESTORE_COOLDOWN = 15 * 60     # one OPEN restore per address for this long (bounds request-book flooding)


#: what the custodian may tell a waiting joiner (design seat-answer-resend.md section 8)
SEAT_PROGRESS_STATES = ("approved", "delayed", "resending")


def _who(request: dict) -> str:
    """The address a join is from, by the chain's address KEY (so one key written two ways is one), as a file name."""
    import hashlib

    from mnem_core.directory_machine import address_key
    return hashlib.sha256(address_key(request.get("address")).encode()).hexdigest()


def _iso(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _public_base(request: Request) -> str:
    """The externally-reachable base URL. Cloud Run (and any TLS-terminating proxy) hands the app an
    `http://` `base_url` even though the public origin is `https://` — honor `X-Forwarded-Proto`, and
    otherwise upgrade a non-local `http` origin to `https` so minted invite links aren't broken (a joiner
    POSTing to `http://…` would hit a redirect urllib won't follow)."""
    base = str(request.base_url).rstrip("/")
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if proto == "http":
        # a proxy that says so serves plain http (an arann archive's network door on a local network, which
        # has no TLS); a TLS-terminating proxy says https, and Cloud Run's front end sets it itself
        return base
    if base.startswith("http://") and (proto == "https"
                                       or ("localhost" not in base and "127.0.0.1" not in base)):
        base = "https://" + base[len("http://"):]
    return base


def mint_invite(secret: str, deployment: str, *, ttl_seconds: int, now: int, jti: str) -> str:
    """A stateless, URL-safe invite: base64url(`{deployment}{jti}{exp}` + HMAC-SHA256). Carries its own
    expiry; verifiable with no storage lookup (the DDoS-cheap property)."""
    payload = _SEP.join((deployment, jti, str(now + ttl_seconds)))
    sig = hmac.new(secret.encode(), payload.encode(), sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}{_SEP}{sig}".encode()).decode().rstrip("=")


def invite_id_of(token: str) -> Optional[str]:
    """The invite's id (`jti`) from a token ALREADY verified by `verify_invite`, else None. The id is random
    and carries nothing personal; it is how the custodian's sealed prefill is matched to a join."""
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        _dep, jti, _exp, _sig = raw.split(_SEP)
        return jti or None
    except Exception:  # noqa: BLE001
        return None


def verify_invite(secret: str, token: str, deployment: str, *, now: int) -> tuple[bool, str]:
    """(ok, reason). Constant-time HMAC compare, then deployment + expiry. Pure — no I/O."""
    if not secret or not token:
        return (False, "invite required")
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        dep, jti, exp_s, sig = raw.split(_SEP)
    except Exception:  # noqa: BLE001 — malformed token is a denial, not a 500
        return (False, "malformed invite")
    expect = hmac.new(secret.encode(), _SEP.join((dep, jti, exp_s)).encode(), sha256).hexdigest()
    if not hmac.compare_digest(sig, expect):
        return (False, "invalid invite")
    if dep != deployment:
        return (False, "invite is for a different archive")
    if int(exp_s) < now:
        return (False, "invite expired")
    return (True, "ok")


def join_skill_markdown(base: str, deployment: str, info: dict, invite: str) -> str:
    """The SELF-CONTAINED join skill — served ONLY for a valid invite. Everything a fresh operator (or
    their agent) needs from just this URL: no mnem repo, no cloned tooling. It mints the identity BORN
    POST-QUANTUM NATIVE (design PD1/PD2, build plan N2): the account words sign, and a SEPARATE 24-word PQ seed
    gives the whole encryption identity (the X25519 `enc_key` and the ML-KEM-1024 key) under the frozen PQ-seed
    salt and infos (`mnem_core.pq_seed`, vector `contracts/pq-seed-identity-v1.json`; this inline copy is checked
    against it by the intake tests). The join keys carry the born-native marker (`pq_native: {since}`). The
    backup gate (PD6) comes BEFORE anything is sent: step 3 deposits only after the person confirms an
    off-machine copy of both phrases. Packet 1 is a join_request 1.2.0: it carries the PQ-seed hybrid entry and
    its self-signature covers the hash of the 1,600-byte key (`content.joinpackets.join_claim_msg_v2`), plus the
    principal claim (`content.principal`: `mnem-principal:…`). Depends only on `substrate-interface` +
    `cryptography` (with ML-KEM: 50, as the archive's own code pins). The invite is woven into the deposit URL so
    the actionable step inherits the link's expiry."""
    genesis = info.get("genesis", "")
    ss58 = info.get("ss58_format", 42)
    return f'''# Join **{deployment}** as an operator

You followed an **invite link** to the public **intake** for the `{deployment}` archive. Joining is a
two-step handshake: you deposit a self-signed **Packet 1** here → the custodian reviews and **admits**
you → you register with the keyring they seal back. This page is self-contained: Python + two libraries,
**no repository to clone**. Your invite link expires — finish while it's valid, or ask for a fresh one.

- **intake base URL:** `{base}`
- **chain genesis:** `{genesis}`  ← verify this is the chain you mean to join *before* you commit keys to it
- **ss58 format:** `{ss58}`

Nothing can join without the custodian admitting you here; the intake is **keyless** — it stores your
packet and relays the verdict, it signs and decides nothing.

## 1 — Install
```
pip install substrate-interface "cryptography>=50"
```

## 2 — Mint your identity (nothing is sent yet)
Run this. It mints **two separate phrases**: your **account words** (your sr25519 signing key) and your
**PQ seed** (24 words that give your whole post-quantum encryption identity: your X25519 `enc_key` and your
ML-KEM-1024 key). It saves them in two files in your key vault and sends nothing.
```python
import json, os, re, time
from substrateinterface import Keypair
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM1024PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

FULL_NAME = "Your Name"                                   # ← how you'll appear to the custodian
PQ_LABEL = "hkdf-sha256(pq-seed)/mnem-pq-enc-hybrid/v1"   # the PQ-seed derivation (fixed for good)

mnemonic = Keypair.generate_mnemonic(words={MNEMONIC_WORDS})   # ACCOUNT words: they sign
pq_words = Keypair.generate_mnemonic(words=24)            # the SEPARATE PQ seed: it encrypts
kp = Keypair.create_from_mnemonic(mnemonic, ss58_format={ss58})
pq_kp = Keypair.create_from_mnemonic(pq_words)
if bytes(pq_kp.public_key) == bytes(kp.public_key):      # never the account's own seed
    raise SystemExit("the PQ seed came out equal to the account seed; run this again")
seed = pq_kp.seed_hex
pq_secret = bytes.fromhex(seed[2:] if seed.startswith("0x") else seed) if isinstance(seed, str) else bytes(seed)

def pq_key(info, length):                                 # HKDF-SHA256 over the PQ seed's mini secret
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=b"mnem/pq-seed", info=info).derive(pq_secret)

enc = X25519PrivateKey.from_private_bytes(pq_key(b"mnem/pq-seed/enc-x25519/v1", 32))
mlkem = MLKEM1024PrivateKey.from_seed_bytes(pq_key(b"mnem/pq-seed/enc-mlkem1024/v1", 64))
enc_priv = enc.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption()).hex()
enc_pub = enc.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
entry = {{"scheme": "x25519+ml-kem-1024", "key": enc_pub + mlkem.public_key().public_bytes_raw().hex(),
         "derivation": PQ_LABEL}}                         # your PUBLIC hybrid key (X25519 || ML-KEM-1024)
del pq_secret, mlkem

# Your key VAULT — the SINGLE local key home ($MNEM_VAULT, default ~/mnem), structured by WHO the key is
# for: `joiner/<your-name>`. A path UNIQUE to you, so creating another operator on this machine never
# OVERWRITES these keys; an existing file is never overwritten.
NAME_SLUG = re.sub(r"-{{2,}}", "-", re.sub(r"[^a-z0-9]+", "-", FULL_NAME.lower())).strip("-") or "joiner"
VAULT_ROOT = os.path.abspath(os.path.expanduser(os.environ.get("MNEM_VAULT") or "~/mnem"))
VAULT = os.path.join(VAULT_ROOT, "joiner", NAME_SLUG)
os.makedirs(VAULT, exist_ok=True)

def save(name, record):                                   # 0600, never over an existing file
    fd = os.open(os.path.join(VAULT, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(record, f, indent=2)

minted_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
save("join-keys.json", {{"sr25519_mnemonic": mnemonic, "sr25519_address": kp.ss58_address,
                        "enc_public_hex": enc_pub, "enc_private_hex": enc_priv, "enc_derivation": PQ_LABEL,
                        "pq_native": {{"since": minted_at}}}})     # born post-quantum native
save("pq-words.json", {{"pq_mnemonic": pq_words, "for_address": kp.ss58_address, "derivation": PQ_LABEL}})
save("join-public.json", {{"address": kp.ss58_address, "enc_key": enc_pub, "enc_keys": [entry]}})  # public
print("vault dir:", VAULT)
print("These 24 words are the only key to this identity's protected books from today, and to its signature. If "
      "you lose them, nothing can recover them: you could not open those books. You would need a new identity. "
      "Back up BOTH files off this machine now: join-keys.json (your account words) and pq-words.json (your "
      "PQ seed). Nothing is sent until you confirm that in step 3.")
```

## 3 — Confirm your backup, then deposit Packet 1
Run this only after **both** `join-keys.json` and `pq-words.json` are copied somewhere off this machine.
It signs Packet 1 (the signature covers your whole hybrid key) and deposits it, carrying your invite.
```python
import hashlib, json, os, time, urllib.request
from substrateinterface import Keypair

INTAKE, DEPLOYMENT = "{base}", "{deployment}"
INVITE = "{invite}"                                       # from your invite link (expires)
VAULT = os.path.expanduser("PASTE_THE_VAULT_DIR_PRINTED_IN_STEP_2")   # e.g. ~/mnem/joiner/your-name
FULL_NAME = "Your Name"

answer = input("Type BACKED UP once join-keys.json AND pq-words.json are copied off this machine: ")
if answer.strip().upper() != "BACKED UP":
    raise SystemExit("not deposited: back up both phrases off this machine first, then run this again")
keys = json.load(open(os.path.join(VAULT, "join-keys.json")))
pub = json.load(open(os.path.join(VAULT, "join-public.json")))
kp = Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format={ss58})
addr, enc_pub, entry = kp.ss58_address, keys["enc_public_hex"], pub["enc_keys"][0]
if addr != pub["address"] or entry["key"][:64] != enc_pub:
    raise SystemExit("join-public.json is not this identity's; re-run step 2 in a fresh vault dir")
created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

# the TWO claims, signed in the exact byte formats the custodian re-verifies (join_request 1.2.0):
key_hash = hashlib.sha256(bytes.fromhex(entry["key"])).hexdigest()
self_sig = kp.sign(f"mnem-join/v2:{{DEPLOYMENT}}:{{addr}}:{{enc_pub}}:{{created_at}}:{{entry['scheme']}}:"
                   f"{{entry['derivation']}}:{{key_hash}}".encode()).hex()
principal_sig = kp.sign(f"mnem-principal:{{addr}}".encode()).hex()

packet = {{"address": addr, "enc_key": enc_pub, "enc_keys": [entry], "created_at": created_at,
          "self_signature": self_sig, "principal_signature": principal_sig,
          "profile": {{"full_name": FULL_NAME}}}}
req = urllib.request.Request(f"{{INTAKE}}/join/{{DEPLOYMENT}}?invite={{INVITE}}",
                             data=json.dumps(packet).encode(),
                             headers={{"content-type": "application/json"}}, method="POST")
receipt = json.load(urllib.request.urlopen(req))
json.dump(receipt, open(os.path.join(VAULT, "join-receipt.json"), "w"), indent=2)
print("deposited:", receipt)          # {{"uuid": ..., "poll_token": ..., "status": "pending"}}
```

## 4 — Poll for the custodian's verdict (no invite needed — you hold the poll token)
```python
import json, os, urllib.request
VAULT = os.path.expanduser("PASTE_THE_VAULT_DIR_PRINTED_IN_STEP_2")   # e.g. ~/mnem/joiner/your-name
r = json.load(open(os.path.join(VAULT, "join-receipt.json")))
url = f"{base}/join/{deployment}/{{r['uuid']}}?token={{r['poll_token']}}"
print(json.load(urllib.request.urlopen(url)))     # status: pending | admitted | rejected (+ response)
```

## 5 — Once admitted
The poll `response` carries your **sealed keyring** (per-book keys, each sealed to your post-quantum
hybrid key — safe in transit). Every entry must carry `"scheme": "x25519+ml-kem-1024/v2"`: refuse one that
does not, and ask the custodian to re-seal it. Unseal them with the key from your **PQ words** (your X25519
private key and your ML-KEM-1024 seed together) and you're a seated operator: set your channel and you can
read/file in the books you were granted.
'''


def _gate_page_html(base: str, deployment: Optional[str], reason: str) -> str:
    who = f"the <b>{deployment}</b> archive" if deployment else "a mnem archive"
    return (f'<!doctype html><meta charset=utf-8><title>Join a mnem archive</title>'
            f'<style>body{{font:16px/1.6 system-ui;max-width:34rem;margin:4rem auto;padding:0 1rem;'
            f'color:#18181b}}code{{background:#f4f4f5;padding:.1em .35em;border-radius:3px}}'
            f'.muted{{color:#71717a}}</style>'
            f'<h1>Join {who}</h1>'
            f'<p>This is an <b>invite-only</b> join door. {reason.capitalize()}.</p>'
            f'<p class=muted>Ask the archive\'s custodian for a fresh invite link — it looks like '
            f'<code>{base}/join/&lt;archive&gt;?invite=…</code> and is valid for a limited time.</p>')


def _gate_page_md(base: str, deployment: Optional[str], reason: str) -> str:
    who = f"the **{deployment}** archive" if deployment else "a mnem archive"
    return (f"# Join {who} — invite only\n\n{reason.capitalize()}. This join door is invite-only.\n\n"
            f"Ask the custodian for a fresh invite link (`{base}/join/<archive>?invite=…`, time-limited), "
            f"then open it to get the self-contained join instructions.\n")


def create_app(store: Store, *, custodian_token: str,
               verify: Optional[Callable[[str, bytes, str], bool]] = None,
               new_token: Callable[[], str] = lambda: secrets.token_urlsafe(24),
               invite_secret: Optional[str] = None,
               now: Callable[[], int] = lambda: int(time.time()),
               directory: Optional[dict] = None, address_kind: bool = True,
               machine_requests: bool = True, wake: Optional[Callable[[], None]] = None) -> FastAPI:
    """The intake app over an injected `store`. `custodian_token` gates `/invites` + `/pending` +
    `/respond`. `verify` (optional) is an sr25519 `verify(address, msg, sig)` spam gate. `new_token` mints
    poll tokens. `invite_secret` (optional) turns on INVITE-GATING — when set, the join skill + deposit
    require a valid unexpired invite; when None the door runs OPEN (tests/dev). `now` is the clock seam.

    `directory` maps deployment name -> its PUBLIC discovery info (`{genesis, ss58_format, …}`) — what a
    joiner's tooling readies Packet 1 from. Served at GET / and GET /info/{deployment}; secret-free.

    `wake` (optional) is called once after a new request is stored: the chain node may be asleep (content/keeper.py). It is
    waited for a moment only, and a request is stored whatever comes of it."""
    app = FastAPI(title="mnem onboarding intake")
    _ask_limit = akp.RateLimiter()
    _mr_limit = mrp.RateLimiter(mrp.RATE_LIMIT, mrp.RATE_WINDOW_SECONDS)
    _load = standalone_resolver()
    _directory = directory or {}

    def _require_custodian(authorization: Optional[str], x_custodian_token: Optional[str]) -> None:
        supplied = x_custodian_token or ((authorization or "").removeprefix("Bearer ").strip())
        if not supplied or not hmac.compare_digest(supplied, custodian_token):
            raise HTTPException(status_code=401, detail="custodian capability token required")

    async def _wake() -> None:
        if wake is not None:
            try:
                await run_in_threadpool(wake)
            except Exception as exc:  # noqa: BLE001 — the request is stored; it is answered when the chain is next up
                logging.getLogger("mnem.intake").warning("could not ask for the chain: %s", type(exc).__name__)

    def _invite_ok(deployment: str, invite: Optional[str]) -> tuple[bool, str]:
        """The O(1), I/O-free gate. When no invite_secret is configured the door is OPEN (dev/tests)."""
        if invite_secret is None:
            return (True, "open")
        return verify_invite(invite_secret, invite or "", deployment, now=now())

    def _public_base(request: Request) -> str:
        """The externally-reachable base URL. Cloud Run / App Engine terminate TLS at the edge and forward
        HTTP internally, so `request.base_url` is http:// — the invite links + skill URLs we SERVE must use
        the public scheme (`X-Forwarded-Proto`), or a joiner's POST hits an http→https redirect urllib
        won't re-POST (and a shared invite link would read as insecure http)."""
        proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
        host = request.headers.get("host") or request.url.netloc
        return f"{proto}://{host}"

    @app.get("/healthz")
    def healthz():
        from content.build_info import health_fields
        return {"ok": True, **health_fields("intake")}

    @app.get("/version")
    def version():
        """What build this intake runs (auto-update plan S1)."""
        from content.build_info import version_body
        return version_body("intake")

    @app.get("/")
    def discovery():
        """Discover which deployment(s) this inbox fronts + what Packet 1 carries. Public, read-only,
        secret-free. The actionable join flow itself is invite-gated (see `join`)."""
        return {"service": "mnem-intake",
                "deployments": {name: {**info, "deployment": name} for name, info in _directory.items()},
                "packet1": {"required": ["address", "enc_key", "created_at", "self_signature",
                                         "principal_signature"], "optional": ["profile"],
                            "deposit": "POST /join/{deployment}?invite=<token>",
                            "poll": "GET /join/{deployment}/{uuid}?token=…"},
                "restore": {"request": "POST /restore/{deployment} {address, genesis, created_at, nonce, "
                                       "signature} — signature by the address's sr25519 key over "
                                       "mnem-restore:{deployment}:{genesis}:{address}:{created_at}:{nonce}",
                            "poll": "GET /restore/{deployment}/{uuid}?token=…",
                            "open": verify is not None},
                "address_kind": {"request": "POST /address-kind/{deployment} {asker, genesis, created_at, nonce, "
                                            "addresses, signature} — signature by the asker's sr25519 key over "
                                            "mnem-address-kind:{deployment}:{genesis}:{asker}:{created_at}:{nonce}:"
                                            "{sha256 hex of the sorted, de-duplicated addresses joined by newlines}",
                                 "poll": "GET /address-kind/{deployment}/{uuid}?token=…",
                                 "open": verify is not None and address_kind},
                "machine_requests": {"request": "POST /machine-requests/{deployment} {asker, genesis, created_at, "
                                                "nonce, signature} — signature by the asker's sr25519 key over "
                                                "mnem-machine-requests:{deployment}:{genesis}:{asker}:{created_at}:{nonce}",
                                     "poll": "GET /machine-requests/{deployment}/{uuid}?token=…",
                                     "open": verify is not None and machine_requests},
                "join": {"invite_only": invite_secret is not None,
                         "open_with": "an invite link from the custodian: /join/{deployment}?invite=<token>",
                         "mint": "POST /invites/{deployment} (custodian-token gated)"}}

    @app.get("/info/{deployment}")
    def info(deployment: str):
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        return {**_directory[deployment], "deployment": deployment}

    # ---- invites: the custodian mints a short-TTL shareable link -----------------------------------
    @app.post("/invites/{deployment}")
    def mint(deployment: str, request: Request, ttl_seconds: int = Body(DEFAULT_INVITE_TTL, embed=True),
             authorization: Optional[str] = Header(None), x_custodian_token: Optional[str] = Header(None)):
        """Mint an expiring invite link for `deployment` (custodian-token gated). Returns the shareable
        URL + its expiry. Stateless — the token carries its own signed expiry; nothing is stored."""
        _require_custodian(authorization, x_custodian_token)
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        if invite_secret is None:
            raise HTTPException(status_code=501, detail="invites not configured (no INTAKE_INVITE_SECRET)")
        now_ = now()
        ttl = max(300, min(int(ttl_seconds), MAX_INVITE_TTL))
        jti = secrets.token_urlsafe(9)
        tok = mint_invite(invite_secret, deployment, ttl_seconds=ttl, now=now_, jti=jti)
        base = _public_base(request)
        # `invite_id` lets the custodian key a PREFILL (name + email, kept sealed in their own ch1 — never
        # here, never in the link) to this invite; the join that comes through it carries the same id.
        return {"invite_url": f"{base}/join/{deployment}?invite={tok}", "invite_id": jti,
                "deployment": deployment, "expires_at": _iso(now_ + ttl), "ttl_seconds": ttl}

    # ---- the joiner's preview of a pre-approved invite (A1) ------------------------------------------
    # The intake cannot open the directory book (it is keyless), so the custodian's side PUBLISHES what an invite
    # brings when it makes the invite (`invite_preview` / `create_invite`'s `joiner_preview`) and WITHDRAWS it on
    # a revoke. The joiner's Reading Room asks with the token in a POST body (never a URL), before the deposit.
    @app.put("/invites/{deployment}/{invite_id}/preview")
    async def publish_preview(deployment: str, invite_id: str, request: Request,
                              authorization: Optional[str] = Header(None),
                              x_custodian_token: Optional[str] = Header(None)):
        """Store the joiner's preview of invite `invite_id` (custodian-token gated). The body is REBUILT by
        `check_joiner_preview`: only projects (id, role), books (label, channel, access) and namespaces (path,
        seat) are kept; for an invite for one address, also that address and the name of who asked for it."""
        _require_custodian(authorization, x_custodian_token)
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        try:
            check_invite_id(invite_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="not an invite id") from None
        raw = await request.body()
        if len(raw) > _MAX_PREVIEW_BODY:
            raise HTTPException(status_code=413, detail="preview too large")
        try:
            clean = check_joiner_preview(json.loads(raw))
        except ValueError as e:                        # json.JSONDecodeError is a ValueError
            raise HTTPException(status_code=400, detail=f"invalid preview: {e}") from None
        if clean["invite_id"] != invite_id:
            raise HTTPException(status_code=400, detail="invite id mismatch (path vs body)")
        store.put_invite_preview(deployment, invite_id, clean)
        return {"ok": True, "invite_id": invite_id, "expires_at": clean["expires_at"]}

    @app.delete("/invites/{deployment}/{invite_id}/preview")
    def withdraw_preview(deployment: str, invite_id: str, authorization: Optional[str] = Header(None),
                         x_custodian_token: Optional[str] = Header(None)):
        """Withdraw an invite's preview (custodian-token gated): a revoked invite brings nothing. Idempotent."""
        _require_custodian(authorization, x_custodian_token)
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        try:
            check_invite_id(invite_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="not an invite id") from None
        store.drop_invite_preview(deployment, invite_id)
        return {"ok": True, "invite_id": invite_id}

    @app.post("/join/{deployment}/preview")
    async def lookup_preview(deployment: str, request: Request):
        """What an invite brings, for the joiner, BEFORE they deposit: `{"brings": {projects, books,
        expires_at}}`. The token rides the body (`{"invite": "<token>"}`), never the URL, so it lands in no log.
        A forged or expired token is refused like the deposit (403). A valid token whose invite is revoked
        (preview withdrawn), already used (a deposit came through it) or past its preview's expiry, or that
        brings nothing, answers `{"brings": null}`: the same answer for each, so nothing else is told."""
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        raw = await request.body()
        if len(raw) > _MAX_LOOKUP_BODY:
            raise HTTPException(status_code=413, detail="request too large")
        try:
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid JSON") from None
        token = body.get("invite") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise HTTPException(status_code=400, detail="invite is required")
        if invite_secret is None:                      # an OPEN dev door would answer for any made-up token
            raise HTTPException(status_code=501, detail="invites not configured (no INTAKE_INVITE_SECRET)")
        ok, reason = _invite_ok(deployment, token)
        if not ok:
            raise HTTPException(status_code=403, detail=f"invite required: {reason}")
        nothing = {"deployment": deployment, "brings": None}
        inv_id = invite_id_of(token)
        if not inv_id:
            return _no_store(nothing)
        try:
            check_invite_id(inv_id)
        except ValueError:
            return _no_store(nothing)
        peek = getattr(store, "invite_first_use", None)
        get = getattr(store, "get_invite_preview", None)
        if peek is None or get is None or peek(deployment, inv_id):
            return _no_store(nothing)
        try:
            p = check_joiner_preview(get(deployment, inv_id))
        except ValueError:                             # absent (None) or not a well-formed preview
            return _no_store(nothing)
        if p["invite_id"] != inv_id or p["expires_at"] <= _iso(now()):
            return _no_store(nothing)
        brings = {"projects": p["projects"], "books": p["books"], "expires_at": p["expires_at"]}
        if p.get("namespaces"):                        # departments (O17): each path and seat, only when named
            brings["namespaces"] = p["namespaces"]
        if p.get("for_address"):                       # the one address this invite is for (invite 1.5.0)
            brings["for_address"] = p["for_address"]
        if p.get("invited_by_name"):                   # who asked for it, by the directory's own name for them
            brings["invited_by_name"] = p["invited_by_name"]
        return _no_store({"deployment": deployment, "brings": brings})

    def _bound_preview(deployment: str, inv_id: Optional[str]) -> Optional[dict]:
        """The published preview of an invite FOR ONE ADDRESS, or None (none published, unreadable, or for anyone):
        then the seat alone checks it. Never raises: a storage fault must not close the door to everyone else."""
        get = getattr(store, "get_invite_preview", None)
        if get is None or not inv_id:
            return None
        try:
            check_invite_id(inv_id)
            p = check_joiner_preview(get(deployment, inv_id))
        except Exception:  # noqa: BLE001
            return None
        return p if p.get("for_address") else None

    # ---- the JOIN FRONT DOOR — invite-gated; cold surface is light + cacheable ---------------------
    @app.get("/join")
    def join_landing(request: Request, accept: Optional[str] = Header(None)):
        """No deployment/invite → the light, cacheable invite-only gate page."""
        base = _public_base(request)
        reason = "you'll need an invite link to join"
        if accept and "text/html" in accept:
            return HTMLResponse(_gate_page_html(base, None, reason), headers=_COLD_CACHE)
        return PlainTextResponse(_gate_page_md(base, None, reason), media_type="text/markdown",
                                 headers=_COLD_CACHE)

    @app.get("/join/{deployment}/skill.md")   # BEFORE /join/{deployment}/{uuid} so ".../skill.md" ≠ uuid
    def deployment_skill_md(deployment: str, request: Request, invite: Optional[str] = Query(None)):
        base = _public_base(request)
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        ok, reason = _invite_ok(deployment, invite)
        if not ok:
            return PlainTextResponse(_gate_page_md(base, deployment, reason), media_type="text/markdown",
                                     status_code=403, headers=_COLD_CACHE)
        return PlainTextResponse(join_skill_markdown(base, deployment, _directory[deployment], invite or ""),
                                 media_type="text/markdown", headers={"Cache-Control": "private, no-store"})

    @app.get("/join/{deployment}")
    def join_instructions(deployment: str, request: Request, invite: Optional[str] = Query(None),
                          accept: Optional[str] = Header(None)):
        base = _public_base(request)
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        ok, reason = _invite_ok(deployment, invite)
        if not ok:
            # COLD surface — light + edge-cacheable; a crawler/flood never reaches the skill or storage.
            if accept and "text/html" in accept:
                return HTMLResponse(_gate_page_html(base, deployment, reason), status_code=403,
                                    headers=_COLD_CACHE)
            return PlainTextResponse(_gate_page_md(base, deployment, reason), media_type="text/markdown",
                                     status_code=403, headers=_COLD_CACHE)
        md = join_skill_markdown(base, deployment, _directory[deployment], invite or "")
        if accept and "text/html" in accept:
            return HTMLResponse(f'<!doctype html><meta charset=utf-8><title>Join {deployment}</title>'
                                f'<style>body{{font:15px/1.5 system-ui;max-width:52rem;margin:2rem auto;'
                                f'padding:0 1rem}}pre{{background:#f4f4f5;padding:1rem;border-radius:6px;'
                                f'overflow-x:auto;white-space:pre-wrap}}</style>'
                                f'<p><i>Join skill for <b>{deployment}</b> — agents fetch the raw markdown '
                                f'at this URL with <code>Accept: text/markdown</code>.</i></p>'
                                f'<pre>{md.replace("<", "&lt;")}</pre>',
                                headers={"Cache-Control": "private, no-store"})
        return PlainTextResponse(md, media_type="text/markdown",
                                 headers={"Cache-Control": "private, no-store"})

    @app.post("/join/{deployment}")
    async def deposit(deployment: str, request: Request, invite: Optional[str] = Query(None),
                      x_mnem_invite: Optional[str] = Header(None), x_mnem_machine: Optional[str] = Header(None)):
        """Deposit Packet 1 — INVITE-GATED (query `?invite=` or header `X-Mnem-Invite`). The invite check
        is FIRST and I/O-free — verified from the query/header BEFORE the body is read or parsed — so an
        unauthorized flood bounces on an O(1) hash compare, never touching the body, storage, schema, or
        signature work. The RAW body is byte-capped before JSON parsing (both pre-storage)."""
        import json

        ok, reason = _invite_ok(deployment, invite or x_mnem_invite)
        if not ok:
            raise HTTPException(status_code=403, detail=f"invite required: {reason}")
        raw = await request.body()                     # read ONLY after the invite gate passes
        if len(raw) > _MAX_BODY:                        # byte cap BEFORE parse (not repr length, not post-parse)
            raise HTTPException(status_code=413, detail="packet too large")
        try:
            packet = json.loads(raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="invalid JSON") from e
        if not isinstance(packet, dict):
            raise HTTPException(status_code=400, detail="packet must be a JSON object")
        for field in ("address", "enc_key", "created_at"):
            if not packet.get(field):
                raise HTTPException(status_code=400, detail=f"{field} is required")
        if packet.get("deployment") not in (None, deployment):
            raise HTTPException(status_code=400, detail="deployment mismatch (path vs body)")
        try:
            req = build_join_request(deployment, packet["address"], packet["enc_key"],
                                     created_at=packet["created_at"],
                                     self_signature=packet.get("self_signature", ""),
                                     principal_signature=packet.get("principal_signature", ""),
                                     profile=packet.get("profile"),
                                     # join_request 1.2.0 (post-quantum build plan N2): a born-native joiner's ONE
                                     # PQ-seed hybrid entry rides through, checked for shape by the builder; its
                                     # self_signature covers the key's hash, so dropping it here would turn a valid
                                     # 1.2.0 packet into one that verifies as nothing (or, unsigned, a v1 seal)
                                     enc_keys=packet.get("enc_keys") if "enc_keys" in packet else None,
                                     status="pending")
            validate_yobj(req, strict=True, require_schema=True, load=_load)
        except (ValueError, TypeError, YObjValidationError) as e:   # TypeError: `enc_keys` that is not iterable
            raise HTTPException(status_code=400, detail=f"invalid join_request: {e}") from e
        if verify is not None and not verify_join_request(req, verify=verify):
            raise HTTPException(status_code=400, detail="signature does not verify")
        # AN INVITE FOR ONE ADDRESS (invite 1.5.0): another address is turned away here, before anything is kept, when
        # the custodian's side has published the preview. Not the control: the seat checks it again, always.
        if invite_secret is not None:
            bound = _bound_preview(deployment, invite_id_of(invite or x_mnem_invite or ""))
            if bound is not None and address_refusal(bound, req["address"]):
                raise HTTPException(status_code=403, detail="this invite is for another address: open it with the "
                                                            "identity it was made for, or ask for one for this address")
        used = invite or x_mnem_invite
        inv_id = invite_id_of(used) if invite_secret is not None and used else None
        put_ref = getattr(store, "put_invite_ref", None)
        # Remember WHICH invite this join came through (its random id, beside the packet — never inside it), so the
        # custodian's seat can apply what they keyed to that invite. Written BEFORE the packet: were it lost, a join through
        # an invite for one address would look like a plain one. Absent on an open dev door; an ACCEPTED seat keeps its own.
        if inv_id and put_ref is not None and (store.get_request(deployment, req["uuid"]) or {}).get("status") != "accepted":
            put_ref(deployment, req["uuid"], inv_id)
        store.put_request(deployment, req)
        kept = store.get_request(deployment, req["uuid"]) or req
        if kept.get("status") == "accepted":
            # an ACCEPTED seat is final: the re-deposit changes nothing about it (not which invite it came through,
            # not its machine fingerprint, not an invite's use or count). The joiner only gets a poll token.
            token = new_token()
            store.put_token(token, deployment, req["uuid"])
            return {"uuid": req["uuid"], "poll_token": token, "status": "accepted"}
        if put_ref is not None:
            if inv_id:
                claim = getattr(store, "claim_invite_use", None)
                if claim is not None and claim(deployment, inv_id, req["uuid"]) == req["uuid"]:
                    # the invite is used: its preview has done its job (the lookup answers null for it anyway)
                    # (one for an address is kept: it still turns other addresses away)
                    drop = getattr(store, "drop_invite_preview", None)
                    if drop is not None and _bound_preview(deployment, inv_id) is None:
                        try:
                            drop(deployment, inv_id)
                        except Exception:  # noqa: BLE001 — a preview left behind still reads null once used
                            pass
        # PR C2: the room's machine fingerprint (`X-Mnem-Machine`) and how many join requests this invite has
        # brought, kept BESIDE the packet for the custodian's card (never inside it, never in a poll answer). The
        # header is only kept when it is exactly a fingerprint (64 lowercase hex): anything else is dropped, so
        # nothing a client chooses to send is stored or echoed.
        try:        # the intake's OWN clock: `created_at` is the depositor's claim. Its own try: a storage error here must
            put_received = getattr(store, "put_received", None)    # not skip the machine or the deposit note below
            if put_received is not None:
                put_received(deployment, req["uuid"], _restore_iso(now()))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("mnem.intake").warning("could not record the receipt time for %s: %s",
                                                     req["uuid"], type(exc).__name__)
        try:        # bookkeeping only: a storage error here must not turn a stored request into a 500 for the joiner
            put_machine = getattr(store, "put_machine", None)
            if put_machine is not None and _FINGERPRINT_RE.fullmatch(x_mnem_machine or ""):
                put_machine(deployment, req["uuid"], x_mnem_machine)
            note = getattr(store, "note_invite_deposit", None)
            if invite_secret is not None and used and note is not None:
                inv_id = invite_id_of(used)
                if inv_id:
                    note(deployment, inv_id, req["uuid"])
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("mnem.intake").warning("could not record machine/deposit for %s: %s",
                                                     req["uuid"], type(exc).__name__)
        token = new_token()
        store.put_token(token, deployment, req["uuid"])
        await _wake()
        return {"uuid": req["uuid"], "poll_token": token, "status": req["status"]}

    @app.get("/join/{deployment}/{uuid}")
    def poll(deployment: str, uuid: str, token: str = Query(...)):
        """Poll a deposited packet by its poll token — no invite needed (the poll token, issued at
        deposit, scopes the joiner to their OWN packet)."""
        resolved = store.resolve_token(token)
        if resolved != (deployment, uuid):
            raise HTTPException(status_code=403, detail="invalid poll token for this packet")
        req = store.get_request(deployment, uuid)
        if req is None:
            raise HTTPException(status_code=404, detail="no such packet")
        out = {"uuid": uuid, "status": req.get("status"), "response": store.get_response(deployment, uuid)}
        # SEAT PROGRESS (SR7): ADDITIVE and absent unless set, so a room that predates it sees the old answer.
        # A state word and a time, nothing else; it is not shown once the answer is there.
        get_progress = getattr(store, "get_seat_progress", None)
        if get_progress is not None and out["response"] is None:
            prog = get_progress(deployment, uuid)
            if prog:
                out["seat"] = {"state": prog.get("state"), "since": prog.get("since")}
        return out

    @app.put("/progress/{deployment}/{uuid}")
    def put_progress(deployment: str, uuid: str, body: dict = Body(...),
                     authorization: Optional[str] = Header(None), x_custodian_token: Optional[str] = Header(None)):
        """The custodian says where it is on a seat (`approved` | `delayed` | `resending`) so the joiner's room
        can say so instead of waiting in silence. Same gate as `/respond`. The body is the state word and
        nothing else (the intake stamps the time itself); a request that is not pending, or already answered,
        is refused so a late word cannot sit beside an answer."""
        _require_custodian(authorization, x_custodian_token)
        if set(body) != {"state"} or body["state"] not in SEAT_PROGRESS_STATES:
            raise HTTPException(status_code=400, detail=f"body is {{\"state\": one of {list(SEAT_PROGRESS_STATES)}}}")
        put_progress_ = getattr(store, "put_seat_progress", None)
        if put_progress_ is None:
            raise HTTPException(status_code=501, detail="this store does not keep seat progress")
        req = store.get_request(deployment, uuid)
        if req is None:
            raise HTTPException(status_code=404, detail="no such packet")
        if req.get("status") != "pending" or store.get_response(deployment, uuid) is not None:
            raise HTTPException(status_code=409, detail="this request is already answered")
        put_progress_(deployment, uuid, body["state"], _iso(now()))
        return {"ok": True, "state": body["state"]}

    @app.get("/pending/{deployment}")
    def pending(deployment: str, authorization: Optional[str] = Header(None),
                x_custodian_token: Optional[str] = Header(None)):
        """The custodian's loop pulls pending Packet 1s (capability-gated). Read-only — no decision here."""
        _require_custodian(authorization, x_custodian_token)
        pending_ = store.list_pending(deployment)
        get_ref = getattr(store, "get_invite_ref", None)
        claim = getattr(store, "claim_invite_use", None)
        get_machine = getattr(store, "get_machine", None)
        get_received = getattr(store, "get_received", None)
        count = getattr(store, "count_invite_deposits", None)
        invites = {}
        if get_ref is not None:
            for r in pending_:
                inv_id = get_ref(deployment, r.get("uuid", ""))
                if not inv_id and get_machine is not None:        # an open dev door: no invite, the fingerprint still lists
                    fp = get_machine(deployment, r.get("uuid", ""))
                    if fp:
                        invites[r["uuid"]] = {"invite_id": None, "first_use": None, "machine": fp,
                                              "machine_is_hint": True, "deposits": None}
                if inv_id:
                    first = claim(deployment, inv_id, r["uuid"]) if claim is not None else r["uuid"]
                    row = {"invite_id": inv_id, "first_use": first == r["uuid"]}
                    # PR C2: the fingerprint this request came from (None when the header was absent) and the
                    # number of join requests the invite has brought (a forwarded link shows more than one)
                    # a HINT, not proof: the header is the depositor's own claim, and a re-deposit overwrites it
                    row["machine"] = get_machine(deployment, r["uuid"]) if get_machine is not None else None
                    row["machine_is_hint"] = True
                    # when the INTAKE received it (never the packet's own `created_at`): what a lane may order by
                    row["received_at"] = get_received(deployment, r["uuid"]) if get_received is not None else None
                    row["deposits"] = count(deployment, inv_id) if count is not None else None
                    invites[r["uuid"]] = row
        # `invites`: request uuid → {invite_id, first_use}, BESIDE the packets (a packet is a strict yObj; this
        # is the intake's own bookkeeping). `first_use: false` means the link was used before by someone else —
        # a forwarded or shared link; the console shows it, and the seat applies a prefill only once.
        return {"pending": pending_, "invites": invites}

    @app.get("/declined/{deployment}/{uuid}")
    def declined(deployment: str, uuid: str, authorization: Optional[str] = Header(None),
                 x_custodian_token: Optional[str] = Header(None)):
        """How many times the custodian DECLINED a join from the address behind this request (`declines`), through whatever link
        it came, and how this request stands: `status`, `seating` (a person is admitting it this moment) and the `invite_id` it came
        through. A new deposit starts the request over and would hide a decline; the
        automatic lane asks here before it lets anybody in."""
        _require_custodian(authorization, x_custodian_token)
        req = store.get_request(deployment, uuid)
        if req is None:
            raise HTTPException(status_code=404, detail="no such packet")
        return {"declines": store.declines(deployment, _who(req)), "status": req.get("status"),
                "seating": store.get_seat_progress(deployment, uuid) is not None, "invite_id": store.get_invite_ref(deployment, uuid)}

    @app.get("/declines/{deployment}")
    def declines(deployment: str, address: str = Query(...), authorization: Optional[str] = Header(None),
                 x_custodian_token: Optional[str] = Header(None)):
        """How many times the custodian declined a join from `address`. The console reads it as the custodian approves an invite
        and keeps it with the approval: any decline after that makes the count higher, whatever a clock says."""
        _require_custodian(authorization, x_custodian_token)
        try:
            who = _who({"address": address})
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="not an address") from e
        return {"declines": store.declines(deployment, who)}

    # The automatic lane's own notes: what it gave and has not settled. Kept HERE, beside the declines, because the service that
    # runs the lane has no disk of its own that lasts. Coordinates and ids only, never a key.
    def _lane_key(key: str) -> str:
        if not re.fullmatch(r"(given|making|book)(~[A-Za-z0-9_-]{1,128}){1,2}", key):
            raise HTTPException(status_code=400, detail="not a note of the lane")
        return key

    @app.get("/lane/{deployment}")
    def lane_notes(deployment: str, authorization: Optional[str] = Header(None), x_custodian_token: Optional[str] = Header(None)):
        _require_custodian(authorization, x_custodian_token)
        return {"notes": store.lane_notes(deployment)}

    @app.put("/lane/{deployment}/{key}")
    def put_lane_note(deployment: str, key: str, note: dict = Body(...), authorization: Optional[str] = Header(None),
                      x_custodian_token: Optional[str] = Header(None)):
        _require_custodian(authorization, x_custodian_token)
        if len(json.dumps(note)) > 1000:
            raise HTTPException(status_code=413, detail="a note is a few words")
        store.put_lane_note(deployment, _lane_key(key), note)
        return {"ok": True}

    @app.delete("/lane/{deployment}/{key}")
    def drop_lane_note(deployment: str, key: str, authorization: Optional[str] = Header(None),
                       x_custodian_token: Optional[str] = Header(None)):
        _require_custodian(authorization, x_custodian_token)
        store.drop_lane_note(deployment, _lane_key(key))
        return {"ok": True}

    @app.post("/respond/{deployment}")
    def respond(deployment: str, response: dict = Body(...), if_declines: Optional[int] = Query(None),
                authorization: Optional[str] = Header(None),
                x_custodian_token: Optional[str] = Header(None)):
        """The custodian's loop posts the join_response (capability-gated). Schema-gated; storing it
        advances the paired request's status so the joiner's next poll sees the verdict. `if_declines` (the automatic
        lane's: how many declines the approval saw) stores nothing and answers 409 when the count is another one by now.
        A decline marks first and then looks for an `accepted` answer; the lane answers first and then looks for the mark
        (`declined` in what it gets back): whichever way the two cross, one of them sees the other and says so."""
        _require_custodian(authorization, x_custodian_token)
        if response.get("deployment") not in (None, deployment):
            raise HTTPException(status_code=400, detail="deployment mismatch (path vs body)")
        try:
            validate_yobj(response, strict=True, require_schema=True, load=_load)
        except (ValueError, YObjValidationError) as e:
            raise HTTPException(status_code=400, detail=f"invalid join_response: {e}") from e
        req = store.get_request(deployment, response["request_uuid"])

        def was_declined() -> bool:
            return req is None or store.declines(deployment, _who(req)) != if_declines      # in doubt: declined
        if if_declines is not None and was_declined():
            raise HTTPException(status_code=409, detail="the custodian declined this join")
        if response.get("status") == "rejected" and req is not None and hasattr(store, "note_declined"):
            store.note_declined(deployment, _who(req))     # BEFORE the answer: one that cannot be kept is an error
            if (store.get_response(deployment, response["request_uuid"]) or {}).get("status") == "accepted":
                raise HTTPException(status_code=409, detail="they were already let in, so this join can't be declined any "
                                                            "more; end their access instead (revoke_access)")
        store.put_response(deployment, response)
        if if_declines is not None:
            return {"ok": True, "request_uuid": response.get("request_uuid"), "status": response.get("status"),
                    "declined": was_declined()}
        return {"ok": True, "request_uuid": response.get("request_uuid"), "status": response.get("status")}

    # ---- the RESTORE lane (docs/intake-restore-lane-plan.md) ---------------------------------------
    # An operator who kept only their words asks for their keyring back. No invite (they have none): the
    # gate is their own signature, checked here after the cheap checks, and re-checked by the custodian.
    # Every request that passes gets the same answer — the intake knows nothing about membership.
    @app.post("/restore/{deployment}")
    async def restore(deployment: str, request: Request):
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        genesis = str(_directory[deployment].get("genesis") or "")
        if verify is None or not genesis:
            # CLOSED, never open: without a verifier anyone could file a restore for any address
            raise HTTPException(status_code=501, detail="restore is not available on this inbox")
        raw = await request.body()
        if len(raw) > _MAX_RESTORE_BODY:
            raise HTTPException(status_code=413, detail="request too large")
        try:
            packet = json.loads(raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="invalid JSON") from e
        now_ = now()
        try:
            req = build_restore_request(deployment, packet, received_at=_restore_iso(now_))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"invalid restore request: {e}") from e
        if req["genesis"].lower() != genesis.lower():
            raise HTTPException(status_code=400, detail="genesis is not this archive's chain")
        late = restore_window_refusal(req["created_at"], now=now_)
        if late:
            raise HTTPException(status_code=400, detail=late)
        if not verify_restore_request(req, verify=verify):
            raise HTTPException(status_code=400, detail="signature does not verify")
        open_ = store.latest_restore(deployment, req["address"])
        if (open_ and open_.get("status") == "pending"
                and now_ - (_parse_ts(open_.get("received_at", "")) or 0) < RESTORE_COOLDOWN):
            raise HTTPException(status_code=429, detail="a restore for this address is already open — poll it")
        if not store.claim_nonce(deployment, req["address"], req["nonce"]):
            raise HTTPException(status_code=409, detail="this request was already used — sign a fresh one")
        store.put_restore(deployment, req)
        token = new_token()
        store.put_token(token, deployment, f"restore:{req['uuid']}")
        await _wake()
        return {"uuid": req["uuid"], "poll_token": token, "status": req["status"]}

    @app.get("/restore/{deployment}/{uuid}")
    def restore_poll(deployment: str, uuid: str, token: str = Query(...)):
        """The requester's poll — the poll token minted at deposit scopes them to their OWN restore. A join's
        poll token never reads a restore, nor the reverse (tokens are stored namespaced)."""
        if store.resolve_token(token) != (deployment, f"restore:{uuid}"):
            raise HTTPException(status_code=403, detail="invalid poll token for this restore")
        req = store.get_restore(deployment, uuid)
        if req is None:
            raise HTTPException(status_code=404, detail="no such restore")
        return {"uuid": uuid, "status": req.get("status"),
                "response": store.get_restore_response(deployment, uuid)}

    @app.get("/restores/pending/{deployment}")
    def restores_pending(deployment: str, authorization: Optional[str] = Header(None),
                         x_custodian_token: Optional[str] = Header(None)):
        """The custodian's processor pulls pending restores (capability-gated). It re-verifies each one."""
        _require_custodian(authorization, x_custodian_token)
        return {"pending": store.list_pending_restores(deployment)}

    @app.post("/restores/respond/{deployment}")
    def restores_respond(deployment: str, response: dict = Body(...),
                         authorization: Optional[str] = Header(None),
                         x_custodian_token: Optional[str] = Header(None)):
        """The custodian posts the re-issued Packet 2 (a join_response, accepted or rejected) for a restore
        this inbox holds. Schema-gated; storing it settles the restore so the requester's poll sees it."""
        _require_custodian(authorization, x_custodian_token)
        if response.get("deployment") not in (None, deployment):
            raise HTTPException(status_code=400, detail="deployment mismatch (path vs body)")
        if response.get("status") not in ("accepted", "rejected"):
            raise HTTPException(status_code=400, detail="a restore answer is accepted or rejected")
        if store.get_restore(deployment, str(response.get("request_uuid") or "")) is None:
            raise HTTPException(status_code=404, detail="no such restore")
        try:
            validate_yobj(response, strict=True, require_schema=True, load=_load)
        except (ValueError, YObjValidationError) as e:
            raise HTTPException(status_code=400, detail=f"invalid join_response: {e}") from e
        store.put_restore_response(deployment, response)
        return {"ok": True, "request_uuid": response.get("request_uuid"), "status": response.get("status")}

    # ---- the ADDRESS-KIND lane (docs/directory.md, "Asking from outside the custodian") --------------
    # A seated address asks what a few addresses ARE. The intake only takes the signed ask, checks the cheap things
    # and hands back a poll token: the answer comes from the custodian's loop, which holds the directory. This route
    # never answers from anything but that: closed (501, a JSON body) when there is no verifier or the lane is off.
    def _ask_closed():
        from fastapi.responses import JSONResponse  # noqa: PLC0415
        return JSONResponse({"status": "unavailable", "reason": akp.REFUSALS["unavailable"]}, status_code=501,
                            headers=_NO_STORE)

    @app.post("/address-kind/{deployment}")
    async def address_kind_ask(deployment: str, request: Request):
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        genesis = str(_directory[deployment].get("genesis") or "")
        if verify is None or not genesis or not address_kind:
            return _ask_closed()
        raw = await request.body()
        if len(raw) > _MAX_ASK_BODY:
            raise HTTPException(status_code=413, detail="request too large")
        try:
            packet = json.loads(raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="invalid JSON") from e
        now_ = now()
        try:
            req = akp.build_request(deployment, packet, received_at=_restore_iso(now_))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"invalid ask: {e}") from e
        if req["genesis"].lower() != genesis.lower():
            raise HTTPException(status_code=400, detail="genesis is not this archive's chain")
        late = akp.window_refusal(req["created_at"], now=now_)
        if late:
            raise HTTPException(status_code=400, detail=late)
        if not akp.verify_request(req, verify=verify):
            raise HTTPException(status_code=400, detail="signature does not verify")
        if not _ask_limit.allow(req["asker"], now_):
            raise HTTPException(status_code=429, detail=akp.REFUSALS["rate_limited"])
        if not store.claim_nonce(deployment, req["asker"], f"ak-{req['nonce']}"):
            raise HTTPException(status_code=409, detail="this ask was already used — sign a fresh one")
        store.put_ask(deployment, req)
        token = new_token()
        store.put_token(token, deployment, f"ask:{req['uuid']}")
        await _wake()
        return _no_store({"uuid": req["uuid"], "poll_token": token, "status": req["status"]})

    @app.get("/address-kind/{deployment}/{uuid}")
    def address_kind_poll(deployment: str, uuid: str, token: str = Query(...)):
        """The asker's poll: the token minted at the ask scopes it to its OWN ask (a join's or a restore's token
        never reads an ask, nor the reverse)."""
        if store.resolve_token(token) != (deployment, f"ask:{uuid}"):
            raise HTTPException(status_code=403, detail="invalid poll token for this ask")
        req = store.get_ask(deployment, uuid)
        if req is None or req.get("kind", akp.ADDRESS_KIND_REQUEST_KIND) != akp.ADDRESS_KIND_REQUEST_KIND:
            raise HTTPException(status_code=404, detail="no such ask")
        ans = store.get_ask_answer(deployment, uuid) or {}
        body = {"uuid": uuid, "status": req.get("status")}
        for k in ("results", "reason", "reason_code"):
            if k in ans:
                body[k] = ans[k]
        return _no_store(body)

    @app.get("/address-kinds/pending/{deployment}")
    def address_kind_pending(deployment: str, authorization: Optional[str] = Header(None),
                             x_custodian_token: Optional[str] = Header(None)):
        """The custodian's loop pulls pending asks (capability-gated). It re-verifies each one."""
        _require_custodian(authorization, x_custodian_token)
        return {"pending": [r for r in store.list_pending_asks(deployment)
                            if r.get("kind", akp.ADDRESS_KIND_REQUEST_KIND) == akp.ADDRESS_KIND_REQUEST_KIND]}

    @app.post("/address-kinds/respond/{deployment}")
    def address_kind_respond(deployment: str, answer: dict = Body(...),
                             authorization: Optional[str] = Header(None),
                             x_custodian_token: Optional[str] = Header(None)):
        """The custodian posts the answer (or a refusal) for an ask this inbox holds."""
        _require_custodian(authorization, x_custodian_token)
        if answer.get("deployment") not in (None, deployment):
            raise HTTPException(status_code=400, detail="deployment mismatch (path vs body)")
        if answer.get("status") not in ("answered", "refused"):
            raise HTTPException(status_code=400, detail="an answer is answered or refused")
        asked = store.get_ask(deployment, str(answer.get("uuid") or ""))
        if asked is None or asked.get("kind", akp.ADDRESS_KIND_REQUEST_KIND) != akp.ADDRESS_KIND_REQUEST_KIND:
            raise HTTPException(status_code=404, detail="no such ask")
        if answer["status"] == "answered":
            body = akp.build_answer(answer["uuid"], deployment, results=answer.get("results"),
                                    created_at=str(answer.get("created_at") or ""))
        else:
            body = akp.build_answer(answer["uuid"], deployment, refusal=str(answer.get("reason_code") or ""),
                                    created_at=str(answer.get("created_at") or ""))
        store.put_ask_answer(deployment, body)       # kind + status of each address, and slug + nickname for an active person or machine (build_answer)
        return {"ok": True, "uuid": body["uuid"], "status": body["status"]}

    # ---- the MACHINE-REQUESTS lane (docs/design/admit-this-address.md §3) ---------------------------
    # A seated person's interactive machine asks which machines are waiting to join as that person. Same shape as the
    # address-kind lane above, with its own nonce prefix, its own limiter (12 a minute) and its own kill switch. The
    # intake only takes the signed ask and relays the custodian's SIGNED, SEALED answer as an opaque envelope: it
    # never opens it, and nothing else leaves through the respond route (`mrp.build_answer`).
    def _mr_closed():
        from fastapi.responses import JSONResponse  # noqa: PLC0415
        return JSONResponse({"status": "unavailable", "reason": mrp.REFUSALS["unavailable"]}, status_code=501,
                            headers=_NO_STORE)

    def _is_mr(req: Optional[dict]) -> bool:
        return req is not None and req.get("kind") == mrp.MACHINE_REQUEST_KIND

    @app.post("/machine-requests/{deployment}")
    async def machine_requests_ask(deployment: str, request: Request):
        if deployment not in _directory:
            raise HTTPException(status_code=404, detail=f"this inbox does not front {deployment!r}")
        genesis = str(_directory[deployment].get("genesis") or "")
        if verify is None or not genesis or not machine_requests:
            return _mr_closed()
        raw = await request.body()
        if len(raw) > _MAX_MR_ASK_BODY:
            raise HTTPException(status_code=413, detail="request too large")
        try:
            packet = json.loads(raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="invalid JSON") from e
        now_ = now()
        try:
            req = mrp.build_request(deployment, packet, received_at=_restore_iso(now_))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"invalid ask: {e}") from e
        if req["genesis"].lower() != genesis.lower():
            raise HTTPException(status_code=400, detail="genesis is not this archive's chain")
        late = mrp.window_refusal(req["created_at"], now=now_)
        if late:
            raise HTTPException(status_code=400, detail=late)
        if not mrp.verify_request(req, verify=verify):
            raise HTTPException(status_code=400, detail="signature does not verify")
        if not store.claim_nonce(deployment, req["asker"], f"{mrp.NONCE_PREFIX}{req['nonce']}"):
            raise HTTPException(status_code=409, detail="this ask was already used — sign a fresh one")
        # counted AFTER the nonce claim (a replay does not use up one of the 12 a minute) and on ONE key per address
        # whatever its spelling (0x hex and ss58 of the same key are one asker)
        if not _mr_limit.allow(mrp.asker_key(req["asker"]), now_):
            raise HTTPException(status_code=429, detail=mrp.REFUSALS["rate_limited"])
        # NOTE: this handler is sync from the check below to `put_ask` on purpose: nothing awaits between them, so
        # one instance never overshoots the cap. Separate instances (Cloud Run scales out) each check on their own
        # listing, so the cap can be exceeded by about one ask per extra instance. Do not add an `await` here.
        # bounded. Fresh keys cost a sender nothing, so (1) ONE open ask per key: a new ask supersedes that key's
        # previous unanswered one, and (2) past the ceiling a NEW asker is REFUSED (503, try later): the asks already
        # waiting are kept, never evicted by a flood of newer ones (the person's decision, 2026-12-13). A key that
        # already has an unanswered ask only replaces it, so it never needs room. Only this lane's asks count: the
        # address-kind lane's asks share the store, not the cap.
        key_ = mrp.asker_key(req["asker"])
        try:
            had = store.get_ask(deployment, store.peek_open_ask(deployment, key_) or "")
        except Exception:  # noqa: BLE001 — cannot tell: treat as a new asker, so the cap still holds
            had = None
        replaces = _is_mr(had) and had.get("status") == "pending"
        if not replaces and store.count_asks(deployment) >= mrp.MAX_PENDING_ASKS:    # a cheap upper bound
            if len([r for r in store.list_pending_asks(deployment) if _is_mr(r)]) >= mrp.MAX_PENDING_ASKS:
                raise HTTPException(status_code=503, detail=mrp.INBOX_FULL, headers={"Retry-After": "300"})
        try:
            prev = store.swap_open_ask(deployment, key_, req["uuid"])
            before = store.get_ask(deployment, prev) if prev and prev != req["uuid"] else None
            if _is_mr(before) and before.get("status") == "pending":     # an answered ask stays for its poll
                store.drop_ask(deployment, prev)
        except Exception as exc:  # noqa: BLE001 — the cap bounds the pile if the supersede failed
            logging.getLogger("mnem.intake").warning("could not supersede the previous ask: %s", type(exc).__name__)
        store.put_ask(deployment, req)
        token = new_token()
        store.put_token(token, deployment, f"ask:{req['uuid']}")
        await _wake()
        return _no_store({"uuid": req["uuid"], "poll_token": token, "status": req["status"]})

    @app.get("/machine-requests/pending/{deployment}")
    def machine_requests_pending(deployment: str, authorization: Optional[str] = Header(None),
                                 x_custodian_token: Optional[str] = Header(None)):
        """The custodian's loop pulls pending machine asks (capability-gated). It re-verifies each one."""
        _require_custodian(authorization, x_custodian_token)
        return {"pending": [r for r in store.list_pending_asks(deployment) if _is_mr(r)]}

    @app.post("/machine-requests/respond/{deployment}")
    def machine_requests_respond(deployment: str, answer: dict = Body(...),
                                 authorization: Optional[str] = Header(None),
                                 x_custodian_token: Optional[str] = Header(None)):
        """The custodian posts the signed, sealed answer (or a fixed-code refusal) for an ask this inbox holds."""
        _require_custodian(authorization, x_custodian_token)
        if answer.get("deployment") not in (None, deployment):
            raise HTTPException(status_code=400, detail="deployment mismatch (path vs body)")
        if answer.get("status") not in mrp.STATUSES:
            raise HTTPException(status_code=400, detail="an answer is answered or refused")
        if not _is_mr(store.get_ask(deployment, str(answer.get("uuid") or ""))):
            raise HTTPException(status_code=404, detail="no such ask")
        created = str(answer.get("created_at") or "")
        try:
            if answer["status"] == "answered":
                body = mrp.build_answer(answer["uuid"], deployment, sealed=answer.get("sealed"),
                                        signature=answer.get("signature"), signer=answer.get("signer"),
                                        created_at=created)
            else:
                body = mrp.build_answer(answer["uuid"], deployment, refusal=str(answer.get("reason_code") or ""),
                                        created_at=created)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"invalid answer: {e}") from e
        store.put_ask_answer(deployment, body)
        return {"ok": True, "uuid": body["uuid"], "status": body["status"]}

    @app.get("/machine-requests/{deployment}/{uuid}")
    def machine_requests_poll(deployment: str, uuid: str, token: str = Query(...)):
        """The asker's poll: the token minted at the ask scopes it to its OWN ask. It guards only a sealed blob."""
        if store.resolve_token(token) != (deployment, f"ask:{uuid}"):
            raise HTTPException(status_code=403, detail="invalid poll token for this ask")
        req = store.get_ask(deployment, uuid)
        if not _is_mr(req):
            raise HTTPException(status_code=404, detail="no such ask")
        ans = store.get_ask_answer(deployment, uuid) or {}
        body = {"uuid": uuid, "status": req.get("status")}
        for k in ("sealed", "signature", "signer", "created_at", "reason", "reason_code"):
            if k in ans:
                body[k] = ans[k]
        return _no_store(body)

    return app


def _no_store(body: dict):
    from fastapi.responses import JSONResponse  # noqa: PLC0415
    return JSONResponse(body, headers=_NO_STORE)


def directory_from_env(env: Mapping[str, str]) -> dict:
    """The discovery directory `live_app` serves at GET / and GET /info/{deployment}, built from env. PURE.

    `INTAKE_DEPLOYMENT` names the one deployment (unset ⇒ an empty directory). Its info carries
    `INTAKE_GENESIS` + `INTAKE_SS58_FORMAT`, and, when set, `INTAKE_RPC` (the chain RPC url) and
    `INTAKE_CODE` (a JSON `code` block: where this chain's code channels are). A malformed `INTAKE_CODE` raises
    `ValueError` here, so the service fails at boot
    instead of serving a block an installer would trust. Every value is public: no token or secret is read."""
    name = env.get("INTAKE_DEPLOYMENT")
    if not name:
        return {}
    info: dict = {"genesis": env.get("INTAKE_GENESIS", ""),
                  "ss58_format": int(env.get("INTAKE_SS58_FORMAT", "42"))}
    if env.get("INTAKE_RPC"):
        info["rpc"] = env["INTAKE_RPC"]
    raw = env.get("INTAKE_CODE")
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"INTAKE_CODE is not JSON: {e}") from None
        info["code"] = validate_code_block(parsed)
    return {name: info}


_SWITCH_OFF = ("0", "false", "off", "no")
_SWITCH_ON = ("", "1", "true", "on", "yes")


def _lane_switch(name: str) -> bool:
    """A lane's env switch, ON by default: only `0`/`false`/`off`/`no` close it. A value that is neither is a typo
    (`of`, `disable`) that would leave a public lane open while the operator thinks it is off, so it is logged."""
    v = os.environ.get(name, "").strip().lower()
    if v in _SWITCH_OFF:
        return False
    if v not in _SWITCH_ON:
        logging.getLogger("mnem.intake").warning(
            "%s=%r is not a recognised value: the lane stays OPEN. To close it set 0, false, off or no.", name, v[:20])
    return True


def wake_from_env() -> Optional[Callable[[], None]]:
    """One word to the archive's keeper, where it has one (MNEM_KEEPER_URL): the chain node may be asleep."""
    from content.keeper import KeeperClient
    keeper = KeeperClient.from_env()
    return None if keeper is None else lambda: keeper.ask("POST", "/wake", timeout=8) and None


def live_app() -> FastAPI:  # pragma: no cover — wires GCS + sr25519 from env
    """Production wiring: a GCS-backed store + sr25519 self-sig verify, custodian token + INVITE SECRET
    from env. Invite-gating is ALWAYS on in production (INTAKE_INVITE_SECRET required) — no accidental
    open door.
      INTAKE_BUCKET / INTAKE_PREFIX            deposited-packet store (or INTAKE_STORE_DIR: a local folder)
      INTAKE_CUSTODIAN_TOKEN (bearer)          gates /invites + /pending + /respond
      INTAKE_DEPLOYMENT / INTAKE_GENESIS / INTAKE_SS58_FORMAT   the discovery info (GET /)
      INTAKE_ADDRESS_KIND                      `0` closes the address-kind lane (501); default on
      INTAKE_MACHINE_REQUESTS                  `0` closes the machine-requests lane (501); DEFAULT ON (unset or empty = open; off is
                                               `0`/`false`/`off`/`no`)
      INTAKE_RPC / INTAKE_CODE                 the chain RPC + code channels, served in the same info
                                               (see `directory_from_env`)
    Invite-gating is ALWAYS on in production — the invite-signing key is DERIVED from the custodian
    token (an HMAC subkey), so no separate secret to provision; a leaked invite reveals neither the
    bearer token nor the power to mint, and rotating the token invalidates outstanding (short-lived)
    invites. Override with INTAKE_INVITE_SECRET only if you want the two keys fully separated.
    """
    from .store import FileStore, GcsStore
    token = os.environ["INTAKE_CUSTODIAN_TOKEN"]
    invite_secret = os.environ.get("INTAKE_INVITE_SECRET") or hmac.new(
        token.encode(), b"mnem-intake-invite-v1", sha256).hexdigest()
    # INTAKE_STORE_DIR: a folder on this machine (an arann archive's own intake); else the GCS bucket
    store = (FileStore(os.environ["INTAKE_STORE_DIR"], prefix=os.environ.get("INTAKE_PREFIX", "intake"))
             if os.environ.get("INTAKE_STORE_DIR") else
             GcsStore(os.environ["INTAKE_BUCKET"], prefix=os.environ.get("INTAKE_PREFIX", "intake")))
    directory = directory_from_env(os.environ)

    def _sr25519_verify(address: str, msg: bytes, sig: str) -> bool:
        from substrateinterface import Keypair  # noqa: PLC0415 — live-only
        try:
            return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
        except Exception:
            return False

    return create_app(store, custodian_token=token, verify=_sr25519_verify,
                      invite_secret=invite_secret, directory=directory,
                      # the address-kind lane's kill switch: `0` / `false` / `off` / `no` closes it (501)
                      address_kind=os.environ.get("INTAKE_ADDRESS_KIND", "").strip().lower()
                      not in ("0", "false", "off", "no"),
                      machine_requests=_lane_switch("INTAKE_MACHINE_REQUESTS"),
                      wake=wake_from_env())
