"""Cloud-footprint reconcile — the inventory book vs the ACTUAL provider footprint (the missing eval).

The census (`physical.census`, Eval 2) checks the book's internal CONSISTENCY and its COMPLETENESS **against
the live facts you hand it** — so its "accounted" verdict is only as complete as that hand-fed `live` dict. It
NEVER queries the cloud, so it silently passes over infra the operator created but forgot to file: a bucket, a
reserved IP, a node/TLS/service-account key. A decommission reconcile can turn up exactly this — a
bucket, live secret keys or static IPs, all "accounted" yet absent from the book.

This module closes that gap. Given the DISCOVERED footprint (enumerated from the provider — `ops/cloud-footprint.py`
does the live listing, bounded by the deployment's isolation project/account) and the book's infra records, it
classifies every live resource:

  - **filed**       — a book record carries this resource's canonical id (matched).
  - **UNFILED**     — a resource of a kind that BELONGS in the book (bucket→storage, key→credentials,
                      VM→devices, IP→services) with NO record naming it. The dangerous gap; `.ok` is False.
  - **externally_managed** — an `externally_managed` MARK (physical.externally_managed) explains it: the
                      custodian has recorded, with an author, a date and a reason, that this resource is
                      somebody else's to run. Accounted for, so `.ok` stays True — and deliberately NOT
                      folded into `filed`, because "we run this and recorded it" and "someone else runs
                      this" are different facts and a report that conflates them says nothing useful.
  - **not_modeled** — a resource legitimately OUTSIDE the 7-folder model (firewall rule, DNS zone, IAM
                      binding, VPC). Informational, never a failure.

and every book infra record with no matching live resource + an active status as **stale** (filed-but-gone —
a probable decommission-not-marked; a `decommissioned/archived/lost/retired` record is expected-absent, not
stale).

The mirror of stale is **retired_but_live** — a record whose status says the resource is GONE while the
resource is still discovered live. It fails the reconcile, and it is the bucket a review found missing:
a retired record matched its own still-running service and was reported as cleanly `filed`, so the one check
that was supposed to catch a half-finished teardown reported the orphan as correct. Money is leaving the
account and no live record claims it.

Matching is DETERMINISTIC, not fuzzy: a record matches a discovered `id` iff that id (normalized — scheme
prefix stripped, lower-cased) equals one of the record's own identifier values (`name`/`label`/`serial_number`/
`fingerprint`/`resource_id`/`provider`/`region`, or a whitespace token of its `description`). So the operator
discipline the reconcile ENFORCES is: **file a cloud resource with its canonical provider id in the record**
(the bucket name, the IP, the key fingerprint, the SA email) — then reconciles are exact and a real gap can't
hide behind a friendly name.

Finally the report carries a COMPLETENESS STATEMENT over the SERVICE surface, stating the identity outright:

    discovered services − system-service records − deployment records − externally-managed = unexplained

When that set is empty the surface is CLOSED and the report says so; when it is not, the report does not get
to describe itself as clean. And when NOTHING was discovered the statement refuses to claim either — an
empty listing and a failed one look identical from here, and an unknown is never rendered as a definite
negative.

The report also carries its own COVERAGE GAPS (`coverage_gaps`) — the resource CLASSES this run was blind
to, where the discovery saw resources and the book side held zero records of the class. That guard lived
in `ops/cloud-footprint.py` until it moved here, where it could gate an exit code and nothing else: `is_clean` was
True on a blind run, and the run printed NOT AUTHORITATIVE on stderr beside CLOSED on stdout. It is a row
of the one clean-derivation now, so a run that could not SEE a class cannot describe itself as clean and
`physical.audit_run` cannot be closed over it — closing would assert completeness over a surface the run
never observed.

`redisposition` is the same report judged against the marks as they stand at some LATER moment — the
discovered set frozen, the disposition verdicts current. It is what lets a custodian mark a finding and
then close the run that raised it without any of the run's recorded evidence being rewritten; see
its docstring for the exact line between re-judging the dispositions and re-running the discovery.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field, fields

from .externally_managed import (APPLIES, EXPIRED, EXTERNALLY_MANAGED_YTYPE, INVALID, OUT_OF_SCOPE,
                                 mark_verdict)

# discovered kind -> the inventory folder it BELONGS in (so an unfiled one is a real gap)
FILEABLE_KINDS = {
    "bucket": "storage", "object_store": "storage", "disk": "storage", "volume": "storage",
    "vm": "devices", "instance": "devices", "compute_host": "devices",
    "service_account_key": "credentials", "node_key": "credentials", "tls_cert": "credentials",
    "tls_key": "credentials", "grandpa_key": "credentials", "session_keystore": "credentials",
    "api_key": "credentials", "api_token": "credentials", "ssh_key": "credentials", "deploy_key": "credentials",
    "static_ip": "services",   # a reserved IP is a node/service's reachability (NodeInfoMap) — tie it to one
    # A live HOST under a custodian apex belongs in `domain_mappings/` — the DNS surface's fileable kind
    # (`physical.dns_reconcile`, which builds its own report rather than going through
    # `reconcile_footprint`). It is here, in the shared table, because `_judge_disposition` reads this map
    # for the folder it names in an UNFILED finding, and a finding that cannot say where the record goes
    # is a finding the operator has to translate. Deliberately NOT `dns_record`: that string is already in
    # `NOT_MODELED_KINDS`, where it means "a DNS record GCP discovery stumbled over", and one kind meaning
    # two things across two surfaces is how a mark for one silences a finding on the other.
    "dns_host": "domain_mappings",
    "cloudrun_service": "services",  # a Cloud Run service/application MUST trace to a service record
                                     # (commission_cloudrun) — an unrecorded live one is an ORPHAN
    "appengine_service": "services",  # ditto for an App Engine service. `gcloud app services list` is a
                                      # DIFFERENT probe from Cloud Run's, so it arrives under its own
                                      # discovered kind, but both file into the same cloudrun/ area (see
                                      # physical.cloudrun on why one record type covers both platforms)
}
# resources that legitimately have NO book record (outside the 7-folder infra model) — informational only
NOT_MODELED_KINDS = frozenset({"firewall_rule", "dns_zone", "dns_record", "iam_binding", "iam_policy",
                               "vpc", "subnet", "route", "router", "nat", "quota"})
# record statuses that make a filed-but-not-live record EXPECTED (a historical record, not stale drift).
#
# `retired` was MISSING here until a review, and its absence had the whole set backwards for the one
# type that uses it. `retired` is `physical.cloudrun.STATUSES`' terminal state — it is what `decommission` and
# `decommission_app` actually write — so EVERY successfully torn-down service was permanently reported stale,
# for as long as its historical record survived. "Stale" is supposed to mean drift worth chasing; a reconcile
# that reports every correctly-completed decommission forever trains the operator to skim past the stale list,
# which is where a REAL filed-but-gone record then hides.
_HISTORICAL = frozenset({"decommissioned", "archived", "lost", "revoked", "rotated", "retired"})
# `runtime` values that mean "this record claims a live cloud resource" — every platform a cloudrun_service
# record can name (physical.cloudrun._PLATFORM_RUNTIMES). Imported lazily-by-value rather than referenced, so
# footprint keeps no import edge on the record builder; the test pins the two in sync.
_CLOUD_RUNTIMES = frozenset({"cloudrun", "app_engine"})
_SCHEMES = ("gs://", "s3://", "az://", "https://", "http://", "wss://", "ws://")

# The discovered kinds the COMPLETENESS STATEMENT is computed over — the SERVICE surface, which is the one
# the audit is stated in terms of: every service in the audited project should be tracked.
# The other fileable kinds (buckets, keys, IPs) still classify normally; they are simply not part of the
# closed-set claim, because no equivalent record identity exists for them yet.
SERVICE_DISCOVERY_KINDS = frozenset({"cloudrun_service", "appengine_service"})
# A matched record is attributed to a completeness term POSITIVELY, by its own yType, and only when that
# yType is one that genuinely belongs to the service surface: `/ytypes/cloudrun_service/` is a DEPLOYMENT
# record (the `deployments/` placement), `/ytypes/service/` is a SYSTEM-service record (the 7-folder
# `services/` area). Anything else that merely MATCHED is UNATTRIBUTED — reported, and enough on its own to
# keep `closed` out of True.
#
# The negative form this replaces (`"deployment" if ytype == … else "system"`) was not a test for a
# system-service record at all; it was "some record matched", relabelled as an accounting. `provider_ref`
# is set unconditionally on every commissioned device (`physical.commission`), so a `/ytypes/machine/`
# record whose id coincides with a service name is an ORDINARY collision — and it produced "the service
# surface is CLOSED: 1 system-service record", a positive claim naming a class of record that need not
# exist. Loose MATCHING is a pre-existing exposure this module already argues down (see `_record_ids`);
# promoting a coincidence into a closure claim is not the same thing, and the identity may only claim
# closure from terms it can positively account for.
_DEPLOYMENT_YTYPE = "/ytypes/cloudrun_service/"
# `content.service.SERVICE_YTYPE`, by value rather than by import — the same convention `_CLOUD_RUNTIMES`
# uses to keep footprint free of an import edge on the record builders; `test_externally_managed.py` pins
# the two in sync.
_SYSTEM_SERVICE_YTYPES = frozenset({"/ytypes/service/"})


def _norm(v) -> str:
    """Normalize an id for comparison: str, lower-cased, scheme prefix + trailing slash stripped."""
    s = str(v).strip().lower()
    for sch in _SCHEMES:
        if s.startswith(sch):
            s = s[len(sch):]
            break
    return s.rstrip("/")


def _record_ids(record: dict) -> set:
    """The canonical IDENTITY values a record carries — the values a discovered resource id may match. ONLY the
    dedicated identity fields (not free-text `description`, not the `provider`/`region` attributes): matching on
    free text or an attribute risks a FALSE-FILED — a discovered id coinciding with a common word would HIDE a
    real gap, the exact failure this reconcile exists to prevent. So a resource matches only when its canonical
    id is in a proper field (which is precisely the discipline the reconcile enforces). Normalized.

    `ae_service` is in this set because for an App Engine record it is THE canonical provider id — what
    `gcloud app services list` returns and what teardown addresses — and it is a DIFFERENT value from
    `provider_ref` in the normal case (`provider_ref` is the custodian's own service id, `ae_service` the App
    Engine service name; the earlier test fixture's own shape has them differ). Omitting it meant an App Engine
    record could not match its discovered resource at all, so the resource read as UNFILED while the record
    read as stale — a double false report on a service that was in fact correctly filed, and the reason the
    "an orphaned App Engine service gets caught" story did not hold."""
    ids = set()
    for f in ("name", "label", "serial_number", "fingerprint", "resource_id", "endpoint", "provider_ref",
              "ae_service"):
        v = record.get(f)
        if isinstance(v, str) and v:
            ids.add(_norm(v))
    return ids


def record_matches_id(record: dict, resource_id: str) -> bool:
    """True iff a discovered resource named `resource_id` would MATCH this record — the reconcile's own
    question, asked of one record instead of a whole report.

    PUBLIC so a WRITER can ask it BEFORE filing. The custodian's inventory tooling (the audit's filing
    arm) is that writer: a record filed to close a finding but carrying the resource's id in no field
    `_record_ids` reads leaves the finding open while the tool reports filed and anchored — a write that
    reports success and changes nothing the audit can see. Asking THIS function rather than re-stating the
    field list keeps one answer to "does this record name that resource"; a private copy in a caller
    would drift and the drift would show up as a finding that will not close."""
    return _norm(resource_id) in _record_ids(record)


@dataclass
class FootprintReport:
    """The cloud-vs-book reconcile verdict. `.ok` iff nothing LIVE is either unfiled OR filed as already-gone
    (stale is a warning, not a fail — a filed-but-gone record is a lower-severity drift than a live resource
    nobody is accountable for).

    `externally_managed` is the THIRD class of accounted-for resource and it is why `.ok` can be True with a
    non-empty non-`filed` bucket: an explained surface is a clean one. It is kept OUT of `filed` on purpose —
    a `filed` count that quietly included resources no custodian record claims would be a number that means
    nothing. `expired_marks` and `inapplicable_marks` are the marks that did NOT explain the resource they
    name (the resource is in `unfiled` either way); they exist so the report can SAY that a disposition
    lapsed or was out of scope, rather than re-raising a finding with no hint that the operator's own
    earlier decision is the thing that expired."""
    filed: list = field(default_factory=list)        # [{kind, id}] matched to a record
    unfiled: list = field(default_factory=list)      # [{kind, id, folder}] live but no record — the gap
    not_modeled: list = field(default_factory=list)  # [{kind, id}] outside the book model — informational
    stale: list = field(default_factory=list)        # [record] filed + active but no live resource
    retired_but_live: list = field(default_factory=list)  # [{record, ids}] the book says GONE, it is still up
                                                          #   (`ids` is a SORTED LIST — every value in every
                                                          #   field here must be JSON data)
    externally_managed: list = field(default_factory=list)  # [{kind, id, mark}] explained by a mark
    expired_marks: list = field(default_factory=list)   # [{kind, id, why, mark}] the mark lapsed → unfiled
    inapplicable_marks: list = field(default_factory=list)  # [{kind, id, why, mark}] wrong scope/kind/…
    unmatched_marks: list = field(default_factory=list)  # [{kind, id, why, mark}] named nothing discovered
    superseded_marks: list = field(default_factory=list)  # [{kind, id, why, mark}] resource now accounted
                                                          #   for WITHOUT the mark — stale, never a warning
    coverage_gaps: list = field(default_factory=list)  # [{label, kinds, n_discovered}] classes this run was
                                                       #   BLIND to — see `coverage_gaps`
    completeness: dict = field(default_factory=dict)  # the service-surface identity — see `_completeness`

    @property
    def ok(self) -> bool:
        """The EVAL verdict — does anything LIVE lack an accountable record? This is the CLI's exit code
        and it deliberately does not move: `stale`, an unestablished completeness, a COVERAGE GAP and
        every mark warning are all things to read, not things that fail a run (the CLI answers a gap with
        its own exit 2 — no verdict, neither a pass nor a finding). `is_clean` is the stricter question."""
        return not self.unfiled and not self.retired_but_live

    @property
    def why_not_clean(self) -> list:
        """Every reason this run may not describe itself as clean, each already phrased for the report.
        Empty iff there is none. THE single derivation — see `_reasons_not_clean`."""
        return _reasons_not_clean(self)

    @property
    def is_clean(self) -> bool:
        """May this run describe itself as clean? Iff nothing is wrong AND the completeness of the service
        surface was positively established. Read it; never re-derive it.

        NOTE THE SCOPE, because a caller that widens it asserts more than this report establishes: the
        `closed` conjunct is a claim about the SERVICE surface ALONE (`SERVICE_DISCOVERY_KINDS`). Buckets,
        keys and IPs classify normally and can be `filed` against any record whose id merely matches, so a
        bucket claimed by a `/ytypes/machine/` device record leaves this True. `is_clean` is "nothing is
        wrong and the service surface is closed", never "every discovered resource is positively accounted
        for" — no such claim exists here, and `physical.audit_run` is careful to say only this one."""
        return not self.why_not_clean and self.completeness.get("closed") is True

    def _accounted_note(self) -> str:
        """The descriptive footnotes — what is accounted for, and which marks have gone redundant. Neither
        is a reason a run is unclean, so neither belongs in `why_not_clean`; both print on EVERY verdict
        rather than only on one branch, which is how the externally-managed clause came to be unreachable
        on a clean run and duplicated on a warning one."""
        bits = []
        if self.externally_managed:
            bits.append(f"{len(self.externally_managed)} externally managed (accounted for by a mark, "
                        f"not ours to run)")
        if self.superseded_marks:
            bits.append(f"{len(self.superseded_marks)} external mark(s) no longer explain anything — the "
                        f"resource is accounted for without them now; supersede or retire: "
                        + ", ".join(f"{m['kind']} {m['id']}" for m in self.superseded_marks))
        return f" ({'; '.join(bits)})" if bits else ""

    def summary(self) -> str:
        """The one-line verdict. Consumes `is_clean` / `why_not_clean` and derives NOTHING itself — three
        consecutive rounds of defects on this report came from re-deriving "is this run clean?" in several
        places (the emptiness of a `parts` list, the value of `closed`, the contents of a warnings bucket)
        and fixing one derivation while desynchronising another."""
        reasons, statement = self.why_not_clean, self.completeness.get("statement", "")
        if self.is_clean:
            head = (f"footprint reconciled: all {len(self.filed)} filed, "
                    f"{len(self.not_modeled)} outside the book model.")
        elif reasons:
            # A COVERAGE GAP takes the strong opener with `unfiled`/`retired_but_live`: "reconciled with
            # warnings" beside "the reconcile is NOT AUTHORITATIVE" would be the same self-contradiction
            # the contradiction caught across the two streams, reassembled inside one sentence.
            head = (("NOT reconciled: " if (self.unfiled or self.retired_but_live or self.coverage_gaps)
                     else "reconciled with warnings: ") + "; ".join(reasons) + ".")
        else:
            # Nothing is WRONG, and nothing has been established either. Say both, and claim neither.
            head = (f"footprint checked, no clean bill claimed: {len(self.filed)} filed, "
                    f"{len(self.not_modeled)} outside the book model.")
        return (head + self._accounted_note() + " " + statement).rstrip()


