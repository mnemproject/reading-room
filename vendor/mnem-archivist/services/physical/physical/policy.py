"""The `decision_policy` yType — the operator's standing consent rules, the request loop's ALLOW-list.

The request loop's prime directive is that a fulfillment extrinsic is an explicit operator decision — never
auto-signed. A `decision_policy` is that decision made IN ADVANCE: a versioned, revocable rule ("always allow
<principal> to <kind>, within <leash>") filed in the operator's OWN principal book under a `policy/` area
(consent is operator-local law — never subnet-shared, unlike the request book's directory). The loop consults
the rules on every pending request: a match → fulfil citing the rule (or auto-reject, if the rule says so); a
miss → prompt the human (allow once / always allow / reject / always reject), where "always" writes a rule.

Every standing rule is LEASHED — `max_uses` / `max_cumulative_amount` / `valid_until` bound what a rule can
authorize before the human is back in the loop (a standing approval with a budget is an allowlist entry, not
a blank check). Consumption is recorded by re-filing the SAME leaf with advanced `uses`/`cumulative_amount`
counters — the version trail is the consumption audit log. Some kinds are NON-DELEGABLE: blast-radius-
asymmetric acts stay always-prompt regardless of preferences. A few are non-delegable only on ONE PARAMS
axis (`NON_DELEGABLE_PARAMS`) — `deploy_service` is delegable-but-leashed on Cloud Run and always-prompt on
App Engine, because only the latter is irreversible; `is_non_delegable` is the single predicate for both.

Book-local, like `request`: `PrincipalBook.define_policy_type` files this into the principal book's
`/.ytypes/`; `file_policy` / `list_policies` / `revoke_policy` write + walk + revoke the rules at
`policy/<aa>/<bb>/<uuid>.yobj` (sharded by the rule's own uuid — stable, not date-keyed: a rule is a standing
object, not an event). `match_policy` / `consume_policy` are PURE — the loop owns the I/O around them.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

from .requests import REQUEST_KINDS, canonical_kind

POLICY_YTYPE = "/ytypes/decision_policy/"
_POLICY_UUID_NAMESPACE = UUID("c9d0e1f2-3b4c-4d5e-9f6a-7b8c9d0e1f23")

POLICY_EFFECTS = ("allow", "reject")
POLICY_STATUSES = ("active", "revoked")

# Kinds that NEVER match a rule — always prompt, whatever the operator's standing preferences say (the Claude
# Code analogy: some acts are blast-radius-asymmetric, so pre-approval is not a preference the tool honors).
# `revoke_address` / `add_validator` / `decommission` mutate who-can-act at the subnet/chain level;
# `decommissioned` is a completion REPORT (a tally the governor's gate counts), not a fulfilment — there is
# nothing to pre-approve. `reset_book` clears a whole book's content (its own SKILL.md says to treat it with
# the gravity of revoke_address / decommission) — a standing allow-rule must never be able to auto-sign a
# book-content wipe with no human seal, so it stays always-prompt too. `retire_domain` tears down DNS
# (deletes a CNAME + retires the host mapping) — a destructive, blast-radius-asymmetric act in the same class,
# so no standing allow-rule can ever auto-sign an unmap (today it also falls out of the auto-approver's
# SUPPORTED_KINDS, but the wall must not rest on that single omission — a future executor is one line away).
#
# `connect_book` GRANTS ACCESS — it seats an address on another book's channel as a listener (read) and/or
# actant (read+write). A kind that grants access must never be auto-fulfillable: the blast radius is another
# principal's private content, the grant is effectively PERMANENT (deletion is not revocation — un-seating
# does not un-read what was already read, and the content key is already in the grantee's hands, so a real
# revocation needs a KEY ROTATION), and nothing about it is recoverable by spending a little more money the
# way `resume_service` is. It is therefore listed HERE, EXPLICITLY, and not merely left off the auto-approver's
# `SUPPORTED_KINDS`: an omission from a dispatch table is one line away from being closed by a future
# executor, and that line would silently convert a standing allow-rule into an automatic access grant. The
# membership in this tuple is the wall; the dispatch-table omission is a second, weaker line of defence.
#
# `discover` is here for a DIFFERENT reason than everything above it, and the difference is worth stating
# because the usual test fails: discovery is not destructive, not blast-radius-asymmetric, and grants
# nothing — it answers a question ABOUT coordinates (which projects exist; which books sit under one of
# them). By the resume_service reasoning below it would be delegable.
#
# It is walled off because a standing rule over it would be MEANINGLESS, and a meaningless rule is a
# dangerous one. `discover` has no fixed extrinsic: fulfilment is the custodian human reading their own
# inventory and HAND-PICKING the subset to share ("custodian curation" —
# curation is the entire point of the kind; the alternative design, a raw directory dump the operator reads
# for themselves, was rejected precisely because it bypasses the human). A decision_policy rule can express
# WHO and HOW MUCH — principal, book scope, max_amount, a leash. It cannot express WHICH SUBSET to share.
# So an "always answer discover" rule could only mean one of two things: auto-answer with EVERYTHING (the
# dump the design refused — an operator learning of every project and book the custodian holds, which is an
# information disclosure the human never sanctioned), or auto-answer with nothing (a rule that fulfils by
# doing the opposite of what it promised). Neither is a thing an operator can meaningfully consent to in
# advance, and the consent machinery should not offer a checkbox whose meaning it cannot state.
#
# Listing it HERE rather than relying on its absence from the auto-approver's supported kinds follows the
# `connect_book` rule above: an omission from a dispatch table is one line away from being closed. It also
# does real work beyond the wall — `NON_DELEGABLE_KINDS` is what subtracts a kind from `decision_policy`'s
# `kind` x:enum, so this keeps `discover` out of the rule-authoring UI entirely instead of offering the
# operator a rule that could never be honoured as written.
#
# `pull_request` is the `discover` case again — a rule over it would be MEANINGLESS — plus a live footgun
# that made listing it urgent rather than tidy. A pull_request asks a merger to advance a code book's `main`
# to a proposed commit. A decision_policy rule can express WHO and HOW MUCH:
# principal, book scope, max_amount, a leash. It cannot express the only thing a merge decision actually
# turns on — IS THIS DIFF RIGHT. So "always allow pull_request from <principal>" can only mean "merge
# whatever they propose, sight unseen", which is not consent to an act, it is consent to an unbounded
# sequence of future acts whose content does not exist yet. The leash cannot help: `max_uses` bounds how
# many merges fire, not what any of them contains.
#
# THE FOOTGUN, and why absence from `SUPPORTED_KINDS` was not enough. `pull_request` was in `REQUEST_KINDS`
# and in NEITHER wall, so it sat in the derived `kind` x:enum and `build_policy` authored a rule for it
# happily — while the auto-approver's executor cannot execute the kind at all. The rule validated, filed,
# and then silently never fired. That is precisely the state `_refuse_non_delegable_scope` exists to
# prevent ("a rule the operator believes is live but that can never fire is worse than an error"), and it
# is the worst of the three possible answers: an honest refusal teaches, an honest auto-merge is at least
# what it says, and silence teaches nothing while reading as success. The `connect_book` note above says a
# dispatch-table omission is one line away from being closed; here the omission was not even load-bearing,
# because the gap was on the AUTHORING side, which no executor guards.
#
# This is a wall against a STANDING rule, not against auto-merge as such. The design's answer to
# "auto-merge on green", mirroring a build loop's standing authorization, is a TWO-KEY act: a leashed
# operator rule AND a reviewer's green verdict pinned to the exact `to_commit_kuri` being merged (a review
# authorizes one tip, never a moving branch). Neither key alone opens it. That needs the second key to
# exist as a record and be checked at merge time; until it does, the honest state is always-prompt. When it
# lands, the mechanism belongs in `NON_DELEGABLE_PARAMS` or its own two-key predicate — NOT as a quiet
# deletion from this tuple, which would restore exactly the silent-rule state this entry closes.
#
# NOT here on purpose: `resume_service` (and its inverse `stop_service`) spend cloud money but are neither
# destructive nor blast-radius-asymmetric — bringing a suspended service back is recoverable, and COST is
# exactly what the leash (max_uses / max_cumulative_amount) is designed to bound. Their delegable peers
# `run_service` / `commission` also spend money and stay delegable-but-leashed; walling resume_service off
# would break the stop/resume symmetry for no blast-radius reason. So it stays delegable, leash-gated.
# The ONE wildcard principal (docs/intake-restore-lane-plan.md D4): a `restore` rule may cover "any address the
# chain seats" instead of naming one, because a restore can come from any seated operator and its answer opens
# only for the enc key on record. The processor adds this token to a requester's ids ONLY for a `restore`
# request and ONLY when the chain gives the requester a principal channel — never from anything the request
# says. Any other kind naming it is refused at authoring (`build_policy`) and never matches (`match_policy`).
SEATED_PRINCIPAL = "seated"
# `top_up` (the automated top-up lane) joins it: a top-up is only ever for the requester's own address
# (`physical.requests._validate_top_up`), it funds TO a level the rule caps (so a duplicate pays nothing), and its
# per-period / cool-down / budget limits are enforced at fulfilment from the custodian's own payment ledger
# (`physical.top_up`, `autoapprover.top_up_ledger`), never from the request book a machine can write. One rule then covers every seated machine without naming each one.
SEATED_PRINCIPAL_KINDS = ("restore", "top_up")

# `create_namespace` (NS1a, plan D3): a namespace is where authority inherits from under runtime 108, so the
# custodian approves every one; no standing rule may. Like `discover`, it joins REQUEST_KINDS and this tuple
# together, so `decision_policy`'s derived x:enum is unchanged and that doc stays at its version.
# `archive_project` / `activate_project` (C1, docs/organization-build-plan.md O10): they change a project's status
# and so its visibility (no seat changes, 2026-12-07) — a project vanishing from view is the custodian's
# call, so a human approves each one.
# NON-DELEGABLE FOR NOW: plan A4 (namespace admin roles) is where a namespace's own admins may decide them; until
# then the custodian approves by hand. Both join REQUEST_KINDS and this tuple together, so `decision_policy`'s
# derived x:enum is unchanged.
NON_DELEGABLE_KINDS = ("revoke_address", "add_validator", "decommission", "decommissioned", "reset_book",
                       "retire_domain", "connect_book", "discover", "pull_request", "connect_drive",
                       "update_whoami", "remove_address", "create_namespace",
                       "archive_project", "activate_project",
                       # archive / activate (O17 R3): a book or a namespace leaving or returning to view is the
                       # custodian's call, as C1's project kinds were. In both tuples, so decision_policy's x:enum
                       # is unchanged.
                       "archive", "activate",
                       # register_machine (organization build plan B1): ALWAYS prompts for now. Plan O6 lets the
                       # person's own signature (the root, or one of their active machines) suffice once the toolbox
                       # fulfilment checks `content.directory_machine.may_register_machine`; until then a human
                       # approves every machine. In both tuples, so decision_policy's x:enum is unchanged.
                       # add_machine_address (M1, O16): the same footing — a new key on a person's machine.
                       "register_machine", "add_machine_address",
                       # organization plan D3: releasing a held message into a person's inbox. No STANDING rule may
                       # approve it; the one auto path is the autoapprover's hard-coded narrow rule (the recipient's
                       # own policy says auto_deliver and names the authenticated sender on allow), which reads the
                       # recipient's policy, not a decision_policy. Out of decision_policy's x:enum (unchanged).
                       "deliver_message",
                       # request_keys (O17 K1, decided 2026-12-08): a seated address asks for a book's key. No STANDING
                       # rule may approve it; the one auto path is the autoapprover's hard-coded narrow rule, which
                       # reads the chain (seat, active identity, seal), not a decision_policy. In both tuples, so
                       # decision_policy's x:enum is unchanged.
                       "request_keys",
                       # the machine-invite kinds (Actants PR C, docs/actants-and-invites-design.md §5, §7): an invite
                       # for one more machine of the asker's own person, its confirmation, its revoke. No STANDING rule
                       # may approve them; the one auto path is the autoapprover's narrow rule, behind
                       # AUTOAPPROVER_MACHINE_INVITES (OFF by default). In both tuples, so decision_policy's x:enum is
                       # unchanged.
                       "invite_machine", "invite_actant", "confirm_machine", "revoke_machine_invite",
                       # decline_machine_deposit (mnem-core request 1.24.0, VA8): an active address of the invite's
                       # person says ONE deposit through it is not theirs. It only narrows, but no STANDING rule may
                       # approve it. mnem-core's REQUEST_KINDS is imported here, so a pin move that left it out of
                       # this tuple would put it in decision_policy's x:enum (delegable): it is in both tuples.
                       "decline_machine_deposit",
                       # invite_address (request 1.26.0): an invite for another person's address. A human custodian approves
                       # every one, always: no standing rule, and no narrow rule in the autoapprover either.
                       "invite_address",
                       # design_namespaces (contract v1, 2026-12-22): one request that makes, moves, seats and retires
                       # many namespaces and books. A seat on a namespace governs everything below it, so the custodian
                       # approves every one, with the whole plan in front of them. In mnem-core's REQUEST_KINDS
                       # since 0.26.0 (request 1.25.0), so it must stay in this tuple.
                       "design_namespaces")

# The PARAMS-level wall. `NON_DELEGABLE_KINDS` gates by
# `kind` alone, which is the right grain for acts that are asymmetric however they are parameterized. But
# `deploy_service`/`expose_service` are asymmetric ONLY on one axis: `platform="app_engine"`.
#
# Why that axis and not the kind: the reason `run_service`/`commission` "stay delegable-but-leashed" (see the
# note above) is that a Cloud Run service is recoverable and its cost is bounded by the leash — it scales to
# zero, and deleting it puts the project back. Neither holds for App Engine. `gcloud app create --region` is
# IRREVERSIBLE: a GCP project creates its App Engine app exactly once, in one region, forever, and the app
# cannot afterwards be deleted or moved. And App-Engine-Flex holds >=1 VM continuously, an ongoing burn the
# per-request leash does not bound the way scale-to-zero does. So an App-Engine-platform deploy is
# blast-radius-asymmetric in exactly the sense NON_DELEGABLE_KINDS exists for, while the Cloud Run path it
# shares a kind with is not — hence a params-level wall rather than a new entry in the tuple above.
#
# Kept as data (kind → param → the refused values) rather than an `if` so the wall is enumerable: the loop's
# prompt text, the decision_policy type's description, and the tests all read the same table.
#
# `link_domain` is the second kind that is asymmetric on ONE axis, and it lands here rather than in the tuple
# above for the same reason `deploy_service` does. Binding a free host to a deployment the operator already
# runs deploys nothing, spends nothing, and is undone by a `retire_domain` — it is recoverable in exactly the
# sense `resume_service` is, and its one real hazard (taking a host that is somebody else's) is refused by
# the occupancy gate at fulfilment for everyone, standing rule or not. So the KIND is delegable.
#
# `tier="mainnet"` is not. A mainnet binding FREEZES (host → resource_id) permanently: it can never be
# re-mapped, retired, or demoted by anyone, its owner and the custodian included (`custodian_override` skips
# the occupancy gate and explicitly not the freeze). That is irreversible in precisely the sense
# `gcloud app create --region` is, and a leash cannot bound a permanent act — `max_uses` limits how many
# times a rule fires, not how long its consequences last. A standing "always allow link_domain" would
# otherwise let one auto-fulfilment permanently consume a name out of the custodian's supply with no human
# ever seeing it, and there is no undo anywhere in the system.
#
# AND `expose_service` CARRIES BOTH WALLS, because it is both acts. It is `deploy_service` plus a binding
# (the graduated `publish_application`), so it is asymmetric on the platform axis for the App Engine
# reason AND on the tier axis for the freeze reason — the paragraph above is about the binding, not about
# which kind files it. It had only the platform wall: `tier` rides its OPEN param set, so
# `is_non_delegable` answered False for `expose_service` + `tier="mainnet"` and a standing rule could have
# auto-fulfilled one. Inert only because `fulfil_publish_application` hard-codes `tier="testnet"` today —
# the day it reads `params.get("tier")` like its `link_domain` sibling does, the wall would have been
# missing and nothing here would have said so. A wall that exists once per kind is a wall that is missing
# on the next kind; this is the same lesson one layer up from where it was last learned.
NON_DELEGABLE_PARAMS: dict[str, dict[str, tuple[str, ...]]] = {
    "deploy_service": {"platform": ("app_engine",)},
    "expose_service": {"platform": ("app_engine",), "tier": ("mainnet",)},
    "link_domain": {"tier": ("mainnet",)},
    # `create_book` with `drive: true` also seats the tenant's drive on the new book — the act `connect_drive`
    # is, which is non-delegable; carrying it inside a delegable kind must not carry it past the wall.
    "create_book": {"drive": (True,)},
}


#: The project-identifying params of a `create_book`. Any one of them names the project the book belongs to.
_CREATE_BOOK_PROJECT_PARAMS = ("project_id", "project_uuid", "app_id", "app_uuid")


def is_projectless_namespace_book(request: dict) -> bool:
    """Q-A3 (decided 2026-12-05), the wall in ONE place: a `create_book` that asks for a book IN a namespace and
    names NO project. Until roles live on namespaces (N3) only the custodian approves such a book, by hand —
    no standing rule may cover it, whoever authored the rule. `is_non_delegable` folds this in, so
    `match_policy`, the auto-approver's `decide` and any later consumer of standing rules (the custodian
    session's, NS3) all see the same wall. PURE."""
    if canonical_kind(request.get("kind") or "") != "create_book":
        return False
    params = request.get("params") or {}
    if not isinstance(params, dict) or params.get("namespace") is None:
        return False
    return not any(params.get(k) for k in _CREATE_BOOK_PROJECT_PARAMS)


