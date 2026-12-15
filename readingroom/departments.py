"""People by department: each department's people and machines, from the chain's SEATS and the directory
(organization plan O16-O18; the person's draft `directory-departments-machines-plan.md`, §2 and §4). READ ONLY.

THE RULE. Membership is not stored on a person. A department is a namespace channel; a person is IN it when any
ACTIVE address of theirs (the root, or an address on one of their active machines) is an ACTANT or LISTENER of that
channel, read from the chain. A person in several departments appears under each. There is no home department.

THE DIRECTORY. People, their machines and addresses come from the directory databook (the `actant` pointers and
`identity` documents, the `machine` records), read when THIS identity holds that book's key. A room that does not
hold it still shows every department's seats, as addresses, and says the directory is not readable here: it never
fills a name in. The directory is read through a small store seam (`list`, `read`, `read_kuri`), so the reading logic
(`read_directory`) is exercised against the archivist's own record builders, and the production store is a thin
adapter over the room's browse service.

DEPARTMENT MACHINES (O18) carry an `owner` ({department}) and a `kind` (workstation | cloud_vm | cloud_run). They are
listed under their department, marked with owner and kind. A department machine is never an actant of the channel
(a namespace actant governs everything below it): one that sits there is flagged, not hidden.

CONNECT is out of scope here. `may_connect` is shown read-only for the person the room acts as: the archivist's own
pure rule (`content.department_machine.connect_decision`), so the room cannot drift from it: allowed when any ACTIVE
machine address of the person (never the root, never an agent's) is an actant (operate) or listener (view) of the
owning department's channel.

ARCHIVED departments are left out of the default view and shown by `archived=True`, which the page asks for only when
the Archived tab is opened.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from content import department_machine as dept
from content import directory_machine as dm
from content.directory_identity import CROCKFORD, HANDLE_LEN, person_name

from .address_kinds import label, lookup

SYSTEM_NAMESPACES = ("/system", "/directory")
_HANDLE_PATH = re.compile(r"^/actants(?:/[0-9a-z]){6}/([0-9a-z]{%d})\.yobj$" % HANDLE_LEN)
TIERS = ("actant", "listener")
_RANK = {"actant": 2, "listener": 1}
MAX_AGENT_ENTRIES = 5000    # agent files, counted on their own so they never change what the departments walk reaches
MAX_ENTRIES = 5000          # a directory walk stops here and says it was cut short


def _stronger(a: Optional[str], b: Optional[str]) -> Optional[str]:
    return a if _RANK.get(a, 0) >= _RANK.get(b, 0) else b


# ---- reading the directory ------------------------------------------------------------------------------------------

class DirectoryUnavailable(Exception):
    """The directory book is not held, or not readable, by this identity."""


def read_directory(store: Any) -> dict:
    """`{people: {handle: {handle, name, status, addresses: [{address, status}]}}, machines: [record], agents: [record],
    truncated}`
    from a store with `list(folder) -> [{path, is_folder}]`, `read(path) -> bytes | None`, `read_kuri(kuri) -> bytes`.
    Walks `/actants` (the handle-keyed pointers and each person's machine folders) and `/departments` (department
    machines). A record that does not parse is skipped, never guessed. Raises DirectoryUnavailable when `/actants`
    cannot be listed at all."""
    people: dict = {}
    machines: list = []
    seen = [0]
    truncated = [False]

    agents: list = []
    agent_seen = [0]
    agents_cut = [False]

    def agent_folder(folder: str) -> None:
        try:
            entries = store.list(folder)
        except Exception:  # noqa: BLE001 — an agents folder that cannot be listed is skipped
            return
        for e in entries or []:
            path = e.get("path") or ""
            if not path.endswith(".yobj") or e.get("is_folder"):
                continue
            agent_seen[0] += 1                  # counted APART from `seen`: agent files must not use up the walk's own limit
            if agent_seen[0] > MAX_AGENT_ENTRIES:
                agents_cut[0] = True
                return
            rec = _json(store.read(path))
            if isinstance(rec, dict) and rec.get("ytype") == dm.AGENT_IDENTITY_YTYPE and _agent_filed_right(path, rec):
                agents.append(rec)

    def walk(folder: str, root: bool = False) -> None:
        try:
            entries = store.list(folder)
        except Exception as exc:  # noqa: BLE001 — the root failing is "unavailable"; a leaf folder is skipped
            if root:
                raise DirectoryUnavailable(f"{type(exc).__name__}: {exc}") from exc
            return
        for e in entries or []:
            path = e.get("path") or ""
            if not path or path == folder:
                continue
            seen[0] += 1
            if seen[0] > MAX_ENTRIES:
                truncated[0] = True
                return
            if e.get("is_folder"):
                if path.rstrip("/").endswith("/identities"):
                    agent_folder(path.rstrip("/"))      # agents' records: never people, never machines (PT5 lists them)
                    continue
                walk(path.rstrip("/"))
                continue
            m = _HANDLE_PATH.match(path)
            if m and all(c in CROCKFORD for c in m.group(1)):
                person = _person(store, path, m.group(1))
                if person:
                    people[person["handle"]] = person
            elif path.endswith("/machine.yobj"):
                rec = _json(store.read(path))
                if isinstance(rec, dict) and rec.get("ytype") == dm.MACHINE_YTYPE:
                    machines.append(rec)

    walk("/actants", root=True)
    if not truncated[0]:
        walk("/departments")
    return {"people": people, "machines": machines, "agents": agents, "truncated": truncated[0],
            "agents_truncated": agents_cut[0]}


def _agent_filed_right(path: str, rec: dict) -> bool:
    """An agent is placed by its record's `person`, so the record must sit where THAT person's agent is filed: the old path
    for the person, or under `/people/` (handle-owned machine) with the same machine and agent name. A record under another
    folder than its fields say is not trusted into someone's tree."""
    try:
        want = dm.agent_path(rec.get("person"), rec.get("machine"), rec.get("agent"))
        tail = f"/machines/{dm.check_name(rec.get('machine'))}/identities/{dm.check_name(rec.get('agent'), 'agent')}.yobj"
    except Exception:  # noqa: BLE001 — a record with bad names is skipped
        return False
    return path == want or (path.startswith("/people/") and path.endswith(tail))


