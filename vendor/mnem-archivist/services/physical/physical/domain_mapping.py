"""The `domain_mapping` yType — the BOOK-LOCAL record of a `host → resource` mapping the custodian
runs under its own root domain. The twin of the
`cloudrun_service` record (physical.cloudrun): the AGENT pattern applied to DOMAINS — a book-local
type in the custodian's `/.ytypes/`, records in their own `domain_mappings/` area (alongside, never
inside, the 7 infra folders — the census ignores it).

**The custodian controls the root domain, so its inventory book is the AUTHORITY over what URL points
where.** The deployment registry's `domain:` field + the live DNS records become PROJECTIONS of these
book records — not a parallel truth. One mapping per host: the `uuid` is a deterministic uuid5 of the
normalized (lowercased) FQDN, so re-filing the same host SUPERSEDES its record (the tree versions it).

**Every cname under a custodian apex is a RECORD** — including the ones the custodian does NOT run.
`managed_externally=True` says "this host exists under my apex and is someone else's"; it is a CLAIM,
with an author and a date, never an absence. An absence is indistinguishable from an oversight, so the
audit can only state completeness (`audit_cnames`) because the two dispositions are exhaustive:
`managed_externally=false` ∪ `managed_externally=true` = every mapping.

**`service_yobj` is a HINT, never a claim.** It is the internal path of the service record a cname
resolves to (`/deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj`), stored rather than
derived because the deployment placement made the path uncomputable from `resource_id` alone — it now
contains the `project_uuid` and `code_book` a domain lookup is TRYING to discover. Storing it restores
the one-hop `cname → service` walk. The cost is staleness: a redeploy from a different codebook moves
the service and the stored path stops resolving. So a reader that finds nothing at `service_yobj` MUST
fall back to the `resource_id` scan (`Inventory.service_for_mapping`) rather than conclude the service
is gone, and a mapping whose hint resolves to nothing is its own audit finding. A stale pointer that
reads as authoritative is the failure this record exists to prevent.

**The load-bearing invariant is the PERMANENCE GATE** (`mapping_change_refusal`, enforced at FILE time
in `PrincipalBook.file_domain_mapping`, re-checked there — not merely at build): a mapping DEFAULTS to
`tier="testnet"` and is freely mutable (dev re-maps at will), but **promotion to `tier="mainnet"`
FREEZES the (host → resource_id) binding PERMANENTLY** — a mainnet URL can never be re-mapped, retired,
or demoted. Promotion is one-way. This is the x:enum-is-unenforced discipline: the closed vocabularies
AND the permanence rule are re-checked at the decision (file) time, not trusted from the build.

**EVERY rule this module enforces on a WRITE is reached through ONE derivation** — `resolve_mapping_write`,
which holds the carry-forwards, the gates, and the ORDER between them, and which the write path consumes
rather than re-stages. That is a structural answer to a measured problem: across five review rounds on
this surface the logic of each check was right nearly every time and the PLACEMENT kept breaking (a type
leaf written by a rejected write, a refusal that fired after the deploy, a vocabulary check standing
where it had no authority over the write). Read that function before moving anything here.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Callable, Optional
from uuid import UUID, uuid5

DOMAIN_MAPPING_YTYPE = "/ytypes/domain_mapping/"
DOMAIN_MAPPING_FOLDER = "domain_mappings"
_UUID_NAMESPACE = UUID("d0a1b2c3-4d5e-4f60-a1b2-c3d4e5f60718")

# tiers — DEFAULT testnet (mutable); mainnet is IMMUTABLE +
# append-only. Promotion testnet→mainnet is one-way; once mainnet, the URL binding is permanent.
TIERS = ("testnet", "mainnet")
# lifecycle — a mapping is `active` or `retired` (testnet only; a mainnet mapping can never be retired).
# Retiring keeps the record (append-only), it never hard-deletes.
STATUSES = ("active", "retired")
# how the mapping is realized in DNS — a PROJECTION descriptor, not a security wall. Optional.
#
# `appengine_domain_mapping` is its own member rather than being folded into `domain_mapping`, because App
# Engine's mechanism is genuinely different: `gcloud app domain-mappings create` plus a DNS-ONLY CNAME to
# `ghs.googlehosted.com` and domain verification — and, whenever the target service is not `default`, a
# `dispatch.yaml` rule as well (physical.appengine.merge_dispatch_rule). Forcing it into `proxied_cname`
# would be actively wrong: a PROXIED CNAME 404s against a host-routed
# backend, which is exactly what App Engine is.
MAPPING_KINDS = ("proxied_cname", "domain_mapping", "a_record", "appengine_domain_mapping")

# WHAT `resource_id` IS. It has always been an untyped union of three different things — a
# `cloudrun_service` `provider_ref`, a book uuid, or a bare service endpoint — with nothing on the record
# saying which, so every reader guessed from the shape of the string. `resource_kind` is the
# discriminator. `service` covers both deploy platforms for the same reason ONE `cloudrun_service` record
# type does (physical.cloudrun): the platform is the service record's business, not the cname's.
RESOURCE_KINDS = ("service", "book", "endpoint")
# The reading of an ABSENT `resource_kind` — every record filed before the field existed. Deliberately NOT
# a member of `RESOURCE_KINDS`, so it can never be WRITTEN: it is what a reader concludes, not a claim a
# record makes. Never inferred from the shape of `resource_id` — a guess that happens to be right is
# indistinguishable from one that is wrong, and the whole point of the discriminator is to stop guessing.
RESOURCE_KIND_UNKNOWN = "unknown"

# THE CLOSED VOCABULARIES, AS DATA. One table, read by the record rules (`mapping_record_refusal`) and by
# the retire escape (`retire_carry`), so "which values may a record carry" is stated once rather than
# restated wherever someone needs the answer. Each entry is `(field, allowed, optional)` — an optional
# field may be ABSENT, never wrong.
#
# `x:enum` is an EXTENSION keyword that jsonschema IGNORES, so this table is the only enforcement any of
# these vocabularies has. What that cost when it was enforced at build time only is written out in
# `mapping_record_refusal`.
_CLOSED_VOCABULARIES = (
    ("tier", TIERS, False),
    ("status", STATUSES, False),
    ("mapping_kind", MAPPING_KINDS, True),
    ("resource_kind", RESOURCE_KINDS, True),
)


def resource_kind_of(record: dict) -> str:
    """What `resource_id` names on this mapping — a `RESOURCE_KINDS` member, or `RESOURCE_KIND_UNKNOWN`
    for a record filed before the discriminator existed. NEVER inferred from `resource_id` itself."""
    kind = record.get("resource_kind")
    return kind if kind in RESOURCE_KINDS else RESOURCE_KIND_UNKNOWN


def is_externally_managed(record: dict) -> bool:
    """Does the custodian disclaim this cname? Absent reads FALSE: every mapping filed before the field
    existed was one the custodian itself created (`commission_domain_mapping` is the only writer), so
    false is what those records actually mean — this is a legacy-tolerant read, not a default disposition
    for new records, which state it explicitly."""
    return bool(record.get("managed_externally"))


# THE READING OF AN ABSENT `owner`. Deliberately NOT the empty string and NOT a member of any vocabulary,
# so it can never be WRITTEN: like `RESOURCE_KIND_UNKNOWN`, it is what a reader CONCLUDES, never a claim a
# record makes. And unlike `is_externally_managed`'s absent-reads-false, an absent owner may NOT degrade to
# a permissive default — see `owner_of`.
OWNER_UNKNOWN = None


def owner_of(record: dict) -> Optional[str]:
    """WHOSE this cname is — the principal who asked for the binding — or `OWNER_UNKNOWN` for a record
    filed before the field existed. Normalized to None for any empty value, and STRIPPED.

    THE STRIP IS HALF OF A COMPARISON AND MUST NOT BE THE ONLY HALF. `host_occupancy` compares this
    against `(claimant or "").strip()`; while this side was returned un-normalized, an incumbent recorded
    as `' alice '` did NOT match claimant `'alice'` — so naming the incumbent WITH PADDING filed a record
    that read as somebody else's owner, was refused for nobody, and locked the true owner out of their own
    host in one write. A rule that normalizes one operand is not a rule about equality. `build_domain_mapping`
    strips at build time and `mapping_record_refusal` refuses a padded value at file time, so a record on the
    book cannot carry one; this strip covers the records filed before those existed.

    ABSENT MEANS UNKNOWN, NEVER UNOWNED, and that asymmetry with `is_externally_managed` is the point.
    That function's absent-reads-FALSE is safe because false is what those records actually MEANT: the
    custodian created every one of them. There is no equivalent fact here — a legacy mapping's requester
    was genuinely never recorded — so reading absence as "nobody owns it" would manufacture the one answer
    that lets a host be taken. `carry_forward_disposition`'s own history is the warning: an omitted
    `managed_externally` degraded to a positive `False`, which "ASSERTING ownership of a host the custodian
    had explicitly disclaimed, silently, on the primary publish path". An absent owner is a question, and
    `host_occupancy` answers it by refusing rather than by guessing."""
    owner = record.get("owner")
    return owner.strip() if isinstance(owner, str) and owner.strip() else OWNER_UNKNOWN


# The occupancy verdicts. A host is not merely "mapped or not" — the question a publish has to ask is
# whether the binding that exists is the ASKER'S, and there are more answers than yes and no.
HOST_FREE = "free"                    # no record, or a retired one — takeable
HOST_YOURS = "yours"                  # a live record whose owner IS the claimant
HOST_HELD_BY_OTHER = "held_by_other"  # a live record owned by someone else
HOST_OWNER_UNKNOWN = "owner_unknown"  # a live record whose owner was never recorded (every legacy mapping)
HOST_DISCLAIMED = "disclaimed"        # the custodian says this host is not theirs — NOT occupancy's call
OCCUPANCY_VERDICTS = (HOST_FREE, HOST_YOURS, HOST_HELD_BY_OTHER, HOST_OWNER_UNKNOWN, HOST_DISCLAIMED)


def host_occupancy(existing: Optional[dict], claimant: Optional[str]) -> str:
    """May `claimant` take this host? An `OCCUPANCY_VERDICTS` member, answerable with NO proposed record —
    which is the whole reason it exists as its own question rather than as an early call to the permanence
    gate.

    **WHY THE PERMANENCE GATE CANNOT ANSWER THIS.** `mapping_change_refusal` compares the new record's
    `resource_id` to the existing one, so it needs the write in hand — and on the publish path the
    `resource_id` IS the `provider_ref`, which does not exist until `deploy()` has run. That is why the
    pre-flight has no record, why the permanence gate carries `needs_record=True`, and why it is skipped
    by `resolve_mapping_write(existing)`. Occupancy is the part of the question that CAN be answered
    early, so it is separated out and asked first.

    What that skip cost, driven against these functions with an incumbent `app.example.net -> svc-A`:
    the pre-flight ALLOWED both a mainnet and a testnet incumbent. `fulfil_publish_application` then ran
    `deploy()`, then `cloudflare.create_cname` against a host that was A's — and only then filed the
    mapping. For MAINNET the file-time gate refused, so the request reported failure with the deploy spent
    and the zone already written to: the freeze protected the record and not the world, and DNS and the
    book now disagreed. For TESTNET, where every operator publish lands, nothing refused anywhere and A
    simply lost the host in the book.

    (`CloudflareZone.create_cname` is NOT an upsert — this comment used to say it was. The expose paths now
    pass `replace=True` explicitly, which DOES delete the incumbent first, and they may do so precisely
    because this gate has already answered "is it theirs?" on the line above. The clobber is real; it is
    authorized here rather than hidden in the client.)

    A RETIRED mapping is FREE. Retiring is the deliberate, authored act of giving a host up (and a mainnet
    host can never be retired at all), so treating the tombstone as an occupant would make a released name
    permanently unusable — an append-only record turned into an append-only reservation.

    UNKNOWN IS NOT PERMISSION. A live mapping with no recorded owner returns `HOST_OWNER_UNKNOWN`, and the
    caller must refuse it. It would be far easier to read absence as "free" — every mapping on the book
    today predates this field, so that reading breaks nothing and refuses nothing. It is also precisely
    the hijack: the hosts most likely to be occupied by someone else are the OLD ones. The cost is real
    and is meant to be paid once, by the custodian stating an owner (`owner=`) on the mappings that have
    none; `occupancy_refusal` says so in the message rather than leaving the operator to guess."""
    if existing is None or existing.get("status") == "retired":
        return HOST_FREE
    owner = owner_of(existing)
    # A DISCLAIMED HOST WITH NO RECORDED OWNER IS NOT OCCUPANCY'S QUESTION, and answering it would break
    # the reclaim path. `managed_externally=True` says the custodian does not run this cname, and
    # `disposition_refusal` — which runs FIRST in the sequence — already forces any write touching it to
    # state the disposition explicitly. That restatement IS the authored act of reclaiming. Returning
    # `HOST_OWNER_UNKNOWN` here instead would refuse the reclaim the disposition gate had just demanded,
    # leaving a disclaimed host permanently unreclaimable: two gates each waiting for the other, which is a
    # deadlock rather than a wall.
    #
    # THE DEADLOCK ARGUMENT ONLY COVERS A HOST WHOSE OWNER IS UNKNOWN, and deferring on ALL of them was a
    # THIRD laundering path — driven, in two allowed writes, against a host owned by Alice:
    #
    #   W1  same resource_id, managed_externally=True, `owner` omitted   -> ALLOWED (the refresh escape:
    #                                                                       nothing re-points, so it passes)
    #   W2  resource_id=<mine>, managed_externally=False, owner=<me>     -> ALLOWED (HOST_DISCLAIMED defers)
    #
    # i.e. disclaim a host you do not own, then reclaim it as yours. There is no deadlock to avoid in that
    # shape: a disclaimed host that still STATES an owner has somebody to require, so it is required — on
    # every disposition, exactly as an undisclaimed one is. Only `OWNER_UNKNOWN + disclaimed` — where there
    # is genuinely nobody to ask and the disposition gate is the only authored act available — defers.
    if owner is OWNER_UNKNOWN:
        return HOST_DISCLAIMED if is_externally_managed(existing) else HOST_OWNER_UNKNOWN
    claim = (claimant or "").strip()
    return HOST_YOURS if claim and claim == owner else HOST_HELD_BY_OTHER


def is_refresh_of_the_same_binding(existing: Optional[dict], new: dict) -> bool:
    """Does `new` leave this host's BINDING and its LIFECYCLE exactly as they are — i.e. is it the
    `target`/`dns_record_id`/hint refresh that re-points nothing and releases nothing? The escape
    `occupancy_refusal` grants when the claimant is not the owner; a function of its own because getting
    the LIST of what a refresh may not touch wrong is what made it launderable three separate times.

    Four conditions, and each one is a closed hole:

      - **same `resource_id`** — the original rule. A write that re-points the host IS a takeover.
      - **same owner (or none stated)** — without this, a takeover needs no re-point at all: write the host
        back with its existing `resource_id` and `owner=<me>`, which reads as a refresh, and the record now
        says the host is yours, so the NEXT write re-points it past a gate that agrees.
      - **same `status`** — `status="retired"` RELEASES the host. `host_occupancy` then reads the tombstone
        as `HOST_FREE` (deliberately: retiring is the authored act of giving a name up), so a write that
        "re-points nothing" hands the host to the next writer in one more step. Driven: a two-write takeover
        by any writer that reaches `file_domain_mapping`.
      - **same `tier`** — `tier="mainnet"` FREEZES the host permanently: a mainnet binding can never be
        re-mapped, retired or demoted by anyone, its owner included. As a "refresh" that is a stranger
        permanently destroying somebody else's host — a denial of service with no undo anywhere in the
        system.

    Retiring, releasing and freezing are LIFECYCLE ACTS. They belong to the owner (or, where there is no
    recorded owner, to an explicit custodian act — see `occupancy_refusal`'s `custodian_override`), and the
    fact that they happen to leave `resource_id` alone says nothing about whose decision they are. The
    surviving test of this escape only ever exercised a `target` change, which is why both survived."""
    if new.get("resource_id") != (existing or {}).get("resource_id"):
        return False
    if not (new.get("owner") is None or owner_of(new) == owner_of(existing or {})):
        return False
    return all(new.get(f) == (existing or {}).get(f) for f in _LIFECYCLE_FIELDS)


# The fields a "refresh" may NOT touch beyond the binding itself — see `is_refresh_of_the_same_binding`.
# Named as data so that a lifecycle field added to the record type is added HERE rather than being silently
# refreshable by anyone.
_LIFECYCLE_FIELDS = ("status", "tier")


def occupancy_refusal(existing: Optional[dict], new: Optional[dict] = None,
                      claimant: Optional[str] = None, *,
                      custodian_override: bool = False) -> Optional[str]:
    """THE occupancy gate — a refusal message, or None to allow. Consulted at BOTH moments by
    `resolve_mapping_write`, exactly like `disposition_refusal`, so the pre-flight and the file-time
    reading cannot drift into two different answers.

    The claimant is `new["owner"]` when there is a record (a write states whose binding it is) and the
    explicit `claimant` argument when there is not (the pre-flight, which is asked before the requester's
    service exists). Stating it on the record is what makes the file-time reading answerable at all: the
    write path has no requester to pass.

    **A REFRESH IS NOT A TAKEOVER, and only the file-time reading can tell.** A write that leaves the
    binding AND the lifecycle alone is re-pointing nothing and releasing nothing — a `target`/
    `dns_record_id` refresh — so it is allowed whatever the owner says. `is_refresh_of_the_same_binding`
    is the whole definition, and a retire or a promotion is explicitly NOT one of them (read it: both were
    laundering paths). The pre-flight cannot make that distinction (no record, no `resource_id`), and it
    does not need to: a publish is BY CONSTRUCTION a new deploy and therefore always a re-point, so
    refusing every occupied host there is exact rather than conservative.

    **`custodian_override` IS THE ONE ESCAPE, AND IT IS AN ARGUMENT RATHER THAN A FIELD.** It skips this
    gate — and ONLY this gate; the permanence freeze, the record rules and the disposition restatement all
    still run — for the acts that are genuinely the custodian's rather than an operator's: retiring on an
    owner's behalf, and STATING the owner of a legacy host that has none. That second one is not optional
    housekeeping: the `HOST_OWNER_UNKNOWN` message below prescribes "re-file the mapping with `owner=`",
    and that write is itself an owner CHANGE (unknown → named), so without an override the remedy this gate
    recommends is refused by this gate and the owner-unknown population can never shrink. It is passed by a
    FULFILMENT (`publish.fulfil_retire_domain`, a custodian tool), never read off a record or a request's
    params — a request that could set it would be asking to be exempted from the wall it is being judged by.

    This asymmetry means the pre-flight is STRICTER than the file-time reading, which is the opposite of
    `disposition_refusal`'s superset property and must stay that way. A pre-flight that let something
    through for the file-time gate to catch is the ordering bug this whole gate exists to close; a
    pre-flight that refuses something the file-time reading would have allowed costs one extra explicit
    write and nothing else."""
    if custodian_override:
        return None
    verdict = host_occupancy(existing, (new or {}).get("owner") if new is not None else claimant)
    if verdict in (HOST_FREE, HOST_YOURS, HOST_DISCLAIMED):
        return None
    if new is not None and is_refresh_of_the_same_binding(existing, new):
        return None
    host = (existing or {}).get("host")
    if verdict == HOST_OWNER_UNKNOWN:
        return (f"host {host} already has a live mapping to {(existing or {}).get('resource_id')!r} and "
                f"its owner was never recorded, so this write cannot be shown to be the owner's. It is "
                f"refused rather than allowed: a mapping with no `owner` is every mapping filed before the "
                f"field existed, which is exactly the population most likely to belong to somebody else. "
                f"To resolve it, the CUSTODIAN states who owns the host — re-file the mapping with `owner=` "
                f"and `custodian_override=True` — and then this write proceeds if it is theirs. The override "
                f"is required because naming the owner of an owner-unknown host is itself an owner change, "
                f"which this gate refuses: if any writer could do it, the fix would be the hijack.")
    return (f"host {host} is already mapped to {(existing or {}).get('resource_id')!r} and is owned by "
            f"{owner_of(existing or {})!r}, not {((new or {}).get('owner') if new is not None else claimant)!r} "
            f"— a live cname is not taken from its owner by publishing over it. Choose another host, or "
            f"have the owner retire this one first.")


def carry_forward_owner(existing: Optional[dict], new: dict) -> dict:
    """A write that does not MENTION `owner` inherits the existing record's. Returns `new` or a copy.
    Pure; the write path applies it. The sibling of `carry_forward_disposition`, for the same reason and
    with one difference worth stating.

    WITHOUT THIS CARRY THE GATE IS SELF-DEFEATING. Every writer that rebuilds a record through the builder
    — `fulfil_retire_domain`'s `retire_carry`, a `target` refresh, a mainnet promotion — would drop the
    owner it did not think to pass, and the very next write would see `HOST_OWNER_UNKNOWN` on a host whose
    owner WAS recorded. The wall would erode itself one routine re-file at a time, which is the failure
    mode `_REBUILDABLE_FIELDS` exists for on the service record.

    THE DIFFERENCE FROM THE DISPOSITION CARRY: this one is NOT a candidate for being stamped on a brand-new
    record. `carry_forward_disposition` stamps `False` when there is nothing to inherit, so every record on
    the book states a disposition. There is no equivalent default here — the writer either knows whose
    binding it is or does not, and inventing an owner is strictly worse than recording none, because the
    invented value would read as a positive ownership claim to `host_occupancy` and hand the host to
    whoever the writer happened to name."""
    if new.get("owner") is not None or existing is None:
        return new
    inherited = owner_of(existing)
    if inherited is OWNER_UNKNOWN:
        return new
    return {**new, "owner": inherited}


def service_hint_of(record: dict) -> str:
    """The stored `cname → service` path, or "" when the mapping carries none. A HINT — see the module
    docstring: a reader that finds nothing there falls back to the `resource_id` scan."""
    return (record.get("service_yobj") or "").strip()


# a syntactically valid FQDN label sequence — labels 1-63 chars, alnum + internal hyphens, dot-joined.
_FQDN_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")


class DomainMappingError(ValueError):
    """The permanence gate rejected a change to a mapping — a MAINNET host is permanently bound to its
    resource (the URL binding is immutable + append-only). A `ValueError` so callers that catch the
    inventory's validation errors catch this too."""


DOMAIN_MAPPING_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.0.0 → 1.1.0 — ADDITIVE: `managed_externally`, `service_yobj`, `resource_kind` (the cname-completeness
    # work). All three are OPTIONAL, for the `cloudrun_service` 1.5.0 reason: a record filed before the field
    # existed cannot have one, and a required field would fail every legacy mapping on its next re-file — and a
    # mapping IS re-filed routinely (a retire, a testnet re-map, a dns_record_id refresh).
    #
    # `managed_externally` closes the cname set. An audit can only claim completeness if the unexplained class
    # is CLOSED, and it is closed only when "not ours" is a record rather than an absence — an absence is
    # indistinguishable from an oversight, so the identity `internal ∪ external = every mapping` is what makes
    # a clean report mean anything (`audit_cnames`).
    #
    # `service_yobj` restores the one-hop `cname → service` walk that the `deployments/` placement took
    # away: the service's path used to be computable from `provider_ref` via uuid5, and now contains the
    # `project_uuid` and `code_book` a domain lookup exists to DISCOVER. It is stored as a HINT, never a claim
    # — see the module docstring on the staleness this buys and the two mitigations that pay for it.
    #
    # `resource_kind` types the `resource_id` union. Absent reads `RESOURCE_KIND_UNKNOWN`, never a guess.
    #
    # The bump reaches existing books because `Inventory.file_domain_mapping` — the write path every mapping
    # goes through — calls `ensure_domain_mapping_type` (register-or-UPGRADE) first. That is the register-or-upgrade
    # lesson: a bump reached only by the founding-time `define_domain_mapping_type`, or by an
    # if-absent-only `try resolve / except NotInTree`, is INERT, and this book's own strict validation
    # (`additionalProperties: False`, resolved against ITS copy) then rejects the first record carrying the
    # new property.
    "$version": "1.2.0",
    "$role": "type-definition",
    "name": "domain_mapping",
    "label": "Domain Mapping",
    "description": (
        "A host → resource mapping under the custodian's OWN root domain, recorded in its inventory "
        "book (the AUTHORITY, since the custodian controls the root domain). host is the full FQDN "
        "(the record's identity — deterministic uuid5 on the normalized host, one mapping per host); "
        "resource_id is what it points to (a cloudrun_service provider_ref, a book_uuid, or a service "
        "endpoint). tier DEFAULTS testnet (freely mutable); promotion to mainnet FREEZES the "
        "(host → resource_id) binding PERMANENTLY — a mainnet URL is immutable, append-only, and can "
        "never be re-mapped, retired, or demoted. The permanence gate is re-checked at FILE time. "
        "The deployment registry's domain field + live DNS are PROJECTIONS of these records. "
        "Book-local + per-custodian — no global schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "host": {"type": "string",
                     "description": "The full FQDN this mapping is for (e.g. project-x.example.org) — "
                                    "the record's IDENTITY (uuid5 on the normalized lowercased host). "
                                    "Must be syntactically valid and END IN .<root_domain>."},
            "resource_id": {"type": "string",
                            "description": "What the host maps to — a cloudrun_service provider_ref, a "
                                           "book_uuid, or a service endpoint. For a mainnet host this "
                                           "binding is PERMANENT (the gate rejects any re-map)."},
            "root_domain": {"type": "string",
                            "description": "The custodian's apex the host sits under (e.g. example.org) "
                                           "— a domain the custodian actually holds (DNS-controlled)."},
            "tier": {"type": "string", "x:enum": list(TIERS),
                     "description": "testnet (DEFAULT — freely mutable) or mainnet (IMMUTABLE, "
                                    "append-only — the URL binding is frozen permanently). Promotion "
                                    "testnet→mainnet is one-way."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "active / retired. A testnet mapping may be retired (keeps the "
                                      "record — append-only); a mainnet mapping can NEVER be retired."},
            "target": {"type": "string",
                       "description": "Optional — the DNS target the host resolves to (the run.app "
                                      "host, or ghs.googlehosted.com for a Cloud Run domain mapping)."},
            "mapping_kind": {"type": "string", "x:enum": list(MAPPING_KINDS),
                             "description": "Optional — how the mapping is realized in DNS "
                                            "(proxied_cname / domain_mapping / a_record). A projection "
                                            "descriptor, not a security wall."},
            "dns_record_id": {"type": "string",
                              "description": "Optional — the Cloudflare (or other provider) DNS record "
                                             "id. A non-secret pointer for teardown/reconcile."},
            "created_at": {"type": "string",
                           "description": "ISO date/datetime the mapping was authored."},
            "managed_externally": {"type": "boolean",
                                   "description": "false — the custodian manages this cname; true — it "
                                                  "exists under the apex but is someone else's. A true "
                                                  "mapping is STILL A RECORD: 'not ours' is a claim with "
                                                  "an author and a date, never an absence. Absent (legacy) "
                                                  "reads false."},
            "resource_kind": {"type": "string", "x:enum": list(RESOURCE_KINDS),
                              "description": "What resource_id NAMES — service (a cloudrun_service "
                                             "provider_ref, either platform) / book (a book uuid) / "
                                             "endpoint. Absent reads 'unknown' and is NEVER inferred from "
                                             "the shape of resource_id."},
            "owner": {"type": "string",
                      "description": "The principal who asked for this binding — WHOSE cname this is. "
                                     "The record otherwise says only what the host points AT, and "
                                     "occupancy ('may this operator take this host?') is not answerable "
                                     "from that. Absent reads UNKNOWN, never unowned: a legacy mapping's "
                                     "requester was genuinely never recorded, so treating absence as free "
                                     "would hand away exactly the oldest hosts. Never inferred by walking "
                                     "resource_id to a service record — service_yobj is a HINT that goes "
                                     "stale when the service moves, and an occupancy wall cannot rest on "
                                     "a pointer whose documented status is 'may be wrong'."},
            "service_yobj": {"type": "string",
                             "description": "Optional — the INTERNAL path of the service record this cname "
                                            "resolves to (/deployments/<aa>/<bb>/<project_uuid>/"
                                            "<code_book>/service.yobj). A HINT, not a claim: it goes stale "
                                            "when a service moves, so a reader finding nothing there falls "
                                            "back to the resource_id scan. Empty when the mapping does not "
                                            "point at a deployed service, or is externally managed."},
        },
        "required": ["host", "resource_id", "root_domain", "tier", "status"],
    },
}


