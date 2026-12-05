"""Project registry — every mnembook belongs to a PROJECT (renamed from `application`).

The rule: a book is never a free-floating channel; it is owned by a project, recorded at creation. This
is the book-side twin of the infra ledger (`physical.infra`, where every service carries `commissioned_by`):
together a project owns BOTH its books and its infra, so the custodian can always answer "what does this
project consist of, and what is it costing me?" — and there are no orphans (duplicate, ownerless channels
come precisely from an unscoped `create_book` with no owning project).

A **project** is the general unit of directed work toward an outcome: a
software application is ONE outcome species, not the whole category. So the record carries an **outcome =
mode × genre** (closed modes: how the outcome reaches its consumer — install|deploy|acquire|fork; open
genre metadata) and a promoted **state** lifecycle (forming→active→complete→preserved, lifted from
`content.project.PROJECT_MODES`).

Two records, both book-local in the custodian's book:
  • `project`          — the bootstrap REGISTRATION: a project_id → stable `project_uuid` + display/kind/
                         status (+ outcome + state). This exists BEFORE any of the project's books (you
                         register the project, then create books under it). Deterministic uuid on
                         project_id, so re-registering supersedes.
  • `book_registration`— a book's ownership: `{book_uuid, channel_id, project_id, project_uuid, purpose}`.
                         Filed when a book is created. Deterministic uuid on book_uuid (one owner per book;
                         re-filing re-attributes — e.g. a transfer).

⚠ **SEED CONTINUITY**: the derived-uuid seed was `"application:{id}"`
before the rename; it is `"project:{id}"` for NEW records. Changing the seed changes every derived uuid,
so **legacy records keep the legacy seed and readers accept BOTH** — `project_uuid()` uses the new seed,
`app_uuid()` (kept) the legacy one, `project_uuid_candidates()` returns both for id→uuid resolution, and
`list_projects()` reads legacy `application` records alongside native `project` records.

**Migration discipline** (additive; Phase 4 drains the legacy vocab): the legacy `application`
record type + `build_application()` + `app_uuid()` are KEPT working unchanged so live filed records
(an early tenant's books, a testnet tenant) keep resolving. New book_registrations carry the new
`project_id`/`project_uuid` AND mirror the legacy `app_id`/`app_uuid` so existing ledger joins (app_fleet)
keep working during migration.

Even the custodian's OWN infra books belong to system projects: the operator's workspace books (principal,
inventory) → the `operator` project; the custodian devops books (request book, policy/custody) → the
`arann` project. SYSTEM_APPS seeds these so nothing — not even ch1..ch4 — is unattributed.

Enforcement lives at the create/request layer (like `channel_config` / infra attribution); putting the
owning-project uuid on-chain as a channel field so the pallet itself enforces it is a clean follow-up YIP."""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

# --- legacy `application` vocabulary (kept working; Phase 4 drains it) ----------------------------------
APPLICATION_YTYPE = "/ytypes/application/"
APPLICATION_FOLDER = "applications"
# --- current `project` vocabulary -------------------------------------
PROJECT_YTYPE = "/ytypes/project/"
PROJECT_FOLDER = "projects"

BOOK_REGISTRATION_YTYPE = "/ytypes/book_registration/"
BOOK_REGISTRATION_FOLDER = "book_registrations"

# The derivation namespace is UNCHANGED across the rename — only the seed STRING changes (legacy
# "application:{id}" → new "project:{id}"). Keeping the namespace stable means nothing but the seed
# distinguishes the two, and readers can recompute either.
_APP_NS = UUID("d3f1a8c2-6b4e-4d90-9a1f-2c7e5b8a4f60")
_REG_NS = UUID("e4a2b9d3-7c5f-4ea1-8b20-3d6f7c9b5a71")

