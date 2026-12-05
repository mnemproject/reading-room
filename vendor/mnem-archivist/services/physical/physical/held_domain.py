"""The `held_domain` yType — the BOOK-LOCAL record of an apex the custodian actually HOLDS (DNS-controlled),
a first-class registry fact. The twin of the `domain_mapping` record
(physical.domain_mapping): the same AGENT pattern applied to the APEXES themselves — a book-local type in the
custodian's `/.ytypes/`, records in their own `held_domains/` area (alongside, never inside, the infra folders).

**The custodian controls its root domains, so its inventory book is the AUTHORITY over which apexes it holds.**
Formerly the held-apex set was DERIVED (`domain_mapping.held_domains()` — the principal's `default_domain` plus
the `root_domain` of active mappings); a held apex is now a REGISTERED fact, so acquiring a new apex is a single
`commission_held_domain` filing rather than an implicit side effect of the first mapping under it. One record per
apex: the `uuid` is a deterministic uuid5 of the normalized (lowercased) apex, so re-filing the same apex
SUPERSEDES its record (the tree versions it — zone_id/credentials/email updates, released→active re-acquisition).

**The load-bearing invariant is the RELEASE WALL** (`check_held_domain_change`, enforced at FILE time in
`PrincipalBook.file_held_domain`, re-checked there — not merely at build): an apex may be `released` (the record
stays — append-only, never hard-deleted) UNLESS it has ACTIVE MAINNET mappings under it, in which case release is
refused. Mainnet URL permanence extends UPWARD to the apex: if a mainnet URL under an apex is permanent, the apex
that URL depends on can never be released. This is the x:enum-is-unenforced discipline: the closed vocabularies
AND the release rule are re-checked at the decision (file) time, not trusted from the build.

**HELD IS NOT OFFERED**. Holding an apex says the custodian controls
its DNS. It says nothing about whether operators may bind hosts under it — and the tenant's own infrastructure
apexes are held exactly like the operator-facing ones. `offered_to_operators` is that second, separate
disposition (`is_offered_to_operators` for the read, `offered_apexes` for the set), and it is the ONLY thing in
this module a `link_domain` may be granted against.

**THE HANDLE ON THAT VALVE IS `restate_offer`** (driven by `commission.commission_apex_offer`, exposed as the
`offer_apex` tool). An earlier change built the disposition and every reader of it and shipped NO WRITER
outside this
module's own builder: `attach_apex` — the one act that files a held_domain in the estate — took no offer
parameter, so absent-reads-false made EVERY apex unofferable and the held-AND-offered gate refused
everything. A field only a test can set is not a supply valve, it is a constant.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

from .domain_mapping import _FQDN_RE, normalize_host

HELD_DOMAIN_YTYPE = "/ytypes/held_domain/"
HELD_DOMAIN_FOLDER = "held_domains"
_UUID_NAMESPACE = UUID("a7c3f9e2-5b1d-4e8a-9f3c-2d6b8e4a10f5")

# which DNS provider the apex's zone lives with — a PROJECTION descriptor, not a security wall.
DNS_PROVIDERS = ("cloudflare", "other")
# lifecycle — an apex is `active` or `released`. Releasing keeps the record (append-only), it never
# hard-deletes; and an apex with ACTIVE MAINNET mappings under it can never be released.
STATUSES = ("active", "released")
# email readiness for the apex's mail domain — off (no mail), enabled (routing configured, no MX yet),
# live (MX cut over, real mail flows). A staged, reversible-until-live progression.
EMAIL_ROUTING_STATES = ("off", "enabled", "live")


def is_offered_to_operators(record: dict) -> bool:
    """Is this apex ON OFFER to operators — may an operator bind a host under it? Absent reads FALSE.

    **THE ABSENT READING, and why it is the `is_externally_managed` case rather than the `owner_of` case.**
    Those two are the codebase's contrasting precedents and the difference between them is not "safe vs
    convenient", it is what the records filed before the field existed actually MEANT:

      * `is_externally_managed` reads absent as FALSE because the custodian created every mapping that
        predates the field (`commission_domain_mapping` was the only writer), so `False` is a TRUE statement
        about all of them.
      * `owner_of` reads absent as UNKNOWN because a legacy mapping's requester was a real fact that was
        genuinely never written down. Manufacturing "unowned" there would invent the one answer that lets a
        host be taken.

    Held apexes are the first case, and more strongly. Before this field there was no offer mechanism ANYWHERE
    — no request kind could be granted against an offer, no tool could state one, no operator could act on
    one. So there is no unrecorded fact to be ignorant of: every `held_domain` record on every book was filed
    at a time when nothing was on offer, and "not offered" is not a default standing in for a missing value,
    it is the complete and accurate history. An UNKNOWN reading would be the invented state here, not the
    honest one, and it would have to be resolved by a custodian act that produces the identical record the
    False reading already asks for.

    Note which direction the convenience runs, because this is the trap to avoid. The convenient
    default would be TRUE: with no record on any book carrying the field, absent-reads-offered makes
    `link_domain` work immediately for every apex the custodian holds — including the ones the tenant runs its
    own infrastructure on — and nothing anywhere would refuse. That reading is what this function exists to
    refuse. Offering costs one explicit filing per apex, and until it happens the answer is no.

    **THERE IS DELIBERATELY NO INFRASTRUCTURE-APEX PREDICATE.** The rule is that the tenant's own
    infrastructure apex must never be offered, and the temptation is a wall that refuses to offer, say, the
    custodian's `default_domain`. That wall would be WRONG: `derive_testnet_host` builds operator testnet
    hosts under exactly the `default_domain`, so the apex that looks most like infrastructure is also the one
    operators are already published under. Nothing in the registry distinguishes an infrastructure apex from
    an operator-facing one, so the protection is default-deny plus authorship — an apex is off-limits until a
    human says otherwise — rather than a predicate that would guess wrong in both directions."""
    return bool(record.get("offered_to_operators"))


def offered_apexes(held_records: Optional[list] = None) -> set:
    """The apexes an operator may be told about and may bind under — ACTIVE `held_domain` records that
    STATE an offer. Normalized apexes; the empty set when nothing is offered.

    **THE FIRST-CLASS REGISTRY ONLY, and that is a decision rather than an omission.** `held_domains()`
    unions three sources: this registry, the custodian's `default_domain`, and the `root_domain` of every
    active mapping. Offered CANNOT be derived for the latter two, and must not read as unknown-then-ask
    either — it reads NOT OFFERED, for the same reason `is_offered_to_operators` gives:

      * an offer is an act with an AUTHOR, and a derived apex has no record for anyone to have authored it
        on. There is nowhere for the custodian's decision to live, so there is no decision;
      * `default_domain` is the custodian's OWN apex — the single most likely infrastructure apex in the
        estate — and deriving an offer for it would auto-offer precisely the name that must never be
        offered;
      * an apex derived from an existing mapping is proven-HELD by the fact that something is published
        under it. That proves DNS control and nothing about supply.

    The remedy is not a wider derivation, it is one `commission_held_domain(apex, offered_to_operators=True)`
    filing per apex the custodian means to offer. That filing is also what promotes a derived apex into the
    first-class registry, so the two gaps close together.

    **THIS IS THE ONLY ENUMERATION THIS SURFACE OFFERS.** There is no `free_hosts(apex)` here, and there must
    not be: a list of unbound hosts under an apex is an enumeration oracle over other operators' deployments.
    "Is this specific host free?" is answered at request time, once, for one named host — by the occupancy
    gate on the `link_domain` path (`domain_mapping.check_host_publishable`), which returns an answer about
    the host the asker named and nothing else."""
    return {normalize_host(r["apex"]) for r in (held_records or [])
            if r.get("status") == "active" and r.get("apex") and is_offered_to_operators(r)}


# The two ways an apex can fail to be bindable, NAMED — a refusal that says only "no" sends the operator to
# the custodian to ask which of two unrelated things is missing (a domain the custodian does not control at
# all, versus one they control and have not put on offer). The remedies are different and so are the messages.
APEX_NOT_HELD = "not_held"
APEX_NOT_OFFERED = "not_offered"


def enclosing_apexes(host: str, *, apexes: Any) -> list:
    """Every apex in `apexes` that sits STRICTLY ABOVE `host` — the suffix matches that make `host` a name
    UNDER an apex rather than an apex itself. Pure; normalized on both sides.

    STRICTLY: a host EQUAL to an apex is not under it. That one character is the whole distinction this
    surface turns on, which is why it is written once here and read by both callers below."""
    norm = normalize_host(host)
    return [a for a in {normalize_host(x) for x in (apexes or ())} if a and norm.endswith("." + a)]


def is_apex(host: str, *, held: Any = (), offered: Any = ()) -> bool:
    """Does `host` NAME AN APEX rather than a host under one? True when no apex this custodian holds or
    offers sits strictly above it.

    **THE ONE DEFINITION, read from both directions.** `apex_offer_refusal` refuses a host that is an apex
    ("an apex-level binding is the custodian's own act, never something an offer about the hosts under it
    grants"); `physical.apex_binding.bind_apex` — the custodian's own act — refuses a host that is NOT one,
    and sends it to `link_domain`. Those two refusals are complements, so a second definition anywhere would
    mean a name that BOTH tools refuse (no path at all) or that both accept (an operator's offer reaching
    the zone root). They read this function, and it is inverted rather than restated.

    An unknown name — one under no held or offered apex, and in neither set — reads TRUE here, and that is
    deliberate. This predicate answers about SHAPE, not about entitlement: whether the custodian holds the
    name is the next gate's question and it has its own remedy to name (`attach_apex`). Answering "not an
    apex" for a domain nobody has attached would send the operator to `link_domain` for a zone that does
    not exist here."""
    return not enclosing_apexes(host, apexes=set(held or ()) | set(offered or ()))


def apex_offer_refusal(host: str, *, held: set, offered: set) -> Optional[str]:
    """May a host be bound under an apex at all? A refusal message naming WHICH of held/offered failed, or
    None to allow. Pure — `held` is `Inventory.held_domains()` (the three-source union) and `offered` is
    `Inventory.offered_apexes()` (the registry, per `offered_apexes` above).

    The apex is the LONGEST suffix of the host that appears in either set, so a host under a held-and-offered
    apex is judged against that apex even when a shorter held suffix also exists. Both sets are searched, not
    just `held`: an apex present in `offered` but absent from `held` cannot happen through the filing path
    (offering rides on a held record) but would otherwise make this function silently report `not_held` for a
    host whose real problem is elsewhere.

    A host EQUAL to the apex is refused. An apex-level binding is the custodian's own act — it is the name the
    zone itself answers on, and the whole estate's DNS hangs off it — never something granted by an offer that
    was made about hosts UNDER it."""
    norm = normalize_host(host)
    if not norm:
        return "no host was named"
    candidates = enclosing_apexes(norm, apexes=set(held) | set(offered))
    if not candidates:                                   # i.e. `is_apex(norm, held=held, offered=offered)`
        if norm in (set(held) | set(offered)):
            return (f"{norm} IS an apex, not a host under one — an apex-level binding is the custodian's own "
                    f"act, never something an offer about the hosts under it grants. Name a host under it.")
        return (f"host {norm} is not under any apex this custodian HOLDS — there is no zone here to create a "
                f"record in. ({APEX_NOT_HELD})")
    apex = max(candidates, key=len)
    if apex not in offered:
        return (f"apex {apex} is held by this custodian but is NOT offered to operators, so {norm} cannot be "
                f"bound under it. Holding an apex means the custodian controls its DNS; offering it is a "
                f"separate, authored decision (`offered_to_operators`), and an apex nobody has offered is "
                f"unavailable by default — infrastructure apexes are held exactly like operator-facing ones. "
                f"({APEX_NOT_OFFERED})")
    return None


def apex_of(host: str, *, offered: set) -> Optional[str]:
    """The OFFERED apex `host` sits under (longest suffix match), or None. The companion to
    `apex_offer_refusal`: a caller that has already checked the refusal uses this for the `root_domain` it
    files, so the record's apex and the apex the gate judged are the same string by construction rather than
    by two independent derivations agreeing."""
    norm = normalize_host(host)
    candidates = [a for a in offered if a and norm.endswith("." + a)]
    return max(candidates, key=len) if candidates else None


class HeldDomainError(ValueError):
    """The release wall rejected a change to a held apex — an apex with ACTIVE MAINNET mappings under it
    can never be released (mainnet URL permanence extends upward to the apex). A `ValueError` so callers
    that catch the inventory's validation errors catch this too."""


HELD_DOMAIN_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.0.0 → 1.1.0 — ADDITIVE: `offered_to_operators` (held is not offered). OPTIONAL, for
    # the `domain_mapping` 1.1.0 reason: a record filed before the field existed cannot carry it, and a
    # required field would fail every held apex on its next re-file — and a held_domain IS re-filed routinely
    # (a zone_id refresh, an email-routing progression, a release).
    #
    # The bump reaches existing books because `Inventory.file_held_domain` calls `ensure_held_domain_type`
    # (register-or-UPGRADE) before it writes. That is the register-or-upgrade lesson: a bump reached only by the
    # founding-time `define_held_domain_type`, or by an if-absent-only `try resolve / except NotInTree`, is
    # INERT, and this book's own strict validation (`additionalProperties: False`, resolved against ITS copy)
    # then rejects the first record carrying the new property. `commission_held_domain`'s if-absent-only
    # define is exactly that inert shape, which is why the ensure lives on the write path instead.
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "held_domain",
    "label": "Held Domain",
    "description": (
        "An apex the custodian actually HOLDS (DNS-controlled), recorded in its inventory book (the "
        "AUTHORITY, since the custodian controls its root domains). apex is the full FQDN (the record's "
        "identity — deterministic uuid5 on the normalized apex, one record per apex). dns_provider is the "
        "zone's provider; zone_id is the non-secret provider zone id; credentials are custody POINTERS "
        "(capability name → credential-record uuid in the inventory's credentials/ folder) — NEVER secret "
        "bytes. status DEFAULTS active; releasing keeps the record (append-only) but is REFUSED while any "
        "ACTIVE MAINNET mapping sits under the apex (mainnet permanence extends upward). email describes "
        "the apex's mail readiness. The release wall is re-checked at FILE time. Book-local + per-custodian "
        "— no global schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "apex": {"type": "string",
                     "description": "The full apex FQDN this record is for (e.g. example.org) — the "
                                    "record's IDENTITY (uuid5 on the normalized lowercased apex). Must be "
                                    "a syntactically valid FQDN."},
            "dns_provider": {"type": "string", "x:enum": list(DNS_PROVIDERS),
                             "description": "Which DNS provider the apex's zone lives with (cloudflare / "
                                            "other). A projection descriptor, not a security wall."},
            "zone_id": {"type": "string",
                        "description": "Optional — the provider's zone id for this apex. A non-secret "
                                       "pointer for record/reconcile (the token itself is a secret, held "
                                       "as a credentials/ record, referenced from credentials below)."},
            "credentials": {"type": "object",
                            "description": "Optional — custody POINTERS into the inventory's credentials/ "
                                           "folder: capability name → credential-record uuid. NEVER secret "
                                           "bytes; the secrets live sealed in content.secrets."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "active / released. Releasing keeps the record (append-only — never "
                                      "hard-deleted); an apex with ACTIVE MAINNET mappings under it can "
                                      "NEVER be released."},
            "email": {"type": "object",
                      "description": "Optional — the apex's mail readiness. mail_domain is the domain "
                                     "addresses live under (the apex itself or a subdomain of it); routing "
                                     "is off/enabled/live; mx_cutover_at is the ISO time the MX was cut over.",
                      "properties": {
                          "mail_domain": {"type": "string",
                                          "description": "The domain addresses live under — the apex or a "
                                                         "subdomain of it (must end in .<apex>)."},
                          "routing": {"type": "string", "x:enum": list(EMAIL_ROUTING_STATES),
                                      "description": "off (no mail) / enabled (routing configured) / live "
                                                     "(MX cut over, real mail flows)."},
                          "mx_cutover_at": {"type": "string",
                                            "description": "Optional — ISO date/datetime the MX was cut over."},
                      }},
            "offered_to_operators": {
                "type": "boolean",
                "description": "false — the custodian holds this apex but has NOT put it on offer; true — "
                               "operators may bind hosts under it (`link_domain`). HELD IS NOT OFFERED: "
                               "holding says the custodian controls the zone, and the tenant's own "
                               "infrastructure apexes are held exactly like operator-facing ones. Absent "
                               "(legacy) reads FALSE — before this field there was no offer mechanism at "
                               "all, so 'nothing was offered' is the complete history of those records "
                               "rather than a default standing in for a missing value. Offering is an act "
                               "with an author."},
            "created_at": {"type": "string",
                           "description": "Optional — ISO date/datetime the record was authored."},
        },
        "required": ["apex", "dns_provider", "status"],
    },
}


