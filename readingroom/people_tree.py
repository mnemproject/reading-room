"""PT5 (machine-agents design §1.3): the people tree for the ACTING address's own person. Read only.

    person -> machines -> addresses, and each machine's agents

It is built from the directory the room already reads (`departments.read_directory`: the people pointers, the machine
records, and the agents' `agent_identity` records) and answers one person's slice: whoever owns the acting address, which
may be their root, one of their machines' addresses or one of their agents'. Another person's machines and agents are
never in it.

NAMES come only through the custodian's address-kind lane (`address_kinds.lane_labels`: a person's or machine's `slug` /
`nickname`), because the room cannot open the sealed identity document. The directory read may carry the person's name
(the departments page shows it when this identity holds the key); this tree does not print it. An agent gets no name
from the lane (the lane gives none), only its own agent slug from its record. An address with no settled lane answer
reads "cannot tell", "checking" while the room is still asking; a directory that cannot be read is said with the reason.

Nothing here writes, signs or reads a key. No spec, fingerprint, environment or responsibility field of a record is
carried, only: the person's handle and status, each machine's name, status, kind and addresses, each agent's name,
address, status and (when the custodian wrote them, PT1) its role and purpose.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from content import directory_machine as dm

from .address_kinds import label, lane_labels, lookup
from .departments import DirectoryUnavailable
from .session import JoinError  # noqa: F401  (re-exported for the route)

_TEXT = re.compile(r"[^\x20-\x7e]")


def _text(v: Any, n: int) -> Optional[str]:
    if not isinstance(v, str):
        return None
    s = " ".join(_TEXT.sub(" ", v).split())[:n]
    return s or None


def _is_addr(v: Any) -> bool:
    return isinstance(v, str) and dm.is_key_address(v)


def _same(a: Any, b: Any) -> bool:
    return _is_addr(a) and _is_addr(b) and dm.same_address(a, b)


def _person_of(directory: dict, address: Any) -> Optional[str]:
    """The handle of the person the acting `address` belongs to: a root, a machine address or an agent's address."""
    people = (directory or {}).get("people") or {}
    for h, p in people.items():
        if any(_same(a.get("address"), address) for a in p.get("addresses") or []):
            return h
    root = None
    for r in (directory or {}).get("machines") or []:
        o = dm.owner_of(r)
        if o and any(_same(a.get("address"), address) for a in dm.machine_address_entries(r)):
            if o[0] == "handle" and o[1] in people:      # a 1.3.0 machine is owned by a HANDLE, not an address
                return o[1]
            if o[0] == "person":
                root = o[1]
                break
    if root is None:
        for r in (directory or {}).get("agents") or []:
            if _same(r.get("address"), address) and isinstance(r.get("person"), str):
                root = r["person"]
                break
    if root is None:
        return None
    return next((h for h, p in people.items()
                 if any(_same(a.get("address"), root) for a in p.get("addresses") or [])), None)


def _slice(directory: dict, address: Any) -> Optional[dict]:
    """`{handle, person, roots, machines, agents}` for the person the address belongs to, else None."""
    handle = _person_of(directory, address)
    if handle is None:
        return None
    person = directory["people"][handle]
    roots = [a["address"] for a in person.get("addresses") or [] if isinstance(a.get("address"), str)]

    def mine(root: Any) -> bool:
        return any(_same(root, x) for x in roots)
    machines = []
    for r in directory.get("machines") or []:
        o = dm.owner_of(r)
        if o and ((o[0] == "person" and mine(o[1])) or (o[0] == "handle" and o[1] == handle)):
            machines.append(r)
    agents = [r for r in directory.get("agents") or [] if mine(r.get("person"))]
    return {"handle": handle, "person": person, "roots": roots, "machines": machines, "agents": agents}


def addresses_of(directory: Optional[dict], address: Any) -> list:
    """Every address the tree for `address` will show (the lane is asked for these and no others)."""
    sl = _slice(directory or {}, address)
    if sl is None:
        return []
    out = list(sl["roots"])
    for r in sl["machines"]:
        out += [a.get("address") for a in dm.machine_address_entries(r)]
    out += [r.get("address") for r in sl["agents"]]
    return list(dict.fromkeys(a for a in out if isinstance(a, str)))


def _empty(address: Any, why: str, *, available: bool) -> dict:
    return {"available": available, "why": why, "address": address, "person": None, "machines": [],
            "unplaced_agents": [], "checking": False, "truncated": False}


