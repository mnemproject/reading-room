"""Databook — typed records over a TreeBook.

The generic record discipline every book kind shares: a book-local yType registry
(`/.ytypes/`, defined once and resolved local-first), strict-validated record leaves (the
single construction+validation gate), the `pending` leaf-delta changelog, and `anchor()` —
the commit that attests exactly what was filed. `physical.inventory.PrincipalBook` is this
class plus the inventory taxonomy; every other book kind (request, identity, catalog,
directory, an app's databook) is this class plus its own taxonomy — and a taxonomy arrives
as CONTENT (a fork of a template book), so this class stays type-agnostic by construction.

Extracted from `PrincipalBook` (the proven implementation) so the bookkeeping the delivery
sites and app modules were re-hand-rolling has ONE public home. The stakes are on-chain:
the anchor commit's `documents`/`leaf_kuris` are built from `self._pending`, and that
manifest is what `checkpoint.window_batch_kuris` feeds into the arikuris payload and what
`verify_book`/`reconcile` read back — a leaf missing from the changelog is never attested
and never noticed. Here the write verbs track their own deltas, so the omission has no
representation.

Write surface: `define_type` / `file_record` / `unfile_records` / `list_records` — plus `anchor`. Read
surface: `retrieve` / `read_record` / `read_public` / `list` / `walk` / `resolve` /
`has_path`. Reload surface: `resume` / `refresh` / `load`, with `_on_reload()` as the
subclass hook (PrincipalBook reseeds its asset index there).
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

from .acting import attributed


def _canon(yobj: dict) -> bytes:
    return json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode()


class UnanchoredRoot(RuntimeError):
    """`Databook.base_on_anchored` cannot base the session on a chain-anchored root (see its docstring)."""


class Databook:
    """A book of typed records: a `content.TreeBook` + the define/file/list discipline +
    the pending changelog + the anchor. Construct over an Archiver (duck-typed
    upload/retrieve/store; its `.mnembook` is the chain surface `anchor` drives)."""

    def __init__(self, archiver: Any, *, channel_id: int, book_uuid: str, key: bytes,
                 repository: Any = None):
        from content.treebook import TreeBook
        self.archiver = archiver
        self.channel_id = channel_id
        self.book_uuid = book_uuid
        self.key = key
        self.repository = repository            # the lookup-path index (write-through projection)
        self._tree = TreeBook(archiver, channel_id=channel_id, book_uuid=book_uuid,
                              repository=repository)
        self._pending: list[dict] = []              # leaf deltas filed since the last anchor (the commit's documents)
        self._anchored_folders: dict[str, str] = {} # folder path -> kuri at the last anchor (the changed-diff base)
        self._ensured = False                       # freshened to the anchored root this session?

    # ---- identity / read passthroughs ---------------------------------------------------------------

    @property
    def root_kuri(self) -> Optional[str]:
        """The whole-book version — None until the first write. Anchored on-chain only once
        `anchor()` runs (file a batch, anchor once)."""
        return self._tree.root_kuri

    @property
    def pending(self) -> tuple:
        """The leaf deltas filed since the last anchor — read-only; the write verbs maintain it."""
        return tuple(self._pending)

    def list(self, path: str = "/") -> list:
        return self._tree.list(path)

    def leaf_map(self) -> dict:
        """The in-memory `path → kuri` of every leaf at the current root (no store I/O) — a snapshot a caller
        can diff to see which leaves a write changed."""
        return self._tree.leaf_map()

    def walk(self):
        return self._tree.walk()

    def resolve(self, path: str) -> str:
        return self._tree.resolve(path)

    def has_path(self, path: str) -> bool:
        return self._tree.has_path(path)

    def retrieve(self, path: str) -> bytes:
        """The leaf's bytes, unsealed with the book key."""
        return self._tree.retrieve(path, key=self.key)

    def retrieve_leaf(self, leaf_kuri: str) -> bytes:
        """`retrieve` by the leaf's kuri rather than its path — no tree needed (see
        `TreeBook.retrieve_leaf`)."""
        return self._tree.retrieve_leaf(leaf_kuri, key=self.key)

    def read_record(self, path: str) -> dict:
        """A record leaf parsed back to its yObj (sealed leaves; use `read_public` for public ones)."""
        return json.loads(self.retrieve(path))

    def read_public(self, path: str) -> bytes:
        """A PUBLIC (plaintext) leaf's raw bytes — delivery payloads (keygrants, correspondence)
        are stored unsealed because their security is an INNER seal to the recipient's enc_key;
        `retrieve` would try to unseal plaintext and fail."""
        return self._tree.store.get(self._tree.resolve(path))

    # ---- the write verbs (the ONLY paths that file record leaves) ------------------------------------

    def define_type(self, type_doc: dict, *, signer: Any, if_absent: bool = True) -> Optional[dict]:
        """Register a book-local yType in `/.ytypes/<name>.ytype` and TRACK the leaf in the pending
        changelog. Returns the pending record `{path, kuri, change}` when a leaf was filed this call — it
        is ALREADY in `pending`, the return is informational. Does not anchor; batch with the record write.

        `if_absent=True` (default) is REGISTER-OR-UPGRADE, not register-if-missing: it files the doc when
        the book holds none AND when the book's copy is at an OLDER `$version` (`local_type_state`), and
        returns None when the book is already CURRENT or is AHEAD of this build. That upgrade is what lets
        a new property reach a book that was provisioned by an older build — without it, `file_record`'s
        strict validation (`additionalProperties: False`, resolved against the BOOK's own copy) rejects
        the first record carrying the new field on every pre-existing ledger. `if_absent=False` supersedes
        unconditionally (a deliberate re-definition, version-blind — including a DOWNGRADE, so use it only
        where you mean exactly that)."""
        from content.book_local_types import (TYPE_AHEAD, TYPE_CURRENT, TYPE_MAJOR_MISMATCH,
                                              define_local_type, local_type_path, local_type_state)
        from content.cascade import normalize_path
        self._ensure_current()
        name = type_doc.get("name")
        path = local_type_path(name)
        # TYPE_MAJOR_MISMATCH is hands-off like AHEAD: never auto-reconcile a non-additive (MAJOR) gap here.
        if if_absent and local_type_state(self._tree, type_doc, key=self.key) in (
                TYPE_CURRENT, TYPE_AHEAD, TYPE_MAJOR_MISMATCH):
            return None
        change = "modified" if self._tree.has_path(path) else "added"
        kuri = define_local_type(self._tree, type_doc, key=self.key, signer=signer)
        record = {"path": normalize_path(path), "kuri": kuri, "change": change}
        self._pending.append(record)
        return record

    @attributed
    def file_record(self, yobj: dict, path: str, *, signer: Any, ytype: Optional[str] = None,
                    public: bool = False, anchor: bool = False,
                    committed_at: Optional[str] = None) -> tuple:
        """Strict-validate `yobj` against the book-local resolver (the single gate — stamps
        `ytype_version` in place), file it at `path` (sealed by default; `public=True` stores
        plaintext for inner-sealed delivery payloads), and record the pending leaf. `path` is the
        caller's (flat, uuid-sharded, or date-sharded — one body serves every layout).
        `anchor=True` anchors immediately (requires `committed_at`); default is batch-then-anchor.
        Returns `(kuri, normalized_path)`."""
        from content.book_local_types import book_local_resolver
        from content.cascade import normalize_path, record_facts
        from content.schema import validate_yobj
        self._ensure_current()
        resolver, docs = book_local_resolver(self._tree, key=self.key), {}

        def load(name: str) -> dict:           # memoised, so the entry facts below re-read no type doc
            if name not in docs:
                docs[name] = resolver(name)
            return docs[name]

        validate_yobj(yobj, strict=True, require_schema=True, load=load)
        change = "modified" if self._tree.has_path(path) else "added"
        # The ENTRY FACTS from the SAME resolver the gate just walked, so the folder entry states the chain
        # the record was actually validated against — and no second resolution can disagree with it.
        # Edge targets are keyed-hashed under the book key (`self.key`); the leaf is filed under the
        # ancestry's head so the entry's `ytype` and `ytypes[0]` are one spelling.
        facts = record_facts(yobj, load, self.key)
        kuri = self._tree.file(path, _canon(yobj), key=self.key, signer=signer,
                               ytype=facts["ytypes"][0], public=public, facts=facts)
        self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
        if anchor:
            if committed_at is None:
                raise ValueError("file_record(anchor=True) needs committed_at")
            self.anchor(signer=signer, committed_at=committed_at)
        return kuri, normalize_path(path)

    def file_leaf(self, path: str, data: bytes, *, signer: Any, ytype: Optional[str] = None,
                  public: bool = False, anchor: bool = False,
                  committed_at: Optional[str] = None) -> tuple:
        """File OPAQUE BYTES as a leaf at `path` (sealed by default). Returns `(kuri, normalized_path)`.

        The counterpart to `file_record` for content that is NOT a yObj — a build log, a diff, a captured
        artifact. It exists because the alternative is worse: wrapping unbounded bytes in a record to get
        them into the book is exactly the inlining that makes a folder unlistable, and every caller that
        needed it was otherwise reaching past this class into `self._tree`.

        NO SCHEMA VALIDATION, deliberately — there is no schema for a log. That is also why it is a separate
        method rather than a flag on `file_record`: the validation gate is the whole point of that one, and a
        parameter that turns it off would make the gate optional at every call site."""
        from content.cascade import normalize_path
        self._ensure_current()
        change = "modified" if self._tree.has_path(path) else "added"
        kuri = self._tree.file(path, data, key=self.key, signer=signer,
                               **({"ytype": ytype} if ytype else {}), public=public)
        self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
        if anchor:
            if committed_at is None:
                raise ValueError("file_leaf(anchor=True) needs committed_at")
            self.anchor(signer=signer, committed_at=committed_at)
        return kuri, normalize_path(path)

    def unfile_records(self, paths: Any) -> tuple:
        """RETIRE the leaves at `paths` from the tree in ONE cascade and record a `"removed"` delta for
        each — the write verb that closes this class's only asymmetry. `anchor()` has ALWAYS had the
        consumer (`leaf_kuris` skips `change == "removed"`, and `build_commit`'s `documents` names
        `removed` as a change kind) but nothing here could ever PRODUCE one, so a removal had to reach
        around into `_tree` and hand-append to `_pending` — exactly the re-hand-rolled bookkeeping this
        class exists to end. Returns the pending records appended.

        TREE-MEMBERSHIP RETIREMENT ONLY (`TreeBook.unfile`'s contract): the sealed bytes stay in the
        store and every previously anchored root still reaches them, because each anchored root is a
        complete snapshot. Deleting content is deaccession — a separate, deliberate act.

        EVERY path is checked BEFORE any is removed, and that ordering is load-bearing rather than
        tidy: `TreeBook.apply_leaves` deletes from its leaf map as it walks the list and only cascades
        at the end, so a `NotInTree` raised on the fifth of six paths would leave the in-memory tree
        already missing four leaves while `root_kuri` still describes the tree that held them — a
        silently divergent book that the next write would cascade into a real root. Pre-checking makes
        a bad path a no-op instead.

        A leaf's kuri is captured BEFORE removal (it is what the `"removed"` delta must report, and
        after `apply_leaves` it is no longer resolvable). An empty `paths` is a no-op: no cascade, no
        delta, so the root does not move and `anchor()` still reports nothing to do."""
        from content.cascade import normalize_path
        from content.navigate import NotInTree
        ps = [normalize_path(p) for p in paths]
        if not ps:
            return ()
        self._ensure_current()
        kuris = {}
        for p in ps:
            if not self._tree.has_path(p):
                raise NotInTree(f"no leaf at {p} — nothing to unfile")
            kuris[p] = self._tree.resolve(p)
        self._tree.apply_leaves(remove=ps)
        records = [{"path": p, "kuri": kuris[p], "change": "removed"} for p in ps]
        self._pending.extend(records)
        return tuple(records)

    def list_records(self, folder: str, *, where: Optional[Callable[[dict], bool]] = None) -> list:
        """Every `.yobj` record under `/<folder>/` (path-sorted, decrypted), optionally filtered by
        `where(rec)`. Guards an empty/brand-new book (`NotInTree` -> `[]`) uniformly. Serves flat
        AND sharded folders identically (the prefix walk doesn't care about depth)."""
        from content.navigate import NotInTree
        self._ensure_current()
        prefix = f"/{folder}/"
        try:
            entries = sorted(self._tree.walk())
        except NotInTree:
            return []
        out = []
        for path, _kuri in entries:
            if path.startswith(prefix) and path.endswith(".yobj"):
                rec = json.loads(self._tree.retrieve(path, key=self.key))
                if where is None or where(rec):
                    out.append(rec)
        return out

    # ---- the anchor (commit + CAS custodian metadata) -------------------------------------------------

    def anchor(self, *, signer: Any, committed_at: str, from_root: Optional[str] = None,
               summary: Any = None) -> Optional[str]:
        """ANCHOR the book's current root on-chain — the batch commit (file N, anchor once) whose
        `documents`/`leaf_kuris` are built from the pending changelog this class maintains. No-op
        (None) when nothing is filed or the root is already anchored. `from_root` PINS the CAS base;
        the default reads the live root at CAS time —
        which can never halt, so an interleaved writer is silently clobbered; pin the base when a
        racer is possible. Pass `""` to pin an UNBORN book.

        `signer` REACHES THE COMMIT yObj, not just the extrinsic — and it did not used to. This method
        passed the signer only to `commit_root`, so the commit it wrote carried no `signer` and no
        `summary`: every commit on every book anchored through here was UNATTRIBUTED, while
        `stack.anchor_book` — the other path to the same shape of write — passed both. It surfaced when
        `path_history` reported `signer: None` for every version of a request-book leaf, which is a
        timeline nobody can be named in. `build_commit`'s own contract is that a signed commit is
        "attributable object-by-object with no database"; that only holds if the signer is handed to it.

        ⚠ THE COST, because it is real and it is not this method's alone. sr25519 signing is RANDOMIZED
        (measurably: five distinct signatures over identical bytes), so a signed commit yObj is not
        byte-identical when rebuilt. A re-driven anchor therefore `store.put`s a NEW commit blob and
        orphans the old one, where an unsigned one would have landed on the same kuri and been a no-op.
        `stable_commit_head` exists to make a re-drive byte-stable and its docstring claimed that
        outright; the claim was already only true of UNSIGNED commits, and `stack.anchor_book` has been
        signing all along. So this change makes the two paths agree rather than introducing a new hazard.

        TWO THINGS I FIRST GOT WRONG ABOUT THAT COST, corrected here rather than left as a comfortable
        estimate:
          * It is not "one blob per retry" in general. A write that SPLITS (`_split_commit_root`, which
            this method can reach — it passes `book_uuid`/`store` for exactly that) rebuilds k-1
            intermediates, and every one of them is signed too, so a partial-split re-drive stores k-1
            fresh blobs under new kuris. That file's own docstrings claimed byte-identical re-lands and
            have been corrected alongside this.
          * `sweep_orphans` does NOT collect them today. It has ZERO production callers — a test pins
            that fact deliberately — and when it is wired it keeps only what is reachable from an
            anchored root's tree closure, so commit yObjs survive a sweep only via `protect`. It cannot
            tell an orphaned commit from the live head unaided. So the orphan is a real, currently
            uncollected storage cost, not a swept one, and saying otherwise was the more comfortable
            claim rather than the true one.

        Nothing depends on a commit kuri being reproducible, which is what makes the cost storage-only:
        `checkpoint_flush` compares recorded `pending_heads` fields rather than rebuilding (and opens no
        window on this path), `verify_book` and `verify_pending_tail` read and verify rather than
        recompute, and `_split_commit_root`'s re-land tolerates a changed kuri.

        `summary` (optional) is the committer's account of the write — `build_commit` turns a string into
        `{"title": ...}` and passes a dict through. Without one a version's `title` is None, which is why
        the parameter exists here at all: attribution answers "who", and only the summary answers "what".
        """
        from content.commit import build_commit, canonical_json
        from content.commit_policy import policy_stamp
        from content.commit_root import (channel_commit_policy, commit_root, default_store_verify,
                                         stable_commit_head)

        self._ensure_current()   # never anchor an empty/stale fresh-process tree over the real book
        chain = self.archiver.mnembook
        tree = self._tree
        if tree.root_kuri is None:
            return None                                   # nothing filed yet
        from_root = from_root if from_root is not None else (   # pinned base, or (legacy) the live root
            chain.channel_custodian_metadata(self.channel_id) or "")
        if from_root == tree.root_kuri and not self._pending:
            return None                                   # already anchored at the current root
        # Chain off the STABLE head (skips leftover split intermediates) and stamp the channel policy
        # for parity with `stack.anchor_book`.
        head = stable_commit_head(chain, self.channel_id, tree.store)
        prev_commit = head or tree.last_commit_kuri
        prev_total = chain.channel_commit_size(self.channel_id)
        seq = self._next_anchor_seq(head)
        changed = [{"path": p, "kuri": k, "previous_kuri": self._anchored_folders.get(p)}
                   for p, k in tree.folder_kuris.items() if self._anchored_folders.get(p) != k]
        commit_yobj = build_commit(seq=seq, from_root=from_root or None, to_root=tree.root_kuri,
                                   previous_commit_kuri=prev_commit, documents=list(self._pending),
                                   changed=changed, size_bytes=tree.total_size,
                                   size_delta_bytes=tree.total_size - prev_total,
                                   committed_at=committed_at, book=self.book_uuid,
                                   signer=signer, summary=summary,
                                   policy=policy_stamp(channel_commit_policy(chain, self.channel_id)))
        commit_kuri = tree.store.put(canonical_json(commit_yobj).encode("utf-8"))
        # Attest the live leaves per policy; a "removed" delta has no live blob to attest.
        leaf_kuris = [d["kuri"] for d in self._pending if d.get("change") != "removed"]
        folder_kuris = [c["kuri"] for c in changed if c.get("kuri")]
        # VERIFY-AFTER-WRITE: never attest what the store can't serve.
        default_store_verify(tree.store, (*leaf_kuris, commit_kuri, tree.root_kuri))
        # THE single-commit tail (shared with every Stack anchor path): policy-aware, one lock-free
        # extrinsic on a v5+ chain, the locked legacy path only on pre-v5.
        commit_root(chain, self.channel_id, from_root=from_root, to_root=tree.root_kuri,
                    commit_kuri=commit_kuri, commit_size=tree.total_size, signer=signer,
                    leaf_kuris=leaf_kuris, folder_kuris=folder_kuris, book_uuid=self.book_uuid,
                    store=tree.store, verify=default_store_verify)
        tree.record_commit(commit_kuri, commit_yobj)
        from content.commit_root import note_anchored    # landed: no longer our UNANCHORED work
        # a NO-OP commit (root unchanged — pending entries re-filed identically) sits BESIDE the thread like a
        # split attestation: it must never become the observed head, or the next freshen reads a rewind
        note_anchored(tree._repository, self.book_uuid, tree.root_kuri, commit_kuri,
                      observe=(from_root or None) != tree.root_kuri)
        self._anchored_folders = dict(tree.folder_kuris)   # the new changed-diff base
        self._pending = []
        return commit_kuri

    def _next_anchor_seq(self, head_commit_kuri: Optional[str]) -> int:
        """The next commit's sequence: one past the on-chain head commit's `seq`, or 0 for the
        first anchor. Reads the head commit yObj from the store when present."""
        if not head_commit_kuri:
            return 0
        try:
            head = json.loads(self._tree.store.get(head_commit_kuri).decode("utf-8"))
            return int(head.get("seq", -1)) + 1
        except Exception:  # noqa: BLE001 — head not local/parseable -> fall back to a fresh sequence
            return 0

    # ---- restart / reload -----------------------------------------------------------------------------

    def _on_reload(self) -> None:
        """Subclass hook, fired after every tree reload (`resume`/`refresh`/`load`/the session
        freshen). PrincipalBook reseeds its asset index here; the base class needs nothing."""

    def _ensure_current(self) -> None:
        """Freshen the in-memory tree to the LATEST ANCHORED root before any write — so a write
        appends to the FULL book and `anchor`'s root contains everything (a fresh-process book
        starts EMPTY; filing onto it would orphan every previously-anchored leaf, and the CAS
        cannot catch it). Local repository projection first (same-node restart; includes
        not-yet-anchored local commits), then the on-chain custodian metadata (cross-machine).
        Runs once per session; a FAILED freshen is retried next call, never remembered as done.

        THE PROJECTION IS A PER-PROCESS CACHE, AND IT CAN BE BEHIND. On a multi-instance deployment (two
        warm server instances, each with its own in-memory repository) it holds whatever root
        THIS instance last saw, and another instance may have anchored past it since. This used to return
        as soon as `resume()` succeeded, never reading the chain, so a warm instance kept answering from
        its own stale root for its whole life (on a live deployment, a just-filed record read back as unfiled on
        the other instance). Now the chain is read every time and its root REPLACES
        the resumed root only on positive evidence that the resumed root is stale
        (`content.commit_root.freshen_verdict`: in the anchored history, or on a rewound thread). A root
        the chain never anchored — a pending tail, filed-not-anchored work — is kept. A chain read that
        raises propagates (and is retried next call), never a silent fallback to the projection."""
        if self._ensured:
            return
        self._ensured = True
        try:
            from content.commit_root import (freshen_lock, freshen_memo, freshen_verdict, read_chain_tip,
                                             tip_is_current)
            repo, chain = self._tree._repository, self.archiver.mnembook
            memo = freshen_memo(repo)
            tip = read_chain_tip(chain, self.channel_id, memo, self.book_uuid)   # chain I/O OUTSIDE the lock
            with freshen_lock(repo, self.book_uuid):     # one freshen per (repository, book) at a time
                resumed = self._tree.resume()            # local projection — read INSIDE the lock
                if not tip_is_current(memo, self.book_uuid, tip):
                    tip = read_chain_tip(chain, self.channel_id, memo, self.book_uuid)
                anchored, behind = freshen_verdict(
                    chain, self.channel_id, self._tree.store,
                    self._tree.root_kuri if resumed else None,
                    memo=memo, memo_key=self.book_uuid, tip=tip)
                if anchored and anchored != self._tree.root_kuri and (not resumed or behind):
                    self.load(anchored)                  # no projection, or a provably stale one
                elif resumed:
                    self._on_reload()
        except Exception:
            self._ensured = False   # a failed freshen must be RETRIED next call
            raise

    def base_on_anchored(self) -> dict:
        """Base this session on the root the CHAIN anchored — never on a local projection the chain never
        anchored. For a one-shot tool that decides FROM the book whether a write is needed (an "already
        exists" refusal, a "spec and live are in sync" report) and must not decide from a write that never
        landed.

        WHY THE FRESHEN IS NOT ENOUGH HERE. `_ensure_current` keeps a root the chain never anchored, on
        purpose: inside a long-lived writer that is a pending tail it will still anchor. But a write whose
        anchor FAILED leaves the same thing persisted, and the next process cannot tell the two apart (no
        provenance survives a restart — `freshen_verdict` LIMITS). On a live deployment a service-spec adopt
        failed at the anchor (a pool nonce refusal, 1014) after the projection already held the new root; the
        retry refused "a spec with that name already exists" and `diff` reported in sync, while the chain and
        the shared index had no `/service_config` folder at all.

        So: freshen, read the anchored root, and when the local root differs, LOAD the anchored one — which
        also writes it through to this process's LOCAL projection (a load reaches the local index only,
        `index_refresh.local_writer`), so the local cache stops claiming the unanchored root. A MIRROR (the
        shared/master index) that the failed write's tee already pushed to is NOT corrected here — a load
        must not push to it (unstamped rows, IX1b round 4); the book's next anchor re-projects it, or
        `ops/sync-index-projection.py push` reconciles it now. When the chain has anchored NOTHING for the
        book, the base is the EMPTY book: this session starts from an empty tree, and the next write's
        projection replaces the stale one. The set-aside root's leaves stay in the store; nothing on chain
        changes. Returns `{"anchored": <root or None>, "set_aside": <the unanchored local root, or None>}`.

        Refuses (`UnanchoredRoot`) rather than guess: with leaf changes filed THIS session and not anchored
        (anchor or `roll_back_to_anchored` first), and on a chain surface that cannot read the anchored root."""
        if self._pending:
            raise UnanchoredRoot(f"{len(self._pending)} change(s) filed this session on book {self.book_uuid} "
                                 "are not anchored — anchor them, or roll them back, first")
        self._ensure_current()
        read = getattr(self.archiver.mnembook, "channel_custodian_metadata", None)
        if read is None:
            raise UnanchoredRoot(f"cannot read the anchored root of book {self.book_uuid} (ch{self.channel_id}) "
                                 "from this chain surface")
        anchored = read(self.channel_id) or None
        local = self._tree.root_kuri
        if local == anchored:
            return {"anchored": anchored, "set_aside": None}
        if anchored is None:                     # the chain holds nothing: the truth is the empty book
            from content.treebook import TreeBook
            self._tree = TreeBook(self.archiver, channel_id=self.channel_id, book_uuid=self.book_uuid,
                                  repository=self.repository)
            self._anchored_folders = {}
            self._on_reload()
        else:
            self.load(anchored)
        self._ensured = True                     # the anchored root IS this session's base now
        return {"anchored": anchored, "set_aside": local}

    def roll_back_to_anchored(self) -> dict:
        """After a write whose anchor FAILED: drop this session's unanchored changes and return to the
        anchored root (`base_on_anchored`), so neither this process nor the persisted projection goes on
        claiming a root the chain never took. Safe when the anchor in fact landed (a transport error after
        send): the chain then holds the new root and that is the root loaded."""
        self._pending = []
        return self.base_on_anchored()

    def resume(self) -> bool:
        """Reload from the wired index repository's persisted `root_kuri`. True if it resumed.

        An EXPLICIT resume is the caller choosing the local projection as its base, on purpose — e.g.
        `share_folder` re-driving after a crash picks up its own unanchored vacate this way. So, like
        `refresh`, it marks the session ensured: a later `_ensure_current` must not second-guess the base
        the caller deliberately chose."""
        resumed = self._tree.resume()
        if resumed:
            self._ensured = True
            self._on_reload()
        return resumed

    def refresh(self) -> bool:
        """Re-read to the latest ANCHORED (chain-authoritative) root — for a long-lived reader whose
        tree may have been advanced by a DIFFERENT writer. Reloads only when the chain root moved."""
        read = getattr(self.archiver.mnembook, "channel_custodian_metadata", None)
        root = read(self.channel_id) if read else None
        # Mark ensured so a later `_ensure_current` does not reload a stale local projection over
        # the chain-authoritative root loaded here.
        self._ensured = True
        if root and root != self._tree.root_kuri:
            self.load(root)
            return True
        return False

    def load(self, root_kuri: str) -> None:
        """Reload from a `root_kuri` directly — the chain-anchored path: a node with no local index
        reconstructs the whole book from the on-chain root alone."""
        self._tree.load(root_kuri)
        self._on_reload()


__all__ = ["Databook", "UnanchoredRoot"]
