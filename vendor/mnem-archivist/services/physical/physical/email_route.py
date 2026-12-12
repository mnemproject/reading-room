"""The `email_route` yType — the BOOK-LOCAL record that maps ONE issued email address to an operator
principal. The twin of the `held_domain` / `domain_mapping` records:
the same AGENT pattern applied to ADDRESSES — a book-local type in the custodian's `/.ytypes/`, records in
their own `email_routes/` area (alongside, never inside, the infra folders).

**Inbound mail delivers into the operator's own principal book.** An address (`local@mail_domain`) issued
under a held apex maps to an operator's SS58; real inbound mail lands — sealed to that operator's enc_key —
in THEIR correspondence surface (their correspondence is the site of their mailbox). This record is the
routing fact the inbound drain resolves against. One record per address: the `uuid` is a
deterministic uuid5 of the normalized address, so re-filing the same address SUPERSEDES its record (the
tree versions it — action/status/principal updates, retired→active re-issue).

**The load-bearing invariant is THE REDIRECTION WALL** (`check_route_change`, enforced at FILE time in
`PrincipalBook.file_email_route`, re-checked there — not merely at build): re-mapping a LIVE (active)
address to a DIFFERENT principal is REFUSED. Redirecting someone's mail is never a silent one-step edit —
it is a visible two-step: `retire` the address first, THEN re-issue it to the new principal (each half is
its own auditable leaf in the append-only trail). This is the x:enum-is-unenforced discipline: the closed
vocabularies AND the redirection rule are re-checked at the decision (file) time, not trusted from the build.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID, uuid5

from .domain_mapping import _FQDN_RE, normalize_host

EMAIL_ROUTE_YTYPE = "/ytypes/email_route/"
EMAIL_ROUTE_FOLDER = "email_routes"
_UUID_NAMESPACE = UUID("e4b8d1c6-3f27-4a9d-b6e1-8c05a2f7d934")

# what happens to a message that matches the route: file it into the operator's correspondence (the v1
# behaviour), or drop it (a black-holed address). `webhook` (POST the message to an operator endpoint) is
# RESERVED for a later build — deliberately NOT in this vocab yet.
ACTIONS = ("file", "drop")
# lifecycle — a route is `active` or `retired`. Retiring keeps the record (append-only), it never
# hard-deletes; a retired address is free to be re-issued to anyone (the redirection wall only guards LIVE
# addresses).
STATUSES = ("active", "retired")
# who the route delivers to (organization build plan D2): a PERSON (`principal`, the v1 shape and the default
# when the field is absent) or a NAMESPACE inbox (`namespace`, a department's own book). Exactly one of the two
# target fields is set; a record carrying both, or neither, is refused at build AND at file time.
TARGET_KINDS = ("principal", "namespace")


class EmailRouteError(ValueError):
    """The redirection wall (or a vocab / scoping re-check) rejected a change to an email route — re-mapping
    a LIVE address to a DIFFERENT principal is refused (mail redirection is a visible two-step: retire, then
    re-issue). A `ValueError` so callers that catch the inventory's validation errors catch this too."""


def route_target_kind(route: dict) -> str:
    """The route's target kind — `principal` when the field is ABSENT (every route filed before D2), else the
    stored value. An unknown stored value raises `EmailRouteError`: a reader must never guess where mail goes."""
    kind = route.get("target_kind", "principal")
    if kind not in TARGET_KINDS:
        raise EmailRouteError(f"target_kind={kind!r} not in {TARGET_KINDS}")
    return kind


def route_target(route: dict) -> tuple:
    """`(kind, who)` — the principal's SS58 or the namespace path. What the redirection wall compares."""
    kind = route_target_kind(route)
    return (kind, route.get("principal") if kind == "principal" else route.get("namespace"))


def check_route_shape(route: dict) -> None:
    """The target fields agree with `target_kind` — re-checked at FILE time (the schema cannot express it):
    a principal route has a non-empty `principal` and no `namespace`; a namespace route has a valid namespace
    path and no `principal`. Raises `EmailRouteError`."""
    from .app_registry import validate_namespace_path
    kind = route_target_kind(route)
    principal, namespace = route.get("principal"), route.get("namespace")
    if kind == "principal":
        if not isinstance(principal, str) or not principal.strip():
            raise EmailRouteError("a principal email_route needs a non-empty principal (the operator's SS58)")
        if namespace is not None:
            raise EmailRouteError("a principal email_route must not also name a namespace")
        return
    if principal is not None:
        raise EmailRouteError("a namespace email_route must not also name a principal")
    try:
        validate_namespace_path(namespace)
    except ValueError as e:
        raise EmailRouteError(f"a namespace email_route needs a valid namespace path: {e}") from e


