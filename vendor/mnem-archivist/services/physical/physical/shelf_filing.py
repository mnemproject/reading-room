"""Filing a chain's SHELF RECORDS into the custodian's inventory book (`file_shelf_records`).

A tap stages three kinds of record on the machine that ran it (`content.tapping`, `physical.shelf_format`):
the series (`/storage/series/<SID>.yobj`), each volume (`/storage/volumes/<VID>.yobj`) and each tap
(`/storage/taps/<SID>/<TID>.yobj`). They describe the custodian's own disks, so they belong in the custodian's
inventory book, and filing them signs with the custodian's key. The custodian's key never comes to the tapping
machine: the operator who tapped files a `file_shelf_records` request, the custodian approves it in the
console, and the toolbox files the records and anchors once.

POINTER-ONLY, the `update_whoami` pattern. The request book is PUBLIC, and these records name disk serials,
the site and every tapped book, so none of that rides the leaf. The operator seals ONE bundle in their OWN
principal book at `bundle_path(series_id)`; the leaf carries `{chain_code, series_id, bundle_sha256, paths}`;
the toolbox reads the bundle from the requester's principal book and refuses unless it hashes to exactly what
the custodian approved and lists exactly the approved paths. The bundle carries a random `nonce`, so its
public digest is not a guessing oracle.

Everything here is pure: the filer (`ops/shelf.py file`), the request validator (`physical.requests`) and the
toolbox tool (`custodian_toolbox.tools.shelf`) share it, so the three cannot disagree on a path or a shape.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Iterable, Optional
from uuid import UUID, uuid5

KIND = "file_shelf_records"

#: The request's closed params. Nothing else may ride the public leaf.
PARAM_KEYS = frozenset({"chain_code", "series_id", "bundle_sha256", "paths"})
#: The most records one request may file (a series' record, its volumes and its taps).
MAX_PATHS = 64
#: The most bytes one bundle may hold — far above a real batch (a tap record is about 6 KB).
MAX_BUNDLE_BYTES = 2 * 1024 * 1024

_BUNDLE_KEYS = {"chain_code", "series_id", "nonce", "records"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_NONCE_RE = re.compile(r"^[0-9a-f]{32,64}\Z")

SERIES_YTYPE = "/ytypes/storage_series/"
VOLUME_YTYPE = "/ytypes/storage/"
TAP_YTYPE = "/ytypes/tap/"

#: The volume record's on-disk state (`content.tapping.with_disk_state`): the shelf's own view of what the taps
#: put on the disk. The global `storage` type does not carry it (the tap records do), so it never leaves the
#: shelf.
VOLUME_SHELF_ONLY = ("filling", "books")

_SHELF_UUID_NAMESPACE = UUID("4f0d6c1e-9b2a-4c55-8e7a-61d3b0c2a9f4")


# The tapping IDs (`content.tapping` is the authority; these are its rules, restated so this module — which the
# Reading Room's public download carries, because the request builder reaches it — does not pull the tapping
# code along. `tests/test_shelf_filing_ids.py` holds the two to the same answers.)
_CODE = r"[A-Z]{3}"
_SERIES_RE = re.compile(rf"^({_CODE})-S([1-9][0-9]*)\Z")
_VOLUME_RE = re.compile(rf"^({_CODE}-S[1-9][0-9]*)-V([0-9]{{3,}})\Z")
_TAP_RE = re.compile(rf"^({_CODE}-S[1-9][0-9]*)-T([0-9]{{4,}})\Z")


def parse_series_id(sid: str) -> tuple[str, int]:
    """`(chain code, series seq)` of a series ID such as `IYK-S1`, else ValueError."""
    m = _SERIES_RE.match(sid) if isinstance(sid, str) else None
    if not m:
        raise ValueError(f"not a series ID: {sid!r} (want e.g. IYK-S1)")
    return m.group(1), int(m.group(2))


def _canonical(ident: str, rx: "re.Pattern", width: int) -> Optional[str]:
    """The series ID of a canonical volume/tap ID (sequence ≥ 1, zero-padded to `width` and no further), else
    None."""
    m = rx.match(ident)
    if not m:
        return None
    seq = int(m.group(2))
    if seq < 1 or m.group(2) != f"{seq:0{width}d}":
        return None
    return m.group(1)


def bundle_path(series_id: str) -> str:
    """Where the operator seals the bundle in their own principal book."""
    parse_series_id(series_id)
    return f"/shelf-records/{series_id}.json"


def record_kind(path: str, series_id: str) -> str:
    """`series` | `volume` | `tap` for a shelf-record path of `series_id`, else ValueError. The only paths a
    request may name: the series' own record, a volume of that series, a tap of that series."""
    parse_series_id(series_id)
    if path == f"/storage/series/{series_id}.yobj":
        return "series"
    m = re.match(r"^/storage/volumes/([^/]+)\.yobj\Z", path)
    if m and _canonical(m.group(1), _VOLUME_RE, 3) == series_id:
        return "volume"
    m = re.match(rf"^/storage/taps/{re.escape(series_id)}/([^/]+)\.yobj\Z", path)
    if m and _canonical(m.group(1), _TAP_RE, 4) == series_id:
        return "tap"
    raise ValueError(f"{path!r} is not a shelf-record path of series {series_id} "
                     f"(/storage/series/<SID>.yobj, /storage/volumes/<SID>-V<nnn>.yobj, "
                     f"/storage/taps/<SID>/<SID>-T<nnnn>.yobj)")


