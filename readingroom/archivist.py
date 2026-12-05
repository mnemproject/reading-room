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

  * the operator FLOWS that live in ops/ scripts (join-request, register-join, collect-keys,
    file-request-kilai, read-correspondence) are not a package; `ops_module(name)` loads one
    by file path — the same pattern the archivist itself uses in ops/refresh-vault.py
    (`load_register_join`). The loaded module's functions are then called verbatim.

The upstream relocation of these flows into `bootstrap.join_client` (the ops/kilai.py →
bootstrap.kilai precedent) would delete most of this file; until then this is the single seam.
"""
from __future__ import annotations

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
    without importing it. The ops scripts must come from the same tree as the services they call: a
    developer venv with editable installs from a live checkout would otherwise run that checkout's
    services under the vendored copy's ops scripts — two commits of one codebase in one process."""
    try:
        spec = importlib.util.find_spec("content")
    except (ImportError, ValueError):
        return None
    origin = getattr(spec, "origin", None) if spec else None
    if not origin:
        return None
    r = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(origin)))))
    return r if os.path.isdir(os.path.join(r, "ops")) and os.path.isdir(os.path.join(r, "services")) else None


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


@lru_cache(maxsize=None)
def ops_module(name: str):
    """Load ops/<name>.py from the checkout as a module (ops/ has no __init__.py — this is
    the archivist's own pattern for reusing those flows, see ops/refresh-vault.py)."""
    ensure_services_importable()
    path = os.path.join(root(), "ops", f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"readingroom_ops_{name.replace('-', '_')}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