def _json(raw: Any) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def _person(store: Any, path: str, handle: str) -> Optional[dict]:
    rec = _json(store.read(path))
    if not isinstance(rec, dict) or rec.get("handle") != handle:
        return None
    kuri = (rec.get("identity") or {}).get("kuri")
    doc = None
    if kuri:
        try:
            doc = _json(store.read_kuri(kuri))
        except Exception:  # noqa: BLE001 — a document not read leaves the person nameless, not absent
            doc = None
    if rec.get("status") == "retired":
        return None
    status = (doc or {}).get("status") or rec.get("status") or "active"
    return {"handle": handle, "name": person_name(doc) if doc else None, "status": status,
            "addresses": [{"address": a.get("address"), "status": a.get("status", "active")}
                          for a in ((doc or {}).get("addresses") or [])
                          if isinstance(a, dict) and isinstance(a.get("address"), str)]}


class BrowseStore:
    """The directory book as the room reads any book: through `BrowseService` with the acting identity's key."""

    def __init__(self, browse: Any, archive: str, book: str) -> None:
        self._b, self._a, self._book = browse, archive, book

    def list(self, folder: str) -> list:
        return (self._b.list_folder(self._a, self._book, folder, None) or {}).get("entries") or []

    def read(self, path: str) -> Optional[bytes]:
        try:
            return self._b.read_bytes(self._a, self._book, path)[0]
        except Exception:  # noqa: BLE001 — absent or unreadable
            return None

    def read_kuri(self, kuri: str) -> bytes:
        return self._b.read_kuri_bytes(self._a, self._book, kuri)[0]


def directory_from_books(namespaces: Any, browse: Any, archive: str) -> dict:
    """Open the directory databook this identity holds: a held book in `/directory` whose `/actants` lists. Raises
    DirectoryUnavailable with the reason when none does."""
    try:
        snap = namespaces.get(archive, "/directory")
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(f"no /directory namespace is readable here ({exc})") from exc
    tried = []
    for b in (snap.get("repos") or []) + (snap.get("volumes") or []):
        if not b.get("has_key"):
            continue
        try:
            return read_directory(BrowseStore(browse, archive, b["uuid"]))
        except DirectoryUnavailable as exc:
            tried.append(str(exc))
    raise DirectoryUnavailable("this identity holds no key for the directory book"
                               + (f" ({'; '.join(tried)})" if tried else ""))