def _is_mark(record: dict) -> bool:
    return record.get("ytype") == EXTERNALLY_MANAGED_YTYPE


# The SURFACE NAMES — `CompletenessSurface.name`, the `surface` key each completeness statement stamps on
# itself, and the key `_SURFACE_WORDS` is looked up by. They are the same string in all three places on
# purpose (`test_footprint.py` pins it): a statement whose name no vocabulary answers to would silently
# render in the other surface's words, which is the defect this stamping exists to fix.
SERVICE_SURFACE_NAME = "service"
DNS_SURFACE_NAME = "dns"


@dataclass(frozen=True)
class _SurfaceWords:
    """The handful of NOUNS and PHRASES the blocker sentences differ by, per surface.

    `_NOT_CLEAN_REASONS` is one table serving both surfaces (`CompletenessSurface`), and the classes it
    names — unrecorded, retired-but-live, unattributed, a lapsed mark — are the same classes of problem
    whatever was discovered. What is NOT the same is what a discovered thing IS and what going wrong COSTS:
    a live Cloud Run service that the book says is gone is money leaving the account; a live CNAME that the
    book says is retired is a name still resolving. Printing the cloud sentence at a DNS operator names the
    wrong surface in the same breath as the finding, and the surface is exactly what the run is about.

    A table of words rather than a table of reasons, because the reasons must not fork — see the comment on
    `_NOT_CLEAN_REASONS`."""

    surface: str        # "service surface" / "cname surface" — what the run is a statement about
    thing: str          # "resource" / "host"
    things: str         # its plural
    unfiled_note: str   # why an unrecorded one matters, and what to do
    retired_note: str   # what a record-says-gone / still-live one costs
    stale_note: str     # what a record with nothing live behind it suggests


