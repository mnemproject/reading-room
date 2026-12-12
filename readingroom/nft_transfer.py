"""Transfer an NFT (plan R8): send an item this identity owns to another address, on the person's click.

The operator's ask (OAR, 5 Dec 2026): artists should be able to "tranfer them to other addresses - ie [a collector's]
address at the end of the resideny - We will provide the address to them via email." So the person PASTES an
address, and the room is strict about it before anything is shown for signing:

- a malformed ss58 address (bad checksum, wrong length, an account index rather than a 32-byte account) is refused;
- an address for another network (its ss58 prefix is not this chain's) is refused, naming both prefixes;
- the identity's own address is refused (a transfer to oneself only spends a fee);
- an item this identity does not own, or one that cannot move (its collection's items are non-transferable, or the
  item's transfer is locked), is refused with the reason the chain would give.

PLAN is free: it checks all of that and prices the call (the chain's own fee estimate when the door can ask for it,
else the room's per-call fee allowance, said as such). PUSH signs `Nfts.transfer` with the person's key, so it runs
only on their click from the confirm sheet, which shows the item, the FULL recipient address and the fee. It waits
for the `Transferred` event, writes one `transfer` entry into the identity's nfts book's ledger, and pushes the book.

A RETRIED PUSH NEVER SENDS THE TRANSFER TWICE (the mint push's resume rule, nft_mint_api.py): the call's intent is
persisted before it is sent; a retry first settles that intent with the chain — the item now belongs to the
recipient (it landed: recorded, never re-sent), something of this account is still in the pool (wait), or nothing
moved and nothing is pending (safe to send again) — and once it has landed, a retry only stages and pushes the
ledger entry, whose path is fixed when the call lands.
"""
from __future__ import annotations

import json
import os
import secrets
from typing import Any, Optional

from . import nft_mint as N
from .nft_mint_api import _busy, _on_relay
from .session import JoinError, _call

STATE = "nft-transfer.json"     # the unfinished transfer, per archive workspace: its plan, intent and what landed


# ------------------------------------------------------------------ the recipient (pure)
def ss58_prefix(address: str) -> int:
    from scalecodec.utils.ss58 import get_ss58_format
    return int(get_ss58_format(address))


def check_recipient(dest: Any, *, own: str) -> str:
    """The pasted recipient, checked: a well-formed ss58 address of a 32-byte account, on this chain's network
    prefix (the identity's own address carries it), and not the identity itself. Raises NftMintError naming
    what is wrong; returns the address exactly as it will be sent."""
    from scalecodec.utils.ss58 import ss58_decode
    if not isinstance(dest, str) or not dest.strip():
        raise N.NftMintError("paste the recipient's address")
    d = dest.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in d) or len(d) > 64:
        raise N.NftMintError(f"{d!r} is not an ss58 address: it holds spaces or other characters an address "
                             "never has — paste the address alone")
    try:
        pub = ss58_decode(d)
        prefix = ss58_prefix(d)
    except Exception:  # noqa: BLE001 — the decoder's errors are ValueError/IndexError/base58 errors alike
        raise N.NftMintError(f"{d} is not a valid ss58 address (its checksum or length is wrong) — check it "
                             "against the address you were sent") from None
    if not isinstance(pub, str) or len(pub.removeprefix("0x")) != 64:
        raise N.NftMintError(f"{d} is not an account address (it decodes to an account index, not a 32-byte "
                             "account)")
    want = ss58_prefix(own)
    if prefix != want:
        raise N.NftMintError(f"{d} is an address for network prefix {prefix}; this chain's addresses use prefix "
                             f"{want} — it may be the right person on another network. Ask for their address on "
                             "this chain")
    if pub.removeprefix("0x").lower() == ss58_decode(own).removeprefix("0x").lower():
        raise N.NftMintError("that is this identity's own address — a transfer to yourself would only spend a fee")
    return d


