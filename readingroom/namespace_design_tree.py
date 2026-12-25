"""The pure half of the namespace designer: a snapshot of the live tree, the contract's ops laid over it, what each folder
allows, and who gains or loses access. No I/O, no chain, no clock, nothing signed (`readingroom.namespace_design`
does those).

A SNAPSHOT is what the room could read when the design started (or was refreshed):
    {base, source: chain|records, me, role, cannot_see: [sentence], seen: <digest>, nodes: [node]}
    node: {ref, kind: namespace|book, channel, parent: <ref>|None, path, name, sealed, archived, reserved,
           requestable, children: <the chain's count>|None, unseen: <children the room cannot see>|None,
           seats: [{address, tier}]|None, uuid?, purpose?, label?}
    a book's `name` is its own name, None when no record tells it; its `label` is what this room calls it
    above: [{label, seats, sealed}]|None, the folders over the base, nearest first; None when they could not be read
`ref` is `ch<N>`; a namespace whose channel no record tells is its path; the archive itself is `/`.

A DESIGN IS ITS OPS, exactly the contract's (`namespace_contract`). The tree a page shows is always the snapshot with the
ops laid over it (`project`), so there is no second copy to disagree. `problems` is the one place the rules live: an
edit is refused when it brings a problem the draft did not have, and a draft with a problem cannot be previewed.

NEVER CALLS A FOLDER EMPTY ON A GUESS. The chain counts a namespace's children; the room sees only the books it holds a
key for. `unseen` is the difference, None when the count was not read. A folder is known to be empty only at 0.
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from . import namespace_contract as contract
from .namespace_contract import book_name_refusal, folder_path_refusal

ROOT = "/"
#: The contract's step order: the order ops are listed in, and sent in.
ORDER = {"make_namespace": 0, "make_book": 1, "move_book": 2, "move_namespace": 3, "seat": 4, "retire_namespace": 5}
#: Books and folders in one move with contents, the moved folder counted: the toolbox's own limit.
MOVE_MAX = 100
ROLES = ("custodian", "actant_above", "actant", "listener", "none", "unknown")
#: Why the chain counts something the tree does not draw. The room cannot tell which of the two it is.
UNDRAWN = "you cannot see here (you hold no key for them, or no record has named them to you)"
UNSEEN_NOTE = ("the room cannot tell whether this folder is empty, because it sees only the books you hold a key for and the "
               "folders a record named to you. "
               "The toolbox reads the chain and refuses to retire it if anything is inside")


def under(path: str, top: str) -> bool:
    return top == ROOT or path == top or path.startswith(top + "/")


def join(parent: str, name: str) -> str:
    return (parent.rstrip("/") + "/" + name)


def split(path: str) -> tuple:
    head, _, name = path.rpartition("/")
    return head or ROOT, name


def label_of(n: dict) -> str:
    if n["kind"] == "book":
        return f"{n.get('name') or n.get('label') or 'a book'}" + (f" (ch{n['channel']})" if n.get("channel") else "")
    return n.get("path") or n["ref"]


def name_in(label: Any) -> Optional[str]:
    """A book's own name, from a label like `code book · /team/code`. None for any other label: in `data book · films`,
    films is a project's id, and a label somebody typed is not the name the archive has for the book."""
    tail = str(label or "").rpartition(" · ")[2]
    return (tail.rpartition("/")[2] or None) if tail.startswith("/") else None


def place_of(p: dict, n: dict) -> str:
    """The same place in a sentence: a folder's path, or the book and the folder it is in."""
    if n["kind"] != "book":
        return label_of(n)
    up = p["nodes"].get(n["parent"])
    return f"the book {label_of(n)}" + (f" in {label_of(up)}" if up and up["ref"] != ROOT else "")


# ------------------------------------------------------------------------------------------------ projection

