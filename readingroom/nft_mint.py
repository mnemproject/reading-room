"""Mint as NFT (plan A1): read a chain's pallet_nfts, and derive an NFT's metadata from a yObj.

The operator, 2026-11-29: "choose any yobj and mint into an existing collection you control or a new collection. The
collection metadata and the NFT item metadata are derived from the yobj, and the NFT metadata is itself saved with
the custodian in one channel." The answers to the open questions (same day) settle the shape:

- the NFT data lives in a DEDICATED `nfts` channel per identity (linked from the principal book), not in the
  principal book itself;
- what the chain holds for each collection and item is a small JSON naming the metadata BOTH ways,
  `{"ipfs": "ipfs://<cid>", "metarium": "metarium://<genesis>/<channel>/<path>"}`: anyone can read the first, a
  Reading Room resolves the second. It must fit pallet_nfts' `StringLimit` (256 bytes), and `pointer()` refuses
  one that does not rather than truncating it;
- deposits come from the minting identity's own balance; the room shows deposit against balance.

In the nfts channel (all paths are book paths in that channel):

    /collections/<c>/collection.yobj          the collection's record (nft_collection)
    /collections/<c>/items/<i>.yobj           the item's record (nft_item)
    /ledger/<yyyy>/<mm>/<dd>/<hhmmss>-<op>-<c>[-<i>].yobj   one nft_ledger_entry per chain action, append-only

EDITIONS (T7): an edition is N numbered copies (1 of N … N of N) of one record, minted into a collection of its
own whose `max_supply` is N, fixed when it is created: the chain then refuses copy N+1 (`MaxSupplyReached`), and the
room refuses it before anything is signed. Copy n is item n-1, so a number is never issued twice (a burned copy's
id keeps its record in the nfts book and is never minted over). The collection's record carries `edition_size`,
each copy's record `edition_number` and `edition_size`, and both a nullable `license_ref` (the license record it is
offered under; the `license` yType is its own). Records minted before editions carry none of these and read as
before (the types grew additively: 1.0.0 → 1.1.0).

Each record holds its metadata JSON by content address (`source`, the room's preservation model: the folder holds
the record, the store holds the file), and names the JSON's exact bytes by IPFS CID. The JSON keeps the NFT
convention's own `name` (a display name), which a yObj's `name` cannot carry (a yObj name is a path-safe slug), so
the JSON is its own file and not the record. The chain's pointer names the JSON by ipfs:// and the record by
metarium:// (a room resolving the record serves the JSON through its `source`).

Everything that derives is PURE (no I/O): the room's routes (A2) read the yObj and the chain, call these, stage
what they return, and show the batch. Chain reads go through `NftReader`, over anything with substrateinterface's
`query` / `query_map` (the node RPC door; the relay has no storage reads yet).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote

from .identity import MAI, format_mai
from .links import EXTERNAL, LinkError, classify

TYPES_DIR = Path(__file__).parent / "types"
PALLET = "Nfts"
STRING_LIMIT = 256          # pallet_nfts StringLimit on the reference runtime (metadata is a BoundedVec<u8, 256>)

#: The reference runtime's deposits (spec 105+; metarium-chain-operator references/pallet-api.md). A live chain's
#: constants win when the reader can ask for them (`NftReader.deposits`).
REFERENCE_DEPOSITS = {
    "collection": 10 * MAI,             # CollectionDeposit
    "item": 1 * MAI,                    # ItemDeposit
    "metadata_base": 10 ** 10,          # MetadataDepositBase, 10 mMAI
    "per_byte": 10 ** 6,                # DepositPerByte, 1 µMAI
}
_CONSTS = {"collection": "CollectionDeposit", "item": "ItemDeposit",
           "metadata_base": "MetadataDepositBase", "per_byte": "DepositPerByte"}

# CollectionRole bitflags (pallet_nfts types.rs): Issuer mints, Freezer locks, Admin sets metadata.
ROLE_ISSUER, ROLE_FREEZER, ROLE_ADMIN = 1, 2, 4
_ROLE_BITS = {"issuer": ROLE_ISSUER, "freezer": ROLE_FREEZER, "admin": ROLE_ADMIN}

TYPE_NAMES = ("nft_collection", "nft_item", "nft_ledger_entry")
OPS = ("create", "mint", "set_collection_metadata", "set_metadata", "transfer", "burn")
_U32 = 2 ** 32 - 1
_GENESIS_RE = re.compile(r"0x[0-9a-f]{64}")
_KURI_RE = re.compile(r"blake3://[0-9a-f]{64}")
_IMAGE = ("image/",)
_MOVING = ("video/", "audio/", "model/")


class NftMintError(ValueError):
    """A mint that cannot be planned as asked. The message names what is wrong."""


# ------------------------------------------------------------------ types
def type_doc(name: str) -> dict:
    if name not in TYPE_NAMES:
        raise NftMintError(f"{name!r} is not an NFT type ({', '.join(TYPE_NAMES)})")
    return json.loads((TYPES_DIR / f"{name}.ytype").read_text(encoding="utf-8"))


def ytype_of(name: str) -> str:
    return f"/ytypes/{name}/"


def local_loader() -> Callable[[str], Optional[dict]]:
    """A schema loader that knows the three NFT types and falls back to the yettagam bundle."""
    from content import schema as S
    docs = {n: type_doc(n) for n in TYPE_NAMES}

    def load(name: str):
        short = str(name).strip("/").split("/")[-1]
        return docs.get(short) or S._load(name)
    return load


def validate(record: dict) -> dict:
    """Strictly validate an NFT record against its book-local type. Returns the record; raises NftMintError."""
    from content import schema as S
    try:
        S.validate_yobj_strict(record, load=local_loader())
    except Exception as e:  # noqa: BLE001 — the validator's own error types vary; the message is what matters
        raise NftMintError(f"{record.get('ytype')} record does not validate: {e}") from None
    if record.get("ytype") == ytype_of("nft_item") and \
            ("edition_number" in record or "edition_size" in record) and \
            edition_label(record.get("edition_number"), record.get("edition_size")) is None:
        raise NftMintError("an edition's copy carries both edition_number and edition_size, the number from 1 to "
                           f"the size — not {record.get('edition_number')!r} of {record.get('edition_size')!r}")
    return record


def _base(name: str, *, slug: str, label: str, uuid: Optional[str] = None) -> dict:
    import uuid as _uuid
    doc = type_doc(name)
    return {"ytype": ytype_of(name), "ytype_label": doc["label"], "ytype_version": doc["$version"],
            "ytype_uri": f"https://yettagam.net/ytypes/{name}/{doc['$version']}/{name}.ytype",
            "uuid": uuid or str(_uuid.uuid4()), "name": slug, "label": label}


# ------------------------------------------------------------------ coordinates
def check_id(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _U32:
        raise NftMintError(f"{what} must be a whole number from 0 to {_U32}, not {value!r}")
    return value


def check_genesis(genesis: Any) -> str:
    if not isinstance(genesis, str) or not _GENESIS_RE.fullmatch(genesis):
        raise NftMintError(f"genesis {genesis!r} is not 0x + 64 lowercase hex")
    return genesis


def metarium_uri(genesis: str, channel: int, path: str) -> str:
    """`metarium://<genesis>/<channel>/<path>`, the same spelling the conversation records use (path keeps `/`;
    anything outside the unreserved set is percent-encoded)."""
    check_genesis(genesis)
    check_id(channel, "channel")
    if not isinstance(path, str) or not path.startswith("/") or "//" in path or \
            any(s in (".", "..") for s in path.split("/")):
        raise NftMintError(f"path {path!r} is not a clean absolute book path")
    return f"metarium://{genesis}/{int(channel)}/{quote(path.lstrip('/'), safe='/-._~')}"


def collection_dir(collection: int) -> str:
    return f"/collections/{check_id(collection, 'collection')}"


def collection_record_path(collection: int) -> str:
    return f"{collection_dir(collection)}/collection.yobj"


def item_record_path(collection: int, item: int) -> str:
    return f"{collection_dir(collection)}/items/{check_id(item, 'item')}.yobj"


def ledger_path(at: str, op: str, collection: int, item: Optional[int] = None, *, nonce: Optional[str] = None) -> str:
    """`/ledger/<yyyy>/<mm>/<dd>/<hhmmss>-<op>-<c>[-<i>]-<nonce>.yobj` (UTC). The nonce (6 hex, random unless
    given) keeps two entries of the same op on the same NFT in the same second apart: the ledger only grows."""
    import secrets
    if op not in OPS:
        raise NftMintError(f"op {op!r} is not one of {', '.join(OPS)}")
    t = _parse_time(at)
    nonce = nonce or secrets.token_hex(3)
    if not re.fullmatch(r"[0-9a-f]{6}", nonce):
        raise NftMintError(f"nonce {nonce!r} is not 6 lowercase hex")
    tail = f"{check_id(collection, 'collection')}" + (f"-{check_id(item, 'item')}" if item is not None else "")
    return f"/ledger/{t:%Y/%m/%d}/{t:%H%M%S}-{op}-{tail}-{nonce}.yobj"


def _parse_time(at: str) -> datetime:
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        raise NftMintError(f"{at!r} is not an RFC 3339 time") from None
    if t.tzinfo is None:
        raise NftMintError(f"{at!r} needs a zone (Z or ±hh:mm)")
    return t.astimezone(timezone.utc)


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ the metadata, derived (pure)
def _text(v: Any) -> Optional[str]:
    return v.strip() if isinstance(v, str) and v.strip() else None


_CID_RE = re.compile(r"(b[a-z2-7]{20,100}|Qm[1-9A-HJ-NP-Za-km-z]{44})")
URI_SCHEMES = ("ipfs://", "metarium://", "https://")


def safe_uri(value: Optional[str], what: str) -> Optional[str]:
    """A URI that goes into the metadata (and so, frozen, into the CID-named JSON and the chain's pointer): only
    ipfs://, metarium:// or https://, with no whitespace or control characters. A page that renders the field as a
    link then never meets `javascript:` or `data:`. An https:// URI must be a page on the outside web (links.py,
    L1): never this room's own address or a `<name>.local` permalink, which no other machine can open."""
    if value is None:
        return None
    v = str(value).strip()
    if not v.lower().startswith(URI_SCHEMES) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in v):
        raise NftMintError(f"{what} must be an ipfs://, metarium:// or https:// URI, not {value!r}")
    if v.lower().startswith("https://"):
        try:
            if classify(v).kind != EXTERNAL:
                raise LinkError(f"{v!r} is not a web address")
        except LinkError as e:
            raise NftMintError(f"{what} must be a public https:// URI: {e}") from None
    return v