_SERVICE_WORDS = _SurfaceWords(
    surface="service surface", thing="resource", things="resources",
    unfiled_note="live, not in the book — file it or you'll orphan it on teardown",
    retired_note="the book says gone, the resource is up and billing — a teardown that did not finish",
    stale_note="in the book, no live resource — decommission-not-marked?")

_DNS_WORDS = _SurfaceWords(
    surface="cname surface", thing="host", things="hosts",
    unfiled_note="live under the apex, and no domain_mapping records it — file the mapping, or mark it "
                 "externally managed",
    retired_note="the book says the mapping was retired, the host is still resolving — a retire that "
                 "deleted the record and not the CNAME",
    stale_note="in the book, no live host — a publish that half-finished, or a hand-deleted record")

# Keyed by `CompletenessSurface.name`, which is what each statement builder stamps into its own
# completeness dict (`"surface"`). A report with no such key is a SERVICE report — every stored report
# predating the DNS surface was one, the same true reading `audit_run.surface_of` gives a run with no
# `surface` field. An UNRECOGNIZED name falls back to the same words rather than raising: this table is a
# RENDERING of a verdict, never the gate, and the gate for a surface nothing knows how to judge is
# `audit_run.blockers_for`, which refuses out loud before any of these sentences is reached.
_SURFACE_WORDS = {SERVICE_SURFACE_NAME: _SERVICE_WORDS, DNS_SURFACE_NAME: _DNS_WORDS}


def _words_for(report) -> _SurfaceWords:
    name = str((report.completeness or {}).get("surface") or SERVICE_SURFACE_NAME)
    return _SURFACE_WORDS.get(name, _SERVICE_WORDS)


# THE predicate set. Each entry is (does this report carry this problem?, how to say it) and this list is
# the ONLY place the question "is this run clean?" is answered — `FootprintReport.why_not_clean`,
# `.is_clean` and `summary()` all read it and none of them re-derives it.
#
# It is a list rather than a chain of `if`s in `summary()` because the three defects this report shipped in
# three consecutive rounds were all desynchronisation, not logic: cleanliness was being inferred from the
# emptiness of a local `parts` list, from `closed`, and from a warnings bucket, so a fix to one derivation
# left another disagreeing — including a `parts.append` that was the ELSE-side of a clean check and, once
# `parts` became the branch predicate, silently made the clean opener unreachable for every run with an
# applicable mark. With one derivation there is nothing to desynchronise, and adding a reason means adding
# a row here rather than remembering every branch that must learn about it.
#
# What is NOT a reason: `externally_managed` (accounted for — that is the whole point of the record) and
# `superseded_marks` (redundant, with nothing left unaccounted for). Both are descriptive and print via
# `_accounted_note`. `closed is not True` is not here either: it is a separate conjunct in `is_clean`, so
# the report can distinguish "something is wrong" from "nothing is wrong and nothing was established".
#
# Each `say` takes the report AND the surface's WORDS (`_SurfaceWords`), because this one table serves two
# surfaces and several of its sentences were written for the GCP one: a DNS run was printing "the resource
# is up and BILLING" about a CNAME (DNS records do not bill) and "accounts for nothing ON THE SERVICE
# SURFACE" about the cname surface — in the operator's blocker list, and quoted beside a signed closed
# claim. The fix is a vocabulary parameter and NOT a second copy of this table: two copies is precisely the
# desynchronisation this list exists to prevent, and a reason added to one of them would be a blocker the
# other surface's close gate never asked about.
_NOT_CLEAN_REASONS = (
    # FIRST, because it is the reason that disqualifies the run rather than the deployment: a class the
    # audit could not SEE makes every other line below provisional. It lived in `ops/cloud-footprint.py`
    # until it moved here, where it could gate the CLI's exit code and nothing else — so `is_clean` was True on a
    # blind run and `FootprintReport` had no way to say otherwise. It is a row here for the same reason
    # every other reason is: there is one derivation of "may this run describe itself as clean", and a
    # second one that only the CLI consulted is how the run came to print NOT AUTHORITATIVE on stderr and
    # CLOSED on stdout. The text carries "NOT AUTHORITATIVE" itself so the verdict LINE says it —
    # the CLI's stderr block is the actionable detail, never the only place the claim is refused.
    (lambda r: r.coverage_gaps,
     lambda r, w: "COVERAGE GAP — the reconcile is NOT AUTHORITATIVE for a class the discovery saw and the "
                  f"book side holds ZERO records of; treat those {w.things} as UNKNOWN, never as "
                  "established-unfiled: "
                  + ", ".join(f"{g['label']}: {g['n_discovered']} discovered "
                              f"({', '.join(g['kinds'])}), 0 records loaded" for g in r.coverage_gaps)),
    (lambda r: r.unfiled,
     lambda r, w: f"UNFILED ({w.unfiled_note}): "
                  + ", ".join(f"{u['kind']} {u['id']} → {u['folder']}/" for u in r.unfiled)),
    (lambda r: r.retired_but_live,
     lambda r, w: f"RETIRED-BUT-LIVE ({w.retired_note}): "
                  + ", ".join(f"{z['record'].get('name') or z['record'].get('uuid')} "
                              f"({', '.join(sorted(z['ids']))})" for z in r.retired_but_live)),
    (lambda r: r.completeness.get("unattributed"),
     lambda r, w: f"UNATTRIBUTED (filed against a record that accounts for nothing on the {w.surface} — a "
                  "coincidental match, or a record that says it is already gone): "
                  + ", ".join(f"{u['kind']} {u['id']}" for u in r.completeness["unattributed"])),
    # NOT silently dropped: "your disposition expired" and "nobody ever looked at this" are the same
    # finding on the surface and completely different work underneath.
    (lambda r: r.expired_marks,
     lambda r, w: f"EXPIRED external marks (the {w.thing} is a finding again — re-decide, or re-mark with "
                  "a new expiry): "
                  + ", ".join(f"{e['kind']} {e['id']} ({e['why']})" for e in r.expired_marks)),
    (lambda r: r.inapplicable_marks,
     lambda r, w: "external marks that did NOT apply: "
                  + ", ".join(f"{m['kind']} {m['id']} ({m['why']})" for m in r.inapplicable_marks)),
    (lambda r: r.unmatched_marks,
     lambda r, w: f"{len(r.unmatched_marks)} external mark(s) matched NO discovered {w.thing}: "
                  + ", ".join(f"{m['kind']} {m['id']} ({m['why']})" for m in r.unmatched_marks)),
    (lambda r: r.stale,
     lambda r, w: f"stale ({w.stale_note}): "
                  + ", ".join(str(rec.get("name") or rec.get("uuid")) for rec in r.stale)),
)


def _reasons_not_clean(report) -> list:
    """Every reason `report` may not call itself clean, in report order. Empty iff there is none.

    The surface's WORDS are read off the report's own completeness statement (`_words_for`), so a reason is
    phrased for the surface the run actually audited without any caller having to say which that is — the
    same reading that keeps the two gates from having to be kept in step by hand."""
    words = _words_for(report)
    return [say(report, words) for holds, say in _NOT_CLEAN_REASONS if holds(report)]


