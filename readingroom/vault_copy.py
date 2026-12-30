"""The one door to the copies of the person's own records: in the operator vault, and beside them in the room.

THE RULE: a copy is replaced or removed only by a version of the book that is PROVABLY LATER than the one it was read at. What the
room remembers (asker.py), a read that failed, an index that is behind and a chain that sleeps leave it as it is. The clock proves nothing.
Any of these proves the order (`_later`): the chain, which says now that this is its root; both commits' numbers; the earlier
version, found in the later commit's own history.

`write_actant`, `write_whoami` and the removal of a copy are in this file and nowhere else in the room (tests/test_vault_copy.py),
so that a later caller cannot go around the rule."""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import time
from typing import Any, Callable, NamedTuple, Optional

from .chain_awake import chain_only

ACTANT = "actant.json"
DIRECTORY = "directory-identity.json"
#: beside the copies: the newest version one was kept from, so that a copy that was removed is not brought back by an older one,
#: and the numbers of the commits seen. Every room and terminal on this vault reads the same one
STATE = "own-book-versions.json"
NUMBERS_KEPT = 200
#: commits walked back to find a version whose number is not known. Past them the order is not known, unless the chain says it
WALK = 60
#: how long an answer stands, for one copy and the versions it was about: a page is not to ask it again each time
HELD = 60.0
#: how long the chain has to answer, and how long one that did not is left alone
CHAIN_SECONDS, SILENT = 4.0, 60.0


class Live(NamedTuple):
    """A version of the book as it was just read. `commit` and `seq` are the commit's that made it; None when not said."""
    book: str
    root: str
    commit: Optional[str] = None
    seq: Optional[int] = None


def _own(books: Any) -> Any:
    """The room's own book service: the front page's stand-ins (front._Live) answer `head` from what is remembered."""
    while "_real" in getattr(books, "__dict__", {}):
        books = books.__dict__["_real"]
    return books


def read_live(books: Any, archive: str, book: str) -> Optional[Live]:
    """Ask the index now. None when it did not answer or has no version of the book."""
    books = _own(books)
    try:
        got = books.head(archive, book) or {}
    except Exception:  # noqa: BLE001 — a failed read says nothing
        return None
    root, head = got.get("root_kuri"), got.get("head") or {}
    if not isinstance(root, str) or not root:
        return None
    if got.get("head_behind") or head.get("root_kuri") not in (None, root):
        head = {}                           # the commit of another version
    seq, commit = head.get("seq"), head.get("commit_kuri")
    return Live(book, root, commit if isinstance(commit, str) and commit else None, seq if type(seq) is int else None)


def asked_once(books: Any, archive: str) -> Callable[[], Optional[Live]]:
    """`read_live` of the person's own book for several copies that are looked at together: one answer for all."""
    said: list = []

    def look() -> Optional[Live]:
        if not said:
            said.append(read_live(books, archive, books.principal_book(archive)["book"]))
        return said[0]
    return look


def hold(books: Any, path: str, roots: tuple) -> None:
    """The index was just asked about this copy, while the book was seen at one of `roots`. The last one is what it gave, if anything."""
    _own(books).__dict__.setdefault("_asked_about", {})[path] = (roots, time.monotonic() + HELD)


def held(books: Any, path: str, root: str) -> Optional[str]:
    """None: it may be asked. Else the version it gave: a copy of another one may not be the latest."""
    roots, until = _own(books).__dict__.get("_asked_about", {}).get(path, ((), 0.0))
    return roots[-1] if root in roots and time.monotonic() < until else None


# ---------------------------------------------------------------- which version is the later one

def _chain_root(books: Any, archive: str, book: str) -> Optional[str]:
    """The root the chain itself gives now, without waking it; None when it cannot say. Never the index in its place, and never a
    node that is still catching up: it gives an older one. A page waits for this, so a node that is silent is given
    `CHAIN_SECONDS`, and is not asked again for `SILENT`."""
    from mnembook.relay_client import RelayMnembook

    from .identity import DialTimeout, _Dialer
    kept: dict = {}
    try:
        if not books.awake.look(archive).awake:
            return None
        kl, _ = books.worktree(archive, book)
        node = kl.origin_stack.mnembook
        # on the client itself: when the person changes to another door, that one starts afresh
        kept = getattr(node, "__dict__", kept)
        if time.monotonic() < kept.get("_room_silent", 0):
            return None
        rpc = None if isinstance(node, RelayMnembook) else getattr(getattr(node, "_client", None), "rpc_request", None)

        def ask() -> Optional[str]:
            # first: a node that ends catching up between the two would give an old root and then say that it is done
            if rpc and (rpc("system_health", []) or {})["result"]["isSyncing"] is not False:
                return None
            with chain_only():
                return kl.root_kuri
        context = contextvars.copy_context()            # the identity this request was pinned to goes along to the thread
        return kept.setdefault("_room_dial", _Dialer(8))(lambda: context.run(ask), CHAIN_SECONDS)
    except DialTimeout:
        kept["_room_silent"] = time.monotonic() + SILENT
        return None
    except Exception:  # noqa: BLE001 — not read: nothing is proved
        return None


