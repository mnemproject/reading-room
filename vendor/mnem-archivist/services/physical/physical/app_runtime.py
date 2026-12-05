"""The `app_runtime` yType — the BOOK-LOCAL config that binds a mnem application RUNTIME to its books.

This is the "connection config, made executable": a mnem app is a
compute process (a Cloud Run service) that CLONES a **code book** (a kilai repo it executes — READ-only
there), WRITES to **data books** (as an actant), and may file asks into a **request book**. Three identities
the runtime pattern keeps distinct all appear here:

  • `owner`            — the provisioning OPERATOR / app-creator (pushes code to the code book; NOT the runtime).
  • `runtime_address`  — the app's OWN actant identity (the amplifier key): what the running service signs
                         data-book writes with. Distinct from `owner` by construction.
  • the CUSTODIAN      — the INFRASTRUCTURE CONTROLLER: mints `runtime_address`, provisions the service, watches
                         the code book to rebuild, and gates the mainnet promotion. (Not a field; it holds this.)

**Two environments, one code book (the promote-to-mainnet model).** The SAME source is promoted; only the
DATA and the HOST differ. `code_book` + identity are shared; `environments` carries `testnet` and `mainnet`,
each with its OWN `host`, `data_books`, `endpoint`, `ingress`, `status`, and `permanent` flag:

  • **testnet** — provisioned IMMEDIATELY on a subdomain when the app is created (the operator experiences a
    live app at once), writes its OWN testnet data book, decommissionable. The operator iterates here: push
    code → the custodian's watcher redeploys → see the change.
  • **mainnet** — stood up on PROMOTION (the operator asks; the custodian deploys), on a permanence-gated host
    (`permanent: true`, hard to decommission — the domains mainnet-freeze / the `retire_domain` gate),
    writing its OWN mainnet data book. The operator keeps testing against testnet; mainnet only ever writes
    the mainnet book (dev/prod data isolation). A deployed instance is told WHICH environment it is; that
    binds it to that environment's data books.

Invariants enforced STRUCTURALLY at build (not convention):
  1. **The runtime cannot write its own code.** `code_book` MUST NOT appear in ANY environment's `data_books`
     — an executing app that could rewrite its own source is an unattended self-shipping process.
  2. **A `running` environment names its trusted publishers.** Any env with `status="running"` REQUIRES a
     non-empty `trusted_publishers` (the supply-chain allow-list; the code is shared, so it is app-level).
  3. **mainnet is permanent.** A `mainnet` environment MUST be `permanent: true` — the hard-to-decommission
     host; a permanent env can only be retired through the mainnet decommission gate (never a bare retire).

Book-local (like `cloudrun_service` / `agent`). The custodian holds it in its inventory; the rebuilder + the
footprint reconcile read it. Per-env DEPLOY specifics (image digest, run.app URL) live on the referenced
`cloudrun_service` (`environments.<env>.cloudrun_ref`); this record owns the mnem-app binding.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID, uuid5

APP_RUNTIME_YTYPE = "/ytypes/app_runtime/"
APP_RUNTIME_FOLDER = "app_runtime"
_UUID_NAMESPACE = UUID("b7e1c3a2-5d4f-4e60-9a1b-2c3d4e5f6a7b")

# The closed set of deploy targets: testnet (ephemeral, iterate) → mainnet (permanent, promoted).
ENV_NAMES = ("testnet", "mainnet")
# runtime_class FACET — HOW the service runs, so the janitor knows what to
# do on billing-suspend: `cloudrun` (scale-to-zero, no idle janitor) vs `vm` (janitor required — stop/start
# + the idle-pause/dynamic chain lifecycle; today only the chain node). A closed vocab, default cloudrun;
# legacy records lacking it read as cloudrun (see `runtime_class_of`).
RUNTIME_CLASSES = ("cloudrun", "vm")
DEFAULT_RUNTIME_CLASS = "cloudrun"
# per-environment lifecycle: planned (config authored) → provisioning (deploying) → running / idle → retired.
STATUSES = ("planned", "provisioning", "running", "idle", "retired")
# ingress tiers (mirrors cloudrun_service) — promotion is an explicit record change, never a default.
INGRESS_TIERS = ("private", "members", "public")

# `$version` 2.0.0 — a MAJOR bump, and the only doc in the tree that needs one. The
# environments RESTRUCTURE was MIXED, not purely additive: it ADDED `environments` (which is `required`, and
# `build_app_runtime` always emits it) + `runtime_class`, and REMOVED seven top-level properties that the
# pre-restructure shape carried per-runtime (`cloudrun_ref`, `data_books`, `endpoint`, `ingress`,
# `public_host`, `request_book`, `status` — they now live per-environment). It drifted at a FROZEN 1.0.0, and
# `app_runtime` IS on the version-aware register path (`bootstrap.app_install._ensure_local_type`), so
# 1.0.0 == 1.0.0 read as TYPE_CURRENT → no upgrade → a pre-restructure custodian ledger REJECTS every current
# `app_runtime` record (strict `additionalProperties: False` against its own stored copy).
#
# Why MAJOR and not the 1.1.0 the additive docs got: a MINOR bump would make `local_type_state` return
# TYPE_STALE and AUTO-UPGRADE the book's copy, STRIPPING the seven properties its already-filed records
# validate against. 2.0.0 returns `TYPE_MAJOR_MISMATCH` instead — hands off in BOTH directions, a loud
# warning, and (deliberately) a hard write failure rather than a silent strip, so the drift surfaces and an
# explicit migration reconciles it. A FRESH book is unaffected: TYPE_ABSENT still files 2.0.0 outright.
APP_RUNTIME_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "2.0.0",
    "$role": "type-definition",
    "name": "app_runtime",
    "label": "App Runtime",
    "description": (
        "The runtime binding for a mnem application: the SHARED code book it executes (READ-only), its own "
        "runtime actant identity (distinct from the provisioning owner), the trusted-publisher allow-list "
        "gating what code is built, the two version axes — and TWO environments (testnet, mainnet), each "
        "with its own host, data books it writes, endpoint, ingress, status, and permanence. Same code is "
        "promoted; data is isolated per environment. The custodian holds this in its inventory; the rebuilder "
        "watches the code book to redeploy. The runtime CANNOT write its own code book; mainnet is permanent."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {
        "type": "object",
        "properties": {
            "app_id": {"type": "string"},            # the APP/PLAT-n id or app slug (the stable identity)
            "runtime_class": {"type": "string", "x:enum": list(RUNTIME_CLASSES)},  # cloudrun|vm facet
            "runtime_address": {"type": "string"},   # the app's OWN actant ss58 (the amplifier key) — NOT owner
            "owner": {"type": "string"},             # the provisioning operator / code-pusher's ss58
            "code_book": {                           # the kilai repo the runtime executes (runtime = LISTENER)
                "type": "object",
                "properties": {"book_uuid": {"type": "string"},
                               "channel_id": {"type": "integer"},
                               "branch": {"type": "string"}},
            },
            "trusted_publishers": {                  # supply-chain allow-list: code anchored by these is buildable
                "type": "array", "items": {"type": "string"}},
            "runtime_version": {"type": "string"},   # the image/version ACTUALLY running (deploy axis)
            "data_book_version": {"type": "string"}, # the data-book schema version it reads (compat axis)
            "secrets_ref": {"type": "string"},       # custody pointer to the runtime's sealed key — never bytes
            "environments": {                        # testnet + mainnet — each its own host + data books + state
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "host": {"type": "string"},                 # the subdomain (testnet) / domain (mainnet)
                        "data_books": {"type": "array",             # books the runtime WRITES in THIS env
                                       "items": {"type": "object",
                                                 "properties": {"book_uuid": {"type": "string"},
                                                                "channel_id": {"type": "integer"},
                                                                "purpose": {"type": "string"}}}},
                        "endpoint": {"type": "object",              # the ONE index+media pair this env binds to
                                     "properties": {"index": {"type": "string"}, "media": {"type": "string"}}},
                        "store": {"type": "object",                 # tier-1 direct store binding: the
                                                                    #   app's OWN prefix of the shared content
                                                                    #   bucket + the prefix-scoped SA it runs as
                                  "properties": {"ref": {"type": "string"},
                                                 "service_account": {"type": "string"}}},
                        "ingress": {"type": "string"},
                        "status": {"type": "string"},
                        "cloudrun_ref": {"type": "string"},         # → the cloudrun_service provider_ref
                        "permanent": {"type": "boolean"},           # mainnet: true (hard to decommission)
                        "auto_deploy": {"type": "boolean"},         # the CI switch — recorded posture, no watcher yet
                                                                    #   each trusted push (default true; the
                                                                    #   `deploy` request toggles it)
                    },
                },
            },
        },
        "required": ["app_id", "runtime_address", "code_book", "environments"],
    },
}


def _book_ref(ref: Optional[dict], *, field: str, require_channel: bool = True) -> Optional[dict]:
    """Normalize + validate a {book_uuid, channel_id[, …]} reference. Raises ValueError naming `field`."""
    if ref is None:
        return None
    if not isinstance(ref, dict) or not ref.get("book_uuid"):
        raise ValueError(f"{field} needs a book_uuid")
    if require_channel and not isinstance(ref.get("channel_id"), int):
        raise ValueError(f"{field} needs an integer channel_id")
    return {k: v for k, v in ref.items() if v is not None}


def _build_environment(env_name: str, spec: dict, *, code_uuid: str, has_publishers: bool) -> dict:
    """Validate + normalize one environment. Enforces per-env invariants 1–3 (see the module docstring)."""
    if env_name not in ENV_NAMES:
        raise ValueError(f"environment {env_name!r} not in {ENV_NAMES}")
    if not isinstance(spec, dict):
        raise ValueError(f"environment {env_name!r} must be an object")
    status = spec.get("status", "planned")
    ingress = spec.get("ingress", "private")
    if status not in STATUSES:
        raise ValueError(f"{env_name}.status={status!r} not in {STATUSES}")
    if ingress not in INGRESS_TIERS:
        raise ValueError(f"{env_name}.ingress={ingress!r} not in {INGRESS_TIERS}")
    datas = [_book_ref(d, field=f"{env_name}.data_books[{i}]")
             for i, d in enumerate(spec.get("data_books") or [])]
    # invariant 1 — the runtime cannot write its own code (in ANY environment)
    if any(d["book_uuid"] == code_uuid for d in datas):
        raise ValueError(f"code_book {code_uuid} MUST NOT appear in {env_name}.data_books — a runtime cannot "
                         "write the code it executes")
    # invariant 2 — a running environment requires a non-empty trusted_publishers (supply-chain gate)
    if status == "running" and not has_publishers:
        raise ValueError(f"{env_name}.status='running' requires a non-empty trusted_publishers — an empty "
                         "allow-list is a blank check on what code may run (supply-chain gate)")
    # invariant 3 — mainnet is permanent (the hard-to-decommission host)
    default_permanent = env_name == "mainnet"
    permanent = spec.get("permanent", default_permanent)
    if env_name == "mainnet" and not permanent:
        raise ValueError("the mainnet environment MUST be permanent: true — it is the hard-to-decommission "
                         "host (retire only through the mainnet decommission gate)")
    env: dict = {"status": status, "ingress": ingress, "permanent": bool(permanent)}
    if datas:
        env["data_books"] = datas
    for k in ("host", "endpoint", "cloudrun_ref", "store"):
        if spec.get(k) is not None:
            env[k] = spec[k]
    if spec.get("auto_deploy") is not None:       # the CI switch — preserved when set (default on if absent)
        env["auto_deploy"] = bool(spec["auto_deploy"])
    return env


def build_app_runtime(app_id: str, runtime_address: str, code_book: dict, *, environments: dict,
                      owner: Optional[str] = None, trusted_publishers: Optional[list] = None,
                      runtime_version: Optional[str] = None, data_book_version: Optional[str] = None,
                      secrets_ref: Optional[str] = None, runtime_class: str = DEFAULT_RUNTIME_CLASS,
                      name: Optional[str] = None,
                      label: Optional[str] = None, description: Optional[str] = None) -> dict:
    """A schema-valid `app_runtime` yObj. Closed vocabularies (per-env status / ingress; env names) are checked
    HERE and re-checked by the strict gate at filing. `uuid` is a deterministic uuid5 of `app_id`, so
    re-authoring the config supersedes its record. Enforces the three structural invariants (module docstring):
    the runtime cannot write its own code (any env), a `running` env requires trusted_publishers, and mainnet
    is permanent. `environments` maps env name (∈ ENV_NAMES) → {host?, data_books?, endpoint?, ingress?,
    status?, cloudrun_ref?, permanent?}."""
    if not app_id:
        raise ValueError("an app_runtime needs an app_id")
    if runtime_class not in RUNTIME_CLASSES:
        raise ValueError(f"runtime_class={runtime_class!r} not in {RUNTIME_CLASSES}")
    if not runtime_address:
        raise ValueError("an app_runtime needs a runtime_address (its own actant identity)")
    if runtime_address == owner:
        raise ValueError("runtime_address must differ from owner — the runtime is a distinct identity, "
                         "never the provisioning operator's key")
    code = _book_ref(code_book, field="code_book")
    if not isinstance(environments, dict) or not environments:
        raise ValueError("an app_runtime needs at least one environment (testnet and/or mainnet)")
    publishers = list(trusted_publishers or [])
    envs = {name_: _build_environment(name_, spec, code_uuid=code["book_uuid"],
                                      has_publishers=bool(publishers))
            for name_, spec in environments.items()}
    yobj: dict = {
        "ytype": APP_RUNTIME_YTYPE, "ytype_label": "App Runtime",
        "name": name or app_id, "label": label or name or app_id,
        "description": description or f"app_runtime for {app_id} ({', '.join(sorted(envs))})",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"app_runtime:{app_id}")),
        "graph": [],
        "app_id": app_id, "runtime_class": runtime_class,
        "runtime_address": runtime_address, "code_book": code, "environments": envs,
    }
    if publishers:
        yobj["trusted_publishers"] = publishers
    for k, v in (("owner", owner), ("runtime_version", runtime_version),
                 ("data_book_version", data_book_version), ("secrets_ref", secrets_ref)):
        if v is not None:
            yobj[k] = v
    return yobj


def runtime_class_of(app_runtime: dict) -> str:
    """The service's runtime_class — the janitor's key axis. Compat: a
    legacy record filed before the facet lacks it and reads as `cloudrun` (scale-to-zero, no idle janitor);
    only a `vm` service (today the chain node) needs the janitor's stop/start + idle-pause lifecycle."""
    return app_runtime.get("runtime_class") or DEFAULT_RUNTIME_CLASS


