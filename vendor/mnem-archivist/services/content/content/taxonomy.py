"""Book taxonomy — a book's folder convention as DATA (book-agnostic; sits next to the schema gate).

A *mnembook* is a channel backed by a content `TreeBook`. A book's **taxonomy** is its folder convention:
the named folders, the `ytype -> folder` routing, the per-folder shard strategy, and any placement /
once-only rules. Different book TYPES have different taxonomies (`inventoryBook`, …).

`load_taxonomy(book_type)` resolves a taxonomy from the IN-REPO bundled snapshot (`taxonomies/`, refreshed
by `ops/mirror-taxonomy.py`), so it works in production with no taxonomy checkout — exactly like the
yettagam schema gate (`mnem_core.schema`, re-exported as `content.schema`) resolves a ytype from the bundle inside the mnem-core wheel (`mnem_core/schemas/yettagam/`). The source of truth is
the upstream taxonomy source; the bundle is a mirrored, versioned snapshot with a drift test.

Inventory was the first consumer (its seven folders were hardcoded in `physical/inventory.py`); the
taxonomy generalizes that to the book layer — inventory is just the book type that loads `inventoryBook`.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

_BUNDLE = os.path.join(os.path.dirname(__file__), "taxonomies")


class TaxonomyError(ValueError):
    """A taxonomy could not be resolved, or a yObj could not be placed within it."""


def _ytype_name(ytype: str) -> str:
    """`/ytypes/storage/` -> `storage`."""
    return (ytype or "").strip("/").split("/")[-1]


def _blake3_hex(s: str) -> str:
    import blake3  # lazy: keep the dep off non-sharding import paths
    return blake3.blake3(s.encode("utf-8")).hexdigest()


class Taxonomy:
    """A loaded, immutable book taxonomy — the folder convention for one book type.

    Reads the bundled JSON and exposes the operations a book needs: `folders` (ordered), `folder_for`
    (ytype routing), `shard_path` (leaf path from a key), `address_keyed_folders` (blake3-sharded), and
    `principal_folder`. Keeps the data interpretation in ONE place so consumers never re-derive it."""

    def __init__(self, data: dict):
        self._d = data
        self.name: str = data["name"]
        self.version: str = data.get("$version", "?")
        self.label: str = data.get("label", self.name)
        self._folders = list(data.get("folders", []))
        self._ytype_folder: dict = data.get("ytype_folder", {})
        self._rules: dict = data.get("rules", {})
        sharding = data.get("sharding", {})
        self._levels = int(sharding.get("levels", 2))
        self._width = int(sharding.get("width", 2))

    # ---- folders ----------------------------------------------------------------------------------

    @property
    def folders(self) -> tuple:
        """The folder names, in declared order."""
        return tuple(f["name"] for f in self._folders)

    def _shard_of(self, folder: str) -> str:
        for f in self._folders:
            if f["name"] == folder:
                return f.get("shard", "id")
        raise TaxonomyError(f"{folder!r} is not a folder in the {self.name} taxonomy")

    def address_keyed_folders(self) -> tuple:
        """Folders whose shard strategy hashes the key (`blake3`) — the address-keyed folders."""
        return tuple(f["name"] for f in self._folders if f.get("shard") == "blake3")

    @property
    def ytype_folder(self) -> dict:
        """The ytype-name -> folder routing map (a copy)."""
        return dict(self._ytype_folder)

    def principal_folder(self) -> str:
        """The folder that holds principals (used by `read_principal`); falls back to the `principal`
        ytype mapping, then to `principals`."""
        return self._rules.get("principal_folder") or self._ytype_folder.get("principal", "principals")

    # ---- placement --------------------------------------------------------------------------------

    @property
    def catalogued_once(self) -> bool:
        """True if an object is catalogued in exactly ONE folder (re-filing elsewhere is rejected)."""
        return bool(self._rules.get("catalogued_once", False))

    def folder_for(self, yobj: dict) -> str:
        """The folder an object belongs in, decided by its function (ytype). If the taxonomy sets
        `reject_unmapped_ytype` (the inventory rule), an unmapped ytype raises `TaxonomyError` — a
        mis-catalogued object is rejected, not silently misfiled."""
        folder = self._ytype_folder.get(_ytype_name(yobj.get("ytype", "")))
        if folder is None and self._rules.get("reject_unmapped_ytype"):
            raise TaxonomyError(
                f"cannot determine a {self.name} folder for ytype {yobj.get('ytype')!r} "
                f"(this book holds only its taxonomy's ytypes)")
        return folder

    def shard_path(self, folder: str, key: str, *, addr_keyed: bool | None = None) -> str:
        """The sharded lookup path `/<folder>/<aa>/<bb>/<stem>.yobj`. The shard strategy is the folder's
        (`id` = the key verbatim; `blake3` = `blake3(key)`); `addr_keyed` may override it (the legacy
        signature). A `semantic` folder isn't auto-sharded — that's a caller error here."""
        if addr_keyed is None:
            strategy = self._shard_of(folder)
            addr_keyed = strategy == "blake3"
            if strategy == "semantic":
                raise TaxonomyError(
                    f"{self.name}/{folder} is a semantic folder; its paths are not id-sharded")
        stem = _blake3_hex(key) if addr_keyed else key
        return f"/{folder}/{self._shard_prefix(stem)}/{stem}.yobj"

    def _shard_prefix(self, stem: str) -> str:
        """The `<aa>/<bb>` shard directory prefix for a stem (levels × width, right-padded)."""
        n = self._levels * self._width
        padded = stem if len(stem) >= n else (stem + "0" * n)[:n]
        return "/".join(padded[i * self._width:(i + 1) * self._width] for i in range(self._levels))

    def grouped_path(self, folder: str, *, group_key: str, leaf_key: str) -> str:
        """GROUPED placement: `/<folder>/<aa>/<bb>/<group_key>/<leaf_key>.yobj`. Unlike `shard_path` (ONE
        key derives BOTH the shard prefix AND the leaf), grouped placement takes TWO keys: `group_key`
        shards + names a per-GROUP subfolder, `leaf_key` names the leaf inside it. So a group's leaves
        cluster in ONE listable folder while the group id stays hash-sharded to bound the parent folder.
        Motivating case: book_registrations grouped by project (group_key=project_uuid, leaf_key=book_uuid)
        — one project's books list from a single folder (`grouped_dir`) instead of an O(all-books) scan."""
        return f"/{folder}/{self._shard_prefix(group_key)}/{group_key}/{leaf_key}.yobj"

    def grouped_dir(self, folder: str, *, group_key: str) -> str:
        """The listable directory of ONE group's leaves — `/<folder>/<aa>/<bb>/<group_key>` (no trailing
        slash). List this to enumerate a group's leaves — the O(group) read grouped placement buys."""
        return f"/{folder}/{self._shard_prefix(group_key)}/{group_key}"

    @staticmethod
    def parse_grouped_path(path: str) -> tuple[str, str, str]:
        """`(folder, group_key, leaf_key)` from a grouped path (inverse of `grouped_path`). The group key
        is the penultimate segment and the leaf key is the filename stem, so it needs no shard geometry."""
        parts = path.strip("/").split("/")
        if len(parts) < 4:
            raise TaxonomyError(f"not a grouped path: {path!r}")
        leaf = parts[-1]
        return parts[0], parts[-2], (leaf[:-5] if leaf.endswith(".yobj") else leaf)


def _bundle_path(book_type: str) -> str:
    return os.path.join(_BUNDLE, f"{book_type}.taxonomy.json")  # ship-closure: optional (a file in the shipped taxonomy bundle named by the book type; a missing one is handled)


def available(book_type: str) -> bool:
    """True iff `book_type` resolves from the bundled snapshot."""
    return os.path.exists(_bundle_path(book_type))


@lru_cache(maxsize=None)
def load_taxonomy(book_type: str) -> Taxonomy:
    """The taxonomy for a book type, from the bundled snapshot. Raises `TaxonomyError` if not bundled
    (run `ops/mirror-taxonomy.py`)."""
    path = _bundle_path(book_type)
    if not os.path.exists(path):
        raise TaxonomyError(
            f"no bundled taxonomy for book type {book_type!r}; run ops/mirror-taxonomy.py")
    with open(path, encoding="utf-8") as f:
        return Taxonomy(json.load(f))