def media_uri(m: dict) -> Optional[str]:
    """`ipfs://<cid>` when the media's CID is known (anyone can read it), else its metarium:// URI. A CID that is
    not a CID, or a URI outside ipfs/metarium/https, is not used."""
    cid = _text((m or {}).get("cid"))
    if cid:
        return f"ipfs://{cid}" if _CID_RE.fullmatch(cid) else None
    uri = _text((m or {}).get("uri"))
    try:
        return safe_uri(uri, "media uri") if uri else None
    except NftMintError:
        return None


def _pick(media: Iterable[dict], prefixes: tuple) -> Optional[str]:
    for m in media or ():
        mime = str((m or {}).get("mime") or "").lower()
        if mime.startswith(prefixes):
            uri = media_uri(m)
            if uri:
                return uri
    return None


def subject_of(*, genesis: str, channel: int, path: str, kuri: Optional[str] = None) -> dict:
    """`properties.metarium`: where the yObj an NFT stands for lives."""
    out = {"genesis": check_genesis(genesis), "channel": check_id(channel, "channel"), "path": path,
           "uri": metarium_uri(genesis, channel, path)}
    if kuri:
        if not isinstance(kuri, str) or not _KURI_RE.fullmatch(kuri):
            raise NftMintError(f"kuri {kuri!r} is not blake3://<64 hex>")
        out["kuri"] = kuri
    return out