def project(snap: dict, ops: list) -> dict:
    """The tree with the ops laid over it: `{nodes: {ref: node}, by_path, unresolved: {op id: why}}`. An op that does
    not fit the snapshot is left out and said in `unresolved`."""
    nodes: dict = {}
    for n in snap["nodes"]:
        nodes[n["ref"]] = dict(n, state="same", was=n["parent"], removed=False, op=None, drafted=[], along=None,
                               live_path=n.get("path"))
    # what a `path` in an op may name: the live tree as it is before the design, and what the design makes
    by_path = {n["path"]: r for r, n in nodes.items() if n["kind"] == "namespace" and n.get("path")}
    live_paths = set(by_path)
    by_channel = {n["channel"]: r for r, n in nodes.items() if n.get("channel")}
    unresolved: dict = {}

    for op in sorted((o for o in ops if o["op"] == "make_namespace"), key=lambda o: o["path"].count("/")):
        parent, name = split(op["path"])
        if parent not in by_path:
            unresolved[op["id"]] = f"the folder {parent} it goes in is not in this tree"
            continue
        if op["path"] in by_path:
            what = "already exists in the archive" if op["path"] in live_paths else "is made twice in this design"
            unresolved[op["id"]] = f"{op['path']} {what}"
            continue
        ref = "new:" + op["id"]
        nodes[ref] = {"ref": ref, "kind": "namespace", "channel": None, "parent": by_path[parent], "path": op["path"],
                      "name": name, "display": op.get("display"), "sealed": bool(op.get("sealed")), "archived": False,
                      "reserved": False, "requestable": True, "children": 0, "unseen": 0, "seats": [],
                      "state": "new", "was": None, "removed": False, "op": op["id"], "drafted": []}
        by_path[op["path"]] = ref
    made: dict = {}
    for op in ops:
        if op["op"] != "make_book":
            continue
        if op["namespace"] not in by_path:
            unresolved[op["id"]] = f"the folder {op['namespace']} it goes in is not in this tree"
            continue
        ref = "new:" + op["id"]
        nodes[ref] = {"ref": ref, "kind": "book", "channel": None, "parent": by_path[op["namespace"]], "path": None,
                      "name": op["name"], "purpose": op["purpose"], "sealed": None, "archived": False,
                      "reserved": False, "requestable": True, "children": None, "unseen": None, "seats": [],
                      "state": "new", "was": None, "removed": False, "op": op["id"], "drafted": []}
        made[(op["namespace"], op["name"])] = ref
    for op in ops:
        kind = {"move_book": "book", "move_namespace": "namespace"}.get(op["op"])
        if kind is None:
            continue
        ref = by_channel.get(op["channel"])
        if ref is None or nodes[ref]["kind"] != kind:
            unresolved[op["id"]] = f"ch{op['channel']} is not a {'book' if kind == 'book' else 'folder'} in this tree"
        elif op["to"] not in by_path:
            unresolved[op["id"]] = f"the folder {op['to']} it moves to is not in this tree"
        else:
            nodes[ref].update(parent=by_path[op["to"]], state="moved", op=op["id"])
            if kind == "namespace":
                nodes[ref]["path"] = join(op["to"], nodes[ref]["name"])
    for op in ops:
        if op["op"] != "retire_namespace":
            continue
        ref = by_channel.get(op["channel"])
        if ref is None or nodes[ref]["kind"] != "namespace":
            unresolved[op["id"]] = f"ch{op['channel']} is not a folder in this tree"
        else:
            nodes[ref].update(removed=True, state="removed", op=op["id"])
    # what goes along with a folder that moves: it keeps its place in that folder, and its path changes with it
    for top in [n for n in nodes.values() if n["state"] == "moved" and n["kind"] == "namespace"]:
        for n in inside({"nodes": nodes}, top["ref"]):
            n["along"] = top["ref"]
            if n["kind"] == "namespace":
                n["path"] = join(nodes[n["parent"]]["path"], split(n["live_path"])[1])
    for op in ops:
        if op["op"] != "seat":
            continue
        on = op["on"]
        ref = (by_channel.get(on["channel"]) if "channel" in on else by_path.get(on["path"]) if "path" in on
               else made.get((on["book"]["namespace"], on["book"]["name"])))
        if ref is None:
            unresolved[op["id"]] = "the place it seats someone on is not in this tree"
        else:
            nodes[ref]["drafted"].append({"address": op["address"], "tier": op["tier"], "op": op["id"]})
    return {"nodes": nodes, "by_path": by_path, "live_paths": live_paths, "unresolved": unresolved,
            "above": snap.get("above")}


def children(p: dict, ref: str) -> list:
    return [n for n in p["nodes"].values() if n["parent"] == ref]


def holds(p: dict, ref: str) -> list:
    """What keeps a folder from being removed: everything directly in it that the design does not remove."""
    return [n for n in children(p, ref) if not n["removed"]]


def inside(p: dict, ref: str) -> list:
    """Everything real in a folder, at any depth and parents first, that has no change of its own: what goes along when the
    folder moves. The same before the move is drawn and after."""
    out: list = []
    for n in children(p, ref):
        if n["state"] == "same":
            out += [n, *(inside(p, n["ref"]) if n["kind"] == "namespace" else ())]
    return out


def unseen_in(p: dict, n: dict) -> Optional[int]:
    """How many things in this folder, at any depth, are not drawn. None when the room cannot tell."""
    counts = [x["unseen"] for x in (n, *inside(p, n["ref"])) if x["kind"] == "namespace"]
    return None if None in counts else sum(counts)


def holds_something(p: dict, n: dict) -> bool:
    """Is a real folder known to hold something, so that it moves only with its contents? A folder this design takes out of it
    counts too, unless it leaves empty: the custodian's tools retire a folder, and take a full one away, only after the move."""
    return bool(n["unseen"] or inside(p, n["ref"]) or any(
        x["was"] == n["ref"] and x["kind"] == "namespace" and (x["state"] == "removed" or may_hold(p, x)) for x in p["nodes"].values()))


def may_hold(p: dict, n: dict) -> bool:
    """`holds_something`, or the room cannot tell. Such a folder moves `with_contents`, on the person's word."""
    return n["unseen"] is None or holds_something(p, n)


def live_label(n: dict) -> str:
    """What a thing is called in the archive as it is, before the design."""
    return n.get("live_path") or label_of(n)


def ancestors(nodes: dict, ref: str, key: str = "parent") -> list:
    out, up = [], nodes[ref][key]
    while up is not None and up in nodes and up not in out:
        out.append(up)
        up = nodes[up][key]
    return out


