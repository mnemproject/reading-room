"""The DNS audit's LIFECYCLE — a cname audit is a RUN somebody signs, not a report nobody answers for.

`physical.audit_run` established that lifecycle for the cloud footprint and paid for four properties that
this surface needs identically. This module is the DNS surface's face on it, and it is deliberately three
small functions rather than a second lifecycle:

  * **reused as-is** — `build_audit_run` (the immutable open, the derived count, the RANDOM run uuid),
    `run_report`, `check_scope_agrees`, `check_close_moment`, `close_audit_run`, and
    `Inventory.file_audit_run`'s write-path gates. All of them are about a RUN, and a run is a run.
  * **twinned here** — `current_report`, `close_blockers` and `closed_claim`, because each reads the
    completeness statement and asks a question phrased for the surface it belongs to.

The properties, restated where they are enforced rather than assumed:

**FROZEN DISCOVERY, CURRENT JUDGEMENT.** `findings` is immutable from the first write
(`audit_run.RECORDED_DISCOVERY`, enforced by `Inventory.file_audit_run`), and the dispositions over it are
re-derived at close time (`dns_reconcile.domain_redisposition`). A re-file may advance the lifecycle; it
may never change what the run saw.

**THE ASYMMETRY IS KEPT, AND IT IS NOT AN OVERSIGHT.** A MARK filed since the run opened DOES clear its
finding at close — a mark is a record in the book, so re-judging can see it, and without this a run that
opened with a finding could never be closed at all. A host since correctly FILED as a `domain_mapping`
does NOT clear its finding, because that is a change to the BOOK'S RECORD OF THE WORLD which only a new
reconcile against live DNS can confirm: the run's evidence is the live rows as they were, and re-reading
them is re-running the audit. The honest way to show the surface changed is a new run.

**A COVERAGE GAP SURVIVES EVERY DISPOSITION.** No mark makes a blind run sighted; a run that loaded zero
mappings stays unclosable until somebody re-audits with the book actually in hand.

**THE RUN UUID IS RANDOM.** Two audits of one apex are two runs and must not supersede each other — that
sequence IS the audit trail.

**MARK SCOPING.** A finding here is dispositioned with the SAME `externally_managed` record type the cloud
surface uses, at `provider="cloudflare"`, `project=<apex>`, `kind="dns_host"`. Its uuid5 is over
`externally_managed:{provider}:{project}:{kind}:{resource_id}`, so a cloudflare mark and a gcp mark for
the same string are different records and neither can be mistaken for the other; the scope test inside
`mark_verdict` then refuses a mark from the wrong (provider, project) OUT LOUD rather than dropping it.
"""
from __future__ import annotations

from typing import Optional

from .audit_run import (SURFACE_DNS, build_audit_run, check_scope_agrees,  # noqa: F401 — re-exported
                        close_audit_run, run_report)
from .dns_reconcile import DNS_PROVIDER, domain_redisposition
from .domain_mapping import normalize_host


def build_domain_audit_run(report, *, apex: str, opened_by: Optional[str] = None,
                           started_at: Optional[str] = None, run_uuid: Optional[str] = None,
                           expect_discovered: Optional[int] = None) -> dict:
    """An OPEN `audit_run` recording what the cname reconcile found under `apex`, at `started_at`.

    `build_audit_run` with this surface's coordinates and nothing else: `provider="cloudflare"`,
    `project=<normalized apex>` — the same pair every mark on this surface is scoped to, so the run header
    and the dispositions are matched on one coordinate rather than on two that have to be kept equal.

    `expect_discovered` is the caller's own count of what the discovery returned, and passing it is what
    checks that the report was built from THIS listing (`build_audit_run` raises on a mismatch). It is the
    one error nothing downstream could detect, because the run would then be an audit trail assembled from
    two moments."""
    apex = normalize_host(apex)
    if not apex:
        raise ValueError("a domain audit run needs the `apex` it audited — the apex is the scope the "
                         "discovery was bounded by and what every externally_managed mark on this "
                         "surface is scoped to; a run that cannot say which apex it saw can be judged "
                         "against neither")
    return build_audit_run(report, provider=DNS_PROVIDER, project=apex, opened_by=opened_by,
                           started_at=started_at, run_uuid=run_uuid,
                           expect_discovered=expect_discovered, surface=SURFACE_DNS)


