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
import logging
from contextlib import ExitStack
from functools import partial
from typing import Any, Callable, Optional

from .acting import attributed, attributing


_LOG = logging.getLogger("mnem.content.databook")


def _folders_of(path: str) -> list:
    """Every folder above `path`, but the root."""
    parts = path.strip("/").split("/")[:-1]
    return ["/" + "/".join(parts[:i + 1]) for i in range(len(parts))]


def _canon(yobj: dict) -> bytes:
    return json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode()


class UnanchoredRoot(RuntimeError):
    """`Databook.base_on_anchored` cannot base the session on a chain-anchored root (see its docstring)."""


class ChangedOnBothSides(RuntimeError):
    """Another writer changed a record this save changes too, since this session read it. Nothing of this save was
    written; read the record again and decide afresh. `.paths` names the records."""

    def __init__(self, message: str, *, paths: tuple = ()) -> None:
        super().__init__(message)
        self.paths = tuple(paths)


#: How often one unpinned `anchor` starts over because another writer moved the book first.
ANCHOR_TRIES = 6


class Databook:
    """A book of typed records: a `content.TreeBook` + the define/file/list discipline +
    the pending changelog + the anchor. Construct over an Archiver (duck-typed
    upload/retrieve/store; its `.mnembook` is the chain surface `anchor` drives)."""

    def __init__(self, archiver: Any, *, channel_id: int, book_uuid: str, key: bytes,
                 repository: Any = None):
        self.archiver = archiver
        self.channel_id = channel_id
        self.book_uuid = book_uuid
        self.key = key
        self.repository = repository            # the lookup-path index (write-through projection)
        self._tree = self._new_tree()
        self._pending: list[dict] = []              # leaf deltas filed since the last anchor (the commit's documents)
        self._anchored_folders: dict[str, str] = {} # folder path -> kuri at the last anchor (the changed-diff base)
        self._ensured = False                       # freshened to the anchored root this session?
        # The ANCHORED root this session's tree was built on: "" for a book the chain holds nothing of, None while
        # unknown (nothing read yet, or a resumed projection nobody noted a base for: `_known_base`).
        self._base: Optional[str] = None
        # A resumed projection root and the root the chain held then (None: the chain could not be asked).
        self._unproven: Optional[tuple] = None
        # Saves sent since `_base` and not known to have landed: commit kuri -> (its root, the commit before it).
        self._submitted: dict[str, tuple] = {}
        # This process's last sight of the book's commit thread when `_base` was set: (how many it had seen, head).
        self._seen: tuple = (0, None)
        self._inexact = False                       # `_pending` may not name exactly what changed since `_base`

    def _new_tree(self) -> Any:
        """A tree over this book that notes its base on EVERY write, whichever verb made it: the write reaches the
        projection at once, and the session that saves it may be another one."""
        from content.treebook import TreeBook
        owner = self

        class NotedTree(TreeBook):
            def _recascade(self):
                result = super()._recascade()
                owner._note_base(self)
                return result
        return NotedTree(self.archiver, channel_id=self.channel_id, book_uuid=self.book_uuid,
                         repository=self.repository)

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

    def commit_carries_leaves(self, signer: Any) -> bool:
        """Does this book's commit itself put the leaves it saves on the chain, in its one extrinsic (an ad-hoc channel
        on a chain with the batch commit)? Then a caller that anchors in the same act needs no extrinsic per leaf
        (`file_records`, `define_type(file_arikuri=False)`): each waits a block, for what the commit writes anyway.
        Only for a `signer` with a write seat: a leaf of its own needs one, while the commit also takes a channel's
        custodian without a seat, and what the chain refused them before must not pass now."""
        from content.commit_root import batch_commit_capable
        chain, who = self.archiver.mnembook, getattr(signer, "ss58_address", None) or str(signer)
        return batch_commit_capable(chain, self.channel_id) and who in {str(a) for a in chain.channel_actants(self.channel_id)}

    def define_type(self, type_doc: dict, *, signer: Any, if_absent: bool = True,
                    file_arikuri: bool = True) -> Optional[dict]:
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
        where you mean exactly that). `file_arikuri=False` leaves
        the leaf to the anchor: only for a caller that anchors in the same act, where `commit_carries_leaves`."""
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
        kuri = define_local_type(self._tree, type_doc, key=self.key, signer=signer, file_arikuri=file_arikuri)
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

    def file_records(self, records: Any, *, signer: Any, public: bool = False) -> list:
        """`file_record` for MANY records that one anchor saves: `[(yobj, path), …]`, every one validated before
        any is recorded, the tree rebuilt ONCE. Where the commit carries its leaves nothing else is sent, so the CALLER
        ANCHORS in the same act; on another chain each leaf still goes out by itself. Returns the paths."""
        records = list(records)
        with ExitStack() as acting:                # each record is stamped as `file_record` stamps its one
            for yobj, _path in records:
                acting.enter_context(attributing(yobj, signer))
            return self._file_records(records, signer=signer, public=public)

    def _file_records(self, records: list, *, signer: Any, public: bool) -> list:
        from content.book_local_types import book_local_resolver
        from content.cascade import normalize_path, record_facts
        from content.schema import validate_yobj
        self._ensure_current()
        resolver, docs = book_local_resolver(self._tree, key=self.key), {}

        def load(name: str) -> dict:
            if name not in docs:
                docs[name] = resolver(name)
            return docs[name]

        checked = []
        for yobj, path in records:
            validate_yobj(yobj, strict=True, require_schema=True, load=load)
            checked.append((normalize_path(path), _canon(yobj), record_facts(yobj, load, self.key)))
        if not checked:
            return []
        put = self.archiver.archive if self.commit_carries_leaves(signer) else partial(self.archiver.upload, signer=signer)
        add = [(path, put(data, self.channel_id, key=self.key, public=public), facts["ytypes"][0], len(data), facts)
               for path, data, facts in checked]
        pending = [{"path": path, "kuri": kuri, "change": "modified" if self._tree.has_path(path) else "added"}
                   for path, kuri, *_ in add]
        self._tree.apply_leaves(add=add)
        self._pending.extend(pending)
        return [path for path, *_ in add]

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
        (None) when nothing is filed or the root is already anchored. `from_root` PINS the CAS base
        (`""` for an UNBORN book): when another writer moved the book, the chain refuses and the caller decides.

        THE DEFAULT saves from the root this session's tree was BUILT ON, never from whatever the chain holds by
        now (that passes the chain's compare and silently drops what others wrote meanwhile). When the chain has
        moved on, this session's changes are re-applied on top of the live book and the save starts over
        (`_replay_onto`). Only a commit history that reaches our base counts as moved on (`_news_since`): a node
        answering behind itself, or a rewound book, looks like others undoing our last save, so there the save
        names its own base and the chain's compare decides. A record changed on BOTH sides refuses with
        `ChangedOnBothSides`, and this session's changes are dropped so that they cannot ride along on a later
        save. Only paths are compared: a rule that spans records (a next free number) is not re-checked, so such
        a caller pins and re-derives. A save that LANDED and then raised still raises; the next one knows it landed.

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
        self._ensure_current()   # never anchor an empty/stale fresh-process tree over the real book
        if self._tree.root_kuri is None:
            return None                                   # nothing filed yet
        if from_root is not None:
            return self._anchor_from(from_root, signer=signer, committed_at=committed_at, summary=summary)
        base = self._known_base()
        if base == self._tree.root_kuri and not self._pending:
            return None                                   # nothing of ours to save, wherever the chain is by now
        read = self.archiver.mnembook.channel_custodian_metadata
        for attempt in range(ANCHOR_TRIES):
            # Looked into although the root is the same: a save of ours may have landed and been undone since, and so
            # may what another session of this process landed for us.
            if self._submitted or self._seen[0] != self._sight()[0] or (read(self.channel_id) or "") != base:
                news = self._news_since(base)
                if news is not None:
                    live, landed, carried = news
                    if landed is not None:
                        self._landed(landed)
                    if live != self._base or any(self._tree.has_path(p) and self._tree.resolve(p) == k
                                                 for p, k in carried):
                        self._replay_onto(self._base, live, carried)
                    base = live
            try:
                return self._anchor_from(base, signer=signer, committed_at=committed_at, summary=summary)
            except Exception:
                try:
                    news = self._news_since(base)
                except Exception:  # noqa: BLE001 — cannot tell why it failed: the save's own failure is reported
                    news = None
                if news is not None and news[1] is not None:
                    self._landed(news[1])                 # it landed, and then the call raised
                    raise
                if news is None or news[0] == base or attempt == ANCHOR_TRIES - 1:
                    raise                                 # a refusal of its own, or no tries left

    def _anchor_from(self, from_root: str, *, signer: Any, committed_at: str, summary: Any) -> Optional[str]:
        """One commit of this tree, on the CAS base `from_root`."""
        from content.commit import build_commit, canonical_json
        from content.commit_policy import policy_stamp
        from content.commit_root import (channel_commit_policy, commit_root, default_store_verify,
                                         stable_commit_head)

        chain = self.archiver.mnembook
        tree = self._tree
        # Against the pin, whatever base is known: the commit must name what an earlier session left in this tree, or
        # those leaves are in the saved root and never on the chain.
        if self._inexact and from_root != tree.root_kuri:
            self._pending = self._changelog(from_root, self._changes(from_root, tree.root_kuri))
            self._inexact = False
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
        self._submitted[commit_kuri] = (tree.root_kuri, prev_commit)      # before it is sent: it may land and still raise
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
        self._set_base(tree.root_kuri)
        self._note_base(tree, settled=True)
        return commit_kuri

    # ---- which anchored root this tree was built on ---------------------------------------------------

    def _set_base(self, base: Optional[str]) -> None:
        self._base, self._unproven, self._submitted, self._seen = base, None, {}, self._sight()

    def _sight(self) -> tuple:
        """What this process knows of the book's commit thread, without asking the chain: `(count, stable head)`. The
        count moves when any session or stack here lands or reads a newer commit."""
        from content.commit_root import freshen_memo
        memo = freshen_memo(self.repository) or {}
        return memo.get(("gen", self.book_uuid), 0), memo.get(("obs", self.book_uuid), (None,))[0]

    def _note_base(self, tree: Any, *, settled: bool = False) -> None:
        """Remember, beside this process's projection, which anchored root the unlanded tree in it was built on and
        which saves of it were sent: the next session resumes that tree. `settled` after a save landed: the note must
        not go on calling landed work unlanded, but another session's note about its own tree is left alone."""
        from content.commit_root import freshen_memo
        memo = freshen_memo(tree._repository)
        if memo is None or (settled and memo.get(("base", self.book_uuid), (tree.root_kuri,))[0] != tree.root_kuri):
            return
        if self._base is None:
            memo.pop(("base", self.book_uuid), None)
        else:
            memo[("base", self.book_uuid)] = (tree.root_kuri, self._base, dict(self._submitted))

    def _judge_resumed(self, anchored: Optional[str], behind: bool) -> None:
        """Set the base of the projection just resumed. At or behind the chain: it is an anchored root itself. Ahead
        of it, or not judged: what this process noted when it wrote it, else unproven (`_known_base`)."""
        from content.commit_root import freshen_memo
        resumed = self._tree.root_kuri
        if behind or resumed == anchored:
            return self._set_base(resumed)
        self._inexact = True
        noted = (freshen_memo(self._tree._repository) or {}).get(("base", self.book_uuid))
        if noted is not None and noted[0] == resumed:
            self._set_base(noted[1])
            self._submitted = dict(noted[2])
        else:
            self._set_base(None)
            self._unproven = (resumed, anchored or "")

    def _known_base(self) -> str:
        """The anchored root this tree was built on. A resumed projection nobody noted a base for (another process
        wrote it, or its commit history could not be read) counts as built on the root the chain held when it was
        resumed only when it merely ADDS to that root. If it lacks or alters something there, that may be this
        book's unlanded work or another writer's record it never saw: refused, never guessed."""
        if self._base is not None:
            return self._base
        if self._unproven is None:
            base = self.archiver.mnembook.channel_custodian_metadata(self.channel_id) or ""
        else:
            from content.commit_root import freshen_verdict
            resumed, base = self._unproven
            # Asked again: the chain or a commit may only have been unreadable when it was resumed.
            anchored, behind = freshen_verdict(self.archiver.mnembook, self.channel_id, self._tree.store, resumed)
            if behind or resumed == anchored:
                self._set_base(resumed)
                return resumed
            if base is None:
                base = anchored or ""
            if base and base != resumed:
                from content.treediff import ADDED, diff_trees
                odd = [c.path for c in diff_trees(self._tree.store, base, resumed, detect_renames=False)
                       if c.change != ADDED]
                if odd:
                    self._drop_and_refuse(
                        f"book {self.book_uuid} (ch{self.channel_id}): the local copy differs from the book the chain "
                        f"holds at {', '.join(sorted(odd)[:5])}, and which version it was written from is not known", odd)
        self._set_base(base)
        return base

    def _landed(self, root: str) -> None:
        """A save of ours is on the chain: what it carried is no longer pending."""
        self._set_base(root)
        self._note_base(self._tree, settled=True)
        if root == self._tree.root_kuri:
            self._pending = []
            self._anchored_folders = dict(self._tree.folder_kuris)
        else:
            self._inexact = True

    def _news_since(self, base: str) -> Optional[tuple]:
        """What landed since `base`: `(live root, root of our own save among it or None, the (path, kuri) pairs its
        commits filed)`. None when nothing did, or when that cannot be shown. HEAD FIRST, and the head commit must be
        the one that made the live root: a node that answers one of the two reads behind the other would show our last
        save undone."""
        from content.commit_root import BEHIND_WALK_MAX
        chain, store = self.archiver.mnembook, self._tree.store
        for _look in range(3):
            head = chain.channel_commit_head(self.channel_id)
            live = chain.channel_custodian_metadata(self.channel_id) or ""
            # What we look for beyond `base` can only be above these commits: a save of ours above the one it was
            # built on, another session's above the head this process knew when `_base` was set.
            ends = {before for _root, before in self._submitted.values()}
            # That head may be older than `base` (a refresh reads the root alone): then what lies above it happened
            # before this work was begun, and says nothing about it.
            shared = self._seen[0] != self._sight()[0]
            if shared and self._seen[1] and self._root_made_by(self._seen[1]) == base:
                ends.add(self._seen[1])
            if not head or not live or (live == base and not ends):
                return None
            moved, kuri, seen, carried = False, head, set(), set()
            while kuri and kuri not in seen and len(seen) < BEHIND_WALK_MAX:
                ends.discard(kuri)
                if not ends and (moved or live == base):
                    break
                seen.add(kuri)
                try:
                    c = json.loads(bytes(store.get(kuri)))
                except Exception as exc:  # noqa: BLE001 — not shown: the chain's compare decides
                    _LOG.warning("book %s: commit %s cannot be read (%s), so what changed since %s is not known",
                                 self.book_uuid, kuri, exc, base)
                    return None
                if kuri == head and c.get("root_kuri") != live:
                    kuri = None                           # the two reads straddle a save: look again
                    seen = None
                    break
                if kuri in self._submitted:
                    return live, self._submitted[kuri][0], carried
                if shared:                                # no other session here: nobody could have landed our work
                    carried |= {(d.get("path"), d.get("kuri")) for d in c.get("documents") or ()
                                if d.get("change") != "removed"}
                moved = moved or ((c.get("from_root_kuri") or "") == base and c.get("root_kuri") != base)
                kuri = c.get("previous_commit_kuri")
            if seen is None:
                continue
            if moved or live == base:
                return (live, None, carried) if seen else None
            _LOG.warning("book %s: its commit history from %s does not reach %s (%d read); reload the book before "
                         "saving again", self.book_uuid, head, base or "its first commit", len(seen))
            return None
        return None

    def _root_made_by(self, commit_kuri: str) -> Optional[str]:
        try:
            return json.loads(bytes(self._tree.store.get(commit_kuri))).get("root_kuri")
        except Exception:  # noqa: BLE001 — not known: the caller does without
            return None

    def _changes(self, base: str, to: str) -> dict:
        """path -> the Leaf now there, or None for a removed one: every leaf that differs between two roots."""
        from content.cascade import Leaf
        from content.navigate import walk_leaf_entries
        from content.treediff import REMOVED, diff_trees
        if to == base:
            return {}
        if not base:
            return {p: Leaf(path=p, kuri=k, ytype=t, size=n, **facts)
                    for p, k, t, n, facts in walk_leaf_entries(self._tree.store, to, facts=True)}
        return {c.path: None if c.change == REMOVED else
                Leaf(path=c.path, kuri=c.to_kuri, ytype=c.ytype, size=c.size, ytypes=c.ytypes, graph=c.graph)
                for c in diff_trees(self._tree.store, base, to, detect_renames=False)}

    def _changelog(self, base: str, changed: dict) -> list:
        """The changelog for exactly these changes since `base`: a record it holds for one of them stays as it was
        filed, and a change it does not name (an earlier session's work, resumed from the projection) is added."""
        from content.navigate import NotInTree, resolve
        out = [d for d in self._pending if d["path"] in changed]
        for p in sorted(changed.keys() - {d["path"] for d in out}):
            try:
                had = resolve(self._tree.store, base, p) if base else None
            except NotInTree:
                had = None
            leaf = changed[p]
            out.append({"path": p, "kuri": had if leaf is None else leaf.kuri,
                        "change": "removed" if leaf is None else "modified" if had else "added"})
        return out

    def _replay_onto(self, base: str, live: str, carried: Any = ()) -> None:
        """Re-apply what this tree changed since `base` on top of `live`, the root another writer landed. A change that
        is among `carried` (what the commits in between filed) has landed already, through another session that
        resumed it: whatever became of it since is not undone. Refuses with
        `ChangedOnBothSides` when both changed one record (or one made a folder where the other has a file), and then
        drops this session's changes. The merged tree is a NEW one, adopted only whole: a store that fails halfway
        leaves this session's tree, changelog and base as they were."""
        from content.cascade import facts_json

        where = f"book {self.book_uuid} (ch{self.channel_id})"
        if self._tree.mounts or self._tree._load_mounts(live):
            self._drop_and_refuse(f"{where} changed while this was being saved, and it holds grafted folders, which "
                                  "are not re-applied automatically", ())
        mine, theirs = self._changes(base, self._tree.root_kuri), self._changes(base, live)
        same = {p for p in mine.keys() & theirs.keys() if self._same_leaf(p, mine[p], theirs[p])}
        same |= {p for p, leaf in mine.items() if leaf is not None and (p, leaf.kuri) in carried}
        both = (mine.keys() & theirs.keys()) - same
        keep = {p: leaf for p, leaf in mine.items() if p not in same}
        merged = self._new_tree()
        if not both:
            merged._repository = None            # the first pass reaches the store only, never the projection
            merged.load(live)
            stay = merged.leaf_map().keys() - {p for p, leaf in keep.items() if leaf is None}
            folders = {f for p in stay for f in _folders_of(p)}
            both = {p for p, leaf in keep.items() if leaf is not None
                    and (p in folders or any(f in stay for f in _folders_of(p)))}
        if both:
            self._drop_and_refuse(f"{where}: another writer changed {', '.join(sorted(both)[:5])}"
                                  f"{' and more' if len(both) > 5 else ''} while this was being saved", both)
        pending = self._changelog(base, keep)
        edits = dict(add=[(l.path, l.kuri, l.ytype, l.size, facts_json(l)) for l in keep.values() if l is not None],
                     remove=[p for p, l in keep.items() if l is None])
        if keep:
            merged.apply_leaves(**edits)         # every new folder is in the store before the projection moves
        merged = self._new_tree()
        merged.load(live)
        folders_then = dict(merged.folder_kuris)
        old = (self._base, self._unproven, self._submitted, self._seen)
        self._set_base(live)                     # what the writes below note
        try:
            if keep:
                merged.apply_leaves(**edits)
        except BaseException:
            self._base, self._unproven, self._submitted, self._seen = old
            raise
        self._tree, self._pending, self._anchored_folders = merged, pending, folders_then
        self._on_reload()

    def _same_leaf(self, path: str, a: Any, b: Any) -> bool:
        """Whether two sides made the same change: the same address, or, for a type definition, the same words sealed
        twice (two sessions upgrading one type)."""
        if a is None or b is None:
            return a is b
        if a.kuri == b.kuri:
            return True
        if not path.startswith("/.ytypes/"):
            return False
        try:
            return self._tree.retrieve_leaf(a.kuri, key=self.key) == self._tree.retrieve_leaf(b.kuri, key=self.key)
        except Exception:  # noqa: BLE001 — a leaf that cannot be opened is not known to be the same
            return False

    def _drop_and_refuse(self, why: str, paths: Any) -> None:
        try:
            self.roll_back_to_anchored()
        except Exception:  # noqa: BLE001 — the refusal is what is reported
            _LOG.error("book %s: a refused save is still in the local projection; load the anchored root before "
                       "writing again", self.book_uuid)
        raise ChangedOnBothSides(f"{why}. Nothing of this save was written: read the book again and retry.",
                                 paths=tuple(sorted(paths)))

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
                    self._judge_resumed(anchored, False)
                    self._on_reload()
                else:
                    self._set_base(anchored or "")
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
            self._set_base(anchored or "")       # a save of ours that landed and then raised ends here too
            self._note_base(self._tree, settled=True)
            return {"anchored": anchored, "set_aside": None}
        if anchored is None:                     # the chain holds nothing: the truth is the empty book
            self._tree = self._new_tree()
            self._anchored_folders = {}
            self._set_base("")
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
            from content.commit_root import freshen_lock, freshen_memo, freshen_verdict
            repo, root = self._tree._repository, self._tree.root_kuri
            self._set_base(None)
            self._unproven = (root, None)
            self._inexact = True                # whether or not the chain answers below
            try:
                with freshen_lock(repo, self.book_uuid):
                    self._judge_resumed(*freshen_verdict(self.archiver.mnembook, self.channel_id, self._tree.store,
                                                         root, memo=freshen_memo(repo), memo_key=self.book_uuid))
            except Exception:  # noqa: BLE001 — a resume needs no chain; `_known_base` settles it at the save
                pass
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
        if not self._pending or (root and root == self._tree.root_kuri):
            self._set_base(root or "")
            self._note_base(self._tree, settled=True)
        return False

    def load(self, root_kuri: str) -> None:
        """Reload from a `root_kuri` directly — the chain-anchored path: a node with no local index
        reconstructs the whole book from the on-chain root alone."""
        self._tree.load(root_kuri)
        self._set_base(root_kuri)
        self._on_reload()


__all__ = ["ChangedOnBothSides", "Databook", "UnanchoredRoot"]