def namespace_is_projects_own(namespace_channel: Any, project: Any) -> bool:
    """The autoapprover's namespace rule (decided 2026-12-05): may a STANDING rule place a book of `project` in
    the namespace at `namespace_channel`? Besides an actant seat on the namespace channel (`placement_refusal`,
    O17 R1), the only standing a requester has in a namespace is membership of a project that lives there — so:
    only when the namespace IS the project's own. That is the project record's `namespace_channel`, which covers
    both shapes: a project filed under a namespace (NS2a), and a project N2 migrated into a namespace of its own
    (`build_project`'s `namespace_channel` is then the namespace the project became). A project with no
    `namespace_channel` yet (pre-NS5) owns no namespace, so it is False for any. PURE. The caller still runs the
    membership gate; this is the namespace half. It goes with projects (O17 R4)."""
    if namespace_channel is None or isinstance(namespace_channel, bool) or not isinstance(project, dict):
        return False
    own = project.get("namespace_channel")
    if own is None or isinstance(own, bool):
        return False
    try:
        return int(own) == int(namespace_channel)
    except (TypeError, ValueError):
        return False


# ---- A3: placement by CHAIN SEAT (organization build plan §4 A3, reworked by O17 R1) ------------------------------
#
# A standing rule (the autoapprover) places a book in a namespace only when the requester is an ACTANT of that
# namespace's OWN channel, read from the chain (O17: "keep only what is real - actant - read/write into books and
# listener - read into books"; a namespace's admins are the actants of its channel). A LISTENER is routed; an
# AGENT is never placed by this rule (Q2: an agent is never an actant of a namespace channel); a chain read that
# could not be made is routed. Every helper here FAILS CLOSED: an input it cannot read is a refusal (or, for the
# holder kind, the capped "agent" answer), never a pass. D13's project predicate survives as the project bridge
# (`placement_refusal`) until projects go (O17 R4): for a PERSON only, and until then it also admits a
# project-member person who is only a listener of the namespace, or holds no seat there.

