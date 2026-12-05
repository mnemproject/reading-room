"""Book-level read primitives — browse/show any mnembook (the inventory is just one).

These are the operations `browse-inventory.py` re-derived by hand (Child objects, `_yobj` leaf names, the
plaintext-structure vs sealed-leaf split). Promoted to reusable, book-agnostic helpers over a `TreeBook`:

  - **structure is plaintext** (the readable skeleton: folder `/ytypes/list/` yObjs) — read via `store.get`,
    NO key (a non-listener can see the shape + where it's hosted, nothing inside).
  - **leaves are sealed** — read via `tree.retrieve(path, key=…)` and decrypted with the book's content key.

`ops/book.py` is the CLI over these; the inventory adds folder grouping + the census on top.
"""
from __future__ import annotations

import json
from typing import Any, Iterator

from . import navigate


def read_root(tree: Any) -> dict:
    """The root folder yObj (the `/ytypes/list/` the `root_kuri` addresses) — PLAINTEXT, no key. This is
    the public skeleton: the seven child folders + their kuris, nothing sealed."""
    return navigate.read_folder(tree.store, tree.root_kuri)


def read_folder_yobj(tree: Any, folder_kuri: str) -> dict:
    """Any folder's list yObj by kuri — plaintext (structure is never sealed)."""
    return navigate.read_folder(tree.store, folder_kuri)


def read_record(tree: Any, path: str, *, key: bytes) -> dict:
    """A single SEALED leaf record at `path`, decrypted with the book's content key."""
    return json.loads(tree.retrieve(path, key=key))


def walk_records(tree: Any, *, key: bytes) -> Iterator[tuple[str, dict]]:
    """Every sealed leaf as `(path, yObj)`, decrypted — the whole content of the book. (Plaintext folder
    yObjs are the structure, not leaves; use `read_root`/`read_folder_yobj` for those.)"""
    for path, _kuri in tree.walk():
        yield path, json.loads(tree.retrieve(path, key=key))
