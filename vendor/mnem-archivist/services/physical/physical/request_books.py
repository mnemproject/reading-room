"""The operators' OWN request books of an archive, read where they are recorded: the custodian's ch1
(docs/design/request-books-post-quantum.md, RB2c).

Every check that asks "is this a request book?" reads this list ITSELF, beside the shared request book its caller names. A
list handed in by each caller would leave a book unprotected wherever one caller forgot it. What cannot be read RAISES:
a check that took "could not read" for "nobody has one" would hand out somebody's correspondence.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

#: `(genesis, channel, root)` → the list. A root names one exact state of ch1, so an entry is never stale.
_READ: dict = {}


#: The one address besides an operator and the custodian that may be on operators' OWN request books, to READ them: a hosted
#: archive's console signs its reads with a service key, never the custodian's. It is this hand's own
#: setting, never a caller's word. Unset (a self-hosted archive): nobody else is let on.
READER_ENV = "MNEM_REQUEST_BOOK_READER"


def request_book_reader() -> tuple[Optional[str], Optional[str]]:
    """`(address, problem)`: the address in the spelling the chain gives back (ss58 prefix 42), whatever prefix it was
    set in. A setting that is no address is a `problem`, never "unset": a join that ignored it would make a book nobody
    reads."""
    said = (os.environ.get(READER_ENV) or "").strip()
    if not said:
        return None, None
    try:
        from scalecodec.utils.ss58 import ss58_decode, ss58_encode
        key = ss58_decode(said)
        if len(key) != 64:
            raise ValueError("not an account")
        return ss58_encode(key, ss58_format=42), None
    except Exception:  # noqa: BLE001
        return None, f"{READER_ENV} is not an address ({said[:60]!r}): nobody would read a new operator's request book"


def request_book_before(rotated: list, operator: str) -> Optional[str]:
    """The rotated address that had its own request book and whose place `operator` took, however many rotations ago; or
    None. `rotated`: ch1's rotated seats. That book is never passed on, so `operator` needs one."""
    seen, turn = {operator}, [operator]
    while turn:
        who = turn.pop()
        for seat in rotated:
            before = seat.get("operator_address")
            if seat.get("rotated_to") == who and before not in seen:
                if seat.get("request_book"):
                    return before
                seen.add(before)
                turn.append(before)
    return None


def ch1_channel(stack: Any, named: Any = None, custodian: Any = None) -> int:
    """The custodian's ch1, where every seat is filed: the channel the deployment names for it (`named`), which the
    chain's pointer must agree with when there is one; else the pointer alone. The pointer is `custodian`'s (the hand's
    own address), or the escrow custodian's. A seat is filed in the NAMED ch1 whatever the pointer says, so a missing or
    a different pointer is never "nobody has a book of their own": RAISES when the two disagree or neither is there."""
    escrowed = getattr(getattr(stack, "escrow", None), "custodian", None)
    pointer = next((int(c) for c in (stack.mnembook.principal_channel_of(who)
                                     for who in dict.fromkeys((custodian, escrowed)) if who) if c), None)
    if named:
        if pointer and pointer != int(named):
            raise LookupError(f"the custodian's principal book is named as channel {int(named)}, and the chain points at "
                              f"{pointer}")
        return int(named)
    if not pointer:
        raise LookupError("neither the deployment nor the chain names the custodian's principal book")
    return pointer


SEAT_STATES = ("active", "rotated")


def seats_at(book: Any, root: str, states: tuple = SEAT_STATES) -> list[tuple[str, dict]]:
    """Every operator seat of ch1 at `root`, as `PrincipalBook._all_operator_seats` lists them, reading the `/members` folder
    alone (of it, only the folders of `states`). ch1 is the whole ledger: rebuilding all of it for a few dozen seats took
    thousands of reads and a minute on a live archive, before every join. Each step is the content address the one above it
    names, so it is as sure as a full load. RAISES when any of it cannot be read, or is listed without its address: only a
    root that lists no `/members` has no seats."""
    from content import navigate

    from .app_role import MEMBERS_FOLDER
    if not root:
        raise LookupError("the custodian's principal book has no anchored root")
    store, members = book._tree.store, f"/{MEMBERS_FOLDER}"

    def listed(folders: list) -> list:
        """What `folders` hold, read side by side; a gateway is asked for leave once for all of them, not once each."""
        navigate._prefetch(store, folders)
        return [c for some in navigate.pmap(lambda kuri: navigate.children(store, kuri), folders) for c in some]

    def addressed(children: list) -> list:
        for c in children:
            if not c.kuri:
                raise LookupError(f"/{c.label.strip('/')} is listed without its address")
        return children

    top = addressed([c for c in listed([root]) if c.is_folder and "/" + c.label.strip("/") == members])
    wanted = {f"{members}/{state}" for state in states}
    level = addressed([c for c in listed([c.kuri for c in top]) if c.is_folder and "/" + c.label.strip("/") in wanted])
    leaves = []
    while level:
        below = addressed(listed([c.kuri for c in level]))
        leaves += [(c.label, c.kuri) for c in below if not c.is_folder and c.label.endswith(".yobj")]
        level = [c for c in below if c.is_folder]
    leaves.sort()
    seats = [(state, kuri) for state in states for path, kuri in leaves if path.startswith(f"{members}/{state}/")]
    navigate._prefetch(store, [kuri for _state, kuri in seats])
    return list(zip((state for state, _kuri in seats),
                    navigate.pmap(lambda seat: json.loads(book.retrieve_leaf(seat[1])), seats)))


