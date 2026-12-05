"""publisher — syndication: set CHOSEN book content free on the public web (IPFS).

Three rules, none negotiable:

1. **Egress is an explicit, policy-gated ACT.** Nothing leaves the sealed world by default. Every
   publication names its **EP-n egress policy** (the registry below — the second knob the timeline
   design reserved: MP governs what is STORED, EP governs what is SHARED), and the caller (the
   publisher skill / the request loop) gets operator confirmation before `publish` runs.
2. **The bundle is verifiable.** Root-first manifest: every exported file's blake3 kuri + size,
   and the bundle's own root kuri over the canonical entry list — anyone who picks it up off IPFS
   re-hashes and knows it is whole and untampered (the CAR lesson, dependency-free).
3. **The book remembers everything it ever made public.** Each publication files a `publication`
   yObj (date-sharded — publications grow): prefix, policy, CID, bundle root, when. Unpublishing
   is not a thing IPFS offers — the record is the honest ledger of what is irrevocably out.

The pinner is INJECTED (`pinner(manifest, files) -> cid`) — Cloudflare/IPFS transport lives with
the deployment's secrets, never here.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .navigate import NotInTree
from .schema import validate_yobj
from .store import blake3_kuri
from .tree import canonical_json

PUBLICATIONS_PREFIX = "/publications/"
PUBLICATION_YTYPE = "/ytypes/publication/"
_UUID_NS = UUID("9a3c5e71-2d48-4f06-8b19-c47e02d5a683")

# EP-n — the EGRESS policy registry (closed; re-checked at publish — the x:enum wall).
#   EP-1 as-stored: export the plaintext exactly as the book holds it (the author already chose
#        their MP at ingest; what's in the book is what they meant).
#   EP-2 scrub-metadata: additionally strip the queryable metadata surfaces from exported yObjs
#        (timeline items' kept_metadata, any yObj's extracted_metadata) — pixels/text only.
#   EP-3 live-stream: everything captured between go-live and stop is public, by PRIOR declaration —
#        the plaintext HLS mirror served through the media-server gateway. Unlike EP-1/EP-2 there is
#        no bundle to export here (the segments are pushed live, not walked from the book); the
#        `stream_session` record IS the honest ledger of the act (content.stream).
EGRESS_POLICIES = ("EP-1", "EP-2", "EP-3")

_PUBLICATION_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "publication", "label": "Publication",
    "description": "Book-local: a record of content this book made PUBLIC — prefix, egress policy, "
                   "the IPFS CID, the verifiable bundle root, when. The honest ledger: IPFS does "
                   "not forget, so neither does the book.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"prefix": {"type": "string"}, "policy": {"type": "string"},
                              "cid": {"type": "string"}, "bundle_root": {"type": "string"},
                              "entry_count": {"type": "integer"},
                              "published_at": {"type": "string"}},
               "required": ["prefix", "policy", "cid", "bundle_root", "published_at"]},
}


def _scrub(path: str, data: bytes, policy: str) -> bytes:
    """EP-2's yObj scrub: drop the queryable metadata surfaces from an exported yObj copy. Non-yObj
    bytes (the media itself) pass through — their embedded metadata was already governed by MP at
    ingest. The BOOK's copy is untouched; only the export changes."""
    if policy != "EP-2" or not path.endswith(".yobj"):
        return data
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return data
    if not isinstance(obj, dict):
        return data
    obj.pop("extracted_metadata", None)
    for item in obj.get("items") or []:
        if isinstance(item, dict):
            item.pop("kept_metadata", None)
    return canonical_json(obj).encode("utf-8")