#: The directory's record types this module reads (`content.directory_machine`, `content.directory_actant`),
#: kept as literals so this module does not import the content package at load.
_DIR_AGENT_YTYPE = "/ytypes/agent_identity/"
_DIR_MACHINE_YTYPE = "/ytypes/machine/"
_DIR_ACTANT_YTYPE = "/ytypes/actant/"
_DIR_ADDRESS_YTYPE = "/ytypes/address/"


def requester_holder_kind(directory_records: Any, requester: Any) -> str:
    """"person" or "agent" for `requester`, from the directory's records (`content.directory_machine.
    directory_records(book, addresses=[requester])`), INJECTED. FAIL-CLOSED: the answer is "person" ONLY when the
    directory positively lists the address as a person's — a 1.x actant leaf naming it, a 2.0 address entry naming
    its person, the `person` of a machine/agent record, or an ACTIVE machine of a person — and NO agent_identity
    record (of any status: an address that was ever an agent's stays one) claims it, and no machine lists it only as
    retired. THIS IS WHO, NOT WHETHER THEY ARE ACTIVE: a 2.0 entry carries no `status` (the person's identity
    document does), so a revoked person is still "person" here, and a caller MUST also check the standing
    (`custodian_toolbox.placement.read_requester_directory` reads both). Everything else is "agent": no
    directory (`None`), records that are not a list, an address nothing lists, an ambiguous one, a retired
    machine, or a comparison that cannot be made. "agent" is the capped answer — an agent is never placed by the
    actant rule (`actant_placement_refusal`; plan Q2). PURE."""
    if not isinstance(requester, str) or not requester or not isinstance(directory_records, (list, tuple)):
        return "agent"
    try:
        from content.directory_machine import address_key  # noqa: PLC0415 — compare by public key, lazily
        want = address_key(requester)
    except Exception:  # noqa: BLE001 — no way to compare addresses: nothing can be positively a person
        return "agent"

    def same(a: Any) -> bool:
        try:
            return isinstance(a, str) and bool(a) and address_key(a) == want
        except Exception:  # noqa: BLE001
            return False

    person = agent = live = retired = False
    for r in directory_records:
        if not isinstance(r, dict):
            continue
        y = r.get("ytype")
        if y == _DIR_AGENT_YTYPE:
            if same(r.get("address")):
                agent = True
            if same(r.get("person")):
                person = True
        elif y == _DIR_MACHINE_YTYPE:
            try:
                from content.directory_machine import machine_addresses_of  # noqa: PLC0415
                if r.get("status") == "active" and any(same(a) for a in machine_addresses_of(r, active_only=True)):
                    person = live = True
                elif any(same(a) for a in machine_addresses_of(r)):
                    retired = True
            except Exception:  # noqa: BLE001 — unread is never "a person"
                pass
            if same(r.get("person")):
                person = True
        elif y == _DIR_ACTANT_YTYPE:
            others = r.get("addresses") if isinstance(r.get("addresses"), list) else []
            if any(same(a) for a in [r.get("address"), *others]):
                person = True
        elif y == _DIR_ADDRESS_YTYPE:
            if same(r.get("address")) and (r.get("status") == "active" if "status" in r else
                                           bool(r.get("person") or r.get("actant"))):
                person = True
    return "person" if person and not agent and (live or not retired) else "agent"


