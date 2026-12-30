"""Archives → books: the home surface, plus request-access filing.

Sources, in the local-custody order: the archive's join workspace (keyring + books.json +
join-response endpoints, written by the wizard), the deployment's index for live heads
(`GET /books/{b}/root_kuri` / `/head` — the same HTTP surface every mnem tool reads), and
the request book for governance asks — filed through ops/file-request-kilai.py's own
functions (`build_request_leaf` → `request_shard_path` → `file_via_kilai`), so the leaf is
byte-identical to the CLI's and the custodian's loop reads the SAME request.

Stacks come from an injectable provider; the default builds them with
`bootstrap.kilai.build_stacks` inside the sanctioned `scoped_env` window (the CLI's own
pattern), from the workspace's join-response endpoints + minted mnemonic — so the signer is
the USER's key and nothing leaks into the ambient environment.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import archivist
from .session import JoinError, JoinService, _call, permalink_host


def _endpoint(url: Optional[str]) -> Optional[str]:
    """An endpoint for comparing, not dialling: no trailing slash, scheme and host lower-cased."""
    if not isinstance(url, str) or not url.strip():
        return None
    from urllib.parse import urlsplit, urlunsplit
    u = urlsplit(url.strip())
    return urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path.rstrip("/"), u.query, "")) or url.strip()


def _private_rpc(rpc: Optional[str]) -> bool:
    """True when an rpc URL names a host only reachable from inside its own network: a private,
    loopback, link-local, shared (100.64/10) or other non-global IP, `localhost`, or a `.internal` /
    `.local` name. A public
    hostname is taken at its word (False); an unparseable URL is not private — the door then fails
    loudly where it is dialed rather than being silently skipped here."""
    if not rpc or not isinstance(rpc, str):
        return False
    import ipaddress
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(rpc).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".internal", ".local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # `not is_global` also covers shared address space (100.64/10, e.g. Tailscale), which
    # `is_private` leaves out; the named checks keep IPv4-mapped forms right on older Pythons.
    return (not ip.is_global) or ip.is_private or ip.is_loopback or ip.is_link_local


def _door_choice(resp: dict, settings: dict) -> tuple:
    """The operator's saved door choice and whether it is OUTDATED: its door has no endpoint any more, or
    the CHOSEN door's endpoint moved since the choice was made (`chain_door_for`, arann's switch-over).
    A relay redeployed elsewhere does not unseat a deliberate rpc choice; a choice saved before endpoints
    were recorded is kept while its door still exists."""
    chosen = settings.get("chain_door") if settings.get("chain_door") in ("rpc", "relay") else None
    if chosen is None:
        return None, False
    key = "rpc" if chosen == "rpc" else "relay_url"
    now = resp.get(key) or None
    made_for = settings.get("chain_door_for")
    moved = isinstance(made_for, dict) and _endpoint(made_for.get(key)) != _endpoint(now)
    return chosen, (not now) or moved


def door_of(resp: dict, settings: dict) -> str:
    """The chain door an archive uses: the operator's choice in settings.json (unless it is outdated, see
    `_door_choice`), else `rpc` when Packet 2 names an rpc they can plausibly reach and `relay` when it
    names only a private one beside a relay. ONE rule, read by `BookService.chain_door` and by the status
    bar (`IdentityService`), so the two never disagree."""
    rpc, relay = resp.get("rpc") or None, resp.get("relay_url") or None
    chosen, stale = _door_choice(resp, settings)
    if chosen is not None and not stale:
        return chosen
    return "rpc" if rpc and not (_private_rpc(rpc) and relay) else "relay"

log = logging.getLogger("readingroom.books")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# A request's uuid is SEEDED from kind+target+params, so an identical ask addresses the same leaf —
# and `ops/file-request-kilai.py` refuses to re-file over one the custodian has already acted on
# (that refusal is right: overwriting a decision with a fresh `pending` could hide a decline).
# Its remedy, though, is a CLI flag (`--in-reply-to <uuid>`), and an operator at the room's request
# form has no command line to type it on. The remedy is purely mechanical and is exactly what the
# room would do by hand, so the room DOES it: the same question, filed anew IN REPLY TO the settled
# one, continuing the thread. Only for a SETTLED exchange — an ask still in flight is still the
# custodian's to answer, and re-filing it would erase work in progress, so that stays a refusal
# (a readable one, with no flags in it).
# `answered` is SETTLED for this purpose: the custodian wrote their answer, so a re-ask is a fresh
# question about a thread that already has one — exactly the discover case (ask what you may join, read
# the answer, ask again next week). Only `in_progress` / `routed` are genuinely still the custodian's.
_SETTLED_REQUEST_STATUSES = frozenset({"closed", "done", "rejected", "failed", "answered"})
_UUID_IN_TEXT = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                           r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ALREADY_STATE = re.compile(r"\balready\s+['\"`]?([a-z_]+)['\"`]?")


def _book_kind(label: Optional[str]) -> Optional[str]:
    """`code book` / `data book` / `principal book` from the label the custodian gave it, else None.

    The SAME rule `book_identity` applies for one book, hoisted so the holdings rows carry it too: a row
    cannot offer a code book's controls without knowing it is one, and re-deriving it in the browser from
    a label prefix would put the custodian's naming convention in two places."""
    lab = (label or "").lower()
    if lab.startswith("code book"):
        return "code book"
    if lab.startswith("data book"):
        return "data book"
    if "principal" in lab:
        return "principal book"
    return None


def _params_digest(params: Optional[str]) -> str:
    """A stable fingerprint of an ask's params, for recognising the SAME question asked twice.

    Canonical JSON when it parses, the raw string when it does not — a digest is only ever compared with
    another digest, so an unparseable params string still matches its own twin and never matches a
    different one. Empty and `{}` deliberately agree: a form that omits params and one that sends an empty
    object are the same ask."""
    import hashlib
    raw = (params or "").strip()
    try:
        obj = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return hashlib.sha256(raw.encode()).hexdigest()[:16]
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _created_kind(ask: dict) -> str:
    """The `<purpose> book` a created book's label leads with; a book asked for with no purpose is `book`."""
    purpose = ask.get("purpose")
    return f"{purpose} book" if isinstance(purpose, str) and purpose else "book"


def _params_facts(params: Optional[str]) -> dict:
    """What a created book's ask named that its reply will not: `project_id` (or the older `project`),
    `purpose`, the `namespace` it asked the book (or project) into, and `drive: true` when it asked for the book
    on the drive. Empty when the params name none."""
    try:
        obj = json.loads(params) if params else {}
    except (ValueError, TypeError):
        return {}
    if not isinstance(obj, dict):
        return {}
    out = {"project_id": obj.get("project_id") or obj.get("project"), "purpose": obj.get("purpose"),
           "namespace": obj.get("namespace")}
    facts = {k: v for k, v in out.items() if isinstance(v, str) and v}
    if obj.get("drive") is True:      # a create_book asked to put the new book on the drive as it is made
        facts["drive"] = True
    return facts


def _twin_in_refusal(message: str) -> tuple[Optional[str], Optional[str]]:
    """`(status, uuid)` of the request an "already <status>" refusal is about — else `(None, None)`.

    Recognition, not parsing of a contract: the archivist's message is prose, so this asks for BOTH
    halves of the fact it needs — a status word after "already" that the request vocabulary knows,
    and a uuid somewhere in the text (the shard path and the suggested flag both carry it, and they
    are the same deterministic uuid). Either half missing means this is some other refusal and it is
    surfaced untouched."""
    state = _ALREADY_STATE.search(message or "")
    found = _UUID_IN_TEXT.search(message or "")
    if not state or not found or state.group(1) not in _request_statuses():
        return None, None
    return state.group(1), found.group(0)


def _request_statuses() -> tuple:
    """The request vocabulary, read from the validator that owns it — never re-listed here, so a
    status added later is recognised without anyone remembering to. An unavailable library is an
    empty vocabulary: nothing is recognised and every refusal is surfaced verbatim."""
    try:
        from physical.requests import REQUEST_STATUSES
    except Exception:  # noqa: BLE001 — no vocabulary is a reason to surface, not to guess
        return ()
    return tuple(REQUEST_STATUSES)


import contextlib
import threading

#: ONE ENV WINDOW AT A TIME, process-wide. `os.environ` is the process's, and `build_stacks` reads the
#: window's keys (`MNEM_RPC`, `MNEM_RELAY_URL`/`_TOKEN`, `MNEM_CLOUD_STORE_REF`, `MNEM_INDEX_URL`,
#: `MNEM_KEYRING_PATH`, `MNEM_OPERATOR_MNEMONIC`, and the neutral keys below) DURING the call. Two
#: unlocked windows open at once — two books opened together, or two identities — interleave their sets
#: and restores, so one build can read the other's mnemonic or keyring and open a book as the wrong
#: identity. Every read of those keys happens inside the `build_stacks` call body, so holding this lock
#: for the whole window is enough. Re-entrant, so a window opened inside another on the same thread
#: (nothing does today) cannot deadlock itself.
_ENV_LOCK = threading.RLock()
#: one lock per archive around a top-up's "already open?" check and its filing (BookService.file_request)
_TOP_UP_LOCKS: dict = {}
_TOP_UP_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def _env_window(values: dict):
    """Set the given keys (None = REMOVE) plus remove every other env key build_stacks
    consults, restoring the ambient environment exactly afterwards. ops/file-request-kilai's
    scoped_env cannot express "absent" (it skips None), which is why this exists. Serialized by
    `_ENV_LOCK` — see there."""
    neutral = ("MNEM_STORE_DIR", "MNEM_INDEX_DB", "MNEM_INDEX_BACKEND",
               "MNEM_INDEX_DATASTORE_NAMESPACE", "MNEM_CONTENT_KEY_HEX")
    window = dict(values)
    for k in neutral:
        window.setdefault(k, None)
    with _ENV_LOCK:
        yield from _env_window_locked(window)


def _env_window_locked(window: dict):
    previous = {k: os.environ.get(k) for k in window}
    try:
        for k, v in window.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, old in previous.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


#: Seconds a namespace-tree chain read may wait on the node (BookService.namespace_reader).
NAMESPACE_READ_TIMEOUT = 5.0


def _later(a: Any, b: Any) -> bool:
    """Whether time `a` is after time `b`. False when either is not a time."""
    try:
        x, y = (datetime.fromisoformat(str(t).replace("Z", "+00:00")) for t in (a, b))
    except ValueError:
        return False
    return (x if x.tzinfo else x.replace(tzinfo=timezone.utc)) > (y if y.tzinfo else y.replace(tzinfo=timezone.utc))


def _moved_whole(design: Any) -> list:
    """`[(old path, new path)]` of the folders a design's reply says moved with their contents, deepest first: one that left
    another is not where the other went."""
    rows = _entries(design.get("namespaces")) if isinstance(design, dict) else ()
    return sorted(((n["old_path"], n["path"]) for n in rows if isinstance(n, dict) and _namespace_path(n.get("old_path"))
                   and _namespace_path(n.get("path"))), key=lambda x: -x[0].count("/"))


class _Moves:
    """What one design's reply says of folders this room knew: read once, then asked for each project and book. `before` is
    `{path: channel}` as the room knew it just before the reply, `former` is `{path: (channel, when)}` of names a
    channel had until then.

    A reply is written after its moves: one paused in between can come after other replies that tell of the folder at its new
    place, or of a new folder with a retired one's name. What those told stays."""

    def __init__(self, design: Any, before: dict, former: Optional[dict] = None) -> None:
        self.design, self.before = design if isinstance(design, dict) else {}, before
        self.rows = [n for n in _entries(self.design.get("namespaces")) if isinstance(n, dict)]
        self.whole = _moved_whole(self.design)
        #: folders that moved by themselves, by channel: the chain moves only an empty one
        moved = {n.get("channel"): n["path"] if _namespace_path(n.get("path")) else None for n in self.rows if n.get("moved")}
        self.alone = {ch: p for ch, p in moved.items() if not (ch and before.get(p) == ch)}     # else it was known there already
        retired = [r for r in _entries(self.design.get("retired")) if isinstance(r, dict)]
        self.retired_paths = {r["path"] for r in retired if isinstance(r.get("path"), str)
                              and not (r.get("channel") and before.get(r["path"]) not in (None, r["channel"]))}
        self.retired = {r["channel"] for r in retired if r.get("channel")}
        self.emptied = self.retired_paths | {p for p, ch in before.items() if ch and (ch in self.alone or ch in self.retired)}
        #: {path a folder had before the room knew it at its new place: (that place, or None for one retired since, until when)}
        self.old_names = {p: (moved.get(ch), until) for p, (ch, until) in (former or {}).items()
                          if not before.get(p) and (ch in moved or ch in self.retired)}
        self.inner = self._inner()
        self.went = dict([(f["old_path"], f["path"]) for f in self.inner] + self.whole)
        # a change on a channel the room has no path for: any folder it knows only by path may be the one
        self.unplaced = {*self.alone, *(r.get("channel") for r in retired if not r.get("path"))} - set(before.values())
        self._asked: dict = {}

    def _inner(self) -> list:
        """The folders the reply lists as gone along. One that what the room knows speaks against is left out."""
        listed = [f for n in self.rows for f in _entries(n.get("folders")) if isinstance(f, dict)
                  and _namespace_path(f.get("old_path")) and _namespace_path(f.get("path"))]
        if not listed:
            return []
        where = {ch: p for p, ch in self.before.items() if ch}
        undone = self.design.get("status") == "undone"
        said = {*(n.get("channel") for n in self.rows), *self.retired, *(f.get(k) for f in listed for k in ("old_channel", "channel"))}

        def fits(f: dict) -> bool:
            was, there = self.before.get(f["old_path"]), self.before.get(f["path"])
            if was and was != f.get("old_channel") and f.get("old_channel") in where:
                return False                    # its old channel is another folder
            if undone:                          # `path` is where it is now, the newer word; but not a name another folder has
                return not there or there == f.get("channel") or there in said
            known = where.get(f.get("channel"))
            return known in (None, f["path"]) or _follow(known, self.whole) != known
        return [f for f in listed if fits(f)]

    def after(self, path: Any, *, said: Any = None, book: bool = False) -> Optional[str]:
        """Where the folder at `path` is after the reply, or None when it is no more, or the reply does not say. What the reply
        says of a folder's own channel comes before the way to it: one that left by itself, or was retired, did not go along
        with the one above it. `book`: the path is where a book was; a folder that moved by itself or was retired was empty,
        so the book is somewhere else. `said`: when it was said to be at `path`; after a folder gave up a name, that name is
        another folder's."""
        if not isinstance(path, str) or not (self.went or self.alone or self.retired or self.retired_paths or self.old_names):
            return path
        key = (path, book, said if self.old_names else None)
        if key not in self._asked:
            self._asked[key] = self._after(path, book, said)
        return self._asked[key]

    def _after(self, path: str, book: bool, said: Any) -> Optional[str]:
        at, sure = path, True
        while at:
            if at in self.went:
                return self.went[at] + path[len(at):] if sure or book or not self.unplaced else None
            ch = self.before.get(at)
            if at in self.retired_paths or (ch and ch in self.retired):
                return None
            if ch and ch in self.alone:
                return self.alone[ch] if at == path and not book else None
            if at in self.old_names and not _later(said, self.old_names[at][1]):
                return self.old_names[at][0] if at == path and not book else None
            sure = sure and bool(ch)
            at = at.rpartition("/")[0]
        return path


def _follow(path: Any, went: list) -> Any:
    """Where a path is after one reply's moves: under the new path of the nearest folder that moved, else as it was."""
    for old, new in went if isinstance(path, str) else ():
        if path == old or path.startswith(old + "/"):
            return new + path[len(old):]
    return path


def _namespace_path(value) -> bool:
    """Is `value` a well-formed namespace path (`/team`, `/acme/press`)? The archivist's own rule
    (`physical.app_registry.validate_namespace_path`), so a path the room shows is one a request can name."""
    if not isinstance(value, str):
        return False
    try:
        from physical.app_registry import validate_namespace_path
        validate_namespace_path(value)
    except Exception:  # noqa: BLE001 — malformed, or no validator: not a path the room can trust
        return False
    return True


def _create_book_project_optional() -> bool:
    """Does the vendored archivist's validator accept a `create_book` that names a namespace and NO project?
    Asked of `build_request` itself with a well-formed probe, so the form's rule is the validator's rule and
    flips on its own when the room re-vendors an archivist that loosens it."""
    try:
        from physical.requests import build_request
        build_request("create_book", "probe", "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
                      created_at="2026-01-01T00:00:00Z", params={"namespace": "/probe"})
    except Exception:  # noqa: BLE001 — refused (or no validator): the project stays required on the form
        return False
    return True