# ---- the view -------------------------------------------------------------------------------------------------------

def build_view(namespaces: list, members: dict, directory: Optional[dict], *, address: Optional[str] = None,
               unavailable: Optional[str] = None, archived: bool = False, kinds: Optional[dict] = None) -> dict:
    """Pure. `namespaces` are NamespaceService.snapshot rows; `members` `{channel: {actants, listeners}}` (a channel
    missing from it was not read); `directory` the `read_directory` result or None; `kinds` `{address: answer}` from
    an address-kind source (readingroom/address_kinds.py), optional. Every address row carries `kind`: person,
    machine, agent, department machine, or "cannot tell" (an address with no answer, and every address without a
    source)."""
    answers = kinds or {}
    checking = [False]

    def kind(addr: Any) -> str:
        k = label(answers.get(addr))
        if k == "checking":
            checking[0] = True          # the page reads again shortly
        return k
    people = (directory or {}).get("people") or {}
    machines = (directory or {}).get("machines") or []
    rows = [n for n in namespaces
            if n["path"] not in SYSTEM_NAMESPACES and not any(n["path"].startswith(s + "/") for s in SYSTEM_NAMESPACES)
            and bool(n.get("archived")) == archived]
    rows.sort(key=lambda n: n["path"].lower())

    # address -> (handle, machine name | None, kind of address); a person's root and every machine address
    owner: dict = {}
    for h, p in people.items():
        for a in p["addresses"]:
            owner[_key(a["address"])] = {"handle": h, "machine": None, "root": True, "status": a["status"]}
    person_machines: dict = {}
    dept_machines: dict = {}
    for r in machines:
        o = dm.owner_of(r)
        if o is None:
            continue
        if o[0] == "department":
            dept_machines.setdefault(o[1], []).append(r)
            for a in dm.machine_address_entries(r):
                owner[_key(a.get("address"))] = {"department": o[1], "machine": r.get("machine"),
                                                 "status": a.get("status")}
            continue
        handle = next((h for h, p in people.items() if any(dm.same_address(x["address"], o[1])
                                                          for x in p["addresses"])), None)
        if handle is None:
            continue
        person_machines.setdefault(handle, []).append(r)
        for a in dm.machine_address_entries(r):
            # the identity document's row WINS when it lists the address (the archivist's `person_addresses_for` and
            # `request_keys` say the same): an address revoked there is not active whatever the machine record says
            row = next((x for x in people[handle]["addresses"] if dm.same_address(x["address"], a.get("address"))),
                       None)
            st = a.get("status") if r.get("status") == "active" else "retired"
            if row is not None and row["status"] != "active":
                st = row["status"]
            owner[_key(a.get("address"))] = {"handle": handle, "machine": r.get("machine"), "root": False,
                                             "status": st}

    def who(addr: str) -> Optional[dict]:
        return owner.get(_key(addr))

    depts = []
    seats_of: dict = {}                 # address key -> [{department, seat}]
    for n in rows:
        ch = n.get("channel")
        m = members.get(ch) if isinstance(ch, int) else None
        d = {"path": n["path"], "name": n["name"], "channel": ch, "archived": bool(n.get("archived")),
             "seats_read": m is not None, "people": [], "unknown": [], "machines": []}
        if m is not None:
            by_person: dict = {}
            for addr in sorted(set(m["actants"]) | set(m["listeners"])):
                tier = "actant" if addr in m["actants"] else "listener"
                seats_of.setdefault(_key(addr), []).append({"department": n["path"], "seat": tier})
                o = who(addr)
                if o is None:
                    d["unknown"].append({"address": addr, "seat": tier, "kind": kind(addr)})
                elif "handle" in o:
                    if o["status"] != "active" or people[o["handle"]]["status"] != "active":
                        continue        # a retired or revoked address, or a suspended or revoked person, is no member
                    p = by_person.setdefault(o["handle"], {"handle": o["handle"],
                                                            "name": people[o["handle"]]["name"], "seat": None,
                                                            "via": []})
                    p["seat"] = _stronger(p["seat"], tier)
                    p["via"].append({"address": addr, "machine": o["machine"], "seat": tier,
                                     "root": bool(o.get("root")), "kind": kind(addr)})
                # a department machine's own seat is shown on the machine, below
            d["people"] = sorted(by_person.values(), key=lambda p: ((p["name"] or p["handle"]).lower(), p["handle"]))
        for r in sorted(dept_machines.get(n["path"], []), key=lambda r: r.get("machine") or ""):
            d["machines"].append(_machine_row(r, m, n["path"], kind))
        depts.append(d)

    people_rows = []
    for h, p in sorted(people.items(), key=lambda kv: ((kv[1]["name"] or kv[0]).lower(), kv[0])):
        in_depts: dict = {}
        mrows = []
        for r in sorted(person_machines.get(h, []), key=lambda r: r.get("machine") or ""):
            addrs = []
            for a in dm.machine_address_entries(r):
                seats = seats_of.get(_key(a.get("address")), [])
                addrs.append({"address": a.get("address"), "status": a.get("status"), "seats": seats,
                              "kind": kind(a.get("address"))})
                if (r.get("status") == "active" and (who(a.get("address")) or {}).get("status") == "active"
                        and p["status"] == "active"):
                    for s in seats:
                        in_depts[s["department"]] = _stronger(in_depts.get(s["department"]), s["seat"])
            mrows.append({"machine": r.get("machine"), "status": r.get("status"), "kind": dm.kind_of(r),
                          "holds_root": dm.machine_holds_root(r), "addresses": addrs})
        roots = []
        for a in p["addresses"]:
            seats = seats_of.get(_key(a["address"]), [])
            roots.append({"address": a["address"], "status": a["status"], "seats": seats, "kind": kind(a["address"])})
            if a["status"] == "active" and p["status"] == "active":
                for s in seats:
                    in_depts[s["department"]] = _stronger(in_depts.get(s["department"]), s["seat"])
        if archived and not in_depts:
            continue
        people_rows.append({"handle": h, "name": p["name"], "status": p["status"], "addresses": roots,
                            "machines": mrows,
                            "departments": [{"path": k, "seat": v} for k, v in sorted(in_depts.items())]})
    # the people-by-department matrix: one row a person, one cell per department
    paths = [d["path"] for d in depts]
    matrix = [{"handle": r["handle"], "name": r["name"],
               "cells": {x["path"]: x["seat"] for x in r["departments"] if x["path"] in paths}} for r in people_rows
              if any(x["path"] in paths for x in r["departments"])]
    out = {"archived": archived, "directory": {"available": directory is not None, "why": unavailable,
                                                 "truncated": bool((directory or {}).get("truncated"))},
           "address": address, "departments": depts, "people": people_rows, "matrix": matrix,
           "checking": checking[0]}
    out["may_connect"] = _may_connect(depts, people, machines, address, members, namespaces)
    return out