def agent_directory_standing(directory_records: Any, address: Any, person_standing: Any) -> str:
    """An AGENT's standing in the directory, from B1's records (`content.directory_machine`): "active" ONLY when
    exactly one agent_identity record claims `address`, that record is `active`, the machine it sits on is listed
    exactly once and `active`, and its person's own standing (`person_standing(person)`, the 2.0 directory's
    answer, `restore.read_directory_status`) is "active" or None (a directory with no per-address status).
    Otherwise the reason it is not: "absent" (no record: a service identity such as a hand seat lands here),
    "listed more than once", "retired", "on a machine the directory does not list", "on a retired machine", or
    "the agent of a person who is <status>". `person_standing` raising propagates (the caller routes). PURE but for
    the injected lookup."""
    if not isinstance(directory_records, (list, tuple)) or not isinstance(address, str) or not address:
        return "absent"
    from content.directory_machine import address_key  # noqa: PLC0415
    want = address_key(address)

    def same(a: Any) -> bool:
        try:
            return isinstance(a, str) and bool(a) and address_key(a) == want
        except Exception:  # noqa: BLE001
            return False

    mine = [r for r in directory_records if isinstance(r, dict) and r.get("ytype") == _DIR_AGENT_YTYPE
            and same(r.get("address"))]
    if not mine:
        return "absent"
    if len(mine) > 1:
        return "listed more than once"
    agent = mine[0]
    if agent.get("status") != "active":
        return "retired" if agent.get("status") == "retired" else f"an agent whose record is {agent.get('status')!r}"
    person, machine = agent.get("person"), agent.get("machine")
    machines = [r for r in directory_records if isinstance(r, dict) and r.get("ytype") == _DIR_MACHINE_YTYPE
               and r.get("person") == person and r.get("machine") == machine]
    if len(machines) != 1:
        return "on a machine the directory does not list"
    if machines[0].get("status") != "active":
        return "on a retired machine"
    if not isinstance(person, str) or not person:
        return "the agent of no person"
    st = person_standing(person)
    if st is not None and st != "active":
        return f"the agent of a person who is {st}"
    return "active"


def is_listed_agent(directory_records: Any, address: Any) -> bool:
    """True when an agent_identity record (of any status) in `directory_records` claims `address`, compared by
    public key. Unlike `requester_holder_kind`, whose "agent" is also the fail-closed answer for an address nothing
    lists, this is True only for an address the directory POSITIVELY lists as an agent's — the addresses a
    supervision ceiling applies to. PURE; anything unreadable is False."""
    if not isinstance(directory_records, (list, tuple)) or not isinstance(address, str) or not address:
        return False
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        want = address_key(address)
    except Exception:  # noqa: BLE001
        return False
    def claims(r: Any) -> bool:
        try:
            return isinstance(r.get("address"), str) and address_key(r["address"]) == want
        except Exception:  # noqa: BLE001 — an address that cannot be compared claims nothing
            return False

    return any(isinstance(r, dict) and r.get("ytype") == _DIR_AGENT_YTYPE and claims(r) for r in directory_records)


def directory_names(directory_records: Any, address: Any) -> bool:
    """True when ANY record in `directory_records` names `address`, whatever its status: an address entry, a 1.x
    actant leaf, a machine (active or retired, its addresses or its person) or an agent (its address or its person).
    Compared by public key. For telling "the directory says nothing of it" from "it is there, but not as someone
    active". PURE."""
    from content.directory_machine import address_key, machine_addresses_of  # noqa: PLC0415
    want = address_key(address)
    for r in directory_records or ():
        if not isinstance(r, dict):
            continue
        others = r.get("addresses") if r.get("ytype") == _DIR_ACTANT_YTYPE else None
        named = [r.get("address"), r.get("person"), *(others if isinstance(others, list) else []),
                 *(machine_addresses_of(r) if r.get("ytype") == _DIR_MACHINE_YTYPE else [])]
        if any(isinstance(a, str) and address_key(a) == want for a in named):
            return True
    return False


class ChainUnreadable(Exception):
    """A chain read the placement needs could not be made. `actant_placement_refusal` routes on it."""


