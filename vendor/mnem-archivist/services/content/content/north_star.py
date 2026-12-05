"""The north_star yObj (yettagam `/ytypes/north_star/` 1.0.0) — the goal a book is run toward.

Project mode: every book is a project run toward a north star. The north star is
the single intention everything in the book accretes toward — one per book, the defining object. Its
`disposition` is descriptive, not structural: generative (make what isn't yet) and custodial (preserve what
is) are reached the same way. Pure builder (like service/device/…) returning a schema-valid yObj carrying
base's required fields (incl. `uuid`), so it validates against the resolved (base ⊕ north_star) schema. The
x:enum vocabularies are HINTS jsonschema won't enforce, so the builder enforces them.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID, uuid5

NORTH_STAR_YTYPE = "/ytypes/north_star/"

# north_star 1.0.0 x:enum vocabularies
DISPOSITIONS = ("generative", "custodial")
KINDS = ("terminal", "perpetual")
CAPTURE_CADENCES = ("continuous", "deliberate")

_NORTH_STAR_UUID_NAMESPACE = UUID("7c0e1a2b-3d4e-4f50-8a61-2b3c4d5e6f70")


def build_north_star(outcome: str, *, name: str = "north-star", disposition: Optional[str] = None,
                     kind: Optional[str] = None, capture_cadence: Optional[str] = None,
                     definition_of_done: Optional[list] = None, constraints: Optional[list] = None,
                     label: Optional[str] = None, description: Optional[str] = None,
                     uuid: Optional[str] = None) -> dict:
    """Build a schema-valid `/ytypes/north_star/` (1.0.0) record.

    `outcome` — what success looks like, in prose (the only type-required field). `disposition` ∈
    {generative, custodial}; `kind` ∈ {terminal, perpetual}; `capture_cadence` ∈ {continuous, deliberate}
    (all optional x:enum hints, enforced here). `definition_of_done` — a list of verifiable criterion
    strings (stored as `[{"criterion": …}]`). `constraints` — a list of free-form constraint strings.
    `uuid` (base-required) defaults to a deterministic uuid5 of the outcome.

    Raises ValueError on an empty outcome or an out-of-vocabulary enum value."""
    if not str(outcome or "").strip():
        raise ValueError("north_star requires an outcome")
    for field, value, allowed in (("disposition", disposition, DISPOSITIONS), ("kind", kind, KINDS),
                                  ("capture_cadence", capture_cadence, CAPTURE_CADENCES)):
        if value is not None and value not in allowed:
            raise ValueError(f"{field}={value!r} not in {allowed}")

    yobj: dict = {
        "ytype": NORTH_STAR_YTYPE,
        "ytype_label": "North Star",
        "name": name,
        "label": label or (outcome[:77] + "..." if len(outcome) > 80 else outcome),
        "description": description or outcome,
        "uuid": uuid or str(uuid5(_NORTH_STAR_UUID_NAMESPACE, f"north_star:{outcome}")),
        "graph": [],
        "outcome": outcome,
    }
    if disposition is not None:
        yobj["disposition"] = disposition
    if kind is not None:
        yobj["kind"] = kind
    if capture_cadence is not None:
        yobj["capture_cadence"] = capture_cadence
    if definition_of_done:
        yobj["definition_of_done"] = [{"criterion": c} for c in definition_of_done]
    if constraints:
        yobj["constraints"] = list(constraints)
    return yobj