def build(directory: Optional[dict], address: Any, kinds: Optional[dict] = None, *, unavailable: Optional[str] = None) -> dict:
    """Pure. `directory` is a `read_directory` result (or None), `kinds` `{address: lane answer}` (or None)."""
    if directory is None:
        return _empty(address, unavailable or "the directory is not readable here", available=False)
    cut = bool(directory.get("truncated") or directory.get("agents_truncated"))
    sl = _slice(directory, address)
    if sl is None:
        out = _empty(address, "no person in this directory owns the acting address", available=True)
        out["truncated"] = cut
        if cut:
            out["why"] += " (the directory read was cut short, so this may be incomplete)"
        return out
    answers = kinds or {}
    checking = [False]

    def ans(a: Any) -> Optional[dict]:
        return answers.get(a) if isinstance(a, str) else None

    def lab(a: Any) -> str:
        k = label(ans(a))
        if k == "checking":
            checking[0] = True
        return k

    def row(a: Any, status: Any) -> dict:
        r = {"address": a, "status": status if isinstance(status, str) else None, "kind": (ans(a) or {}).get("kind"),
             "label": lab(a)}
        nick = lane_labels(ans(a)).get("nickname")
        if nick:
            r["name"] = nick
        return r
    # the person's name: the lane's slug for a root, else for one of their machines' addresses; never the identity doc
    name = None
    cand = list(sl["roots"]) + [a.get("address") for m in sl["machines"] for a in dm.machine_address_entries(m)]
    for a in cand:
        name = lane_labels(ans(a)).get("slug")
        if name:
            break
    names = {m.get("machine") for m in sl["machines"]}
    by_machine: dict = {}
    unplaced = []
    for r in sorted(sl["agents"], key=lambda r: str(r.get("agent"))):
        a = {"agent": r.get("agent"), "machine": r.get("machine"), "address": r.get("address"),
             "status": r.get("status") if isinstance(r.get("status"), str) else None,
             "kind": (ans(r.get("address")) or {}).get("kind"), "label": lab(r.get("address"))}
        for k, n in (("role", 40), ("purpose", 160)):
            t = _text(r.get(k), n)
            if t:
                a[k] = t
        if r.get("machine") in names:
            by_machine.setdefault(r["machine"], []).append(a)
        else:
            unplaced.append(a)
    machines = []
    for m in sorted(sl["machines"], key=lambda m: str(m.get("machine"))):
        entries = dm.machine_address_entries(m)
        addrs = [row(e.get("address"), e.get("status")) for e in entries]
        nick = next((x["name"] for x in addrs if x.get("name")), None)
        machines.append({"machine": m.get("machine"), "status": m.get("status"), "kind": dm.kind_of(m),
                         "holds_root": dm.machine_holds_root(m), "name": nick, "addresses": addrs,
                         "agents": by_machine.get(m.get("machine"), [])})
    p = sl["person"]
    return {"available": True, "why": None, "address": address,
            "person": {"handle": sl["handle"], "status": p.get("status"), "name": name,
                       "addresses": [row(a["address"], a.get("status")) for a in p.get("addresses") or []
                                     if isinstance(a.get("address"), str)]},
            "machines": machines, "unplaced_agents": unplaced, "checking": checking[0], "truncated": cut}


class PeopleTreeService:
    """`directory(archive)` returns the `read_directory` dict or raises DirectoryUnavailable; `address(archive)` is the
    acting address; `address_kinds(archive, addresses)` the lane source (none: every address reads "cannot tell")."""

    def __init__(self, directory: Callable[[str], dict], address: Callable[[str], Optional[str]],
                 address_kinds: Optional[Callable[[str, list], dict]] = None) -> None:
        self._dir, self._address, self._kinds = directory, address, address_kinds

    def view(self, archive: str) -> dict:
        me = self._address(archive)
        directory, why = None, None
        try:
            directory = self._dir(archive)
        except DirectoryUnavailable as exc:
            why = str(exc)
        except JoinError:
            raise
        except Exception as exc:  # noqa: BLE001 — a read that cannot be made is a reason, not a crash
            why = f"{type(exc).__name__}: {exc}"
        kinds = lookup(self._kinds, archive, addresses_of(directory, me)) if directory is not None else None
        out = build(directory, me, kinds, unavailable=why)
        out["archive"] = archive
        return out