def _key(address: Any) -> str:
    return dm.address_key(address) if dm.is_key_address(address) else str(address)


def _machine_row(r: dict, m: Optional[dict], department: str, kind: Callable[[Any], str]) -> dict:
    addrs = dm.machine_address_entries(r)
    seated = []
    for a in addrs:
        addr = a.get("address")
        seat = None
        if m is not None and isinstance(addr, str):
            seat = ("actant" if any(dm.same_address(addr, x) for x in m["actants"]) else
                    "listener" if any(dm.same_address(addr, x) for x in m["listeners"]) else None)
        seated.append({"address": addr, "status": a.get("status"), "seat": seat, "kind": kind(addr)})
    return {"machine": r.get("machine"), "status": r.get("status"), "kind": dm.kind_of(r),
            "owner": {"department": department}, "addresses": seated,
            # a namespace actant governs everything below it, so a department machine is never one (O18)
            "flag": ("a department machine is an actant of the department's channel; the plan keeps it to books "
                     "and a listener seat") if any(s["seat"] == "actant" for s in seated) else None}


def _may_connect(depts: list, people: dict, machines: list, address: Optional[str], members: dict,
                 namespaces: list) -> Optional[dict]:
    """`{handle, machines: [{department, machine, allowed, mode, address, reason}]}` for the person the room acts as,
    by the archivist's own pure rule; None when there is no directory or the acting address is no one's."""
    if not address or not people:
        return None
    me = next((h for h, p in people.items() if any(dm.same_address(address, a["address"]) for a in p["addresses"])),
              None)
    if me is None:
        for r in machines:
            o = dm.owner_of(r)
            if o and o[0] == "person" and any(dm.same_address(address, a) for a in dm.machine_addresses_of(r)):
                me = next((h for h, p in people.items()
                           if any(dm.same_address(x["address"], o[1]) for x in p["addresses"])), None)
                break
    if me is None:
        return None
    mine = dept.person_addresses_for(people[me]["addresses"], machines)
    chan = {n["path"]: n.get("channel") for n in namespaces}
    out = []
    for d in depts:
        m = members.get(chan.get(d["path"]))
        for r in machines:
            o = dm.owner_of(r)
            if not o or o[0] != "department" or o[1] != d["path"]:
                continue
            if m is None:
                dec = {"allowed": False, "mode": None, "address": None,
                       "reason": "the department's seats could not be read: refusing rather than guessing"}
            else:
                dec = dept.connect_decision(r, mine, m["actants"], m["listeners"], person_status=people[me]["status"])
            out.append({"department": d["path"], "machine": r.get("machine"), **dec})
    return {"handle": me, "machines": out}


