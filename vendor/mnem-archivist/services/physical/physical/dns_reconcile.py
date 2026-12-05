"""The book-vs-DNS reconcile — the custodian's `domain_mapping` records against the LIVE records under
one apex. `physical.footprint`'s sibling, for the surface `footprint.book_records` explicitly declines to
cover ("Mappings belong to the DNS reconcile — live Cloudflare records under each held apex, matched
against `list_domain_mappings()`").

`physical.domain_mapping.audit_cnames` already audits the mappings against THEMSELVES — does each one
reach the service it names. That audit cannot see a host nobody filed a mapping for, because it only ever
looks at mappings; it is a consistency check, and this is the completeness one. The identity, in the
operator's own words:

    domain_mappings (internal) + domain_mappings (external) = every CNAME under the apex

with `externally_managed` MARKS as the third disposition, exactly as on the cloud surface — the audit
console's way to dispose of a live host that has no mapping and is not going to get one.

**WHY THE CORPUS IS PER-HOST AND NOT PER-APEX.** the hosted control plane's gateway builds its match corpus from
held `held_domain` APEXES, so a live CNAME at `foo.myapex.com` with no mapping
behind it classifies as `hosted_here` the moment the apex is held — the corpus answers "is this under a
domain we hold?" while the question is "is this a host we RECORDED?". Under that reading the one finding
this audit exists to produce is unreachable by construction: an unrecorded host under a held apex is the
definition of hosted-here. So the corpus here is built from `list_domain_mappings()`, keyed by HOST, and
a host the book does not name is a finding no matter whose apex it sits under.

**MATCHING IS ON `host` ALONE, and NOT through `footprint.record_matches_id`.** That helper is public
precisely so writers and readers share one answer to "does this record name that resource", and using it
here would be the natural move — but its identity set includes `resource_id`, and a mapping's
`resource_id` is WHAT THE HOST POINTS AT. On a surface whose live rows are CNAMEs, that is a guaranteed
false match rather than a theoretical one: a mapping `app.acme.net → svc.run.app` would claim the live
host `svc.run.app` (and its `name` field is the host again), so an unrecorded host would report as
recorded whenever some other mapping happened to point at it. The record's identity on this surface is
its `host`, so that is what is compared — normalized by `domain_mapping.normalize_host`, the existing
helper that owns exactly this normalization (lower-case, trailing dot stripped) and the one the record's
own uuid5 is keyed on.

**ONLY THE SERVICE RECORD TYPES ARE RECONCILED.** `categorize` is the hosted control plane's
four-way split kept word for word — service / mail / verification / other — so the two
repos name the same thing the same way. CNAME/A/AAAA address a service and are the surface a
`domain_mapping` is a record OF; MX, TXT and everything else are categorized and reported, never
reconciled, because no mapping was ever supposed to exist for them and reporting them as unrecorded would
be a finding manufactured out of a correctly-empty class.

**ONE HOST IS ONE FINDING.** A host with an A and an AAAA record is one name to record and one
disposition to make, so live rows are deduped to hosts before anything is classified. The discovered kind
is `dns_host` (`footprint.FILEABLE_KINDS`), never `dns_record` — that string already means "a DNS record
the GCP discovery stumbled over" (`footprint.NOT_MODELED_KINDS`), and a kind that means two things across
two surfaces is how a mark filed for one comes to silence a finding on the other.

The report is a `physical.footprint.FootprintReport`, and that is a decision rather than a convenience.
Every property that dataclass was paid for is needed here unchanged — the tri-state `completeness.closed`
where None means NOTHING WAS ESTABLISHED, the single `_NOT_CLEAN_REASONS` derivation of "may this run
call itself clean", the immutable-findings round trip (`report_as_dict` / `report_from_dict`), the mark
frame, and `redisposition`'s frozen-discovery/current-judgement boundary. What is surface-specific is the
completeness STATEMENT and the attribution behind it, and those are the twins this module supplies
(`DNS_SURFACE`, `_attribute_mapping`). Reimplementing the rest would be a second place for "an empty
listing and a failed one must stay distinguishable" to be got wrong.
"""
from __future__ import annotations

from .domain_mapping import DOMAIN_MAPPING_YTYPE, is_externally_managed, normalize_host
from .footprint import (DNS_SURFACE_NAME, CompletenessSurface, FootprintReport, _is_mark,
                        _judge_disposition, _norm, _report_unconsulted_marks, redisposition)

