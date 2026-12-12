"""Seat actions: "Seat me here", "Seat someone…" and "Leave" (organization plan O17, room step 5 of the O17 PR order).

THE ONLY ACCESS IS A CHAIN SEAT. An address is an ACTANT of a channel (read and write) or a LISTENER (read). On
runtime 108 an actant of a namespace governs every channel below it, so access is seated JUST IN TIME: an actant of a
namespace above a book (or a sub-namespace) may seat themself or another address there, and an address may remove its
own seat when the work is done.

THE PERSON'S WORD, ALWAYS. Every one of these is a chain write signed with the person's key, so the room only STAGES
it here: `plan()` checks everything it can read (the person is an actant of a namespace above the channel; the address
is well formed and on this chain's network; it is not already seated that way; an agent is never made an actant of a
namespace, Q2), keeps the plan, and returns exactly what would be signed. The page shows that sheet; nothing is signed
until the person confirms it there.

RUN, ON THE PERSON'S CONFIRM ONLY (the person, 2026-12-08: "Yes, wire it"). `run(plan_id, digest)` is what the
sheet's Confirm calls. It signs with the room's existing chain signer (`JoinService.chain_signer`, the one the
principal-channel bind and the NFT transfers use): the person's own key for the identity the plan was staged as,
never another's. Before signing it:
- checks the DIGEST the sheet showed against the staged plan (a changed plan signs nothing);
- re-reads the chain and re-checks the plan from scratch: if anything it would sign differs now (a seat already
  added, the person no longer an actant above), it is STALE and signs nothing;
- refuses the relay door (it relays no seat call) with a sentence, signing nothing;
- consumes the plan, so one confirm sends at most one extrinsic.
One action is ONE extrinsic on ONE channel: add an actant, add a listener, or remove the person's own seat. After
sending, the chain's member sets are READ BACK: `done` only when they show the change; otherwise the transaction hash
and "not confirmed yet".

KEYS LAG SEATS. A seat is not a key: a sealed book's content key reaches the newly seated address when the custodian's
loop runs `deliver_seated_keys` (archivist R2), so reading may lag the seat. The sheet says so.

AGENTS (Q2) AND DEPARTMENT MACHINES (O18). An agent identity is never seated as an actant on a namespace, and nor is a
department machine (O18: "never an actant of a namespace channel (refused at seating)"; books and a listener seat
only). What an address IS comes from the directory only, which an ordinary seat holds no key for; the room will ask a
signed custodian read route, not built yet. `SeatService(address_kinds=…)` is where that source plugs in
(readingroom/address_kinds.py: `source(archive, addresses) -> {address: answer}`, the toolbox tool's answer shape):
  * `agent` or `department_machine`: a namespace ACTANT seat is REFUSED with a sentence (a listener seat, and any
    book seat, are not);
  * `person` or `machine`: the sheet shows the kind and who, and no cannot-tell note;
  * `unknown`, `conflict`, a missing answer or a source that raises: CANNOT TELL — a namespace-actant sheet keeps the
    `CANNOT_TELL` note and is not refused; the custodian's reconcile checks every seat.
With a source, every seat plan carries `address_kind` (shown next to the address) and the DIGEST covers it, so an
answer that changed between the sheet and the confirm makes the plan stale. With NO source (the default, and the
room today) every namespace-actant sheet says the room cannot tell, as before. `agent_records=` is the older seam (a
list of `agent_identity` records), kept for callers that have only those.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .address_kinds import cannot_tell, lookup, summary
from .session import JoinError

SEATS = ("actant", "listener")
ACTIONS = ("seat", "leave")
#: The pallet calls each action would make (mnembook.client: add_actant / add_listener / remove_*).
CALLS = {("seat", "actant"): "node_added_to_channel_actant_set",
         ("seat", "listener"): "node_added_to_channel_listener_set",
         ("leave", "actant"): "node_removed_from_channel_actant_set",
         ("leave", "listener"): "node_removed_from_channel_listener_set"}
MODULE = "Metarium"
#: A staged plan is kept this long; the sheet asks again after it.
PLAN_TTL = 15 * 60
AGENT_IDENTITY_YTYPE = "/ytypes/agent_identity/"
CANNOT_TELL = ("the room cannot tell whether this address is an agent's (it reads no agent_identity record); an "
               "agent is never an actant of a namespace (Q2), and your custodian's reconcile checks every seat")
KEY_NOTE = ("A seat is not a key: a sealed book's key reaches the newly seated address when your custodian's loop "
            "runs deliver_seated_keys, so reading may lag the seat.")
RELAY_REFUSED = ("this archive's chain door is the relay, which relays no seat call — nothing was signed. Choose the "
                 "rpc door in Settings, or ask your custodian or an actant above this channel to make the change.")
#: The fields a plan's digest covers: everything that decides what is signed, by whom, for whom, where.
DIGEST_FIELDS = ("archive", "identity", "signer", "action", "seat", "address", "channel", "call", "address_kind")
AGENT_REFUSED = ("{who} is an agent identity in the directory, and an agent is never seated as an actant on a "
                 "namespace (organization plan Q2) — seat it as a listener, or on the books it works in")
DEPT_MACHINE_REFUSED = ("{who} is a department machine in the directory, and a department machine is never an actant "
                        "of a namespace (organization plan O18) — seat it as a listener, or on the books it works in")
NOT_AVAILABLE = "this room has no chain door for seat calls — nothing was signed"


class SeatError(JoinError):
    """A seat action the room refuses to stage (an API 400)."""


class SeatNotFound(JoinError):
    """No staged plan by that id (an API 404)."""


class SeatStale(SeatError):
    """The plan the person confirmed is not what would be signed now (an API 409). Nothing was signed."""


def digest_of(plan: dict) -> str:
    """The digest of what a plan would sign: shown on the sheet, sent back with the confirm, checked before signing."""
    body = {k: plan.get(k) for k in DIGEST_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def agents_from_records(records: Any) -> set:
    """The addresses of the ACTIVE agents among `agent_identity` records (content.directory_machine
    `build_agent_identity`: `address`, `status`). Any other record is not read as an agent."""
    out: set = set()
    for r in records or ():
        if (isinstance(r, dict) and r.get("ytype") == AGENT_IDENTITY_YTYPE and isinstance(r.get("address"), str)
                and r.get("status", "active") == "active"):
            out.add(r["address"])
    return out


def check_address(who: Any, *, own: str) -> str:
    """A pasted address, checked: a well-formed ss58 address of a 32-byte account on this chain's network (the
    person's own address carries the prefix). Returns it exactly as it would be sent."""
    from scalecodec.utils.ss58 import get_ss58_format, ss58_decode
    if not isinstance(who, str) or not who.strip():
        raise SeatError("paste the address to seat")
    d = who.strip()
    if any(c.isspace() or ord(c) < 32 for c in d) or len(d) > 64:
        raise SeatError(f"{d!r} is not an ss58 address — paste the address alone")
    try:
        pub = ss58_decode(d)
        prefix = int(get_ss58_format(d))
    except Exception:  # noqa: BLE001 — the decoder's errors differ by kind; the sentence does not
        raise SeatError(f"{d} is not a valid ss58 address (its checksum or length is wrong)") from None
    if not isinstance(pub, str) or len(pub.removeprefix("0x")) != 64:
        raise SeatError(f"{d} is not an account address")
    want = int(get_ss58_format(own))
    if prefix != want:
        raise SeatError(f"{d} is an address for network prefix {prefix}; this chain's addresses use prefix {want}")
    return d