def normalize_address(address: str) -> str:
    """The canonical form of an email address — lowercased + trimmed, with a validated single `@`, a
    non-empty local part, and a domain that normalizes (via `normalize_host`) to a syntactically valid FQDN.
    The uuid5 identity is keyed on this, so `Pat@Mail.EXAMPLE.org ` and `pat@mail.example.org` are ONE
    route. Raises `EmailRouteError` on a malformed address.

    (`content.account.normalize_email` exists but only lowercases/trims and checks for an `@` — it does not
    enforce exactly-one-`@`, a non-empty local part, or a valid domain FQDN — so it does not fit here; this
    is the stricter address normalizer the routing identity needs.)"""
    raw = (address or "").strip().lower()
    if not raw:
        raise EmailRouteError("an email address is required")
    if raw.count("@") != 1:
        raise EmailRouteError(f"address {address!r} must contain exactly one '@'")
    local, _, domain = raw.partition("@")
    if not local:
        raise EmailRouteError(f"address {address!r} has an empty local part")
    md = normalize_host(domain)
    if not _FQDN_RE.match(md):
        raise EmailRouteError(f"address {address!r} domain {domain!r} is not a syntactically valid FQDN")
    return f"{local}@{md}"


EMAIL_ROUTE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "email_route",
    "label": "Email Route",
    "description": (
        "A mapping from ONE issued email address to an operator principal, recorded in the custodian's "
        "inventory book. address is local@mail_domain (the record's identity — deterministic uuid5 on the "
        "normalized address, one route per address). mail_domain is the domain the address lives under; "
        "root_domain is the held apex it sits under; principal is the operator's SS58 the address maps to — "
        "inbound mail delivers into THEIR principal book's correspondence, sealed to their enc_key. "
        "target_kind (1.1.0) is principal (the default when absent) or namespace, in which case namespace "
        "names the department inbox and principal is absent — exactly one target. action "
        "is file / drop (webhook reserved). status DEFAULTS active; retiring keeps the record (append-only). "
        "The REDIRECTION WALL is re-checked at FILE time: re-mapping a LIVE address to a DIFFERENT principal "
        "is refused (retire first, then re-issue — redirection is always a visible two-step). Book-local + "
        "per-custodian — no global schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "address": {"type": "string",
                        "description": "The full email address this route is for (e.g. pat@mail.example.org) "
                                       "— the record's IDENTITY (uuid5 on the normalized lowercased address, "
                                       "one route per address)."},
            "mail_domain": {"type": "string",
                            "description": "The domain the address lives under (the part after @) — the apex "
                                           "or a subdomain of the root_domain (must be root_domain or end in "
                                           ".<root_domain>)."},
            "root_domain": {"type": "string",
                            "description": "The held apex this address sits under (e.g. example.org) — a "
                                           "domain the custodian actually holds (a held_domain record)."},
            "principal": {"type": "string",
                          "description": "The operator's SS58 the address maps to. Inbound mail delivers "
                                         "into THIS principal's book correspondence, sealed to their enc_key. "
                                         "Absent on a namespace route."},
            "target_kind": {"type": "string", "x:enum": list(TARGET_KINDS),
                            "description": "Optional (1.1.0) — principal (a person, the default when absent) "
                                           "or namespace (a department inbox named by namespace)."},
            "namespace": {"type": "string",
                          "description": "Optional (1.1.0) — the namespace path (/acme/hr) whose own book "
                                         "holds this inbox; set only when target_kind is namespace."},
            "action": {"type": "string", "x:enum": list(ACTIONS),
                       "description": "What happens to a matching message: file (into the operator's "
                                      "correspondence) / drop (black-hole). webhook is reserved for a later "
                                      "build."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "active / retired. Retiring keeps the record (append-only — never "
                                      "hard-deleted); a LIVE address cannot be re-mapped to a different "
                                      "principal without being retired first (the redirection wall)."},
            "issued_via": {"type": "string",
                           "description": "Optional — the uuid of the request that issued this route (an "
                                          "issue_email_address request), for provenance."},
            "created_at": {"type": "string",
                           "description": "Optional — ISO date/datetime the record was authored."},
        },
        # `principal` left `required` at 1.1.0 (a namespace route has none); check_route_shape enforces ONE target
        "required": ["address", "mail_domain", "root_domain", "action", "status"],
    },
}


