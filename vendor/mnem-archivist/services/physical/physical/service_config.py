"""The `service_config` yType — the BOOK-LOCAL, CONFIG-BEARING service record:
every service/app the deployment runs is a record in the inventory book, and **each record embeds its own
config** — endpoints, store refs, book↔channel bindings,
spool dirs — so the inventory book is the SINGLE SOURCE OF TRUTH. Read the book ⇒ know everything;
a service reads its config FROM the book at startup (``config_from_book``); the custodian's
service runner renders runner scripts FROM the record (``render_runner``) instead of hand-writing them.

Why a new book-local type (not a widened global `service`, not a same-name shadow): the published
`service` schema is FROZEN + strict (`additionalProperties: false` — put_asset's gate), and the
book-local resolver is local-FIRST BY NAME, so a local `service` inheriting `/ytypes/service/`
would resolve its parent to itself (a cycle). `service_config` therefore INHERITS the global
`service` (kind/endpoint/peer_id/status/serves_channels stay the published vocabulary) and adds the
`config` object — the cloudrun_service/agent pattern exactly. Graduating a widened global is a YIP
(yettagam-yip-submission); these records re-validate unchanged.

`capability_key` is a CUSTODY REFERENCE (a sealed yObj path / keyring slot name), never key bytes —
config in the book is readable by every book reader; secrets stay in custody.
"""
from __future__ import annotations

import re
import shlex
from typing import Any, Optional
from uuid import UUID, uuid5

from content.service import check_service_record

SERVICE_CONFIG_YTYPE = "/ytypes/service_config/"
SERVICE_CONFIG_FOLDER = "service_config"
_UUID_NAMESPACE = UUID("6f1e9b3a-4c72-4d58-9e0d-2b85c1a7f3d4")

# the embedded config vocabulary — a UNION across service kinds (an index server ignores
# stream_mirror_dir; a media server ignores spool_dir); every key optional, typed when present.
CONFIG_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "index_endpoint": {"type": "string"},    # the lookup-path index this service reads/serves
        "media_endpoint": {"type": "string"},    # the sealed-bytes gateway
        "rpc": {"type": "string"},               # the chain RPC url
        "store_ref": {"type": "string"},         # gs://bucket[/prefix] or a local store dir
        "index_db": {"type": "string"},          # the local projection path (local mode)
        "capability_key": {"type": "string"},    # CUSTODY REF (sealed yObj path / keyring slot) — never bytes
        "keyring_ref": {"type": "string"},       # custody ref for the book keyring
        "book_channels": {"type": "object"},     # {bookUUID: channel_id} bindings this service works
        "stream_mirror_dir": {"type": "string"},
        "spool_dir": {"type": "string"},
        "env": {"type": "object"},               # extra literal env (NON-secret) the runner exports
        # ---- 1.1.0: the DEPLOY SPEC — what a service
        # runs as on this tenant, applied by `deploy_service`. Typed here; the WALLS (no secret values,
        # one code source, a digest-pinned image) are `deploy_spec_refusal`, at build AND at file.
        "secrets": {                             # env name -> Secret Manager secret NAME (+ version), never a value
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {"secret": {"type": "string"}, "version": {"type": "string"}},
                "required": ["secret"],
            },
        },
        # 1.2.0: secrets mounted as FILES — absolute mount path -> Secret Manager secret NAME (+ version), the
        # `gcloud run deploy --update-secrets=/abs/path=secret:version` form. Never a value.
        "secret_files": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {"secret": {"type": "string"}, "version": {"type": "string"}},
                "required": ["secret"],
            },
        },
        "codebook": {                            # code source A: the codebook the image is built from …
            "type": "object",
            "properties": {"project_uuid": {"type": "string"}, "uuid": {"type": "string"},
                           "channel": {"type": "integer"}},
        },
        "build": {                               # … and the build recipe inside it
            "type": "object",
            "properties": {"context": {"type": "string"}, "dockerfile": {"type": "string"},
                           # 1.3.0: EXTRA source codebooks, by code-block PRODUCT -> the relative subdir of
                           # the primary checkout their head tree is placed at before the build (fix (o) D2)
                           "sources": {"type": "object", "additionalProperties": {"type": "string"}}},
        },
        "image": {"type": "string"},             # code source B: a digest-pinned `…@sha256:<64 hex>` ref
        "cloud": {
            "type": "object",
            "properties": {"platform": {"type": "string"}, "project": {"type": "string"},
                           "region": {"type": "string"}, "service_account": {"type": "string"}},
        },
        "vpc": {
            "type": "object",
            "properties": {"connector": {"type": "string"}, "egress": {"type": "string"}},
        },
        "scaling": {
            "type": "object",
            "properties": {"min": {"type": "integer"}, "max": {"type": "integer"},
                           "concurrency": {"type": "integer"}},
        },
        "resources": {
            "type": "object",
            "properties": {"cpu": {"type": "string"}, "memory": {"type": "string"},
                           "cpu_throttling": {"type": "boolean"},
                           "timeout_seconds": {"type": "integer"}},   # 1.2.0: the request timeout
        },
        "access": {
            "type": "object",
            # 1.2.0: `ingress` is Cloud Run's own value, VERBATIM (a closed vocabulary, SPEC_INGRESS_VALUES), so
            # it round-trips exactly; the observed record's tier is DERIVED from it (cloudrun_live).
            "properties": {"ingress": {"type": "string", "x:enum": ["all", "internal",
                                                                    "internal-and-cloud-load-balancing"]},
                           "public_invoker": {"type": "boolean"}},
        },
    },
}

