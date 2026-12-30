"""Stack assembly: wire the built components into ONE runnable local stack from a StackConfig.

`build_stack(config)` instantiates + wires the whole pipeline: content store (local backend) →
archiver (store + mnembook) → book index + `ContentServer` (the serving permalink) → `PrincipalBook`
(physical assets). The chain client behind the mnembook is INJECTED — a local devnet or the live RPC.
Cloud mode isn't buildable yet (the `cloud_object_store` storage backend isn't built; C1 ships only
`LocalDirBackend`) — it raises, honestly, rather than pretending.

Cross-service glue: the sibling service packages are imported lazily (inside `build_stack`), so
importing this module stays cheap and the heavy deps load only when a stack is actually assembled.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

from .plan import StackConfig

_LOG = logging.getLogger("mnem.stack")

# Reserve slots in a call-34 batch for the two kuris the pallet writes ITSELF on top of `arikuris` —
# the commit yObj (`commit_kuri`) and the new root (`to_kuri`). If those count toward
# `MaxArikurisPerCommit` (to be confirmed against a live
# chain), a batch of exactly the bound would overflow by 2. Reserving the headroom keeps BOTH
# a single batch and every split slice under the bound whether or not they count — it is never wrong
# (at worst 2/2048 ≈ 0.1% unused). See `_chain_commit_root` / `_split_commit_root`.
# The commit tail itself now lives in `content.commit_root` (shared with the inventory /
# request-book anchor path); re-exported here so `COMMIT_ROOT_HEADROOM` stays importable.
from content.commit_root import COMMIT_ROOT_HEADROOM  # noqa: E402,F401


@dataclass
class VcsAnchored:
    """What a `vcs_*` wrapper did: the GitBook verb's own result (`result` — a commit kuri, a
    MergeOutcome, …) plus the ONE anchored (or enqueued) root flip that recorded it. `commit_kuri`
    is None when the verb was a NO-OP — an idempotent re-init, an up-to-date merge, or report-first
    conflicts: nothing moved, so nothing was presented, signed, or anchored."""

    result: Any
    root_kuri: Any = None
    commit_kuri: Any = None
    documents: list = field(default_factory=list)


@dataclass
class AnchorResult:
    """The outcome of `Stack.anchor_book` — did the drained batch's root actually land on the chain?

    `landed=True` MEANS the live chain custodian-metadata now equals `root_kuri` (a fresh anchor whose
    `commit_kuri` is set, an idempotent already-anchored no-op, or an empty book — all reachable). The drain
    settles a ticket `done` only on `landed=True`. `halted=True` is the stale-base HALT (another writer
    anchored first) — the batch is left retryable, never clobbered; `chain_root`/`base` say why."""

    landed: bool
    commit_kuri: Any = None
    root_kuri: Any = None
    halted: bool = False
    chain_root: Any = None
    base: Any = None
    rejected: Any = ()              # OCC: actions dropped as stale-base by the LANDED replay (empty = none)


class EscrowRefused(LookupError):
    """A new key can certainly not be put in escrow as things stand, and the message says what to do. A state that could
    not be READ raises something else. This attempt wrote nothing when it is raised before the book is made; an earlier
    run of the same request may have. Keep a message under 550 characters: a hosted toolbox cuts an error at 600."""


class NonConstructiveTransition(RuntimeError):
    """Refused: a custodian-metadata transition whose `to_root` would SILENTLY drop content the base
    root held — a book RESET, like formatting a disk. The on-chain CAS (`from_kuri == current`) does
    NOT catch this: it guards a moved base, not a `to_root` that fails to build ON the base. Rebase
    (build on the current root so any removal is explicit) — or, to genuinely reset, authorize it:
    `allow_reset=True`, reachable ONLY via a custodian-approved reset in the request book (the
    double-confirm)."""


class MasterStoreIncomplete(RuntimeError):
    """Refused: an anchor whose closure the MASTER store-of-record does not durably hold. On a stack with a
    `durable_backend_factory` (a non-master writer — a laptop/VM), every anchor first PUSHES its blobs to
    the master and re-checks; this is raised only when the master STILL lacks a blob after the push (a real
    master-side failure). It is the fail-closed write gate: a local machine can never attest a root the
    shared store can't resolve (the orphaned-store class). Retry the push / check the media server; do not
    anchor against a local-only store on a master-backed deployment."""



#: How many attempts an anchor makes against a moved root (`Mismatch`, `AlreadyLocked`) before it reports
#: the window not landed. The default of every anchor path's `max_attempts`, and one of the two numbers
#: `session_commit.keeper_max_seconds` is derived from.
ANCHOR_MAX_ATTEMPTS = 5


def _progress(progress: Any, stage: str, detail: Any = None) -> None:
    """Report an anchor stage to the committer's `progress` callback, never letting it raise —
    see `session_commit.report_stage`, which this defers to."""
    if progress is None:
        return
    from .session_commit import report_stage
    report_stage(progress, stage, detail)


def _block_of(receipt: Any) -> Any:
    """The block a chain receipt landed in, when the receipt says; None when it does not (the
    single-extrinsic commit modes return no receipt)."""
    try:
        n = getattr(receipt, "block_number", None)
        return int(n) if n is not None else None
    except Exception:  # noqa: BLE001 — a lazily-queried block number is display, never a failure
        return None


def _count(writes: Any) -> Any:
    try:
        return int(writes.pending)          # a property: the buffered objects about to be flushed
    except Exception:  # noqa: BLE001 — a count for display only
        return None


def _read_back(store: Any, kuris: list, *, workers: int = 8) -> dict:
    """Fetch `kuris` from `store` — ONE read authorization, then concurrently — and return `{kuri: bytes}`.
    Raises on the first that is missing or fails its content-address check: this is a durability read,
    not a warm-up. The bytes are returned so the caller's next walk can use them rather than read again."""
    if not kuris:
        return {}
    # THE WHOLE SET IN ONE REQUEST FIRST, where the store batches — `ContentStore.read_batch` re-hashes
    # every object with the store's own hasher, so this is the same end-to-end read `get` makes, one round
    # trip instead of one per object. Whatever it did not serve is authorized and read as before.
    held: dict = {}
    batch = getattr(store, "read_batch", None)
    if callable(batch):
        try:
            held = dict(batch(kuris) or {})
        except Exception:  # noqa: BLE001 — a batch is a transport optimisation; per-object is the answer
            held = {}
    rest = [k for k in kuris if k not in held]
    if not rest:
        return held
    pre = getattr(store, "prefetch", None)
    if callable(pre):
        pre(rest)
    if len(rest) == 1 or workers <= 1:
        held.update({k: store.get(k) for k in rest})
        return held
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(workers, len(rest))) as pool:
        held.update(zip(rest, pool.map(store.get, rest)))
    return held


class _PipelineOverlay:
    """The store a pipelined lane reads through while the lane before it is still writing: the
    predecessor's buffered objects (sealed, content-addressed) first, the store for everything else.

    Only ever applied when this attempt's base IS the predecessor's predicted root (see
    `anchor_actions_delta`), and nothing built on it is submitted before the predecessor has landed —
    by which point every object served from here is durable. `prefetch` is not asked for what is held:
    minting a read grant for an object not yet written only buys a refused read."""

    def __init__(self, store: Any, held: dict):
        self._store, self._held = store, held

    def get(self, kuri: str) -> bytes:
        got = self._held.get(kuri)
        return got if got is not None else self._store.get(kuri)

    def read_batch(self, kuris) -> dict:
        kuris = list(kuris)
        out = {k: self._held[k] for k in kuris if k in self._held}
        rest = [k for k in kuris if k not in out]
        batch = getattr(self._store, "read_batch", None)
        if rest and callable(batch):
            out.update(batch(rest) or {})
        return out

    def prefetch(self, kuris, *args, **kw):
        forward = getattr(self._store, "prefetch", None)
        rest = [k for k in kuris if k not in self._held]
        return forward(rest, *args, **kw) if (rest and callable(forward)) else 0

    def has(self, kuri: str) -> bool:
        return kuri in self._held or self._store.has(kuri)

    def __getattr__(self, name: str):
        return getattr(self._store, name)


class _ReadBack:
    """A store facade serving the bytes `_read_back` just fetched — and verified — from the store of
    record, and everything else from the store itself. So the gate's `diff_trees` walks the new tree once
    on EVERY backend: before this it re-read each rebuilt folder, which a `CachingProxyBackend` absorbed
    and a direct cloud or local store did not (a test gate: one extra GET per rebuilt folder per window).

    Serving these bytes is not a shortcut around the check: they WERE the check — read end-to-end from the
    store, re-hashed by `ContentStore.get`, moments ago."""

    def __init__(self, store: Any, held: dict):
        self._store, self._held = store, held

    def get(self, kuri: str) -> bytes:
        got = self._held.get(kuri)
        return got if got is not None else self._store.get(kuri)

    def __getattr__(self, name: str):
        return getattr(self._store, name)


_LANDED_LOCK = threading.Lock()   # guards `Stack._landed_commits` (see `_remember_commit`)