# ---- the BOOK-side blind-spot guard (moved here from `ops/cloud-footprint.py`) ----------
#
# Each entry: (human label, the discovered kinds it covers, a predicate matching a BOOK record of the
# class). A class where the discovery found ≥1 resource and the book side holds ZERO records is a COVERAGE
# GAP — a statement about the AUDIT, distinct from a finding about the deployment.
#
# The class predicate keys on `ytype` — the record's OWN declared type — and never on a field. Sniffing a
# field disarms the guard: the first cut of this used `bool(r.get("provider_ref"))`, but `physical/
# commission.py` sets `provider_ref` unconditionally on every commissioned device, so ONE commissioned VM
# made the guard believe service records existed and it went silent — a guard that cannot fire in exactly
# the state it exists to catch. A record's class is a fact about its type, so read the type. (It is the
# same reasoning, and the same yType value, `_attribute` uses to decide what a matched record accounts for.)
RECORD_CLASSES = (
    ("deployment services (cloudrun_service records — Cloud Run + App Engine)",
     frozenset({"cloudrun_service", "appengine_service"}),
     lambda r: r.get("ytype") == _DEPLOYMENT_YTYPE),
)


def coverage_gaps(discovered: list, records: list, *, accounted=()) -> list:
    """The resource CLASSES this run is blind to: the discovery produced one or more resources of the
    class that NOTHING accounts for, while the book side loaded NO record of that class. Returns
    `[{label, kinds, n_discovered}]` — empty when every class the discovery saw is either represented on
    the book side or fully accounted for.

    The defect this exists for: a loader that returns 0 deployment records makes every live service
    classify `unfiled` — the most severe class — so a BLIND audit reads as a real finding. An unknown must
    never render as a definite negative.

    `accounted` is the discovered resources this run POSITIVELY accounts for: the ones an applicable
    `externally_managed` mark explains, AND the ones a positively-attributed record claims (`_attribute` —
    a system-service record or a deployment record that is not itself historical). Neither counts toward a
    gap, because a gap is about what the audit could not SEE and an accounted-for resource is the opposite
    of a blind spot.

    **THE EXEMPTION MUST BE THAT WIDE, and narrowing it back to marks alone is a defect, not a
    simplification.** With only marks exempt, a tenant whose services are all SYSTEM services
    (`/ytypes/service/` records) produced `unfiled == []`, `closed is True` and a COVERAGE GAP at the same
    time — the run saying "the service surface is CLOSED, leaving nothing unexplained" and "NOT
    AUTHORITATIVE, treat those resources as UNKNOWN" in one sentence. That is an earlier contradiction exactly,
    reassembled through system-service records instead of marks, and once a gap bars a CLOSE
    (`physical.audit_run`) it becomes an UNDISCHARGEABLE one: the honest, fully-explained book can never
    close a run, while filing one unrelated retired `cloudrun_service` record satisfies the class predicate
    and lets it close. A rule an honest book cannot satisfy and a decoy record can is worse than no rule.

    So "seen" is decided by the SAME attribution the completeness statement uses (`_attribute`), never by
    a second, narrower predicate — and, like the mark half, it READS the reconcile's decision rather than
    re-deriving it, so an EXPIRED mark, a wrong-project mark or a `status="retired"` record cannot silence
    this guard and the two can never disagree about which resources are accounted for. PURE."""
    accounted = {(e.get("kind"), e.get("id")) for e in accounted}
    gaps = []
    for label, kinds, is_of_class in RECORD_CLASSES:
        hits = [d for d in discovered
                if d.get("kind") in kinds and (d.get("kind"), d.get("id")) not in accounted]
        if hits and not any(is_of_class(r) for r in records if isinstance(r, dict)):
            gaps.append({"label": label, "kinds": sorted({d.get("kind") for d in hits}),
                         "n_discovered": len(hits)})
    return gaps


# The report's own field names — the exact set `report_as_dict` writes and `report_from_dict` accepts.
REPORT_FIELDS = tuple(f.name for f in fields(FootprintReport))


def report_as_dict(report: FootprintReport) -> dict:
    """The report as plain JSON-able data — every DECLARED field, deep-copied, and nothing derived.

    An `audit_run` record stores this verbatim (`physical.audit_run`), and what makes that safe is that
    the derived verdicts (`why_not_clean`, `is_clean`) are NOT in it: a stored verdict is a second
    derivation that ages, and a run closed against a snapshot of yesterday's opinion is exactly the false
    all-clear this whole mechanism exists to prevent. The stored run carries the FACTS; the verdict is
    recomputed from them by the one derivation, every time it is asked for."""
    return {f: copy.deepcopy(getattr(report, f)) for f in REPORT_FIELDS}


def report_from_dict(data: dict) -> FootprintReport:
    """Rehydrate a report stored by `report_as_dict`, so `why_not_clean` / `is_clean` can be read off it.

    THE FIELD SET MUST MATCH EXACTLY — every declared field present, and nothing else. Both directions are
    a false close waiting to happen, and the MISSING one is the direction that actually occurs:

      * an UNKNOWN key means the record was written by a NEWER report shape, carrying reasons this code
        cannot see; dropping them would close a run on a verdict computed from fewer blockers than it was
        recorded with.
      * an ABSENT key would take the dataclass DEFAULT — an empty list, i.e. "no findings of that class".
        A truncated or malformed write (a console that posts a subset, a hand-edited leaf, a serializer
        that omits empties) would therefore REMOVE blockers: strip `coverage_gaps` from a blind run's
        stored findings and it closes clean, with a permanent "was fully accounted for" claim over a
        surface it never observed. Defaulting is the right behaviour for a report being BUILT and exactly
        the wrong one for a report being JUDGED, so this constructor does not default anything.

    A close decision must never be computable from a partial record. Loud is recoverable; quiet is not."""
    unknown = sorted(set(data) - set(REPORT_FIELDS))
    missing = sorted(set(REPORT_FIELDS) - set(data))
    if unknown:
        raise ValueError(
            f"the stored footprint report carries field(s) this code does not know: {', '.join(unknown)} "
            f"— it was written by a newer report shape, and reading it with fewer fields could drop a "
            f"reason the run must not be closed over. Upgrade rather than ignore.")
    if missing:
        raise ValueError(
            f"the stored footprint report is INCOMPLETE — field(s) missing: {', '.join(missing)}. Each "
            f"would silently default to empty, which reads as 'no findings of that class' and can only "
            f"ever REMOVE a reason not to close. A partial record is not a report; re-run the audit.")
    return FootprintReport(**{f: copy.deepcopy(v) for f, v in data.items()})


# ---- the BOOK side of a reconcile's inputs (moved here from `ops/cloud-footprint.py`) ------------------
#
# These three assemble the `records` argument every consumer of `reconcile_footprint` has to build, and
# they lived in the CLI until a second, deployed consumer needed to run the same audit LIVE. `ops/` is not an
# importable package from a deployed image (no `__init__.py`, PEP-420 from a repo root only — see
# `physical.gcp_discovery`'s docstring), so a second consumer meant either an import that 501s in
# production or a COPY of "which records does the audit see". A copy is the worse of the two: the two
# audits would drift silently and disagree about what is filed, which is the one thing this whole module
# exists to state exactly. They are here, the CLI imports them back, and there is one derivation.