def in_sealed(p: dict, ref: str, key: str = "parent") -> Optional[bool]:
    """Is this place sealed, or beneath a sealed folder? None when the room cannot tell. `key="was"` asks about the
    archive as it is, before the design."""
    unknown = False
    for r in [ref, *ancestors(p["nodes"], ref, key)]:
        n = p["nodes"][r]
        if n["kind"] == "namespace" and r != ROOT:
            if n["sealed"]:
                return True
            unknown = unknown or n["sealed"] is None
    if p["above"] is None:
        return None
    if any(a["sealed"] for a in p["above"]):
        return True
    return None if unknown or any(a["sealed"] is None for a in p["above"]) else False


# ------------------------------------------------------------------------------------------------ the rules

def role_words(role: str, base: str) -> str:
    return {"custodian": "you are the custodian of this archive",
            "actant_above": f"you are an actant of a folder above {base}",
            "actant": f"you are an actant of {base}",
            "listener": f"you are a listener of {base}",
            "none": f"you hold no seat on {base} or above it",
            "unknown": f"the room could not read your seat on {base}"}[role]


def not_with_role(snap: dict, op: str, tier: Optional[str] = None) -> Optional[str]:
    """Why this person's seat does not let them ASK for this op (contract, Authority), or None. The room's check is a
    courtesy; the toolbox checks the chain. A seat the room could not read stops nothing here."""
    role = snap["role"]
    if role == "none":
        return f"you hold no seat on {snap['base']} or above it, so you cannot ask for changes here"
    if role == "listener":
        if op in ("move_book", "move_namespace", "retire_namespace"):
            return f"moving and removing need an actant seat on {snap['base']}; you are a listener there"
        if op == "seat" and tier == "actant":
            return f"a listener may ask only for listener seats; you are a listener of {snap['base']}"
    return None


def not_a_place(snap: dict, n: dict) -> Optional[str]:
    """Why nothing can be put INTO this folder, or None."""
    if n["kind"] != "namespace":
        return "a book holds no folders or books"
    if n["ref"] == ROOT:
        return None
    if n["reserved"]:
        return f"{n['path']} belongs to the archive itself, and a design never touches it"
    if n["archived"]:
        return "this folder is archived"
    if not n["requestable"]:
        return "the room does not know this folder's name, so a request cannot name it"
    if n["removed"]:
        return "this design removes this folder"
    if n["state"] == "moved":
        return "this design moves this folder; put things in it with a second design, after the move"
    if n.get("along"):
        return "this folder goes along with one this design moves; put things in it with a second design, after the move"
    return None


#: The person's rule of 2026-12-23, which the custodian's plan enforces. A NEW book may be made in a sealed folder.
SEALED_MOVE = "a design moves no book into or out of a sealed folder"


SEALED_FULL = "a folder with something in it never moves into or out of a sealed folder, or with one inside it"


def not_into(p: dict, n: dict, to: dict) -> Optional[str]:
    """Why this book or folder cannot move into that folder, or None. An empty folder may move into a sealed one."""
    if n["state"] != "new" and in_sealed(p, to["ref"]):
        if n["kind"] == "book":
            return f"{label_of(to)} is sealed, or in a sealed folder, and {SEALED_MOVE}"
        if holds_something(p, n):
            return f"{label_of(to)} is sealed, or in a sealed folder, and {SEALED_FULL}"
    return None


def not_with_contents(p: dict, n: dict) -> Optional[str]:
    """Why a folder cannot move with what is in it, or None. What the room cannot see is left to the toolbox."""
    along = inside(p, n["ref"])
    folders = [n, *(x for x in along if x["kind"] == "namespace")]
    put = [label_of(x) for f in folders for x in children(p, f["ref"]) if x["state"] in ("new", "moved")]
    if put:
        return (f"this design puts something in it: {', '.join(put)}. Move the folder first, and fill it with a second design, "
                "after the move")
    if not holds_something(p, n):
        return None
    if in_sealed(p, n["ref"], "was"):
        return f"it is sealed, or in a sealed folder, and {SEALED_FULL}"
    sealed = [live_label(x) for x in folders[1:] if x["sealed"]]
    if sealed:
        return f"there is a sealed folder in it ({', '.join(sealed)}), and {SEALED_FULL}"
    old = [live_label(x) for x in along if x["archived"]]
    if old:
        return f"it holds something archived ({', '.join(old)}); ask your custodian to activate that first"
    many = 1 + len(along) + sum(x["unseen"] or 0 for x in folders)
    if many > MOVE_MAX:
        return f"that is {many} books and folders with the folder itself, and one move takes at most {MOVE_MAX}. Move parts of it first"
    return None


def leaves_sealed(p: dict, n: dict) -> Optional[bool]:
    """Would a real book or folder leave a sealed folder if it moved? None when the room cannot tell."""
    return in_sealed(p, n["was"], "was") if n["state"] != "new" and n["was"] in p["nodes"] else False


def cannot_empty(p: dict, ref: str) -> Optional[str]:
    """Why no design can empty this folder: it holds a real book that may not leave a sealed folder."""
    stay = [label_of(x) for x in holds(p, ref) if x["kind"] == "book" and leaves_sealed(p, x)]
    return f"no design can empty this folder, because {SEALED_MOVE}. It holds: {', '.join(stay)}" if stay else None