# The provider + scope coordinates a mark on this surface carries — see `physical.externally_managed`
# on why `project` is the audited SCOPE (a cloud project there, an apex here) and why the uuid5 keeps the
# two families of mark from ever colliding.
DNS_PROVIDER = "cloudflare"
# The DISCOVERED kind: one live host under the audited apex. See the module docstring on why it is not
# `dns_record`.
DNS_HOST_KIND = "dns_host"

# The record types that address a SERVICE and are therefore reconciled against the mappings. Everything
# else is categorized and reported only.
_SERVICE_TYPES = frozenset({"CNAME", "A", "AAAA"})


def categorize(rtype: str) -> str:
    """Which of the four classes a DNS record type belongs to — `service` / `mail` / `verification` /
    `other`. The hosted control plane's gateway categorize, kept identical on purpose: two
    repos reporting the same zone must not have two vocabularies for the same row. PURE."""
    t = str(rtype or "").upper()
    if t in _SERVICE_TYPES:
        return "service"
    if t == "MX":
        return "mail"
    if t == "TXT":
        return "verification"
    return "other"


def under_apex(host: str, apex: str) -> bool:
    """Is `host` the apex itself or a name beneath it? Both already normalized. The same containment
    `domain_mapping.mapping_record_refusal` enforces on a record (`host == root or host.endswith("." +
    root)`), so a mapping the book accepted for this apex is a mapping this audit scopes IN. PURE."""
    return bool(host) and bool(apex) and (host == apex or host.endswith("." + apex))


def is_domain_mapping_record(record: dict) -> bool:
    """Is this book record a `domain_mapping` — the one record class this surface reconciles against?

    **ONE RULE IN ONE PLACE, because there were two of them and they DISAGREED.** This module asks the
    question twice — once to decide whether a matched record ACCOUNTS FOR a live host (`_attribute_
    mapping`) and once to decide whether the book side loaded any record OF THE CLASS at all
    (`DNS_RECORD_CLASSES`) — and the two answers are load-bearing in opposite directions: the first builds
    a closure claim, the second refuses to let a blind run make one. While the attribution tolerated a
    record with NO `ytype` and the class predicate demanded the exact one, a `mappings` list carrying such
    a dict produced a report that said the cname surface was CLOSED and that the run was NOT AUTHORITATIVE
    — an earlier contradiction, reassembled on this surface, and undischargeable because no operator action
    disposes of a coverage gap.

    The record's class is a fact about its declared type, so both readings are this: the type, exactly.
    PURE."""
    return record.get("ytype") == DOMAIN_MAPPING_YTYPE


def _attribute_mapping(mapping: dict) -> str:
    """Which completeness term a MATCHED mapping earns — `"internal"`, `"external"`, or `""` for none.

    `footprint._attribute`'s twin, positive on the same two axes and for the same reasons. The record must
    be one that genuinely accounts for the host — a `domain_mapping`, not some other record whose fields
    happened to line up — and it must not be HISTORICAL: a mapping whose own status says the host was
    RETIRED cannot be the thing that explains that host still resolving. That second case is this
    surface's version of the earlier orphan (`retire_domain` deletes the CNAME; when it does not, the record
    says gone and the name is still up), and counting it as accounted-for would put "RETIRED-BUT-LIVE" and
    "CLOSED" in one sentence.

    An externally-managed mapping earns its OWN term rather than being folded into the internal one: "we
    run this and recorded it" and "this is under our apex and is someone else's" are different facts, and
    a count that conflates them says nothing.

    THE TYPE TEST IS `is_domain_mapping_record` AND NOT A LOCAL ONE. It used to tolerate a record with no
    `ytype` at all, which read as generosity toward a hand-built dict and was in fact the one input that
    made this function and the coverage guard answer the same question differently — see that helper.
    PURE."""
    if not is_domain_mapping_record(mapping):
        return ""
    if str(mapping.get("status", "")).lower() == "retired":
        return ""
    return "external" if is_externally_managed(mapping) else "internal"


# ---- the completeness identity ------------------------------------------------------------------

# The terms a re-judging cannot re-derive. `internal_mappings` / `external_mappings` are facts about which
# RECORDS matched, which a stored run does not carry; `unattributed` is the term that keeps the identity
# honest. All three are REQUIRED of a stored statement and never defaulted — `footprint._CARRIED_
# COMPLETENESS`' reason exactly: an absent `unattributed` reads as "nothing was unattributed", which
# removes both the UNATTRIBUTED blocker and the not-established one, and files an immutable all-clear
# whose own arithmetic contradicts it.
_CARRIED_DNS_COMPLETENESS = ("internal_mappings", "external_mappings", "unattributed")


