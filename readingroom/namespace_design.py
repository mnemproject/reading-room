"""The namespace designer's drafts: a whole tree drawn on this machine, then sent as ONE `design_namespaces` request.

A DRAFT SIGNS NOTHING AND SENDS NOTHING. It is one file, `<this identity's folder>/namespace-designs/<id>.json`: the
snapshot of the live tree it started from, the contract's ops, the undo history and a REVISION. The person and their
chat edit the same draft at once, so every edit names the revision it was made against and an old one is refused
(`DesignStale`, with the draft as it is now). The other identities of an archive never see it.

SEND IS ONE CONFIRM OF ONE PREVIEW. `preview` checks every rule, reads the live tree again and returns the ordered
changes, who gains and loses access, and the digest. `send` files only that revision with that digest, once, through the
room's ordinary request path (`BookService.file_request`), which signs with the person's key. The draft is marked
`sending` on disk BEFORE the filing: a room that dies in between comes back as `unsure`, never as "send it again".

WHAT THE ROOM CHECKS IS A COURTESY. The toolbox checks every op against the chain when the custodian approves, and again
at each step. So a thing the room cannot tell (a seat, a sealed flag, whether a folder is empty, what an address is)
is said as a caution, never as an answer.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import namespace_contract as contract
from . import namespace_design_tree as T
from .address_kinds import cannot_tell, lane_labels, lookup, summary
from .namespaces import requestable
from .seats import check_address
from .session import JoinError

FOLDER = "namespace-designs"
HISTORY_MAX = 200
SETTLE_AFTER = 120      # seconds before "it is not in the request book" is believed
_ID = re.compile(r"[0-9a-f]{12}")
PRESETS = {"coder": "Coder: writes to one code book, reads the folder it is in", "reader": "Reader: reads a folder and everything in it",
           "admin": "Folder admin: writes to a folder and everything in it, and seats people there"}
ALONE = ("undo", "redo", "refresh")
KIND_REFUSED = {"agent": "an agent is never an actant of a folder; make it a listener here, or an actant of the books it works in",
                "department_machine": "a department machine is never an actant of a folder; make it a listener here, or an "
                                      "actant of the books it works in"}


class DesignError(JoinError):
    """An edit or a send the designer refuses (an API 400). `blockers` names what must move first; `moving` is what a
    move with contents does, when that is all that is missing: the person's word."""

    def __init__(self, message: str, *, blockers: Optional[list] = None, problems: Optional[list] = None,
                 moving: Optional[dict] = None) -> None:
        super().__init__(message)
        self.blockers, self.problems, self.moving = blockers, problems, moving


class DesignNotFound(DesignError):
    """No such draft for this identity (404)."""


