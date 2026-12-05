"""The `externally_managed` yType — the custodian's RECORD that a discovered cloud resource is somebody
ELSE'S to run. A book-local type in the custodian's
`/.ytypes/`, records in their own `externally_managed/` area (alongside, never inside, the 7 infra
folders — the census ignores it; the FOOTPRINT reconcile is what reads it).

**Why a persistent record and not a per-run dismissal.** The footprint reconcile can flag an anomaly but it
cannot prove COMPLETENESS, because "everything I do not recognize" is an open-ended class: noisy forever,
and therefore ignored forever. The fix is to make the unexplained set CLOSED by requiring an explicit record
for the things the custodian does NOT manage —

    services (system) + deployments + externally_managed = every service in the tenant project

— and then the difference is a real finding with nowhere to hide. A dismissal that only closes today's audit
would have every future run re-raise the same finding for the operator to re-dismiss, which trains the
operator to dismiss without reading; that is worse than no audit. A record is read by EVERY subsequent run,
so a thing explained once stays explained — and the disposition becomes auditable in its own right: who
marked this external, when, and why.

The four rules that keep a mark from becoming a blindfold, each enforced here or in `physical.footprint`:

  * **`reason` is REQUIRED** (refused at build AND at file time). An unexplained explanation is not one.
  * **A mark is scoped to ONE audited scope.** `project` is required and `mark_verdict` refuses to apply a
    mark whose project is not the audited one — an external mark in one tenant must never silence a finding
    in another, and two tenants legitimately run same-NAMED services (`example-session`, `example-web`).
    A mark whose scope cannot be CONFIRMED (the caller did not say which project was audited) does not
    apply either: an unconfirmed scope is an unknown, and an unknown must not read as an all-clear.

    **`project` IS THE AUDITED SCOPE, WHICHEVER SURFACE IS BEING AUDITED**, and the overload is stated
    here rather than left to be inferred from a field name: a GCP PROJECT for the cloud footprint
    (`provider="gcp"`), an APEX for the DNS surface (`provider="cloudflare"`,
    `physical.dns_reconcile`). One type serves both because the disposition is the same act — a
    custodian recording, with an author, a date and a reason, that a discovered thing is somebody else's
    to run — and because the identity keeps them apart for free: the uuid5 is over
    `(provider, project, kind, resource_id)`, so a `cloudflare` mark and a `gcp` mark naming the same
    string are two records that can never supersede one another, and `mark_verdict` refuses a mark whose
    provider is not the audited one before its resource_id is ever consulted.
  * **`expires_at` is honoured.** An expired mark does NOT explain the resource — it reverts to `unfiled`
    and the report SAYS the mark expired rather than silently dropping it. An eternal ignore is how audits
    die; the expiry is the mechanism that forces a periodic re-decision. Absent `expires_at` means no
    expiry, which is legitimate for genuinely permanent third-party infra (the console should still default
    to setting one).
  * **Re-marking SUPERSEDES.** The `uuid` is a deterministic uuid5 of
    `externally_managed:{provider}:{project}:{kind}:{resource_id}`, so re-marking the same resource with a
    better reason (or a new expiry) rewrites ONE leaf instead of accreting a pile of half-true marks.

A mark is NOT a `filed` record and `physical.footprint` keeps the two classes apart: "we run this and
recorded it" and "someone else runs this" are different facts, and collapsing them destroys the report's
meaning — a `filed` count would then include resources no custodian record actually claims.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID, uuid5

EXTERNALLY_MANAGED_YTYPE = "/ytypes/externally_managed/"
EXTERNALLY_MANAGED_FOLDER = "externally_managed"
_UUID_NAMESPACE = UUID("5840101b-1dd9-4240-9618-701f5fd0d7d3")

# The verdicts `mark_verdict` returns — whether a mark EXPLAINS the resource it names, and when it does not,
# WHY. The "why" is load-bearing: a mark that stops applying must be reported, never silently dropped, or
# the operator sees a finding they already dispositioned re-raised with no hint that their disposition is
# the thing that lapsed.
APPLIES = "applies"
EXPIRED = "expired"              # `expires_at` has passed — a re-decision is due
OUT_OF_SCOPE = "out_of_scope"    # a different project/provider, or a scope that cannot be confirmed
INVALID = "invalid"              # malformed (no reason, no resource, unparseable expiry) — explains nothing

EXTERNALLY_MANAGED_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "externally_managed",
    "label": "Externally Managed Resource",
    "description": (
        "The custodian's explicit record that a DISCOVERED cloud resource is managed by someone else — the "
        "third disposition beside a system-service record and a deployment record, and what makes the "
        "audit's unexplained set CLOSED rather than open-ended. 'Not ours' is a CLAIM the custodian makes "
        "on a record, with an author (marked_by), a date (marked_at) and a reason (required) — an absence "
        "is indistinguishable from an oversight. Scoped to ONE project: a mark never applies to another "
        "tenant. expires_at (optional) forces a periodic re-decision; an EXPIRED mark stops explaining the "
        "resource and the reconcile says so. The uuid5 is on (provider, project, kind, resource_id), so "
        "re-marking the same resource SUPERSEDES its record. Book-local + per-custodian — no global "
        "schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "provider": {"type": "string",
                         "description": "The cloud provider the resource lives with (gcp today). Part of "
                                        "the uuid5 identity; a mark for one provider does not explain "
                                        "another's resource."},
            "project": {"type": "string",
                        "description": "The audited SCOPE this mark belongs to — REQUIRED, and never "
                                       "global. It is a CLOUD PROJECT on the cloud-footprint surface "
                                       "(provider=gcp) and an APEX on the DNS surface "
                                       "(provider=cloudflare, physical.dns_reconcile): each audit is "
                                       "bounded by one scope, and this field names which one. The "
                                       "overload is stated rather than silent because the field is read "
                                       "by name — the uuid5 is over (provider, project, kind, "
                                       "resource_id), so a cloudflare mark and a gcp mark for the same "
                                       "id are different records, and mark_verdict refuses a mark whose "
                                       "scope is not the audited one. An external mark in one scope must "
                                       "not silence a finding in another; two tenants legitimately run "
                                       "same-named services, and two apexes legitimately carry the same "
                                       "host label."},
            "kind": {"type": "string",
                     "description": "The DISCOVERED kind this mark explains (cloudrun_service, "
                                    "appengine_service, bucket, …) — the same vocabulary the footprint "
                                    "reconcile receives, so no consumer has to translate."},
            "resource_id": {"type": "string",
                            "description": "The canonical provider id of the resource being explained — "
                                           "matched against the discovered id exactly (normalized), the "
                                           "same deterministic matching the reconcile uses everywhere."},
            "reason": {"type": "string",
                       "description": "REQUIRED free text: why this is somebody else's to run. An "
                                      "unexplained explanation is not one, and this is the field a future "
                                      "operator re-decides from."},
            "marked_by": {"type": "string",
                          "description": "The custodian address that made the claim — the disposition is "
                                         "auditable in its own right."},
            "marked_at": {"type": "string",
                          "description": "ISO datetime the claim was made."},
            "expires_at": {"type": "string",
                           "description": "Optional ISO datetime after which this mark STOPS explaining "
                                          "the resource (it reverts to unfiled and the report names the "
                                          "expiry). Absent = no expiry — legitimate for permanent "
                                          "third-party infra, but the console should default to setting "
                                          "one: an eternal ignore is how an audit dies."},
        },
        "required": ["provider", "project", "kind", "resource_id", "reason", "marked_by", "marked_at"],
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_ts(value) -> Optional[datetime]:
    """An ISO datetime → an aware UTC `datetime`, or None when it cannot be parsed. A naive timestamp is
    read as UTC (the whole codebase writes `…Z`). None on failure rather than a raise, because the CALLER
    must decide what an unreadable expiry means — and the answer is never "treat it as not expired"."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mark_verdict(mark: dict, *, project: Optional[str], provider: Optional[str] = None,
                 kind: Optional[str] = None, now: Optional[str] = None) -> tuple:
    """Does this mark EXPLAIN a resource in the audited (provider, project), right now? Returns
    `(verdict, why)` — `verdict` one of APPLIES / EXPIRED / OUT_OF_SCOPE / INVALID, and `why` a short
    human sentence for the report (empty when it applies).

    Every non-APPLIES verdict is something the report must SAY, not something it may drop: a resource whose
    only explanation lapsed looks exactly like a resource that was never explained, and the difference —
    "your disposition expired" vs "nobody has ever looked at this" — is the whole difference between a
    prompt to re-decide and a fresh investigation.

    `project=None` means the caller did not say which project was audited, so the mark's scope cannot be
    CONFIRMED. That is OUT_OF_SCOPE, deliberately: an unconfirmed scope is an unknown, and this codebase
    does not render an unknown as an all-clear.

    `kind` is the DISCOVERED kind being judged, when there is one. A mark explains one kind of resource, and
    a mismatch is an ordinary case rather than an exotic one: Cloud Run and App Engine arrive under
    different discovered kinds while ONE record type covers both platforms
    (`physical.cloudrun`), so a console filling `kind` from the record type produces a
    `cloudrun_service` mark against an `appengine_service` resource routinely. It is judged HERE, and
    therefore REPORTED, rather than filtered out upstream — a mark that is silently ignored is the eternal
    ignore this type exists to prevent, reached from the other side: the operator dispositioned the
    finding, the finding re-raises forever, and the run never says why. `kind=None` skips the test (the
    pass over marks that matched no discovered resource at all)."""
    if not str(mark.get("reason") or "").strip():
        return INVALID, "the mark carries no reason, so it explains nothing (a mark without a reason is refused)"
    if not str(mark.get("resource_id") or "").strip():
        return INVALID, "the mark names no resource_id"
    mark_project = str(mark.get("project") or "").strip()
    if not mark_project:
        return OUT_OF_SCOPE, "the mark names no project, so it is scoped to nothing"
    if not project:
        return OUT_OF_SCOPE, (f"the mark is scoped to project {mark_project!r} and the reconcile was not "
                              f"told which project it audited, so the scope cannot be confirmed")
    if mark_project.lower() != str(project).strip().lower():
        return OUT_OF_SCOPE, (f"the mark is scoped to project {mark_project!r}, not the audited "
                              f"{project!r} — a mark in one tenant never silences a finding in another")
    mark_provider = str(mark.get("provider") or "").strip()
    # Symmetric with the project rule above: an ABSENT provider is scoped to nothing, never to everything.
    # (Only reachable for a hand-written record — build and file both require the field.)
    if not mark_provider:
        return OUT_OF_SCOPE, "the mark names no provider, so it is scoped to nothing"
    if provider and mark_provider.lower() != str(provider).strip().lower():
        return OUT_OF_SCOPE, (f"the mark is for provider {mark_provider!r}, not the audited {provider!r}")
    if kind is not None and str(mark.get("kind") or "").strip() != str(kind).strip():
        return OUT_OF_SCOPE, (f"the mark explains a {mark.get('kind')!r}, and this resource was discovered "
                              f"as a {kind!r} — re-mark it with the discovered kind (the kind is part of "
                              f"the mark's identity, so the wrong-kind mark stays in the book until it is "
                              f"superseded)")
    if mark.get("expires_at") is not None:
        expires = _parse_ts(mark.get("expires_at"))
        if expires is None:
            return INVALID, (f"the mark's expires_at {mark.get('expires_at')!r} cannot be read as a "
                             f"datetime, so whether it still applies is unknown — and an unknown expiry "
                             f"must not be read as 'not expired'")
        moment = _parse_ts(now) or datetime.now(timezone.utc)
        if expires <= moment:
            return EXPIRED, (f"the mark expired at {mark['expires_at']} — it no longer explains this "
                             f"resource; re-decide (re-mark with a new expiry) or treat it as a finding")
    return APPLIES, ""