@dataclass
class Stack:
    """A wired, runnable archiving stack."""

    config: StackConfig
    make_store: Any       # book_uuid -> ContentStore: each book's content lives in its OWN namespace
    books: Any            # book_uuid -> TreeBook (the in-process tree state)
    repository: Any       # the lookup-path index (path→kuri projection); also the server's PathIndex
    server: Any
    mnembook: Any
    inventory: Any
    outbox: Any = None    # the chain-write queue (async / lazy-chain path); None -> sync-only
    pusher: Any = None    # W2: optional (book, new_root, fragment, commit_kuri) -> PushResult — pre-stage the
                          # commit-delta to receivers BEFORE anchoring. None -> no push (local-only commit).
    last_push_result: Any = None   # the most recent push outcome, for the backup advisory
    last_rescue: Any = None        # the most recent B#3b rescue outcome (rescue_stranded), for the operator
    resolve_principal: Any = None  # address -> co-controlled addresses (Phase 2c multi-key read-ACL); built
                                   # when build_stack gets a `verify`; pass to the index's build_index_app
    triage_agent: Any = None  # the deployment's chat_triage_agent address (ss58). When set, EVERY book this
                              # stack creates auto-grants it READ (listener) — see `_grant_triage`. Set it once
                              # the agent is minted (founder: after the inventory book; a joiner: from packet 2,
                              # before creating any book). Read-only by design — the agent analyses, never writes.
    keyring: Any = None   # book_uuid -> content key (the per-book-key model — content/keyring.py). A kuri
                          # addresses the SEALED blob, so each book is sealed with ITS OWN key; `key_for(book_uuid)`
                          # resolves it. A single-key deployment is a KeyRing with one `default` (backward-compat);
                          # per-book deployments map each book. `build_stack` always sets this (never None post-build).
    keyring_paths: tuple = ()   # where mint_book_key AUTO-PERSISTS (≥2 for redundancy). Set it and every mint
                                # saves + verifies to these paths in the same call — removing the "remember to
                                # save_keyring" footgun (a key minted but never saved). Empty = manual save only.
    keyring_source: Any = None    # `() -> KeyRing`: the SAVED keyring as it is now, for a hand whose ring is a copy from its
                                # start and which has no `keyring_paths` (a mounted secret). See `refresh_keyring`.
    keyring_saver: Any = None     # `(book_uuid) -> None`: put the new key in its durable home and be sure of it, or raise.
                                # For a hand that saves somewhere other than `keyring_paths` (a secret manager).
    durable_backend_factory: Any = None  # book_uuid -> store.Backend for the MASTER store-of-record (the
                                # custodian's media server / cloud bucket). Set on a NON-master writer (a
                                # laptop/VM whose own store is scratch): every anchor then PUSHES its closure
                                # to the master + VERIFIES the master holds it BEFORE attesting — the
                                # fail-closed write gate (turns "anchoring tools use the cloud store" from a
                                # discipline into an enforced gate). None → this stack's own store IS its
                                # master (a single-node deployment); the local verify-after-write suffices.
    pending_heads: Any = None   # the pending-head store (index.pending_head — channel-commit-policy step 4):
                                # the committer-signed CAS row a checkpoint window advances per write and
                                # recovers from after a crash. None → checkpoint windows unavailable; every
                                # write anchors per update (the default, and every pre-step-4 stack).
    escrow: Any = None    # K2 keyring escrow (`content.escrow.EscrowConfig`): every key this stack mints is
                          # sealed under the custodian principal book's own key and filed there, on chain
                          #. None = UNCONFIGURED: a keyring-mode stack
                          # (`keyring_paths` set) then REFUSES to mint. False = deliberately off (throwaway
                          # chains, tests). See `mint_book_key` / `flush_escrow`.
    half_saved: set = field(default_factory=set)   # books whose key was read from one saved home while another lacks it
    escrow_seen: dict = field(default_factory=dict)   # channel -> (root, books escrowed there, "" | "home" | "successor")
    escrow_pending: list = field(default_factory=list)   # book uuids minted here whose escrow has not yet
                          # read back on chain (the home book did not exist yet, or a filing failed — D2)
    pinned_projections: set = field(default_factory=set)   # book uuids whose projection is
                                # authoritative (`pin_projection`): `_book` does not freshen them.
    refresh_index_on_anchor: bool = True  # IS `repository` THE DEPLOYMENT'S INDEX? True (the default, and
                                # every server / single-node / test stack): after a LANDED delta anchor
                                # (`anchor_actions_delta`) this stack projects the new root into its own
                                # `repository` — the index its readers query. False: `repository` is a
                                # SCRATCH projection nothing reads (a kilai gateway lane's `dep_dir/index.db`
                                # — the deployment's real index is refreshed server-side by the chain
                                # watcher), so that refresh is skipped. It is a measurable per-lane cost
                                # on a deployed committer, mostly `derive_public_posts` reading leaves serially,
                                # for rows no reader asks for. Set by `bootstrap.kilai.build_stacks`.
    placements: dict = field(default_factory=dict)   # NS6: book uuid -> where a book this stack made for the
                                # system was placed (`physical.system_namespaces`: placed / pending / root).
                                # A PENDING one was provisioned unparented because its namespace did not exist
                                # yet; callers copy it into their result (`placement_of`).

    def book_store(self, book_uuid: str) -> Any:
        """The per-book content store (its backend namespaced by bookUUID). Because a book's blobs live in
        their own namespace, deleting or migrating a book never touches another book's content — so
        `safe_migrate`/replication are per-book-correct by construction (no cross-book sharing, no
        ref-counting). Used for replication, migration, and direct reads of a book's content."""
        return self.make_store(book_uuid)

    def book_for(self, book_uuid: str) -> Any:
        """The `TreeBook` for a book by UUID ALONE — the app-facing convenience: an app runtime holds a
        book_uuid (+ its content key) but not the channel, so resolve the channel from the chain
        (`channel_for_book`) and return the bound book. Same object `_book` caches, so reads/writes go
        through the stack's backend (gateway or local). Raises `KeyError` if no channel is bound."""
        channel_id = self.mnembook.channel_for_book(book_uuid)
        if channel_id is None:
            raise KeyError(f"no channel bound to book {book_uuid!r}")
        return self._book(book_uuid, int(channel_id))

    def _book(self, book_uuid: str, channel_id: int) -> Any:
        """Get-or-create the `TreeBook` for a book, bound to one channel (a mnembook). Each book gets its
        OWN store (namespaced by bookUUID) + archiver, so content is isolated per book."""
        book = self.books.get(book_uuid)
        if book is None:
            from content.archiver import Archiver
            from content.treebook import TreeBook
            archiver = Archiver(self.make_store(book_uuid), self.mnembook)  # per-book store namespace
            book = TreeBook(archiver, channel_id=channel_id, book_uuid=book_uuid,
                            repository=self.repository)  # write-through persists the projection
            self.books[book_uuid] = book
        elif book.channel_id != channel_id:
            raise ValueError(f"book {book_uuid!r} is bound to channel {book.channel_id}, not {channel_id}")
        # Keep the in-memory tree FRESH: a long-lived stack falls behind when ANOTHER writer advances the
        # book (e.g. the archivist reading a new user's just-filed commit), and a fresh stack starts empty.
        # The lookup-path projection is the base (cheap, and it includes not-yet-anchored local commits) —
        # but it is a PER-PROCESS cache, and on a multi-instance deployment (several warm server instances,
        # each with its own in-memory repository) it can be BEHIND: trusting it alone left a warm instance
        # serving its own stale root for its whole life (the `Databook._ensure_current` fault). So the chain is
        # read, and its root replaces the base only on POSITIVE evidence that
        # the base is stale (`content.commit_root.freshen_verdict`: in the anchored history, or on a
        # rewound thread). A base the chain never anchored, or one this process changed while the chain
        # did not move, is kept: "the chain root differs" alone proves nothing.
        #
        # THE CHAIN IS NOT READ AT ALL when:
        #   · the book is PINNED (`pin_projection`) — a kilai worktree's fork, whose projection IS its truth
        #     (its own push/pull sync it with origin) and which must open with the chain unreachable;
        #   · this book has an OPEN outbox / checkpoint tail — ahead by construction, and the lazy-chain
        #     write path must keep working with the chain unreachable.
        # A chain read that raises propagates: no silent fallback. A genuinely new book (nothing
        # persisted/anchored) stays empty; file()/commit() create it. The CAS in commit() is still
        # authoritative for writes.
        from content.commit_root import (freshen_lock, freshen_memo, freshen_verdict, read_chain_tip,
                                         tip_is_current)
        if book_uuid in self.pinned_projections:
            latest = self.repository.root_kuri(book_uuid) if self.repository is not None else None
            if latest is None and book.root_kuri is None:       # a pinned book's cold open: the chain seeds it
                latest = self.mnembook.channel_custodian_metadata(channel_id)
            if latest and latest != book.root_kuri:
                book.load(latest)
            return book
        memo = freshen_memo(self.repository)
        open_tail = self._has_open_tail(book_uuid, channel_id)
        # The chain reads happen OUTSIDE the lock, so concurrent readers do not queue on RPC latency; the
        # lock covers only re-read + decide + load. A tip older than an observation another freshen recorded
        # meanwhile is re-read inside the lock (`tip_is_current`).
        tip = None if open_tail else read_chain_tip(self.mnembook, channel_id, memo, book_uuid)
        with freshen_lock(self.repository, book_uuid):           # one freshen per (repository, book)
            latest = self.repository.root_kuri(book_uuid) if self.repository is not None else None
            base = latest or book.root_kuri                       # read INSIDE the lock
            if not (base and open_tail):
                if tip is None or not tip_is_current(memo, book_uuid, tip):
                    tip = read_chain_tip(self.mnembook, channel_id, memo, book_uuid)
                anchored, behind = freshen_verdict(self.mnembook, channel_id, book.store, base,
                                                   memo=memo, memo_key=book_uuid, tip=tip)
                if base is None or behind:
                    latest = anchored            # nothing local, or a provably stale local base
            if latest and latest != book.root_kuri:
                book.load(latest)
        return book

    def discard_unanchored(self, book_uuid: str, channel_id: int) -> Any:
        """Throw away this process's UNANCHORED work on `book_uuid` and reload the chain root — the explicit
        decision a `content.commit_root.ProjectionConflict` asks for after a head-moving revert landed under
        that work. Returns the reloaded book."""
        from content.commit_root import forget_local_write, freshen_lock
        with freshen_lock(self.repository, book_uuid):           # not interleaved with a freshen
            forget_local_write(self.repository, book_uuid)
            book = self.books.get(book_uuid)
            root = self.mnembook.channel_custodian_metadata(channel_id)
            if book is not None and root and root != book.root_kuri:
                book.load(root)
        return self._book(book_uuid, channel_id)

    def _note_anchored(self, book_uuid: str, root_kuri: Any, commit_kuri: Any, *, observe: bool = True) -> None:
        """An anchor of `root_kuri` LANDED (commit `commit_kuri`): it is no longer this process's UNANCHORED
        work, and the commit it landed is the head this process now knows. Called from `_chain_commit_root`
        whenever it is given a `book_uuid` (sync, delta, vcs, anchor_book), and explicitly by
        `checkpoint_flush`, which calls the tail WITHOUT one (passing it would enable the split path).
        Anchors that land outside this stack are caught by the freshen itself when it sees the chain root
        equal our root. `observe=False` for a commit that did not move the root (never the stable head)."""
        from content.commit_root import note_anchored
        note_anchored(self.repository, book_uuid, root_kuri, commit_kuri, observe=observe)

    def pin_projection(self, book_uuid: str) -> None:
        """Make this stack's PROJECTION authoritative for `book_uuid`: `_book` stops consulting the chain
        for it (beyond seeding a cold, empty open). For a book whose local state is deliberately divergent
        from the channel it shares a uuid with — a kilai worktree's fork, synced by its own push/pull — so
        an unpushed local commit is never second-guessed, and the worktree opens offline."""
        self.pinned_projections.add(book_uuid)

    def _has_open_tail(self, book_uuid: str, channel_id: int) -> bool:
        """Whether this stack holds commits for `book_uuid` that are queued for the chain but not landed —
        an open outbox row, or a checkpoint pending head whose pending root is AHEAD of its anchored one.
        Its projection is then ahead of the chain by construction, so `_book` neither reads nor defers to
        the chain root. A pending-head record OUTLIVES its flush (pending == anchored afterwards): that is
        a closed window, and counting it as open would stop this book from ever following the chain."""
        if self.outbox is not None and any(getattr(w, "book_uuid", book_uuid) == book_uuid
                                           for w in self.outbox.pending(channel_id)):
            return True
        rec = self.pending_heads.get(channel_id) if self.pending_heads is not None else None
        return (rec is not None and getattr(rec, "book_uuid", book_uuid) == book_uuid
                and rec.pending_root_kuri != rec.anchored_root_kuri)

    def file(self, book_uuid: str, path: str, data: bytes, channel_id: int, *, key: bytes, signer: Any) -> str:
        """File content at a logical path in the book's tree (seal → store → leaf arikuri →
        re-cascade → new root_kuri). Returns the leaf kuri."""
        return self._book(book_uuid, channel_id).file(path, data, key=key, signer=signer)

    def retrieve(self, book_uuid: str, path: str, channel_id: int, *, key: bytes) -> bytes:
        """Resolve the path through the book's tree → fetch + decrypt."""
        return self._book(book_uuid, channel_id).retrieve(path, key=key)

    def list(self, book_uuid: str, channel_id: int, path: str = "/") -> Any:
        """The direct children of a folder in the book's tree (the O(folder) listing surface)."""
        return self._book(book_uuid, channel_id).list(path)

    def root_kuri(self, book_uuid: str) -> Any:
        """The book's current whole-book version (None if nothing filed)."""
        book = self.books.get(book_uuid)
        return book.root_kuri if book is not None else None

    def serve_sealed(self, book_uuid: str, path: str) -> bytes:
        """The serving-surface bytes (sealed at rest) — what the local media server returns."""
        return self.server.serve(book_uuid, path)

    def permalink(self, book_uuid: str, path: str) -> str:
        return self.server.permalink(book_uuid, path)

    # ---- channel provisioning (passthroughs to the mnembook client; chain-touching) ----
    def create_channel(self, configurator: str, *, signer: Any) -> int:
        """Create a mnembook (channel); returns the new channel id."""
        return self.mnembook.create_channel(configurator, signer=signer)

    def create_book(self, configurator: str, *, signer: Any, bind_uuid: bool = True,
                    app_id: "Optional[str]" = None, committed_at: "Optional[str]" = None,
                    purpose: str = "", inventory: Any = None,
                    origin_request: Any = None, namespace_channel: "Optional[int]" = None,
                    role: "Optional[str]" = None, namespace: "Optional[str]" = None,
                    ledger: Any = None, placement: "Optional[dict]" = None, making: Any = None) -> tuple[int, str]:
        """Create a mnembook AND bind its REAL, globally-unique bookUUID on-chain, so a portable
        `mnem://<chain>/<bookUUID>/…` identity resolves `bookUUID → channel`. Returns
        `(channel_id, book_uuid)`. The bookUUID = `uuid5(genesis-hash : channel_id)` (derived from the chain
        coordinates — NEVER the human label, which collides). Binding is **bind-once**. Pass
        `bind_uuid=False` to skip the binding on a chain that predates the `BookUuidOf` map (the channel is
        still created; bind it later after the runtime upgrade).

        BOOK OWNERSHIP (every book belongs to an application): pass `app_id`
        (+ `committed_at`) and the new book is REGISTERED under that app — a `book_registration` filed into
        this stack's inventory, so the book is attached to its app at birth (no orphans). Omitted only for the
        low-level/founding path that predates the registry; those books get attributed to a system app via a
        one-time seed (`register_book`).

        `origin_request` STAMPS that registration with the governance request this book fulfils — the
        at-least-once dedup key an adopter resolves before provisioning (`register_book`;
        `physical.app_registry.find_registration_by_origin_request`). It only means anything when the book
        is REGISTERED, so passing it without `app_id` RAISES rather than silently dropping the stamp: a
        dropped stamp is invisible until a re-drive finds nothing to adopt and mints a second book, which
        is the exact failure the key exists to prevent.

        `namespace_channel` (NS2a) creates the channel UNDER that namespace in one act (`channel_added_under`,
        `create_channel_under`) and stamps the registration with it and `role`. The caller resolves and checks the namespace
        (active in the ledger, marked on chain) BEFORE calling: this method only acts.

        `namespace` (NS6) is where a book the SYSTEM makes for itself belongs (`physical.system_namespaces`): a
        path (`/system`, `/directory`, or the one a request named), `ROOT` (deliberately at the root: a sudo
        authority's books), or `UNNAMED` (none was named: PENDING, with no lookup and no guess). A path is
        resolved through `ledger` (default: `inventory`, then `self.inventory`) and the chain. When it resolves,
        the channel is created under it; when it does not — every chain before NS5 has no `/system` or
        `/directory` — or the chain refuses this signer a place there (a person signing their own principal
        book holds no seat on `/directory`), the book is created UNPARENTED exactly as before, and the placement
        is recorded PENDING: on `self.placements[book_uuid]`, on its registration (`namespace_pending`) when one
        is filed, and in a log line, so NS5's sweep finds it. It never fails the act and never claims a
        placement it did not make. With `namespace_channel` also given, that channel is used as is (founding,
        which has just made the namespace) and a refusal raises, as on the NS2a path.

        `placement` (NS6) FOLLOWS a placement another book already got (`placement_of`) instead of looking the
        namespace up again: a placed one puts this book in the same channel (falling back to pending on a chain
        refusal, like a resolved one); a pending one makes this book pending too, with no second lookup — so a
        book can never be placed where its sibling was refused.

        `making` (`bootstrap.making.Making`): the channel is noted for its request before it is made, and an earlier try's
        channel is finished instead of a second one being made."""
        from content.book_id import book_uuid as _book_uuid
        from physical import system_namespaces as sysns
        if origin_request and not app_id:
            raise ValueError("create_book: origin_request needs app_id — the dedup key is a field ON the "
                             "book_registration, so an UNregistered book cannot carry it, and a re-drive "
                             "would find nothing to adopt and mint a second book")
        fallback = False
        if placement is not None:
            placement = dict(placement)
            if placement.get("placement") == sysns.PLACED:
                namespace_channel, fallback = int(placement["namespace_channel"]), True
            elif placement.get("placement") == sysns.PENDING:
                placement = sysns.pending(placement.get("namespace"),
                                          f"follows a sibling book that is pending: {placement.get('why') or ''}")
            else:
                placement = sysns.at_root()
        elif namespace is not None and namespace_channel is not None:
            placement = sysns.placed(namespace, int(namespace_channel))
        elif namespace is not None:
            placement = self.resolve_placement(namespace, ledger=ledger if ledger is not None else inventory)
            if placement["placement"] == sysns.PLACED:
                namespace_channel, fallback = placement["namespace_channel"], True
        # In a namespace the channel is created UNDER it in one act (`channel_added_under`), so no failure
        # between two extrinsics can leave a root channel behind.
        def new_channel() -> int:
            nonlocal namespace_channel, placement
            if namespace_channel is not None:
                try:
                    return self.mnembook.create_channel_under(int(namespace_channel), configurator, signer=signer)
                except Exception as exc:  # noqa: BLE001 — only a resolved system placement falls back, and only on
                    # the chain's own "not yours to place there", which is answered before any channel exists
                    if not (fallback and sysns.is_placement_refusal(exc)):
                        raise
                    placement = sysns.pending(placement["namespace"],
                                              f"the chain refused this signer a place under ch{namespace_channel} "
                                              f"({exc})")
                    namespace_channel = None
            return self.mnembook.create_channel(configurator, signer=signer)
        cid = making.run(new_channel) if making is not None else new_channel()
        bk = _book_uuid(self.mnembook.genesis_hash(), cid)
        if placement is not None:
            self.placements[bk] = placement
            if placement["placement"] == sysns.PENDING:
                sysns.log_pending(placement, book_uuid=bk, channel_id=cid, what=purpose or "book")
        if bind_uuid and not (making is not None and self.mnembook.book_uuid_of(cid) == bk):
            self.mnembook.set_book_uuid(cid, bk, signer=signer)
        # no agent is configured on most archives, and the chain cannot be asked about nobody (a TypeError)
        if self.triage_agent and (making is None or not self.mnembook.is_listener(cid, self.triage_agent)):
            self._grant_triage(cid, signer=signer, configurator=configurator)
        if app_id:
            # `inventory` threads the CALLER's open book through — `register_book` already accepts one;
            # without a way to pass it here, a caller that opened its own ledger still had its
            # REGISTRATIONS fall back to `stack.inventory`. See provision_book.
            ns_kw = ({"namespace_channel": int(namespace_channel), "role": role}
                     if namespace_channel is not None else {})
            marker = sysns.pending_marker(placement)
            if marker:
                ns_kw["namespace_pending"] = marker
            self.register_book(bk, cid, app_id, signer=signer, committed_at=committed_at or "",
                               purpose=purpose, inventory=inventory, origin_request=origin_request, **ns_kw)
        return cid, bk

    def resolve_placement(self, namespace: str, *, ledger: Any = None) -> dict:
        """READS ONLY. Where a book the system makes for itself goes (NS6, `physical.system_namespaces`):
        `ROOT` → the root by design; `UNNAMED` → PENDING with no namespace named (nothing is read); a path → the
        channel the ledger (`ledger`, else `self.inventory`) holds for it, checked marked on chain — else PENDING
        with the reason. Never raises for "absent"."""
        from physical import system_namespaces as sysns
        if namespace == sysns.ROOT:
            return sysns.at_root()
        if namespace == sysns.UNNAMED:
            return sysns.pending(None, "no namespace was named")
        inv = ledger
        if inv is None:
            try:
                inv = self.inventory
            except Exception:  # noqa: BLE001 — an unopenable default ledger is "cannot resolve"
                inv = None
        ns_ch, why = sysns.resolve_namespace(self.mnembook, inv, namespace)
        return sysns.placed(namespace, ns_ch) if ns_ch is not None else sysns.pending(namespace, why)

    def placement_of(self, book_uuid: str) -> "Optional[dict]":
        """Where `book_uuid` was placed when this stack made it (NS6), or None when it was made without a
        system namespace in mind. A copy, for a caller's result."""
        p = self.placements.get(book_uuid)
        return dict(p) if p is not None else None

    def register_book(self, book_uuid: str, channel_id: int, app_id: "Optional[str]", *, signer: Any,
                      committed_at: str, purpose: str = "", inventory: Any = None,
                      origin_request: Any = None, origin_requester: Any = None,
                      namespace_channel: "Optional[int]" = None, role: "Optional[str]" = None,
                      namespace_pending: "Optional[str]" = None, lifecycle: "Optional[str]" = None,
                      history: "Optional[list]" = None, name: "Optional[str]" = None) -> tuple:
        """Attach an EXISTING book to an application — file a `book_registration` into an inventory book
        (defining the type on first use). Idempotent: the record's uuid is deterministic on book_uuid, so
        re-registering re-attributes rather than duplicating. Use to seed ownership for books that predate the
        registry, or to transfer a book between apps.

        `inventory` defaults to `self.inventory` (the deployment's own inventory); pass an authority's OWN
        inventory book (opened via `conversation_book`) to file the ownership record where THAT authority keeps
        its ledger — e.g. the custodian's own inventory book when a governance `create_book` request is fulfilled,
        the twin of where `register_encryption_key` files key custody.

        `origin_request` (optional) stamps the registration with the uuid of the governance REQUEST this
        book fulfilled — the dedup key the `create_book` tool resolves before provisioning, so a re-driven
        approval of the same request ADOPTS this book instead of minting a second one. `origin_requester`
        (optional, stamped alongside it) records WHOM that request created the book for — the adoption
        entitlement `create_book` checks before handing back coordinates or re-attempting key delivery,
        so adoption stays "the same request, re-driven" now that non-owner project members can create.

        `app_id=None` with a `namespace_channel` registers a book that sits in a namespace and belongs to NO
        project (D7, NS2b) — there is no project to check first; the namespace is its home. `app_id=None`
        without a namespace is refused (`build_book_registration`).

        `lifecycle` / `history` (O17 R3): a RE-registration of an existing book must pass its archive state
        through, or the re-file would silently un-archive it.

        `name` (optional, kilai build plan K1): the book's NAME in its namespace — a repo's name, e.g.
        `mnem-core` in `/kilai/mnemproject`. It is what a name-form link resolves (`mnem::<chain>/<path>/<name>`).
        Omitted, the record carries the name it always did (the book uuid)."""
        from physical.app_registry import SYSTEM_APPS, build_book_registration, project_id_of
        inv = inventory if inventory is not None else self.inventory
        if app_id is None and namespace_channel is None:
            raise ValueError("register_book: a book with no project must name the namespace it sits in")
        # REGISTER-PROJECT-FIRST: a book may only be attributed to a project that EXISTS — a built-in SYSTEM
        # project (the custodian's own system project id), or an ACTIVE project already filed in THIS inventory.
        # `list_projects()` normalizes BOTH native `project` records (incl. an installed app, kind=application)
        # AND legacy `application` records, so a project registered either way is visible here. Reject an
        # unregistered/foreign id rather than mint a book_registration pointing at no project: the integrity
        # half of "every book belongs to a project" (the create-time wall, re-checked at decision time).
        if app_id is not None and app_id not in SYSTEM_APPS:
            active = {project_id_of(p) for p in inv.list_projects()
                      if p.get("status", "active") == "active"}
            if app_id not in active:
                raise ValueError(
                    f"register_book: {app_id!r} resolves to no active project in this inventory — register "
                    f"the project first (file_project / new_project), or attribute the book to a system "
                    f"project {sorted(SYSTEM_APPS)} (register-project-first)")
        # REGISTER-OR-UPGRADE the book-local type, not if-absent-only. `file_book_registration` validates
        # strict (`additionalProperties: False`) against THIS book's own `/.ytypes/book_registration.ytype`,
        # so a ledger provisioned by an older build would REJECT any newly-added property — which is
        # how adding `origin_request` would break every older custodian ledger (an orphan book, a
        # minted key and a live grant with no registration). `ensure_book_registration_type` compares
        # `$version` and re-defines only when the book's copy is older; a no-op (no leaf, no anchor) once
        # the ledger is current, and it never downgrades a ledger that is AHEAD of this build.
        inv.ensure_book_registration_type(signer=signer, committed_at=committed_at)
        reg = build_book_registration(book_uuid, channel_id, app_id, purpose=purpose,
                                      origin_request=origin_request, origin_requester=origin_requester,
                                      namespace_channel=namespace_channel, role=role,
                                      namespace_pending=namespace_pending, lifecycle=lifecycle,
                                      history=history, **({"name": name} if name else {}))
        return inv.file_book_registration(reg, signer=signer, committed_at=committed_at)

    def _grant_triage(self, channel_id: int, *, signer: Any, configurator: Any = None) -> None:
        """Auto-grant the deployment's `chat_triage_agent` READ (listener) on a just-created book, so the
        conversation-analysis agent sees EVERY book — the transcript AND the content changes that followed it
        (the reason it's every book, not just the inventory). **Listener only** — never an actant: the agent
        analyses + proposes, it never writes. A listener grant is the READ-ACL half; under the per-book-key
        model each book has its OWN key, so on a per-book-keyed deployment the agent must ALSO hold that book's
        key to decrypt (sealed to it like any reader). On a single-key deployment the
        one content key it holds covers every book, so the listener grant alone suffices. Bundled into the
        create call the operator authorized.

        No-op when EITHER (a) no triage agent is configured (`self.triage_agent` unset), OR (b) the triage
        agent IS this book's `configurator` — a book the agent OWNS (its own conversation book) needs no
        self-listener grant, and attempting it signed by anyone but the agent is exactly the `CallForbidden`
        that forced setup trial-and-error (the pallet requires `channel.configurator == signer` for a
        listener add)."""
        if self.triage_agent and self.triage_agent != configurator:
            self.mnembook.add_listener(channel_id, self.triage_agent, signer=signer)

    def provision_agent(self, agent_addr: str, *, sudo_signer: Any, fund_amount: int = 0) -> dict:
        """Make a fresh agent key USABLE on the chain in ONE idempotent call — the missing step that forced
        the setup trial-and-error (`InvalidNode` on a 0-balance address → scribe-set required → `CallForbidden`).
        A brand-new sr25519 address is `InvalidNode` for any channel ACL add until it is (1) FUNDED so the
        account exists, (2) in the SCRIBE set (the pallet's 'known nodes' gate every actant/listener must
        pass), and (3) in the CUSTODIAN set (so it can CREATE its own channel — e.g. its conversation book,
        where it must be the configurator). Funds via a real transfer AND signs the sudo set-adds with
        `sudo_signer` (the deployment sudo key, which is also the funding source).

        IDEMPOTENT: each step is skipped when already satisfied — funding only if the free balance is below
        `fund_amount` (0 ⇒ never fund), scribe/custodian only if not already a member (checked with
        `is_node_in_scribe_set` / `is_node_in_custodian_set`). Returns `{"funded", "scribe", "custodian"}`
        booleans of what it actually did. Call BEFORE `create_conversation_book` (or any channel the agent
        must own/write)."""
        did = {"funded": False, "scribe": False, "custodian": False}
        if fund_amount and self.mnembook.free_balance(agent_addr) < fund_amount:
            self.mnembook.transfer(agent_addr, fund_amount, signer=sudo_signer)
            did["funded"] = True
        if not self.mnembook.is_node_in_scribe_set(agent_addr):
            self.mnembook.force_add_scribe(agent_addr, signer=sudo_signer)
            did["scribe"] = True
        if not self.mnembook.is_node_in_custodian_set(agent_addr):
            self.mnembook.force_add_custodian(agent_addr, signer=sudo_signer)
            did["custodian"] = True
        return did

    def create_principal_book(self, operator: str, *, signer: Any, bind_uuid: bool = True,
                              namespace: "Optional[str]" = "unnamed", namespace_channel: "Optional[int]" = None,
                              ledger: Any = None) -> tuple[int, str]:
        """Create the operator's OWN inventory book and wire **BOTH** on-chain mappings in one call, so
        neither is forgotten. A hand-rolled flow can create the channel + `set_principal_channel`
        and forget the bookUUID binding — this makes that impossible:
          1. `create_book` → the channel + **bookUUID ↔ channel** (`set_book_uuid`, the canonical
             `uuid5(genesis:channel)` — namespace the local store by THIS, not a friendly label);
          2. `add_actant(operator)` → the operator can write/seed it (channel creation does NOT auto-actant);
          3. `set_principal_channel` → **address → inventory channel** (`PrincipalChannelOf[operator]`),
             so `find_principal` + cold-start discovery resolve.
        Returns `(channel_id, book_uuid)`. Seed it with `physical.bootstrap.bootstrap_inventory(...,
        committed_at=…)` afterward. `bind_uuid=False` only for a pre-upgrade chain without `BookUuidOf`.

        CONVERGED onto `provision_book` (the one creation primitive) — same channel+uuid+OWN-minted-key+
        creator-seat steps as every other book (the operator IS the configurator here: the pallet forces
        configurator == signer for the self-sovereign `PrincipalChannelOf`); this variant just ADDS the
        principal-channel pointer. The key is minted INSIDE (retrieve it with `key_for(book_uuid)`).

        `namespace` (NS6, Q-A1): a person's principal book belongs under `/directory`, beside the people book; the
        custodian's own goes in `/system` (founding passes it, with the `namespace_channel` it just made); a sudo
        authority's stays at the root (`ROOT`). The pallet forces `configurator == signer` here, so the signer is
        the person, who holds no seat on `/directory`: unless the chain lets them place there, the book is made
        unparented and recorded PENDING (`placement_of`), exactly as when `/directory` does not exist yet.
        NO DEFAULT NAMESPACE: the caller says which book this is (`/directory`, `/system`, `ROOT`); one that does not
        gets `UNNAMED` — pending with no namespace named — never a guessed one (a custodian's own ledger founded
        through here must not be recorded as belonging in `/directory`)."""
        cid, bk, _key = self.provision_book(operator, signer=signer, bind_uuid=bind_uuid, namespace=namespace,
                                            namespace_channel=namespace_channel, ledger=ledger)
        self.mnembook.set_principal_channel(channel_id=cid, signer=signer)
        if self.escrow:
            # The escrow home IS a principal book, so the first keys a founding mints wait in
            # `escrow_pending` until the custodian's book is set as its principal book — here.
            self.flush_escrow()
        return cid, bk

    def create_conversation_book(self, owner: str, *, signer: Any, bind_uuid: bool = True,
                                 sudo_signer: Any = None, fund_amount: int = 0,
                                 namespace: "Optional[str]" = "unnamed", ledger: Any = None) -> tuple[int, str]:
        """Create a book that holds an AGENT's OWN conversation transcripts — e.g. the `chat_triage_agent`'s
        analysis sessions, which the `chat_triage_administrator` then reads to improve the triage skill. It is
        a **plain book, NOT an inventory** (no `PrincipalChannelOf` — the agent is not an operator with infra),
        with `owner` added as the **actant** so the agent can FILE its transcripts into its own book (it stays
        a read-only listener on everyone ELSE's books — write your own log, read others'). Returns
        `(channel_id, book_uuid)`. Open it with `conversation_book(book_uuid, channel_id)` to
        file/list/read conversations; grant the administrator READ on it with `add_listener`.

        The book's configurator IS `owner` (the agent owns its own conversation log), and the pallet requires
        `channel.configurator == signer` for creating the channel AND every ACL add on it. So `signer` MUST be
        the agent's OWN keypair, NOT the operator key — signing with the operator key raises `CallForbidden`
        (the trap that forced setup trial-and-error). This is ENFORCED: `signer.ss58_address == owner`. The
        agent must also already be provisioned (funded + scribe + custodian) so it can create the channel and
        be added; pass `sudo_signer` (+ optional `fund_amount`) to provision it inline first, or call
        `stack.provision_agent(owner, ...)` beforehand. The `chat_triage_agent`'s auto-listener grant is
        SKIPPED for this book (the agent owns it — a self-grant is redundant; see `_grant_triage`).

        `namespace` (NS6, Q-A1): a PERSON's conversation book goes under `/directory` with their principal book —
        placed when the chain lets the owner place there, else recorded PENDING (`placement_of`). An agent's is not a
        person's: with none named it is `UNNAMED` (pending, no namespace named)."""
        if sudo_signer is not None:
            self.provision_agent(owner, sudo_signer=sudo_signer, fund_amount=fund_amount)
        self._assert_configurator(signer, owner, "create_conversation_book")
        # CONVERGED onto provision_book — the agent's log book gets the SAME creation steps as every other
        # book, including its OWN minted key (it previously had none — the per-book-key invariant now holds
        # here too; conversation_book() resolves it via key_for).
        cid, bk, _key = self.provision_book(owner, signer=signer, bind_uuid=bind_uuid, namespace=namespace,
                                            ledger=ledger)
        return cid, bk

    def provision_principal(self, addr: str, *, governs: bool = False, sudo_signer: Any,
                            addr_signer: Any, fund_amount: int = 0, governor_req_cid: Any = None,
                            governor_signer: Any = None, role: str = "agent",
                            committed_at: Any = None, namespace: "Optional[str]" = "unnamed",
                            namespace_channel: "Optional[int]" = None, ledger: Any = None) -> dict:
        """The ONE primitive that collapses the bespoke genesis/join sequences — it composes EXISTING methods,
        nothing new on the chain layer. The invariant:
        **every address gets an inventory book; a request book IFF it governs a tier below.**

          1. `provision_agent(addr)` — fund + scribe + custodian (SUDO signs; kept off-cloud).
          2. `create_principal_book(addr)` — its inventory channel + bookUUID + `PrincipalChannelOf` (ADDR
             signs — the pallet forces `configurator == signer`). Mint its per-book key into the keyring.
          3. **if `governs`:** `create_book(addr)` — a REQUEST book (ADDR signs, added as its own actant so it
             can file status updates + anchor). Mint its per-book key AND `define_request_type` on it (the book
             is unusable until its book-local `request` type is defined — that is structural, so it is done here,
             not left to the caller). A leaf (governs=False) gets NO request book — materialized only on
             promotion, never an empty one.
          4. **if `governor_req_cid`:** the GOVERNOR seats `addr` as an actant in ITS request book (GOVERNOR
             signs). This grants WRITE-ACL only; before `addr` can file a request the governor's loop can UNSEAL,
             the governor-request-book's per-book key must also be sealed to `addr` — a human-run step
             (`seal-content-key.py`), never done in-process.

        **Provision-ONCE, guarded:** raises if `addr` already has an inventory channel (a re-run would mint a
        SECOND inventory book and repoint the resolver, orphaning the seeded one). The `provision_agent` step is
        separately idempotent (re-asserting the sets is safe); channel creation is not, hence the guard.

        Who signs is forced by the pallet, not policy (sudo = Root gates + funding; addr = its own channels'
        creation + ACL; governor = the single seating add). `role ∈ {sudo, custodian, agent}` is a doc/seed
        hint only (there is no on-chain role field — only the two sets + per-channel ACL). Returns the coords +
        the minted keys `{addr, role, provisioned, inv_cid, inv_book_uuid, inv_key, req_cid, req_book_uuid,
        req_key}`. The registry record (`register_encryption_key`) + inventory SEEDING are the caller's next
        step, once a stack is pointed at the book (seeding is ceremony-specific — which infra records go in —
        so it is deliberately NOT baked in here). No extrinsic is auto-signed beyond what the passed signers
        authorize — every call here is a signed act the operator decided to make.

        `namespace` / `namespace_channel` / `ledger` (NS6): where BOTH books go — `/directory` for a person, `/system`
        for the custodian (founding), `ROOT` for sudo, and NO default: a caller that names none gets `UNNAMED`
        (pending). The result's `placement` says, per book, whether it was placed or is PENDING
        (`create_principal_book`)."""
        if self.mnembook.principal_channel_of(addr):
            raise ValueError(
                f"provision_principal: {addr!r} already has an inventory channel (PrincipalChannelOf set) — "
                f"re-provisioning would mint a SECOND inventory book and repoint the resolver, orphaning the "
                f"seeded one. This primitive is provision-ONCE; provision_agent (fund + scribe + custodian) is "
                f"separately idempotent if you only need to re-assert the sets.")
        if governs and committed_at is None:
            raise ValueError("provision_principal(governs=True) needs `committed_at` — it founds a request book "
                             "and defines its `request` yType (which anchors), so it needs the caller's clock.")
        provisioned = self.provision_agent(addr, sudo_signer=sudo_signer, fund_amount=fund_amount)
        ns_kw = {"namespace": namespace, "namespace_channel": namespace_channel, "ledger": ledger}
        inv_cid, inv_book_uuid = self.create_principal_book(addr, signer=addr_signer, **ns_kw)
        inv_key = self.key_for(inv_book_uuid)   # minted INSIDE create_principal_book (provision_book) — no re-mint
        result = {"addr": addr, "role": role, "provisioned": provisioned,
                  "inv_cid": inv_cid, "inv_book_uuid": inv_book_uuid, "inv_key": inv_key,
                  "req_cid": None, "req_book_uuid": None, "req_key": None,
                  "placement": {"inventory": self.placement_of(inv_book_uuid)}}
        if governs:
            result.update(self._found_request_book(addr, addr_signer=addr_signer, committed_at=committed_at,
                                                   **ns_kw))
            result["placement"]["request"] = self.placement_of(result["req_book_uuid"])
        if governor_req_cid is not None:
            # UPWARD seat: `addr` becomes an actant of its PARENT's request book (parent signs), so it can file
            # requests up to its governor.
            self.mnembook.add_actant(governor_req_cid, addr, signer=governor_signer)
            # DOWNWARD seat: the PARENT becomes an actant of `addr`'s OWN request book (addr signs — it's that
            # book's configurator), so directives (e.g. `decommission`) cascade DOWN the tree. Only when `addr`
            # HAS a request book (governs=True). The two seats make the request book a bidirectional mailbox.
            if governs:
                parent = getattr(governor_signer, "ss58_address", governor_signer)
                self.mnembook.add_actant(result["req_cid"], parent, signer=addr_signer)
        return result

    def _found_request_book(self, addr: str, *, addr_signer: Any, committed_at: str,
                            namespace: "Optional[str]" = "unnamed", namespace_channel: "Optional[int]" = None,
                            ledger: Any = None) -> dict:
        """Found a governor's REQUEST book (the shared step behind `provision_principal(governs=True)` and
        `promote_to_governor`): create the channel (addr signs — configurator==signer), mint its per-book key,
        add addr as its own actant (so it can file status updates + anchor), and `define_request_type` so the
        book is structurally usable. Returns `{req_cid, req_book_uuid, req_key}`."""
        req_cid, req_book_uuid, req_key = self.provision_book(   # the one primitive
            addr, signer=addr_signer, namespace=namespace, namespace_channel=namespace_channel, ledger=ledger)
        self.conversation_book(req_book_uuid, req_cid).define_request_type(
            signer=addr_signer, committed_at=committed_at)            # make the request book usable (structural)
        return {"req_cid": req_cid, "req_book_uuid": req_book_uuid, "req_key": req_key}

    def promote_to_governor(self, addr: str, *, addr_signer: Any, committed_at: str,
                            sudo_signer: Any = None, namespace: "Optional[str]" = "unnamed",
                            ledger: Any = None) -> dict:
        """Promote an ALREADY-PROVISIONED leaf to a GOVERNOR (custodian tier) — materialize its request book
        (the "created only on promotion, never an empty one" path). The address already has an inventory (from
        its `provision_principal(governs=False)`); promotion just adds the request book it now governs +
        defines its `request` type. `custodian`-SET membership is usually already held (provision_agent adds it
        so an address can create its own channels) — pass `sudo_signer` to idempotently re-assert it (a no-op
        when already a member). Since every address owns an inventory (so every address is in the custodian
        SET), OWNING A REQUEST BOOK — not set membership — is what now signals "governor". Returns
        `{req_cid, req_book_uuid, req_key}`. Call ONCE per promotion (there is no on-chain request-book map to
        make it idempotent)."""
        if not self.mnembook.principal_channel_of(addr):
            raise ValueError(f"promote_to_governor: {addr!r} has no inventory — provision_principal it first. "
                             f"Promotion ADDS a request book to an already-provisioned address; it does not "
                             f"provision from scratch.")
        if sudo_signer is not None and not self.mnembook.is_node_in_custodian_set(addr):
            self.mnembook.force_add_custodian(addr, signer=sudo_signer)   # usually a no-op — already a member
        out = self._found_request_book(addr, addr_signer=addr_signer, committed_at=committed_at,
                                       namespace=namespace, ledger=ledger)
        out["placement"] = self.placement_of(out["req_book_uuid"])
        return out

    def grant_on_book(self, content_channel_id: int, addr: str, *, tier: str, content_signer: Any,
                      sudo_signer: Any, addr_signer: Any, governor_req_cid: Any = None,
                      fund_amount: int = 0, principal_namespace: "Optional[str]" = "unnamed") -> Any:
        """Grant `addr` access to a CONTENT book at `tier` ∈ {reader, writer}, provisioning its OWN principal
        book FIRST if it has none (the universal rule: every address gets a principal book — at minimum its
        conversations live there; "when the custodian adds an actant it also provisions it"). The ACL adds on
        the content book are signed by `content_signer` (that book's configurator — the custodian); provisioning
        the newcomer's principal book uses `sudo_signer` (Root gates + funding) + `addr_signer` (addr signs its
        own book). Idempotent on the principal book (skips provisioning when `addr` already has one).
        reader → listener (read); writer → actant + listener (write + read own writes).

        If `governor_req_cid` (the custodian's OWN request book) is given, `addr` is also seated as an actant
        THERE (signed by `content_signer` — the custodian configures its own request book), so a governed agent
        can file requests UP to the custodian (the request-book topology's upward seat). **Write-ACL is not
        enough on its own:** a request is SEALED content (`file_request` seals the request yObj with the request
        book's per-book key and validates it against a book-local `request` type resolved with that key), so
        before `addr` can file a request the governor's loop can unseal, the request-book's per-book key must
        ALSO be sealed to `addr` — a human-run step (`ops/seal-content-key.py`, emitted by `ops/join-accept.py
        --request-book <governor_req_cid channel>`). This method only seats the ACL; it never seals a key (the
        agent never seals in-process). Returns the provision result dict, or None if `addr` was
        already provisioned. (No `committed_at` — none of these steps commit content.)"""
        if tier not in ("reader", "writer"):
            raise ValueError(f"tier must be 'reader' or 'writer', got {tier!r}")
        prov = None
        if not self.mnembook.principal_channel_of(addr):
            # NS6: where the newcomer's principal book belongs — `/directory` when the CALLER knows `addr` is a
            # person (it says so); a service seat or agent is not, so with none named it is pending, unnamed
            prov = self.provision_principal(addr, governs=False, sudo_signer=sudo_signer,
                                            addr_signer=addr_signer, fund_amount=fund_amount,
                                            namespace=principal_namespace)
        # Each seat is IDEMPOTENT — skip if `addr` is already in the set (the pallet raises
        # NodeAlreadyExistsInChannelActantSet otherwise). This matters: a `create_book` requester is ALREADY an
        # actant of the governor's request book (that's how it filed the request), and re-granting an agent on a
        # second shared book would re-hit the same channels — grant must be safe to (re)run, like provision_agent.
        if tier == "writer" and addr not in self.mnembook.channel_actants(content_channel_id):
            self.mnembook.add_actant(content_channel_id, addr, signer=content_signer)
        if not self.mnembook.is_listener(content_channel_id, addr):
            self.mnembook.add_listener(content_channel_id, addr, signer=content_signer)
        if governor_req_cid is not None and addr not in self.mnembook.channel_actants(governor_req_cid):
            # UPWARD seat: the granted agent becomes an actant of the custodian's request book, so it can file
            # requests up (create_book / grant_balance). The custodian configures its own request book → it signs.
            self.mnembook.add_actant(governor_req_cid, addr, signer=content_signer)
        return prov

    @staticmethod
    def _assert_configurator(signer: Any, owner: str, where: str) -> None:
        """Enforce the pallet's `channel.configurator == signer` invariant for a book the AGENT owns: the
        signing key's address must equal `owner`. Signing with the operator key instead is the exact
        `CallForbidden` this guards against. No-op when `signer` is a bare string (the in-process test fake
        keys its ACL by string and exposes no `ss58_address`)."""
        addr = getattr(signer, "ss58_address", None)
        if addr is not None and addr != owner:
            raise ValueError(
                f"{where}: signer {addr!r} is not the book owner/configurator {owner!r}. The pallet requires "
                f"channel.configurator == signer, so sign with the AGENT's OWN key, not the operator key "
                f"(else CallForbidden). Provision the agent first (stack.provision_agent), then "
                f"{where}(<agent-addr>, signer=<AGENT KEY>).")

    def key_for(self, book_uuid: str) -> Any:
        """The content key for `book_uuid` (the per-book-key model). Resolves from the keyring — a per-book
        deployment gives each book its own key; a single-key deployment resolves every book to one `default`.
        Falls back to the inventory book's key only for a stack built before the keyring existed (`keyring is
        None`), so pre-keyring callers keep working."""
        if self.keyring is not None:
            return self.keyring.key_for(book_uuid)
        return self.inventory.key

    def mint_book_key(self, book_uuid: str) -> bytes:
        """The book's own content key: the one it already has, wherever that is, or a new one when it certainly has none.
        Call it right after creating a book, BEFORE anything files into it (else `key_for` would resolve the wrong key).

        A BOOK NEVER GETS A SECOND KEY. More than one process mints for one archive (two copies of a hosted toolbox, a
        toolbox and a processor), each with a ring from its own start. So, in this order:
          1. the saved keyring is read again (`refresh_keyring`); a key found there is the book's key;
          2. the escrow on chain is asked, and a new key is filed there against the root that showed none, so of several
             processes the first one filed wins and every one of them gets that key (`settle_escrow`);
          3. the key goes into this ring and is saved (`_hold_key`), and only then is it returned.
        Any of these that cannot be read or written RAISES. The key is then in no keyring, nothing has been sealed with
        it, and running the same act again takes the key that was filed, or makes one. A deliberate key change is not a mint:
        see `ops/keyring-escrow.py stage --supersede`, `home_move`, and a fork (always a new book).

        While the custodian certainly has no principal book (founding, or an archive older than the escrow:
        `_certain_of_no_escrow_home`) there is no escrow to ask, and the saved keyring decides. The key is saved, waits in
        `escrow_pending`, and is filed by the `flush_escrow` of `create_principal_book`.

        ⚠️ PERSISTENCE: a key is saved to every `keyring_paths` and by `keyring_saver`. With neither, the keyring change is IN
        MEMORY ONLY and the caller saves it; with escrow on, the chain copy still recovers it.

        A per-book ring with escrow UNCONFIGURED (None) refuses (`require_escrow`); `escrow=False` is the named opt-out."""
        from content.crypto import generate_key
        if self.keyring is None:
            raise ValueError("stack has no keyring (build_stack always sets one) — cannot mint a per-book key")
        self.require_escrow("mint_book_key")
        if self.pinned_escrow_home() == book_uuid:
            raise ValueError(f"mint_book_key: {book_uuid} is the keyring escrow home; its key is never re-minted")
        self.refresh_keyring()
        held = self.keyring.key_for(book_uuid) if book_uuid in self.keyring.book_uuids() else None
        founding = bool(self.escrow) and self._escrow_home_status()[1] == "no-principal-book"
        if self.escrow and not founding:
            key = self.settle_escrow(book_uuid, held or generate_key(), converge=True)
            if held is not None and key != held:
                raise ValueError(f"the keyring and the escrow hold different keys for {book_uuid}; nothing was changed. "
                                 "Compare them with ops/keyring-escrow.py check")
        else:
            if held is None and self.escrow:
                self._certain_of_no_escrow_home("mint_book_key", book_uuid)
            anchored = self._was_anchored(book_uuid) if held is None and self.escrow else False
            if anchored is None:
                raise LookupError(f"{book_uuid} is not a book on the chain as this node shows it, and the custodian's principal "
                                  "book (the escrow home) is not found there either: the node may be behind. No key was made")
            if anchored:
                raise LookupError(f"{book_uuid} already holds content and this keyring has no key for it, and the custodian's "
                                  "principal book (the escrow home) is not found on this chain. No key was made")
            key = held or generate_key()
        if held is None or book_uuid in self.half_saved:
            self._hold_key(book_uuid, key)
        if self.escrow and founding and book_uuid not in self.escrow_pending:
            self.escrow_pending.append(book_uuid)                 # after the save: a key that was not kept waits for nothing
        return key

    def _was_anchored(self, book_uuid: str) -> "Optional[bool]":
        """Was anything ever anchored in the book? None when the chain, as this node shows it, has no such book."""
        from content.book_id import book_uuid as _canonical
        genesis = self.mnembook.genesis_hash()
        cid = next((c for c in range(1, int(self.mnembook.total_channels() or 0) + 1)
                    if _canonical(genesis, c) == book_uuid), None)
        return None if cid is None else bool(self.mnembook.channel_custodian_metadata(cid))

    def finish_book_key(self, book_uuid: str, channel_id: int) -> bytes:
        """The key of a book whose making stopped somewhere: the one it has (`find_book_key`), or a new one when it certainly
        has none of its own and nothing was ever filed in it. A ring's shared default key counts only for a book with content
        (an old single-key book). RAISES when it has content and no key: that key is lost."""
        from content.book_id import book_uuid as _canonical
        if _canonical(self.mnembook.genesis_hash(), int(channel_id)) != book_uuid:
            raise ValueError(f"channel {channel_id} is not book {book_uuid}'s; no key was made")
        key = self.find_book_key(book_uuid)
        if key is None or book_uuid not in self.keyring.book_uuids():
            if self.mnembook.channel_custodian_metadata(int(channel_id)):
                if key is not None:
                    return key
                raise LookupError(f"book {book_uuid} (ch{channel_id}) has content but no key in the keyring or the escrow; "
                                  "no key was made")
            key = self.mint_book_key(book_uuid)
        return key

    def find_book_key(self, book_uuid: str) -> "Optional[bytes]":
        """The key `book_uuid` has, or None when it certainly has none: this ring's, else the saved keyring's, else the
        escrow's (then it is saved here too). A single-key ring's default answers last. RAISES when one of them cannot be
        read, so a caller never takes "could not read" for "there is none". Makes nothing."""
        if book_uuid not in self.keyring.book_uuids():
            self.refresh_keyring(book_uuid)
            if book_uuid not in self.keyring.book_uuids():
                self.take_escrowed_key(book_uuid)
        if book_uuid in self.half_saved and book_uuid in self.keyring.book_uuids():
            self._hold_key(book_uuid, self.keyring.key_for(book_uuid))
        return self.keyring.key_for(book_uuid) if self.keyring.has(book_uuid) else None

    def refresh_keyring(self, book_uuid: "Optional[str]" = None) -> list:
        """Take from the SAVED keyring (`keyring_source`, and every file of `keyring_paths` there is) each key this ring
        lacks; the book uuids taken. A key held is never replaced: RAISES when a saved one differs, for `book_uuid` if it
        is named, else for any book. RAISES when a saved keyring cannot be read."""
        from content.keyring import KeyRing
        paths = [p for p in map(os.path.expanduser, self.keyring_paths or ()) if os.path.exists(p)]
        try:
            source = [self.keyring_source()] if self.keyring_source is not None else []
            files = [KeyRing.load(p) for p in paths]
        except Exception as exc:  # noqa: BLE001 — named by its type only: this is key material
            raise LookupError(f"the saved keyring could not be read ({type(exc).__name__}), so which keys exist is not "
                              f"known; nothing was written") from None
        new: dict = {}
        for ring in source + files:
            for b in ring.book_uuids():
                have = self.keyring.key_for(b) if b in self.keyring.book_uuids() else new.get(b)
                if have is None:
                    new[b] = ring.key_for(b)
                elif have != ring.key_for(b) and book_uuid in (None, b):
                    raise ValueError(f"keyring conflict: book {b} has a different key in the saved keyring than here; "
                                     f"nothing was written")
        for b, key in new.items():
            self.keyring.set(b, key)
            # A save that was refused half way left it in one home only: `_hold_key` saves it again before it is used.
            if (len(files) < len(self.keyring_paths or ()) or any(b not in r.book_uuids() for r in files)
                    or (self.keyring_saver is not None and not any(b in r.book_uuids() for r in source))):
                self.half_saved.add(b)
        return sorted(new)

    def _hold_key(self, book_uuid: str, key: bytes) -> None:
        """Put a key in this ring and save it. When a save is refused the ring gives it up again, so no later save of
        another book trips on it, and nothing can be sealed with a key that is not kept."""
        self.keyring.set(book_uuid, key)
        try:
            if self.keyring_paths:
                self.save_keyring(*self.keyring_paths)
            if self.keyring_saver is not None:
                self.keyring_saver(book_uuid)
        except BaseException:
            self.keyring._keys.pop(book_uuid, None)
            raise
        self.half_saved.discard(book_uuid)

    def keep_book_key(self, book_uuid: str) -> None:
        """The key this ring holds for `book_uuid` is the saved one, in every saved keyring this stack writes to: saved where it is
        missing. RAISES when a saved keyring holds another key for the book, or cannot be read. The ring keeps the key even when the save
        is refused: it may be the last copy."""
        from content.keyring import KeyRing
        if self.keyring is None:
            return
        self.refresh_keyring(book_uuid)                                        # raises on a different one
        homes = [KeyRing.load(p) if os.path.exists(p) else None for p in map(os.path.expanduser, self.keyring_paths or ())]
        if any(ring is None or book_uuid not in ring.book_uuids() for ring in homes):
            self.save_keyring(*self.keyring_paths)
        if self.keyring_saver is not None and (self.keyring_source is None
                                               or book_uuid not in self.keyring_source().book_uuids()):
            self.keyring_saver(book_uuid)

    def require_escrow(self, where: str = "mint") -> None:
        """K2 D3 — refuse a mint this stack cannot escrow. Called by `mint_book_key` AND at the top of every
        creation primitive (`provision_book`, `create_template_app`, the governance `create_book` tool,
        `create_project`), so the refusal fires BEFORE the channel is created rather than leaving a
        half-made book behind it.

        Keyed on the RING as well as the paths: a per-book ring persisted OUT OF BAND (e.g. pushed to a
        secret manager, or held in memory by an automated provisioner) has no
        keyring_paths and would otherwise mint a key no chain copy exists for, with nothing saying so."""
        if self.escrow is None and (self.keyring_paths or getattr(self.keyring, "per_book", False)):
            raise ValueError(
                f"{where}: this stack mints PER-BOOK keys but has no keyring ESCROW configured, "
                "so the key would exist only off chain and the custodian's words could not recover it. "
                "Build the stack with escrow=content.custodian_escrow.custodian_escrow_config(<custodian keypair "
                "from its mnemonic>, pq_seed=<its PQ words>, pq_native_since=<its born-native marker>): "
                "EscrowConfig.from_pq_seed for a custodian born post-quantum native, EscrowConfig.from_signer for "
                "any other; or escrow=False to opt out deliberately (a throwaway chain or a test).")
        self.pinned_escrow_home()              # two pins, or a malformed one, refuse here: before a channel is made
        if self.escrow:                        # and so does a home that can take no key: also before the channel
            self._ready_escrow_home(where)

    def _ready_escrow_home(self, where: str) -> None:
        """Refuse when the escrow home is known to take no filing: a mint would be refused after its channel was made.
        A cheap look (the seats, the moved marker); no home at all is founding, and passes."""
        from content.home_successor import SuccessorError, moved_marker_kuri
        self.refresh_keyring()                 # the home key, or its pin, may have been saved since this process started
        home, why = self._escrow_home_status()
        if home is None and why != "no-principal-book":
            pinned = self.pinned_escrow_home()
            which = f"The escrow moved to {pinned}: that is the book where the seat is needed" if pinned else (
                f"{self.escrow.custodian} points at ch{self.mnembook.principal_channel_of(self.escrow.custodian)} as its "
                "principal book. If that is the wrong one, it points itself at the right one: set_principal_channel, signed "
                "with its own key")
            raise EscrowRefused(f"{where}: a new key could not be put in escrow ({why}). The custodian needs a seat on the "
                                "escrow home, and the keyring its key. The node may be behind: ask again first. "
                                f"{which}. Nothing was made")
        if home is None:
            self._certain_of_no_escrow_home(where)
        if home is not None and self.pinned_escrow_home() is None and self.mnembook.has_arikuri(
                moved_marker_kuri(self.mnembook.genesis_hash(), home[1]), home[0]):
            raise SuccessorError(f"{where}: the escrow left {home[1]} for a successor, and this keyring does not hold its key "
                                 "(no escrow-home pin): load the current keyring. Nothing was made")

    def _certain_of_no_escrow_home(self, where: str, book_uuid: "Optional[str]" = None) -> None:
        """The chain names no principal book for the custodian. Is that an archive that never had an escrow home (founding,
        or one older than the escrow), or one whose home was not found this time? RAISES unless it is certainly the first:
          * a pin in the keyring says that there is a home;
          * so does a book the custodian writes that holds an escrow entry, or its own home grant (the paths are public: no
            key is needed to see them), and one that cannot be read may be such a book;
          * an entry for `book_uuid` in ANY book says that it has a key, whichever custodian this hand was set up with.
            Another one's book that cannot be read is passed over: it is not this custodian's home.
        Reads nothing once there is a home. A root already looked at is not read again."""
        from content.book_id import book_uuid as _canonical
        from content.escrow import escrow_paths, home_grant_path
        from content.home_successor import PIN_PREFIX, PREDECESSOR_PATH
        said = f"{where}: the custodian's principal book (the escrow home) is not found on this chain"
        if any(str(b).startswith(PIN_PREFIX) for b in self.keyring.book_uuids()):
            raise EscrowRefused(f"{said}, but the keyring pins an escrow home, so there is one. "
                                "The node may be behind, or show another chain than this keyring's: ask again, then check "
                                "the node. No key was made")
        me, genesis = self.escrow.custodian, self.mnembook.genesis_hash()
        for cid in range(1, int(self.mnembook.total_channels() or 0) + 1):
            root = self.mnembook.channel_custodian_metadata(cid)
            if not root:
                continue
            mine = me == self.mnembook.channel_configurator(cid) or me in self.mnembook.channel_actants(cid)
            if not mine and book_uuid is None:
                continue
            bk = _canonical(genesis, cid)
            if self.escrow_seen.get(cid, ("",))[0] != root:
                try:
                    book = self.open_book(bk, cid, key=bytes(32))              # only its paths are read
                    book.load(root)
                    leaves = book.leaf_map()
                    entries = frozenset(escrow_paths(leaves))
                    kind = "" if not entries and home_grant_path(bk) not in leaves else \
                        "successor" if PREDECESSOR_PATH in leaves else "home"
                    self.escrow_seen[cid] = (root, entries, kind)
                except Exception as exc:  # noqa: BLE001 — not read is not "none"
                    if not mine:
                        continue
                    raise LookupError(f"{said}, and book {bk} (ch{cid}), which may hold escrowed keys, could not be read "
                                      f"({type(exc).__name__}). No key was made") from exc
            _root, entries, kind = self.escrow_seen[cid]
            if book_uuid in entries:
                raise EscrowRefused(f"{said}, but book {bk} (ch{cid}) holds an escrowed key for {book_uuid}: is this hand set up "
                                    "with the right custodian? No key was made")
            if mine and kind:
                raise EscrowRefused(f"{said}, but book {bk} (ch{cid}) holds escrow records, so there may be one. "
                                    f"{self._find_home_again(cid, kind)}. No key was made")

    def fit_for_escrow_home(self, cid: int) -> bool:
        """May the custodian be told to point its address at this book? Every book key is then sealed under this one's, so:
        the custodian configures it and is the only one seated on it now, and its key is its own, held here, and no other
        book's. Somebody seated EARLIER may have kept the key, and nothing shows that: whoever names the book says so."""
        from content.book_id import book_uuid as _canonical
        me, m, ring = self.escrow.custodian, self.mnembook, self.keyring
        bk = _canonical(m.genesis_hash(), int(cid))
        writers = m.channel_actants(cid)
        if m.channel_configurator(cid) != me or me not in writers or {*writers, *m.channel_listeners(cid)} != {me} \
                or bk not in ring.book_uuids():
            return False
        key = ring.key_for(bk)
        return key != ring._default and [b for b in ring.book_uuids() if ring.key_for(b) == key] == [bk]

    def _find_home_again(self, cid: int, kind: str) -> str:
        """What to do about a book with escrow records that the custodian's address does not point at. Only that address can
        point itself at a book (`set_principal_channel`); the chain never takes the pointer away, so a node that is behind
        comes first. Anybody who writes a book can file such records in it: a channel is named to point at only when it is
        `fit_for_escrow_home`."""
        me = self.escrow.custodian
        first = "The node may be behind: ask again first. If it stays so"
        if me != self.mnembook.channel_configurator(cid):
            return (f"{first}: if it is another custodian's, take this one's seat on it away, or set this hand up with that "
                    "custodian")
        if kind == "successor":        # its keys left the principal book: the pointer belongs on the old one, never here
            return (f"{first}: the escrow moved to this book, and this keyring does not say so. Load the current keyring. The "
                    "custodian's address must point at the principal book it moved from")
        if not self.fit_for_escrow_home(cid):
            return (f"{first}: {me} must not point at it. It is not the custodian's alone, or this keyring has no key of its own for "
                    "it. Find out who filed those records")
        return (f"{first}, and you are sure that it is the home and that nobody else was ever given its key (the chain "
                f"shows only who is seated now), {me} points itself at it: set_principal_channel({cid}), signed with its own "
                "key. That replaces its pointer")

    def escrow_home_book(self) -> "Optional[str]":
        """The configured custodian's PRINCIPAL BOOK uuid, or None when escrow is off or it has none yet. Its key is
        the home key, or the RETIRED home key once the escrow moved to a successor (PQ4), and either way it opens
        every key escrowed under it, so it is never delivered to another principal (D5: `KeyDeliverer`,
        `join_accept`). This stays the principal book after the move ON PURPOSE: these guards protect it. The
        successor's SEATS are guarded beside it (`refuse_escrow_home`, the grant lanes). Its key needs no guard,
        because the keyring holds it under its pin: `key_for(<its uuid>)` never gives it (it raises, or on a
        single-key ring gives that ring's key)."""
        cfg = self.escrow
        if not cfg:
            return None
        from content.book_id import book_uuid as _canonical
        cid = self.mnembook.principal_channel_of(cfg.custodian)
        return _canonical(self.mnembook.genesis_hash(), int(cid)) if cid else None

    def escrow_home(self) -> "Optional[tuple]":
        """`(channel_id, book_uuid)` of the escrow HOME — the custodian's principal book, or the successor this
        keyring pins (PQ4, `content.home_successor`) — or None while it cannot take a filing yet: no
        `PrincipalChannelOf(custodian)`, the custodian not seated as an actant there, or its key not in this
        keyring. (Founding mints the first keys before any of those hold.)"""
        home, _why = self._escrow_home_status()
        return home

    def escrowed_key(self, book_uuid: str) -> "Optional[bytes]":
        """The key the on-chain escrow holds for `book_uuid`, or None when it holds none (or escrow is off by name). RAISES
        when that cannot be told: a caller about to mint must never take "could not read" for "there is no key"."""
        if not self.escrow:
            return None
        import json

        from content.escrow import escrow_leaf_path, open_escrowed_key
        home, why = self._escrow_home_status()
        if home is None and why == "no-principal-book":
            self._certain_of_no_escrow_home("the escrow", book_uuid)
            return None                                            # it never had one: the saved keyring decides
        if home is None:
            raise LookupError(f"the escrow home cannot be read ({why})")
        home_cid, home_bk = home
        home_key = self.escrow_home_key(home_bk)
        root = self.mnembook.channel_custodian_metadata(home_cid)
        if not root:
            raise LookupError("the escrow home has no anchored root")
        book = self.open_book(home_bk, home_cid, key=home_key)
        book.load(root)
        self._check_escrow_home(home, book)
        path = escrow_leaf_path(book_uuid)
        if not book.has_path(path):
            return None
        return open_escrowed_key(json.loads(book.read_public(path)), home_book_uuid=home_bk, home_key=home_key,
                                 book_uuid=book_uuid)

    def _escrow_holds(self, book_uuid: str) -> "Optional[bytes]":
        """`escrowed_key`, and None too for a home the chain says was never anchored: nothing is filed in it, and a filing on
        that answer is pinned to "no root", so the chain refuses it if there is one after all. No home at all is
        None only when that is certain (`_certain_of_no_escrow_home`)."""
        home, _why = self._escrow_home_status()
        if home is not None and not self.mnembook.channel_custodian_metadata(home[0]):
            return None
        return self.escrowed_key(book_uuid)

    def settle_escrow(self, book_uuid: str, key: bytes, *, converge: bool = False) -> bytes:
        """The one key of `book_uuid`: the escrow's when it holds one, else `key`, filed there first. The filing is pinned to
        the root that showed no entry, so of several processes each with a key of its own the first one filed wins, and all
        of them get that one back. An entry is never replaced. RAISES when it cannot be settled. With escrow off by name there
        is nothing to settle with, and `key` it is. `converge`: the same commit also files what `flush_escrow` would."""
        if not self.escrow:
            return key
        from content.escrow import ESCROWED_KEY_YTYPE, escrow_key_yobj, escrow_leaf_path
        lost = None
        for _attempt in range(6):
            home, why = self._escrow_home_status()
            if home is None:
                raise LookupError(f"the escrow home cannot be read ({why})")
            base = self.mnembook.channel_custodian_metadata(home[0]) or ""      # before the look: an entry filed since moves it
            held = self.escrowed_key(book_uuid) if base else None        # never anchored: nothing is filed in it
            if held is not None:
                return held
            entry = escrow_key_yobj(book_uuid, key, home_book_uuid=home[1], home_key=self.escrow_home_key(home[1]))
            try:
                seen, want = self.plan_escrow(home) if converge else (base, {})
                if seen != base:
                    continue                                      # the home moved since the look: look again
                self.apply_escrow(home, base, {**want, escrow_leaf_path(book_uuid): (entry, ESCROWED_KEY_YTYPE, book_uuid)})
                return key                                        # pinned to the root that held none, and read back
            except Exception as exc:  # noqa: BLE001 — a lost race, or it landed and then failed: the next look says which
                lost = exc
        held = self._escrow_holds(book_uuid)
        if held is None:
            raise LookupError(f"the key of {book_uuid} could not be put in escrow ("
                              f"{f'{type(lost).__name__}: {lost}' if lost else 'the escrow home kept changing'}). "
                              + ("This hand still holds the key: keep it" if book_uuid in self.keyring.book_uuids() else
                                 "The new key was not kept and nothing is sealed with it; making this book's key again "
                                 "finishes")) from lost
        return held

    def mint_book_key_once(self, book_uuid: str) -> bytes:
        """`mint_book_key`, which makes a book's key only once."""
        return self.mint_book_key(book_uuid)

    def take_escrowed_key(self, book_uuid: str) -> "Optional[bytes]":
        """`escrowed_key`, put in this keyring and saved as a mint is: for a book whose key an earlier run made and this
        keyring never got. A key already in the keyring is never replaced: RAISES when the two differ."""
        key = self._escrow_holds(book_uuid)
        if key is None:
            return None
        if book_uuid in self.keyring.book_uuids():
            if self.keyring.key_for(book_uuid) != key:
                raise ValueError(f"the keyring and the escrow hold different keys for {book_uuid}")
            return key
        self._hold_key(book_uuid, key)
        return key

    def _escrow_home_status(self) -> "tuple":
        """`(home | None, reason)`. reason ∈ {"", "no-principal-book" (founding's normal wait),
        "custodian-not-seated", "home-key-missing"} — the last two are misconfigurations a flush must LOG. A pinned
        successor that is not usable is never replaced by the principal book: that would escrow new keys under the
        retired home key (`_check_escrow_home` refuses it whatever is asked)."""
        cfg = self.escrow
        if not cfg:
            return None, "off"
        from content.book_id import book_uuid as _canonical
        cid = self.mnembook.principal_channel_of(cfg.custodian)
        if not cid:
            return None, "no-principal-book"
        pinned = self.pinned_escrow_home()
        if pinned is not None:
            cid = self.mnembook.channel_for_book(pinned)
            if cfg.custodian not in self.mnembook.channel_actants(int(cid)):
                return None, "custodian-not-seated"
            return (int(cid), pinned), ""
        if cfg.custodian not in self.mnembook.channel_actants(cid):
            return None, "custodian-not-seated"
        home = _canonical(self.mnembook.genesis_hash(), int(cid))
        if not self.keyring.has(home):
            return None, "home-key-missing"
        return (int(cid), home), ""

    def pinned_escrow_home(self) -> "Optional[str]":
        """The escrow home this keyring pins FOR THIS CHAIN, or None (PQ4). Reads the chain only when it has a pin."""
        from content.book_id import book_uuid as _canonical
        from content.home_successor import pinned_home

        def here(home: str) -> bool:
            cid = self.mnembook.channel_for_book(home)
            return bool(cid) and _canonical(self.mnembook.genesis_hash(), int(cid)) == home
        return pinned_home(self.keyring, here)

    def escrow_home_key(self, home_book: str) -> bytes:
        """The home key: the pinned successor's, held under its pin, else the principal book's content key."""
        from content.home_successor import pin_name
        if self.pinned_escrow_home() == home_book:
            return self.keyring.key_for(pin_name(home_book))
        return self.key_for(home_book)

    def _check_escrow_home(self, home: tuple, book: Any, *, recovery_public: "Optional[bytes]" = None) -> bool:
        """Refuse to escrow into the wrong home (PQ4). True when `home` is the pinned successor. The loaded `book`:

        * a pinned successor must be written by the custodian only, hold the home key's one v2 grant, and carry the
          custodian's signed record (`content.home_successor.check_successor_home`);
        * a keyring that pins a successor escrows nowhere else, whatever home the caller names;
        * a principal channel that carries the moved marker is RETIRED as a home. This keyring has no pin, so it
          predates the move: escrowing here would put a new key under the old home key. Refused, never a fallback."""
        from content.home_successor import SuccessorError, check_successor_home, moved_marker_kuri
        home_cid, home_bk = home
        pinned = self.pinned_escrow_home()
        if pinned is not None and pinned != home_bk:
            raise SuccessorError(f"this keyring's escrow home is {pinned}; nothing is escrowed under the key of "
                                 f"{home_bk}")
        if pinned is None:
            if self.mnembook.has_arikuri(moved_marker_kuri(self.mnembook.genesis_hash(), home_bk), home_cid):
                raise SuccessorError(f"the escrow left {home_bk} for a successor, and this keyring does not hold its "
                                     f"key (no escrow-home pin): load the current keyring. Nothing is escrowed "
                                     f"under the retired home key")
            return False
        from content.book_id import book_uuid as _canonical
        cust = self.escrow.custodian if self.escrow else self.mnembook.channel_configurator(home_cid)
        genesis = self.mnembook.genesis_hash()
        old_cid = self.mnembook.principal_channel_of(cust)
        if not old_cid:
            raise SuccessorError(f"{cust} has no principal book on this chain")
        check_successor_home(book, genesis=genesis, custodian=cust,
                             predecessor=(int(old_cid), _canonical(genesis, int(old_cid))), successor=home,
                             actants=self.mnembook.channel_actants(home_cid), recovery_public=recovery_public)
        return True

    def flush_escrow(self, *, committed_at: str = "") -> dict:
        """CONVERGE the on-chain escrow to this keyring, in ONE anchor of the home book. Files an escrow
        entry for every key in the keyring that belongs to a book on THIS chain and is missing from the
        home book, plus the home key's grant to the custodian's words-derived key when that is missing.
        Then reads every filed entry back from the anchored root.

        WHY CONVERGE AND NOT JUST "FILE WHAT I MINTED": the home book is the busiest book a custodian has
        (registrations, custody records, whoami), and a writer holding an older handle on it anchors over
        the live root without pinning (`Databook.anchor`'s legacy default), which can drop a leaf this
        flush filed a moment earlier. Re-checking the whole keyring on every flush heals such a drop at the
        next mint, and `ops/keyring-escrow.py check` reports it in between. The check is an in-memory path
        comparison (`leaf_map`), so its cost is the home book's load, which any write to it pays anyway.

        Never raises: any failure is logged at ERROR and leaves the books in `escrow_pending`. Returns
        `{"filed": [book uuids filed this call], "pending": [...], "home": (cid, book) | None}` — book uuids
        only, never key material."""
        out = {"filed": [], "pending": list(self.escrow_pending), "home": None}
        cfg = self.escrow
        if not cfg:
            return out
        try:
            home, why = self._escrow_home_status()
            if home is None:
                if why == "no-principal-book":
                    # founding's normal wait: the custodian's book does not exist yet; create_principal_book
                    # flushes as soon as it does.
                    _LOG.info("keyring escrow: %d key(s) wait for the custodian's principal book",
                              len(self.escrow_pending))
                else:
                    _LOG.error("keyring escrow CANNOT FILE (%s): %d minted key(s) have NO chain copy until this "
                               "is fixed — the custodian must be an actant of the escrow home and the "
                               "keyring must hold its key (run ops/keyring-escrow.py check)", why,
                               len(self.escrow_pending))
                return out
            out["home"] = home
            out["filed"], unsettled = self._file_escrow(home, committed_at=committed_at)
        except Exception:  # noqa: BLE001 — D2: the key is already persisted; escrow retries, never blocks
            _LOG.error("keyring escrow: filing into the custodian's principal book FAILED; %d book(s) stay "
                       "pending and are retried on the next mint (run ops/keyring-escrow.py check)",
                       len(self.escrow_pending), exc_info=True)
            return out
        if unsettled:
            # minted here, but not a book on THIS chain (no uuid5(genesis:channel) match): nothing to escrow it
            # under. Kept pending and said out loud, never cleared as if filed.
            _LOG.error("keyring escrow: %d minted key(s) were NOT escrowed (not a book on this chain, or the chain holds "
                       "another key for it): %s", len(unsettled), ", ".join(unsettled))
        self.escrow_pending = list(unsettled)
        out["pending"] = list(unsettled)
        return out

    def _escrow_candidates(self, home_book: str) -> list:
        """Keyring books on THIS chain (uuid5(genesis:channel) for every channel), excluding the home. A key
        for a book on another chain is not this home's to escrow. With a pinned successor (PQ4) the retired home
        key is a candidate like any other, so the PQ words alone still reach everything it opens."""
        from content.book_id import book_uuid as _canonical
        genesis = self.mnembook.genesis_hash()
        total = int(self.mnembook.total_channels() or 0)
        on_chain = {_canonical(genesis, c) for c in range(1, total + 1)}
        return [b for b in self.keyring.book_uuids() if b in on_chain and b != home_book]

    def _file_escrow(self, home: tuple, *, committed_at: str = "") -> list:
        # An entry that is there is NEVER replaced here: a pending book whose entry holds another key stays pending,
        # and is said out loud. Replacing one is a person's act (`ops/keyring-escrow.py stage --supersede`).
        base, want = self.plan_escrow(home)
        differ = [b for b in self.escrow_pending if b in self.keyring.book_uuids()
                  and self._escrow_holds(b) not in (None, self.keyring.key_for(b))]
        if differ:
            _LOG.error("keyring escrow: the chain holds ANOTHER key for %s; it was left as it is. Compare them with "
                       "ops/keyring-escrow.py check", ", ".join(differ))
        filed = self.apply_escrow(home, base, want, committed_at=committed_at)
        # A pending book is SETTLED once it is a candidate (present-and-current, or just filed) or the home
        # itself (its grant). Anything else could not be escrowed and must stay pending.
        settled = (set(self._escrow_candidates(home[1])) | {home[1]}) - set(differ)
        return filed, [b for b in self.escrow_pending if b not in settled]

    def plan_escrow(self, home: tuple, *, secrets: "Optional[dict]" = None,
                    recovery_public: "Optional[bytes]" = None, recovery_hybrid_public: "Optional[bytes]" = None,
                    verify: Any = ()) -> "tuple[str, dict]":
        """What a flush WOULD file into the home book, without filing it → `(base_root, want)` where `want` is
        `{path: (yobj, ytype, label)}` (label = the book uuid, or `secret:<name>`). Every yObj carries
        ciphertext only, so a plan is safe to stage to disk (`ops/keyring-escrow.py stage`).

        Covers: every keyring book on this chain with no escrow entry; the home key's grant to
        `recovery_public` (default `self.escrow.recovery_public`) when that recipient has none, or has one that is
        not post-quantum while this config holds the recipient's hybrid key (`recovery_hybrid_public`, default
        `self.escrow.recovery_hybrid_public` when `recovery_public` is the config's own: a custodian born
        post-quantum native, `EscrowConfig.from_pq_seed`), in which case the grant is written v2 through
        `EscrowConfig.home_grant_yobj`'s rule (build plan N2); and each
        `secrets[name] = (purpose, secret_bytes)` with no entry yet (an existing secret is never overwritten —
        a re-seal under a different value is a deliberate, separate act).

        `verify` (book uuids, or `True` for every candidate): an EXISTING entry for such a book is opened in
        process and SUPERSEDED when it does not open to the keyring's current key: for a deliberate act only
        (`ops/keyring-escrow.py`, `home_move`); no mint and no flush asks for it. Unverified books are judged by
        presence alone (cheap: no store read)."""
        import json

        from content.escrow import (ESCROWED_KEY_YTYPE, ESCROWED_SECRET_YTYPE, EscrowError, escrow_key_yobj,
                                    escrow_leaf_path, escrow_secret_yobj, home_grant_path, home_grant_yobj,
                                    open_escrowed_key, secret_leaf_path)
        from content.keygrants import KEYGRANTS_YTYPE

        from content.keygrants import scheme_for
        from content.keywrap import PUB_V2_LEN, WRAP_SCHEME_V2

        home_cid, home_bk = home
        cfg = self.escrow if self.escrow else None
        if recovery_public is None and cfg is not None:
            recovery_public = cfg.recovery_public
        # The hybrid key goes with ITS X25519 key only: the config's when the recipient is the config's own, or one
        # given explicitly for the given recipient. A different recipient (ops/keyring-escrow.py's words-derived
        # key) is written as the caller asked, and core refuses a v1 add to a leaf that holds a v2 grant.
        hybrid = recovery_hybrid_public
        if hybrid is None and cfg is not None and recovery_public is not None \
                and bytes(recovery_public) == bytes(cfg.recovery_public):
            hybrid = getattr(cfg, "recovery_hybrid_public", None)
        if hybrid is not None:
            hybrid = bytes(hybrid)
            if recovery_public is None or len(hybrid) != PUB_V2_LEN or hybrid[:32] != bytes(recovery_public):
                raise ValueError("plan_escrow: recovery_hybrid_public must be the 1600-byte hybrid key whose X25519 "
                                 "half is recovery_public")
        home_key = self.escrow_home_key(home_bk)
        book = self.open_book(home_bk, home_cid, key=home_key)
        base = self.mnembook.channel_custodian_metadata(home_cid) or ""
        if base:
            book.load(base)
        present = set(book.leaf_map())
        # PQ4: the successor's one grant was made when it was; a plan never adds another recipient to it. The config
        # is checked against that grant only when it holds the PQ seed's key: a service of an older custodian holds
        # just the account words' key, and the custodian's signed record names the recipient for it.
        succeeded = self._check_escrow_home(home, book, recovery_public=recovery_public if hybrid else None)

        want: dict = {}
        if recovery_public is not None and not succeeded:
            grant_path = home_grant_path(home_bk)
            existing = json.loads(book.read_public(grant_path)) if grant_path in present else None
            # SCHEME-AWARE presence (build plan N2): for a post-quantum recipient a grant is "present" only when it
            # is v2. A v1 grant to the PQ-seed X25519 key also opens with the PQ bundle (so a recovery drill would
            # pass on it), and a presence check by key alone would leave it v1 for good.
            granted = recovery_public.hex() in ((existing or {}).get("grants") or {})
            current = granted and (hybrid is None or scheme_for(existing, recovery_public) == WRAP_SCHEME_V2)
            if not existing or not current:
                want[grant_path] = (home_grant_yobj(home_bk, home_key, recovery_public, existing,
                                                    hybrid_public=hybrid),
                                    KEYGRANTS_YTYPE, home_bk)
        for b in self._escrow_candidates(home_bk):
            p = escrow_leaf_path(b)
            if p in present:
                if verify is not True and b not in set(verify):
                    continue
                try:
                    held = open_escrowed_key(json.loads(book.read_public(p)), home_book_uuid=home_bk,
                                             home_key=home_key, book_uuid=b)
                except (EscrowError, ValueError):
                    held = None
                if held == self.key_for(b):
                    continue                          # present AND current: nothing to do
            want[p] = (escrow_key_yobj(b, self.key_for(b), home_book_uuid=home_bk, home_key=home_key),
                       ESCROWED_KEY_YTYPE, b)
        genesis = self.mnembook.genesis_hash() if secrets else ""
        for name, (purpose, secret) in (secrets or {}).items():
            p = secret_leaf_path(name)
            if p not in present:
                want[p] = (escrow_secret_yobj(name, secret, purpose=purpose, genesis=genesis,
                                              home_book_uuid=home_bk, home_key=home_key),
                           ESCROWED_SECRET_YTYPE, f"secret:{name}")
        return base, want

    def apply_escrow(self, home: tuple, base: str, want: dict, *, signer: Any = None,
                     committed_at: str = "") -> list:
        """File a `plan_escrow` result into the home book in ONE anchor PINNED to `base` (a moved home book
        refuses — re-plan), then read every entry back from the anchored root through a fresh handle and
        require it to equal what was filed. Returns the labels filed. Raises on any failure."""
        import json
        from datetime import datetime, timezone

        from content.escrow import (ESCROWED_KEY_TYPE_DOC, ESCROWED_KEY_YTYPE, ESCROWED_SECRET_TYPE_DOC,
                                    ESCROWED_SECRET_YTYPE)
        from content.keygrants import KEYGRANTS_TYPE_DOC, KEYGRANTS_YTYPE

        if not want:
            return []
        signer = signer if signer is not None else self.escrow.signer
        home_cid, home_bk = home
        home_key = self.escrow_home_key(home_bk)
        book = self.open_book(home_bk, home_cid, key=home_key)
        if base:
            book.load(base)
        if self._check_escrow_home(home, book) and any(yt == KEYGRANTS_YTYPE for _y, yt, _l in want.values()):
            raise ValueError("the escrow home's successor has one recipient; no grant is ever added to it")
        types = {yt for _y, yt, _l in want.values()}
        carried = book.commit_carries_leaves(signer)      # then the commit below is the one extrinsic, however many keys
        for yt, doc in ((ESCROWED_KEY_YTYPE, ESCROWED_KEY_TYPE_DOC), (ESCROWED_SECRET_YTYPE, ESCROWED_SECRET_TYPE_DOC),
                        (KEYGRANTS_YTYPE, KEYGRANTS_TYPE_DOC)):
            if yt in types:
                book.define_type(doc, signer=signer, file_arikuri=not carried)
        book.file_records([(dict(y), p) for p, (y, _yt, _l) in want.items()], signer=signer, public=True)
        # PINNED base: this must never clobber an interleaved writer of the home book. A lost race raises
        # (the CAS halts) and nothing is reported filed — the caller retries from a fresh plan.
        book.anchor(signer=signer, committed_at=committed_at or datetime.now(timezone.utc).isoformat(),
                    from_root=base, summary=f"keyring escrow: {len(want)} entr{'y' if len(want) == 1 else 'ies'}")
        # The marker does not move the root, so a switch made while this was being filed is only seen by asking again:
        # raises, and the caller keeps the keys pending until it holds the current keyring.
        self._check_escrow_home(home, book)

        landed = self.mnembook.channel_custodian_metadata(home_cid) or ""
        check = self.open_book(home_bk, home_cid, key=home_key)
        check.load(landed)
        for p, (y, yt, _l) in want.items():
            got = json.loads(check.read_public(p))
            if yt == KEYGRANTS_YTYPE:
                ok = all((got.get("grants") or {}).get(r) == w for r, w in y["grants"].items())
            else:
                ok = got.get("sealed") == y["sealed"]
            if not ok:
                raise RuntimeError(f"keyring escrow: {p} did not read back as filed from root {landed}")
        return [label for _y, _yt, label in want.values()]

    def save_keyring(self, *paths: str, verify: bool = True, vault: Any = None) -> list:
        """PERSIST the keyring to EVERY path given — the required follow-up to any `mint_book_key`. Keys must
        live in at least TWO places (a primary + a backup) so a single lost/corrupt file never orphans a book's
        content. Each path is written 0600; with `verify=True` (default) each is reloaded and every minted
        book_uuid is checked present with the SAME bytes (a silent short-write / wrong-path is caught here, not
        when a guest later can't decrypt). Returns the paths written. Raises if a save/verify fails or if fewer
        than one path is given. Pass ≥2 paths (workspace keyring + off-system backup); also record an on-chain
        custody POINTER with `register_encryption_key` (where the key lives, never the bytes) — that is the
        third leg, not a substitute for the two files.

        `vault=(who, deployment)` ALSO deposits the keyring into the structured key vault (`content.vault`) at
        `<$MNEM_VAULT|~/mnem>/<who>/<deployment>/<deployment>-keyring.json` — one relocatable home code can
        find deterministically. It's appended to `paths` and goes through the same save+verify, so a vaulted
        keyring is a verified second (or third) home, never a substitute for the off-system backup.

        `vault=(who, deployment, identity)` scopes that vault path to ONE seat. A content keyring holds the
        per-book content keys a seat can decrypt with, so keyed by archive name alone TWO seats on the same
        archive write the SAME file and the second one's save silently replaces the first one's custody
        record — the archive-scoped collision the joiner mint already fixes by passing
        `operator_vault.identity_dirname(label, ss58)` (see `content.vault.vault_dir`). Pass the same
        discriminator here and both vault trees agree. A 2-tuple keeps the historical FLAT path exactly, so
        keyrings already deposited stay where they are."""
        from content.keyring import KeyRing
        paths = tuple(paths)
        if vault is not None:
            from content.vault import vault_path
            v = tuple(vault)
            if len(v) not in (2, 3):
                raise ValueError(f"vault= takes (who, deployment) or (who, deployment, identity), got {vault!r}")
            (who, deployment), identity = v[:2], (v[2] if len(v) == 3 else None)
            paths = paths + (vault_path(who=who, deployment=deployment, purpose="keyring", ext="json",
                                        identity=identity),)
        if not paths:
            raise ValueError("save_keyring needs at least one path (pass ≥2 — a primary AND a backup)")
        if self.keyring is None:
            raise ValueError("stack has no keyring to save")
        if len(paths) < 2:
            _LOG.warning("save_keyring called with ONE path %r — keys must live in ≥2 places; add an "
                         "off-system backup path so a single lost file never orphans a book.", paths[0])
        written = []
        for p in paths:
            self.keyring.save(p, merge=True)        # never drop a key another process saved to the same file
            if verify:
                reloaded = KeyRing.load(p)
                for bu in self.keyring.book_uuids():
                    if not reloaded.has(bu) or reloaded.key_for(bu) != self.keyring.key_for(bu):
                        raise ValueError(f"save_keyring verify FAILED for {p}: book {bu} key mismatch/missing "
                                         f"after reload — the save did not persist correctly")
            written.append(p)
        return written

    def wait_for_index_root(self, book_uuid: str, root: str, *, timeout: float = 30.0,
                            interval: float = 0.1, root_source: Any = None, now: Any = None,
                            sleep: Any = None) -> bool:
        """Block until the index reflects `root` for `book_uuid` — the 'after a chain write, wait until the
        index refresh completes' gate. The refresh itself is SERVER-SIDE + chain-triggered (the watcher's
        `on_refresh`, `make_index_refresher`); this side just OBSERVES completion by polling the index root,
        so it holds no matter who wrote or where the refresh ran.

        `root_source(book_uuid) -> root|None` is the root to poll; it defaults to this stack's own index
        (`repository.root_kuri`) — correct on the MASTER node (its repo IS the master index). A remote
        writer whose local repo is only a cache passes a `root_source` that queries the master index's read
        API. Returns True once observed, False on timeout. `now`/`sleep` are injectable for tests."""
        import time as _time
        src = root_source or self.repository.root_kuri
        now = now or _time.monotonic
        sleep = sleep or _time.sleep
        deadline = now() + timeout
        while True:
            if src(book_uuid) == root:
                return True
            if now() >= deadline:
                return False
            sleep(interval)

    def register_encryption_key(self, book_uuid: str, *, signer: Any, committed_at: str,
                                inventory: Any = None, fingerprint: Any = None, sealed_on: Any = None,
                                stored_on: Any = None, name: Any = None) -> str:
        """Record — in an authority's OWN inventory book — a custody POINTER to a book's content key (the
        per-book key registry a custodian keeps: "book X's key is sealed on device Y"). An `encryption_key`
        credential yObj carries WHICH book (`name`/`fingerprint`) and WHERE the material is sealed (`sealed_on`
        → a device, or `stored_on` → a storage vessel), and NEVER the key bytes — `build_credential` has no
        parameter for them, so a raw key cannot enter it even by mistake. Files it (put_asset → credentials/)
        + anchors into `inventory` (defaults to `self.inventory`; founding passes each authority's OWN
        inventory book, opened via `conversation_book`). Returns the credential kuri. `signer` must be that
        inventory's configurator.

        THE BACKUP GATE: a call WITHOUT a location (no `sealed_on`/`stored_on`) registers a PLACEHOLDER — it
        says the key EXISTS, not that it's been backed up, and the operator panel reads it as PENDING (see
        `key_custody_alerts`). Re-call with the SAME `book_uuid`/`name` and a location once the key is backed
        up off-system — the credential is uuid5(name)-deterministic, so it overwrites the placeholder in place
        and flips PENDING → backed-up. THAT re-call is how the operator confirms a founding key's backup."""
        from content.credential import build_credential
        inv = inventory if inventory is not None else self.inventory
        cred = build_credential(
            "encryption_key", name=name or f"enckey-{book_uuid}", fingerprint=fingerprint, sealed_on=sealed_on,
            stored_on=stored_on,
            description=f"Content-key custody record for book {book_uuid} (per-book key; the key bytes live in "
                        f"the operator keyring, never here).")
        kuri = inv.put_asset(cred["uuid"], cred, signer=signer)
        inv.anchor(signer=signer, committed_at=committed_at)
        return kuri

    def conversation_book(self, book_uuid: str, channel_id: int, *, key: Any = None) -> Any:
        """Open an `PrincipalBook` keyed to an arbitrary (book_uuid, channel_id) — the general opener behind
        conversation books AND founding's per-authority books. Used as a conversation book it exposes
        `file_conversation` / `list_conversations` / `read_conversation` over an agent's transcript log; used in
        founding it opens each authority's inventory/request book to `define_request_type` / register keys (so a
        given book's infra folders are populated when that's the point). `key` defaults to THIS book's key from
        the keyring (`key_for`) — a per-book deployment seals each book with its own key; a single-key deployment
        resolves to the one shared key. A holder of that key + a listener grant can read it — the model the
        triage administrator relies on."""
        from content.archiver import Archiver
        from physical.inventory import PrincipalBook
        return PrincipalBook(Archiver(self.make_store(book_uuid), self.mnembook), channel_id=channel_id,
                             book_uuid=book_uuid, key=key or self.key_for(book_uuid),
                             repository=self.repository, media_origin=self.config.serving_origin,
                             chain_name=self.config.chain_name)

    def open_book(self, book_uuid: str, channel_id: int, *, key: Any = None) -> Any:
        """The PUBLIC opener for a `content.Databook` over (book_uuid, channel_id) — the generic
        typed-record surface (define_type / file_record / list_records / pending / anchor). This is the seam
        callers reach for instead of the
        private `_book` cache or a `conversation_book(...)._tree` poke: the returned book OWNS its
        pending changelog, so `anchor()`'s `documents`/`leaf_kuris` attest exactly what was filed.
        `key` defaults to this book's keyring entry (`key_for`). Note: separate instances over the
        same book do not share `_book`'s in-memory cache — freshen/CAS semantics make that safe
        (the same guarantee `conversation_book` relies on)."""
        from content.archiver import Archiver
        from content.databook import Databook
        return Databook(Archiver(self.make_store(book_uuid), self.mnembook), channel_id=channel_id,
                        book_uuid=book_uuid, key=key or self.key_for(book_uuid),
                        repository=self.repository)

    def add_actant(self, channel_id: int, actant: str, *, signer: Any) -> None:
        """Grant write (actant) on a channel. IDEMPOTENT: a no-op when `actant` is already in the channel's
        actant set, so a RESUMED or re-entered provisioning flow (a create_app/install_app that timed out
        mid-orchestration and is re-run) re-asserts the seat harmlessly instead of raising
        `NodeAlreadyExistsInChannelActantSet` — the resume-safety install_app's docstring already promises."""
        if actant in self.mnembook.channel_actants(channel_id):
            return
        self.mnembook.add_actant(channel_id, actant, signer=signer)

    def replicate_book(self, book_uuid: str, channel_id: int, dest_store: Any, *, signer: Any,
                       project_path: str, is_content_book: bool = True, dest_label: str = "dest",
                       on_progress: Any = None) -> Any:
        """Replicate a book's content to `dest_store`, **holding the commit-thread lock for the whole copy**
        (the snapshot is frozen-current — no concurrent writer advances the root mid-copy). The snapshot is
        the LATEST COMMIT yObj's `root_kuri` (chain head; falls back to the local root if unanchored). Drives
        a **resumable** `ReplicationProject` (the JSON at `project_path` — also the status surface) that is
        **content-aware** (`is_content_book=True` ⇒ ports each leaf's sealed `source.ypath` blob, not just
        the tree). Returns the `SyncReport`.

        The lock is released on success AND on failure (best-effort); a crash mid-copy leaves a stuck lock,
        recoverable with `force_release_commit_lock`. Holding the lock blocks WRITES to this book for the
        copy's duration — fine for the inventory / a deliberate freeze; for a huge content book be aware the
        book is write-blocked until it finishes (by design: the lock is held throughout)."""
        import json as _json

        from content.replicate import copy_missing, list_attested, sync_attested
        from content.replication_project import ReplicationProject

        src = self.book_store(book_uuid)
        book = self._book(book_uuid, channel_id)                       # freshen the local root
        commit_kuri = self.mnembook.channel_commit_head(channel_id)
        root = book.root_kuri or self.mnembook.channel_custodian_metadata(channel_id)
        if commit_kuri:                                                # the latest commit yObj IS the snapshot
            try:
                root = _json.loads(bytes(src.get(commit_kuri)).decode("utf-8")).get("root_kuri") or root
            except Exception:  # noqa: BLE001 — fall back to the local/anchored root if the commit isn't local
                pass
        if not root:
            raise ValueError(f"book {book_uuid!r} has no root to replicate (nothing committed/anchored)")

        # The published channel_config (functional_metadata → a PUBLIC config blob) is an arikuri that is
        # NOT reachable from root_kuri, so the tree walk never ports it. Thread it into the copy set so a
        # replica can read policy at startup (physical.channel_config.read_channel_config) instead of
        # crashing on an absent blob. It is a single public leaf — no closure to walk.
        config_kuri = self.mnembook.channel_functional_metadata(channel_id)

        self.mnembook.request_commit_lock(channel_id, signer=signer)   # hold the lock throughout the copy
        try:
            proj = ReplicationProject.open(
                project_path, book_uuid=book_uuid, root_kuri=root, channel_id=channel_id,
                commit_kuri=commit_kuri, home_book_uuid=(book_uuid if is_content_book else None),
                dest=dest_label)
            report = proj.run(src, dest_store, path=project_path)
            if config_kuri:
                copy_missing(src, dest_store, [config_kuri])           # ride the config blob along
            # THE ATTESTED KURIS, which no tree walk reaches: a sealed preservation-model record names its
            # media and chunks inside ciphertext. Copied (child-first, only what dest lacks) after the
            # tree; a listing this client cannot make degrades to the tree copy, logged (`list_attested`).
            # The reason it did not run is SURFACED (`SyncReport.attested_error`): a caller must be able to
            # tell that the copy carries the tree and not the media.
            arikuris, err = list_attested(self.mnembook, channel_id, book=book_uuid, covers=root)
            if arikuris is not None and is_content_book:
                # files whose records DECLARE a chunked layout have only their manifest on chain: their
                # chunks come from the declarations, read with the book key
                from content.completeness import with_declared
                try:
                    book_key = self.key_for(book_uuid)
                except Exception:  # noqa: BLE001 — a keyless replica: the chain's list alone, said so
                    book_key = None
                arikuris, keyless = with_declared(src, root, arikuris, key=book_key, channel_id=channel_id,
                                                  book_uuid=book_uuid)
                if keyless:
                    err = keyless
            if arikuris is not None:
                report = report.plus(sync_attested(src, dest_store, arikuris, exclude=(root,),
                                                   home_book_uuid=(book_uuid if is_content_book else None),
                                                   book=book_uuid))
                if err:
                    from dataclasses import replace as _replace
                    report = _replace(report, attested_error=err)
            else:
                from dataclasses import replace as _replace
                report = _replace(report, attested_error=err or "")
            return report
        finally:
            try:
                self.mnembook.release_commit_lock(channel_id, signer=signer)
            except Exception:  # noqa: BLE001 — best-effort; a stuck lock is recoverable via force-release
                pass

    @staticmethod
    def _worktree_seed(src_book: Any, source_root: str) -> str:
        """`/worktrees/main` when the source is a codebook carrying that working tree, else `""` (fork
        the whole book). Structural, not a guess: the path is the one `content.kilai` writes a checkout
        to, and its absence means this is an ordinary content book with nothing to skip."""
        from content import navigate

        try:
            kind, _kuri, _hit = navigate.classify(src_book.store, source_root, "/worktrees/main")
        except navigate.NotInTree:
            return ""       # no such path — an ordinary content book, fork it whole
        return "/worktrees/main" if kind == "folder" else ""

    def provision_book(self, configurator: str, *, signer: Any, committed_at: str = "",
                       writers: Any = (), readers: Any = (),
                       source_book_uuid: "str | None" = None, source_channel_id: "int | None" = None,
                       source_path: str = "", into_book: "tuple | None" = None,
                       app_id: "Optional[str]" = None, purpose: str = "",
                       bind_uuid: bool = True, inventory: Any = None,
                       origin_request: Any = None, namespace_channel: "Optional[int]" = None,
                       role: "Optional[str]" = None, namespace: "Optional[str]" = None,
                       ledger: Any = None, placement: "Optional[dict]" = None,
                       making: Any = None) -> "tuple[int, str, bytes]":
        """THE one book-creation primitive — every content book (a fresh data book, a forked code book, a
        `create_book` request's grant book, a template) goes through the SAME steps, so the nuances live in
        ONE place instead of being re-remembered per call-site:

          1. `create_book(configurator)` — the channel + the canonical bookUUID binding
             (+ the app REGISTRATION when `app_id` is given — the book is attributed at birth);
          2. `mint_book_key` — the book's OWN content key, ALWAYS (the per-book-key invariant; auto-persisted
             to every configured keyring path). No book is ever born key-less or sharing a key.
          3. seat the CREATOR as an actant — `create_book` makes `configurator` the channel's configurator,
             NOT an actant; without this seat the creator's own follow-ups (file a principal/whoami, deliver
             a key, anchor a seed) fail `NodeDoesNotExistInChannelActantSet`.
          4. seat `writers` (actants) + `readers` (listeners) — the owner on a code book, the runtime on a
             data book, the grantee on a granted book. De-duplicated against the creator seat.
          5. SEED: with `source_book_uuid`+`source_channel_id`, FORK — re-file the source's content RE-SEALED
             under the new key + the new channel's context (see below); otherwise the book starts empty.

        Returns `(channel_id, book_uuid, key)`. What it does NOT do (the wrapping layer's job — the request
        loop / create_app flow): deliver the key to a principal (`content.keydelivery`), publish
        a channel_config data gate, or record runtime/infra ledgers. Creation is uniform; HANDOVER is the
        per-flow part.

        `namespace_channel` / `role` (NS2a) ride through `create_book`: the new channel is placed under that
        namespace on chain as soon as it exists, and its registration carries both. Ignored on the
        `into_book` repair path (that book already exists; its caller re-asserts its placement).

        `namespace` / `ledger` (NS6) ride through `create_book` too: where a book the system makes for itself
        belongs (`/system`, `/directory`, a request's namespace, `ROOT`, or `UNNAMED` — none named, so pending),
        resolved through `ledger` and placed, or provisioned unparented and recorded PENDING when the namespace
        does not exist yet (see `create_book`; read the outcome back with `placement_of`). `placement` follows a
        sibling book's placement instead of a second lookup (see `create_book`).

        `origin_request` (needs `app_id`) rides through `create_book` onto the `book_registration` as the
        at-least-once DEDUP key. This call itself is NOT idempotent on it — provisioning always provisions;
        the stamp is what lets a CALLER driving the same governance request twice resolve the first drive's
        book and adopt it instead of minting a second (`share_folder`,
        the custodian's `create_book` tooling).

        ⚠️ HERE THE REGISTRATION IS NOT A COMPLETION RECORD. `register_book` runs inside `create_book` — step
        1 — so a stamp proves only that the channel + uuid binding landed, NOT that the key was minted (2),
        the seats granted (3/4) or the fork seeded (5). That is the OPPOSITE of the governance tool, where
        `register_book` is deliberately last so "registered" ⇒ "finished". An adopter must therefore verify
        what it needs of the book rather than trust the stamp: resolve the key (`key_for` — which raises on a
        per-book ring that never persisted the mint, the loud outcome) and check the content it expects.

        `making` rides through `create_book`: one channel for one request, however often it is tried.

        FORK SEMANTICS — ALWAYS RE-KEYED (a fork NEVER inherits a key). A leaf's seal is bound to its key AND
        its channel context (`mnembook:<channel>`), so a verbatim blob-copy cannot decrypt on the new channel
        at all (the old fork's latent orphan, which forced a `reset_book` + re-mint + re-deliver dance). The
        fork therefore RE-FILES each source leaf: fetch the sealed bytes BY KURI from the source store
        (content-addressed + self-verifying — the walk is rooted at the anchored root kuri, so no index is
        consulted and none is needed; one store GET per folder + one per leaf, and the leaf bytes must be
        fetched anyway to re-seal), decrypt with the source key, re-file under the new key. The new root
        DIFFERS from the source's (different seal → different kuris) — correct and expected. The creator must
        hold the source key (the custodian created the template, so it does).

        `source_path` (optional) narrows the seed to ONE SUBTREE of the source: the folder at that path
        becomes the new book's ROOT, and every leaf under it is re-pathed relative to it
        (`/docs/shared/a.txt` → `/a.txt`). That is the FOLDER-PROMOTION seed
        (`bootstrap.share_folder`) — the same fork, rooted lower. Refused unless the path resolves to a
        FOLDER: a leaf, an absent path, or a path under a leaf all raise, because a book's root is a
        folder yObj and there is nothing sensible to root at otherwise.

        Note that a subtree seed's new root is NOT the source folder's tree kuri, and could not be, for
        three INDEPENDENT reasons — each of which alone is sufficient, so no combination of options
        recovers the identity: (1) re-keying re-seals every leaf, moving every leaf kuri; (2) folder
        yObjs embed their own `label`/`name`/`uuid`/`description` (`content.tree.build_list_yobj`), so
        the same children at `/docs/shared` and at `/` hash differently; (3) child `label`s are FULL
        logical paths, so re-pathing changes every folder yObj in the subtree. A promoted folder is a
        fresh, re-keyed, independently addressed book that happens to hold the same PLAINTEXT."""
        from content import navigate
        from content.cascade import normalize_path

        if into_book is None:
            self.require_escrow("provision_book")      # K2 D3 — before the channel exists, not after
        # resolve the fork source FIRST (fail before creating anything if the source is unusable)
        src_book = source_root = source_key = None
        seed_root = ""                 # the tree node the seed walk starts at (root, or a subtree folder)
        seed_prefix = ""               # stripped off each seeded leaf path (empty for a whole-book fork)
        keep_prefix = False            # a subtree seed that keeps its own paths (the codebook worktree)
        if source_book_uuid is not None:
            if source_channel_id is None:
                raise ValueError("provision_book: source_book_uuid needs source_channel_id")
            src_book = self._book(source_book_uuid, source_channel_id)
            source_root = src_book.root_kuri or self.mnembook.channel_custodian_metadata(source_channel_id)
            if not source_root:
                raise ValueError(f"source book {source_book_uuid!r} has no anchored root to fork "
                                 f"(nothing committed on channel {source_channel_id})")
            source_key = self.key_for(source_book_uuid)
            src_book.load(source_root)
            seed_root = source_root
            if not source_path:
                # A CODEBOOK is not forkable whole. `/repo/**` is a gitbook's structural store — refs,
                # tags, commits and vtree folders — and those are CLEARTEXT and keyless by design
                # (`content.gitbook`), while this seed unseals every leaf with the source's content key.
                # Walking them raised `DecryptionError: … content sealed under a different channel or
                # read with the wrong per-book key`, which looks like a key problem but is not
                # (a project seeded off a starter codebook).
                #
                # It is also the wrong thing to copy. Seeding a NEW project from a template means its
                # FILES, not another project's commit history; the new book's first kilai push builds
                # its own `/repo`. So a source that carries a working tree seeds from there — AT ITS OWN
                # PATH. A subtree seed normally re-paths to the new book's root, and that would land the
                # files as `/server.py`; a codebook's are expected at `/worktrees/main/server.py`, which
                # is the layout kilai clones and pushes. So this one keeps its prefix.
                source_path = self._worktree_seed(src_book, source_root)
                keep_prefix = bool(source_path)
            if normalize_path(source_path) != "/":
                seed_prefix = normalize_path(source_path)
                kind, kuri, hit = navigate.classify(src_book.store, source_root, seed_prefix)
                if kind != "folder":
                    raise ValueError(
                        f"provision_book: source_path={seed_prefix!r} in book {source_book_uuid!r} is "
                        f"{kind!r} (at {hit!r}), not a folder — a book's root is a folder yObj, so only a "
                        f"folder can seed one")
                seed_root = kuri
                if keep_prefix:
                    seed_prefix = ""          # walk the subtree, keep the paths it already has

        if (app_id or source_book_uuid) and not committed_at:
            raise ValueError("provision_book: committed_at is required when registering to an app or fork-seeding "
                             "(both anchor records with the caller's clock)")
        if into_book is not None:
            # SEED AN EXISTING BOOK — steps 1-4 already happened, on an earlier run that then died at the
            # seed. A project book is registered at birth, BEFORE its mint and its seed, so that window
            # leaves a registered, keyed, seated, UNBORN book; `project_flow._verify_adopted_book` rightly
            # refuses to ADOPT one (it would hand the operator an empty book as though it were the fork)
            # and told a human to "re-seed it or retire the registration" — custodian surgery, by hand,
            # for every crash in that window. This is the same seed the create path runs, pointed at the
            # book that is already there, so the re-drive heals instead of stranding.
            channel_id, book_uuid = int(into_book[0]), str(into_book[1])
            key = self.key_for(book_uuid)              # raises if the ring lost it — never re-mint over
        else:                                          # sealed content; that is a different repair
            # 1+2 · channel + uuid binding (+ app registration) and the book's OWN key. The namespace kwargs
            # are forwarded only when given, so a stack (or double) that predates them is called as before.
            ns_kw: dict = {}
            if namespace_channel is not None:
                ns_kw.update(namespace_channel=namespace_channel, role=role)
            if namespace is not None or placement is not None:
                ns_kw.update(namespace=namespace, ledger=ledger)
                if placement is not None:
                    ns_kw["placement"] = placement
                if role is not None:
                    ns_kw["role"] = role
            if making is not None:
                ns_kw["making"] = making
            channel_id, book_uuid = self.create_book(configurator, signer=signer, bind_uuid=bind_uuid,
                                                     app_id=app_id, committed_at=committed_at,
                                                     purpose=purpose, inventory=inventory,
                                                     origin_request=origin_request, **ns_kw)
            unkeyed = None
            try:
                key = self.mint_book_key(book_uuid)
            except Exception as exc:  # noqa: BLE001 — raised below, once the seats are there and the book is named
                unkeyed, key = exc, b""
            # 3+4 · seats — the creator first, then writers/readers (de-duplicated; a fresh channel has
            # no seats)
            seen = set()
            for w in (configurator, *writers):
                if w not in seen:
                    self.add_actant(channel_id, w, signer=signer)
                    seen.add(w)
            for r in readers:
                if r not in seen:
                    self.add_listener(channel_id, r, signer=signer)
                    seen.add(r)
            if unkeyed is not None:      # the book is there: its coordinates go with the error, so that the caller can record
                unkeyed.provisioned = {"channel_id": int(channel_id), "book_uuid": str(book_uuid)}      # it and the next
                raise unkeyed            # run finishes this one (`finish_book_key`) instead of making a second
        # 5 · seed by fork (re-sealed under the new key + channel context), else stay empty. The
        # ONE-cascade rule (kilai): stage every source leaf's plaintext, then re-file the WHOLE seed in
        # a SINGLE `file_many` (parallel re-seal + one cascade) — never a `file()` loop, which
        # re-cascaded the growing tree once per leaf (O(N²) hashing + a fresh version of every ancestor
        # folder per insert). `file_arikuri=True` keeps each forked leaf an on-chain arikuri (preserving
        # the old loop's placement), then a single `anchor_book` lands the whole tree.
        if src_book is not None:
            new_book = self._book(book_uuid, channel_id)
            items = []
            for path, leaf_kuri, ytype, _size in navigate.walk_leaf_entries(src_book.store, seed_root):
                # fetch BY KURI (one GET per leaf) — NOT retrieve(path), which re-walks the tree from the
                # root per call (O(depth) folder GETs per leaf); follow the ingested-leaf indirection.
                content_kuri = src_book._content_kuri(leaf_kuri)
                from content.crypto import DecryptionError as _DecryptionError
                try:
                    plaintext = src_book.archiver.retrieve(content_kuri, source_channel_id,
                                                           key=source_key)
                except _DecryptionError as e:
                    # The key is almost never the answer here — a fork reads the source with the
                    # source's OWN key, and the ring either has it or `key_for` already raised. What
                    # this really means is a leaf that was never sealed: a cleartext structural object.
                    # Say so, with the path, instead of a message about channel context.
                    raise ValueError(
                        f"cannot seed from {source_book_uuid!r}: the leaf at {path!r} is not sealed "
                        f"with the book's content key — a cleartext structural object (a gitbook's "
                        f"refs/commits are keyless by design). Fork a subtree that holds only content, "
                        f"e.g. source_path='/worktrees/main'.") from e
                # a subtree seed re-paths relative to the promoted folder (the folder becomes `/`). The
                # walk reads each leaf's label straight out of its parent folder yObj, and those labels
                # are FULL logical paths, so the prefix is present and stripping it is the whole re-path.
                seeded = path[len(seed_prefix):] if seed_prefix and path.startswith(seed_prefix) else path
                items.append({"path": seeded, "data": plaintext, "ytype": ytype})
            kuris = new_book.file_many(items, key=key, signer=signer, file_arikuri=True)
            documents = [{"path": normalize_path(it["path"]), "kuri": k, "change": "added"}
                         for it, k in zip(items, kuris)]
            self.anchor_book(book_uuid, channel_id, signer=signer, committed_at=committed_at,
                             documents=documents)
            if keep_prefix:
                # A CODEBOOK FORK IS NOT DONE WHEN THE FILES LAND. The seed above put the template's
                # worktree at `/worktrees/main/…`, which is where `vcs_commit` snapshots from — but the
                # new book has no `/repo` yet: no types, no repo singleton, no `refs/heads/main`. kilai
                # clones a codebook by reading that ref, so without this the operator clones a repository
                # that does not exist and finds files sitting inertly in a folder called `worktrees`.
                #
                # The history is deliberately NOT carried over (that is the whole reason `/repo` was
                # skipped — it is another project's commits, and cleartext besides). What the new book
                # gets is its OWN history, length one: init, then one commit of the worktree it was
                # seeded with. From there it is an ordinary codebook that clones and pushes.
                self.vcs_init(book_uuid, channel_id, key=key, signer=signer,
                              committed_at=committed_at)
                self.vcs_commit(book_uuid, channel_id, "main",
                                f"seeded from {source_book_uuid} (ch{source_channel_id}) — a fresh "
                                f"history; the template's commits are not carried over",
                                key=key, signer=signer,
                                author={"address": str(configurator), "authored_at": committed_at},
                                committed_at=committed_at)
        return channel_id, book_uuid, key

    def fork_book(self, source_book_uuid: str, source_channel_id: int, *, configurator: str,
                  signer: Any, committed_at: str, project_path: str = "",
                  dest_label: str = "fork", namespace: "Optional[str]" = None,
                  ledger: Any = None) -> "tuple[int, str, str]":
        """Fork a book into a NEW, independent, RE-KEYED book — a thin wrapper over `provision_book` with a
        fork seed (kept for the established `(channel, uuid, root)` return shape; new callers can use
        `provision_book` directly and also receive the key). `project_path`/`dest_label` are retained for
        signature compatibility; the re-file fork needs no replication project.

        `namespace` (NS6, Q-A1): the namespace the request names; omitted, the fork is made unparented and recorded
        PENDING with no namespace named (`placement_of`) — never inherited from the source."""
        from physical.system_namespaces import UNNAMED
        channel_id, book_uuid, _key = self.provision_book(
            configurator, signer=signer, committed_at=committed_at,
            source_book_uuid=source_book_uuid, source_channel_id=source_channel_id,
            namespace=namespace or UNNAMED, ledger=ledger)
        return channel_id, book_uuid, self._book(book_uuid, channel_id).root_kuri

    def create_template_app(self, *, configurator: str, signer: Any, committed_at: str,
                            key: "bytes | None" = None, data_model_types: Any = (),
                            skills: Any = (), app_card: "dict | None" = None,
                            namespace: "Optional[str]" = None, ledger: Any = None) -> "tuple[int, str, bytes]":
        """Create + seed a CUSTODIAN-owned BOOTSTRAP TEMPLATE book — the default source `fork_book` copies
        when a new app is created with no explicit source. A schema-first seed, ALL book-local, anchored ONCE:

          (1) the DATA-MODEL yTypes — the CORE: book-local types the app's content validates against
              (`data_model_types` = a list of type-doc dicts for `define_local_type`);
          (2) the development SKILLS — the app is built BY skills, so they live IN the template; the user
              installs more into the repo/IDE later (`skills` = a list of `install_skill` kwargs dicts);
          (3) an optional app manifest CARD (an appstore `application` yObj — `app_card`).

        Returns `(channel_id, book_uuid, key)`. Register it as the default fork source with a
        `bootstrap_template` record (`PrincipalBook.file_bootstrap_template`) + name it on the custodian
        principal (`default_bootstrap_template`); resolve later via `bootstrap_template.resolve_default_template`.

        NO connection settings are baked in — a forked app resolves its data gate (index/media) from the
        book's `channel_config` (published to functional_metadata) at startup, so the SAME code runs LOCAL or
        REMOTE against one gate. `configurator` owns the template (seated as its actant to seed + anchor).

        `namespace` (NS6, Q-A1): the namespace the request names. With none named the template is made unparented
        and recorded PENDING (`placement_of`) for NS5's sweep."""
        from physical.system_namespaces import UNNAMED
        from content.book_local_types import define_local_type
        from content.project import install_skill

        if key is None:
            self.require_escrow("create_template_app")
        ch, book_uuid = self.create_book(configurator, signer=signer, namespace=namespace or UNNAMED,
                                         ledger=ledger)
        self.mnembook.add_actant(ch, configurator, signer=signer)      # write-ACL to seed + anchor
        k = key or self.mint_book_key(book_uuid)
        book = self._book(book_uuid, ch)
        for tdoc in (data_model_types or ()):          # (1) the schema-first data-model CORE
            define_local_type(book, tdoc, key=k, signer=signer)
        for s in (skills or ()):                       # (2) the development skills, filed INTO the book
            install_skill(book, key=k, signer=signer, **s)
        if app_card is not None:                       # (3) the app manifest card
            from content.appstore import register_app
            register_app(book, app_card, key=k, signer=signer)
        self.anchor_book(book_uuid, ch, signer=signer, committed_at=committed_at)   # one seed → one root
        return ch, book_uuid, k

    def _channel_commit_policy(self, channel_id: int) -> dict:
        """The channel's `ChannelCommitPolicy` — delegates to `content.commit_root`
        (the shared tail), passing this stack's chain client."""
        from content.commit_root import channel_commit_policy
        return channel_commit_policy(self.mnembook, channel_id)

    def _adhoc_arikuri_allowed(self, channel_id: int) -> bool:
        """The v5 routing bool (`granularity != Minimal`) — delegates to `content.commit_root`."""
        from content.commit_root import adhoc_arikuri_allowed
        return adhoc_arikuri_allowed(self.mnembook, channel_id)

    def _batch_commit_capable(self, channel_id: int) -> bool:
        """True iff this channel's commit can ride ONE batch extrinsic (call 34) — delegates to
        `content.commit_root`."""
        from content.commit_root import batch_commit_capable
        return batch_commit_capable(self.mnembook, channel_id)

    def _chain_commit_root(self, channel_id: int, *, from_root: Any, to_root: str,
                           commit_kuri: str, commit_size: int, signer: Any,
                           leaf_kuris: Any = (), riders: Any = (), folder_kuris: Any = (),
                           lock_already_held: bool = False,
                           book_uuid: Any = None, store: Any = None, policy: Any = None) -> Any:
        """THE on-chain commit tail every anchor path shares — one policy-aware sequence instead of
        six hand-rolled copies. Verify-after-write (store durability) is the CALLER's job before
        invoking (the chain must only attest what the store durably holds); this helper owns the
        chain sequence. Reads the channel's `ChannelCommitPolicy` ONCE (v6 struct; derived on
        older chains) and routes on it:

        1. `Minimal` (commit+root-only): ONE lock-free `update_custodian_metadata` — the pallet
           writes commit+root itself, atomically with the from_kuri CAS (verify-before-CAS lives
           inside the dispatch; a stale base lands NOTHING). Leaves are NOT attested (reachable
           from the root — the thin trust model); riders are refused (a rider is ad-hoc
           attestation BY PURPOSE).
        2. `Content`/`Detailed`/`AdHoc`, batch fits (≤ MaxArikurisPerCommit): ONE lock-free
           `update_custodian_metadata_with_arikuris` carrying leaves+riders — plus, on `Detailed`
           only, the changed FOLDER list-yObjs (`folder_kuris` — callers pass them; the other
           tiers ignore them); the pallet adds commit+root and CAS-advances atomically. Per-kuri
           writes idempotent.
        3. Oversized batch on a call-34 chain: SPLIT-DON'T-LOCK — `_split_commit_root` lands k chained
           lock-free call-34 commits, each ≤ MaxArikurisPerCommit, the LAST carrying the final
           root; the k-1 intermediates are honest attestation commits (real commit yObjs holding
           the root AT the base — never an invented root). Needs `book_uuid` + `store` (to file
           the intermediate commit yObjs) and a non-empty base (`from_root` — an oversized FIRST
           anchor has no root to hold; seed/checkpoint smaller). On a v5+ chain the lock is
           never taken for size again.
        4. `AdHoc` legacy (pre-v5 chain only): the locked path — lock → `add_arikuri` each
           (idempotent) → VERIFY-BEFORE-CAS (bounded point queries) →
           `update_custodian_metadata(release_lock=True)`; lock released on ANY failure.
           `lock_already_held=True` = the caller took (and manages) the lock — e.g. `commit()`
           guards its whole arrange window with it. `Content`/`Detailed` can NEVER take this path
           (standalone `add_arikuri` is rejected at dispatch): when the split's preconditions
           fail there, this raises with the remedy.

        SINGLE-COMMITTER (any tier): when the policy names an `authorized_committer` and this
        signer isn't it, fail FAST with the PR route named — the chain would reject every call
        with `NotAuthorizedCommitter` anyway (STRICT: even the custodian bounces); push via a
        kilai fork + `pull_request`, or have the custodian reassign via call 35.

        Returns the last chain receipt seen (an arikuri add's, for best-effort block mining), or
        None on the single-extrinsic modes. Concurrency: in every mode the chain's CAS is the final
        wall — a raced writer surfaces `ChannelCustodianMetadataMismatch`, never a clobber."""
        from content.commit_root import commit_root
        receipt = commit_root(
            self.mnembook, channel_id, from_root=from_root, to_root=to_root,
            commit_kuri=commit_kuri, commit_size=commit_size, signer=signer,
            leaf_kuris=leaf_kuris, riders=riders, folder_kuris=folder_kuris,
            lock_already_held=lock_already_held, book_uuid=book_uuid, store=store,
            verify=self._verify_blobs_stored, policy=policy)
        if book_uuid:     # LANDED (a refusal raised above): no longer our unanchored work; this is the head now
            self._note_anchored(book_uuid, to_root, commit_kuri, observe=(from_root or None) != to_root)
        return receipt

    def _split_commit_root(self, channel_id: int, *, from_root: str, to_root: str,
                           commit_kuri: str, commit_size: int, signer: Any, batch: list,
                           book_uuid: str, store: Any, max_batch: int) -> Any:
        """SPLIT-DON'T-LOCK: land an
        oversized batch as k CHAINED lock-free call-34 commits, each ≤ `max_batch` kuris, the LAST
        carrying the caller's commit + the final root. The k-1 intermediates are HONEST attestation
        commits, not invented roots: each is a real commit yObj (filed in the store, verified
        durable, chained via `previous_commit_kuri`) whose `root_kuri` is the BASE root — the tree
        the chain actually serves until the final call — whose `documents`/`changed` are the slice
        of the final commit's manifest it attests, and whose summary names the commit it splits.
        Their kuris land on-chain via their own call (the pallet writes `commit_kuri` as an
        arikuri), so a verifier finds every slice attested.

        Root movement: NONE until the last call (`to_kuri = from_root` on every intermediate — the
        pallet's CAS passes on the unmoved base and re-writing the base root's arikuri is an
        idempotent no-op), then ONE base→final advance carrying the caller's commit. A concurrent
        writer landing mid-sequence moves the root, the next call fails
        `ChannelCustodianMetadataMismatch`, and the caller's rebase loop retries — already-landed
        slices re-land as idempotent no-ops. This removes the last reason a v5+ chain takes the
        commit-thread lock (the lock is pre-v5-only now).

        NOTE: the caller's commit yObj keeps its `previous_commit_kuri` (read before the split), so
        the intermediates sit BESIDE the main previous-kuri chain, not inside it — the thread's
        latest-commit history walked them, their manifests are slices of the final commit's, and
        `reconcile`/`verify_book` (which walk from the head) see the full promise on the final
        commit. Live-chain semantics (the F1 premise — PalletFakeChain models it,
        the split-stage live load test confirms it on-chain): the pallet ACCEPTS
        `from_kuri == to_kuri` on call 34 AND advances the commit-thread head on it — so a
        partial-split crash re-drive pins the caller to `_stable_commit_head` (skipping the leftover
        intermediates) so the split's SHAPE does not drift. Not byte-idempotent: the intermediates are
        signed and sr25519 signing is randomized, so a re-drive re-stores k-1 blobs under new kuris.

        The body now lives in `content.commit_root._split_commit_root` (shared with the inventory
        anchor path); this delegates, passing this stack's chain client + master-gated verify."""
        from content.commit_root import _split_commit_root
        return _split_commit_root(
            self.mnembook, channel_id, from_root=from_root, to_root=to_root,
            commit_kuri=commit_kuri, commit_size=commit_size, signer=signer, batch=batch,
            book_uuid=book_uuid, store=store, max_batch=max_batch,
            verify=self._verify_blobs_stored)

    def force_release_commit_lock(self, channel_id: int, node: Any, *, signer: Any) -> Any:
        """RECOVERY (Root/sudo): free a STUCK commit-thread lock on `channel_id` held by `node` (an actant
        that died mid-commit). `signer` must be the SUDO key; gated like any signed extrinsic. See
        `MnembookClient.force_release_commit_lock`."""
        return self.mnembook.force_release_commit_lock(channel_id, node, signer=signer)

    def add_listener(self, channel_id: int, listener: str, *, signer: Any) -> None:
        """Grant read (listener / ACL) on a channel. IDEMPOTENT: a no-op when `listener` is already in the
        channel's listener set (resume-safe, same as `add_actant` — a re-run never raises
        `NodeAlreadyExistsInChannelListenerSet`)."""
        if self.mnembook.is_listener(channel_id, listener):
            return
        self.mnembook.add_listener(channel_id, listener, signer=signer)

    def commit(self, book_uuid: str, path: str, data: bytes, channel_id: int, *, key: bytes,
               signer: Any, committed_at: str, mime_type: Any = None, source_medium: Any = None,
               async_chain: bool = False, extra_arikuris: tuple = (),
               summary: Any = None) -> tuple:
        """The actant's WRITE. Default (sync): take the channel's commit-thread lock, ARRANGE the tree
        under it (file + cascade — so two actants can't both reshape the tree at once), build the commit
        yObj (the changelog, chained to the previous), file the commit + new root as arikuris, then
        `channel_custodian_metadata_updated` (from_root → new_root, release_lock). Lock released on failure
        too. With `async_chain=True` (needs an `outbox`): write locally + ENQUEUE the chain anchoring,
        touching NO chain — drained later by `drain_chain_writes` (API-first, lazy chain). Returns
        `(leaf_kuri, root_kuri, commit_kuri)`.

        `extra_arikuris`: auxiliary kuris that ride THIS anchor — filed alongside the
        content kuris before the CAS (sync) or carried on the outbox row (async). The single mechanism
        by which e.g. a branch-tip vtree kuri gets a direct on-chain proof; advisory hardening, so they
        are NOT part of reconcile's promised manifest (that derives from the commit's documents[])."""
        from content.cascade import normalize_path
        from content.commit import build_commit
        from content.tree import canonical_json

        if async_chain:
            if self.outbox is None:
                raise ValueError("async_chain requires an outbox")
            return self._commit_async(book_uuid, path, data, channel_id, key=key,
                                      committed_at=committed_at, mime_type=mime_type,
                                      source_medium=source_medium, extra_arikuris=extra_arikuris)

        book = self._book(book_uuid, channel_id)
        # POLICY (metarium v6): read the channel's ChannelCommitPolicy ONCE; only the LEGACY mode
        # (AdHoc channel on a pre-v5 chain) takes the commit-thread lock — there it guards the
        # whole arrange→file→CAS window. The single-extrinsic modes (Minimal, or the batch call)
        # need no lock: the from_kuri CAS is the serializer, and a raced arrange loses the CAS
        # instead of clobbering.
        chain_policy = self._channel_commit_policy(channel_id)
        # CHECKPOINT ROUTING: a `/policy/commit` window wider than one commit sends the
        # write through the pending-chain pipeline — commit locally, anchor per trigger. Routed
        # BEFORE the chain-root freshen below, which would rewind a pending tail to the anchored
        # root. Requires a pending-head store; without one the stack stays per-update (the default).
        if self.pending_heads is not None:
            from content.commit_policy import checkpoint_windowed, read_commit_policy
            book_policy = read_commit_policy(book, key=key)
            if checkpoint_windowed(book_policy):
                return self._commit_checkpointed(
                    book_uuid, path, data, channel_id, key=key, signer=signer,
                    committed_at=committed_at, mime_type=mime_type, source_medium=source_medium,
                    extra_arikuris=extra_arikuris, summary=summary, book=book,
                    chain_policy=chain_policy, book_policy=book_policy)
        granularity = chain_policy["granularity"]
        adhoc_allowed = granularity != "Minimal"
        use_batch = (adhoc_allowed and
                     getattr(self.mnembook, "supports_batch_commit", lambda: False)())
        legacy_lock = adhoc_allowed and not use_batch
        # DELTA FAST-PATH: a sync single-file commit on a
        # book with an EXISTING on-chain root skips the O(book) load + full cascade — stage
        # the one leaf, then anchor a one-action log via the O(commit) `cascade_delta` (`anchor_window`).
        # Reads only the folders ALONG the touched path, not the whole tree. Byte-identical on-chain
        # result to the full path below in the non-checkpoint case, on every tree whose untouched
        # folders carry `size` (every live book) — a tree with an UNTOUCHED pre-size folder is carried
        # verbatim by the delta and rewritten by the full path, deliberately (see
        # `test_cascade_delta_pre_size_tree_diverges_from_full_KNOWN_LIMIT`). The leaf yObj is built by the SAME
        # `stage_media_leaf`, and `checkpoint_n` is 1 either way (a wider window already returned via
        # `_commit_checkpointed`), so the policy stamp matches. The full path still handles a FIRST commit
        # (no base to delta against), a pre-`size` legacy tree (reached via the delta's own
        # `LegacyTreeError` → full-path fallback, not a gate here), the legacy-lock mode
        # (needs the arrange-under-lock window), `extra_arikuris` riders (not an action-log concern), and
        # a wired receiver `pusher` (whose advisory W2 pre-push the delta path does not emit); and a
        # book carrying a custom `/policy/commit` (the delta anchor's leaf routing files all content
        # kuris and stamps `checkpoint_n` 1, whereas the full path applies the book policy's per-path
        # batch overrides + checkpoint stamp — so any policied book stays on the full path).
        live = self.mnembook.channel_custodian_metadata(channel_id)
        # No `_delta_safe` here any more: a pre-`size` tree is detected INSIDE the delta, on the folders
        # it reads, and `anchor_actions_delta` takes it to the full path (see `cascade.LegacyTreeError`).
        if (self.pusher is None and not legacy_lock and not extra_arikuris and live
                and not self._is_repo_book(live, self.book_store(book_uuid))
                and not self._has_commit_policy(book_uuid, live)):
            return self._commit_delta(book_uuid, path, data, channel_id, key=key, signer=signer,
                                      committed_at=committed_at, mime_type=mime_type,
                                      source_medium=source_medium, summary=summary)
        if legacy_lock:
            self.mnembook.request_commit_lock(channel_id, signer=signer)
        try:
            from_root = self.mnembook.channel_custodian_metadata(channel_id) or ""
            if from_root and from_root != book.root_kuri:
                book.load(from_root)  # arrange the CURRENT on-chain tree, not a stale local copy
            prev_root = book.root_kuri or ""
            prev_folders = book.folder_kuris
            prev_total = book.total_size  # the channel's cumulative size BEFORE this commit (from the tree)
            change = "modified" if book.has_path(path) else "added"
            # seq + previous-commit chain off the on-chain commit HEAD (authoritative across actants),
            # so the sequence is GLOBAL per-channel — not per-writer; fall back to our local head/seq
            # only when the chain exposes no head (a simple fake, or the very first commit)
            head = self._stable_commit_head(channel_id, book.store)   # skip leftover split intermediates
            prev_commit = head or book.last_commit_kuri
            seq = self._next_seq(head, book)
            import mimetypes
            mime = mime_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
            # INGEST (not file): seal the bytes + file a rich media/document yObj whose source.ypath names
            # them — so a content path is a real yObj, never a raw-bytes leaf masquerading as a "document".
            leaf_kuri = book.ingest(path, data, key=key, signer=signer, mime_type=mime,
                                    source_medium=source_medium,  # returns the content kuri (the arikuri)
                                    # standalone leaf filing ONLY in legacy mode: the batch mode ships
                                    # the leaf inside the commit extrinsic; a thin channel never
                                    # attests leaves (they live off-chain, reachable from the root).
                                    file_arikuri=legacy_lock)
            tree_leaf_kuri = book.resolve(path)         # the yObj kuri (the actual tree leaf) — pushed for structure completeness
            new_total = book.total_size                 # cumulative book size AFTER this commit
            size_delta = new_total - prev_total          # this commit's net change
            changed = [{"path": p, "kuri": k, "previous_kuri": prev_folders.get(p)}
                       for p, k in book.folder_kuris.items() if prev_folders.get(p) != k]
            documents = [{"path": normalize_path(path), "kuri": leaf_kuri, "change": change}]
            # POLICY STAMP (yType 2.3.0 / YIP-0020): read the book's /policy/commit residue ONCE —
            # it stamps the commit (chain wall + in-book cadence) and drives batch assembly below.
            from content.commit_policy import policy_stamp, read_commit_policy
            book_policy = read_commit_policy(book, key=key)
            commit_yobj = build_commit(seq=seq, from_root=prev_root or None, to_root=book.root_kuri,
                                       previous_commit_kuri=prev_commit, documents=documents,
                                       changed=changed, size_bytes=new_total, size_delta_bytes=size_delta,
                                       committed_at=committed_at, book=book_uuid, summary=summary,
                                       policy=policy_stamp(chain_policy, book_policy))
            commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))  # store + address
            self._maybe_push(book, book_uuid, leaf_kuri, commit_kuri, changed, tree_leaf_kuri)  # W2: pre-stage (incl. the leaf yObj)
            # VERIFY-AFTER-WRITE: every kuri this anchor will attest must be durable in the store first.
            self._verify_blobs_stored(book.store, (leaf_kuri, tree_leaf_kuri, commit_kuri,
                                                   book.root_kuri, *extra_arikuris),
                                      book_uuid=book_uuid, root=book.root_kuri)
            # ARIKURI INVARIANT: a channel's arikuris = the LEAF (content) kuris (filed by book.file) +
            # the COMMIT kuri + the ROOT kuri. Intermediate FOLDER yObjs are NOT arikuris — they're
            # reachable from the anchored root and recorded in each commit's `changed`, so the manifest is
            # fully recoverable without them, and NOT filing every folder version keeps the arikuri set
            # O(content+history) instead of O(every-folder-version) — the million-kuri scaling choice.
            # idempotent: a retry of this commit (same content-addressed kuris) after a crash between
            # filing an arikuri and the CAS must not wedge on the pallet's ArikuriAlreadyAdded — the kuri
            # already on-chain IS the post-condition. The CAS still guards the root transition.
            # GRANULARITY-DRIVEN BATCH ASSEMBLY (v6): which kuris ride the commit extrinsic is a
            # function of the channel tier + the book's /policy/commit path_overrides (client-side
            # filtering only — Content ships leaves, Detailed adds the changed folder list-yObjs,
            # AdHoc keeps the legacy leaf-only shape; a per-path "minimal" override drops a leaf).
            if use_batch:
                from content.commit_policy import assemble_batch_kuris
                batch_kuris = assemble_batch_kuris(
                    channel_granularity=granularity, policy=book_policy,
                    documents=documents, changed=changed)
            else:
                batch_kuris = ()
            self._chain_commit_root(
                channel_id, from_root=from_root, to_root=book.root_kuri, commit_kuri=commit_kuri,
                commit_size=new_total, signer=signer,
                leaf_kuris=batch_kuris,                          # batch mode ships the delta in the commit
                riders=tuple(extra_arikuris), lock_already_held=legacy_lock,
                book_uuid=book_uuid, store=book.store)
            book.record_commit(commit_kuri, commit_yobj)
            return leaf_kuri, book.root_kuri, commit_kuri
        except Exception:
            if legacy_lock:
                try:
                    self.mnembook.release_commit_lock(channel_id, signer=signer)
                except Exception:  # noqa: BLE001 — best-effort release so a failed commit doesn't wedge the thread
                    pass
            raise

    def _has_commit_policy(self, book_uuid: str, root_kuri: str) -> bool:
        """Does the book carry a custom `/policy/commit` at `root_kuri`? An O(depth) `classify` (reads
        only the folders along the path) — the delta fast-path gate uses it to keep any POLICIED book on
        the full `commit` path, whose batch assembly + checkpoint stamp are book-policy-aware (the delta
        anchor's generic leaf routing is not). A brand-new / plain book (the common case) has none."""
        from content import navigate
        from content.commit_policy import COMMIT_POLICY_PATH
        try:
            kind, _kuri, _hit = navigate.classify(self.book_store(book_uuid), root_kuri, COMMIT_POLICY_PATH)
        except Exception:  # noqa: BLE001 — an unreadable tree → be conservative, use the full path
            return True
        return kind == "leaf"

    def _commit_delta(self, book_uuid: str, path: str, data: bytes, channel_id: int, *, key: bytes,
                      signer: Any, committed_at: str, mime_type: Any = None, source_medium: Any = None,
                      summary: Any = None) -> tuple:
        """The O(commit) single-file sync commit — the delta twin of the `commit` body (gated in
        `commit`; see the DELTA FAST-PATH note there). Stage ONE media/document leaf WITHOUT loading the
        tree (`stage_media_leaf` seals + builds + stores the leaf yObj and never touches the leaf set, so
        a throwaway un-loaded `TreeBook` stages it in O(1) — no O(#folders) `load` walk), then anchor a
        one-action log through `anchor_window` → `anchor_actions_delta` (`cascade_delta` reads only the
        folders along the touched path; the rebase loop + leaf routing + O(delta) index refresh are the
        proven session-committer machinery). Returns `(content_kuri, root_kuri, commit_kuri)` — the same
        contract as `commit` (its `leaf_kuri` is the content kuri)."""
        import mimetypes

        from content.action_log import ActionLog
        from content.archiver import Archiver
        from content.treebook import TreeBook

        mime = mime_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        staging = TreeBook(Archiver(self.book_store(book_uuid), self.mnembook),
                           channel_id=channel_id, book_uuid=book_uuid)   # NOT loaded — staging ignores the tree
        content_kuri, leaf = staging.stage_media_leaf(
            {"path": path, "data": data, "mime_type": mime, "source_medium": source_medium},
            key=key, file_arikuri=False)                                 # the delta anchor files the arikuri
        log = ActionLog()
        log.record_add(path, leaf_kuri=leaf.kuri, ytype=leaf.ytype, size=leaf.size,
                       content_kuri=content_kuri, recorded_at=committed_at)
        res = self.anchor_window(book_uuid, channel_id, log, signer=signer,
                                 committed_at=committed_at, summary=summary)
        if not getattr(res, "landed", False):
            # the base kept moving under the bounded rebase (contention exhausted) — the same failure
            # surface a full commit's lost CAS raises; the caller retries.
            raise RuntimeError(f"delta commit did not land on {book_uuid} channel {channel_id} "
                               f"(contention exhausted) — retryable")
        return content_kuri, res.root_kuri, res.commit_kuri

    def _verify_blobs_stored(self, store: Any, kuris: Any, *, book_uuid: Any = None,
                             root: Any = None, proven: Any = ()) -> None:
        """VERIFY-AFTER-WRITE — the store-side wall, the twin of verify-before-CAS: every kuri about to
        be attested on-chain must have a DURABLE blob in the book's store of record. Catches the
        silently-dropped put (a cloud partial write, the local≠cloud desync class) BEFORE an arikuri or
        an anchored root can reference a phantom blob — a reader on another node would otherwise resolve
        the kuri from the chain and find nothing. O(kuris) existence checks; on a cloud backend that is
        one round trip each — the price of never anchoring what isn't stored.

        THE MASTER GATE: when this stack is a non-master writer (`durable_backend_factory` set), the same
        check is ALSO run against the MASTER store-of-record — pushing any blob the master lacks first
        (`_gate_master_durability`). So a laptop/VM whose own store is local scratch can never anchor a
        root the shared store can't resolve. `book_uuid` is required for the master gate (the master store
        is per-book namespaced); omitting it verifies only the passed `store` (pre-existing behavior)."""
        check = getattr(store, "verify_stored", None) or store.has
        # `proven`: kuris this caller has just READ BACK end-to-end from the store and re-hashed
        # (`_read_back`). That read is a stronger proof of durability than an existence probe — and on a
        # gateway the probe IS a second GET of the same object — so they are not asked twice.
        proven = set(proven or ())
        missing = [k for k in kuris if k and k not in proven and not check(k)]
        if missing:
            raise RuntimeError(f"verify-after-write: {len(missing)} blob(s) not durable in the store "
                               f"(first: {missing[0][:24]}…) — refusing to attest them on-chain")
        if self.durable_backend_factory is not None and book_uuid:
            self._gate_master_durability(book_uuid, store, [k for k in kuris if k], root=root)

    def _durable_store(self, book_uuid: str) -> Any:
        """The MASTER store-of-record for a book (per-book namespaced), built from `durable_backend_factory`
        and cached. None when no durable backend is configured (this stack is its own master)."""
        if self.durable_backend_factory is None:
            return None
        cache = getattr(self, "_durable_stores", None)
        if cache is None:
            cache = {}
            self._durable_stores = cache            # per-book master ContentStore cache (lazy)
        if book_uuid not in cache:
            from content.store import ContentStore
            cache[book_uuid] = ContentStore(self.durable_backend_factory(book_uuid))
        return cache[book_uuid]

    def push_to_master(self, book_uuid: str, kuris: Any, *, source_store: Any = None) -> int:
        """Mirror `kuris`' blobs from the working store to the MASTER store-of-record — the 'push the
        content to the media server' half of the write gate. Uses `content.replicate.copy_missing`
        (idempotent: skips blobs the master already holds; integrity-checked: a re-hash mismatch raises).
        Returns the count actually pushed. No-op (0) when no durable backend is configured."""
        master = self._durable_store(book_uuid)
        if master is None:
            return 0
        from content.replicate import copy_missing
        src = source_store if source_store is not None else self.book_store(book_uuid)
        return len(copy_missing(src, master, [k for k in kuris if k]))

    def _gate_master_durability(self, book_uuid: str, working_store: Any, kuris: list,
                                root: Any = None) -> None:
        """THE WRITE GATE (master half): ensure the MASTER store-of-record can SERVE the book at this
        anchor before it is attested. PUSH the full closure — the root's whole tree (folders + leaf yObjs +
        native sealed media blobs, via `tree_closure`) plus the passed arikuris (commit + riders) — then
        VERIFY the master holds it all (`verify_present`, a remote presence + integrity check). Raise
        `MasterStoreIncomplete` if anything is still missing after the push (a genuine master-side failure).
        Runs inside `_verify_blobs_stored`, so EVERY anchor path (commit, drain, anchor_book, vcs) is gated — a
        non-master writer (a laptop/VM) can never attest a root the shared store can't resolve. Pushing the
        FULL tree (not just the arikuris) is what keeps cross-node READS working: folders are reachable from
        the root but are not arikuris, so an arikuri-only push would leave the master unable to walk paths."""
        master = self._durable_store(book_uuid)
        if master is None:
            return
        from content.replicate import copy_missing, tree_closure, verify_present_meta
        needed = {k for k in kuris if k}
        if root:
            blobs: set = set()
            needed |= tree_closure(working_store, root, home_book_uuid=book_uuid, _blobs=blobs)
            needed |= blobs                                   # the native sealed media the leaves point at
        # push whatever the master lacks, RECORDING each pushed object's size+crc32c (recorded at push); the gate then HEADs the closure and compares — metadata-only, no remote byte reads
        # (the old full-download verify_present was O(closure) GETs per anchor). A size/crc32c mismatch
        # is the pre-occupied-name alarm class, surfaced as an incomplete master (fail closed).
        expectations: dict = {}
        copy_missing(working_store, master, needed, expectations=expectations)
        missing = verify_present_meta(master, needed, expectations=expectations)
        if missing:
            raise MasterStoreIncomplete(
                f"master store-of-record is missing or mismatching {len(missing)} blob(s) after push "
                f"(first: {sorted(missing)[0][:24]}…) — refusing to anchor a root the shared store can't "
                f"resolve. Check the master media server / bucket (a size/crc32c mismatch means a "
                f"PRE-OCCUPIED content name — custodian repair) and retry.")

    def _maybe_push(self, book: Any, book_uuid: str, leaf_kuri: str, commit_kuri: str, changed: list,
                    tree_leaf_kuri: Any = None) -> None:
        """W2: pre-stage the commit-delta (new leaf + changed folders + commit + root) to receivers BEFORE
        anchoring, if a pusher is wired. **Advisory** — a shortfall *or* an error never fails the commit
        (replication is not a gate; the write is already durable locally + about to be anchored, and the
        follow/pin layer catches up). The outcome is recorded for the backup advisory. Bulk-outside-
        the-lock is a follow-on; today the delta is pushed under the lock."""
        if self.pusher is None:
            return
        try:
            kuris = ({leaf_kuri, tree_leaf_kuri, commit_kuri, book.root_kuri}
                     | {c["kuri"] for c in changed if c.get("kuri")})
            fragment = {k: book.store.get(k) for k in kuris if k}
            self.last_push_result = self.pusher(book_uuid, book.root_kuri, fragment, commit_kuri)
        except Exception as e:  # noqa: BLE001 — advisory: replication never blocks the commit
            self.last_push_result = ("error", str(e))

    def _queued_head(self, channel_id: int) -> Any:
        """The outbox row a NEW async enqueue chains its `previous_commit_kuri`/`seq` off — the latest
        OPEN row (pending/failed: the queued tail still AHEAD of the chain) — or None to chain off the
        on-chain head. Two statuses must NOT be chained off (a stress test caught both):

        - DIVERTED: off the thread entirely (its state rode a rescue branch; its op commit never
          posted) — chaining off it links the new commit into the diverted branch with a colliding seq,
          and its CAS can still pass (the recovery re-file left from_root live), landing the fork;
        - POSTED: already ON the chain — but the on-chain head may have ADVANCED PAST it (a sync commit
          interleaved between the drain and this enqueue), so chaining off the row instead of the LIVE
          head duplicates the interleaver's seq and skips its commit in the yObj audit trail.

        Only an OPEN row is still the local forward tail; everything else defers to
        `channel_commit_head` (which is the posted row itself when nothing interleaved — identical
        chaining — and the interleaver when something did — the fix)."""
        for row in reversed(self.outbox.all(channel_id)):
            if row.status in ("pending", "failed"):
                return row                     # the queued tail — the chain is still behind it
            if row.status == "posted":
                return None                    # on-chain already; the LIVE head is authoritative
            # diverted → off the thread; keep walking back
        return None

    def _next_seq(self, head_commit_kuri: Any, book: Any) -> int:
        """The next commit's GLOBAL sequence: one past the on-chain head commit's `seq`, so every actant
        continues the same per-channel counter regardless of who wrote last. The head commit yObj is read
        from the (shared) content store. Falls back to the book's local seq when the chain exposes no head
        — a simple fake, the first commit, or a store that hasn't synced the head yet."""
        if head_commit_kuri:
            import json
            try:
                doc = json.loads(bytes(book.store.get(head_commit_kuri)).decode("utf-8"))
                return int(doc.get("seq", -1)) + 1
            except Exception:  # noqa: BLE001 — head not in our store / not a commit yObj; use local
                pass
        return book.seq

    def _stable_commit_head(self, channel_id: int, store: Any, *, head: Any = None,
                            head_known: bool = False) -> Any:
        """The commit-thread head to chain a new commit's `previous_commit_kuri` off — the on-chain
        head with any leftover SPLIT INTERMEDIATES skipped. A `_split_commit_root` intermediate is a
        no-op-root attestation commit (`root_kuri == from_root_kuri` — the split holds the base while
        landing a slice) and each one ADVANCES the commit-thread head (the F1 premise; confirm live
        with the split-stage live load test). So a
        PARTIAL-split crash leaves an intermediate AS the head; a caller that then read the raw head
        would build its `previous_commit_kuri` (and thus its whole commit) off it, reshaping the
        commit the re-drive rebuilds AND every intermediate the split reseeds from it → orphaned
        commit yObjs accrue on every retry. Walking the raw head back past those
        intermediates to the last root-ADVANCING commit removes THAT source of drift, so the
        caller's commit — and the whole split — is byte-stable across a re-drive for the part this
        function controls.

        ⚠ IT IS NOT THE ONLY SOURCE, and this docstring used to claim the outcome flatly ("re-lands
        are idempotent no-ops (no orphans)"). A SIGNED commit is never byte-stable: sr25519 signing
        is randomized — measurably, five distinct signatures over identical bytes — so a rebuilt
        signed commit hashes differently however stable its body is, and this very method's caller
        passes a `signer`. So for every signed path the guarantee is the weaker and still worthwhile
        one: the commit's BODY does not drift, and the orphan is one commit blob per retry rather
        than a reshaped split. Do not build dedupe on a commit kuri being reproducible.

        Identical to `channel_commit_head` on any resting channel (a real head advances the root, so
        the walk stops immediately). Best-effort: an unreadable head yObj (a drained/remote row not in
        `store`) or a cycle stops the walk and returns the head reached — never worse than the raw
        head. `store` is the book's content store (the intermediates were `store.put` at split time).

        SCOPE — the SYNCHRONOUS anchor paths that both split AND rebuild their commit off the live
        head on each re-drive are pinned to this (`commit`, `anchor_book`, `anchor_book_delta`, and the
        `_vcs_anchor` SYNC lane — which now routes its oversized batch through `_chain_commit_root`'s split,
        so it is exposed to F1 exactly like the others). The remaining head readers are NOT exposed to F1's
        repeated-orphan-buildup and read the raw head deliberately: the async family
        (`_commit_async`/`commit_batch`/`_vcs_anchor`'s async lane) builds its commit ONCE at enqueue and the
        split runs at DRAIN off the IMMUTABLE outbox row (its `previous_commit_kuri` is already frozen —
        stable by construction); `drain_chain_writes` re-drives that same immutable row;
        checkpoint/reconcile/replicate reads don't build a to-be-split commit. At worst a single
        async/vcs commit filed immediately after an UNRECOVERED sync-split crash links its
        `previous_commit_kuri` to an orphaned intermediate (a one-time history-linkage oddity, no
        accumulation — the off-chain blob is reaped by orphan-gc).

        The walk now lives in `content.commit_root.stable_commit_head` (shared with the inventory
        anchor path); this delegates, passing this stack's chain client."""
        from content.commit_root import _READ_HEAD, stable_commit_head
        return stable_commit_head(self.mnembook, channel_id, store,
                                  head=head if head_known else _READ_HEAD,
                                  known=getattr(self, "_landed_commits", None))

    def _anchor_state(self, channel_id: int) -> dict:
        """`{"root", "policy", "head", "size"}` — everything an anchor reads from the chain, in the chain
        client's ONE storage read where it has one (`MnembookClient.channel_anchor_state`), else read
        individually (a relay or a test double without the method)."""
        reader = getattr(self.mnembook, "channel_anchor_state", None)
        if callable(reader):
            return dict(reader(channel_id))
        return {"root": self.mnembook.channel_custodian_metadata(channel_id),
                "policy": self._channel_commit_policy(channel_id),
                "head": self.mnembook.channel_commit_head(channel_id),
                "size": self.mnembook.channel_commit_size(channel_id)}

    def _remember_commit(self, commit_kuri: str, commit_yobj: dict) -> None:
        """Keep what this stack just landed, so the NEXT commit's `previous_commit_kuri` walk and `seq` read
        it from memory instead of fetching the yObj back from the store. Bounded: the last few only."""
        with _LANDED_LOCK:                        # lanes commit on worker threads
            memo = getattr(self, "_landed_commits", None)
            if memo is None:
                memo = self._landed_commits = {}
            memo[commit_kuri] = {k: commit_yobj.get(k) for k in
                                 ("seq", "root_kuri", "from_root_kuri", "previous_commit_kuri")}
            while len(memo) > 16:
                memo.pop(next(iter(memo)))

    def _commit_async(self, book_uuid: str, path: str, data: bytes, channel_id: int, *, key: bytes,
                      committed_at: str, mime_type: Any = None, source_medium: Any = None,
                      extra_arikuris: tuple = ()) -> tuple:
        """The lazy-chain WRITE: arrange the tree LOCALLY (store + projection) and ENQUEUE the chain
        anchoring; no lock, no chain. Chains off the OUTBOX head (the last enqueued commit), not the
        on-chain head — so consecutive async commits stack correctly while the chain is still behind."""
        from content.cascade import normalize_path
        from content.commit import build_commit
        from content.tree import canonical_json
        from index.outbox import ChainWrite

        book = self._book(book_uuid, channel_id)
        queued = self._queued_head(channel_id)   # the last ENQUEUED commit for this channel (the local head)
        prev_root = book.root_kuri or ""
        prev_folders = book.folder_kuris
        prev_total = book.total_size
        change = "modified" if book.has_path(path) else "added"
        if queued is not None:                    # continue the queued chain (chain head is behind)
            prev_commit, seq = queued.commit_kuri, queued.seq + 1
        else:                                     # outbox empty → fall back to the on-chain head
            head = self.mnembook.channel_commit_head(channel_id)
            prev_commit, seq = head or book.last_commit_kuri, self._next_seq(head, book)
        import mimetypes
        mime = mime_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        leaf_kuri = book.ingest(path, data, key=key, signer=None, mime_type=mime,
                                source_medium=source_medium, file_arikuri=False)  # rich yObj; local only — no chain
        new_total = book.total_size
        changed = [{"path": p, "kuri": k, "previous_kuri": prev_folders.get(p)}
                   for p, k in book.folder_kuris.items() if prev_folders.get(p) != k]
        documents = [{"path": normalize_path(path), "kuri": leaf_kuri, "change": change}]
        commit_yobj = build_commit(seq=seq, from_root=prev_root or None, to_root=book.root_kuri,
                                   previous_commit_kuri=prev_commit, documents=documents, changed=changed,
                                   size_bytes=new_total, size_delta_bytes=new_total - prev_total,
                                   committed_at=committed_at, book=book_uuid)
        commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))
        self.outbox.enqueue(ChainWrite(
            commit_kuri=commit_kuri, channel_id=channel_id, book_uuid=book_uuid, seq=seq,
            to_root_kuri=book.root_kuri, from_root_kuri=prev_root or None,
            arikuris=(leaf_kuri, *extra_arikuris, commit_kuri, book.root_kuri), commit_size=new_total))
        book.record_commit(commit_kuri, commit_yobj)            # advance the local head
        return leaf_kuri, book.root_kuri, commit_kuri

    def commit_batch(self, book_uuid: str, items: Any, channel_id: int, *, key: bytes,
                     committed_at: str, extra_arikuris: tuple = ()) -> tuple:
        """Async BATCH write — stage MANY files (ONE cascade) → ONE commit (documents = all N) → enqueue ONE
        outbox row whose `arikuris` = every content kuri + the commit + the root; drained later. The root
        moves ONCE for the whole batch (not per file) — the scale fix for large ingests. `items`: iterable
        of `{path, data, mime_type, native_path?, source_medium?}`. Requires an outbox. Returns
        `(root_kuri, content_kuris, commit_kuri)` — `content_kuris` is the exact arikuri manifest reconcile
        later checks against the chain."""
        from content.commit import build_commit
        from content.tree import canonical_json
        from index.outbox import ChainWrite
        if self.outbox is None:
            raise ValueError("commit_batch requires an outbox")

        book = self._book(book_uuid, channel_id)
        queued = self._queued_head(channel_id)         # local head (last enqueued), or fall back to chain head
        prev_root = book.root_kuri or ""
        prev_folders = book.folder_kuris
        prev_total = book.total_size
        if queued is not None:
            prev_commit, seq = queued.commit_kuri, queued.seq + 1
        else:
            head = self.mnembook.channel_commit_head(channel_id)
            prev_commit, seq = head or book.last_commit_kuri, self._next_seq(head, book)

        root_kuri, content_kuris, documents = book.ingest_many(
            list(items), key=key, signer=None, file_arikuri=False)   # ONE cascade; local only (chain via drain)
        new_total = book.total_size
        changed = [{"path": p, "kuri": k, "previous_kuri": prev_folders.get(p)}
                   for p, k in book.folder_kuris.items() if prev_folders.get(p) != k]
        commit_yobj = build_commit(seq=seq, from_root=prev_root or None, to_root=root_kuri,
                                   previous_commit_kuri=prev_commit, documents=documents, changed=changed,
                                   size_bytes=new_total, size_delta_bytes=new_total - prev_total,
                                   committed_at=committed_at, book=book_uuid)
        commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))
        self.outbox.enqueue(ChainWrite(
            commit_kuri=commit_kuri, channel_id=channel_id, book_uuid=book_uuid, seq=seq,
            to_root_kuri=root_kuri, from_root_kuri=prev_root or None,
            arikuris=tuple(content_kuris) + tuple(extra_arikuris) + (commit_kuri, root_kuri),
            commit_size=new_total))
        book.record_commit(commit_kuri, commit_yobj)
        return root_kuri, content_kuris, commit_kuri

    def drain_chain_writes(self, channel_id: int, *, signer: Any, rescue: Any = None) -> list[str]:
        """Drain the outbox to the chain for one channel, in `seq` order, HEAD-OF-LINE: file each commit's
        arikuris then the locked custodian-metadata CAS (from_root → to_root). Idempotent — a row already
        on-chain (current custodian == to_root) is marked posted without re-writing. Stops at the first
        failure (the CAS needs order; a stale from_root => the multi-writer rebase case, B#3b). Returns the
        commit_kuris posted this pass.

        `rescue` (kilai, the B#3b hook): the operator's OPT-IN context for converting a stranded segment
        into a rescue branch instead of halting — `{"key", "author", "committed_at"}` (+ optional
        `"branch"`, `"merge"`), forwarded to `rescue_stranded`. When a row's `from_root` is stale (another
        actant anchored first — the CAS can never pass), the whole stranded tail (this row + everything
        queued after it) is diverted onto a rescue branch anchored on the FRESH chain state, then merged
        home as an ordinary merge; the diverted rows are closed with the rescue branch named on them. The
        rescue anchors are themselves PRESENTED decisions (`vcs:rescue`, `vcs:merge`) — nothing auto-signs.
        With `rescue=None` (the default) a stale from_root halts the channel exactly as before."""
        posted: list[str] = []
        rows = self.outbox.pending(channel_id)     # ordered by seq
        for i, w in enumerate(rows):
            try:
                current = self.mnembook.channel_custodian_metadata(channel_id)
                if current == w.to_root_kuri:       # already anchored (e.g. a crash before mark_posted)
                    self.outbox.mark_posted(w.commit_kuri)
                    posted.append(w.commit_kuri)
                    continue
                if rescue is not None and current and current != (w.from_root_kuri or ""):
                    # B#3b: another actant anchored first. The segment's tip (the LAST queued row's
                    # to_root) carries the full local-ahead tree; rescue captures its head, re-anchors
                    # it as a branch on the fresh chain state, and merges home. Rows are diverted only
                    # AFTER the rescue anchored (a failed rescue leaves them open for the next pass).
                    # The diverted rows' op commits never posted, but their MANIFESTS stay live (the
                    # rescue commits reference that content) — so every non-removed documents[].kuri
                    # they promised rides the rescue anchor as extra_arikuris;
                    # nothing reachable from the new root is left unattested on-chain.
                    import json as _json
                    store = self.book_store(w.book_uuid)
                    carried: list = []
                    for row in rows[i:]:
                        try:
                            cdoc = _json.loads(bytes(store.get(row.commit_kuri)).decode("utf-8"))
                        except Exception:  # noqa: BLE001 — no local manifest: nothing to carry
                            continue
                        for d in cdoc.get("documents", []) or []:
                            k = d.get("kuri")
                            if k and d.get("change") != "removed" and k not in carried:
                                carried.append(k)
                    r = self.rescue_stranded(w.book_uuid, channel_id, signer=signer,
                                             local_root=rows[-1].to_root_kuri,
                                             carry_arikuris=tuple(carried), **rescue)
                    note = (f"diverted to {r['rescue_branch']} (stale from_root: chain at {current}, "
                            f"row expected {w.from_root_kuri or ''})")
                    for row in rows[i:]:
                        self.outbox.mark_diverted(row.commit_kuri, note)
                    posted += [k for k in (r["anchor"].commit_kuri,
                                           r["merge"].commit_kuri if r["merge"] else None) if k]
                    break
                # VERIFY-AFTER-WRITE: the row's blobs must be durable in the store of record before we
                # attest them — a dropped cloud put here would anchor a phantom (cross-node orphan).
                held = self.books.get(w.book_uuid)
                store = held.store if held is not None else self.book_store(w.book_uuid)
                self._verify_blobs_stored(store, w.arikuris, book_uuid=w.book_uuid, root=w.to_root_kuri)
                # A Detailed channel attests the changed FOLDER list-yObjs too, but the outbox manifest
                # (`w.arikuris`) records only leaves+commit+root — so resolve the folders from the commit
                # yObj (durable in `store`, it's in `w.arikuris`) at drain time. The tier gate lives in
                # `_chain_commit_root` (folder_kuris ride only on Detailed), so this is a no-op elsewhere.
                folder_kuris: list = []
                if self._channel_commit_policy(channel_id)["granularity"] == "Detailed":
                    try:
                        import json as _json
                        cj = _json.loads(bytes(store.get(w.commit_kuri)).decode("utf-8"))
                        folder_kuris = [c["kuri"] for c in cj.get("changed", []) if c.get("kuri")]
                    except Exception:  # noqa: BLE001 — a missing/unparseable commit yObj is caught by
                        folder_kuris = []   # verify-before-CAS; fall back to the leaf-only batch
                # The policy-aware commit tail (thin single-call / v5 batch / split / legacy locked) —
                # the row's arikuris (leaves + commit + root, recorded at enqueue time) ride as the leaf
                # set; overlap with the commit's own kuris is an idempotent no-op everywhere.
                # folder_kuris rides Detailed; book_uuid/store let an oversized device-drain row split.
                receipt = self._chain_commit_root(
                    channel_id, from_root=w.from_root_kuri, to_root=w.to_root_kuri,
                    commit_kuri=w.commit_kuri, commit_size=w.commit_size, signer=signer,
                    leaf_kuris=[k for k in w.arikuris
                                if k not in (w.commit_kuri, w.to_root_kuri)],
                    folder_kuris=folder_kuris, book_uuid=w.book_uuid, store=store)
                block = None
                try:  # best-effort: record the inclusion block when the client exposes it
                    block = self.mnembook._receipt_block_number(receipt)
                except Exception:  # noqa: BLE001
                    pass
                self.outbox.mark_posted(w.commit_kuri, block_number=block)
                posted.append(w.commit_kuri)
            except Exception as exc:  # noqa: BLE001 — record + stop the channel (order matters for the CAS)
                self.outbox.mark_failed(w.commit_kuri, str(exc))
                break
        return posted

    # ---- checkpoint anchoring ----------------------------------------
    # Decouples "commit into the book" from "anchor to the chain": on a channel whose /policy/commit
    # opens a window (every_n_commits > 1 / every_seconds), `commit()` routes to the pipeline below —
    # each write produces a committer-SIGNED commit chained via previous_commit_kuri, advances the
    # pending-head record (the local CAS point), and anchors only when a trigger fires. The chain
    # stays the sole source of truth (anchored = final); the book carries what is pending (signed,
    # revocable claims); the index serves the pending tail via the two-head model.

    def _stamp_pending_head(self, record: Any, *, signer: Any, expected_pending: Any) -> Any:
        """Sign + CAS-advance the pending-head record (`index.pending_head`) — the committer's
        self-serialization. A lost CAS means a SECOND pipeline advanced this channel's head;
        extending the stale head would fork the pending chain, exactly what the record exists to
        prevent, so it raises instead."""
        from dataclasses import replace

        from content.checkpoint import sign_pending_head
        addr, sig = sign_pending_head(record, signer)
        signed = replace(record, signer=addr, signature=sig)
        if not self.pending_heads.advance(signed, expected_pending=expected_pending):
            raise RuntimeError(
                f"pending-head CAS lost on channel {record.channel_id}: another commit pipeline "
                f"advanced the head (one commit pipeline per book — the committer's "
                f"self-serialization). Re-read the record and rebase, or stop the other pipeline.")
        return signed

    def _commit_checkpointed(self, book_uuid: str, path: str, data: bytes, channel_id: int, *,
                             key: bytes, signer: Any, committed_at: str, book: Any,
                             chain_policy: dict, book_policy: dict, mime_type: Any = None,
                             source_medium: Any = None, extra_arikuris: tuple = (),
                             summary: Any = None) -> tuple:
        """The committer's WRITE inside a checkpoint window: arrange the tree + build a SIGNED
        commit chained off the pending head — NO chain call — then advance the pending-head record
        (CAS) and anchor only when a trigger fires (`content.checkpoint.checkpoint_due`, plus the
        >MaxArikurisPerCommit leaf-union guard here — checkpoint EARLY, never outgrow one batch).

        Guards, in order: the composition rule (a window needs an on-chain committer); this signer
        IS that committer (a non-committer takes the PR route — the chain would reject the eventual
        anchor anyway); the signer can actually sign (recovery verifies every pending commit's
        signature, so an unsigned pending chain is unrecoverable by construction). Riders
        (`extra_arikuris`) are refused: nothing records them per-window, so they'd silently vanish
        from the flush — a rider needs per-update anchoring.

        Verify-after-write runs on EVERY pending commit (the master gate included): the window is
        precisely what the chain cannot attest yet, so per-commit durability is MORE load-bearing
        here, not less. Lane 1: the serving head advances on the index as part of the write."""
        import time as _time

        from content.cascade import normalize_path
        from content.checkpoint import checkpoint_due
        from content.commit import build_commit
        from content.commit_policy import assemble_batch_kuris, policy_stamp, validate_composition
        from content.tree import canonical_json
        from index.pending_head import PendingHead
        from mnembook.client import MAX_ARIKURIS_PER_COMMIT

        validate_composition(book_policy, chain_policy)
        committer = chain_policy.get("authorized_committer")
        signer_address = getattr(signer, "ss58_address", signer)
        if signer_address != committer:
            raise RuntimeError(
                f"channel {channel_id} runs a checkpoint window and its authorized committer is "
                f"{committer} — this signer ({signer_address}) is not it. Push via a kilai fork + "
                f"pull_request in the request book, or have the custodian reassign (call 35).")
        if not callable(getattr(signer, "sign", None)):
            raise ValueError("checkpointed commits must be signed (recovery verifies committer "
                             "signatures over the pending chain) — pass a signing keypair")
        if extra_arikuris:
            raise ValueError("extra_arikuris (riders) are not supported inside a checkpoint "
                             "window — nothing carries them to the flush anchor; use per-update "
                             "anchoring for rider-bearing writes")
        granularity = chain_policy["granularity"]

        now = _time.time()
        rec = self.pending_heads.get(channel_id)
        if rec is None:                                # first pending write: base off the CHAIN
            anchored_root = self.mnembook.channel_custodian_metadata(channel_id) or ""
            head = self.mnembook.channel_commit_head(channel_id)
            if anchored_root and anchored_root != book.root_kuri:
                book.load(anchored_root)
            # the window BASE: the chain's commit head, or the local head when the chain exposes
            # none (a fake / a pre-commit-thread chain) — the flush walks the pending chain back
            # exactly to this commit, so it must name the last ANCHORED one, never None-with-history
            anchored_commit = head or book.last_commit_kuri
            prev_commit = anchored_commit
            seq = self._next_seq(head, book)
        else:                                          # extend the pending tail, never the chain root
            if rec.book_uuid != book_uuid:
                raise ValueError(f"channel {channel_id}'s pending head belongs to book "
                                 f"{rec.book_uuid!r}, not {book_uuid!r}")
            if rec.pending_root_kuri != book.root_kuri:
                book.load(rec.pending_root_kuri)
            anchored_root, anchored_commit = rec.anchored_root_kuri or "", rec.anchored_commit_kuri
            prev_commit, seq = rec.pending_commit_kuri, rec.pending_seq + 1

        prev_root = book.root_kuri or ""
        prev_folders = book.folder_kuris
        prev_total = book.total_size
        change = "modified" if book.has_path(path) else "added"
        import mimetypes
        mime = mime_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        leaf_kuri = book.ingest(path, data, key=key, signer=signer, mime_type=mime,
                                source_medium=source_medium, file_arikuri=False)  # no chain here
        tree_leaf_kuri = book.resolve(path)
        new_total = book.total_size
        size_delta = new_total - prev_total
        changed = [{"path": p, "kuri": k, "previous_kuri": prev_folders.get(p)}
                   for p, k in book.folder_kuris.items() if prev_folders.get(p) != k]
        documents = [{"path": normalize_path(path), "kuri": leaf_kuri, "change": change}]
        commit_yobj = build_commit(seq=seq, from_root=prev_root or None, to_root=book.root_kuri,
                                   previous_commit_kuri=prev_commit, documents=documents,
                                   changed=changed, size_bytes=new_total,
                                   size_delta_bytes=size_delta, committed_at=committed_at,
                                   book=book_uuid, signer=signer, summary=summary,
                                   # YIP-0020 stamp (a windowed commit is exactly where checkpoint_n>1
                                   # + single_committer matter most) — coheres with the other surfaces.
                                   policy=policy_stamp(chain_policy, book_policy))
        commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))
        self._maybe_push(book, book_uuid, leaf_kuri, commit_kuri, changed, tree_leaf_kuri)
        self._verify_blobs_stored(book.store, (leaf_kuri, tree_leaf_kuri, commit_kuri,
                                               book.root_kuri),
                                  book_uuid=book_uuid, root=book.root_kuri)

        batch = (assemble_batch_kuris(channel_granularity=granularity, policy=book_policy,
                                      documents=documents, changed=changed)
                 if granularity != "Minimal" else [])
        # the >MaxArikurisPerCommit trigger: the estimate is ADDITIVE (an upper bound — fires
        # early, never late). Flush the window SO FAR; this commit then opens the next window.
        if rec is not None and rec.window_commits > 0 and \
                rec.window_leaf_estimate + len(batch) > MAX_ARIKURIS_PER_COMMIT:
            self.checkpoint_flush(book_uuid, channel_id, signer=signer, key=key,
                                  reason="leaf_union")
            rec = self.pending_heads.get(channel_id)   # restamped by the flush (window reset)
            anchored_root = rec.anchored_root_kuri or ""
            anchored_commit = rec.anchored_commit_kuri

        rec_new = PendingHead(
            book_uuid=book_uuid, channel_id=int(channel_id),
            pending_commit_kuri=commit_kuri, pending_root_kuri=book.root_kuri, pending_seq=seq,
            anchored_commit_kuri=anchored_commit, anchored_root_kuri=anchored_root or None,
            submitted_commit_kuri=rec.submitted_commit_kuri if rec else None,
            submitted_root_kuri=rec.submitted_root_kuri if rec else None,
            window_commits=(rec.window_commits if rec else 0) + 1,
            window_bytes=(rec.window_bytes if rec else 0) + abs(size_delta),
            window_leaf_estimate=(rec.window_leaf_estimate if rec else 0) + len(batch),
            window_opened_at=(rec.window_opened_at if rec is not None and rec.window_commits
                              else now) or now)
        self._stamp_pending_head(rec_new, signer=signer,
                                 expected_pending=rec.pending_commit_kuri if rec else None)
        book.record_commit(commit_kuri, commit_yobj)
        if hasattr(self.repository, "record_serving_head"):    # lane 1: serve the pending tail
            self.repository.record_serving_head(book_uuid, commit_kuri=commit_kuri,
                                                root_kuri=book.root_kuri, at=now)
        due = checkpoint_due(book_policy.get("checkpoint"),
                             window_commits=rec_new.window_commits,
                             window_bytes=rec_new.window_bytes,
                             window_opened_at=rec_new.window_opened_at, now=now)
        if due:
            self.checkpoint_flush(book_uuid, channel_id, signer=signer, key=key, reason=due)
        return leaf_kuri, book.root_kuri, commit_kuri

    def checkpoint_flush(self, book_uuid: str, channel_id: int, *, signer: Any, key: bytes,
                         reason: str = "explicit") -> "AnchorResult":
        """Anchor the open checkpoint window in ONE `_chain_commit_root` call: `from_root` = the
        last anchored root, `to_root`/`commit_kuri` = the pending head, `leaf_kuris` = the union
        across the window (per granularity — `content.checkpoint.window_batch_kuris`). Intermediate
        commits stay reachable via `previous_commit_kuri`; chain writes drop to O(1/N). `reason`
        names the trigger for the caller's logging (`every_n_commits` / `every_seconds` /
        `max_unanchored_bytes` / `leaf_union` / `policy-edit` / `explicit`).

        Idempotent at every crash point (content-addressed): the chain already at the pending root
        (crash after the anchor, before the record stamp) just stamps + confirms; an anchor
        submitted-but-unfinalized re-confirms and re-drives ONLY if a reorg dropped it. The
        anchored base advances on GRANDPA FINALITY, never inclusion (`confirm_checkpoint_finality`)
        — an included-but-reorged anchor can't survive a window as a stale base. A chain root
        matching NEITHER the pending head nor the anchored base means some other anchor path moved
        a windowed channel — refuse and point at `recover_checkpoint` (never guess a CAS base)."""
        import time as _time
        from dataclasses import replace

        from content.checkpoint import walk_pending_tail, window_batch_kuris
        from content.commit_policy import read_commit_policy
        from index.pending_head import with_window_reset

        if self.pending_heads is None:
            raise ValueError("checkpoint_flush needs a pending-head store (Stack.pending_heads)")
        rec = self.pending_heads.get(channel_id)
        if rec is None:
            return AnchorResult(landed=True)           # no window open — nothing pending
        now = _time.time()
        if rec.submitted_commit_kuri and rec.submitted_commit_kuri == rec.pending_commit_kuri:
            out = self.confirm_checkpoint_finality(book_uuid, channel_id, signer=signer)
            if out.get("finalized") or \
                    self.mnembook.channel_custodian_metadata(channel_id) == rec.pending_root_kuri:
                return AnchorResult(landed=True, commit_kuri=rec.pending_commit_kuri,
                                    root_kuri=rec.pending_root_kuri)
            # included-then-REORGED: the anchor vanished — fall through and re-drive it (the
            # content-addressed kuris make the re-anchor idempotent; the CAS base is still good)
        current = self.mnembook.channel_custodian_metadata(channel_id)
        if current == rec.pending_root_kuri:           # crash between the anchor and the stamp
            stamped = replace(with_window_reset(rec, opened_at=now),
                              submitted_commit_kuri=rec.pending_commit_kuri,
                              submitted_root_kuri=rec.pending_root_kuri)
            self._stamp_pending_head(stamped, signer=signer,
                                     expected_pending=rec.pending_commit_kuri)
            self.confirm_checkpoint_finality(book_uuid, channel_id, signer=signer)
            return AnchorResult(landed=True, commit_kuri=rec.pending_commit_kuri,
                                root_kuri=rec.pending_root_kuri)
        if rec.pending_commit_kuri == rec.anchored_commit_kuri:
            return AnchorResult(landed=True, commit_kuri=rec.pending_commit_kuri,
                                root_kuri=rec.pending_root_kuri)   # window empty
        if current and current != (rec.anchored_root_kuri or ""):
            raise RuntimeError(
                f"checkpoint_flush: channel {channel_id}'s chain root {current} matches neither "
                f"the pending head nor the anchored base {rec.anchored_root_kuri!r} — another "
                f"anchor path advanced a windowed channel; run recover_checkpoint first.")

        book = self._book(book_uuid, channel_id)
        granularity = self._channel_commit_policy(channel_id)["granularity"]
        tail = walk_pending_tail(book.store, head_kuri=rec.pending_commit_kuri,
                                 base_commit_kuri=rec.anchored_commit_kuri)
        union = (window_batch_kuris(tail, channel_granularity=granularity,
                                    policy=read_commit_policy(book, key=key))
                 if granularity != "Minimal" else [])
        head_commit = tail[-1][1]
        self._verify_blobs_stored(book.store,
                                  [*union, rec.pending_commit_kuri, rec.pending_root_kuri],
                                  book_uuid=book_uuid, root=rec.pending_root_kuri)
        self._chain_commit_root(
            channel_id, from_root=rec.anchored_root_kuri or "", to_root=rec.pending_root_kuri,
            commit_kuri=rec.pending_commit_kuri,
            commit_size=int(head_commit.get("size_bytes") or book.total_size), signer=signer,
            leaf_kuris=union)
        # landed — but `book_uuid` is deliberately NOT passed to `_chain_commit_root` above (it enables the
        # split path), so its own `_note_anchored` hook does not fire for a checkpoint flush: do it here
        self._note_anchored(book_uuid, rec.pending_root_kuri, rec.pending_commit_kuri,
                            observe=(rec.anchored_root_kuri or None) != rec.pending_root_kuri)
        stamped = replace(with_window_reset(rec, opened_at=now),
                          submitted_commit_kuri=rec.pending_commit_kuri,
                          submitted_root_kuri=rec.pending_root_kuri)
        self._stamp_pending_head(stamped, signer=signer, expected_pending=rec.pending_commit_kuri)
        self.confirm_checkpoint_finality(book_uuid, channel_id, signer=signer)
        return AnchorResult(landed=True, commit_kuri=rec.pending_commit_kuri,
                            root_kuri=rec.pending_root_kuri)

    def confirm_checkpoint_finality(self, book_uuid: str, channel_id: int, *, signer: Any) -> dict:
        """Advance the local anchored base to a submitted anchor iff the chain shows it AT GRANDPA
        FINALITY (`channel_state_finalized` — reads pinned to the finalized block). Included-but-
        unfinalized → `finalized: False`, the record keeps `submitted_*`, and the caller re-confirms
        later (or the next flush re-drives a reorged-out anchor). On a client with NO finality
        surface (unit fakes, a pre-`.[live]` wiring) the best-head read stands in — inclusion is
        then the only truth available (`grandpa: False` in the result says so). Also flips the
        index's anchored head (lane 1's local view; the master's watcher flips its own via
        reconcile)."""
        import time as _time
        from dataclasses import replace

        rec = self.pending_heads.get(channel_id) if self.pending_heads is not None else None
        if rec is None or not rec.submitted_commit_kuri:
            return {"finalized": False, "reason": "nothing submitted"}
        reader = getattr(self.mnembook, "channel_state_finalized", None)
        state = reader(channel_id) if reader is not None else {
            "root": self.mnembook.channel_custodian_metadata(channel_id),
            "commit_kuri": self.mnembook.channel_commit_head(channel_id),
            "block_number": None, "finalized": False}
        if state.get("root") != rec.submitted_root_kuri:
            return {"finalized": False, "reason": "anchor not finalized yet",
                    "finalized_root": state.get("root")}
        stamped = replace(rec, anchored_commit_kuri=rec.submitted_commit_kuri,
                          anchored_root_kuri=rec.submitted_root_kuri,
                          submitted_commit_kuri=None, submitted_root_kuri=None)
        self._stamp_pending_head(stamped, signer=signer,
                                 expected_pending=rec.pending_commit_kuri)
        if hasattr(self.repository, "record_anchored_head"):
            self.repository.record_anchored_head(
                book_uuid, commit_kuri=stamped.anchored_commit_kuri,
                root_kuri=stamped.anchored_root_kuri,
                block_number=state.get("block_number"), at=_time.time())
        return {"finalized": True, "block_number": state.get("block_number"),
                "grandpa": bool(state.get("finalized"))}

    def recover_checkpoint(self, book_uuid: str, channel_id: int, *, key: bytes,
                           signer: Any = None, verify: Any = None) -> dict:
        """Crash recovery for a checkpoint window: the CHAIN gives the trusted base (root + commit
        head re-read at finality — never local state, the `client.py` discipline), the STORE gives
        the tail — walked forward from the anchored base to the pending-head record with every
        commit's COMMITTER SIGNATURE verified (`verify(address, msg, sig_hex)` — the index
        runtime's sr25519 verifier; None skips signature checks, structural recovery only, and is
        NOT for production). The record's own signature is verified first; a record or tail that
        doesn't check raises `PendingChainBroken` — never serve an unverifiable tail.

        With a `signer` (the committer, recovering its own pipeline) the record is restamped —
        anchored base from the chain, window counters recomputed off the walked tail — and the
        index's heads are refreshed; without one the walk is a read-only report. Returns
        `{"resumed", "pending", "anchored_root", "grandpa"}`."""
        import time as _time
        from dataclasses import replace

        from content.checkpoint import (PendingChainBroken, verify_pending_head,
                                        verify_pending_tail, walk_pending_tail,
                                        window_batch_kuris)
        from content.commit_policy import read_commit_policy

        if self.pending_heads is None:
            raise ValueError("recover_checkpoint needs a pending-head store")
        chain_policy = self._channel_commit_policy(channel_id)
        committer = chain_policy.get("authorized_committer")
        reader = getattr(self.mnembook, "channel_state_finalized", None)
        state = reader(channel_id) if reader is not None else {
            "root": self.mnembook.channel_custodian_metadata(channel_id),
            "commit_kuri": self.mnembook.channel_commit_head(channel_id),
            "block_number": None, "finalized": False}
        base_root, base_commit = state.get("root"), state.get("commit_kuri")
        book = self._book(book_uuid, channel_id)
        rec = self.pending_heads.get(channel_id)
        if rec is None:                                # no local window — the chain is the whole truth
            if base_root and book.root_kuri != base_root:
                book.load(base_root)
            return {"resumed": False, "pending": 0, "anchored_root": base_root,
                    "grandpa": bool(state.get("finalized"))}
        if verify is not None and verify_pending_head(rec, verify) is not True:
            raise PendingChainBroken(
                f"pending-head record for channel {channel_id} fails signature verification — "
                f"refusing to recover from a record the committer never attested")
        if committer and rec.signer != committer:
            raise PendingChainBroken(
                f"pending-head record signed by {rec.signer!r}, not the authorized committer "
                f"{committer!r}")
        if rec.pending_root_kuri == base_root:
            tail: list = []                            # everything anchored — the window is closed
        else:
            tail = walk_pending_tail(book.store, head_kuri=rec.pending_commit_kuri,
                                     base_commit_kuri=base_commit)
            verify_pending_tail(tail, committer=committer, verify=verify)
        if book.root_kuri != rec.pending_root_kuri:
            book.load(rec.pending_root_kuri)           # serve the verified tail, not the bare anchor
        book.record_commit(rec.pending_commit_kuri)
        if signer is not None:
            now = _time.time()
            granularity = chain_policy["granularity"]
            estimate = (len(window_batch_kuris(tail, channel_granularity=granularity,
                                               policy=read_commit_policy(book, key=key)))
                        if tail and granularity != "Minimal" else 0)
            stamped = replace(
                rec, anchored_commit_kuri=base_commit, anchored_root_kuri=base_root,
                submitted_commit_kuri=None, submitted_root_kuri=None,
                window_commits=len(tail),
                window_bytes=sum(abs(int(c.get("size_delta_bytes") or 0)) for _k, c in tail),
                window_leaf_estimate=estimate, window_opened_at=now)
            self._stamp_pending_head(stamped, signer=signer,
                                     expected_pending=rec.pending_commit_kuri)
            if hasattr(self.repository, "record_serving_head"):
                self.repository.record_serving_head(book_uuid,
                                                    commit_kuri=rec.pending_commit_kuri,
                                                    root_kuri=rec.pending_root_kuri, at=now)
            if base_commit and hasattr(self.repository, "record_anchored_head"):
                self.repository.record_anchored_head(book_uuid, commit_kuri=base_commit,
                                                     root_kuri=base_root or "",
                                                     block_number=state.get("block_number"),
                                                     at=now)
        return {"resumed": True, "pending": len(tail), "anchored_root": base_root,
                "pending_head": rec.pending_commit_kuri,
                "grandpa": bool(state.get("finalized"))}

    def anchor_book(self, book_uuid: str, channel_id: int, *, signer: Any, committed_at: str,
                    documents: Any = (), from_root: Any = None,
                    allow_reset: bool = False, actions_count: Any = None,
                    summary: Any = None, leaf_kuris: Any = (), audit: Any = None,
                    progress: Any = None) -> "AnchorResult":
        """ANCHOR the book's CURRENT in-memory root on-chain — the sync-drain twin of `PrincipalBook.anchor`
        for an arbitrary `TreeBook` the stack already holds (the generic ingest drain: a FILER files leaf
        arikuris synchronously via `book.file`/`ingest_many`, advancing the local root, but never sets
        custodian_metadata; THIS is the once-per-batch commit+anchor that makes the filed batch reachable
        from the live chain root). Reuses the exact CAS discipline the whole codebase shares — the same
        `PrincipalBook.anchor`/`drain_chain_writes` shape. On an adhoc channel (the default): under the
        commit-thread lock — build the commit yObj (the folder deltas since the anchored base), file
        commit+root as arikuris, VERIFY-BEFORE-CAS, then `update_custodian_metadata(from→to,
        release_lock)`; the lock is released on ANY failure so a failed anchor never orphans it. On a
        COMMIT+ROOT-ONLY channel (`adhoc_arikuri_allowed=False`, metarium v5): the commit is that ONE
        `update_custodian_metadata` — no lock, no standalone arikuris; the pallet writes commit+root
        itself, atomically with the CAS, so verify-before-CAS lives inside the dispatch.

        Anchors the root the drain ALREADY produced (does NOT re-`_book`-freshen — the drain rebased to the
        live chain root and filed onto it deliberately; re-loading here would discard that in-flight tree).
        `from_root` is the CAS base: the LIVE chain root read HERE at anchor time (`from_root=None` reads it;
        pass one only to assert a caller-observed base). `documents` are this pass's leaf deltas for the
        commit changelog (`[{path, kuri, change}]`); `changed` folders are computed from `book.folder_kuris`
        vs the anchored base, mirroring `PrincipalBook.anchor`/`commit_batch`.

        Idempotent + concurrency-safe, like `drain_chain_writes`:
        - already anchored at this root (`current == book.root_kuri`) → a NO-OP (`landed=True`, no CAS);
        - nothing filed yet (`root_kuri is None`) → a no-op (`landed=True`);
        - a STALE base (another writer anchored first: `current != from_root`) → HALT this channel — do NOT
          clobber; returns `landed=False, halted=True` (the caller settles the batch retryable, not done).
        The chain's own CAS is the final wall: even if the pre-check races, `update_custodian_metadata` fails
        `ChannelCustodianMetadataMismatch` → caught → lock released → `landed=False`.

        CONSTRUCTIVE-TRANSITION GATE: the CAS guards only against a MOVED base, not against a `to_root`
        that fails to build ON the base. A `to_root` that silently drops content the base held is a
        book RESET (like formatting a disk); it is REFUSED (`NonConstructiveTransition`) unless
        `allow_reset=True` — the double-confirm, reachable only via a custodian-authorized reset in the
        request book. Constructive deltas (adds, DECLARED removals in `documents`, merges) pass."""
        from content.commit import build_commit
        from content.tree import canonical_json

        book = self.books.get(book_uuid)
        if book is None or book.channel_id != channel_id:
            # anchor only a book this stack already holds + filed onto (the drain's book) — never freshen here.
            raise ValueError(f"anchor_book: book {book_uuid!r} not loaded on channel {channel_id} "
                             f"(the drain files onto the book first, then anchors it)")
        to_root = book.root_kuri
        if to_root is None:
            return AnchorResult(landed=True, commit_kuri=None, root_kuri=None)  # nothing filed → nothing to anchor
        current = self.mnembook.channel_custodian_metadata(channel_id)
        base = current or "" if from_root is None else (from_root or "")
        if current == to_root:
            return AnchorResult(landed=True, commit_kuri=None, root_kuri=to_root)  # already anchored (idempotent)
        if current and current != base:
            # another writer advanced the chain past our base — the CAS can never pass. HALT (don't clobber),
            # exactly like drain_chain_writes' stale-from_root stop; the caller keeps the batch retryable.
            return AnchorResult(landed=False, halted=True, root_kuri=to_root, chain_root=current, base=base)

        # CONSTRUCTIVE-TRANSITION GATE (see the docstring): a `to_root` that silently drops content the
        # base held is a RESET. The CAS (from==current) would accept it. Refuse a silent drop unless the
        # caller is an authorized reset. diff_trees is Merkle-pruned → O(delta) for a real delta; a reset
        # is the only case that walks the whole base (and it is refused).
        if base and not allow_reset:
            from content.treediff import diff_trees
            declared = {d.get("path") for d in documents if d.get("change") == "removed"}
            dropped = [c.path for c in diff_trees(book.store, base, to_root)
                       if c.change == "removed" and c.path not in declared]
            if dropped:
                raise NonConstructiveTransition(
                    f"refusing a non-constructive custodian-metadata transition on channel {channel_id}: "
                    f"{len(dropped)} path(s) held at the base root would be SILENTLY dropped "
                    f"(e.g. {dropped[0]!r}) — this CLEARS book content (like formatting a disk). Build ON "
                    f"the current root (rebase + re-file so any removal is explicit), or authorize a reset "
                    f"(allow_reset=True — custodian-gated via the request book).")

        prev_folders = book.anchored_folders if book.anchored_folders else None
        if prev_folders is None:
            prev_folders = self._anchored_folders_for(book, base)
        head = self._stable_commit_head(channel_id, book.store)   # skip leftover split intermediates
        prev_commit = head or book.last_commit_kuri
        prev_total = self.mnembook.channel_commit_size(channel_id)
        seq = self._next_seq(head, book)
        changed = [{"path": p, "kuri": k, "previous_kuri": prev_folders.get(p)}
                   for p, k in book.folder_kuris.items() if prev_folders.get(p) != k]
        # POLICY STAMP (yType 2.3.0 / YIP-0020): chain policy only — this path holds no book key,
        # so the /policy/commit residue is unreadable here; `checkpoint_n` defaults to 1, which is
        # exactly what this path does (one anchor per call). A windowed committer
        # will stamp its own cadence.
        from content.commit_policy import policy_stamp
        commit_yobj = build_commit(seq=seq, from_root=base or None, to_root=to_root,
                                   previous_commit_kuri=prev_commit, documents=list(documents),
                                   changed=changed, size_bytes=book.total_size,
                                   size_delta_bytes=book.total_size - prev_total,
                                   committed_at=committed_at, book=book_uuid,
                                   actions_count=actions_count, signer=signer, summary=summary,
                                   policy=policy_stamp(self._channel_commit_policy(channel_id)),
                                   audit=audit)
        _progress(progress, "writing", {"objects": 1})
        commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))
        # VERIFY-AFTER-WRITE: commit + root blobs must be durable before this anchor attests them.
        # (BOTH commit paths below — the chain attests only what the store durably holds.)
        _progress(progress, "verifying")
        self._verify_blobs_stored(book.store, (commit_kuri, to_root), book_uuid=book_uuid, root=to_root)

        # The policy-aware commit tail (thin single-call / batch / legacy locked): see
        # `_chain_commit_root`. `leaf_kuris` ride the batch when the caller (anchor_actions*) is
        # shipping the log's content kuris inside the commit extrinsic; the changed folder
        # list-yObjs ride too on a Detailed channel (the tail includes them by granularity).
        _progress(progress, "submitted")
        receipt = self._chain_commit_root(
            channel_id, from_root=base, to_root=to_root, commit_kuri=commit_kuri,
            commit_size=book.total_size, signer=signer, leaf_kuris=leaf_kuris,
            folder_kuris=[c["kuri"] for c in changed if c.get("kuri")],
            book_uuid=book_uuid, store=book.store)
        _progress(progress, "landed", {"block": _block_of(receipt)})
        book.record_commit(commit_kuri, commit_yobj)
        book.mark_anchored()   # the new changed-diff base for a later anchor (a real TreeBook attribute)
        return AnchorResult(landed=True, commit_kuri=commit_kuri, root_kuri=to_root)

    def anchor_with_rebase(self, book_uuid: str, channel_id: int, *, signer: Any, committed_at: str,
                           documents: Any = (), refile: Any = None,
                           max_attempts: int = ANCHOR_MAX_ATTEMPTS, actions_count: Any = None,
                           summary: Any = None, leaf_kuris: Any = (), audit: Any = None,
                           progress: Any = None) -> "AnchorResult":
        """ANCHOR with the stale-base race CLOSED: each attempt rebases the book to the LIVE chain root,
        re-applies the local delta (`refile`), and anchors with the CAS base PINNED to that rebased root
        — then retries (bounded) when another writer lands first (HALT).

        The rule this makes reusable (the fix for an anchor clobbering a root it never saw): the CAS base must
        be the root
        the tree was REBASED TO, never one read at anchor time. `anchor_book(from_root=None)` reads
        `current` at anchor time and uses it as its own base — it can never HALT, so any caller whose
        rebase→file→anchor window a concurrent writer slips into silently CLOBBERS that writer's root.
        Here the window is closed: `from_root` is the root read BEFORE `refile()`, so an interloper makes
        the CAS fail → HALT → we reload their root, re-apply our delta ON TOP, and try again — both
        writes survive.

        `refile()` (REQUIRED) re-applies the caller's local delta onto the freshly-rebased tree — the same
        closure discipline as `_vcs_anchor`'s operation. It must be idempotent-by-content (same bytes at
        the same paths → the same cascade). It may RETURN a `documents` list (the commit changelog for
        this write, letting per-attempt state like added-vs-modified be computed after the rebase);
        returning None falls back to the `documents` argument (a tuple, or a zero-arg callable evaluated
        per attempt). Callers that CANNOT re-apply their delta (a spool drain that consumed its tickets)
        must not use this helper — they pin `from_root` themselves at rebase time and call `anchor_book`,
        settling retryable on HALT.

        Transient CONTENTION is absorbed too: a lock bounce (`AlreadyLocked`) or a CAS lost at the wall
        (`Mismatch` — the pre-check raced) counts as one attempt and retries with a fresh rebase, after
        a pure scheduler yield (`time.sleep(0)` — so a spinning loser never starves the lock-holder of
        interpreter time). Any other chain error propagates. Returns the first LANDED result, or a
        HALTED one after `max_attempts` — the caller surfaces that retryable (or converts it to a
        pull-request) — never force-flips. Do not use on a channel with UNPOSTED outbox rows (the sync
        anchor would leapfrog the queue; that path belongs to `drain_chain_writes` + its rescue hook)."""
        import time as _time

        from mnembook.client import ChainError

        if refile is None:
            raise ValueError("anchor_with_rebase needs a refile closure — without one the caller must "
                             "pin from_root at rebase time and call anchor_book directly")
        book = self.books.get(book_uuid)
        if book is None or book.channel_id != channel_id:
            raise ValueError(f"anchor_with_rebase: book {book_uuid!r} not loaded on channel {channel_id}")
        res = None
        for _attempt in range(max_attempts):
            live = self.mnembook.channel_custodian_metadata(channel_id)
            if _attempt:
                _progress(progress, "read_chain", {"attempt": _attempt + 1})  # the first is the caller's
            if live and live != book.root_kuri:
                book.load(live)                    # rebase: the tree now extends the LIVE chain root
            docs = refile()                        # re-apply the local delta onto the fresh tree
            if docs is None:
                docs = documents() if callable(documents) else list(documents)
            _progress(progress, "built")
            try:
                res = self.anchor_book(book_uuid, channel_id, signer=signer, committed_at=committed_at,
                                       summary=summary, leaf_kuris=leaf_kuris,
                                       documents=docs, from_root=live or "",   # base PINNED to the rebase
                                       actions_count=actions_count, audit=audit, progress=progress)
            except ChainError as e:                # transient contention → yield + retry with a rebase
                if "AlreadyLocked" in str(e) or "Mismatch" in str(e):
                    _time.sleep(0)                 # GIL yield, not a timed wait
                    continue
                raise
            if res.landed or not res.halted:
                return res
        return res if res is not None else AnchorResult(landed=False, halted=True,
                                                        chain_root=self.mnembook
                                                        .channel_custodian_metadata(channel_id))

    def action_session(self, book_uuid: str, channel_id: int, *, key: Any = None) -> Any:
        """Open an action-log SESSION on a book: `session.add(path,
        data, recorded_at=…)` seals + stores the bytes and builds the leaf yObj NOW (every
        nondeterministic field pinned at record time), `session.delete(path)` records a retirement —
        nothing touches the tree or the chain until `anchor_actions(session.log, …)` replays and
        anchors it. The session is pure and unlocked; bytes stream to the store as they are recorded."""
        from content.action_log import ActionSession
        book = self._book(book_uuid, channel_id)
        return ActionSession(book, key=key if key is not None else self.key_for(book_uuid))

    def anchor_actions(self, book_uuid: str, channel_id: int, log: Any, *, signer: Any,
                       committed_at: str, max_attempts: int = ANCHOR_MAX_ATTEMPTS,
                       summary: Any = None, audit: Any = None, progress: Any = None) -> "AnchorResult":
        """The canonical write, commit side: file the log's content arikuris ONCE (they are stable
        across rebases — bytes were pinned at record time, and re-adding an arikuri is idempotent on
        re-drive), then `anchor_with_rebase` with `refile = replay(log, book)` — the PURE replay of
        recorded intent replaces the opaque caller closure. Deterministic, idempotent, auditable; a
        merge-unsafe replay (type conflict on the rebased base) raises `content.action_log.
        MergeConflict` and never silently merges. The commit summary this anchors carries
        `actions_count` and is signed by `signer` (see `content.commit.build_commit`).

        OPTIMISTIC-CONCURRENCY: a stale-base UPDATE (an action whose `base_kuri` no longer matches
        the rebased leaf — a concurrent write landed first) is DROPPED, not clobbered; the surviving
        batch still anchors. The dropped actions ride out on `AnchorResult.rejected` (the LANDED
        attempt's set — the holder is recomputed each rebase, so it reflects the base that actually
        committed), for the caller to report."""
        from content.action_log import replay
        book = self._book(book_uuid, channel_id)
        # LEAF ROUTING: batch-capable (ad-hoc + v5 chain) → the log's content kuris ride INSIDE the
        # commit extrinsic (stable across rebases — bytes pinned at record time, and the batch write
        # is idempotent, so a re-drive/retry re-ships the same set harmlessly). Legacy (pre-v5) →
        # pre-file standalone as before. Thin channels attest no leaves at all (metarium v5).
        batch_leaves: tuple = ()
        if self._batch_commit_capable(channel_id):
            batch_leaves = tuple(log.content_kuris())
        elif self._adhoc_arikuri_allowed(channel_id):
            for kuri in log.content_kuris():
                # idempotent: on a crash-recovery re-drive these content kuris are already on-chain (bytes
                # were pinned at record time → same address). Re-filing is the intended post-condition, not a
                # failure — without this the pallet's ArikuriAlreadyAdded would wedge the channel's writes.
                self.mnembook.add_arikuri(kuri, channel_id, signer=signer, idempotent=True)
        rejected: list = []

        def _refile():
            rejected.clear()                       # recompute against THIS attempt's rebased base
            return replay(log, book, rejected=rejected)

        res = self.anchor_with_rebase(book_uuid, channel_id, signer=signer,
                                      committed_at=committed_at, max_attempts=max_attempts,
                                      refile=_refile, actions_count=len(log.actions),
                                      summary=summary, leaf_kuris=batch_leaves, audit=audit,
                                      progress=progress)
        res.rejected = list(rejected)              # the landed attempt's drops (refile ran last on it)
        return res

    # ---- O(commit) session-commit path: the result-identical twin of anchor_actions --------
    # anchor_actions loads the whole book (2 O(#folders) walks per rebase) + full-cascades every attempt.
    # anchor_actions_delta reads only the folders along the touched paths (a DeltaAnchorView + cascade_delta)
    # and produces a BYTE-IDENTICAL on-chain root + identical commit summary — proven by the equivalence
    # harness (tests/test_anchor_actions_delta.py) — on every tree whose untouched folders carry `size`
    # (every live book). A tree with an UNTOUCHED pre-size folder is carried verbatim by the delta and
    # rewritten by the full path, deliberately (see `test_cascade_delta_pre_size_tree_diverges_from_full_
    # KNOWN_LIMIT`). A touched folder that predates `size` raises
    # `cascade.LegacyTreeError`, and the ValueError fallback below takes the full path for it.

    def anchor_book_delta(self, book_uuid: str, channel_id: int, view: Any, delta_result: Any, *,
                          signer: Any, committed_at: str, from_root: Any, documents: Any = (),
                          actions_count: Any = None, allow_reset: bool = False,
                          summary: Any = None, leaf_kuris: Any = (), audit: Any = None,
                          anchor_state: Any = None, pipeline: Any = None,
                          progress: Any = None) -> "AnchorResult":
        """Anchor a `DeltaAnchorView`'s advanced root — the O(commit) twin of `anchor_book`. Builds the
        IDENTICAL commit yObj (same `changed[]`, `documents`, size fields) from the `cascade_delta` result
        instead of a full-loaded `TreeBook`, keeping every gate: the stale base (refused by the pallet's
        CAS on `from_root`, and re-checked here only when there is nothing to anchor), the
        constructive-transition anti-clobber gate, verify-before-CAS (bounded point queries), and the CAS
        base pinned to `from_root`. Never reads `view.total_size`/`folder_kuris` (a view has none) and
        never stamps a per-book `_anchored_folders` memo (the view is ephemeral)."""
        import json as _json

        from content.commit import build_commit
        from content.tree import canonical_json

        to_root = delta_result.root_kuri
        if to_root is None:
            return AnchorResult(landed=True, commit_kuri=None, root_kuri=None)
        # THE CALLER'S UNFLUSHED WRITES, when it deferred them (`apply_delta(flush=False)`): the folder
        # yObjs AND the commit built below then go out as ONE write authorization and one flush ordered by
        # reference — root after its children, commit after the root — and are read back as ONE batch.
        # Taken here, so a halted attempt below drops them rather than leaving them for the next one.
        writes = getattr(view, "pending_writes", None)
        if writes is not None:
            view.pending_writes = None
        base = (from_root or "")
        # **NO SECOND ROOT READ BEFORE THE ANCHOR.** The caller read the live root at the start of this
        # attempt and built the delta on it; the anchor below carries that root as its expected base, and
        # the pallet refuses a moved one (`ChannelCustodianMetadataMismatch`), which `anchor_actions_delta`
        # answers by re-reading the root and rebuilding the touched path. Re-reading it here only
        # re-asked, one RPC fan-out per commit, what the chain decides anyway: the CAS on the custodian metadata
        # update is the check, so a fresh read just before it adds latency and no safety.
        #
        # **EXCEPT WHEN THERE IS NOTHING TO ANCHOR**, because then no CAS runs to catch a moved root. A
        # re-drive of a window that already landed (a duplicate task, the crash-after-CAS recovery) converges
        # on the root it read at the top of the attempt — and if another writer landed since, returning that
        # root as "landed" hands the caller a STALE root, which `refresh_tree` then projects wholesale: the
        # index rolls back and loses the other writer's records (a test gate reproduced exactly this). So
        # this path, and only this one, asks the chain again, and halts if it moved; the loop re-attaches.
        if to_root == base:
            current = self.mnembook.channel_custodian_metadata(channel_id)
            if current and current != base:
                return AnchorResult(landed=False, halted=True, root_kuri=to_root, chain_root=current,
                                    base=base)
            if writes is not None:
                writes.flush()          # nothing moved; flush for symmetry (normally empty)
            _progress(progress, "landed", {"block": None, "unchanged": True})   # already on the chain
            # Idempotent — and it carries `base`, the root it found. Without it a caller refreshing from
            # `res.base` asked `refresh_tree(from_root=None)`, which is the O(book) wholesale walk: hundreds
            # of serial GETs and tens of seconds on a client app's store, for a re-drive that changed nothing.
            return AnchorResult(landed=True, commit_kuri=None, root_kuri=to_root, base=base or None)

        # `anchor_state`: the caller's ONE chain read of this attempt (`_anchor_state`) — the commit head,
        # size and policy come from it rather than three more round trips each re-finding the chain head.
        state = anchor_state or {}
        # The head commit as `prefetch_touched` already read it (verified, in the root's batch), else the
        # store: the split walk and `seq` below both read it, and neither need ask the store again.
        heads = _ReadBack(view.store, getattr(view, "fetched", None) or {})
        head = self._stable_commit_head(channel_id, heads, head=state.get("head"),
                                        head_known="head" in state)   # skip split intermediates
        prev_commit = head or None
        prev_total = state["size"] if "size" in state else self.mnembook.channel_commit_size(channel_id)
        seq = 0                                       # one past the on-chain head's seq (matches _next_seq);
        if head:                                      # a delta commit always has a base → a head commit
            known = (getattr(self, "_landed_commits", None) or {}).get(head)
            try:
                seq = int((known or _json.loads(bytes(heads.get(head)).decode("utf-8"))).get("seq", -1)) + 1
            except Exception:  # noqa: BLE001 — head not in our store / not a commit yObj
                seq = 0
        # changed[]: EXACTLY as anchor_book — the touched folders whose kuri MOVED, previous_kuri from the
        # base tree. cascade_delta.folder_kuris are the surviving touched folders (deepest-first, the same
        # order anchor_book emits from book.folder_kuris); the `prior != k` filter drops a no-op rebuild.
        prior = delta_result.prior_folder_kuris
        changed = [{"path": f, "kuri": k, "previous_kuri": prior.get(f)}
                   for f, k in delta_result.folder_kuris.items() if prior.get(f) != k]
        # size_bytes = prev_total + this commit's delta. INVARIANT: channel_commit_size == the base tree's
        # true total, because EVERY writer records the true post-commit total (anchor_book writes
        # book.total_size; this path writes prev_total + size_delta = the same running total). So this is
        # byte-identical to anchor_book's book.total_size in every state the system's own writers can reach.
        # (anchor_book RE-sums the whole tree — O(book) — and would only differ here if the on-chain counter
        # were corrupted out-of-band, an integrity fault surfaced by the integrity alarm, not self-healed in a
        # size field; re-summing on the delta path would require the O(book) walk this path exists to avoid.)
        new_total = prev_total + delta_result.size_delta
        chain_policy = state.get("policy") or self._channel_commit_policy(channel_id)
        # POLICY STAMP — chain policy only, exactly as anchor_book (no book key on an anchor path;
        # one anchor per call ⇒ the default checkpoint_n 1 is the truth).
        from content.commit_policy import policy_stamp
        commit_yobj = build_commit(seq=seq, from_root=base or None, to_root=to_root,
                                   previous_commit_kuri=prev_commit, documents=list(documents),
                                   changed=changed, size_bytes=new_total,
                                   size_delta_bytes=delta_result.size_delta,
                                   committed_at=committed_at, book=book_uuid,
                                   actions_count=actions_count, signer=signer, summary=summary,
                                   policy=policy_stamp(chain_policy),
                                   audit=audit)
        commit_bytes = canonical_json(commit_yobj).encode("utf-8")
        built: dict = {}                    # {kuri: bytes} this commit adds — verified: each kuri IS its hash
        if writes is not None:
            commit_kuri = writes.put(commit_bytes)
            built = writes.buffered()       # taken before the flush, which spends the buffer
            # PIPELINED LANES: the state this commit will leave is known,
            # and so is every object it adds — hand both to the next lane NOW, before the flush, so its
            # reads, cascade and writes run alongside this lane's writes rather than after them.
            if pipeline is not None:
                pipeline.publish({"root": to_root, "head": commit_kuri, "size": new_total,
                                  "policy": chain_policy, "base": base or None},
                                 # CUMULATIVE: what this lane inherited and has not seen written yet too,
                                 # or lane 3 cannot read lane 1's folders while lane 1 flushes
                                 {**getattr(view.store, "_held", {}), **built})
            _progress(progress, "writing", {"objects": _count(writes)})
            writes.flush()              # folders + commit: ONE authorization, every child before its parent
        else:
            _progress(progress, "writing", {"objects": 1})
            commit_kuri = view.store.put(commit_bytes)
            if pipeline is not None:
                pipeline.publish({"root": to_root, "head": commit_kuri, "size": new_total,
                                  "policy": chain_policy, "base": base or None}, {})

        # CONSTRUCTIVE-TRANSITION GATE — same as anchor_book: refuse a to_root that SILENTLY drops content
        # the base held (a book reset). diff_trees is store/kuri-only (view.store) → shallow-attach safe.
        # It runs AFTER the write now, which is safe because nothing written is reachable until the anchor
        # below — and it lets the gate's read-back also be the commit's durability proof.
        held: dict = {}
        _progress(progress, "verifying")
        added = [k for k in (delta_result.folder_kuris or {}).values() if k] + [commit_kuri]
        # **DURABLE BY THE WRITE'S OWN ACKNOWLEDGEMENT, WHERE THE WRITE GIVES ONE.** The flush's
        # ordered bulk write (`put-levels`) answers each object `ok`/`held` only once the media server has
        # fsynced it into its durable root, and a server without one refuses the route (W2b — see
        # `store._write_levels_first`). That answer IS the proof the read-back below was taken for, from the
        # same authority that serves every later read, so an object it acknowledged is not fetched again:
        # one round trip less per commit. Its bytes are the ones this pass built and hashed.
        # Everything the acknowledgement does not cover — a per-level or per-object fallback write, a store
        # with no ordered route (a local or direct cloud store), a commit written unbuffered — is read back
        # exactly as before.
        acked = {k: built[k] for k in (getattr(writes, "durable", None) or ()) if k in built}
        if base and not allow_reset:
            from content.treediff import diff_trees
            # **THE GATE READS THE NEW TREE BACK FROM THE STORE** for whatever the write did not acknowledge
            # durable: the end-to-end proof, before the anchor, that the rebuilt folders are durable — a
            # gateway's `has()` trusts its own successful PUT. Fetched as ONE batch where the store offers it
            # (else one authorization and concurrent GETs; either way re-hashed); `diff_trees` walks those
            # bytes and the acknowledged ones (`_ReadBack`), and `_verify_blobs_stored` below takes every
            # object proven here rather than probing it a second time.
            held = {k: acked[k] for k in added if k in acked}
            held.update(_read_back(view.store, [k for k in added if k not in acked]))
            declared = {d.get("path") for d in documents if d.get("change") == "removed"}
            dropped = [c.path for c in diff_trees(_ReadBack(view.store, held), base, to_root)
                       if c.change == "removed" and c.path not in declared]
            if dropped:
                raise NonConstructiveTransition(
                    f"refusing a non-constructive custodian-metadata transition on channel {channel_id}: "
                    f"{len(dropped)} path(s) held at the base root would be SILENTLY dropped "
                    f"(e.g. {dropped[0]!r}) — this CLEARS book content (like formatting a disk). Build ON "
                    f"the current root (rebase + re-file so any removal is explicit), or authorize a reset "
                    f"(allow_reset=True — custodian-gated via the request book).")
        self._verify_blobs_stored(view.store, (commit_kuri, to_root), book_uuid=book_uuid, root=to_root,
                                  proven=set(held) | set(acked))
        # The next window's walk starts at this root and reads down the same paths: keep what this pass
        # wrote and holds where that walk looks first. It used to find them there only because the
        # read-back wrote them through the local cache; the acknowledgement reads nothing, so say it.
        remember = getattr(getattr(view.store, "backend", None), "remember", None)
        if acked and callable(remember):
            remember([(k, acked[k]) for k in added if k in acked])
        # PIPELINED LANES: submit only once the lane before this one is DONE — landed, refreshed, marked —
        # so the compare-and-swaps land in lane order. Raises a `Mismatch` `ChainError` when that lane did
        # not land where this commit was built; the caller's retry loop then re-reads the live state,
        # exactly as it does for the pallet's own refusal.
        if pipeline is not None:
            pipeline.before_submit({"root": to_root, "base": base or None, "prev": prev_commit})
        # The policy-aware commit tail (thin single-call / v5 batch / split / legacy locked): see
        # `_chain_commit_root`. folder_kuris ride on a Detailed channel exactly as on the full
        # anchor_book path — the tail includes them by granularity (delta/full equivalence).
        _progress(progress, "submitted")
        receipt = self._chain_commit_root(
            channel_id, from_root=base, to_root=to_root, commit_kuri=commit_kuri,
            commit_size=new_total, signer=signer, leaf_kuris=leaf_kuris,
            folder_kuris=[c["kuri"] for c in changed if c.get("kuri")],
            book_uuid=book_uuid, store=view.store, policy=chain_policy)
        _progress(progress, "landed", {"block": _block_of(receipt)})
        self._remember_commit(commit_kuri, commit_yobj)
        # `base` rides out so the caller's index refresh knows the root we anchored FROM and can do the
        # O(delta) refresh_tree(from_root=base) instead of an O(book) wholesale rebuild.
        return AnchorResult(landed=True, commit_kuri=commit_kuri, root_kuri=to_root, base=base or None)

    def anchor_actions_delta(self, book_uuid: str, channel_id: int, log: Any, *, signer: Any,
                             committed_at: str, max_attempts: int = ANCHOR_MAX_ATTEMPTS,
                             summary: Any = None, audit: Any = None,
                             anchor_state: Optional[dict] = None,
                             pipeline: Any = None, progress: Any = None) -> "AnchorResult":
        """The O(commit) twin of `anchor_actions`: file the log's content arikuris once, then a rebase loop
        that RE-ATTACHES the live root (no walk) and anchors via `cascade_delta` — never `TreeBook.load`
        (whose two full walks are the cost this avoids). Byte-identical on-chain result to `anchor_actions`
        on every tree whose untouched folders carry `size` (every live book); a tree with an UNTOUCHED
        pre-size folder is carried verbatim here and rewritten by the full path, deliberately (see
        `test_cascade_delta_pre_size_tree_diverges_from_full_KNOWN_LIMIT`).

        The loop mirrors `anchor_with_rebase` but with a `DeltaAnchorView`: read the live root → reattach
        (O(1)) → `replay_delta` (per-path reads) → `apply_delta` (cascade_delta) → `anchor_book_delta` with
        the CAS base pinned to that live root. A HALT re-reads + re-attaches the new live root and retries
        (bounded). On success it refreshes the index projection with an O(delta) `refresh_tree`."""
        import time as _time

        from mnembook.client import ChainError

        from content.delta_anchor import DeltaAnchorView, replay_delta

        store = self.book_store(book_uuid)
        # THE ATTEMPT'S ONE CHAIN READ: root, policy, commit head and size together (`_anchor_state`). The
        # leaf routing below and `anchor_book_delta` both take it, so an uncontended commit reads the chain
        # once and then submits; a retry after a `Mismatch` reads it once more.
        state = anchor_state if anchor_state is not None else self._anchor_state(channel_id)
        adhoc = (state.get("policy") or {}).get("granularity") != "Minimal"
        # LEAF ROUTING — same as anchor_actions: batch-capable → leaves ride inside the commit
        # extrinsic; legacy → pre-file standalone; thin → no leaf attestation.
        batch_leaves: tuple = ()
        if adhoc and getattr(self.mnembook, "supports_batch_commit", lambda: False)():
            batch_leaves = tuple(log.content_kuris())
        elif adhoc:
            for kuri in log.content_kuris():
                # stable across rebases (bytes pinned at record time); idempotent on a crash re-drive.
                self.mnembook.add_arikuri(kuri, channel_id, signer=signer, idempotent=True)

        view = DeltaAnchorView(store, None, channel_id=channel_id, book_uuid=book_uuid)
        rejected: list = []
        res: Any = None
        for _attempt in range(max_attempts):
            if _attempt:
                state = self._anchor_state(channel_id)     # a retry: the root moved, read it again
                _progress(progress, "read_chain", {"attempt": _attempt + 1})
                if pipeline is not None:
                    pipeline.reading_live()                # …and it is the LIVE state now, not a prediction
            live = state["root"]
            # Building on the lane before this one's PREDICTED root: read its objects from what it
            # published, since it may still be writing them. Any other base reads the store alone.
            held = pipeline.predecessor_objects(live) if pipeline is not None else {}
            view.store = _PipelineOverlay(store, held) if held else store
            view.reattach(live)                                  # O(1) — the rebase, no tree walk
            # Every touched folder read up front, a LEVEL at a time with one authorization per level —
            # replay and the cascade below then hit the shared cache (see `prefetch_touched`). The head
            # commit rides in the root's batch: `anchor_book_delta` needs it, and its `changed[]` names the
            # deeper folders ahead of the walk (SL7c — two round trips for a journal Store, not five).
            view.prefetch_touched([a.path for a in log.actions], head=state.get("head"))
            rejected = []
            plan = replay_delta(log, view, rejected=rejected)    # per-path conflict/OCC checks vs the live root
            try:
                delta = view.apply_delta(plan["add"], plan["remove"],  # cascade_delta → advanced root
                                         flush=False)   # flushed WITH the commit by anchor_book_delta
            except ValueError:
                # cascade_delta REFUSES a malformed changeset the full cascade silently tolerates — the
                # only known case is one window that adds a leaf AT a folder path AND under it (a leaf/
                # folder self-collision). The delta path is an OPTIMIZATION, so defer the whole window to
                # the authoritative full anchor_actions: its result IS the oracle, so the on-chain outcome
                # stays identical (content arikuris already filed above; re-filing there is idempotent).
                # `summary=summary` RIDES THE DEFERRAL. Without it this branch landed successfully and
                # wrote a commit with no summary — and `ops/kilai.py` then cleared the author's buffered
                # message, because the result reports `fast_forward`. So the one window that takes this
                # path silently discarded the reason for the write and left no diagnostic: the operator
                # sees a green push and an unattributed delta, which is exactly the defect the message
                # feature exists to remove. Covered by the leaf/folder self-collision case.
                if pipeline is not None:
                    pipeline.wait_turn()          # the full path submits on its own: still in lane order
                return self.anchor_actions(book_uuid, channel_id, log, signer=signer,
                                           committed_at=committed_at, max_attempts=max_attempts,
                                           summary=summary, audit=audit, progress=progress)
            _progress(progress, "built")
            try:
                res = self.anchor_book_delta(book_uuid, channel_id, view, delta, signer=signer,
                                             summary=summary, leaf_kuris=batch_leaves,
                                             committed_at=committed_at, documents=plan["documents"],
                                             from_root=live or "", actions_count=len(log.actions),
                                             audit=audit, anchor_state=state, pipeline=pipeline,
                                             progress=progress)
            except ChainError as e:                              # transient contention → yield + retry
                if "AlreadyLocked" in str(e) or "Mismatch" in str(e):
                    _time.sleep(0)
                    continue
                raise
            if res.landed or not res.halted:
                break
        if res is None:
            res = AnchorResult(landed=False, halted=True,
                               chain_root=self.mnembook.channel_custodian_metadata(channel_id))
        if (res.landed and res.root_kuri is not None and self.repository is not None
                and self.refresh_index_on_anchor):
            # (Skipped where `repository` is a scratch projection nothing reads — `refresh_index_on_anchor`.)
            from content.index_refresh import refresh_tree
            # Through the view's store: a pipelined lane read its predecessor's folders from memory, and its
            # own store never cached them — refreshing through `store` re-fetched each one.
            if res.commit_kuri is not None:
                # O(delta) index refresh from the base we anchored FROM to the landed root —
                # the committer holds both, so it never re-projects the whole book. from_root pinned.
                refresh_tree(view.store, self.repository, book_uuid, res.root_kuri,
                             from_root=res.base or None, commit=res.commit_kuri)   # rows stamped
            else:
                # **NOTHING NEW LANDED** — a re-drive whose replay converged on the root already on the
                # chain (a duplicate Cloud Task for a window the inline Store just anchored; the
                # crash-after-CAS recovery). Every commit `anchor_book_delta` anchors carries the commit it
                # built, so `commit_kuri is None` means nothing new landed: this re-drive, or a window whose
                # actions were all rejected as stale or all converged on bytes already there. The refresh is KEPT, from the index's
                # OWN recorded root: zero reads when the index is current, and a delta that REPAIRS it when
                # the process died between the chain update and the refresh. Never `from_root=None` — that
                # is the O(book) wholesale walk (hundreds of serial GETs on a client app's store).
                refresh_tree(view.store, self.repository, book_uuid, res.root_kuri)
        res.rejected = list(rejected)
        return res

    def _is_repo_book(self, root_kuri: Any, store: Any) -> bool:
        """A kilai VCS (git-over-books) book — its tree carries `REPO_META_PATH` (`/repo/meta/repo.yobj`).
        Such a book's `commit` is part of a WHOLE-TREE vcs operation (refs/reflogs/commit objects staged
        together), NOT an isolated plain-content leaf change, so the single-file delta FAST-PATH must NOT
        take it: the plain-content `cascade_delta` recomputes only the touched leaf's folder chain and would
        anchor a root that DIVERGES from the vcs book's actual tree (its `root_kuri` reflects the vcs
        structure). Route a repo book to the full path, which drives the vcs machinery. Conservative on an
        unreadable tree — treat as a repo (skip the delta) rather than risk a divergent anchor."""
        if not root_kuri:
            return False
        from content import navigate
        from content.kilai_types import REPO_META_PATH
        try:
            navigate.resolve(store, root_kuri, REPO_META_PATH)
            return True
        except navigate.NotInTree:
            return False
        except Exception:  # noqa: BLE001 — unreadable/odd tree → fall to the full path (never a wrong anchor)
            return True

    def anchor_window(self, book_uuid: str, channel_id: int, log: Any, *, signer: Any,
                      committed_at: str, max_attempts: int = ANCHOR_MAX_ATTEMPTS, summary: Any = None,
                      pipeline: Any = None, progress: Any = None) -> "AnchorResult":
        """The session committer's entry point (`session_commit.commit_window` calls this): route to the
        O(commit) `anchor_actions_delta` for any book with an existing base root, else the
        result-identical full `anchor_actions` (a first commit). A pre-`size` legacy tree is detected on
        the folders the delta reads and falls back to the full path from inside it.
        Either path produces the identical on-chain root + commit summary on every tree whose untouched
        folders carry `size` (every live book). On a tree with an UNTOUCHED pre-size folder the delta
        carries that folder verbatim where the full path would rewrite it — a deliberate divergence, pinned
        by `test_cascade_delta_pre_size_tree_diverges_from_full_KNOWN_LIMIT`; nothing in production
        recomputes a root to compare the two.
        `summary` is the optional signed commit-summary carried onto the commit yObj (used by the
        single-file delta commit — `_commit_delta`; the session committer passes None).
        `progress(stage, detail)` (SL5, `session_commit.STAGES`) hears `read_chain`, `built`, `writing`,
        `verifying`, `submitted` and `landed` as this pass reaches them, on either path; it never breaks
        the anchor (`session_commit.report_stage`)."""
        # The attempt's ONE chain read, handed to the delta so it does not read the root again — or, in a
        # pipeline (`session_commit.run_pipelined`), the state the lane before this one is about to leave.
        state = pipeline.anchor_state() if pipeline is not None else None
        if state is None:
            state = self._anchor_state(channel_id)
        _progress(progress, "read_chain")
        live = state["root"]
        # **NO WHOLE-BOOK WALK BEFORE THE DELTA.** This used to call `_delta_safe`, which read every
        # folder in the book to prove none predates `size` — a gateway round trip per folder, which
        # dominated commit time on large books, repeated per stack (per person, per cold start) and growing
        # with every record filed. The only folders whose manifests can make the delta diverge are the
        # ones it reads, so the check moved there (`cascade.LegacyTreeError`), and a legacy tree still
        # reaches the full `anchor_actions` through the delta's existing `ValueError` fallback.
        if live is not None:
            return self.anchor_actions_delta(book_uuid, channel_id, log, signer=signer,
                                             committed_at=committed_at, max_attempts=max_attempts,
                                             summary=summary, anchor_state=state,
                                             pipeline=pipeline, progress=progress)
        if pipeline is not None:
            pipeline.wait_turn()                  # a first commit: the full path, still in lane order
        return self.anchor_actions(book_uuid, channel_id, log, signer=signer,
                                   committed_at=committed_at, max_attempts=max_attempts,
                                   summary=summary, progress=progress)

    def reset_book(self, book_uuid: str, channel_id: int, *, key: bytes, signer: Any,
                   committed_at: str, marker_path: str = "/.reset",
                   marker: bytes = b"book reset") -> "AnchorResult":
        """The SANCTIONED book RESET — the ONLY product-code caller of `anchor_book(allow_reset=True)`.
        A reset CLEARS a book's current content (a "format"): rebase to the live root, remove every
        leaf, file a single reset marker (so the new root is non-empty + auditable), and anchor WITH
        `allow_reset=True` — the constructive-transition gate
        would otherwise REFUSE the silent content-drop. The old content stays in immutable history; the
        book's main just no longer references it. Invoked ONLY to fulfil a custodian-authorized
        `reset_book` request — human-gated, never auto-signed (the double-confirm: the request + the
        operator's approval of this destructive anchor). Returns the `AnchorResult`."""
        book = self._book(book_uuid, channel_id)
        current = self.mnembook.channel_custodian_metadata(channel_id)
        if current and current != book.root_kuri:
            book.load(current)                          # drop the CURRENT content, never a stale view
        for path, _k in list(book.walk()):
            book.unfile(path)
        book.file(marker_path, marker, key=key, signer=signer,   # marker → the reset root is non-empty
                  file_arikuri=self._adhoc_arikuri_allowed(channel_id))  # thin: leaves off-chain (v5)
        return self.anchor_book(book_uuid, channel_id, signer=signer, committed_at=committed_at,
                                allow_reset=True)

    def _anchored_folders_for(self, book: Any, root: str) -> dict:
        """The folder path→kuri map of the base root the anchor diffs `changed` against — read verbatim from
        the store when the chain has a prior root (so a fresh process computes the SAME `changed` a resuming
        writer would), else empty (the first anchor: every folder is new). Mirrors how `load()` reseeds
        `folder_kuris` — no re-cascade."""
        if not root:
            return {}
        try:
            from content import navigate
            return navigate.walk_folder_kuris(book.store, root)
        except Exception:  # noqa: BLE001 — base root not local/walkable → treat every folder as changed
            return {}

    def reconcile(self, book_uuid: str, channel_id: int) -> set:
        """The async-drain TRUST CHECK: every kuri the book's commits PROMISE is anchored on-chain. Returns
        the MISSING arikuris (empty == fully reconciled, nothing is missing). Walks the commit chain (the
        durable, content-addressed manifest) and diffs against the channel's on-chain arikuri set — nothing
        is hand-listed. Run after an async ingest before reporting it done; re-drain if non-empty."""
        from content.reconcile import expected_arikuris, missing
        book = self._book(book_uuid, channel_id)
        head = self.mnembook.channel_commit_head(channel_id) or book.last_commit_kuri
        expected = expected_arikuris(book.store, head)
        return missing(expected, self.mnembook.list_arikuris(channel_id))

    def verify_book(self, book_uuid: str, channel_id: int, *, key: Any = None,
                    anchor_lag_blocks: Any = None, signature_verifier: Any = None,
                    max_commits: Any = None) -> Any:
        """THE policy-aware verification:
        one `content.verify_book` pass over this book + its channel, checking exactly the invariants
        the channel's `ChannelCommitPolicy` SHAPE declares — Content/Detailed manifest completeness,
        Minimal root+commit-only, checkpoint-window pending-tail tolerance bounded by `max_anchor_lag`,
        pending-tail committer signatures. The integrity watcher and accession fixity run the SAME
        entrypoint, so `report.ok` means the same thing everywhere.

        Pass `key` (the book key) so the sealed `/policy/commit` residue informs the pass
        (`path_overrides` exemptions, the checkpoint window); without it those over-report,
        documentedly. `signature_verifier(address, message_bytes, sig_hex) -> bool` enables the
        pending-tail signature checks (sr25519 — e.g. `substrateinterface.Keypair.verify`).
        Returns the `VerifyBookReport`."""
        from content.commit_policy import read_commit_policy
        from content.verify_book import verify_book as _verify_book
        book = self._book(book_uuid, channel_id)
        book_policy = read_commit_policy(book, key=key) if key is not None else None
        return _verify_book(self.mnembook, book.store, channel_id, book_uuid=book_uuid,
                            book_policy=book_policy, book_head=book.last_commit_kuri,
                            anchor_lag_blocks=anchor_lag_blocks,
                            signature_verifier=signature_verifier, max_commits=max_commits)

    # ---- kilai vcs wrappers: each GitBook verb, anchored as ONE reviewed decision ----
    # The layering: GitBook (content/gitbook.py) is the pure content phase — local tree surgery,
    # chain-free. These wrappers are the chain phase: they take that surgery's ONE root flip through
    # the ANCHOR (lock + arikuris + CAS), presenting the WHOLE extrinsic set to the operator
    # as ONE decision (the prime directive: never auto-sign; `MnembookClient.present_decision` +
    # `approved_set` are the seam, the request loop's decision_policy precedent is the model —
    # standing pre-approval is the operator's explicit choice of auto mode, never a wrapper default).

    def _gitbook(self, book: Any, *, key: bytes) -> Any:
        from content.gitbook import GitBook
        return GitBook(book, key=key)

    @staticmethod
    def _leaf_map(book: Any) -> dict:
        """path → leaf kuri, read back from the current root (empty for an unborn book)."""
        return {} if book.root_kuri is None else dict(book.walk())

    @staticmethod
    def _vcs_documents(book: Any, before: dict) -> tuple:
        """The leaf deltas a vcs operation made — the op commit's `documents[]` — plus the NEW
        arikuris among them. `documents[].kuri` carries content-kuri semantics (follow `source.ypath`
        on ingested leaves), matching the ordinary commit path, so `reconcile.expected_arikuris`
        covers vcs history with zero changes. The arikuri split IS the checkpoint:
        structural vcs leaves (grafted cleartext under `/repo/`, sealed `.ytype`s under `/.ytypes/`)
        are NEW filed content, so their kuris ride the arikuri loop exactly like ingested leaves;
        worktree grafts reuse ALREADY-ANCHORED content (a branch files zero new arikuris — git's
        free branching, and re-adding an anchored kuri would double-file it)."""
        from content.treediff import content_kuri
        after = {} if book.root_kuri is None else dict(book.walk())
        documents: list = []
        new_arikuris: list = []
        for path in sorted(set(before) | set(after)):
            old, new = before.get(path), after.get(path)
            if old == new:
                continue
            if new is None:
                documents.append({"path": path, "kuri": content_kuri(book.store, old),
                                  "change": "removed"})
                continue
            ck = content_kuri(book.store, new)
            documents.append({"path": path, "kuri": ck,
                              "change": "added" if old is None else "modified"})
            if path.startswith(("/repo/", "/.ytypes/")) and ck not in new_arikuris:
                new_arikuris.append(ck)
        return documents, new_arikuris

    def _vcs_anchor(self, book_uuid: str, channel_id: int, operation: Any, *, key: bytes,
                    signer: Any, committed_at: str, verb: str, detail: Any = None,
                    extra_arikuris: Any = (), async_chain: bool = False) -> VcsAnchored:
        """The kilai write tail (ANCHOR): run `operation(git)`'s CONTENT phase (GitBook
        grafts + `apply_leaves` — local, chain-free), then anchor the resulting root flip as ONE op
        commit: present the FULL extrinsic set as ONE reviewed decision → rebase-if-stale and
        RE-APPLY the operation on the fresh tree (`operation` is a closure for exactly this reason —
        GitBook mutates the tree before we read the chain root) → build the op commit → route the
        root advance through the SHARED policy-aware tail `_chain_commit_root` (one lock-free
        extrinsic / an auto-split oversized batch / the legacy locked path on a pre-v5 chain — the
        SAME sequence every other anchor path uses), passing the grafted vcs leaves + extras + K_op +
        R_new as `riders=` (per-blob attestation BY PURPOSE — a branch tip is reachable OUTSIDE the
        main root; a Minimal channel refuses them, the adhoc-required guard falling out of policy).
        A refused decision restores the local tree: the operation never happened, anywhere. The
        single-committer + adhoc-required fail-fasts are the tail's, not re-checked here.
        `extra_arikuris` is a tuple or a callable
        `(git, result) -> tuple` (for riders known only after the content phase, e.g. a branch-tip
        vtree kuri). The advisory pre-stage push  is not wired here yet — the follower path
        carries the delta.

        Async path (`async_chain=True`): enqueue ONE `ChainWrite` carrying the same arikuri manifest
        — no lock, no chain, no decision (nothing signs at enqueue; the drain gates the signing, and
        a lost from_root race there becomes a B#3b rescue branch).

        A verb that changed nothing anchors nothing: `VcsAnchored.commit_kuri` is None and the chain
        is untouched (idempotent re-init, up-to-date merge, report-first conflicts)."""
        from content.commit import build_commit
        from content.tree import canonical_json

        book = self._book(book_uuid, channel_id)
        git = self._gitbook(book, key=key)

        def apply() -> tuple:
            before = self._leaf_map(book)
            prev_folders = book.folder_kuris
            prev_total = book.total_size
            result = operation(git)
            documents, new_arikuris = self._vcs_documents(book, before)
            extras = tuple(extra_arikuris(git, result)) if callable(extra_arikuris) \
                else tuple(extra_arikuris)
            for k in extras:
                if k not in new_arikuris:
                    new_arikuris.append(k)
            changed = [{"path": p, "kuri": k, "previous_kuri": prev_folders.get(p)}
                       for p, k in book.folder_kuris.items() if prev_folders.get(p) != k]
            return result, documents, new_arikuris, changed, prev_total

        base_root = book.root_kuri
        result, documents, arikuris, changed, prev_total = apply()
        if not documents:                          # nothing moved → nothing to present or anchor
            return VcsAnchored(result=result, root_kuri=book.root_kuri)

        if async_chain:
            if self.outbox is None:
                raise ValueError("async_chain requires an outbox")
            from index.outbox import ChainWrite
            queued = self.outbox.latest(channel_id)
            if queued is not None:                 # continue the queued chain (chain head is behind)
                prev_commit, seq = queued.commit_kuri, queued.seq + 1
            else:
                head = self.mnembook.channel_commit_head(channel_id)
                prev_commit, seq = head or book.last_commit_kuri, self._next_seq(head, book)
            new_total = book.total_size
            commit_yobj = build_commit(seq=seq, from_root=base_root or None, to_root=book.root_kuri,
                                       previous_commit_kuri=prev_commit, documents=documents,
                                       changed=changed, size_bytes=new_total,
                                       size_delta_bytes=new_total - prev_total,
                                       committed_at=committed_at, book=book_uuid)
            commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))
            self.outbox.enqueue(ChainWrite(
                commit_kuri=commit_kuri, channel_id=channel_id, book_uuid=book_uuid, seq=seq,
                to_root_kuri=book.root_kuri, from_root_kuri=base_root or None,
                arikuris=tuple(arikuris) + (commit_kuri, book.root_kuri), commit_size=new_total))
            book.record_commit(commit_kuri, commit_yobj)
            return VcsAnchored(result=result, root_kuri=book.root_kuri, commit_kuri=commit_kuri,
                               documents=documents)

        # ONE reviewed decision for the whole extrinsic set — presented BEFORE anything locks or
        # signs. A refusal restores the local tree (+ projection): the flip never happened.
        plan = {"book_uuid": book_uuid, "channel_id": channel_id, "operation": verb,
                "detail": detail or {},
                "extrinsics": {
                    "lock": 1,
                    "arikuris": [*arikuris, "<op-commit>", "<new-root>"],
                    "cas": {"from_kuri": self.mnembook.channel_custodian_metadata(channel_id) or "",
                            "to_kuri": book.root_kuri}}}
        try:
            self.mnembook.present_decision(f"vcs:{verb}", plan, signer)
        except Exception:
            if base_root:
                book.load(base_root)
            else:
                self.books.pop(book_uuid, None)    # unborn book: forget the staged tree entirely
            raise

        # SINGLE-COMMITTER + adhoc-required are NO LONGER re-checked here — they fall out of the
        # shared tail. `_chain_commit_root` refuses a non-committer itself (NotAuthorizedCommitter,
        # commit_root.py), and it refuses `riders=` on a Minimal (commit+root-only) channel — which
        # IS the adhoc-required guard, since a vcs anchor's grafted leaves + branch tips are per-blob
        # attestation BY PURPOSE (a branch tip is deliberately reachable OUTSIDE the main root). So we
        # pass them as riders and let policy decide, instead of hand-rolling the lock + loop + CAS.

        # Rebase to the LIVE chain root before anchoring: another actant may have anchored while we
        # arranged. Reload the true tree and RE-APPLY the operation on it (the concurrency replay);
        # a same-ref race dies here as GitBook's own non-FF refusal. The tail's from_kuri CAS is the
        # final wall — a writer slipping in past this read surfaces ChannelCustodianMetadataMismatch
        # rather than clobbering (this read is no longer under a lock, so the CAS carries the race).
        from_root = self.mnembook.channel_custodian_metadata(channel_id) or ""
        if from_root and from_root != base_root:
            book.load(from_root)
            base_root = from_root
            result, documents, arikuris, changed, prev_total = apply()
            if not documents:                          # the fresh tree already carries this state
                return VcsAnchored(result=result, root_kuri=book.root_kuri)
        head = self._stable_commit_head(channel_id, book.store)   # skip leftover split intermediates
        prev_commit = head or book.last_commit_kuri
        seq = self._next_seq(head, book)
        new_total = book.total_size
        commit_yobj = build_commit(
            seq=seq, from_root=(from_root or base_root) or None, to_root=book.root_kuri,
            previous_commit_kuri=prev_commit, documents=documents, changed=changed,
            size_bytes=new_total, size_delta_bytes=new_total - prev_total,
            committed_at=committed_at, book=book_uuid)
        commit_kuri = book.store.put(canonical_json(commit_yobj).encode("utf-8"))
        # VERIFY-AFTER-WRITE + MASTER GATE: every kuri this anchor will attest must be durable in the
        # store of record first — and, on a non-master writer, pushed to + held by the master. Mirrors
        # commit()/anchor_book(); without it a sync vcs anchor (incl. the rescue_stranded path) could
        # flip the on-chain root to a tree the master can't serve. (`_chain_commit_root` re-verifies
        # anchoredness before its legacy CAS too; this is the master-durability gate it can't own.)
        self._verify_blobs_stored(book.store, (*arikuris, commit_kuri, book.root_kuri),
                                  book_uuid=book_uuid, root=book.root_kuri)
        # THE shared policy-aware commit tail (one lock-free extrinsic on a v5+ chain — thin single
        # call or batch — an auto-split oversized batch, or the legacy locked path only on a pre-v5
        # chain), instead of the old hand-rolled lock + add_arikuri loop + CAS. The grafted vcs leaves
        # + branch-tip riders ride as `riders=`; the changed folder list-yObjs ride on a Detailed
        # channel. `from_root` threaded verbatim so the tail's CAS base is the rebased root. The
        # one-decision leash covers every extrinsic the tail may emit across ALL tiers (a multiset
        # SUPERSET — unused budget dies with the scope), so manual mode never re-prompts per extrinsic.
        with self.mnembook.approved_set(
                ["channel_custodian_metadata_commit_thread_lock_requested",
                 "channel_custodian_metadata_commit_thread_lock_release_requested",
                 "channel_custodian_metadata_updated"]
                + ["arikuri_added"] * (len(arikuris) + 2)
                + ["channel_custodian_metadata_updated_with_arikuris"] * (len(arikuris) + 2)):
            self._chain_commit_root(
                channel_id, from_root=(from_root or base_root) or None, to_root=book.root_kuri,
                commit_kuri=commit_kuri, commit_size=new_total, signer=signer,
                riders=arikuris, folder_kuris=[c["kuri"] for c in changed if c.get("kuri")],
                book_uuid=book_uuid, store=book.store)
        book.record_commit(commit_kuri, commit_yobj)
        return VcsAnchored(result=result, root_kuri=book.root_kuri,
                           commit_kuri=commit_kuri, documents=documents)

    def vcs_init(self, book_uuid: str, channel_id: int, *, key: bytes, signer: Any,
                 committed_at: str, default_branch: str = "main",
                 protected_branches: tuple = ("main",), materialize: Any = None,
                 async_chain: bool = False) -> VcsAnchored:
        """Make the book a kilai repo, ANCHORED (init): the five book-local types + the repo
        singleton land as ONE op commit / ONE reviewed decision (their sealed/cleartext kuris ride
        that commit's arikuri loop — `file_arikuri=False` keeps the content phase chain-free).
        Idempotent: a second init anchors nothing. `materialize` passes through to the repo
        singleton (slice 6's allowlist; None keeps every branch projected). The channel ceremony
        (create/actants/keys) is the caller's, as for any book."""
        return self._vcs_anchor(
            book_uuid, channel_id,
            lambda git: git.init(default_branch=default_branch,
                                 protected_branches=tuple(protected_branches),
                                 materialize=materialize,
                                 key=key, signer=None, file_arikuri=False),
            key=key, signer=signer, committed_at=committed_at, verb="init",
            detail={"default_branch": default_branch}, async_chain=async_chain)

    def vcs_commit(self, book_uuid: str, channel_id: int, branch: str, message: str, *, key: bytes,
                   signer: Any, author: dict, committed_at: str, allow_empty: bool = False,
                   anchor_tree_tip: bool = False, async_chain: bool = False) -> VcsAnchored:
        """Snapshot `/worktrees/<branch>/` into a vcs commit and advance the ref — the commit leaf +
        ref leaf ride ONE op commit whose `documents[]` IS the reflog line. Content gets INTO the
        worktree via the ordinary writes (`commit`/`commit_batch` at `/worktrees/<branch>/…` paths),
        each already its own approved anchor; this wrapper anchors the SNAPSHOT of what's there.
        `result` is the new commit's kuri (the oid). `anchor_tree_tip=True` also files the branch-tip
        vtree kuri as an extra arikuri (an optional direct on-chain branch proof — the
        operator's choice, one rider per ref advance)."""
        def _extras(git: Any, commit_kuri: str) -> tuple:
            if not anchor_tree_tip:
                return ()
            from content.merge import read_commit
            return (read_commit(git.store, commit_kuri)["tree_kuri"],)
        return self._vcs_anchor(
            book_uuid, channel_id,
            lambda git: git.commit(branch, message, author=author, committed_at=committed_at,
                                   allow_empty=allow_empty),
            key=key, signer=signer, committed_at=committed_at, verb="commit",
            detail={"branch": branch, "message": message},
            extra_arikuris=_extras, async_chain=async_chain)

    def vcs_branch(self, book_uuid: str, channel_id: int, name: str, from_branch: str, *,
                   key: bytes, signer: Any, committed_at: str,
                   async_chain: bool = False) -> VcsAnchored:
        """Create + materialize a branch at another branch's head — one ref leaf; the worktree
        grafts SHARE the existing leaf yObjs, so the anchor files ZERO new content arikuris (git's
        free branching). `result` is the head commit kuri."""
        return self._vcs_anchor(
            book_uuid, channel_id,
            lambda git: git.branch(name, from_branch, updated_at=committed_at),
            key=key, signer=signer, committed_at=committed_at, verb="branch",
            detail={"branch": name, "from": from_branch}, async_chain=async_chain)

    def vcs_delete_branch(self, book_uuid: str, channel_id: int, name: str, *, key: bytes,
                          signer: Any, committed_at: str, async_chain: bool = False) -> VcsAnchored:
        """Retire a branch's ref leaf + worktree — a prune, not an erasure: one anchored flip whose
        `documents[]` records the removals; its commits + content stay filed forever and every past
        anchored root still holds the old ref (deaccession-grade, chain-recorded)."""
        return self._vcs_anchor(
            book_uuid, channel_id, lambda git: git.delete_branch(name),
            key=key, signer=signer, committed_at=committed_at, verb="delete_branch",
            detail={"branch": name}, async_chain=async_chain)

    def vcs_rescue_branch(self, book_uuid: str, channel_id: int, name: str, commit_kuri: str, *,
                          key: bytes, signer: Any, committed_at: str,
                          async_chain: bool = False) -> VcsAnchored:
        """File a ref at an ALREADY-BUILT commit, grafting every ancestor commit leaf this tree does not
        yet file — one anchored flip. The anchored twin of `GitBook.rescue_branch`, which until now was
        reachable only through `rescue_stranded`'s outbox path.

        WHY A MERGER NEEDS IT. A `pull_request` from a kilai push handoff
        is the BUNDLE lane: its tip is an unreferenced commit in this book's store (the contributor's
        push synced the closure out, and the anchor is exactly what did not land), so there is no ref to
        merge. The spec's answer is to give the tip a throwaway ref, run an ORDINARY merge, and drop the
        ref — the same three steps `KilaiLocal._merge_origin` already takes against a moved origin.
        Reusing `rescue_branch` is what keeps that a reuse instead of a second merge path.

        The coherence invariant is what makes it safe: `rescue_branch` grafts the unfiled ancestor commit
        leaves in the SAME cascade, so the flip never leaves a ref pointing at a commit the tree does not
        file. It materializes no worktree — a rescue ref is a vessel for a merge, not a checkout surface.

        Requires the commit's closure to be resolvable in THIS book's store. For a PR that is the
        file-after-push invariant holding: the push shipped the closure before the record existed."""
        return self._vcs_anchor(
            book_uuid, channel_id,
            lambda git: git.rescue_branch(name, commit_kuri, updated_at=committed_at),
            key=key, signer=signer, committed_at=committed_at, verb="rescue_branch",
            detail={"branch": name, "at": commit_kuri}, async_chain=async_chain)

    def vcs_merge(self, book_uuid: str, channel_id: int, from_branch: str, into_branch: str, *,
                  key: bytes, signer: Any, author: dict, committed_at: str,
                  message: Any = None, async_chain: bool = False) -> VcsAnchored:
        """Merge one branch into another as ONE anchored flip: FF = pure ref+worktree motion,
        three-way = a two-parent commit. `result` is the `MergeOutcome`; conflicts are REPORT-FIRST
        — the outcome carries the triples, nothing was written, presented, or anchored (the rerun is
        deterministic). The chain never merges anything — merging happened in content space, the
        anchor is one linear root flip."""
        return self._vcs_anchor(
            book_uuid, channel_id,
            lambda git: git.merge(from_branch, into_branch, author=author,
                                  committed_at=committed_at, message=message),
            key=key, signer=signer, committed_at=committed_at, verb="merge",
            detail={"from": from_branch, "into": into_branch}, async_chain=async_chain)

    def vcs_tag(self, book_uuid: str, channel_id: int, name: str, refish: str, *, key: bytes,
                signer: Any, committed_at: str, tagger: Any = None, message: Any = None,
                async_chain: bool = False) -> VcsAnchored:
        """An immutable tag at a branch head or commit kuri — one tag leaf, one anchored flip.
        Re-filing an existing tag is refused by the builder; any bypass would be permanently visible
        in the chain reflog."""
        return self._vcs_anchor(
            book_uuid, channel_id,
            lambda git: git.tag(name, refish, tagger=tagger, message=message),
            key=key, signer=signer, committed_at=committed_at, verb="tag",
            detail={"tag": name, "refish": refish}, async_chain=async_chain)

    def rescue_stranded(self, book_uuid: str, channel_id: int, *, key: bytes, signer: Any,
                        author: dict, committed_at: str, branch: Any = None,
                        local_root: Any = None, merge: bool = True,
                        carry_arikuris: tuple = ()) -> dict:
        """B#3b as a first-class merge (the rescue section): this actant's local-ahead
        state lost the from_root race — another actant anchored first, so the stranded segment's CAS
        can never pass. Convert it into a branch: capture the LOCAL head commit of `branch` (default
        branch when None; `local_root` — e.g. the last stranded row's `to_root_kuri` — pins which
        tree to read it from), reload the book from the FRESH chain root, file
        `/repo/refs/heads/rescue-<actant>-<ts>.yobj` at that head (grafting its unfiled ancestor
        commit leaves in the same flip — they reference only vtrees, so they ride untouched), anchor
        that ONE flip as an ordinary reviewed vcs anchor, then run an ordinary merge home. A
        conflicted merge is report-first: the rescue branch stays anchored and the operator finishes
        with `vcs_merge` later. `carry_arikuris`: kuris the diverted rows promised that stay live
        through the rescue (the drain hook passes the stranded op commits' documents[] manifests) —
        they ride the rescue anchor as extras so nothing reachable is left unattested. Returns
        `{"rescue_branch", "stranded_head", "anchor", "merge"}` (kept as `self.last_rescue`);
        raises when there is nothing to rescue (the local head is already anchored/an ancestor —
        content-only strands are not branch-rescuable)."""
        import re as _re

        from content.merge import is_ancestor

        book = self._book(book_uuid, channel_id)
        if local_root and book.root_kuri != local_root:
            book.load(local_root)                  # the stranded segment's tip
        git = self._gitbook(book, key=key)
        meta = git.repo_meta()                     # refuses honestly: not a kilai repo → no rescue
        branch = branch or meta["default_branch"]
        local = git.head(branch)
        if local is None:
            raise ValueError(f"rescue_stranded: {branch!r} has no local head — nothing to rescue")
        local_head = local["commit_kuri"]
        fresh_root = self.mnembook.channel_custodian_metadata(channel_id)
        if not fresh_root:
            raise ValueError("rescue_stranded: the chain has no root — nothing was anchored past us")
        book.load(fresh_root)                      # the true anchored tree (the other actant's win)
        fresh = git.head(branch)
        if fresh is not None and (fresh["commit_kuri"] == local_head or
                                  is_ancestor(book.store, local_head, fresh["commit_kuri"])):
            raise ValueError(f"rescue_stranded: {branch!r}'s local head is already anchored — "
                             f"nothing to rescue")
        actant = _re.sub(r"[^a-zA-Z0-9._-]", "-",
                         getattr(signer, "ss58_address", None) or str(signer))
        ts = _re.sub(r"[^0-9]", "", committed_at) or "0"
        name = f"rescue-{actant[:8]}-{ts}"[:64]
        anchored = self._vcs_anchor(
            book_uuid, channel_id,
            lambda g: g.rescue_branch(name, local_head, updated_at=committed_at),
            key=key, signer=signer, committed_at=committed_at, verb="rescue",
            detail={"branch": name, "stranded_head": local_head, "into": branch},
            extra_arikuris=tuple(carry_arikuris))
        merged = None
        if merge:
            merged = self.vcs_merge(book_uuid, channel_id, name, branch, key=key, signer=signer,
                                    author=author, committed_at=committed_at,
                                    message=f"rescue merge {name} into {branch}")
        self.last_rescue = {"rescue_branch": name, "stranded_head": local_head,
                            "anchor": anchored, "merge": merged}
        return self.last_rescue

    def set_book_metadata(self, channel_id: int, metadata_kuri: str, *, signer: Any) -> None:
        """Set the channel's plain `metadata` field — descriptive info ABOUT the mnembook (a metadata
        yObj's kuri). Distinct from the CUSTODIAN metadata (the `root_kuri`, set via `commit`)."""
        self.mnembook.set_metadata(channel_id, metadata_kuri, signer=signer)

    def set_commit_policy(self, book_uuid: str, channel_id: int, *, key: bytes, signer: Any,
                          committed_at: str, chain: Any = None, book_policy: Any = None) -> dict:
        """Set the channel's COMMIT POLICY — the chain struct, the
        in-book residue, or both, in the safe order.

        `chain` (optional): a partial dict over `{granularity, authorized_committer,
        max_anchor_lag}` merged onto the channel's current on-chain policy and set ATOMICALLY via
        `channel_commit_policy_set` (call 35, custodian/configurator-gated — STRICT: assigning a
        committer locks out everyone else including the custodian until reassigned).

        `book_policy` (optional): the `/policy/commit` residue (granularity declaration, checkpoint
        cadence, path_overrides, pr config) — validated (incl. the COMPOSITION RULE: a checkpoint
        window needs an on-chain committer, checked against the INTENDED chain policy), filed
        in-book, and ANCHORED IMMEDIATELY (flush-before-flip: that anchor is the old/new policy
        boundary, landed under the CURRENT chain policy BEFORE any chain flip below).

        Order: residue write + flush anchor first, chain flip second — so the flip's event is the
        boundary and no in-flight commit straddles it. Returns
        `{"chain": <intended-or-current>, "book": <filed-policy-or-None>, "anchor": <AnchorResult-or-None>}`."""
        from content.commit_policy import (COMMIT_POLICY_PATH, default_commit_policy,
                                           write_commit_policy)
        from content.book_local_types import local_type_path

        # CHECKPOINT flush-before-flip: an open pending window anchors NOW, under the OLD
        # policy — that anchor is the old/new boundary. The record is then CLEARED: the residue
        # write + flip below ride the ordinary per-update path (inclusion-trusted, the pre-window
        # discipline), and a still-windowed book re-opens its window on the next write, re-based
        # off the fresh chain state.
        if self.pending_heads is not None:
            rec = self.pending_heads.get(channel_id)
            if rec is not None:
                if rec.pending_root_kuri != (rec.anchored_root_kuri or None):
                    self.checkpoint_flush(book_uuid, channel_id, signer=signer, key=key,
                                          reason="policy-edit")
                self.pending_heads.clear(channel_id)

        current = self._channel_commit_policy(channel_id)
        intended = {**current, **(chain or {})}
        result: dict = {"chain": intended, "book": None, "anchor": None}
        if book_policy is not None:
            book = self._book(book_uuid, channel_id)
            merged = {**default_commit_policy(), **dict(book_policy)}
            type_path = local_type_path("commit_policy")
            docs = [{"path": p, "change": "modified" if book.has_path(p) else "added"}
                    for p in (type_path, COMMIT_POLICY_PATH)]
            leaf = write_commit_policy(book, merged, key=key, signer=signer,
                                       chain_policy=intended)
            docs[1]["kuri"] = leaf
            docs[0]["kuri"] = book.resolve(type_path)
            docs = [d for d in docs if d.get("kuri")]
            # flush-before-flip: anchor NOW, under the current chain policy; the leaves ride the
            # batch on a batching tier (the tail assembles per granularity) or stay reachable-from-
            # root on Minimal.
            result["anchor"] = self.anchor_book(
                book_uuid, channel_id, signer=signer, committed_at=committed_at,
                documents=docs, summary={"title": "commit-policy update",
                                         "body": f"/policy/commit -> {merged['granularity']}, "
                                                 f"checkpoint {merged['checkpoint']}"},
                leaf_kuris=[d["kuri"] for d in docs] if current["granularity"] != "Minimal" else ())
            result["book"] = merged
        if chain is not None:
            self.mnembook.set_channel_commit_policy(
                channel_id, intended["granularity"],
                authorized_committer=intended.get("authorized_committer"),
                max_anchor_lag=intended.get("max_anchor_lag"), signer=signer)
        return result