# `kind` is a coarse classifier kept across the rename (a project's outcome axis is the new `outcome.mode`).
# This is the `project` vocabulary — the kinds a `project` record's `kind` field may take. `project` is the
# GENERIC / ungraduated kind — the unit of work a `create_project` files; the others are graduation species
# (an application published to the store, a skill, a service, …). A project may later graduate to one of
# those, but starts as `project`.
PROJECT_KINDS = ("project", "skill", "service", "application", "platform", "system")
APP_KINDS = PROJECT_KINDS   # DEPRECATED alias (Phase 4 drains it) — legacy name kept for external readers
STATUSES = ("active", "retired")

# outcome = MODE × GENRE. The classifier is HOW the outcome reaches its
# consumer — a small CLOSED set of consumption modes — while genre stays OPEN metadata. Closed vocab is
# re-checked here at build time (the x:enum-is-unenforced discipline).
PROJECT_OUTCOME_MODES = ("install", "deploy", "acquire", "fork")

# lifecycle promoted from content.project's project_state state machine. Redefined here (physical
# must not import content) — KEEP IN SYNC with content.project.PROJECT_MODES.
PROJECT_STATES = ("forming", "active", "complete", "preserved")


def app_uuid(app_id: str) -> str:
    """The LEGACY derived uuid (seed `"application:{id}"`) — kept for reading + referencing records filed
    before the project rename. New projects use `project_uuid()`. Deterministic."""
    if not app_id:
        raise ValueError("app_id is required")
    return str(uuid5(_APP_NS, f"application:{app_id}"))


def project_uuid(project_id: str) -> str:
    """The canonical, stable project UUID for a project_id — the identity every one of the project's books +
    services references, using the NEW seed (`"project:{id}"`). Deterministic. ⚠ Distinct from the legacy
    `app_uuid()` seed: a reader resolving a project by id must try BOTH (see `project_uuid_candidates`)."""
    if not project_id:
        raise ValueError("project_id is required")
    return str(uuid5(_APP_NS, f"project:{project_id}"))


def project_uuid_candidates(project_id: str) -> tuple:
    """Both derived uuids for a project_id — the NEW seed first, the LEGACY seed second. A reader resolving
    a project/registration by its derived uuid tries both so pre-rename records still resolve."""
    return (project_uuid(project_id), app_uuid(project_id))


# The built-in SYSTEM projects every custodian has, so its own infra books are owned, not orphaned.
#   operator — the operator's workspace: their principal + inventory books (e.g. ch1, ch3).
#   arann    — the custodian devops project: the request book + policy/custody books (e.g. ch2, ch4).
SYSTEM_APPS = {
    "operator": {"app_id": "operator", "display_name": "Operator workspace", "kind": "system",
                 "purpose": "the operator's own principal + inventory books"},
    "arann": {"app_id": "arann", "display_name": "arann (custodian devOps)", "kind": "system",  # app_id, NOT the skill name — app_uuid() is a uuid5 OVER app_id, so renaming it re-keys the store
              "purpose": "the custodian's request book + policy/custody books"},
}


def _validate_outcome(outcome: Optional[dict]) -> Optional[dict]:
    """A project's outcome is `{mode, genre?}` — mode CLOSED (install|deploy|acquire|fork), genre OPEN.
    Returns a normalized copy, or None. Raises ValueError on a bad mode."""
    if outcome is None:
        return None
    if not isinstance(outcome, dict):
        raise ValueError("outcome must be a {mode, genre} object")
    mode = outcome.get("mode")
    if mode not in PROJECT_OUTCOME_MODES:
        raise ValueError(f"outcome.mode={mode!r} not in {PROJECT_OUTCOME_MODES}")
    out: dict = {"mode": mode}
    genre = outcome.get("genre")
    if genre is not None:
        if not isinstance(genre, str):
            raise ValueError("outcome.genre must be a string (open metadata)")
        out["genre"] = genre
    return out


