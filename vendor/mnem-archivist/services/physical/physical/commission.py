"""Commission = create + FILE, atomically — drift PREVENTION by construction (not detection).

The inventory book is the FRONT DOOR for commissioning infrastructure and the CHECKLIST for decommissioning
it: no code path creates or retires a resource without recording it in the SAME operation. So the book is
correct by construction and drift is the rare out-of-band escape (which the footprint audit backstop catches),
not the norm. The resource's CANONICAL provider id is the record's identity — set at creation, in a proper
identity field — so a live resource and its record can never diverge by a friendly-only name.

Two entry points, split by who runs the actual cloud action (the model the operator chose):
  - **`commission_*`** — for what the ARCHIVIST creates: it drives the create (an injected `provision`/`mint`
    callable — the gcloud/gsutil/keygen) and files the record in one call. You cannot obtain the resource
    without the record.
  - **`file_commissioned(manifest)`** — the CROSS-SKILL contract: the chain-deployment skill (which commissions
    the nodes/IPs/node-keys) hands back a manifest of what it created; the archivist files it all atomically.

Decommission is the mirror: `decommission` runs the teardown and only then files the record retired, so the
book DRIVES teardown and nothing is orphaned. The teardown-before-file ordering is deliberate and is documented
on `decommission` itself — the reverse order produced records that claimed a resource was gone
while it was still live and billing.
"""
from __future__ import annotations

from typing import Any, Callable, Optional


def infra_asset_id(yobj: dict) -> str:
    """The friendly asset id a record is filed + looked up under (the `put_asset` key convention) — its
    `name` (which commission sets to the canonical resource id), or `address` for an address record.

    PUBLIC because it is the KEY a record supersedes on, and a second caller had to know it. `put_asset`
    keys the leaf on this id, not on the yObj's `uuid`, so anything that files an infra record and expects a
    re-file to land on the SAME leaf has to derive the id the same way. the custodian's
    inventory tooling (the audit's filing arm) is that caller; a private copy of this one line there would be a
    second
    identity rule that can drift from the one the write path uses, and the drift would show up as a
    duplicate record rather than as an error."""
    return yobj.get("name") or yobj.get("address") or yobj["uuid"]


def file_infra_asset(inventory: Any, yobj: dict, *, signer: Any) -> str:
    """File one built infra yObj under its asset id. Returns the leaf kuri. Files only — `put_asset`
    appends to the pending changelog and the CALLER anchors (file many, anchor once)."""
    return inventory.put_asset(infra_asset_id(yobj), yobj, signer=signer)


def build_infra_yobj(kind: str, subtype: str, resource_id: Optional[str] = None, **extra) -> dict:
    """Build the right infra yObj for a commissioned resource, placing its CANONICAL id in the natural
    identity field so live↔book matching is exact:
      storage → `name` (the bucket/disk id)   · device → `name` + `provider_ref` (the VM's provider id)
      service → `endpoint` (the IP/URL)        · credential → `fingerprint` (the key fingerprint)
      location → `name`. `kind` selects the builder; `subtype` is its `*_kind`; `extra` passes any other
    builder field through."""
    from content.credential import build_credential
    from content.device import build_device
    from content.location import build_location
    from content.service import build_service
    from content.storage import build_storage

    if kind == "storage":
        return build_storage(subtype, name=extra.pop("name", None) or resource_id, **extra)
    if kind == "device":
        return build_device(subtype, name=extra.pop("name", None) or resource_id,
                            provider_ref=extra.pop("provider_ref", None) or resource_id, **extra)
    if kind == "service":
        return build_service(subtype, endpoint=extra.pop("endpoint", None) or resource_id, **extra)
    if kind == "credential":
        return build_credential(subtype, fingerprint=extra.pop("fingerprint", None) or resource_id, **extra)
    if kind == "location":
        return build_location(subtype, name=extra.pop("name", None) or resource_id, **extra)
    raise ValueError(f"unknown infra kind {kind!r} (expected storage/device/service/credential/location)")