def _in_history(books: Any, archive: str, live: Live, root: str) -> Optional[bool]:
    """Whether an earlier commit of `live`'s own history had this root. None when it could not be read."""
    try:
        store, kuri = books.worktree(archive, live.book)[0]._proxy_store(), live.commit          # noqa: SLF001
        for step in range(WALK):
            commit = json.loads(bytes(store.get(kuri)).decode("utf-8"))
            if commit.get("ytype") != "/ytypes/commit/" or (step == 0 and commit.get("root_kuri") != live.root):
                return False
            if step and commit.get("root_kuri") == root:
                return True
            kuri = commit.get("previous_commit_kuri")
            if not kuri:
                return False
    except Exception:  # noqa: BLE001 — asked again the next time
        return None
    return False


def _later(books: Any, archive: str, live: Live, root: str, numbers: dict, chain: Optional[str]) -> bool:
    """Whether `live` is the same version as `root`, or a later one. False when that is not known. `chain` is `_chain_root`, read
    after the copies were. It comes before the numbers: when a custodian puts a book back to an earlier version, they go back too."""
    if live.root == root:
        return True
    if chain in (live.root, root):
        return chain == live.root
    if live.root in numbers and numbers[live.root] is None:
        return False                        # given up when the book was put back: only the chain can bring it again
    if live.seq is not None and type(numbers.get(root)) is int:
        return live.seq > numbers[root]
    said = books.__dict__.setdefault("_not_later", set())
    if live.commit is None or (live.commit, root) in said:
        return False
    found = _in_history(books, archive, live, root)
    if found is False:                      # looked for once: a page asks again and again while an index is behind
        said.add((live.commit, root))
    return found is True


# ---------------------------------------------------------------- the copies

def _json(path: Optional[str]) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


class _Vault(NamedTuple):
    """This seat's folder in the operator vault; `ident` None when there is none. The room never creates one."""
    root: str
    archive: str
    ident: Optional[str]

    def path(self, name: str) -> Optional[str]:
        from content import operator_vault as ov
        return os.path.join(ov.identity_dir(self.root, self.archive, self.ident), name) if self.ident else None


def _vault(books: Any, archive: str) -> Optional[_Vault]:
    try:
        from content import operator_vault as ov
        root = books.join._vault_root()
        if not hasattr(ov, "write_local_md") or not os.path.isdir(ov.deployment_dir(root, archive)):
            return None                     # an archivist from before C11, or no folder: nothing to keep a copy in
        mine = books.join.address(archive)
        try:
            return _Vault(root, archive, ov.identity_for_address(root, archive, mine) if mine else None)
        except ov.VaultError:
            return _Vault(root, archive, None)
    except Exception:  # noqa: BLE001 — the vault's side is a convenience, and never fails the room's
        return None


class _State:
    """`{book, newest: root, numbers: {root: seq}}`, in the vault beside the copies, else in the room's folder for this seat."""

    def __init__(self, books: Any, archive: str, vault: Optional[_Vault], book: str):
        self.vault, self.book = vault if vault and vault.ident else None, book
        self.path = os.path.join(books.join.workspace(archive), STATE)
        if self.vault:
            from content import operator_vault as ov
            self.path = os.path.join(ov.state_dir(*self.vault), STATE)
        got = _json(self.path)
        # of another book (the seat was moved), or damaged: nothing is known, and the copies' own versions stand
        ok = isinstance(got, dict) and got.get("book") == book and isinstance(got.get("numbers"), dict)
        self.newest = got["newest"] if ok and isinstance(got.get("newest"), str) else None
        self.numbers = dict(got["numbers"]) if ok else {}

    def used(self, live: Live) -> None:
        if self.newest == live.root and (live.seq is None or self.numbers.get(live.root) == live.seq):
            return
        known = [n for n in (live.seq, self.numbers.pop(live.root, None)) if type(n) is int]
        if not known:                       # it may be an earlier version that the book was put back to: which ones came after is not known
            self.numbers = dict.fromkeys(self.numbers)
        else:
            seq = max(known)                # a book can come back to a root
            # a higher number on what came before: the book was put back to an earlier version, and those were given up
            self.numbers = {r: n if type(n) is int and n <= seq else None for r, n in self.numbers.items()}
            self.numbers[live.root] = seq
        data = {"book": self.book, "newest": live.root, "numbers": dict(list(self.numbers.items())[-NUMBERS_KEPT:])}
        with contextlib.suppress(OSError):  # without it the order is looked for again; no reason for a page to fail
            if self.vault:
                from content import operator_vault as ov
                ov.write_state(*self.vault, STATE, data)
            else:
                from content.keyring import atomic_write_text
                atomic_write_text(self.path, json.dumps(data), mode=0o600)