def actant_placement_refusal(namespace_channel: Any, requester: Any, *, holder_kind: Any,
                             actants: Any) -> Optional[str]:
    """None ONLY when `requester` is an ACTANT of the namespace channel `namespace_channel` — `actants` is that
    channel's actant set as read from the chain (`mnembook.channel_actants`) — AND the directory positively says the
    requester is a person (`holder_kind == "person"`). Otherwise the reason it is routed.
      * an AGENT (or a requester whose kind could not be established, which is the capped "agent") is never placed
        by this rule: an agent is never an actant of a namespace channel (plan Q2);
      * `actants` not a list/tuple/set — including a `ChainUnreadable` (or any exception) handed in for a read that
        failed — is a refusal: never allow on a failed read;
      * a requester not in the set (a LISTENER of the namespace, or nobody there) is routed.
    Addresses compare by public key (`content.directory_machine.same_address`), so one key spelled two ways is one
    actant; a comparison that cannot be made is a refusal. Only the namespace's OWN channel counts: an actant of an
    ANCESTOR namespace governs this one on chain (runtime 108) but is routed here, to the custodian. PURE."""
    need = "placing a book needs an actant seat on the namespace's own channel; the custodian decides by hand"
    if isinstance(actants, BaseException):
        return f"the actants of ch{namespace_channel} could not be read from the chain ({actants}); {need}"
    if namespace_channel is None or isinstance(namespace_channel, bool):
        return f"no namespace channel to read; {need}"
    if holder_kind != "person":
        return (f"the requester {requester} is not a person the directory lists (an agent is never an actant of a "
                f"namespace channel, plan Q2); {need}")
    if not isinstance(requester, str) or not requester:
        return f"no requester to look up on ch{namespace_channel}; {need}"
    if not isinstance(actants, (list, tuple, set, frozenset)):
        return f"the actants of ch{namespace_channel} could not be read from the chain; {need}"
    try:
        from content.directory_machine import address_key  # noqa: PLC0415 — compare by public key, lazily
        want = address_key(requester)
        seated = any(isinstance(a, str) and address_key(a) == want for a in actants)
    except Exception as exc:  # noqa: BLE001 — a comparison that cannot be made places nothing
        return f"the actants of ch{namespace_channel} could not be compared ({type(exc).__name__}); {need}"
    if seated:
        return None
    return f"requester {requester} is not an actant of ch{namespace_channel}; {need}"


def placement_refusal(namespace_channel: Any, requester: Any, project: Any, *, holder_kind: Any,
                      actants: Any, directory_status: Any = None, drive_seat: Any = None) -> Optional[str]:
    """THE STANDING-RULE PLACEMENT RULE (A3 by chain seat, O17 R1), PURE: None when the autoapprover may place a book
    of `project` in the namespace at `namespace_channel`, else the reason it is routed. Placed iff the directory
    does not bar the requester, the chain was read, AND

      * the requester is a person and an ACTANT of the namespace channel (`actant_placement_refusal`), OR
      * THE PROJECT BRIDGE (D13, until projects go in O17 R4): the requester is a PERSON (`holder_kind ==
        "person"`; an agent, or a requester whose kind cannot be established, is never placed by it, Q2) and the
        namespace is the owning project's own (`namespace_is_projects_own`; the caller has already run the
        project-membership gate). UNTIL R4 THE BRIDGE ALSO ADMITS A PROJECT-MEMBER PERSON WHO IS ONLY A LISTENER
        of the namespace channel, or holds no seat there at all: project membership still counts as standing
        in the project's own namespace until projects are removed.
        THE DRIVE EXEMPTION (decided 2026-12-07, "exempt the drive identity until R4"; REMOVED BY R4 with the
        bridge): `drive_seat` is the deployment's own CONFIGURED drive identity (the caller passes it from
        configuration, never from a request; None when none is configured — then there is no exemption). When
        the requester IS that address (compared by public key), the bridge admits it although it is not a
        person, exactly as before roles were removed. Nothing else changes: it is the bridge only (the project's
        own namespace, after the membership gate), never the actant rule, and no other address.

    `actants` is the namespace channel's actant set read from the chain, or the exception the read raised: a read
    that failed routes BEFORE either branch is considered (fail-closed; never allow on a failed read).
    `directory_status` is the requester's standing (a person's 2.0 entry, `restore.read_directory_status`; an
    agent's from B1's records, `agent_directory_standing`): None (no directory consulted) is not a bar; "active"
    is not a bar; ANYTHING else ("absent", "revoked", "retired", "on a retired machine", …) routes. Governance
    (create_namespace, archive/activate) is never decided here: those kinds are in `NON_DELEGABLE_KINDS`."""
    if directory_status is not None and directory_status != "active":
        return (f"the requester {requester} is {directory_status} in the identity directory, not active; the "
                f"custodian decides by hand")
    refused = actant_placement_refusal(namespace_channel, requester, holder_kind=holder_kind, actants=actants)
    if isinstance(actants, BaseException) or not isinstance(actants, (list, tuple, set, frozenset)):
        return refused                    # a failed chain read: never an allow, not even through the bridge
    if refused is None:
        return None
    if (holder_kind == "person" or is_configured_drive_seat(requester, drive_seat)) and \
            namespace_is_projects_own(namespace_channel, project):
        return None                       # the D13 bridge: a PERSON (Q2), or the drive exemption; both go in R4
    return refused


def is_configured_drive_seat(requester: Any, drive_seat: Any) -> bool:
    """True only when `drive_seat` (the deployment's CONFIGURED drive identity, or None) is set and `requester` is
    that same key. The drive exemption on the D13 bridge (`placement_refusal`); REMOVED BY R4. PURE; anything that
    cannot be compared is False."""
    if not isinstance(drive_seat, str) or not drive_seat.strip() or not isinstance(requester, str) or not requester:
        return False
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return address_key(requester) == address_key(drive_seat.strip())
    except Exception:  # noqa: BLE001
        return False


def is_non_delegable(request: dict) -> bool:
    """Whether `request` can NEVER be covered by a standing rule — always prompt. TRUE when its kind is in
    `NON_DELEGABLE_KINDS`, or when its params hit the `NON_DELEGABLE_PARAMS` table (e.g. a `deploy_service`
    carrying `platform="app_engine"`). PURE.

    Reads the request through `canonical_kind`, so a historical/relayed legacy `run_service` ask carrying
    `platform="app_engine"` is walled off exactly like the `deploy_service` it fulfils as — the wall must not
    be sidesteppable by filing under a retired name."""
    kind = request.get("kind") or ""
    if kind in NON_DELEGABLE_KINDS or canonical_kind(kind) in NON_DELEGABLE_KINDS:
        return True
    if is_projectless_namespace_book(request):
        return True
    walls = NON_DELEGABLE_PARAMS.get(canonical_kind(kind))
    if not walls:
        return False
    params = request.get("params") or {}
    if not isinstance(params, dict):
        return False
    return any(params.get(param) in refused for param, refused in walls.items())