def environment(app_runtime: dict, env_name: str) -> dict:
    """The environment sub-record (`testnet`/`mainnet`). Raises KeyError if this app has no such env."""
    envs = app_runtime.get("environments", {})
    if env_name not in envs:
        raise KeyError(f"app_runtime {app_runtime.get('app_id')!r} has no {env_name!r} environment "
                       f"(has: {sorted(envs)})")
    return envs[env_name]


def runtime_can_write(app_runtime: dict, book_uuid: str, *, env: Optional[str] = None) -> bool:
    """True iff `book_uuid` is a data book the runtime may write. Scoped to `env` when given (a testnet
    instance must not write the mainnet book, and vice-versa — the deployed instance passes its OWN env); with
    `env=None` it admits any environment's data book. The code book is never writable (invariant 1), so this is
    False for it by construction, in every environment."""
    envs = app_runtime.get("environments", {})
    names = [env] if env is not None else list(envs)
    for n in names:
        for d in envs.get(n, {}).get("data_books", []):
            if d.get("book_uuid") == book_uuid:
                return True
    return False


def is_trusted_publisher(app_runtime: dict, anchoring_address: Optional[str]) -> bool:
    """True iff the code book's current root is trusted to build/deploy (the supply-chain gate).

    Two modes:
    - **explicit allow-list**: `anchoring_address` (who anchored the root) must be a named `trusted_publishers`
      entry — the strict mode where only some actants may trigger a deploy.
    - **`"*"` (trust the actant set)**: with `"*"` in `trusted_publishers`, ANY actant-anchored root is
      trusted — because the chain ALREADY gates anchoring on the code book's actant set (only an actant can
      move the root), and every code-book actant is a curated, approved deployer. So a changed root is trusted
      by construction and the anchoring signer need not be read (`anchoring_address` may be None). The
      custodian curates trust by curating who is an actant of the code book."""
    pubs = app_runtime.get("trusted_publishers", [])
    if "*" in pubs:
        return True
    return bool(anchoring_address) and anchoring_address in pubs


def is_permanent(app_runtime: dict, env_name: str) -> bool:
    """True iff the named environment is permanent (mainnet) — retire only through the mainnet decommission
    gate, never a bare retire (the domains mainnet-freeze / `retire_domain` permanence gate)."""
    return bool(app_runtime.get("environments", {}).get(env_name, {}).get("permanent"))