def _parse_gs_ref(ref: str | None) -> tuple[str, str]:
    """`gs://bucket[/prefix]` → `(bucket, prefix)` where prefix is "" or ends with "/"."""
    if not ref or not ref.startswith("gs://"):
        raise ValueError(f"cloud_store_ref must be 'gs://bucket[/prefix]', got {ref!r}")
    bucket, _, prefix = ref[len("gs://"):].partition("/")
    if not bucket:
        raise ValueError(f"cloud_store_ref missing a bucket: {ref!r}")
    return bucket, (prefix + "/" if prefix and not prefix.endswith("/") else prefix)


def build_stack(config: StackConfig, *, chain_client: Any = None, content_key: bytes = None,
                keyring: Any = None, keyring_paths: Any = (),
                object_store_client: Any = None, datastore_client: Any = None,
                auto_sign: bool = True, signing_approver: Any = None, verify: Any = None,
                triage_agent: Any = None, index_pusher: Any = None,
                content_backend_factory: Any = None, vault_id: Any = None,
                durable_backend_factory: Any = None, durable_store_ref: Any = None,
                mnembook: Any = None, index_read_only: bool = False,
                refresh_index_on_anchor: bool = True, escrow: Any = None,
                index_factories: Any = None) -> Stack:
    """Wire the stack for `config.mode`. Cloud mode stores content in a `cloud_object_store` (GCS) via
    `cloud_store_ref`; `object_store_client` may be injected (an in-memory fake in tests), else a real
    `GcsObjectStoreClient` is built lazily — so cloud assembly is testable without GCS or creds.

    `mnembook` (optional): a PRE-BUILT `MnembookClient`-compatible chain client to use VERBATIM instead
    of constructing `MnembookClient(chain_client)`. The remote-actant kilai push passes a
    `mnembook.relay_client.RelayMnembook` here so an isolated operator (no node) anchors over the keyless
    chain-relay; `chain_client` is then unused (may be None). When None, the default node-backed client is
    built exactly as before, so this changes nothing for existing callers.

    `content_backend_factory(book_uuid) -> store.Backend` (optional): OVERRIDE the per-book content backend
    — used to run a stack against a store neither on the local FS nor GCS. The remote-actant push path binds
    it to `content.gateway_backend.HttpGatewayBackend` so a joiner-operator's stack reads/writes blobs over
    the media gateway (no filesystem, no bucket creds). When None, the mode's default backend is used, so
    this changes nothing for existing callers.

    KEYS: pass either a single `content_key` (backward-compat — becomes a one-`default` `KeyRing`, every book
    sealed with it) OR a per-book `keyring` (each book its own key — the per-book-key model). Exactly one is
    required; a `keyring` wins if both are given. Every book's key is resolved through the keyring thereafter
    (`stack.key_for(book_uuid)`).

    `refresh_index_on_anchor` (default True) → `Stack.refresh_index_on_anchor`: pass False ONLY when this
    stack's index is a scratch projection nothing reads (kilai's gateway lane), so a landed delta anchor
    does not re-project into it.

    `escrow` → `Stack.escrow`: a `content.escrow.EscrowConfig` to escrow every minted key on chain,
    False to opt out by name, None (default) = unconfigured — which a stack minting per-book keys (a per-book
    `keyring`, or `keyring_paths`) refuses to mint under (see `Stack.mint_book_key`).

    `index_factories` (a `mnem_core.stack_surface.IndexFactories`) builds the index objects this stack holds (the
    projection, the outbox, the pending heads, the Datastore client) and its inventory `PrincipalBook`. None (the
    default) is the archivist's own, `bootstrap.core_wiring.INDEX_FACTORIES`, over `index` and `physical.inventory`:
    the edges B11 wave c made injectable so the wiring around a stack could move to mnem-core without the index."""
    if config.mode not in ("local", "cloud"):
        raise NotImplementedError(f"mode must be 'local' or 'cloud', got {config.mode!r}")

    from content.archiver import Archiver
    from content.keyring import KeyRing
    from content.serving import ContentServer
    from content.store import ContentStore, LocalDirBackend
    from mnembook.client import MnembookClient

    if index_factories is None:
        from .core_wiring import INDEX_FACTORIES as index_factories

    # KEY MODEL: a single `content_key` is just a one-`default` keyring (every book → that key); a per-book
    # `keyring` maps each book to its own. One of the two must be supplied.
    if keyring is None:
        if content_key is None:
            raise ValueError("build_stack needs either a `content_key` (single-key) or a `keyring` (per-book)")
        keyring = KeyRing.single(content_key)

    # PER-BOOK storage namespacing: `make_store(book_uuid)` roots each book's content store in its OWN
    # namespace (the bookUUID), so a book's blobs are isolated — deleting/migrating one book never touches
    # another's content (no cross-book sharing, no ref-counting). Same content-store Protocol either mode.
    if content_backend_factory is not None:
        # explicit backend override (e.g. the media-gateway backend for a remote actant) — independent of mode
        def make_store(book_uuid: str):
            return ContentStore(content_backend_factory(book_uuid))
    elif config.mode == "local":
        base = os.path.expanduser(config.storage_dir)

        def make_store(book_uuid: str):
            return ContentStore(LocalDirBackend(os.path.join(base, book_uuid)))
    else:  # cloud: a per-book object-store prefix under the bucket (write-once, integrity-on-read)
        from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
        bucket, prefix = _parse_gs_ref(config.cloud_store_ref)
        client = object_store_client or GcsObjectStoreClient(bucket)

        def make_store(book_uuid: str):
            return ContentStore(CloudObjectStoreBackend(client, prefix=f"{prefix}{book_uuid}/"))
    # WRITE GATE (opt-in): a NON-master writer (a laptop/VM whose own store above is scratch) names its
    # MASTER store-of-record by GCS ref; build the durable backend factory from it unless one was injected.
    # Every anchor then pushes its closure to + verifies it against this master before attesting (see
    # Stack._gate_master_durability). Omit both on a master node — the stack is then its own master.
    if durable_backend_factory is None and durable_store_ref:
        from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
        _d_bucket, _d_prefix = _parse_gs_ref(durable_store_ref)
        _d_client = GcsObjectStoreClient(_d_bucket)

        def durable_backend_factory(book_uuid: str):    # noqa: F811 — build the injected-or-ref factory once
            return CloudObjectStoreBackend(_d_client, prefix=f"{_d_prefix}{book_uuid}/")
    # signing mode for every extrinsic the stack submits: auto (default) or manual (auto_sign=False +
    # an approver) — the operator's "require approval per signing vs auto mode" switch. A PRE-BUILT
    # `mnembook` (e.g. the relay-backed RelayMnembook for a node-less remote actant) is used verbatim.
    if mnembook is None:
        mnembook = MnembookClient(chain_client, auto_sign=auto_sign, approver=signing_approver)
    books: dict[str, Any] = {}  # book_uuid -> TreeBook (in-process tree state)
    # The lookup-path projection (read cache) AND the chain-write outbox (durable anchoring queue) share one
    # wiring. The index backend is INDEPENDENT of where content lives: sqlite is the default on ANY node —
    # local box or cloud VM (a file beside the node) — so "cloud" does NOT imply a managed index. Datastore
    # is an explicit opt-in (inject a `datastore_client`, or set `config.index_backend == "datastore"`) for a
    # serverless / multi-instance cloud index; with neither a db path nor Datastore it's in-memory (volatile).
    # The outbox is SEPARATE from the projection on purpose (append-per-commit, so a wholesale projection
    # replace never loses a pending anchoring).
    use_datastore = datastore_client is not None or config.index_backend == "datastore"
    if index_read_only and not use_datastore:
        # A safety switch must FAIL CLOSED. Silently falling through to a WRITABLE sqlite/in-memory
        # repository is the opposite of what the caller asked for (a stack that cannot write the shared
        # index). kilai never trips this — it sets index_read_only only alongside a datastore client —
        # but build_stack is a general entry point.
        raise ValueError("index_read_only=True requires the Datastore backend (a datastore_client or "
                         "index_backend='datastore'); refusing to build a writable repository under a "
                         "read-only request")
    if use_datastore and index_read_only:
        # READ-THROUGH the SHARED index (the "one common index, no local cache" model): reads hit the
        # master, writes-on-load are inert, so a read-only ops command cannot clobber the production
        # index (see index.read_through). The projection update still flows through the R3-authed door
        # on push (content.index_sync.RemoteIndexRepository), NOT this repository. Outbox + pending-heads
        # are IN-MEMORY, never the shared ones: this stack must not drain the deployment's anchoring
        # queue nor race its committer's pending head (a fetch-compare-upsert that assumes one committer).
        ds_client = datastore_client or index_factories.datastore_client()
        repository, outbox, pending_heads = index_factories.datastore_index(ds_client, read_only=True)
    elif use_datastore:
        ds_client = datastore_client or index_factories.datastore_client()
        repository, outbox, pending_heads = index_factories.datastore_index(ds_client, read_only=False)
    elif config.index_db_path:
        repository, outbox, pending_heads = index_factories.sqlite_index(os.path.expanduser(config.index_db_path))
    else:
        repository, outbox, pending_heads = index_factories.memory_index()
    # W2 write-through to the MASTER index: when a projection pusher is wired (a custodian writing to a
    # deployment whose master index lives on the content node), tee the repository so EVERY TreeBook
    # write-through (`put_book`) lands the non-secret path→kuri projection on the master index too — the
    # custodian's local index becomes a read-through cache, not a divergent second master. Reads stay local;
    # a push failure is logged, never fatal (the local write + on-chain anchor still succeed). Pusher is
    # injected (the caller holds the LOCAL signing key — keys never move to the node); `config.shared_index_url`
    # records the target for provisioning/inspection.
    if index_pusher is not None:
        from content.index_sync import TeeRepository
        # Chain-resolved routing: the stack is the one place that holds BOTH the
        # chain client and the per-book store a chain-backed EndpointResolver needs, so late-bind one
        # onto the pusher here (refused if the caller already wired its own). A deployment with no
        # published endpoint overrides resolves to the pusher's static base — byte-for-byte today's
        # push; a re-published channel_config re-routes the push (+ follows a 421) within the TTL.
        if hasattr(index_pusher, "bind_resolver"):
            from content.endpoint_resolver import EndpointResolver
            index_pusher.bind_resolver(EndpointResolver(
                mnembook=mnembook, store_factory=make_store,
                static_endpoints={"index": getattr(index_pusher, "base_url", None)}))
        repository = TeeRepository(repository, [index_pusher])
    # repository.kuri_for IS the serving PathIndex — the TreeBook write-through fills it as content is filed.
    # The server resolves a kuri then reads it from the per-book store (make_store). The vcs resolver
    # serves `/<book>/vcs/<ref>/<path>` off the SAME held books (kilai worktrees/repos) — keyless; a book
    # that isn't a repo leaves every ref unresolved (404), so wiring it is safe for every deployment.
    from content.gitbook import VcsIndex
    server = ContentServer(make_store, repository, origin=config.serving_origin, vcs=VcsIndex(books))
    # the inventory book is itself a persisted TreeBook: the SAME lookup-path projection +
    # write-through that backs every other book carries its path→kuri + root_kuri, so the inventory
    # survives restart (resume from the index, or load from the chain-anchored root).
    inventory = index_factories.principal_book(Archiver(make_store(config.inventory_book_uuid), mnembook),
                                               channel_id=config.inventory_channel_id or 0,
                                               book_uuid=config.inventory_book_uuid,
                                               key=keyring.key_for(config.inventory_book_uuid),
                                               repository=repository, media_origin=config.serving_origin,
                                               chain_name=config.chain_name)
    # Phase 2c read-ACL: when a signature `verify` is provided, compose the index's resolve_principal hook
    # from the inventory read path (address -> its inventory channel -> the operator's principal ->
    # co-controlled addresses). The index assembler passes `stack.resolve_principal` to build_index_app.
    resolve_principal = None
    if verify is not None:
        from content.principal import make_resolve_principal
        resolve_principal = make_resolve_principal(
            principal_channel_of=mnembook.principal_channel_of,
            read_principal=inventory.read_principal, verify=verify)
    # KEY VAULT (opt-in): `vault_id=(who, deployment)` adds the structured vault keyring path to the
    # auto-persist set, so every `mint_book_key` ALSO lands the key in the single relocatable vault
    # (`content.vault`) alongside the workspace + backup paths — one more home, found deterministically.
    kp = tuple(keyring_paths or ())
    # FAIL-FAST name check: a generic-named keyring path (`keyring.json`) would otherwise pass founding's
    # presence guard and then blow up inside the FIRST mint's auto-persist — AFTER an extrinsic landed
    # (an on-chain book with an unpersisted key, the failure this gate exists to prevent). Refuse at
    # build time, where nothing has been signed yet and the operator can rename the file + env cleanly.
    from content.artifact_naming import require_locatable_name
    for _p in kp:
        require_locatable_name(_p, kind="keyring")
    if vault_id is not None:
        from content.vault import vault_path
        # Same shape as `Stack.save_keyring(vault=…)`, and for the same reason: a 3-tuple
        # `(who, deployment, identity)` scopes the auto-persisted vault keyring to ONE seat, so a second
        # operator on the same archive does not overwrite the first one's custody record. A 2-tuple keeps
        # the historical flat path.
        _v = tuple(vault_id)
        if len(_v) not in (2, 3):
            raise ValueError(f"vault_id takes (who, deployment) or (who, deployment, identity), got {vault_id!r}")
        (_who, _deployment), _ident = _v[:2], (_v[2] if len(_v) == 3 else None)
        kp = kp + (vault_path(who=_who, deployment=_deployment, purpose="keyring", ext="json",
                              identity=_ident),)
    return Stack(config=config, make_store=make_store, books=books, repository=repository, server=server,
                 mnembook=mnembook, inventory=inventory, outbox=outbox, resolve_principal=resolve_principal,
                 triage_agent=triage_agent, keyring=keyring, keyring_paths=kp,
                 durable_backend_factory=durable_backend_factory, pending_heads=pending_heads,
                 refresh_index_on_anchor=refresh_index_on_anchor, escrow=escrow)