def dns_completeness_statement(report: FootprintReport, *, carried: dict, provider, project) -> dict:
    """The apex CNAME identity's arithmetic and its sentence:

        every live host under the apex
          − internal domain_mappings − external domain_mappings − externally-managed marks
          − unattributed
          = unrecorded

    `provider` / `project` are carried in the dict under those names, and not under prettier ones, because
    `audit_run.check_scope_agrees` reads them there to check a run's header against the scope its own
    findings record. On this surface `project` IS the apex.

    **`closed` IS TRI-STATE AND THE THIRD STATE IS THE POINT.** True = every live host is positively
    accounted for. False = it is not. **None = nothing was discovered at all**, where the honest answer is
    that there is no statement to make: an apex with no records and an apex whose listing failed look
    identical from here, and rendering that unknown as "closed" is the false all-clear the whole surface
    exists to prevent. `physical.cloudflare_dns` refuses to hand back a partial listing at all, and this
    is the second wall behind it — a zero-row listing that somehow arrived still closes nothing.

    **UNATTRIBUTED is what keeps the arithmetic from balancing by invention.** A live host whose only
    matching record is a RETIRED mapping is matched (something claimed it) and accounted for by NOTHING.
    Folding it into either mapping term would let the sum come out right while naming a term that does not
    exist; dropping it would let the surface read CLOSED with a host nobody can name an owner for. It gets
    its own term, it is named in the sentence, and its presence alone keeps `closed` out of True. PURE."""
    n_internal = int(carried["internal_mappings"])
    n_external = int(carried["external_mappings"])
    unattributed = list(carried["unattributed"] or [])
    hosts = [f for f in report.filed if f.get("kind") == DNS_HOST_KIND]
    marked = [e for e in report.externally_managed if e.get("kind") == DNS_HOST_KIND]
    unrecorded = [{"kind": u["kind"], "id": u["id"]} for u in report.unfiled
                  if u.get("kind") == DNS_HOST_KIND]
    total = len(hosts) + len(marked) + len(unrecorded)
    where = f"{provider or 'dns'} apex {project!r}" if project else f"the audited {provider or 'dns'} apex"
    if total == 0:
        closed, statement = None, (
            f"COMPLETENESS UNSTATED for {where}: no live host was discovered under this apex, so there is "
            f"no cname surface to close over — an empty listing and a failed one are indistinguishable "
            f"from here, so this is not a clean bill.")
    elif not unrecorded and not unattributed:
        closed, statement = True, (
            f"the cname surface of {where} is CLOSED: {total} live host(s) = {n_internal} internal "
            f"domain_mapping(s) + {n_external} externally-managed domain_mapping(s) + {len(marked)} "
            f"externally-managed mark(s), leaving nothing unrecorded.")
    else:
        detail = ""
        if unrecorded:
            detail += (f" {len(unrecorded)} UNRECORDED ("
                       + ", ".join(str(u["id"]) for u in unrecorded) + ").")
        if unattributed:
            detail += (f" {len(unattributed)} UNATTRIBUTED — matched a mapping that accounts for nothing "
                       "on this surface (the record says the host was retired, or it is not a "
                       "domain_mapping at all): "
                       + ", ".join(f"{u['id']} (record ytype={u.get('record_ytype')!r}"
                                   + (f", status={u['record_status']!r}" if u.get("record_status") else "")
                                   + ")" for u in unattributed) + ".")
        closed, statement = False, (
            f"the cname surface of {where} is NOT closed: {total} live host(s) − {n_internal} internal − "
            f"{n_external} external − {len(marked)} externally-managed mark(s) − {len(unattributed)} "
            f"unattributed leaves{detail or ' nothing it can positively account for.'}")
    # `surface` NAMES which identity this dict states — read by `footprint._words_for` so the shared
    # blocker table words a DNS finding for the cname surface (a CNAME does not bill, and "on the service
    # surface" names the wrong one in the sentence this module is about). Data, not a verdict.
    return {"surface": DNS_SURFACE_NAME, "provider": provider, "project": project,
            "discovered_hosts": total,
            "internal_mappings": n_internal, "external_mappings": n_external,
            "externally_managed": len(marked), "unattributed": unattributed,
            "unexplained": unrecorded, "closed": closed, "statement": statement}