def _replace(books: Any, archive: str, live: Any, vault: Optional[_Vault], roots: Callable[[], set], write: Callable[[], None]) -> bool:
    """`write`, when `live` is as late as every version in `roots()`. The proof may read the network, so it is made outside the lock;
    if a copy changed meanwhile it is made again."""
    if type(live) is not Live:
        return False
    workspace = books.join.workspace(archive)
    for _ in range(3):
        state = _State(books, archive, vault, live.book)
        there = {r for r in {*roots(), state.newest} if isinstance(r, str) and r}
        chain = _chain_root(books, archive, live.book) if there - {live.root} else None
        if not all(_later(books, archive, live, r, state.numbers, chain) for r in there):
            return False
        with books.join._identity_lock(archive):
            state = _State(books, archive, vault, live.book)
            if books.join.workspace(archive) != workspace:
                return False                # another identity became the active one
            if {r for r in {*roots(), state.newest} if isinstance(r, str) and r} != there:
                continue
            write()
            state.used(live)
            return True
    return False


def _gone(books: Any, archive: str, live: Live, path: Any) -> bool:
    """The book's own list at that version does not have this record. The archivist's "not in the tree" also means a folder that
    could not be read as one, and a shortcut to another book: neither says that the record was taken back."""
    try:
        from content.navigate import list_folder
        store = books.worktree(archive, live.book)[0]._proxy_store()                             # noqa: SLF001
        names = {c.label.rstrip("/").rsplit("/", 1)[-1] for c in list_folder(store, live.root, "/")}
        return bool(names) and str(path).strip("/") not in names
    except Exception:  # noqa: BLE001 — not read: nothing is proved
        return False


def keep(books: Any, archive: str, live: Any, path: str, cache: dict, name: str, record: Any) -> bool:
    """Keep `cache` at `path`, this room's own copy, and `record` in the vault as `name` (None: it is gone or was refused, and the
    vault's copy goes too). False, with nothing written anywhere, when `live`, the version it was read at, is not provably as late
    as what is there, is not the version `cache` was read at, or is another book's. A record that was refused says why in
    `cache["error"]`; one that is gone is looked for. The vault's side is best effort and never fails the room's."""
    from content.keyring import atomic_write_text
    books, source = _own(books), cache.get("source") or {}
    if type(live) is not Live or cache.get("root_kuri") != live.root or source.get("book") != live.book \
            or live.book != (books.principal_book(archive) or {}).get("book"):
        return False
    if record is None and not cache.get("error") and not _gone(books, archive, live, source.get("path")):
        return False
    vault = _vault(books, archive)
    there = vault.path(name) if vault else None

    def root_of(p: Optional[str]) -> Any:
        got = _json(p)
        src = got.get("source") if isinstance(got, dict) else None
        # a copy from another book is not a version of this one: the seat was moved
        return got.get("root_kuri") if isinstance(src, dict) and src.get("book") == getattr(live, "book", None) else None

    def write() -> None:
        atomic_write_text(path, json.dumps(cache, indent=2), mode=0o600)
        if not vault:
            return
        try:
            from content import operator_vault as ov
            stamp = {k: cache.get(k) for k in ("source", "root_kuri", "fetched_at")}
            if there and record is None:
                if os.path.exists(there):
                    os.remove(there)
            elif there and name == DIRECTORY:
                atomic_write_text(there, json.dumps({"record": record, **stamp}, indent=2), mode=0o600)
            elif there:
                ov.write_actant(vault.root, archive, vault.ident, record, **stamp)
            if name == ACTANT:
                ov.refresh_local_md(vault.root)
        except Exception:  # noqa: BLE001 — the vault's map is a convenience; the room's own copy is written
            pass
    return _replace(books, archive, live, vault, lambda: {root_of(path), root_of(there)}, write)


def lost(books: Any, archive: str, name: str) -> bool:
    """Whether the vault has a place for this copy and the copy is not there."""
    vault = _vault(books, archive)
    there = vault.path(name) if vault else None
    return bool(there) and not os.path.exists(there)


def keep_whoami(books: Any, archive: str, root: str, ident: str, whoami: dict, read_at: Optional[str]) -> bool:
    """The same for the whoami, read from the book at `read_at`. It is never removed."""
    from content import operator_vault as ov
    books = _own(books)
    pb = books.principal_book(archive)
    if not pb or not read_at:
        return False

    def there() -> tuple:
        try:
            who, stamp = ov.read_whoami(root, archive, ident)
            return who, (stamp or {}).get("principal_root")
        except Exception:  # noqa: BLE001 — a damaged copy is no copy
            return None, None
    with books.join._identity_lock(archive):
        kept, kept_at = there()
        if kept and kept_at == read_at:     # the very version it was read at: a damaged copy, or one kept without its token
            ov.write_whoami(root, archive, ident, whoami, principal_root=read_at)
            return True
    live = read_live(books, archive, pb["book"])
    if live is None or live.root != read_at:
        live = Live(pb["book"], read_at)    # the chain has it already and the index not yet: the chain is the proof
    return _replace(books, archive, live, _Vault(root, archive, ident), lambda: {there()[1]},
                    lambda: ov.write_whoami(root, archive, ident, whoami, principal_root=read_at) and None)
