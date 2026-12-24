"""O18′: who may be seated as an ACTANT of a namespace, read from the directory's `machine` record's kind
(docs/actants-and-invites-design.md §7.7, PR B).

Departments are gone (§0), and with them the department-owned machine of O18. The rule's reason survives: an actant
of a namespace governs everything below it, and a machine with no person at the keyboard must not. So:

1. An address that a `machine` record lists is seated as actant on a NAMESPACE channel only when that record READS
   as an interactive workstation (`directory_machine.is_interactive`: active, kind `workstation`, the two path copies
   agreeing on its owner). The kind is written by the custodian, at admit (the workstation tick) or later
   (`directory_mark_workstation`), never by an invite's creator or the joiner.
2. A record filed before machine 1.3.0 has no `kind` and reads as `workstation` (§7.7 item 2). From PR B on, a join
   writes every new machine with its kind: `unclassified` until the custodian ticks it, so an UNTICKED MACHINE IS
   NEVER READ AS INTERACTIVE, here or by the confirmation's creator check (`is_interactive_address`).
3. A headless machine (`cloud_vm`, `cloud_run`) is a listener of a namespace and gets book seats. It is seated as
   actant only by the custodian BY HAND (Q10): the custodian's approval of a join card that says it is headless
   (`headless_actant_by_hand`, scoped to that one address for that one call). No request or rule can ask for it. An
   `unclassified` machine is never seated as actant, by hand or otherwise: the custodian classifies it first.
4. An address of a RETIRED machine is never seated again, anywhere (a book seat included).

Addresses no `machine` record lists (the custodian's own, a service seat, a person seated before PR B with no
machine record) are outside this rule, as they were outside O18; agents have their own check (B1d). It still fails
closed for a NEW joiner: every seat under the identity model files the joiner's `machine` record (`unclassified`
unless ticked), and an invite's actant namespace grant at the seat refuses an address no record lists
(`invites.agent_refusal(..., joining=True)`). A seat whose directory step was deferred puts the address in no
directory at all. Its retry files the record too, so every later grant (`governance`, `grant_on_book`,
`add_actant`, `create_namespace`, the guard) reads its kind: `refile_identity` files it `unclassified` when it adds
a new person, and a seat that was binding the address to a person already here (`attach_handle`, `machine_of`) is
retried by running the seat again (`refile_identity` refuses it, and refuses too when the seat's ch1 operator
record did not land either). Until the retry, the address has no record and
is outside this rule, like any address the directory does not list (design §11).

Where it is enforced: `custodian_toolbox.tools.invites.agent_refusal` (the invite path), `governance`'s grant seat
check, `create_namespace`'s admin seat, and the chain client's `actant_guard` below the toolbox
(`custodian_toolbox.tools.machines.install_seat_guard`). PURE, except for the by-hand scope (a context variable)."""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Optional

from mnem_core import directory_machine as dm

_BY_HAND: contextvars.ContextVar = contextvars.ContextVar("headless_actant_by_hand", default=frozenset())


@contextmanager
def headless_actant_by_hand(address: Optional[str]) -> Iterator[None]:
    """Within this block, `address` (a headless machine's) may be seated as a namespace actant: the custodian
    approved, by hand, a card that says it is headless (Q10). Nothing else is loosened, and an `unclassified` or
    retired machine is still refused."""
    if not address:
        yield
        return
    token = _BY_HAND.set(frozenset(_BY_HAND.get()) | {address})
    try:
        yield
    finally:
        _BY_HAND.reset(token)


def by_hand(address: Any) -> bool:
    return isinstance(address, str) and address in _BY_HAND.get()


def machines_listing(records: Iterable[dict], address: Any) -> list:
    """Every machine record (any status) that lists `address`, compared by public key."""
    out = []
    for r in records or ():
        if isinstance(r, dict) and r.get("ytype") == dm.MACHINE_YTYPE and any(
                dm.same_address(a, address) for a in dm.machine_addresses_of(r)):
            out.append(r)
    return out


def _address_active_on(record: dict, address: Any) -> bool:
    return record.get("status") == "active" and any(
        dm.same_address(e.get("address"), address) and e.get("status") == "active"
        for e in dm.machine_address_entries(record))


