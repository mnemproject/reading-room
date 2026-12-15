"""Namespaces: the room's overview, read one level at a time (docs/namespaces-ui-plan.md, U1 → U4 / NS4).

A namespace is a channel that holds channels (Metarium runtime 108; mnem-archivist
docs/namespaces-and-channel-pool-plan.md). The room shows an archive as a TREE of namespaces and lets a person
work in one at a time, so it never lists a whole chain.

THE TREE IS THE CHAIN'S (NS4, U4). For each book the room holds, the chain's own parent pointers
(`ChannelParent`, read through `namespace_ancestors`) say which namespace channels it sits under — nothing else
is consulted for WHERE a book is. The chain holds no NAMES, so a namespace channel is named by what a record
told this room:

- a custodian's reply (`namespace:` with `namespace_channel:` — a `create_namespace`, or a `new_project` /
  `create_book` placed in one): the name of exactly that channel;
- the whoami's `namespace` on a project (whoami 2.2.0), or an ask that named one: the name of the channel the
  project's (or the asked book's) nearest namespace is — the chain says which channel, the record says what
  it is called.

A namespace channel no record names keeps its CHANNEL as its name, `(ch78)` — never all digits, so it is never
read as a channel in a metarium:// link, and never a guess at a word. `(unsorted)` means exactly one thing:
**the chain places the book in no namespace** (on a chain without namespaces, that is every book).

SEATS, NOT ROLES OR PROJECTS (organization plan O17). The only access shown is the chain's: the person's own seat
(actant or listener) on each namespace channel and each book's channel. Projects no longer group anything here.

ARCHIVED BOOKS AND NAMESPACES ARE LEFT OUT of the default listings (O11; `readingroom.lifecycle`), and listed by the
Archived tab only when it is opened.

WHEN THE CHAIN CANNOT BE READ (the relay door serves no namespace reads; a node that does not answer), the tree
says so (`source: "records"`) and places a book only where a record names its namespace; the rest are listed
as `unread` — never as `(unsorted)`, which would claim the chain said "no namespace".
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Optional

from .lifecycle import change_of, is_archived, namespace_state, trusted_child, under

UNSORTED = "(unsorted)"
SOURCE_CHAIN = "chain"
SOURCE_RECORDS = "records"

# A namespace path: "/" or "/seg[/seg…]". Segments as path-authority names them, plus the synthesized
# "(unsorted)" and "(ch<N>)" for a namespace channel no record names. Never all digits — a numeric first segment
# is a CHANNEL in a metarium:// link (the operator, 2026-12-03: links store the channel form and show names).
_SEG = re.compile(r"^(?!\d+$)[A-Za-z0-9][A-Za-z0-9._-]*$")
_UNNAMED = re.compile(r"^\(ch([1-9]\d*)\)$")


class NamespaceError(ValueError):
    """A path that is malformed or names no namespace this identity can see."""


class BadNamespacePath(NamespaceError):
    """A path no namespace can be called (an API 400, not a 404)."""


def normalize(path: Optional[str]) -> str:
    """'/acme/press/' → '/acme/press'; '' or None → '/'. Refuses what no namespace can be called."""
    raw = (path or "/").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    segs = [s for s in raw.split("/") if s]
    for s in segs:
        if s != UNSORTED and not _UNNAMED.fullmatch(s) and not _SEG.fullmatch(s):
            raise BadNamespacePath(f"not a namespace path segment: {s!r}")
    return "/" + "/".join(segs) if segs else "/"


def unnamed(channel: int) -> str:
    """The segment a namespace channel no record names is shown as."""
    return f"(ch{int(channel)})"


def requestable(path: str) -> bool:
    """Can a request name this path? Not the root, not `(unsorted)`, and not one with an unnamed `(chN)` in it —
    those are the room's words for what it does not know, never a namespace's name."""
    segs = [s for s in (path or "").split("/") if s]
    return bool(segs) and not any(s == UNSORTED or _UNNAMED.fullmatch(s) for s in segs)


def _is_code(book: dict) -> bool:
    kind = (book.get("kind") or "").lower()
    purpose = (book.get("purpose") or "").lower()
    return kind == "code book" or purpose == "code"


def _book_row(book: dict) -> dict:
    return {"uuid": book.get("uuid"), "channel": book.get("channel"), "label": book.get("label"),
            "kind": book.get("kind"), "purpose": book.get("purpose"), "has_key": bool(book.get("has_key")),
            "role": "repo" if _is_code(book) else "volume"}


def _int_channel(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _parent_path(path: str) -> str:
    head = path.rsplit("/", 1)[0]
    return head or "/"


def seat_of(members: dict, channel: Optional[int], address: Optional[str]) -> Optional[str]:
    """`"actant"`, `"listener"` or None: the person's OWN seat on `channel`, as the chain's member sets say. None also
    when the sets were not read (`seat_known` says which)."""
    m = members.get(channel) if channel else None
    if not address or not m:
        return None
    if address in m["actants"]:
        return "actant"
    if address in m["listeners"]:
        return "listener"
    return None


def may_of(n: dict) -> dict:
    """What the person's seat lets them do here (design §3, "Who seats whom"), from the seat and `can_seat` the tree
    holds. An actant reads, writes and may seat on a level BELOW (a child namespace or a book) and remove those seats;
    on their own namespace an actant manages listeners only. A listener reads and administers nothing. A seat on
    this namespace's own channel comes from an actant above it, or from the custodian at the top. No seat, or a seat
    the chain was not read for, claims nothing."""
    seat = n.get("seat")
    return {"read": seat in ("actant", "listener"),
            "write": seat == "actant",
            "seat_below": seat == "actant",
            "manage_listeners": seat == "actant" or bool(n.get("can_seat")),
            "seat_here": bool(n.get("can_seat")),
            "known": bool(n.get("seat_known"))}


class NamespaceService:
    """Reads the namespace tree of an archive for the identity the room holds there.

    NO ROLES AND NO PROJECTS (organization plan O17). The only access the room shows is the chain's: the person's own
    SEAT on each namespace channel and each book's channel — ACTANT (read and write) or LISTENER (read) — read from
    the chain's member sets. `can_seat` says whether the person is an actant of a namespace ABOVE the channel, which
    (runtime 108) is what lets them seat themself or another address there (`readingroom.seats`).

    ARCHIVED WORK IS LEFT OUT (O11; `readingroom.lifecycle`): the overview and a namespace's repos and volumes leave
    out a book its holding namespace's book says is archived, and a namespace (with everything below it) whose own
    `/lifecycle.yobj` says so. The Archived tab's rows are `archived()`, which nothing here calls on its own."""

    def __init__(self, holdings: Callable[[str], dict],
                 chain: Optional[Callable[[str], tuple]] = None, *, ttl: float = 30.0,
                 clock: Callable[[], float] = time.monotonic,
                 identity: Optional[Callable[[str], Any]] = None,
                 states: Any = None, address: Optional[Callable[[str], Optional[str]]] = None,
                 grants: Optional[Callable[[str], list]] = None,
                 grants_pending: Optional[Callable[[str], bool]] = None,
                 services: Optional[Callable[[str], list]] = None) -> None:
        # `holdings(archive)` is BookService.holdings; `chain(archive)` is BookService.namespace_reader —
        # `(reader, None)` or `(None, why)`. Both injected so the logic runs against the archivist's chain double.
        # `identity(archive)` is the identity acting there (JoinService.active_identity): the tree is what THAT
        # identity holds and was told, so the cache is keyed by it — the room's rule for every cache
        # (identities_api: a switch must never show the last identity's view).
        # `states` is a `lifecycle.LifecycleStates` (the namespace books' archive state) and `address(archive)` the
        # acting identity's address: both optional, so a room without them hides nothing and shows no seat
        # `grants(archive)` is JoinService.invite_grants: the checked rows an invite brought. A `namespace` row names a
        # namespace channel this address was seated on, so it shows on the home before a book in it is held.
        self._grants = grants
        # `grants_pending(archive)` is JoinService.invite_grants_pending: True only while the grant rows still come from the
        # accepted Packet 2. Without it nothing is `invited`: no promise is made on a guess.
        self._grants_pending = grants_pending
        # `services(archive)` is MailboxService.delivered_services: the service copies in my principal book (design §4).
        # Shown only under a code book I hold an ACTANT seat over, on the book or on a namespace above it.
        self._services = services
        self._holdings = holdings
        self._chain = chain
        self._identity = identity or (lambda archive: None)
        self._states = states
        self._address = address or (lambda archive: None)
        self._ttl = ttl
        self._clock = clock
        self._cache: dict = {}
        # bumped by every forget(): a build that started before a forget must not store what it read, or a reply
        # that arrived mid-build would be hidden behind a stale tree for a whole TTL
        self._generation = 0
        self._lock = threading.Lock()

    def attach_services(self, services: Callable[[str], list]) -> None:
        """Wired once the mailbox exists (it is built after this service): where the delivered copies are read from."""
        self._services = services

    # -- reading the chain ----------------------------------------------------------------------------
    def _grant_namespaces(self, archive: str) -> list:
        """`[{channel, path, seat}]` the invite's `namespace` grant rows name (a row that seated nothing, `failed`, is
        left out). Read fresh for every build; a read that fails names nothing."""
        if self._grants is None:
            return []
        try:
            rows = self._grants(archive) or []
        except Exception:  # noqa: BLE001 — no grant rows: the namespaces come from holdings only
            return []
        out: dict = {}
        for r in rows:
            ch = _int_channel(r.get("channel")) if isinstance(r, dict) else None
            if (isinstance(r, dict) and r.get("kind") == "namespace" and ch and r.get("outcome") != "failed"
                    and isinstance(r.get("path"), str)):
                out.setdefault(ch, {"channel": ch, "path": r["path"], "seat": r.get("seat")})
        return list(out.values())

    def _read_chain(self, archive: str, channels: list, namespaces_also: tuple = ()) -> tuple:
        """`(ancestors, failed, note, members, namespaces)`: `{channel: [ancestor namespace channels, nearest first]}`,
        `{channel: why}` for a channel the chain could not answer for (never in the first map with an empty list),
        a note when the chain was not read at all, and `{channel: {"actants": set, "listeners": set}}` for every
        book channel and every namespace channel above one whose member sets could be read, and the book channels
        that are namespace channels themselves (a namespace's own book)."""
        if self._chain is None:
            return {}, {}, "this room has no chain reader for namespaces", {}, set()
        reader, why = self._chain(archive)
        if reader is None:
            return {}, {}, why or "the chain cannot be read here", {}, set()
        try:
            try:
                reader.supports_namespaces()    # asked once: a pre-108 chain answers [] for every book below
            except Exception as exc:  # noqa: BLE001 — a read that cannot be made is a reason, never "no namespace"
                return ({}, {}, f"could not ask the chain whether it has namespaces: {type(exc).__name__}: {exc}", {},
                        set())
            got, failed = {}, {}
            for ch in channels:
                try:
                    got[ch] = [int(a) for a in reader.namespace_ancestors(ch)]
                except Exception as exc:  # noqa: BLE001 — this book's place is unknown, not "unsorted"
                    failed[ch] = f"{type(exc).__name__}: {exc}"
            # A NAMESPACE'S OWN BOOK sits on the namespace channel itself: a book channel that is a namespace is
            # placed IN that namespace, not under its parent. A channel above another book is one; for the rest the
            # chain is asked, when the reader can
            known_ns = {c for chain in got.values() for c in chain}
            is_ns = getattr(reader, "is_namespace", None)
            namespaces = set(c for c in namespaces_also if c in got)
            for ch in got:
                if ch in known_ns or ch in namespaces:
                    namespaces.add(ch)
                elif callable(is_ns):
                    try:
                        if is_ns(ch):
                            namespaces.add(ch)
                    except Exception:  # noqa: BLE001 — not known to be a namespace: placed as a book
                        pass
            members: dict = {}
            if callable(getattr(reader, "channel_actants", None)) and callable(getattr(reader, "channel_listeners",
                                                                                     None)):
                for ch in sorted(set(channels) | {c for chain in got.values() for c in chain}):
                    try:
                        members[ch] = {"actants": set(reader.channel_actants(ch)),
                                       "listeners": set(reader.channel_listeners(ch))}
                    except Exception:  # noqa: BLE001 — a seat not read is shown as not known, never as "none"
                        continue
            return got, failed, None, members, namespaces
        finally:
            # a reader is dialled per build: its socket is closed here, whatever happened above
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 — a half-dead socket may refuse; nothing to recover
                    pass

    # -- the tree --------------------------------------------------------------------------------------
    def _tree(self, archive: str, holdings: Optional[dict] = None) -> dict:
        now = self._clock()
        key = (archive, self._identity(archive))
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and self._ttl > 0 and now - hit[0] < self._ttl:
                return hit[1]
            gen = self._generation
        tree = self._build(archive, holdings)
        with self._lock:
            if self._generation == gen:          # forgotten while building: answer, but keep nothing
                self._cache[key] = (now, tree)
        return tree

    def forget(self, archive: Optional[str] = None) -> None:
        """Drop the cached tree — every identity's on `archive` (all archives when None): the next read asks the
        chain again. Called when a reply naming a namespace arrives, so its name shows without waiting."""
        with self._lock:
            self._generation += 1
            if archive is None:
                self._cache.clear()
            else:
                for k in [k for k in self._cache if k[0] == archive]:
                    self._cache.pop(k, None)
        if self._states is not None:
            self._states.forget(archive)

    @staticmethod
    def _flat_books(h: dict) -> list:
        """Every book the holdings name, once, whichever group it came in."""
        books: list = []
        seen: set = set()
        # a project's books keep its uuid: an app deployment is still keyed by it (plan K4) until the re-key pass
        groups = [(p.get("namespace"), p.get("books") or [], p.get("project_uuid")) for p in h.get("projects") or []]
        groups += [(None, g.get("books") or [], None) for g in h.get("in_namespace") or []]
        groups += [(None, g.get("books") or [], None) for g in h.get("ungrouped") or []]
        for ns, rows, puuid in groups:
            for b in rows:
                if not isinstance(b, dict) or b.get("uuid") in seen:
                    continue
                seen.add(b.get("uuid"))
                row = dict(b)
                if ns and not row.get("namespace"):
                    row["_claimed_ns"] = ns
                if puuid and not row.get("project_uuid"):
                    row["project_uuid"] = puuid
                books.append(row)
        return books

    def _build(self, archive: str, holdings: Optional[dict] = None) -> dict:
        h = holdings if holdings is not None else (self._holdings(archive) or {})
        try:
            address = self._address(archive)
        except Exception:  # noqa: BLE001 — no address: no seat is shown, nothing else changes
            address = None
        books = self._flat_books(h)
        # the namespace a RECORD says a book is in (an ask or reply named it): used to NAME a namespace channel the
        # chain places the book in, and to place a book only when the chain was not read
        claimed = {b.get("uuid"): (b.get("namespace") or b.get("_claimed_ns")) for b in books}

        channels = sorted({c for c in (_int_channel(b.get("channel")) for b in books) if c})
        # namespaces an invite's grant names: read like a held book's own namespace channel, so the chain says where
        # each sits and who is seated there
        granted = self._grant_namespaces(archive)
        gchans = tuple(g["channel"] for g in granted)
        anc, failed, note, members, own_ns = self._read_chain(archive, sorted(set(channels) | set(gchans)), gchans)
        source = SOURCE_CHAIN if anc or (not failed and note is None) else SOURCE_RECORDS

        # NAMES: a reply that named a channel first, then the nearest namespace of a book a record placed
        names: dict = {}
        for n in h.get("namespaces") or []:
            ch = _int_channel(n.get("channel"))
            if ch and isinstance(n.get("path"), str):
                names.setdefault(ch, n["path"])
        for g in granted:
            names.setdefault(g["channel"], g["path"])
            # the grant's path also names the namespaces above its channel, as far as the chain has them
            segs = [x for x in g["path"].split("/") if x]
            for i, a in enumerate(anc.get(g["channel"]) or []):
                depth = len(segs) - 1 - i
                if depth >= 1:
                    names.setdefault(a, "/" + "/".join(segs[:depth]))
        for b in books:
            ch = _int_channel(b.get("channel"))
            if ch in anc and anc[ch] and claimed.get(b.get("uuid")):
                names.setdefault(anc[ch][0], claimed[b.get("uuid")])

        parent: dict = {}
        for chain in anc.values():
            for i, c in enumerate(chain):
                parent.setdefault(c, chain[i + 1] if i + 1 < len(chain) else None)
        # a namespace's OWN book: its channel IS the namespace, and the chain's ancestors of that channel are the
        # namespace's own parents. Without this, a namespace whose own book is held but nothing below it is would
        # lose its parent and be drawn at the top level (review round 1, B1)
        for ch in own_ns:
            if anc.get(ch):
                parent.setdefault(ch, anc[ch][0])

        def above(c: int) -> list:
            """The namespace channels strictly above namespace channel `c`, nearest first."""
            out, seen, up = [], {c}, parent.get(c)
            while up is not None and up not in seen:
                out.append(up)
                seen.add(up)
                up = parent.get(up)
            return out

        def seats(channel: Optional[int], governors: list) -> dict:
            known = bool(address) and channel in members
            return {"seat": seat_of(members, channel, address), "seat_known": known,
                    # an actant of a namespace ABOVE this channel may seat here (runtime 108)
                    "can_seat": bool(address) and any(address in members.get(g, {}).get("actants", ())
                                                      for g in governors)}

        nodes: dict = {}
        by_channel: dict = {}

        def node(path: str, channel: Optional[int], named: bool, via: str) -> dict:
            if path not in nodes:
                nodes[path] = {"path": path, "name": path.rsplit("/", 1)[-1], "channel": channel,
                               "named": named, "via": via, "books": []}
            return nodes[path]

        def ensure_prefixes(path: str) -> None:
            # a path a record names, whose parents no node holds yet: the parents exist (a path says so) but
            # their channels are not known to this room
            p = _parent_path(path)
            while p != "/" and p not in nodes:
                node(p, None, True, "named by a child's path")
                p = _parent_path(p)

        def path_of(c: int, seen: tuple = ()) -> str:
            if c in by_channel:
                return by_channel[c]
            up = parent.get(c)
            # a cycle is something the chain forbids; it is never followed round
            base = "" if up is None or up in seen else path_of(up, seen + (c,))
            name = names.get(c)
            seg = name.rsplit("/", 1)[-1] if name else unnamed(c)
            path = base + "/" + seg
            if path in nodes and nodes[path]["channel"] not in (None, c):
                path = base + "/" + unnamed(c)      # two channels, one name: the second keeps its channel
            n = node(path, c, bool(name), "the chain" + (" · named by a record" if name else ""))
            n["channel"] = c
            n["chain"] = True                       # placed by the chain's parent pointers (not a record's word)
            if name and name != path:
                n["recorded_as"] = name             # a record's path the chain does not agree with — shown
            by_channel[c] = path
            return path

        unread: list = []
        svc_ok: set = set()        # books whose services I may see: an actant seat the chain proved (design §4, rule 5)
        for b in books:
            ch = _int_channel(b.get("channel"))
            row = _book_row(b)
            if ch in anc:
                row["placed"] = "chain"
                chain = anc[ch]
                row.update(seats(ch, chain))
                if address and (row["seat"] == "actant"
                                or any(address in members.get(g, {}).get("actants", ()) for g in chain)):
                    svc_ok.add(b.get("uuid"))
                if ch in own_ns:
                    # a namespace's own book: shown in its namespace
                    nodes[path_of(ch)]["books"].append(row)
                elif chain:
                    nodes[path_of(chain[0])]["books"].append(row)
                else:
                    node("/" + UNSORTED, None, False, "the chain places these in no namespace")["books"].append(row)
                continue
            row.update(seats(ch, []), placed="record")
            # the chain was not read for this book: place it only where a record names its namespace
            claim = claimed.get(b.get("uuid"))
            if claim:
                ensure_prefixes(claim)
                node(claim, None, True, "a record (the chain was not read)")["books"].append(row)
            else:
                unread.append(dict(row, why=failed.get(ch) or note or "its channel is not known"))

        # a namespace only a grant names: placed by the chain (its parents) and named by the grant's path
        for g in granted:
            if g["channel"] in anc:
                path_of(g["channel"])
        grant_seat = {g["channel"]: g.get("seat") for g in granted}
        # namespaces a record names that hold none of this room's books (one made with create_namespace): placed by
        # their path
        recorded = [(n.get("path"), _int_channel(n.get("channel"))) for n in h.get("namespaces") or []]
        for path, ch in recorded:
            if not isinstance(path, str) or not path.startswith("/") or path == "/":
                continue
            if ch and ch in by_channel:
                continue
            if path not in nodes:
                ensure_prefixes(path)
                node(path, ch, True, "a record")
            elif ch and nodes[path]["channel"] is None:
                # a node a book's record claim made first, with no channel: the reply says which channel it is, so
                # its own book's /lifecycle.yobj can be read for it
                nodes[path]["channel"] = ch
        for n in nodes.values():
            c = n.get("channel")
            n.update(seats(c, above(c) if c else []))
            if c in grant_seat and grant_seat[c] in ("actant", "listener"):
                # what the invite's grant says it was MEANT to seat: a claim, not a seat. It is always kept apart
                # (`granted_as`) and grants nothing: no seat, no write, no seating (`may_of`); the chain's member sets
                # are the only proof of a seat. Only `home_groups`' `invited` list and `your_folder` read it.
                n.update(granted_as=grant_seat[c])
                if not n.get("seat_known"):
                    # the chain's member sets were not read for it: shown in `unconfirmed` (unchanged)
                    n.update(invited_as=grant_seat[c])
        return {"nodes": nodes, "source": source, "note": note, "unread": unread,
                "failed": {str(k): v for k, v in failed.items()},
                "anc": anc, "parent": parent, "members": members, "address": address, "svc_ok": svc_ok,
                "ns_channels": sorted({c for chain in anc.values() for c in chain}
                                      | {n["channel"] for n in nodes.values() if isinstance(n.get("channel"), int)})}

    # -- archived work ----------------------------------------------------------------------------------
    def _hidden(self, archive: str, tree: dict) -> tuple:
        """`({book uuid: (record, namespace path)}, {namespace path: record})` — what is archived, by records the
        trust rule lets speak (`readingroom.lifecycle`). Empty when the chain was not read: without the chain the
        holding namespace of a book is not known, so nothing may hide it."""
        if self._states is None or tree.get("source") != SOURCE_CHAIN:
            return {}, {}
        try:
            states = self._states.states(archive, tree.get("ns_channels") or ())
        except Exception:  # noqa: BLE001 — a state that cannot be read hides nothing
            return {}, {}
        if not states:
            return {}, {}
        anc, parent = tree.get("anc") or {}, tree.get("parent") or {}
        books: dict = {}
        spaces: dict = {}
        for path, n in tree["nodes"].items():
            c = n.get("channel")
            if isinstance(c, int):
                rec = namespace_state(states, c, parent.get(c))
                if is_archived(rec):
                    spaces[path] = rec
            for b in n["books"]:
                chain = anc.get(b.get("channel")) or []
                if chain:
                    rec = trusted_child(states, chain[0], b.get("channel"), b.get("uuid"))
                    if is_archived(rec):
                        books[b.get("uuid")] = (rec, path)
        return books, spaces

    @staticmethod
    def _inside(nodes: dict, path: str, spaces) -> Optional[str]:
        """The archived namespace that hides the node at `path`, or None: the node itself when its own state says
        archived, else an archived namespace above it — but only when BOTH are placed by the chain. A record's word
        about where something sits never hides it (review round 1, B3)."""
        if path in spaces:
            return path
        if not (nodes.get(path) or {}).get("chain"):
            return None
        for s in spaces:
            if s != path and under(path, s) and (nodes.get(s) or {}).get("chain"):
                return s
        return None

    @classmethod
    def _book_hidden(cls, nodes: dict, path: str, book: dict, hidden: tuple) -> bool:
        """A book a DEFAULT listing leaves out: its holding namespace's book says it is archived, or the chain
        places it in an archived namespace. A book only a record places is never hidden."""
        if book.get("uuid") in hidden[0]:
            return True
        return book.get("placed") == "chain" and cls._inside(nodes, path, hidden[1]) is not None

    def archived_uuids(self, archive: str) -> frozenset:
        """Every held book a DEFAULT listing leaves out: archived itself, or in an archived namespace."""
        tree = self._tree(archive)
        hidden = self._hidden(archive, tree)
        nodes = tree["nodes"]
        return frozenset(b.get("uuid") for path, n in nodes.items() for b in n["books"]
                         if self._book_hidden(nodes, path, b, hidden))

    @classmethod
    def _children_of(cls, nodes: dict, parent: str, spaces=()) -> list:
        """The namespaces directly under `parent` that a DEFAULT listing shows: an archived one is left out."""
        depth = 0 if parent == "/" else parent.count("/")
        pre = parent.rstrip("/") + "/"
        return [n for p, n in nodes.items()
                if p.startswith(pre) and p.count("/") == depth + 1 and not cls._inside(nodes, p, spaces)]

    @classmethod
    def _shown_books(cls, nodes: dict, ns: dict, hidden: tuple) -> list:
        return [b for b in ns["books"] if not cls._book_hidden(nodes, ns["path"], b, hidden)]

    def _summary(self, nodes: dict, ns: dict, hidden: tuple = ({}, {})) -> dict:
        books = self._shown_books(nodes, ns, hidden)
        repos = [b for b in books if b["role"] == "repo"]
        kids = self._children_of(nodes, ns["path"], hidden[1])
        return {"path": ns["path"], "name": ns["name"], "channel": ns["channel"], "named": ns["named"],
                "seat": ns.get("seat"), "seat_known": bool(ns.get("seat_known")),
                "can_seat": bool(ns.get("can_seat")),
                "requestable": requestable(ns["path"]),
                "may": may_of(ns),
                "counts": {"repos": len(repos), "volumes": len(books) - len(repos), "namespaces": len(kids)},
                "has_children": bool(kids)}

    # -- services (design §4, §6 PR 3) ---------------------------------------------------------------
    def _with_services(self, archive: str, tree: dict, rows: list, memo: Optional[dict] = None) -> list:
        """`rows` (book rows) each given a `services` list, copied (the tree's rows are cached and shared). A copy
        shows only while the chain proved an ACTANT seat on its code book or a namespace above it: a removed seat, a
        listener (who gets no copy), an unconfirmed namespace or an unread chain shows none. `services_known` is
        False when the copies could not be read, so the page says so instead of drawing nothing."""
        ok = tree.get("svc_ok") or set()

        def code(r: dict) -> bool:
            return r.get("role") == "repo" or _is_code(r)       # tree rows say `role`, the home's rows are the holdings'

        want = [r for r in rows if code(r) and r.get("uuid") in ok]
        memo = memo if memo is not None else {}
        if want and self._services is not None and "by_book" not in memo:
            memo["by_book"], memo["known"] = {}, True      # one read of the copies per request, not one per row
            try:
                # scoped to the code books on this page: the reader opens only those books' copies
                for rec in self._services(archive, frozenset(r["uuid"] for r in want)) or []:
                    # a copy is matched on its SELF-DECLARED `code_book`, never on `project_uuid`; a malformed record
                    # (not a dict, no string code_book) is skipped and the others stand
                    if isinstance(rec, dict) and isinstance(rec.get("code_book"), str):
                        memo["by_book"].setdefault(rec["code_book"], []).append(rec)
            except Exception:  # noqa: BLE001 — a failed read of the copies must not cost the page
                memo["known"] = False
        by_book, known = memo.get("by_book", {}), memo.get("known", self._services is not None)
        out = []
        for r in rows:
            if not code(r):
                out.append(r)
                continue
            mine = sorted(by_book.get(r.get("uuid"), []) if r.get("uuid") in ok else [],
                          key=lambda x: (str(x.get("service") or ""), str(x.get("path") or "")))
            # every code-book row carries `services` (empty when not shown), so a page never falls back to another read
            out.append(dict(r, services=mine, services_known=known and self._services is not None))
        return out

    # -- the API's questions ---------------------------------------------------------------------------
    def children(self, archive: str, parent: Optional[str] = "/") -> dict:
        """The namespaces directly under `parent` — ONE level, the overview's unit of reading."""
        parent = normalize(parent)
        tree = self._tree(archive)
        nodes = tree["nodes"]
        if parent != "/" and parent not in nodes:
            raise NamespaceError(f"no namespace {parent} in {archive}")
        hidden = self._hidden(archive, tree)
        kids = [self._summary(nodes, n, hidden) for n in self._children_of(nodes, parent, hidden[1])]
        # (unsorted) last, the rest by name — a stable order the page can rely on
        kids.sort(key=lambda n: (n["name"] == UNSORTED, n["name"].lower()))
        out = {"archive": archive, "parent": parent, "source": tree["source"], "namespaces": kids,
               "address": tree.get("address")}
        if parent == "/":
            out.update({"note": tree["note"], "unread": tree["unread"]})
        return out

    def get(self, archive: str, path: str) -> dict:
        """One namespace, focused: its repos, its volumes, its sub-namespaces and your seat there."""
        path = normalize(path)
        if path == "/":
            return {"archive": archive, "path": "/", "root": True, **self.children(archive, "/")}
        tree = self._tree(archive)
        nodes = tree["nodes"]
        ns = nodes.get(path)
        if ns is None:
            raise NamespaceError(f"no namespace {path} in {archive}")
        hidden = self._hidden(archive, tree)
        out: dict[str, Any] = dict(self._summary(nodes, ns, hidden))
        kids = sorted((self._summary(nodes, n, hidden) for n in self._children_of(nodes, path, hidden[1])),
                      key=lambda n: n["name"].lower())
        books = self._with_services(archive, tree, self._shown_books(nodes, ns, hidden))
        out.update({"archive": archive, "source": tree["source"], "via": ns["via"],
                    "address": tree.get("address"),
                    "repos": [b for b in books if b["role"] == "repo"],
                    "volumes": [b for b in books if b["role"] == "volume"],
                    "namespaces": kids,
                    "breadcrumb": _breadcrumb(path)})
        if ns.get("recorded_as"):
            out["recorded_as"] = ns["recorded_as"]
        # PEOPLE TO PICK for "Seat someone…": the addresses the chain seats on this namespace's channel and the
        # namespaces above it (the department and the ones it sits in), with the seat each holds where
        out["people"] = self._people(tree, ns.get("channel"))
        inside = self._inside(nodes, path, hidden[1])
        if inside:
            # addressed directly: shown, and said to be archived (or inside an archived namespace)
            out["status"] = "archived"
            if inside != path:
                out["archived_namespace"] = inside
        return out

    @staticmethod
    def _people(tree: dict, channel: Optional[int]) -> list:
        if not isinstance(channel, int):
            return []
        members, parent = tree.get("members") or {}, tree.get("parent") or {}
        chans, c = [], channel
        while c is not None and c not in chans:
            chans.append(c)
            c = parent.get(c)
        seen: dict = {}
        for c in chans:
            m = members.get(c)
            if not m:
                continue
            for who in sorted(m["actants"]):
                seen.setdefault(who, {"address": who, "seats": []})["seats"].append({"channel": c, "seat": "actant"})
            for who in sorted(m["listeners"] - m["actants"]):
                seen.setdefault(who, {"address": who, "seats": []})["seats"].append({"channel": c,
                                                                                     "seat": "listener"})
        return list(seen.values())

    def snapshot(self, archive: str) -> dict:
        """Every namespace the tree knows, flat, for a view that reads the seats itself (`readingroom.departments`):
        `{namespaces: [{path, name, channel, named, archived, archived_in, parent}], source, note, address}`.
        `archived` is the tree's own rule (`_inside`): the namespace's own state says so, or one above it does."""
        tree = self._tree(archive)
        nodes = tree["nodes"]
        hidden = self._hidden(archive, tree)
        rows = []
        for path, n in sorted(nodes.items()):
            if path == "/" + UNSORTED or path == "/":
                continue
            inside = self._inside(nodes, path, hidden[1])
            rows.append({"path": path, "name": n["name"], "channel": n.get("channel"), "named": bool(n.get("named")),
                         "archived": inside is not None, "archived_in": inside, "parent": _parent_path(path)})
        return {"namespaces": rows, "source": tree["source"], "note": tree["note"], "address": tree.get("address")}

    def archived(self, archive: str, path: Optional[str] = "/") -> dict:
        """The Archived tab (plan O11): the archived books and namespaces at or under `path` this room can read,
        each with when and why (the record's `lifecycle_change`), and what "Activate" would ask for. The pages call
        this only when the tab is clicked."""
        path = normalize(path)
        tree = self._tree(archive)
        nodes = tree["nodes"]
        if path != "/" and path not in nodes:
            raise NamespaceError(f"no namespace {path} in {archive}")
        books, spaces = self._hidden(archive, tree)
        rows = []
        for uuid, (rec, where) in books.items():
            if not under(where, path):
                continue
            b = next((x for x in nodes[where]["books"] if x.get("uuid") == uuid), {})
            rows.append({"uuid": uuid, "label": b.get("label") or uuid, "channel": b.get("channel"),
                         "namespace": where, **change_of(rec),
                         "activate": {"kind": "activate", "target": uuid,
                                      "params": {"scope": "book", "book_uuid": uuid}}})
        rows.sort(key=lambda r: (str(r.get("archived_at") or ""), str(r.get("label"))), reverse=True)
        spaces_rows = []
        for p, rec in sorted(spaces.items()):
            if p == path or not under(p, path):
                continue
            spaces_rows.append({"path": p, "name": nodes[p]["name"], "channel": nodes[p]["channel"],
                                **change_of(rec), "requestable": requestable(p),
                                "activate": ({"kind": "activate", "target": p,
                                              "params": {"scope": "namespace", "path": p}}
                                             if requestable(p) else None)})
        spaces_rows.sort(key=lambda r: (str(r.get("archived_at") or ""), r["path"]), reverse=True)
        return {"archive": archive, "path": path, "source": tree["source"], "books": rows,
                "namespaces": spaces_rows,
                "note": ("Read from the namespace books this room holds a key for. A book or namespace whose state "
                         "cannot be read is shown as active."
                         + ("" if tree["source"] == SOURCE_CHAIN else
                            " The chain was not read here, so nothing is hidden and nothing is listed.")),
                }

    def _invites_pending(self, archive: str) -> bool:
        """Whether the invite's grants are still the accepted Packet 2's (see `JoinService.invite_grants_pending`). A read
        that fails, or no reader, is False."""
        if self._grants_pending is None:
            return False
        try:
            return self._grants_pending(archive) is True
        except Exception:  # noqa: BLE001 — no answer, no promise
            return False

    def home_groups(self, archive: str, holdings: dict, starred: Optional[Any] = None) -> dict:
        """THE HOME: the namespaces the person is SEATED in, starred first (namespaces-and-services design §1, §3).

        A namespace is listed when the person holds a seat on its own channel (actant or listener, read from the
        chain's member sets, or, where those were not read, from the invite grant that named it). A namespace only a
        grant names is listed with no book held in it. A seat on a namespace covers everything below it, so a
        child namespace is reached through its parent's page and is not listed again. Archived namespaces are left
        out (O11). Each group carries the held books the tree places directly in it, as before.

        `starred` is the set of channels the person starred (`RoomService.starred_channels`), or None when that read
        failed: nothing is sorted on a guess and `starred_known` says so. Books held outside every listed namespace
        (a book seat only, or the chain places them in no namespace) come back as `other`, never dropped.

        When the chain could not be read, seats are unknown: nothing is listed as the person's own. The namespaces a
        record places a held book in, and those an invite named, come back as `unconfirmed` (no seat claimed, no star).
        Returns `{groups, unconfirmed, invited, other, unread, source, note, address, starred_known}`; `invited` is
        additive (granted-but-unseated namespaces, see below)."""
        tree = self._tree(archive, holdings)
        hidden = self._hidden(archive, tree)
        nodes = tree["nodes"]
        chain_read = tree["source"] == SOURCE_CHAIN
        rows = {b.get("uuid"): b for b in self._flat_books(holdings)}
        stars = set(starred) if starred is not None else set()
        memo: dict = {}

        def full(b: dict, path: str) -> dict:
            row = {k: v for k, v in rows[b["uuid"]].items() if not k.startswith("_")}
            row.update(seat=b.get("seat"), seat_known=b.get("seat_known"), can_seat=b.get("can_seat"), namespace=path)
            return row

        shown_of: dict = {}
        for path, n in nodes.items():
            shown_of[path] = [b for b in n["books"]
                              if b.get("uuid") in rows and not self._book_hidden(nodes, path, b, hidden)]
        groups = []
        for path, n in nodes.items():
            if path == "/" + UNSORTED or self._inside(nodes, path, hidden[1]) is not None:
                continue
            if n.get("seat") not in ("actant", "listener"):
                continue                       # only a seat the chain's member sets proved lists a namespace
            shown = self._with_services(archive, tree, sorted((full(b, path) for b in shown_of[path]),
                                                              key=lambda r: str(r.get("label") or "")), memo)
            ch = n.get("channel")
            groups.append({"path": path, "name": n["name"], "channel": ch, "named": n["named"],
                           "seat": n.get("seat"), "seat_known": bool(n.get("seat_known")),
                           "can_seat": bool(n.get("can_seat")),
                           "starred": bool(isinstance(ch, int) and ch in stars),
                           "counts": {"books": len(shown),
                                      "namespaces": len(self._children_of(nodes, path, hidden[1]))},
                           "books": shown})
        groups.sort(key=lambda g: (not g["starred"], g["path"].lower()))
        listed = [g["path"] for g in groups]
        # NOT CONFIRMED: namespaces the chain did not prove a seat on. A held book a record places there (the chain
        # was not read) or an invite that named the namespace (its member sets were not read). Shown apart, with no
        # seat claimed and no star, never as the person's own.
        unconfirmed = []
        for path, n in nodes.items():
            if path in listed or path == "/" + UNSORTED or self._inside(nodes, path, hidden[1]) is not None:
                continue
            if (not chain_read and shown_of[path]) or n.get("invited_as"):
                unconfirmed.append({"path": path, "name": n["name"], "channel": n.get("channel"),
                                    "invited_as": n.get("invited_as"),
                                    "books": self._with_services(
                                        archive, tree, sorted((full(b, path) for b in shown_of[path]),
                                                              key=lambda r: str(r.get("label") or "")), memo)})
        unconfirmed.sort(key=lambda g: g["path"].lower())
        unc = {u["path"] for u in unconfirmed}
        # INVITED: namespaces an invite's grant names that the person holds no seat on, WHATEVER the chain's member sets
        # said, and ONLY while the grants are the accepted Packet 2's (`_invites_pending`: once register kept them, a
        # removed seat cannot be told from one not given yet). The window "joined, invite names the folder, seat not given yet"). Additive: it changes no other list
        # (`unconfirmed`, `other` and the groups are exactly as before) and claims nothing; `seat_known` says whether the
        # chain was asked, so a reader can tell "asked, and no seat" from "not asked".
        invited = [] if not self._invites_pending(archive) else [{"path": path, "name": n["name"], "channel": n.get("channel"), "granted_as": n["granted_as"],
                    "seat": n.get("seat"), "seat_known": bool(n.get("seat_known"))}
                   for path, n in sorted(nodes.items(), key=lambda kv: kv[0].lower())
                   if n.get("granted_as") and path not in listed and path != "/" + UNSORTED
                   and self._inside(nodes, path, hidden[1]) is None]
        other, placed = [], set()
        for path, n in nodes.items():
            if path in listed or path in unc or any(path.startswith(p.rstrip("/") + "/") for p in listed):
                continue                       # in a listed namespace, or below one: its page shows it
            for b in shown_of[path]:
                placed.add(b["uuid"])
                why = ("the chain places it in no namespace" if path == "/" + UNSORTED
                       else "you hold a seat on this book, not on its namespace")
                other.append(dict(self._with_services(archive, tree, [full(b, path)], memo)[0], why=why))
        other.sort(key=lambda r: str(r.get("label") or ""))
        unread = []
        for u in tree["unread"]:
            if u.get("uuid") in rows:
                row = {k: v for k, v in rows[u["uuid"]].items() if not k.startswith("_")}
                unread.append(dict(self._with_services(archive, tree, [row], memo)[0], why=u.get("why")))
        return {"groups": groups, "unconfirmed": unconfirmed, "invited": invited, "other": other, "unread": unread, "source": tree["source"], "note": tree["note"],
                "address": tree.get("address"), "starred_known": starred is not None}

    def writes_somewhere(self, archive: str, holdings: Optional[dict] = None) -> Optional[bool]:
        """Whether the person holds an ACTANT seat on any namespace of this archive, ARCHIVED ONES INCLUDED (an
        archived namespace keeps its seats, O11; the home only stops listing it). None when the chain was not read,
        so seats are unknown. Read from the same cached tree the home groups by ("Try mnembyte", hosting §1a)."""
        tree = self._tree(archive, holdings)
        if tree.get("source") != SOURCE_CHAIN:
            return None
        return any(n.get("seat") == "actant" for p, n in tree["nodes"].items() if p != "/" + UNSORTED)

    def place(self, archive: str, channel: Optional[int]) -> Optional[dict]:
        """What the seat actions need about one channel the tree knows (a namespace or a held book): its path, the
        namespace channels above it, whether the person may seat there, and the chain's member sets read for it and
        the namespaces above. None when the tree does not place it on the chain."""
        ch = _int_channel(channel)
        if ch is None:
            return None
        tree = self._tree(archive)
        members = tree.get("members") or {}
        for path, n in tree["nodes"].items():
            if n.get("channel") == ch:
                govs, up = [], (tree.get("parent") or {}).get(ch)
                while up is not None and up not in govs and up != ch:
                    govs.append(up)
                    up = (tree.get("parent") or {}).get(up)
                return {"kind": "namespace", "path": path, "channel": ch, "label": path, "governors": govs,
                        "seat": n.get("seat"), "can_seat": bool(n.get("can_seat")), "members": members,
                        "address": tree.get("address"), "source": tree["source"]}
        for path, n in tree["nodes"].items():
            for b in n["books"]:
                if b.get("channel") == ch:
                    return {"kind": "book", "path": path, "channel": ch, "label": b.get("label") or b.get("uuid"),
                            "uuid": b.get("uuid"), "governors": list((tree.get("anc") or {}).get(ch) or []),
                            "seat": b.get("seat"), "can_seat": bool(b.get("can_seat")), "members": members,
                            "address": tree.get("address"), "source": tree["source"]}
        return None

    def namespace_of(self, archive: str, channel: Optional[int]) -> Optional[dict]:
        """`{path, channel, source, named}` of the namespace the tree places a held book's `channel` directly in —
        None when it is in no namespace on chain, or when its place is not known. Archived or not: a book addressed
        directly is always placed."""
        ch = _int_channel(channel)
        if ch is None:
            return None
        tree = self._tree(archive)
        for n in tree["nodes"].values():
            if n["path"] != "/" + UNSORTED and any(b.get("channel") == ch for b in n["books"]):
                return {"path": n["path"], "channel": n["channel"], "source": tree["source"],
                        "named": n["named"]}
        return None


def _breadcrumb(path: str) -> list:
    segs = [s for s in path.split("/") if s]
    return [{"name": "/", "path": "/"}] + [
        {"name": s, "path": "/" + "/".join(segs[: i + 1])} for i, s in enumerate(segs)]
