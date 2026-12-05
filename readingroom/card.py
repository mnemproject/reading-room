"""The archive card (experiment, WIP): a user-authored 5×5 grid view of the archive,
STORED IN THE ARCHIVE ITSELF.

A card is a book-local typed record: the `archive_card` yType is registered into the
book's own `/.ytypes/` namespace (the book-local type mechanism, staged as a leaf with
ytype `/ytypes/ytype/` exactly as `content.book_local_types.define_local_type` files it),
and the card record holds 25 cells — each optionally naming a cover image path and a
content object path from the same book. Every placed object also rides the record's
`graph[]` as a `rel:references` edge, so cards participate in backlinks. Card edits go
through the SAME staging pipeline (stage → review → user-signed push): a card is
versioned, signed, and visible to every reader of the book.
"""
from __future__ import annotations

import uuid as _uuid
from datetime import datetime, timezone
from typing import Optional

from .books import BookService
from .browse import BrowseService
from .session import JoinError, _call
from .staging import StagingService

CARD_TYPE_NAME = "archive_card"
GRID = 25

CARD_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$role": "type-definition",
    "$version": "1.0.0",
    "name": CARD_TYPE_NAME,
    "label": "Archive Card",
    "description": "A 5x5 grid view of an archive: each cell may carry a cover image and "
                   "a placed content object (lookup paths within this book). An experiment "
                   "in operator-authored views; the card is archive content like anything "
                   "else — versioned, signed, shared with the book's readers.",
    "kind": "concrete",
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "cells": {
                "type": "array", "minItems": GRID, "maxItems": GRID,
                "description": "25 cells, row-major. Empty cell = {}.",
                "items": {
                    "type": "object",
                    "properties": {
                        "image": {"type": "string",
                                  "description": "cover image lookup path (optional)"},
                        "content": {"type": "string",
                                    "description": "placed object's lookup path (optional)"},
                        "label": {"type": "string"},
                    },
                },
            },
            "created_at": {"type": "string",
                           "description": "when the card was first authored"},
        },
        "required": ["cells"],
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_local_type(staging, archive: str, book: str, type_name: str, type_doc: dict) -> Optional[str]:
    """Stage the book-local type doc when the book has NONE or an OLDER $version —
    register-or-upgrade, the archivist's own rule (if-absent-only registration is the
    antipattern local_type_state exists to prevent). Callers hold the stage lock; the
    worktree is read through staging._kl so the persisted pending log is NEVER
    overwritten by a fresh empty one (the restart trap). Absence is detected
    narrowly: a transient read failure refuses rather than re-staging (a re-stage
    over an AHEAD copy would be a silent downgrade)."""
    import json as _json

    from content.book_local_types import local_type_path
    from content.tree import canonical_json
    kl, _ = staging._kl(archive, book)   # restores the persisted log
    path = local_type_path(type_name)
    if any(a.path == path and a.kind == "add" for a in kl.pending_log.actions):
        return None                          # staged, awaiting approval
    existing = None
    try:
        existing = _json.loads(_call(kl.read_shallow, path))
    except JoinError as e:
        if "NotInTree" not in str(e):
            raise                            # transient/unknown: refuse, never guess
    if existing is not None:
        def _ver(d):
            return tuple(int(x) for x in str(d.get("$version") or "0.0.0").split(".")[:3])
        if _ver(existing) >= _ver(type_doc):
            return None                      # current or ahead: hands off
    _call(kl.stage, path, canonical_json(type_doc).encode(),
          recorded_at=_now(), ytype="/ytypes/ytype/")
    staging._save(archive, book, kl)
    return path