def derive_item(yobj: dict, *, subject: dict, media: Iterable[dict] = ()) -> dict:
    """The item metadata JSON for minting `yobj`, the NFT convention's fields:

    - `name` / `description` from the yObj (label, else name, else the file name; description, else a line naming
      its type and where it lives);
    - `image` from the first image among `media`, `animation_url` from the first video/audio/model, each
      `ipfs://<cid>` when its CID is known, else its metarium:// URI (`media`: [{mime, cid?, uri?}]);
    - no `external_url`: the record's chain address is `properties.metarium.uri`, and a `<name>.local` permalink
      opens only on this machine (links.py, L1). The person may type a public https:// page in the sheet;
    - `attributes[]` = its yType and version;
    - `properties.metarium` = `subject` ({genesis, channel, path, kuri?, uri}).

    Pure; the sheet lets the person edit the result before anything is staged."""
    if not isinstance(yobj, dict):
        raise NftMintError("the yObj to mint is not a JSON object")
    path = str(subject.get("path") or "")
    stem = path.rsplit("/", 1)[-1]
    stem = stem[:-len(".yobj")] if stem.endswith(".yobj") else stem
    ytype = _text(yobj.get("ytype")) or ""
    type_label = _text(yobj.get("ytype_label")) or ytype.strip("/").split("/")[-1] or "record"
    name = _text(yobj.get("label")) or _text(yobj.get("name")) or stem or "Untitled"
    out: dict = {"name": name,
                 "description": _text(yobj.get("description")) or f"{type_label} at {path}"}
    media = list(media or ())
    image, moving = _pick(media, _IMAGE), _pick(media, _MOVING)
    if image:
        out["image"] = image
    if moving:
        out["animation_url"] = moving
    attrs = []
    if ytype:
        attrs.append({"trait_type": "ytype", "value": ytype})
    if _text(yobj.get("ytype_version")):
        attrs.append({"trait_type": "ytype_version", "value": yobj["ytype_version"]})
    out["attributes"] = attrs
    out["properties"] = {"metarium": dict(subject)}
    return out


def derive_collection(book: dict, *, subject: Optional[dict] = None, image: Optional[str] = None) -> dict:
    """The collection metadata JSON for a NEW collection, from the book/channel the first yObj comes from (`book`:
    {label?, name?, description?, book?}): name, description, image. No `external_url` is derived (see
    `derive_item`); the person may type a public https:// page in the sheet.
    `subject` (optional) records which channel the collection was made for, as `properties.metarium`."""
    if not isinstance(book, dict):
        raise NftMintError("the book to name a collection after is not a JSON object")
    name = _text(book.get("label")) or _text(book.get("name")) or _text(book.get("book")) or "Collection"
    out: dict = {"name": name,
                 "description": _text(book.get("description")) or f"NFTs minted from {name}"}
    if image:
        out["image"] = safe_uri(image, "image")
    if subject:
        out["properties"] = {"metarium": dict(subject)}
    return out


def edited(derived: dict, edits: Optional[dict], *, allowed: Iterable[str]) -> dict:
    """Apply the person's edits from the sheet: only the named top-level fields, each a string ("" drops it), and
    never `properties` (what the NFT stands for is not editable; mint a different yObj instead)."""
    out = dict(derived)
    for k, v in (edits or {}).items():
        if k not in allowed:
            raise NftMintError(f"{k!r} is not an editable field ({', '.join(sorted(allowed))})")
        if v is None or (isinstance(v, str) and not v.strip()):
            if k in ("name", "description"):
                raise NftMintError(f"{k} cannot be empty")
            out.pop(k, None)
        elif isinstance(v, str):
            out[k] = v.strip() if k in ("name", "description") else safe_uri(v, k)
        else:
            raise NftMintError(f"{k} must be text, not {type(v).__name__}")
    return out


ITEM_EDITABLE = ("name", "description", "image", "animation_url", "external_url")

# ------------------------------------------------------------------ editions (pure)
MAX_EDITION_SIZE = 10_000      # copies in one edition
MAX_EDITION_BATCH = 50         # copies minted in one signing (two extrinsics each: mint + set_metadata)
_BOOK_PATH_RE = re.compile(r"/[^\s\x00-\x1f\x7f]{1,511}")


def check_edition_size(size: Any) -> int:
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_EDITION_SIZE:
        raise NftMintError(f"an edition's size must be a whole number from 1 to {MAX_EDITION_SIZE}, not {size!r}")
    return size


