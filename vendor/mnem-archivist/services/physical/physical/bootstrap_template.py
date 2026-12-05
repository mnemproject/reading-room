"""The `bootstrap_template` yType — the BOOK-LOCAL record that names a custodian's forkable APP TEMPLATE
(the default source `Stack.fork_book` copies when a new app is created with no explicit source).

A custodian creates one or more bootstrap-template books (`Stack.create_template_app`), each seeded
schema-first: book-local yTypes (the data-model CORE), the development SKILLS (skills-in-the-template), and
a starter app manifest. This record — filed in the custodian's inventory, alongside `product` /
`domain_mapping` (never inside the 7 infra folders) — points at that template book by its coordinates so
the app-creator can resolve + fork it. WHICH template is the DEFAULT is named on the custodian principal
(`principal.default_bootstrap_template` → a `template_id`), mirroring how `default_domain` names the default
apex — a one-field pointer, not a flag scattered across records.

Identity is the STABLE `template_id` (the record's uuid5 is on it), so re-filing the same id SUPERSEDES its
record in place (e.g. pointing it at a newer template book after the custodian re-seeds) — the version trail
is the history. No permanence gate: a template is a dev convenience, freely repointable/retirable.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID, uuid5

BOOTSTRAP_TEMPLATE_YTYPE = "/ytypes/bootstrap_template/"
BOOTSTRAP_TEMPLATE_FOLDER = "bootstrap_templates"
_UUID_NAMESPACE = UUID("c4f6a812-7b93-4d5e-a0c1-2f3e4d5c6b7a")

# active (a live, forkable template) or retired (kept — append-only, so the history of what templates a
# custodian offered survives). Closed vocab, re-checked at build (x:enum-is-unenforced discipline).
STATUSES = ("active", "retired")

BOOTSTRAP_TEMPLATE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "bootstrap_template",
    "label": "Bootstrap Template",
    "description": (
        "A custodian's forkable app TEMPLATE, recorded in its inventory book — points (by coordinates) at a "
        "seeded template book that new apps fork from (Stack.fork_book). template_id is the STABLE identity "
        "(the uuid5 is on it); display_name is human; source_book_uuid + source_channel_id are the fork "
        "source; status is active/retired. The custodian's DEFAULT template is named on the principal "
        "(default_bootstrap_template → template_id), like default_domain. Re-filing the same template_id "
        "SUPERSEDES in place (repoint it at a re-seeded book). Book-local + per-custodian; no global schema, "
        "no YIP; no permanence gate (a template is a dev convenience, freely repointable)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "template_id": {"type": "string",
                            "description": "The STABLE identity (the record's uuid5 is on this) — a code-safe "
                                           "token like 'starter' or 'blog'. Referenced by the principal's "
                                           "default_bootstrap_template. NEVER changes; repointing supersedes."},
            "display_name": {"type": "string", "description": "Human name for the template."},
            "source_book_uuid": {"type": "string",
                                 "description": "The template BOOK's uuid — the fork source (Stack.fork_book "
                                                "copies its whole content tree into a new app book)."},
            "source_channel_id": {"type": "integer",
                                  "description": "The template book's channel id (paired with source_book_uuid "
                                                 "for the fork)."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "active (a live, forkable template) or retired (kept — append-only)."},
            "created_at": {"type": "string", "description": "ISO date/datetime the record was authored."},
        },
        "required": ["template_id", "display_name", "source_book_uuid", "source_channel_id", "status"],
    },
}


def build_bootstrap_template(template_id: str, display_name: str, source_book_uuid: str,
                             source_channel_id: int, *, status: str = "active",
                             created_at: Optional[str] = None, name: Optional[str] = None,
                             label: Optional[str] = None, description: Optional[str] = None) -> dict:
    """A schema-valid `bootstrap_template` yObj. Closed `status` checked here + re-checked by the strict
    gate at filing. `uuid` is a deterministic uuid5 of the STABLE `template_id`, so re-filing the same id
    supersedes its record (repoint the template at a re-seeded book)."""
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    if not template_id:
        raise ValueError("a bootstrap_template needs a template_id (the stable identity)")
    if not display_name:
        raise ValueError("a bootstrap_template needs a display_name")
    if not source_book_uuid:
        raise ValueError("a bootstrap_template needs its source_book_uuid (the fork source)")
    if not isinstance(source_channel_id, int):
        raise ValueError("a bootstrap_template needs an integer source_channel_id")
    yobj: dict = {
        "ytype": BOOTSTRAP_TEMPLATE_YTYPE, "ytype_label": "Bootstrap Template",
        "name": name or template_id, "label": label or name or display_name,
        "description": description or f"bootstrap template {template_id} ({display_name}) → "
                                     f"{source_book_uuid} [{status}]",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"bootstrap_template:{template_id}")),
        "graph": [],
        "template_id": template_id, "display_name": display_name,
        "source_book_uuid": source_book_uuid, "source_channel_id": source_channel_id, "status": status,
    }
    if created_at is not None:
        yobj["created_at"] = created_at
    return yobj


def resolve_default_template(principal_yobj: dict, templates: list) -> "tuple[str, int] | None":
    """Resolve the custodian's DEFAULT fork source → `(source_book_uuid, source_channel_id)`, or None.
    Given the custodian PRINCIPAL yObj + its `bootstrap_template` records (from
    `PrincipalBook.list_bootstrap_templates`), returns the coordinates of the ACTIVE record whose
    `template_id` equals the principal's `default_bootstrap_template` (`principal.principal_default_bootstrap_
    template`). The app-creator forks these coords (`Stack.fork_book`) when a new app names no explicit
    source; None means no default is configured (or it's missing/retired) — the caller then prompts for a
    source rather than guessing."""
    from content.principal import principal_default_bootstrap_template

    tid = principal_default_bootstrap_template(principal_yobj)
    if not tid:
        return None
    for t in (templates or []):
        if t.get("template_id") == tid and t.get("status") == "active":
            return t["source_book_uuid"], int(t["source_channel_id"])
    return None