def build_project(project_id: str, display_name: str, *, kind: str = "project",
                  status: str = "active", owner: Optional[str] = None,
                  outcome: Optional[dict] = None, state: Optional[str] = None,
                  name: Optional[str] = None, label: Optional[str] = None,
                  description: Optional[str] = None) -> dict:
    """A schema-valid `project` record — the bootstrap registration. `uuid`
    is deterministic on project_id (== `project_uuid(project_id)`, the NEW seed), so registering the same
    project again supersedes its record. `outcome` is `{mode, genre?}` (mode closed); `state` is one of the
    promoted lifecycle modes (forming→active→complete→preserved).

    `kind` defaults to `"project"` — the GENERIC / ungraduated kind. The graduation species (`application`,
    `skill`, `service`, `platform`, `system`) are always set EXPLICITLY by the caller that graduates the
    project; a bare `build_project()` must never file a record claiming to be a published application."""
    if kind not in PROJECT_KINDS:
        raise ValueError(f"kind={kind!r} not in {PROJECT_KINDS}")
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    outcome = _validate_outcome(outcome)
    if state is not None and state not in PROJECT_STATES:
        raise ValueError(f"state={state!r} not in {PROJECT_STATES}")
    yobj: dict = {
        "ytype": PROJECT_YTYPE, "ytype_label": "Project",
        "name": name or project_id, "label": label or name or display_name,
        "description": description or f"project {project_id} ({display_name}) [{kind}/{status}]",
        "uuid": project_uuid(project_id), "graph": [],
        "project_id": project_id, "display_name": display_name, "kind": kind, "status": status,
    }
    if owner is not None:
        yobj["owner"] = owner
    if outcome is not None:
        yobj["outcome"] = outcome
    if state is not None:
        yobj["state"] = state
    return yobj


def build_application(app_id: str, display_name: str, *, kind: str = "application",
                      status: str = "active", owner: Optional[str] = None,
                      name: Optional[str] = None, label: Optional[str] = None,
                      description: Optional[str] = None) -> dict:
    """DEPRECATED — the LEGACY `application` registration record (`/ytypes/application/`, legacy
    uuid seed). Kept working unchanged so pre-rename callers + tests + live records keep resolving; new code
    should call `build_project()`. `uuid` is deterministic on app_id (== `app_uuid(app_id)`)."""
    if kind not in PROJECT_KINDS:
        raise ValueError(f"kind={kind!r} not in {PROJECT_KINDS}")
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    yobj: dict = {
        "ytype": APPLICATION_YTYPE, "ytype_label": "Application",
        "name": name or app_id, "label": label or name or display_name,
        "description": description or f"application {app_id} ({display_name}) [{kind}/{status}]",
        "uuid": app_uuid(app_id), "graph": [],
        "app_id": app_id, "display_name": display_name, "kind": kind, "status": status,
    }
    if owner is not None:
        yobj["owner"] = owner
    return yobj