def is_interactive_address(records: Iterable[dict], address: Any) -> bool:
    """True only when a machine record lists `address` as ACTIVE and every record that lists it reads as an
    interactive workstation (`dm.is_interactive`). An address no machine record lists is NOT provably interactive
    (False): this is the creator check of §7.1 and the confirmer check of §7.3, which fail closed."""
    recs = machines_listing(records, address)
    return bool(recs) and all(dm.is_interactive(r) and _address_active_on(r, address) for r in recs)


def interactive_addresses(records: Iterable[dict], handle: str) -> list:
    """The ACTIVE addresses on the INTERACTIVE machines owned by `handle` (handle-owned, 1.3.0), in record order: what
    may confirm a machine, create a self-invite, or count as interactive toward a cap. Unticked never counts."""
    out: list = []
    for r in records or ():
        if dm.handle_of_machine(r) == handle and dm.is_interactive(r):
            for a in dm.machine_addresses_of(r, active_only=True):
                if not any(dm.same_address(a, b) for b in out):
                    out.append(a)
    return out


def seat_refusal(records: Iterable[dict], address: Any, tier: str, *, namespace: bool,
                 headless_by_hand: Optional[bool] = None) -> Optional[str]:
    """None when seating `address` at `tier` ("reader" | "writer") is within O18′, else why not (module docstring).
    `headless_by_hand` defaults to whether the caller is inside `headless_actant_by_hand(address)`. PURE."""
    if tier not in ("reader", "writer"):
        return f"tier must be reader or writer, not {tier!r}"
    recs = machines_listing(records, address)
    if not recs:
        return None
    name = recs[0].get("machine")
    if not all(_address_active_on(r, address) for r in recs):
        return (f"{address} is an address of the retired machine {name!r} (or retired on it): a retired machine is "
                f"never seated again")
    if not (namespace and tier == "writer"):
        return None
    if any(r.get("owner_disagrees") for r in recs):
        return (f"{address} is on machine {name!r}, whose two directory copies disagree on its owner: it is not "
                f"seated as a namespace actant until the custodian reconciles the record")
    if all(dm.is_interactive(r) for r in recs):
        return None
    kinds = sorted({dm.kind_of(r) for r in recs})
    if kinds == [dm.UNCLASSIFIED_KIND] or dm.UNCLASSIFIED_KIND in kinds:
        return (f"{address} is machine {name!r}, which no custodian has ticked yet (kind unclassified): an unticked "
                f"machine is never read as interactive, so it is not seated as a namespace actant (an actant there "
                f"governs everything below it); the custodian ticks it a workstation, or seats it as a listener")
    hand = by_hand(address) if headless_by_hand is None else bool(headless_by_hand)
    if hand and all(k in dm.HEADLESS_KINDS for k in kinds):
        return None
    return (f"{address} is machine {name!r}, a headless machine ({', '.join(kinds)}): it is a listener of a "
            f"namespace and gets book seats; it is seated as a namespace actant only by the custodian, by hand, on a "
            f"card that says it is headless (Q10)")


def actant_seat_guard(is_namespace: Callable[[int], bool], read_records: Callable[[str], Iterable[dict]]
                      ) -> Callable[[int, str], Optional[str]]:
    """The check `MnembookClient.actant_guard` runs before ANY actant seat is added, whichever path asked:
    `guard(channel_id, address)` → None to pass, or why not. Whether the channel is a namespace is read from the
    chain; unreadable counts as one (fail closed). An unreadable directory refuses a namespace seat and passes a book
    seat (the invite and grant paths check again with the directory in hand)."""
    def guard(channel_id: int, address: str) -> Optional[str]:
        try:
            namespace = bool(is_namespace(int(channel_id)))
        except Exception:  # noqa: BLE001
            namespace = True
        try:
            records = list(read_records(address))
        except Exception as exc:  # noqa: BLE001
            if not namespace:
                return None
            return (f"the directory could not be read ({type(exc).__name__}) to tell what machine {address} is: "
                    f"refusing the namespace actant seat")
        return seat_refusal(records, address, "writer", namespace=namespace)
    return guard


__all__ = ["seat_refusal", "actant_seat_guard", "headless_actant_by_hand", "by_hand", "machines_listing",
           "is_interactive_address", "interactive_addresses"]
