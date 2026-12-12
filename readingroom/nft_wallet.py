"""My NFTs (plan R7): what an identity owns and holds on its chain's pallet_nfts, read only.

The operator's ask (OAR, 5 Dec 2026): artists "should also have a way to see the NFTs in reading room". The page
lists, for the room's active identity on one archive:

- the collections it OWNS (`CollectionAccount`, `NftReader.collections_of`);
- every item it HOLDS (`Account`, `NftReader.held_by`), its own collections' and anyone else's;
- for each item: what the chain points at, the `nft_item` record that pointer names (its metadata), a picture
  when the record it stands for is an image this room can read, the identity's own ledger entries about it (its
  nfts book's `/ledger/`, entries it SIGNED), and the record it stands for (`properties.metarium`), opened in the
  archive browser;
- the items it SENT AWAY: a landed `transfer` it signed, for an item the chain says it no longer holds.

Nothing here signs or writes. Every read that fails is said beside what it could not fill, never guessed around:
a relay door that cannot list `Account` still shows the items of the identity's own collections and says the rest
could not be listed. Anyone can mint into anyone's address, so what the chain and other books hand back is treated
as untrusted: a malformed record shows as an error on its own card, never as a failed page, and the number of items
read per load is capped (`NftReader.MAX_HELD`).
"""
from __future__ import annotations

import re
import threading
from typing import Any, Optional
from urllib.parse import quote

from . import nft_mint as N
from .session import JoinError, _call

LEDGER_YTYPE = N.ytype_of("nft_ledger_entry")
ITEM_YTYPE = N.ytype_of("nft_item")
COLLECTION_YTYPE = N.ytype_of("nft_collection")
MAX_LEDGER = 5000          # entries read from one nfts book; more is said, not silently cut
_BLAKE = re.compile(r"/blake3/[0-9a-f]{2}/[0-9a-f]{2}/([0-9a-f]{64})")


def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _id(v: Any) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 2 ** 32 - 1:
        return None
    return v


def _int(v: Any) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _media_href(archive: str, book: str, kuri: str, mime: str) -> str:
    return (f"/media/{quote(archive, safe='')}/{quote(book, safe='')}?kuri={quote(kuri, safe='')}"
            f"&type_hint={quote(mime, safe='')}")


def picture_of(record: Any) -> Optional[tuple[str, str]]:
    """(kuri, mime) of what can show a record as a picture: its own content when that is an image, else its
    thumbnail. None when it has neither."""
    if not isinstance(record, dict):
        return None
    src = _d(record.get("source"))
    mime = str(src.get("mime_type") or record.get("mime_type") or "")
    kuri = src.get("kuri")
    if not kuri and isinstance(src.get("ypath"), str):
        m = _BLAKE.search(src["ypath"])
        kuri = f"blake3://{m.group(1)}" if m else None
    if mime.startswith("image/") and isinstance(kuri, str) and N._KURI_RE.fullmatch(kuri):
        return kuri, mime
    th = _d(record.get("thumbnail"))
    if isinstance(th.get("ypath"), str):
        m = _BLAKE.search(th["ypath"])
        tmime = str(th.get("mime_type") or "image/jpeg")
        if m and tmime.startswith("image/"):
            return f"blake3://{m.group(1)}", tmime
    return None


def _entry_view(path: str, rec: dict) -> Optional[dict]:
    """A ledger entry as the page shows it, or None when it does not name a collection by a whole-number id."""
    ch = _d(rec.get("chain"))
    c = _id(ch.get("collection"))
    if c is None:
        return None
    dep = _int(rec.get("deposit_plancks"))
    out = {"path": path, "op": str(rec.get("op") or ""), "status": str(rec.get("status") or ""),
           "at": str(rec.get("at") or ""), "collection": c, "item": _id(ch.get("item")),
           "signer": rec.get("signer") if isinstance(rec.get("signer"), str) else None,
           "deposit_plancks": dep, "deposit_mai": N.format_mai(dep)}
    for k in ("record", "subject"):
        if isinstance(rec.get(k), str):
            out[k] = rec[k]
    ext = _d(rec.get("extrinsic"))
    if ext:
        out["extrinsic"] = {k: ext[k] for k in ("hash", "block_hash", "block_number", "error")
                            if isinstance(ext.get(k), (str, int)) and not isinstance(ext.get(k), bool)}
    ed = _d(rec.get("edition"))
    label = N.edition_label(ed.get("number"), ed.get("size"))
    if label:
        out["edition"] = {"number": ed["number"], "size": ed["size"], "label": label}
    params = _d(rec.get("params"))
    if out["op"] == "transfer" and isinstance(params.get("dest"), str):
        out["to"] = params["dest"]
    return out