def normalize_host(host: str) -> str:
    """The canonical form of a host — lowercased + trailing-dot stripped. The uuid5 identity is keyed
    on this, so `Project-X.Example.ORG` and `project-x.example.org.` are ONE mapping."""
    return (host or "").strip().rstrip(".").lower()


def derive_testnet_host(resource: str, default_domain: str) -> str:
    """A stable TESTNET host under the custodian's DEFAULT apex — `<slug>-<h>.<default_domain>`, where
    `<slug>` is `resource` reduced to url-safe chars and `<h>` is a short stable hash of `resource`. So
    re-provisioning the SAME app yields the SAME testnet host (idempotent — the mapping supersedes rather
    than piling up), while two apps never collide. This is how testnet URLs are generated with NO hardcoded
    domain: the apex comes from the custodian's `default_domain` (principal.principal_default_domain). The
    testnet tier is freely re-mappable; mainnet is a separate, deliberate, permanent binding."""
    root = normalize_host(default_domain)
    if not root:
        raise ValueError("derive_testnet_host needs a default_domain (the custodian's registered apex)")
    if not resource or not resource.strip():
        raise ValueError("derive_testnet_host needs a resource (the app id/slug)")
    key = resource.strip().lower()
    slug = re.sub(r"[^a-z0-9-]+", "-", key).strip("-") or "app"
    h = hashlib.blake2b(key.encode("utf-8"), digest_size=4).hexdigest()   # 8 hex — stable per resource
    host = normalize_host(f"{slug}-{h}.{root}")
    if not _FQDN_RE.match(host):
        raise ValueError(f"derived testnet host {host!r} is not a valid FQDN — check the default_domain")
    return host