def not_movable(snap: dict, p: dict, n: dict) -> Optional[str]:
    if n["ref"] in (snap["base_ref"], ROOT):
        return "this is the folder the design starts from"
    if n["state"] == "new":
        return None
    role = not_with_role(snap, "move_book")
    if role:
        return role
    if n["reserved"]:
        return "this belongs to the archive itself, and a design never touches it"
    if not n.get("channel"):
        return "the room does not know its channel, so a request cannot name it"
    if n["archived"]:
        return "this is archived"
    if n["removed"]:
        return "this design removes it"
    if n["kind"] == "book" and leaves_sealed(p, n):
        return f"it is in a sealed folder, and {SEALED_MOVE}"
    if n["kind"] == "namespace":
        if not n["requestable"]:
            return "the room does not know this folder's name"
        return not_with_contents(p, n)
    return None


def not_removable(snap: dict, p: dict, n: dict) -> Optional[str]:
    if n["ref"] in (snap["base_ref"], ROOT):
        return "this is the folder the design starts from"
    if n["kind"] == "book" and n["state"] != "new":
        return "a book is never removed by a design; move it, or ask your custodian to archive it"
    first = f"move these first: {', '.join(label_of(x) for x in holds(p, n['ref']))}" if holds(p, n["ref"]) else None
    if n["state"] == "new":
        return first
    role = not_with_role(snap, "retire_namespace")
    if role:
        return role
    if n["reserved"]:
        return "this belongs to the archive itself, and a design never touches it"
    if not n.get("channel"):
        return "the room does not know its channel, so a request cannot name it"
    if n["archived"]:
        return "this folder is archived already"
    if n["state"] == "moved":
        return "this design moves this folder; undo the move first"
    if cannot_empty(p, n["ref"]):
        return cannot_empty(p, n["ref"])
    if first:                                   # last: said only when moving them out would let it go
        return first
    if n["unseen"]:
        return f"it holds {n['unseen']} more that {UNDRAWN}, so it is not empty"
    return None


def not_seatable(snap: dict, p: dict, n: dict, tier: str) -> Optional[str]:
    if n["ref"] == ROOT:
        return "nobody is seated on the archive itself"
    role = not_with_role(snap, "seat", tier)
    if role:
        return role
    if n["reserved"]:
        return "this belongs to the archive itself, and a design never touches it"
    if n["archived"]:
        return "this is archived"
    if n["removed"]:
        return "this design removes this folder"
    if n["kind"] == "namespace" and n["state"] == "moved":
        return "this design moves this folder; seat people on it with a second design, after the move"
    if n["kind"] == "namespace" and n.get("along"):
        return "this folder goes along with one this design moves; seat people on it with a second design, after the move"
    if n["state"] != "new" and not n.get("channel") and not n["requestable"]:
        return "the room knows neither its channel nor its name"
    if tier == "actant" and n["ref"] == snap["base_ref"] and snap["role"] == "actant":
        return f"an actant seat on {snap['base']} itself needs an actant above it"
    if tier == "listener" and snap["role"] == "listener" and in_sealed(p, n["ref"]):
        return "a listener may not ask for a seat on a sealed folder, or on anything in one"
    return None


def blockers(snap: dict, p: dict, n: dict) -> list:
    """What to move out before this folder can go. Empty when something else stops it, which `can` says."""
    if not (not_removable(snap, p, n) or "").startswith("move these first"):
        return []
    return [{"ref": x["ref"], "label": label_of(x), "kind": x["kind"]} for x in holds(p, n["ref"])]


def can_of(snap: dict, p: dict, n: dict) -> dict:
    """For each thing a person may do to this row: None when they may, else why not."""
    return {"add": not_with_role(snap, "make_namespace") or not_a_place(snap, n),
            "rename": None if n["state"] == "new" else "only a folder or book this design makes can be renamed",
            "move": not_movable(snap, p, n), "remove": not_removable(snap, p, n),
            "seat_listener": not_seatable(snap, p, n, "listener"),
            "seat_actant": not_seatable(snap, p, n, "actant")}


def book_names(n: dict) -> set:
    """What a book may be called in the custodian's ledger: its name, and what this room calls it."""
    return {x for x in (n.get("name"), n.get("label")) if x}


def same_name(p: dict, n: dict, to: dict) -> Optional[str]:
    """Why book `n` cannot be in folder `to` under its name, or None. The custodian's tools look at the archive as it is: a book
    that leaves in this design still has its name there, and so has an archived one."""
    same = [x for x in p["nodes"].values() if n.get("name") and x["kind"] == "book" and x["ref"] != n["ref"] and n["name"] in book_names(x)
            and to["ref"] in (x["parent"], x["was"])]
    if any(x["was"] == to["ref"] for x in same):
        return f"{label_of(to)} already holds a book called {n['name']}"
    return f"{label_of(to)} would hold two books called {n['name']}" if same else None