def _entries(value) -> list:
    """The list inside a cached share field, or nothing.

    A LIST, checked as one. Every entry here was written by a custodian and passed through a JSON cache,
    so `shared_books` can arrive as a bare string — and iterating a string yields CHARACTERS, each of
    which passes an `isinstance(str)` guard. `"abc"` became three book uuids `a`, `b`, `c`, silently
    inventing project membership for books that do not exist."""
    return list(value) if isinstance(value, (list, tuple)) else []


def is_principal_label(label) -> bool:
    """Whether a book's label marks it as the operator's PRINCIPAL book: "principal book …", or the older
    "my principal book (chNN)" an earlier room wrote into `books.json` before the vault's purpose relabelled
    it ("principal book · …"). One rule for every place that looks — `principal_book`, the mailbox, and the
    vault merge that relabels — so a room cannot find its principal book in one place and miss it in another
    (mnembyte, 2026-12-03: collect-keys and the mailbox both refused with "no principal book known")."""
    return re.match(r"^(my )?principal book\b", str(label or "").strip().lower()) is not None


def _is_request_book(info: dict) -> bool:
    """Whether the custodian's own label marks this book as the archive's request book.

    The label is written by the custodian when they seal the keyring entry, and it is the only signal a
    freshly joined room has: `requests.json` exists only once the operator sets the request book in the
    settings panel. `principal()` leans on the same convention from the same source, so a room that
    trusts one and not the other would be inconsistent for no reason."""
    return str(info.get("label") or "").strip().lower().startswith("request book")



def _request_amount(kind: str, amount) -> Optional[int]:
    """The ask's `amount` in plancks (10**12 a MAI), for `grant_balance` (the sum to send) and `top_up` (the level
    to fund to) only: the processor and the
    custodian's console read the request's own `amount`, never a number inside `params` (A12 end-to-end run,
    2026-12-05: a grant_balance with its amount in params could not be approved)."""
    if amount in (None, ""):
        return None
    if kind not in ("grant_balance", "top_up"):
        raise JoinError(f"only a grant_balance or top_up ask carries an amount, not a {kind}")
    try:
        value = int(str(amount).strip())
    except ValueError:
        raise JoinError("the amount is a whole number of plancks (10^12 a MAI)") from None
    if value <= 0:
        raise JoinError("the amount must be more than nothing")
    return value

def ring_to_add_to(path: str):
    """The keyring at `path`, ready for one more book's key. A ring whose one key covers every book keeps doing so:
    without the flag, the first key listed beside it would stop it answering for all the others."""
    from content.keyring import KeyRing
    ring = KeyRing.load(path) if os.path.exists(path) else KeyRing({})
    if ring.per_book:
        return ring
    return KeyRing({b: ring.key_for(b) for b in ring.book_uuids()}, default=ring.key_for(""), single=True)