def book_records(inv) -> list:  # pragma: no cover — exercised against a live book, not in unit tests
    """Every book record the reconcile must see, from BOTH sides of the book's own split.

    `assets_by_folder()` is the PHYSICAL-INFRA asset map (`_paths`, populated by `_reseed`, which skips
    `NON_INFRA_TOP`). That exclusion is correct for its own purpose — but `cloudrun`, `deployments` and
    `domain_mappings` are ALL in `NON_INFRA_TOP`, so the asset map STRUCTURALLY cannot contain a
    deployment or mapping record. Loading the book side from it alone (the earlier defect) meant every
    discovered service reconciled as `unfiled`. It is still loaded, because it is the ONLY source of the
    bucket / VM / disk / credential records the non-service kinds match against.

    So the deployment ledger is read through the RECORD API `list_cloudrun_services()` — deliberately the
    method rather than a folder read, so that when the record placement moves or widens this loader
    inherits it the moment that reader does. That is not hypothetical: a layout change moved service records to the
    `deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj` placement, and the method now returns
    the UNION of that placement and the legacy `cloudrun/` one (deduped by `uuid`, the deployment-placed
    leaf winning) — which this loader picked up with no change, exactly as intended. A folder read here
    would have gone blind to every service placed that way and reported the whole fleet `unfiled`.

    `domain_mappings` is deliberately NOT loaded, even though it is excluded from the asset map for the
    same reason and looks like the same fix. A mapping cannot be reconciled against GCP SERVICE discovery
    at all, and loading it here does active harm in both directions:

      - `_record_ids` reads a mapping's `resource_id` (and its `name`, which `build_domain_mapping` sets
        to the host). So a mapping pointing at a service makes that service report `filed` with NO service
        record behind it — the terminal "nothing to do" answer, which is an earlier defect wearing the other
        hat and strictly worse than a false `unfiled`. The coverage guard does not contain this: it fires
        only on ZERO records of a class, so any partially-filed fleet leaves it silent.
      - a retired mapping is `status`-historical, and `reconcile_footprint`'s historical branch has no
        `claims_cloud` gate — so retiring a HOST (`publish.fulfil_retire_domain`, which never touches the
        service) manufactures a 🔥 RETIRED-BUT-LIVE alarm against a still-correctly-running service, with
        remediation advice that would tear it down.

    Mappings belong to the DNS reconcile — live Cloudflare records under each held apex, matched against
    `list_domain_mappings()`. Before they belong in ANY record set here, that provider must exist and the
    match must be scoped per record type so a mapping can only ever satisfy a DNS resource. Adding them to
    this list without both is a regression, not an improvement.

    **IT FRESHENS FIRST, AND THAT LINE IS PART OF THE LOADER, NOT PART OF ITS CALLER.** `assets_by_folder()`
    reads `_paths` DIRECTLY, and `_paths` is populated only by the reseed that `_ensure_current`/`resume`/
    `load` fires — so on a book instance that has not read the anchored tree yet it is `{}`, and this
    function returns the service records (whose reader freshens for itself) and NOTHING else. Every
    discovered bucket, VM, disk, IP, service account, firewall rule and DNS zone then classifies `unfiled`,
    with NO coverage gap to warn (`RECORD_CLASSES` covers deployment services only, and that class comes
    through the reader that does freshen) — a confident false accusation against every piece of infra in
    the book, recorded IMMUTABLY by `physical.audit_run` because `findings` is in `RECORDED_DISCOVERY`.

    The CLI had this right by accident of locality: it called `inv._ensure_current()` on the line above its
    own call. When this function moved out of `ops/cloud-footprint.py`, that line did not come with it and
    a caller that builds a fresh book per request inherited the empty read. A precondition a caller has to
    remember is a precondition every new caller gets wrong once, so it lives here now."""
    inv._ensure_current()
    by_folder = inv.assets_by_folder()
    records = [inv.get_asset(stem) for stems in by_folder.values() for stem in stems]
    records += list(inv.list_cloudrun_services())
    # The externally-managed MARKS (`physical.externally_managed`) — the third disposition, and the only
    # record class here that is NOT a claim of ownership: it says a discovered resource is somebody else's
    # to run. `reconcile_footprint` partitions them back out by yType, so handing them in with the rest is
    # safe; what is NOT safe is letting `scope_records_to_project` see them (see its docstring).
    records += list(inv.list_externally_managed())
    return dedup_records(records)


def dedup_records(records: list) -> list:
    """Dedupe on `uuid`, first occurrence winning. A record with no usable uuid is keyed by object
    identity so it is KEPT and never collapses a sibling — `physical.inventory._dedup_records`' idiom
    (truthiness, not `is not None`: a record carrying `uuid: ""` must not swallow every other one). PURE."""
    out, seen = [], set()
    for r in records:
        if not isinstance(r, dict):
            continue
        u = r.get("uuid")
        key = u if u else (id(r),)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def scope_records_to_project(records: list, project) -> tuple:
    """Split `records` into `(in_scope, out_of_scope)` for an audit bounded by `project`.

    Discovery is `--project`-scoped; a custodian's book is not — it spans every project the custodian
    runs. A record that NAMES a different project describes a resource this run cannot see, so letting it
    into the reconcile produces verdicts out of thin air in both directions: it goes `stale` because its
    own resource was never listed, and its id can MATCH an unrelated resource that happens to share a
    name. App Engine's `default` service exists in every AE project, so that collision is ordinary rather
    than exotic — a retired `default` in one project raises a 🔥 RETIRED-BUT-LIVE against a live `default`
    in another.

    A record with NO `project` is kept: absence is not a mismatch, and inventing a project for it would be
    the same false-certainty mistake in miniature. With `project=None` (an offline `--footprint` run, which
    has no declared boundary) nothing is filtered.

    **`externally_managed` MARKS ARE EXEMPT, and the exemption is not an oversight.** A mark carries a
    `project`, so it looks exactly like a record this function should scope — and filtering it here breaks
    the requirement it exists to serve. The reasoning that justifies filtering an infra record does not
    transfer: an infra record is a CLAIM OF OWNERSHIP competing to match a discovered resource, so one from
    another project produces verdicts out of thin air (a phantom `stale`, a name collision). A mark claims
    no ownership and matches nothing — it is a DISPOSITION, and `reconcile_footprint` judges its scope
    itself (`externally_managed.mark_verdict`) and REPORTS the refusal: "the mark is scoped to project X,
    not the audited Y — a mark in one tenant never silences a finding in another". Removing it here makes
    that report impossible, and a refusal nobody is told about is indistinguishable from a mark that was
    never filed: the operator sees their finding re-raised with no hint that their own disposition is
    scoped to the wrong tenant. Wrong-project marks must reach the reconcile precisely so they can be
    turned down out loud. PURE."""
    if not project:
        return list(records), []
    in_scope, out = [], []
    for r in records:
        p = r.get("project") if isinstance(r, dict) else None
        is_mark = isinstance(r, dict) and _is_mark(r)
        (out if (p and p != project and not is_mark) else in_scope).append(r)
    return in_scope, out


def _attribute(record: dict) -> str:
    """Which completeness term a MATCHED record earns — `"deployment"`, `"system"`, or `""` for none.

    POSITIVE, on two axes, because this is the value a closure claim is built from. The yType must be one
    that genuinely belongs to the service surface (a `/ytypes/machine/` record whose `provider_ref`
    coincides with a service name accounts for nothing), and the record must not be HISTORICAL: a record
    whose own status says the resource was torn down cannot be the thing that explains it still running.
    That second case is the earlier orphan — the one this module calls MONEY, not bookkeeping — and counting
    it as accounted-for put "RETIRED-BUT-LIVE" and "CLOSED" in the same sentence."""
    if str(record.get("status", "")).lower() in _HISTORICAL:
        return ""
    ytype = record.get("ytype")
    if ytype == _DEPLOYMENT_YTYPE:
        return "deployment"
    return "system" if ytype in _SYSTEM_SERVICE_YTYPES else ""


def _completeness(report: FootprintReport, attribution: dict, *, provider, project) -> dict:
    """The service-surface identity, stated so it can be checked rather than believed:

        discovered services
          − system-service records − deployment records − externally-managed marks − unattributed
          = unexplained

    `attribution` maps a discovered service's normalized id to `(term, record)` — which term the record
    that claimed it earns (`_attribute`), and the record itself for the report. The counts are
    per-RESOURCE attributions, not record counts, which is what makes the arithmetic exact: one record
    naming two live services contributes two.

    **UNATTRIBUTED is the term that keeps the identity honest.** A resource whose only matching record is
    of a type that does not belong to the service surface, or whose record says it was retired, is FILED
    (something matched) and yet ACCOUNTED FOR BY NOTHING. Folding it into either custodian term would let
    the arithmetic balance by inventing a term; dropping it would let the surface read CLOSED with a
    resource nobody can name an owner for. So it gets its own term, it is named in the statement, and its
    mere presence keeps `closed` out of True.

    `closed` is tri-state on purpose. True = every discovered service is positively accounted for, and the
    report says the surface is CLOSED. False = it is not, and the report must not call itself clean.
    **None = nothing was discovered at all**, where the honest answer is that there is no statement to
    make: an empty listing and a listing that failed are indistinguishable from here, and rendering that
    unknown as "closed" would be exactly the false all-clear this whole mechanism exists to prevent."""
    services = [f for f in report.filed if f["kind"] in SERVICE_DISCOVERY_KINDS]
    system, deployment, unattributed = [], [], []
    for f in services:
        term, rec = attribution.get(_norm(f["id"]), ("", {}))
        if term == "deployment":
            deployment.append(f)
        elif term == "system":
            system.append(f)
        else:
            unattributed.append({"kind": f["kind"], "id": f["id"], "record_ytype": rec.get("ytype"),
                                 "record_status": rec.get("status")})
    return _completeness_statement(report, n_system=len(system), n_deployment=len(deployment),
                                   unattributed=unattributed, provider=provider, project=project)