class SeatService:
    """Stages seat actions (`plan`), and signs one only on the person's Confirm of that exact plan (`run`); see the
    module note."""

    def __init__(self, namespaces: Any, join: Any, *, clock: Callable[[], float] = time.time,
                 agent_records: Optional[Callable[[str], Any]] = None,
                 address_kinds: Optional[Callable[[str, list], dict]] = None,
                 door: Optional[Callable[[str], dict]] = None,
                 dial: Optional[Callable[[str], Any]] = None) -> None:
        # `door(archive)` is BookService.chain_door ({chain_door: rpc|relay, rpc}); `dial(rpc)` makes the
        # MnembookClient that signs (injected so a chain double runs it). No door: nothing can be signed.
        self._door = door
        self._dial = dial or _dial_rpc
        # `agent_records(archive)`: `agent_identity` records the room can read, or None when it has no source —
        # which is the case today (module note)
        self.namespaces = namespaces
        self.join = join
        self._clock = clock
        self._agent_records = agent_records
        # `address_kinds(archive, addresses) -> {address: answer}` (readingroom/address_kinds.py), or None: none today
        self._kinds = address_kinds
        self._plans: dict = {}
        self._lock = threading.Lock()

    def _agents(self, archive: str) -> Optional[set]:
        """The agents' addresses, or None when the room cannot tell."""
        if self._agent_records is None:
            return None
        try:
            return agents_from_records(self._agent_records(archive))
        except Exception:  # noqa: BLE001 — an unreadable source tells nothing: "cannot tell", never "not an agent"
            return None

    def _kind(self, archive: str, address: str) -> Optional[dict]:
        """The source's answer for `address`, or None with no source. Any failure is a cannot-tell answer."""
        if self._kinds is None:
            return None
        return lookup(self._kinds, archive, [address])[address]

    def _door_of(self, archive: str) -> tuple:
        """`(rpc_url, None)` when seat calls can be sent from here, else `(None, why)`."""
        if self._door is None:
            return None, NOT_AVAILABLE
        try:
            d = self._door(archive) or {}
        except JoinError as e:
            return None, f"the chain door could not be read ({e}) — nothing was signed"
        if d.get("chain_door") == "rpc" and d.get("rpc"):
            return d["rpc"], None
        return None, RELAY_REFUSED

    # -- staging -----------------------------------------------------------------------------------------
    def plan(self, archive: str, body: dict) -> dict:
        """Check and STAGE one seat action. `body`: `{channel, action: seat|leave, seat: actant|listener,
        address?: ss58 | "me"}`. Returns the plan the confirm sheet shows (with its `digest`); nothing is signed."""
        plan = self._check(archive, body)
        plan["id"] = secrets.token_urlsafe(12)
        plan["digest"] = digest_of(plan)
        with self._lock:
            self._sweep()
            self._plans[plan["id"]] = (self._clock(), plan)
        return plan

    def _check(self, archive: str, body: dict) -> dict:
        """Everything `plan()` checks, from the chain as it reads NOW; the plan it would stage, without an id."""
        body = body if isinstance(body, dict) else {}
        action = body.get("action") or "seat"
        if action not in ACTIONS:
            raise SeatError(f"action must be one of {ACTIONS}")
        try:
            channel = int(body.get("channel"))
        except (TypeError, ValueError):
            raise SeatError("name the channel (a namespace's or a book's)") from None
        me = self.join.address(archive)
        if not me:
            raise SeatError("this identity has no address yet — join first")
        place = self.namespaces.place(archive, channel)
        if place is None or place.get("source") != "chain":
            raise SeatError(f"ch{channel} is not a namespace or a held book this room placed on the chain — seats "
                            "are read from the chain, so the room stages a seat only where it can read them")
        members = (place.get("members") or {}).get(channel)
        if members is None:
            raise SeatError(f"the seats on ch{channel} could not be read from the chain — try again")
        notes: list = []
        kind: Optional[dict] = None
        if action == "leave":
            who = me
            seat = ("actant" if me in members["actants"] else "listener" if me in members["listeners"] else None)
            if seat is None:
                raise SeatError(f"you hold no seat on ch{channel}, so there is nothing to leave")
            if body.get("seat") and body["seat"] != seat:
                raise SeatError(f"your seat on ch{channel} is {seat}, not {body['seat']}")
        else:
            seat = body.get("seat") or "listener"
            if seat not in SEATS:
                raise SeatError(f"seat must be one of {SEATS}")
            raw = body.get("address")
            who = me if raw in (None, "", "me") else check_address(raw, own=me)
            if not place.get("can_seat"):
                raise SeatError(f"you are not an actant of a namespace above {place['label']}, so you cannot seat "
                                "anyone there — ask an actant above it, or your custodian")
            if who in members["actants"] or (seat == "listener" and who in members["listeners"]):
                held = "actant" if who in members["actants"] else "listener"
                raise SeatError(f"{'you are' if who == me else who + ' is'} already {held} on {place['label']}")
            kind = self._kind(archive, who)
            if seat == "actant" and place["kind"] == "namespace":
                shown = "Your address" if who == me else who
                if kind is not None:
                    if kind.get("kind") == "agent":
                        raise SeatError(AGENT_REFUSED.format(who=shown))
                    if kind.get("kind") == "department_machine":
                        raise SeatError(DEPT_MACHINE_REFUSED.format(who=shown))
                    if cannot_tell(kind):
                        notes.append(CANNOT_TELL)
                else:
                    agents = self._agents(archive)
                    if agents is not None and who in agents:
                        raise SeatError("an agent identity is never seated as an actant on a namespace (organization "
                                        "plan Q2) — seat it as a listener, or on the books it works in")
                    if agents is None:
                        notes.append(CANNOT_TELL)          # every target, the person's own address included
            if who in members["listeners"] and seat == "actant":
                notes.append("this address is a listener here now; an actant seat adds write")
        param = "actant_node" if seat == "actant" else "listener"
        _rpc, why = self._door_of(archive)
        return {"archive": archive, "identity": self.join.active_identity(archive),
                "action": action, "seat": seat, "address": who, "self": who == me, "signer": me,
                "channel": channel,
                "target": {"kind": place["kind"], "path": place["path"], "label": place["label"],
                           "uuid": place.get("uuid")},
                "call": {"module": MODULE, "function": CALLS[(action, seat)],
                         "params": {"channel_id": channel, param: who}},
                "address_kind": summary(kind) if kind is not None else None,
                "staged_at": _now(), "notes": notes,
                "key_note": KEY_NOTE if action == "seat" else None,
                "body": {"channel": channel, "action": action, "seat": seat,
                         "address": "me" if who == me else who},
                "available": why is None, "why_unavailable": why}

    def _sweep(self) -> None:
        now = self._clock()
        for k in [k for k, (at, _p) in self._plans.items() if now - at > PLAN_TTL]:
            self._plans.pop(k, None)

    def staged(self, archive: str, plan_id: str) -> dict:
        with self._lock:
            self._sweep()
            got = self._plans.get(plan_id)
        if got is None or got[1]["archive"] != archive:
            raise SeatNotFound(f"no staged seat action {plan_id!r} — stage it again")
        return got[1]

    def discard(self, archive: str, plan_id: str) -> dict:
        self.staged(archive, plan_id)
        with self._lock:
            self._plans.pop(plan_id, None)
        return {"discarded": plan_id}

    def run(self, archive: str, plan_id: str, digest: Optional[str] = None) -> dict:
        """The person's Confirm on the sheet for exactly this plan: check, then sign ONE extrinsic, then read back.
        Every refusal before the signature signs nothing (module note)."""
        plan = self.staged(archive, plan_id)
        if not digest or digest != plan.get("digest") or digest_of(plan) != digest:
            raise SeatStale("the confirm does not match the plan the sheet showed — nothing was signed; stage it "
                            "again")
        identity = self.join.active_identity(archive)
        if plan.get("identity") != identity or self.join.address(archive, identity) != plan.get("signer"):
            raise SeatStale("this plan was staged as another identity — nothing was signed; stage it again as the "
                            "one acting now")
        rpc, why = self._door_of(archive)
        if rpc is None:
            raise SeatError(why)
        # THE CHAIN NOW, not the tree the sheet was drawn from: re-read and re-check from scratch
        forget = getattr(self.namespaces, "forget", None)
        if callable(forget):
            forget(archive)
        try:
            fresh = self._check(archive, plan["body"])
        except SeatError as e:
            raise SeatStale(f"the chain changed since the sheet: {e} — nothing was signed") from e
        if (fresh["action"] == "seat" and fresh["seat"] == "actant" and fresh["target"]["kind"] == "namespace"
                and (fresh.get("address_kind") or {}).get("kind") == "checking"):
            raise SeatStale("the room is still asking your custodian what this address is (an agent is never an "
                            "actant of a namespace) — nothing was signed; try again in a moment")
        if digest_of(fresh) != digest:
            raise SeatStale("what would be signed now differs from the sheet you confirmed — nothing was signed; "
                            "stage it again")
        with self._lock:
            if self._plans.pop(plan_id, None) is None:         # consumed: one confirm, at most one extrinsic
                raise SeatNotFound(f"no staged seat action {plan_id!r} — stage it again")
        signer = self.join.chain_signer(archive, identity, what=_sentence(plan))
        if getattr(signer, "ss58_address", None) != plan["signer"]:
            raise SeatError("the key for this identity does not sign as the address on the sheet — nothing was "
                            "signed")
        channel, who, seat = plan["channel"], plan["address"], plan["seat"]
        mb = self._dial(rpc)
        try:
            method = {("seat", "actant"): mb.add_actant, ("seat", "listener"): mb.add_listener,
                      ("leave", "actant"): mb.remove_actant,
                      ("leave", "listener"): mb.remove_listener}[(plan["action"], seat)]
            try:
                receipt = method(channel, who, signer=signer)
            except Exception as e:  # noqa: BLE001 — refused or dropped: the chain says which
                raise JoinError(f"the chain refused {plan['call']['function']} on ch{channel}: {e}") from e
            tx = getattr(receipt, "extrinsic_hash", None)
            try:
                actants, listeners = set(mb.channel_actants(channel)), set(mb.channel_listeners(channel))
                read = True
            except Exception:  # noqa: BLE001 — sent, but not read back: said, never assumed
                actants, listeners, read = set(), set(), False
        finally:
            close = getattr(mb, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        if callable(forget):
            forget(archive)
        members = actants if seat == "actant" else listeners
        done = read and ((who in members) if plan["action"] == "seat" else (who not in members))
        return {"signed": True, "done": done, "tx": str(tx) if tx is not None else None, "plan": plan,
                "readback": {"actant": who in actants, "listener": who in listeners} if read else None,
                "note": (_sentence(plan) + " — done: the chain shows it." if done else
                         f"sent (transaction {tx}), but the chain does not show the change yet — not confirmed")}


def _sentence(plan: dict) -> str:
    who = "you" if plan.get("self") else plan.get("address")
    if plan.get("action") == "leave":
        return f"Leave your {plan['seat']} seat on {plan['target']['label']}"
    return f"Seat {who} as {plan['seat']} on {plan['target']['label']}"


def _dial_rpc(rpc: str):
    from mnembook.client import MnembookClient, dial_substrate
    return MnembookClient(dial_substrate(rpc))