def file_commissioned(inventory: Any, manifest: list, *, signer: Any, committed_at: str) -> list:
    """The cross-skill commission contract: file EVERYTHING in `manifest` into the inventory in one atomic
    operation, then anchor once. Each entry is `{"kind": storage|device|service|credential|location,
    "subtype": <the *_kind>, "id": <canonical provider id>, ...builder fields}`. Returns the filed kuris. The
    chain-deployment skill returns such a manifest of the nodes/IPs/keys it commissioned; the archivist calls
    this so what was created and what is recorded can never drift apart."""
    kuris = []
    for entry in manifest:
        yobj = build_infra_yobj(entry["kind"], entry.get("subtype", "other"), entry.get("id"),
                                **{k: v for k, v in entry.items() if k not in ("kind", "subtype", "id")})
        kuris.append(file_infra_asset(inventory, yobj, signer=signer))
    if manifest:
        inventory.anchor(signer=signer, committed_at=committed_at)
    return kuris


def commission_storage(inventory: Any, *, storage_kind: str, signer: Any, committed_at: str,
                       provision: Optional[Callable[[], str]] = None, resource_id: Optional[str] = None,
                       **fields) -> dict:
    """Commission a byte-holder (a cloud bucket, a disk) AND record it, atomically. If `provision` is given it
    runs FIRST — the actual cloud create (gcloud/gsutil), returning the resource's canonical id/ref — so the
    bucket is created and filed as one operation; you cannot get the bucket without the record. The canonical
    id becomes the record's `name`. Anchors. Returns the storage yObj."""
    rid = provision() if provision is not None else resource_id
    yobj = build_infra_yobj("storage", storage_kind, rid, **fields)
    file_infra_asset(inventory, yobj, signer=signer)
    inventory.anchor(signer=signer, committed_at=committed_at)
    return yobj


def commission_credential(inventory: Any, *, credential_kind: str, signer: Any, committed_at: str,
                          mint: Optional[Callable[[], str]] = None, fingerprint: Optional[str] = None,
                          **fields) -> dict:
    """Commission a secret (a node key, a TLS key, a service-account key) AND record its CUSTODY, atomically.
    If `mint` is given it runs FIRST — generate the key, returning its NON-secret fingerprint (never the bytes;
    `build_credential` has no parameter for them, so a raw key cannot enter the record). Anchors. Returns the
    credential yObj. So a minted key is inventoried the moment it exists — the exact gap that stranded three
    live keys uninventoried."""
    fp = mint() if mint is not None else fingerprint
    yobj = build_infra_yobj("credential", credential_kind, fp, **fields)
    file_infra_asset(inventory, yobj, signer=signer)
    inventory.anchor(signer=signer, committed_at=committed_at)
    return yobj


