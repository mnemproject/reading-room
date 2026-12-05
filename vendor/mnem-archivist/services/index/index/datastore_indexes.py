"""The Datastore composite indexes this service declares (`deploy/index.yaml`), and the rule for which
queries need one — so the in-memory fake REFUSES a query production would refuse.

Real Datastore answers a query whose shape has no SERVING composite index with a 400 ("no matching index
found"), at run time, on the one backend no unit test reaches. A fake that answers every shape lets a
repository ship a query nobody declared, and the first symptom is an error page in production. So
`InMemoryDatastore` checks each query against the declared indexes with the rule below and raises
`MissingCompositeIndex` exactly where Datastore would.

THE RULE (Datastore's built-in indexes, docs "Index configuration"): a query is served WITHOUT a composite
when it has no sort order and no inequality (equality and ancestor filters only — Datastore merge-joins the
built-in single-property indexes), or when it has no ancestor, no equality filter, and one sort order on a
single property (its inequality, if any, on that same property). Every other shape needs a composite whose
ANCESTOR flag matches, whose leading properties are exactly the equality-filtered ones (in any order), and
whose remaining properties are exactly the query's sort orders, in order, with their DIRECTIONS. Direction
and ancestor are part of the index: an `asc` index does not serve a `desc` sort, and an `ancestor: yes`
index does not serve an ancestor-less query.

The parser reads the gcloud `index.yaml` shape and nothing more (`indexes:` → `- kind:` / `ancestor:` /
`properties:` → `- name:` / `direction:`), because the services that use the fake (content, bootstrap)
carry no YAML library. A test pins it against `yaml.safe_load` where one is installed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Sequence

#: Where the service's declarations live, beside the App Engine `app.yaml`. `gcloud datastore indexes
#: create` reads this file; the fake reads the same one.
DEFAULT_INDEX_YAML = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  "deploy", "index.yaml")


class MissingCompositeIndex(RuntimeError):
    """The query's shape has no declared composite index — what Datastore answers with a 400."""


@dataclass(frozen=True)
class CompositeIndex:
    kind: str
    ancestor: bool
    properties: tuple   # ((name, "asc" | "desc"), ...)


def _value(line: str) -> str:
    return line.split(":", 1)[1].strip().strip("'\"")


def parse_index_yaml(text: str) -> list[CompositeIndex]:
    """The composite indexes an `index.yaml` declares, in file order."""
    out: list[CompositeIndex] = []
    cur: Optional[dict] = None
    prop: Optional[list] = None

    def close() -> None:
        if cur is not None:
            out.append(CompositeIndex(cur["kind"], cur["ancestor"], tuple(tuple(p) for p in cur["props"])))

    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        s = line.strip()
        if not s or s == "indexes:":
            continue
        if s.startswith("- kind:"):
            close()
            cur, prop = {"kind": _value(s[2:]), "ancestor": False, "props": []}, None
        elif s.startswith("ancestor:") and cur is not None:
            cur["ancestor"] = _value(s).lower() in ("yes", "true")
        elif s == "properties:":
            continue
        elif s.startswith("- name:") and cur is not None:
            prop = [_value(s[2:]), "asc"]
            cur["props"].append(prop)
        elif s.startswith("direction:") and prop is not None:
            prop[1] = _value(s).lower()
        else:
            raise ValueError(f"index.yaml: unrecognised line {raw!r}")
    close()
    return out


def load_declared(path: str = DEFAULT_INDEX_YAML) -> Optional[list[CompositeIndex]]:
    """The declared indexes, or None when the file is absent (a vendored copy without `deploy/`)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return parse_index_yaml(fh.read())
    except FileNotFoundError:
        return None


def needs_composite(*, ancestor: bool, equals: Iterable[str], orders: Sequence[tuple]) -> bool:
    """Whether Datastore needs a composite index for this shape (see the module docstring)."""
    equals = list(equals)
    if not orders:
        return False                       # equality + ancestor only: merge-joined built-ins
    if not ancestor and not equals and len(orders) == 1:
        return False                       # one sort on one property: its built-in index
    return True


def find_index(indexes: Iterable[CompositeIndex], *, kind: str, ancestor: bool,
               equals: Iterable[str], orders: Sequence[tuple]) -> Optional[CompositeIndex]:
    """The declared index that serves this shape, or None. `orders` is `((name, descending), ...)`."""
    eq = set(equals)
    want = tuple((n, "desc" if d else "asc") for n, d in orders)
    for idx in indexes:
        if idx.kind != kind or idx.ancestor != ancestor or len(idx.properties) != len(eq) + len(want):
            continue
        lead, tail = idx.properties[:len(eq)], idx.properties[len(eq):]
        if {n for n, _d in lead} == eq and tail == want:
            return idx
    return None


def recommended(kind: str, *, ancestor: bool, equals: Iterable[str], orders: Sequence[tuple]) -> str:
    """The `index.yaml` entry that would serve the shape — what the refusal names, as Datastore does."""
    lines = [f"- kind: {kind}"] + (["  ancestor: yes"] if ancestor else []) + ["  properties:"]
    for n in sorted(equals):
        lines.append(f"  - name: {n}")
    for n, d in orders:
        lines.append(f"  - name: {n}" + ("\n    direction: desc" if d else ""))
    return "\n".join(lines)


def require(indexes: Optional[Iterable[CompositeIndex]], *, kind: str, ancestor: bool,
            equals: Mapping | Iterable[str], orders: Sequence[tuple]) -> Optional[CompositeIndex]:
    """The serving index for the shape; raises `MissingCompositeIndex` when one is needed and none is
    declared. `indexes=None` checks nothing (no declarations to check against)."""
    if indexes is None or not needs_composite(ancestor=ancestor, equals=equals, orders=orders):
        return None
    idx = find_index(indexes, kind=kind, ancestor=ancestor, equals=equals, orders=orders)
    if idx is None:
        raise MissingCompositeIndex(
            "no matching index found. recommended index is:\n"
            + recommended(kind, ancestor=ancestor, equals=equals, orders=orders))
    return idx