# The surface seam `footprint.redisposition` re-states a frozen DNS run through. One re-judging
# implementation, two statements — see `footprint.CompletenessSurface`.
DNS_SURFACE = CompletenessSurface(DNS_SURFACE_NAME, _CARRIED_DNS_COMPLETENESS, dns_completeness_statement)


# ---- the coverage guard --------------------------------------------------------------------------

# `footprint.RECORD_CLASSES`' twin. The class predicate keys on the record's OWN declared `ytype` and
# never on a field, for the reason that file spells out: a field sniff is disarmed by any record that
# happens to carry the field, and a guard that cannot fire in the state it exists to catch is worse than
# none. It is `is_domain_mapping_record` — the SAME callable the attribution uses — because a class rule
# stated twice is a class rule that can disagree with itself, and this one did.
DNS_RECORD_CLASSES = (
    ("domain mappings (domain_mapping records under the audited apex)",
     frozenset({DNS_HOST_KIND}),
     is_domain_mapping_record),
)


def dns_coverage_gaps(discovered: list, mappings: list, *, accounted=()) -> list:
    """The classes this run was BLIND to: live hosts nothing accounts for, while the book side loaded ZERO
    `domain_mapping` records. Returns `[{label, kinds, n_discovered}]`.

    The defect it exists for is the same one `footprint.coverage_gaps` names and it is if anything easier
    to hit here: a book opened at the wrong coordinates, or read before `_ensure_current`, returns no
    mappings, every live host classifies UNRECORDED, and a BLIND audit reads as a estate-wide finding —
    an unknown rendered as a definite negative, and then frozen into an immutable run.

    `accounted` is what this run POSITIVELY accounts for: the hosts an applicable MARK explains.

    **IT IS NARROWER THAN `footprint.coverage_gaps`' EXEMPTION, AND WHAT MAKES THAT SAFE IS THAT THE TWO
    PREDICATES AGREE — which is a property of this code and not of the surface.** The first cut of this
    docstring argued the difference away as unreachable-by-construction: one record class, one match
    source, so "a host was filed" implies "a mapping was loaded" and the matched half of the exemption
    would be a line no input could execute. That argument was WRONG, and the counterexample is small: the
    match (`by_host`) applies no type test at all, and `_attribute_mapping` used to tolerate a record with
    NO `ytype`, while the class predicate demanded the exact one. A single mapping dict without a `ytype`
    — which `reconcile_dns` is a public pure function documented to accept — filed its host, attributed
    it, closed the surface, AND raised this gap: CLOSED and NOT AUTHORITATIVE in one report, permanently
    unclosable. "Unreachable" was a claim about two predicates agreeing, and they did not.

    They do now, in one place (`is_domain_mapping_record`), and the implication is exact: `closed is True`
    requires every discovered host to be either MARKED (exempt here) or filed AND positively attributed,
    and a positive attribution IS the class predicate over a record of this very list. So no input can
    produce a closed statement beside a gap. That is what the matched half of footprint's exemption would
    have bought, obtained by removing the disagreement rather than by adding a line to compensate for it —
    and `test_dns_reconcile.py` pins the implication itself, not the argument for it.

    If a SECOND record class is ever added to `DNS_RECORD_CLASSES`, or the attribution is ever allowed to
    be positive for a record the class predicate rejects, the implication breaks and this exemption has to
    widen exactly as footprint's did. PURE."""
    accounted = {(e.get("kind"), e.get("id")) for e in accounted}
    gaps = []
    for label, kinds, is_of_class in DNS_RECORD_CLASSES:
        hits = [d for d in discovered
                if d.get("kind") in kinds and (d.get("kind"), d.get("id")) not in accounted]
        if hits and not any(is_of_class(m) for m in mappings if isinstance(m, dict)):
            gaps.append({"label": label, "kinds": sorted({d.get("kind") for d in hits}),
                         "n_discovered": len(hits)})
    return gaps


# ---- the reconcile -------------------------------------------------------------------------------


def live_hosts(rows: list, apex: str) -> list:
    """The live rows reduced to what the identity is stated over: `[{kind, id}]`, one entry per HOST that
    a service-category record addresses under `apex`, in first-seen order.

    Deduped by host (see the module docstring — one host is one finding and one disposition), scoped to
    the apex (a zone can legitimately carry a record for a name outside it), and carrying only `kind`/`id`
    because `footprint._judge_disposition` rebuilds a finding's entry from those two: any extra key here
    would survive on `filed` and vanish the moment a mark moved the host to `externally_managed`, which is
    a report whose detail depends on its verdict. PURE."""
    apex = normalize_host(apex)
    out, seen = [], set()
    for row in rows:
        if categorize(row.get("type")) != "service":
            continue
        host = normalize_host(str(row.get("name") or ""))
        if not under_apex(host, apex) or host in seen:
            continue
        seen.add(host)
        out.append({"kind": DNS_HOST_KIND, "id": host})
    return out


