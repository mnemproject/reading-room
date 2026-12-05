"""Timeline mode — a personal, publish-first photo timeline over a TreeBook.

A timeline is its OWN mnembook: filing a post into the book IS the publish (broadcasting is a later,
separate layer — listener grants on the channel, or an AT-Protocol-shaped bridge). This module is the
content layer only; like `content.project` it drives an already-provisioned book and never touches
infrastructure.

Structure (all yObjs through the one validate gate; the custom types are BOOK-LOCAL `/.ytypes/`):

    /timeline/manifest.yobj      timeline_manifest — the chosen YFF + default MP + format_epochs
    /posts/<YFF shard>/<post-id>/
        post.yobj                timeline_post — posted_at (user-chosen time, a first-class act),
                                 caption, per-photo items (blob-envelope style: mime/size/aspect/alt
                                 + the policy-KEPT metadata, so a timeline renders without bytes)
        01-<name>.<ext> …        standard /ytypes/image/ leaves (ingest_many: sealed bytes +
                                 thumbnail), POLICY-CLEANED bytes unless the policy keeps everything

The post-id is `<posted_at-compact>-<short-uuid>` so lexical order ≈ time order (atproto's TID
lesson: the id is the SORT key; `posted_at` is the asserted truth) and the shard-pruning cursor
pattern applies unchanged.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4, uuid5

from . import media_meta, metadata_policy, yff
from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .leaf import _safe_name
from .navigate import NotInTree
from .schema import validate_yobj

MANIFEST_PATH = "/timeline/manifest.yobj"
POSTS_PREFIX = "/posts/"
MANIFEST_YTYPE = "/ytypes/timeline_manifest/"
POST_YTYPE = "/ytypes/timeline_post/"
_EPOCH_ZERO = "1970-01-01T00:00:00Z"
_UUID_NS = UUID("7d2a9c31-5e48-4b06-9f17-6a8e5d403c21")

_MANIFEST_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "timeline_manifest", "label": "Timeline Manifest",
    "description": "Book-local: the timeline's chosen YFF folder format, default metadata policy, "
                   "expected frequency, and format epochs.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"yff": {"type": "integer"},
                              "default_policy": {"type": "string"},
                              "expected_frequency": {"type": "string"},
                              "format_epochs": {"type": "array"}},
               "required": ["yff", "default_policy", "format_epochs"]},
}

_POST_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "timeline_post", "label": "Timeline Post",
    "description": "Book-local: one timeline post — user-asserted posted_at, caption, the applied "
                   "metadata policy, and blob-envelope items for its photos.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"posted_at": {"type": "string"},
                              "caption": {"type": "string"},
                              "policy": {"type": "string"},
                              "items": {"type": "array"}},
               "required": ["posted_at", "policy", "items"]},
}


def _iso(when: Any) -> str:
    """Normalize a datetime or ISO string to a UTC `…Z` ISO second-precision string (the stored +
    compared form — string order == time order)."""
    if isinstance(when, str):
        when = datetime.fromisoformat(when.replace("Z", "+00:00"))
    if not isinstance(when, datetime):
        raise ValueError(f"posted_at must be a datetime or ISO string, got {type(when).__name__}")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def default_posted_at(tags: dict) -> Optional[str]:
    """The capture time asserted by the photo itself (the user's default 'choose the time' answer):
    ffprobe's `creation_time` (ISO) or EXIF `DateTimeOriginal`/`DateTime` (`YYYY:MM:DD HH:MM:SS`)."""
    for k, v in (tags or {}).items():
        if k.lower() == "creation_time":
            try:
                return _iso(str(v))
            except ValueError:
                pass
    for want in ("datetimeoriginal", "datetime"):
        for k, v in (tags or {}).items():
            if k.lower().replace("_", "") == want:
                try:
                    d, t = str(v).strip().split(" ", 1)
                    return _iso(f"{d.replace(':', '-')}T{t}")
                except ValueError:
                    pass
    return None


def _file_yobj(book: Any, path: str, yobj: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ book-local type) then seal + file — the project.py convention."""
    validate_yobj(yobj, require_schema=True, load=book_local_resolver(book, key=key))
    return book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=yobj["ytype"])


def _ensure_types(book: Any, *, key: bytes, signer: Any) -> None:
    for doc in (_MANIFEST_TYPE_DOC, _POST_TYPE_DOC):
        try:
            book.resolve(local_type_path(doc["name"]))
        except NotInTree:
            define_local_type(book, doc, key=key, signer=signer)


def _read_manifest(book: Any, *, key: bytes) -> dict:
    try:
        return read_record(book, MANIFEST_PATH, key=key)
    except NotInTree:
        raise ValueError("book has no timeline; call start_timeline first") from None


def _manifest_yobj(book: Any, *, yff_id: int, default_policy: str, expected_frequency: Optional[str],
                   format_epochs: list) -> dict:
    return {
        "ytype": MANIFEST_YTYPE, "ytype_label": "Timeline Manifest",
        "name": "timeline-manifest", "label": "Timeline manifest",
        "description": f"timeline: YFF-{yff_id}, default {default_policy}",
        "uuid": str(uuid5(_UUID_NS, f"timeline_manifest:{getattr(book, 'book_uuid', 'book')}")),
        "graph": [], "yff": yff_id, "default_policy": default_policy,
        "format_epochs": format_epochs,
        **({"expected_frequency": expected_frequency} if expected_frequency else {}),
    }


def start_timeline(book: Any, *, yff_id: int, default_policy: str = "MP-1",
                   expected_frequency: Optional[str] = None, key: bytes, signer: Any) -> dict:
    """Start a timeline on `book`: register the book-local types and file the manifest. `yff_id` and
    `default_policy` must be REGISTERED ids (closed vocab, checked here at use time); YFF-0 flat is
    refused — a timeline grows. Refuses a book that already has a timeline."""
    fmt = yff.get(yff_id)                      # raises UnknownYff on an unregistered id
    if fmt.anti_pattern:
        raise yff.UnknownYff(f"{fmt.label} (flat) is the registered anti-pattern — a timeline grows; "
                             f"pick a sharded style (YFF-1 weekly is the personal-timeline default)")
    metadata_policy.get(default_policy)        # raises UnknownPolicy on an unregistered id
    try:
        read_record(book, MANIFEST_PATH, key=key)
        raise ValueError("book already has a timeline (manifest present)")
    except NotInTree:
        pass
    _ensure_types(book, key=key, signer=signer)
    manifest = _manifest_yobj(book, yff_id=yff_id, default_policy=default_policy,
                              expected_frequency=expected_frequency,
                              format_epochs=[{"yff": yff_id, "from": _EPOCH_ZERO}])
    _file_yobj(book, MANIFEST_PATH, manifest, key=key, signer=signer)
    return manifest


def switch_format(book: Any, *, yff_id: int, effective_from: Any, key: bytes, signer: Any) -> dict:
    """Append a format epoch — the NEVER-RETROFIT rule: old shards stay under their style, posts with
    `posted_at >= effective_from` route to the new one."""
    fmt = yff.get(yff_id)
    if fmt.anti_pattern:
        raise yff.UnknownYff(f"{fmt.label} (flat) is the registered anti-pattern — refusing")
    manifest = _read_manifest(book, key=key)
    epochs = list(manifest.get("format_epochs") or [])
    epochs.append({"yff": yff_id, "from": _iso(effective_from)})
    epochs.sort(key=lambda e: e["from"])
    manifest = _manifest_yobj(book, yff_id=yff_id, default_policy=manifest["default_policy"],
                              expected_frequency=manifest.get("expected_frequency"),
                              format_epochs=epochs)
    _file_yobj(book, MANIFEST_PATH, manifest, key=key, signer=signer)
    return manifest


def _active_yff(manifest: dict, posted_at_iso: str) -> int:
    """The style a post routes to: the LAST epoch whose `from` ≤ posted_at (ISO-Z strings compare
    chronologically)."""
    active = manifest["yff"]
    for e in manifest.get("format_epochs") or []:
        if e["from"] <= posted_at_iso:
            active = e["yff"]
    return active


def post(book: Any, photos: list, *, posted_at: Any = None, caption: Optional[str] = None,
         policy: Optional[str] = None, key: bytes, signer: Any, file_arikuri: bool = True) -> dict:
    """Publish one post of N photos to the timeline. `photos`: [{data, mime_type, label?, alt?}].

    The metadata policy (per-post override or the manifest default) is applied HERE, at ingest:
    tags are extracted from the ORIGINAL bytes, filtered to the kept namespaces, and — unless the
    policy keeps everything — the sealed bytes are the ffmpeg-cleaned copy (no embedded metadata at
    all; the kept facts live on the post items). The kept set is re-checked against the policy right
    before filing (`assert_compliant`). `posted_at` is the user's chosen time; when omitted it
    defaults to the first photo's own capture time, and with neither present the caller MUST choose."""
    if not photos:
        raise ValueError("a post needs at least one photo")
    manifest = _read_manifest(book, key=key)
    policy_id = policy or manifest["default_policy"]
    pol = metadata_policy.get(policy_id)       # closed vocab, checked at use time

    staged = []
    for p in photos:
        data, mime = p["data"], p["mime_type"]
        extracted = media_meta.extract(data, mime)             # require-an-extractor (original bytes)
        tags = metadata_policy.collect_tags(extracted)
        kept = metadata_policy.apply(policy_id, tags)
        store_bytes = data if pol.bytes_verbatim else metadata_policy.clean_bytes(data, mime)
        staged.append({"photo": p, "extracted": extracted, "kept": kept, "bytes": store_bytes})

    if posted_at is None:
        posted_at = default_posted_at(metadata_policy.collect_tags(staged[0]["extracted"]))
        if posted_at is None:
            raise ValueError("no posted_at given and the first photo asserts no capture time — "
                             "choosing the time is the user's act; pass posted_at")
    posted_iso = _iso(posted_at)
    post_id = f"{_dt(posted_iso):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    shard = yff.shard(_active_yff(manifest, posted_iso), when=_dt(posted_iso), ident=post_id)
    base = f"{POSTS_PREFIX}{shard}"

    items, ingest_items = [], []
    for i, s in enumerate(staged, start=1):
        p = s["photo"]
        ext = (p["mime_type"].split("/")[-1].split(";")[0] or "bin").strip()
        name = _safe_name(p.get("label") or f"photo-{i}")
        path = f"{base}/{i:02d}-{name}.{ext}"
        metadata_policy.assert_compliant(policy_id, s["kept"])   # the filing-time re-check
        # VERBATIM (MP-2) ONLY: the bytes we file (s["bytes"]) ARE the original bytes we already probed
        # (s["extracted"]), so hand that probe to the leaf builder and skip a second identical ffprobe.
        # NEVER for a stripping policy — there s["bytes"] is the CLEANED copy and its probe differs, so
        # reusing the pre-strip probe would change the content-addressed leaf kuri AND leak stripped tags.
        ingest_items.append({"path": path, "data": s["bytes"], "mime_type": p["mime_type"],
                             "native_path": p.get("label"),
                             **({"meta": s["extracted"]} if pol.bytes_verbatim else {})})
        item = {"path": path, "mime_type": p["mime_type"], "size_bytes": len(s["bytes"]),
                "kept_metadata": s["kept"]}
        if s["extracted"].get("dimensions"):                     # blob-envelope: render without bytes
            item["aspect_ratio"] = s["extracted"]["dimensions"]
        if p.get("alt"):
            item["alt"] = p["alt"]
        items.append(item)

    book.ingest_many(ingest_items, key=key, signer=signer, file_arikuri=file_arikuri)

    post_yobj = {
        "ytype": POST_YTYPE, "ytype_label": "Timeline Post",
        "name": post_id, "label": caption or post_id,
        "description": caption or f"timeline post of {len(items)} photo(s)",
        "uuid": str(uuid5(_UUID_NS, f"timeline_post:{getattr(book, 'book_uuid', 'book')}:{post_id}")),
        "graph": [], "posted_at": posted_iso, "policy": policy_id, "items": items,
        **({"caption": caption} if caption else {}),
    }
    _file_yobj(book, f"{base}/post.yobj", post_yobj, key=key, signer=signer)
    return {"path": f"{base}/post.yobj", "post": post_yobj, "root_kuri": book.root_kuri}


def read_timeline(book: Any, *, key: bytes, newest_first: bool = True) -> list:
    """All posts, ordered by `posted_at` (the asserted time, not the filing order)."""
    posts = [read_record(book, path, key=key)
             for path, _kuri in book.walk()
             if path.startswith(POSTS_PREFIX) and path.endswith("/post.yobj")]
    posts.sort(key=lambda p: (p.get("posted_at") or "", p.get("name") or ""), reverse=newest_first)
    return posts