def build_book_registration(book_uuid: str, channel_id: int, project_id: Optional[str] = None, *,
                            purpose: str = "", status: str = "active", name: Optional[str] = None,
                            label: Optional[str] = None, description: Optional[str] = None,
                            app_id: Optional[str] = None, origin_request: Optional[str] = None,
                            origin_requester: Optional[str] = None) -> dict:
    """A schema-valid `book_registration` — a book's ownership by a project. `uuid` is deterministic on
    book_uuid (ONE owning project per book; re-filing re-attributes). Carries the canonical `project_id` +
    derived `project_uuid` AND — for migration compat — mirrors the legacy `app_id`/`app_uuid`
    so existing ledger joins keep working (Phase 4 drops the mirror). The owning id may be passed
    positionally as `project_id` or by the legacy `app_id` keyword; one is required.

    `origin_request` (optional) records the uuid of the governance REQUEST this book fulfilled — the
    dedup key a `create_book` fulfilment resolves before provisioning, so an at-least-once re-drive of
    the same approved request ADOPTS this book instead of minting a second one (a request's uuid is the
    only identity stable across drives: a project legitimately owns many books of the same purpose).

    `origin_requester` (optional, stamped alongside `origin_request`) records WHOM the request created the
    book for. The dedup read matches on `origin_request` alone and used to prove only that the artifact
    exists, so adoption entitlement had to be inferred from project OWNERSHIP — which broke the moment
    non-owner members could pass `create_book`'s gate (a member's own re-drive would be refused, or every
    member would be entitled to every member's book). With the requester on the record, adoption is exactly
    "the same request, re-driven": entitlement is `origin_requester == requester`, nothing wider."""
    pid = project_id if project_id is not None else app_id
    if not book_uuid:
        raise ValueError("a book_registration needs a book_uuid")
    if not isinstance(channel_id, int):
        raise ValueError("a book_registration needs an integer channel_id")
    if not pid:
        raise ValueError("a book_registration needs a project_id — a book must belong to a project")
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    reg = {
        "ytype": BOOK_REGISTRATION_YTYPE, "ytype_label": "Book Registration",
        "name": name or book_uuid, "label": label or f"{pid}:{book_uuid[:8]}",
        "description": description or f"book {book_uuid} (ch{channel_id}) belongs to project {pid}",
        "uuid": str(uuid5(_REG_NS, f"book_registration:{book_uuid}")), "graph": [],
        "book_uuid": book_uuid, "channel_id": int(channel_id),
        "project_id": pid, "project_uuid": project_uuid(pid),
        "app_id": pid, "app_uuid": app_uuid(pid),  # compat mirror (Phase 4 drops)
        "purpose": purpose, "status": status,
    }
    if origin_request:
        reg["origin_request"] = origin_request
    if origin_requester:
        reg["origin_requester"] = origin_requester
    return reg


def find_registration_by_origin_request(inv: Any, project_id: str, origin_request: str) -> Optional[dict]:
    """The ACTIVE `book_registration` under `project_id` that records `origin_request` as the request it
    fulfilled — THE at-least-once dedup read, and the only reason `origin_request` is written (above).
    None when nothing recorded that request (including every older registration: they carry no
    `origin_request`, so they can never be adopted by accident).

    Registrations are scanned under BOTH derived project uuids (`project_uuid_candidates`: the new
    `project:` seed and the legacy `application:` seed) and deduped by book_uuid, so a pre-rename ledger
    still resolves.

    Lives HERE, beside `build_book_registration`, because the read and the write must agree on the match
    and there is now more than one adopter: the custodian's `create_book` tooling and
    `bootstrap.share_folder`. `inv` is anything with `list_book_registrations(project_uuid)` — the
    duck-type both call sites already fake in tests.

    A MATCH PROVES THE ARTIFACT EXISTS, NEVER THAT THE CALLER OWNS IT. A request uuid is not a secret
    (an operator seated on the request book can read other principals' fulfilled uuids), so a caller that
    hands out coordinates or a content key on the strength of this must run its own entitlement gate
    first — `governance._entitled_to_adopt`, review finding F2."""
    seen: set = set()
    for pu in project_uuid_candidates(project_id):
        for r in inv.list_book_registrations(pu):
            bu = r.get("book_uuid")
            if not bu or bu in seen:
                continue
            seen.add(bu)
            if r.get("origin_request") == origin_request and r.get("status", "active") == "active":
                return r
    return None


PROJECT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "project", "label": "Project",
    "description": "A project registered on a custodian — the owning entity for books + infra, and the "
                   "general unit of directed work toward an outcome (an application is one outcome species). "
                   "Carries outcome = mode (closed: install|deploy|acquire|fork) × genre (open) and a "
                   "promoted state lifecycle (forming→active→complete→preserved).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"project_id": {"type": "string"}, "display_name": {"type": "string"},
                              "kind": {"type": "string"}, "status": {"type": "string"},
                              "owner": {"type": "string"},
                              "outcome": {"type": "object",
                                          "properties": {"mode": {"type": "string",
                                                                  "x:enum": list(PROJECT_OUTCOME_MODES)},
                                                         "genre": {"type": "string"}},
                                          "required": ["mode"]},
                              "state": {"type": "string", "x:enum": list(PROJECT_STATES)}},
               "required": ["project_id", "display_name", "kind", "status"]},
}