def other_records(rows: list, apex: str) -> list:
    """The rows that are CATEGORIZED and never reconciled — mail, verification, and everything else —
    as `[{kind, id}]` with `kind` naming the category (`dns_mail` / `dns_verification` / `dns_other`).

    They are reported (they land in the report's `not_modeled`, the informational class) rather than
    dropped, because a reader must be able to tell "this zone has 3 TXT records the audit did not judge"
    from "this zone has nothing else in it". NOT deduped by name: two MX records at one name are two
    facts about the zone, and nothing here has to make one disposition of them. PURE."""
    apex = normalize_host(apex)
    out = []
    for row in rows:
        category = categorize(row.get("type"))
        if category == "service":
            continue
        host = normalize_host(str(row.get("name") or ""))
        if not under_apex(host, apex):
            continue
        out.append({"kind": f"dns_{category}", "id": host})
    return out


def reconcile_dns(rows: list, mappings: list, *, apex: str, marks: list = None,
                  now: str = None) -> FootprintReport:
    """Reconcile the LIVE DNS rows under `apex` (Cloudflare's own shape, from
    `physical.cloudflare_dns.discover_dns`) against the book's `domain_mapping` records. Returns a
    `physical.footprint.FootprintReport`.

    `mappings` should be the book's mappings INCLUDING RETIRED ONES (`list_domain_mappings(
    include_retired=True)`, which `apex_mappings` does). Excluding them would not make the audit quieter,
    it would make it wrong in the dangerous direction: a retired mapping whose CNAME is still live is the
    RETIRED-BUT-LIVE finding, and with the record filtered out the same host reports simply UNRECORDED —
    a real, specific "your retire did not finish" downgraded to a generic "nobody filed this", which the
    operator then answers by filing a mapping for a host they meant to remove.

    `marks` are `externally_managed` records (`physical.externally_managed`) scoped to
    `provider="cloudflare"`, `project=<apex>`, `kind="dns_host"`. An APPLICABLE mark moves a host from
    `unfiled` to `externally_managed`; an expired or out-of-scope one does not, and the report NAMES why.
    Marks are also partitioned out of `mappings` defensively, `reconcile_footprint`'s reason exactly: a
    caller handing the whole book in one list must not have its marks read as records that claim hosts.

    THE CLASSES, in `FootprintReport`'s own vocabulary:
      * `filed`            — a live host a `domain_mapping` names (internal or external; which one it
                             earns is `_attribute_mapping`, and the completeness statement reports both);
      * `externally_managed` — a live host an applicable MARK explains;
      * `unfiled`          — a live host with neither. THE finding, and the one an apex-keyed
                             corpus cannot produce;
      * `not_modeled`      — mail / verification / other rows: categorized, not reconciled;
      * `stale`            — an ACTIVE mapping with no live host (the book says a name is bound and the
                             zone does not have it — a publish that half-failed, or a hand-deleted record);
      * `retired_but_live` — a RETIRED mapping whose host is still resolving: the teardown that did not
                             finish. The more serious direction, and `.ok` is False for it.
    PURE — no network, no book."""
    apex = normalize_host(apex)
    if not apex:
        raise ValueError("reconcile_dns needs the `apex` it audits — the scope is what every mapping is "
                         "matched under and what every mark is scoped to; a reconcile that cannot say "
                         "which apex it saw can be judged against neither")
    marks = list(marks or []) + [m for m in (mappings or []) if _is_mark(m)]
    mappings = [m for m in (mappings or []) if isinstance(m, dict) and not _is_mark(m)]
    in_apex = [m for m in mappings if under_apex(normalize_host(str(m.get("host") or "")), apex)]

    # host -> the mapping that names it. An ACTIVE record wins a tie: the uuid5 is keyed on the host so
    # the book holds one live leaf per host, but a caller can hand in a version trail, and a retired
    # predecessor must not be the record a live host is attributed to.
    by_host: dict = {}
    for m in in_apex:
        host = normalize_host(str(m.get("host") or ""))
        if not host:
            continue
        prior = by_host.get(host)
        if prior is None or (str(prior.get("status", "")).lower() == "retired"
                             and str(m.get("status", "")).lower() != "retired"):
            by_host[host] = m

    discovered = live_hosts(rows, apex)
    report = FootprintReport(not_modeled=other_records(rows, apex))
    attribution: dict = {}
    named_marks: set = set()
    for d in discovered:
        host = d["id"]
        matched = by_host.get(host)
        if matched is not None:
            report.filed.append({"kind": DNS_HOST_KIND, "id": host})
            attribution[host] = (_attribute_mapping(matched), matched)
            continue
        _judge_disposition(report, DNS_HOST_KIND, host, marks, named_marks,
                           project=apex, provider=DNS_PROVIDER, now=now)

    discovered_pairs = {(d["kind"], _norm(d["id"])) for d in discovered + report.not_modeled}
    _report_unconsulted_marks(report, marks, named_marks, discovered_pairs,
                              project=apex, provider=DNS_PROVIDER, now=now)

    live = {d["id"] for d in discovered}
    for m in in_apex:
        host = normalize_host(str(m.get("host") or ""))
        if not host:
            continue
        if str(m.get("status", "")).lower() == "retired":
            if host in live:
                # SORTED LIST, not a set — `footprint`'s lesson: this field is serialized into an
                # immutable run record, and a set raises inside `json.dumps` on the one finding the audit
                # least affords to lose.
                report.retired_but_live.append({"record": m, "ids": [host]})
            continue
        if host not in live:
            report.stale.append(m)

    internal = [h for h, (term, _m) in attribution.items() if term == "internal"]
    external = [h for h, (term, _m) in attribution.items() if term == "external"]
    unattributed = [{"kind": DNS_HOST_KIND, "id": host, "record_ytype": rec.get("ytype"),
                     "record_status": rec.get("status")}
                    for host, (term, rec) in attribution.items() if not term]
    report.completeness = dns_completeness_statement(
        report, carried={"internal_mappings": len(internal), "external_mappings": len(external),
                         "unattributed": unattributed},
        provider=DNS_PROVIDER, project=apex)
    # LAST, and fed from the FINISHED report — `reconcile_footprint`'s ordering, for its reason: the
    # report is the single place that decides what accounts for what, and a guard that re-derived it
    # could disagree with the verdict printed beside it. Only the MARKS are handed in as accounted-for,
    # and `dns_coverage_gaps` says what that rests on: the attribution and the class predicate are ONE
    # predicate, so a closed statement and a gap cannot co-occur without the matched half.
    report.coverage_gaps = dns_coverage_gaps(
        discovered, mappings,
        accounted=[{"kind": e["kind"], "id": e["id"]} for e in report.externally_managed])
    return report


