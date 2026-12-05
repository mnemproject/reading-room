"""The `audit_run` yType — an audit is a RUN with a LIFECYCLE, not a report nobody has to answer for.
A book-local type in the custodian's `/.ytypes/`, records
in their own `audit_runs/` area (alongside, never inside, the 7 infra folders).

The lifecycle IS the point:

  * **Opening** a run records what was discovered, at a moment, immutably — the provider, the project,
    how many resources the discovery returned, and the reconcile report VERBATIM.
  * A finding is **dispositioned** by filing an `externally_managed` mark or by fixing the world
    (filing the missing service record, finishing the teardown, deleting the stray resource).
  * **Closing REFUSES while any finding is undispositioned, and NAMES them.** A close is a claim that the
    surface was fully accounted for; it must not be possible to make that claim falsely.
  * A **closed run is IMMUTABLE**. Re-auditing opens a NEW run — the history of what was accounted for
    when IS the audit trail. A run that could be edited after the fact records nothing.

**THE DISCOVERED SET IS FROZEN; THE JUDGEMENT OVER IT IS CURRENT**. `close_blockers` takes the
custodian's marks AS THEY STAND NOW and re-judges the run's own stored findings against them
(`footprint.redisposition`), so closing means *"I have accounted for everything this run found"* — which
is the claim a custodian actually wants to make, and the only reading under which `close` has a purpose.

Judging the stored findings against the verdicts baked into them at OPEN time instead read as a snapshot
being immutable in BOTH senses at once: a disposition filed after the run opened could not affect it, so
the real flow was mark → RE-OPEN → close, a run that opened with a finding could never be closed at all,
and `list_audit_runs(status="open")` grew without bound with nothing able to drain it. Nothing of the
record is rewritten to fix that. `findings` is read and never written; `RECORDED_DISCOVERY` keeps it
immutable from the first write; and the boundary is exact — only DISPOSITIONS are re-derived, never the
WORLD. A resource that was `unfiled` when the run opened and has since been properly FILED is still a
finding on THIS run, because seeing that would mean reading the live footprint, which is re-running the
audit. The honest way to show the world changed is a new run; a mark is the only disposition that is a
RECORD in the book rather than a change to the cloud, and so the only one a close can see.

**The refusal is not derived here.** `physical.footprint._NOT_CLEAN_REASONS` is already the single
derivation of "may this run describe itself as clean?", already phrased as operator-readable sentences,
and "close refuses while any finding is undispositioned, and names them" is exactly that question plus
"was completeness positively established?". So `close_blockers` re-judges the stored report through
footprint's own one derivation and reads `why_not_clean` off the result. Three consecutive rounds of
defects on that report came from re-deriving cleanliness in a second place and fixing one copy while
desynchronising the other; a close gate with its own opinion of what counts as a finding would be the
fourth, and the one whose failure mode is a false all-clear signed by the custodian.

**NO DERIVED VERDICT IS STORED.** The closed record carries the facts and its scoped `closed_claim`, and
never `is_clean` / `why_not_clean` — a stored verdict is a second derivation that ages, and it is doubly
wrong once the verdict is a function of dispositions that keep moving.

**FOUR PROPERTIES that are easy to get wrong, each stated where it is enforced:**

1. **A close is scoped to the SERVICE surface.** `is_clean`'s completeness conjunct is a claim about
   `SERVICE_DISCOVERY_KINDS` alone — buckets, keys and IPs classify normally and can be `filed` against
   any record whose id merely matches, so a bucket claimed by a `/ytypes/machine/` device record leaves
   the run closable. That is the report's honest reach, and the closed record SAYS so (`closed_claim`)
   rather than letting a reader inflate it into "every discovered resource is positively accounted for".
   A claim wider than its evidence is the failure this plan exists to prevent, and it would be signed.
2. **A COVERAGE GAP is an absolute bar** — and it is a statement about what the audit could not SEE, so a
   resource the run positively accounts for never contributes to one (`footprint.coverage_gaps`). Both
   halves matter here, because a close is where a mis-drawn gap becomes permanent: closing a blind run
   would assert completeness over a surface it never observed, and calling a fully-accounted-for book
   blind would leave an honest custodian unable to close ANY run, while a single retired decoy record
   satisfied the rule. The bar itself is a row of `_NOT_CLEAN_REASONS`, so it blocks the close with
   everything else, and nothing an operator can file disposes of it: the fix is to the audit (the loader,
   the book coordinates, the read permission), never to the deployment.
3. **An unknown-KIND resource is dispositionable.** A kind in neither `NOT_MODELED_KINDS` nor
   `FILEABLE_KINDS` reaches the matching stage and can land in `unfiled`; `externally_managed` marks
   apply by `(project, provider, kind, resource_id)` with no vocabulary check, so such a resource can be
   marked. It has to be: a finding that can be raised but never dispositioned would deadlock
   close-refuses-while-undispositioned permanently, with no action available that would ever let the run
   close. `test_audit_run.py` pins it end to end.
4. **The recorded discovery is IMMUTABLE from the first write, not from the close** (`RECORDED_DISCOVERY`,
   enforced by `Inventory.file_audit_run`). Gating only mutations of a CLOSED record left a laundering
   path made entirely of legal writes: re-file the still-open run with clean findings, then close it
   normally. The close gate cannot object, because by then there is nothing to object to — and the result
   is an immutable record carrying the original uuid and moment over evidence edited before anyone signed
   it. A re-file may advance the LIFECYCLE; it may never change what the run saw.
5. **The disposition PERSISTS across runs, and REACHES BACKWARD into the run that raised the finding.** A
   finding dispositioned in run N does not re-raise in run N+1, because the disposition is a RECORD in the
   book that every subsequent reconcile reads — not a dismissal attached to this run. That is the whole
   reason this is a record and not a checkbox: a per-run dismissal trains the operator to dismiss without
   reading, which is worse than no audit. And because it is a record rather than a dismissal, run N can be
   closed over it too: `close_blockers` re-judges run N's frozen findings against the marks as they stand
   now. An expired mark reaches backward the same way — the finding it explained returns, and the
   run that had closable blockers yesterday has one again today, NAMING the lapse.

**TWO KNOWN GAPS, deliberately left for their own change rather than smuggled in here:**

  * `open` and `closed` are the whole vocabulary, so a run nobody will ever disposition (an abandoned
    audit, a project torn down before its findings were answered) has no terminal state and stays in
    `list_audit_runs(status="open")` forever. Since the judgement became current that is a residue rather than
    the fate of every
    run with a finding — dispositioning the findings closes the run that raised them — but it is not a
    small residue, and the re-judging should not be read as having drained the list. A mark is the only
    disposition a close can see, so a run carrying a COVERAGE GAP, a `stale` record, a RETIRED-BUT-LIVE
    resource or an UNATTRIBUTED match stays open until somebody re-audits, no matter what is filed; and a
    run nobody will ever answer (a project torn down mid-audit) has nowhere to go at all. A third status
    is a real lifecycle change: it needs a rule
    for who may abandon a run and what an abandonment CLAIMS (it is not a close), and the console has
    to show the difference or operators will read it as one. Adding it silently here would put a second,
    weaker way to make a finding disappear next to the one this type exists to make hard.
  * a discovery with NO services on it can never close, because `completeness["closed"]` stays None. That
    is an earlier rule ("an empty listing and a failed one are indistinguishable from here, so neither is a
    clean bill") and this type is simply its first consumer with teeth. A genuinely empty project may well
    deserve a closing rule — but only once something can tell "listed successfully, found nothing" from
    "the listing failed", which the REPORT cannot: `ops/cloud-footprint.py` holds that signal (its
    `errors` list) and does not pass it. That plumbing is the change, and it belongs where the signal is.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

from .footprint import FootprintReport, redisposition, report_as_dict, report_from_dict

AUDIT_RUN_YTYPE = "/ytypes/audit_run/"
AUDIT_RUN_FOLDER = "audit_runs"

OPEN = "open"
CLOSED = "closed"
STATUSES = (OPEN, CLOSED)

# WHICH SURFACE A RUN AUDITED — the GCP service footprint, or the live DNS under one apex
# (`physical.dns_reconcile`). Both are audits with this identical lifecycle, both file into `audit_runs/`,
# and their findings are NOT interchangeable: a DNS run judged by the service close gate would be asked
# whether its completeness statement closed the SERVICE surface, which it never claims, and would be
# refused for a reason that is not about it — or, with the terms lining up differently, closed on a gate
# that never looked at the finding it had. So the surface is a FIELD on the record and the close gate is
# dispatched on it (`blockers_for` / `claim_for`), rather than being an assumption every caller has to
# hold correctly.
SURFACE_SERVICE = "service"
SURFACE_DNS = "dns"
SURFACES = (SURFACE_SERVICE, SURFACE_DNS)

# WHAT THE RUN SAW — immutable from the first write (`Inventory.file_audit_run`). A re-file may advance the
# LIFECYCLE (open → closed) and nothing else: refusing only mutations of a CLOSED record left a laundering
# path built entirely of legal writes — re-file the still-open run with clean findings, then close it
# normally, and the immutable result carries the original run's uuid and moment over evidence that was
# edited before anyone signed it.
#
# `surface` is frozen with the rest because it DECIDES WHICH GATE JUDGES THE CLOSE (`blockers_for`). A
# re-file free to change it would be the laundering path again, one level up and needing no edit to the
# evidence at all: relabel a DNS run `service` and its close is judged by a derivation whose completeness
# question its findings never answer. What a re-file may advance is the lifecycle; which audit this is, is
# part of what the run saw. The corollary — a stored run with NO `surface` cannot be BACKFILLED with one,
# because stating it is a change to the recorded discovery — is spelled out on `surface_of`, along with
# why nothing needs backfilling.
RECORDED_DISCOVERY = ("started_at", "provider", "project", "surface", "discovered_count", "findings")


class AuditRunNotClosable(ValueError):
    """A close refused. `.blockers` is the list of operator-readable sentences naming WHY — the same
    sentences the report itself prints, so the console shows the operator one vocabulary."""

    def __init__(self, message: str, blockers: list) -> None:
        super().__init__(message)
        self.blockers = list(blockers)


class AuditRunUnjudgeable(AuditRunNotClosable):
    """No gate could be selected for this run at all — its `surface` is a value this code does not know
    (`SURFACES`). Distinct from `AuditRunNotClosable`, and a SUBCLASS of it, and both halves are deliberate.

    A SUBCLASS, because "this run cannot be closed" is true and a caller that catches the audit's own error
    type is asking exactly that question: raising a bare `ValueError` from inside `blockers_for` meant a
    console with `except AuditRunNotClosable` returned a 500 for a record the audit itself refuses to
    judge — a bug report about the console, for a malformed record. `.blockers` carries the refusal
    sentence, so a caller that only renders blockers shows the operator something true.

    DISTINCT, because the two refusals are answered differently and one of them is not the operator's work
    at all. `AuditRunNotClosable` means the gate ran and named findings to disposition; this means NO gate
    ran, nothing was judged, and there is nothing to disposition — the record itself is wrong, and (since
    the recorded discovery is immutable) the remedy is a NEW run, never an edit to this one."""


AUDIT_RUN_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.0.0 → 1.1.0 — ADDITIVE: `surface`. OPTIONAL, for `domain_mapping` 1.1.0's reason: a run filed
    # before the field existed cannot carry one, and a required field would fail every stored run on a
    # re-file — and an open run IS re-filed (that is the close). Absent reads `SURFACE_SERVICE`
    # (`surface_of`), which is not a default disposition but a true statement: every run filed before this
    # field existed was a cloud-footprint run, because it was the only audit there was.
    #
    # The bump reaches existing books because `Inventory.file_audit_run` calls `ensure_audit_run_type`
    # (register-or-UPGRADE) before every write — the register-or-upgrade lesson: a bump reached only by the
    # founding-time definer is inert, and this book's own strict validation then rejects the first record
    # carrying the new property.
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "audit_run",
    "label": "Cloud Footprint Audit Run",
    "description": (
        "One EXECUTION of the cloud-footprint audit, with a lifecycle. Opening records what was "
        "discovered at a moment — the provider, the project, the count, and the reconcile report "
        "verbatim — and the record is the evidence the close is judged against. Closing is a CLAIM that "
        "the service surface was fully accounted for, and it is REFUSED while any finding is "
        "undispositioned (file an externally_managed mark, or fix the world) or while the run carries a "
        "coverage gap over a class it could not see. A closed run is immutable; re-auditing opens a NEW "
        "run, and the sequence of runs is the audit trail. Book-local + per-custodian — no global "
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
            "started_at": {"type": "string",
                           "description": "ISO datetime the discovery this run records was taken. The "
                                          "run's findings are a statement about that moment and no "
                                          "other."},
            "provider": {"type": "string",
                         "description": "The cloud provider audited (gcp today)."},
            "project": {"type": "string",
                        "description": "The project id audited — the boundary the discovery was scoped "
                                       "to, and what every externally_managed mark's own scope was "
                                       "checked against."},
            "surface": {"type": "string", "x:enum": list(SURFACES),
                        "description": "Which surface this run audited — service (the GCP cloud "
                                       "footprint) or dns (the live records under one apex). It decides "
                                       "WHICH close gate judges the run, so it is part of the recorded "
                                       "discovery and cannot be changed by a re-file. Absent (legacy) "
                                       "reads service."},
            "discovered_count": {"type": "integer",
                                 "description": "How many live resources the discovery returned. Derived "
                                                "from the report's own classes, so it cannot drift from "
                                                "the findings it accompanies."},
            "findings": {"type": "object",
                         "description": "The physical.footprint reconcile report, VERBATIM (its declared "
                                        "fields, nothing derived). The verdict is recomputed from these "
                                        "facts by the report's one derivation whenever it is asked for; "
                                        "a STORED verdict would be a second derivation that ages, and a "
                                        "run closed against yesterday's opinion is a false all-clear."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "open | closed. A closed run is immutable — re-auditing opens a "
                                      "NEW run, because the history of what was accounted for when is "
                                      "the audit trail."},
            "opened_by": {"type": "string",
                          "description": "Optional: the address that ran the audit."},
            "closed_at": {"type": "string",
                          "description": "ISO datetime the close claim was made. Absent while open."},
            "closed_by": {"type": "string",
                          "description": "The address that CLAIMED the surface was accounted for. A "
                                         "close is a signed judgement, so it has an author."},
            "closed_claim": {"type": "string",
                             "description": "What the close actually asserts, in words, SCOPED: the "
                                            "SERVICE surface of one project at one moment. Stored so a "
                                            "later reader cannot inflate a narrow claim into 'every "
                                            "discovered resource was accounted for', which the report "
                                            "never established."},
        },
        "required": ["started_at", "provider", "project", "discovered_count", "findings", "status"],
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _report_of(source) -> FootprintReport:
    """A `FootprintReport` from either a report or a stored `findings` dict."""
    return source if isinstance(source, FootprintReport) else report_from_dict(source)


def check_scope_agrees(provider, project, findings) -> None:
    """The run HEADER states the scope, and the header WINS — it is what `RECORDED_DISCOVERY` freezes and
    what `current_report` takes the mark frame from. So a header that contradicts the scope the reconcile
    itself recorded (`findings.completeness`) is REFUSED here, at build and at the write path, and "the
    header wins" is never exercised over a contradiction.

    It has to be checked rather than trusted since the judgement became current: the header was decorative to
    the close gate while
    the gate read only the stored verdicts, and it is load-bearing now. `close_blockers` on a run relabelled
    `project="other-tenant"` would otherwise admit that tenant's marks against this tenant's findings — an
    audit trail that says which project it saw in one field and is judged by another.

    Only a STATED disagreement raises. An unconfirmed scope on either side is an unknown, not a
    contradiction: a completeness of `None` means the reconcile was never told which project it was
    judging, and an absent header means the caller handed in a bare findings blob — for which
    `_marks_in_frame` already answers "no mark is in this run's frame", the same refusal `mark_verdict`
    gives an unconfirmed scope. An unknown is never rendered here as an accusation any more than as an
    all-clear."""
    stated = (findings or {}).get("completeness") if isinstance(findings, dict) else None
    if not isinstance(stated, dict):
        return
    for field_, header in (("provider", provider), ("project", project)):
        said, header = stated.get(field_), str(header or "").strip()
        if said is None or not str(said).strip() or not header:
            continue
        if str(said).strip().lower() != header.lower():
            raise ValueError(
                f"this audit_run's header says it audited {field_}={str(header)!r} while its own findings "
                f"were reconciled against {field_}={str(said)!r} — the record states its scope twice and "
                f"the two disagree, so it cannot be judged against either. The header is the scope every "
                f"externally_managed mark is matched on; a run that is not sure which {field_} it saw "
                f"would silence findings in one tenant with dispositions from another.")


def discovered_count(report) -> int:
    """How many live resources the run saw, from the report's own classes. Every discovered resource
    lands in exactly ONE of these four (`reconcile_footprint`'s loop `continue`s from each), so this is
    the count itself rather than an estimate of it — and deriving it means the record's count can never
    disagree with the findings filed beside it."""
    r = _report_of(report)
    return len(r.filed) + len(r.unfiled) + len(r.not_modeled) + len(r.externally_managed)


def surface_of(run: dict) -> str:
    """Which surface this run audited — a `SURFACES` member. Absent reads `SURFACE_SERVICE`: every run
    filed before the field existed was a cloud-footprint run, so that is what those records MEAN, and this
    is a legacy-tolerant read rather than a default for new ones (`build_audit_run` always states it).

    An UNRECOGNIZED value is not coerced. It reaches `gate_surface`, which refuses — a run whose surface
    this code does not know is one whose findings it cannot judge, and quietly judging it as a service run
    would answer a question nobody asked with a gate that never looked at the right thing. It also never
    reaches the BOOK: `Inventory.file_audit_run` checks the value through this same reading before it
    files anything, because a filed run carrying one is WEDGED — see that method.

    **A LEGACY RUN CANNOT BE BACKFILLED WITH A `surface`, AND THAT IS THE RULE WORKING.** `surface` is part
    of `RECORDED_DISCOVERY`, so a re-file that adds it to a stored run whose field is absent is refused as
    a change to the recorded discovery — even though the value it would state (`service`) is the value this
    function already reads. A console "normalize the audit trail" action would therefore fail, and should:
    which audit a run IS, is part of what it saw, and the reading here is what makes the stored record
    already correct without touching it. Nothing needs backfilling; the filter (`list_audit_runs(
    surface=…)`) reads through this function for the same reason."""
    return str(run.get("surface") or SURFACE_SERVICE)


def gate_surface(run: dict) -> str:
    """The run's surface, CHECKED to be one this code can judge — the single wall in front of both
    dispatches (`blockers_for`, `claim_for`) and the write path.

    It is one function rather than a check inside each because the pair must never disagree: `claim_for`
    fell through to the SERVICE claim for any surface that was not `dns`, so a run with an unrecognized
    surface — refused by the gate — would still have had a service-worded claim built for it by the twin
    that is supposed to describe the very gate that granted the close. Raises `AuditRunUnjudgeable`
    (see its docstring on why that type and not a bare `ValueError`)."""
    surface = surface_of(run)
    if surface not in SURFACES:
        raise AuditRunUnjudgeable(
            f"audit run {run.get('uuid')} records surface={run.get('surface')!r}, which this code does "
            f"not know how to judge (known: {SURFACES}). It is refused rather than judged as a "
            f"{SURFACE_SERVICE!r} run: the close gate reads the run's own completeness statement, and "
            f"asking a statement about one surface the question belonging to another produces an answer "
            f"that is arbitrary in both directions.",
            [f"this run records surface={run.get('surface')!r}, which no gate in this code judges (known: "
             f"{SURFACES}) — nothing here is a finding you can disposition; the record itself cannot be "
             f"judged, and since its recorded discovery is immutable the remedy is a NEW run."])
    return surface


def blockers_for(run: dict, *, marks, now: Optional[str] = None) -> list:
    """Every reason this run may not be closed, FROM ITS OWN SURFACE'S gate — `close_blockers` for a
    service run, `domain_audit_run.domain_close_blockers` for a DNS one.

    THE DISPATCH IS THE WALL, and it is why `surface` is a field rather than a caller's assumption. The
    two gates ask structurally different questions of the completeness statement (was the SERVICE surface
    closed / was the CNAME surface closed), and a run judged by the wrong one is not merely mislabelled:
    its statement carries the other surface's terms, so the answer is arbitrary rather than conservative.
    `Inventory.file_audit_run` calls THIS, so the write path and `close_audit_run` cannot reach different
    gates for the same record.

    The domain import is lazy because `physical.domain_audit_run` imports this module at load — the
    lifecycle is the shared half and the surface is the specialization, so the edge only exists in one
    direction at import time."""
    if gate_surface(run) == SURFACE_DNS:
        from .domain_audit_run import domain_close_blockers  # noqa: PLC0415 — see the docstring

        return domain_close_blockers(run, marks=marks, now=now)
    return close_blockers(run, marks=marks, now=now)


def claim_for(run: dict, *, marks, now: Optional[str] = None) -> str:
    """What closing THIS run asserts, from its own surface's claim — `blockers_for`'s twin, and dispatched
    the same way (through `gate_surface`, the one wall) so the sentence stored on the record can never
    describe a surface other than the one the gate that granted the close was looking at, and so an
    unknown surface is refused HERE too rather than falling through to a service-worded claim."""
    if gate_surface(run) == SURFACE_DNS:
        from .domain_audit_run import domain_closed_claim  # noqa: PLC0415 — see `blockers_for`

        return domain_closed_claim(run, marks=marks, now=now)
    return closed_claim(run, marks=marks, now=now)


def build_audit_run(report, *, provider: str, project: str, opened_by: Optional[str] = None,
                    started_at: Optional[str] = None, run_uuid: Optional[str] = None,
                    expect_discovered: Optional[int] = None,
                    surface: str = SURFACE_SERVICE) -> dict:
    """An OPEN `audit_run` yObj recording what `report` discovered, at `started_at`.

    `report` is a `physical.footprint.FootprintReport` (or an already-stored `findings` dict). It is
    stored VERBATIM — the whole record's value is that it says what was true at a moment, so nothing is
    summarised away and no verdict is baked in.

    `expect_discovered`, when given, is the caller's own `len(discovered)` and a MISMATCH raises. The
    count is derived from the report either way; the check is there because a mismatch means the report
    was built from a different discovery than the one being recorded, and an audit trail assembled from
    two different moments is worse than none.

    The `uuid` is RANDOM, unlike every other record in this book. A run is an EVENT, not a keyed entity:
    two audits of the same project are two runs and must not supersede each other — that sequence IS the
    audit trail. (A deterministic uuid over (project, moment) would also let a re-run at the same second
    collide with a CLOSED run and be refused for a reason that has nothing to do with the audit.)"""
    provider = str(provider or "").strip()
    project = str(project or "").strip()
    surface = str(surface or "").strip()
    # Checked HERE, not merely declared in `x:enum` — that keyword is an extension jsonschema ignores
    # (`domain_mapping.mapping_record_refusal` spells out what trusting it cost), and this vocabulary
    # selects the close gate, so an unknown member is a run nothing can judge.
    if surface not in SURFACES:
        raise ValueError(f"an audit_run's `surface` must be one of {SURFACES}; got {surface!r} — the "
                         f"surface decides which close gate judges the run")
    if not provider:
        raise ValueError("an audit_run needs its `provider` — a finding is scoped to one cloud")
    if not project:
        raise ValueError("an audit_run needs the `project` it audited — the discovery is project-scoped, "
                         "and so is every mark that dispositions one of its findings; a run that does not "
                         "say which project it saw cannot be judged against either")
    n = discovered_count(report)
    if expect_discovered is not None and int(expect_discovered) != n:
        raise ValueError(
            f"the report classifies {n} resource(s) but the discovery handed in {expect_discovered} — "
            f"the report was not built from this discovery, and a run that records one moment's findings "
            f"beside another's count is not an audit trail")
    # Round-tripped rather than copied when it arrives as a dict: `report_from_dict` REFUSES a field this
    # code does not know, so a `findings` blob from a newer report shape is rejected here instead of being
    # stored into a run whose close would then be judged against fewer blockers than it was built with.
    findings = report_as_dict(report if isinstance(report, FootprintReport) else report_from_dict(report))
    check_scope_agrees(provider, project, {"completeness": findings.get("completeness")})
    started_at = started_at or _now_iso()
    scope = "project" if surface == SURFACE_SERVICE else "apex"
    return {
        "ytype": AUDIT_RUN_YTYPE,
        "ytype_label": "Cloud Footprint Audit Run",
        "name": f"audit {provider}:{project} {started_at}",
        "label": f"{surface} audit of {project} ({started_at})",
        "description": (f"{surface} audit of {provider} {scope} {project} at {started_at}: "
                        f"{n} live resource(s) discovered"),
        "uuid": str(run_uuid or uuid4()),
        "graph": [],
        "started_at": started_at,
        "provider": provider,
        "project": project,
        "surface": surface,
        "discovered_count": n,
        "findings": findings,
        "status": OPEN,
        **({"opened_by": str(opened_by)} if opened_by else {}),
    }


def run_report(run: dict) -> FootprintReport:
    """The run's stored reconcile report, rehydrated so its own derivations can be read off it."""
    findings = run.get("findings")
    if not isinstance(findings, dict):
        raise ValueError("an audit_run carries its reconcile report in `findings`; this record has none, "
                         "so there is nothing to judge a close against")
    return report_from_dict(findings)


def current_report(run: dict, *, marks, now: Optional[str] = None) -> FootprintReport:
    """The run's FROZEN discovery, judged against the dispositions as they stand NOW — the report a close
    is decided on. `marks` is the custodian's `externally_managed` records at this moment
    (`Inventory.list_externally_managed()`); `now` is the moment the judgement is made (the close moment),
    defaulting to actual now.

    `run_report` is the run AS RECORDED and stays the way to read what the audit SAW; this is the way to
    read where those findings STAND. Neither writes anything: the scope (provider, project) comes off the
    run's own immutable header, so a mark can never be judged against a project the run did not audit —
    and the header is CHECKED against the scope the findings themselves record before it is used, here
    rather than only at the build and write paths, because a relabelled dict never has to pass either."""
    # Rehydrated FIRST, so a findings blob that is malformed on its own terms (a newer report shape, a
    # truncated write) is refused as such rather than through whatever the scope check happens to notice
    # about it — the structural complaint is the true one and the actionable one.
    report = run_report(run)
    check_scope_agrees(run.get("provider"), run.get("project"), {"completeness": report.completeness})
    return redisposition(report, marks, project=run.get("project"),
                         provider=run.get("provider"), now=now)


def close_blockers(run: dict, *, marks, now: Optional[str] = None) -> list:
    """Every reason this run may NOT be closed, each an operator-readable sentence naming the findings it
    is about. Empty iff the run may be closed.

    `marks` is REQUIRED and has no default. Defaulting it would mean a caller who forgot silently got the
    stalest possible answer — every disposition read as absent — and a close gate whose severity depends
    on whether its caller remembered an argument is not a gate. It is keyword-only for the same reason
    `mark_verdict` refuses an unconfirmed project: the set of dispositions a close was judged against is
    part of the claim, so it is stated, never assumed.

    CONSUMED, not re-derived: `FootprintReport.why_not_clean` is already the single derivation of "may
    this run describe itself as clean", and a close is that claim made by a person. This function's own
    contribution is one row — the OTHER half of `is_clean`, that completeness was positively ESTABLISHED —
    which the report deliberately keeps as a separate tri-state so "something is wrong" and "nothing is
    wrong and nothing was established" stay distinguishable. `closed is None` (nothing discovered at all,
    or a footprint with no services in it) is not a finding, and it is still not something to close over:
    an empty listing and a failed one are indistinguishable from here.

    What the re-judging can and cannot see is `footprint.redisposition`'s boundary, and it is worth
    restating where the refusal is issued: a mark filed since the run opened DOES clear its finding here, a
    mark that has since expired brings the finding back and names the lapse, and a resource that was
    `unfiled` and has since been correctly FILED does NOT — that is a change to the world, visible only to
    a new audit. A COVERAGE GAP survives every disposition, absolutely: no mark makes a blind run sighted.

    An already-CLOSED run has no blockers to report — closing it again is refused by `close_audit_run` as
    an immutability violation, which is a different sentence from "you have findings outstanding"."""
    report = current_report(run, marks=marks, now=now)
    blockers = list(report.why_not_clean)
    if report.completeness.get("closed") is not True:
        blockers.append(
            "the completeness of the service surface was not positively established, so there is no "
            "closed set to close over: " + (report.completeness.get("statement")
                                            or "the run states no completeness at all"))
    return blockers


def closed_claim(run: dict, *, marks, now: Optional[str] = None) -> str:
    """What closing THIS run asserts, in words — and, as importantly, what it does not.

    Stored on the closed record so the scope travels with the claim. `is_clean` is a statement about the
    SERVICE surface (`footprint.SERVICE_DISCOVERY_KINDS`); the other discovered kinds classify normally
    and a bucket can read `filed` because some record's id happened to match it. Leaving the claim
    unqualified would let a later reader — or a console — render a narrow, earned statement as "every
    resource in this project is accounted for", which nothing in the report establishes.

    The completeness sentence quoted is the RE-JUDGED one, the same one the close was granted on. Quoting
    the run's stored statement instead would put "the service surface is NOT closed" inside a record whose
    status says it was closed — a claim contradicting its own evidence, permanently, in the audit trail."""
    c = current_report(run, marks=marks, now=now).completeness
    return (f"the SERVICE surface of {run.get('provider')} project {run.get('project')} was fully "
            f"accounted for as of the discovery at {run.get('started_at')}: "
            f"{c.get('statement') or 'no statement'} "
            f"This claim covers the service surface only — the run's other discovered resources "
            f"(buckets, keys, addresses) are classified but not part of any closed set, so this is not a "
            f"claim that every resource in the project is positively accounted for.")


def check_close_moment(run: dict, closed_at) -> str:
    """The moment a close is judged at, checked to be one this run could have been closed at. Returns it.

    A close may not PRECEDE the discovery it closes. The moment is what every `expires_at` is compared
    against, so backdating it un-expires marks wholesale: a mark that lapsed before the discovery even ran,
    with the run's own frozen findings recording the lapse, would close cleanly at a `closed_at` weeks
    before `started_at` — a record closed before it opened, which is not a claim anybody can read.

    `closed_at` is REQUIRED on a closed record, and this is where that is enforced for both gates. It was
    optional while it was decorative; a close with no moment now means a close judged at wall-clock
    whenever, which is a hole in the same wall as backdating rather than a lesser one."""
    from .externally_managed import _parse_ts

    moment = str(closed_at or "").strip()
    started = str(run.get("started_at") or "").strip()
    if not moment:
        raise ValueError("closing an audit_run needs `closed_at` — it is the moment the dispositions are "
                         "judged at (every mark's expiry is read against it), so a close without one is "
                         "not a claim about any particular state of the book")
    at, from_ = _parse_ts(moment), _parse_ts(started)
    # Refused rather than tolerated, because `mark_verdict` answers an unreadable `now` with wall-clock
    # time: an unparseable close moment would not fail, it would quietly judge the run at whenever the
    # gate happened to run, which is the one thing settling the moment up front exists to prevent.
    if at is None:
        raise ValueError(f"closed_at={closed_at!r} is not a readable ISO datetime — it is the moment every "
                         f"externally_managed expiry is judged against, and a moment nobody can read is "
                         f"judged at wall-clock now without saying so")
    if from_ is not None and at < from_:
        raise ValueError(
            f"audit run {run.get('uuid')} would be closed at {moment} — BEFORE the discovery it closes, "
            f"taken at {started}. The close moment is what every externally_managed expiry is judged "
            f"against, so a backdated one silences dispositions that had already lapsed when the audit "
            f"ran, and the record would claim a surface was accounted for before it was looked at.")
    return moment


def close_audit_run(run: dict, *, closed_by: str, marks, closed_at: Optional[str] = None) -> dict:
    """The CLOSED form of `run` — a new yObj, same uuid, `status="closed"` with its author, moment and
    scoped claim. The original dict is not mutated.

    `marks` are the custodian's `externally_managed` records as they stand now, and the run's frozen
    findings are judged against them — so dispositioning a finding closes THE RUN THAT RAISED IT.

    THE JUDGEMENT MOMENT is `closed_at`, settled BEFORE the gate runs rather than after it, so a mark that
    expires between the two cannot be read as live by the check and dead by the record. That makes
    `closed_at` load-bearing rather than decorative, and therefore something a caller must not be able to
    choose freely: `closed_at = run["started_at"]` ("close it as of the audit moment") is a natural console
    choice that would silence EVERY disposition that lapsed since the audit ran, which is precisely the
    reaching-backward this change is for, pointed the wrong way. Two rules, both re-checked at the write
    path: a close may not PRECEDE the discovery it closes, and the record's `closed_at` must equal the
    moment the write commits (`Inventory.file_audit_run`), so the parameter here is a test seam and the
    book's own clock is what the book judges by.

    REFUSES, raising `AuditRunNotClosable` whose message NAMES every blocker, while any finding is
    undispositioned or the run carries a coverage gap (see `close_blockers`). Refuses an already-closed
    run outright: a closed run is immutable, and re-closing it would rewrite an author and a date that
    someone else already put their name to. The book's `file_audit_run` re-checks both — this function
    can only judge the dict it is handed, and the leaf on the book is what a later reader trusts."""
    closed_by = str(closed_by or "").strip()
    if not closed_by:
        raise ValueError("closing an audit_run needs `closed_by` — a close is a CLAIM that the surface "
                         "was accounted for, and an unattributed claim is not auditable")
    if run.get("status") == CLOSED:
        raise AuditRunNotClosable(
            f"audit run {run.get('uuid')} is already closed (by {run.get('closed_by')} at "
            f"{run.get('closed_at')}) — a closed run is IMMUTABLE; re-audit to open a new run", [])
    if run.get("status") != OPEN:
        raise ValueError(f"an audit_run must be {OPEN!r} to close; this one is {run.get('status')!r}")
    closed_at = closed_at or _now_iso()
    check_close_moment(run, closed_at)
    # `blockers_for`, not `close_blockers` — the gate belongs to the run's own SURFACE, and it is
    # dispatched in ONE place so this function and `Inventory.file_audit_run` can never reach different
    # gates for the same record. Everything else here is surface-agnostic (the immutability refusal, the
    # attribution, the moment) and stays shared.
    blockers = blockers_for(run, marks=marks, now=closed_at)
    if blockers:
        raise AuditRunNotClosable(
            f"audit run {run.get('uuid')} cannot be closed — {len(blockers)} finding(s) are "
            f"undispositioned. Dispose of each (file an externally_managed mark with a reason, or fix "
            f"the world and RE-AUDIT — a fix to the world is only visible to a new run), then close:\n  - "
            + "\n  - ".join(blockers), blockers)
    closed = dict(run, status=CLOSED, closed_at=closed_at, closed_by=closed_by)
    closed["closed_claim"] = claim_for(closed, marks=marks, now=closed_at)
    closed["description"] = (f"{run.get('description')} — CLOSED by {closed_by} at {closed['closed_at']}")
    return closed