def _meta_view(rec: Any, ytype: str) -> Optional[dict]:
    """The NFT record's metadata fields, when `rec` is the record the pointer should name. Text fields only as
    text, structures only as structures: a record someone else wrote is not trusted to be well formed."""
    if not isinstance(rec, dict) or rec.get("ytype") != ytype:
        return None
    out: dict = {}
    for k in ("label", "description", "image", "animation_url", "external_url", "metadata_onchain"):
        if isinstance(rec.get(k), str):
            out[k] = rec[k]
    for k in ("metadata", "properties", "chain"):
        if isinstance(rec.get(k), dict):
            out[k] = rec[k]
    if isinstance(rec.get("attributes"), list):
        out["attributes"] = rec["attributes"]
    ed = edition_view(rec)
    if ed:
        out["edition"] = ed
    return out


def edition_view(rec: Any) -> Optional[dict]:
    """An edition's copy as the page shows it: {number, size, label: "3 of 10", license_ref}; a collection
    record's edition as {size, license_ref}. None for an NFT that is not part of an edition (every record minted
    before editions) or one whose edition fields do not hold together."""
    if not isinstance(rec, dict):
        return None
    size, number = rec.get("edition_size"), rec.get("edition_number")
    lic = rec.get("license_ref") if isinstance(rec.get("license_ref"), str) else None
    if number is None:
        ok = isinstance(size, int) and not isinstance(size, bool) and size >= 1
        return {"size": size, "license_ref": lic} if ok and rec.get("ytype") == COLLECTION_YTYPE else None
    label = N.edition_label(number, size)
    return {"number": number, "size": size, "label": label, "license_ref": lic} if label else None


def _subject_of(meta: Optional[dict]) -> tuple[Optional[str], Optional[str]]:
    """(uri, kuri) of what an nft_item stands for (`properties.metarium`), each None when absent or malformed."""
    m = _d(_d(_d(meta).get("properties")).get("metarium"))
    uri = m.get("uri") if isinstance(m.get("uri"), str) else None
    kuri = m.get("kuri") if isinstance(m.get("kuri"), str) else None
    return uri, kuri


def _subject_view(res: dict) -> dict:
    out = {k: res.get(k) for k in ("uri", "found", "why", "path", "browse", "note") if res.get(k) is not None}
    rec = res.get("record") if res.get("found") else None
    if isinstance(rec, dict):
        lab = rec.get("label") if isinstance(rec.get("label"), str) else rec.get("name")
        out["label"] = lab if isinstance(lab, str) else None
        out["ytype"] = rec.get("ytype") if isinstance(rec.get("ytype"), str) else None
    return out