_YTYPE_FOR = {"series": SERIES_YTYPE, "volume": VOLUME_YTYPE, "tap": TAP_YTYPE}


def validate_params(params: Optional[dict], target: Optional[str] = None) -> None:
    """The request's CLOSED params shape (`physical.requests.build_request` calls this). `target` is the series
    ID. Names fields, never values: the leaf is public."""
    if not isinstance(params, dict):
        raise ValueError(f"{KIND} params is an object ({{{', '.join(sorted(PARAM_KEYS))}}})")
    extra = set(params) - PARAM_KEYS
    if extra:
        raise ValueError(f"{KIND} params has unknown field(s) {sorted(extra)} — only "
                         f"{sorted(PARAM_KEYS)} ride this public leaf; the records stay sealed in the "
                         f"requester's principal book")
    sid, code = params.get("series_id"), params.get("chain_code")
    if not isinstance(sid, str) or not isinstance(code, str):
        raise ValueError(f"{KIND} params needs chain_code and series_id")
    parsed_code, _ = parse_series_id(sid)
    if parsed_code != code:
        raise ValueError(f"{KIND} series_id {sid} is not a series of chain {code}")
    if target != sid:
        raise ValueError(f"{KIND} names the series ID as its target")
    digest = params.get("bundle_sha256")
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        raise ValueError(f"{KIND} params.bundle_sha256 is the bundle's sha256 (64 lowercase hex)")
    paths = params.get("paths")
    if not isinstance(paths, list) or not paths or len(paths) > MAX_PATHS:
        raise ValueError(f"{KIND} params.paths lists 1..{MAX_PATHS} shelf-record paths")
    if len(set(paths)) != len(paths) or not all(isinstance(p, str) for p in paths):
        raise ValueError(f"{KIND} params.paths are distinct strings")
    for p in paths:
        record_kind(p, sid)


def for_inventory(path: str, yobj: dict, series_id: str) -> dict:
    """The record as the inventory book holds it: a volume loses its shelf-only disk state. Checks the record IS
    the one its path names — its ytype, and its own IDs (a volume at `…/PKY-S2-V001.yobj` that says it is V007,
    a tap filed under another tap's name, a series of another chain are all refused)."""
    kind = record_kind(path, series_id)
    if not isinstance(yobj, dict) or yobj.get("ytype") != _YTYPE_FOR[kind]:
        raise ValueError(f"{path} must hold a {_YTYPE_FOR[kind]} record")
    own = path.rsplit("/", 1)[1][:-len(".yobj")]
    code = parse_series_id(series_id)[0]
    want = {"series": {"series_id": series_id, "chain_code": code, "name": series_id},
            "volume": {"volume_label": own, "name": own},
            "tap": {"tap_id": own, "series_id": series_id, "name": own}}[kind]
    bad = sorted(k for k, v in want.items() if yobj.get(k) != v)
    if bad:
        raise ValueError(f"{path} holds a record whose {bad} do not match its path")
    if kind == "volume":
        return {k: v for k, v in yobj.items() if k not in VOLUME_SHELF_ONLY}
    return dict(yobj)


#: What may never change when a filed series or volume record is REPLACED by a newer version of itself: a
#: replacement is the same series or the same disk, re-described (a volume fills; its status changes). A record
#: that differs in any of these is a different thing filed under a used name, and is refused.
IDENTITY_FIELDS = {"series": ("uuid", "series_id", "chain_code", "chain_genesis", "series_seq"),
                   "volume": ("uuid", "volume_label", "serial_number", "name")}


def build_bundle(chain_code: str, series_id: str, records: dict, *, nonce: Optional[str] = None) -> dict:
    """The bundle the operator seals: `{chain_code, series_id, nonce, records: {path: yobj}}`, records as the
    inventory book will hold them."""
    if not records:
        raise ValueError("a bundle files at least one record")
    if len(records) > MAX_PATHS:
        raise ValueError(f"a bundle files at most {MAX_PATHS} records")
    nonce = secrets.token_hex(16) if nonce is None else nonce
    if not isinstance(nonce, str) or not _NONCE_RE.match(nonce):
        raise ValueError("nonce must be at least 128 random bits, as lowercase hex")
    validate_params({"chain_code": chain_code, "series_id": series_id, "bundle_sha256": "0" * 64,
                     "paths": sorted(records)}, series_id)
    out = {p: for_inventory(p, y, series_id) for p, y in sorted(records.items())}
    return {"chain_code": chain_code, "series_id": series_id, "nonce": nonce, "records": out}