def build_held_domain(apex: str, *, dns_provider: str = "cloudflare", zone_id: Optional[str] = None,
                      credentials: Optional[dict] = None, status: str = "active",
                      email: Optional[dict] = None, created_at: Optional[str] = None,
                      offered_to_operators: Optional[bool] = None,
                      name: Optional[str] = None, label: Optional[str] = None,
                      description: Optional[str] = None) -> dict:
    """A schema-valid `held_domain` yObj. Closed vocabularies (dns_provider / status, and email.routing) are
    checked HERE at build time and RE-checked by the strict gate + the release wall at filing. The `apex`
    must be a syntactically valid FQDN — ValueError otherwise. If `email` is given it must be a dict, its
    `routing` (default "off") in EMAIL_ROUTING_STATES, and its `mail_domain` (if given) a valid FQDN equal to
    or ending in `.<apex>` (addresses live under the apex or a subdomain of it). If `credentials` is given it
    must be a dict of str→str (capability name → credential-record uuid — custody pointers, never secrets).
    `uuid` is a deterministic uuid5 of the normalized (lowercased) apex, so re-filing the same apex supersedes
    its record (one record per apex, versioned by the tree).

    `offered_to_operators` is TRI-STATE here — `None` means THIS CALLER DID NOT STATE AN OFFER DISPOSITION,
    which is a different thing from stating `False`, exactly as `build_domain_mapping` treats
    `managed_externally`. A re-file SUPERSEDES the whole record, so a caller that merely refreshes a
    `zone_id` and says nothing about the offer would, if `None` were written as `False`, silently WITHDRAW an
    offer the custodian had made — the `carry_forward_owner` erosion, one routine re-file at a time. Stated
    values are written; `None` is left for `carry_forward_offer` to resolve at file time, where the
    predecessor is in hand. A record ON THE BOOK therefore always states its offer; a record in flight need
    not. A non-bool stated value is refused rather than coerced: `offered_to_operators="false"` is truthy in
    Python and would offer the apex."""
    if offered_to_operators is not None and not isinstance(offered_to_operators, bool):
        raise ValueError(f"offered_to_operators must be a bool or None (this caller states nothing), got "
                         f"{offered_to_operators!r} — a truthy non-bool would put the apex ON OFFER")
    for field, value, allowed in (("dns_provider", dns_provider, DNS_PROVIDERS),
                                  ("status", status, STATUSES)):
        if value not in allowed:
            raise ValueError(f"{field}={value!r} not in {allowed}")
    norm = normalize_host(apex)
    if not _FQDN_RE.match(norm):
        raise ValueError(f"apex {apex!r} is not a syntactically valid FQDN")
    if credentials is not None:
        if not isinstance(credentials, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in credentials.items()):
            raise ValueError("credentials must be a dict of str→str (capability name → credential-record uuid)")
    email_out: Optional[dict] = None
    if email is not None:
        if not isinstance(email, dict):
            raise ValueError("email must be a dict ({mail_domain?, routing, mx_cutover_at?})")
        routing = email.get("routing", "off")
        if routing not in EMAIL_ROUTING_STATES:
            raise ValueError(f"email.routing={routing!r} not in {EMAIL_ROUTING_STATES}")
        email_out = {"routing": routing}
        mail_domain = email.get("mail_domain")
        if mail_domain is not None:
            md = normalize_host(mail_domain)
            if not _FQDN_RE.match(md):
                raise ValueError(f"email.mail_domain {mail_domain!r} is not a syntactically valid FQDN")
            if not (md == norm or md.endswith("." + norm)):
                raise ValueError(f"email.mail_domain {md!r} is not under its apex {norm!r} "
                                 f"(the mail domain must be the apex or end in .{norm})")
            email_out["mail_domain"] = md
        if email.get("mx_cutover_at") is not None:
            email_out["mx_cutover_at"] = email["mx_cutover_at"]
    yobj: dict = {
        "ytype": HELD_DOMAIN_YTYPE,
        "ytype_label": "Held Domain",
        "name": name or norm,
        "label": label or name or norm,
        "description": description or f"{norm} ({dns_provider}, {status})",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"held_domain:{norm}")),
        "apex": norm,
        "dns_provider": dns_provider,
        "status": status,
        "graph": [],
    }
    for k, v in (("zone_id", zone_id), ("credentials", credentials),
                 ("email", email_out), ("created_at", created_at)):
        if v is not None:
            yobj[k] = v
    if offered_to_operators is not None:
        yobj["offered_to_operators"] = bool(offered_to_operators)
    return yobj