def check_license_ref(ref: Any) -> Optional[str]:
    """A license reference: None, an absolute book path (`/licenses/cc-by.yobj`), or an ipfs:// / metarium:// /
    https:// URI. Nothing else, and nothing with whitespace or control characters."""
    if ref is None or (isinstance(ref, str) and not ref.strip()):
        return None
    if not isinstance(ref, str):
        raise NftMintError(f"license_ref must be a path or a URI, not {type(ref).__name__}")
    r = ref.strip()
    if r.startswith("/"):
        if not _BOOK_PATH_RE.fullmatch(r) or "//" in r or any(x in (".", "..") for x in r.split("/")):
            raise NftMintError(f"license_ref {ref!r} is not a clean absolute book path")
        return r
    return safe_uri(r, "license_ref")


def edition_numbers(size: int, taken: Iterable[int], count: int) -> list[int]:
    """The next `count` copy numbers of an edition of `size` that `taken` (numbers already minted, or whose id
    holds a record) leaves free, lowest first. Refuses a count that would go past `size`: minting more than N is
    never planned."""
    check_edition_size(size)
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise NftMintError(f"how many copies to mint must be a whole number of at least 1, not {count!r}")
    if count > MAX_EDITION_BATCH:
        raise NftMintError(f"at most {MAX_EDITION_BATCH} copies are minted in one signing; mint the rest after")
    taken = set(taken)
    free = [n for n in range(1, size + 1) if n not in taken]
    if not free:
        raise NftMintError(f"this edition is complete: all {size} of {size} are minted, and an edition is never "
                           "minted past its size")
    if count > len(free):
        raise NftMintError(f"this edition of {size} has {len(free)} cop{'y' if len(free) == 1 else 'ies'} left; "
                           f"{count} cannot be minted (an edition is never minted past its size)")
    return free[:count]


def edition_label(number: Any, size: Any) -> Optional[str]:
    """"3 of 10", or None when the two do not make an edition (absent, not whole numbers, or 3 of 2)."""
    ok = all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in (number, size))
    return f"{number} of {size}" if ok and number <= size else None


def edition_copy(meta_doc: dict, *, number: int, size: int, license_ref: Optional[str] = None) -> dict:
    """Copy `number` of an edition of `size`: the item metadata JSON with its name numbered ("Sun (3 of 10)") and
    the edition said the NFT convention's way (attributes), and the license named in `properties` when there is
    one. Each copy's JSON is its own bytes, so its own CID."""
    if edition_label(number, size) is None:
        raise NftMintError(f"{number!r} of {size!r} is not a copy of an edition")
    out = dict(meta_doc)
    out["name"] = f"{meta_doc['name']} ({number} of {size})"
    out["attributes"] = [a for a in meta_doc.get("attributes") or []
                         if a.get("trait_type") not in ("edition_number", "edition_size")] + [
        {"trait_type": "edition_number", "value": number, "display_type": "number"},
        {"trait_type": "edition_size", "value": size, "display_type": "number"}]
    props = dict(meta_doc.get("properties") or {})
    if license_ref:
        props["license_ref"] = license_ref
    out["properties"] = props
    return out

COLLECTION_EDITABLE = ("name", "description", "image", "external_url")


def metadata_bytes(doc: dict) -> bytes:
    """The exact bytes a metadata JSON is kept and named by: canonical (sorted keys, no spaces, UTF-8)."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def cid_of(data: bytes) -> str:
    """IPFS CIDv1 (the bookmark profile: raw leaves, 256 KiB chunks, base32), computed here, nothing added."""
    from content.ipfs_cid import cid_of_bytes
    return cid_of_bytes(data)


def pointer(ipfs: str, metarium: str) -> bytes:
    """What the chain holds for a collection or an item: `{"ipfs": …, "metarium": …}`, compact. Refuses anything
    over `STRING_LIMIT` bytes: a truncated pointer names nothing, and the chain would refuse it anyway."""
    if not str(ipfs).startswith("ipfs://") or not str(metarium).startswith("metarium://"):
        raise NftMintError("the on-chain pointer needs an ipfs:// and a metarium:// URI")
    raw = json.dumps({"ipfs": ipfs, "metarium": metarium}, separators=(",", ":")).encode("utf-8")
    if len(raw) > STRING_LIMIT:
        raise NftMintError(f"the on-chain pointer is {len(raw)} bytes; pallet_nfts holds at most {STRING_LIMIT} "
                           f"— a shorter path in the nfts channel would fit")
    return raw


def parse_pointer(raw: bytes | str) -> Optional[dict]:
    """The pointer JSON back: {ipfs, metarium} when `raw` is one, else None (a plain URI, or a full metadata
    JSON someone else set)."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    text = text.strip().strip("\x00")
    if not text.startswith("{"):
        return None
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if isinstance(d, dict) and d and set(d) <= {"ipfs", "metarium"} and \
            all(isinstance(v, str) and v.startswith(f"{k}://") and not any(c.isspace() for c in v)
                for k, v in d.items()):
        return d
    return None


# ------------------------------------------------------------------ the records (pure)
def _record(name: str, meta_doc: dict, *, slug: str, record_path: str, genesis: str, nfts_channel: int,
            chain: dict, fields: tuple, source: Optional[dict], extra: Optional[dict] = None) -> dict:
    data = metadata_bytes(meta_doc)
    cid = cid_of(data)
    ipfs = f"ipfs://{cid}"
    on_chain = pointer(ipfs, metarium_uri(genesis, nfts_channel, record_path))
    rec = _base(name, slug=slug, label=meta_doc["name"])
    rec.update({k: meta_doc[k] for k in fields if k in meta_doc})
    rec["chain"] = chain
    rec["metadata"] = {"cid": cid, "ipfs": ipfs, "size": len(data)}
    rec["metadata_onchain"] = on_chain.decode("utf-8")
    rec["source"] = dict(source) if source else {"mime_type": "application/json"}
    rec.update(extra or {})
    return {"record_path": record_path, "json_bytes": data, "record": validate(rec), "onchain": on_chain}