def commission_cloudrun(inventory: Any, *, service_kind: str, signer: Any, committed_at: str,
                        provision: Optional[Callable[[], Any]] = None,
                        provider_ref: Optional[str] = None, endpoint: Optional[str] = None,
                        state_book: Optional[str] = None, owner: Optional[str] = None,
                        request: Optional[str] = None, image: Optional[str] = None,
                        secrets_ref: Optional[str] = None, ingress: str = "private",
                        mcp: bool = False, project: Optional[str] = None,
                        region: Optional[str] = None, project_uuid: Optional[str] = None,
                        **fields) -> dict:
    """Commission a Cloud Run SERVICE/APPLICATION and record it, atomically — "no cloud run away".
    If `provision` is given it runs FIRST — the actual deploy
    (`gcloud run deploy …`), returning the service's canonical id (a str) or a dict
    `{"provider_ref": …, "endpoint": <run.app URL>}` — so the service exists and is filed as ONE
    operation; you cannot obtain the Cloud Run URL without the record.

    The record is a book-local `cloudrun_service` yObj (`physical.cloudrun`, the agent pattern):
    `provider_ref` is the canonical identity the footprint reconcile matches; `state_book` is where
    durable state lives (stateless container, rebuilds on cold start); `owner`/`request` trace the
    service to the operator + the request that authorized it; `secrets_ref` points at the sealed
    secrets yObj (custody, never bytes); `ingress` ∈ private|members|public. `project`/`region` stamp the
    GCP tenant coordinate onto the record so a later teardown resolves the service from the record alone
    (no operator `--project`/`--region` override); pass them wherever the deploy target is known.
    `project_uuid` is the THIRD lineage edge — which mnem PROJECT the service belongs to, the join the
    "no deployed service unlinked to a project" audit is computed over. Filed via `file_cloudrun_service`
    (strict gate; defines the book-local type on first use). Returns the service yObj.

    RE-COMMISSIONING THE SAME SERVICE SUPERSEDES ITS RECORD RATHER THAN DUPLICATING IT: the yObj `uuid` is a
    deterministic `uuid5` of `provider_ref`, and `file_cloudrun_service` shards on that uuid, so a redeploy
    lands on the SAME leaf and files a new version there. This is what makes deploy-through-commission safe
    to run for both first deploys and redeploys — there is no create-vs-update branch to get wrong."""
    from .cloudrun import build_cloudrun_service

    # A dict `provision` may also return RECORD FIELDS THE DEPLOY ONLY LEARNS BY DOING — App Engine's
    # `ae_version` (assigned by gcloud, unknowable before the deploy runs), an image digest, a resolved
    # endpoint. They arrive here rather than in a follow-up re-file BECAUSE of the atomicity this function
    # exists for: filing the record and then patching it with what the deploy returned is exactly the
    # two-step that can half-fail, and the half that fails is the one carrying the identity a teardown needs
    # (`ae_version` names the thing App Engine actually stops).
    #
    # They OVERRIDE the caller's `fields`, because the deploy is the fact and the caller's value was at best
    # a prediction. `build_cloudrun_service`'s keyword signature is the wall on what may be returned: an
    # unknown key is a TypeError here, not a silently-recorded stray field.
    provisioned: dict = {}
    if provision is not None:
        out = provision()                               # the actual cloud deploy, FIRST
        if isinstance(out, dict):
            provider_ref = out.get("provider_ref") or provider_ref
            endpoint = out.get("endpoint") or endpoint
            provisioned = {k: v for k, v in out.items()
                           if k not in ("provider_ref", "endpoint") and v is not None}
        else:
            provider_ref = out
    # THE NAMED PARAMETERS GET THE SAME RULE AS `fields`: a deploy-learned value wins. They are merged into ONE
    # mapping before the call, never passed beside `**provisioned` — passing `image=image` next to a provision
    # result that also carries `image` (the spec path reads the serving repo@digest back from the live service)
    # is a TypeError raised AFTER the cloud deploy ran, so the service changed and its record was never filed
    # (seen on a live deployment). `ingress` used to be popped by hand; every named field is now.
    named = {"ingress": ingress, "endpoint": endpoint, "image": image, "state_book": state_book,
             "owner": owner, "request": request, "secrets_ref": secrets_ref, "mcp": mcp,
             "project": project, "region": region, "project_uuid": project_uuid}
    yobj = build_cloudrun_service(service_kind, provider_ref or "", **{**named, **fields, **provisioned})
    # REGISTER-OR-UPGRADE, not if-absent-only. The old `try resolve / except NotInTree` here is exactly why
    # bumping `CLOUDRUN_LOCAL_TYPE`'s `$version` was inert: a custodian inventory that
    # already held the type NEVER learned a new property, and `file_cloudrun_service`'s strict validation
    # (against that book's own copy) then rejected the first record carrying it. `file_cloudrun_service` now
    # ensures the type itself, so this call is belt-and-braces for the record-only paths — and version-aware.
    inventory.ensure_cloudrun_type(signer=signer, committed_at=committed_at)
    inventory.file_cloudrun_service(yobj, signer=signer, committed_at=committed_at)
    return yobj


