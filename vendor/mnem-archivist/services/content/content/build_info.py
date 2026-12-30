"""What build a running service is: its version, commit, name, and the mnem-core it runs (auto-update plan S1,
docs/auto-update-build-plan.md).

Every Archivist service in `ops/suite-pin.py` `SERVICES` that answers HTTP adds these fields to its health route and
serves `GET /version` with them, so an updater can ask a service what it runs instead of trusting a record of what it
was told to run.

Where the facts come from, first match wins per field:

  1. the environment: `MNEM_BUILD_VERSION`, `MNEM_BUILD_COMMIT`, `MNEM_BUILD_SERVICE`, `MNEM_BUILD_CORE_VERSION`,
     `MNEM_BUILD_CORE_SHA256`, `MNEM_BUILD_BUILT_AT` (the Cloud Run deployer sets these);
  2. a `BUILD.json` file: the one `MNEM_BUILD_FILE` names (arann's launcher writes one per service start), else one
     inside the installed `content` package (an image build stages it there: `ops/build-tenant-images.sh`, and the
     package data carries it into site-packages), else one at the root of the checkout this module runs from;
  3. nothing: `version` is "unknown", `commit` is "".

`mnem_core.version` is ALWAYS the mnem-core installed in this process (`importlib.metadata`), never the build
record's claim: that is what runs. The record's sha256 is reported only when the record names that same version;
when it names another, `mnem_core.declared` says which, so a venv that was not reinstalled shows as such.

It holds names, versions and hashes only. It reads no secret and never raises: a malformed BUILD.json reads as absent
(and says so in `error`).
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Optional

FILE = "BUILD.json"
#: the folders searched for a BUILD.json when no MNEM_BUILD_FILE is set: this package (an image), the checkout root
def _folders(here: Path) -> tuple:
    """Fewer than three folders up there is no checkout: App Engine runs the index from /workspace/content."""
    return (here.parent, *here.parents[3:4])


_TREE = _folders(Path(__file__).resolve())
ENV = {"version": "MNEM_BUILD_VERSION", "commit": "MNEM_BUILD_COMMIT", "service": "MNEM_BUILD_SERVICE",
       "core_version": "MNEM_BUILD_CORE_VERSION", "core_sha256": "MNEM_BUILD_CORE_SHA256",
       "built_at": "MNEM_BUILD_BUILT_AT"}
FILE_ENV = "MNEM_BUILD_FILE"
UNKNOWN = "unknown"
#: what `GET /version` may say. Nothing else is served: no hostname, no path, no env, no secret.
VERSION_FIELDS = ("version", "commit", "service", "built_at", "mnem_core")


def _installed_core() -> Optional[str]:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover — 3.8+
        return None
    try:
        return version("mnem-core")
    except PackageNotFoundError:
        pass
    try:                                       # the App Engine index unpacks the wheel flat, with no dist-info
        import mnem_core  # noqa: F401
        return getattr(mnem_core, "__version__", None)
    except Exception:  # noqa: BLE001
        return None


def _read_file(env: Mapping[str, str], tree) -> tuple[dict, Optional[str]]:
    named = env.get(FILE_ENV)
    if named:
        p = Path(named)
    else:
        folders = () if tree is None else ((tree,) if isinstance(tree, (str, Path)) else tuple(tree))
        p = next((Path(f) / FILE for f in folders if (Path(f) / FILE).is_file()), None)
    if p is None:
        return {}, None
    try:
        body = json.loads(p.read_text())
    except FileNotFoundError:
        return {}, (f"{FILE_ENV} names {p}, which does not exist" if named else None)
    except (OSError, ValueError) as e:
        return {}, f"{p}: not readable as JSON ({type(e).__name__})"
    if not isinstance(body, dict):
        return {}, f"{p}: not a JSON object"
    return body, None


def _str(v) -> Optional[str]:
    return v if isinstance(v, str) and v else None


_THIS_TREE = object()


def build_info(service: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None,
               tree=_THIS_TREE, core_version: Optional[str] = None) -> dict:
    """`{version, commit, service, built_at, mnem_core: {version, sha256[, declared]}}` (plus `error` when a named record could
    not be read). `service` is the caller's own name, used when neither the env nor the record names one. `tree`: the
    folder (or folders, first found wins) whose BUILD.json is the fallback (default `_TREE`; None: no fallback)."""
    env = os.environ if env is None else env
    tree = _TREE if tree is _THIS_TREE else tree
    rec, error = _read_file(env, tree)
    core = rec.get("mnem_core") if isinstance(rec.get("mnem_core"), dict) else {}

    def pick(field: str, from_rec) -> Optional[str]:
        return _str(env.get(ENV[field])) or _str(from_rec)

    declared_core = pick("core_version", core.get("version"))
    declared_sha = pick("core_sha256", core.get("sha256"))
    running_core = core_version if core_version is not None else _installed_core()
    mc: dict = {"version": running_core}
    if declared_core and running_core and declared_core != running_core:
        mc["sha256"] = None
        mc["declared"] = declared_core               # the build says one core, the process runs another
    else:
        mc["sha256"] = declared_sha if (running_core or not declared_core) else None
        if running_core is None and declared_core:
            mc["declared"] = declared_core
    out = {"version": pick("version", rec.get("version")) or UNKNOWN,
           "commit": pick("commit", rec.get("commit")) or "",
           "built_at": pick("built_at", rec.get("built_at")) or "",
           "service": pick("service", rec.get("service")) or (service or UNKNOWN),
           "mnem_core": mc}
    if error:
        out["error"] = error
    return out


@lru_cache(maxsize=None)
def current(service: Optional[str] = None) -> dict:
    """`build_info` read once per process: what a service was STARTED as does not change while it runs."""
    return build_info(service)


def health_fields(service: Optional[str] = None) -> dict:
    """The fields a health route adds: `{version, commit, service, mnem_core}`."""
    b = current(service)
    return {k: b[k] for k in ("version", "commit", "service", "mnem_core")}


def version_body(service: Optional[str] = None) -> dict:
    """The body of `GET /version`: ONLY `VERSION_FIELDS`, so a field added to the record later is never served by
    accident, and a read error says that it failed without naming the path (no host or folder on the wire)."""
    b = current(service)
    out = {k: b[k] for k in VERSION_FIELDS}
    if b.get("error"):
        out["error"] = "the build record could not be read"
    return out