def with_source(files: dict, source: dict) -> dict:
    """The same files with the record's `source` naming where its JSON was put (`ypath`, by content address)."""
    rec = dict(files["record"], source={"mime_type": "application/json", **source})
    return dict(files, record=validate(rec))


def _edition_fields(edition: Optional[dict], *, number: bool) -> dict:
    """The record fields of an edition ({size, license_ref?, number?}), checked; {} when it is not one."""
    if not edition:
        return {}
    size = check_edition_size(edition.get("size"))
    out = {"edition_size": size, "license_ref": check_license_ref(edition.get("license_ref"))}
    if number:
        n = edition.get("number")
        if edition_label(n, size) is None:
            raise NftMintError(f"copy {n!r} is not a number from 1 to {size}")
        out["edition_number"] = n
    return out


def collection_files(meta_doc: dict, *, genesis: str, nfts_channel: int, collection: int,
                     source: Optional[dict] = None, edition: Optional[dict] = None) -> dict:
    """The collection's record for the nfts channel, its metadata JSON's exact bytes, and what the chain is set
    to: {record_path, json_bytes, record, onchain}. `source` names where the JSON was put (A2 puts it first).
    `edition` ({size, license_ref?}) makes it an edition's collection: its record carries both."""
    return _record("nft_collection", meta_doc, slug=f"collection-{collection}",
                   record_path=collection_record_path(collection), genesis=genesis, nfts_channel=nfts_channel,
                   chain={"genesis": genesis, "collection": collection, "pallet": PALLET},
                   fields=("description", "image", "external_url", "properties"), source=source,
                   extra=_edition_fields(edition, number=False))


def item_files(meta_doc: dict, *, genesis: str, nfts_channel: int, collection: int, item: int,
               source: Optional[dict] = None, edition: Optional[dict] = None) -> dict:
    """The item's record, its metadata JSON's exact bytes, and what the chain is set to (see `collection_files`).
    `edition` ({number, size, license_ref?}) makes it an edition's copy: its record carries all three."""
    return _record("nft_item", meta_doc, slug=f"item-{collection}-{item}",
                   record_path=item_record_path(collection, item), genesis=genesis, nfts_channel=nfts_channel,
                   chain={"genesis": genesis, "collection": collection, "item": item, "pallet": PALLET},
                   fields=("description", "image", "animation_url", "external_url", "attributes", "properties"),
                   source=source, extra=_edition_fields(edition, number=True))


def ledger_entry(op: str, *, genesis: str, collection: int, item: Optional[int] = None, signer: str,
                 params: dict, deposit: int = 0, record: Optional[str] = None, subject: Optional[str] = None,
                 metadata_onchain: Optional[str] = None, status: str = "planned",
                 extrinsic: Optional[dict] = None, at: Optional[str] = None,
                 nonce: Optional[str] = None, edition: Optional[dict] = None) -> tuple[str, dict]:
    """One nft_ledger_entry and its path. `params` are the call's as submitted: addresses, ids and bytes, never
    key material (the caller passes what it composed)."""
    at = at or now()
    chain = {"genesis": check_genesis(genesis), "collection": check_id(collection, "collection"), "pallet": PALLET}
    if item is not None:
        chain["item"] = check_id(item, "item")
    path = ledger_path(at, op, collection, item, nonce=nonce)
    rec = _base("nft_ledger_entry", slug=path.rsplit("/", 1)[-1][:-len(".yobj")],
                label=f"{op} {collection}" + (f"/{item}" if item is not None else ""))
    what = f"item {collection}/{item}" if item is not None else f"collection {collection}"
    rec.update({"description": f"{op} on {what}, signed by {signer}", "op": op, "chain": chain, "signer": signer,
                "params": dict(params),
                "deposit_plancks": int(deposit), "status": status, "at": at})
    for k, v in (("record", record), ("subject", subject), ("metadata_onchain", metadata_onchain),
                 ("extrinsic", extrinsic)):
        if v:
            rec[k] = v
    if edition and edition_label(edition.get("number"), edition.get("size")):
        rec["edition"] = {"number": edition["number"], "size": edition["size"]}
    return path, validate(rec)


# ------------------------------------------------------------------ the batch (pure)
def metadata_deposit(n_bytes: int, deposits: dict) -> int:
    return int(deposits["metadata_base"]) + int(deposits["per_byte"]) * int(n_bytes)