def _completeness_statement(report: FootprintReport, *, n_system: int, n_deployment: int,
                            unattributed: list, provider, project) -> dict:
    """The identity's ARITHMETIC and its sentence, given the attribution of the FILED services already
    settled.

    Split out of `_completeness` because the two halves have different lifetimes. The attribution
    (`n_system`, `n_deployment`, `unattributed`) is a fact about `filed` and the RECORDS that matched it,
    and it is settled once, at discovery. The other two terms — externally-managed and unexplained — are a
    fact about the DISPOSITIONS, and `redisposition` re-judges those over a FROZEN discovery long after the
    records are out of reach. One statement builder for both, so a re-judged report and a freshly
    reconciled one can never word the same arithmetic two ways."""
    services = [f for f in report.filed if f["kind"] in SERVICE_DISCOVERY_KINDS]
    external = [e for e in report.externally_managed if e["kind"] in SERVICE_DISCOVERY_KINDS]
    unexplained = [{"kind": u["kind"], "id": u["id"]} for u in report.unfiled
                   if u["kind"] in SERVICE_DISCOVERY_KINDS]
    total = len(services) + len(external) + len(unexplained)
    where = f"{provider or 'cloud'} project {project!r}" if project else f"the audited {provider or 'cloud'}"
    if total == 0:
        closed, statement = None, (
            f"COMPLETENESS UNSTATED for {where}: no services were discovered in this run, so there is no "
            f"service surface to close over — an empty listing and a failed one are indistinguishable from "
            f"here, so this is not a clean bill.")
    elif not unexplained and not unattributed:
        closed, statement = True, (
            f"the service surface of {where} is CLOSED: {total} discovered = {n_system} system-service "
            f"record(s) + {n_deployment} deployment record(s) + {len(external)} externally-managed "
            f"mark(s), leaving nothing unexplained.")
    else:
        detail = ""
        if unexplained:
            detail += (f" {len(unexplained)} UNEXPLAINED ("
                       + ", ".join(f"{u['kind']} {u['id']}" for u in unexplained) + ").")
        if unattributed:
            detail += (f" {len(unattributed)} UNATTRIBUTED — matched a record that accounts for nothing "
                       "on this surface (wrong record type, or a record that says the resource is already "
                       "gone): "
                       + ", ".join(f"{u['kind']} {u['id']} (record ytype={u['record_ytype']!r}"
                                   + (f", status={u['record_status']!r}" if u["record_status"] else "")
                                   + ")" for u in unattributed) + ".")
        closed, statement = False, (
            f"the service surface of {where} is NOT closed: {total} discovered − {n_system} "
            f"system-service − {n_deployment} deployment − {len(external)} externally-managed − "
            f"{len(unattributed)} unattributed leaves{detail or ' nothing it can positively account for.'}")
    # `surface` NAMES which identity this dict states, and it is here rather than inferred by a reader
    # because two surfaces now share `_NOT_CLEAN_REASONS` and the report has no other way to say which one
    # it is about (`_words_for`). It is data on the statement, not a verdict, so it stores and re-states
    # like the rest of it; a report predating the field reads `service`, which is what those runs were.
    return {"surface": SERVICE_SURFACE_NAME, "provider": provider, "project": project,
            "discovered_services": total,
            "system_service_records": n_system, "deployment_records": n_deployment,
            "externally_managed": len(external), "unattributed": unattributed,
            "unexplained": unexplained, "closed": closed, "statement": statement}


def _judge_disposition(report: FootprintReport, kind, rid, marks: list, named_marks: set, *,
                       project, provider, now) -> None:
    """Does a MARK currently explain this discovered resource? Appends it to `externally_managed` when one
    applies, and to `unfiled` otherwise — naming, in `expired_marks` / `inapplicable_marks`, every mark that
    named it and did not apply. Records the marks it consulted in `named_marks`.

    Marks are matched on `resource_id` ALONE and the KIND is judged inside `mark_verdict`. Filtering on kind
    here instead dropped a wrong-kind mark before it could be reported — neither applied nor mentioned —
    which is the eternal ignore this type exists to prevent, reached from the other side.

    THE one place a mark's application is decided, called both by `reconcile_footprint` (at discovery) and
    by `redisposition` (at close, over a frozen discovery). Two copies of this judgement is how a run comes
    to close on a verdict its own report would not have given."""
    naming = [(m, *mark_verdict(m, project=project, provider=provider, kind=kind, now=now))
              for m in marks if rid is not None and _norm(m.get("resource_id") or "") == _norm(rid)]
    named_marks.update(id(m) for m, _v, _w in naming)
    applies = next((m for m, v, _why in naming if v == APPLIES), None)
    if applies is not None:
        report.externally_managed.append({"kind": kind, "id": rid, "mark": applies})
        return
    report.unfiled.append({"kind": kind, "id": rid, "folder": FILEABLE_KINDS.get(kind, "?")})
    for m, v, why in naming:
        entry = {"kind": kind, "id": rid, "why": why, "mark": m}
        if v == EXPIRED:
            report.expired_marks.append(entry)
        elif v in (OUT_OF_SCOPE, INVALID):
            report.inapplicable_marks.append(entry)


def _report_unconsulted_marks(report: FootprintReport, marks: list, named_marks: set,
                              discovered_pairs: set, *, project, provider, now) -> None:
    """The marks no resource CONSULTED. Two populations, and they must not be told the same thing:

     * SUPERSEDED — the marked resource IS in this discovery, but never reached the mark-judging branch
       because it was already accounted for without the mark: a custodian record claimed it (`filed`), or
       its kind is outside the book model. The ordinary stale-mark lifecycle — something external taken
       in-house — so the mark is redundant, not wrong. Nothing is unaccounted for, so it is a footnote and
       suppresses no clean verdict.
     * UNMATCHED — the marked resource is not in the discovery at all: it is gone, or the mark's kind/id is
       wrong and the finding it was meant to dispose of is still open under the real coordinates.

    Telling the first population the second's story is a falsehood the report can check, so it must not
    print it — and the check is on the pair `(kind, resource_id)`, never the id alone. `_norm` strips
    schemes, so a bare-id test asks "does any resource ANYWHERE share this string", and a bucket named
    after its service (`gs://example-web` beside the service `example-web`) is an ordinary GCP convention: a mark
    for a GONE `cloudrun_service example-web` would be filed away as superseded because a filed BUCKET matched
    it, demoting a real finding to a footnote on a run that then reads CLOSED. Same cross-kind matching
    defect, in a third place.

    This pass is also what makes `mark_verdict`'s "names no resource_id" branch reachable at all — an empty
    id normalizes to "" and matches nothing, so such a mark could only ever be reported from here."""
    for m in marks:
        if id(m) in named_marks:
            continue
        _verdict, why = mark_verdict(m, project=project, provider=provider, now=now)
        rid, mkind = m.get("resource_id"), m.get("kind")
        entry = {"kind": mkind, "id": rid, "mark": m}
        if rid is not None and (mkind, _norm(rid)) in discovered_pairs:
            report.superseded_marks.append(dict(entry, why=(
                "the resource IS in this discovery and is already accounted for without this mark (a "
                "custodian record claims it, or its kind is outside the book model), so the mark no "
                "longer explains anything")))
        else:
            report.unmatched_marks.append(dict(entry, why=why or (
                f"no discovered {mkind} has this id — the resource is gone, or the mark's kind/id is "
                f"wrong and the finding it was meant to dispose of is still open")))


# The completeness terms `redisposition` cannot re-derive and must therefore be GIVEN. Required, never
# defaulted, for `report_from_dict`'s reason one nesting level down: `unattributed` absent would default to
# "nothing was unattributed", which REMOVES both the UNATTRIBUTED blocker and — by emptying the term that
# keeps `closed` out of True — the "completeness was not positively established" one, and files an
# immutable all-clear whose own recorded arithmetic (`2 discovered = 0 + 1 + 0`) contradicts it. A close
# decision must never be computable from a partial record, and a sub-record is a record.
_CARRIED_COMPLETENESS = ("system_service_records", "deployment_records", "unattributed")


@dataclass(frozen=True)
class CompletenessSurface:
    """The SURFACE-SPECIFIC half of a re-judging: which completeness terms it cannot re-derive (and must
    therefore be given, never defaulted) and how the resulting statement is worded.

    It exists so `redisposition` can serve a second surface WITHOUT being copied. The DNS reconcile
    (`physical.dns_reconcile`) needs every property this function was paid for — the frozen discovery, the
    current judgement, the mark frame, the order preservation, the refusal to default a carried term — and
    differs from the service reconcile in exactly one place: the sentence at the end. A second copy of
    this function would be a second place for "a mark filed since the run opened clears its finding" to
    drift, and the drift would show up as a run closing on a verdict its own report would not have given.
    One derivation, two statements.

    `carried` are the keys `redisposition` demands of a stored `completeness` (see `_CARRIED_COMPLETENESS`
    for why absence must raise rather than default). `statement(report, carried=…, provider=…, project=…)`
    returns the new completeness dict."""

    name: str
    carried: tuple
    statement: object   # (report, *, carried: dict, provider, project) -> dict


def _service_statement(report: FootprintReport, *, carried: dict, provider, project) -> dict:
    return _completeness_statement(report, n_system=carried["system_service_records"],
                                   n_deployment=carried["deployment_records"],
                                   unattributed=copy.deepcopy(carried["unattributed"]),
                                   provider=provider, project=project)