def build_email_route(address: str, principal: Optional[str] = None, *, root_domain: str,
                      action: str = "file", status: str = "active", target_kind: str = "principal",
                      namespace: Optional[str] = None, issued_via: Optional[str] = None,
                      created_at: Optional[str] = None, name: Optional[str] = None,
                      label: Optional[str] = None, description: Optional[str] = None) -> dict:
    """A schema-valid `email_route` yObj. Closed vocabularies (action / status) are checked HERE at build
    time and RE-checked by the strict gate + the redirection wall at filing. The `address` is normalized
    (single `@`, valid domain FQDN — `normalize_address`), its `mail_domain` DERIVED from the domain part,
    and required to be the `root_domain` or a subdomain of it (`mail_domain == root` or ends in `.<root>`) —
    `EmailRouteError` otherwise. `principal` must be a non-empty string (the operator's SS58). `uuid` is a
    deterministic uuid5 of the normalized address, so re-filing the same address supersedes its record (one
    route per address, versioned by the tree).

    `target_kind="namespace"` (D2) routes the address to a department inbox: pass `namespace` (a namespace
    path) and NO principal. A principal route's record is byte-for-byte the pre-D2 shape (no `target_kind`,
    no `namespace` keys), so every existing route stays valid and behaves as before."""
    for field, value, allowed in (("action", action, ACTIONS), ("status", status, STATUSES),
                                  ("target_kind", target_kind, TARGET_KINDS)):
        if value not in allowed:
            raise EmailRouteError(f"{field}={value!r} not in {allowed}")
    if target_kind == "principal":
        if not isinstance(principal, str) or not principal.strip():
            raise EmailRouteError("an email_route needs a non-empty principal (the operator's SS58)")
        if namespace is not None:
            raise EmailRouteError("a principal email_route must not also name a namespace")
    elif principal is not None:
        raise EmailRouteError("a namespace email_route must not also name a principal")
    norm_addr = normalize_address(address)
    mail_domain = norm_addr.partition("@")[2]
    root = normalize_host(root_domain)
    if not root:
        raise EmailRouteError("an email_route needs its root_domain (the held apex it sits under)")
    if not (mail_domain == root or mail_domain.endswith("." + root)):
        raise EmailRouteError(f"mail_domain {mail_domain!r} is not under its root_domain {root!r} "
                              f"(the mail domain must be the apex or end in .{root})")
    yobj: dict = {
        "ytype": EMAIL_ROUTE_YTYPE,
        "ytype_label": "Email Route",
        "name": name or norm_addr,
        "label": label or name or norm_addr,
        "description": description or f"{norm_addr} → {principal or namespace} ({action}, {status})",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"email_route:{norm_addr}")),
        "address": norm_addr,
        "mail_domain": mail_domain,
        "root_domain": root,
        "action": action,
        "status": status,
        "graph": [],
    }
    if target_kind == "principal":
        yobj["principal"] = principal.strip()
    else:
        yobj["target_kind"] = "namespace"
        yobj["namespace"] = namespace
    check_route_shape(yobj)
    for k, v in (("issued_via", issued_via), ("created_at", created_at)):
        if v is not None:
            yobj[k] = v
    return yobj


def check_route_change(existing: Optional[dict], new: dict, *,
                       held_domains: Optional[set] = None) -> None:
    """THE redirection wall — the load-bearing invariant. Given the NEW email_route record and the EXISTING
    one for the same address (if any, both `build_email_route` yObjs), RAISE `EmailRouteError` if the change
    violates the routing rules; return None if it is allowed. A pure, chain-free function so it is
    unit-testable in isolation; `PrincipalBook.file_email_route` calls it BEFORE filing (defense in depth —
    re-checked at the decision, not trusted from the build).

    The rules:
      1. **Vocab re-check.** `new`'s `action` and `status` must be in their closed vocabularies (x:enum is
         unenforced by the schema — re-checked at decision time).
      2. **Custodian-root scoping.** If `held_domains` is provided, `new["root_domain"]` must be one the
         custodian actually holds — else raise. If not provided, skip (the caller SHOULD pass it — from the
         inventory's held_domain registry / `held_domains()`).
      3. **The redirection wall.** If `existing` is not None AND `existing["status"] == "active"` AND
         `new["principal"] != existing["principal"]` → raise: re-mapping a LIVE address to a DIFFERENT
         principal is a visible two-step (retire first, then re-issue) — mail redirection is never silent.
      4. **Everything else is allowed** — a re-file SUPERSEDES in place: retire, re-activate to the SAME
         principal, re-issue a RETIRED address to anyone, and action/metadata updates."""
    for field, allowed in (("action", ACTIONS), ("status", STATUSES)):
        if new.get(field) not in allowed:
            raise EmailRouteError(f"{field}={new.get(field)!r} not in {allowed}")
    check_route_shape(new)                         # target_kind vocab + exactly one target (D2)
    if held_domains is not None and new.get("root_domain") not in held_domains:
        raise EmailRouteError(
            f"root_domain {new.get('root_domain')!r} is not a domain the custodian holds "
            f"({sorted(held_domains)}) — an email route must sit under a held apex")
    if (existing is not None and existing.get("status") == "active"
            and route_target(new) != route_target(existing)):
        # the target is (kind, who): a principal↔namespace switch is a redirect too
        raise EmailRouteError(
            f"address {new.get('address')} is LIVE and mapped to {route_target(existing)[1]} — re-mapping "
            f"it to {route_target(new)[1]} requires retiring it FIRST (mail redirection is a visible "
            f"two-step: retire, then re-issue)")
    # everything else — a re-file supersedes in place (retire, re-activate to the same principal, re-issue a
    # retired address to anyone, action/metadata updates). Allowed.