def held_domains(default_domain: Optional[str], mappings: Optional[list] = None,
                 held_records: Optional[list] = None) -> set:
    """The set of apexes this custodian controls — the `held_domains` argument the permanence gate
    (`check_mapping_change` / `PrincipalBook.file_domain_mapping`) checks a new mapping's `root_domain`
    against (the custodian-root wall: you may only map under a domain you actually hold). Three sources,
    unioned:
      - the first-class `held_domain` REGISTRY (`held_records` — the authoritative source): the
        `apex` of every ACTIVE record;
      - the custodian's registered `default_domain`;
      - the `root_domain` of every ACTIVE `domain_mapping` it already holds (the derive-from-mappings
        back-compat source — proven-held when those were created / the zone was registered at setup).
    Released held_domain records and retired mappings don't count. Normalized apexes; empties dropped."""
    held = set()
    if default_domain:
        held.add(normalize_host(default_domain))
    for m in (mappings or []):
        if m.get("status") == "active" and m.get("root_domain"):
            held.add(normalize_host(m["root_domain"]))
    for r in (held_records or []):
        if r.get("status") == "active" and r.get("apex"):
            held.add(normalize_host(r["apex"]))
    held.discard("")
    return held


def build_domain_mapping(host: str, resource_id: str, root_domain: str, *,
                         tier: str = "testnet", status: str = "active",
                         target: Optional[str] = None, mapping_kind: Optional[str] = None,
                         dns_record_id: Optional[str] = None, created_at: Optional[str] = None,
                         managed_externally: Optional[bool] = None, resource_kind: Optional[str] = None,
                         service_yobj: Optional[str] = None, owner: Optional[str] = None,
                         name: Optional[str] = None, label: Optional[str] = None,
                         description: Optional[str] = None) -> dict:
    """A schema-valid `domain_mapping` yObj. Closed vocabularies (tier / status / mapping_kind /
    resource_kind) are checked HERE at build time and RE-checked by the strict gate + the permanence gate
    at filing. The `host` must be a syntactically valid FQDN and END IN `.<root_domain>` (the host must
    sit under its root domain) — ValueError otherwise. `tier` DEFAULTS testnet. `uuid` is a deterministic
    uuid5 of the normalized (lowercased) host, so re-filing the same host supersedes its record (one
    record per host, versioned by the tree).

    `managed_externally` is TRI-STATE here — `None` means THIS CALLER DID NOT STATE A DISPOSITION, which
    is a different thing from stating `False`, and conflating the two is what let a caller that never
    learned the field silently overwrite a custodian's explicit "not ours" with a positive claim of
    ownership. Stated values are written; `None` is left for `carry_forward_disposition` to resolve at
    file time, where the predecessor is in hand. A record on the book therefore always states its
    disposition; a record in flight need not.

    `resource_kind` and `service_yobj` are written only when GIVEN: absent means unknown / no hint, and
    inventing either would turn a visible gap into a confident wrong answer.

    EVERY rule this builder enforces is `check_mapping_record`, called on the assembled record below —
    one implementation, consulted here AND at file time. It used to be two: the closed vocabularies and
    the host-under-root_domain rule lived only here, so a hand-assembled record walked past all of them
    (see that function for what that cost). A rule stated in one place and enforced in another is how the
    two drift apart; there is nothing left here for the file-time check to fail to mirror."""
    root = normalize_host(root_domain)
    if not root:
        raise ValueError("a domain_mapping needs its root_domain (the custodian apex it sits under)")
    norm = normalize_host(host)
    yobj: dict = {
        "ytype": DOMAIN_MAPPING_YTYPE,
        "ytype_label": "Domain Mapping",
        "name": name or norm,
        "label": label or name or norm,
        "description": description or f"{norm} → {resource_id} ({tier}, {status})",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"domain_mapping:{norm}")),
        "host": norm,
        "resource_id": resource_id,
        "root_domain": root,
        "tier": tier,
        "status": status,
        "graph": [],
    }
    # `owner` is NORMALIZED here, and it is the only field that is, because it is the only one COMPARED for
    # equality by a wall. `owner=' alice '` and `owner='alice'` are the same principal to every human and
    # two different strings to `host_occupancy`, so storing the padded form let a claimant name the
    # incumbent with whitespace, file a record nothing refused, and lock the true owner out of their own
    # host in ONE write. Stripped to nothing is stated as nothing (the key is simply absent), which reads
    # UNKNOWN — never an empty-string "owner" that would compare equal to a claimant who named nobody.
    owner = owner.strip() if isinstance(owner, str) else owner
    for k, v in (("target", target), ("mapping_kind", mapping_kind),
                 ("dns_record_id", dns_record_id), ("created_at", created_at),
                 ("resource_kind", resource_kind), ("service_yobj", service_yobj),
                 ("owner", owner or None)):
        if v is not None:
            yobj[k] = v
    if managed_externally is not None:
        yobj["managed_externally"] = bool(managed_externally)
    check_mapping_record(yobj)
    return yobj