def problems(snap: dict, ops: list, p: Optional[dict] = None) -> list:
    """Everything that stops this design from being sent: `[{op, why}]`, `op` None for the design as a whole."""
    p = p or project(snap, ops)
    nodes, out = p["nodes"], []

    def add(op: Optional[str], why: Optional[str]) -> None:
        if why:
            out.append({"op": op, "why": why})

    if len(ops) > contract.OPS_MAX:
        add(None, f"a design holds at most {contract.OPS_MAX} changes; this one has {len(ops)}. Send it in two designs")
    paths: dict = {}
    for n in nodes.values():
        if n["kind"] == "namespace" and n.get("path") and not n["removed"]:
            paths.setdefault(n["path"], []).append(n)
    for op in ops:
        oid, kind = op["id"], op["op"]
        if oid in p["unresolved"]:
            add(oid, p["unresolved"][oid])
            continue
        if kind in ("make_namespace", "make_book"):
            n = nodes["new:" + oid]
            add(oid, not_with_role(snap, kind) or not_a_place(snap, nodes[n["parent"]]))
            if kind == "make_namespace":
                add(oid, folder_path_refusal(op["path"]))
                if len(paths.get(op["path"], ())) > 1:
                    add(oid, f"two folders would be called {op['path']}")
            else:
                add(oid, book_name_refusal(op["name"]))
                if n["parent"] == ROOT:
                    add(oid, "a book goes in a folder; a request cannot put one at the top of the archive")
                add(oid, same_name(p, n, nodes[n["parent"]]))
        elif kind in ("move_book", "move_namespace"):
            n = next(x for x in nodes.values() if x.get("channel") == op["channel"])
            before = dict(n, state="same", op=None)
            to = nodes[p["by_path"][op["to"]]]
            if n["ref"] == to["ref"] or n["ref"] in (*ancestors(nodes, to["ref"]), *ancestors(nodes, to["ref"], "was")):
                add(oid, f"{live_label(n)} cannot go inside itself")
                continue
            add(oid, not_movable(snap, p, before) or not_a_place(snap, to) or not_into(p, before, to))
            if n["parent"] == n["was"]:
                add(oid, f"{label_of(n)} is already in {op['to']}")
            if kind == "move_book":
                add(oid, same_name(p, n, to))
            if op["to"] == ROOT:
                add(oid, "a request cannot move something to the top of the archive")
            if kind == "move_namespace":
                if not op.get("with_contents") and holds_something(p, n):
                    add(oid, f"{live_label(n)} holds something now, and this change moves it as an empty folder. Take the change "
                             "back and move the folder again")
                add(oid, contract.depth_refusal(n["path"]) or folder_path_refusal(n["path"]) or next(filter(None, (
                    contract.depth_refusal(x["path"]) for x in inside(p, n["ref"]) if x["kind"] == "namespace")), None))
                if n["path"] in p["live_paths"] and n["path"] != n["live_path"]:
                    # the custodian's tools look at the archive as it is, so a name that comes free in this design is not free yet
                    add(oid, f"there is already a folder {n['path']}")
                elif len(paths.get(n["path"], ())) > 1:
                    add(oid, f"two folders would be called {n['path']}")
        elif kind == "retire_namespace":
            n = next(x for x in nodes.values() if x.get("channel") == op["channel"])
            add(oid, not_removable(snap, p, dict(n, state="same", removed=False)))
        elif kind == "seat":
            n = next(x for x in nodes.values() if any(d["op"] == oid for d in x["drafted"]))
            add(oid, not_seatable(snap, p, n, op["tier"]))
            held = next((s["tier"] for s in n["seats"] or () if s["address"] == op["address"]), None)
            if held == "actant" or held == op["tier"]:
                add(oid, f"{op['address']} is already {held} on {label_of(n)}")
    return out


# ------------------------------------------------------------------------------------------------ renaming and moving

def rewrite(ops: list, old: str, new: str) -> list:
    """Every path at or under `old` becomes the same place under `new`: how a NEW folder is renamed or moved."""
    def go(path: str) -> str:
        return new + path[len(old):] if path == old or path.startswith(old + "/") else path
    out = copy.deepcopy(ops)
    for op in out:
        for f in ("path", "namespace", "to"):
            if f in op:
                op[f] = go(op[f])
        on = op.get("on") or {}
        if "path" in on:
            on["path"] = go(on["path"])
        elif "book" in on:
            on["book"]["namespace"] = go(on["book"]["namespace"])
    return out


def sent_order(snap: dict, ops: list) -> list:
    """The ops as they are sent, in the contract's step order: new folders parents first, removals deepest first. A folder that
    is known to be empty by now moves the plain way, whatever it held when the move was drawn."""
    ops, p = copy.deepcopy(ops), None
    for op in ops:
        if op.get("with_contents"):
            p = p or project(snap, ops)
            n = next((x for x in p["nodes"].values() if x.get("channel") == op["channel"]), None)
            if n is not None and not may_hold(p, n):
                del op["with_contents"]
    depth = {n.get("channel"): (n.get("path") or "").count("/") for n in snap["nodes"] if n["kind"] == "namespace"}
    return sorted(ops, key=lambda o: (ORDER[o["op"]], o["path"].count("/") if "path" in o else
                                                     -depth.get(o["channel"], 0) if o["op"] == "retire_namespace" else 0))


# ------------------------------------------------------------------------------------------------ what changes