def own_request_books(stack: Any, named: Any = None, custodian: Any = None) -> list[dict]:
    """`PrincipalBook.operator_request_books` of the custodian's ch1 (`ch1_channel`), at its ANCHORED root, over the RAW
    bootstrap stack. RAISES when ch1 cannot be told, has no anchored root, cannot be opened, or lists a book that cannot
    be read, or whose uuid and channel are two different books: a check that matches on one half would leave the other
    open."""
    from content.book_id import book_uuid

    channel, client = ch1_channel(stack, named, custodian), stack.mnembook
    genesis, root = client.genesis_hash(), client.channel_custodian_metadata(channel)
    if not root:
        raise LookupError(f"the custodian's principal book (channel {channel}) has no anchored root")
    found = _READ.get((genesis, channel, root))
    if found is None:
        uuid = book_uuid(genesis, channel)
        book = stack.conversation_book(uuid, channel, key=stack.key_for(uuid))
        found = book.request_books_of(seats_at(book, root))
        torn = next((b for b in found if b["uuid"] != book_uuid(genesis, b["channel"])), None)
        if torn:
            raise LookupError(f"the request book recorded for {torn['operator_address']} names channel {torn['channel']} "
                              f"and a uuid that is not that channel's")
        if len(_READ) >= 32:
            _READ.clear()
        _READ[(genesis, channel, root)] = found
    return [dict(b) for b in found]


def whoami_move_refusal(store: Any, root: Optional[str], read: Any, whoami: dict) -> Optional[str]:
    """Why filing `whoami` would send its operator to another request book than the `/whoami.yobj` on file at `root` names, or
    None. An operator files their asks where their whoami says, so a re-file with the shared book's coordinates typed in
    would quietly send one with their own book back to the shared one. `read()` returns the leaf unsealed. A leaf that is
    there and cannot be read is a refusal too."""
    import json

    from content import navigate
    from content.whoami import WHOAMI_PATH
    if not root:
        return None
    try:
        kuri = navigate.resolve(store, root, WHOAMI_PATH)
    except navigate.NotInTree:
        return None
    try:
        try:
            current = json.loads(bytes(store.get(kuri)))                     # an old whoami may have been filed public
        except ValueError:
            current = None
        if not (isinstance(current, dict) and "operator_address" in current):
            current = json.loads(bytes(read()))
    except Exception as exc:  # noqa: BLE001
        return f"the whoami on file could not be read ({type(exc).__name__}) to tell which request book it names"
    try:
        old = (current["custodian"]["request_book"], int(current["custodian"]["request_channel"]))
    except (KeyError, TypeError, ValueError):
        return "the whoami on file names no request book, so it cannot be compared"
    new = (whoami["custodian"]["request_book"], int(whoami["custodian"]["request_channel"]))
    if old == new:
        return None
    return (f"the whoami on file names request book {old[0]} (channel {old[1]}) and this one names {new[0]} (channel "
            f"{new[1]}), so the operator would file their asks somewhere else")


