"""The location yObj — a PLACE where infrastructure physically lives (the locations/ folder).

A location is the "where" of the custody chain: a rack inside a room inside a site, etc. Nesting is an
authoritative base `graph` edge — `spatial:within` → the parent location — never a scalar field (the
reverse "contains" is derived at read time). storage records point at a location with their own
`spatial:within` edge; a location chain (rack → site) lets a remount answer "where do I physically go to
fetch this medium?".

storage ≠ location: storage holds bytes; a location is a place. Pure builder returning a schema-valid
`/ytypes/location/` (1.0.0) yObj with base's required fields; x:enum vocabularies enforced here.
"""
from __future__ import annotations

import re
from typing import Optional
from uuid import UUID, uuid5

from .tree import yobj_kuri

LOCATION_YTYPE = "/ytypes/location/"

# location 1.0.0 x:enum vocabularies
PLACE_KINDS = ("rack", "room", "site", "datacenter", "safe", "region", "zone", "other")
PROVIDERS = ("gcp", "aws", "azure", "on-prem", "other")

WITHIN = "spatial:within"          # → the parent location this place nests in

_LOCATION_UUID_NAMESPACE = UUID("7b1e9d20-6a3c-4f81-b2e5-3d4c5e6f7081")
_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_name(s: str) -> str:
    return _NAME_RE.sub("_", s).strip("_") or "location"


def _leaf_label(path: str) -> str:
    seg = path.rstrip("/").split("/")[-1]
    return seg[:-5] if seg.endswith(".yobj") else seg or path


def build_location(place_kind: str, *, within: Optional[str] = None, postal_address: Optional[str] = None,
                   provider: Optional[str] = None, name: Optional[str] = None,
                   label: Optional[str] = None, description: Optional[str] = None,
                   uuid: Optional[str] = None) -> dict:
    """Build a schema-valid `/ytypes/location/` (1.0.0) yObj for a physical/logical place.

    `place_kind` — rack | room | site | datacenter | safe | region | zone | other (type-required).
    `within`     — the parent location's lookup path → a `spatial:within` edge (the location chain).
    `label`/`name` — human label (e.g. "rack 73"); `uuid` defaults to a deterministic uuid5 of the label.

    Raises ValueError on an out-of-vocabulary enum value (jsonschema can't — x:enum is a hint)."""
    if place_kind not in PLACE_KINDS:
        raise ValueError(f"place_kind={place_kind!r} not in {PLACE_KINDS}")
    if provider is not None and provider not in PROVIDERS:
        raise ValueError(f"provider={provider!r} not in {PROVIDERS}")

    graph = []
    if within:
        graph.append({"predicate": WITHIN, "ytype": LOCATION_YTYPE, "ytype_label": "Location",
                      "yobj": within, "yobj_label": _leaf_label(within)})

    key = label or name or place_kind
    yobj = {
        "ytype": LOCATION_YTYPE,
        "ytype_label": "Location",
        "name": _safe_name(name or label or place_kind),
        "label": label or place_kind,
        "description": description or f"{place_kind} location.",
        "uuid": uuid or str(uuid5(_LOCATION_UUID_NAMESPACE, f"location:{key}")),
        "place_kind": place_kind,
        "graph": graph,
    }
    if postal_address is not None:
        yobj["postal_address"] = postal_address
    if provider is not None:
        yobj["provider"] = provider
    return yobj


def location_kuri(location_yobj: dict) -> str:
    """The content address of a location yObj — `blake3://<hash>`."""
    return yobj_kuri(location_yobj)
