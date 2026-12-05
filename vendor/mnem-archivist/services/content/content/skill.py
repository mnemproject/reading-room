"""The skill yObj (yettagam `/ytypes/skill/` 1.0.0) — a capability installed into a book.

A skill is the descriptor for a mirrored agent-skill bundle (instructions + scripts + resources) that turns
the book's content into an artifact — the book carries its own tooling. `role` gives composition: skills
that produce, constrain, or verify. `origin` carries provenance-of-source so a runtime can decide trust
before executing. Pure builder returning a schema-valid yObj carrying base's required fields, so it
validates against the resolved (base ⊕ skill) schema. The x:enum `role` is a HINT jsonschema won't enforce,
so the builder enforces it.
"""
from __future__ import annotations

import re
from typing import Optional
from uuid import UUID, uuid5

SKILL_YTYPE = "/ytypes/skill/"

# skill 1.0.0 x:enum vocabulary
ROLES = ("produce", "constrain", "verify")

_SKILL_UUID_NAMESPACE = UUID("5a4b3c2d-1e0f-4506-8718-293a4b5c6d7e")
_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_name(s: str) -> str:
    return _NAME_RE.sub("-", s).strip("-") or "skill"


def build_skill(name: str, entrypoint: str, *, role: Optional[str] = None,
                skill_version: Optional[str] = None, stages: Optional[list] = None,
                inputs: Optional[list] = None, outputs: Optional[list] = None,
                origin: Optional[dict] = None, license: Optional[str] = None,
                bundle_hash: Optional[str] = None, label: Optional[str] = None,
                description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a schema-valid `/ytypes/skill/` (1.0.0) record.

    `name` — the skill's identity (e.g. 'frontend-slides'). `entrypoint` — path within the bundle to the
    entry document, e.g. SKILL.md (the only type-required field). `role` ∈ {produce, constrain, verify}
    (optional x:enum hint, enforced here). `skill_version`/`stages`/`inputs`/`outputs`/`origin`/`license`/
    `bundle_hash` — optional descriptor fields. `uuid` (base-required) defaults to a deterministic uuid5 of
    name+entrypoint.

    Raises ValueError on an empty name/entrypoint or an out-of-vocabulary role."""
    if not str(name or "").strip():
        raise ValueError("skill requires a name")
    if not str(entrypoint or "").strip():
        raise ValueError("skill requires an entrypoint")
    if role is not None and role not in ROLES:
        raise ValueError(f"role={role!r} not in {ROLES}")
    safe = _safe_name(name)
    yobj: dict = {
        "ytype": SKILL_YTYPE,
        "ytype_label": "Skill",
        "name": safe,
        "label": label or name,
        "description": description or f"installed skill {name}",
        "uuid": uuid or str(uuid5(_SKILL_UUID_NAMESPACE, f"skill:{safe}:{entrypoint}")),
        "graph": [],
        "entrypoint": entrypoint,
    }
    for field, value in (("skill_version", skill_version), ("role", role), ("stages", stages),
                         ("inputs", inputs), ("outputs", outputs), ("origin", origin),
                         ("license", license), ("bundle_hash", bundle_hash)):
        if value is not None:
            yobj[field] = value
    return yobj