def change_rows(snap: dict, ops: list, p: dict) -> list:
    """The ordered list a person reads before sending: `[{op, kind, text}]`."""
    nodes, rows = p["nodes"], []
    for op in sent_order(snap, ops):
        k = op["op"]
        if k == "make_namespace":
            text = f"Make the folder {op['path']}" + (
                f", shown as “{op['display']}”" if op.get("display") else "") + (" (sealed)" if op.get("sealed") else "")
        elif k == "make_book":
            text = f"Make the {op['purpose']} book {op['name']} in {op['namespace']}"
        elif k in ("move_book", "move_namespace"):
            n = next(x for x in snap["nodes"] if x.get("channel") == op["channel"])
            up = next((x for x in snap["nodes"] if x["ref"] == n["parent"]), None)
            full = op.get("with_contents")
            text = (f"Move the {'book' if k == 'move_book' else 'folder'} {label_of(n)}{' with its contents' if full else ''} from "
                    f"{label_of(up) if up else 'the top of the archive'} to {op['to']}")
            text += f": {along_words(p, nodes[n['ref']])}" if full else ""
        elif k == "retire_namespace":
            n = next(x for x in snap["nodes"] if x.get("channel") == op["channel"])
            text = f"Remove the empty folder {label_of(n)} (ch{op['channel']} is retired, never deleted)"
        else:
            n = next(x for x in nodes.values() if any(d["op"] == op["id"] for d in x["drafted"]))
            text = f"Seat {op['address']} as {op['tier']} on {place_of(p, n)}"
        rows.append({"op": op["id"], "kind": k, "text": text})
    return rows


def _count(n: int, one: str) -> str:
    return f"{n} {one}{'' if n == 1 else 's'}"


def along_words(p: dict, n: dict) -> str:
    """What goes along, counted: `2 books and 1 folder go along`."""
    along, more = inside(p, n["ref"]), unseen_in(p, n)
    books = sum(1 for x in along if x["kind"] == "book")
    parts = [_count(books, "book") if books else "", _count(len(along) - books, "folder") if len(along) > books else "",
             f"{more} more that you cannot see here" if more else ""]
    parts = [x for x in parts if x]
    if not parts:
        return "nothing else in it goes along" if more == 0 else "whatever is in it goes along"
    said = " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)
    one = len(along) + (more or 0) == 1
    return f"{said} {'goes' if one else 'go'} along" + ("; it may hold more than you see" if more is None else "")


def move_checks(p: dict, n: dict) -> list:
    """What the room could not check of a move with contents, and only the custodian's tools can."""
    out, more, to = [], unseen_in(p, n), p["nodes"][n["parent"]]
    folders = [x for x in inside(p, n["ref"]) if x["kind"] == "namespace"]
    if more is None:
        out.append(f"{live_label(n)}: the room cannot tell whether it holds more than is drawn. Whatever is in it goes along, and "
                   "your custodian sees all of it before approving. A sealed folder or something archived in it stops the move.")
        if any(in_sealed(p, *at) for at in ((n["ref"], "was"), (to["ref"],))):
            out.append(f"{live_label(n)}: a sealed folder is part of this move, so if {live_label(n)} holds anything, the custodian "
                       "will refuse this design.")
    elif more:
        out.append(f"{live_label(n)}: it holds {more} more that you cannot see here. Your custodian sees all of it before "
                   "approving. A sealed folder or something archived in it stops the move.")
    if more != 0:
        out.append(f"{live_label(n)}: one move takes at most {MOVE_MAX} books and folders, and no folder may be deeper than "
                   f"{contract.levels_max()} levels. Counting what you cannot see, this move may be over that, and then the custodian "
                   "will refuse this design.")
    if None in (in_sealed(p, n["ref"], "was"), in_sealed(p, to["ref"]), *(x["sealed"] for x in folders)):
        out.append(f"{live_label(n)}: the room cannot tell whether a sealed folder is part of this move. If one is, the custodian "
                   "cannot approve this design.")
    if to["state"] != "new" and to["unseen"] != 0:
        out.append(f"{label_of(to)}: the room cannot see everything in it. If it already holds a folder called "
                   f"{split(n['path'])[1]}, the custodian cannot approve this design.")
    return out


def moving(p: dict, n: dict) -> dict:
    """What moving a folder with its contents does, for the person to confirm. Only what the room has read is said as a fact."""
    along, old, new = inside(p, n["ref"]), n["live_path"], n["path"]
    folders = [n, *(x for x in along if x["kind"] == "namespace")]
    words, many = along_words(p, n), len(folders) > 1
    text = [words[0].upper() + words[1:] + ".",
            f"The folder is made new at {new}, and the old one at {old} is retired."
            + (" The folders in it are made new too." if many else ""),
            "Links by path stop working and need the new path. Links to a book by its channel number keep working. "
            f"{'The folders get new channel numbers' if many else 'The folder itself gets a new channel number'}.",
            f"Records in the old folder{'s’ own books' if many else '’s own book'} stay there. They are not copied.",
            f"{'Each new folder’s own book' if many else 'The new folder’s own book'} has a new key, and nobody gets it by itself. "
            "People ask for it after the move.",
            "Seats with an end date and open invitations are not carried over. They must be given again.",
            "This room cannot read end dates, open invitations, or how many records stay behind. Your custodian sees them before "
            "approving."]
    return {"node": n["ref"], "to": n["parent"], "old_path": old, "new_path": new, "text": text,
            "books": sum(1 for x in along if x["kind"] == "book"), "folders": len(folders) - 1, "unseen": unseen_in(p, n),
            "items": [{"kind": x["kind"], "label": live_label(x)} for x in along],
            "paths": [{"old": x["live_path"], "new": x["path"]} for x in folders]}