def carry_forward_offer(existing: Optional[dict], new: dict) -> dict:
    """A re-file that does not MENTION `offered_to_operators` inherits its predecessor's — and a brand-new
    record with nothing to inherit is stamped `False`, so every record ON THE BOOK states its offer even
    though a record in flight need not. Returns `new` or a copy. Pure; `file_held_domain` applies it. The
    sibling of `carry_forward_disposition`, deliberately the SAME shape rather than the `carry_forward_owner`
    shape, and the difference is worth stating.

    `carry_forward_owner` does not stamp a default, because inventing an owner is strictly worse than
    recording none — the invented value reads as a positive ownership claim. There is no such hazard here:
    the stamped value is `False`, which is a refusal, so the worst a wrong stamp can do is make a custodian
    state an offer they meant to state anyway. Stamping is what makes `is_offered_to_operators`'s
    absent-reads-false a statement about LEGACY records only, rather than a permanent reading that every new
    record silently relies on.

    WITHOUT THE CARRY the field erodes: a `zone_id` refresh, an email-routing progression, a
    released→active re-acquisition — all of them rebuild the record through the builder, and every one that
    did not think to re-state the offer would silently WITHDRAW it. An operator's `link_domain` would then
    start failing on an apex the custodian believes is offered, with no act anywhere that withdrew it.
    Withdrawal stays available and stays explicit: `offered_to_operators=False`."""
    if "offered_to_operators" in new:
        return new
    return {**new, "offered_to_operators": is_offered_to_operators(existing) if existing is not None else False}