SERVICE_CONFIG_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.0.0 -> 1.1.0 — ADDITIVE: the deploy spec inside `config` (`secrets`, `codebook`, `build`, `image`,
    # `cloud`, `vpc`, `scaling`, `resources`, `access`). The
    # top-level shape and `required` are unchanged. The bump reaches existing books because
    # `Inventory.file_service_config` now calls `ensure_service_config_type` (register-or-UPGRADE) first —
    # before 1.1.0 nothing on the write path registered this type at all, so a live book may hold no copy.
    # 1.1.0 -> 1.2.0 — ADDITIVE inside `config` (services V3 review): `secret_files` (secrets mounted as files,
    # by mount path, NAMES only), `resources.timeout_seconds`, and `access.ingress` closed to Cloud Run's own
    # values (`x:enum`), held verbatim so a spec round-trips exactly. Top-level shape and `required` unchanged;
    # `ensure_service_config_type` upgrades a book holding 1.0.0 or 1.1.0 on the write path.
    # 1.2.0 -> 1.3.0 — ADDITIVE inside `config.build`: `sources`,
    # `{product: subdir}` — a service whose build needs a SECOND repo's tree (e.g. a hosted control-plane
    # service that needs the archivist's) names that repo by its code-block PRODUCT
    # (`content.code_channels.PRODUCTS`) and the relative subdir of the primary checkout its head is placed at.
    # The codebook is resolved through the deployment_config `code` block at build time, never stored here. A
    # 1.3.0 record without `sources` is exactly a 1.2.0 one; 1.2.0 records re-validate unchanged.
    "$version": "1.3.0",
    "$role": "type-definition",
    "name": "service_config",
    "label": "Configured Service",
    "description": (
        "A service/application record CARRYING ITS OWN CONFIG — the config-in-inventory install "
        "convention: the inventory book is the single source of truth; services read their config "
        "from the book at startup and a runner script is rendered from the record. Inherits the "
        "published service vocabulary (kind/endpoint/peer_id/status/serves_channels) and adds the "
        "embedded config object. capability_key/keyring_ref are custody REFERENCES, never bytes."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/service/"],       # the global stays strict; this extends it locally
    "definition": {},
    "schema": {
        "type": "object",
        "properties": {"config": CONFIG_SCHEMA},
        "required": ["config"],
    },
}


# ---- the deploy-spec walls (1.1.0) -------------------------------------------------------------------
# A `service_config` is readable by every reader of the inventory book, so a secret VALUE in it is a
# secret published. `config.secrets` carries Secret Manager NAMES; `config.env` must carry nothing that
# looks like a credential. The shapes below are a HEURISTIC, tuned to refuse the credentials this estate
# actually handles (a 0x-hex seed or private key, a BIP-39 phrase, an API/bearer token) while passing the
# ordinary values a service is configured with — URLs (`wss://rpc.example.org`), emails, bucket names,
# regions (`asia-southeast1`), dashed uuids, JSON book lists (`[{"uuid": …}]`), filesystem paths. A false
# positive costs one move of that value into Secret Manager; a false negative publishes a key.
_HEX64_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
_MNEMONIC_WORDS = (12, 15, 18, 21, 24)
_WORD_RE = re.compile(r"^[a-z]+$")
# A bearer-token shape: >= 32 characters of ONE token alphabet, no whitespace and no URL/email/JSON
# punctuation (`:` `@` `.` `{` `"` …). base64url (`-` `_`), or standard base64 that shows its hand with a
# `+` or `=` padding — a bare `[A-Za-z0-9/]` run is a path, not a token.
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]{32,}={0,2}$")
_B64STD_RE = re.compile(r"^[A-Za-z0-9+/]{32,}={0,2}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_JWT_RE = re.compile(r"^eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*$")
# PUBLIC identifiers that happen to be long single-alphabet runs, so the token test would refuse them:
# an SS58 address (base58, a `5…` 47/48-char string on these chains), a libp2p peer id (`12D3KooW…`), and a
# CIDv0 (`Qm…`, 46 chars). They are public by construction, so they are exempt. A bare 32- or 40-hex run is
# NOT exempt: an undashed uuid and a git SHA look exactly like a 32-hex API key and a 40-hex classic token.
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_PUBLIC_ID_RES = (
    re.compile(rf"^5[{_B58}]{{46,47}}$"),          # SS58 address (prefix 42)
    re.compile(rf"^12D3KooW[{_B58}]{{44,}}$"),     # libp2p peer id (ed25519)
    re.compile(rf"^Qm[{_B58}]{{44}}$"),            # CIDv0
)
# Secret Manager's own secret-id grammar; a version is a number or the alias `latest`.
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
_SECRET_VERSION_RE = re.compile(r"^(latest|[0-9]+)$")
_SECRET_ENTRY_KEYS = frozenset({"secret", "version"})
# Cloud Run's ingress values, held VERBATIM in `config.access.ingress` (1.2.0). Mirrors CONFIG_SCHEMA's x:enum.
SPEC_INGRESS_VALUES = ("all", "internal", "internal-and-cloud-load-balancing")
# The keys that make a record a DEPLOYABLE spec: once any is present, `deploy_service` will act on it,
# so the code-source walls apply.
DEPLOY_SPEC_KEYS = ("codebook", "build", "image", "cloud")
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


def _looks_like_token(value: str) -> bool:
    """The bearer-token heuristic: a long single-alphabet run that is RANDOM-looking — it carries a digit
    and either mixes letter case (base64 output almost always does) or is pure hex (a 32/40-char API key).
    A lowercase-only run with a hyphen (a bucket name, a dashed uuid) is not random-looking and passes."""
    shaped = bool(_B64URL_RE.match(value)) or (
        bool(_B64STD_RE.match(value)) and ("+" in value or value.endswith("=")))
    if not shaped:
        return False
    body = value.rstrip("=")
    if not any(c.isdigit() for c in body):
        return False
    mixed_case = any(c.islower() for c in body) and any(c.isupper() for c in body)
    return mixed_case or bool(_HEX_RE.match(body))


def secret_shape(value: Any) -> Optional[str]:
    """Which secret shape `value` matches (`hex key`, `mnemonic`, `token`), or None. Non-strings pass —
    a number or a bool is not a credential.

    WHOLE-VALUE ONLY, on purpose: a secret EMBEDDED inside a larger value (`{"token": "<64 hex>"}`) is not
    found. Real env carries JSON whose members are 64-hex genesis hashes (`CONCIERGE_DIRECTORY`), so a
    substring scan would refuse the configuration this record exists to hold. The wall is against pasting a
    credential AS a value, which is the mistake that happens."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    # A value wrapped in quotes is still the value inside them.
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1].strip()
    if v.lower().startswith("bearer "):
        return "token"
    # A Substrate SECRET URI is a seed (hex or phrase) followed by derivation junctions and an optional
    # password: `0x<hex>//hard/soft`, `<phrase>//hard///pw`. The seed is what leaks, so it is tested on
    # the part before the first `//`. (A URL's `scheme://` cut this way leaves `wss:`, which is no secret.)
    seed = v.split("//", 1)[0].strip()
    if _HEX64_RE.match(seed):
        return "hex key"
    # A phrase is a phrase whatever its case or separators: `Word word …`, `WORD WORD …`, `word, word, …`.
    words = [w for w in re.split(r"[\s,]+", seed) if w]
    if len(words) in _MNEMONIC_WORDS and all(_WORD_RE.match(w.lower()) for w in words):
        return "mnemonic"
    if any(r.match(v) for r in _PUBLIC_ID_RES):
        return None
    if _JWT_RE.match(v) or _looks_like_token(v):
        return "token"
    return None


def _norm_hex64(value: Any) -> Optional[str]:
    """A 64-hex value in its one comparable form — lowercase, `0x`-prefixed — or None if it is not one."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1].strip()
    if not _HEX64_RE.match(v):
        return None
    v = v.lower()
    return v if v.startswith("0x") else "0x" + v


def public_hex_from_deployment_config(record: Optional[dict]) -> tuple:
    """The PUBLIC 64-hex values a deployment's own `deployment_config` record names — today its chain
    `genesis` hash — normalised (`_norm_hex64`). Empty when no record or no genesis is recorded: no record,
    no exemption. This is where `public_hex` comes from; it is not a name a caller can guess its way into."""
    if not isinstance(record, dict):
        return ()
    genesis = _norm_hex64(record.get("genesis"))
    return (genesis,) if genesis else ()


_ZONE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _norm_zone_id(value: Any) -> Optional[str]:
    """A Cloudflare zone id in its one comparable form (32 lowercase hex), or None if it is not one."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":    # a quoted value is the value inside, as _norm_hex64
        v = v[1:-1].strip()
    v = v.lower()
    return v if _ZONE_ID_RE.match(v) else None


def public_hex_from_held_domains(records: Any) -> tuple:
    """The PUBLIC zone ids a deployment's own `held_domain` records name (`zone_id`: "the non-secret provider
    zone id", held_domain 1.x), normalised (`_norm_zone_id`) and de-duplicated in record order. A zone id is a
    32-hex run, which the token test reads as an API key (a bare 32-hex run is NOT exempt by shape — see
    `_PUBLIC_ID_RES`). It is exempt ONLY as a value the deployment's own inventory records, exactly as the
    genesis is: a deploy script deploys CLOUDFLARE_ZONE_ID as plain env (the token stays a secret
    NAME), so a service adopted from live would otherwise be refused. Not a name a caller can guess into."""
    out: list = []
    for r in records or ():
        z = _norm_zone_id((r or {}).get("zone_id")) if isinstance(r, dict) else None
        if z and z not in out:
            out.append(z)
    return tuple(out)


def deploy_spec_refusal(config: Any, *, public_hex: Any = ()) -> Optional[str]:
    """Every wall a `service_config`'s embedded `config` must satisfy, as a refusal message or None —
    consulted (through `service_config_refusal`) by `build_service_config` AND by
    `Inventory.file_service_config`: one implementation, two moments (the `cloudrun_record_refusal` shape).
    A message NAMES the offending env key and NEVER echoes its value — the refusal text travels into logs
    and request responses, which is exactly where the value must not go.

      * `config.env`: no value shaped like a secret (`secret_shape`) — EXCEPT a whole-value 64-hex that
        EQUALS one of `public_hex` (compared lowercase, `0x`-normalised): the chain's public genesis hash
        (`MNEM_CHAIN_GENESIS`, `INTAKE_GENESIS`) is not a key — and likewise a whole-value 32-hex that EQUALS a
        zone id in `public_hex` (`public_hex_from_held_domains`: the deployment's held apexes' Cloudflare zone
        ids, e.g. a service's CLOUDFLARE_ZONE_ID). The exemption is by VALUE, never by env name, and
        `Inventory.file_service_config` derives it from its own `deployment_config` + `held_domain` records;
      * `config.secrets`: env name -> `{"secret": <Secret Manager name>, "version": <digits|latest>}` and
        nothing else — a bare string is a value pasted where a name belongs, and an extra key is a place
        a value could ride; an env name may not sit in both `env` and `secrets`;
      * `config.secret_files` (1.2.0): absolute mount path (no `..`, no trailing slash, none inside another)
        -> the same `{secret, version}` entry shape;
      * `config.access.ingress` (1.2.0): one of Cloud Run's own values (`SPEC_INGRESS_VALUES`), verbatim;
      * `config.vpc`: an object, and an `egress` only beside a `connector`;
        `config.resources.timeout_seconds` a positive integer;
      * a DEPLOYABLE spec (any of `DEPLOY_SPEC_KEYS`) names exactly ONE code source — `codebook` + `build`,
        or `image` — and an `image` is digest-pinned (`…@sha256:<64 hex>`): a tag moves under the spec;
      * `config.build.sources` (1.3.0): `build_sources_refusal` — code-block products -> safe relative subdirs."""
    if not isinstance(config, dict):
        return "a service_config's config must be an object"
    env = config.get("env") or {}
    if not isinstance(env, dict):
        return "config.env must be an object of NAME -> non-secret value"
    public = {n for n in (_norm_hex64(h) for h in (public_hex or ())) if n}
    public_zones = {n for n in (_norm_zone_id(h) for h in (public_hex or ())) if n}
    for name, value in env.items():
        shape = secret_shape(value)
        if shape == "hex key" and public and _norm_hex64(value) in public:
            continue
        if shape == "token" and public_zones and _norm_zone_id(value) in public_zones:
            continue
        if shape is not None:
            return (f"config.env[{name!r}] looks like a secret ({shape}) — a service_config is readable by "
                    f"every book reader; store the value in Secret Manager and name it under config.secrets")
    secrets = config.get("secrets")
    if secrets is not None:
        if not isinstance(secrets, dict):
            return "config.secrets must be an object of ENV_NAME -> {secret, version}"
        for name, entry in secrets.items():
            if not _ENV_NAME_RE.match(str(name)):
                return f"config.secrets key {name!r} is not a plain env var name"
            refusal = _secret_entry_refusal("secrets", name, entry)
            if refusal is not None:
                return refusal
            if name in env:
                return (f"{name!r} is in both config.env and config.secrets — one name, one source "
                        f"(move it in two steps)")
    secret_files = config.get("secret_files")
    if secret_files is not None:
        if not isinstance(secret_files, dict):
            return "config.secret_files must be an object of /ABS/MOUNT/PATH -> {secret, version}"
        paths = []
        for path, entry in secret_files.items():
            refusal = _mount_path_refusal(path) or _secret_entry_refusal("secret_files", path, entry)
            if refusal is not None:
                return refusal
            paths.append(path)
        for a in paths:
            for b in paths:
                if a != b and b.startswith(a + "/"):
                    return (f"config.secret_files mount path {b!r} sits inside {a!r} — a file cannot also be a "
                            f"directory; mount paths must not collide")
    access = config.get("access")
    if access is not None:
        if not isinstance(access, dict):
            return "config.access must be an object {ingress, public_invoker}"
        if "ingress" in access and access["ingress"] not in SPEC_INGRESS_VALUES:
            return (f"config.access.ingress must be Cloud Run's own value, one of {list(SPEC_INGRESS_VALUES)} — "
                    f"held verbatim so the spec round-trips (the record tier is derived from it)")
    vpc = config.get("vpc")
    if vpc is not None:
        if not isinstance(vpc, dict):
            return "config.vpc must be an object {connector, egress}"
        if vpc.get("egress") and not vpc.get("connector"):
            # gcloud refuses `--vpc-egress` with no connector on the service, and a spec omitting the
            # connector leaves it UNMANAGED — so whether the deploy works would depend on what happens to be
            # live. Refused at spec time, not at deploy time.
            return ("config.vpc.egress needs config.vpc.connector — egress routes traffic through a connector, "
                    "and a spec that names none leaves it to whatever is live")
    timeout = (config.get("resources") or {}).get("timeout_seconds") if isinstance(config.get("resources"),
                                                                                     dict) else None
    if timeout is not None and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0):
        return "config.resources.timeout_seconds must be a positive integer"
    if not any(k in config for k in DEPLOY_SPEC_KEYS):
        return None
    codebook, build, image = config.get("codebook"), config.get("build"), config.get("image")
    has_codebook = codebook is not None or build is not None
    if has_codebook and image is not None:
        return ("a deploy spec names exactly ONE code source — `codebook` + `build`, OR a digest-pinned "
                "`image` — not both")
    if image is not None:
        if not (isinstance(image, str) and _DIGEST_RE.search(image)):
            return ("config.image must be digest-pinned (`…@sha256:<64 hex>`) — a tag can move under the "
                    "spec, so what is deployed would no longer be what was approved")
        return None
    if not has_codebook:
        return ("a deploy spec names its code source — `codebook` + `build`, or a digest-pinned `image`")
    if not (isinstance(codebook, dict) and isinstance(build, dict)):
        return "a codebook-sourced spec needs BOTH config.codebook and config.build (the recipe inside it)"
    if not (isinstance(codebook.get("uuid"), str) and codebook["uuid"]
            and isinstance(codebook.get("project_uuid"), str) and codebook["project_uuid"]
            and isinstance(codebook.get("channel"), int) and not isinstance(codebook["channel"], bool)):
        return "config.codebook needs {project_uuid, uuid, channel:int}"
    if not (isinstance(build.get("context"), str) and isinstance(build.get("dockerfile"), str)):
        return "config.build needs {context, dockerfile}"
    if "sources" in build:
        return build_sources_refusal(build["sources"], context=build["context"])
    return None


# 1.3.0 — `config.build.sources`. One path segment of a source subdir: a plain name, never `.`/`..`, never a
# leading `-` (it would read as a flag to every tool that sees it), and only characters every filesystem,
# tar and docker context agree on.
_SOURCE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


def _norm_context(context: str) -> str:
    """`build.context` as a comparable relative prefix: `.`/`./`/`` are the checkout root (``)."""
    c = context.strip().strip("/")
    while c.startswith("./"):
        c = c[2:]
    return "" if c in ("", ".") else c


def build_sources_refusal(sources: Any, *, context: str = ".") -> Optional[str]:
    """The `config.build.sources` wall (1.3.0), as a refusal message or None.

    `sources` is `{product: subdir}`: every key a code-block product (`content.code_channels.PRODUCTS`, read
    at call time — the code block is the one place a product's codebook is resolved from), every value a
    SAFE relative subdir of the primary checkout: not absolute, not `.`, no `..`/`.`/empty segment, no
    trailing slash, no backslash, plain segment characters; no subdir equal to or inside another (two trees
    cannot share a directory); and, when `build.context` is not the checkout root, inside the context — a
    tree placed outside it would never reach the docker build. Empty `{}` refuses: omit the key instead, so
    "no extra sources" has one spelling (a 1.2.0-shaped record)."""
    from content import code_channels  # noqa: PLC0415 — the code block's own product set, read live
    if not isinstance(sources, dict):
        return "config.build.sources must be an object of PRODUCT -> relative subdir"
    if not sources:
        return "config.build.sources is empty — omit it (a build with no extra sources names none)"
    products = tuple(code_channels.PRODUCTS)
    subdirs: list = []
    for product, subdir in sources.items():
        if product not in products:
            return (f"config.build.sources names product {product!r}, which is not a code-block product "
                    f"{list(products)} — a source is resolved through the deployment_config `code` block")
        if not isinstance(subdir, str) or not subdir:
            return f"config.build.sources[{product!r}] must be a relative subdir string"
        if subdir.startswith("/") or "\\" in subdir or subdir.endswith("/"):
            return (f"config.build.sources[{product!r}] {subdir!r} must be a plain RELATIVE subdir — not "
                    f"absolute, no backslash, no trailing slash")
        segments = subdir.split("/")
        if any(not _SOURCE_SEGMENT_RE.match(seg) or seg in (".", "..") for seg in segments):
            return (f"config.build.sources[{product!r}] {subdir!r} must be a plain relative subdir — no '.', "
                    f"'..' or empty segment, no leading '-', characters [A-Za-z0-9._-] only")
        subdirs.append((product, subdir))
    for pa, a in subdirs:
        for pb, b in subdirs:
            if pa != pb and (a == b or b.startswith(a + "/")):
                return (f"config.build.sources[{pb!r}] {b!r} is {'the same as' if a == b else 'inside'} "
                        f"config.build.sources[{pa!r}] {a!r} — each source tree gets its own directory")
    ctx = _norm_context(context)
    if ctx:
        for product, subdir in subdirs:
            if not subdir.startswith(ctx + "/"):
                return (f"config.build.sources[{product!r}] {subdir!r} is outside build.context {context!r} — "
                        f"the docker build only sees the context, so the tree would never reach it")
    return None


def _secret_entry_refusal(section: str, key: Any, entry: Any) -> Optional[str]:
    """The one shape a secret reference takes, in `config.secrets` and `config.secret_files` alike:
    `{"secret": <Secret Manager name>, "version": <digits|latest>}` and nothing else."""
    if not isinstance(entry, dict):
        return (f"config.{section}[{key!r}] must be {{\"secret\": <Secret Manager name>, \"version\": "
                f"…}} — a bare value there is a secret written into the book")
    extra = sorted(set(entry) - _SECRET_ENTRY_KEYS)
    if extra:
        return f"config.{section}[{key!r}] carries {extra} — only `secret` and `version` are allowed"
    if not (isinstance(entry.get("secret"), str) and _SECRET_NAME_RE.match(entry["secret"])):
        return (f"config.{section}[{key!r}].secret must be a Secret Manager secret NAME "
                f"([A-Za-z0-9_-]{{1,255}})")
    version = entry.get("version", "latest")
    if not (isinstance(version, str) and _SECRET_VERSION_RE.match(version)):
        return f"config.{section}[{key!r}].version must be digits or 'latest'"
    return None


def _mount_path_refusal(path: Any) -> Optional[str]:
    """A secret file's mount path: absolute, no `..` (or `.`) segment, no empty segment, no trailing slash."""
    if not isinstance(path, str) or not path.startswith("/") or path == "/":
        return f"config.secret_files key {path!r} must be an absolute file path"
    if path.endswith("/"):
        return f"config.secret_files key {path!r} must name a file — no trailing slash"
    segments = path[1:].split("/")
    if any(seg in ("", ".", "..") for seg in segments) or any(c.isspace() or c == "=" or c == ","
                                                              for c in path):
        return (f"config.secret_files key {path!r} must be a plain absolute path — no '..', '.', empty "
                f"segment, whitespace, '=' or ','")
    return None


def is_deploy_spec(config: Any) -> bool:
    """Does this config make the record a DEPLOYABLE spec (`deploy_service` will act on it)?"""
    return isinstance(config, dict) and any(k in config for k in DEPLOY_SPEC_KEYS)


def service_config_refusal(record: dict, *, public_hex: Any = ()) -> Optional[str]:
    """The whole-record check `Inventory.file_service_config` runs (and `build_service_config` runs on what
    it is about to assemble): the config walls, plus the identity rule for a deployable spec — its canonical
    id is `service_kind:name`, never an `endpoint`/`peer_id` (which `canonical_service_id` would otherwise
    prefer, re-keying the spec's uuid whenever the URL changes). The endpoint lives on the OBSERVED
    `cloudrun_service` record."""
    config = record.get("config")
    refusal = deploy_spec_refusal(config, public_hex=public_hex)
    if refusal is not None:
        return refusal
    if is_deploy_spec(config):
        if record.get("endpoint") is not None or record.get("peer_id") is not None:
            return ("a deployable service_config is keyed `service_kind:name` — it never carries an "
                    "endpoint or peer_id (those belong on the observed cloudrun_service record)")
        if not record.get("name"):
            return "a deployable service_config needs its service name"
    return None


def check_service_config(record: dict, *, public_hex: Any = ()) -> None:
    """`service_config_refusal`, RAISED — a `ValueError`."""
    refusal = service_config_refusal(record, public_hex=public_hex)
    if refusal is not None:
        raise ValueError(refusal)


def canonical_service_id(*, endpoint: Optional[str] = None, peer_id: Optional[str] = None,
                         service_kind: Optional[str] = None, name: Optional[str] = None) -> str:
    """The identity a record's uuid derives from (and a startup lookup resolves by): the endpoint
    when the service is reachable, else the peer id, else kind+name (a purely-local worker)."""
    ident = endpoint or peer_id or (f"{service_kind}:{name}" if service_kind and name else None)
    if not ident:
        raise ValueError("a service_config needs an endpoint, a peer_id, or service_kind+name")
    return ident


def build_service_config(service_kind: str, *, config: dict, status: str = "active",
                         endpoint: Optional[str] = None, peer_id: Optional[str] = None,
                         serves_channels: Optional[list] = None, name: Optional[str] = None,
                         label: Optional[str] = None, description: Optional[str] = None,
                         public_hex: Any = ()) -> dict:
    """A schema-valid `service_config` yObj. `uuid` is a deterministic uuid5 of the canonical id, so
    re-provisioning the same service SUPERSEDES its record (one record per canonical id, versioned by the
    tree — the config's audit trail is the leaf's version history).

    THE VOCABULARY IS THE INHERITED ONE, CHECKED BY THE INHERITED CHECKER. This type declares
    `inherits_from: ["/ytypes/service/"]`, so `service_kind`/`status` are `/ytypes/service/`'s fields; it
    used to restate their enforcement here, in the builder only, which is two copies of one rule — the
    exact shape found on `domain_mapping` — and it drifted in the obvious way: the strict gate at
    filing does NOT re-check them (`x:enum` is a hint jsonschema ignores), so a drifted record filed. Now
    `content.service.check_service_record` is consulted here AND by `Inventory.file_service_config`.

    A DEPLOY SPEC (1.1.0 — `config` carrying any of `DEPLOY_SPEC_KEYS`) is built with `name` and never with
    `endpoint`/`peer_id`, so its canonical id is `service_kind:name`; `service_config_refusal` is the wall,
    at build and at file."""
    check_service_record({"service_kind": service_kind, "status": status})
    if not isinstance(config, dict) or not config:
        raise ValueError("a service_config carries its config embedded — pass a non-empty dict")
    config = dict(config)
    if isinstance(config.get("secrets"), dict):
        # `version` defaults to `latest` — stated on the record, so the spec says what it resolves.
        config["secrets"] = {k: ({"version": "latest", **v} if isinstance(v, dict) else v)
                             for k, v in config["secrets"].items()}
    if isinstance(config.get("secret_files"), dict):
        config["secret_files"] = {k: ({"version": "latest", **v} if isinstance(v, dict) else v)
                                  for k, v in config["secret_files"].items()}
    # THE SPEC WALLS, from the same checker `file_service_config` runs. A deployable spec is checked
    # with the identity it would be built with, so `endpoint`/`peer_id` beside a spec RAISES here rather
    # than silently keying the spec on a URL.
    check_service_config({"config": config, "endpoint": endpoint, "peer_id": peer_id, "name": name},
                         public_hex=public_hex)
    ident = canonical_service_id(endpoint=endpoint, peer_id=peer_id,
                                 service_kind=service_kind, name=name)
    yobj: dict = {
        "ytype": SERVICE_CONFIG_YTYPE, "ytype_label": "Configured Service",
        "name": name or ident, "label": label or name or ident,
        "description": description or f"{service_kind} service ({ident}) — config in the book",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"service_config:{ident}")),
        "graph": [],
        "service_kind": service_kind, "status": status, "config": dict(config),
    }
    for k, v in (("endpoint", endpoint), ("peer_id", peer_id),
                 ("serves_channels", serves_channels)):
        if v is not None:
            yobj[k] = v
    return yobj


def config_from_book(inventory: Any, *, endpoint: Optional[str] = None,
                     peer_id: Optional[str] = None, service_kind: Optional[str] = None,
                     name: Optional[str] = None) -> dict:
    """THE STARTUP SEAM: a service resolves its OWN config from the inventory book (refreshed to the
    chain-anchored root first — the book is the truth, not the env). Raises LookupError when no
    record matches the canonical id."""
    if hasattr(inventory, "refresh"):
        inventory.refresh()
    ident = canonical_service_id(endpoint=endpoint, peer_id=peer_id,
                                 service_kind=service_kind, name=name)
    for rec in inventory.list_service_configs():
        if canonical_service_id(endpoint=rec.get("endpoint"), peer_id=rec.get("peer_id"),
                                service_kind=rec.get("service_kind"),
                                name=rec.get("name")) == ident:
            return rec["config"]
    raise LookupError(f"no service_config record for {ident!r} — file one (record_growth / "
                      f"file_service_config) before starting the service")


# env keys a runner exports for each config field — the runner render vocabulary (NON-secret only;
# capability_key/keyring_ref are custody REFS the runner resolves at start, never inlined bytes).
_ENV_KEYS = (("rpc", "MNEM_RPC"), ("store_ref", "MNEM_CLOUD_STORE_REF"),
             ("index_db", "MNEM_INDEX_DB"), ("index_endpoint", "MNEM_INDEX_ENDPOINT"),
             ("media_endpoint", "MNEM_MEDIA_BASE"), ("spool_dir", "MNEM_SPOOL_DIR"),
             ("stream_mirror_dir", "MNEM_STREAM_MIRROR_DIR"), ("keyring_ref", "MNEM_KEYRING_PATH"))

# a POSIX-portable env var name — the only thing safe to place left of `=` in an export line.
# Config records are book-writable (and can arrive via pull_request contributions), so a custom
# `env` key is UNTRUSTED input; reject anything that isn't a plain identifier rather than emit it.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def render_runner(record: dict, *, command: str) -> str:
    """Render a runner script FROM the record — the config-as-truth replacement for hand-written
    run-*.sh: every non-secret config field becomes an env export; `command` is the exec line the
    caller supplies per service_kind. Secrets stay custody refs — the script references
    them, it never embeds bytes.

    Config values are book-writable (and can arrive via pull_request contributions) — UNTRUSTED. Every
    value is shell-quoted with ``shlex.quote`` and every custom `env` name is validated as a plain
    identifier, so a value/key bearing a quote, ``$``, backtick, or backslash can neither break the
    generated script nor inject shell commands. Raises ``ValueError`` on an unsafe env var name."""
    cfg = record.get("config") or {}
    lines = ["#!/usr/bin/env bash",
             f"# generated from the inventory record {record.get('uuid')} "
             f"({record.get('service_kind')}: {record.get('name')}) — DO NOT hand-edit; the",
             "# inventory book is the source of truth (re-render after changing the record).",
             "set -euo pipefail"]
    for field, env in _ENV_KEYS:
        if cfg.get(field):
            lines.append(f"export {env}={shlex.quote(str(cfg[field]))}")
    for k, v in sorted((cfg.get("env") or {}).items()):
        if not _ENV_NAME_RE.match(k):
            raise ValueError(f"unsafe env var name {k!r} in service_config — env keys must be "
                             f"plain identifiers ([A-Za-z_][A-Za-z0-9_]*)")
        lines.append(f"export {k}={shlex.quote(str(v))}")
    lines.append(f"exec {command}")
    return "\n".join(lines) + "\n"