def _transferred(receipt: Any, collection: int, item: int, dest: str) -> Optional[bool]:
    """Whether the receipt carries `Nfts.Transferred{collection, item, to: dest}`: True, False (events present,
    none of them this transfer), or None (the receipt carries no events to look at)."""
    events = getattr(receipt, "triggered_events", None)
    if events is None:
        return None
    for ev in events:
        v = getattr(ev, "value", ev)
        if not isinstance(v, dict) or v.get("event_id") != "Transferred" or v.get("module_id", "Nfts") != "Nfts":
            continue
        a = v.get("attributes")
        if isinstance(a, dict):
            got = (a.get("collection"), a.get("item"), a.get("to"))
        elif isinstance(a, (list, tuple)) and len(a) >= 4:
            got = (a[0], a[1], a[3])           # (collection, item, from, to)
        else:
            continue
        try:
            if int(N._v(got[0])) == collection and int(N._v(got[1])) == item and str(N._v(got[2])) == dest:
                return True
        except (TypeError, ValueError):
            continue
    return False


class TransferService:
    """`mint` is the room's MintService (the nfts book, the chain door, the address, the nonces); `wallet` the
    My NFTs service (what an item is, for the confirm sheet)."""

    def __init__(self, mint, wallet):
        self.mint = mint
        self.wallet = wallet
        self.staging = mint.staging

    # ------------------------------------------------------------------ state
    def _state_path(self, archive: str) -> str:
        return os.path.join(self.mint.books.join.workspace(archive), STATE)

    def state(self, archive: str) -> Optional[dict]:
        try:
            with open(self._state_path(archive), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except ValueError:
            raise JoinError(f"the unfinished transfer's state file ({STATE}) is not readable JSON — nothing was "
                            "signed; move it aside to continue") from None

    def _write(self, archive: str, st: Optional[dict]) -> None:
        from content.keyring import atomic_write_text
        p = self._state_path(archive)
        if st is None:
            if os.path.exists(p):
                os.remove(p)
            return
        atomic_write_text(p, json.dumps(st, indent=2, sort_keys=True), mode=0o600)

    # ------------------------------------------------------------------ the fee
    @staticmethod
    def _fee(mb, address: str, params: dict) -> dict:
        """The chain's own fee estimate for the call (`TransactionPaymentApi.query_info`) when the door can ask,
        else the room's per-call allowance, said as such."""
        client = getattr(mb, "_client", None)
        if not _on_relay(mb) and client is not None and callable(getattr(client, "get_payment_info", None)):
            try:
                from substrateinterface import Keypair
                call = client.compose_call(N.PALLET, "transfer", params)
                info = N._v(client.get_payment_info(call, Keypair(ss58_address=address,
                                                                  ss58_format=ss58_prefix(address))))
                fee = (info or {}).get("partialFee", (info or {}).get("partial_fee"))
                if fee is not None:
                    return {"plancks": int(fee), "mai": N.format_mai(int(fee)), "source": "chain estimate"}
            except Exception:  # noqa: BLE001 — an older node, a wallet-held key: the allowance is shown, said so
                pass
        fee = N.FEE_ALLOWANCE_PER_CALL
        return {"plancks": fee, "mai": N.format_mai(fee), "source": "allowance"}

    # ------------------------------------------------------------------ plan (no write)
    def _ids(self, body: dict) -> tuple[int, int]:
        try:
            return N.check_id(body.get("collection"), "collection"), N.check_id(body.get("item"), "item")
        except (TypeError, ValueError, N.NftMintError):
            raise JoinError("name the item to transfer by its collection and item ids") from None

    def _movable(self, rd, c: int, i: int, address: str) -> dict:
        """The item, refused unless this identity owns it and it can move."""
        it = self.mint._read(rd.item, c, i)
        if it is None:
            raise JoinError(f"item {c}/{i} does not exist on this chain")
        if it.get("owner") != address:
            raise JoinError(f"item {c}/{i} is held by {it.get('owner')}, not by this identity ({address})")
        why = self.mint._read(rd.transfer_block, c, i)
        if why:
            raise JoinError(f"item {c}/{i} cannot be transferred: {why}")
        return it

    def plan(self, archive: str, body: dict) -> dict:
        nb = self.mint._need_nfts_book(archive)
        c, i = self._ids(body)
        mb, _signer, address, rd = self.mint._chain(archive, nb["book"])
        dest = check_recipient(body.get("dest"), own=address)
        it = self._movable(rd, c, i, address)
        params = {"collection": c, "item": i, "dest": dest}
        fee = self._fee(mb, address, params)
        bal = self.mint._balance(mb, address)
        view = self.wallet._item_view(archive, it, None, address, [])
        return {"archive": archive, "identity": self.mint.books.join.active_identity(archive), "address": address,
                "genesis": self.mint._genesis(archive), "nfts_book": nb, "collection": c, "item": i, "dest": dest,
                "dest_prefix": ss58_prefix(dest),
                "call": {"module": N.PALLET, "call": "transfer", "params": params},
                "fee": fee, "balance": None if bal is None else {"plancks": bal, "mai": N.format_mai(bal)},
                "affordable": None if bal is None else bal >= fee["plancks"],
                "label": (view.get("metadata") or {}).get("label"), "image": view.get("image"),
                "edition": (view.get("metadata") or {}).get("edition"),
                "subject": view.get("subject"), "record": (it.get("pointer") or {}).get("metarium"),
                # what the room cannot check before signing: the chain refuses these at dispatch (fee spent)
                "not_checked": "a lock set by another pallet (Locker) or a disabled-transfer system attribute"}

    # ------------------------------------------------------------------ push (the person's click)
    def push(self, archive: str, nfts_book: str, body: dict) -> dict:
        busy = _busy(archive)           # the mint's lock too: one signing at a time per archive
        if not busy.acquire(blocking=False):
            raise JoinError("something is being signed in this archive right now — wait for it to finish "
                            "(nothing was signed)")
        try:
            return self._push(archive, nfts_book, body)
        finally:
            busy.release()

    def _same(self, st: dict, c: int, i: int, dest: Any) -> bool:
        p = st["plan"]
        return (p["collection"], p["item"]) == (c, i) and str(dest or "").strip() == p["dest"]

    def _pending_other(self, archive: str, book: str, mine: set) -> list:
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            return sorted({a.path for a in kl.pending_log.actions} - mine)

    def _push(self, archive: str, nfts_book: str, body: dict) -> dict:
        c, i = self._ids(body)
        acting = self.mint.books.join.active_identity(archive)
        if body.get("expect_identity") and body["expect_identity"] != acting:
            raise JoinError(f"you confirmed as {body['expect_identity']} and the room now acts as {acting} — "
                            "nothing was signed")
        st = self.state(archive)
        if st and not self._same(st, c, i, body.get("dest")):
            p = st["plan"]
            raise JoinError(f"a transfer of item {p['collection']}/{p['item']} to {p['dest']} is unfinished — "
                            "finish it first (it resumes without sending again). Nothing was signed")
        if st is None:
            plan = self.plan(archive, body)
            if plan["nfts_book"]["book"] != nfts_book:
                raise JoinError(f"{nfts_book} is not this identity's nfts book ({plan['nfts_book']['book']}) — "
                                "nothing was signed")
            self._guards(archive, nfts_book, plan)
            plan = {k: plan[k] for k in ("archive", "identity", "address", "genesis", "nfts_book", "collection",
                                         "item", "dest", "call", "fee", "subject", "record", "label",
                                         "edition")}
            st = {"plan": plan, "landed": None, "at": N.now()}
            self._write(archive, st)
        plan = st["plan"]
        if plan["identity"] != acting:
            raise JoinError(f"this transfer was started as {plan['identity']} and the room now acts as {acting} — "
                            "nothing was signed")
        book = plan["nfts_book"]["book"]
        if book != nfts_book:
            raise JoinError(f"the unfinished transfer writes {book}, not {nfts_book} — nothing was signed")
        mb, signer, address, rd = self.mint._chain(archive, book)
        if address != plan["address"]:
            raise JoinError(f"the signer is {address}, the transfer was started for {plan['address']} — nothing "
                            "was signed")
        if not st.get("landed"):
            st = self._settle(archive, st, rd, mb)
        if not st.get("landed") and st.get("failed"):
            # settled before as "not landed", and it landed after all (it sat in another pool, or a relay's nonce):
            # it is this transfer, recorded, never re-sent
            if self.mint._read(self._owner, rd, plan["collection"], plan["item"]) == plan["dest"]:
                st = self._land(archive, None, recovered=True)
        if not st.get("landed"):
            # the guards run before EVERY send, a resend after a dropped attempt too
            fee = self._fee(mb, address, plan["call"]["params"])
            bal = self.mint._balance(mb, address)
            self._guards(archive, book, {**plan, "fee": fee, "affordable": None if bal is None else bal >= fee["plancks"],
                                         "balance": None if bal is None else {"plancks": bal,
                                                                              "mai": N.format_mai(bal)}})
            st = self._send(archive, st, rd, mb, signer)
        return self._record(archive, st, rd)

    def _guards(self, archive: str, book: str, plan: dict) -> None:
        """What must hold before the transfer is signed: no staged mint and no other staged work in the nfts book
        (the ledger entry is pushed alone), and a balance that covers the fee."""
        if self.mint.staged(archive):
            raise JoinError("a staged NFT mint is waiting in the nfts book — sign or discard it first, so the "
                            "transfer's ledger entry is pushed alone. Nothing was signed")
        other = self._pending_other(archive, book, set())
        if other:
            raise JoinError("other work is staged in the nfts book, so it would be pushed with the transfer's "
                            "ledger entry: " + ", ".join(other[:5]) + " — push or unstage that first. Nothing "
                            "was signed")
        if plan["affordable"] is None:
            raise JoinError(f"the balance of {plan['address']} could not be read, so whether it covers the fee "
                            f"({plan['fee']['mai']}) is unknown — nothing was signed")
        if not plan["affordable"]:
            raise JoinError(f"{plan['address']} holds {plan['balance']['mai']}; the transfer's fee is "
                            f"{plan['fee']['mai']} — top it up first. Nothing was signed")

    def _owner(self, rd, c: int, i: int) -> Optional[str]:
        it = rd.item(c, i)
        return None if it is None else it.get("owner")

    def _settle(self, archive: str, st: dict, rd, mb, *, cause: Optional[BaseException] = None) -> dict:
        """Settle a persisted intent (the transfer sent before, its outcome unknown) with the chain. Never re-sends:
        the recipient owning the item means it LANDED; anything of this account still in the pool means WAIT; this
        identity still owning it with nothing pending means it will not land, and is safe to send again."""
        intent = st.get("intent")
        if not intent:
            return st
        p = st["plan"]
        c, i = p["collection"], p["item"]
        try:
            chain_nonce, pool_next = self.mint._nonces(mb, p["address"])      # nonces first, then the effect
            getattr(rd.client, "clear", lambda: None)()
            owner = self._owner(rd, c, i)
        except Exception as e:  # noqa: BLE001
            raise JoinError(f"whether the transfer of {c}/{i} landed could not be read from the chain ({e}) — "
                            "nothing more was signed; try again later (it checks first)") from (cause or e)
        if owner == p["dest"]:
            return self._land(archive, None, recovered=True)
        if pool_next > chain_nonce:
            raise JoinError(f"the transfer of {c}/{i} was sent and something from {p['address']} is still waiting "
                            "to be included — nothing more was signed. Try again in a minute: it checks the chain "
                            "before sending anything")
        if owner != p["address"]:
            # it left this identity, and only this identity can move it (the room grants no approvals): when the
            # account's nonce moved past the one the transfer went out at, it was included — this transfer moved it,
            # and the recipient has moved it on since. Otherwise it cannot be told, and the intent stays.
            if chain_nonce > int(intent.get("nonce") or 0):
                return self._land(archive, None, recovered=True, owner_since=owner)
            raise JoinError(f"item {c}/{i} now belongs to {owner or 'no one (burned)'}, not to this identity nor to "
                            f"{p['dest']}, and whether this transfer moved it cannot be told yet — nothing was "
                            "signed or forgotten; try again later")
        st.pop("intent", None)
        st.setdefault("failed", []).append({"at": N.now(), "error": "included without effect, or dropped"
                                            + (f": {cause}" if cause else "")})
        self._write(archive, st)
        return st

    def _send(self, archive: str, st: dict, rd, mb, signer) -> dict:
        p = st["plan"]
        c, i, dest = p["collection"], p["item"], p["dest"]
        self._movable(rd, c, i, p["address"])          # still this identity's, still movable: checked fresh
        try:
            nonce = self.mint._nonces(mb, p["address"])[1]
        except JoinError:
            raise
        except Exception as e:  # noqa: BLE001
            raise JoinError(f"the account's nonce could not be read, so the transfer was not sent: {e}") from e
        st["intent"] = {"at": N.now(), "nonce": nonce}
        self._write(archive, st)
        try:
            receipt = mb.submit_call(N.PALLET, "transfer", dict(p["call"]["params"]), signer=signer)
        except Exception as e:  # noqa: BLE001 — refused, pending or dropped: the chain says which
            getattr(rd.client, "clear", lambda: None)()
            st = self._settle(archive, self.state(archive) or st, rd, mb, cause=e)
            if st.get("landed"):
                return st                       # it had landed after all (a timeout after inclusion)
            raise JoinError(f"the transfer of {c}/{i} was refused: {e} — the item did not move") from e
        getattr(rd.client, "clear", lambda: None)()
        if _transferred(receipt, c, i, dest):
            return self._land(archive, receipt)
        # no Transferred event the room could read (an older relay sends none; an event may spell the account
        # another way). Absence is never trusted: the chain's owner says what happened
        try:
            owner = self._owner(rd, c, i)
        except Exception as e:  # noqa: BLE001
            raise JoinError(f"the transfer of {c}/{i} was included, its Transferred event was not readable, and the "
                            f"item's owner could not be read ({e}) — nothing more was signed; finish it again (it "
                            "checks the chain first)") from e
        if owner == dest:
            return self._land(archive, receipt)
        if owner == p["address"]:
            st = self.state(archive) or st
            st.pop("intent", None)
            st.setdefault("failed", []).append({"at": N.now(), "error": "included; the item did not move"})
            self._write(archive, st)
            raise JoinError(f"the transfer of {c}/{i} was included but the item did not move (it is still this "
                            "identity's) — nothing more was signed")
        raise JoinError(f"the transfer of {c}/{i} was included and item now belongs to {owner}, neither this identity "
                        f"nor {dest} — nothing more was signed; finish it again to settle it")

    def _land(self, archive: str, receipt: Any, *, recovered: bool = False,
              owner_since: Optional[str] = None) -> dict:
        st = self.state(archive)
        if st is None:
            raise JoinError("the unfinished transfer's state is gone — nothing more was signed")
        ext = {}
        if receipt is not None:
            for k in ("extrinsic_hash", "block_hash", "block_number"):
                v = getattr(receipt, k, None)
                if v is not None:
                    ext[{"extrinsic_hash": "hash"}.get(k, k)] = v if k != "block_number" else int(v)
        st.pop("intent", None)
        st["landed"] = {"at": N.now(), "nonce": secrets.token_hex(3), "extrinsic": ext,
                        **({"recovered": True} if recovered else {}),
                        **({"owner_since": owner_since} if owner_since else {})}
        self._write(archive, st)
        return st

    def _ledger(self, st: dict) -> tuple[str, dict]:
        p, ld = st["plan"], st["landed"]
        return N.ledger_entry("transfer", genesis=p["genesis"], collection=p["collection"], item=p["item"],
                              signer=p["address"], params=dict(p["call"]["params"]), deposit=0,
                              record=p.get("record"), subject=(p.get("subject") or {}).get("uri"),
                              status="landed", extrinsic=ld.get("extrinsic") or None, at=ld["at"],
                              nonce=ld["nonce"], edition=p.get("edition"))

    def _record(self, archive: str, st: dict, rd) -> dict:
        """The transfer landed: stage its ledger entry (its path fixed when it landed) and push the nfts book with
        exactly that path. A failed push leaves the state, so a retry pushes the same entry and sends nothing."""
        from content.tree import canonical_json
        p = st["plan"]
        book = p["nfts_book"]["book"]
        path, rec = self._ledger(st)
        from content.book_local_types import local_type_path
        types = {local_type_path(n) for n in N.TYPE_NAMES}
        other = self._pending_other(archive, book, {path} | types)
        if other:
            raise JoinError("the transfer landed and is recorded here, but other work is now staged in the nfts "
                            "book: " + ", ".join(other[:5]) + " — push or unstage that, then finish the transfer "
                            "(it sends nothing again)")
        c, i = p["collection"], p["item"]
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            staged = path in {a.path for a in kl.pending_log.actions}
            if not staged and _call(kl.leaf_kuri_at, path):
                # the entry is already in the book (a plain push of the nfts book carried it): it is recorded
                self._write(archive, None)
                return {"push": {"kind": "already_recorded"}, "stored": True, "landed": st["landed"],
                        "ledger": [path], "owner": self._owner(rd, c, i), "collection": c, "item": i,
                        "dest": p["dest"]}
            if not staged:
                self.mint._ensure_types_locked(kl)         # the NFT types beside it, when the book lacks them
                _call(kl.stage, path, canonical_json(rec).encode(), recorded_at=N.now(), ytype=rec["ytype"],
                      load=N.local_loader())
                self.staging._save(archive, book, kl)
            expect = sorted({path} | ({a.path for a in kl.pending_log.actions} & types))
        out = self.staging.approve(archive, book, message=f"NFT {c}/{i} transferred to {p['dest']}"[:200],
                                   expect_paths=expect, expect_identity=p["identity"],
                                   graph_exempt="NFT ledger entry (a system record of a chain call, not intake)")
        stored = out.get("kind") == "fast_forward"
        if stored:
            self._write(archive, None)
        try:
            owner = self._owner(rd, c, i)
        except Exception:  # noqa: BLE001 — the transfer is recorded; a failed read-back must not turn it into an error
            owner = None
        return {"push": out, "stored": stored, "landed": st["landed"], "ledger": [path], "owner": owner,
                "collection": c, "item": i, "dest": p["dest"]}

    def discard(self, archive: str, nfts_book: str) -> dict:
        """Forget an unfinished transfer that never landed and has no call in flight."""
        busy = _busy(archive)
        if not busy.acquire(blocking=False):
            raise JoinError("something is being signed in this archive right now — wait for it to finish")
        try:
            st = self.state(archive)
            if not st:
                raise JoinError("no transfer is unfinished — nothing to discard")
            if st["plan"]["nfts_book"]["book"] != nfts_book:
                raise JoinError(f"the unfinished transfer writes {st['plan']['nfts_book']['book']}, not {nfts_book}")
            if st.get("landed"):
                raise JoinError("this transfer landed on chain — finish it to record it in the ledger; discarding "
                                "would lose the record of where the NFT went")
            if st.get("intent"):
                raise JoinError("whether the transfer landed is not known yet — finish it (it checks the chain "
                                "first) before discarding")
            self._write(archive, None)
            return {"discarded": True}
        finally:
            busy.release()


__all__ = ["TransferService", "check_recipient", "ss58_prefix", "STATE"]