def commission_domain_mapping(inventory: Any, *, host: str, resource_id: str, root_domain: str,
                              signer: Any, committed_at: str, tier: str = "testnet",
                              provision: Optional[Callable[[], Any]] = None,
                              target: Optional[str] = None, mapping_kind: Optional[str] = None,
                              dns_record_id: Optional[str] = None,
                              held_domains: Optional[set] = None,
                              custodian_override: bool = False, **fields) -> dict:
    """Commission a `host → resource` mapping under the custodian's own root domain AND record it,
    atomically — the DOMAIN twin of `commission_cloudrun`. If `provision` is given it runs FIRST — the
    actual DNS act (e.g. `CloudflareZone.create_cname`), returning the `dns_record_id` (a str) or a dict
    `{"dns_record_id": …, "target": …}` — so the DNS record is created and filed as ONE operation.

    The record is a book-local `domain_mapping` yObj (`physical.domain_mapping`): `tier` DEFAULTS
    `testnet` (freely mutable); promotion to `mainnet` FREEZES the (host → resource_id) binding
    permanently. The PERMANENCE GATE (`check_mapping_change`) is enforced by `file_domain_mapping` at
    file time — re-map/retire/demote of a mainnet host RAISES `DomainMappingError`. `held_domains`
    (the custodian's DNS-controlled apexes) scopes the write to a root the custodian actually holds —
    the caller SHOULD pass it. Filed via `file_domain_mapping` (strict gate + permanence gate; defines
    the book-local type on first use). Returns the mapping yObj.

    `owner` rides in `fields` and is WHOSE binding this is — pass it, always. Without it every host this
    function creates reads owner-UNKNOWN to the next write, so the occupancy wall refuses the owner's own
    re-publish while the unknown-owner population it exists to protect keeps growing.

    `custodian_override` is the escape from the OCCUPANCY gate alone, for the custodian's own acts (see
    `Inventory.file_domain_mapping`). It is an argument, never a record field, and a fulfilment that is
    acting on an operator's ask must not pass it."""
    from .domain_mapping import build_domain_mapping

    if provision is not None:
        out = provision()                               # the actual DNS act, FIRST
        if isinstance(out, dict):
            dns_record_id = out.get("dns_record_id") or dns_record_id
            target = out.get("target") or target
        else:
            dns_record_id = out or dns_record_id
    yobj = build_domain_mapping(host, resource_id, root_domain, tier=tier, target=target,
                                mapping_kind=mapping_kind, dns_record_id=dns_record_id, **fields)
    # REGISTER-OR-UPGRADE, not if-absent-only — the same correction `commission_cloudrun` got. The
    # `try resolve / except NotInTree` this replaces defined the type on a book that lacked it and did
    # NOTHING for a book that already held an OLDER copy, so a `$version` bump never reached an existing
    # custodian inventory and `file_domain_mapping`'s strict validation then rejected the first record
    # carrying the new property. `file_domain_mapping` ensures the type itself now, so this is
    # belt-and-braces — and version-aware.
    inventory.ensure_domain_mapping_type(signer=signer, committed_at=committed_at)
    inventory.file_domain_mapping(yobj, signer=signer, committed_at=committed_at,
                                  held_domains=held_domains,
                                  custodian_override=custodian_override)
    # Return what was FILED, not what was built. The write path resolves fields the caller left unstated —
    # a `resource_kind` and a `managed_externally` inherited from the record this one supersedes — so the
    # built dict can differ from the ledger's copy in exactly the fields a reader would act on. Reporting
    # `managed_externally` absent while the book holds `True` is reporting something that is not there.
    return inventory.domain_mapping_for(yobj["host"]) or yobj