def restate_offer(existing: Optional[dict], *, offered: bool) -> dict:
    """The apex's OWN record, re-stated with a new `offered_to_operators` and NOTHING ELSE MOVED — the pure
    half of offering an apex the custodian already holds, and of WITHDRAWING that offer. Returns a new dict
    (never mutates `existing`); raises `HeldDomainError` when there is nothing to author the offer on.

    **WHY THIS IS A COPY-AND-SET RATHER THAN A REBUILD THROUGH `build_held_domain`.** The obvious shape is
    `build_held_domain(apex, offered_to_operators=offered)`, and it is the one that loses data. A held_domain
    re-file SUPERSEDES the whole record, and the builder only writes the fields it was handed: a rebuild that
    forgot one argument would file an apex with its `zone_id` gone, its `credentials` custody pointer gone
    (the tenant Secret-Manager NAME of the CF token — the only thing on the book that says where the token
    lives), or its `email` routing progression reset to absent. `carry_forward_offer` exists precisely
    because that class of silent loss already bit the offer field itself; it carries ONE field, and there is
    no `carry_forward_zone_id`. Copying the record forward and setting one key cannot drop a field, including
    a field added to this type after this function was written — which is the property that matters, since
    the next additive bump will not come back here to be taught about itself.

    THE THREE REFUSALS, each naming a different missing thing:

      1. **No record.** An offer is an act with an AUTHOR and a record for the act to live on — the whole
         reasoning `is_offered_to_operators` gives for absent-reads-false. There is no offer-an-apex-and-hold-
         it-in-one-step here on purpose: that act exists already and is `commission_held_domain`.
      2. **Not a bool.** Refused, not coerced — the `build_held_domain` rule, for the identical reason: the
         string `"false"` is truthy in Python and would OFFER the apex while its author believed they had
         withdrawn it. Withdrawal is `offered=False` and stays explicit.
      3. **Released.** An apex the custodian has RELEASED is one they no longer claim DNS control of, so
         there is no supply to offer. `offered_apexes` already filters on `status == "active"`, which makes a
         released offer inert rather than dangerous — but inert is the wrong answer to give a custodian who
         just offered a domain: they would read a success and see no apex on offer. Re-acquire first
         (a `commission_held_domain` re-file flips it back to active), then offer."""
    if not isinstance(existing, dict) or not existing.get("apex"):
        raise HeldDomainError(
            "there is no held_domain record to state an offer on — an apex is OFFERED by re-stating the "
            f"record that says the custodian holds it, and none exists. Hold it first "
            f"(`commission_held_domain`). ({APEX_NOT_HELD})")
    if not isinstance(offered, bool):
        raise HeldDomainError(
            f"offered={offered!r} is not a bool — an apex is on offer or it is not, and a truthy non-bool "
            f"(the string 'false', 1, a non-empty list) would OFFER it. Withdrawal is offered=False.")
    if existing.get("status") != "active":
        raise HeldDomainError(
            f"apex {existing.get('apex')} is {existing.get('status')!r}, not active — a released apex is one "
            f"this custodian no longer claims DNS control of, so there is no supply to put on offer "
            f"(`offered_apexes` reads active records only). Re-acquire it first.")
    return {**existing, "offered_to_operators": offered}


