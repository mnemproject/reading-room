"""Namespaces: the room's overview, read one level at a time (docs/namespaces-ui-plan.md, U1).

A namespace is a channel that holds channels (Metarium runtime 108; mnem-archivist
docs/namespaces-and-channel-pool-plan.md). The room shows an archive as a TREE of namespaces and lets a
person work in one at a time, so it never lists a whole chain.

UNTIL THE ARCHIVIST SHIPS NAMESPACES (its N1), this service SYNTHESIZES the tree from what the room already
knows — the identity's holdings:

- each project the identity is on becomes a LEAF namespace directly under the root, at `/<project_id>`;
- books whose project is not recorded go under `/(unsorted)`;
- a namespace's REPOS are its code books, its VOLUMES are every other book.

The shapes below are the ones the real tree will answer in, so the overview, the focus page and their
URLs don't change when N1 lands. A synthesized answer says so (`source: "projects"`), because "these are
your projects shown as namespaces" and "this is the namespace tree" are different claims.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

UNSORTED = "(unsorted)"
SOURCE_SYNTH = "projects"

# A namespace path: "/" or "/seg[/seg…]". Segments as path-authority names them, plus the one
# synthesized "(unsorted)". Never all digits — a numeric first segment is a CHANNEL in a metarium:// link
# (the operator, 2026-12-03: links store the channel form and show names; the two must never be confused).
_SEG = re.compile(r"^(?!\d+$)[A-Za-z0-9][A-Za-z0-9._-]*$")


class NamespaceError(ValueError):
    """A path that is malformed or names no namespace this identity can see."""


class BadNamespacePath(NamespaceError):
    """A path no namespace can be called (an API 400, not a 404)."""


def normalize(path: Optional[str]) -> str:
    """'/acme/press/' → '/acme/press'; '' or None → '/'. Refuses what no namespace can be called."""
    raw = (path or "/").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    segs = [s for s in raw.split("/") if s]
    for s in segs:
        if s != UNSORTED and not _SEG.fullmatch(s):
            raise BadNamespacePath(f"not a namespace path segment: {s!r}")
    return "/" + "/".join(segs) if segs else "/"


def _is_code(book: dict) -> bool:
    kind = (book.get("kind") or "").lower()
    purpose = (book.get("purpose") or "").lower()
    return kind == "code book" or purpose == "code"


def _book_row(book: dict) -> dict:
    return {"uuid": book.get("uuid"), "channel": book.get("channel"), "label": book.get("label"),
            "kind": book.get("kind"), "purpose": book.get("purpose"), "has_key": bool(book.get("has_key")),
            "role": "repo" if _is_code(book) else "volume"}


class NamespaceService:
    """Reads the namespace tree of an archive for the identity the room holds there."""

    def __init__(self, holdings: Callable[[str], dict]) -> None:
        # `holdings(archive)` is BookService.holdings — injected so the logic is testable without a chain
        self._holdings = holdings

    # -- the synthesized tree ------------------------------------------------------------------------
    def _tree(self, archive: str) -> dict:
        """{path: namespace} for this archive, synthesized from holdings (see the module docstring)."""
        h = self._holdings(archive) or {}
        nodes: dict[str, dict] = {}
        loose: list = []
        for p in h.get("projects") or []:
            pid = p.get("project_id")
            if not isinstance(pid, str) or not pid or not _SEG.fullmatch(pid):
                # a project id no namespace path can carry (all digits, a '/', …) is never mangled into one
                # and never DROPPED: its books go under (unsorted), so absent stays unknown, not zero
                loose.extend(p.get("books") or [])
                continue
            seg = pid
            nodes["/" + seg] = {
                "path": "/" + seg, "name": seg, "project_id": pid,
                "roles": list(p.get("roles") or []), "role_origin": "here" if p.get("roles") else None,
                "books": [_book_row(b) for b in p.get("books") or []],
            }
        loose += [b for g in h.get("ungrouped") or [] for b in g.get("books") or []]
        if loose:
            nodes["/" + UNSORTED] = {"path": "/" + UNSORTED, "name": UNSORTED, "project_id": None,
                                     "roles": [], "role_origin": None,
                                     "books": [_book_row(b) for b in loose]}
        return nodes

    @staticmethod
    def _summary(ns: dict) -> dict:
        repos = [b for b in ns["books"] if b["role"] == "repo"]
        return {"path": ns["path"], "name": ns["name"], "project_id": ns["project_id"],
                "roles": ns["roles"], "role_origin": ns["role_origin"],
                "counts": {"repos": len(repos), "volumes": len(ns["books"]) - len(repos), "namespaces": 0},
                "has_children": False}

    # -- the API's two questions ---------------------------------------------------------------------
    def children(self, archive: str, parent: Optional[str] = "/") -> dict:
        """The namespaces directly under `parent` — ONE level, the overview's unit of reading."""
        parent = normalize(parent)
        tree = self._tree(archive)
        if parent != "/" and parent not in tree:
            raise NamespaceError(f"no namespace {parent} in {archive}")
        depth = 0 if parent == "/" else parent.count("/")
        kids = [self._summary(n) for p, n in tree.items()
                if p.startswith(parent.rstrip("/") + "/") and p.count("/") == depth + 1]
        # (unsorted) last, the rest by name — a stable order the page can rely on
        kids.sort(key=lambda n: (n["name"] == UNSORTED, n["name"].lower()))
        return {"archive": archive, "parent": parent, "source": SOURCE_SYNTH, "namespaces": kids}

    def get(self, archive: str, path: str) -> dict:
        """One namespace, focused: its repos, its volumes, its sub-namespaces and your role there."""
        path = normalize(path)
        if path == "/":
            return {"archive": archive, "path": "/", "source": SOURCE_SYNTH, "root": True,
                    **self.children(archive, "/")}
        ns = self._tree(archive).get(path)
        if ns is None:
            raise NamespaceError(f"no namespace {path} in {archive}")
        out: dict[str, Any] = dict(self._summary(ns))
        out.update({"archive": archive, "source": SOURCE_SYNTH,
                    "repos": [b for b in ns["books"] if b["role"] == "repo"],
                    "volumes": [b for b in ns["books"] if b["role"] == "volume"],
                    "namespaces": [],
                    "breadcrumb": _breadcrumb(path)})
        return out


def _breadcrumb(path: str) -> list:
    segs = [s for s in path.split("/") if s]
    return [{"name": "/", "path": "/"}] + [
        {"name": s, "path": "/" + "/".join(segs[: i + 1])} for i, s in enumerate(segs)]
