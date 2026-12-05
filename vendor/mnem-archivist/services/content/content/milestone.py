"""The milestone yObj (yettagam `/ytypes/milestone/` 1.0.0) — a named target state toward a north star.

A milestone is an INSTANCE (a project has many — 'script lock', 'all media ingested'), defined by a
verifiable predicate over the book. It marks progress, its completion is anchored (`completion_anchor`) for
an immutable history, and reaching it can unlock the next slice of structure. Pure builder returning a
schema-valid yObj carrying base's required fields, so it validates against the resolved (base ⊕ milestone)
schema. The x:enum `status` is a HINT jsonschema won't enforce, so the builder enforces it.
"""
from __future__ import annotations

import re
from typing import Optional
from uuid import UUID, uuid5

MILESTONE_YTYPE = "/ytypes/milestone/"

# milestone 1.0.0 x:enum vocabulary
STATUSES = ("pending", "met", "superseded")

_MILESTONE_UUID_NAMESPACE = UUID("6b5a4938-2716-4f50-8c3d-1e2f3a4b5c6d")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", str(text).lower()).strip("-") or "milestone"


def build_milestone(target: str, *, name: Optional[str] = None, predicate: Optional[str] = None,
                    status: Optional[str] = None, sequence: Optional[int] = None,
                    completion_anchor: Optional[str] = None, label: Optional[str] = None,
                    description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a schema-valid `/ytypes/milestone/` (1.0.0) record.

    `target` — the state this milestone represents, named plainly (the only type-required field).
    `predicate` — the verifiable, checkable condition over the book that defines completion. `status` ∈
    {pending, met, superseded} (optional x:enum hint, enforced here). `sequence` — an ordering hint.
    `completion_anchor` — a content/chain reference attesting completion. `name` defaults to a slug of the
    target; `uuid` (base-required) defaults to a deterministic uuid5 of the target.

    Raises ValueError on an empty target or an out-of-vocabulary status."""
    if not str(target or "").strip():
        raise ValueError("milestone requires a target")
    if status is not None and status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    name = name or _slug(target)
    yobj: dict = {
        "ytype": MILESTONE_YTYPE,
        "ytype_label": "Milestone",
        "name": name,
        "label": label or target,
        "description": description or predicate or target,
        "uuid": uuid or str(uuid5(_MILESTONE_UUID_NAMESPACE, f"milestone:{target}")),
        "graph": [],
        "target": target,
    }
    if predicate is not None:
        yobj["predicate"] = predicate
    if status is not None:
        yobj["status"] = status
    if sequence is not None:
        yobj["sequence"] = sequence
    if completion_anchor is not None:
        yobj["completion_anchor"] = completion_anchor
    return yobj