class ChainView:
    """What the chain says about the request books on record. The records alone cannot tell a typo from a book, nor show a
    book nobody recorded. Reads only.

    `proved` and `claimed` say what channels are, `{channel: what}`. PROVED is what the chain or the keyring shows (ch1, an
    escrow home). CLAIMED is what a caller, a seat or a registration says, and each of those can be wrong: a claim makes a
    record suspect, and never makes a book that exists safe to forget."""

    def __init__(self, stack: Any, ledger: Any, *, custodian: str, proved: dict, claimed: dict):
        self.mb, self.custodian, self._ledger = stack.mnembook, custodian, ledger
        self._ours = {custodian, getattr(getattr(stack, "escrow", None), "custodian", None)}      # who `grant` lets on too
        self.reader, self.reader_problem = request_book_reader()
        self._channels = self.mb.channels_snapshot()
        self._proved = {int(c): what for c, what in proved.items() if c}
        self._known = {**{int(c): what for c, what in claimed.items() if c}, **self._proved}
        # An address points its OWN principal channel wherever it writes, so a pointer is shown and never believed.
        self._pointers: dict = {}
        for who, ch in (self.mb.principal_channels_snapshot() or {}).items():
            self._pointers.setdefault(int(ch), []).append(who)
        for _state, seat in ledger._all_operator_seats():
            if seat.get("principal_channel"):
                self._known.setdefault(int(seat["principal_channel"]), f"the principal book of {seat.get('operator_address')}")
        for reg in ledger.list_book_registrations():
            if reg.get("channel_id"):
                self._known.setdefault(int(reg["channel_id"]), f"the registered book {reg.get('book_uuid')}")

    def explained(self, channel: Any) -> Optional[str]:
        """What `channel` is known to be, other than an operator's own request book; None when nothing says."""
        if type(channel) is not int or channel not in self._channels:
            return "no channel on the chain"
        return self._known.get(channel) or ("a namespace" if self.mb.is_namespace(channel) else None)

    def pair_problem(self, uuid: Any, channel: Any, operator: Any, *, principal: bool = False) -> Optional[str]:
        """Why `(uuid, channel)` cannot be `operator`'s own request book, or None. `principal`: their PRINCIPAL book
        instead, which their seat may name already and which may sit under a namespace (`governed_by_others`)."""
        from content.book_id import book_uuid
        what = self.explained(channel)
        if what and not (principal and what == f"the principal book of {operator}"):
            return f"channel {channel} is {what}"
        if uuid != book_uuid(self.mb.genesis_hash(), channel):
            return f"channel {channel} does not hold the book {uuid}"
        if self.mb.channel_configurator_of(channel) != self.custodian:
            return f"channel {channel} is not configured by the custodian"
        parent = self.mb.channel_parent(channel) if self.mb.supports_namespaces() else None
        if parent is not None and (not principal or self.governed_by_others(channel)):
            # whoever writes to the namespace governs every channel below it
            return f"channel {channel} sits under the namespace on channel {parent}"
        others = [a for a in self.seated(channel) if a != operator and a not in self._ours
                  and (principal or a != self.reader or a in self.writers(channel))]        # the reader reads, no more
        if others:
            return f"channel {channel} is open to {', '.join(others)}"
        return None

    def governed_by_others(self, channel: int) -> bool:
        """Does anybody but the custodian write to, or configure, a namespace above `channel`? `/directory`, where a join puts principal
        books, is the one place where that is by design. RAISES when it cannot be told."""
        from .system_namespaces import DIRECTORY_NAMESPACE, resolve_namespace
        directory, seen = resolve_namespace(self.mb, self._ledger, DIRECTORY_NAMESPACE)[0], {channel}
        above = self.mb.channel_parent(channel)
        while above is not None and above != directory:
            if above in seen or {*self.mb.channel_actants(above), self.mb.channel_configurator_of(above)} - self._ours:
                return True
            seen.add(above)
            above = self.mb.channel_parent(above)
        return False

    def seated(self, channel: Any) -> list[str]:
        """Every address that may read or write `channel`."""
        row = self._channels.get(channel) or {}
        return sorted({*(row.get("actants") or ()), *(row.get("listeners") or ())})

    def writers(self, channel: Any) -> list[str]:
        return sorted((self._channels.get(channel) or {}).get("actants") or ())

    def unread_by_reader(self, channel: Any) -> bool:
        """Is there a service that reads the request books, and is it not on this one? Then nobody sees what is asked there."""
        return self.reader is not None and self.reader not in self._ours and self.reader not in ((self._channels.get(channel) or {}).get("listeners") or ())

    def names(self, field: str, value: Any) -> Optional[int]:
        """The channel on the chain that a seat's `request_book` / `request_channel` value names, or None."""
        from content.book_id import book_uuid
        if field == "request_channel":
            return value if type(value) is int and value in self._channels else None
        genesis, uuid = self.mb.genesis_hash(), str(value).strip().lower()
        return next((c for c in self._channels if book_uuid(genesis, c) == uuid), None)

    def ours(self, channel: int) -> bool:
        """Is `channel` the custodian's, and not PROVED to be something other than a request book? A record that names
        such a channel may be the only word of a request book, whatever a claim says of it."""
        return channel not in self._proved and self.custodian in (
            self._channels[channel].get("custodian"), self.mb.channel_configurator_of(channel))

    def unexplained(self, listed: set, *, writer: Optional[str] = None) -> list[dict]:
        """The custodian's channels that nothing accounts for and no seat lists: where a request book somebody forgot to
        record would show. It is a list to LOOK at, not of request books. `writer`: only the channels this address writes
        to; asked first, from the snapshot, because what follows reads the chain once or twice for EACH channel."""
        return [{"channel": c, "writers": sorted(row["actants"]), "principal_channel_of": sorted(self._pointers.get(c, []))}
                for c, row in sorted(self._channels.items())
                if c not in listed and (writer is None or writer in row["actants"]) and self.explained(c) is None
                and self.custodian in (row.get("custodian"), self.mb.channel_configurator_of(c))]


__all__ = ["ChainView", "ch1_channel", "own_request_books", "request_book_before"]