# The default surface — the GCP SERVICE surface `reconcile_footprint` states. `redisposition` keeps it as
# a default rather than a required argument so every existing caller (`audit_run.current_report`,
# `ops/cloud-footprint.py`) means what it always meant with no edit.
SERVICE_SURFACE = CompletenessSurface(SERVICE_SURFACE_NAME, _CARRIED_COMPLETENESS, _service_statement)


def _marks_in_frame(marks: list, *, project, provider, candidate_ids: set, discovered_pairs: set) -> list:
    """The marks that are about THIS RUN — the only ones `redisposition` may judge, and so the only ones
    that can bar its close.

    **The frame is the whole fix for an earlier first blocker, and the reason it exists is a change of tense.**
    At DISCOVERY time a mark naming nothing live is genuinely suspicious — a typo, or a resource that
    vanished — which is why `unmatched_marks` is a row of `_NOT_CLEAN_REASONS`. Applied BACKWARD to a
    frozen discovery that judgement is not merely useless, it is false: relative to a run from the 1st,
    every resource discovered on the 5th is "unmatched" by construction, and so is every resource in every
    OTHER project the custodian audits. A mark has no retire and no status, so such a blocker could never
    be discharged by anything — letting it expire leaves it in `unmatched_marks` with the expiry as its
    reason — and the bar would grow monotonically with the book's total mark count until no run anywhere
    could be closed. That inverts the goal: the open list would still never drain.

    A mark is in frame iff BOTH hold:

      * it is scoped to this run's (provider, project). A mark in another tenant is not a finding here, and
        it must not be REPORTED here either: two tenants legitimately run same-NAMED services
        (`example-session`, `example-web`), so an id-only frame would let one tenant's ordinary disposition
        bar another tenant's honest run. The run states no project → NOTHING is in frame, the same answer
        `mark_verdict` gives an unconfirmed scope.
      * it names a resource THIS run discovered — either one still open to disposition (`candidate_ids`,
        the frozen `unfiled ∪ externally_managed`), or, kind-qualified, one already accounted for without
        it (`discovered_pairs`), which is the truthful SUPERSEDED footnote.

    The second clause is deliberately a union rather than the pair test alone: a wrong-KIND mark against a
    resource still open to disposition has to reach `mark_verdict` so the mismatch is NAMED (a console
    filling `kind` from the record type produces exactly that), while a wrong-kind mark against a resource
    that is already `filed` names nothing this run can act on. Between them, `_report_unconsulted_marks`
    can only ever reach its SUPERSEDED branch here, so `unmatched_marks` is empty under re-judging BY
    CONSTRUCTION — which is the honest statement: over a frozen snapshot, "this mark matched nothing here"
    is not a finding about the run, it is a fact about a different one.

    Out-of-frame marks are dropped, not collected: `FootprintReport`'s field set is what `report_as_dict`
    writes and `report_from_dict` demands in full, so a new class here would refuse every run already
    stored. They are another run's business, and the reconcile that IS about them will say so. PURE."""
    if not str(project or "").strip():
        return []
    in_frame = []
    for m in marks:
        if str(m.get("project") or "").strip().lower() != str(project).strip().lower():
            continue
        mp = str(m.get("provider") or "").strip().lower()
        if not mp or (provider and mp != str(provider).strip().lower()):
            continue
        rid = m.get("resource_id")
        if rid is None or not str(rid).strip():
            continue
        norm = _norm(rid)
        if norm in candidate_ids or (m.get("kind"), norm) in discovered_pairs:
            in_frame.append(m)
    return in_frame


def _frame_inputs(report: FootprintReport) -> tuple:
    """`(candidates, discovered_pairs)` — the two facts about a frozen report that decide a mark's frame,
    derived ONCE so `redisposition` and `marks_in_frame` cannot disagree about what the run discovered.

    `discovered_pairs` is the DISCOVERED set reassembled from the report's own four classes —
    `discovered_count`'s identity, read the other way round. A resource stays discovered whichever class it
    lands in, so this is invariant under the re-judging and the superseded split sees the same world the
    original reconcile did.

    `candidates` are the dispositionable resources: every one NOT claimed by a record and NOT outside the
    book model — exactly the ones the original reconcile put to `mark_verdict`. Both classes go back
    through the judgement, in both directions. PURE."""
    discovered_pairs = {(d.get("kind"), _norm(d["id"]))
                        for d in (report.filed + report.unfiled + report.not_modeled
                                  + report.externally_managed) if d.get("id") is not None}
    return report.unfiled + report.externally_managed, discovered_pairs


def marks_in_frame(report: FootprintReport, marks: list, *, project=None, provider=None) -> list:
    """The marks that are ABOUT this frozen report — its frame (`_marks_in_frame`), computed from the
    report itself. `redisposition` calls exactly this before judging anything, so the two can never differ.

    PUBLIC because a consumer needs the complement: a mark the custodian filed that is NOT in frame bars
    nothing and appears in no class of the re-judged report, which is correct and, on its own, invisible —
    the operator files a disposition, sees the finding still standing, and is told nothing. The console
    surface for that (the custodian's audit tooling) must therefore be able to ask which marks were in
    frame, and it must ask THIS function rather than re-deriving membership from a second predicate.

    **DO NOT INFER THE COMPLEMENT FROM THE RE-JUDGED REPORT'S CONTENTS.** "In frame" and "appears in some
    mark-carrying class" are different sets, and the difference is a realistic case rather than a corner:
    `_judge_disposition` stops at the FIRST mark that applies, so when two marks name one resource — an
    operator correcting a mistyped `kind`, where both persist because `kind` is part of the uuid5 — the
    loser is consulted, filed in no class, and would read as "not in frame", i.e. as naming a resource this
    run never discovered. It is in frame; it simply lost. A derived set of a derived set gets that wrong in
    the one direction that produces a false sentence. PURE."""
    candidates, discovered_pairs = _frame_inputs(report)
    return _marks_in_frame(marks, project=project, provider=provider,
                           candidate_ids={_norm(d["id"]) for d in candidates if d.get("id") is not None},
                           discovered_pairs=discovered_pairs)


def redisposition(report: FootprintReport, marks: list, *, project=None, provider=None,
                  now: str = None, surface: CompletenessSurface = SERVICE_SURFACE) -> FootprintReport:
    """The same DISCOVERY, judged against the dispositions as they stand NOW. Returns a NEW report;
    `report` is not mutated.

    **The discovered set is frozen; the judgement over it is current.** This is what lets a custodian
    disposition a finding and then close THE RUN THAT RAISED IT, instead of the mark only ever
    making the NEXT run clean — a run opened with a finding could otherwise never be closed, ever, and
    `list_audit_runs(status="open")` would grow without bound. Nothing here rewrites the past: the stored
    `findings` are read, never written, and `physical.audit_run` keeps them immutable from the first write.

    **ONLY THE DISPOSITIONS ARE RE-DERIVED, NEVER THE WORLD.** The line is exact, and it is the difference
    between judging a snapshot currently and pretending a snapshot is live:

      * RE-JUDGED — `externally_managed` / `unfiled`, and the mark warnings (`expired_marks`,
        `inapplicable_marks`, `superseded_marks`). A mark filed after the run opened now applies; a mark
        that has since EXPIRED stops applying and the lapse is NAMED, so a resource can move back into
        `unfiled` here as readily as out of it.
      * CARRIED VERBATIM — `filed`, `not_modeled`, `stale`, `retired_but_live`, `coverage_gaps`, and the
        attribution of the filed services. Every one of those is a fact about the WORLD and the BOOK's
        records at the moment of discovery, and re-deriving any of them would require reading the live
        footprint again, which is re-running the audit. So a resource that was `unfiled` when the run
        opened and has since been properly FILED stays a finding on THIS run: the honest way to show the
        world changed is a new run. A mark is the only disposition this function can see, because a mark is
        the only disposition that is a record in the book rather than a change to the cloud.

    A COVERAGE GAP therefore survives everything — it is a statement about what the audit could not SEE,
    and no disposition filed afterwards makes a blind run sighted. So do `stale`, `retired_but_live` and
    `unattributed`: no mark discharges any of them, and a run carrying one stays open until it is
    re-audited. The re-judging widens what a close can ANSWER, never what it can ignore.

    **`marks` is filtered to this run's FRAME first** (`_marks_in_frame`) — the marks scoped to its
    (provider, project) that name something it actually discovered. Everything else belongs to another run
    or another tenant and is dropped before it can produce a blocker; see that function for why applying
    the discovery-time reading of an unmatched mark backward is false rather than merely noisy. This is
    also what makes the caller's mark set a non-question: passing the book's WHOLE `list_externally_managed()`
    and passing a correctly-scoped subset of it produce the identical verdict, so `close_audit_run` and
    `Inventory.file_audit_run` cannot reach different answers about the same run.

    ORDER: within each output class the frozen order is preserved, so re-judging with the run's own
    original marks reproduces `reconcile_footprint`'s output exactly, list for list. A resource that MOVES
    between `unfiled` and `externally_managed` lands at the end of its new class rather than at its
    discovery position, because a report records four class lists and not the interleaving that produced
    them. Nothing permanent depends on it: the only string a close records is `closed_claim`, and a close
    is only granted when `unfiled` is empty, where the statement carries counts and no ids at all.

    The completeness statement IS recomputed (`_completeness_statement`), because two of its terms —
    externally-managed and unexplained — are exactly the ones re-judged above. The other two, and the
    `unattributed` list, are facts about `filed` that no disposition can touch, so they are carried from
    the stored statement — REQUIRED there, never defaulted (`_CARRIED_COMPLETENESS`).

    `surface` selects WHICH completeness is being re-stated (`CompletenessSurface`) — the GCP service one
    by default, the apex CNAME one for `physical.dns_reconcile`. It is the ONLY thing about this function
    that varies by surface, which is why the DNS audit shares this implementation rather than copying it.
    PURE."""
    marks = list(marks or [])
    new = FootprintReport(
        filed=copy.deepcopy(report.filed), not_modeled=copy.deepcopy(report.not_modeled),
        stale=copy.deepcopy(report.stale), retired_but_live=copy.deepcopy(report.retired_but_live),
        coverage_gaps=copy.deepcopy(report.coverage_gaps))
    stored = report.completeness if isinstance(report.completeness, dict) else {}
    missing = [k for k in surface.carried if stored.get(k) is None]
    if missing:
        raise ValueError(
            f"the stored footprint report's completeness is INCOMPLETE — field(s) missing: "
            f"{', '.join(missing)}. Re-judging the dispositions cannot re-derive them (they are facts "
            f"about the records that matched, which a stored run does not carry), and defaulting them "
            f"would REMOVE reasons not to close: an absent `unattributed` reads as 'nothing was "
            f"unattributed' and closes a run over a surface it never accounted for. Re-run the audit.")
    # The frame + the two facts it is decided from (`_frame_inputs`), shared with the PUBLIC
    # `marks_in_frame` so a consumer asking "which marks were about this run?" gets the answer this
    # judgement was made on rather than one reconstructed from its output.
    candidates, discovered_pairs = _frame_inputs(report)
    marks = marks_in_frame(report, marks, project=project, provider=provider)
    named_marks: set = set()
    for d in candidates:
        _judge_disposition(new, d.get("kind"), d.get("id"), marks, named_marks,
                           project=project, provider=provider, now=now)
    _report_unconsulted_marks(new, marks, named_marks, discovered_pairs,
                              project=project, provider=provider, now=now)
    new.completeness = surface.statement(
        new, carried={k: stored[k] for k in surface.carried},
        provider=provider or stored.get("provider"), project=project or stored.get("project"))
    return new