def mapping_record_refusal(new: dict) -> Optional[str]:
    """EVERY rule a `domain_mapping` record must satisfy ON ITS OWN, as a REFUSAL MESSAGE or None — the
    twin of `mapping_change_refusal`, which checks it against its predecessor. Read through
    `check_mapping_record` (which raises) by `build_domain_mapping`, and through `resolve_mapping_write`
    (which collects) by the write path: one implementation, consulted twice, so the wall cannot be in a
    different place from the rule.

    IT IS AT FILE TIME BECAUSE A BUILD-TIME-ONLY CHECK IS NOT A WALL. `file_domain_mapping` accepts any
    dict, and neither validation pass can substitute: `x:enum` is an EXTENSION keyword that jsonschema
    ignores, so a closed vocabulary is enforced by exactly this function and nothing else. What that cost,
    driven, before these moved here:

      - `tier='Mainnet'` FILES. The permanence gate keys on `tier == "mainnet"` exactly, so the record was
        re-mapped svc-A → svc-B with no refusal — the freeze this whole surface is built on, walked around
        by one capital letter.
      - Worse, `physical.held_domain`'s release wall computes its `active_mainnet_roots` the same way.
        Same book, same record, one character apart: `'mainnet'` → the apex release is REFUSED,
        `'Mainnet'` → THE APEX IS RELEASED. A vocabulary that is only advisory at the write is a
        capability check somewhere else.
      - `host='evil.attacker.example'` with `root_domain='example.org'` FILES against
        `held_domains={'example.org'}`. The custodian-root wall is a CONJUNCTION — the gate checks that
        the root_domain is one the custodian holds, and only this function checks that the host actually
        sits under it — and half a conjunction scopes nothing.

    The `uuid`↔`host` derivation is here for the same reason: the write path resolves a record's
    predecessor by uuid (`_read_sharded_record`), so a record whose uuid does not derive from its host is
    gated against the wrong predecessor and lands at a path `domain_mapping_for` will never return. The
    book then holds two live records for one host, and the completeness identity counts it twice.

    And the rule this function was originally added for: `managed_externally=True` with a non-empty
    `service_yobj` CONTRADICT each other — the custodian says it does not run this host while naming one
    of its own service records as what runs it. A contradiction filed as a record is worse than the gap it
    papers over, and one that got in was a PERMANENT WEDGE (`fulfil_retire_domain` rebuilds through the
    builder, so it raised forever, with no way to retire the host — `retire_carry` is now the escape that
    keeps retiring always available)."""
    host, root = normalize_host(new.get("host") or ""), normalize_host(new.get("root_domain") or "")
    if not new.get("resource_id"):
        return "a domain_mapping needs its resource_id (what the host maps to)"
    if not root:
        return "a domain_mapping needs its root_domain (the custodian apex it sits under)"
    if not _FQDN_RE.match(host):
        return f"host {new.get('host')!r} is not a syntactically valid FQDN"
    if not (host == root or host.endswith("." + root)):
        return (f"host {host!r} is not under its root_domain {root!r} "
                f"(a host must end in .{root})")
    if new.get("host") != host or new.get("root_domain") != root:
        return (f"host {new.get('host')!r} / root_domain {new.get('root_domain')!r} are not in canonical "
                f"form ({host!r} / {root!r}) — the record's identity is keyed on the normalized host, so "
                f"an un-normalized one files a second record for a host that already has one")
    expected = str(uuid5(_UUID_NAMESPACE, f"domain_mapping:{host}"))
    if new.get("uuid") != expected:
        return (f"uuid {new.get('uuid')!r} is not the deterministic identity of host {host!r} "
                f"({expected}) — the write path resolves a record's predecessor BY uuid, so this one "
                f"would be gated against the wrong record and filed where no lookup by host finds it")
    # `owner` IN CANONICAL FORM, for the same reason `host` is and enforced in the same place. The occupancy
    # gate decides who a host belongs to by STRING EQUALITY against this field, so a padded value is a
    # second, non-equal name for one principal: file `owner=' alice '` over a host owned by `'alice'` and
    # the record now says the host belongs to somebody who does not exist, with its real owner locked out.
    # `build_domain_mapping` strips, and this is the wall for the records that did not come through it —
    # the same conjunction the host rule is half of, and the same lesson: a build-time-only check is not a
    # check, because `file_domain_mapping` accepts any dict.
    owner = new.get("owner")
    if owner is not None and (not isinstance(owner, str) or owner != owner.strip() or not owner):
        return (f"owner {owner!r} is not in canonical form — the occupancy gate decides whose a host is by "
                f"comparing this field for equality, so a padded or empty owner is a name no claimant can "
                f"ever match. State it stripped, or omit it (absent reads UNKNOWN)")
    for field_name, allowed, optional in _CLOSED_VOCABULARIES:
        value = new.get(field_name)
        if optional and value is None:
            continue
        if value not in allowed:
            return f"{field_name}={value!r} not in {allowed}"
    if is_externally_managed(new) and service_hint_of(new):
        return (f"managed_externally=True and service_yobj={service_hint_of(new)!r} contradict each "
                f"other — a cname the custodian does not manage cannot resolve to one of its own service "
                f"records. A write that does not MENTION the disposition inherits the existing record's, "
                f"so this can also mean {new.get('host')} was disclaimed earlier: to take it back, state "
                f"managed_externally=False explicitly — reclaiming a host is a decision with an author, "
                f"the same as disclaiming it was")
    return None