def mint_calls(*, signer: str, collection: int, item: int, new_collection: bool,
               collection_onchain: Optional[bytes], item_onchain: bytes,
               deposits: Optional[dict] = None, max_supply: Optional[int] = None,
               more_items: Iterable[tuple[int, bytes]] = ()) -> list[dict]:
    """The extrinsics, in order, each {module, call, key, params, deposit, what}. A new collection is `create`d
    with the signer as admin (so it holds Issuer + Admin + Freezer) and minting restricted to the issuer (and
    `max_supply` items at most, an edition's size, LOCKED: its settings disable UnlockedMaxSupply, so
    `set_collection_max_supply` cannot raise it later); then `mint` to the signer, then the two metadata sets, then a
    `mint` + `set_metadata` for each of `more_items` ((item, its pointer), an edition's further copies).
    `collection_onchain` is None when an existing collection's metadata is left as it is. `key` names each call
    uniquely within the batch (the push's resume rule keys on it): the call's name, `:<item>` for item calls after
    the first."""
    dep = dict(REFERENCE_DEPOSITS, **(deposits or {}))
    if max_supply is not None:
        check_edition_size(max_supply)
    calls = []
    if new_collection:
        calls.append({"module": PALLET, "call": "create", "what": f"create collection {collection}"
                      + (f" (at most {max_supply} items)" if max_supply is not None else ""),
                      "deposit": int(dep["collection"]),
                      "params": {"admin": signer,
                                 "config": {"settings": SETTING_LOCKED_MAX_SUPPLY if max_supply is not None
                                            else 0, "max_supply": max_supply,
                                            "mint_settings": {"mint_type": "Issuer", "price": None,
                                                              "start_block": None, "end_block": None,
                                                              "default_item_settings": 0}}}})
    calls.append({"module": PALLET, "call": "mint", "what": f"mint item {collection}/{item}",
                  "deposit": int(dep["item"]),
                  "params": {"collection": collection, "item": item, "mint_to": signer, "witness_data": None}})
    if collection_onchain is not None:
        calls.append({"module": PALLET, "call": "set_collection_metadata",
                      "what": f"point collection {collection} at its metadata",
                      "deposit": metadata_deposit(len(collection_onchain), dep),
                      "params": {"collection": collection, "data": collection_onchain.decode("utf-8")}})
    calls.append({"module": PALLET, "call": "set_metadata", "what": f"point item {collection}/{item} at its metadata",
                  "deposit": metadata_deposit(len(item_onchain), dep),
                  "params": {"collection": collection, "item": item, "data": item_onchain.decode("utf-8")}})
    for i, onchain in more_items:
        calls.append({"module": PALLET, "call": "mint", "key": f"mint:{i}", "what": f"mint item {collection}/{i}",
                      "deposit": int(dep["item"]),
                      "params": {"collection": collection, "item": i, "mint_to": signer, "witness_data": None}})
        calls.append({"module": PALLET, "call": "set_metadata", "key": f"set_metadata:{i}",
                      "what": f"point item {collection}/{i} at its metadata",
                      "deposit": metadata_deposit(len(onchain), dep),
                      "params": {"collection": collection, "item": i, "data": onchain.decode("utf-8")}})
    for c in calls:
        c.setdefault("key", c["call"])
    return calls


def call_key(call: dict) -> str:
    """A call's key in its batch (a state file written before editions has none: its call names were unique)."""
    return call.get("key") or call["call"]


#: What each extrinsic's fee is assumed NOT to exceed when the room asks "can this identity afford the batch". The
#: chain's real fee is weight-based and not known before submission; a balance that covers the deposits but not the
#: fees would leave the batch half done (the mint landed, its metadata not), so the check keeps this margin.
FEE_ALLOWANCE_PER_CALL = 10 ** 11       # 0.1 MAI


def total_deposit(calls: Iterable[dict]) -> dict:
    calls = list(calls)
    total = sum(int(c.get("deposit") or 0) for c in calls)
    fees = FEE_ALLOWANCE_PER_CALL * len(calls)
    return {"plancks": total, "mai": format_mai(total), "fee_allowance": {"plancks": fees, "mai": format_mai(fees)},
            "needed": {"plancks": total + fees, "mai": format_mai(total + fees)}}


# ------------------------------------------------------------------ chain reads
def _v(x: Any) -> Any:
    """substrateinterface hands back ScaleType objects (`.value`); the chain double and plain values do not."""
    return getattr(x, "value", x)


def _key_id(k: Any) -> Optional[int]:
    k = _v(k)
    if isinstance(k, (list, tuple)):
        k = _v(k[-1]) if k else None
    try:
        return int(k)
    except (TypeError, ValueError):
        return None


def account_key_ids(key_hex: str, prefix_len: int) -> tuple[int, int]:
    """(collection, item) from a RAW `Account` storage key: after the `prefix_len`-byte prefix (pallet, map and the
    account's Blake2_128Concat) come `blake2_128(c) ‖ c_le32 ‖ blake2_128(i) ‖ i_le32`. Raises on any other shape."""
    try:
        b = bytes.fromhex(str(key_hex).removeprefix("0x"))
    except ValueError:
        raise NftMintError(f"{key_hex!r} is not a hex storage key") from None
    tail = b[prefix_len:]
    if len(tail) != 40:
        raise NftMintError(f"an Account storage key has a {len(tail)}-byte tail, not 40 (Blake2_128Concat of two "
                           "u32 ids) — this chain's pallet_nfts is not the one the room reads")
    return int.from_bytes(tail[16:20], "little"), int.from_bytes(tail[36:40], "little")


def _key_ids(k: Any) -> Optional[tuple[int, int]]:
    """(collection, item) from an `Account` map key as a `query_map` client hands it back already decoded: the ids
    left after the account prefix ([collection, item]) or the whole key ([account, collection, item]). None for
    anything else (the caller refuses it rather than dropping the row)."""
    k = _v(k)
    if not isinstance(k, (list, tuple)) or len(k) < 2:
        return None
    try:
        c, i = int(_v(k[-2])), int(_v(k[-1]))
    except (TypeError, ValueError):
        return None
    return (c, i) if 0 <= c <= _U32 and 0 <= i <= _U32 else None


def roles_of(value: Any) -> dict:
    """CollectionRoles as {issuer, admin, freezer}: the decoder hands back an int bitmask, a list of role names,
    or a {name: bool} map depending on its version."""
    v = _v(value)
    bits = 0
    if isinstance(v, (list, tuple)) and len(v) == 1 and isinstance(_v(v[0]), int) and not isinstance(_v(v[0]), bool):
        v = _v(v[0])                                  # the bitflags newtype, decoded as a one-element tuple
    if isinstance(v, int) and not isinstance(v, bool):
        bits = v
    elif isinstance(v, (list, tuple)):
        for n in v:
            bits |= _ROLE_BITS.get(str(n).lower(), 0)
    elif isinstance(v, dict):
        for n, on in v.items():
            if on:
                bits |= _ROLE_BITS.get(str(n).lower(), 0)
    return {n: bool(bits & b) for n, b in _ROLE_BITS.items()}