def build_externally_managed(kind: str, resource_id: str, *, project: str, reason: str,
                             marked_by: str, provider: str,
                             marked_at: Optional[str] = None, expires_at: Optional[str] = None,
                             name: Optional[str] = None, label: Optional[str] = None,
                             description: Optional[str] = None) -> dict:
    """A schema-valid `externally_managed` yObj — the custodian's claim that `resource_id` is somebody
    else's to run.

    REFUSALS, checked here at build time (and re-checked by the strict gate at filing, and again by
    `Inventory.file_externally_managed`): `reason` is required — a mark that does not say WHY is a
    permanent blindfold nobody can later re-decide from; `project` and `provider` are required and have NO
    default — a mark is scoped to ONE (provider, project) and an unstated half of that coordinate would let
    one tenant's disposition silence another's finding; `kind` and `resource_id` are required — a mark that
    names no resource explains no resource.

    `marked_at` defaults to now (the moment of the claim, which is not an invention). `expires_at` is
    optional and, when set, is HONOURED by the reconcile: past it, the mark stops explaining the resource
    and the report names the expiry.

    `uuid` is a deterministic uuid5 of `(provider, project, kind, resource_id)`, so RE-MARKING the same
    resource supersedes its record in place rather than filing a second, competing claim."""
    kind = str(kind or "").strip()
    resource_id = str(resource_id or "").strip()
    project = str(project or "").strip()
    provider = str(provider or "").strip()
    reason = str(reason or "").strip()
    marked_by = str(marked_by or "").strip()
    if not kind:
        raise ValueError("an externally_managed mark needs the discovered `kind` it explains")
    if not resource_id:
        raise ValueError("an externally_managed mark needs the `resource_id` it explains")
    if not provider:
        raise ValueError("an externally_managed mark needs its `provider`")
    if not project:
        raise ValueError("an externally_managed mark needs the `project` it is scoped to — a mark is "
                         "scoped to ONE project, never global, or a disposition in one tenant would "
                         "silence a finding in another")
    if not reason:
        raise ValueError("an externally_managed mark needs a `reason` — an unexplained explanation is not "
                         "one, and a mark with no reason is a permanent blindfold nobody can re-decide from")
    if not marked_by:
        raise ValueError("an externally_managed mark needs `marked_by` — the disposition is auditable in "
                         "its own right (who claimed this, when, and why)")
    if expires_at is not None and _parse_ts(expires_at) is None:
        raise ValueError(f"expires_at={expires_at!r} is not a readable ISO datetime — an expiry the "
                         f"reconcile cannot read cannot be honoured")
    yobj: dict = {
        "ytype": EXTERNALLY_MANAGED_YTYPE,
        "ytype_label": "Externally Managed Resource",
        "name": name or resource_id,
        "label": label or f"{kind} {resource_id} (externally managed)",
        "description": description or f"{kind} {resource_id} in {project} is externally managed: {reason}",
        "uuid": str(uuid5(_UUID_NAMESPACE,
                          f"externally_managed:{provider}:{project}:{kind}:{resource_id}")),
        "graph": [],
        "provider": provider,
        "project": project,
        "kind": kind,
        "resource_id": resource_id,
        "reason": reason,
        "marked_by": marked_by,
        "marked_at": marked_at or _now_iso(),
    }
    if expires_at is not None:
        yobj["expires_at"] = expires_at
    return yobj