def commission_held_domain(inventory: Any, *, apex: str, signer: Any, committed_at: str,
                           verify: Optional[Callable[[], Any]] = None, dns_provider: str = "cloudflare",
                           zone_id: Optional[str] = None, credentials: Optional[dict] = None,
                           email: Optional[dict] = None, **fields) -> dict:
    """Commission a HELD apex (register a domain the custodian actually controls) AND record it, atomically
    — the twin of `commission_domain_mapping` for the apex itself. If `verify` is given it runs FIRST — the
    zone-control PROOF (e.g. `GET /zones?name=<apex>` via the provider token) — and may return a dict
    `{"zone_id": …}` (or a str zone_id) that fills `zone_id`, so control is proven and the record is filed as
    ONE operation.

    The record is a book-local `held_domain` yObj (`physical.held_domain`): `status` DEFAULTS `active`;
    releasing it later is REFUSED while ACTIVE MAINNET mappings sit under the apex (the release wall in
    `file_held_domain` → `check_held_domain_change`). Filed via `file_held_domain` (strict gate + release
    wall; defines the book-local type on first use). Returns the held_domain yObj."""
    from content.book_local_types import local_type_path
    from content.navigate import NotInTree
    from .held_domain import build_held_domain

    if verify is not None:
        out = verify()                                  # the zone-control proof, FIRST
        if isinstance(out, dict):
            zone_id = out.get("zone_id") or zone_id
        elif out:
            zone_id = out or zone_id
    yobj = build_held_domain(apex, dns_provider=dns_provider, zone_id=zone_id,
                             credentials=credentials, email=email, **fields)
    try:                                                # first use defines the book-local type
        inventory._tree.resolve(local_type_path("held_domain"))
    except NotInTree:
        inventory.define_held_domain_type(signer=signer, committed_at=committed_at)
    inventory.file_held_domain(yobj, signer=signer, committed_at=committed_at)
    return yobj


def commission_apex_offer(inventory: Any, *, apex: str, offered: bool, signer: Any,
                          committed_at: str) -> dict:
    """PUT AN APEX ON OFFER to operators, or WITHDRAW that offer — the write half of the supply valve
    (`held_domain.restate_offer` is the rule). Reads the apex's CURRENT record, re-states it with the new
    `offered_to_operators`, files it. Returns the filed yObj. Raises `HeldDomainError` for an apex this
    custodian holds no record of, a non-bool `offered`, or a released apex.

    **WHY THIS IS ITS OWN OPERATION AND NOT A `commission_held_domain` KWARG.** It is both — the kwarg exists
    too (`build_held_domain` takes `offered_to_operators`, and `attach_apex` now states it), because an apex
    ACQUIRED FOR operators should be offerable in the act that acquires it rather than in a second one nobody
    remembers to perform. What the kwarg cannot be is the ONLY handle, for two reasons that are both about
    TIME: a custodian may hold an apex for months before deciding to offer it, and must be able to WITHDRAW
    an offer. Expressed through the acquisition path, both become a full re-file — every field of the record
    restated correctly from memory, or lost (see `restate_offer`). Withdrawal in particular has no acquisition
    to ride on at all: "re-attach this apex I already hold, but with the offer off" is a sentence about
    attaching that means something else entirely.

    It reads `include_released=True` so a RELEASED apex reaches `restate_offer`'s status refusal — which says
    what is actually wrong — rather than this function's not-held one, which would send the custodian looking
    for a record that is sitting right there."""
    from .domain_mapping import normalize_host
    from .held_domain import HeldDomainError, restate_offer

    norm = normalize_host(apex or "")
    existing = next((r for r in inventory.list_held_domains(include_released=True)
                     if normalize_host(r.get("apex") or "") == norm), None) if norm else None
    if existing is None and not norm:
        raise HeldDomainError("commission_apex_offer needs the apex it is offering")
    yobj = restate_offer(existing, offered=offered)
    inventory.file_held_domain(yobj, signer=signer, committed_at=committed_at)
    return yobj


def commission_email_route(inventory: Any, *, address: str, principal: str,
                           root_domain: Optional[str] = None, signer: Any, committed_at: str,
                           **fields) -> dict:
    """Commission an email address→principal route AND record it, atomically — the custodian-DIRECT issuance
    path (no request; the twin of `commission_held_domain` for an address). Resolves the held apex the
    address sits under: `root_domain` is used when given, else DERIVED from the ACTIVE `held_domain` record
    whose `email.mail_domain` matches the address's domain (the same resolution `fulfil_issue_email_address`
    uses) — no such record RAISES `EmailRouteError` (the mail_domain is not email-enabled on any held apex).

    The record is a book-local `email_route` yObj (`physical.email_route`): `status` DEFAULTS `active`;
    re-mapping a LIVE address to a DIFFERENT principal is REFUSED (the redirection wall in `file_email_route`
    → `check_route_change`). Filed via `file_email_route` (strict gate + redirection wall + held-apex
    scoping; defines the book-local type on first use). Returns the email_route yObj."""
    from content.book_local_types import local_type_path
    from content.navigate import NotInTree
    from .email_route import EmailRouteError, build_email_route, normalize_address
    from .domain_mapping import normalize_host

    if root_domain is None:
        mail_domain = normalize_address(address).partition("@")[2]
        for rec in inventory.list_held_domains():
            email = rec.get("email") or {}
            if normalize_host(email.get("mail_domain") or "") == mail_domain:
                root_domain = rec.get("apex")
                break
        if root_domain is None:
            raise EmailRouteError(
                f"cannot resolve a held apex for {address!r}: mail_domain {mail_domain!r} not "
                f"email-enabled on any held apex (pass root_domain explicitly, or enable it)")
    yobj = build_email_route(address, principal, root_domain=root_domain, **fields)
    try:                                                # first use defines the book-local type
        inventory._tree.resolve(local_type_path("email_route"))
    except NotInTree:
        inventory.define_email_route_type(signer=signer, committed_at=committed_at)
    inventory.file_email_route(yobj, signer=signer, committed_at=committed_at)
    return yobj