APPLICATION_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "application", "label": "Application",
    "description": "DEPRECATED — the legacy application registration; superseded by `project`. "
                   "Kept so pre-rename records still resolve.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"app_id": {"type": "string"}, "display_name": {"type": "string"},
                              "kind": {"type": "string"}, "status": {"type": "string"},
                              "owner": {"type": "string"}},
               "required": ["app_id", "display_name", "kind", "status"]},
}

# `$version` 1.1.0 adds `origin_request`; 1.2.0 adds `origin_requester`. THE BUMP IS LOAD-BEARING, not
# decoration: a ledger provisioned by an older build holds the older doc in its OWN `/.ytypes/`, and
# `Databook.file_record` validates strict (`additionalProperties: False`) against THAT copy — so without the
# bump the first registration carrying the new property is REJECTED on every existing custodian ledger
# (exactly how `origin_request` broke). `Inventory.ensure_book_registration_type` (via
# `book_local_types.local_type_state`) compares versions and upgrades the book's copy in place. Bump
# the MINOR on every added property; never remove one without a MAJOR + a migration.
BOOK_REGISTRATION_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.2.0",
    "$role": "type-definition", "name": "book_registration", "label": "Book Registration",
    "description": "Records which project a mnembook belongs to — every book has an owning project. Carries "
                   "project_id/project_uuid (canonical) and mirrors app_id/app_uuid (compat, Phase 4 drops). "
                   "1.1.0 adds origin_request — the governance request uuid this book fulfilled; 1.2.0 adds "
                   "origin_requester — whom that request created the book for (the adoption entitlement).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"book_uuid": {"type": "string"}, "channel_id": {"type": "integer"},
                              "project_id": {"type": "string"}, "project_uuid": {"type": "string"},
                              "app_id": {"type": "string"}, "app_uuid": {"type": "string"},
                              "purpose": {"type": "string"}, "status": {"type": "string"},
                              "origin_request": {"type": "string"},
                              "origin_requester": {"type": "string"}},
               "required": ["book_uuid", "channel_id", "project_id", "project_uuid", "status"]},
}


def project_id_of(record: Any) -> Optional[str]:
    """The owning project id of a `project`/`application` record OR a `book_registration` — compat reader
    that accepts the new `project_id` or the legacy `app_id`."""
    return record.get("project_id") or record.get("app_id")


def normalize_project(record: dict) -> dict:
    """Read a legacy `application` record AS a `project` — surface `project_id`/`project_uuid` from the
    legacy `app_id`/`uuid`. Idempotent on a native `project` record (returns a shallow copy)."""
    out = dict(record)
    if "project_id" not in out and record.get("app_id") is not None:
        out["project_id"] = record["app_id"]
    if "project_uuid" not in out:
        out["project_uuid"] = record.get("app_uuid") or record.get("uuid")
    return out


def books_by_app(registrations: Any) -> dict:
    """Roll `book_registration` records into `{project_id: [registration, …]}` — the "what books does each
    project own" view. Keyed by the compat project id (new `project_id` or legacy `app_id`). Retired
    registrations are included (filter on status if you want only live)."""
    out: dict = {}
    for r in registrations:
        out.setdefault(project_id_of(r), []).append(r)
    return out


def unattributed_books(all_channels: Any, registrations: Any) -> list:
    """Books that EXIST (on-chain channels) but have NO active registration — the orphans to close. `all_channels`
    is an iterable of `(channel_id, book_uuid)`; a book is attributed iff some active registration names it."""
    # Tolerant of a malformed registration (`.get`, skip when it names no book) — the orphan audit must
    # not crash mid-scan on one incomplete record; `books_by_app` is equally tolerant.
    owned = {r.get("book_uuid") for r in registrations
             if r.get("status", "active") == "active" and r.get("book_uuid")}
    return [{"channel_id": c, "book_uuid": b} for c, b in all_channels if b not in owned]