# CollectionSetting / ItemSetting bitflags hold the DISABLED settings (0 = all enabled).
SETTING_TRANSFERABLE = 1          # CollectionSetting::TransferableItems / ItemSetting::Transferable
SETTING_UNLOCKED_METADATA = 2
SETTING_LOCKED_MAX_SUPPLY = 8     # CollectionSetting::UnlockedMaxSupply DISABLED: max_supply can never change


def _bits(v: Any) -> int:
    """A settings bitflag as the decoder hands it back: an int, a one-element tuple/list (the u64 newtype), or a
    list of disabled setting names."""
    v = _v(v)
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return v
    if isinstance(v, dict) and len(v) == 1:
        return _bits(next(iter(v.values())))
    if isinstance(v, (list, tuple)):
        if len(v) == 1 and isinstance(_v(v[0]), int):
            return int(_v(v[0]))
        names = {"transferableitems": 1, "transferable": 1, "unlockedmetadata": 2, "unlockedattributes": 4,
                 "unlockedmaxsupply": 8, "depositrequired": 16}
        return sum(names.get(str(n).lower(), 0) for n in v)
    return 0


def config_of(value: Any) -> dict:
    """`CollectionConfigOf` as what a mint needs to know: mint type, max supply, price, and whether collection or
    new-item metadata is locked. An absent config reads as fully locked (nothing is claimed that cannot be checked)."""
    v = _v(value)
    if not isinstance(v, dict):
        return {"mint_type": None, "max_supply": None, "price": None, "metadata_locked": True,
                "item_metadata_locked": True}
    ms = _v(v.get("mint_settings")) or {}
    mt = _v(ms.get("mint_type"))
    if isinstance(mt, dict):
        mt = next(iter(mt), None)
    maxs = _v(v.get("max_supply"))
    return {"mint_type": str(mt) if mt is not None else None,
            "max_supply": int(maxs) if maxs is not None else None,
            "price": _v(ms.get("price")),
            "metadata_locked": bool(_bits(v.get("settings")) & SETTING_UNLOCKED_METADATA),
            "item_metadata_locked": bool(_bits(ms.get("default_item_settings")) & SETTING_UNLOCKED_METADATA)}


def _bytes_of(data: Any) -> bytes:
    from .nft import decode_item_metadata
    return decode_item_metadata(_v(data))