def check_mapping_record(new: dict) -> None:
    """`mapping_record_refusal`, RAISED — the form `build_domain_mapping` uses. Raises
    `DomainMappingError` (a `ValueError`, so callers catching the builder's errors catch this too).
    Derives nothing of its own; read that function for every rule this enforces."""
    refusal = mapping_record_refusal(new)
    if refusal is not None:
        raise DomainMappingError(refusal)


def retire_carry(carried: dict) -> dict:
    """The field set a RETIRE may carry forward from the record it is retiring, with everything no legal
    record may state DROPPED. Pure; returns `carried` or a copy. `publish.fulfil_retire_domain` applies
    it before rebuilding through `build_domain_mapping`.

    **RETIRING MUST ALWAYS BE AVAILABLE.** A record the ledger cannot retire is one it is stuck with, and
    every file-time rule that refuses a record's CONTENT creates that wedge for any record that already
    carries the refused content: the retire rebuilds through the builder, the builder applies
    `mapping_record_refusal`, and the record has no legal next move. The retire is the one operation that
    must not be closed off, so it resolves the contradiction rather than inheriting it.

    Two escapes, and they resolve their case the same way — by DROPPING the offending statement rather
    than inventing a replacement, so nothing is claimed that the custodian did not author. The version
    trail keeps the original record; nothing is erased.

      - `managed_externally=True` WITH a `service_yobj`: drop the HINT, keep the custodian's own explicit
        "this cname is not ours". The hint is derivable (`Inventory.service_for_mapping` scans); the
        disposition is an authored claim and is not.
      - a DRIFTED closed vocabulary (`tier`/`mapping_kind`/`resource_kind` carrying a value outside
        `_CLOSED_VOCABULARIES` ): drop the field. `mapping_kind` and `resource_kind` are
        optional, so dropping them reads `absent`, which is the honest state. `tier` is required and the
        builder defaults it to `testnet` — which is not an invention but the reading every reader in this
        repo has always given it: the permanence gate and `held_domain`'s release wall both key on
        `tier == "mainnet"` EXACTLY, so a record filed `'Mainnet'` was never mainnet to anything. Retiring
        it as testnet records what was already true rather than promoting or demoting anything.

    Reachability for the vocabulary case is `file_record`-only — the generic, type-agnostic writer — since
    `file_domain_mapping` refuses a drifted value on the way in. That is why this is correctness for
    completeness rather than a live defect; it is here because the escape is the right home for it, not
    because a record in the wild needs it."""
    out = dict(carried)
    if out.get("managed_externally") and out.get("service_yobj"):
        out.pop("service_yobj")
    for field_name, allowed, _optional in _CLOSED_VOCABULARIES:
        if field_name in out and out[field_name] not in allowed:
            out.pop(field_name)
    return out


def disposition_refusal(existing: Optional[dict], new: Optional[dict] = None) -> Optional[str]:
    """THE disposition question, stated ONCE and consulted twice: may this host be written at all, given
    that the book may record it as SOMEONE ELSE'S? Returns a refusal message, or None to allow.

    **`new=None` IS THE PRE-FLIGHT** — the question asked before the write exists, which is the only form
    `fulfil_publish_application` can ask it in (it has no `provider_ref` until `deploy()` has run). With a
    record in hand it is the FILE-TIME question, which may be narrower precisely because it can see what
    the write does. These were two functions whose relationship had to be argued and re-tested; they are
    now two readings of one condition.

    A REFUSAL IS ONLY CONTAINMENT IF IT FIRES BEFORE THE THING IT REFUSES HAS HAPPENED. The file-time
    reading refuses correctly and far too late: `fulfil_publish_application` files its mapping LAST, so by
    then `deploy()` has run, the CNAME exists in the zone, and the service record is on the book claiming
    that `public_host`. The refusal then leaves a live cname pointing at a freshly deployed service, a
    mapping saying a third party runs it, DNS matching neither, and — because the mapping still reads
    external — an audit that reports clean over an unrecorded live cname. That is the exact class this
    whole surface exists to close, manufactured by the guard meant to protect it. Every retry re-orphans
    another deploy. So the pre-flight reading exists, and it is asked first.

    **THE PRE-FLIGHT IS A STRICT SUPERSET BY CONSTRUCTION, not by exhaustion.** Both readings pass through
    the SAME first guard — no existing record, or one that does not disclaim the host → allow — and every
    narrowing after it is reachable ONLY with a record in hand. So a write the pre-flight lets through can
    never be one the file-time reading refuses, and the ordering gap that produced the after-the-deploy
    refusal cannot reopen by editing one of them. An earlier fix established this property by exhausting 24 input
    pairs; it is now the shape of the function rather than a measurement of it.

    Why the file-time reading may narrow at all. Publishing IS re-pointing the host at a service the
    custodian runs, and no `expose_service` param carries a disposition, so there is nothing for the
    publisher to state and the answer cannot be deferred: reclaim the host first, deliberately, then
    publish. A write that DOES state `managed_externally` has said which way it went and is obeyed; a
    write that leaves the resource alone (a target or dns_record_id refresh) says nothing new about who
    runs the host and is not made to re-argue it. Both answers to a RE-POINT are legitimate and neither
    can be guessed — an external mapping's `resource_id` genuinely changes as an OBSERVATION (the third
    party re-pointed their own host), and a custodian genuinely takes a host back — so the ambiguity is
    refused rather than resolved, and the record then carries an author for whichever it was.

    Note what does NOT save the file-time reading on the publish path: publish sources no `code_book`, so
    it carries no `service_yobj` for an inherited `True` to collide with on the contradiction rule. The
    write would succeed quietly, naming the custodian's own freshly deployed service while claiming the
    host is not theirs. Nothing downstream catches it; this has to.

    DELIBERATELY STATUS-BLIND — a RETIRED disclaimer still blocks, and this is deliberate, not an oversight.
    `audit_cnames` reads only ACTIVE mappings and so stops counting a retired one; the two readers are
    asking different questions on purpose. The audit asks what is IN FORCE now. This asks whether anyone
    has said this host is not ours and has explicitly taken it back — and retiring a mapping is not taking
    the disclaimer back, it is dropping the mapping. Withdrawing the claim is one record
    (`managed_externally=False`), which is the same escape the active case uses, so the cost of the strict
    reading is one deliberate act while the cost of the permissive one is a custodian silently publishing
    onto a host it had disowned. Being blind here ALSO keeps the two readings ordered: a status-aware
    pre-flight would wave through exactly the writes the file-time reading then refuses, after the deploy.
    That must not be reintroduced through the status field."""
    if existing is None or not is_externally_managed(existing):
        return None                       # ← THE SHARED GUARD. Everything below needs a record in hand.
    if new is None:
        # THE PRE-FLIGHT READING. No write to inspect, so nothing can narrow this: refuse.
        return (f"{existing.get('host')} is recorded as externally managed "
                f"({existing.get('resource_id')!r}) — publishing onto it would take a host the custodian "
                f"has explicitly disclaimed, and no expose_service param can say so. RECLAIM IT FIRST: "
                f"file a mapping for {existing.get('host')} with managed_externally=False, then re-run "
                f"the publish. Refused before the deploy, so nothing has been spent and no DNS record "
                f"exists to clean up")
    if "managed_externally" in new:
        return None                       # the write SAID which way it went — either answer is obeyed
    if new.get("resource_id") == existing.get("resource_id"):
        return None                       # a same-resource refresh says nothing new about who runs it
    return (f"{existing.get('host')} is recorded as externally managed "
            f"({existing.get('resource_id')!r}), and this write re-points it at "
            f"{new.get('resource_id')!r} without saying whether the host is still someone else's. State "
            f"it: managed_externally=True to record that THEY re-pointed it, or managed_externally=False "
            f"explicitly to take the host back — reclaiming a host is a decision with an author, the same "
            f"as disclaiming it was")


def check_host_publishable(existing: Optional[dict], claimant: Optional[str] = None) -> None:
    """PRE-FLIGHT: may a publish take this host? Raises `DomainMappingError` when the book records it as
    SOMEONE ELSE'S. Takes the existing mapping (`Inventory.domain_mapping_for(host)`) and nothing else,
    so it can be answered BEFORE the deploy.

    It is `resolve_mapping_write` asked with NO record in hand — the same derivation the write path runs,
    with the least information there is. It derives nothing itself, and that is the whole point: the
    pre-flight and the file-time check are one implementation consulted twice.

    `claimant` is WHO is asking, and it is what lets this answer the occupancy question — "is this host
    already somebody else's?" — which the pre-flight could not ask before, because the only gate that
    compared a host's binding to anything was `permanence`, and that one needs the proposed record. Pass
    the requester. Omitting it does not weaken the gate: with no claimant, an occupied host cannot be
    shown to be the asker's, so it is refused."""
    resolve_mapping_write(existing, claimant=claimant).raise_if_refused()