def export_public_bundle(book: Any, prefix: str, *, key: bytes, policy: str = "EP-1") -> tuple:
    """Export the subtree under `prefix` as a verifiable PUBLIC bundle: `(manifest, files)` where
    `files` maps bundle-relative paths to PLAINTEXT bytes (post-egress-policy) and `manifest`
    carries each entry's blake3 kuri + the bundle's root kuri. Raises on an empty prefix — an
    empty publication is a mistake, not a bundle."""
    if policy not in EGRESS_POLICIES:
        raise ValueError(f"policy={policy!r} not in {EGRESS_POLICIES}")
    prefix = "/" + prefix.strip("/")
    files: dict = {}
    for path, _kuri in sorted(book.walk()):
        if not (path == prefix or path.startswith(prefix + "/")):
            continue
        rel = path[len(prefix):].lstrip("/") or path.rsplit("/", 1)[-1]
        files[rel] = _scrub(path, book.retrieve(path, key=key), policy)
    if not files:
        raise ValueError(f"nothing under {prefix!r} — refusing an empty publication")
    entries = [{"path": rel, "kuri": blake3_kuri(data), "size": len(data)}
               for rel, data in sorted(files.items())]
    manifest = {"prefix": prefix, "policy": policy, "entries": entries,
                "bundle_root": blake3_kuri(canonical_json(entries).encode("utf-8"))}
    return manifest, files


def verify_bundle(manifest: dict, files: dict) -> bool:
    """The pick-it-up-anywhere check: every entry's bytes re-hash to its kuri AND the entry list
    re-hashes to the bundle root. What makes the bundle worth more than a tarball."""
    entries = manifest.get("entries") or []
    if {e["path"] for e in entries} != set(files):
        return False
    for e in entries:
        if blake3_kuri(files[e["path"]]) != e["kuri"]:
            return False
    return blake3_kuri(canonical_json(entries).encode("utf-8")) == manifest.get("bundle_root")


def publish(book: Any, prefix: str, *, key: bytes, signer: Any, published_at: str,
            pinner: Callable[[dict, dict], str], policy: str = "EP-1",
            name: Optional[str] = None) -> dict:
    """THE egress act — run only after the operator's explicit confirmation: export the bundle
    under `policy`, pin it (`pinner(manifest, files) -> cid` — the injected IPFS transport), and
    file the `publication` record (date-sharded on `published_at`). Returns the publication yObj
    (with `cid`). The record is what makes the act auditable forever."""
    if not published_at or len(published_at) < 10:
        raise ValueError("published_at must be a full ISO date/datetime (YYYY-MM-DD…) — it is the "
                         "date-shard key for the publication ledger")
    manifest, files = export_public_bundle(book, prefix, key=key, policy=policy)
    cid = pinner(manifest, files)
    if not cid:
        raise ValueError("pinner returned no CID — the publication did not happen; nothing recorded")
    try:
        book.resolve(local_type_path("publication"))
    except NotInTree:
        define_local_type(book, _PUBLICATION_TYPE_DOC, key=key, signer=signer)
    pub_id = name or f"pub-{uuid5(_UUID_NS, f'{prefix}:{cid}').hex[:12]}"
    yobj = {
        "ytype": PUBLICATION_YTYPE, "ytype_label": "Publication",
        "name": pub_id, "label": f"{prefix} → {cid[:16]}…",
        "description": f"published {prefix} under {policy} at {published_at}",
        "uuid": str(uuid5(_UUID_NS, f"publication:{prefix}:{cid}")),
        "graph": [], "prefix": prefix, "policy": policy, "cid": cid,
        "bundle_root": manifest["bundle_root"], "entry_count": len(manifest["entries"]),
        "published_at": published_at,
    }
    validate_yobj(yobj, require_schema=True, load=book_local_resolver(book, key=key))
    path = f"{PUBLICATIONS_PREFIX}{published_at[:7]}/{published_at[8:10]}/{pub_id}.yobj"
    book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=PUBLICATION_YTYPE)
    return yobj


def list_publications(book: Any, *, key: bytes) -> list:
    """Everything this book ever made public — the ledger, chronological."""
    from .inspect import read_record
    out = [read_record(book, path, key=key)
           for path, _k in sorted(book.walk())
           if path.startswith(PUBLICATIONS_PREFIX) and path.endswith(".yobj")]
    return out
