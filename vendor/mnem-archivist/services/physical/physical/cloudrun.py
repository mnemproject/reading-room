"""The `cloudrun_service` yType — the BOOK-LOCAL record of a Cloud Run service/application the
custodian runs. The AGENT pattern applied to orchestration:
a book-local type in the custodian's `/.ytypes/`, records in their own `cloudrun/` area (alongside,
never inside, the 7 infra folders — the census ignores it; the FOOTPRINT reconcile is the check
that covers it, matching by `provider_ref`/`endpoint`).

Why book-local (not a widened global `service` type): the published `service` schema is FROZEN +
strict (put_asset validates `additionalProperties: false`), and the orchestration facts (runtime,
state_book, owner, request lineage, secrets_ref, ingress) are per-deployment operational data —
exactly what book-local types exist for. If/when the shape proves out, graduating a widened
`service` (or a global `cloudrun_service`) is a YIP (yettagam-yip-submission), and these records
re-validate unchanged.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

from content.service import SERVICE_KINDS

from .requests import AE_ENVS, DEFAULT_DEPLOY_PLATFORM, DEPLOY_PLATFORMS

CLOUDRUN_YTYPE = "/ytypes/cloudrun_service/"
CLOUDRUN_FOLDER = "cloudrun"
_UUID_NAMESPACE = UUID("8c4d2f6e-1a9b-4e07-b5c3-7d20e94f61a8")

# lifecycle — requested→provisioning happen inside the
# request loop; a RECORD exists from `running` (commission files at deploy); scale-to-zero is
# still `running` (Cloud Run idles the instance, the SERVICE is live); `idle` = deliberately
# suspended; `retired` = decommissioned (terminal, the historical record stays).
STATUSES = ("running", "idle", "retired")
# ingress tiers — promotion between tiers is an explicit record change, never a default.
INGRESS_TIERS = ("private", "members", "public")

# The PLATFORM this service runs on. Same closed vocabulary
# as the `deploy_service` request param it comes from — deliberately the SAME WORD for the same concept
# across the ask and the record, so there is no translation step to get wrong.
#
# This record type keeps the name `cloudrun_service` while covering both, which is a mild misnomer accepted
# on purpose: the alternative (a sibling `appengine_service` type in its own folder) would silently drop
# App Engine services out of every existing consumer of `list_cloudrun_services()` — the app-decommission
# sweep (bootstrap.app_decommission), the fleet panel (physical.fleet), the attribution ledger
# (physical.infra), and the footprint reconcile. An App-Engine service that no decommission sweep can see is
# a worse defect than a type whose name lags its scope. Renaming the type to something platform-neutral is a
# live-type migration and belongs in its own change.
#
# `runtime` is the PROVIDER runtime string and stays truthful per platform ("cloudrun" / "app_engine"); it is
# derived here, never passed in, so it cannot drift from `platform`.
_PLATFORM_RUNTIMES = {"cloud_run": "cloudrun", "app_engine": "app_engine"}
# App-Engine-only fields — refused on a cloud_run record, mirroring the request-side rule: a field that the
# platform will never read is a caller believing it configured something it did not.
_AE_ONLY_FIELDS = ("ae_env", "ae_service", "ae_version")

# The janitor FACET (`app_runtime.RUNTIME_CLASSES`) — HOW the service runs, so billing-suspend knows what to
# do. Derived, not passed: Cloud Run and App-Engine-STANDARD both scale to zero, so they need no idle
# janitor; App-Engine-FLEX holds >=1 VM continuously, which is exactly the `vm` case the janitor exists for.
# Getting this wrong is a silent money leak, so it is computed from (platform, ae_env) rather than trusted.
_VM_LIKE_AE_ENVS = ("flex",)

# What a deploy's two-way read-back concluded (1.8.0): the
# live service matches the spec it was applied from (`verified`), or it does not (`drift`, with `drift[]`
# naming each difference). Only `verified` proves a deploy landed — a re-drive check that read "a record
# carries this request's edge" as proof would report a failed compare as reconciled.
DEPLOY_STATES = ("verified", "drift")

# THE CLOSED VOCABULARIES, AS DATA — `(field, allowed, optional)`, read by `cloudrun_record_refusal`, which
# is the build-time check AND the file-time check. This type kept its OWN second copy of `service_kind` /
# `status` enforcement, in its builder only, which is the same two-copies-of-one-rule shape found on
# `domain_mapping`; the copy is gone and both moments now read this table.
#
# It matters more here than on `/ytypes/service/` itself: `footprint` maps `cloudrun_service` records into
# the `services` folder for the audit, so most of what the audit CALLS a service is this type.
#
# `platform` is OPTIONAL because records filed before it existed cannot carry one (the builder defaults it,
# so nothing new lacks it) — the earlier lesson: a required field fails every legacy record on its next
# re-file, and a `cloudrun_service` IS re-filed routinely (status flips, redeploys, retirements).
# `ae_env` is optional because it applies only to App Engine. `runtime`/`runtime_class` are DERIVED from
# platform and never passed, so they cannot drift and are not walled here.
_CLOSED_VOCABULARIES = (
    ("service_kind", SERVICE_KINDS, False),
    ("status", STATUSES, False),
    ("ingress", INGRESS_TIERS, False),
    ("platform", DEPLOY_PLATFORMS, True),
    ("ae_env", AE_ENVS, True),
    # optional: records filed before 1.8.0, and spec-less (params-path) deploys, have no read-back state
    ("deploy_state", DEPLOY_STATES, True),
)


def cloudrun_record_refusal(record: dict) -> Optional[str]:
    """Every closed vocabulary a `cloudrun_service` record must satisfy, as a refusal message or None —
    consulted by `build_cloudrun_service` AND by `Inventory.file_cloudrun_service`. One implementation,
    two moments (`content.record_vocab`; `x:enum` is a hint jsonschema ignores, so the strict gate at
    filing closes the record's SHAPE and says nothing about these VALUES).

    Gates writes, not reads. The wedge escape is the same all-or-nothing one as `service`: correct every
    drifted field in a single re-file (the leaf supersedes on the record's uuid)."""
    from content.record_vocab import closed_vocabulary_refusal
    return closed_vocabulary_refusal(record, _CLOSED_VOCABULARIES)


def service_segment_refusal(service: Any) -> Optional[str]:
    """Is `service` usable as the `<service>` placement segment (`inventory._deployment_path`)? A refusal
    message or None. The short name becomes a PATH SEGMENT, so a separator, a relative segment or whitespace
    would file the record somewhere no lookup reconstructs; a `.yobj` suffix would collide with the unnamed
    placement's own `service.yobj` leaf in the same directory."""
    if not isinstance(service, str) or not service:
        return f"service={service!r} must be a non-empty short name"
    if ("/" in service or service in (".", "..") or any(c.isspace() for c in service)
            or service.endswith(".yobj")):
        return (f"service={service!r} cannot be a placement path segment — no '/', '.', '..', whitespace "
                f"or '.yobj' suffix")
    return None


def check_cloudrun_record(record: dict) -> None:
    """`cloudrun_record_refusal`, RAISED — a `ValueError`. Derives nothing of its own."""
    refusal = cloudrun_record_refusal(record)
    if refusal is not None:
        raise ValueError(refusal)


def platform_of(record: dict) -> str:
    """The platform a `cloudrun_service` record runs on. Records filed before this field existed are Cloud
    Run by construction (it was the only arm), so an absent `platform` reads as `cloud_run` — the same
    legacy-tolerant reader shape `app_runtime.runtime_class_of` uses."""
    return record.get("platform") or DEFAULT_DEPLOY_PLATFORM


def runtime_class_for(platform: str, ae_env: Optional[str] = None) -> str:
    """The janitor class for a (platform, ae_env) pair — `vm` iff it holds an instance continuously."""
    if platform == "app_engine" and ae_env in _VM_LIKE_AE_ENVS:
        return "vm"
    return "cloudrun"

CLOUDRUN_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.1.0 → 1.2.0 — ADDITIVE: platform / runtime_class / ae_env / ae_service / ae_version (App Engine
    # support). 1.1.0 bumped this type for properties that had drifted in without a
    # bump; a book created against 1.1.0 rejects these five under strict validation until an earlier upgrade path
    # sees a higher version. `tests/test_book_local_type_golden.py`'s row for this type is updated in step.
    #
    # 1.2.0 → 1.3.0 — ADDITIVE: `project`, from a review. A record that does not say which GCP PROJECT
    # its resource lives in cannot be cross-checked against the project a teardown was invoked with, and
    # `gcloud` with no `--project` silently falls back to the ambient `gcloud config` project. Two tenants
    # legitimately run same-NAMED services (`example-session`, `example-web`), so "the caller's closure said so"
    # was the only thing standing between a decommission and deleting the wrong tenant's live service. The
    # field is the cross-check `physical.service_teardown.teardown_plan` now REFUSES on.
    #
    # 1.3.0 → 1.4.0 — ADDITIVE: `region`, the second half of the tenant coordinate. `project`
    # (1.3.0) says WHICH tenant a resource lives in; `region` says WHERE inside it. A Cloud Run teardown needs
    # both — `gcloud run services delete` resolves a service by (project, region), and with no `--region` it
    # falls back to the ambient `gcloud config` region exactly as it does for project. Stamping both at
    # commission time is what lets `ops app decommission` resolve a service's tenant from the RECORD, with no
    # operator `--project`/`--region` override in the common case. Same shape as `project`: optional (records
    # filed before it existed cannot have it), a coordinate not a secret, defaulting None.
    #
    # 1.4.0 → 1.5.0 — ADDITIVE: `project_uuid`, the edge to the mnem PROJECT this service was deployed FOR.
    # `owner` traces a service to the operator who asked for it and `request` to the leaf that
    # authorized it, but neither says which PROJECT it belongs to — and the operator's audit is stated in
    # exactly those terms: "the list of GCP services in the tenant project should all be tracked in the
    # inventory … to make sure none of the deployed services are unlinked to a project". That join is not
    # computable from `owner`/`request`: one operator runs many projects, and a request leaf carries the
    # project only inside free-form params that no consumer reads. So the edge is recorded on the RECORD,
    # where `physical.footprint`/`physical.app_fleet` already look. It is the `project_uuid` of
    # `physical.app_registry` (the `projects/` + `book_registrations/` ledger key), the same value
    # `create_book`/`join_project` params carry — deliberately the SAME WORD for the same concept across the
    # ask, the ledger, and the record, so no consumer has to translate.
    #
    # Optional, like `project` and `region` before it: records filed before the field existed cannot have
    # one, and a required field would make every legacy record fail strict validation on its next re-file
    # (a stop/resume flip re-files the record). A service with no `project_uuid` is precisely what the
    # operator's audit is meant to REPORT — it is a finding, not a write-time refusal.
    #
    # The bump reaches existing books because `Inventory.file_cloudrun_service` — the write path every record
    # write goes through — calls `ensure_cloudrun_type` (register-or-UPGRADE) first. That is the
    # register-or-upgrade lesson from
    # the register-or-upgrade lesson: a bump reached only by the founding-time `define_cloudrun_type`, or by an
    # if-absent-only
    # `try resolve / except NotInTree`, is INERT — the book keeps its old copy and strict validation then
    # rejects the first record carrying the new property.
    # 1.5.0 → 1.6.0 — ADDITIVE: `code_book` (+ `code_channel`), the edge to the CODEBOOK this service was
    # deployed FROM. `project_uuid` (1.5.0) answers "which project owns this service"; it does not answer the
    # question the audit exists for — "which codebook is running in production?" `deploy_service` has always
    # ACCEPTED `code_book`/`code_channel` and the record dropped both, so the running artifact's provenance
    # was recoverable only by reading a deploy log. This is the edge that makes it answerable from the ledger,
    # and it is also the PATH SEGMENT of the new placement
    # (`deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj`) — so it is structural: no builder
    # signature and no caller can drop it and still produce a filed record at that path.
    #
    # `code_channel` is the channel the codebook lives on, carried alongside so a reader can FETCH the
    # codebook without a chain lookup — the same reason `region` rides beside `project`.
    #
    # Optional, like `project_uuid` before it: records filed before the field existed cannot have one, a
    # required field would fail every legacy record on its next re-file (a stop/resume flip re-files), and a
    # service with no `code_book` is precisely what `physical.app_fleet.fleet`'s `unlinked_services` is meant
    # to REPORT — a finding, not a write-time refusal. Never defaulted: an invented `code_book` (the
    # state_book, the project, "") would turn a visible gap into a false answer.
    #
    # 1.6.0 → 1.7.0 — ADDITIVE: `service_account`, the runtime identity a Cloud Run service runs as
    # (per-request region + service account). `deploy_service` has always passed
    # `--service-account` and the record dropped it, so a governed REDEPLOY could not tell that a service had
    # been moved to its own account: it re-deployed with the shared SA, the new revision could not read its
    # secrets, and Cloud Run kept serving the old revision — unnoticed. With the account on the record a
    # redeploy that would switch it is refused (409) instead. Optional, like every field before it: legacy
    # records cannot have one, and their redeploys are cross-checked against the LIVE service instead.
    #
    # 1.7.0 → 1.8.0 — ADDITIVE: the OBSERVED half of a spec-driven deploy.
    # `service` (the short name, e.g. `example-service`) is also the placement segment
    # `deployments/…/<project_uuid>/<code_book>/<service>/service.yobj` — one codebook builds several services;
    # a record without it keeps the unnamed placement and never moves. `revision`, `image_digest`, `release`,
    # `env_names[]`, `secret_names[]`, `traffic` are what the deploy's read-back saw (written by the deploy,
    # never by hand); `spec` is the `service_config` `{uuid, kuri}` it was applied from; `previous_digests[]`
    # (newest first) are the rollback targets; `deploy_state` (`verified`|`drift`, a closed vocabulary) with
    # `drift[]` naming each difference is the compare's verdict. All optional and never defaulted, like every
    # field before them: legacy and params-path records have none of them.
    #
    # 1.8.0 → 1.9.0 — ADDITIVE: `release_sources`, `{product: release}`
    # for every EXTRA source codebook a multi-source build (`service_config` 1.3.0 `build.sources`) placed into
    # the build context — each value the same `<version>@<root kuri>` (or bare root) form as `release`, read
    # from THAT source's checkout. `release` itself is unchanged and still names the PRIMARY codebook only, so
    # every reader that takes "the part after the last `@`" as the primary root keeps working. Optional, never
    # defaulted: a single-source build files none.
    "$version": "1.9.0",
    "$role": "type-definition",
    "name": "cloudrun_service",
    "label": "Cloud Run Service",
    "description": (
        "A managed service/application the custodian runs — on Cloud Run (the default) or App Engine "
        "(`platform`) — stateless by construction (durable state lives in state_book; the container "
        "rebuilds from it on cold start), commissioned atomically (deploy + record in one act), traced "
        "to the request that authorized it. provider_ref is the canonical identity the footprint "
        "reconcile matches — a live service matching no record is an ORPHAN. The type name predates "
        "App Engine support and is kept so every existing consumer of the cloudrun/ area keeps seeing "
        "the whole fleet."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {
        "type": "object",
        "properties": {
            "service_kind": {"type": "string"},     # the role (content.service.SERVICE_KINDS)
            "provider_ref": {"type": "string"},     # the canonical Cloud Run service id (THE identity)
            "endpoint": {"type": "string"},         # the run.app URL (and/or the mapped subdomain)
            "status": {"type": "string"},
            "runtime": {"type": "string"},
            "ingress": {"type": "string"},
            "image": {"type": "string"},            # artifact ref + digest — what actually runs
            "state_book": {"type": "string"},       # durable state lives HERE (bookUUID)
            "owner": {"type": "string"},            # the requesting operator's address
            "request": {"type": "string"},          # the request yObj that authorized it
            "secrets_ref": {"type": "string"},      # sealed secrets yObj path — custody pointer, never bytes
            "mcp": {"type": "boolean"},             # exposes an MCP control surface
            "public_host": {"type": "string"},      # the mapped subdomain (publish_application)
            "commissioned_by": {"type": "string"},  # WHICH app commissioned this infra (app_id, or "platform"
                                                    #   for the custodian's shared defaults) — the attribution
            "shared": {"type": "boolean"},          # shared default infra any app binds to (media/index) vs
                                                    #   app-specific infra commissioned for ONE app
            "durability": {"type": "string"},       # core|derived|ephemeral (physical.app_fleet) — usually
                                                    #   derived from service_kind; set only to OVERRIDE
            "platform": {"type": "string"},         # cloud_run|app_engine — WHERE it runs (requests.py's
                                                    #   deploy_service `platform` param, same vocabulary)
            "project": {"type": "string"},          # the GCP project the resource ACTUALLY lives in — the
                                                    #   cross-check teardown refuses on. Not a
                                                    #   secret; a coordinate, like `endpoint`.
            "region": {"type": "string"},           # the GCP region the resource lives in — the other half of
                                                    #   the tenant coordinate teardown resolves by.
                                                    #   Not a secret; a coordinate, like `project`.
            "service_account": {"type": "string"},  # cloud_run only: the runtime identity (`--service-account`)
                                                    #   — a redeploy must not silently switch it (1.7.0)
            "project_uuid": {"type": "string"},     # the mnem PROJECT this service was deployed FOR — the
                                                    #   third lineage edge beside owner (the operator) and
                                                    #   request (the authorization). `physical.app_registry`'s
                                                    #   project_uuid; the join the "no service unlinked to a
                                                    #   project" audit is computed over
            "code_book": {"type": "string"},        # the CODEBOOK this service was deployed FROM — the edge
                                                    #   that makes "which codebook is in production?"
                                                    #   answerable from the ledger, and the path segment
                                                    #   (deployments/…/<project>/<code_book>/) that makes it
                                                    #   undroppable
            "code_channel": {"type": "integer"},    # the channel the codebook lives on — carried so a reader
                                                    #   can fetch it without a chain lookup
            "runtime_class": {"type": "string"},    # cloudrun|vm janitor facet — DERIVED from
                                                    #   (platform, ae_env), never passed in
            "ae_env": {"type": "string"},           # app_engine only: standard|flex
            "ae_service": {"type": "string"},       # app_engine only: the AE service name (NOT "default"
                                                    #   unless explicitly opted into at request time)
            "ae_version": {"type": "string"},       # app_engine only: the deployed version id. Set once the
                                                    #   deploy returns it; --no-promote means a version can
                                                    #   exist while serving no traffic (the promotion step)
            # ---- 1.8.0: the observed half of a spec-driven deploy (read back from the platform) ----
            "service": {"type": "string"},          # the service's short name — the `<service>` placement
                                                    #   segment (one codebook, several services)
            "revision": {"type": "string"},         # the revision serving after the deploy
            "image_digest": {"type": "string"},     # the digest that revision runs (`sha256:…`)
            "release": {"type": "string"},          # the codebook release the image was built from
            "release_sources": {"type": "object",   # 1.9.0: {product: release} of each EXTRA source tree
                                "additionalProperties": {"type": "string"}},
            "env_names": {"type": "array", "items": {"type": "string"}},     # live env NAMES (never values)
            "secret_names": {"type": "array", "items": {"type": "string"}},  # live secret-env NAMES
            "traffic": {"type": "string"},          # `latest` or the pinned revision
            "spec": {"type": "object",              # the service_config this deploy applied
                     "properties": {"uuid": {"type": "string"}, "kuri": {"type": "string"}}},
            "previous_digests": {"type": "array", "items": {"type": "string"}},  # newest first — rollback
            "deploy_state": {"type": "string"},     # verified|drift (DEPLOY_STATES) — the read-back verdict
            "drift": {"type": "array", "items": {"type": "string"}},  # each spec↔live difference, when drift
        },
        "required": ["service_kind", "provider_ref", "status", "ingress", "runtime"],
    },
}


def build_cloudrun_service(service_kind: str, provider_ref: str, *, status: str = "running",
                           ingress: str = "private", endpoint: Optional[str] = None,
                           image: Optional[str] = None, state_book: Optional[str] = None,
                           owner: Optional[str] = None, request: Optional[str] = None,
                           secrets_ref: Optional[str] = None, mcp: bool = False,
                           public_host: Optional[str] = None, commissioned_by: Optional[str] = None,
                           shared: Optional[bool] = None, durability: Optional[str] = None,
                           platform: str = DEFAULT_DEPLOY_PLATFORM, ae_env: Optional[str] = None,
                           ae_service: Optional[str] = None, ae_version: Optional[str] = None,
                           project: Optional[str] = None, region: Optional[str] = None,
                           service_account: Optional[str] = None,
                           project_uuid: Optional[str] = None,
                           code_book: Optional[str] = None, code_channel: Optional[int] = None,
                           service: Optional[str] = None, revision: Optional[str] = None,
                           image_digest: Optional[str] = None, release: Optional[str] = None,
                           release_sources: Optional[dict] = None,
                           env_names: Optional[list] = None, secret_names: Optional[list] = None,
                           traffic: Optional[str] = None, spec: Optional[dict] = None,
                           previous_digests: Optional[list] = None, deploy_state: Optional[str] = None,
                           drift: Optional[list] = None,
                           name: Optional[str] = None, label: Optional[str] = None,
                           description: Optional[str] = None) -> dict:
    """A schema-valid `cloudrun_service` yObj. Closed vocabularies (service_kind / status / ingress)
    are checked HERE at build time and re-checked by the strict gate at filing. `uuid` is a
    deterministic uuid5 of the provider_ref, so re-commissioning the same service supersedes its
    record (one record per canonical id, versioned by the tree).

    `commissioned_by` attributes the infra to WHICH app requested it — an `app_id`, or the sentinel
    `physical.infra.PLATFORM` for the custodian's shared defaults (media, index). `shared=True` marks the
    default infra any app binds to (media/index); app-specific infra is `shared=False`. Together these are
    the infra ledger: every custodian service says which application commissioned it (`physical.infra`).

    `platform` ∈ DEPLOY_PLATFORMS selects WHERE it runs and defaults to `cloud_run`, so every existing caller
    keeps producing the same record apart from the now-explicit `platform`/`runtime_class` fields. Under
    `platform="app_engine"`, `ae_env` and `ae_service` are REQUIRED — the same two no-default params the
    request contract requires, re-checked here because the RECORD is what teardown and the reconcile act on,
    and neither can work without knowing the env (Flex holds a VM, Standard does not) or the service name.
    `ae_version` is optional: it is assigned BY the deploy, and under `--no-promote` a version legitimately
    exists while serving no traffic. `runtime` and `runtime_class` are DERIVED, never passed — so they cannot
    drift from `platform`.

    `project` is the GCP project the resource ACTUALLY lives in, and it exists so a teardown can be
    cross-checked rather than trusted. It is optional only because records filed before the field
    existed cannot have it; `physical.service_teardown.teardown_plan` REFUSES a delete whose caller-supplied
    project disagrees with the record's, and refuses one where neither side names a project at all — a `gcloud`
    invocation with no `--project` falls back to the ambient `gcloud config` project, and two tenants running a
    same-named `example-session` is all it takes for that to delete the wrong one. SHOULD be passed on every
    new record.

    `region` is the other half of that coordinate — the GCP region the resource lives in. `gcloud run services
    delete` resolves a service by (project, region) and, like `--project`, a missing `--region` falls back to
    the ambient `gcloud config` region. Stamping it here lets teardown resolve the service from the record
    alone. Optional for the same reason as `project` (older records lack it); SHOULD be passed on every new
    record.

    `project_uuid` is the mnem PROJECT this service was deployed FOR — the THIRD lineage edge, beside `owner`
    (which operator asked) and `request` (which leaf authorized it). Neither of those two answers "which
    project does this service belong to": one operator runs many projects, and the request's own project
    reference lives in free-form params nothing joins on. The operator's audit — no deployed service unlinked
    to a project — is computed over THIS field, so a deploy that knows its project SHOULD stamp it. Optional
    for the same reason as `project`/`region`: legacy records cannot have one, and a service without it is a
    finding for the audit to report rather than a write to refuse.

    `code_book` is the CODEBOOK this service was deployed FROM — the edge that answers "which codebook is
    running in production?", the question `deploy_service` already took the answer to and threw away. When it
    is present alongside `project_uuid`, `Inventory.file_cloudrun_service` files the record at
    `deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj`, so the edge is a PATH SEGMENT rather than
    a field a future signature can quietly stop threading. `code_channel` is the channel that codebook lives
    on, carried so a reader can fetch it without a chain lookup. Both optional, for the same reason as
    `project_uuid` — and NEVER defaulted: a missing codebook edge must stay visibly missing for
    `physical.app_fleet.fleet`'s `unlinked_services` to report it.

    The 1.8.0 observed fields (`service`, `revision`, `image_digest`, `release`, `env_names`, `secret_names`,
    `traffic`, `spec`, `previous_digests`, `deploy_state`, `drift`) are all optional and NEVER defaulted —
    they are what a spec-driven deploy READ BACK, so an absent one means "not observed", never a guess.
    `service` must be a safe placement segment (`service_segment_refusal`); `deploy_state` ∈ DEPLOY_STATES.
    `release_sources` (1.9.0) is `{product: release}` for each extra source tree a multi-source build used;
    `release` stays the primary codebook's alone."""
    if release_sources is not None and not (
            isinstance(release_sources, dict) and release_sources
            and all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in release_sources.items())):
        raise ValueError("release_sources must be a non-empty {product: release} map of strings")
    # The vocabularies, from the SAME checker `file_cloudrun_service` runs — no second copy of the rule.
    # Checked on the vocabulary-bearing fields BEFORE assembly rather than on the finished record, because
    # `runtime`/`runtime_class` are DERIVED from `platform` further down and a drifted platform would
    # KeyError out of the derivation before any check could speak.
    # `platform` is optional there because records filed before the field must stay re-fileable; a NEW record that
    # names none is the caller's mistake, said here rather than as a KeyError below (#534).
    if platform is None:
        raise ValueError(f"platform must be one of {DEPLOY_PLATFORMS}, not None")
    check_cloudrun_record({"service_kind": service_kind, "status": status, "ingress": ingress,
                           "platform": platform, "ae_env": ae_env, "deploy_state": deploy_state})
    if service is not None:
        refusal = service_segment_refusal(service)
        if refusal is not None:
            raise ValueError(refusal)
    if not provider_ref:
        raise ValueError("a cloudrun_service needs its canonical provider_ref")

    if platform == "app_engine":
        if ae_env not in AE_ENVS:
            raise ValueError(f"an app_engine cloudrun_service needs ae_env in {AE_ENVS} (got {ae_env!r}) — "
                             f"the janitor class depends on it (flex holds a VM continuously, standard "
                             f"scales to zero), so it cannot be inferred later")
        if service_account is not None:
            raise ValueError("service_account applies only to platform='cloud_run' — App Engine takes its "
                             "runtime identity from app.yaml, so it would be recorded but never true")
        if not ae_service:
            raise ValueError("an app_engine cloudrun_service needs ae_service (the App Engine service name) "
                             "— it is what teardown stops and what the footprint reconcile matches")
    else:
        stray = [f for f, v in zip(_AE_ONLY_FIELDS, (ae_env, ae_service, ae_version)) if v is not None]
        if stray:
            raise ValueError(f"{stray} apply only to platform='app_engine' (this record is "
                             f"platform={platform!r}) — they would be recorded but never read")

    provider_label = "Cloud Run" if platform == "cloud_run" else f"App Engine {ae_env}"
    yobj: dict = {
        "ytype": CLOUDRUN_YTYPE, "ytype_label": "Cloud Run Service",
        "name": name or provider_ref, "label": label or name or provider_ref,
        "description": description or f"{provider_label} {service_kind} ({ingress}): {provider_ref}",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"cloudrun:{provider_ref}")),
        "graph": [],
        "service_kind": service_kind, "provider_ref": provider_ref, "status": status,
        "runtime": _PLATFORM_RUNTIMES[platform], "ingress": ingress, "mcp": mcp,
        "platform": platform, "runtime_class": runtime_class_for(platform, ae_env),
    }
    for k, v in (("endpoint", endpoint), ("image", image), ("state_book", state_book),
                 ("owner", owner), ("request", request), ("secrets_ref", secrets_ref),
                 ("public_host", public_host), ("commissioned_by", commissioned_by),
                 ("shared", shared), ("durability", durability), ("project", project),
                 ("region", region), ("service_account", service_account),
                 ("project_uuid", project_uuid),
                 ("code_book", code_book), ("code_channel", code_channel),
                 ("service", service), ("revision", revision), ("image_digest", image_digest),
                 ("release", release), ("release_sources", release_sources), ("env_names", env_names), ("secret_names", secret_names),
                 ("traffic", traffic), ("spec", spec), ("previous_digests", previous_digests),
                 ("deploy_state", deploy_state), ("drift", drift),
                 ("ae_env", ae_env), ("ae_service", ae_service), ("ae_version", ae_version)):
        if v is not None:
            yobj[k] = v
    return yobj