def check_disposition_restated(existing: Optional[dict], new: dict) -> None:
    """`disposition_refusal` with a record in hand, RAISED — the FILE-TIME reading. Runs before
    `carry_forward_disposition`, which is the last moment "the caller did not state a disposition" is
    still visible. Derives nothing of its own."""
    refusal = disposition_refusal(existing, new)
    if refusal is not None:
        raise DomainMappingError(refusal)


def carry_forward_disposition(existing: Optional[dict], new: dict) -> dict:
    """A write that does not MENTION `managed_externally` inherits the existing record's — and a brand-new
    record with nothing to inherit is stamped `False`, so every record ON THE BOOK states its disposition
    even though a record in flight need not. Returns `new` or a copy. Pure; the write path applies it.

    This is the sibling of `carry_forward_resource_kind`, and the field it protects fails HARDER without
    it. An omitted `resource_kind` degrades to a readable `unknown`; an omitted `managed_externally`
    degraded to a positive `False` — an absence turned into a claim. The scenario the carry exists for (a
    caller that predates the field) was therefore not merely losing information on this field, it was
    ASSERTING ownership of a host the custodian had explicitly disclaimed, silently, on the primary
    publish path, with no finding raised and `.ok` still True.

    UNLIKE the kind, this carry is NOT conditioned on an unchanged `resource_id`, and the difference is
    the point rather than an inconsistency. `resource_kind` is definitionally a statement ABOUT the
    `resource_id` string, so a changed resource invalidates it. `managed_externally` is a statement about
    the HOST — who operates this name — which is the record's identity and does not change when the target
    does. Conditioning it on the resource would have left the driven failure wide open: a
    `publish_application` over a disclaimed host maps that host to a NEW `provider_ref`, so the resource
    always differs on exactly the path that destroyed the disclaimer.

    A caller that means to RECLAIM a disclaimed host says `managed_externally=False` and is obeyed; one
    that re-points a disclaimed host while saying nothing is refused by `check_disposition_restated`
    before this runs. The carry is kept UNCONDITIONAL even though that refusal makes the re-point case
    unreachable, so the safe outcome does not depend on the refusal staying in place: if the refusal is
    ever relaxed, silence still preserves the custodian's claim rather than erasing it."""
    if "managed_externally" in new:
        return new
    return {**new, "managed_externally": is_externally_managed(existing) if existing is not None else False}


def carry_forward_observed_shape(existing: Optional[dict], new: dict) -> dict:
    """A re-file that OMITS `mapping_kind`/`target` KEEPS what its predecessor OBSERVED, when both records
    name the same `resource_id`. Pure, applied beside `carry_forward_resource_kind` and for its reason.

    WHY THIS EXISTS. `fulfil_link_domain`'s record-only arm reads no DNS, so it correctly states neither
    field — absence means "not observed", which is this file's own rule. But a record-only re-file over a
    host the WRITING arm had observed would then ERASE the observed shape: a downgrade from asserting
    something false to forgetting something true, which is the better direction and still a loss. The
    settled answer here is a carry rather than absence, in `carry_forward_owner`'s own words — "every
    writer that rebuilds a record through the builder … would drop the [field] it did not think to pass …
    the wall would erode itself one routine re-file at a time".

    CONDITIONAL ON AN UNCHANGED `resource_id`, exactly as its sibling is: a host re-pointed at a different
    deployment is a different binding, and the shape the OLD one was cut by says nothing about the new."""
    if not existing or not isinstance(new, dict):
        return new
    if str(existing.get("resource_id") or "") != str(new.get("resource_id") or ""):
        return new
    # A DRIFTED VALUE IS NOT CARRIED, and that is an earlier rule rather than a special case here: a record
    # holding an out-of-vocabulary `mapping_kind` (reachable only through `file_record`, which the write
    # path refuses) must still be able to RETIRE, and `fulfil_retire_domain` retires by rebuilding through
    # the builder. Carrying the drift forward would make the record refuse its own retire — a record the
    # ledger is stuck with forever. Preserving what was observed must never cost the last legal move.
    allowed = dict((f, a) for f, a, _opt in _CLOSED_VOCABULARIES)
    def _carryable(k: str) -> bool:
        v = existing.get(k)
        return bool(v) and not new.get(k) and (k not in allowed or v in allowed[k])

    carried = {k: existing.get(k) for k in ("mapping_kind", "target") if _carryable(k)}
    return {**new, **carried} if carried else new


def carry_forward_resource_kind(existing: Optional[dict], new: dict) -> dict:
    """A re-file that OMITS `resource_kind` KEEPS the kind its predecessor stated, when both records name
    the same `resource_id`. Returns `new` (or a copy carrying the kind) — pure, so `file_domain_mapping`
    can apply it before the gate sees either record.

    THIS IS WHAT CLOSES THE TWO-STEP LAUNDER, and it is why the mainnet freeze can afford to permit the
    drop at all. `check_mapping_change` refuses `service → book` on a mainnet host, but read `unknown` as
    "nothing to compare" — so file `service`, re-file omitting the field (the record loses the property,
    and the reader then honestly says unknown), re-file `book`, and the frozen binding has been
    re-interpreted in two hops with each hop individually allowed. Refusing the drop would also work and
    is worse: it breaks every caller that predates the field to punish a step that does not itself
    re-point anything. Carrying the value forward removes the `unknown` state the launder needs, and the
    original reasoning survives intact — the drop loses no information, because nothing is dropped.

    The carry is conditional on an UNCHANGED `resource_id`, which is what keeps it a preservation rather
    than an invention: the kind describes that string. A testnet mapping that re-points at a different
    resource while omitting the kind gets `unknown` — honest — rather than inheriting a discriminator that
    described the resource it no longer names."""
    if existing is None or resource_kind_of(new) != RESOURCE_KIND_UNKNOWN:
        return new
    inherited = resource_kind_of(existing)
    if inherited == RESOURCE_KIND_UNKNOWN or new.get("resource_id") != existing.get("resource_id"):
        return new
    return {**new, "resource_kind": inherited}


def mapping_change_refusal(existing: Optional[dict], new: dict, *,
                           held_domains: Optional[set] = None) -> Optional[str]:
    """THE permanence gate — the load-bearing invariant. Given the NEW mapping and the EXISTING record
    for the same host (if any, both `build_domain_mapping` yObjs), return a REFUSAL MESSAGE if the change
    violates the permanence rules, or None if it is allowed. A pure, chain-free function so it is
    unit-testable in isolation; the write path reaches it through `resolve_mapping_write` BEFORE filing
    (defense in depth — re-checked at the decision, not trusted from the build), and
    `check_mapping_change` is the raising form.

    The rules:
      1. **Custodian-root scoping.** If `held_domains` is provided, `new["root_domain"]` must be one the
         custodian actually holds (DNS-controlled) — else raise. If not provided, skip (the caller
         SHOULD pass it — from the inventory `credentials/` DNS records, or explicitly).
      2. **Default testnet, freely mutable.** No existing record, or the existing is `tier=testnet` →
         ALLOW (supersede in place; dev may re-map resource_id/target, retire, or promote).
      3. **Mainnet host is FROZEN — immutable, append-only.** If the existing is `tier="mainnet"`:
           - a DIFFERENT resource_id → raise (the (host → resource_id) binding is permanent);
           - retire/delete (new status=retired) → raise (the URL binding is permanent);
           - demotion mainnet→testnet → raise;
           - a same-resource re-file (idempotent; e.g. updating dns_record_id/target) → ALLOW.
      4. **Promotion testnet→mainnet is one-way + allowed** (rule 2 covers it — existing is testnet);
         once mainnet, rule 3 applies FOREVER.

    WHAT THE MAINNET FREEZE COVERS, of the three fields added in $version 1.1.0 — the freeze is on the
    (host → resource_id) BINDING, so:
      - `service_yobj` is NOT frozen, and must not be. It is a HINT that goes stale precisely when the
        service moves; freezing it on a mainnet host would guarantee that the busiest, longest-lived
        mappings carry permanently wrong pointers, which is the failure mode the hint/claim distinction
        exists to avoid. Rewriting it is how a mainnet mapping stays TRUE, not how it changes.
      - `managed_externally` is NOT frozen. A custodian can genuinely hand operation of a permanent URL
        to someone else, and refusing the flip would not stop that — it would only stop it being
        RECORDED, which is the one outcome this whole surface is built to prevent. The binding, the
        record, and the host all survive the flip; only the claim about who runs it changes.
      - `owner` is not frozen HERE, but the permanence gate is not what governs it: the OCCUPANCY gate,
        earlier in the sequence, refuses any write whose claimant is not the current owner — on every
        tier, not just mainnet. So a mainnet host's owner cannot change by this route either, and adding
        it to the freeze would only duplicate a rule that already binds more widely.
        Note what that costs, because it is deliberate: a genuine ownership TRANSFER (same service, new
        operator) is not expressible as an operator write — it reads as a takeover and is refused, and it
        is retire-then-republish, or an explicit `custodian_override`. That sentence used to end "is
        currently NOT expressible", full stop, and the claim was FALSE when it was written: a transfer was
        expressible in two allowed writes, through the DISCLAIM path (`managed_externally=True`, then
        reclaim as yours — `host_occupancy` deferred on every disclaimed host, owner recorded or not), and
        again through a `status="retired"` "refresh" that released the host for the taker to publish over.
        Both are closed now (`host_occupancy`, `is_refresh_of_the_same_binding`). Keep the correction: a
        claim that something is INEXPRESSIBLE is worth exactly the completeness of the escape list behind
        it, and this one was written from the single escape its author had in mind.
      - `resource_kind` IS frozen once SET, because it says what the frozen `resource_id` string MEANS.
        Re-reading the same string as a book instead of a service re-points the host at a different
        resource without editing the field the gate watches — a re-map by other means. Filling in an
        ABSENT one (the legacy → typed migration) is allowed: naming what a record always pointed at is
        not a change of what it points at. This rule is only a wall in combination with
        `carry_forward_resource_kind`, which the write path applies first — alone, it is launderable by
        dropping the field and re-setting it. Read that function before touching either."""
    if held_domains is not None and new.get("root_domain") not in held_domains:
        return (f"root_domain {new.get('root_domain')!r} is not a domain the custodian holds "
                f"({sorted(held_domains)}) — a mapping must sit under a DNS-controlled root")
    if existing is None or existing.get("tier") != "mainnet":
        return None                                     # rule 2: testnet (or brand new) is freely mutable
    # rule 3: the existing mapping is MAINNET — the binding is frozen permanently.
    host = existing.get("host")
    if new.get("tier") != "mainnet":
        return (f"mainnet host {host} cannot be demoted to {new.get('tier')!r} — a mainnet URL is "
                f"permanent")
    if new.get("status") == "retired":
        return f"mainnet host {host} cannot be retired — the URL binding is permanent"
    if new.get("resource_id") != existing.get("resource_id"):
        return (f"mainnet host {host} is permanently bound to {existing.get('resource_id')} — "
                f"cannot re-map")
    # Only a KNOWN→different-KNOWN transition is refused here. That is safe ONLY because
    # `carry_forward_resource_kind` runs first on the write path: on its own, this guard is launderable in
    # two hops (set `service`, re-file omitting the field so the record reads `unknown`, re-file `book`),
    # which reaches exactly the state the single-step transition is refused for. The carry removes the
    # `unknown` state the launder needs; this guard then only ever sees a real re-interpretation.
    # `test_cname_completeness.py` drives the two-step attempt — keep them together.
    was, now = resource_kind_of(existing), resource_kind_of(new)
    if RESOURCE_KIND_UNKNOWN not in (was, now) and now != was:
        return (f"mainnet host {host} is permanently bound to {existing.get('resource_id')} as a {was!r} "
                f"— re-reading the same resource_id as a {now!r} re-points the host at a different "
                f"resource without changing resource_id, which is a re-map by other means")
    # same host, same resource, still mainnet, not retiring → an idempotent re-file (a non-binding
    # field like dns_record_id/target may change). Allowed.
    return None