def retire_with_teardown(record: dict, *, status: str, file: Callable[[dict], Any],
                         teardown: Optional[Callable[[dict], Any]] = None,
                         dry_run: Optional[bool] = None,
                         check: Optional[Callable[[dict], None]] = None) -> tuple:
    """THE RETIREMENT ORDERING, stated ONCE — `(would_be_record, filed)`.

    Three rules, all of them paid for by review, and every one of them a rule about WHEN rather than about
    what a record contains: (1) the would-be record is checked against its own type's vocabulary UP FRONT,
    while the resource is still up; (2) the teardown — the risky, irreversible step — runs BEFORE the write;
    (3) `dry_run` is INFERRED from `teardown.dry_run` when not passed, and a dry run files nothing while
    still returning the plan.

    IT EXISTS BECAUSE THERE WERE TWO DERIVATIONS AND THE LIVE ONE WAS THE COPY.
    `physical.commission.decommission` carried all three and had no caller;
    `bootstrap.app_decommission.decommission_app` — reached by `ops/app.py cmd_decommission`, the path an
    operator actually runs — reimplemented (2) and (3) inline and had neither (1) nor the dry-teardown
    refusal, its own comment naming `decommission` as the sequence it was copying.

    THE TWO CANNOT SIMPLY BE MERGED AT THE RECORD LAYER, which is why this is an extracted CORE and not one
    calling the other. `decommission` reads through `PrincipalBook.get_asset` and writes through
    `file_infra_asset` → `put_asset`, i.e. the seven-folder infra taxonomy. A `cloudrun_service` record is
    reachable by NEITHER: `cloudrun`/`deployments` are in `inventory.NON_INFRA_TOP`, so `_reseed` never puts
    those leaves in `_paths` and `get_asset` raises `KeyError`; and `cloudrun_service` has no entry in the
    inventoryBook taxonomy's `ytype_folder`, so `folder_for` — under `reject_unmapped_ytype` — raises
    `TaxonomyError`. Its records live at a (project, codebook) placement with a supersede set that
    `put_asset` knows nothing about. So what the two paths genuinely share is the ORDERING and nothing below
    it, and the read/write seam is the caller's.

    `file(record)` performs the write AND whatever anchoring that write path owns — `decommission` anchors
    explicitly, `file_cloudrun_service` anchors itself. This function never anchors: a core that decided
    that would be deciding a thing only the write path knows.

    `check(record)` is the type's vocabulary checker, and it is a SEAM for the reason `content.record_vocab`
    states as its own design: a GENERIC writer asks the registry (`check_record_vocabulary`, the default
    here), and a type's OWN filer names its checker DIRECTLY (`check_cloudrun_record`). `cloudrun_service`
    is deliberately not in the registry, so defaulting both callers to the registry lookup would leave the
    app path with the up-front check silently doing nothing — a guard that is registered, green, and inert.
    """
    from content.record_vocab import check_record_vocabulary

    if dry_run is None:
        dry_run = bool(getattr(teardown, "dry_run", False))
    record = dict(record)
    record["status"] = status
    (check or check_record_vocabulary)(record)   # BEFORE the teardown — the resource is still up if this raises
    if dry_run:
        # Nothing is filed. The teardown still runs iff IT is dry too, so an operator gets the plan back; a
        # wet teardown under dry_run=True is refused rather than silently skipped, because "dry" that issues
        # real deletes is the more dangerous surprise of the two.
        if teardown is not None:
            if not bool(getattr(teardown, "dry_run", False)):
                raise ValueError(
                    "retirement asked for dry_run=True was given a teardown that is NOT itself a dry run — "
                    "running it would issue real deletes under a call the operator asked to be inert. Build "
                    "the teardown with make_platform_teardown(..., dry_run=True), or drop dry_run here.")
            teardown(record)
        return record, False
    if teardown is not None:
        teardown(record)                                # the RISKY, irreversible step — first, and it may raise
    file(record)                                        # the MUTATION — only once the teardown actually landed
    return record, True