class CardService:
    def __init__(self, books: BookService, browse: BrowseService, staging: StagingService):
        self.books = books
        self.browse = browse
        self.staging = staging

    def _ensure_type(self, archive: str, book: str) -> Optional[str]:
        return ensure_local_type(self.staging, archive, book, CARD_TYPE_NAME, CARD_TYPE_DOC)

    def create(self, archive: str, book: str, name: str) -> dict:
        name = (name or "").strip()
        if (not name or "/" in name or name.startswith(".") or len(name) > 64
                or any(c < " " for c in name)):
            raise JoinError("a card name is a simple label (<=64 chars, no /, no leading "
                            "dot, no control characters)")
        now = _now()
        card = {"ytype": f"/ytypes/{CARD_TYPE_NAME}/", "ytype_label": "Archive Card",
                "name": name, "label": name,
                "description": f"archive card {name!r} — a 5x5 view of this book",
                "uuid": str(_uuid.uuid4()), "graph": [],
                "cells": [{} for _ in range(GRID)], "created_at": now}
        path = f"/cards/{now[:7]}/{now[8:10]}/{name}.yobj"
        with self.staging.stage_lock(archive, book):
            try:
                self.staging.current_record(archive, book, path)
            except JoinError:
                pass                              # absent: free to create
            else:
                raise JoinError(f"a card already exists at {path} — open it, or pick "
                                "another name")
            typed = self._ensure_type(archive, book)
            out = self.staging.edit_record(archive, book, path, card)
        return {"path": path, "type_doc_staged": typed, "staged": out}

    def _exists(self, archive: str, book: str, path: str) -> bool:
        """Structural presence — a staged add at the path, or a leaf at origin's live
        root (navigate.classify: never descends into the leaf)."""
        from content.cascade import normalize_path
        kl, _ = self.staging._kl(archive, book)
        norm = normalize_path(path)
        for a in kl.pending_log.actions:
            if a.path == norm and a.kind == "add":
                return True
        return self.staging._exists_at_origin(kl, norm)

    def set_cell(self, archive: str, book: str, path: str, index: int,
                 content: Optional[str] = None, image: Optional[str] = None,
                 label: Optional[str] = None) -> dict:
        if not 0 <= index < GRID:
            raise JoinError(f"cell index must be 0..{GRID - 1}")
        with self.staging.stage_lock(archive, book):     # the same RMW rule as edges
            card = self.staging.current_record(archive, book, path)
            if card.get("ytype") != f"/ytypes/{CARD_TYPE_NAME}/":
                raise JoinError(f"{path} is not an archive card")
            cell: dict = {}
            if content:
                # the object-picker guard, for EVERY placement: a record is read (staged
                # view included); a raw leaf must at least exist structurally
                if content.endswith(".yobj"):
                    target = self.staging.current_record(archive, book, content)
                    if label or target.get("label"):
                        cell["label"] = label or target["label"]
                elif not self._exists(archive, book, content):
                    raise JoinError(f"{content} does not exist in this book — a cell can "
                                    "only place content that is really there")
                cell["content"] = content
            if image:
                if not self._exists(archive, book, image):
                    raise JoinError(f"cover image {image} does not exist in this book")
                cell["image"] = image
            if label and "label" not in cell:
                cell["label"] = label
            # tolerate short/long arrays (a hand-filed card): pad + clamp to the grid
            cells = (list(card.get("cells") or []) + [{}] * GRID)[:GRID]
            prev = cells[index] or {}
            cells[index] = cell
            card["cells"] = cells
            placed = {c.get("content") for c in cells if c.get("content")}
            edges = list(card.get("graph") or [])
            # prune ONLY the edge for the content that left THIS cell (and only when no
            # other cell still places it) — never a user's own graph-page edges
            gone = prev.get("content")
            if gone and gone not in placed:
                edges = [e for e in edges
                         if not (e.get("predicate") == "rel:references"
                                 and e.get("yobj") == gone)]
            have = {e.get("yobj") for e in edges if e.get("predicate") == "rel:references"}
            for target_path in sorted(placed - have):
                from .links import BOOK, LinkError, classify      # L1: a cell's content is a path in this book
                try:
                    if classify(target_path).kind != BOOK:
                        raise LinkError(f"{target_path} is not a path in this book")
                except LinkError as e:
                    raise JoinError(str(e)) from None
                edges.append({"predicate": "rel:references", "ytype": "/ytypes/document/",
                              "ytype_label": "Document", "yobj": target_path,
                              "yobj_label": target_path.rsplit("/", 1)[-1]})
            card["graph"] = edges
            out = self.staging.edit_record(archive, book, path, card)
        return {"cell": index, "card": path, "staged": out}

    def read(self, archive: str, book: str, path: str) -> dict:
        card = self.staging.current_record(archive, book, path)
        if card.get("ytype") != f"/ytypes/{CARD_TYPE_NAME}/":
            raise JoinError(f"{path} is not an archive card")
        return card

    def list_cards(self, archive: str, book: str) -> dict:
        """Unreadable is UNKNOWN, never 'no cards': index failures ride an error field."""
        out: list = []
        try:
            for entry in self._walk(archive, book, "/cards"):
                out.append(entry)
        except JoinError as e:
            return {"cards": out, "error": str(e)}
        return {"cards": out}

    def _walk(self, archive: str, book: str, folder: str, depth: int = 0):
        if depth > 8:
            raise JoinError(f"card folders nested deeper than 8 at {folder}")
        cursor = None
        while True:
            listing = self.browse.list_folder(archive, book, folder, cursor=cursor,
                                              limit=500)
            for entry in listing.get("entries") or []:
                if entry.get("is_folder"):
                    yield from self._walk(archive, book, entry["path"], depth + 1)
                elif entry["path"].endswith(".yobj"):
                    yield {"path": entry["path"],
                           "name": entry["path"].rsplit("/", 1)[-1][:-5]}
            cursor = listing.get("next_cursor")
            if not cursor:
                break
