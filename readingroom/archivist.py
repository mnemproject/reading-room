"""The one binding to the mnem-archivist checkout — the source of record for ALL integration.

This app writes no integration code of its own: every mnem interaction goes through functions
that live in the mnem-archivist repo, imported from the live checkout named by
MNEM_ARCHIVIST_ROOT — else the copy vendored into this repo at vendor/mnem-archivist (a named
commit, see vendor/VENDORED.json; what `./setup.sh` installs, so the app runs without access to the
private archivist repo), else the sibling ../mnem-archivist. Two mechanisms:

  * the service packages (content, bootstrap, mnembook, physical, index, intake) are expected
    to be importable — install them EDITABLE from the checkout (`./setup.sh` does, from vendor/), which is
    what keeps this app tracking the archivist working tree with zero divergence. When they
    are not installed, `ensure_services_importable()` falls back to sys.path insertion, the
    exact wiring the archivist's own ops/ scripts use (ops/kilai.py).

  * the operator FLOWS that were the archivist's ops/ scripts (join-request, register-join,
    file-request-kilai, read-correspondence, kilai, _vault_cli) are mnem-core modules since B11 wave d
    (`mnem_core.ops.<module>`, mnem-archivist docs/b11-split-plan.md). `core_ops(module)` imports one,
    after registering with core what the archivist's own ops/ wrappers register: `bootstrap` (the stack
    wiring, the index factories, and the principal_book / pull_request_filer / pr_surface edges),
    `physical.requests` (the request record's params wall), and the `kilai_serve_script` edge. The
    module's functions are then called verbatim. Nothing is loaded by file path any more.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from functools import lru_cache

_SERVICES = ("content", "physical", "index", "mnembook", "bootstrap", "intake")

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: The copy `ops/vendor-archivist.py` exports into this repo.
VENDORED = os.path.join(_HERE, "vendor", "mnem-archivist")


def _installed_checkout() -> "str | None":
    """The checkout the INSTALLED `content` package lives in (`<root>/services/content/content`), found
    without importing it. What the room reads by path (`root()`) must come from the same tree as the
    services it imports: a developer venv with editable installs from a live checkout would otherwise mix
    that checkout's services with the vendored copy's files — two commits of one codebase in one process.
    A tree counts by its `services/` alone: the vendored copy carries no `ops/` since the room stopped
    loading the ops scripts (B12)."""
    try:
        spec = importlib.util.find_spec("content")
    except (ImportError, ValueError):
        return None
    origin = getattr(spec, "origin", None) if spec else None
    if not origin:
        return None
    r = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(origin)))))
    return r if os.path.isdir(os.path.join(r, "services", "content")) else None


def root() -> str:
    """The mnem-archivist checkout this app runs against: MNEM_ARCHIVIST_ROOT when set (and then ONLY
    it — a named checkout that is missing is an error, not a cue to run something else), else the
    checkout the installed services came from, else the vendored copy, else the sibling
    ../mnem-archivist."""
    named = os.environ.get("MNEM_ARCHIVIST_ROOT")
    if named:
        candidates = [named]
    else:
        candidates = [c for c in (_installed_checkout(),) if c] + [
            VENDORED, os.path.join(os.path.dirname(_HERE), "mnem-archivist")]
    for r in candidates:
        if os.path.isdir(os.path.join(r, "services")):
            return r
    raise SystemExit(
        f"mnem-archivist checkout not found at {' or '.join(map(repr, candidates))} — run ./setup.sh "
        "(it installs the copy vendored in this repo), or set MNEM_ARCHIVIST_ROOT to an archivist checkout")


def ensure_services_importable() -> None:
    """Editable installs make this a no-op; otherwise mirror ops/kilai.py's sys.path wiring."""
    for name in _SERVICES:
        try:
            __import__(name)
        except ImportError:
            # APPEND, never insert(0): each service dir also holds generic top-level names
            # (tests/, ops/, docs/) that must not shadow this app's own or the stdlib's.
            p = os.path.join(root(), "services", name)
            if os.path.isdir(p) and p not in sys.path:
                sys.path.append(p)


#: The `mnem_core.ops` modules the room calls (B11 wave d moved them out of the archivist's ops/ scripts).
CORE_OPS = ("join_request", "register_join", "file_request_kilai", "read_correspondence", "kilai", "vault_cli")


@lru_cache(maxsize=None)
def register_core_edges() -> None:
    """Register with mnem-core what the archivist's ops/ wrappers (`ops/_core_script.py`) register, once.

    Core carries none of these itself and refuses (`ValueError`) when one is asked for and missing:
      * `import bootstrap`: `bootstrap.core_wiring.install` registers the stack wiring, the index factories and
        the ops edges principal_book, pull_request_filer and pr_surface;
      * `import physical.requests`: the request record's `file_shelf_records` params wall;
      * `kilai_serve_script`: the path of the checkout's `ops/kilai-serve.sh`, as the `ops/kilai.py` wrapper
        registered it (only `kilai serve` asks for it).
    Plain `import` statements, so `ops/vendor_closure.py` follows them when it measures what to vendor."""
    ensure_services_importable()
    import bootstrap  # noqa: F401 — registers the stack wiring, the index factories and the ops edges
    import physical.requests  # noqa: F401 — registers the request record's params wall
    from mnem_core.ops import register_ops_edges
    serve = os.path.join(root(), "ops", "kilai-serve.sh")
    register_ops_edges(kilai_serve_script=lambda: serve)


def core_ops(module: str):
    """`mnem_core.ops.<module>` (one of `CORE_OPS`), with the archivist's edges registered first. The module
    itself, not a copy: a patch on it (a test's monkeypatch, `machine_id.install`) is what its code calls."""
    if module not in CORE_OPS:
        raise ValueError(f"unknown mnem_core.ops module {module!r}; known: {list(CORE_OPS)}")
    register_core_edges()
    return importlib.import_module(f"mnem_core.ops.{module}")