def domain_redisposition(report: FootprintReport, marks: list, *, apex: str,
                         now: str = None) -> FootprintReport:
    """The same frozen DNS discovery, judged against the dispositions as they stand NOW —
    `footprint.redisposition` on the DNS surface. Returns a NEW report; `report` is not mutated.

    It is a thin binding on purpose. Every property of the re-judging is delicate and paid for — the
    discovered set frozen while the judgement is current, the mark FRAME so another apex's dispositions
    cannot bar this run, the carried terms REQUIRED rather than defaulted, the coverage gap surviving
    every mark — and none of them is surface-specific. A copy of that function specialized for DNS would
    be a second place for any of it to drift, and a drift there closes a run on a verdict its own report
    would not have given. PURE."""
    return redisposition(report, marks, project=normalize_host(apex), provider=DNS_PROVIDER, now=now,
                         surface=DNS_SURFACE)


def apex_mappings(inv, apex: str) -> list:  # pragma: no cover — exercised against a live book
    """The BOOK side of the reconcile: every `domain_mapping` under `apex`, retired ones INCLUDED, plus
    the `externally_managed` marks. `footprint.book_records`' twin.

    **IT FRESHENS FIRST, AND THAT LINE BELONGS TO THE LOADER.** `book_records` carries the same call for
    the same measured reason: a `PrincipalBook` built fresh per dispatch has read nothing until
    `_ensure_current()`, and a loader that returns no mappings makes every live host classify UNRECORDED
    with the coverage guard the only thing standing between that and an immutable, confident, wrong
    accusation against the whole apex. A precondition a caller has to remember is one every new caller
    gets wrong once.

    Retired mappings ride along because excluding them turns a specific RETIRED-BUT-LIVE finding into a
    generic unrecorded one — see `reconcile_dns`."""
    inv._ensure_current()
    return list(inv.list_domain_mappings(include_retired=True)) + list(inv.list_externally_managed())
