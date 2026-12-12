"""`service_install` — what build one of an archive's services RUNS, as the running service itself confirmed it
(auto-update plan S3, docs/auto-update-build-plan.md).

ONE record per (deployment, service), filed in the custodian's inventory book. Re-filing supersedes (the uuid is
deterministic on deployment + service); the book's history keeps every earlier install. It is filed only AFTER a
probe of the running service confirmed it: for a service with an HTTP route, its `/version` (content.build_info)
answered the version and commit filed here; for a worker with no port, the BUILD.json arann's launcher wrote at its
start names the pid that is running. A record is never written from what an updater INTENDED, only from what it
saw.

`installed.json` on the machine stays the cache arann reads every tick (arann/installed.py); this is the archive's
own, signed account of it. Archivist-local: only the archivist and its console read it (a YIP if that changes).

It holds names, versions and hashes only: never a key, a secret or an address with a credential in it.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional
from uuid import UUID, uuid5

SERVICE_INSTALL_YTYPE = "/ytypes/service_install/"
SERVICE_INSTALL_FOLDER = "service_install"
_UUID_NAMESPACE = UUID("5b0e7a61-2c4d-4f8e-9a13-d6c2e8f4b097")
#: how the running service confirmed the build: its /version route, or the pid in arann's per-start record
CONFIRMED_BY = ("version_probe", "start_record")
WHERE = ("local", "appengine", "cloudrun", "gce")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def install_uuid(deployment: str, service: str) -> str:
    return str(uuid5(_UUID_NAMESPACE, f"service_install:{deployment}/{service}"))


def build_service_install(*, deployment: str, service: str, where: str, source: str, version: str,
                          commit: str, confirmed_by: str, confirmed_at: str, by: str,
                          mnem_core: Optional[Mapping[str, Any]] = None,
                          previous_version: Optional[str] = None) -> dict:
    """A schema-valid `service_install` yObj. Refuses what would make it say something no probe saw."""
    if not _NAME_RE.fullmatch(str(deployment or "")):
        raise ValueError(f"deployment {deployment!r}: lower-case letters, digits and '-'")
    if not _NAME_RE.fullmatch(str(service or "")):
        raise ValueError(f"service {service!r}: lower-case letters, digits and '-'")
    if where not in WHERE:
        raise ValueError(f"where={where!r} not in {WHERE}")
    if confirmed_by not in CONFIRMED_BY:
        raise ValueError(f"confirmed_by={confirmed_by!r} not in {CONFIRMED_BY}")
    if not version or version == "unknown":
        raise ValueError("a service_install needs the version the running service reported")
    if not commit:
        raise ValueError("a service_install needs the commit the running service reported")
    for k, v in (("source", source), ("confirmed_at", confirmed_at), ("by", by)):
        if not v:
            raise ValueError(f"a service_install needs {k}")
    yobj: dict = {
        "ytype": SERVICE_INSTALL_YTYPE, "ytype_label": "Service Install",
        "name": f"{deployment}/{service}", "label": f"{service} runs {version}",
        "description": f"{service} of {deployment} runs {version} ({commit[:12]}), confirmed by {confirmed_by} "
                       f"at {confirmed_at}",
        "uuid": install_uuid(deployment, service), "graph": [],
        "deployment": deployment, "service": service, "where": where, "source": source,
        "version": version, "commit": commit, "confirmed_by": confirmed_by, "confirmed_at": confirmed_at,
        "by": by,
    }
    core = {k: mnem_core[k] for k in ("version", "sha256") if mnem_core and isinstance(mnem_core.get(k), str)
            and mnem_core[k]}
    if core.get("sha256") and not _SHA256_RE.fullmatch(core["sha256"]):
        raise ValueError("mnem_core.sha256 must be 64 hex characters")
    if core:
        yobj["mnem_core"] = core
    if previous_version:
        yobj["previous_version"] = previous_version
    return yobj


def latest_by_service(records: Any, deployment: str) -> dict:
    """{service: record} for one deployment, from `list_service_install()` rows (one per uuid already)."""
    out: dict = {}
    for r in records or []:
        if isinstance(r, dict) and r.get("deployment") == deployment and isinstance(r.get("service"), str):
            prior = out.get(r["service"])
            if prior is None or str(r.get("confirmed_at", "")) >= str(prior.get("confirmed_at", "")):
                out[r["service"]] = r
    return out


SERVICE_INSTALL_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "service_install", "label": "Service Install",
    "description": "What build one of an archive's services runs, as the running service confirmed it (its "
                   "/version, or the pid of arann's start record). Filed only after that confirmation.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"deployment": {"type": "string"}, "service": {"type": "string"},
                              "where": {"type": "string", "enum": list(WHERE)}, "source": {"type": "string"},
                              "version": {"type": "string"}, "commit": {"type": "string"},
                              "mnem_core": {"type": "object",
                                            "properties": {"version": {"type": "string"},
                                                           "sha256": {"type": "string"}}},
                              "confirmed_by": {"type": "string", "enum": list(CONFIRMED_BY)},
                              "confirmed_at": {"type": "string"}, "by": {"type": "string"},
                              "previous_version": {"type": "string"}},
               "required": ["deployment", "service", "where", "source", "version", "commit", "confirmed_by",
                            "confirmed_at", "by"]},
}