def moves(p: dict, ops: list) -> list:
    """`moving` for each such move in ops as they are sent."""
    return [moving(p, next(x for x in p["nodes"].values() if x.get("channel") == op["channel"]))
            for op in ops if op.get("with_contents")]


def _set(nodes: dict, ref: str, tier: str, drafted: bool) -> Optional[set]:
    n = nodes[ref]
    if n["seats"] is None:
        return None
    out = {s["address"] for s in n["seats"] if s["tier"] == tier}
    if drafted:
        out |= {d["address"] for d in n["drafted"] if d["tier"] == tier}
    return out


RANK = {None: 0, "read": 1, "write": 2, "govern": 3}


def _power(p: dict, ref: str, after: bool) -> dict:
    """What each person can do here, before or after the design: `{can: {address: govern|write|read}, unknown: [why],
    maybe: {address}, anyone: rank}`; `maybe` may also read here, and anyone at all may hold up to `anyone`, for all the
    room could read.
    An actant of a folder governs everything under it; a listener reads down to the first sealed folder; and the seats on
    the place itself stay with it when it moves."""
    nodes, n = p["nodes"], p["nodes"][ref]
    govern, write, read, unknown = set(), set(), set(), []
    maybe, anyone = set(), 0
    own = [*(n["seats"] or ()), *n["drafted"]]
    if n["seats"] is None:
        unknown.append(f"the seats on {label_of(n)} could not be read")
        anyone = RANK["govern" if n["kind"] == "namespace" else "write"]
    (govern if n["kind"] == "namespace" else write).update(s["address"] for s in own if s["tier"] == "actant")
    read.update(s["address"] for s in own if s["tier"] == "listener")
    name = label_of if after else live_label
    over = [(name(nodes[up]), _set(nodes, up, "actant", after), _set(nodes, up, "listener", after), nodes[up]["sealed"])
            for up in ancestors(nodes, ref, "parent" if after else "was") if up != ROOT]
    if p["above"] is None:
        unknown.append("the folders above this design could not be read")
        anyone = RANK["govern"]
    for a in p["above"] or ():
        tiers = [None if a["seats"] is None else {s["address"] for s in a["seats"] if s["tier"] == t} for t in ("actant", "listener")]
        over.append((a["label"], *tiers, a["sealed"]))
    sealed: Optional[bool] = n["sealed"] if n["kind"] == "namespace" else False
    unsure = label_of(n)
    for label, actants, listeners, is_sealed in over:
        if actants is None or listeners is None:
            unknown.append(f"the seats on {label} could not be read")
            anyone = RANK["govern"]
        else:
            govern |= actants
            if sealed is False:
                read |= listeners
            elif sealed is None and listeners:
                maybe |= listeners
                unknown.append(f"whether {unsure} is sealed could not be read, and that decides who above it can read this")
        if sealed is False and is_sealed is None:
            sealed, unsure = None, label
        elif is_sealed:
            sealed = True
    can = {a: "read" for a in read} | {a: "write" for a in write} | {a: "govern" for a in govern}
    return {"can": can, "unknown": unknown, "maybe": maybe, "anyone": anyone}


def _most(power: dict, who: str) -> int:
    """The most `who` may be able to do, counting what could not be read."""
    return max(RANK[power["can"].get(who)], power["anyone"], RANK["read"] if who in power["maybe"] else 0)


def _seat_inside(p: dict, n: dict, who: str) -> str:
    """What someone who loses a folder may keep of it: a seat on something in it goes along."""
    seats = [x["seats"] for x in inside(p, n["ref"])] if n["kind"] == "namespace" else []
    if any(s["address"] == who for held in seats for s in held or ()):
        return "; they keep the seats they hold on things in it"
    return "; a seat they may hold on something in it goes along" if None in seats else ""