class DesignStale(DesignError):
    """The draft, or the archive, is not what the caller last saw (409). Nothing was changed or filed."""

    def __init__(self, message: str, *, current: Optional[dict] = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.current = current


def _text(v: str, what: str) -> None:
    """Text that is not whole characters (half a surrogate pair) could be saved and never shown again: refused here."""
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        raise DesignError(f"{what} has a broken character in it") from None


def _shown(v: Any, what: str, most: int, note: bool = False) -> str:
    """Text the custodian will read, as the contract takes it: pasted tabs become spaces, and line ends become newlines in
    a note and spaces elsewhere. Done here, before anything is digested; what is left that cannot be shown is refused."""
    if not isinstance(v, str):
        raise DesignError(f"{what} is text of at most {most} characters")
    v = v.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    v = (v if note else v.replace("\n", " ")).strip()
    why = contract.text_refusal(v, what, most=most, note=note) if v else None
    if why:
        raise DesignError(why)
    return v


def _age(at: Any) -> float:
    """Seconds since `at`; 0 when it cannot be read, so nothing is concluded from it."""
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class NamespaceDesignService:
    """`namespaces` is the NamespaceService, `books` the BookService. `reader(archive)` is `BookService.namespace_reader`,
    `address_kinds` the room's source of what an address is, `custodian(archive)` the custodian's address when the room
    knows it. All injected, so the logic runs against the archivist's chain double."""

    def __init__(self, namespaces: Any, books: Any, *, reader: Optional[Callable[[str], tuple]] = None,
                 address_kinds: Optional[Callable[[str, list], dict]] = None,
                 custodian: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self.namespaces, self.books, self.join = namespaces, books, books.join
        self._reader, self._kinds, self._custodian = reader, address_kinds, custodian
        self._locks: dict = {}
        self._guard = threading.Lock()
        self._sending: set = set()          # drafts THIS process is filing now: a `sending` one not here was cut short

    # -- files ---------------------------------------------------------------------------------------------
    def _dir(self, archive: str) -> str:
        return os.path.join(self.join.workspace(archive), FOLDER)

    def _path(self, archive: str, did: str) -> str:
        if not isinstance(did, str) or not _ID.fullmatch(did):
            raise DesignNotFound(f"no design {did!r} here")
        return os.path.join(self._dir(archive), did + ".json")

    def lock(self, archive: str, did: str) -> threading.RLock:
        path = self._path(archive, did)
        with self._guard:
            return self._locks.setdefault(path, threading.RLock())

    def load(self, archive: str, did: str) -> dict:
        path = self._path(archive, did)
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            raise DesignNotFound(f"no design {did!r} for the identity acting on {archive}") from None
        except ValueError as e:
            raise DesignError(f"the design file {path} is damaged: {e}") from e
        except (OSError, RecursionError) as e:
            raise DesignError(f"the design file {path} could not be read: {e}") from e
        if not self._whole(d, did):
            raise DesignError(f"the design file {path} is damaged or from another version")
        if d["status"] == "sending" and path not in self._sending:
            d["status"] = "unsure"
        return d

    @staticmethod
    def _whole(d: Any, did: str) -> bool:
        kinds = {"status": str, "revision": int, "next": int, "design": dict, "snapshot": dict, "ops": list, "undo": list,
                 "redo": list, "created_at": str, "updated_at": str}
        return (isinstance(d, dict) and d.get("id") == did and all(isinstance(d.get(k), t) for k, t in kinds.items())
                and isinstance(d["design"].get("title"), str) and isinstance(d["snapshot"].get("base"), str)
                and isinstance(d["snapshot"].get("nodes"), list) and "above" in d["snapshot"]
                and (d["status"] != "sent" or isinstance(d.get("sent"), dict)))

    def save(self, archive: str, d: dict) -> None:
        from content.keyring import atomic_write_text
        os.makedirs(self._dir(archive), mode=0o700, exist_ok=True)
        d["updated_at"] = _now()
        atomic_write_text(self._path(archive, d["id"]), json.dumps(d, indent=1), mode=0o600)

    # -- the live tree -------------------------------------------------------------------------------------
    def _chain_facts(self, archive: str, channels: list) -> dict:
        """`{channel: (sealed | None, children | None)}`, as far as the chain can be read here."""
        out = {c: (None, None) for c in channels}
        if self._reader is None or not channels:
            return out
        reader, _why = self._reader(archive)
        if reader is None:
            return out
        try:
            for c in channels:
                got = []
                for ask, cast in ((reader.is_sealed, bool), (reader.namespace_child_count, int)):
                    try:
                        got.append(cast(ask(c)))
                    except Exception:  # noqa: BLE001 — not read is "cannot tell", never "not sealed" or "empty"
                        got.append(None)
                out[c] = tuple(got)
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 — a half-dead socket may refuse to close
                    pass
        return out

    def _role(self, archive: str, src: dict, base: str) -> str:
        """The person's standing on `base`, from the chain's seats: one of `T.ROLES`."""
        me = src.get("address")
        custodian = None
        if self._custodian is not None:
            try:
                custodian = self._custodian(archive)
            except Exception:  # noqa: BLE001 — not known
                custodian = None
        if me and custodian and me == custodian:
            return "custodian"
        if base == T.ROOT:
            return "none" if custodian and me else "unknown"
        n = next((x for x in src["namespaces"] if x["path"] == base), None)
        if n is None or not me or src["source"] != "chain":
            return "unknown"
        gone = {x["channel"] for x in src["namespaces"] if x["archived"]}
        members = src["members"]
        above = [members.get(g) for g in n["governors"] if g not in gone]
        if any(m and me in m["actants"] for m in above):
            return "actant_above"
        if n["seat"] == "actant":
            return "actant"
        if not n.get("above_known", True):
            return "unknown"                    # what is above it was not read, so an actant seat there may be missed
        if n["seat"]:
            return n["seat"]
        return "none" if n["seat_known"] and all(m is not None for m in above) else "unknown"

    def snapshot(self, archive: str, base: str, *, fresh: bool = False) -> dict:
        if fresh:
            self.namespaces.forget(archive)
        src = self.namespaces.design_source(archive)
        spaces = [n for n in src["namespaces"] if T.under(n["path"], base)]
        if base != T.ROOT and base not in {n["path"] for n in spaces}:
            raise DesignError(f"there is no folder {base} in {archive} that this room can see")
        root = next((n for n in spaces if n["path"] == base), None)
        over = list(root["governors"]) if root else []
        facts = self._chain_facts(archive, [*(n["channel"] for n in spaces if n["channel"]), *over])
        above: Optional[list] = [] if root is None else None
        if root is not None and root["chain"] and src["source"] == "chain":
            names = {n["channel"]: n["path"] for n in src["namespaces"]}
            above = []
            for c in over:
                m = src["members"].get(c)
                above.append({"label": names.get(c) or f"ch{c}", "sealed": facts[c][0], "seats": None if m is None else [
                    *({"address": a, "tier": "actant"} for a in sorted(m["actants"])),
                    *({"address": a, "tier": "listener"} for a in sorted(m["listeners"] - m["actants"]))]})
        refs = {n["path"]: f"ch{n['channel']}" if n["channel"] else n["path"] for n in spaces}
        nodes: list = []
        if base == T.ROOT:
            nodes.append({"ref": T.ROOT, "kind": "namespace", "channel": None, "parent": None, "path": T.ROOT,
                          "name": archive, "sealed": None, "archived": False, "reserved": False, "requestable": True,
                          "children": None, "unseen": None, "seats": None})
        books = [b for b in src["books"] if (b["in"] in refs) or (base == T.ROOT and b["in"] is None)]
        placed: dict = {}
        loose = {T.split(x["path"])[0] if "path" in x else x["in"] for x in (*spaces, *books) if not x["chain"]}
        for x in (*spaces, *books):
            up = x.get("chain_parent") if "path" in x else next(
                (n["channel"] for n in spaces if n["path"] == x["in"]), None)
            if x["chain"] and up:
                placed.setdefault(up, set()).add(x["channel"])      # channels, as the chain counts them
        for n in spaces:
            up = T.split(n["path"])[0]
            sealed, count = facts.get(n["channel"], (None, None))
            nodes.append({"ref": refs[n["path"]], "kind": "namespace", "channel": n["channel"],
                          "parent": None if n["path"] == base else refs.get(up, T.ROOT), "path": n["path"],
                          "chain_parent": n["chain_parent"], "name": n["name"], "sealed": sealed,
                          "archived": n["archived"],
                          "reserved": any(T.under(n["path"], r) for r in contract.RESERVED),
                          # the request can name it: the room knows its name, and it is a name a request may carry
                          "requestable": requestable(n["path"]) and (
                              contract.folder_path_refusal(n["path"]) is None),
                          "children": count, "seats": n["seats"],
                          "unseen": self._unseen(count, len(placed.get(n["channel"], ())), n["path"] in loose)})
        taken = {n["ref"] for n in nodes}
        for b in books:
            ref = f"ch{b['channel']}" if b["channel"] else f"book:{b['uuid']}"
            if ref in taken:
                continue
            taken.add(ref)
            nodes.append({"ref": ref, "kind": "book", "channel": b["channel"], "uuid": b["uuid"], "path": None, "in": b["in"],
                          "parent": refs.get(b["in"], T.ROOT), "name": T.name_in(b["label"]), "label": b["label"], "sealed": None,
                          "purpose": "code" if b["role"] == "repo" else "data", "archived": b["archived"],
                          "reserved": bool(b["in"]) and any(T.under(b["in"], r) for r in contract.RESERVED),
                          "requestable": True, "children": None, "unseen": None, "seats": b["seats"]})
        channel_of = {n["ref"]: n["channel"] for n in nodes}
        # an archived folder is left out of the digest: the contract's tree is the ACTIVE one. A folder's `path` is its
        # own, a book's is the folder's that holds it (mnem-core's vectors)
        seen = contract.tree_digest(base, [
            {"channel": n["channel"], "kind": n["kind"], "sealed": n["sealed"],
             "parent": n["chain_parent"] if n["kind"] == "namespace" and n.get("chain_parent") else channel_of.get(n["parent"]),
             **self._seen_names(n)}
            for n in nodes if n["channel"] and not n["archived"]])
        return {"above": above, "base": base, "base_ref": refs.get(base, T.ROOT), "source": src["source"], "me": src.get("address"),
                "role": self._role(archive, src, base), "cannot_see": self._cannot_see(src, nodes, base), "seen": seen,
                "nodes": nodes, "read_at": _now()}

    @staticmethod
    def _unseen(count: Optional[int], placed: int, loose: bool) -> Optional[int]:
        """How many things in a folder are not drawn, or None. Something drawn in it that only a record places there may
        be one of those the chain counts, so then the room cannot tell."""
        if count is None or (loose and count > placed):
            return None
        return max(0, count - placed)

    @staticmethod
    def _seen_names(n: dict) -> dict:
        """What the digest says a node is called: null for what the room does not know, never the room's own `(ch5)`."""
        path = n["path"] if n["kind"] == "namespace" else n["in"]
        return {"path": path if path and requestable(path) else None,
                "name": n["name"] if n["kind"] == "book" or requestable("/" + str(n["name"])) else None}

    @staticmethod
    def _cannot_see(src: dict, nodes: list, base: str) -> list:
        out = []
        if src["source"] != "chain":
            out.append(f"The chain could not be read here ({src['note'] or 'no reason given'}). This tree is drawn from records "
                       "only: folders and books no record names are missing, and no folder is known to be empty.")
        if src["unread"]:
            n = len(src["unread"])
            out.append(f"{n} book{'' if n == 1 else 's'} you hold could not be placed: "
                       + ", ".join(str(b.get("label") or b.get("uuid")) for b in src["unread"][:8])
                       + (" and more." if n > 8 else "."))
        for n in nodes:
            if n["kind"] == "namespace" and n["unseen"]:
                out.append(f"{n['path']} holds {n['unseen']} more that {T.UNDRAWN}, so they are not drawn.")
        if base == T.ROOT:
            out.append("Only folders and books you hold a key for, or that a record named to you, are drawn.")
        elif src["source"] == "chain" and any(n["kind"] == "namespace" and n["unseen"] is None for n in nodes):
            out.append("For some folders the room cannot tell how many things they hold, so they may hold more than is drawn.")
        if src.get("renamed"):
            out.append(src["renamed"])
        return out

    # -- reading ---------------------------------------------------------------------------------------------
    def bases(self, archive: str) -> dict:
        src = self.namespaces.design_source(archive)
        rows = []
        for path in [T.ROOT, *(n["path"] for n in src["namespaces"])]:
            n = next((x for x in src["namespaces"] if x["path"] == path), None)
            role = self._role(archive, src, path)
            why = None
            if path == T.ROOT:
                if role != "custodian":
                    why = "only the custodian may design from the top of the archive"
            elif n["archived"]:
                why = "this folder is archived"
            elif not requestable(path) or contract.folder_path_refusal(path):
                why = contract.folder_path_refusal(path) if requestable(path) else "the room does not know this folder's name"
            elif role == "none":
                why = f"you hold no seat on {path} or above it"
            rows.append({"path": path, "channel": n["channel"] if n else None, "role": role,
                         "role_words": T.role_words(role, path), "available": why is None, "why": why})
        ok, not_yet = contract.can_file()
        return {"archive": archive, "bases": rows, "source": src["source"], "note": src["note"], "address": src.get("address"),
                "can_send": ok, "why_not_send": not_yet}

    def list(self, archive: str) -> dict:
        out = []
        try:
            names = os.listdir(self._dir(archive))
        except FileNotFoundError:
            names = []
        for name in names:
            did = name.removesuffix(".json")
            if not name.endswith(".json") or not _ID.fullmatch(did):
                continue
            try:
                d = self.load(archive, did)
            except DesignError as e:
                out.append({"id": did, "status": "damaged", "error": str(e), "updated_at": ""})
                continue
            out.append({"id": did, "title": d["design"]["title"], "base": d["snapshot"]["base"], "status": d["status"],
                        "revision": d["revision"], "changes": len(d["ops"]), "updated_at": d["updated_at"],
                        "request_uuid": (d.get("sent") or {}).get("uuid")})
        out.sort(key=lambda r: (r["updated_at"], r["id"]), reverse=True)
        return {"archive": archive, "designs": out}

    def get(self, archive: str, did: str, since: Optional[int] = None, names: bool = False) -> dict:
        d = self.load(archive, did)
        if since is not None and since == d["revision"]:
            return {"id": did, "revision": d["revision"], "status": d["status"], "unchanged": True,
                    **(self._names(archive, d) if names else {})}
        return self.view(archive, d)

    def _kind(self, archive: str, address: str) -> Optional[dict]:
        return None if self._kinds is None else lookup(self._kinds, archive, [address])[address]

    def _names(self, archive: str, d: dict) -> dict:
        """`{names: {address: {name, kind}}, names_wait}` for everyone seated or drafted in this design, from the custodian's
        address-kind lane (the only place a name comes from). No name is guessed; `names_wait` says some are being asked."""
        snap = d["snapshot"]
        seats = [s for n in (*snap["nodes"], *(snap["above"] or ())) for s in n["seats"] or ()]
        who = {snap["me"], *(s["address"] for s in seats), *(o["address"] for o in d["ops"] if o["op"] == "seat")} - {None}
        got = {} if self._kinds is None else lookup(self._kinds, archive, sorted(who))
        names = {}
        for a, answer in got.items():
            said = lane_labels(answer)
            name = " · ".join(dict.fromkeys(said[k] for k in ("slug", "nickname") if k in said))
            if name:
                names[a] = {"name": name, "kind": answer.get("kind")}
        return {"names": names, "names_wait": any(a.get("kind") == "checking" for a in got.values())}

    def _problems(self, archive: str, d: dict, p: dict) -> list:
        """The tree's rules, and the one that needs the directory: what kind of actant an address is."""
        out = T.problems(d["snapshot"], d["ops"], p)
        for n in p["nodes"].values():
            for s in n["drafted"]:
                if n["kind"] == "namespace" and s["tier"] == "actant":
                    why = KIND_REFUSED.get((self._kind(archive, s["address"]) or {}).get("kind"))
                    if why:
                        out.append({"op": s["op"], "why": f"{s['address']}: {why}"})
        return out

    def _cautions(self, archive: str, d: dict, p: dict) -> list:
        out = T.cautions(d["snapshot"], p, T.sent_order(d["snapshot"], d["ops"]))
        for n in p["nodes"].values():
            for s in n["drafted"]:
                if n["kind"] == "namespace" and s["tier"] == "actant" and cannot_tell(self._kind(archive, s["address"])):
                    out.append(f"The room cannot tell whether {s['address']} is a person. An agent or a department machine is "
                               f"never an actant of a folder, so your custodian will check it before {T.label_of(n)}.")
        return out

    def view(self, archive: str, d: dict) -> dict:
        snap = d["snapshot"]
        p = T.project(snap, d["ops"])
        people: dict = {}
        for n in snap["nodes"]:
            for s in n["seats"] or ():
                people.setdefault(s["address"], []).append(f"{s['tier']} on {T.label_of(n)}")
        ok, not_yet = contract.can_file()
        names = self._names(archive, d)         # first: it asks about everyone at once, and the questions below find the answers

        def kind_of(address: str) -> Optional[dict]:
            k = self._kind(archive, address)
            return None if k is None else summary(k)

        return {"id": d["id"], "archive": archive, "status": d["status"], "revision": d["revision"], "design": d["design"],
                "base": {"path": snap["base"], "seen": snap["seen"], "read_at": snap["read_at"]},
                "role": snap["role"], "role_words": T.role_words(snap["role"], snap["base"]), "me": snap["me"],
                "source": snap["source"], "cannot_see": snap["cannot_see"],
                "tree": T.view_nodes(snap, p, kind_of), "ops": d["ops"], "problems": self._problems(archive, d, p),
                "changes": T.change_rows(snap, [o for o in d["ops"] if o["id"] not in p["unresolved"]], p),
                "can_undo": bool(d["undo"]), "can_redo": bool(d["redo"]), "presets": PRESETS,
                "people": [{"address": a, "seats": s} for a, s in sorted(people.items())],
                **names,
                "can_send": ok, "why_not_send": not_yet, "sent": d.get("sent"), "send_error": d.get("send_error"),
                "created_at": d["created_at"], "updated_at": d["updated_at"]}

    # -- making and editing ------------------------------------------------------------------------------------
    def create(self, archive: str, body: dict) -> dict:
        body = body if isinstance(body, dict) else {}
        base = body.get("base")
        if not isinstance(base, str) or not base.startswith("/"):
            raise DesignError("say which folder the design starts from: {\"base\": \"/team\"}")
        why = None if base == T.ROOT else contract.folder_path_refusal(base)
        if why:
            raise DesignError(f"a design cannot start from {base}: {why}")
        snap = self.snapshot(archive, base, fresh=True)
        if base == T.ROOT and snap["role"] == "none":
            raise DesignError("only the custodian may design from the top of the archive; start from a folder you hold a seat on")
        if snap["role"] == "none":
            raise DesignError(f"you hold no seat on {base} or above it, so you cannot ask for changes there")
        if next(n for n in snap["nodes"] if n["ref"] == snap["base_ref"])["archived"]:
            raise DesignError(f"{base} is archived")
        design = {"version": contract.DESIGN_VERSION, "title": f"Folders under {base}"[:contract.TITLE_MAX] if base != T.ROOT else "The whole archive"}
        d = {"id": secrets.token_hex(6), "archive": archive, "status": "open", "revision": 1, "next": 1,
             "design": self._describe(design, body), "snapshot": snap, "ops": [], "undo": [], "redo": [], "preview": None,
             "sent": None, "created_at": _now()}
        self.save(archive, d)
        return self.view(archive, d)

    @staticmethod
    def _describe(design: dict, body: dict) -> dict:
        out = dict(design)
        for f, most in (("title", contract.TITLE_MAX), ("note", contract.NOTE_MAX)):
            if body.get(f) is None:
                continue
            out[f] = _shown(body[f], f"the {f}", most, note=f == "note")
        if not out["title"]:
            raise DesignError("a design needs a title")
        if not out.get("note"):
            out.pop("note", None)
        return out

    def _current(self, archive: str, d: dict, revision: Any) -> None:
        if type(revision) is not int:
            raise DesignError("send the revision you last read, so two people never overwrite each other")
        if revision != d["revision"]:
            raise DesignStale(f"this design is at revision {d['revision']}, not {revision}: someone else changed it. Nothing was "
                              "changed; read it again and repeat your edit", current=self.view(archive, d))

    def _open(self, d: dict) -> None:
        if d["status"] != "open":
            raise DesignError({"sent": "this design was sent, so it can no longer change; start a new one",
                               "sending": "this design is being sent now",
                               "unsure": "the room was cut off while sending this design and cannot tell whether it was filed; "
                                         "check that first"}.get(d["status"], f"this design is {d['status']}"))

    def edit(self, archive: str, did: str, body: dict) -> dict:
        body = body if isinstance(body, dict) else {}
        edits = body.get("edits")
        if not isinstance(edits, list) or not edits or not all(isinstance(e, dict) for e in edits):
            raise DesignError("send edits: a list of {action, ...}")
        with self.lock(archive, did):
            d = self.load(archive, did)
            self._open(d)
            self._current(archive, d, body.get("revision"))
            if any(e.get("action") in ALONE for e in edits):
                if len(edits) != 1:
                    raise DesignError(f"{', '.join(ALONE)} go alone, not with other edits")
                self._alone(archive, d, edits[0]["action"])
            else:
                before = {"design": copy.deepcopy(d["design"]), "ops": copy.deepcopy(d["ops"])}
                for i, e in enumerate(edits):
                    try:
                        self._one(archive, d, e)
                    except DesignError as err:
                        if len(edits) > 1:      # which of them, and that none of them happened
                            raise DesignError(f"edit {i + 1} of {len(edits)} ({e.get('action')}): {err} Nothing was changed.",
                                              blockers=err.blockers, problems=err.problems, moving=err.moving) from err
                        raise
                if before["design"] == d["design"] and before["ops"] == d["ops"]:
                    return self.view(archive, d)
                d["undo"] = (d["undo"] + [before])[-HISTORY_MAX:]
                d["redo"] = []
            d["revision"] += 1
            d["preview"] = None
            d.pop("send_error", None)
            self.save(archive, d)
            return self.view(archive, d)

    def _alone(self, archive: str, d: dict, action: str) -> None:
        if action == "refresh":
            d["snapshot"] = self.snapshot(archive, d["snapshot"]["base"], fresh=True)
            return
        take, put = ("undo", "redo") if action == "undo" else ("redo", "undo")
        if not d[take]:
            raise DesignError(f"there is nothing to {action}")
        d[put].append({"design": d["design"], "ops": d["ops"]})
        d.update(d[take].pop())

    def _find(self, snap: dict, p: dict, ref: Any, what: str) -> dict:
        nodes = p["nodes"]
        if isinstance(ref, int) and not isinstance(ref, bool):
            ref = f"ch{ref}"
        if not isinstance(ref, str) or not ref:
            raise DesignError(f"say which {what}: its ref from the tree, ch<N>, or a folder path")
        if ref in nodes:
            return nodes[ref]
        hit = next((n for n in nodes.values() if n["kind"] == "namespace" and n["path"] == ref), None) or (
            nodes.get(p["by_path"].get(ref)))
        if hit is None:
            raise DesignError(f"{ref} is not in this design's tree (it starts from {snap['base']})")
        return hit

    def _id(self, d: dict, letter: str) -> str:
        out = f"{letter}{d['next']}"
        d["next"] += 1
        return out

    def _one(self, archive: str, d: dict, e: dict) -> None:
        """Apply ONE edit to `d["ops"]`, or refuse. An edit that brings a problem the draft did not have is refused."""
        snap, ops = d["snapshot"], d["ops"]
        p = T.project(snap, ops)
        action = e.get("action") if isinstance(e.get("action"), str) else None
        do = {"add_folder": self._add_folder, "add_book": self._add_book, "rename": self._rename, "move": self._move,
              "remove": self._remove, "seat": self._seat, "unseat": self._unseat, "preset": self._preset,
              "drop": self._drop}.get(action)
        if action == "describe":
            d["design"] = self._describe(d["design"], e)
            return
        if do is None:
            raise DesignError(f"there is no action {action!r}")
        # the same problem in other words is not a new one: "move these first: a, b" becomes "move these first: b"
        had = {(x["op"], x["why"].split(":")[0]) for x in self._problems(archive, d, p)}
        was = d["ops"]
        d["ops"] = do(archive, d, snap, p, copy.deepcopy(ops), e)
        new = [x for x in self._problems(archive, d, T.project(snap, d["ops"])) if (x["op"], x["why"].split(":")[0]) not in had]
        # a change that has a problem of its own can always be taken back; what that uncovers is then shown as a problem
        if new and not (action == "drop" and any(x == e.get("op") for x, _why in had)):
            d["ops"] = was
            raise DesignError(". ".join(dict.fromkeys(x["why"] for x in new)) + ".", problems=new)
        if action == "move" and e.get("with_contents") is not True:     # asked last: a move that cannot be is never confirmed
            # only about the folder this edit moves: one confirmed before keeps its yes when a new folder takes it elsewhere
            node = self._find(snap, p, e.get("node"), "folder")
            op = next((o for o in d["ops"] if o.get("with_contents") and o not in was and o["channel"] == node["channel"]), None)
            if op is not None:
                p = T.project(snap, d["ops"])
                n = p["nodes"][f"ch{op['channel']}"]
                d["ops"] = was
                raise DesignError(f"{n['live_path']} {'holds something' if T.holds_something(p, n) else 'may hold something'}, so "
                                  "it moves with its contents. Show the person what that does (`moving`), and send the same edit with "
                                  "with_contents: true on their yes.",
                                  moving={**T.moving(p, n), "checks": T.move_checks(p, n), "access": T.access(p, n["ref"])})

    @staticmethod
    def _new_name(e: dict) -> str:
        name = e.get("name")
        if not isinstance(name, str) or not name.strip() or "/" in name:
            raise DesignError("give it a name, without a slash")
        _text(name, "the name")
        return name.strip()

    def _parent_path(self, snap: dict, p: dict, e: dict, field: str) -> str:
        n = self._find(snap, p, e.get(field), "folder")
        why = T.not_a_place(snap, n)
        if why:
            raise DesignError(f"nothing can go in {T.label_of(n)}: {why}.")
        return n["path"]

    def _add_folder(self, _a, d, snap, p, ops, e) -> list:
        path = T.join(self._parent_path(snap, p, e, "parent"), self._new_name(e))
        op = {"id": self._id(d, "f"), "op": "make_namespace", "path": path}
        display = _shown(e.get("display") or "", "the display name", contract.DISPLAY_MAX)
        if display:
            op["display"] = display
        if e.get("sealed") is not None:
            if not isinstance(e["sealed"], bool):
                raise DesignError("sealed is true or false")
            op["sealed"] = e["sealed"]
        return ops + [op]

    def _add_book(self, _a, d, snap, p, ops, e) -> list:
        if e.get("purpose") not in ("code", "data"):
            raise DesignError("a book is for code or for data: say which")
        return ops + [{"id": self._id(d, "b"), "op": "make_book", "namespace": self._parent_path(snap, p, e, "parent"),
                       "name": self._new_name(e), "purpose": e["purpose"]}]

    @staticmethod
    def _rename_book(ops: list, op: dict, namespace: str, name: str) -> list:
        old = {"namespace": op["namespace"], "name": op["name"]}
        for o in ops:
            if o["op"] == "seat" and o["on"].get("book") == old:
                o["on"] = {"book": {"namespace": namespace, "name": name}}
        op.update(namespace=namespace, name=name)
        return ops

    @staticmethod
    def _free(p: dict, path: str) -> None:
        """A path moved or renamed onto one in use would merge two folders' contents: refused before any rewrite."""
        if path in p["by_path"] or any(n["kind"] == "namespace" and n["path"] == path for n in p["nodes"].values()):
            raise DesignError(f"there is already a folder {path}.")

    def _rename(self, _a, d, snap, p, ops, e) -> list:
        n = self._find(snap, p, e.get("node"), "folder or book")
        if n["state"] != "new":
            raise DesignError("only a folder or book this design makes can be renamed; a real one keeps its name.")
        name = self._new_name(e)
        if name == n["name"]:
            return ops
        op = next(o for o in ops if o["id"] == n["op"])
        if n["kind"] == "book":
            self._book_free(p, p["nodes"][n["parent"]], name)
            return self._rename_book(ops, op, op["namespace"], name)
        new = T.join(T.split(n["path"])[0], name)
        self._free(p, new)
        return T.rewrite(ops, n["path"], new)

    @staticmethod
    def _book_free(p: dict, folder: dict, name: str) -> None:
        if any(x["kind"] == "book" and name in T.book_names(x) for x in T.holds(p, folder["ref"])):
            raise DesignError(f"{folder['path']} already holds a book called {name}.")

    def _move(self, _a, d, snap, p, ops, e) -> list:
        n = self._find(snap, p, e.get("node"), "folder or book")
        to = self._find(snap, p, e.get("to"), "folder to move it to")
        if not isinstance(e.get("with_contents", False), bool):
            raise DesignError("with_contents is true or false")
        if n["ref"] == to["ref"] or n["ref"] in T.ancestors(p["nodes"], to["ref"]):
            raise DesignError(f"{T.label_of(n)} cannot go inside itself.")
        if n["parent"] == to["ref"]:
            return ops
        if n["state"] == "new":
            why = T.not_a_place(snap, to)
            if why:
                raise DesignError(f"nothing can go in {T.label_of(to)}: {why}.")
            op = next(o for o in ops if o["id"] == n["op"])
            if n["kind"] == "book":
                self._book_free(p, to, n["name"])
                return self._rename_book(ops, op, to["path"], n["name"])
            self._free(p, T.join(to["path"], n["name"]))
            return T.rewrite(ops, n["path"], T.join(to["path"], n["name"]))
        kind = "move_book" if n["kind"] == "book" else "move_namespace"
        rest = [o for o in ops if not (o["op"] == kind and o["channel"] == n["channel"])]
        if to["ref"] == n["was"]:
            return rest                         # back where it was: the design no longer moves it
        why = T.not_movable(snap, p, n) or T.not_a_place(snap, to) or T.not_into(p, n, to)
        if why:
            raise DesignError(f"{T.label_of(n)} cannot move to {T.label_of(to)}: {why}.")
        op = next((o for o in ops if o["op"] == kind and o["channel"] == n["channel"]), None)
        new = {"id": op["id"] if op else self._id(d, "m"), "op": kind, "channel": n["channel"], "to": to["path"]}
        if n["kind"] == "namespace" and T.may_hold(p, n):
            new["with_contents"] = True         # an empty folder goes without the field
        return rest + [new]

    def _remove(self, _a, _d, snap, p, ops, e) -> list:
        n = self._find(snap, p, e.get("node"), "folder")
        if n["state"] == "removed":
            return ops
        why = T.not_removable(snap, p, n)
        if why:
            raise DesignError(f"{T.label_of(n)} cannot be removed: {why}.",
                              blockers=T.blockers(snap, p, n) or None)
        seats = {s["op"] for s in n["drafted"]}
        ops = [o for o in ops if o["id"] not in seats]
        if n["state"] == "new":
            return [o for o in ops if o["id"] != n["op"]]
        return ops + [{"id": self._id(_d, "r"), "op": "retire_namespace", "channel": n["channel"]}]

    @staticmethod
    def _on(n: dict, ops: list) -> dict:
        if n.get("channel"):
            return {"channel": n["channel"]}
        if n["kind"] == "namespace":
            return {"path": n["path"]}
        op = next((o for o in ops if o["id"] == n["op"]), None)
        if op is None:
            raise DesignError("the room does not know this book's channel, so a request cannot name it.")
        return {"book": {"namespace": op["namespace"], "name": op["name"]}}

    def _put_seat(self, archive: str, d: dict, snap: dict, ops: list, n: dict, address: Any, tier: Any) -> list:
        if tier not in ("actant", "listener"):
            raise DesignError("a seat is actant (read and write) or listener (read)")
        me = snap["me"] or self.join.address(archive)
        if not me:
            raise DesignError("this identity has no address yet; join the archive first")
        who = me if address == "me" else check_address(address, own=me)
        why = contract.address_refusal(who)
        if why:
            raise DesignError(why)
        on = self._on(n, ops)
        same = next((o for o in ops if o["op"] == "seat" and o["on"] == on and o["address"] == who), None)
        if same:
            same["tier"] = tier                 # one address holds one seat in one place: the newer choice stands
            return ops
        return ops + [{"id": self._id(d, "s"), "op": "seat", "on": on, "address": who, "tier": tier}]

    def _seat(self, archive, d, snap, p, ops, e) -> list:
        return self._put_seat(archive, d, snap, ops, self._find(snap, p, e.get("node"), "folder or book"),
                              e.get("address"), e.get("tier"))

    def _unseat(self, archive, d, snap, p, ops, e) -> list:
        n = self._find(snap, p, e.get("node"), "folder or book")
        who = snap["me"] if e.get("address") == "me" else e.get("address")
        mine = {s["op"] for s in n["drafted"] if s["address"] == who}
        if not mine:
            raise DesignError("only a seat this design adds can be taken back here. To end a real seat, use Leave on the "
                              "folder's page, or ask an actant above it.")
        return [o for o in ops if o["id"] not in mine]

    def _preset(self, archive, d, snap, p, ops, e) -> list:
        """The three ways most people are seated. Each is only the seats it writes; they can be changed one by one after."""
        preset, n = e.get("preset"), self._find(snap, p, e.get("node"), "folder or book")
        if not isinstance(preset, str) or preset not in PRESETS:
            raise DesignError(f"a preset is one of {', '.join(PRESETS)}")
        if preset == "reader":
            return self._put_seat(archive, d, snap, ops, n, e.get("address"), "listener")
        if preset == "admin":
            if n["kind"] != "namespace":
                raise DesignError("a folder admin is seated on a folder; choose one.")
            return self._put_seat(archive, d, snap, ops, n, e.get("address"), "actant")
        if n["kind"] != "book" or n.get("purpose") != "code":
            raise DesignError("a coder is seated on a code book; choose one.")
        # the folder they also read: the book's own when none is named, never a wider one that nobody asked for
        scope = self._find(snap, p, e["scope"], "folder to read") if e.get("scope") else p["nodes"][n["parent"]]
        if scope["ref"] == T.ROOT:              # nobody is seated on the archive itself: the book's top folder
            up = [r for r in T.ancestors(p["nodes"], n["ref"]) if r != T.ROOT]
            if not up:
                raise DesignError("this book is in no folder, so there is nothing around it to read; seat them on the book.")
            scope = p["nodes"][up[-1]]
        if scope["kind"] != "namespace":
            raise DesignError("the scope of a coder is a folder.")
        ops = self._put_seat(archive, d, snap, ops, n, e.get("address"), "actant")
        who = snap["me"] if e.get("address") == "me" else str(e.get("address")).strip()
        if any(s["address"] == who for s in (*(scope["seats"] or ()), *scope["drafted"])):
            return ops                          # they read there already, or more
        return self._put_seat(archive, d, snap, ops, scope, who, "listener")

    def _drop(self, _a, _d, _snap, _p, ops, e) -> list:
        """Take back one change by its id: the way out when the archive moved and a change no longer fits."""
        if not any(o["id"] == e.get("op") for o in ops):
            raise DesignError(f"there is no change {e.get('op')!r} in this design")
        return [o for o in ops if o["id"] != e["op"]]

    def discard(self, archive: str, did: str, body: dict) -> dict:
        with self.lock(archive, did):
            try:
                d = self.load(archive, did)
            except DesignNotFound:
                raise
            except DesignError:                 # damaged: there is no revision to check and nothing to keep
                d = None
            if d is not None and d["status"] == "unsure":       # a request book that never answers must not trap it
                if (body or {}).get("may_be_filed") is not True:
                    raise DesignError("this design may have been filed. Check that first; to discard it anyway, say "
                                      "may_be_filed: true. That takes nothing back from your custodian")
            elif d is not None:
                self._open(d)
                self._current(archive, d, (body or {}).get("revision"))
            os.unlink(self._path(archive, did))
        return {"discarded": did}

    # -- preview and send ----------------------------------------------------------------------------------------
    def _params(self, d: dict) -> dict:
        base = {"path": d["snapshot"]["base"], "seen": d["snapshot"]["seen"]}
        ops = T.sent_order(d["snapshot"], d["ops"])
        return {"design": d["design"], "base": base, "ops": ops, "digest": contract.design_digest(d["design"], base, ops)}

    def _sheet(self, archive: str, d: dict) -> tuple:
        """Every check a send rests on, from the archive as it reads NOW. `(params, the sheet)`."""
        if not d["ops"]:
            raise DesignError("this design changes nothing yet")
        live = self.snapshot(archive, d["snapshot"]["base"], fresh=True)
        if live["seen"] != d["snapshot"]["seen"] or live["role"] != d["snapshot"]["role"]:
            raise DesignStale("the archive changed since this design was drawn. Nothing was filed. Refresh the tree, look at it, "
                              "and preview again", current=self.view(archive, d))
        d["snapshot"] = live                    # seats and unseen children are not in the digest: judge what is there NOW
        p = T.project(d["snapshot"], d["ops"])
        bad = self._problems(archive, d, p)
        if bad:
            raise DesignError("this design cannot be sent yet: " + ". ".join(dict.fromkeys(x["why"] for x in bad)) + ".",
                              problems=bad)
        params = self._params(d)
        try:
            contract.validate_design(params, d["snapshot"]["base"])
        except ValueError as e:
            raise DesignError(f"this design does not fit the request's shape: {e}") from e
        return params, {"changes": T.change_rows(d["snapshot"], d["ops"], p), "moves": T.moves(p, params["ops"]), "access": T.access(p),
                        "cautions": self._cautions(archive, d, p), "cannot_see": live["cannot_see"]}

    @staticmethod
    def _sheet_digest(sheet: dict) -> str:
        return hashlib.sha256(contract.canonical_json(sheet)).hexdigest()

    def preview(self, archive: str, did: str, body: dict) -> dict:
        with self.lock(archive, did):
            d = self.load(archive, did)
            self._open(d)
            self._current(archive, d, (body or {}).get("revision"))
            params, sheet = self._sheet(archive, d)
            d["preview"] = {"revision": d["revision"], "digest": params["digest"], "sheet": self._sheet_digest(sheet), "at": _now()}
            self.save(archive, d)
        ok, not_yet = contract.can_file()
        return {"id": did, "revision": d["revision"], "digest": params["digest"], "target": params["base"]["path"],
                "kind": contract.DESIGN_KIND, "design": d["design"], "signer": d["snapshot"]["me"],
                "can_send": ok, "why_not_send": not_yet, "params": params, **sheet}

    def send(self, archive: str, did: str, body: dict) -> dict:
        """The person's one confirm: files exactly the previewed design, as one request signed with their key."""
        body = body if isinstance(body, dict) else {}
        if body.get("confirm") is not True:
            raise DesignError("sending files a request signed with the person's key: show them the preview, and send confirm: true "
                              "only on their yes")
        path = self._path(archive, did)
        with self.lock(archive, did):
            d = self.load(archive, did)
            self._open(d)
            self._current(archive, d, body.get("revision"))
            seen = d.get("preview") or {}
            if seen.get("revision") != d["revision"] or not body.get("digest") or body["digest"] != seen.get("digest"):
                raise DesignStale("what you confirmed is not the last preview of this design. Nothing was filed; preview it "
                                  "again", current=self.view(archive, d))
            ok, not_yet = contract.can_file()
            if not ok:
                raise DesignError(not_yet)
            broken = self.books.filed_log_refusal(archive)
            if broken:
                raise DesignError(broken)
            params, sheet = self._sheet(archive, d)
            if params["digest"] != body["digest"] or self._sheet_digest(sheet) != seen.get("sheet"):
                raise DesignStale("who gains or loses access, or what the room can see, changed since the preview. Nothing was "
                                  "filed; preview it again", current=self.view(archive, d))
            self._sending.add(path)

            def before(ask: dict) -> None:      # its uuid and path, on disk before anything is sealed
                d["attempt"] = ask
                self.save(archive, d)

            try:
                d.update(status="sending", attempt=None)
                self.save(archive, d)
                try:
                    entry = self.books.file_request(archive, contract.DESIGN_KIND, params["base"]["path"], json.dumps(params),
                                                    label=d["design"]["title"], description=d["design"].get("note"), before=before)
                except Exception as e:  # noqa: BLE001 — whatever stopped it, the draft must say what is known
                    words = str(e) if isinstance(e, JoinError) else f"the room failed while filing it ({type(e).__name__})"
                    if d["attempt"] is None:    # stopped before anything was sealed: the draft is as it was
                        d.update(status="open", send_error=words, preview=None)
                        self.save(archive, d)
                        raise DesignError(words) from e
                    entry = self._logged(archive, d["attempt"]["uuid"])
                    if entry is None:
                        d.update(status="unsure", send_error=words)
                        self.save(archive, d)
                        raise DesignError(f"{words}. The room does not know yet whether it was filed: check before sending "
                                          "again") from e
                d.update(status="sent", sent=self._sent(entry, params))
                self.save(archive, d)
            finally:
                self._sending.discard(path)
            return self.view(archive, d)

    @staticmethod
    def _sent(entry: dict, params: dict) -> dict:
        return {"uuid": entry["uuid"], "filed_at": entry.get("filed_at"), "path": entry.get("path"),
                "anchor": entry.get("anchor"), "digest": params["digest"], "params": params}

    def _logged(self, archive: str, uuid: str) -> Optional[dict]:
        """This room's own record of having filed exactly THIS request, or None. By uuid, never by what it says: the same
        design may have been filed and rejected before."""
        return next((e for e in self.books._filed_log(archive) if e.get("uuid") == uuid), None)

    def settle(self, archive: str, did: str, body: Optional[dict] = None) -> dict:
        """A send that was cut off, decided by looking for that one request: in this room's log, then in the request book.
        It becomes `sent`, or `open` again when it is certain that nothing was filed. Otherwise it stays `unsure`."""
        with self.lock(archive, did):
            d = self.load(archive, did)
            if d["status"] != "unsure":
                raise DesignError("this design is not waiting on an unsure send")
            ask = d.get("attempt")
            entry = self._logged(archive, ask["uuid"]) if ask else None
            if ask and entry is None:
                there = self.books.filed_leaf(archive, ask)
                # a "not there" just after the anchor may be a door that has not caught up: believed only when it is old
                if there is None or (not there and _age(ask.get("filed_at")) < SETTLE_AFTER):
                    raise DesignError("the room cannot tell yet: the request may still be on its way, or the request book cannot "
                                      "be read now. Check again in a minute, and do not send it again meanwhile")
                if there:
                    entry = {**ask, "anchor": "landed"}
                    if self.books.filed_log_refusal(archive) is None:
                        self.books.log_filed(archive, entry)
            if entry is not None:
                d.update(status="sent", sent=self._sent(entry, self._params(d)))
                d.pop("send_error", None)
            else:
                d.update(status="open", preview=None, revision=d["revision"] + 1, attempt=None,
                         send_error="it was cut off before anything was filed")
            self.save(archive, d)
            return self.view(archive, d)