class NftReader:
    """pallet_nfts reads over a substrateinterface-shaped client (`query`, `query_map`, optionally `get_constant`).
    Every read says what it found; nothing here guesses an id."""

    def __init__(self, client: Any):
        self.client = client
        self.deposits_source = "reference runtime"   # set by deposits(): "chain" when its constants were asked

    def _q(self, storage: str, params: list) -> Any:
        return _v(self.client.query(PALLET, storage, params))

    def deposits(self) -> dict:
        """The chain's own deposit constants when it can be asked, else the reference runtime's."""
        out = dict(REFERENCE_DEPOSITS)
        self.deposits_source = "reference runtime"
        get = getattr(self.client, "get_constant", None)
        if callable(get):
            self.deposits_source = "chain"
            for k, name in _CONSTS.items():
                try:
                    v = _v(get(PALLET, name))
                    if v is not None:
                        out[k] = int(v)
                except Exception:  # noqa: BLE001 — an older node or a double without constants: keep the reference
                    pass
        return out

    def next_collection_id(self) -> int:
        """`NextCollectionId` (None before the first collection = 0). A PREDICTION: another account's `create`
        can take it first, which the mint checks against the `Created` event before going on."""
        v = self._q("NextCollectionId", [])
        return int(v) if v is not None else 0

    def collection(self, collection: int) -> Optional[dict]:
        d = self._q("Collection", [check_id(collection, "collection")])
        if not d:
            return None
        meta = self._q("CollectionMetadataOf", [collection])
        out = {"collection": collection, "owner": d.get("owner"), "items": int(d.get("items") or 0)}
        if meta and meta.get("data") is not None:
            raw = _bytes_of(meta["data"])
            out["metadata"] = raw.decode("utf-8", errors="replace")
            ptr = parse_pointer(raw)
            if ptr:
                out["pointer"] = ptr
        return out

    def collections_of(self, address: str) -> list[dict]:
        """Collections `address` OWNS (`CollectionAccount`), each with its roles for that address and what may be
        done: `can_mint` (Issuer) and `can_set_metadata` (Admin). A collection where the address holds a role but
        is not the owner is not listed: the chain indexes roles by collection, not by account."""
        out = []
        for k, _ in self.client.query_map(PALLET, "CollectionAccount", [address]) or []:
            cid = _key_id(k)
            if cid is None:
                continue
            c = self.collection(cid)
            if c is None:
                continue
            roles = roles_of(self._q("CollectionRoleOf", [cid, address]))
            cfg = config_of(self._q("CollectionConfigOf", [cid]))
            supply_left = cfg["max_supply"] is None or c["items"] < cfg["max_supply"]
            c.update(roles=roles, config=cfg,
                     can_mint=roles["issuer"] and cfg["mint_type"] in ("Issuer", "Public") and supply_left
                     and cfg["price"] is None,
                     can_set_metadata=roles["admin"] and not cfg["metadata_locked"]
                     and not cfg["item_metadata_locked"])
            out.append(c)
        return sorted(out, key=lambda c: c["collection"])

    #: items listed from `Account` for one address; more is said (`held_truncated`), never silently cut
    MAX_HELD = 200
    _KEYS_PAGE = 200

    def held_by(self, address: str) -> list[tuple[int, int]]:
        """Every (collection, item) `address` HOLDS, in anyone's collection: pallet_nfts' `Account` index
        (AccountId, CollectionId, ItemId) → (), read by its first key. `collections_of` lists only the collections
        an address owns; this is what it holds. At most `MAX_HELD` (`held_truncated` says when there were more).

        On a node (substrateinterface) the keys are read RAW: `query_map` on a 3-key NMap with one prefix param
        mis-decodes the key remainder (substrate-interface 1.9: it indexes past the decoded tuple, and with
        `ignore_decoding_errors` every row comes back as None), so it would list nothing without saying so. The
        tail after the account prefix is `blake2_128(c) ‖ c_le32 ‖ blake2_128(i) ‖ i_le32`. Any other client (the
        relay, a double) goes through `query_map`; a key that does not decode raises rather than being dropped."""
        self.held_truncated = False
        c = self.client
        if callable(getattr(c, "create_storage_key", None)) and callable(getattr(c, "rpc_request", None)):
            return self._held_raw(address)
        out = set()
        for k, _ in c.query_map(PALLET, "Account", [address]) or []:
            ids = _key_ids(k)
            if ids is None:
                raise NftMintError(f"an Account key for {address} did not decode ({_v(k)!r}) — the items it "
                                   "holds cannot be listed through this client")
            out.add(ids)
            if len(out) > self.MAX_HELD:
                self.held_truncated = True
                break
        return sorted(out)[:self.MAX_HELD]

    def _held_raw(self, address: str) -> list[tuple[int, int]]:
        c = self.client
        prefix = c.create_storage_key(PALLET, "Account", [address]).to_hex()
        plen = len(bytes.fromhex(prefix.removeprefix("0x")))
        at = c.get_block_hash(None)                    # one block: the pages agree with each other
        out, start = [], prefix
        while True:
            got = c.rpc_request("state_getKeysPaged", [prefix, self._KEYS_PAGE, start, at])
            keys = (got or {}).get("result") or []
            for k in keys:
                out.append(account_key_ids(k, plen))
                if len(out) > self.MAX_HELD:
                    self.held_truncated = True
                    return sorted(out)[:self.MAX_HELD]
            if len(keys) < self._KEYS_PAGE:
                return sorted(set(out))
            start = keys[-1]

    def item_ids(self, collection: int) -> list[int]:
        ids = [_key_id(k) for k, _ in self.client.query_map(PALLET, "Item", [check_id(collection, "collection")])
               or []]
        return sorted(i for i in ids if i is not None)

    def next_item_id(self, collection: int) -> int:
        """One past the highest item id the collection holds NOW (pallet_nfts has no item counter). A burned id is
        gone from `Item`, so this can hand it out again: the caller also skips ids its own nfts book already has a
        record for (`MintService.plan`)."""
        ids = self.item_ids(collection)
        return ids[-1] + 1 if ids else 0

    def transfer_block(self, collection: int, item: int) -> Optional[str]:
        """Why pallet_nfts would refuse to transfer the item, or None when it can move. The collection's
        `TransferableItems` setting disabled → `ItemsNonTransferable`; the item's `Transferable` setting disabled
        (`lock_item_transfer`, or the collection's default for new items) → `ItemLocked`. A config the chain does not
        hold cannot be checked, and is refused rather than assumed open."""
        c, i = check_id(collection, "collection"), check_id(item, "item")
        cfg = self._q("CollectionConfigOf", [c])
        if not isinstance(_v(cfg), dict):
            return f"the chain holds no config for collection {c}, so whether its items can move cannot be checked"
        if _bits(_v(cfg).get("settings")) & SETTING_TRANSFERABLE:
            return (f"collection {c}'s items are non-transferable — its creator disabled transfers for the whole "
                    "collection (pallet_nfts ItemsNonTransferable)")
        icfg = self._q("ItemConfigOf", [c, i])
        if icfg is None:
            return f"the chain holds no config for item {c}/{i}, so whether it can move cannot be checked"
        if _bits(icfg) & SETTING_TRANSFERABLE:
            return (f"item {c}/{i} is locked: its transfer was locked by its collection's freezer or set "
                    "non-transferable when it was minted (pallet_nfts ItemLocked)")
        return None

    def item(self, collection: int, item: int) -> Optional[dict]:
        """The item's owner and what its metadata says, read back after a mint."""
        d = self._q("Item", [check_id(collection, "collection"), check_id(item, "item")])
        if not d:
            return None
        out = {"collection": collection, "item": item, "owner": d.get("owner")}
        meta = self._q("ItemMetadataOf", [collection, item])
        if meta and meta.get("data") is not None:
            raw = _bytes_of(meta["data"])
            out["metadata"] = raw.decode("utf-8", errors="replace")
            ptr = parse_pointer(raw)
            if ptr:
                out["pointer"] = ptr
        return out


__all__ = [
    "NftMintError", "NftReader", "PALLET", "REFERENCE_DEPOSITS", "STRING_LIMIT", "TYPE_NAMES",
    "collection_files", "collection_record_path", "derive_collection", "derive_item",
    "edited", "item_files", "item_record_path", "ledger_entry", "ledger_path", "media_uri",
    "metadata_bytes", "metarium_uri", "mint_calls", "parse_pointer", "pointer", "roles_of", "subject_of",
    "total_deposit", "type_doc", "validate", "with_source", "safe_uri", "config_of",
    "MAX_EDITION_BATCH", "MAX_EDITION_SIZE", "call_key", "check_edition_size", "check_license_ref",
    "edition_copy", "edition_label", "edition_numbers",
]