def decommission(inventory: Any, asset_id: str, *, status: str, signer: Any, committed_at: str,
                 teardown: Optional[Callable[[dict], Any]] = None, dry_run: Optional[bool] = None) -> dict:
    """Retire a commissioned resource — the mirror of commission. Reads the record, marks it retired (`status`
    — the type's terminal state, e.g. storage `decommissioned`, credential `revoked`), runs the injected
    `teardown(record)` (the actual cloud delete), and only THEN re-files the record (a new version at the same
    leaf; the version trail records the retirement) and anchors. The book DRIVES teardown: iterate the records,
    decommission each — nothing is deleted that the book doesn't know.

    Reachable as the `retire_infra_record` custodian tool — the mirror of `file_infra_record`, which
    filed an infra record as a primary act while nothing could retire one. The ORDERING below is
    `retire_with_teardown`, shared with `bootstrap.app_decommission`; what stays here is the seven-folder
    read/write pair it is the ordering OF.

    **THE RISKY STEP RUNS BEFORE THE MUTATION**, reversed from the original order by a review, and it is
    the same bug class paid for before: mutate-then-risk. Retiring first meant a teardown that raised for any
    reason — a stale `ae_version`, a version already stopped, a permission gone — left the book saying the
    resource was gone while it was still up and still billing, and `physical.footprint` reported that state as
    correctly filed. Whichever way a partial failure now lands, the book errs toward claiming a resource that
    might not exist (reported `stale`) rather than disclaiming one that does (which nothing reported at all).

    `dry_run=True` mutates NOTHING — it returns the would-be record without filing or anchoring, and runs the
    teardown only if that teardown is itself dry. It is INFERRED from `teardown.dry_run` when not passed
    (`physical.service_teardown.make_platform_teardown` sets it), because the footgun the review found was
    exactly a caller who set dry_run on the teardown and got a run that touched no cloud and permanently retired
    the record anyway. A half-dry run is not something this function will assemble.

    The record handed to `teardown` carries the NEW status, so the callable sees the record as it is about to be
    filed — the plan is built from platform/ids/project, none of which the status affects.

    **AN UNFILEABLE STATUS IS REFUSED WHILE THE RESOURCE IS STILL UP.** Teardown-before-file is right for a
    teardown that FAILS — the book then errs toward claiming a resource that might not exist, which the
    footprint reports, rather than disclaiming one that does, which nothing reports. It is exactly wrong for
    a write we can already know will be refused: running the delete first and only then discovering that the
    status is not in the record type's vocabulary leaves the resource gone, the book saying `active`, and no
    trace that a teardown ran. A refusal is only containment if it fires before the thing it refuses, so the
    would-be record is checked against its own type's vocabulary UP FRONT, through the same
    `content.record_vocab` hook the write itself will run. A type that declares no vocabulary is unaffected,
    and this can never refuse a record the file would have accepted — it IS the file's check, run early."""

    def _file(rec: dict) -> None:
        file_infra_asset(inventory, rec, signer=signer)
        inventory.anchor(signer=signer, committed_at=committed_at)

    record, _filed = retire_with_teardown(inventory.get_asset(asset_id), status=status, file=_file,
                                          teardown=teardown, dry_run=dry_run)
    return record