def fulfil_issue_email_address(inventory, request: dict, *, signer, committed_at: str,
                               principal: Optional[str] = None, request_book=None) -> dict:
    """Fulfil ONE approved `issue_email_address` request: resolve the held apex, file an `email_route`
    mapping the requested address to a principal, and advance the request to `done` with the issued address
    in its `result`. Returns the route yObj. (The request loop's existing delivery carries the confirmation —
    the issued address in `result` — to the operator.)

    Every input is RE-CHECKED here at the decision (never trusted from the request author): the request's
    `kind` must be `issue_email_address`, and the address is `local_part@mail_domain` from
    `request["params"]`. `principal` defaults to the request's `requester` (the address maps to the
    REQUESTER's principal — inbound mail delivers into THEIR correspondence).

    **THE RECORD HAS ONE AUTHOR, AND IT IS `commission.commission_email_route`.** This fulfilment used to
    resolve the held apex, build the route and file it itself, alongside `commission_email_route` doing the
    same three things for the custodian-DIRECT path (`ops/issue-email.py issue`) — two authors of one
    record, whose only acknowledgement of each other was a comment on the commission side saying it used
    "the same resolution `fulfil_issue_email_address` uses". They had already diverged, in the direction
    that shows why this matters: the direct path DEFINES the book-local `email_route` yType on first use and
    this one did not, so the first governed issuance into a custodian book that had never issued an address
    by hand failed at the strict resolver — the governed path was reachable only after the ungoverned one
    had been run at least once. Delegating leaves this function with what only a fulfilment can decide (is
    this the right kind of request, whose principal, which request settles) and nothing about the record.

    The apex resolution, the build and the file are therefore `commission_email_route`'s: it finds the
    ACTIVE `held_domain` record whose `email.mail_domain` equals the request's `mail_domain` and raises when
    none does (the mail_domain is not email-enabled on any held apex), and files through `file_email_route`,
    whose `held_domains` defaults to the book's own registry so `check_route_change`'s custodian-root
    scoping applies either way.

    `request_book` is WHERE THE LEAF IS, and it defaults to `inventory` because in a single-book custodian
    deployment they are the same book. They are not the same book in a real one: the `email_route` and
    `held_domain` records live in the custodian's ch1 inventory book, and the request leaf lives in a ch2/ch4
    REQUEST book at different coordinates. Without this seam a caller had to choose which of the two to pass
    — and either choice is silently wrong in one half (an inventory book has no such leaf to settle; a
    request book has no held apexes, so every issuance refuses as "not email-enabled"). The
    `issue_email_address` custodian tool passes both."""
    from .commission import commission_email_route
    from .requests import canonical_kind

    if canonical_kind(request.get("kind") or "") != "issue_email_address":
        raise EmailRouteError(f"not an issue_email_address request: kind={request.get('kind')!r}")
    params = dict(request.get("params") or {})
    local_part = params.get("local_part") or ""
    mail_domain = normalize_host(params.get("mail_domain") or "")
    if not local_part or not mail_domain:
        raise EmailRouteError("issue_email_address needs params.local_part + params.mail_domain")
    address = f"{local_part}@{mail_domain}"

    route = commission_email_route(inventory, address=address,
                                   principal=principal or request.get("requester"),
                                   signer=signer, committed_at=committed_at,
                                   action="file", status="active",
                                   issued_via=request.get("uuid"), created_at=committed_at)
    from .inventory import RequestChangedConcurrently
    try:
        (request_book if request_book is not None else inventory).update_request_status(
            request["uuid"], "done", created_at=request["created_at"], signer=signer,
            committed_at=committed_at, result={"address": route["address"]}, expect_status=request.get("status"))
    except RequestChangedConcurrently as exc:
        # THE ROUTE IS FILED: say so. The leaf keeps the decision that landed meanwhile; the caller reports it.
        return {**route, "leaf_unsettled": f"the route was filed but the leaf was decided meanwhile ({exc})"}
    return route