def bundle_bytes(bundle: dict) -> bytes:
    return json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def bundle_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def request_params(bundle: dict, raw: bytes) -> dict:
    """The public leaf's params for a sealed bundle."""
    return {"chain_code": bundle["chain_code"], "series_id": bundle["series_id"],
            "bundle_sha256": bundle_digest(raw), "paths": sorted(bundle["records"])}


def read_bundle(raw: bytes, params: dict) -> dict:
    """The bundle in `raw`, when it is EXACTLY the one the request names: the digest matches, the series and
    chain match, and it holds exactly the request's paths, each a well-formed record for its path. Raises
    ValueError naming what differs (never a value)."""
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ValueError("the bundle is larger than any shelf batch")
    if bundle_digest(raw) != params.get("bundle_sha256"):
        raise ValueError("the bundle in the requester's book is not the one this request names (sha256 differs)")
    try:
        doc = json.loads(raw)
    except Exception:
        raise ValueError("the bundle is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != _BUNDLE_KEYS:
        raise ValueError(f"the bundle holds exactly {sorted(_BUNDLE_KEYS)}")
    if doc["series_id"] != params.get("series_id") or doc["chain_code"] != params.get("chain_code"):
        raise ValueError("the bundle is for a different series than the request names")
    records = doc["records"]
    if not isinstance(records, dict) or sorted(records) != sorted(params.get("paths") or []):
        raise ValueError("the bundle's records are not exactly the request's paths")
    for p, y in records.items():
        if for_inventory(p, y, doc["series_id"]) != y:
            raise ValueError(f"{p} carries shelf-only fields {list(VOLUME_SHELF_ONLY)}")
    return doc


def shelf_location(series_id: str, *, site: str, chain_genesis: str) -> dict:
    """The `/locations/shelves/<SID>.yobj` record the series and volume records point at (`spatial:within`).
    One shelf per series; its uuid is fixed by the chain and the series, so re-filing it is a no-op."""
    from content.location import build_location   # lazy: physical↔content stays loose
    parse_series_id(series_id)
    return build_location(
        "other", name=f"shelf-{series_id}", label=f"Shelf {series_id}",
        description=f"The shelf that holds the volumes of disk series {series_id}, at site {site}.",
        uuid=str(uuid5(_SHELF_UUID_NAMESPACE, f"shelf:{chain_genesis}:{series_id}")))


def plan_filing(records: dict, existing: dict, series_id: str) -> tuple[list, list, list, dict]:
    """What filing `records` into a book holding `existing` (path → the yobj there; absent = not filed) does:
    `(to_file, unchanged, replaced, refused)`, `refused` mapping a path to why. A tap record never changes once
    filed. A series or volume record may be replaced by a newer version of ITSELF (`IDENTITY_FIELDS` equal);
    anything else at a used path is refused. Any refusal refuses the whole request."""
    to_file, unchanged, replaced, refused = [], [], [], {}
    for p in sorted(records):
        have = existing.get(p)
        if have is None:
            to_file.append(p)
            continue
        if _same(have, records[p]):
            unchanged.append(p)
            continue
        kind = record_kind(p, series_id) if p.startswith("/storage/") else "location"
        if kind == "tap":
            refused[p] = "a tap record never changes once filed"
        elif kind in IDENTITY_FIELDS and any(have.get(k) != records[p].get(k) for k in IDENTITY_FIELDS[kind]):
            refused[p] = f"it would replace a different {kind} filed under the same name"
        else:
            to_file.append(p)
            replaced.append(p)
    return to_file, unchanged, replaced, refused


#: What the strict validator stamps onto a record as it files it (`content.schema.validate_yobj`).
_FILE_STAMPS = ("ytype_version", "ytype_uri")


def _same(a: dict, b: dict) -> bool:
    """Equal as records, ignoring the stamps the validator adds at file time."""
    strip = lambda d: {k: v for k, v in d.items() if k not in _FILE_STAMPS}  # noqa: E731
    return strip(a) == strip(b)


def series_ids(records: Iterable[str]) -> set:
    """The series IDs a set of staged shelf-record paths belongs to."""
    out = set()
    for p in records:
        m = re.match(r"^/storage/(?:series|volumes|taps)/([A-Z0-9]+-S[0-9]+)", p)
        if m:
            out.add(m.group(1))
    return out