def check_mapping_change(existing: Optional[dict], new: dict, *,
                         held_domains: Optional[set] = None) -> None:
    """`mapping_change_refusal`, RAISED. Derives nothing of its own; read that function for the rules."""
    refusal = mapping_change_refusal(existing, new, held_domains=held_domains)
    if refusal is not None:
        raise DomainMappingError(refusal)


# ---- THE ONE DERIVATION: what a write to a mapping RESOLVES to, and what REFUSES it -------------------
#
# Across five review rounds on this surface the LOGIC of each rule was right nearly every time. What kept
# breaking was PLACEMENT: the type upgrade ran ahead of the gates, so a REJECTED write still filed a type
# leaf and anchored; the disclaimer refusal ran after `deploy()`, after the CNAME and after the service
# record, leaving a live cname the audit reported as clean; the closed-vocabulary checks ran where they
# had no authority over the write, so `tier='Mainnet'` walked around the permanence freeze AND released a
# held apex. Three placement bugs, zero logic bugs — the signature of a rule set whose ORDER lives in
# prose while the code merely happens to agree with it.
#
# The correctness of this sequence is largely RELATIVE, and every one of these was previously stated only
# in a comment:
#
#   - the restatement gate must precede the disposition carry — after the carry, "the caller did not
#     state a disposition" is no longer visible, and that is the whole question it asks;
#   - BOTH carries must precede the record rules and the permanence gate — the gates must judge the
#     record that will actually be WRITTEN, and the resource_kind carry is specifically what makes the
#     mainnet kind-freeze unlaunderable (drop the field, re-set it, and the freeze is walked in two hops);
#   - every refusal must precede every write, including the type upgrade.
#
# So the sequence is DATA, walked in one place, and `test_mapping_write_ordering.py` asserts the order
# rather than trusting a reader to preserve it. The precedent is `footprint._NOT_CLEAN_REASONS`: several
# re-derivations of one question replaced by a single predicate set, with the desynchronisation class
# removed rather than fixed.
_CARRY = "carry"   # a pure record transform: what this write inherits from its predecessor
_GATE = "gate"     # a refusal: a message, or None to allow

# Each step is `(name, kind, needs_record, fn)`, and `fn` takes the whole ask —
# `(existing, new, held_domains, claimant, custodian_override)` — whether or not it reads all of it.
# A UNIFORM SIGNATURE rather than a per-step one: the walk below applies these positionally, so a step that
# took only what it needed would make ADDING a step a change to the walk, and "adding a row is safe" is the
# entire claim this table makes. `needs_record=False` marks the steps that can be answered with NO write in
# hand — which is exactly the PRE-FLIGHT, and why the pre-flight is a subsequence of this one rather than a
# second implementation of part of it.
_MAPPING_WRITE_SEQUENCE = (
    ("carry_forward_resource_kind", _CARRY, True,
     lambda existing, new, held, claimant, override: carry_forward_resource_kind(existing, new)),
    ("carry_forward_observed_shape", _CARRY, True,
     lambda existing, new, held, claimant, override: carry_forward_observed_shape(existing, new)),
    ("disposition_restated", _GATE, False,
     lambda existing, new, held, claimant, override: disposition_refusal(existing, new)),
    # OCCUPANCY RUNS BEFORE `carry_forward_owner`, AND THE ORDER IS THE WALL. The carry makes a write that
    # omits `owner` inherit the existing record's — so run it first and the gate would compare the
    # incumbent's own owner against itself, return HOST_YOURS, and allow every takeover that simply
    # declined to name an owner. The hijack would be re-opened by the very function added to protect the
    # field. Judged BEFORE the carry, an omitted owner is what it actually is: a write that has not shown
    # itself to be the owner's.
    ("occupancy", _GATE, False,
     lambda existing, new, held, claimant, override:
        occupancy_refusal(existing, new, claimant, custodian_override=override)),
    ("carry_forward_owner", _CARRY, True,
     lambda existing, new, held, claimant, override: carry_forward_owner(existing, new)),
    ("carry_forward_disposition", _CARRY, True,
     lambda existing, new, held, claimant, override: carry_forward_disposition(existing, new)),
    ("mapping_record_rules", _GATE, True,
     lambda existing, new, held, claimant, override: mapping_record_refusal(new)),
    ("permanence", _GATE, True,
     lambda existing, new, held, claimant, override:
        mapping_change_refusal(existing, new, held_domains=held)),
)


@dataclass
class MappingWrite:
    """What `resolve_mapping_write` concluded: the record that would be WRITTEN, and every refusal that
    stands in the way. `record` is None for the pre-flight (there was no record to resolve) and for a
    refused write that never got far enough to resolve one."""
    record: Optional[dict] = None
    refusals: list = field(default_factory=list)
    steps: list = field(default_factory=list)   # the step names that RAN, in order — the ordering, observable

    @property
    def allowed(self) -> bool:
        return not self.refusals

    def raise_if_refused(self) -> None:
        """The raising form. `DomainMappingError`, carrying the FIRST refusal — the one the sequence
        reached, which is the one the caller has to act on."""
        if self.refusals:
            raise DomainMappingError(self.refusals[0])


def resolve_mapping_write(existing: Optional[dict], new: Optional[dict] = None, *,
                          held_domains: Optional[set] = None,
                          claimant: Optional[str] = None,
                          custodian_override: bool = False) -> MappingWrite:
    """THE derivation. Given the EXISTING record for a host (if any) and the write proposed for it,
    return the record that would actually be filed plus every refusal — the carries, the gates, and their
    ORDER, expressed once, here, in the order the code enforces. Pure: it reads, it never writes, and the
    write path calls it before touching the tree at all.

    **`new=None` IS THE PRE-FLIGHT.** The steps that need a record in hand are skipped, leaving exactly
    the ones answerable without one, and `check_host_publishable` is that call. So the pre-flight is a
    SUBSEQUENCE of the write's own derivation rather than a second function whose relationship to it has
    to be argued and re-tested (see `disposition_refusal` for why it is a strict superset by construction).

    **WHICH WALK THIS IS, IS DECIDED ONCE, FROM THE INPUT.** `pre_flight` is read off `new` before the
    loop and never again. The first cut inferred it per step, from whether `resolved` happened to be a
    record at that moment — which made the skip reachable MID-WALK: a `_CARRY` returning a non-record
    would silently skip the record rules AND the permanence gate and hand back `allowed=True` with
    `record=None`, turning a refused mainnet re-map into an accepted write. Nothing reaches that today
    (both carries return a dict, and the write path would fail loudly at `validate_yobj` anyway), but the
    entire claim of this sequence is that ADDING A ROW IS SAFE, and that was the one shape where it was
    not. A guard that a value flowing through it can disarm is the same defect family as the placement
    bugs this derivation exists to make unexpressible.

    So a carry that returns a non-record is an ERROR, not a skip. It is a `TypeError` rather than a
    refusal because it says nothing about the record under judgement — it says the sequence itself is
    malformed, which is a fact about the code and belongs nowhere near the operator-facing refusals.

    **The sequence SHORT-CIRCUITS at the first refusal**, so `refusals` holds at most one today. That is
    deliberate and it is what makes this behaviour-preserving: each step's input is only well-defined once
    the earlier ones passed — the record rules judge the CARRIED record, and the permanence gate judges a
    record the rules have already accepted — so continuing past a refusal would be evaluating gates on an
    input no gate was written for. The field is a list so that a later reader that wants every refusal at
    once (a console showing an operator all of it) has somewhere to put them without changing this
    signature; it is not a promise that more than one is computed.

    **`custodian_override` IS A PARAMETER OF THE CALL, NOT A PROPERTY OF THE RECORD**, and that difference
    is the whole safety of it. It reaches exactly one step — `occupancy` — and it is handed in by a
    custodian FULFILMENT that has already authorized the act on its own terms. Nothing reads it off the
    proposed record and nothing derives it from a request's params, so an ask cannot request its own
    exemption; a field would have made "may I skip the wall?" a question the thing being walled answers."""
    pre_flight = new is None      # ← from the INPUT, once. Never re-derived from what is flowing through.
    resolved, out = new, MappingWrite()
    for name, kind, needs_record, fn in _MAPPING_WRITE_SEQUENCE:
        if pre_flight and needs_record:
            continue
        out.steps.append(name)
        if kind is _CARRY:
            resolved = fn(existing, resolved, held_domains, claimant, custodian_override)
            if not isinstance(resolved, dict):
                raise TypeError(
                    f"the {name!r} carry returned {type(resolved).__name__}, not a record — a carry "
                    f"resolves what a write inherits and must always hand one back. Returning anything "
                    f"else would leave every gate after it judging a non-record, which is how a refusal "
                    f"turns into an accepted write")
        else:
            refusal = fn(existing, resolved, held_domains, claimant, custodian_override)
            if refusal is not None:
                out.refusals.append(refusal)
                return out
    out.record = resolved
    return out