class WalletService:
    """Reads only. `mint` is the room's MintService (the nfts book, the chain door, the identity's address);
    `metarium` resolves a metarium:// URI to a record in any book this room holds."""

    def __init__(self, mint, browse, metarium):
        self.mint = mint
        self.browse = browse
        self.metarium = metarium
        self._ledger_cache: dict = {}        # (archive, identity, book, root) -> (entries, note): a root names fixed bytes
        self._cache_lock = threading.Lock()

    # ------------------------------------------------------------------ the ledger
    def ledger(self, archive: str, nfts_book: str, genesis: str) -> tuple[list, Optional[str]]:
        """Every anchored `nft_ledger_entry` in the nfts book's /ledger/ on `genesis`, oldest first, and a note
        when not all of it could be read. Read through the book's plain worktree (never the staging surface), and
        kept per anchored root: a root names the tree's exact bytes, so a cached read never goes stale."""
        from content.navigate import walk_subtree_leaves
        kl, _ = self.mint.books.worktree(archive, nfts_book)
        root = _call(kl._origin_root)
        if not root:
            return [], None
        key = (archive, self.mint.books.join.active_identity(archive), nfts_book, root, genesis)
        with self._cache_lock:
            if key in self._ledger_cache:
                return self._ledger_cache[key]
        store = kl._proxy_store()
        leaves = []
        for path, kuri in _call(lambda: list(walk_subtree_leaves(store, root, "/ledger"))):
            leaves.append((path if path.startswith("/ledger/") else "/ledger/" + path.lstrip("/"), kuri))
        note = None
        if len(leaves) > MAX_LEDGER:
            note = f"the ledger holds {len(leaves)} entries; the newest {MAX_LEDGER} are shown"
            leaves = sorted(leaves)[-MAX_LEDGER:]
        got = self.browse.read_records(archive, nfts_book, [k for _, k in leaves])
        recs, errors = got.get("records") or {}, got.get("errors") or {}
        out = []
        for path, kuri in leaves:
            rec = recs.get(kuri)
            if not isinstance(rec, dict) or rec.get("ytype") != LEDGER_YTYPE:
                continue
            if _d(rec.get("chain")).get("genesis") != genesis:
                continue
            e = _entry_view(path, rec)
            if e is not None:
                out.append(e)
        if errors:
            unread = f"{len(errors)} ledger entr{'y' if len(errors) == 1 else 'ies'} could not be read"
            note = f"{note}; {unread}" if note else unread
        out.sort(key=lambda e: (e["at"], e["path"]))
        with self._cache_lock:
            if len(self._ledger_cache) > 64:
                self._ledger_cache.clear()
            self._ledger_cache[key] = (out, note)
        return out, note

    # ------------------------------------------------------------------ a metarium:// URI, resolved
    def _resolve(self, archive: str, uri: Optional[str], kuri: Optional[str] = None, *,
                 cache: Optional[dict] = None) -> dict:
        """{uri, found, why?, record?, archive?, book?, browse?, note?} for a metarium:// URI. Never raises.

        The page's OWN archive is asked first: a room can hold several identities, and a book of another archive
        on the same chain is that other identity's, not this page's. A pinned `kuri` (the version that was minted)
        is asked for first; when the record has changed since, its current version is shown and said so."""
        if cache is not None and (uri, kuri) in cache:
            return cache[(uri, kuri)]
        out = self._resolve_once(archive, uri, kuri)
        if kuri and not out.get("found") and out.get("book"):
            cur = self._resolve_once(archive, uri, None)
            if cur.get("found"):
                out = {**cur, "note": "the record has changed since it was minted; this is its current version"}
        if cache is not None:
            cache[(uri, kuri)] = out
        return out

    def _resolve_once(self, archive: str, uri: Optional[str], kuri: Optional[str]) -> dict:
        from .conversation import ConversationError, parse_uri
        from .metarium import browse_href
        if not isinstance(uri, str) or not uri:
            return {"uri": uri, "found": False, "why": "no metarium:// address is recorded"}
        try:
            p = parse_uri(uri)
        except ConversationError as e:
            return {"uri": uri, "found": False, "why": str(e)}
        base = {"uri": uri, "path": p["path"], "channel": p["channel"], "genesis": p["genesis"]}
        kuri = kuri or p.get("kuri")
        try:
            own = (self.mint.books.join.join_response(archive) or {}).get("genesis") == p["genesis"]
            book = next((b for b in self.mint.books.books(archive)
                         if own and b.get("has_key") and b.get("channel") is not None
                         and int(b["channel"]) == p["channel"]), None) if own else None
            if book is not None:
                b = book["uuid"]
                base.update(archive=archive, book=b)
                if kuri:
                    kl, _ = self.mint.books.worktree(archive, b)
                    if _call(kl.leaf_kuri_at, p["path"]) != kuri:
                        return {**base, "found": False, "why": "that version is not the record at this path now"}
                rec = self.browse.read_record(archive, b, p["path"], kuri)
                return {**base, "found": True, "record": rec, "browse": browse_href(archive, b, p["path"])}
            r = self.metarium.resolve(p["genesis"], p["channel"], p["path"], kuri)
        except JoinError as e:
            return {**base, "found": False, "why": str(e)}
        except Exception as e:  # noqa: BLE001 — a read of someone else's record: said on its card, never raised
            return {**base, "found": False, "why": f"{type(e).__name__}: {e}"}
        out = {**base, "found": bool(r.get("found"))}
        for k in ("why", "archive", "book", "browse"):
            if r.get(k) is not None:
                out[k] = r[k]
        if r.get("found"):
            out["record"] = r.get("record")
        return out

    def _picture(self, subject: dict) -> Optional[dict]:
        if not subject.get("found") or not subject.get("archive") or not subject.get("book"):
            return None
        pic = picture_of(subject.get("record"))
        if not pic:
            return None
        return {"src": _media_href(subject["archive"], subject["book"], pic[0], pic[1]), "mime": pic[1]}

    # ------------------------------------------------------------------ the page
    def mine(self, archive: str) -> dict:
        nb = self.mint.nfts_book(archive)
        chain_book = (nb or {}).get("book") or next(
            (b["uuid"] for b in self.mint.books.books(archive) if b.get("has_key")), None)
        if chain_book is None:
            raise JoinError("this identity holds no book in this archive, so the room has no door to the chain")
        genesis = self.mint._genesis(archive)
        _mb, _signer, address, rd = self.mint._chain(archive, chain_book)
        rd = MintRead(rd)
        out: dict = {"archive": archive, "identity": self.mint.books.join.active_identity(archive),
                     "address": address, "genesis": genesis, "nfts_book": nb,
                     "collections": [], "items": [], "sent": [], "notes": []}
        cache: dict = {}

        # the ledger: the entries THIS identity signed (an nfts book may be shared with other identities)
        ledger: list = []
        if nb is not None:
            try:
                got, note = self.ledger(archive, nb["book"], genesis)
                ledger = [e for e in got if e.get("signer") == address]
                if note:
                    out["notes"].append(note)
            except JoinError as e:
                out["ledger_error"] = f"the nfts book's ledger could not be read: {e}"
        else:
            out["notes"].append("no nfts book is chosen for this identity, so there is no ledger to show (the "
                                "Mint as NFT sheet chooses one)")
        by_item: dict = {}
        by_coll: dict = {}
        for e in ledger:
            if e["item"] is not None:
                by_item.setdefault((e["collection"], e["item"]), []).append(e)
            else:
                by_coll.setdefault(e["collection"], []).append(e)

        # what it owns and holds on chain
        try:
            owned = rd.collections_of(address)
        except JoinError as e:
            out["chain_error"] = str(e)
            owned = []
        held: list = []
        items: dict = {}                    # (c, i) -> the Item read, when the fallback already made it
        if "chain_error" not in out:
            try:
                held = rd.held_by(address)
                if getattr(rd.rd, "held_truncated", False):
                    out["notes"].append(f"this identity holds more than {N.NftReader.MAX_HELD} items; the first "
                                        f"{N.NftReader.MAX_HELD} are shown")
            except JoinError as e:
                # a door that cannot list `Account` (the relay serves no such read yet): the identity's own
                # collections are still walked, and the page says what could not be listed
                out["held_partial"] = (f"items held in other people's collections cannot be listed through this "
                                       f"chain door ({e}); only the items of your own collections are shown")
                try:
                    for c in owned:
                        for i in rd.item_ids(c["collection"]):
                            if len(held) >= N.NftReader.MAX_HELD:
                                break
                            it = rd.item(c["collection"], i)
                            if it and it.get("owner") == address:
                                held.append((c["collection"], i))
                                items[(c["collection"], i)] = it
                except JoinError as e2:
                    out["held_partial"] += f"; and those could not be read either: {e2}"
                    out["chain_error"] = str(e2)

        for c in owned:
            res = self._resolve(archive, _d(c.get("pointer")).get("metarium"), cache=cache)
            rec = res.get("record") if res.get("found") else None
            out["collections"].append({
                "collection": c["collection"], "items": c["items"], "owner": c.get("owner"),
                "roles": c.get("roles"), "can_mint": c.get("can_mint"), "metadata_onchain": c.get("metadata"),
                "pointer": c.get("pointer"),
                "metadata": _meta_view(rec, COLLECTION_YTYPE), "metadata_why": None if rec else res.get("why"),
                "edition": edition_view(rec) if (rec or {}).get("ytype") == COLLECTION_YTYPE else None,
                "record_href": res.get("browse"), "ledger": by_coll.get(c["collection"], [])})

        coll_owner: dict = {c["collection"]: c.get("owner") for c in owned}
        for (c, i) in held:
            entries = by_item.get((c, i), [])
            try:
                it = items.get((c, i)) or rd.item(c, i)
                if it is None or it.get("owner") != address:
                    raise JoinError(f"item {c}/{i} moved or was burned while this page was read — reload")
                if c not in coll_owner:
                    coll_owner[c] = (rd.collection(c) or {}).get("owner")
                out["items"].append(self._item_view(archive, it, coll_owner.get(c), address, entries, cache))
            except Exception as e:  # noqa: BLE001 — one bad item (a hostile record, a failed read) is its own card
                why = str(e) if isinstance(e, JoinError) else f"{type(e).__name__}: {e}"
                out["items"].append({"collection": c, "item": i, "error": why, "ledger": entries})

        # sent away: a landed transfer it signed, for an item the chain says it no longer holds. Claimed only where
        # the holdings were actually read: everywhere when `Account` was listed, its own collections when not
        if "chain_error" not in out:
            holding = set(held)
            own_ids = {c["collection"] for c in owned}
            for key, entries in sorted(by_item.items()):
                if key in holding or ("held_partial" in out and key[0] not in own_ids):
                    continue
                sent = [e for e in entries if e["op"] == "transfer" and e["status"] == "landed"]
                if not sent:
                    continue
                last = sent[-1]
                subject = next((e.get("subject") for e in reversed(entries) if e.get("subject")), None)
                out["sent"].append({"collection": key[0], "item": key[1], "to": last.get("to"),
                                    "edition": next((e["edition"] for e in reversed(entries) if e.get("edition")),
                                                    None),
                                    "at": last.get("at"), "extrinsic": last.get("extrinsic"),
                                    "subject": _subject_view(self._resolve(archive, subject, cache=cache)),
                                    "ledger": entries})
        elif any(e["op"] == "transfer" for es in by_item.values() for e in es):
            out["notes"].append("the chain could not be read, so which items were sent away is not shown")
        return out

    def _item_view(self, archive: str, it: dict, collection_owner: Optional[str], address: str, entries: list,
                   cache: Optional[dict] = None) -> dict:
        c, i = it["collection"], it["item"]
        ptr = _d(it.get("pointer"))
        res = self._resolve(archive, ptr.get("metarium"), cache=cache)
        rec = res.get("record") if res.get("found") else None
        meta = _meta_view(rec, ITEM_YTYPE)
        # what the NFT stands for: its record's `properties.metarium` (the version minted), else this identity's
        # ledger
        subject_uri, subject_kuri = _subject_of(meta)
        if not subject_uri:
            subject_uri = next((e.get("subject") for e in reversed(entries) if e.get("subject")), None)
        subject = self._resolve(archive, subject_uri, subject_kuri, cache=cache)
        why = None
        if not meta:
            if not ptr.get("metarium"):
                why = "the chain's metadata names no metarium:// record"
            elif rec is not None:
                why = "the record the chain names is not an NFT item record"
            else:
                why = res.get("why")
        return {"collection": c, "item": i, "owner": it.get("owner"), "collection_owner": collection_owner,
                "own_collection": collection_owner == address, "metadata_onchain": it.get("metadata"),
                "pointer": it.get("pointer"), "metadata": meta, "metadata_why": why,
                "edition": (meta or {}).get("edition"),
                "record_href": res.get("browse"), "subject": _subject_view(subject),
                "image": self._picture(subject), "ledger": entries}


class MintRead:
    """A chain read through `NftReader`, its failures said as JoinError (what the page shows)."""

    def __init__(self, rd):
        self.rd = rd

    def __getattr__(self, name):
        fn = getattr(self.rd, name)

        def call(*a):
            try:
                return fn(*a)
            except JoinError:
                raise
            except Exception as e:  # noqa: BLE001
                raise JoinError(f"pallet_nfts could not be read: {type(e).__name__}: {e}") from e
        return call


__all__ = ["WalletService", "edition_view", "picture_of"]
