"""The `app_role` + `operator_seat` book-local types — the operator/role POLICY PLANE (YIP-0021).

The request loop knows who may fulfil what by KIND, but an APPLICATION is many classified books (code
books and data books), and different operators hold different powers over it — an owner, a committer, a
data-editor. `app_role` is that operators→roles table (per app), the source of truth the custodian projects
into each operator's `whoami` (`content.whoami`) and consults at request-routing time. `operator_seat` is the
custodian's exhaustive, DURABLE member registry — the "who do I govern" list the chain's `PrincipalChannelOf`
ACL never enumerated, so a custodian-field broadcast is a book read, not an O(channels×actants)
chain walk.

Both mirror `physical.policy`'s idioms — a module docstring, a `*_LOCAL_TYPE` dict (base ⊕ type via the
book-local resolver, no YIP), and PURE builders walled by `ValueError` (jsonschema's x:enum is a hint, not
enforcement). What they do NOT carry — by the deliberate system principle (**no counters, ever: every count
is the leaf count of a sub-tree**) — is a `status` field: STATE LIVES IN THE PATH. An app_role is either
under `app_roles/active/…` or `app_roles/revoked/…`; an operator_seat under `members/active/…` or
`members/rotated/…`. Revoking / rotating MOVES the leaf between subtrees (the inventory quartets do the tree
surgery); counting "who holds roles on app X" or "how many active members" is a subtree listing, and no
stored number can drift from the data.

Role composition (`ROLE_IMPLIES` + `expand_roles`) expands the DECLARED roles at CHECK time only — the stored
records carry raw declared roles, never the expansion. Composition is fail-safe like `policy.match_policy`:
an UNKNOWN role is DROPPED (never expanded), so a corrupted/forged record degrades to fewer powers, never
more. There is NO cross-class implication (code*↛data*): `data-editor` does not imply `data-viewer`. The
vocabulary is `content.whoami.WHOAMI_ROLES` — owner, editor, committer, code-editor, code-viewer, reviewer,
deployer, data-editor, data-viewer — and `editor` seeds BOTH classes' editor roles (full authorship without
ownership) without opening a cross-class edge: what it confers is two class-local roles, neither of which
confers anything on the other class.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

from content.whoami import WHOAMI_ROLES

# ---- app_role: the per-app operators→roles table ---------------------------------------------------

APP_ROLE_YTYPE = "/ytypes/app_role/"
APP_ROLES_FOLDER = "app_roles"
_APP_ROLE_UUID_NAMESPACE = UUID("f1e2d3c4-5b6a-4738-9a0b-1c2d3e4f5a6b")

# The composition lattice — which roles a DECLARED role also confers, expanded at check time (never stored).
# owner ⇒ everything; editor ⇒ code-editor + data-editor; committer ⇒ code-editor ⇒ code-viewer;
# reviewer ⇒ code-viewer. deployer + the data* roles are otherwise orthogonal. There is deliberately NO
# cross-class edge (code*↛data*, data*↛code*), and data-editor does NOT imply data-viewer — a data write seat
# is not a read grant in this lattice (the seats/keys the custodian applies from these declared roles are
# what actually gate access; this is only the expansion).
#
# `editor` is the ONE role that seeds BOTH classes, and that is not a cross-class edge: it confers two
# CLASS-LOCAL roles (`code-editor`, `data-editor`) exactly as `committer` confers `code-editor`. Neither
# conferred role gains an edge to the other class, so the no-cross-class rule above is untouched —
# `expand_roles(["code-editor"])` still confers nothing on the data side.
ROLE_IMPLIES: dict[str, tuple[str, ...]] = {
    "owner": WHOAMI_ROLES,                          # owner confers every role
    "editor": ("code-editor", "data-editor"),       # full authorship on both classes, WITHOUT ownership
    "committer": ("code-editor", "code-viewer"),
    "code-editor": ("code-viewer",),
    "reviewer": ("code-viewer",),
}

# The roles that may GROW a project's estate — the set `create_book`'s membership gate intersects a
# requester's EFFECTIVE roles (`expand_roles`) against. These are the write seats: an operator the project
# already trusts to author its content may also add a project-attributed book to hold more of it.
# Deliberately EXCLUDED: `reviewer` and the viewer roles (read-side — a reviewer's power is "look, comment",
# never "grow the estate"; join_project's DEFAULT role is `reviewer`, so a plain join does NOT confer book
# creation) and `deployer` (operational, not authorship — a deployer changes what RUNS, not what the project
# holds). `owner` is listed for completeness but every declared role set containing it expands to all of
# WHOAMI_ROLES anyway. `editor` is here because it IS authorship of the project's content on both classes —
# the same reason `committer` and the two `*-editor` roles are; a role trusted to write every book the
# project holds is trusted to add one more to hold more of it. (It would also arrive here through the
# lattice, since `editor` confers `code-editor`; it is listed so the set reads as the intended vocabulary
# rather than depending on the expansion to be complete.) Check against `expand_roles(...)`, never the raw
# declared list, so `committer` passes through the lattice by what it confers.
BOOK_CREATING_ROLES: frozenset = frozenset({"owner", "editor", "committer", "code-editor", "data-editor"})


def app_role_uuid(app_id: str, operator: str) -> str:
    """Deterministic per-(app, operator) uuid — ONE role record per pair, so a role EDIT (re-file with a new
    role set) supersedes the SAME leaf rather than accumulating contradictory records. A different operator
    (or a different app) gets a different uuid (a distinct record)."""
    return str(uuid5(_APP_ROLE_UUID_NAMESPACE, f"app-role:{app_id}:{operator}"))


def build_app_role(app_id: str, operator: str, roles: "list | tuple", *, granted_at: str,
                   updated_at: Optional[str] = None, name: Optional[str] = None,
                   label: Optional[str] = None, description: Optional[str] = None,
                   uuid: Optional[str] = None) -> dict:
    """Build an `/ytypes/app_role/` yObj (book-local) — one operator's DECLARED roles on one app. Pure; every
    wall is a `ValueError` here (the schema's x:enum is a hint). NO `status` field — state lives in the FOLDER
    (`app_roles/active/…` vs `app_roles/revoked/…`; the inventory quartet moves the leaf on revoke). Emits
    EXACTLY the declared schema keys (strict validation closes the top level). `roles` is a non-empty subset
    of `WHOAMI_ROLES` — the RAW declared set, never an expansion (that happens at check time via
    `expand_roles`)."""
    if not app_id or not isinstance(app_id, str):
        raise ValueError("app_role app_id is required")
    if not operator or not isinstance(operator, str):
        raise ValueError("app_role operator is required")
    if not isinstance(roles, (list, tuple)) or not roles:
        raise ValueError("app_role roles must be a non-empty list")
    unknown = [r for r in roles if r not in WHOAMI_ROLES]
    if unknown:
        raise ValueError(f"app_role has unknown roles {unknown} (allowed: {list(WHOAMI_ROLES)})")
    if not granted_at or len(granted_at) < 10:
        raise ValueError("app_role granted_at is required — an ISO date (YYYY-MM-DD…)")

    obj: dict = {
        "ytype": APP_ROLE_YTYPE,
        "ytype_label": "AppRole",
        "name": name or f"app-role-{app_id}-{operator[:8]}",
        "label": label or f"{app_id} roles for {operator[:8]}…",
        "description": description or f"{app_id} roles for {operator[:8]}…",
        "uuid": uuid or app_role_uuid(app_id, operator),
        "graph": [],
        "app_id": app_id,
        "operator": operator,
        "roles": list(roles),
        "granted_at": granted_at,
    }
    if updated_at is not None:
        obj["updated_at"] = updated_at
    return obj


def expand_roles(roles: "list | tuple | set") -> set[str]:
    """The full set a DECLARED role set confers — PURE. `owner` ⇒ every role in `WHOAMI_ROLES`; otherwise a
    fixpoint over `ROLE_IMPLIES` (editor ⇒ code-editor + data-editor ⇒ (through code-editor) code-viewer,
    committer ⇒ code-editor ⇒ code-viewer, reviewer ⇒ code-viewer). Fail-safe
    like `policy.match_policy`: an UNKNOWN role is DROPPED (it is never a seed and confers nothing), so a
    forged/corrupted record can only ever grant FEWER powers, never more. NO cross-class implication —
    data-editor confers exactly {data-editor}."""
    seeds = {r for r in roles if r in WHOAMI_ROLES}     # drop unknowns up front (fail-safe)
    if "owner" in seeds:
        return set(WHOAMI_ROLES)
    out = set(seeds)
    changed = True
    while changed:                                       # fixpoint — implications can chain
        changed = False
        for r in list(out):
            for implied in ROLE_IMPLIES.get(r, ()):
                if implied not in out:
                    out.add(implied)
                    changed = True
    return out


def roles_for(app_id: str, operator: str, records: "list") -> set[str]:
    """The EFFECTIVE roles `operator` holds on `app_id` — PURE. `records` is the caller's list of `app_role`
    yObjs (the ACTIVE subtree's records — folder-state means an active record IS a live grant, no status
    check). Filters to the (app_id, operator) matches and unions `expand_roles` over their declared roles.
    Empty set when there is no matching active record."""
    out: set[str] = set()
    for rec in records:
        if rec.get("app_id") == app_id and rec.get("operator") == operator:
            out |= expand_roles(rec.get("roles") or ())
    return out


# The book-local app_role type. `define_app_role_type` files this into the request/inventory book's /.ytypes/;
# an app_role yObj then validates against (base ⊕ app_role) via the book-local resolver. Mirrors
# DECISION_POLICY_LOCAL_TYPE's shape exactly (no status — folder-state carries it).
APP_ROLE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.1.0 widens the `roles` vocabulary with `editor` (full authorship on both book classes, without
    # ownership) — ADDITIVE, so a MINOR bump and no existing record becomes invalid. The bump is not
    # decorative: `join_flow`'s step 1 registers this doc through `_ensure_local_type(type_doc=…)`, which is
    # register-or-UPGRADE by `$version`, so an already-provisioned ledger learns the widened vocabulary on
    # the next join. Left at 1.0.0 those books would keep the narrow copy on disk.
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "app_role",
    "label": "App Role",
    "description": (
        "One operator's DECLARED roles on one application, in the custodian's book — the operators→roles "
        "policy table projected into each operator's whoami and consulted at request-routing time. ONE "
        "record per (app_id, operator) — a role edit supersedes the same leaf. NO status field: state lives "
        "in the FOLDER (app_roles/active/ vs app_roles/revoked/), revoke MOVES the leaf, and a count is the "
        "leaf count of a subtree (no counters). roles ⊆ {owner, editor, committer, code-editor, "
        "code-viewer, reviewer, deployer, data-editor, data-viewer}; composition (owner⇒all; editor⇒"
        "code-editor+data-editor; committer⇒code-editor⇒code-viewer; reviewer⇒code-viewer; NO cross-class) "
        "expands at CHECK time, never stored. Permanent "
        "policy infrastructure, book-local (no global schema, no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "app_id": {"type": "string",
                       "description": "The application these roles are on (the app_registry app_id)."},
            "operator": {"type": "string",
                         "description": "The ss58 operator address the roles are granted to."},
            "roles": {"type": "array", "items": {"type": "string", "x:enum": list(WHOAMI_ROLES)},
                      "description": "The DECLARED roles (a non-empty subset of the role vocabulary). RAW — "
                                     "composition expands at check time (expand_roles), never in the record."},
            "granted_at": {"type": "string",
                           "description": "ISO date/datetime the roles were granted — the record's origin, "
                                          "STABLE across edits (app_roles/ shards by the record uuid)."},
            "updated_at": {"type": "string",
                           "description": "ISO date/datetime of the last edit (a role change / a revoke "
                                          "move). Absent on a first grant."},
        },
        "required": ["app_id", "operator", "roles", "granted_at"],
    },
}


# ---- operator_seat: the custodian's exhaustive, durable member registry ----------------------------

OPERATOR_SEAT_YTYPE = "/ytypes/operator_seat/"
MEMBERS_FOLDER = "members"
_OPERATOR_SEAT_UUID_NAMESPACE = UUID("a3b4c5d6-7e8f-4901-b2c3-d4e5f6a7b8c9")

# The seat tiers — how much of the deployment an operator may touch (orthogonal to app_role, which is
# per-app). reader ⊂ writer ⊂ custodian in intent, but the tier is a recorded fact, not a lattice here.
SEAT_TIERS = ("reader", "writer", "custodian")

#: A directory person's handle (content.directory_identity: 8 Crockford base32): what `binds_to` / `machine_of` hold.
_HANDLE_PATTERN = "^[0-9a-hjkmnp-tv-z]{8}$"


def operator_seat_uuid(operator_address: str) -> str:
    """Deterministic per-address seat uuid — ONE seat per operator address, so re-seating supersedes the same
    leaf, and the SAME uuid identifies the address whether it is under `members/active/` or `members/rotated/`
    (that is what lets `file_operator_seat` enforce NEVER-REINSTATE by a point lookup in the rotated subtree)."""
    return str(uuid5(_OPERATOR_SEAT_UUID_NAMESPACE, f"operator-seat:{operator_address}"))


def own_request_book(seat: dict) -> Optional[tuple]:
    """`(uuid, channel)` of the operator's OWN request book on an operator_seat, or None when it names none. The one
    reading of the pair, for what writes it and what lists it. `ValueError` when it names half a book, or the operator's
    own principal book."""
    uuid, channel = seat.get("request_book"), seat.get("request_channel")
    if uuid is None and channel is None:
        return None
    if uuid is None or channel is None:
        raise ValueError("operator_seat request_book and request_channel must be given together")
    if not isinstance(uuid, str) or not uuid.strip():
        raise ValueError("operator_seat request_book must be a book uuid")
    if type(channel) is not int or channel <= 0:
        raise ValueError("operator_seat request_channel must be a channel id")
    if channel == seat.get("principal_channel"):
        raise ValueError("operator_seat request_channel is the operator's principal channel: two books, two channels")
    return uuid, channel


def build_operator_seat(operator_address: str, tier: str, principal_channel: int, *, seated_at: str,
                        updated_at: Optional[str] = None, rotated_at: Optional[str] = None,
                        rotated_to: Optional[str] = None, reason: Optional[str] = None,
                        console_user_id: Optional[str] = None, enc_key: Optional[str] = None,
                        name: Optional[str] = None, label: Optional[str] = None,
                        description: Optional[str] = None, uuid: Optional[str] = None,
                        binds_to: Optional[str] = None, machine_of: Optional[str] = None,
                        request_book: Optional[str] = None, request_channel: Optional[int] = None) -> dict:
    """Build an `/ytypes/operator_seat/` yObj (book-local) — one operator's membership record. Pure; walls are
    `ValueError`. NO `status` field — state lives in the FOLDER (`members/active/…` vs `members/rotated/…`;
    the inventory quartet moves the leaf on rotation). `rotated_at`/`rotated_to`/`reason` appear ONLY on a
    rotated record (an active seat carries none); `rotated_at` and `rotated_to` must be given together (a
    rotation names its successor). Emits EXACTLY the declared schema keys (strict validation closes the top
    level).

    `enc_key` (1.2.0) is the X25519 public key the operator's VERIFIED Packet-1 principal carried when the
    custodian seated them (`join_accept`). It is the custodian's own record of where this operator's book keys
    may be sealed: a restore seals only to it, never to a key read back from a book the operator (or anyone
    holding their signing key) can write. Absent on seats written before 1.2.0 or by a path that never saw the
    verified packet (the backfill, a rotation's successor) — such a seat is HELD by a restore, never filled in
    from the book. 64 lowercase hex."""
    if not operator_address or not isinstance(operator_address, str):
        raise ValueError("operator_seat operator_address is required")
    if tier not in SEAT_TIERS:
        raise ValueError(f"operator_seat tier={tier!r} not in {SEAT_TIERS}")
    if principal_channel is None:
        raise ValueError("operator_seat principal_channel is required")
    if not seated_at or len(seated_at) < 10:
        raise ValueError("operator_seat seated_at is required — an ISO date (YYYY-MM-DD…)")
    if (rotated_at is None) != (rotated_to is None):
        raise ValueError("operator_seat rotated_at and rotated_to must be given together (a rotation names "
                         "its successor)")
    if enc_key is not None:
        enc_key = str(enc_key).lower()
        if len(enc_key) != 64 or any(c not in "0123456789abcdef" for c in enc_key):
            raise ValueError("operator_seat enc_key must be a 32-byte X25519 public key in hex")
    import re  # noqa: PLC0415
    for field, value in (("binds_to", binds_to), ("machine_of", machine_of)):
        if value is not None and not (isinstance(value, str) and re.fullmatch(_HANDLE_PATTERN, value)):
            raise ValueError(f"operator_seat {field} must be a directory handle")
    own_request_book({"request_book": request_book, "request_channel": request_channel,
                      "principal_channel": int(principal_channel)})
    if machine_of is not None and machine_of != binds_to:
        raise ValueError("operator_seat machine_of names the person the seat binds to: it equals binds_to")

    obj: dict = {
        "ytype": OPERATOR_SEAT_YTYPE,
        "ytype_label": "OperatorSeat",
        "name": name or f"operator-seat-{operator_address[:8]}",
        "label": label or f"operator seat ({operator_address[:8]}…, {tier})",
        "description": description or f"operator seat for {operator_address[:8]}… [{tier}]",
        "uuid": uuid or operator_seat_uuid(operator_address),
        "graph": [],
        "operator_address": operator_address,
        "tier": tier,
        "principal_channel": int(principal_channel),
        "seated_at": seated_at,
    }
    if updated_at is not None:
        obj["updated_at"] = updated_at
    if rotated_at is not None:
        obj["rotated_at"] = rotated_at
        obj["rotated_to"] = rotated_to
    if reason is not None:
        obj["reason"] = reason
    if console_user_id is not None:
        # OMITTED when absent rather than written as null: the schema closes the top level strictly, and
        # an explicit null would make "this operator does not use the console" indistinguishable from
        # "nobody has recorded which console account this is" for any reader checking presence.
        obj["console_user_id"] = console_user_id
    if enc_key is not None:
        obj["enc_key"] = enc_key
    if binds_to is not None:
        obj["binds_to"] = binds_to
    if machine_of is not None:
        obj["machine_of"] = machine_of
    if request_book is not None:
        obj["request_book"], obj["request_channel"] = request_book, request_channel
    return obj


def principal_book_refusal(client: Any, *, channel: int, address: str, custodian: Optional[str]) -> Optional[str]:
    """Why `channel` is NOT plainly `address`'s own principal book, or None when it is. PURE over a chain client
    (`channel_configurator_of`, `channel_actants`, `channel_listeners`).

    A principal book is one the CUSTODIAN configures, whose writers are at most {custodian, address}, and on
    which `address` holds a seat. That rules out the request book (every seated operator writes it), anyone
    else's principal book (the address holds no seat there, and only the configurator could add one), and a
    channel someone else configured. It is what makes a recorded principal channel safe to read a principal
    from: nobody but the custodian and the address can have written into it. Used where a principal channel is
    TRUSTED — a restore, the seat backfill — because the chain's `PrincipalChannelOf` is set by the address
    itself and may point anywhere."""
    if not custodian:
        return "the custodian of this archive could not be established"
    channel = int(channel)
    configurator = client.channel_configurator_of(channel)
    if configurator != custodian:
        return f"channel {channel} is not configured by the custodian"
    actants = {str(a) for a in (client.channel_actants(channel) or [])}
    others = sorted(actants - {custodian, address})
    if others:
        return f"channel {channel} has other writers ({len(others)}), so it is not a principal book"
    listeners = {str(a) for a in (client.channel_listeners(channel) or [])}
    if address not in actants and address not in listeners:
        return f"{address} holds no seat on channel {channel}"
    return None


# The book-local operator_seat type. Mirrors APP_ROLE_LOCAL_TYPE's shape — no status (folder-state carries it).
def operator_address_for_console_user(seats, console_user_id: str) -> Optional[str]:
    """The ss58 a console account acts as, from that deployment's seat records — or None. PURE.

    WHY THIS EXISTS. Governance records name an operator by CHAIN ADDRESS: a request's `requester`, a
    review's `reviewer`, and the self-approval check that compares the two. A console authenticates an
    account with no address at all, so a web decision either goes unattributed or gets attributed in an
    identity space nothing else uses — and the second is worse, because comparisons against it never
    match and every check that depends on them becomes a silent no-op. This is the join that makes a
    console decision nameable as a chain act.

    AMBIGUITY IS None, NOT A GUESS. Two active seats carrying the same `console_user_id` is a
    misconfiguration, and picking one would attribute a governance decision to an address chosen by
    iteration order. The caller must refuse rather than proceed — an unresolvable reviewer is a reason
    to decline a decision, never a reason to file it under a plausible name.

    Rotated seats are the CALLER's filter, deliberately: this reads the records it is given. Pass
    `list_operator_seats(subtree="active")` to decide as an active operator; passing the rotated subtree
    answers "who did this account used to be", which is a question an audit asks and a decision must
    not.
    """
    if not console_user_id or not str(console_user_id).strip():
        # A BLANK ACCOUNT MATCHES NOTHING. Every guard here was `is not None`, so `""` was written by
        # the builder, emitted by the custodian's read, and MATCHED a seat carrying `""` — resolving a
        # governance decision to a real address for a caller that named nobody. The schema now refuses
        # to store it and this refuses to resolve it, because either alone leaves the other reachable.
        return None
    hits = {str(s.get("operator_address")) for s in seats or ()
            if s.get("console_user_id") is not None
            and str(s.get("console_user_id")) == str(console_user_id)
            and s.get("operator_address")}
    return hits.pop() if len(hits) == 1 else None


OPERATOR_SEAT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.1.0 adds the optional `console_user_id` — additive, so a MINOR bump and no existing record
    # becomes invalid. See the field's own description for why it exists and why it is only an id.
    # 1.2.0 adds the optional `enc_key` — the custodian's record of the X25519 key the operator's verified
    # Packet-1 principal carried at seating (a restore seals only to it). Additive: MINOR.
    # 1.3.0 adds the optional `binds_to` and `machine_of` — the directory person a seat binds this address to
    # (an `attach_handle` or `machine_of` invite, or the custodian's match), so a retry can tell a deferred
    # directory step that was binding an EXISTING person from one that creates a new one. Additive: MINOR.
    # 1.4.0 adds the optional `request_book` and `request_channel`: the operator's OWN request book, when they have one
    # beside the shared one (docs/design/request-books-post-quantum.md). Additive: MINOR.
    "$version": "1.4.0",
    "$role": "type-definition",
    "name": "operator_seat",
    "label": "Operator Seat",
    "description": (
        "One operator's membership in a custodian's deployment — the exhaustive, DURABLE member registry the "
        "chain ACL never enumerated. ONE record per operator address. NO status field: state lives in the "
        "FOLDER (members/active/ vs members/rotated/), a rotation MOVES the leaf, and a count is a subtree "
        "listing (no counters). tier ∈ {reader, writer, custodian}. A rotated record additionally carries "
        "rotated_at/rotated_to (the successor)/reason. NEVER-REINSTATE: a rotated address is never re-seated "
        "(enforced in code, no override). console_user_id (1.1.0, optional) links the seat "
        "to a console account so a web decision can be recorded as a chain principal — the stable id "
        "only, never an email. enc_key (1.2.0, optional) is the X25519 public key of the operator's verified "
        "principal at seating — the only key a restore seals to. binds_to / machine_of (1.3.0, optional) name the "
        "directory person the seat binds this address to. request_book / request_channel (1.4.0, optional) are the "
        "operator's own request book. Permanent policy infrastructure, book-local "
        "(no global schema)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "operator_address": {"type": "string",
                                 "description": "The operator's ss58 address (this seat's identity)."},
            "tier": {"type": "string", "x:enum": list(SEAT_TIERS),
                     "description": "The membership tier — reader / writer / custodian."},
            "principal_channel": {"type": "integer",
                                  "description": "The operator's principal-book channel (PrincipalChannelOf)."},
            "seated_at": {"type": "string",
                          "description": "ISO date/datetime the operator was seated — STABLE across edits "
                                         "(members/ shards by the seat uuid)."},
            "updated_at": {"type": "string",
                           "description": "ISO date/datetime of the last edit. Absent on a first seat."},
            "rotated_at": {"type": "string",
                           "description": "ISO date/datetime the address was rotated out — present ONLY on a "
                                          "members/rotated/ record."},
            "rotated_to": {"type": "string",
                           "description": "The successor ss58 address a rotation re-bound to — present ONLY "
                                          "on a rotated record (with rotated_at)."},
            "reason": {"type": "string",
                       "description": "Optional free-text note on the rotation."},
            "console_user_id": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "The console account this seat belongs to — the link that lets a web decision be "
                    "recorded as a CHAIN principal. Governance records name an operator by ss58 "
                    "(`requester`, a review's `reviewer`), and a console authenticates an `Actor` with "
                    "no ss58 at all, so without this a console decision either goes unattributed or is "
                    "attributed in an identity space nothing else uses — which silently disables every "
                    "check that compares the two (self-approval, most sharply). "
                    "THE STABLE ID ONLY, never the email: an address is mutable and is PII this "
                    "registry has no use for, while the id is what a lookup needs. One console account "
                    "may hold at most one seat per deployment; absent means this operator does not act "
                    "through the console. THE VALUE IS OPAQUE AND UNQUALIFIED HERE, so the writer owns "
                    "its uniqueness: it must already identify the account globally within this "
                    "deployment (an issuer-qualified subject, e.g. `<issuer>|<sub>`, which is what "
                    "current consoles emit). A bare local id from two different identity providers "
                    "would collide, and a collision resolves to no address at all rather than to the "
                    "wrong one — the lookup refuses ambiguity — so the failure is a refused decision, "
                    "not a misattributed one. No issuer field is declared until a writer needs one."),
            },
            "enc_key": {
                "type": "string",
                "pattern": "^[0-9a-f]{64}$",
                "description": (
                    "The X25519 public key (hex) the operator's VERIFIED Packet-1 principal carried when the "
                    "custodian seated them. The custodian's own record of where this operator's book keys may "
                    "be sealed — a restore seals only to it, never to a key read back from a book. Absent on a "
                    "seat that never saw the verified packet (a backfill, a rotation's successor)."),
            },
            "binds_to": {
                "type": "string",
                "pattern": _HANDLE_PATTERN,
                "description": (
                    "The handle of the directory person this seat BINDS the address to: an `attach_handle` or "
                    "`machine_of` invite, or the custodian's match to an existing person. Written by the seat "
                    "in ch1, a book apart from the directory, so it stands even when the seat's directory step "
                    "is deferred; `refile_identity` then refuses to CREATE a person for the address (that "
                    "would be a second person) and names the seat again as the retry. Absent on a seat that "
                    "creates a new person, and on records before 1.3.0."),
            },
            "machine_of": {
                "type": "string",
                "pattern": _HANDLE_PATTERN,
                "description": (
                    "Present when the binding is ONE MORE MACHINE of that person (a `machine_of` invite, whose "
                    "confirmation the seat checks again); equal to `binds_to`."),
            },
            "request_book": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "The uuid of the operator's OWN request book, made by the custodian beside the shared one. These "
                    "records are the list of such books: the approver reads and answers every one, and no tool ever "
                    "hands one out. Kept when the address is rotated (the book and its key still exist) and never "
                    "replaced by another. Absent: the operator files in the shared request book."),
            },
            "request_channel": {
                "type": "integer",
                "minimum": 1,
                "description": "The channel of `request_book`; the two are given together.",
            },
        },
        "required": ["operator_address", "tier", "principal_channel", "seated_at"],
    },
}


__all__ = ["APP_ROLE_YTYPE", "APP_ROLES_FOLDER", "APP_ROLE_LOCAL_TYPE",
           "app_role_uuid", "build_app_role", "ROLE_IMPLIES", "expand_roles", "roles_for",
           "OPERATOR_SEAT_YTYPE", "MEMBERS_FOLDER", "SEAT_TIERS", "OPERATOR_SEAT_LOCAL_TYPE",
           "operator_address_for_console_user",
           "operator_seat_uuid", "own_request_book", "build_operator_seat", "principal_book_refusal"]