def domain_current_report(run: dict, *, marks, now: Optional[str] = None):
    """The run's FROZEN discovery judged against the dispositions as they stand NOW — the report a close
    is decided on. `audit_run.current_report`'s twin, differing only in which surface's completeness is
    re-stated.

    `run_report` stays the way to read what the audit SAW; this is the way to read where those findings
    STAND. Neither writes anything, and the scope comes off the run's own immutable header — CHECKED
    first against the scope the findings themselves recorded, here as well as at the build and write
    paths, because a relabelled dict never has to pass either."""
    report = run_report(run)
    check_scope_agrees(run.get("provider"), run.get("project"), {"completeness": report.completeness})
    return domain_redisposition(report, marks, apex=run.get("project"), now=now)


def domain_close_blockers(run: dict, *, marks, now: Optional[str] = None) -> list:
    """Every reason this DNS run may NOT be closed, each an operator-readable sentence. Empty iff it may.

    CONSUMED, NOT RE-DERIVED. `FootprintReport.why_not_clean` is the single derivation of "may this run
    describe itself as clean", and it is surface-agnostic — an unrecorded host, a mark that lapsed, a
    coverage gap and a retired-but-live record are the same classes of problem whatever was discovered. So
    this function's own contribution is exactly one row, the OTHER half of `is_clean`: was completeness
    positively ESTABLISHED. That stays separate precisely so `closed is None` — nothing discovered at all
    — reads as "nothing is wrong and nothing was established" rather than as a finding. It is still not
    something to close over: an apex whose listing returned nothing and one whose listing failed are
    indistinguishable from here.

    `marks` is REQUIRED and has no default, `close_blockers`' reason exactly: a caller who forgot would
    silently get the stalest possible answer — every disposition read as absent — and a gate whose
    severity depends on whether its caller remembered an argument is not a gate."""
    report = domain_current_report(run, marks=marks, now=now)
    blockers = list(report.why_not_clean)
    if report.completeness.get("closed") is not True:
        blockers.append(
            "the completeness of the cname surface was not positively established, so there is no closed "
            "set to close over: " + (report.completeness.get("statement")
                                     or "the run states no completeness at all"))
    return blockers


def domain_closed_claim(run: dict, *, marks, now: Optional[str] = None) -> str:
    """What closing THIS run asserts, in words — and what it does not.

    Stored on the closed record so the scope travels with the claim. What was established is that every
    live host under the apex which a SERVICE record type addresses was accounted for, at the moment of the
    discovery. What was NOT established: anything about the zone's mail, verification or other records
    (categorized, never reconciled — no `domain_mapping` was ever meant to exist for them), and anything
    about whether the mapped hosts point where they should, which is
    `physical.domain_mapping.audit_cnames`' question and a different audit. An unqualified claim would let
    a later reader — or a console — render this as "the DNS of this apex is correct", which nothing here
    checked.

    The completeness sentence quoted is the RE-JUDGED one, the same one the close was granted on. Quoting
    the run's stored statement instead would put "NOT closed" inside a record whose status says it was
    closed — a claim contradicting its own evidence, permanently, in the audit trail."""
    c = domain_current_report(run, marks=marks, now=now).completeness
    return (f"every live host under {run.get('provider')} apex {run.get('project')} was accounted for as "
            f"of the discovery at {run.get('started_at')}: {c.get('statement') or 'no statement'} "
            f"This claim covers the SERVICE record types (CNAME/A/AAAA) only — the zone's mail, "
            f"verification and other records are classified and part of no closed set — and it says "
            f"nothing about whether the recorded hosts resolve to a running service, which is a separate "
            f"audit (physical.domain_mapping.audit_cnames).")