def access(p: dict, only: Optional[str] = None) -> dict:
    """Who gains and who loses access: `{gains, loses: [{address, what, on, why}], unknown: [sentence]}`. A direct seat
    counts from the ops; a moved book or folder counts everyone whose power over it comes from a folder above. `only` asks
    about one node."""
    gains, loses, unknown = [], [], []
    words = {"govern": "can write to and seat people on", "write": "can write to", "read": "can read"}
    for n in p["nodes"].values() if only is None else [p["nodes"][only]]:
        for d in n["drafted"]:
            what = "can read" if d["tier"] == "listener" else words["govern"] if n["kind"] == "namespace" else "can write to"
            gains.append({"node": n, "address": d["address"], "what": what, "on": label_of(n), "why": f"seated as {d['tier']}"})
        if n["state"] == "moved":
            old, new = _power(p, n["ref"], False), _power(p, n["ref"], True)
            for why in dict.fromkeys(old["unknown"] + new["unknown"]):
                unknown.append(f"moving {label_of(n)} may change access: {why}")
            for who in sorted(set(old["can"]) | set(new["can"])):
                was, now = old["can"].get(who), new["can"].get(who)
                if RANK[now] == RANK[was]:
                    continue
                more = RANK[now] > RANK[was]
                if RANK[now] <= _most(old, who) if more else _most(new, who) >= RANK[was]:
                    unknown.append(f"moving {label_of(n)}: {who} may {'gain' if more else 'lose'} access to it; the room "
                                   "cannot tell")
                elif more:
                    gains.append({"node": n, "address": who, "what": words[now], "on": label_of(n),
                                  "why": "it moves under a folder they hold a seat on"})
                else:
                    still = {None: "", "read": "; they can still read it", "write": "; they can still write to it"}[now]
                    loses.append({"node": n, "address": who, "what": words[was], "on": label_of(n),
                                  "why": "it moves out from under the folder they hold a seat on" + still + _seat_inside(p, n, who)})
        if n["state"] == "removed":
            if n["seats"] is None:
                unknown.append(f"removing {label_of(n)} ends the seats on it, which could not be read")
            for s in n["seats"] or ():
                loses.append({"node": n, "address": s["address"], "what": "their seat", "on": label_of(n), "why": "the folder is retired"})
    for x in (*gains, *loses):                  # the sentence a sheet shows: "can read /team and everything in it"
        n = x.pop("node")
        x["text"] = (f"{x['what']} on {label_of(n)}" if n["state"] == "removed" else
                     f"{x['what']} {place_of(p, n)}" + (" and everything in it" if n["kind"] == "namespace" else ""))
    for x in loses:
        x["text"] = x["text"].replace("can ", "can no longer ", 1) if x["what"].startswith("can ") else f"loses {x['text']}"
    return {"gains": gains, "loses": loses, "unknown": unknown}


def cautions(snap: dict, p: dict, ops: list = ()) -> list:
    """What the person should know that stops nothing: what the room could not check, and leaves to the toolbox. `ops` as they
    are sent: which folders move with their contents."""
    out, full = [], {f"ch{op['channel']}" for op in ops if op.get("with_contents")}
    if snap["role"] == "unknown":
        out.append(f"The room could not read your seat on {snap['base']}, so it cannot tell whether you may ask for all of "
                   "this. The toolbox checks it against the chain.")
    for n in p["nodes"].values():
        if n["state"] == "removed" and n["unseen"] is None:
            out.append(f"{label_of(n)}: {UNSEEN_NOTE}.")
        if n["ref"] in full:
            out += move_checks(p, n)
        elif n["state"] == "moved" and n["kind"] == "namespace" and n["unseen"] is None:
            out.append(f"{label_of(n)}: the room cannot tell whether this folder is empty, and only an empty one can move. "
                       "The toolbox reads the chain and refuses if anything is inside.")
        if n["state"] == "moved" and n["was"] in p["nodes"]:
            if n["kind"] == "book" and None in (in_sealed(p, n["parent"]), leaves_sealed(p, n)):
                out.append(f"{label_of(n)}: the room cannot tell whether it moves into or out of a sealed folder. If it does, "
                           "the custodian cannot approve this design.")
        # the custodian takes an old entry off the list of the folder it leaves, but never off a sealed one's. The list of a
        # folder this design removes is left alone
        if (n["state"] in ("moved", "removed") and n["kind"] == "namespace" and leaves_sealed(p, n) is not False
                and not p["nodes"][n["was"]]["removed"] and n["ref"] not in full):
            out.append(f"{label_of(n)}: it is, or may be, in a sealed folder. If the list of the folder it leaves has an entry "
                       "for it, the custodian cannot approve this design.")
        if snap["role"] == "listener" and n["drafted"] and in_sealed(p, n["ref"]) is None:
            out.append(f"{label_of(n)}: the room cannot tell whether it is sealed, and a listener may not ask for a seat "
                       "on a sealed folder.")
    return out


def view_nodes(snap: dict, p: dict, kind_of: Any = None) -> list:
    """The rows a page draws, parents before children, folders before books: each with `can`, its seats (live and
    drafted), and what is known about whether it is empty."""
    out: list = []

    def visit(ref: str, depth: int) -> None:
        n = p["nodes"][ref]
        kids = children(p, ref)
        row = {k: n.get(k) for k in ("ref", "kind", "channel", "parent", "path", "name", "display", "purpose", "sealed",
                                     "archived", "state", "removed", "op", "unseen")}
        row["book_label"] = n.get("label")
        row["in_sealed"] = in_sealed(p, ref) if n["kind"] == "namespace" else None
        row.update(depth=depth, label=label_of(n), holds=len(holds(p, ref)), can=can_of(snap, p, n),
                   blockers=blockers(snap, p, n),
                   empty=("no" if holds(p, ref) or n["unseen"] else "unknown" if n["unseen"] is None else "yes")
                   if n["kind"] == "namespace" else None, along=n.get("along"),
                   full=n["kind"] == "namespace" and n["state"] != "new" and holds_something(p, n),
                   seats=None if n["seats"] is None else [dict(s) for s in n["seats"]],
                   drafted=[dict(d, kind=kind_of(d["address"]) if kind_of else None) for d in n["drafted"]])
        if n["state"] == "moved" and n["was"] in p["nodes"]:
            row["from"] = live_label(p["nodes"][n["was"]])
        out.append(row)
        for k in sorted(kids, key=lambda x: (x["kind"] == "book", str(x["name"] or x.get("label") or "").lower(), x["ref"])):
            visit(k["ref"], depth + 1)

    visit(snap["base_ref"], 0)
    return out