def non_delegable_reason(request: dict) -> Optional[str]:
    """A human-readable reason `request` is non-delegable, or None if it is delegable. Feeds the loop's prompt
    and the auto-approver's ROUTE reason so the operator sees WHICH wall stopped it, not just that one did."""
    kind = request.get("kind") or ""
    if kind in NON_DELEGABLE_KINDS or canonical_kind(kind) in NON_DELEGABLE_KINDS:
        return f"non-delegable kind {kind!r} — always route (never auto)"
    if is_projectless_namespace_book(request):
        return (f"a create_book in namespace {(request.get('params') or {}).get('namespace')!r} with no project "
                f"is approved by the custodian by hand (until roles live on namespaces) — always route (never auto)")
    walls = NON_DELEGABLE_PARAMS.get(canonical_kind(kind))
    params = request.get("params") or {}
    if walls and isinstance(params, dict):
        for param, refused in walls.items():
            if params.get(param) in refused:
                return (f"non-delegable params.{param}={params.get(param)!r} on kind {kind!r} — always route "
                        f"(never auto)")
    return None


# The book-local decision_policy type. `define_policy_type` files this into the principal book's /.ytypes/;
# a policy yObj then validates against (base ⊕ decision_policy) through the book-local resolver.
#
# $version DELIBERATELY NOT BUMPED for the `connect_book` addition, and the reason is worth stating so nobody
# "fixes" it later by bumping: (a) the SCHEMA is byte-identical — `kind`'s x:enum is
# `[k for k in REQUEST_KINDS if k not in NON_DELEGABLE_KINDS]`, and `connect_book` is in BOTH tuples, so it is
# excluded from the enum exactly as before; only the human-readable `description` prose changed, which nothing
# validates against. (b) More importantly there is NO write-path `ensure_policy_type` in `Inventory` — the
# only registration paths are `define_policy_type` (version-BLIND, founding-time) and no if-present upgrade at
# all — so a `$version` bump here would reach no existing book. That is the INERT bump this codebase already
# paid for once (an earlier frozen-1.1.0 `request` doc): a bump that looks fixed and does nothing is worse than no
# bump. If the policy doc ever needs a real SCHEMA change, add `ensure_policy_type` (mirroring
# `ensure_request_type`) and call it from `file_policy` FIRST, then bump.
# The `discover` addition (discovery B1) is the SAME case verbatim — it is in both `REQUEST_KINDS` and
# `NON_DELEGABLE_KINDS`, so the derived x:enum is byte-identical again, and the doc stays at 1.0.0. Note the
# `description` below DOES name `discover` in its non-delegable list: the connect_book precedent above is
# explicit that editing this prose without a bump is the correct move (nothing validates against a
# description), and leaving a stale list is the worse failure — it is the human-readable answer to "which
# kinds can never be delegated", read by operators and consoles that will not cross-check the tuple.
#
# 1.0.0 → 1.1.0 IS THE FIRST REAL ONE, and it is what the paragraph above said to do when the day came.
# `link_domain` is DELEGABLE — it is in `REQUEST_KINDS` and NOT in `NON_DELEGABLE_KINDS` — so unlike
# `connect_book` and `discover` it genuinely enters the derived `kind` x:enum and the schema is no longer
# byte-identical. A book holding the 1.0.0 copy would advertise a vocabulary that denies a rule its operator
# just authored. The precondition stated above was met FIRST: `Inventory.ensure_policy_type` now runs on
# `file_policy`, so this bump reaches existing books rather than being the inert kind.
#
# MINOR FOR A REMOVAL IS AN EXCEPTION TO THE STATED RULE, AND HERE IS WHY IT IS SOUND — read this before
# citing this row for a different type. `tests/test_book_local_type_golden.py` says MINOR for a pure
# ADDITION and **MAJOR if you REMOVED a member**, and `content/book_local_types.py` says a STALE/AHEAD
# version gap is only sound when it is ADDITIVE (the newer doc a superset of the older). This bump removes
# an x:enum member at MINOR anyway, for two reasons that are specific to THIS field:
#   (a) `x:enum` here is ADVISORY — an `x:`-prefixed extension keyword jsonschema does not validate, and
#       `decision_policy` has no `record_vocab` checker registered, so NOTHING already stored in a book is
#       invalidated by the member going away. Note WHO reads the stored `x:enum`: not `build_policy`,
#       which enforces the wall off the source tuples directly, but the EXTERNAL readers — a console
#       offering the operator a rule-authoring form, a fulfiller inspecting the vocabulary. The enum's job
#       is to stop presenting a checkbox for a rule that could never fire, and that is why a stale stored
#       copy is the whole hazard here.
#   (b) a MAJOR bump would be WORSE THAN USELESS: it resolves as `TYPE_MAJOR_MISMATCH`, which
#       `Databook.file_record` turns into "no leaf, no write" on the `if_absent=True` path
#       `ensure_policy_type` takes — so it never reaches an existing book by any AUTOMATIC path, and the
#       very books still advertising `pull_request` as authorable would keep advertising it. (A MAJOR
#       bump reaches a deployed book only by a deliberate re-definition, which is precisely the
#       "MAJOR plus a migration" this note ends by prescribing.) The removal has to travel; MINOR travels.
# THE TRAP THIS NOTE EXISTS TO CLOSE: do NOT read the row as "removals are MINOR". Remove a member from an
# ENFORCED `enum` (a real JSON Schema one, or any field with a `record_vocab` checker) at MINOR and books
# auto-upgrade to a doc that REJECTS their own stored records — every subsequent re-file hard-fails, which
# is the `origin_request` shape inverted. For an enforced vocabulary the answer is MAJOR plus a migration, or
# leave the
# member and refuse it in code.
#
# 1.1.0 → 1.2.0 IS THE SECOND REAL ONE, and it is `link_domain`'s case running in REVERSE. `pull_request`
# was already IN the derived enum (it is in `REQUEST_KINDS` and was in neither wall), so adding it to
# `NON_DELEGABLE_KINDS` REMOVES a member — the schema is not byte-identical, and this is not the
# `connect_book`/`discover` situation where the addition was a no-op on the vocabulary. A book left holding
# the 1.1.0 copy would advertise `pull_request` as an authorable rule kind after the code stopped honouring
# it: it would offer the operator exactly the rule that can never fire, which is the footgun this change
# exists to close, preserved in the one place nobody thinks to look. Removing a member is the direction
# that MUST reach existing books, and `ensure_policy_type` (in place since 1.1.0) is what carries it.
#
# 1.2.0 → 1.3.0 (docs/intake-restore-lane-plan.md): `restore` joins `REQUEST_KINDS` DELEGABLE, so the derived
# enum gains a member — `link_domain`'s case, an ADDITION, MINOR; `ensure_policy_type` carries it to existing
# books so they advertise the rule kind the code now honours.
#
# 1.3.0 → 1.4.0: `file_shelf_records` joins `REQUEST_KINDS` DELEGABLE (an addition, MINOR), so a custodian may
# later author a standing rule for tap-only batches (docs/chain-tapping-plan.md D7).
#
# 1.4.0 → 1.5.0: `top_up` joins `REQUEST_KINDS` DELEGABLE (an addition, MINOR), and `leash` gains three OPTIONAL
# limits a top_up rule reads at fulfilment (`physical.top_up`): `period_days` + `max_period_amount` (what one
# requester may be sent in a rolling window) and `cooldown_hours` (the wait after one is paid). Optional
# properties, so every existing rule still validates.
DECISION_POLICY_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.5.0",
    "$role": "type-definition",
    "name": "decision_policy",
    "label": "Decision Policy",
    "description": (
        "A standing consent rule in the operator's OWN principal book (policy/ area) — the operator's "
        "signature-in-advance for the request loop. ONE kind per rule (never 'all'), covering ONE principal; "
        "effect allow/reject (reject beats allow when both match); every rule leashed (max_uses / "
        "max_cumulative_amount / valid_until) with consumption counters advanced by re-filing the same leaf "
        "(the version trail is the audit log). Non-delegable kinds (revoke_address, add_validator, "
        "decommission, decommissioned, reset_book, retire_domain, connect_book, discover, pull_request) "
        "never match a rule — always prompt. Some "
        "kinds are non-delegable only on one PARAMS axis: deploy_service/expose_service carrying "
        "platform='app_engine' never match either (App Engine creation is irreversible), while the same kinds "
        "on Cloud Run stay delegable-but-leashed; link_domain carrying tier='mainnet' never matches (a "
        "mainnet binding is frozen permanently), while a testnet link stays delegable-but-leashed. "
        "Permanent consent infrastructure, book-local (no global schema, no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "kind": {"type": "string",
                     "x:enum": [k for k in REQUEST_KINDS if k not in NON_DELEGABLE_KINDS],
                     "description": "The ONE request kind this rule covers — never 'all' (a rule's blast "
                                    "radius is one verb). Non-delegable kinds are excluded outright."},
            "principal": {"type": "string",
                          "description": "Who the rule covers — a principal id or ss58 address. Matched "
                                         "against the request's requester PLUS the caller-resolved "
                                         "co-controlled ids (find_principal): a multi-key principal "
                                         "shouldn't re-prompt per key."},
            "principal_kuri": {"type": "string",
                               "description": "Optional — the principal yObj's kuri at rule creation, so "
                                              "the loop can re-check for key-set drift since consent."},
            "scope": {"type": "object",
                      "properties": {
                          "books": {"type": "array", "items": {"type": "string"},
                                    "description": "book_uuids the rule is confined to (grant_read / "
                                                   "grant_write / create_book targets)."},
                          "max_amount": {"type": "integer",
                                         "description": "Per-request cap in plancks (grant_balance)."},
                      },
                      "description": "Optional — WHAT the rule covers, beyond the kind."},
            "leash": {"type": "object",
                      "properties": {
                          "max_uses": {"type": "integer",
                                       "description": "Total fulfilments the rule may authorize."},
                          "max_cumulative_amount": {"type": "integer",
                                                    "description": "Total plancks the rule may authorize."},
                          "valid_until": {"type": "string",
                                          "description": "ISO date the rule expires (inclusive)."},
                          "period_days": {"type": "integer",
                                          "description": "top_up: the rolling window max_period_amount counts "
                                                         "over, in days."},
                          "max_period_amount": {"type": "integer",
                                                "description": "top_up: the most one requester may be sent "
                                                               "within period_days, in plancks."},
                          "cooldown_hours": {"type": "integer",
                                             "description": "top_up: hours after a requester was last paid "
                                                            "before the rule pays it again."},
                      },
                      "description": "Optional — HOW MUCH standing consent, before the human is back in "
                                     "the loop."},
            "uses": {"type": "integer",
                     "description": "The CONSUMED leash: fulfilments authorized so far. Advanced by "
                                    "re-filing the same leaf (consume_policy) — the version trail is the "
                                    "consumption audit log."},
            "cumulative_amount": {"type": "integer",
                                  "description": "The CONSUMED leash: plancks authorized so far. Advanced "
                                                 "like uses."},
            "effect": {"type": "string", "x:enum": list(POLICY_EFFECTS),
                       "description": "allow → fulfil citing the rule; reject → auto-reject citing it. "
                                      "Reject beats allow when both match."},
            "status": {"type": "string", "x:enum": list(POLICY_STATUSES),
                       "description": "active / revoked. A revoked rule never matches; revocation re-files "
                                      "the same leaf (the trail shows when consent was withdrawn)."},
            "created_at": {"type": "string",
                           "description": "ISO date/datetime the rule was authored — STABLE across "
                                          "consumption/revocation re-files (policy/ shards by rule uuid, "
                                          "not date, so the leaf never moves)."},
        },
        "required": ["kind", "principal", "effect", "status", "uses", "cumulative_amount", "created_at"],
    },
}