class BookService:
    def __init__(self, data_dir: str, join: JoinService,
                 stacks: Optional[Callable] = None,
                 index_client: Optional[Callable[[str], Any]] = None):
        self.root = os.path.expanduser(data_dir)
        self.join = join
        self._stacks_is_default = stacks is None
        self._stacks = stacks or self._stacks_from_env
        self._index_client = index_client or self._httpx_index
        import threading
        self._clients: dict = {}
        self._landed: dict = {}             # (archive, book) -> this room's last landed push, for `head`
        self._worktrees: dict = {}
        self._worktree_fps: dict = {}       # wkey -> the door fingerprint the worktree was built through
        self._log_locks: dict = {}
        self._locks_guard = threading.Lock()
        self._build_locks: dict = {}
        from .anchoring import Anchoring
        # the room's write lane: filings ride an 18-second window and anchor ONCE, signed here with
        # the user's own key (see readingroom/anchoring.py)
        self.anchoring = Anchoring(self)
        # an archive whose chain node may be asleep: looking never wakes it, an act does (readingroom/chain_awake.py)
        from .chain_awake import ChainAwake
        self.awake = ChainAwake(self._relay_door)
        #: the one asker of the index (readingroom/asker.py), which the front page's service brings
        self.asker: Any = None
        # what the archive says it can carry out: asked before a request few archives know is filed (readingroom/archive_can.py)
        from .archive_can import ArchiveCan
        self.archive_can = ArchiveCan(join)

    def _ident(self, archive: str):
        """The identity acting on `archive` — part of every cache and lock key below, because two
        identities on one archive have two workspaces, two keyrings and two signers."""
        return self.join.active_identity(archive)

    def _log_lock(self, archive: str):
        import threading
        with self._locks_guard:
            return self._log_locks.setdefault((archive, self._ident(archive)), threading.Lock())

    def _build_lock(self, key):
        """A per-key lock. Every key is `(kind, archive, …)`, and it is scoped HERE to the identity
        acting on that archive, so no caller can forget to: two identities building the same book's
        worktree hold two locks over two folders."""
        import threading
        key = tuple(key) + (self._ident(key[1]),)
        with self._locks_guard:
            return self._build_locks.setdefault(key, threading.RLock())

    # ------------------------------------------------------------- providers

    def _response(self, archive: str) -> dict:
        resp = self.join._read(archive, "join-response.json")
        if not resp:
            raise JoinError(f"{archive}: no join response — finish the join wizard first")
        return resp

    def _httpx_index(self, archive: str):
        # ONE client per (archive, endpoint) — re-polling the join response (the 421 remedy)
        # must take effect without a restart, so a changed base drops the stale client
        base = self._response(archive).get("content_index")
        if not base:
            raise JoinError(f"{archive}: the join response names no content_index endpoint")
        ckey = (archive, self._ident(archive))
        with self._build_lock(("client", archive)):
            cached = self._clients.get(ckey)
            if cached is None or cached[0] != base:
                import httpx
                if cached is not None:
                    try:
                        cached[1].close()
                    except Exception:  # noqa: BLE001
                        pass
                self._clients[ckey] = (base, httpx.Client(base_url=base, timeout=10))
            return self._clients[ckey][1]

    def _stacks_from_env(self, archive: str, book: str, channel: int, dep_dir: str = None):
        """(origin, local, key, signer) over the archive's endpoints — build_stacks inside
        the CLI's own scoped_env window; the mnemonic is the workspace's minted identity.
        The window sets the SEVEN keys build_stacks reads (store ref, index url, relay url,
        relay token, rpc, keyring path, mnemonic) from the archive's OWN response, and POPS
        every other MNEM_* it consults — an operator's ambient archivist env (including a
        different deployment's relay bearer) can never leak into an archive's connection."""
        from bootstrap.kilai import build_stacks
        from .chain_awake import look_only
        ws = self.join.workspace(archive)
        resp = self._response(archive)
        keys = self.join.keys(archive) or {}
        missing = [k for k in ("content_index", "media") if not resp.get(k)]
        if missing or not (resp.get("relay_url") or resp.get("rpc")):
            raise JoinError(f"{archive}: the join response is missing "
                            f"{missing or ['relay_url or rpc']} — ask the custodian to "
                            "re-issue Packet 2 with the deployment endpoints")
        if not (keys.get("sr25519_mnemonic") or keys.get("signer") == "extension"):
            raise JoinError(f"{archive}: no minted identity in this workspace")
        env = {
            "MNEM_CLOUD_STORE_REF": resp.get("media"),
            "MNEM_INDEX_URL": resp.get("content_index"),
            "MNEM_RPC": resp.get("rpc"),
            "MNEM_KEYRING_PATH": self.join.keyring_path(archive),
            # the SIGNER IS PASSED, never put in the environment: `os.environ` is the process's, and a
            # subprocess started while a window is open (media_meta's decoders copy os.environ) would
            # inherit the mnemonic. The window still POPS any ambient one.
            "MNEM_OPERATOR_MNEMONIC": None,
        }
        # CHAIN DOOR — the operator's per-archive SETTING (`chain_door`), defaulting to the public
        # RPC when the deployment names one. `build_stacks` prefers the relay whenever MNEM_RELAY_URL
        # is set (bootstrap/kilai.py: `use_relay = bool(relay_url)`), and the relay is bearer-gated:
        # a Packet-2 that carries NO relay_token (a public-chain archive) then 401s on
        # every read, which is exactly what stops a yObj rendering. Dialing the node directly, the
        # operator — a seated actant — reads AND anchors straight on the chain, no bearer needed.
        # The relay stays available as the other door (a VPC-internal node has only that one).
        # The media gateway (MNEM_CLOUD_STORE_REF) serves content bytes through either door.
        if self.chain_door(archive)["chain_door"] == "rpc":
            env["MNEM_RELAY_URL"] = None
            env["MNEM_RELAY_TOKEN"] = None
        else:
            env["MNEM_RELAY_URL"] = resp.get("relay_url")
            env["MNEM_RELAY_TOKEN"] = resp.get("relay_token")   # the archive's OWN bearer, never ambient
        if dep_dir is None:
            dep_dir = os.path.join(ws, "worktrees", book)
        os.makedirs(dep_dir, exist_ok=True)
        # a Keypair, or for an identity held in a browser extension a BrowserSigner (readingroom/signing.py)
        signer = self.join.chain_signer(archive, what=f"the Reading Room: a book on {archive}")
        with _env_window(env):
            # cache_writes=False: what the room SEALS goes to origin and is not copied again into the local
            # cache — a 15 GB upload would otherwise cost 15 GB more of this machine's disk. Reads still cache.
            stacks = build_stacks(dep_dir, book, channel, shallow=True, signer=signer, cache_writes=False)
        look_only(getattr(stacks[0], "mnembook", None), archive, self.awake, root=lambda: self._index_says(archive, book)[0],
                  commit=lambda: self._index_says(archive, book)[1])
        return stacks

    def _relay_door(self, archive: str) -> Optional[tuple]:
        """(the relay's address, this identity's token), or None when the room reaches this archive's chain another way."""
        door = self.chain_door(archive)
        if door["chain_door"] != "relay" or not door.get("relay_url"):
            return None
        return door["relay_url"], self._response(archive).get("relay_token") or None

    def _index_says(self, archive: str, book: str) -> tuple:
        """(the book's root, its latest commit) as the index has them, read while the chain sleeps. The chain goes to sleep only
        when the index has read all of it, so these are the chain's own."""
        import httpx
        from .chain_awake import DOWN, ChainAsleep
        try:
            client = self._index_client(archive)
            r = client.get(f"/books/{book}/root_kuri")
            if r.status_code == 404:
                return None, None                       # nothing was ever saved in it
            root = r.json().get("root_kuri") if r.status_code == 200 else None
            if not root:
                raise ChainAsleep(archive, DOWN, f"The chain is asleep, and the index did not say how this book stands ({r.status_code})")
            h = client.get(f"/books/{book}/head")
            row = h.json() if h.status_code == 200 else None
        except (httpx.HTTPError, OSError, ValueError) as e:
            raise ChainAsleep(archive, DOWN, f"The chain is asleep, and the index did not answer ({type(e).__name__})") from e
        own = isinstance(row, dict) and row.get("root_kuri") in (None, root)
        return root, row.get("commit_kuri") if own else None

    # ------------------------------------------------------------------ reads

    def archives(self) -> list[dict]:
        out = []
        for name in self.join.deployments():
            st = self.join.state(name)
            # count what the room SHOWS, not what the keyring holds: the request book is held and never
            # displayed, and a card reading "3 book(s)" over a list of 2 is a small lie the operator has
            # to explain to themselves
            row = {"name": name, "identity": st.get("identity"),
                   "identities": st.get("identities") or [], "step": st.get("step"),
                   "address": st.get("address"),
                   "books": len(self.books(name)) if st.get("identity") else 0,
                   **({"error": st["error"]} if st.get("error") else {})}
            # ONE ARCHIVE'S BROKEN WORKSPACE IS THAT ARCHIVE'S ROW, never the whole list's 500: state()
            # already reads it as `misconfigured` with the reason, and the endpoints are a bonus
            try:
                resp = self.join._read(name, "join-response.json") or {}
            except (JoinError, ValueError, OSError):
                resp = {}
            row["endpoints"] = {k: resp.get(k) for k in
                                ("content_index", "media", "relay_url", "genesis") if resp.get(k)}
            # the archive's NAME is its permalink host (docs/archive-name-build-plan.md); a name joined before the
            # rule that is not a slug has none, and says so rather than minting a link that cannot resolve
            row["permalink_host"] = permalink_host(name)
            out.append(row)
        return out

    def archives_brief(self) -> list[dict]:
        """The archives for a page that only names them: name, who the room acts as, the join's step and how many books it
        shows. `state()` opens the identity's keys several times for each archive, for the join pages; an archive whose
        custodian accepted this identity, and that has books here, is `done` without opening any. Any other is asked in
        full. One that does not read is a row that says so, never the whole list's failure."""
        out = []
        for name in self.join.deployments():
            try:
                me, n = self.join.active_identity(name), 0
                if me and (self.join._read(name, "join-response.json", secrets=False) or {}).get("status") == "accepted":
                    n = len(self._shown(name))
                if n:
                    out.append({"name": name, "identity": me, "identities": self.join.identities(name), "step": "done", "books": n})
                    continue
            except (JoinError, ValueError, OSError):
                pass                    # state() says what is wrong with it
            try:
                st = self.join.state(name)
                out.append({"name": name, "identity": st.get("identity"), "identities": st.get("identities") or [],
                            "step": st.get("step"), "books": len(self._shown(name)) if st.get("identity") else 0})
            except (JoinError, ValueError, OSError):
                out.append({"name": name, "identity": None, "identities": [], "step": "misconfigured", "books": 0})
        return out

    def _shown(self, archive: str) -> dict:
        """The books `books()` offers, as books.json has them: all but the request book."""
        rb = (self.join._read(archive, "requests.json") or {}).get("book")    # an adopted one is labelled: hidden too
        return {u: i for u, i in (self.join._read(archive, "books.json") or {}).items() if u != rb and not _is_request_book(i)}

    def books(self, archive: str) -> list[dict]:
        """The archive's books as the room OFFERS them — which deliberately excludes the request book.

        The request book is the CUSTODIAN's shared inbox: every operator's governance asks are filed into
        it, and this operator's seat can read all of them. The room holds it as a LANE (it files asks
        there and reads its own statuses back), never as an archive to browse — listing it invites an
        operator to open a book whose contents are other people's correspondence. So it is hidden here,
        which is the one place the room decides what to show.

        Two signals, because a room usually has only the second: the book CONFIGURED as the request book,
        and a book the custodian LABELLED as one. `requests.json` is written when the operator sets the
        request book in the room, and a joiner who has never opened that panel has no such file — yet the
        keyring the custodian delivered already says "request book …" in the label. The same label
        convention `principal()` falls back to, from the same source.

        Nothing about the mechanism changes: `request_book()` still names it and the request routes still
        use it. This is about what is put in front of a reader."""
        coords = self.join._read(archive, "books.json") or {}
        held = self._held(archive)
        rb = (self.join._read(archive, "requests.json") or {}).get("book")    # an adopted one is labelled: hidden below
        learned_labels = self._learned_book_labels(archive)
        fresh = self._unseen_grants(archive)
        rows = []
        for uuid, info in sorted(coords.items()):
            # hide the configured lane AND anything else labelled like one. Gating the label rule on
            # "no lane configured" put a SECOND request book on the page the moment a lane was set —
            # and a request book is every operator's correspondence, the one thing this list must not
            # show. The uuids are not lost: `request_book_candidates` hands them to the lane settings,
            # which is where a book labelled "Request book scans, 1890" gets reclaimed.
            if uuid == rb or _is_request_book(info):
                continue
            label = info.get("label") or uuid
            # a placeholder label (what a collected key or the grants leaf could say) yields to a name the
            # custodian's reply gave the book
            if uuid in learned_labels and (label.startswith("granted book") or label in ("content-key", uuid)):
                label = learned_labels[uuid]
            rows.append({"uuid": uuid, "channel": info.get("channel"),
                         "label": label, "has_key": uuid in held, "kind": _book_kind(label),
                         "new": uuid in fresh and uuid in held})
        return rows

    # ------------------------------------------------------------- granted, and not yet opened

    def _granted(self, archive: str) -> dict:
        """`granted.json` in the acting identity's folder: `{book: {collected_at, seen, v1?}}`. A corrupt file is
        an empty record — the badge is news, and losing it costs a badge, never a book."""
        try:
            g = self.join._read(archive, "granted.json") or {}
        except (ValueError, OSError):
            return {}
        return g if isinstance(g, dict) else {}

    def _unseen_grants(self, archive: str) -> set:
        return {b for b, rec in self._granted(archive).items() if isinstance(rec, dict) and not rec.get("seen")}

    def v1_grants(self, archive: str) -> list:
        """The books whose key reached this born-native identity in a v1 (not post-quantum) grant, as `collect_keys`
        recorded when it took each one, and still held. Opening the book does not clear it: the v1 grant is still on
        the chain."""
        held = self._held(archive)
        return sorted(b for b, rec in self._granted(archive).items()
                      if b in held and isinstance(rec, dict) and rec.get("v1") is True)

    def key_checks(self, archive: str) -> dict:
        """`key-checks.json` in the acting identity's folder: `{book: {leaves, ring, differs}}`, what `collect_keys`
        found when it compared a delivered key with the one held. It never holds a key."""
        try:
            c = self.join._read(archive, "key-checks.json") or {}
        except (ValueError, OSError):
            return {}
        return c if isinstance(c, dict) else {}

    def save_key_checks(self, archive: str, checks: dict) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(os.path.join(self.join.workspace(archive), "key-checks.json"),
                          json.dumps(checks, indent=2), mode=0o600)

    def different_keys(self, archive: str) -> list:
        """The held books whose custodian delivered a key that is not the one this room holds."""
        held = self._held(archive)
        return sorted(b for b, rec in self.key_checks(archive).items()
                      if b in held and isinstance(rec, dict) and rec.get("differs") is True)

    def record_granted(self, archive: str, books: list, v1: "list | tuple" = ()) -> None:
        """Remember that these books' keys were just collected for the acting identity. A collection only
        ever happens for a key NOT already held, so it is always news — a book whose key was lost and is
        granted again is new again, rather than keeping an old `seen`. `v1` names those of them that
        `collect_keys` found sealed v1 to a born-native identity (`v1_grants`)."""
        from content.keyring import atomic_write_text
        with self._log_lock(archive):
            g = self._granted(archive)
            for b in books:
                g[b] = {"collected_at": _now(), "seen": False, **({"v1": True} if b in v1 else {})}
            atomic_write_text(os.path.join(self.join.workspace(archive), "granted.json"),
                              json.dumps(g, indent=2), mode=0o600)

    def mark_seen(self, archive: str, book: str) -> bool:
        """The reader opened (or dismissed) a newly granted book: it stops being "new" — for the acting
        identity only. True when a mark was cleared."""
        from content.keyring import atomic_write_text
        with self._log_lock(archive):
            g = self._granted(archive)
            rec = g.get(book)
            if not isinstance(rec, dict) or rec.get("seen"):
                return False
            rec["seen"] = True
            atomic_write_text(os.path.join(self.join.workspace(archive), "granted.json"),
                              json.dumps(g, indent=2), mode=0o600)
            return True

    def _held(self, archive: str) -> set:
        """The book uuids this workspace holds a key for. A corrupt ring means "no keys", never a 500:
        `has_key` is a badge, and taking the whole books list down to render it is the worse answer."""
        from content.keyring import KeyRing
        ring_path = self.join.keyring_path(archive)
        if not ring_path or not os.path.exists(ring_path):
            return set()
        try:
            return set(KeyRing.load(ring_path).book_uuids())
        except Exception:  # noqa: BLE001
            return set()

    def request_book_candidates(self, archive: str) -> list:
        """Every book that READS like a request lane — the rows `books()` withholds. The lane settings
        render these, so an ambiguous or unkeyed lane can still be configured by uuid; without them the
        hiding rule would be a deadlock (invisible, and `set_request_book` needs the uuid)."""
        coords = self.join._read(archive, "books.json") or {}
        held = self._held(archive)
        return [{"uuid": uuid, "channel": info.get("channel"), "label": info.get("label") or uuid,
                 "has_key": uuid in held}
                for uuid, info in sorted(coords.items()) if _is_request_book(info)]

    def principal_book(self, archive: str) -> Optional[dict]:
        """The operator's principal book — the join response names its channel; books.json (the keyring the
        same response delivered) names the book on that channel; the label convention is the fallback.
        None when neither says (the mailbox's `principal()` refuses in that case; here the caller falls back
        to the vault)."""
        resp = self.join._read(archive, "join-response.json") or {}
        coords = self.join._read(archive, "books.json") or {}
        pch = resp.get("principal_channel")
        if pch is not None:
            for uuid, info in coords.items():
                if str(info.get("channel")) == str(pch):
                    return {"book": uuid, "channel": info.get("channel"), "label": info.get("label")}
        for uuid, info in coords.items():
            if is_principal_label(info.get("label")):
                return {"book": uuid, "channel": info.get("channel"), "label": info.get("label")}
        return None

    def private_book(self, archive: str) -> Optional[dict]:
        """Where something only this person may read is kept: the principal book; in a mnembyte home, which has none, its library
        when this computer was let into it. None: there is no such place here."""
        pb = self.principal_book(archive)
        if pb is not None or not self.is_home(archive):
            return pb
        for uuid, info in (self.join._read(archive, "books.json") or {}).items():
            if info.get("room") == "library":
                return {"book": uuid, "channel": info.get("channel"), "label": info.get("label")}
        return None

    def is_home(self, archive: str) -> bool:
        """A mnembyte home (mnembyte_home.py), which has no principal book, no custodian to ask and no mailbox."""
        return self.join.join_response(archive).get("principal") == "none"

    def live_whoami(self, archive: str) -> Optional[tuple]:
        """The whoami AS THE CUSTODIAN LAST FILED IT — `/whoami.yobj` in the operator's principal book, read
        live — or None when the book is unknown, unkeyed, or the leaf is not there.

        THE VAULT IS A STAMPED CACHE, AND IT GOES STALE THE MOMENT A JOIN IS FULFILLED. `join_project`
        fulfilment re-files the whoami into the principal book with the new project + role; the vault copy
        keeps saying `projects: []` until the operator runs `refresh-vault`. The room read the vault, so an
        operator who had just been seated on a project was shown "not joined" beside a `join` button — one
        click from filing the same ask again. This room holds the principal book's key, so it reads the
        truth directly and returns `(whoami, root_kuri)`; the caller refreshes the vault from it."""
        pb = self.principal_book(archive)
        if not pb:
            return None
        ws = self.join.workspace(archive)
        try:
            kl, _ = self.worktree(archive, pb["book"])
            try:
                root = kl.root_kuri
            except Exception:  # noqa: BLE001
                root = None
            # read AT that root: the caller keeps it as the whoami of this very version
            raw = kl.read_shallow("/whoami.yobj", root=root) if root else kl.read_shallow("/whoami.yobj")
            whoami = json.loads(raw)
        except Exception:  # noqa: BLE001 — no leaf / no key / no reach: the vault copy is the fallback
            return None
        if not isinstance(whoami, dict) or whoami.get("ytype") != "/ytypes/whoami/":
            return None
        self._remember_request_book(ws, self._named_request_book(whoami))
        return whoami, root

    def custodian_address(self, archive: str) -> Optional[str]:
        """The custodian's address as their whoami, read live, says it; None when it was not read or names none."""
        live = self.live_whoami(archive)
        c = (((live[0] if live else None) or {}).get("custodian") or {}).get("address")
        return c if isinstance(c, str) and c else None

    def _vault_identity(self, archive: str) -> tuple:
        """`(vault_root, identity_dir_name)` for this archive's bound identity, or `(root, None)`.

        The vault is the OPERATOR's own cache of what the custodian's whoami said — `ops/register-join.py`
        populates it at registration. The room reads it rather than re-deriving, because the whoami is the
        truth and the vault is its stamped projection; a second derivation is a second thing to disagree.
        Matched on the ADDRESS this workspace minted, so a vault holding several identities for one
        deployment can never hand back somebody else's holdings."""
        from content import operator_vault as ov
        root = ov.vault_root()
        try:
            addr = self.join.address(archive) or ""
            if not addr:
                return root, None
            # `list_identities` includes retired ones by default, and identity dirs are
            # `<label>--<addr8>`, so one address can wear two: a retired `curator--5abcdefg` sorts
            # before an active `operator--5abcdefg` and would serve its stale whoami and books.
            for name in ov.list_identities(root, archive, include_retired=False):
                ident = ov.read_identity_safe(root, archive, name) or {}
                if ident.get("ss58") == addr:
                    return root, name
        except Exception:  # noqa: BLE001 — no vault, or an unreadable one, is simply no extra detail
            return root, None
        return root, None

    def book_identity(self, archive: str, book: str) -> dict:
        """What a page header should SAY about a book: the project it belongs to (name + stable uuid), its
        KIND (code book / data book) and the operator's roles — as the holdings know them. The book uuid is
        an address, not a name; a header that leads with the project reads like the archive is organised,
        which it is. Unknown facts are None, never guessed: a book the whoami did not place under a project
        keeps the uuid as its title.

        `namespace` is the namespace path the room has been TOLD the book sits in (an ask or a reply named it, or
        the whoami names its project's namespace) — None when nothing said. A book in a namespace with no project
        is a normal book (D7), so its header leads with the namespace, never with "project not recorded"."""
        try:
            h = self.holdings(archive)
        except Exception:  # noqa: BLE001 — the header is decoration; a holdings failure must not 500 the page
            h = {}
        out = {"project_id": None, "project_uuid": None, "kind": None, "roles": [], "label": None,
               "namespace": None}
        for g in h.get("projects") or []:
            for b in g.get("books") or []:
                if b.get("uuid") == book:
                    out.update(project_id=g.get("project_id"), roles=list(g.get("roles") or []), label=b.get("label"),
                               namespace=b.get("namespace"))
        if out["label"] is None:
            for g in (h.get("in_namespace") or []) + (h.get("ungrouped") or []):
                for b in g.get("books") or []:
                    if b.get("uuid") == book and out["label"] is None:
                        out.update(label=b.get("label"), namespace=b.get("namespace"))
        out["kind"] = _book_kind(out["label"])
        if out["project_id"]:
            try:
                from physical.app_registry import project_uuid
                out["project_uuid"] = project_uuid(out["project_id"])
            except Exception:  # noqa: BLE001 — the registry helper is a convenience, not a requirement
                out["project_uuid"] = None
        return out

    def holdings(self, archive: str) -> dict:
        """The archive's books GROUPED BY PROJECT, the way an operator thinks about them.

        WHAT IS AND IS NOT KNOWABLE HERE, because the grouping must never be invented. A whoami project
        entry is `{project_id, roles}` — it names the projects the operator is on and their role in each,
        and it does NOT map a book to a project. The vault's `projects/<id>/coords.json` names ONE book per
        project (the project's own), and its `books/<uuid>.json` carries `purpose` + `role` but no project.
        So a book's project is genuinely unknown unless the operator learned it: the one authority is a
        BOOKS-SCOPE discovery share, which the custodian curates and which arrives carrying its
        `project_uuid` — the mailbox reads exactly that.

        So: books whose project is known are grouped under it; the rest are grouped by their `purpose`
        (`principal`, `request`, …), which is a fact the custodian wrote, under a heading that says the
        project is not recorded rather than implying there is none. Absent is UNKNOWN, not zero — the same
        rule the backlink view and the leaf counts follow.

        `projects` lists what the whoami says even when it is EMPTY, because "you are on no projects yet"
        is the finding an operator needs (and the thing the inbox's `join_project` action answers)."""
        from content import operator_vault as ov

        from .vault_copy import keep_whoami
        root, ident = self._vault_identity(archive)
        rows = {b["uuid"]: dict(b) for b in self.books(archive)}
        projects: list = []
        detail: dict = {}
        whoami_stamp = whoami_at = None
        if ident:
            # LIVE FIRST. The vault is refreshed from the live leaf when they differ, so the CLI and the
            # room agree afterwards; the vault copy is only the answer when the book cannot be read.
            whoami = None
            live = self.live_whoami(archive)
            if live is not None:
                whoami, live_root = live
                try:
                    cached, _ = ov.read_whoami(root, archive, ident)
                except Exception:  # noqa: BLE001
                    cached = None
                if cached != whoami:
                    try:
                        keep_whoami(self, archive, root, ident, whoami, live_root)
                    except Exception:  # noqa: BLE001 — the page still shows the truth it read
                        pass
            try:
                if whoami is None:
                    whoami, stamp = ov.read_whoami(root, archive, ident)
                    whoami_stamp = stamp
                else:
                    whoami_stamp = {"principal_root": live_root, "fetched_at": _now(), "source": "live"}
                whoami_at = (whoami or {}).get("updated_at")
                for entry in (whoami or {}).get("projects") or []:
                    # whoami 2.2.0: the namespace the project lives in, when the custodian recorded one
                    ns = entry.get("namespace")
                    projects.append({"project_id": entry.get("project_id"),
                                     "roles": list(entry.get("roles") or []), "books": [],
                                     **({"namespace": ns} if _namespace_path(ns) else {})})
            except Exception:  # noqa: BLE001 — an absent/unreadable whoami leaves projects UNKNOWN, not empty
                whoami_stamp = None
            for uuid in ov.list_books(root, archive, ident):
                rec = ov.read_book(root, archive, ident, uuid) or {}
                if uuid in rows:
                    for k in ("purpose", "role"):
                        if rec.get(k):
                            rows[uuid][k] = rec[k]
                detail[uuid] = rec
            for pid in ov.list_projects(root, archive, ident):
                coords = ov.read_coords(root, archive, ident, pid) or {}
                slot = next((p for p in projects if p["project_id"] == pid), None)
                if slot is None:
                    slot = {"project_id": pid, "roles": list(coords.get("roles") or []), "books": []}
                    projects.append(slot)
                b = coords.get("book_uuid")
                if b and b in rows:
                    slot["books"].append(dict(rows.pop(b), via="the project's own coords"))
        # a PRE-APPROVED INVITE seated this identity on its projects in the join itself (the custodian's seat ran
        # join_project with the invite's role): the operator IS on them, said by the custodian's own Packet 2,
        # even before a refreshed whoami names them
        invited = self._invited_projects(archive)
        for pid, inv in invited.items():
            slot = next((p for p in projects if p["project_id"] == pid), None)
            if slot is None:
                projects.append({"project_id": pid, "roles": [inv["role"]] if inv.get("role") else [],
                                 "books": [], "via": "your invite"})
            elif inv.get("role") and inv["role"] not in slot["roles"]:
                slot["roles"].append(inv["role"])
        # what a books-scope discovery share taught us: book -> project, learned from a human's curation
        learned = self._learned_book_projects(archive) or {}
        created = self._created_books(archive)
        # resolve a share's project UUID to the project_id the whoami uses, so a learned book joins the
        # group the operator already sees rather than opening a second one under a raw uuid
        name_of: dict = {}
        try:
            from physical.app_registry import project_uuid_candidates
            for slot in projects:
                for cand in project_uuid_candidates(slot.get("project_id") or ""):
                    name_of[cand] = slot.get("project_id")
        except Exception:  # noqa: BLE001
            name_of = {}
        # a share or a fulfilment reply names the project it speaks of — that name is what a group shows
        # for a project the whoami does not (yet) list, instead of a raw uuid
        offered = self._offered(archive)
        for op in offered.get("projects") or []:
            if isinstance(op.get("project_uuid"), str) and isinstance(op.get("project_id"), str) and op["project_id"]:
                name_of.setdefault(op["project_uuid"], op["project_id"])
        for book, pid in learned.items():
            if book not in rows:
                continue
            pid = name_of.get(pid, pid)
            slot = next((p for p in projects if p["project_id"] == pid), None)
            if slot is None:
                slot = {"project_id": pid, "roles": [], "books": [], "from_share": True,
                        "project_uuid": next((u for u, n in name_of.items() if n == pid), pid)}
                projects.append(slot)
            ask = created.get(book)
            via = ("your create_book ask named its project" if ask and ask.get("project_id") == learned[book]
                   else "your invite named its project"
                   if book in (invited.get(learned[book]) or {}).get("books", ())
                   else "a curated share named its project")
            slot["books"].append(dict(rows.pop(book), via=via))
        projects.sort(key=lambda p: str(p.get("project_id") or ""))
        # THE NAMESPACE A BOOK WAS TOLD IT SITS IN: an ask or a reply that named it, else (for a project's book)
        # the namespace the whoami records for its project — a project's repo and volume sit directly in it,
        # whether the project is a manifest there or (N2) the namespace itself
        replies = self._replies_in_order(archive)
        steps = self._folder_names(archive, replies=replies)[2]
        book_ns, nowhere = self._book_places(archive, replies, steps)
        for slot in projects:
            for row, step in zip(replies, steps):                   # a whoami from before a folder moved says its old path
                if slot.get("namespace") and not _later(whoami_at, row.get("at")):
                    slot["namespace"] = step.after(slot["namespace"], said=whoami_at)
            if not slot.get("namespace"):
                slot.pop("namespace", None)                         # its folder is no more, or nothing says where it went
            for b in slot["books"]:
                ns = book_ns.get(b["uuid"])
                # a book that left for somewhere the room was not told of is not in its project's folder either, unless the
                # whoami is newer than that
                if not ns and b["uuid"] in nowhere and not _later(whoami_at, nowhere[b["uuid"]]):
                    b["unplaced"] = True
                    continue
                ns = ns or slot.get("namespace")
                if ns:
                    b["namespace"] = ns
        # A BOOK IN A NAMESPACE WITH NO PROJECT is a normal book (D7: every book has one namespace, a project is
        # optional) — grouped under its namespace, never under "project not recorded", which says something
        # is missing
        in_namespace: dict = {}
        ungrouped: dict = {}
        for row in rows.values():
            ns = book_ns.get(row["uuid"])
            if ns:
                in_namespace.setdefault(ns, []).append(dict(row, namespace=ns))
            else:
                ungrouped.setdefault(row.get("purpose") or "not recorded", []).append(row)
        # what has been OFFERED but is not held: shown apart from what the operator is on, and with the
        # books they do not yet hold marked as such, so the listing never implies possession.
        # A share names a project by UUID and the whoami names it by ID — and the two are a pure
        # derivation (`project_uuid_candidates`: the new seed and the legacy one), so the uuid can be
        # resolved to the operator's own name for it without asking anybody. That is the difference
        # between "project 3f2a…" and "project my-project" on the page.
        by_uuid = {}
        try:
            from physical.app_registry import project_uuid_candidates
            for slot in projects:
                for cand in project_uuid_candidates(slot.get("project_id") or ""):
                    by_uuid[cand] = slot.get("project_id")
        except Exception:  # noqa: BLE001 — without the derivation the uuid simply stays a uuid
            by_uuid = {}
        # membership is what the WHOAMI says. A slot a share created (`from_share`) is the room
        # knowing which project a book belongs to — not the operator being on it — and counting it
        # would report a seat nobody granted.
        member_ids = {x.get("project_id") for x in projects if not x.get("from_share")}
        for p in offered["projects"]:
            named = by_uuid.get(p["project_uuid"])
            if named:
                p["project_id"] = named
            # the comparison is on the ID both sides now speak, never the uuid: `project_uuid_candidates`
            # returns uuid5 seeds and never the input, so `project_id == project_uuid` is never true and
            # every joined project rendered as "not joined" — one click from filing a join_project for a
            # project the operator is already seated on
            p["joined"] = (named or p.get("project_id")) in member_ids
        held_or_grouped = ({b["uuid"] for p in projects for b in p["books"]}
                           | {r["uuid"] for r in rows.values()})
        offered["books"] = [dict(b, held=b["book_uuid"] in held_or_grouped) for b in offered["books"]]
        # The project's canonical uuid, once, server-side. A deployment is filed at
        # `/deployments/<project_uuid>/<code_book>/`, so the row cannot find its own service without it —
        # and `project_id` is the only thing the whoami names. Derived, never invented: an id that does not
        # resolve stays None and the row simply shows no service, which is honest.
        for _p in projects:
            try:
                from physical.app_registry import project_uuid as _puuid
                _p["project_uuid"] = _puuid(_p.get("project_id") or "") if _p.get("project_id") else None
            except Exception:  # noqa: BLE001 — decoration; never cost the holdings
                _p["project_uuid"] = None
        known, unnamed, _steps, strayed = self._folder_names(archive, projects, whoami_at)
        return {"projects": projects, "offered": offered, "whoami_stamp": whoami_stamp,
                "in_namespace": [{"namespace": k, "books": sorted(v, key=lambda r: str(r.get("label") or ""))}
                                 for k, v in sorted(in_namespace.items())],
                "ungrouped": [{"purpose": k, "books": sorted(v, key=lambda r: str(r.get("label") or ""))}
                              for k, v in sorted(ungrouped.items())],
                # every namespace a record has named to this room: its path, and its channel when a custodian's
                # reply said which (`via` says which record) — the names the namespace tree reads chain parents by
                "namespaces": known,
                # folders this room could name before they moved along with another, and cannot now
                "unnamed": unnamed,
                # folders that left the one they were in, by channel: a name for the chain's own placing, never a place
                "strayed": strayed,
                "book_detail": detail,
                # keys that came sealed v1 to a born-native identity, whichever caller collected them
                "v1_for_born_native": self.v1_grants(archive),
                # held keys that are not the ones the custodian delivered
                "different_key": self.different_keys(archive),
                "note": ("a book's project is only known when the operator learned it — the whoami names "
                         "projects and roles, not which book belongs to which, so the rest are grouped by "
                         "the purpose the custodian recorded")}

    def _mailbox_summaries(self, archive: str) -> list:
        """Every cached envelope summary the mailbox has written, whichever shape the state file is in.

        `mailbox-state.json` is flat today (`cache` at the top level) and a per-book variant exists in the
        design (the inbox and a sent box watch different books). Reading only one shape is how this silently
        returned nothing: the readers below were written against the per-book form while the live file was
        flat, so the grouping reported no shares on a workspace that had two."""
        import json as _json
        path = os.path.join(self.join.workspace(archive), "mailbox-state.json")
        try:
            with open(path, encoding="utf-8") as f:
                store = _json.load(f)
        except (FileNotFoundError, ValueError):
            return []
        if not isinstance(store, dict):
            return []
        caches = [store.get("cache") or {}]
        for book_state in (store.get("books") or {}).values():
            if isinstance(book_state, dict):
                caches.append(book_state.get("cache") or {})
        return [row for cache in caches if isinstance(cache, dict)
                for row in cache.values() if isinstance(row, dict)]


    def _offered(self, archive: str) -> dict:
        """What curated shares have TOLD this operator about, which they do not hold yet.

        `{projects: [{project_uuid, project_id, display}], books: [{book_uuid, channel_id, project_uuid}],
        apexes: [fqdn]}`
        — read from the mailbox's cached envelope summaries. Kept separate from `projects` (where the
        whoami says the operator is a MEMBER) because the two are different facts and merging them would
        tell an operator they are on a project they have only been shown. It is the honest answer to "and
        what else is there": coordinates a human chose to share, with the ask that acts on them one click
        away in the inbox."""
        projects: dict = {}
        books: dict = {}
        apexes: set = set()
        for row in self._mailbox_summaries(archive):
            if row.get("kind") not in ("discovery", "response"):   # a fulfilment reply shares too
                continue
            pid = row.get("project_uuid")
            pid = pid if isinstance(pid, str) and pid else None
            if pid:
                projects.setdefault(pid, {"project_uuid": pid})
            # a share's lists are written by a custodian, so every entry is checked rather than trusted
            # tolerate BOTH shapes: a bare uuid (an older cached summary) and the richer entry that keeps
            # the custodian's own name for the project
            for p in _entries(row.get("shared_projects")):
                if isinstance(p, str) and p:
                    projects.setdefault(p, {"project_uuid": p})
                elif isinstance(p, dict) and isinstance(p.get("project_uuid"), str) and p["project_uuid"]:
                    slot = projects.setdefault(p["project_uuid"], {"project_uuid": p["project_uuid"]})
                    for k in ("project_id", "display"):
                        if isinstance(p.get(k), str) and p[k]:
                            slot.setdefault(k, p[k])
            for b in _entries(row.get("shared_books")):
                if isinstance(b, str) and b:
                    books.setdefault(b, {"book_uuid": b, "project_uuid": pid})
            for a in _entries(row.get("shared_apexes")):
                if isinstance(a, str) and a.strip():
                    apexes.add(a.strip().lower())
        return {"projects": sorted(projects.values(), key=lambda p: p["project_uuid"]),
                "books": sorted(books.values(), key=lambda b: b["book_uuid"]),
                # THE ONLY SOURCE the room has for this. Holding an apex is the custodian's, and OFFERING
                # it is a separate authored decision recorded in a book the operator has no key for — so
                # the offered set reaches them exactly one way: a domains share a human curated. An apex
                # absent here is not "not offered", it is "not shared with you", and the remedy is an ask.
                "apexes": sorted(apexes)}

    def _learned_book_labels(self, archive: str) -> dict:
        """`{book_uuid: label}` learned from a fulfilment reply that named the books it made ("code book ·
        proj-x"). A collected key knows its book only by uuid; this is where the name comes from."""
        out: dict = {}
        for row in self._mailbox_summaries(archive):
            labels = row.get("book_labels")
            if isinstance(labels, dict):
                out.update({k: v for k, v in labels.items() if isinstance(k, str) and isinstance(v, str)})
        for book, ask in self._created_books(archive).items():
            out.setdefault(book, f"{_created_kind(ask)} · {ask['target']}")
        return out

    def _created_books(self, archive: str) -> dict:
        """`{book_uuid: filed-log entry}` for each book a `create_book` reply says it made for one of this
        operator's own asks. The reply names only the book; the ask (matched by `request_uuid`) names
        what it was called and which project it was asked into."""
        replies = {row["request_uuid"]: row["created_book"] for row in self._mailbox_summaries(archive)
                   if row.get("kind") == "response" and isinstance(row.get("created_book"), str)
                   and isinstance(row.get("request_uuid"), str)}
        if not replies:
            return {}
        log_path = os.path.join(self.join.workspace(archive), "requests-filed.json")
        # this feeds books(), so a hand-edited or damaged log reads as no asks — never a 500 on every page
        try:
            with open(log_path, encoding="utf-8") as f:
                log = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(log, list):
            return {}
        return {replies[e["uuid"]]: e for e in log if isinstance(e, dict) and e.get("kind") == "create_book"
                and isinstance(e.get("uuid"), str) and e["uuid"] in replies
                and isinstance(e.get("target"), str) and e["target"]}

    def _learned_book_projects(self, archive: str) -> dict:
        """`{book_uuid: project_id}` learned from delivered BOOKS-SCOPE discovery shares.

        The custodian's curated share is the one place an operator legitimately learns that a book belongs
        to a project: it arrives with the `project_uuid` it was scoped to. This reads what the mailbox has
        already cached, so it costs no walk and cannot disagree with what the inbox showed."""
        out: dict = {}
        for row in self._mailbox_summaries(archive):
            if row.get("kind") not in ("discovery", "response"):   # a fulfilment reply shares too
                continue
            pid = row.get("project_uuid")
            if not isinstance(pid, str) or not pid:
                continue
            for b in _entries(row.get("shared_books")):
                if isinstance(b, str) and b:
                    out[b] = pid
        # a book made for the operator's own create_book ask belongs to the project that ask named; a
        # curated share, when there is one, is the custodian's word and wins
        for book, ask in self._created_books(archive).items():
            if isinstance(ask.get("project_id"), str) and ask["project_id"]:
                out.setdefault(book, ask["project_id"])
        # a pre-approved invite's project grant named the books its seat came with — the same lesson a
        # fulfilment reply's `project_learned` teaches, from Packet 2 instead of the mailbox
        for pid, inv in self._invited_projects(archive).items():
            for book in inv.get("books") or ():
                out.setdefault(book, pid)
        return out

    def _invited_projects(self, archive: str) -> dict:
        """`{project_id: {role, books}}` a pre-approved invite seated this identity on (`JoinService`)."""
        try:
            return self.join.invited_projects(archive) or {}
        except Exception:  # noqa: BLE001 — this feeds books(); a damaged record reads as no invite
            return {}

    # ------------------------------------------------------------- namespaces (NS4)

    def _filed_log(self, archive: str) -> list:
        """This identity's `requests-filed.json`, or [] when it is absent or damaged (it feeds books())."""
        try:
            with open(os.path.join(self.join.workspace(archive), "requests-filed.json"), encoding="utf-8") as f:
                log = json.load(f)
        except (OSError, ValueError):
            return []
        return [e for e in log if isinstance(e, dict)] if isinstance(log, list) else []

    def _learned_book_namespaces(self, archive: str) -> dict:
        """`{book_uuid: namespace path}` the room was TOLD: a fulfilment reply that named the namespace it made a
        book in (`namespace:` beside `book_uuid:` / `code_book_uuid:` …), else this identity's own ask that named
        one (`create_book` / `new_project` with `params.namespace`), matched to the reply by `request_uuid`. A
        reply is the custodian's word and wins over the ask."""
        replies = self._replies_in_order(archive)
        return self._book_places(archive, replies, self._folder_names(archive, replies=replies)[2])[0]

    def _book_places(self, archive: str, replies: list, steps: list) -> tuple:
        """`(_learned_book_namespaces, {book_uuid: when})`: the second holds the books that were told to be somewhere and are
        there no more, and nothing says where they went."""
        out: dict = {}
        told: dict = {}                         # when each was said
        asked = {e["uuid"]: e.get("namespace") for e in self._filed_log(archive)
                 if isinstance(e.get("uuid"), str) and _namespace_path(e.get("namespace"))}
        for row in self._mailbox_summaries(archive):
            # a REJECTED reply made nothing: its namespace names no book
            if row.get("kind") != "response" or row.get("status") == "rejected":
                continue
            ns = (row.get("namespace") or {}).get("path") if isinstance(row.get("namespace"), dict) else None
            ns = ns if _namespace_path(ns) else asked.get(row.get("request_uuid"))
            if not ns:
                continue
            made = [row["created_book"]] if isinstance(row.get("created_book"), str) else []
            made += [b for b in _entries(row.get("shared_books")) if isinstance(b, str)]
            for b in made:
                if b not in out:
                    out[b], told[b] = ns, str(row.get("at") or "")
        # a design moves books that exist: its reply names each by channel, and the newest one says where it is. A folder that
        # moved with its contents took its books along: what was told of them before names its old path
        moved: dict = {}
        put: dict = {}                          # when each was put there
        nowhere: dict = {}
        left: dict = {}                         # {channel: when} of a moved book that then was not where it had been put
        for row, step in zip(replies, steps):
            design, at = row.get("design"), str(row.get("at") or "")
            if not isinstance(design, dict):
                continue
            for b, ns in out.items():
                if ns and not _later(told[b], at):                  # told after the move: it means a new folder there
                    out[b] = step.after(ns, said=told[b], book=True)
                    if not out[b]:
                        nowhere[b] = at
            for ch, ns in moved.items():
                if ns:
                    moved[ch] = step.after(ns, said=put.get(ch), book=True)
                    if not moved[ch]:
                        left[ch] = at
            here = design.get("moved_books") if isinstance(design.get("moved_books"), dict) else {}
            moved.update(here)
            put.update(dict.fromkeys(here, at))
        if moved:
            for uuid, info in (self.join._read(archive, "books.json") or {}).items():
                ch = str((info or {}).get("channel")) if isinstance(info, dict) else None
                if _namespace_path(moved.get(ch)):
                    out[uuid] = moved[ch]
                    nowhere.pop(uuid, None)
                elif ch in moved and ch in left and not (uuid in told and _later(told[uuid], left[ch])):
                    out[uuid] = None            # what was told of it before that is older still
                    nowhere[uuid] = left[ch]
        return {b: ns for b, ns in out.items() if ns}, nowhere

    def _replies_in_order(self, archive: str) -> list:
        """The custodian's replies, oldest first: a later one is the truth about a folder an earlier one made. Of a design's
        replies only the newest per request is here: an UNDO answers the same request, and takes back what the first said."""
        rows = sorted((r for r in self._mailbox_summaries(archive)
                       if r.get("kind") == "response" and r.get("status") != "rejected"), key=lambda r: str(r.get("at") or ""))
        newest = {r["request_uuid"]: id(r) for r in rows if isinstance(r.get("design"), dict)
                  and isinstance(r.get("request_uuid"), str)}
        return [r for r in rows if not isinstance(r.get("design"), dict)
                or newest.get(r.get("request_uuid"), id(r)) == id(r)]

    def _design_replies(self, archive: str) -> list:
        return [r["design"] for r in self._replies_in_order(archive) if isinstance(r.get("design"), dict)]

    def _known_namespaces(self, archive: str, projects: Optional[list] = None, whoami_at: Any = None) -> list:
        """Every namespace a record has NAMED to this room, as `[{path, channel, via}]`: a custodian's reply
        (`namespace:` with `namespace_channel:` — a `create_namespace`, a `new_project` or `create_book` placed in
        one) and the whoami's project namespaces. `channel` is None unless a reply said which. Never a guess: the
        tree places these by the chain's parent pointers, and only names channels with them.

        An ASK is not here: a `create_namespace` still pending (or rejected) names a namespace that may never exist,
        and the tree and the pickers must not show it as one. An ask's namespace only names the book its reply
        made (`_learned_book_namespaces`)."""
        return self._folder_names(archive, projects, whoami_at)[0]

    def _folder_names(self, archive: str, projects: Optional[list] = None, whoami_at: Any = None, *,
                      replies: Optional[list] = None) -> tuple:
        """`(the known namespaces, the UNNAMED ones, the `_Moves` of each reply, the STRAYED ones)`. Strayed: `{channel: path}`
        of a folder that left the one it was in, and no record says where to: only the chain can place it. Unnamed: a folder this room could name, that went along with one that
        moved, in a reply that did not say what it is now: `{path, top, was}`. Its `path` is the room's own word for it
        (`/team/lab/(was deep)`), never a name: the custodian has to say that."""
        found: dict = {}
        lost: dict = {}                         # {where it would be if it kept its name: {was, channel, top}}
        gone: dict = {}                         # {path a folder was retired or moved from: when}, until it is made again
        left: dict = {}                         # {path a folder left with its contents: when}: what was under it went too
        former: dict = {}                       # {path a channel was known at before it was told to be elsewhere: (channel, when)}
        strayed: dict = {}

        def number(channel):
            return channel if isinstance(channel, int) and not isinstance(channel, bool) and channel > 0 else None

        def forget(channel, path=None):
            """No folder of this channel is known by its name any more, nor (a retirement) one at `path` with no channel."""
            ch = number(channel)
            strayed.pop(ch, None)
            for p in [p for p, s in found.items() if (ch and s["channel"] == ch) or (p == path and not (ch and s["channel"]))]:
                del found[p]
            for p in [p for p, s in lost.items() if (ch and s["channel"] == ch) or path in (p, s["top"])
                      or (path == s["was"] and not (ch and s["channel"]))]:
                del lost[p]

        def add(path, channel, via):
            if not _namespace_path(path):
                return
            ch = number(channel)
            gone.pop(path, None)
            left.pop(path, None)
            strayed.pop(ch, None)
            for p in [p for p, s in lost.items() if p == path or (ch and s["channel"] == ch)]:
                del lost[p]
            if ch is not None and path in found and found[path]["channel"] not in (None, ch):
                del found[path]                 # the name was given again: the newest reply says which channel has it
            if ch is not None:
                for p in [p for p, s in found.items() if s["channel"] == ch and p != path]:
                    del found[p]                # moved: one channel has one name, and an older whoami may say the old one
                    gone[p], former[p] = at, (ch, at)
            slot = found.setdefault(path, {"path": path, "channel": None, "via": via})
            if ch is not None and slot["channel"] is None:
                slot.update(channel=ch, via=via)

        at, steps = None, []
        for row in self._replies_in_order(archive) if replies is None else replies:     # a rejected one names what was never made
            ns, at = row.get("namespace"), row.get("at")
            step = _Moves(row.get("design"), {p: s["channel"] for p, s in found.items()} if isinstance(row.get("design"), dict) else {}, former)
            steps.append(step)
            if isinstance(ns, dict):
                add(ns.get("path"), ns.get("channel"), "a reply from your custodian")
            if isinstance(row.get("design"), dict):     # one design, many folders; retirements come last in it
                order = [old for old, _new in step.whole]
                for made in sorted((m for m in _entries(row["design"].get("namespaces")) if isinstance(m, dict)),
                                   key=lambda m: order.index(m["old_path"]) if m.get("old_path") in order else len(order)):
                    old, new = made.get("old_path"), made.get("path")
                    if old in order:                    # its new channel, and the old folder with everything in it is gone
                        for p in [p for p in lost if p.startswith(old + "/")]:
                            s = lost.pop(p)
                            lost[_follow(p, [(old, new)])] = {**s, "top": new}
                        forget(made.get("old_channel"), old)
                        for p in [p for p in found if p.startswith(old + "/")]:
                            lost[_follow(p, [(old, new)])] = {"was": p, "channel": found.pop(p)["channel"], "top": new, "at": at, "step": step}
                        left[old] = at
                    add(new, made.get("channel"), "a reply from your custodian")
                for f in step.inner:                         # what went along, by its new name
                    forget(f.get("old_channel"), f["old_path"])
                    add(f["path"], f.get("channel"), "a reply from your custodian")
                # one that moved by itself or was retired was empty: what this room knew in it had left, and nothing says where to
                def emptied(path):
                    return any(path.startswith(old + "/") for old in step.emptied)
                for p in [p for p, s in lost.items() if emptied(p) or (s.get("step") is step and emptied(s["was"]))]:
                    s = lost.pop(p)
                    if s.get("step") is step and s["channel"]:      # so it did not go along with the one above it either
                        strayed[s["channel"]] = s["was"]
                for p in [p for p, s in found.items() if step.before.get(p, 0) == s["channel"] and emptied(p)]:
                    ch = found.pop(p)["channel"]
                    if ch:
                        strayed[ch] = p
                for r in _entries(row["design"].get("retired")):
                    if isinstance(r, dict):
                        forget(r.get("channel"), r.get("path"))
                        if isinstance(r.get("path"), str) and r["path"] not in found:
                            gone[r["path"]] = at
        for p in projects or []:
            ns = p.get("namespace")
            went = [gone[ns]] if ns in gone else []
            if ns in lost:                      # an older whoami, read as if the folder kept its name: not a word on its name
                went.append(lost[ns]["at"])
            if isinstance(ns, str) and ns not in found:
                went += [when for old, when in left.items() if ns == old or ns.startswith(old + "/")]
            if all(_later(whoami_at, when) for when in went):       # not from a whoami written before the folder went
                add(ns, None, "your whoami")
        unnamed = []
        for p, s in sorted(lost.items()):
            up = p
            while up not in found and up != s["top"]:
                up = up.rpartition("/")[0]
            unnamed.append({"top": s["top"], "was": s["was"], "carried": p,
                            "path": up + "".join(f"/(was {seg})" for seg in p[len(up):].split("/") if seg)})
        return sorted(found.values(), key=lambda n: n["path"]), unnamed, steps, strayed

    def namespace_reader(self, archive: str):
        """`(reader, None)` — something with `supports_namespaces()` and `namespace_ancestors(channel)` that reads
        the CHAIN's parent pointers through this archive's door — or `(None, why)` when the door cannot. The relay
        serves no namespace reads, so on the relay door the tree is placed by what records name, and says so."""
        try:
            door = self.chain_door(archive)
        except JoinError as e:
            return None, str(e)
        if door["chain_door"] == "rpc" and door.get("rpc"):
            try:
                from mnembook.client import MnembookClient, dial_substrate
                # a short read timeout: the tree is a page's read, and a node that stalls must cost seconds, not
                # the socket default. The caller (NamespaceService._ancestors) closes it when done.
                return MnembookClient(dial_substrate(door["rpc"], read_timeout=NAMESPACE_READ_TIMEOUT)), None
            except Exception as exc:  # noqa: BLE001 — an unreachable node is a reason, never an empty tree
                return None, f"could not dial the chain at {door['rpc']}: {type(exc).__name__}: {exc}"
        if door.get("rpc") and not door.get("rpc_private"):
            return None, ("this room reaches the chain through the relay, which cannot answer this; choose the rpc door "
                          "in Settings to read it from the chain")
        # a private node's address dials nothing from outside its network: say that, not "choose rpc", which would fail
        return None, ("this archive's chain answers only on its own network, and this room reaches it through the relay, "
                      "which cannot say who has a seat where")

    def namespace_book_states(self, archive: str, channels=()) -> dict:
        """`{namespace channel: {"children": {"/children/<ch>.yobj": record}, "lifecycle": record | None}}` — the
        archive state (O17 R3b) in each NAMESPACE BOOK this identity holds a key for, among `channels` (the namespace
        tree passes the chain's namespace channels; a namespace's own book sits on its own channel).

        A book that cannot be listed or read is left out: a state this room cannot read leaves its books and
        namespaces shown as active, never hidden on a guess. Which entry may speak for which book is decided by the
        caller (`readingroom.lifecycle.trusted_child`); this only reads."""
        from .browse import BrowseService
        from .lifecycle import CHILDREN_FOLDER, LIFECYCLE_PATH
        want = {int(c) for c in channels or () if isinstance(c, int) and not isinstance(c, bool) and c > 0}
        if not want:
            return {}
        coords = self.join._read(archive, "books.json") or {}
        held = self._held(archive)
        browse = BrowseService(self)

        def listing(uuid: str, folder: str) -> list:
            out, cursor = [], None
            while True:
                page = browse.list_folder(archive, uuid, folder, cursor=cursor, limit=500)
                out += [e for e in page.get("entries") or [] if isinstance(e, dict)]
                cursor = page.get("next_cursor")
                if not cursor:
                    return out

        out: dict = {}
        for uuid, info in sorted(coords.items()):
            try:
                ch = int(info.get("channel"))
            except (TypeError, ValueError, AttributeError):
                continue
            if uuid not in held or ch not in want or ch in out:
                continue
            state: dict = {"children": {}, "lifecycle": None, "book": uuid}
            try:
                paths: dict = {}
                for e in listing(uuid, CHILDREN_FOLDER):
                    p = "/" + str(e.get("path") or "").strip("/")
                    # only an entry the listing places directly in /children/ is a children entry: nothing is
                    # remapped there from another path (a record elsewhere never speaks for a channel)
                    if (not e.get("is_folder") and e.get("kuri") and p.endswith(".yobj")
                            and p.startswith(CHILDREN_FOLDER + "/") and p.count("/") == 2):
                        paths.setdefault(e["kuri"], []).append(p)
                for e in listing(uuid, "/"):
                    p = "/" + str(e.get("path") or "").strip("/")
                    if not e.get("is_folder") and e.get("kuri") and p == LIFECYCLE_PATH:
                        paths.setdefault(e["kuri"], []).append(p)
                recs = browse.read_records(archive, uuid, list(paths))["records"] if paths else {}
            except Exception:  # noqa: BLE001 — no reach, no index: this book tells nothing
                continue
            for kuri, rec in recs.items():
                for p in paths.get(kuri) or ():
                    if p == LIFECYCLE_PATH:
                        state["lifecycle"] = rec
                    else:
                        state["children"][p] = rec
            out[ch] = state
        return out


    def index_listing(self, archive: str, book: str, route: str, params: dict):
        """GET one of the index's LISTING routes (`list`, `recent`, `row`, `folders`) for `book`, signed by the
        acting identity (`readingroom.index_auth`): an index that requires it, or a friend's archive door, answers
        those only signed. Asked again unsigned when no signature could be made or the signed one is refused, so
        an index that never asked for one answers exactly as before. Returns the transport's response."""
        from .index_auth import listing_headers
        client = self._index_client(archive)
        path = f"/books/{book}/{route}"
        headers = listing_headers(self._listing_signer(archive), book, route)
        if headers:
            r = client.get(path, params=params, headers=headers)
            if r.status_code != 403:
                return r
        return client.get(path, params=params)

    def index_resolve(self, archive: str, book: str, paths: list):
        """POST the index's `resolve` route for `book` (the leaf kuri at each path, and the projection's root), signed
        like the listings and asked again unsigned on a 403 (`index_listing`'s rule). Returns the transport's
        response."""
        from .index_auth import listing_headers
        client = self._index_client(archive)
        path = f"/books/{book}/resolve"
        body = {"paths": list(paths)}
        headers = listing_headers(self._listing_signer(archive), book, "resolve")
        if headers:
            r = client.post(path, json=body, headers=headers)
            if r.status_code != 403:
                return r
        return client.post(path, json=body)

    def _listing_signer(self, archive: str):
        """The acting identity's signer for listings, or None (no identity yet, or its keys do not read)."""
        try:
            return self.join.chain_signer(archive, what=f"the Reading Room: list a book on {archive}")
        except Exception:  # noqa: BLE001 — no signer means an unsigned listing, which the index judges
            return None

    #: How long a push of this room is answered as the latest commit while the index has not shown it. The index follows
    #: the chain in minutes; past this, what the index says stands, whatever became of the push.
    PUSH_SEEN_S = 1800.0

    def note_push(self, archive: str, book: str, commit_kuri: Optional[str], root: Optional[str],
                  seq: Optional[int] = None, from_root: Optional[str] = None) -> None:
        """A push of this room LANDED: `head` answers it until the index has it (#257). `from_root`: the root it was
        made over. In memory only: after a restart, `head` is the index's word alone."""
        if not (commit_kuri and root):
            return
        if awake := getattr(self, "awake", None):
            awake.acted(archive)            # a long push may land minutes after it was let in: it cost MAI now
        if asker := getattr(self, "asker", None):
            with contextlib.suppress(Exception):      # a note for the pages, never worth a landed push
                asker.note_saved(archive, book, root, from_root)
        last = self._landed.get((archive, book))
        before = {from_root} if from_root else set()
        if last and time.monotonic() - last["at"] < self.PUSH_SEEN_S:
            before |= last["before"] | {last["root_kuri"]}
        self._landed[(archive, book)] = {"commit_kuri": commit_kuri, "root_kuri": root, "seq": seq,
                                         "before": before - {root}, "at": time.monotonic()}

    def seen_root(self, archive: str, book: str, *, now: bool = False) -> Optional[str]:
        """The book's version as the room last asked: for what every page shows by itself. One question covers all the books
        held and stands for five minutes, for every page and tab. None when it is not known, or the index did not answer.
        `now`: the person waits for a change, so it is asked now, and every page then knows it. It is a memory: to SHOW
        something, never to replace or remove a copy (vault_copy.py). Whoever must know the book as it is NOW asks `head`."""
        if self.asker is None:
            return (self.head(archive, book) or {}).get("root_kuri")
        from . import asker
        known = self.asker.check(archive, force=now, every=asker.EVERY, open_books=[book])
        return None if known["error"] else (known["books"].get(book) or {}).get("root")

    def head(self, archive: str, book: str) -> dict:
        """What the deployment's index says is anchored: `root_kuri`, and `head`, the latest commit's row, when the
        index keeps one. A 421 carries the deployment's OWN who-serves-it hint; transport failures degrade to an
        error field, never a 500.

        THE INDEX FOLLOWS THE CHAIN, so for some minutes after a push both can still be the commit before (#257).
        A push of this room is known here (`note_push`): until the index has it, `head` is that commit, with
        `head_behind`. `root_kuri` stays the index's own: it is what the index's listings are read at. A row that is
        not the root's own is an older commit, and is left out, with `head_behind`."""
        import httpx
        out: dict = {"book": book}
        row = None
        try:
            client = self._index_client(archive)
            r = client.get(f"/books/{book}/root_kuri")
            if r.status_code == 421:
                try:
                    hint = r.json()
                except ValueError:
                    hint = {}
                out["error"] = (f"{book} is served by a different index — the deployment "
                                f"published {hint.get('index_endpoint')} for channel "
                                f"{hint.get('channel_id')}; re-poll the join response")
                return out
            if r.status_code == 200:
                out["root_kuri"] = r.json().get("root_kuri")
            elif r.status_code == 404:
                # the index knows no root for this book: a NEW book (a project's code/data book right after
                # new_project) has none until its first push. Said as what it is, not as a server error.
                out["empty"] = True
                out["note"] = "empty — nothing anchored yet"
            else:
                out["error"] = f"index answered {r.status_code}"
            h = client.get(f"/books/{book}/head")
            if h.status_code == 200:
                with contextlib.suppress(ValueError):       # a row that is not JSON never costs the root
                    row = h.json()
        except (httpx.HTTPError, OSError) as e:
            out["error"] = f"index unreachable: {type(e).__name__}"
        self._latest_commit(out, row if isinstance(row, dict) else None, self._landed.get((archive, book)))
        return out

    def _latest_commit(self, out: dict, row: Optional[dict], pushed: Optional[dict]) -> None:
        """Put the latest commit known into `out`: the index's row for its root, or this room's push. The push is
        answered only when it is PROVABLY the later one: the index's root is the push's own, or one known to come before
        it, or its row counts fewer commits. A root that may be someone else's later commit is never called behind ours."""
        root = out.get("root_kuri")
        own = row is not None and not (root and row.get("root_kuri") and row["root_kuri"] != root)   # the root's own row
        if pushed and time.monotonic() - pushed["at"] < self.PUSH_SEEN_S:
            seq, mine = (row or {}).get("seq"), pushed["seq"]
            fewer = own and isinstance(seq, int) and isinstance(mine, int) and seq < mine
            there = root == pushed["root_kuri"]
            if fewer or (there and not own) or (not there and (not root or root in pushed["before"])):
                out["head"] = {k: pushed[k] for k in ("commit_kuri", "seq", "root_kuri")}
                out.pop("empty", None)
                if row is not None or not there:
                    out["head_behind"] = True
                    out["note"] = "head is the commit this room pushed; the index has not caught up with it yet"
                return
        if own:
            out["head"] = row
        elif row is not None:
            out["head_behind"] = True
            out["note"] = "the index has not caught up with this book's latest commit; its history shows it"

    # -------------------------------------------------------------- requests

    def request_book(self, archive: str) -> Optional[dict]:
        """The request book this identity FILES into, or None when it is not known (`_request_lane` says why)."""
        return self._request_lane(archive)[0]

    def request_lane(self, archive: str) -> tuple:
        """`(the request book | None, why there is none | None)`, from one look."""
        return self._request_lane(archive)

    def _request_lane(self, archive: str, *, filing: bool = False) -> tuple:
        """`(the request book to file into | None, why there is none | None)`.

        THE CUSTODIAN'S WHOAMI NAMES IT, whatever the book is labelled. The book it names is used when its key is here;
        when it is not, NOTHING is filed: the other request book is read by other people, so using it instead would
        quietly show them the ask. It wins over a book configured before the custodian named this one; a choice made in
        Settings knowing that (`over`) stands.

        `filing` always reads the whoami (it dials the archive anyway). Otherwise, for display and polling, it is read
        only when this room knows several request books, or was last told of one it does not know.

        WHEN IT CANNOT BE READ, the name last read stands in for display. For a filing that name can only REFUSE, never
        choose: it may be older than the seat. With one request book and no other name, filing goes on as it always did;
        with several, only the person's own choice in Settings settles it.

        With NO name to go by: the configured book, else the ONE the custodian labelled whose key is here. The label is
        what makes the lane work with no settings panel ever opened. Several are never guessed between."""
        cfg = self.join._read(archive, "requests.json")
        cfg = cfg if isinstance(cfg, dict) and cfg.get("book") else None
        coords = self.join._read(archive, "books.json") or {}
        held = self._held(archive)          # an unreadable ring adopts nothing

        def usable(uuid: str) -> Optional[dict]:
            info = coords.get(uuid) or {}
            if uuid not in held or not str(info.get("channel") or "").lstrip("-").isdigit():
                return None
            return {"book": uuid, "channel": int(info["channel"]), "adopted": True, "label": info.get("label")}

        labelled = {uuid for uuid, info in coords.items() if _is_request_book(info)}
        several = len(labelled | ({cfg["book"]} if cfg else set())) > 1
        known = {cfg["book"], cfg.get("over")} if cfg else labelled
        last = self._last_named_request_book(archive)
        named = None
        if filing or several or (last and last not in known):
            state, named = self._whoami_request_book(archive)
            if state == "unreadable":
                chosen = cfg and (cfg.get("over") or cfg.get("unread"))
                if filing and ((several and not chosen) or (last and last not in known)):
                    return None, ("your custodian's record, which says which request book is yours, could not be read "
                                  "just now. Nothing was filed: try again, or choose the request book under Settings")
                named = None if filing else last
        if named and not (cfg and named in (cfg["book"], cfg.get("over"))):
            lane = usable(named)
            return (lane, None) if lane else (None, (
                f"your custodian's record names a request book ({named}) whose key this room does not hold yet: collect "
                f"your keys, then ask again. Nothing was filed, because any other request book can be read by other "
                f"people. To use another one anyway, choose it under Settings"))
        if cfg:
            return cfg, None
        lanes = [lane for lane in map(usable, sorted(labelled)) if lane]
        if len(lanes) > 1:
            return None, ("this room holds several request books and your custodian's record does not say which one is "
                          "yours: choose it under Settings")
        return (lanes[0] if lanes else None), None

    def _whoami_request_book(self, archive: str) -> tuple:
        """`("read", the request book the custodian's whoami names now, or None when it names none)`, or
        `("unreadable", None)`. No whoami in the principal book is an answer; a read that failed is not one."""
        pb = self.principal_book(archive)
        if not pb:
            return "read", None                  # there is nowhere the custodian could have said it
        ws = self.join.workspace(archive)        # before the read: the active identity may change during it
        try:
            whoami = json.loads(self.worktree(archive, pb["book"])[0].read_shallow("/whoami.yobj"))
        except Exception as exc:  # noqa: BLE001 — sorted here
            from content.navigate import NotInTree
            if not isinstance(exc, NotInTree):
                return "unreadable", None
            whoami = None
        named = self._named_request_book(whoami)
        self._remember_request_book(ws, named)
        return "read", named

    _NAMED_FILE = "request-book-named.json"

    def _remember_request_book(self, ws: str, named: Optional[str]) -> None:
        """Keep the name a LIVE read of the whoami gave, in the identity folder it was read for. EVERY live read calls
        this: one that did not would leave an older name to answer for the next failed read."""
        from content.keyring import atomic_write_text
        path = os.path.join(ws, self._NAMED_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                if json.load(f) == {"book": named}:
                    return
        except (OSError, ValueError):
            pass
        try:
            atomic_write_text(path, json.dumps({"book": named}), mode=0o600)
        except OSError:
            pass                                 # the live answer stands; only the memory of it is missing

    def _last_named_request_book(self, archive: str) -> Optional[str]:
        """The request book the whoami named when it was last read, else what the vault's copy of it names. Local."""
        seen = self.join._read(archive, self._NAMED_FILE)
        if isinstance(seen, dict) and "book" in seen:
            return seen["book"] if isinstance(seen["book"], str) else None
        try:
            from content import operator_vault as ov
            root, ident = self._vault_identity(archive)
            return self._named_request_book(ov.read_whoami(root, archive, ident)[0]) if ident else None
        except Exception:  # noqa: BLE001 — no vault copy says nothing, and the caller handles nothing
            return None

    @staticmethod
    def _named_request_book(whoami: Any) -> Optional[str]:
        custodian = whoami.get("custodian") if isinstance(whoami, dict) else None
        named = custodian.get("request_book") if isinstance(custodian, dict) else None
        return named if isinstance(named, str) and named else None

    def set_request_book(self, archive: str, book: str, channel: int) -> dict:
        from content.keyring import KeyRing, atomic_write_text
        ring_path = self.join.keyring_path(archive)
        if not (ring_path and os.path.exists(ring_path) and KeyRing.load(ring_path).has(book)):
            raise JoinError(f"{archive}: you hold no key for {book} — a request book needs "
                            "your seat's key (register or collect keys first)")
        cfg = {"book": book, "channel": int(channel)}
        state, named = self._whoami_request_book(archive)
        if state == "unreadable":
            cfg["unread"] = True       # chosen while the record could not be read: the choice stands until it can be
            named = self._last_named_request_book(archive)
        if named and named != book:
            cfg["over"] = named        # chosen knowing the custodian named that one; a book named later wins again
        atomic_write_text(os.path.join(self.join.workspace(archive), "requests.json"),
                          json.dumps(cfg, indent=2), mode=0o600)
        return cfg

    REQUEST_POLL_DEFAULT = 30
    REQUEST_POLL_MIN, REQUEST_POLL_MAX = 5, 3600

    def request_poll(self, archive: str) -> dict:
        """How often the home page re-reads a PENDING ask's status, in seconds; 0 is off. Every read is a
        shallow clone of the request book, so the floor keeps a typo from cloning once a second."""
        s = (self.join._read(archive, "settings.json") or {}).get("request_poll_seconds")
        explicit = (type(s) is int and (s == 0 or self.REQUEST_POLL_MIN <= s <= self.REQUEST_POLL_MAX))
        return {"seconds": s if explicit else self.REQUEST_POLL_DEFAULT, "explicit": explicit,
                "min": self.REQUEST_POLL_MIN, "max": self.REQUEST_POLL_MAX}

    def set_request_poll(self, archive: str, seconds: int) -> dict:
        from content.keyring import atomic_write_text
        if seconds != 0 and not self.REQUEST_POLL_MIN <= seconds <= self.REQUEST_POLL_MAX:
            raise JoinError(f"the status check runs every {self.REQUEST_POLL_MIN}–{self.REQUEST_POLL_MAX} "
                            "seconds, or 0 to turn it off")
        ws = self.join.workspace(archive)
        if not os.path.isdir(ws):
            raise JoinError(f"{archive}: no such archive in this room")
        settings = self.join._read(archive, "settings.json") or {}
        settings["request_poll_seconds"] = int(seconds)
        atomic_write_text(os.path.join(ws, "settings.json"), json.dumps(settings, indent=2), mode=0o600)
        return self.request_poll(archive)

    # ------------------------------------------------------------- chain door

    DOORS = ("rpc", "relay")

    def chain_door(self, archive: str) -> dict:
        """Which door this archive's chain traffic uses — `rpc` (dial the deployment's node
        directly; public chains) or `relay` (the bearer-gated anchor relay; VPC-internal nodes).
        The operator's choice lives in the workspace's settings.json. Unset, it defaults to `rpc`
        when Packet 2 names an rpc the operator can plausibly reach, else `relay`.

        A PRIVATE rpc is not a default. An own-chain tenant's node lives inside its VPC and Packet 2
        still names it (a `ws://10.x.x.x:9944` address): defaulting to it made every filing from a new
        operator's room time out before it reached the chain, so a colleague's request never arrived
        in the custodian's Inbox and nothing on either side said why. When the rpc's host is a
        private, loopback or link-local address (or `localhost` / an `.internal` name) and the
        deployment publishes a relay, the default is the relay. The rpc stays selectable — an
        operator on that network may choose it — so this changes only the default, never a choice.

        A CHOICE FOLLOWS THE ARCHIVE, NOT THE OLD ADDRESS. A choice is saved with the endpoints it was
        made for (`chain_door_for`). When the archive has moved since (arann A8: the switch-over rewrites
        Packet 2 with the new side's endpoints), a choice made for the old endpoints no longer applies and
        the default decides again; so does a choice of a door this deployment no longer publishes (a relay
        chosen on GCP, after a move down that has none). Without this, a person who had chosen `rpc` on a
        hosted archive kept dialling its now-private node after a move, and one who had chosen the relay
        had no chain door at all after a move home. A choice saved before endpoints were recorded is kept
        while its door still exists.

        Reports what each door has to work with so the UI can say why one is greyed out."""
        resp = self._response(archive)
        settings = self.join._read(archive, "settings.json") or {}
        rpc, relay = resp.get("rpc") or None, resp.get("relay_url") or None
        private = _private_rpc(rpc)
        chosen, stale = _door_choice(resp, settings)
        door = door_of(resp, settings)
        return {"chain_door": door, "rpc": rpc, "rpc_private": private,
                "relay_url": relay,
                "relay_token": bool(resp.get("relay_token")),
                "explicit": chosen is not None and not stale,
                "choice_outdated": stale}

    def door_fingerprint(self, archive: str) -> tuple:
        """What a built worktree or filing lane was made through: the door and every endpoint. A cache
        built under another fingerprint is rebuilt (arann's switch-over rewrites Packet 2; a door choice
        changes or goes outdated) instead of carrying on against the old side until a restart."""
        try:
            door = self.chain_door(archive)
            resp = self._response(archive)
        except JoinError:
            # no join response (yet): nothing to have moved from; whatever is built answers for itself
            return ("no-join-response",)
        return (door["chain_door"], _endpoint(door.get("rpc")), _endpoint(door.get("relay_url")),
                _endpoint(resp.get("media")), _endpoint(resp.get("content_index")))

    def channel_of(self, archive: str, book: str) -> Optional[int]:
        """The book's channel from the CHAIN's own `BookUuidToChannel` map, through this archive's chain
        door — or None when the door cannot answer. A collected grant names a book and no channel (the
        grants leaf is keyed by book uuid), and `coords()` refuses a book whose channel is unknown, so the
        room asks the chain once and records the answer. Never guessed, never taken from a hint."""
        door = self.chain_door(archive)
        try:
            if door["chain_door"] == "rpc" and door.get("rpc"):
                from mnembook.client import MnembookClient, dial_substrate
                mb = MnembookClient(dial_substrate(door["rpc"]))
            elif door.get("relay_url"):
                from mnembook.relay_client import RelayMnembook
                resp = self._response(archive)
                from .chain_awake import look_only
                mb = look_only(RelayMnembook(door["relay_url"], token=resp.get("relay_token") or None), archive, self.awake)
            else:
                return None
            ch = mb.channel_for_book(book)
            return int(ch) if ch else None
        except Exception as exc:  # noqa: BLE001 — an unreachable door leaves the channel unknown, not wrong
            # said, not swallowed: a relay deployed before /chain/book-channel answers 404 here, and the
            # only visible effect is a book the room lists but cannot open
            log.warning("%s: the %s door could not resolve book %s's channel: %s: %s", archive,
                        door["chain_door"], book, type(exc).__name__, exc)
            return None

    def set_chain_door(self, archive: str, door: str) -> dict:
        """Choose the door. Refuses a door the deployment cannot serve (no rpc / no relay), and
        drops this archive's cached worktrees so the next read is built through the new door."""
        from content.keyring import atomic_write_text
        if door not in self.DOORS:
            raise JoinError("chain door must be 'rpc' or 'relay'")
        resp = self._response(archive)
        if door == "rpc" and not resp.get("rpc"):
            raise JoinError(f"{archive}: this deployment publishes no node RPC — only the relay "
                            "door is available")
        if door == "relay" and not resp.get("relay_url"):
            raise JoinError(f"{archive}: this deployment publishes no relay — only the RPC door "
                            "is available")
        settings = self.join._read(archive, "settings.json") or {}
        settings["chain_door"] = door
        # the endpoints this choice was made for: once the archive moves, the choice stops applying
        settings["chain_door_for"] = {"rpc": resp.get("rpc") or None, "relay_url": resp.get("relay_url") or None}
        atomic_write_text(os.path.join(self.join.workspace(archive), "settings.json"),
                          json.dumps(settings, indent=2), mode=0o600)
        ident = self._ident(archive)
        with self._locks_guard:
            for key in [k for k in self._worktrees if k[:2] == (archive, ident)]:
                del self._worktrees[key]
        return self.chain_door(archive)

    def forget_identity(self, archive: str, ident: str) -> None:
        """Drop what is cached for an identity whose folder was just removed (a restore that was undone), so a
        retry under the same name never reuses a worktree pointing at deleted folders."""
        with self._locks_guard:
            for key in [k for k in self._worktrees if k[:2] == (archive, ident)]:
                del self._worktrees[key]

    def forget_book(self, archive: str, book: str) -> None:
        """Drop what was built with the key this identity held for `book` (its worktree and its write lane), so the next
        read or write is built with the one in the keyring now."""
        ident = self._ident(archive)
        with self._locks_guard:
            self._worktrees.pop((archive, ident, book), None)
        self.anchoring.forget(archive, ident, book)

    def _fresh_dep_dir(self, archive: str, prefix: str) -> str:
        """The CLI's own shape: a throwaway dep_dir per call — one sqlite per invocation, so
        concurrent filings never contend on a shared scratch projection."""
        import tempfile
        base = os.path.join(self.join.workspace(archive), "worktrees")
        os.makedirs(base, exist_ok=True)
        return tempfile.mkdtemp(prefix=prefix, dir=base)

    def _stacks_for(self, archive: str, book: str, channel: int, dep_dir=None):
        """The provider contract is 3-arg (injectable); only the default env provider
        understands a per-call dep_dir (the CLI's throwaway-scratch shape)."""
        if self._stacks_is_default and dep_dir is not None:
            return self._stacks_from_env(archive, book, channel, dep_dir)
        return self._stacks(archive, book, channel)

    def _requester(self, archive: str, signer) -> str:
        addr = getattr(signer, "ss58_address", None)
        if addr:
            return addr
        addr = self.join.address(archive)
        if addr:
            return addr
        raise JoinError(f"{archive}: no ss58 identity to file as — mint first")

    def request_vocabulary(self) -> dict:
        """The CLOSED vocabularies a request form offers as choices, read from the validators that will
        refuse anything else — `content.whoami.WHOAMI_ROLES` (the role an operator may ask for on a
        project) and `physical.requests.CODEBOOK_SOURCES` (how a new project's code book is provisioned).
        The page renders what this says and never carries its own copy: a role typed from memory is
        refused at `build_request` with a list the operator could have been shown up front."""
        from content.service import SERVICE_KINDS
        from content.whoami import WHOAMI_ROLES
        from physical.requests import CODEBOOK_SOURCES
        # `service_kind` is the third, and it is here for the reason the docstring gives rather than for
        # symmetry: the deploy form shipped a hand-written `['web', 'worker', 'api']`, and TWO of those —
        # including the default — are not in the vocabulary at all. `build_cloudrun_service` refuses them,
        # but only AFTER `gcloud run deploy` has already run, so the ask would have left a live service
        # with no record. The page renders what the validator says, or it invents a vocabulary.
        import physical.requests as _pr
        # an archivist older than NS1a has no create_namespace: the vocabulary is still served, without it
        ns_params = getattr(_pr, "CREATE_NAMESPACE_PARAMS", None)
        kinds = [k for k in getattr(_pr, "REQUEST_KINDS", ()) if (ns_params is not None or k != "create_namespace")
                 # each made, shown and sent on its own page, never typed as JSON
                 and k not in ("design_namespaces", "invite_address")]
        return {"roles": list(WHOAMI_ROLES), "codebook_sources": list(CODEBOOK_SOURCES),
                "service_kinds": list(SERVICE_KINDS),
                # the kinds the archivist's validator knows — the form offers `create_namespace` only when the
                # vendored archivist does (NS1a), so a form newer than its validator never files a refused kind
                "kinds": kinds,
                "create_namespace_params": sorted(ns_params or ()),
                # D7 says a book in a namespace may belong to no project; whether THIS archivist's validator
                # accepts that yet is asked of the validator itself, never assumed (NS1b loosens it)
                "create_book_project_optional": _create_book_project_optional()}

    def namespace_choices(self, archive: str) -> list:
        """The namespaces a request form may offer on `archive`: every one a record named to this room
        (`_known_namespaces`), plus the whoami's. A typed path is still accepted — this is a list to pick from,
        not a wall; the archivist's validator judges the shape and the custodian the placement."""
        try:
            h = self.holdings(archive)
        except Exception:  # noqa: BLE001 — the picker is a convenience; an unreadable archive offers none
            return []
        return [n["path"] for n in h.get("namespaces") or []]

    def file_request(self, archive: str, kind: str, target: str,
                     params: Optional[str] = None, in_reply_to: Optional[str] = None,
                     label: Optional[str] = None, description: Optional[str] = None,
                     amount: Optional[object] = None, identity: Optional[str] = None,
                     before: Optional[Callable[[dict], None]] = None) -> dict:
        """File a governance ask, continuing the thread when its twin is already settled.

        `before(entry)` is called with the request's uuid, path and book right BEFORE it is sealed, so a caller that
        must never file twice can write them down first. What it raises stops the filing.

        The filing itself is `_file_request_once` (the CLI lane, verbatim). What this adds is the
        recovery the refusal recommends: when the identical ask already exists in a SETTLED state,
        the same question is filed ONCE more as a NEW record `in_reply_to` that one — never with
        overwrite semantics, and never more than once. A twin still in flight stays a refusal,
        rewritten without the CLI flags an operator at a form cannot type.

        `label` and `description` are the operator's OWN WORDS about what they are asking for, and
        they are what the custodian reads beside the kind and target. A request
        leaf is immutable, so a filing that drops them drops them permanently — they travel with the
        continuation below for the same reason."""
        self._refuse_what_the_room_must_not_file(kind, params)
        self.archive_can.need(archive, kind, fresh=True)        # every request the room files itself: a page, a form, the API
        if kind == "top_up":
            # one top-up at a time per archive: the "already open" check and the filing happen under one lock, so
            # a double click (or two tabs) files once and the second reads the first as open
            with self._top_up_lock(archive):
                self._top_up_guard(archive, target, identity=identity, amount=amount)
                return self._file_request_checked(archive, kind, target, params, in_reply_to, label, description,
                                                  amount)
        return self._file_request_checked(archive, kind, target, params, in_reply_to, label, description, amount, before)

    def _top_up_lock(self, archive: str) -> threading.Lock:
        with _TOP_UP_LOCKS_GUARD:
            return _TOP_UP_LOCKS.setdefault(archive, threading.Lock())

    def _file_request_checked(self, archive: str, kind: str, target: str, params: Optional[str],
                              in_reply_to: Optional[str], label: Optional[str], description: Optional[str],
                              amount: Optional[object], before: Optional[Callable[[dict], None]] = None) -> dict:
        params, from_uuid = self._create_book_project_by_id(archive, kind, params)
        plancks = _request_amount(kind, amount)
        more: dict = {"amount": plancks} if plancks is not None else {}     # only grant_balance / top_up carry one
        if before is not None:
            more["before"] = before
        try:
            entry = self._file_request_once(archive, kind, target, params, in_reply_to,
                                            label=label, description=description, **more)
            if from_uuid:
                entry["project_id_from_uuid"] = from_uuid    # said back: the ask names the project by its id
            return entry
        except JoinError as e:
            status, twin = _twin_in_refusal(str(e))
            if not twin or in_reply_to:
                # nothing to infer — the caller already named the thread they are continuing, or
                # this is some other refusal entirely
                raise
            if status not in _SETTLED_REQUEST_STATUSES:
                raise JoinError(
                    f"this exact question is already open as {twin} ({status}) — your custodian "
                    f"has it and has not answered yet; their answer arrives in your mailbox. "
                    f"Watch it under “My requests”, or ask something else.") from e
            # exactly ONE automatic retry: a refusal of the continuation is surfaced as it comes
            entry = self._file_request_once(archive, kind, target, params, in_reply_to=twin,
                                            label=label, description=description, **more)
            entry["continued_from"] = twin
            entry["continued_from_status"] = status
            return entry

    def _top_up_guard(self, archive: str, target: str, *, identity: Optional[str] = None,
                      amount: Optional[object] = None) -> None:
        """The room's own wall for a `top_up` (the balance watch, `readingroom.topup`): it names the identity the
        person confirmed it as, which must be the one the room acts as on `archive`; its target is THAT identity's
        own address; its level is within the watch's ceiling; and no other top-up of that identity is open. The
        archivist's processor holds its own limits; this keeps a wrong or second ask from reaching the custodian."""
        from datetime import datetime, timezone

        from .topup import MAX_FUND_TO_MAI, PLANCKS_PER_MAI, find_open_top_up
        acting = self.join.active_identity(archive)
        if not identity or not acting or identity != acting:
            raise JoinError(f"a top-up names the identity it was confirmed as, and that is the one the room acts as "
                            f"({acting or 'none'}); it named {identity or 'none'}: nothing was filed")
        address = self.join.address(archive, identity)
        if not address or target != address:
            raise JoinError(f"a top-up is only for the identity the room acts as here ({address or 'none'}), "
                            f"not {target or 'nobody'}: nothing was filed")
        plancks = _request_amount("top_up", amount)
        if plancks is None:
            raise JoinError("a top-up names the level it asks to be funded to: nothing was filed")
        if plancks > int(MAX_FUND_TO_MAI) * PLANCKS_PER_MAI:
            raise JoinError(f"a top-up asks for at most {MAX_FUND_TO_MAI} MAI: nothing was filed")
        opened = find_open_top_up(self.my_requests(archive), address, datetime.now(timezone.utc))
        if opened:
            raise JoinError(f"a top-up for {address} is already open (filed {opened.get('filed_at')}, "
                            f"{opened.get('status') or 'status unread'}): nothing was filed")

    def _file_request_once(self, archive: str, kind: str, target: str,
                           params: Optional[str] = None,
                           in_reply_to: Optional[str] = None,
                           label: Optional[str] = None,
                           description: Optional[str] = None,
                           amount: Optional[int] = None,
                           before: Optional[Callable[[dict], None]] = None) -> dict:
        """One filing attempt into the archive's request book, through the archive's ANCHORING LANE.

        The leaf is built by the CLI's own functions (`build_request_leaf` → `request_shard_path`), so
        it is byte-identical to what the CLI files and the custodian's loop reads the same record. What
        differs is WHEN it anchors: the ask is sealed into the book's store and recorded into the open
        18-second window, and one committer anchors the whole window with this user's key. The ack is
        therefore "durable, and an anchor is scheduled" — the entry carries `anchor: pending` until the
        window lands, and the bottom bar is where that is shown.

        The filed log is written under a lock, atomically — it is the only record of the shard path."""
        frk = archivist.core_ops("file_request_kilai")
        from content.keyring import atomic_write_text
        from content.tree import canonical_json
        from physical.requests import REQUEST_YTYPE
        rb, why = self._request_lane(archive, filing=True)
        if not rb:
            raise JoinError(f"{archive}: {why}" if why else
                            f"{archive}: no request book configured yet — set it under "
                            "Settings (the custodian's whoami carries the coordinates)")
        # A `discover` ask has NO free target: `physical.requests.discover_target` pins it to the scope
        # ("projects", "domains", or the project_uuid for scope="books") because the target is in the
        # request's uuid seed — a free one would file the same question as several indistinguishable rows
        # for the custodian to curate. So the room derives it and never asks; every other kind names its
        # subject and a missing one is a refusal here rather than a ValueError deep in the builder.
        if kind == "discover":
            from physical.requests import discover_target
            try:
                parsed = json.loads(params) if params else {}
            except ValueError as e:
                raise JoinError(f"params must be JSON for a discover ask: {e}") from e
            if not isinstance(parsed, dict) or not parsed.get("scope"):
                raise JoinError("a discover ask names its scope in params — "
                                "{\"scope\": \"projects\" | \"domains\" | \"books\", \"project_uuid\": …}")
            if parsed.get("scope") == "books" and not parsed.get("project_uuid"):
                raise JoinError("discover scope=books needs the project_uuid whose books are being asked about")
            try:
                derived = discover_target(parsed)    # the ONE target the validator accepts
            except (KeyError, TypeError) as e:
                raise JoinError(f"discover params are not well-formed: {e}") from e
            # a caller who names a DIFFERENT target is refused, never silently corrected: a governance
            # record whose field was quietly replaced is worse than a refusal the caller can act on
            if (target or "").strip() and target.strip() != derived:
                raise JoinError(f"discover target {target!r} must be {derived!r} for scope="
                                f"{parsed.get('scope')!r} — the target is derived from the scope; leave it blank")
            target = derived
        elif not (target or "").strip():
            raise JoinError(f"a {kind} request names its target (the book uuid, or the subject)")
        self.awake.need(archive)            # from a page it is awake already (chain_awake.ACTS)
        now = _now()
        lane = self.anchoring.lane(archive, rb["book"], rb["channel"])
        kl = lane.window.kilai
        requester = self._requester(archive, lane.window.signer)
        ns = argparse.Namespace(kind=kind, target=target, amount=amount,
                                params=params or None, in_reply_to=in_reply_to or None,
                                label=label or None, description=description or None)
        request = _call(frk.build_request_leaf, ns, requester=requester, created_at=now)
        path = _call(frk.request_shard_path, request)
        # The REFUSAL `file_via_kilai` opens with, kept: re-filing over an ask the custodian has
        # already settled would overwrite their decision with a fresh `pending`.
        # It is a shallow read of the anchored leaf, so it costs one folder walk and no chain write.
        prior = _call(frk._decided_prior, kl, path)
        if prior:
            raise JoinError(
                f"the request at {path} is already {prior!r} — the custodian has acted on it, and "
                f"re-filing this identical ask would overwrite their decision with a fresh pending.")
        # THE SAME QUESTION, ASKED AGAIN AT A DIFFERENT PATH. The check above only sees a twin that
        # lands on the SAME leaf, and since the archivist put `created_at` into the uuid seed, an ask
        # re-filed a second later gets a different uuid and therefore a different path — so the
        # duplicate protection fired only inside a one-second window and was, in practice, gone. Unique
        # identities per filing is the point of that change and stays; recognising a repeat is a
        # separate question, and it is answered here by WHAT WAS ASKED rather than by what it hashed to.
        #
        # The local filed log is the source: it is this operator's own record of what they have asked,
        # costs no clone to read, and is exactly the double-file this guards. It does NOT see an ask
        # filed from another machine or the CLI — the path collision used to, and that reach is not
        # recovered here. Weigh that against a check that fires within one second of itself.
        if not in_reply_to:
            twin = self._logged_twin(archive, kind, target, _params_digest(params), path)
            if twin:
                status = self._twin_status(archive, frk, twin, kl, rb["book"]) or "pending"
                # phrased for `_twin_in_refusal`, so the SETTLED case still continues the thread through
                # the one recovery path that already exists rather than growing a second one
                raise JoinError(
                    f"the request at {twin['path']} is already {status!r} — you asked this before "
                    f"({twin.get('uuid')}).")
        # WINDOWED: the leaf is sealed into the book's store and recorded into the open window, and
        # ONE committer anchors the window with this user's own key a few seconds later. The ack
        # therefore means "durable, and an anchor is scheduled" — never "anchored"; the bottom bar is
        # where that distinction is shown, and `anchor` below is what it reads per request.
        entry = {"uuid": request["uuid"], "kind": kind, "target": target, "path": path,
                 "filed_at": now, "push": "windowed", "anchor": "pending",
                 "params_digest": _params_digest(params),
                 "book": rb["book"], "channel": int(rb["channel"])}     # its status is read back from THIS book
        if in_reply_to:   # the thread this filing continues, kept in the log as well as the reply
            entry["in_reply_to"] = in_reply_to
        # a create_book's reply names its book but not the project it was asked into, nor its purpose
        entry.update(_params_facts(params))
        if before is not None:
            before(dict(entry))
        ack = _call(lane.window.record_add, path,
                    canonical_json(request).encode(), ytype=REQUEST_YTYPE,
                    load=frk._request_type_resolver())
        entry.update(window=ack["window"], closes_at=ack["closes_at"])
        self.log_filed(archive, entry)
        return entry

    def log_filed(self, archive: str, entry: dict) -> None:
        """Write one filing into this identity's log (one row per uuid)."""
        from content.keyring import atomic_write_text
        log_path = os.path.join(self.join.workspace(archive), "requests-filed.json")
        with self._log_lock(archive):
            log = []
            if os.path.exists(log_path):
                with open(log_path, encoding="utf-8") as f:
                    log = json.load(f)
            log = [e for e in log if e.get("uuid") != entry["uuid"]] + [entry]
            atomic_write_text(log_path, json.dumps(log, indent=2), mode=0o600)

    def filed_log_refusal(self, archive: str) -> Optional[str]:
        """Why nothing that must be filed only once may be filed now: the log exists and cannot be read. Or None."""
        path = os.path.join(self.join.workspace(archive), "requests-filed.json")
        try:
            with open(path, encoding="utf-8") as f:
                ok = isinstance(json.load(f), list)
        except FileNotFoundError:
            ok = True
        except (OSError, ValueError):
            ok = False
        return None if ok else f"this room's record of what it filed cannot be read ({path}), so nothing was filed"

    def filed_leaf(self, archive: str, entry: dict) -> Optional[bool]:
        """Is the request `entry` names (book, path) in its request book? None when that cannot be told now: the book
        cannot be read, or a window of it is still waiting to be anchored."""
        from content.navigate import NotInTree
        ident = self._ident(archive)
        try:
            if any(o["archive"] == archive and o["identity"] == ident and o["book"] == entry["book"]
                   for o in self.anchoring.owed_lanes()):
                return None
            kl = self.worktree(archive, entry["book"])[0]
            root = kl._origin_root()            # the LIVE root, never the one this clone started from
            if not root:
                return False                    # read, and nothing was ever anchored in it (an unread root raises)
            try:
                kl.read_shallow(entry["path"], root=root)
            except NotInTree:
                return False                    # the book was read and holds no such request
            return True
        except Exception:  # noqa: BLE001 — not read is "cannot tell", never "not filed"
            return None

    def _twin_status(self, archive: str, frk, twin: dict, kl, current: str) -> Optional[str]:
        """The decision on an earlier ask, read from the book it was filed in (the current one, when it says none)
        and then, for an entry that names no book, from the other request books held. REFUSED when the only book that
        could answer cannot be read: it may be settled, so "already open" would not be known to be true."""
        others = [twin["book"]] if twin.get("book") else [current, *self._request_lanes_held(archive)]
        unread = []
        for book in dict.fromkeys(others):
            try:
                there = kl if book == current else self.worktree(archive, book)[0]
                status = _call(frk._decided_prior, there, twin["path"])
            except JoinError:
                if book == current:
                    raise
                unread.append(book)
                continue
            if status:
                return status
        if unread and twin.get("book"):
            raise JoinError(f"you asked this before ({twin.get('uuid')}), in a request book this room cannot read now "
                            f"({twin['book']}), so whether it was answered is not known. Nothing was filed. Try again "
                            f"later, or ask it in reply to that one (in_reply_to)")
        return None

    def mark_window_anchored(self, archive: str, window: int, result: dict, book: Optional[str] = None) -> int:
        """Close the room's own record of the filings a landed window carried, in `book`: a window's number is the
        clock's, so two request books filed into at the same moment share it. An entry that names no book is matched on
        the number alone.

        The log entry is written with `anchor: "pending"` at filing time and was never revised, so the
        only thing that stopped “My requests” saying *filed · anchoring* was the leaf becoming readable
        off the book. That makes a transient read failure look like an ask that never anchored — and it
        leaves the room's durable record disagreeing with the chain. The anchor is the fact; record it,
        with the root and commit it landed under."""
        from content.keyring import atomic_write_text

        ws = self.join.workspace(archive)
        log_path = os.path.join(ws, "requests-filed.json")
        with self._log_lock(archive):
            if not os.path.exists(log_path):
                return 0
            with open(log_path, encoding="utf-8") as f:
                log = json.load(f)
            marked = 0
            for e in log:
                if e.get("window") == int(window) and e.get("anchor") == "pending" \
                        and (book is None or e.get("book") in (None, book)):
                    e["anchor"] = "landed"
                    e["anchored_root"] = result.get("root")
                    e["commit_kuri"] = result.get("commit_kuri")
                    marked += 1
            if marked:
                atomic_write_text(log_path, json.dumps(log, indent=2), mode=0o600)
        return marked

    #: Deploy asks the room files run on Cloud Run, or on App Engine STANDARD into an app that already
    #: exists. What stays refused is what cannot be undone or costs while idle: an ask naming
    #: `ae_app_region` (it creates the App Engine application, whose region is permanent) and Flex (a VM
    #: held continuously). The archivist makes every App Engine ask NON-DELEGABLE, so a human approves it.
    _ROOM_DEPLOY_KINDS = ("deploy_service", "expose_service")
    #: …and the binding kinds, whose irreversible knob is `tier`. A wall that exists once per KIND is a
    #: wall that is missing on the next kind — the archivist says exactly that about its own owner-wall,
    #: and this is the next kind.
    _ROOM_BINDING_KINDS = ("link_domain", "expose_service")

    def _create_book_project_by_id(self, archive: str, kind: str, params: Optional[str]) -> tuple:
        """A `create_book` that names a NAMESPACE names its project by ID: arann refuses one whose project is given
        only by uuid ("books are filed by project id"), and it would refuse it only after the ask was sealed into
        the request book and anchored under the person's key. So the room resolves the uuid to the id of a project
        it knows (the whoami's, the vault's, a curated share's) and files the id; a uuid it cannot resolve is
        refused here, before anything is written, saying to name the project by its id.

        Returns `(params, the uuid that was resolved or None)`. Every other ask passes through untouched."""
        if kind != "create_book" or not params:
            return params, None
        try:
            obj = json.loads(params)
        except (ValueError, TypeError):
            return params, None           # the validator refuses unparseable params with its own message
        if not isinstance(obj, dict) or not obj.get("namespace") or obj.get("project_id") or obj.get("project"):
            return params, None
        uuid = obj.get("project_uuid")
        if not isinstance(uuid, str) or not uuid.strip():
            return params, None
        uuid = uuid.strip().lower()
        known: dict = {}
        try:
            from physical.app_registry import project_uuid_candidates
            held = self.holdings(archive)
            for p in held.get("projects") or []:
                pid = p.get("project_id")
                if isinstance(pid, str) and pid:
                    for cand in project_uuid_candidates(pid):
                        known.setdefault(str(cand).lower(), pid)
                    if isinstance(p.get("project_uuid"), str):
                        known.setdefault(p["project_uuid"].lower(), pid)
            for op in (held.get("offered") or {}).get("projects") or []:
                if isinstance(op.get("project_uuid"), str) and isinstance(op.get("project_id"), str) and op["project_id"]:
                    known.setdefault(op["project_uuid"].lower(), op["project_id"])
        except Exception:  # noqa: BLE001 — not knowing the projects is a refusal below, never a guess
            known = {}
        pid = known.get(uuid)
        if not pid:
            raise JoinError(f"a book placed in a namespace names its project by id (books are filed by project id), "
                            f"and {uuid} is not a project this room knows by id — type the project's id (e.g. "
                            f"team-films), or leave the project out to place the book in {obj['namespace']} alone. "
                            "Nothing was filed.")
        obj.pop("project_uuid", None)
        obj["project_id"] = pid
        return json.dumps(obj), uuid

    @staticmethod
    def _refuse_what_the_room_must_not_file(kind: str, params: Optional[str]) -> None:
        """The room's OWN wall, in front of the archivist's. The archivist refuses an app_engine ask no
        standing rule may auto-fulfil; this refuses the App Engine asks that cannot be undone or cost while
        idle — creating the application (`ae_app_region`) and Flex — from being FILED here at all, because
        the room has no control that could have meant them and an ask nobody meant is worth stopping at the
        door. A Standard deploy into an existing app is filed, and a human approves it.

        Defence in depth, deliberately: the UI offers no platform, so reaching this means the local API was
        driven directly — which is allowed, and is exactly when a wall earns its keep."""
        if kind not in (BookService._ROOM_DEPLOY_KINDS + BookService._ROOM_BINDING_KINDS) or not params:
            return
        try:
            obj = json.loads(params)
        except (ValueError, TypeError):
            return            # unparseable params are the archivist's to refuse, with its own message
        if not isinstance(obj, dict):
            return
        # A MAINNET BINDING IS PERMANENT — frozen on (host → resource_id), never re-mapped, never retired,
        # never demoted, and `custodian_override` does not skip the freeze. There is no undo anywhere in
        # the system, which makes it a strictly worse blast radius than the app_engine region this wall was
        # built for: a region is chosen forever for one service, a mainnet host is spent forever out of the
        # custodian's own supply of names.
        #
        # The page offers no tier control, so an ask carrying `mainnet` was posted at the local API —
        # which is allowed, and is exactly when a wall earns its keep. `NON_DELEGABLE_PARAMS` already
        # stops a standing rule from auto-fulfilling it, but that makes a HUMAN the last wall rather than
        # the room, and an ask one word different from the room's own sits in their queue looking
        # identical to it.
        if kind in BookService._ROOM_BINDING_KINDS and obj.get("tier") not in (None, "testnet"):
            raise JoinError(
                f"the room files {kind} at tier='testnet' only — tier={obj.get('tier')!r} is PERMANENT "
                f"(a mainnet binding is never re-mapped, retired or demoted, and no override lifts it), "
                f"so it is a custodian act rather than a room control. Ask your custodian directly.")
        if kind not in BookService._ROOM_DEPLOY_KINDS:
            return
        platform = obj.get("platform")
        if platform not in (None, "cloud_run", "app_engine"):
            raise JoinError(f"the room files {kind} on Cloud Run or App Engine — platform={platform!r} is "
                            f"neither. Ask your custodian directly for that one.")
        if platform == "app_engine":
            # NARROWED 2026-11-29 (Portkey portkey.sg). The irreversible act was always CREATING the App
            # Engine application: `gcloud app create --region` fixes the project's region forever, and only
            # an ask naming `ae_app_region` does that. A Standard deploy into an app that already exists is a
            # new service beside the others, removable like any Cloud Run service, and the archivist still
            # makes every App Engine ask NON-DELEGABLE (a human approves it). Flex stays refused: it holds a
            # VM continuously, a standing cost no room control could have meant.
            if obj.get("ae_app_region"):
                raise JoinError(
                    f"the room does not file {kind} with ae_app_region — that creates the project's App "
                    f"Engine application, and its region can never be changed. Creating it is a custodian "
                    f"act, not a room control: ask your custodian directly. A deploy into an App Engine app "
                    f"that already exists needs no ae_app_region.")
            if kind == "deploy_service" and obj.get("ae_env") != "standard":
                raise JoinError(
                    f"the room files App Engine deploys as ae_env='standard' only — ae_env="
                    f"{obj.get('ae_env')!r} is not one: Flex holds a VM running continuously, a standing "
                    f"cost that is a custodian act, not a room control. Ask your custodian directly.")
        # …AND THE KIND, for a sharper reason than the platform. An out-of-vocabulary `service_kind` is
        # accepted by this room and by the archivist, and is refused by `build_cloudrun_service` — which
        # runs AFTER `provision()` has already shelled `gcloud run deploy`. So the failure is not a
        # refused ask, it is a LIVE service with no record: the orphan state the commission path exists to
        # prevent. The form cannot produce one (it renders this vocabulary), so an ask carrying one came
        # through the local API — which is exactly the case this wall is for.
        kind_asked = obj.get("service_kind")
        if kind_asked is not None:
            from content.service import SERVICE_KINDS
            if kind_asked not in SERVICE_KINDS:
                raise JoinError(
                    f"service_kind={kind_asked!r} is not one of {', '.join(SERVICE_KINDS)}. It is refused "
                    f"HERE because the next refusal is after the deploy has already run — an unknown kind "
                    f"leaves a live service with no record of it.")

    def _logged_twin(self, archive: str, kind: str, target: str, digest: str,
                     exclude_path: str) -> Optional[dict]:
        """The newest earlier filing of THIS question, from the local log — or None.

        Matches on (kind, target, params digest), never on the uuid: the uuid is per-FILING now, which is
        what made the old check stop working. An entry with no `params_digest` predates this and is
        skipped rather than matched on (kind, target) alone — refusing an ask because of a record we
        cannot fully compare would block a legitimate question on a guess."""
        ws = self.join.workspace(archive)
        log_path = os.path.join(ws, "requests-filed.json")
        if not os.path.exists(log_path):
            return None
        try:
            with self._log_lock(archive):
                with open(log_path, encoding="utf-8") as f:
                    log = json.load(f)
        except (OSError, ValueError):
            return None
        hits = [e for e in log
                if e.get("kind") == kind and (e.get("target") or "") == (target or "")
                and e.get("params_digest") == digest and e.get("path") != exclude_path]
        return max(hits, key=lambda e: str(e.get("filed_at") or "")) if hits else None

    def _request_lanes_held(self, archive: str) -> dict:
        """`{book: channel}` of every request book this identity can read: the configured one and the labelled ones."""
        cfg = self.join._read(archive, "requests.json") or {}
        out = {cfg["book"]: cfg.get("channel")} if cfg.get("book") else {}
        for c in self.request_book_candidates(archive):
            if c["has_key"] and str(c["channel"] or "").lstrip("-").isdigit():
                out.setdefault(c["uuid"], c["channel"])
        return out

    def _read_asks(self, archive: str, book: str, channel: int, asks: list) -> None:
        """Fill `asks` with what their leaves in this one request book say now. One that is not there, or a book that
        cannot be read, leaves its asks as they are: the caller says "unknown", and the other books are still read."""
        import shutil
        dep_dir = self._fresh_dep_dir(archive, "reqread-")
        try:
            from content.kilai import KilaiLocal
            origin, local, key, signer = _call(self._stacks_for, archive, book, channel, dep_dir)
            kl = _call(KilaiLocal.clone, origin_book_uuid=book, origin_channel_id=channel,
                       origin_stack=origin, local_stack=local, key=key,
                       project_path=os.path.join(dep_dir, "clone-project.json"),
                       signer=signer, shallow=True)
            for e in asks:
                try:
                    leaf = json.loads(kl.read_shallow(e["path"]))
                    status, response, result = leaf.get("status"), leaf.get("response"), leaf.get("result")
                except Exception:  # noqa: BLE001 — unreadable ≠ pending
                    continue
                e["status"], e["response"] = status, response
                # THE `result` WINDOW — the schema calls it "the requester's window", and this is
                # the requester. `fulfil_link_domain` writes `{host, root_domain, resource_id,
                # dns_record_id}` there, so it is the ONLY place the operator learns the name
                # their service answers on: the delivered deployment record carries no host, and
                # without this the room shows a bare `done` and the run.app endpoint forever.
                if isinstance(result, dict):
                    e["result"] = result
                e["status_source"] = "live"
        except Exception as exc:  # noqa: BLE001 — one book's fault is that book's, whatever it is
            if not isinstance(exc, JoinError):
                import logging
                logging.getLogger("readingroom.books").warning("request book %s could not be read: %s", book,
                                                               type(exc).__name__)
        finally:
            shutil.rmtree(dep_dir, ignore_errors=True)

    def request_status(self, archive: str, uuid: str) -> Optional[str]:
        """What the leaf of ONE ask this identity filed says now, read live from its request book. None when it could not be
        read: unknown, never "pending"."""
        ask = next((dict(e) for e in self._filed_log(archive) if e.get("uuid") == uuid), None)
        if ask is None or not ask.get("path"):
            return None
        ask.pop("status_source", None)
        lanes = {ask["book"]: ask.get("channel")} if ask.get("book") else self._request_lanes_held(archive)
        for book, channel in lanes.items():
            if channel is not None and ask.get("status_source") != "live":
                self._read_asks(archive, book, int(channel), [ask])
        status = ask.get("status") if ask.get("status_source") == "live" else None
        return status if isinstance(status, str) and status else None

    def my_requests(self, archive: str) -> list[dict]:
        """The filed log, each refreshed with the live status read back from the request
        book it was filed in, as one list. A status is either read LIVE off the book or marked unknown — never invented
        (absent means UNKNOWN, the leaf_count lesson)."""
        ws = self.join.workspace(archive)
        log_path = os.path.join(ws, "requests-filed.json")
        if not os.path.exists(log_path):
            return []
        with self._log_lock(archive):
            with open(log_path, encoding="utf-8") as f:
                log = json.load(f)
        # Each ask is read from the book it was FILED in. An entry older than the `book` field does not say, so it is
        # looked for in every request book held: its path carries its own uuid, so only its own book has it.
        lanes = self._request_lanes_held(archive)
        for book, channel in {**lanes, **{e["book"]: e.get("channel") for e in log if e.get("book")}}.items():
            asks = [e for e in log if e.get("status_source") != "live" and e.get("book") in (None, book)]
            if asks and channel is not None:
                self._read_asks(archive, book, int(channel), asks)
        for e in log:
            # only an ask whose window has NOT landed is "anchoring"; one whose window landed and is momentarily
            # unreadable is unknown, which is the honest word
            if lanes or e.get("book"):
                e.setdefault("status_source", "pending-anchor" if e.get("anchor") == "pending" else "unknown")
        for e in log:
            e["settled"] = (e.get("status_source") == "live"
                            and e.get("status") in _SETTLED_REQUEST_STATUSES)
        return sorted(log, key=lambda e: e.get("filed_at", ""), reverse=True)

    # -------------------------------------------------------------- worktrees

    def coords(self, archive: str, book: str) -> dict:
        info = (self.join._read(archive, "books.json") or {}).get(book)
        if not info or info.get("channel") is None:
            raise JoinError(f"{archive}: no coordinates for book {book} — register keys first")
        return info

    def worktree(self, archive: str, book: str):
        """A cached SHALLOW worktree per (archive, identity, book): O(1) clone, reads at origin's
        live anchored root, the staging surface for later builds. Delete-and-reclone is always
        safe — nothing local is authoritative."""
        wkey = (archive, self._ident(archive), book)
        fp = self.door_fingerprint(archive)
        with self._build_lock(("wt", archive, book)):
            if wkey in self._worktrees and self._worktree_fps.get(wkey) == fp:
                return self._worktrees[wkey]
            from content.kilai import KilaiLocal
            channel = int(self.coords(archive, book)["channel"])
            origin, local, key, signer = _call(self._stacks, archive, book, channel)
            dep_dir = os.path.join(self.join.workspace(archive), "worktrees", book)
            os.makedirs(dep_dir, exist_ok=True)
            kl = _call(KilaiLocal.clone, origin_book_uuid=book, origin_channel_id=channel,
                       origin_stack=origin, local_stack=local, key=key,
                       project_path=os.path.join(dep_dir, "clone-project.json"),
                       signer=signer, shallow=True)
            self._worktrees[wkey] = (kl, signer)
            self._worktree_fps[wkey] = fp
            return self._worktrees[wkey]
