"""The `product` yType — the BOOK-LOCAL record that DECOUPLES what a thing IS from what it's CALLED.
The naming/branding manifest, the twin of `domain_mapping`:
a book-local type in the custodian's `/.ytypes/`, records in their own `products/` area (alongside,
never inside, the 7 infra folders — the census ignores it).

**The load-bearing idea is DECOUPLING.** A product has a STABLE `product_id` (e.g. `PLAT-2`) that
NEVER changes — it is the anchor code / skills / on-chain records reference. Everything human-facing —
the `display_name` (the brand, e.g. `Live`), the `host` (the public URL, resolved via the linked
`domain_mapping`), the `tagline` — is FREELY changeable. So a rebrand is a ONE-RECORD SUPERSEDE (edit
the record keyed on the unchanged `product_id`), not a codebase-wide find-and-replace. That is the whole
point: what a thing IS (its id + resource) is decoupled from what it's CALLED (its display name/host).

Contrast with `domain_mapping`: a mapping's identity is the HOST and a mainnet host is FROZEN
permanently — because a *published URL* is a promise. A product's identity is the `product_id` and its
name is DELIBERATELY renamable — because a *brand name* is not frozen. So there is **NO permanence gate
here**: renaming is cheap, on purpose. (A mainnet HOST the product points at is still frozen — but that
rule lives on the `domain_mapping`, where it belongs; the product just carries the host string + notes
the link.)
"""
from __future__ import annotations

import re
from typing import Optional
from uuid import UUID, uuid5

PRODUCT_YTYPE = "/ytypes/product/"
PRODUCT_FOLDER = "products"
_UUID_NAMESPACE = UUID("b3d5f709-2c81-4a6e-9f04-1e7c8a5d3b62")

# lifecycle — a product is `active` (a live brand) or `retired` (kept, append-only — a product record is
# never hard-deleted, so the history of what a stable id was ever called survives). A closed vocab,
# re-checked at build (the x:enum-is-unenforced discipline: never trusted from the schema alone).
STATUSES = ("active", "retired")

# A sane product_id shape: an UPPERCASE family prefix + `-` + a number (e.g. PLAT-2, SKL-6, APP-1). This
# is the STABLE decoupling anchor, so it must be a stable, code-safe token — NOT a display name. Kept
# deliberately loose (a family of uppercase letters, then -N) so any tier/family fits, but strict enough
# to reject a display name ("Live") or a URL slugged in by mistake.
_PRODUCT_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")


PRODUCT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "product",
    "label": "Product",
    "description": (
        "A named product/brand the custodian runs, recorded in its inventory book — the naming manifest "
        "that DECOUPLES identity from name. product_id is the STABLE identity (the record's uuid5 is on "
        "it) — it NEVER changes and is what code / skills / on-chain records reference. display_name is "
        "the human/brand name (e.g. Live) and is FREELY changeable; host is the public URL (should match "
        "a domain_mapping.host — kept a string, the link is by value); tagline is optional; status is "
        "active/retired. A rename is a ONE-RECORD supersede keyed on the unchanged product_id — NOT a "
        "code sweep. No permanence gate: renaming is cheap, on purpose (a mainnet host it points at is "
        "frozen on the domain_mapping, not here). Book-local + per-custodian — no global schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "product_id": {"type": "string",
                           "description": "The STABLE identity (the record's uuid5 is on this) — e.g. "
                                          "PLAT-2. NEVER changes; it is the decoupling anchor code / "
                                          "skills / records reference INSTEAD of the display name or "
                                          "URL. Shape: an uppercase family prefix + -N (PLAT-2, SKL-6)."},
            "display_name": {"type": "string",
                             "description": "The human/brand name (e.g. Live) — FREELY changeable. A "
                                            "rename supersedes this record in place (same product_id "
                                            "uuid5), so code never moves."},
            "resource_id": {"type": "string",
                            "description": "What realizes the product — a cloudrun_service provider_ref "
                                           "or a book_uuid. The concrete thing the stable id names."},
            "host": {"type": "string",
                     "description": "Optional — the public host (SHOULD match a domain_mapping.host; "
                                    "kept a string, the link is by value). The domain_mapping is the "
                                    "AUTHORITY over the URL (and its permanence); this just carries it."},
            "tagline": {"type": "string",
                        "description": "Optional — a short brand tagline. Freely changeable."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "active (a live brand) or retired (kept — append-only; a product "
                                      "record is never hard-deleted, so the naming history survives)."},
            "created_at": {"type": "string",
                           "description": "ISO date/datetime the product record was authored."},
        },
        "required": ["product_id", "display_name", "resource_id", "status"],
    },
}


def build_product(product_id: str, display_name: str, resource_id: str, *,
                  status: str = "active", host: Optional[str] = None,
                  tagline: Optional[str] = None, created_at: Optional[str] = None,
                  name: Optional[str] = None, label: Optional[str] = None,
                  description: Optional[str] = None) -> dict:
    """A schema-valid `product` yObj. The closed `status` vocabulary is checked HERE at build time (and
    re-checked by the strict gate at filing). `product_id` must match the stable-token shape (an uppercase
    family + `-N`, e.g. `PLAT-2`) — a `ValueError` otherwise (it must not be a display name or a URL).
    `display_name` + `resource_id` are required. `uuid` is a deterministic uuid5 of the `product_id`, so
    re-filing the SAME product_id with a new display_name/host/tagline SUPERSEDES its record — the
    cheap-rename payoff (the identity is the id, not the name)."""
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    pid = (product_id or "").strip()
    if not _PRODUCT_ID_RE.match(pid):
        raise ValueError(f"product_id {product_id!r} is not a stable id (want an uppercase family + -N, "
                         f"e.g. PLAT-2) — it must be a code-safe anchor, not a display name or URL")
    if not display_name:
        raise ValueError("a product needs its display_name (the human/brand name)")
    if not resource_id:
        raise ValueError("a product needs its resource_id (what realizes it)")
    yobj: dict = {
        "ytype": PRODUCT_YTYPE,
        "ytype_label": "Product",
        "name": name or pid,
        "label": label or display_name,
        "description": description or f"{pid}: {display_name} ({status})",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"product:{pid}")),
        "product_id": pid,
        "display_name": display_name,
        "resource_id": resource_id,
        "status": status,
        "graph": [],
    }
    for k, v in (("host", host), ("tagline", tagline), ("created_at", created_at)):
        if v is not None:
            yobj[k] = v
    return yobj
