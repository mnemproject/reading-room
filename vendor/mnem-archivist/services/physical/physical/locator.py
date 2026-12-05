"""Custody/containment graph — the universal locator.

Assets (keys, nodes, content, machines, devices, storage, places) are linked by **custody edges**,
each of which *locates* its subject:
    key     --sealed_on-->   device/machine
    node    --runs_on-->     machine
    content --stored_on-->   storage
    any     --within-->      place
`locate(x)` follows the chain of locating edges to its terminal; "where is X?" always terminates at
a place when custody is complete. Stdlib only; an asset has at most one locating edge; cycles raise.

(The architecture flags the predicate vocabulary as a gap — a future YIP would formalize a `custody:`
namespace; here we model the four locating predicates directly.)
"""
from __future__ import annotations

from typing import Optional

LOCATING_PREDICATES = ("sealed_on", "runs_on", "stored_on", "within")


class CustodyError(Exception):
    pass


class CustodyGraph:
    def __init__(self) -> None:
        self._kind: dict[str, str] = {}              # asset_id -> kind
        self._loc: dict[str, tuple[str, str]] = {}   # subject -> (predicate, object)

    def add_asset(self, asset_id: str, kind: str) -> None:
        if not asset_id or not asset_id.strip():
            raise CustodyError("asset_id required")
        self._kind[asset_id] = kind

    def add_edge(self, subject: str, predicate: str, obj: str) -> None:
        if predicate not in LOCATING_PREDICATES:
            raise CustodyError(f"unknown locating predicate {predicate!r}; have {LOCATING_PREDICATES}")
        if subject not in self._kind:
            raise CustodyError(f"unknown subject asset {subject!r}")
        if obj not in self._kind:
            raise CustodyError(f"unknown object asset {obj!r}")
        if subject in self._loc:
            raise CustodyError(f"{subject!r} already located (via {self._loc[subject][0]})")
        self._loc[subject] = (predicate, obj)

    def kind_of(self, asset_id: str) -> Optional[str]:
        return self._kind.get(asset_id)

    def locate(self, asset_id: str) -> list[str]:
        """The resolution path from `asset_id` to its terminal asset. Raises on an unknown asset
        or a custody cycle."""
        if asset_id not in self._kind:
            raise CustodyError(f"unknown asset {asset_id!r}")
        path = [asset_id]
        seen = {asset_id}
        cur = asset_id
        while cur in self._loc:
            nxt = self._loc[cur][1]
            if nxt in seen:
                raise CustodyError(f"custody cycle at {nxt!r}")
            path.append(nxt)
            seen.add(nxt)
            cur = nxt
        return path

    def where_is(self, asset_id: str) -> Optional[str]:
        """The terminal asset of the custody chain, or None if `asset_id` has no locating edge."""
        path = self.locate(asset_id)
        return path[-1] if len(path) > 1 else None

    def is_located_at_place(self, asset_id: str) -> bool:
        """True iff the custody chain terminates at a `place` — i.e. custody is complete."""
        terminal = self.where_is(asset_id)
        return terminal is not None and self._kind.get(terminal) == "place"
