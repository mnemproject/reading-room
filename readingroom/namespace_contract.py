"""The `design_namespaces` contract, v1: THE ONE SEAM between the designer and mnem-core.

The shape, its checks and its two digests belong to mnem-core (`mnem_core.namespace_design`, since 0.26.0, the release that
also taught the request type this kind). `./setup.sh` installs the mnem-core this room vendors, but a clone whose source was
updated without running it again still starts on the older one: there `can_file()` says so, every route of the designer
answers with those words (`namespace_design_api`), and the rest of the room works.
"""
from __future__ import annotations

from typing import Optional

try:
    from mnem_core import namespace_design as _core
except ImportError:
    _core = None

if _core is not None:
    DESIGN_KIND = _core.DESIGN_KIND
    DESIGN_VERSION = _core.DESIGN_VERSION
    TITLE_MAX = _core.TITLE_MAX
    NOTE_MAX = _core.NOTE_MAX
    DISPLAY_MAX = _core.DISPLAY_MAX
    OPS_MAX = _core.OPS_MAX
    RESERVED = _core.RESERVED_NAMESPACES

    canonical_json = _core.canonical_json
    design_digest = _core.design_digest
    tree_digest = _core.tree_digest
    validate_design = _core.validate_design

TOO_OLD = ("this room's mnem-core is too old for folder designs (it needs 0.26.0 or newer). Run ./setup.sh (setup.ps1 on "
           "Windows) in the Reading Room's folder, then start the room again. Nothing was filed.")


def can_file() -> tuple:
    """`(True, None)`, or `(False, why)` when the installed mnem-core is from before the contract."""
    return (True, None) if _core is not None else (False, TOO_OLD)


def folder_path_refusal(path: str) -> Optional[str]:
    """Why `path` cannot be a namespace's path in a design, or None."""
    from physical.app_registry import validate_namespace_path
    try:
        validate_namespace_path(path)
    except ValueError as e:
        return str(e).replace("namespace path", "the folder path").replace("root namespace", "top")
    if any(path == r or path.startswith(r + "/") for r in RESERVED):
        return f"{path} is in {'/' + path.split('/')[1]}, which a design never touches"
    return None


def levels_max() -> int:
    from physical.app_registry import NAMESPACE_MAX_DEPTH
    return NAMESPACE_MAX_DEPTH


def depth_refusal(path: str) -> Optional[str]:
    """Why a folder cannot sit at `path`, by its depth alone: for a path with a folder in it whose name the room does not know."""
    most = levels_max()
    return f"{path} is deeper than {most} levels" if path.strip("/").count("/") >= most else None


def address_refusal(address) -> Optional[str]:
    """The contract takes one spelling per account: the chain's own (it starts with 5)."""
    return None if _core._is_address(address) else (
        f"{address} is not this chain's spelling of an address: a full one starts with 5. Copy it exactly")


def text_refusal(value: str, what: str, *, most: int, note: bool = False) -> Optional[str]:
    """Why the custodian could not be shown `value` as it is (too long, blank, a hidden character), or None."""
    try:
        _core._check_shown(value, what, most=most, note=note)
    except ValueError as e:
        return str(e)
    return None


def book_name_refusal(name) -> Optional[str]:
    try:
        _core._check_book_name(name, "book name")
    except ValueError as e:
        return str(e)
    return None