# ---- the cname audit — the completeness identity + the finding classes -------------------------------

# What a `resolve` may report about HOW it found (or did not find) a mapping's service.
RESOLVED_BY_HINT = "hint"      # the stored `service_yobj` path resolved — the one-hop walk
RESOLVED_BY_SCAN = "scan"      # the hint resolved to nothing; the `resource_id` scan found the service
RESOLVED_MISSING = "missing"   # neither — no service record claims this cname

# The `cloudrun_service` statuses a LIVE cname may point at. `physical.cloudrun.STATUSES` is
# `("running", "idle", "retired")`, where `idle` is the word for DELIBERATELY SUSPENDED (the parked
# state) and `retired` for torn down — so `running` is the only one that serves traffic.
#
# FINDING A SERVICE RECORD IS NOT THE SAME AS FINDING A SERVICE. `stop_service` flips the record's status
# in place and leaves it exactly where it was, so the stored hint still resolves and a resolution that
# only asked "did I get a record back?" reported a live public hostname pointing at a stopped service as
# clean, in one hop, with the confidence the hint was added to provide. That is the dangling-cname class,
# and it is a finding of its own (`CnameAudit.dangling`).
#
# Copied BY VALUE rather than imported, the way `footprint._CLOUD_RUNTIMES` is, so this module keeps no
# import edge on the service record builder; `test_cname_completeness.py` pins the two in sync.
SERVING_SERVICE_STATUSES = frozenset({"running"})


@dataclass
class CnameAudit:
    """The verdict over a set of `domain_mapping` records: is the cname surface CLOSED, and does every
    mapping that claims to point at a service actually reach one?

    The completeness identity (`complete`) is the reason this is worth reporting at all: `internal` and
    `external` are exhaustive over the mappings audited, so the audit can say the surface is accounted for
    without appealing to silence. An externally-managed cname is COUNTED, in `external` — it is a record
    the custodian authored, not an unmanaged host, and reporting it as unmanaged would re-raise a decision
    that was already made.

    `.ok` fails on `unresolved_services`, on `dangling`, and on a set that is not `complete` — the three
    ways this report could claim more than it established. A stale hint is a warning and only a warning:
    the fallback already found the service, so nothing is unaccounted for — the pointer just needs
    rewriting on the next re-file."""
    internal: list = field(default_factory=list)      # [mapping] managed_externally false
    external: list = field(default_factory=list)      # [mapping] managed_externally TRUE — still records
    resolved: list = field(default_factory=list)      # [{mapping, service, via}] reached its service
    stale_hints: list = field(default_factory=list)   # [{mapping, hint, service}] hint dead, scan found it
    unresolved_services: list = field(default_factory=list)  # [{mapping, hint}] NOTHING claims this cname
    dangling: list = field(default_factory=list)      # [{mapping, service, status}] live cname → stopped
    unknown_kind: list = field(default_factory=list)  # [mapping] no resource_kind — unknown, never guessed
    unhinted: list = field(default_factory=list)      # [mapping] service-kind, no service_yobj (pre-1.1.0)
    # How many mappings were HANDED to the audit — the left-hand side of the completeness identity. Counted
    # independently of the dispositions so `complete` can compare the two rather than assert one of them.
    audited: int = 0

    @property
    def total(self) -> int:
        return len(self.internal) + len(self.external)

    @property
    def complete(self) -> bool:
        """The identity, stated as a property so a third disposition cannot be added without breaking it:
        every audited mapping landed in exactly one of `internal` / `external`."""
        return self.total == self.audited

    @property
    def ok(self) -> bool:
        return not self.unresolved_services and not self.dangling and self.complete

    def resolution(self) -> str:
        """What this run actually ESTABLISHED about the `cname → service` walk — the weaker true statement.
        Saying "every service mapping resolves in one hop" whenever no finding fired said the same thing
        about a set where NOTHING was resolved (all `book`/`endpoint`, or all externally managed), which
        is the report-claims-more-than-it-established defect this whole surface exists to remove."""
        if not self.resolved:
            return "no service mapping was resolved (nothing in this set named a reachable service)"
        one_hop = sum(1 for r in self.resolved if r["via"] == RESOLVED_BY_HINT)
        return (f"{len(self.resolved)} service mapping(s) resolved, {one_hop} in one hop, "
                f"{len(self.resolved) - one_hop} by scan")

    def summary(self) -> str:
        head = (f"{self.total} cnames accounted for ({len(self.internal)} custodian-managed, "
                f"{len(self.external)} externally managed)")
        parts = []
        if not self.complete:
            # NOT an early return. An incomplete set used to short-circuit the whole summary, so the
            # findings the run DID establish went unprinted at exactly the moment the report deserved the
            # least trust.
            parts.append(f"NOT CLOSED ({self.audited} mappings audited, {self.total} dispositioned — no "
                         f"completeness claim can be made from this set)")
        if self.dangling:
            parts.append("DANGLING (a live cname resolves to a service that is NOT running — the hostname "
                         "is up and points at something deliberately stopped): "
                         + ", ".join(f"{d['mapping'].get('host')} → "
                                     f"{d['service'].get('provider_ref')} ({d['status']})"
                                     for d in self.dangling))
        if self.unresolved_services:
            parts.append("UNRESOLVED (the mapping names a service and no service record claims it — the "
                         "cname points at nothing the book knows about): "
                         + ", ".join(f"{u['mapping'].get('host')}"
                                     + (f" (hint {u['hint']})" if u["hint"] else "")
                                     for u in self.unresolved_services))
        if self.stale_hints:
            parts.append("stale service_yobj (the stored path is dead; the resource_id scan still found "
                         "the service — re-file to refresh the hint): "
                         + ", ".join(f"{s['mapping'].get('host')} → {s['hint']}"
                                     for s in self.stale_hints))
        if self.unknown_kind:
            parts.append("resource_kind unknown (filed before the discriminator — not inferred): "
                         + ", ".join(str(m.get("host")) for m in self.unknown_kind))
        if self.unhinted:
            parts.append("no service_yobj (the cname → service walk costs a scan): "
                         + ", ".join(str(m.get("host")) for m in self.unhinted))
        if not parts:
            return f"{head} — {self.resolution()}"
        return (("NOT ok: " if not self.ok else "ok with warnings: ")
                + head + "; " + self.resolution() + "; " + "; ".join(parts))


def audit_cnames(mappings: list,
                 resolve: Callable[[dict], tuple]) -> CnameAudit:
    """Audit a set of `domain_mapping` records (the caller's own selection — normally
    `Inventory.list_domain_mappings()`, i.e. the ACTIVE ones; a retired mapping's service is legitimately
    gone and reporting it unresolved would be noise).

    `resolve` is REQUIRED and takes one mapping, returning `(service_record | None, via)` where `via` is
    one of `RESOLVED_BY_HINT` / `RESOLVED_BY_SCAN` / `RESOLVED_MISSING` —
    `Inventory.service_for_mapping` is it. It is a parameter so this stays a pure, book-free function,
    and it is required rather than optional because an audit that silently skips a whole class when the
    resolver is absent reports "clean" about a surface it never looked at.

    Only mappings that CLAIM a service are resolved: one carrying a `service_yobj`, or one whose
    `resource_kind` is `service`. An `unknown` kind with no hint is NOT resolved and NOT guessed — it is
    reported in `unknown_kind`, which is the honest statement (this record predates the discriminator and
    nobody has said what it points at).

    A resolution checks the service's STATUS, not merely that a record came back — see
    `SERVING_SERVICE_STATUSES` for the dangling-cname class that costs."""
    audit = CnameAudit()
    for m in mappings:
        audit.audited += 1
        if is_externally_managed(m):
            audit.external.append(m)      # a RECORD, and accounted for — never "unmanaged"
            continue
        audit.internal.append(m)
        hint, kind = service_hint_of(m), resource_kind_of(m)
        if kind == RESOURCE_KIND_UNKNOWN and not hint:
            audit.unknown_kind.append(m)
            continue
        if kind != "service" and not hint:
            continue                      # a book / endpoint mapping — no service to reach
        if not hint:
            audit.unhinted.append(m)
        service, via = resolve(m)
        if via == RESOLVED_MISSING or service is None:
            audit.unresolved_services.append({"mapping": m, "hint": hint})
            continue
        if via == RESOLVED_BY_SCAN and hint:
            # The hint is dead but the service is THERE. A warning, not a finding: the fallback is what
            # keeps the stale pointer from reading as an absence.
            audit.stale_hints.append({"mapping": m, "hint": hint, "service": service})
        audit.resolved.append({"mapping": m, "service": service, "via": via})
        # REACHING A RECORD IS NOT REACHING A SERVICE. A stop flips the status in place and leaves the
        # record where it was, so the walk still succeeds while the thing on the other end is not running.
        # An absent status counts as dangling too: it cannot be `running` (the field is required on a
        # valid service record), and the weaker reading is the true one here.
        status = service.get("status")
        if status not in SERVING_SERVICE_STATUSES:
            audit.dangling.append({"mapping": m, "service": service, "status": status})
    return audit