def build_policy(kind: str, principal: str, *, effect: str, created_at: str,
                 scope: Optional[dict] = None, leash: Optional[dict] = None,
                 principal_kuri: Optional[str] = None, uses: int = 0, cumulative_amount: int = 0,
                 status: str = "active", name: Optional[str] = None, label: Optional[str] = None,
                 description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a `/ytypes/decision_policy/` yObj (book-local) — ONE standing rule for one (kind, principal).
    Refuses non-delegable kinds outright (always prompt — no rule can exist for them) and enforces the closed
    `effect`/`status` vocabularies (jsonschema cannot — x:enum hints). `created_at` is the caller's clock and
    stays stable across the rule's whole life (consumption/revocation re-file the same uuid-sharded leaf).
    Validate it against the book-local resolver (`PrincipalBook.file_policy` does)."""
    if kind in NON_DELEGABLE_KINDS:
        raise ValueError(f"kind={kind!r} is non-delegable — always prompt (no standing rule can cover it)")
    if kind not in REQUEST_KINDS:
        raise ValueError(f"kind={kind!r} not in {REQUEST_KINDS}")
    # The params-level wall, at authoring time (after the kind vocabulary check, so an unknown kind reports
    # THAT rather than a confusing scope error). A `deploy_service` rule is still authorable — it covers the
    # delegable Cloud Run path — but a rule that SCOPES ITSELF to a walled param value is an attempt to write
    # exactly the standing consent that wall forbids, so it is refused here rather than authored and then
    # silently never matched (a rule the operator believes is live but that can never fire is worse than an
    # error). `match_policy` holds the wall regardless; this is the honest-error half.
    _refuse_non_delegable_scope(kind, scope)
    if effect not in POLICY_EFFECTS:
        raise ValueError(f"effect={effect!r} not in {POLICY_EFFECTS}")
    if status not in POLICY_STATUSES:
        raise ValueError(f"status={status!r} not in {POLICY_STATUSES}")
    if not principal:
        raise ValueError("principal is required (who the rule covers)")
    if principal == SEATED_PRINCIPAL and kind not in SEATED_PRINCIPAL_KINDS:
        raise ValueError(f"principal={SEATED_PRINCIPAL!r} (any seated address) is allowed only for "
                         f"{SEATED_PRINCIPAL_KINDS} — name the principal this rule covers")
    if not created_at or len(created_at) < 10:
        raise ValueError("created_at is required — an ISO date (YYYY-MM-DD…), the caller's clock")

    # A rule's uuid is deterministic in (kind, principal): ONE standing rule per pair — re-authoring (a new
    # scope/leash) supersedes the same leaf rather than accumulating contradictory rules the loop would have
    # to arbitrate. Pass an explicit `uuid` to force coexistence (e.g. a second, differently-scoped rule).
    yobj: dict = {
        "ytype": POLICY_YTYPE,
        "ytype_label": "Decision Policy",
        "name": name or f"{effect}-{kind}-{principal}",
        "label": label or f"{effect} {kind} for {principal} ({status})",
        "description": description or (f"standing {effect} rule: {kind} requests by {principal} "
                                       f"[{status}]"),
        "uuid": uuid or str(uuid5(_POLICY_UUID_NAMESPACE, f"policy:{kind}:{principal}")),
        "kind": kind,
        "principal": principal,
        "effect": effect,
        "status": status,
        "uses": int(uses),
        "cumulative_amount": int(cumulative_amount),
        "created_at": created_at,
        "graph": [],
    }
    if principal_kuri is not None:
        yobj["principal_kuri"] = principal_kuri
    if scope is not None:
        yobj["scope"] = scope
    if leash is not None:
        yobj["leash"] = leash
    return yobj


def _refuse_non_delegable_scope(kind: str, scope: Optional[dict]) -> None:
    """Refuse authoring a rule whose `scope` claims a value the params-level wall forbids (e.g. a
    `deploy_service` rule scoped to `platform: app_engine`)."""
    walls = NON_DELEGABLE_PARAMS.get(canonical_kind(kind))
    if not walls or not isinstance(scope, dict):
        return
    for param, refused in walls.items():
        claimed = scope.get(param)
        hits = claimed if isinstance(claimed, (list, tuple, set)) else [claimed]
        for value in hits:
            if value in refused:
                raise ValueError(
                    f"a {kind!r} rule cannot be scoped to {param}={value!r} — that is non-delegable "
                    f"(always prompt). Author the rule without that scope to cover the delegable "
                    f"{param} values only.")


def match_policy(policies: list[dict], request: dict, *, today: str,
                 requester_ids: Optional[set] = None) -> Optional[dict]:
    """The rule (if any) that decides `request` — PURE: no I/O, no clock (`today` is the caller's, like
    `created_at`); deterministic across runs. The loop passes `requester_ids` = the requester's address plus
    its principal's co-controlled ids (resolved via `find_principal`) so a multi-key principal doesn't
    re-prompt per key; it defaults to just the request's `requester`.

    A rule matches iff ALL hold: status active; the request is not non-delegable by kind OR by params
    (`is_non_delegable` — build_policy refuses to author a rule that claims one, but the wall holds HERE too,
    see below); kind == the request's kind; rule.principal ∈ requester_ids;
    scope.books absent or the
    request's target ∈ it; scope.max_amount absent or the request's amount ≤ it; leash.valid_until absent or
    today ≤ it (a lexical ISO compare — the reason dates are ISO strings); leash.max_uses absent or uses
    still below it; leash.max_cumulative_amount absent or the consumed total + this request's amount ≤ it.

    **Reject beats allow**: when both effects match, the reject rule returns — a standing "never" outranks a
    standing "always" (the conservative tie-break). Ties within an effect break on uuid (determinism)."""
    ids = requester_ids if requester_ids is not None else {request["requester"]}
    amount = request.get("amount", 0) or 0

    def _matches(rule: dict) -> bool:
        # Defense-in-depth on the non-delegable wall: build_policy refuses to AUTHOR such a rule, but the
        # policy area is just yObjs — a hand-built rule dict can pass file_policy's validation (x:enum is a
        # hint jsonschema does not enforce). These are the boundary semantics the loop's judge step rests
        # on, so the wall holds structurally here too: a non-delegable request never matches, and a rule
        # claiming a non-delegable kind never returns — always prompt, whatever reached the book.
        #
        # `is_non_delegable` covers the PARAMS-level wall too, so a `deploy_service` request carrying
        # `platform="app_engine"` matches nothing even though its KIND is delegable (the Cloud Run path on
        # that same kind keeps matching exactly as before). The rule side stays kind-only: a rule cannot
        # carry request params, and `_refuse_non_delegable_scope` already refuses to author one scoped to a
        # walled value.
        if is_non_delegable(request) or rule.get("kind") in NON_DELEGABLE_KINDS:
            return False
        if rule.get("status") != "active" or rule.get("kind") != request.get("kind"):
            return False
        # the `seated` wildcard holds only for the kinds it was made for, whatever reached the book
        if rule.get("principal") == SEATED_PRINCIPAL and request.get("kind") not in SEATED_PRINCIPAL_KINDS:
            return False
        if rule.get("principal") not in ids:
            return False
        scope = rule.get("scope") or {}
        if "books" in scope and request.get("target") not in scope["books"]:
            return False
        if "max_amount" in scope and amount > scope["max_amount"]:
            return False
        leash = rule.get("leash") or {}
        if "valid_until" in leash and today > leash["valid_until"]:
            return False
        if "max_uses" in leash and rule.get("uses", 0) >= leash["max_uses"]:
            return False
        if ("max_cumulative_amount" in leash
                and rule.get("cumulative_amount", 0) + amount > leash["max_cumulative_amount"]):
            return False
        return True

    # Effect is fail-safe at match time, exactly like the non-delegable-kind wall above: build_policy enforces
    # the closed vocabulary, but a hand-built/corrupted rule can pass file_policy's validation (x:enum is an
    # unenforced hint). So we NEVER treat "not reject" as allow — only an explicit "allow" authorizes; a reject
    # blocks; anything else (a typo, corruption) matches nothing and falls through to prompt the human.
    hits = sorted((r for r in policies if _matches(r)), key=lambda r: str(r.get("uuid")))
    for rule in hits:                                    # reject beats allow
        if rule.get("effect") == "reject":
            return rule
    for rule in hits:
        if rule.get("effect") == "allow":
            return rule
    return None


def consume_policy(policy: dict, request: dict) -> dict:
    """The rule AFTER authorizing `request` — PURE: a copy with `uses` +1 and `cumulative_amount` advanced by
    the request's amount (if any), same uuid/created_at, ready to re-file at the SAME leaf (`file_policy`
    supersedes — the version trail is the consumption audit log). Only ALLOW rules consume: a reject costs
    nothing (denying is free; only authorization draws down the leash) — ValueError on a reject rule."""
    if policy.get("effect") == "reject":
        raise ValueError("only allow rules consume — a reject rule costs nothing (denying is free)")
    advanced = dict(policy)
    advanced["uses"] = int(policy.get("uses", 0)) + 1
    advanced["cumulative_amount"] = (int(policy.get("cumulative_amount", 0))
                                     + int(request.get("amount", 0) or 0))
    return advanced
