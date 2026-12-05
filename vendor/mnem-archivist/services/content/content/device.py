"""The device yObj (yettagam `/ytypes/device/` 1.0.0) — a machine or peripheral the deployment runs on (the
`devices/` inventory folder): a compute host, a key-custody device (hardware wallet / HSM), a peripheral.

`device` inherits `/ytypes/hardware/` (make/model/serial/connection_interface/manufactured_year) which in
turn inherits `/ytypes/base/` — so a valid device yObj must satisfy base ⊕ hardware ⊕ device (a TWO-level
chain; the validation gate resolves the whole chain). WHAT it is (`device_kind`), its host/OS, lifecycle
(`status`), provider, and — as a base `graph` edge in one authoritative direction — WHERE it physically
lives (`spatial:within` → a location). Function decides the folder: a device that HOLDS a key is
`custody:sealedOn` from a credential/address; the device record itself lives in `devices/`.

Pure builder (like principal/address/storage/location/credential/service) returning a schema-valid yObj
carrying base's required fields (incl. `uuid`). x:enum vocabularies are HINTS jsonschema won't enforce, so
the builder enforces them — an out-of-vocabulary value raises rather than corrupting an immutable yObj.
"""
from __future__ import annotations

import re
from typing import Optional
from uuid import UUID, uuid5

from .tree import yobj_kuri

DEVICE_YTYPE = "/ytypes/device/"

# device 1.0.0 x:enum vocabularies (device's own + the inherited hardware connection_interface)
DEVICE_KINDS = ("compute_host", "key_custody", "peripheral", "other")
STATUSES = ("active", "spare", "retired", "lost")
PROVIDERS = ("gcp", "aws", "azure", "on-prem", "local", "other")
CONNECTION_INTERFACES = ("USB", "Thunderbolt", "SATA", "SAS", "NVMe", "FireWire", "eSATA", "Network", "Other")

WITHIN = "spatial:within"   # → the location this device physically lives in

_DEVICE_UUID_NAMESPACE = UUID("7a6b5c4d-3e2f-4109-8b7a-6c5d4e3f2a1b")
_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_name(s: str) -> str:
    return _NAME_RE.sub("_", s).strip("_") or "device"


def _leaf_label(path: str) -> str:
    seg = path.rstrip("/").split("/")[-1]
    return seg[:-5] if seg.endswith(".yobj") else seg or path


def _edge(predicate: str, ytype: str, ytype_label: str, yobj: str) -> dict:
    return {"predicate": predicate, "ytype": ytype, "ytype_label": ytype_label,
            "yobj": yobj, "yobj_label": _leaf_label(yobj)}


def build_device(device_kind: str, *, status: str = "active", within: Optional[str] = None,
                 hostname: Optional[str] = None, os: Optional[str] = None, roles: Optional[list] = None,
                 provider: Optional[str] = None, provider_ref: Optional[str] = None,
                 firmware_version: Optional[str] = None, secure_element: Optional[str] = None,
                 make: Optional[str] = None, model: Optional[str] = None,
                 serial_number: Optional[str] = None, connection_interface: Optional[str] = None,
                 manufactured_year: Optional[int] = None, name: Optional[str] = None,
                 label: Optional[str] = None, description: Optional[str] = None,
                 uuid: Optional[str] = None) -> dict:
    """Build a schema-valid `/ytypes/device/` (1.0.0) record for one machine/peripheral.

    `device_kind` — compute_host | key_custody | peripheral | other (the only type-required field).
    `within`      — the location's lookup path this device lives in → a `spatial:within` edge.
    `hostname`/`os`/`roles` — host facts; `provider`/`provider_ref` — where it's hosted; `firmware_version`/
    `secure_element` — for key-custody devices; `make`/`model`/`serial_number`/`connection_interface`/
    `manufactured_year` — inherited hardware fields. `uuid` (base-required) defaults to a deterministic
    uuid5 of serial/hostname/name/kind.

    Raises ValueError on an out-of-vocabulary enum value (jsonschema can't — x:enum is a hint)."""
    for field, value, allowed in (("device_kind", device_kind, DEVICE_KINDS),
                                  ("status", status, STATUSES)):
        if value not in allowed:
            raise ValueError(f"{field}={value!r} not in {allowed}")
    if provider is not None and provider not in PROVIDERS:
        raise ValueError(f"provider={provider!r} not in {PROVIDERS}")
    if connection_interface is not None and connection_interface not in CONNECTION_INTERFACES:
        raise ValueError(f"connection_interface={connection_interface!r} not in {CONNECTION_INTERFACES}")

    graph = []
    if within:
        graph.append(_edge(WITHIN, "/ytypes/location/", "Location", within))

    key = serial_number or hostname or name or device_kind
    yobj: dict = {
        "ytype": DEVICE_YTYPE,
        "ytype_label": "Device",
        "name": _safe_name(name or hostname or f"device-{device_kind}"),
        "label": label or hostname or device_kind,
        "description": description or f"{device_kind} device ({status}).",
        "uuid": uuid or str(uuid5(_DEVICE_UUID_NAMESPACE, f"device:{key}")),
        "device_kind": device_kind,
        "status": status,
        "graph": graph,
    }
    for k, v in (("hostname", hostname), ("os", os), ("roles", roles), ("provider", provider),
                 ("provider_ref", provider_ref), ("firmware_version", firmware_version),
                 ("secure_element", secure_element), ("make", make), ("model", model),
                 ("serial_number", serial_number), ("connection_interface", connection_interface),
                 ("manufactured_year", manufactured_year)):
        if v is not None:
            yobj[k] = v
    return yobj


def device_kuri(device_yobj: dict) -> str:
    """The content address of a device yObj — `blake3://<hash>`."""
    return yobj_kuri(device_yobj)