def reconcile_footprint(discovered: list, records: list, *, marks: list = None,
                        project: str = None, provider: str = None,
                        now: str = None) -> FootprintReport:
    """Reconcile the DISCOVERED live footprint (`[{'kind':…, 'id':…}, …]`, from the provider) against the
    book's infra `records` (a flat list of yObjs). Returns a `FootprintReport`. Deterministic exact-id
    matching (see the module docstring) — a record must carry the resource's canonical id to match it.

    `marks` are `externally_managed` records (`physical.externally_managed`) — the custodian's explicit
    claims that a discovered resource is somebody ELSE'S to run. A resource an APPLICABLE mark names
    classifies `externally_managed` rather than `unfiled`, so an accounted-for surface reconciles clean; a
    mark that has EXPIRED, or that is scoped to a different project, does NOT explain the resource — it
    reverts to `unfiled` and the report names why. `project` is the audited GCP project and is what a mark's
    scope is checked against; without it no mark's scope can be confirmed, and an unconfirmed scope does not
    silence a finding.

    Marks are also partitioned OUT of `records` defensively. A mark carries `resource_id`, which is one of
    the identity fields `_record_ids` matches on, so a caller who handed the whole book in one list would
    otherwise see every marked resource classify as `filed` — the exact collapse of "we run this" into
    "someone else runs this" that the separate class exists to prevent."""
    marks = list(marks or []) + [r for r in records if _is_mark(r)]
    records = [r for r in records if not _is_mark(r)]
    record_id_sets = [(r, _record_ids(r)) for r in records]
    all_discovered_norm = {_norm(d["id"]) for d in discovered if d.get("id") is not None}
    # Kind-QUALIFIED, for the one question that must not be answered by a bare string match: "is the
    # MARKED resource present?" (see the superseded/unmatched split below). The bare set above stays as it
    # is for the stale-record check, where a record carries no discovered kind to qualify by.
    discovered_pairs = {(d.get("kind"), _norm(d["id"])) for d in discovered if d.get("id") is not None}
    report = FootprintReport()
    attribution: dict = {}
    named_marks: set = set()      # id() of every mark that reached the report, applied or not

    for d in discovered:
        kind = d.get("kind")
        rid = d.get("id")
        if kind in NOT_MODELED_KINDS:
            report.not_modeled.append({"kind": kind, "id": rid})
            continue
        norm = _norm(rid) if rid is not None else None
        matched = next((r for r, ids in record_id_sets if norm is not None and norm in ids), None)
        if matched is not None:
            # A custodian record beats a mark: the record is a claim of OWNERSHIP, and a mark alongside it
            # is at worst stale. WHICH record claimed it is remembered so the completeness statement can
            # attribute it positively — or refuse to, when the record accounts for nothing.
            report.filed.append({"kind": kind, "id": rid})
            attribution[norm] = (_attribute(matched), matched)
            continue
        _judge_disposition(report, kind, rid, marks, named_marks,
                           project=project, provider=provider, now=now)

    _report_unconsulted_marks(report, marks, named_marks, discovered_pairs,
                              project=project, provider=provider, now=now)

    # stale (record ACTIVE, resource gone) and RETIRED-BUT-LIVE (record historical, resource still up) are the
    # two directions of the same drift, and the second one was entirely missing until a review. A
    # historical record was simply `continue`d, so a `status="retired"` record whose service was still running
    # matched its discovered resource, landed in `filed`, and the reconcile answered `.ok is True` — the exact
    # state that `decommission`'s retire-then-teardown ordering produced whenever teardown failed. The safety
    # net that was supposed to catch that orphan was reporting it as correctly filed.
    #
    # It is a FAILURE (`.ok` is False), not a warning, and it is the more serious of the two: a stale record
    # costs nothing and misleads only about history, while a retired-but-live resource is money leaving the
    # account with no record claiming it and nobody accountable for it. This is also why it cannot be folded
    # into `unfiled` — the resource IS filed, which is what makes it invisible; what is wrong is that the
    # record's own status contradicts the resource's existence.
    for r, ids in record_id_sets:
        if str(r.get("status", "")).lower() in _HISTORICAL:
            live = ids & all_discovered_norm
            if live:
                # SORTED, and a LIST: `ids` is a set by construction and a set is not JSON-serializable,
                # so appending it raised `TypeError` inside `json.dumps` at the moment the run was FILED
                # — the audit died on the one finding it least affords to lose, and only on that
                # finding, so every fixture without one passed. `sorted` rather than `list` because a run
                # record is content-addressed: an iteration-order-dependent field would give two
                # byte-identical reports two different kuris.
                report.retired_but_live.append({"record": r, "ids": sorted(live)})
            continue
        # `runtime` is tested against the full closed set, not the literal "cloudrun": a `cloudrun_service`
        # record on platform=app_engine carries runtime="app_engine", and matching only "cloudrun" would
        # leave every App Engine record unable to claim a cloud footprint — so a vanished App Engine service
        # would never be reported stale, which is precisely the drift this reconcile exists to catch.
        claims_cloud = bool(r.get("provider")) or r.get("storage_kind") == "cloud_object_store" \
            or r.get("runtime") in _CLOUD_RUNTIMES \
            or r.get("credential_kind") in ("node_key", "tls_key", "service_account_key", "grandpa_key")
        if claims_cloud and ids and not (ids & all_discovered_norm):
            report.stale.append(r)
    report.completeness = _completeness(report, attribution, provider=provider, project=project)
    # LAST, and fed from the finished report: a resource this run POSITIVELY accounts for is not a class
    # the audit is blind to, and the report is the single place that decides what accounts for what — the
    # marks it applied, and the records `_attribute` credits. Both halves are required (see
    # `coverage_gaps`): with only the marks, a fully-explained system-service book reported CLOSED and NOT
    # AUTHORITATIVE in the same sentence and could never close a run.
    report.coverage_gaps = coverage_gaps(
        discovered, records,
        accounted=[{"kind": e["kind"], "id": e["id"]} for e in report.externally_managed]
        + [f for f in report.filed if attribution.get(_norm(f["id"]), ("", {}))[0]])
    return report