# ---- the service ----------------------------------------------------------------------------------------------------

class DepartmentService:
    """`namespaces` is NamespaceService; `directory(archive)` returns the `read_directory` dict or raises
    DirectoryUnavailable; `reader(archive)` is BookService.namespace_reader; `address_kinds(archive, addresses)` is an
    optional address-kind source (readingroom/address_kinds.py) — none means every address reads "cannot tell"."""

    def __init__(self, namespaces: Any, directory: Callable[[str], dict], reader: Callable[[str], tuple],
                 address_kinds: Optional[Callable[[str, list], dict]] = None) -> None:
        self._ns, self._dir, self._reader = namespaces, directory, reader
        self._kinds = address_kinds

    def _members(self, archive: str, channels: list) -> tuple:
        reader, why = self._reader(archive)
        if reader is None:
            return {}, why or "the chain cannot be read here"
        out: dict = {}
        try:
            for ch in channels:
                try:
                    out[ch] = {"actants": set(reader.channel_actants(ch)), "listeners": set(reader.channel_listeners(ch))}
                except Exception:  # noqa: BLE001 — one department unreadable never empties the chart
                    continue
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        return out, None

    def view(self, archive: str, archived: bool = False) -> dict:
        snap = self._ns.snapshot(archive)
        rows = snap["namespaces"]
        channels = sorted({n["channel"] for n in rows if isinstance(n.get("channel"), int)})
        members, why = self._members(archive, channels)
        directory, unavailable = None, None
        try:
            directory = self._dir(archive)
        except DirectoryUnavailable as exc:
            unavailable = str(exc)
        except Exception as exc:  # noqa: BLE001 — a read that cannot be made is a reason
            unavailable = f"{type(exc).__name__}: {exc}"
        kinds = None
        if self._kinds is not None:
            seen = {a for m in members.values() for a in (set(m["actants"]) | set(m["listeners"]))}
            for r in (directory or {}).get("machines") or []:
                seen |= {a.get("address") for a in dm.machine_address_entries(r)}
            for p in ((directory or {}).get("people") or {}).values():
                seen |= {a["address"] for a in p["addresses"]}
            kinds = lookup(self._kinds, archive, sorted(a for a in seen if isinstance(a, str)))
        out = build_view(rows, members, directory, address=snap.get("address"), unavailable=unavailable,
                         archived=archived, kinds=kinds)
        out.update({"archive": archive, "source": snap["source"], "note": snap.get("note") or why})
        if why:
            out["seats_note"] = why
        return out
