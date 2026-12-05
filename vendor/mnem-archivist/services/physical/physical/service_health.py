"""`service_health` — the custodian loop's liveness record for one infra service.

The custodian supervises every service it runs — system-level (media, index) AND operator-app-level (each
app's runtime). This is the RECORD it writes each supervision cycle: a service's last-observed status +
when. Recorded (not just in-memory) so the status panel + a short history survive a restart, and the fleet
view (`app_fleet`) can roll health up per app.

The PROBE itself — hitting a service's /healthz, or the footprint/durability reconcile — is the custodian
loop's job (injected); this module is the record + the rollup vocabulary, kept pure + testable. uuid is
deterministic on `provider_ref` (one health record per service, latest supersedes)."""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

SERVICE_HEALTH_YTYPE = "/ytypes/service_health/"
SERVICE_HEALTH_FOLDER = "service_health"
_UUID_NAMESPACE = UUID("a7d4e2b1-3c95-4f68-8a02-6b1d9e4c7f53")

# the status vocabulary, best→worst. `unknown` = never probed / not reachable to probe (distinct from `down`).
UP, DEGRADED, DOWN, UNKNOWN = "up", "degraded", "down", "unknown"
STATUSES = (UP, DEGRADED, DOWN, UNKNOWN)


def build_service_health(provider_ref: str, status: str, *, checked_at: str,
                         detail: Optional[str] = None, app_id: Optional[str] = None,
                         name: Optional[str] = None, label: Optional[str] = None,
                         description: Optional[str] = None) -> dict:
    """A schema-valid `service_health` yObj for the service `provider_ref`. `status ∈ STATUSES`; `checked_at`
    is when the probe ran (ISO). `app_id` (optional) denormalizes the owning app for a cheap per-app rollup.
    uuid deterministic on provider_ref → each cycle's write supersedes the prior status."""
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    if not provider_ref:
        raise ValueError("a service_health needs the service provider_ref")
    if not checked_at:
        raise ValueError("a service_health needs checked_at (when the probe ran)")
    yobj: dict = {
        "ytype": SERVICE_HEALTH_YTYPE, "ytype_label": "Service Health",
        "name": name or provider_ref, "label": label or f"{provider_ref}: {status}",
        "description": description or f"{provider_ref} {status} @ {checked_at}",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"service_health:{provider_ref}")), "graph": [],
        "provider_ref": provider_ref, "status": status, "checked_at": checked_at,
    }
    for k, v in (("detail", detail), ("app_id", app_id)):
        if v is not None:
            yobj[k] = v
    return yobj


SERVICE_HEALTH_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "service_health", "label": "Service Health",
    "description": "The custodian loop's last-observed liveness of one infra service (up/degraded/down/unknown).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"provider_ref": {"type": "string"}, "status": {"type": "string"},
                              "checked_at": {"type": "string"}, "detail": {"type": "string"},
                              "app_id": {"type": "string"}},
               "required": ["provider_ref", "status", "checked_at"]},
}


def worst(statuses: Any) -> str:
    """The worst status in a set (the app/fleet rollup verdict): down > degraded > unknown > up. An app with
    any down service is down; all-up is up; empty (no services) is up (nothing to be unhealthy)."""
    order = {DOWN: 3, DEGRADED: 2, UNKNOWN: 1, UP: 0}
    seen = [s for s in statuses if s in order]
    if not seen:
        return UP
    return max(seen, key=lambda s: order[s])
