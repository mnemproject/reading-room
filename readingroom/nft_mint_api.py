"""Mint as NFT (plan A2): the sheet's service and routes.

    GET  /api/archives/<a>/nfts                                 the nfts book, the identity, balance, collections
    POST /api/archives/<a>/nfts/book            {book}          choose the nfts book (a local setting)
    POST /api/archives/<a>/books/<book>/nft/plan                derive + price a mint of the yObj at `path` (no write)
    POST /api/archives/<a>/books/<nfts>/nfts/stage              stage it into the nfts book; shows the batch
    POST /api/archives/<a>/books/<nfts>/nfts/push               on the person's word: sign the extrinsics, record
                                                                each in the ledger, push the nfts book
    POST /api/archives/<a>/books/<nfts>/nfts/discard            unstage the staged mint

A mint is two things: chain calls (pallet_nfts: create, mint, set_collection_metadata, set_metadata) and one
commit to the nfts book (the metadata JSONs, their records, and a ledger entry per call). STAGE is free: it writes
only the person's local pending log and shows the batch (each call, its deposit in MAI, the balance it comes out of,
the paths of the commit). PUSH signs with the person's key, so it happens only on their word: the calls go first, in
order, each recorded as it lands (a retried push resumes after the last call that landed, never re-sending it), then
the ledger entries are staged beside the rest and the book is pushed with exactly those paths.

The NFT records name ids the chain has not issued yet. A new collection's id is `NextCollectionId` at plan time; the
push re-reads it before `create`, and checks the `Created` event's id after, and stops when another account took it
(the records would name someone else's collection). An item id is checked free before `mint`.

The book writes go under /api/archives/<a>/books/<nfts book>/…, so a write carrying `X-Mnem-Target` is held to the
target card of the book it writes (target_api), like every other book write.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import threading
from typing import Any, Optional

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse

from . import nft_mint as N
from .session import JoinError, _call

_NFTS_LABEL = re.compile(r"(?<![a-z0-9])nfts(?![a-z0-9])", re.I)
MAX_CID_BYTES = 512 * 2 ** 20      # media larger than this is not fingerprinted for image/animation_url
STATE = "nft-mint.json"            # the staged mint, per archive workspace: its plan and what has landed
_lock = threading.Lock()           # the state file: every read-modify-write of it holds this
_inflight: dict = {}               # archive -> Lock held for the WHOLE of a push or discard (one signing at a time)
_inflight_guard = threading.Lock()
_cids: dict = {}                   # media kuri -> its IPFS CID (a kuri names fixed bytes, so this never goes stale)
_mint_approving = contextvars.ContextVar("nft_mint_approving", default=False)   # the mint's OWN book push


def _busy(archive: str) -> threading.Lock:
    with _inflight_guard:
        return _inflight.setdefault(archive, threading.Lock())


RELAY_READS_BRANCH = "mnem-cloud relay/nfts-storage-reads"


class RelayNftStorage:
    """`query` / `query_map` for `NftReader` over the relay's NAMED pallet_nfts reads (`/chain/nfts/…`,
    `/chain/balance`), through the archive's own `RelayMnembook` (its URL and bearer, never another). An own-chain
    tenant keeps its node RPC in-VPC, so on the relay door this is the only way a room reads pallet_nfts. A relay
    deployed before those routes answers 404, which is said (with the change that adds them), never guessed around."""

    def __init__(self, mb):
        self.mb = mb
        self._cache: dict = {}      # one read pass; `clear()` after every submit, so a read-back sees the mint

    def clear(self) -> None:
        self._cache.clear()

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        key = (path, tuple(sorted((params or {}).items())))
        if key in self._cache:
            return self._cache[key]
        try:
            out = self.mb._get(path, params)
            self._cache[key] = out
            return out
        except Exception as e:  # noqa: BLE001
            if "HTTP 404" in str(e):
                raise JoinError(f"this archive's relay does not serve pallet_nfts reads yet ({path} → 404): they "
                                f"come with {RELAY_READS_BRANCH}, which is not deployed") from e
            raise

    def query(self, module: str, storage: str, params: list):
        if module != "Nfts":
            raise JoinError(f"the relay serves no {module}.{storage} read")
        if storage == "NextCollectionId":
            return self._get("/chain/nfts/next-collection-id").get("next")
        if storage in ("Collection", "CollectionMetadataOf", "CollectionConfigOf"):
            c = int(params[0])
            got = self._get("/chain/nfts/collection", {"collection": c})
            return got.get({"Collection": "details", "CollectionMetadataOf": "metadata",
                                              "CollectionConfigOf": "config"}[storage])
        if storage == "CollectionRoleOf":
            return self._get("/chain/nfts/role", {"collection": int(params[0]), "address": params[1]}).get("roles")
        if storage in ("Item", "ItemMetadataOf"):
            got = self._get("/chain/nfts/item", {"collection": int(params[0]), "item": int(params[1])})
            return got.get("details" if storage == "Item" else "metadata")
        raise JoinError(f"the relay serves no Nfts.{storage} read")

    def query_map(self, module: str, storage: str, params: list):
        if module == "Nfts" and storage == "CollectionAccount":
            out = self._get("/chain/nfts/owned", {"address": params[0]})
            ids = out.get("collections") or []
        elif module == "Nfts" and storage == "Item":
            out = self._get("/chain/nfts/item-ids", {"collection": int(params[0])})
            ids = out.get("items") or []
        else:
            raise JoinError(f"the relay serves no {module}.{storage} map")
        if out.get("truncated"):
            raise JoinError(f"the relay capped {storage} at {len(ids)} entries — too many to choose an id safely here")
        return [(i, None) for i in ids]

    def free_balance(self, address: str) -> int:
        self._cache.pop(("/chain/balance", (("address", address),)), None)
        return int(self._get("/chain/balance", {"address": address}).get("free") or 0)

    def nonces(self, address: str) -> tuple:
        """(the account's on-chain nonce, the next nonce counting the pool), fresh."""
        self.clear()
        chain = self._get("/chain/balance", {"address": address}).get("nonce")
        if chain is None:
            raise JoinError("this archive's relay does not report account nonces (/chain/balance has no nonce): "
                            f"they come with {RELAY_READS_BRANCH}")
        ctx = self.mb._get("/chain/signing-context", {"address": address, "include_metadata": "false"})
        return int(chain), int(ctx.get("next_nonce"))


def _on_relay(mb) -> bool:
    return callable(getattr(mb, "_relay_submit", None))


class MintService:
    def __init__(self, books, browse, staging):
        self.books = books
        self.browse = browse
        self.staging = staging
        if isinstance(getattr(staging, "approve_guards", None), list):
            staging.approve_guards.append(self._guard_approve)

    def _guard_approve(self, archive: str, book: str) -> None:
        """The plain push of a book holding a staged mint would publish NFT records with no NFT behind them (the
        mint signs its chain calls BEFORE its commit). Only the mint's own push stores them."""
        if _mint_approving.get():
            return
        try:
            st = self._state(archive)
        except ValueError:
            raise JoinError(f"the staged NFT mint's state file ({STATE}) is not readable JSON — nothing was pushed; "
                            "move it aside to continue") from None
        if st and st.get("plan", {}).get("nfts_book", {}).get("book") == book:
            raise JoinError("a staged NFT mint is in this book: sign it from the Mint as NFT sheet (the chain calls "
                            "go first) or discard it there — nothing was pushed")

    # ------------------------------------------------------------------ where
    def _settings(self, archive: str) -> dict:
        return self.books.join._read(archive, "settings.json") or {}

    def nfts_book(self, archive: str) -> Optional[dict]:
        """The book NFT data goes to: the person's choice (`settings.json` `nfts_book`), else the one book whose
        label names it (`nfts`). None when neither: the sheet asks for one."""
        offered = {b["uuid"]: b for b in self.books.books(archive)}
        chosen = self._settings(archive).get("nfts_book")
        if chosen in offered:
            b = offered[chosen]
            return {"book": chosen, "channel": b.get("channel"), "label": b.get("label"), "chosen": True}
        named = [b for b in offered.values() if _NFTS_LABEL.search(str(b.get("label") or ""))]
        if len(named) == 1:
            b = named[0]
            return {"book": b["uuid"], "channel": b.get("channel"), "label": b.get("label"), "chosen": False}
        return None

    def set_nfts_book(self, archive: str, book: str) -> dict:
        from content.keyring import atomic_write_text
        b = next((x for x in self.books.books(archive) if x["uuid"] == book), None)
        if b is None:
            raise JoinError(f"{book} is not a book this identity holds in {archive}")
        if not b.get("has_key"):
            raise JoinError(f"{book}: this identity holds no key for it, so it cannot write NFT records there")
        settings = self._settings(archive)
        settings["nfts_book"] = book
        atomic_write_text(os.path.join(self.books.join.workspace(archive), "settings.json"),
                          json.dumps(settings, indent=2), mode=0o600)
        return self.nfts_book(archive)

    def _need_nfts_book(self, archive: str, book: Optional[str] = None) -> dict:
        nb = self.nfts_book(archive)
        if nb is None or nb.get("channel") is None:
            raise JoinError("no nfts book is chosen for this identity — choose the book NFT records go to "
                            "(ask the custodian for a dedicated nfts book if there is none)")
        if book is not None and book != nb["book"]:
            raise JoinError(f"{book} is not this identity's nfts book ({nb['book']}) — nothing was done")
        return nb

    def _genesis(self, archive: str) -> str:
        g = (self.books.join.join_response(archive) or {}).get("genesis")
        try:
            return N.check_genesis(g)
        except N.NftMintError:
            raise JoinError("this identity's join response names no chain (genesis), so an NFT cannot name where "
                            "it lives") from None

    def _chain(self, archive: str, nfts_book: str):
        """(mnembook client, signer, address, reader) through the nfts book's worktree: the SAME client and signer
        its push uses, on whichever door the archive is set to."""
        kl, signer = self.staging._kl(archive, nfts_book)
        mb = kl.origin_stack.mnembook
        address = getattr(signer, "ss58_address", None) or str(signer)
        storage = RelayNftStorage(mb) if _on_relay(mb) else getattr(mb, "_client", None)
        return mb, signer, address, N.NftReader(storage)

    @staticmethod
    def _read(fn, *a):
        """A pallet_nfts read. A refusal from the chain door is said as itself (the relay's 404 names the change that
        adds the reads); nothing is guessed."""
        try:
            return fn(*a)
        except JoinError:
            raise
        except Exception as e:  # noqa: BLE001
            raise JoinError(f"pallet_nfts could not be read: {type(e).__name__}: {e}") from e

    def _balance(self, mb, address: str) -> Optional[int]:
        try:
            return RelayNftStorage(mb).free_balance(address) if _on_relay(mb) else int(mb.free_balance(address))
        except Exception:  # noqa: BLE001 — an old relay or a dead door: the sheet says "unknown", never 0
            return None

    @staticmethod
    def _nonces(mb, address: str) -> tuple:
        """(on-chain nonce, next nonce counting the pool) for `address`, through the archive's door."""
        if _on_relay(mb):
            return RelayNftStorage(mb).nonces(address)
        acct = mb._client.query("System", "Account", [address])
        acct = getattr(acct, "value", acct) or {}
        return int(acct.get("nonce") or 0), int(mb.account_next_index(address))

    def where(self, archive: str) -> dict:
        nb = self.nfts_book(archive)
        out: dict = {"nfts_book": nb, "books": [{"book": b["uuid"], "label": b.get("label"),
                                                 "channel": b.get("channel")}
                                                for b in self.books.books(archive) if b.get("has_key")]}
        if nb is None:
            return out
        mb, _signer, address, rd = self._chain(archive, nb["book"])
        bal = self._balance(mb, address)
        out.update(address=address, balance=None if bal is None else {"plancks": bal, "mai": N.format_mai(bal)})
        try:
            out["collections"] = self._read(rd.collections_of, address)
            out["next_collection"] = self._read(rd.next_collection_id)
            dep = rd.deposits()
            out["deposits"] = {k: {"plancks": v, "mai": N.format_mai(v)} for k, v in dep.items()}
        except JoinError as e:
            out["chain_error"] = str(e)
        return out

    # ------------------------------------------------------------------ the plan
    def _media(self, archive: str, book: str, rec: dict) -> list:
        """What can stand for the yObj's picture or motion: a bookmark's kept files (their CIDs are on record), and
        the record's own content, fingerprinted here (streamed; nothing is added to IPFS)."""
        out = []
        for c in rec.get("content") or []:
            if isinstance(c, dict) and c.get("cid") and c.get("media_type"):
                out.append({"mime": c["media_type"], "cid": c["cid"]})
        src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
        mime = src.get("mime_type") or rec.get("mime_type")
        kuri = src.get("kuri")
        if not kuri and isinstance(src.get("ypath"), str):
            m = re.search(r"/blake3/[0-9a-f]{2}/[0-9a-f]{2}/([0-9a-f]{64})", src["ypath"])
            kuri = f"blake3://{m.group(1)}" if m else None
        if mime and kuri and str(mime).startswith(("image/", "video/", "audio/", "model/")):
            if kuri in _cids:
                out.insert(0, {"mime": mime, "cid": _cids[kuri]})
                return out
            try:
                size = int(rec.get("file_size_bytes") or rec.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if size <= MAX_CID_BYTES:
                from content.ipfs_cid import CidHasher
                data, _ = self.browse.read_kuri_bytes(archive, book, kuri)
                h = CidHasher()
                if isinstance(data, (bytes, bytearray)):
                    h.update(bytes(data))
                else:
                    for chunk in data.iter_all():
                        h.update(chunk)
                if h.size <= MAX_CID_BYTES:
                    _cids[kuri] = h.hexdigest()
                    out.insert(0, {"mime": mime, "cid": _cids[kuri]})
        return out

    def plan(self, archive: str, book: str, body: dict) -> dict:
        """Everything the sheet shows, derived and priced, nothing written. `body`: {path, kuri?, collection:
        "new" | <id>, item?: <id>, edits?: {item: {…}, collection: {…}}}."""
        path = str(body.get("path") or "")
        if not path.endswith(".yobj"):
            raise JoinError("choose a record (a .yobj) to mint")
        kuri = body.get("kuri") or None
        genesis = self._genesis(archive)
        nb = self._need_nfts_book(archive)
        nch = int(nb["channel"])
        src_channel = int(self.books.coords(archive, book)["channel"])
        rec = self.staging.current_record(archive, book, path, kuri)
        if not isinstance(rec, dict):
            raise JoinError(f"{path} is not a record")

        edits = body.get("edits") if isinstance(body.get("edits"), dict) else {}
        subject = N.subject_of(genesis=genesis, channel=src_channel, path=path, kuri=kuri)
        item_meta = N.edited(N.derive_item(rec, subject=subject,
                                           media=self._media(archive, book, rec)),
                             edits.get("item"), allowed=N.ITEM_EDITABLE)
        mb, _signer, address, rd = self._chain(archive, nb["book"])
        deposits = rd.deposits()
        want = body.get("collection", "new")
        if want == "new":
            new = True
            c = self._read(rd.next_collection_id)
            src = next((b for b in self.books.books(archive) if b["uuid"] == book), {"book": book})
            coll_meta = N.edited(N.derive_collection(src,
                                                     image=item_meta.get("image")),
                                 edits.get("collection"), allowed=N.COLLECTION_EDITABLE)
        else:
            new = False
            try:
                c = N.check_id(int(want), "collection") if not isinstance(want, bool) else None
                if c is None:
                    raise ValueError
            except (TypeError, ValueError, N.NftMintError):
                raise JoinError(f"collection must be \"new\" or an id, not {want!r}") from None
            mine = {x["collection"]: x for x in self._read(rd.collections_of, address)}
            if c not in mine:
                raise JoinError(f"collection {c} is not one {address} owns on this chain")
            if not (mine[c]["can_mint"] and mine[c]["can_set_metadata"]):
                raise JoinError(f"{address} holds collection {c} without the Issuer and Admin roles a mint needs")
            coll_meta = None
        if body.get("item") is not None:
            try:
                item = N.check_id(int(body["item"]), "item")
            except (TypeError, ValueError):
                raise JoinError(f"item must be a whole number, not {body['item']!r}") from None
            if not new and self._read(rd.item, c, item) is not None:
                raise JoinError(f"item {c}/{item} already exists")
        else:
            item = 0 if new else self._read(rd.next_item_id, c)
            # a burned item is gone from the chain's `Item` map, so its id can come back; the nfts book still
            # holds that NFT's record, which a new one must never overwrite
            kl, _ = self.staging._kl(archive, nb["book"])
            while _call(kl.leaf_kuri_at, N.item_record_path(c, item)) or \
                    (not new and self._read(rd.item, c, item) is not None):
                item += 1
        itf = N.item_files(item_meta, genesis=genesis, nfts_channel=nch, collection=c, item=item)
        cf = N.collection_files(coll_meta, genesis=genesis, nfts_channel=nch, collection=c) if new else None
        calls = N.mint_calls(signer=address, collection=c, item=item, new_collection=new,
                             collection_onchain=cf["onchain"] if cf else None, item_onchain=itf["onchain"],
                             deposits=deposits)
        total = N.total_deposit(calls)
        total["source"] = rd.deposits_source
        bal = self._balance(mb, address)
        files = ([cf] if cf else []) + [itf]
        return {
            "archive": archive, "identity": self.books.join.active_identity(archive), "address": address,
            "genesis": genesis, "subject": subject, "source_book": book,
            "nfts_book": nb, "collection": c, "item": item, "new_collection": new,
            "item_metadata": item_meta, "collection_metadata": coll_meta,
            "files": [{"record_path": f["record_path"], "ipfs": f["record"]["metadata"]["ipfs"],
                       "onchain": f["onchain"].decode("utf-8")} for f in files],
            "calls": [{k: v for k, v in x.items()} | {"deposit_mai": N.format_mai(x["deposit"])} for x in calls],
            "deposit": total,
            "balance": None if bal is None else {"plancks": bal, "mai": N.format_mai(bal)},
            # deposits plus a fee allowance per call: a balance that covers the deposits but not the fees would
            # leave the batch half done (the item minted, its metadata not set)
            "affordable": None if bal is None else bal >= total["needed"]["plancks"],
            "paths": sorted(f["record_path"] for f in files),
            "_files": files,
        }

    # ------------------------------------------------------------------ stage
    def _state_path(self, archive: str) -> str:
        return os.path.join(self.books.join.workspace(archive), STATE)

    def _state(self, archive: str) -> Optional[dict]:
        try:
            with open(self._state_path(archive), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def _write_state(self, archive: str, st: Optional[dict]) -> None:
        from content.keyring import atomic_write_text
        p = self._state_path(archive)
        if st is None:
            if os.path.exists(p):
                os.remove(p)
            return
        atomic_write_text(p, json.dumps(st, indent=2, sort_keys=True), mode=0o600)

    def _ensure_types_locked(self, kl) -> list:
        """Stage the three NFT types into the book's /.ytypes/ when absent or older. Caller holds the stage lock."""
        from content.book_local_types import local_type_path
        from content.tree import canonical_json

        from .conversation import _version
        staged = []
        for name in N.TYPE_NAMES:
            doc, path = N.type_doc(name), local_type_path(name)
            if any(a.path == path and a.kind == "add" for a in kl.pending_log.actions):
                continue
            try:
                existing = json.loads(_call(kl.read_shallow, path))
            except JoinError as e:
                if "NotInTree" not in str(e):
                    raise
                existing = None
            if existing is not None and _version(existing) >= _version(doc):
                continue
            _call(kl.stage, path, canonical_json(doc).encode(), recorded_at=N.now(), ytype="/ytypes/ytype/")
            staged.append(path)
        return staged

    def stage(self, archive: str, nfts_book: str, body: dict) -> dict:
        """Stage the plan's JSONs and records (and the NFT types, when the book lacks them) into the nfts book, ONE
        mint at a time and alone in its batch, so the batch shown is exactly this mint. Returns the plan with the
        staged paths: what the push will sign and store."""
        from content.tree import canonical_json
        nb = self._need_nfts_book(archive, nfts_book)
        source = str(body.get("source_book") or "")
        if not source:
            raise JoinError("name the book the yObj is in (source_book)")
        with _lock:
            st = self._state(archive)
            if st:
                raise JoinError(f"a mint of {st['plan']['subject']['uri']} is already staged — push it or discard "
                                "it first")
        plan = self.plan(archive, source, body)
        files = plan.pop("_files")
        with self.staging.stage_lock(archive, nb["book"]):
            kl, _ = self.staging._kl(archive, nb["book"])
            pending = sorted({a.path for a in kl.pending_log.actions})
            if pending:
                raise JoinError("other work is staged in the nfts book, so it would be pushed with this mint: "
                                + ", ".join(pending[:5]) + (" …" if len(pending) > 5 else "")
                                + " — push or unstage that first")
            for f in files:
                if _call(kl.leaf_kuri_at, f["record_path"]):
                    raise JoinError(f"{f['record_path']} is already in the nfts book — that id was minted before")
            types = self._ensure_types_locked(kl)
            try:
                self.staging._save(archive, nb["book"], kl)
                for f in files:
                    # the JSON into the store by address; the record names it and is the one tree leaf
                    put = self.staging.put_blob(archive, nb["book"], f["json_bytes"])
                    f = N.with_source(f, {"ypath": put["ypath"], "kuri": put["kuri"]})
                    kuris, held = self.staging._expand_derivatives(archive, nb["book"], [put["kuri"]])
                    kl, _ = self.staging._kl(archive, nb["book"])
                    _call(kl.stage_record, f["record_path"], canonical_json(f["record"]).encode(),
                          recorded_at=N.now(), derivative_kuris=kuris, derivative_bytes=held,
                          load=N.local_loader())
                    self.staging._save(archive, nb["book"], kl)
            except Exception:
                self.staging.unstage_many(archive, nb["book"], everything=True)
                raise
            staged = sorted({a.path for a in kl.pending_log.actions})
            # what was staged, by content: push signs only while the pending log still holds exactly these leaves
            kuris = {a.path: a.content_kuri for a in kl.pending_log.actions}
            plan["paths"] = staged
            plan["types_staged"] = types
            with _lock:
                self._write_state(archive, {"status": "staged", "plan": plan, "kuris": kuris, "landed": [],
                                            "at": N.now()})
        return plan

    def staged(self, archive: str) -> Optional[dict]:
        return self._state(archive)

    def discard(self, archive: str, nfts_book: str) -> dict:
        """Unstage the staged mint's own paths and forget it. Refused while a push is running, once any call has
        landed (the ledger of what was spent must be pushed), and while a call's outcome is unknown."""
        busy = _busy(archive)
        if not busy.acquire(blocking=False):
            raise JoinError("this mint is being signed right now — wait for it to finish")
        try:
            st = self._state(archive)
            if not st:
                raise JoinError("no mint is staged — nothing to discard")
            if st.get("landed"):
                raise JoinError("calls of this mint already landed on chain — push it to record them; "
                                "discarding would lose the ledger of what was spent")
            if st.get("intent"):
                raise JoinError(f"whether {st['intent']['call']} landed is not known yet — push again (it checks the "
                                "chain first) before discarding")
            book = st["plan"]["nfts_book"]["book"]
            if nfts_book != book:
                raise JoinError(f"the staged mint is in {book}, not {nfts_book} — nothing was discarded")
            held = any(b["uuid"] == book for b in self.books.books(archive))
            if not held:
                # the book left this identity's keyring: nothing of it can be unstaged here, and nothing landed, so
                # the mint is forgotten rather than locking every later mint out
                with _lock:
                    self._write_state(archive, None)
                return {"discarded": True, "unstaged": [], "note": f"{book} is no longer held; the mint was forgotten"}
            with self.staging.stage_lock(archive, book):
                for path in st["plan"]["paths"]:
                    self.staging.unstage(archive, book, path)
                with _lock:
                    self._write_state(archive, None)
            return {"discarded": True, "unstaged": st["plan"]["paths"]}
        finally:
            busy.release()

    # ------------------------------------------------------------------ push (the person's word)
    def _mutate(self, archive: str, fn) -> dict:
        """Read the state, change it, write it back, under the state lock: never a stale copy written over a newer."""
        with _lock:
            st = self._state(archive)
            if st is None:
                raise JoinError("the staged mint is gone (discarded?) — nothing more was signed")
            fn(st)
            self._write_state(archive, st)
            return st

    @staticmethod
    def _landed_on_chain(rd, call: dict, plan: dict, address: str) -> Optional[bool]:
        """Whether `call`'s effect is already on chain AS THIS IDENTITY'S: True (it landed, ours), False (absent),
        None (present but someone else's: the id was taken)."""
        c, item = plan["collection"], plan["item"]
        name = call["call"]
        if name == "create":
            col = rd.collection(c)
            if col is None:
                return False
            return True if col.get("owner") == address else None
        if name == "mint":
            it = rd.item(c, item)
            if it is None:
                return False
            return True if it.get("owner") == address else None
        data = call["params"].get("data")
        got = (rd.collection(c) if name == "set_collection_metadata" else rd.item(c, item)) or {}
        return got.get("metadata") == data

    def push(self, archive: str, nfts_book: str, *, expect_paths: list,
             expect_identity: Optional[str] = None, message: Optional[str] = None) -> dict:
        busy = _busy(archive)
        if not busy.acquire(blocking=False):
            raise JoinError("this mint is already being signed — wait for that to finish (nothing more was signed)")
        try:
            return self._push(archive, nfts_book, expect_paths=expect_paths, expect_identity=expect_identity,
                              message=message)
        finally:
            with _lock:
                st = self._state(archive)
                if st and st.get("status") == "signing":
                    st["status"] = "staged"
                    self._write_state(archive, st)
            busy.release()

    def _push(self, archive: str, nfts_book: str, *, expect_paths: list, expect_identity: Optional[str],
              message: Optional[str]) -> dict:
        st = self._state(archive)
        if not st:
            raise JoinError("no mint is staged — stage one first")
        plan = st["plan"]
        book = plan["nfts_book"]["book"]
        if nfts_book != book:
            raise JoinError(f"the staged mint is in {book}, not {nfts_book} — nothing was signed")
        acting = self.books.join.active_identity(archive)
        if (expect_identity and expect_identity != acting) or plan.get("identity") != acting:
            raise JoinError(f"this mint was staged as {plan.get('identity')} and the room now acts as {acting} — "
                            "nothing was signed")
        if not isinstance(expect_paths, list) or sorted(expect_paths) != sorted(plan["paths"]):
            raise JoinError("the paths you confirmed are not the staged mint's — nothing was signed; re-open it")
        mb, signer, address, rd = self._chain(archive, book)
        if address != plan["address"]:
            raise JoinError(f"the signer is {address}, the mint was planned for {plan['address']} — nothing was signed")
        c, item, g = plan["collection"], plan["item"], plan["genesis"]
        ledger_paths = {p for p, _ in self._ledger(st, plan, address)}
        # THE BATCH IS STILL WHAT WAS SHOWN: the pending log holds exactly the staged leaves (same paths, same
        # content), plus only this mint's own ledger entries from an earlier attempt
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            pending = {a.path: a.content_kuri for a in kl.pending_log.actions}
        changed = sorted(p for p, k in st["kuris"].items() if pending.get(p) != k)
        extra = sorted(set(pending) - set(st["kuris"]) - ledger_paths)
        if changed or extra:
            raise JoinError("the nfts book's staged batch changed since this mint was staged — "
                            + (f"changed or gone: {', '.join(changed[:5])}. " if changed else "")
                            + (f"also staged: {', '.join(extra[:5])}. " if extra else "")
                            + "Nothing was signed")
        if self._dead(st, c):
            raise JoinError(self._dead_message(st, c))
        self._mutate(archive, lambda s_: s_.update(status="signing"))
        # 1. a call SENT before (its intent persisted with the nonce it went out at) is settled with the chain first:
        #    landed, failed on chain, still in the pool (wait), or dropped (safe to send again). Never re-sent blind.
        st = self._settle_intent(archive, self._state(archive), rd, mb, address, plan)
        done = {x["call"] for x in st["landed"]}
        if self._dead(st, c):
            raise JoinError(self._dead_message(st, c))
        # 2. what this room did NOT send must not be there: an id taken by another account, or minted as this
        #    identity from somewhere else, is a conflict, never "recovered" (set_metadata would overwrite that NFT)
        for call in plan["calls"]:
            if call["call"] in done:
                continue
            seen = self._read(self._landed_on_chain, rd, call, plan, address)
            mine_earlier = next((f for f in st.get("failed", []) if f.get("settled") and f["call"] == call["call"]),
                                None)
            if seen and mine_earlier is not None:
                # settled as "not landed", then it landed after all (it sat in the pool under another nonce):
                # it is this mint's own call, recorded, never re-sent
                st = self._land(archive, call, None, recovered=True,
                                created=plan["collection"] if call["call"] == "create" else None,
                                owned_before=mine_earlier.get("owned_before"))
                done.add(call["call"])
                continue
            if seen is None or (seen and call["call"] in ("create", "mint")):
                what = f"collection {c}" if call["call"] == "create" else f"item {c}/{item}"
                who = "another account" if seen is None else "this identity, but not from this mint"
                raise JoinError(f"{what} already exists, made by {who} — "
                                + ("discard this mint and mint again (nothing was signed)" if not done else
                                   "the calls that landed are recorded; this mint cannot finish as staged"))
            if call["call"] == "create" and self._read(rd.next_collection_id) != c:
                raise JoinError(f"collection id {c} was taken by another account since this mint was staged — "
                                "discard it and mint again (nothing was signed)")
            if call["call"] in ("create", "mint"):
                break        # the later calls depend on these; their state is read again as each lands
        # deposits come from this identity's own balance (the plan, 2026-11-29): short, or unreadable, refuses here,
        # before anything is signed, rather than letting the chain refuse part-way through the batch
        left = [x for x in plan["calls"] if x["call"] not in done]
        need = N.total_deposit(left)["needed"]
        bal = self._balance(mb, address)
        if left and bal is None:
            raise JoinError(f"the balance of {address} could not be read, so whether it covers {need['mai']} "
                            "(deposits and fees) is unknown — nothing was signed")
        if left and bal < need["plancks"]:
            raise JoinError(f"{address} holds {N.format_mai(bal)}; this mint needs {need['mai']} (deposits and "
                            "fees) — top it up first. Nothing was signed")
        for call in left:
            try:
                nonce = self._nonces(mb, address)[1]
            except JoinError:
                raise
            except Exception as e:  # noqa: BLE001
                raise JoinError(f"the account's nonce could not be read, so {call['what']} was not sent: {e}") from e
            owned_before = None
            if call["call"] == "create":
                # what this identity owned before the create: if the Created event is lost, the new collection is
                # the one that appears
                owned_before = [x["collection"] for x in self._read(rd.collections_of, address)]
            self._mutate(archive, lambda s_: s_.update(intent={"call": call["call"], "at": N.now(), "nonce": nonce,
                                                                "owned_before": owned_before}))
            try:
                receipt = mb.submit_call(call["module"], call["call"], call["params"], signer=signer)
            except Exception as e:  # noqa: BLE001 — refused, pending or dropped: the chain says which
                getattr(rd.client, "clear", lambda: None)()
                st = self._settle_intent(archive, self._state(archive), rd, mb, address, plan, cause=e)
                if any(x["call"] == call["call"] for x in st["landed"]):
                    if self._dead(st, c):                      # it landed, as ANOTHER collection: sign nothing more
                        raise JoinError(self._dead_message(st, c)) from e
                    continue                                   # it had landed after all (a timeout after inclusion)
                raise JoinError(f"{call['what']} was refused: {e} — "
                                + ("no deposit was taken (the fee for the refused call may have been)"
                                   if not st["landed"] else
                                   f"{len(st['landed'])} earlier call(s) landed; push again to resume")) from e
            getattr(rd.client, "clear", lambda: None)()
            created = _created_collection(receipt) if call["call"] == "create" else None
            if call["call"] == "create" and created is None and not self._read(self._landed_on_chain, rd, call,
                                                                               plan, address):
                created = self._new_collection(rd, address, owned_before)
            st = self._land(archive, call, receipt, created=created, owned_before=owned_before)
            if self._dead(st, c):
                raise JoinError(self._dead_message(st, c))
        # every call landed: the ledger entries (paths fixed when each landed) join the batch, and the nfts book is
        # pushed with exactly the staged paths plus them
        ledger = self._ledger(st, plan, address)
        self._stage_ledger(archive, book, ledger)
        paths = sorted(set(plan["paths"]) | {p for p, _ in ledger})
        msg = message or (f"NFT {c}/{item}: {plan['item_metadata']['name']}"[:200])
        tok = _mint_approving.set(True)
        try:
            out = self.staging.approve(archive, book, message=msg, expect_paths=paths, expect_identity=acting)
        finally:
            _mint_approving.reset(tok)
        stored = out.get("kind") == "fast_forward"
        if stored:
            with _lock:
                self._write_state(archive, None)
        try:
            back = rd.item(c, item)
        except Exception:  # noqa: BLE001 — the mint is stored; a failed read-back must not turn it into an error
            back = None
        return {"push": out, "stored": stored, "landed": st["landed"], "ledger": [p for p, _ in ledger],
                "item": back, "collection": c, "item_id": item}

    # -- the intent: one call sent, its outcome not yet known
    def _settle_intent(self, archive: str, st: dict, rd, mb, address: str, plan: dict, *, cause=None) -> dict:
        """Settle the persisted intent (the call last sent, with the nonce it went out at) against the chain:

        - its effect is there as this identity's → it LANDED (recorded; never re-sent);
        - the account's on-chain nonce moved past it → it was INCLUDED and FAILED → recorded as failed, safe to send;
        - the pool's next nonce is past it → still PENDING → refuse, the person tries again in a minute;
        - neither → DROPPED from the pool → safe to send again.
        A chain that cannot be read leaves the intent in place (discard stays refused) and says so."""
        intent = (st or {}).get("intent")
        if not intent:
            return st
        call = next(x for x in plan["calls"] if x["call"] == intent["call"])
        try:
            # NONCES FIRST, then the effect: a block landing between the two reads then shows the effect (landed),
            # never "no effect, nonce moved"
            chain_nonce, pool_next = self._nonces(mb, address)
            getattr(rd.client, "clear", lambda: None)()
            seen = self._landed_on_chain(rd, call, plan, address)
        except Exception as e:  # noqa: BLE001
            raise JoinError(f"whether {call['what']} landed could not be read from the chain ({e}) — nothing more "
                            "was signed; push again later (it checks first)") from (cause or e)
        if seen:
            return self._land(archive, call, None, recovered=True,
                              created=plan["collection"] if call["call"] == "create" else None,
                              owned_before=intent.get("owned_before"))
        if not seen and pool_next > chain_nonce:
            raise JoinError(f"{call['what']} was sent and something from {address} is still waiting to be included "
                            "— nothing more was signed. Push again in a minute: it checks the chain before sending "
                            "anything")
        if not seen and call["call"] == "create":
            # nothing pending and collection c is not ours: the create may still have landed AS ANOTHER ID (another
            # account took c first). What this identity owns now, against before, says which.
            before = intent.get("owned_before")
            if before is None:
                raise JoinError(f"{call['what']}: whether it landed as another collection cannot be told (what was "
                                "owned before it was not recorded) — nothing more was signed; discard is refused")
            try:
                new = sorted({x["collection"] for x in rd.collections_of(address)} - set(before))
            except Exception as e:  # noqa: BLE001
                raise JoinError(f"{call['what']}: the collections of {address} could not be read ({e}) — nothing "
                                "more was signed; push again later") from e
            if len(new) > 1:
                raise JoinError(f"{call['what']}: {address} owns {len(new)} new collections ({new}) since it was "
                                "sent, so which one it made cannot be told — nothing more was signed; discard is "
                                "refused")
            if new:
                return self._land(archive, call, None, recovered=True, created=new[0], owned_before=before)
        if seen is None:
            def lost(s_):
                s_.pop("intent", None)
                s_.setdefault("failed", []).append({"call": call["call"], "at": N.now(),
                                                    "error": "the id now belongs to another account"})
            self._mutate(archive, lost)
            raise JoinError(f"{call['what']}: the id now belongs to another account — "
                            + ("discard this mint and mint again" if not st["landed"] else
                               "the calls that landed are recorded; this mint cannot finish as staged"))
        # The nonce the call ACTUALLY went out at is not known (a pool collision re-signs at a fresh one; a relay
        # reserves its own), so the intent's nonce is not trusted to name it. Anything of this account still in the
        # pool may be it: wait. Nothing in the pool and no effect: it is not going to land, and is safe to send.
        if pool_next > chain_nonce:
            raise JoinError(f"{call['what']} was sent and something from {address} is still waiting to be included "
                            "— nothing more was signed. Push again in a minute: it checks the chain before sending "
                            "anything")
        what = "included without effect, or dropped" + (f": {cause}" if cause else "")
        return self._mutate(archive, lambda s_: (s_.pop("intent", None), s_.setdefault("failed", []).append(
            {"call": call["call"], "error": what, "at": N.now(), "settled": True,
             **({"owned_before": intent["owned_before"]} if intent.get("owned_before") is not None else {})})))

    def _new_collection(self, rd, address: str, owned_before) -> int:
        """The collection a create made when its event named none: the one this identity owns now and did not
        before. -1 when that is not exactly one (close then refuses rather than guess)."""
        if owned_before is None:
            return -1
        try:
            now = {x["collection"] for x in rd.collections_of(address)}
        except Exception:  # noqa: BLE001
            return -1
        new = sorted(now - set(owned_before))
        return new[0] if len(new) == 1 else -1

    # -- a create that made another collection: nothing more is signed; the person records it and closes
    @staticmethod
    def _dead(st: dict, c: int) -> bool:
        return any(x["call"] == "create" and x.get("created") not in (None, c) for x in st.get("landed", []))

    @staticmethod
    def _dead_message(st: dict, c: int) -> str:
        got = next(x.get("created") for x in st["landed"] if x["call"] == "create")
        made = "a collection whose id the chain did not report" if got == -1 else f"collection {got}"
        return (f"the create landed as {made}, not {c} (another account took {c}); it is yours and empty. The staged "
                f"records name {c}, so nothing more will be signed for this mint — use “Record and close”: it "
                "pushes the ledger of what was spent and unstages the records")

    def _ledger(self, st: dict, plan: dict, address: str) -> list:
        c, item, g = plan["collection"], plan["item"], plan["genesis"]
        nch = int(plan["nfts_book"]["channel"])
        item_rec = N.metarium_uri(g, nch, N.item_record_path(c, item))
        coll_rec = N.metarium_uri(g, nch, N.collection_record_path(c))
        out = []
        for x in st["landed"]:
            on_item = x["call"] in ("mint", "set_metadata")
            col = x["created"] if x["call"] == "create" and x.get("created") not in (None, -1) else c
            path, rec = N.ledger_entry(
                x["call"], genesis=g, collection=col, item=item if on_item else None, signer=address,
                params=x["params"], deposit=x["deposit"],
                record=(item_rec if on_item else coll_rec) if col == c else None,
                subject=plan["subject"]["uri"], status="landed", extrinsic=x["extrinsic"] or None, at=x["at"],
                metadata_onchain=x["params"].get("data"), nonce=x["nonce"])
            out.append((path, rec))
        return out

    def _stage_ledger(self, archive: str, book: str, ledger: list) -> None:
        from content.tree import canonical_json
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            have = {a.path for a in kl.pending_log.actions}
            for path, rec in ledger:
                if path not in have:
                    _call(kl.stage, path, canonical_json(rec).encode(), recorded_at=N.now(),
                          ytype=rec["ytype"], load=N.local_loader())
            self.staging._save(archive, book, kl)

    def close(self, archive: str, nfts_book: str, *, expect_identity: Optional[str] = None) -> dict:
        """After a create made ANOTHER collection: push only the ledger of what landed (with the NFT types), unstage
        the mint's records (they name an id that is not this identity's), and forget the mint. A book commit signed
        with the person's key, on their click; no chain call."""
        busy = _busy(archive)
        if not busy.acquire(blocking=False):
            raise JoinError("this mint is being signed right now — wait for it to finish")
        try:
            st = self._state(archive)
            if not st or not self._dead(st, st["plan"]["collection"]):
                raise JoinError("there is nothing to close: only a mint whose create made another collection is "
                                "recorded and closed this way")
            plan = st["plan"]
            book = plan["nfts_book"]["book"]
            if nfts_book != book:
                raise JoinError(f"the staged mint is in {book}, not {nfts_book} — nothing was done")
            acting = self.books.join.active_identity(archive)
            if (expect_identity and expect_identity != acting) or plan.get("identity") != acting:
                raise JoinError(f"this mint was staged as {plan.get('identity')} and the room now acts as {acting}")
            unknown = next((x for x in st["landed"] if x["call"] == "create" and x.get("created") == -1), None)
            if unknown is not None:
                _mb, _s, address, rd = self._chain(archive, book)
                got = self._new_collection(rd, address, unknown.get("owned_before"))
                if got == -1:
                    raise JoinError("the create landed, but which collection it made cannot be told from the chain "
                                    "(no Created event, and not exactly one new collection owned) — nothing was "
                                    "closed; the record would name the wrong collection")
                st = self._mutate(archive, lambda s_: next(x for x in s_["landed"]
                                                           if x["call"] == "create").update(created=got))
            ledger = self._ledger(st, plan, plan["address"])
            keep = [p for p in plan["paths"] if p.startswith("/.ytypes/")]
            with self.staging.stage_lock(archive, book):
                for p in plan["paths"]:
                    if p not in keep:
                        self.staging.unstage(archive, book, p)
                self._stage_ledger(archive, book, ledger)
            tok = _mint_approving.set(True)
            try:
                out = self.staging.approve(archive, book, expect_paths=sorted(keep + [p for p, _ in ledger]),
                                           message=f"NFT mint closed: the create made another collection "
                                                   f"(not {plan['collection']})", expect_identity=acting)
            finally:
                _mint_approving.reset(tok)
            if out.get("kind") == "fast_forward":
                with _lock:
                    self._write_state(archive, None)
            return {"push": out, "stored": out.get("kind") == "fast_forward", "ledger": [p for p, _ in ledger]}
        finally:
            busy.release()

    def _land(self, archive: str, call: dict, receipt: Any, *, recovered: bool = False,
              created: Optional[int] = None, owned_before: Optional[list] = None) -> dict:
        """Record a landed call, with the ledger nonce its entry will keep on every retry."""
        import secrets
        ext = {}
        if receipt is not None:
            for k in ("extrinsic_hash", "block_hash", "block_number"):
                v = getattr(receipt, k, None)
                if v is not None:
                    ext[{"extrinsic_hash": "hash"}.get(k, k)] = v if k != "block_number" else int(v)
        entry = {"call": call["call"], "params": call["params"], "deposit": call["deposit"], "extrinsic": ext,
                 "at": N.now(), "nonce": secrets.token_hex(3)}
        if recovered:
            entry["recovered"] = True      # seen on chain after a crash or timeout; its extrinsic hash is not known
        if created is not None:
            entry["created"] = created
        if owned_before is not None:
            entry["owned_before"] = owned_before

        def add(s_):
            s_.pop("intent", None)
            s_["landed"].append(entry)
        return self._mutate(archive, add)


def _created_collection(receipt: Any) -> Optional[int]:
    for ev in getattr(receipt, "triggered_events", None) or []:
        v = getattr(ev, "value", ev)
        if not isinstance(v, dict):
            continue
        if v.get("event_id") == "Created" and v.get("module_id", "Nfts") == "Nfts":
            a = v.get("attributes")
            got = a.get("collection") if isinstance(a, dict) else (a[0] if isinstance(a, (list, tuple)) and a
                                                                   else None)
            try:
                return int(got)
            except (TypeError, ValueError):
                return None
    return None


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(e)})


def _public(plan: dict) -> dict:
    return {k: v for k, v in plan.items() if not k.startswith("_")}


def mount_nft_mint(app: FastAPI, svc: MintService) -> None:
    # plain `def`: the service reads the chain and seals into the store; FastAPI runs these on its threadpool

    @app.get("/api/archives/{archive}/nfts")
    def where(archive: str):
        try:
            return {**svc.where(archive), "staged": svc.staged(archive)}
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/nfts/book")
    def choose(archive: str, b: dict = Body(...)):
        try:
            return svc.set_nfts_book(archive, str(b.get("book") or ""))
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nft/plan")
    def plan(archive: str, book: str, b: dict = Body(...)):
        try:
            return _public(svc.plan(archive, book, b))
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nfts/stage")
    def stage(archive: str, book: str, b: dict = Body(...)):
        try:
            return _public(svc.stage(archive, book, b))
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nfts/push")
    def push(archive: str, book: str, request: Request, b: dict = Body(default={})):
        if not isinstance(b.get("expect_paths"), list):
            return _err(JoinError("name the paths you reviewed (expect_paths) — nothing was signed"))
        try:
            return svc.push(archive, book, expect_paths=b.get("expect_paths"),
                            expect_identity=b.get("expect_identity"), message=b.get("message"))
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nfts/close")
    def close(archive: str, book: str, b: dict = Body(default={})):
        try:
            return svc.close(archive, book, expect_identity=b.get("expect_identity"))
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nfts/discard")
    def discard(archive: str, book: str):
        try:
            return svc.discard(archive, book)
        except (JoinError, N.NftMintError) as e:
            return _err(e)