def check_held_domain_change(existing: Optional[dict], new: dict, *,
                             active_mainnet_roots: Optional[set] = None) -> None:
    """THE release wall — the load-bearing invariant. Given the NEW held_domain record and the EXISTING one
    for the same apex (if any, both `build_held_domain` yObjs), RAISE `HeldDomainError` if the change violates
    the release rules; return None if it is allowed. A pure, chain-free function so it is unit-testable in
    isolation; `PrincipalBook.file_held_domain` calls it BEFORE filing (defense in depth — re-checked at the
    decision, not trusted from the build).

    The rules:
      1. **Vocab re-check.** `new`'s `status` and `dns_provider` must be in their closed vocabularies (x:enum
         is unenforced by the schema — re-checked at decision time).
      2. **Release wall.** If `new["status"] == "released"` AND `active_mainnet_roots` is provided AND
         `new["apex"]` is in it → raise: an apex with ACTIVE MAINNET mappings under it can never be released
         (mainnet URL permanence extends UPWARD to the apex). If `active_mainnet_roots` is not provided, skip
         (the caller SHOULD pass it — from the inventory's active mainnet mappings).
      3. **Everything else is allowed** — a re-file SUPERSEDES in place: zone_id/credentials/email updates, and
         a released→active re-acquisition."""
    for field, allowed in (("status", STATUSES), ("dns_provider", DNS_PROVIDERS)):
        if new.get(field) not in allowed:
            raise HeldDomainError(f"{field}={new.get(field)!r} not in {allowed}")
    # THE OFFER IS RE-TYPED AT THE DECISION, not trusted from the build. `file_held_domain` accepts ANY dict
    # (that is why the vocabularies above are re-checked here at all), and jsonschema's `"type": "boolean"`
    # is enforced only for a record that reaches strict validation with the property present — a
    # hand-assembled record carrying `offered_to_operators="no"` would read TRUTHY through
    # `is_offered_to_operators` and put the apex on offer. Same class as the x:enum re-check, one type over.
    offer = new.get("offered_to_operators")
    if offer is not None and not isinstance(offer, bool):
        raise HeldDomainError(
            f"offered_to_operators={offer!r} is not a bool — an apex is on offer or it is not, and a truthy "
            f"non-bool (the string 'false', 1, a non-empty list) would OFFER it to operators")
    if (new.get("status") == "released" and active_mainnet_roots is not None
            and new.get("apex") in active_mainnet_roots):
        raise HeldDomainError(
            f"apex {new.get('apex')} cannot be released — it has ACTIVE MAINNET mappings under it "
            f"(mainnet URL permanence extends upward to the apex)")
    # everything else — a re-file supersedes in place (zone_id/credentials/email updates,
    # released→active re-acquisition). Allowed.
