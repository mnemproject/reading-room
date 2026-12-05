"""The O(commit) anchor read-view.

`anchor_actions` replays an action log onto a fully-loaded `TreeBook` — which pays two O(#folders) tree
walks (`TreeBook.load`) on every rebase and a full `cascade` on every attempt. `DeltaAnchorView` is the
O(commit) twin: it holds ONLY a `root_kuri` (no leaf map), answers replay's conflict/OCC questions by
reading the few folders ALONG the touched paths (`navigate.classify`), and advances the root with
`cascade_delta` (touched paths only). It is DELIBERATELY not a `TreeBook`: a half-populated `TreeBook`
silently resets the book (its `apply_leaves` re-cascades an empty leaf map), so the safe read-view
excludes `total_size`/`folder_kuris`/`walk`/`apply_leaves`/`file` STRUCTURALLY rather than by discipline.

The correctness contract (proven by the equivalence harness in `services/bootstrap/tests`): for the same
action log + same base root, `replay_delta` + `apply_delta` produce a BYTE-IDENTICAL on-chain root and
the identical commit-summary fields as the full `replay` + `TreeBook.apply_leaves` path. This module is
the read side; the commit/anchor side is `Stack.anchor_book_delta` / `Stack.anchor_actions_delta`.
"""
from __future__ import annotations

from typing import Any, Optional

from . import navigate
from .action_log import ADD, DELETE, MergeConflict, _final_intent
from .cascade import _parent, cascade_delta, leaf_of, normalize_path


class _Served:
    """A read-only store facade: the bytes a level's batch already fetched — and `ContentStore.read_batch`
    already verified — and everything else from the store itself. `navigate.children` asks it for exactly
    the folders it asked the batch for, so nothing is read twice."""

    def __init__(self, store: Any, held: dict) -> None:
        self._store = store
        self._held = held

    def get(self, kuri: str) -> bytes:
        data = self._held.get(kuri)
        return data if data is not None else self._store.get(kuri)


class DeltaAnchorView:
    """A store-backed read-view of one book at one `root_kuri`, plus `apply_delta` (→ `cascade_delta`).

    Holds `(store, root_kuri, channel_id, book_uuid)` — NEVER a leaf map. `attach(root)` (the constructor,
    or `reattach` on a rebase) points it at a root without walking the tree; `apply_delta(add, remove)`
    advances `root_kuri` via `cascade_delta` and returns the full `CascadeResult`.

    THE READ CACHE is ONE `folder-kuri → children` dict shared by everything this view does in a pass:
    `classify`'s per-path walks AND the `cascade_delta` walk `apply_delta` runs after them. Before it was
    shared, a window read every touched folder TWICE — once to answer replay's conflict/OCC questions,
    once to rebuild it — which at N=1000 was roughly half the window's object ops.

    Sharing it is safe unconditionally, and not by convention: the key is a KURI, a content address, so an
    entry IS the bytes it names — a premise ENFORCED by `ContentStore.get`, which re-hashes on every read
    and raises on a mismatch (`store.py:250-252`), so it holds for a `ContentStore` and not merely by
    convention. A moved tree means different kuris, never different contents under the same one, so no
    root, rebase or write can make an entry stale. Both clears (`reattach`, `apply_delta`)
    are therefore memory bounds on a dict whose stale entries can only be dead weight — NOT correctness
    gates, and neither may be read as evidence that sharing an entry is unsafe."""

    def __init__(self, store: Any, root_kuri: Optional[str], *, channel_id: int, book_uuid: str):
        self.store = store
        self.channel_id = channel_id
        self.book_uuid = book_uuid
        self._root_kuri = root_kuri
        self._cache: dict[str, Any] = {}
        #: The writes of the last `apply_delta(flush=False)`, for the caller to flush — see `apply_delta`.
        self.pending_writes: Any = None
        #: `{kuri: bytes}` of what `prefetch_touched` read for the ANCHOR rather than the walk — the chain's
        #: head commit — verified by the batch that read it; `Stack.anchor_book_delta` reads it from here.
        self.fetched: dict = {}

    @property
    def root_kuri(self) -> Optional[str]:
        return self._root_kuri

    def reattach(self, root_kuri: Optional[str]) -> None:
        """Point the view at a new root (a rebase to another writer's landed root). Drops the read cache:

        (This replaces a docstring that said previously-read folders "may be stale". That was imprecise
        about its own mechanism and misled a reviewer into believing the clear was a correctness gate.)
        the tree moved, so its kuri-keyed entries are for folders the new root does not reference — dead
        weight, not stale data (see the class docstring). NO walk: O(1)."""
        self._root_kuri = root_kuri
        self._cache = {}

    def classify(self, path: str):
        """`navigate.classify` against the current root, sharing this pass's folder-children cache."""
        if self._root_kuri is None:
            return ("absent", None, normalize_path(path))
        return navigate.classify(self.store, self._root_kuri, path, cache=self._cache)

    def prefetch_touched(self, paths: Any, *, workers: int = 8, head: Optional[str] = None) -> int:
        """Read every folder on the touched paths into this pass's cache, LEVEL BY LEVEL, authorizing each
        level's reads in ONE round trip. Returns how many folders it read.

        **MEASURED: dozens of single `/authorize-request` calls in one two-action commit** on a client app's
        lane, each paired with its gateway GET — because `replay_delta` walks each path with
        `navigate.classify`, which reads one folder at a time and so can never name the next one in
        advance. A level-order walk can: every folder at depth d is named by the folders at depth d−1.
        So each level is ONE `store.read_batch` where the store batches (a book grant over a media server
        holding the bytes — no authorization per object at all), then one `store.prefetch` (one
        `/authorize-batch` on a gateway) for whatever the batch did not serve, then those reads —
        concurrently, since reads carry no ordering invariant (unlike writes; see
        `store.DeferredWrites`). `replay_delta` and `cascade_delta` then find every touched folder in the
        shared cache and read nothing.

        Reads exactly the folders `classify` would: each path's PARENT chain from the root, stopping where
        a segment is absent or is a file leaf (replay then decides what that means, as before). Nothing
        off those chains is touched, so this adds no read the delta was not already going to make.

        **`head`: THE CHAIN'S COMMIT HEAD, READ WITH THE ROOT.** A level-order walk is still one
        round trip per level of the tree — five on a journal Store (`/`, `/journal`, `/journal/<actant>`,
        `…/YYYY-MM`, `…/DD`), measured 1.97 s on the live lane. The anchor reads the head commit anyway
        (its `seq`, the split-intermediate walk), so it rides in the ROOT's batch, and its `changed[]` —
        the folders the last commit moved, with their kuris in the tree it left — names, AHEAD of the walk,
        every folder on a touched chain the last commit also touched. Those ride in the NEXT level's
        batch. A Store usually touches the paths the one before it did (the same day, actant, facet), so
        the walk then finds every deeper level already fetched: two round trips instead of one per level.

        A PREDICTION, NEVER AN ANSWER. It is used only when the head commit's `root_kuri` IS this view's
        root, and a predicted object is only ever used when the walk reaches it — when a folder the walk
        read NAMES that kuri — so a wrong or hostile `changed[]` costs bytes, never a folder the tree does
        not hold (every object is verified against its kuri by `read_batch`). Predictions are fetched ONLY
        in a level's batch, never one by one, so a store without a batch reads exactly what it read
        before. The head's bytes are kept in `fetched` for the anchor, which then does not read it again."""
        from concurrent.futures import ThreadPoolExecutor

        from .navigate import _leaf_segment

        if self._root_kuri is None:
            return 0
        chains = []
        for p in paths:
            segs = [s for s in normalize_path(p).strip("/").split("/") if s]
            chains.append(segs[:-1])                         # the FOLDERS above the leaf
        frontier: dict = {self._root_kuri: [(c, 0) for c in chains]}
        extra = [head] if head and head not in self.fetched else []
        ahead: dict = {}           # kuri -> verified bytes, fetched before the level that names them
        predicted: list = []       # kuris to ask for in the NEXT level's batch
        read = 0
        while frontier:
            need = [k for k in frontier if k not in self._cache]
            ask = [k for k in dict.fromkeys(need + predicted + extra) if k not in ahead and k not in self._cache]
            predicted = []
            if ask:
                # **THE LEVEL IN ONE REQUEST FIRST, THEN AUTHORIZE ONLY WHAT IT DID NOT SERVE.** Where the
                # store batches (a gateway holding a book grant, over a media server that holds the bytes)
                # the whole level is one verified POST and needs no per-object authorization at all. The
                # per-object mints this used to pay for every level were never even used: a read takes the
                # book grant FIRST (`HttpGatewayBackend._grant`). Measured on a client app's lane, a small
                # window of mixed records spent many `/authorize-batch` calls and tens of seconds on grants
                # nothing read with. Whatever the batch does not return — no grant, a media server without the
                # bytes, a store with no batch at all — is authorized and read exactly as before.
                ahead.update(self._read_level(ask))
            if extra:
                got = ahead.pop(extra[0], None)
                if got is not None:
                    self.fetched[extra[0]] = got
                    predicted = self._predicted(got, chains)
                extra = []
            if need:
                rest = [k for k in need if k not in ahead]
                if rest:
                    self.store.prefetch(rest)                # ONE authorization round trip for the rest
                src = _Served(self.store, ahead)
                if len(need) == 1 or workers <= 1:
                    got = [navigate.children(src, k) for k in need]
                else:
                    with ThreadPoolExecutor(max_workers=min(workers, len(need))) as pool:
                        got = list(pool.map(lambda k: navigate.children(src, k), need))
                self._cache.update(zip(need, got))
                read += len(need)
            nxt: dict = {}
            for kuri, walking in frontier.items():
                kids = {_leaf_segment(c.label): c for c in self._cache[kuri]}
                for chain, i in walking:
                    if i >= len(chain):
                        continue
                    child = kids.get(chain[i])
                    if child is None or not child.is_folder or child.kuri is None:
                        continue                             # absent, or a leaf in the way: replay decides
                    nxt.setdefault(child.kuri, []).append((chain, i + 1))
            frontier = nxt
        return read

    def _predicted(self, head_bytes: bytes, chains: list) -> list:
        """The kuris a head commit's `changed[]` gives for folders on the touched `chains` (below the root),
        when that commit left THIS view's root — else none. See `prefetch_touched`: a prediction only."""
        import json as _json
        try:
            commit = _json.loads(bytes(head_bytes).decode("utf-8"))
        except Exception:  # noqa: BLE001 — not a commit yObj we can read: no prediction, nothing else
            return []
        if not isinstance(commit, dict) or commit.get("root_kuri") != self._root_kuri:
            return []
        on_chain = {"/" + "/".join(segs[:i]) for segs in chains for i in range(1, len(segs) + 1)}
        return [e["kuri"] for e in (commit.get("changed") or ())
                if isinstance(e, dict) and e.get("path") in on_chain and isinstance(e.get("kuri"), str)
                and e["kuri"] not in self._cache]

    def _read_level(self, kuris: list) -> dict:
        """`{kuri: bytes}` for what the store could serve in ONE batch — verified by `ContentStore.read_batch`
        with the store's own hasher. `{}` for a store without the seam, or a batch that failed: the caller
        then reads those kuris one at a time, which is what it did before this existed."""
        batch = getattr(self.store, "read_batch", None)
        if not callable(batch):
            return {}
        try:
            return dict(batch(kuris) or {})
        except Exception:  # noqa: BLE001 — a batch is a transport optimisation; per-object is the answer
            return {}

    def leaf_kuri_at(self, path: str) -> Optional[str]:
        """The content kuri of the FILE leaf at `path`, or None if `path` is not a leaf (absent, a folder,
        or under a leaf) — the per-path substitute for `book._leaves.get(path).kuri` that `replay` reads."""
        kind, kuri, _ = self.classify(path)
        return kuri if kind == "leaf" else None

    def apply_delta(self, add: Any, remove: Any, *, flush: bool = True):
        """Advance the root by `cascade_delta` (touched paths only). `add` = `(path, kuri, ytype, size)`
        tuples, `remove` = paths. Returns the full `CascadeResult` (root_kuri, folder_kuris, size_delta,
        prior_folder_kuris, pruned); sets `self._root_kuri` and drops the read cache.

        The cascade walk reads the SAME touched folders `replay_delta` just read, so it is handed the same
        cache rather than re-fetching all of them — see the class docstring for why that is sound."""
        changed = [leaf_of(t) for t in add]            # 4-tuples, or 5 carrying the entry facts
        # THE REBUILT FOLDERS ARE WRITTEN AS ONE BATCH, NOT ONE AT A TIME (see `store.DeferredWrites`):
        # one `/authorize-write-batch` for all of them and concurrent PUTs, instead of an authorization
        # round trip and a sequential PUT per folder. Flushed BEFORE returning, so every object the new
        # root references is durable before anything can anchor it — push-before-anchor, unchanged.
        from .store import DeferredWrites
        writes = DeferredWrites(self.store)
        result = cascade_delta(self._root_kuri, writes, changed=changed, removed=list(remove),
                               folder_cache=self._cache)
        if flush:
            writes.flush()
        else:
            # THE CALLER FLUSHES, together with whatever it builds on this result — `anchor_book_delta`
            # adds the commit yObj, so a commit is ONE write authorization and one ordered flush. Until
            # then these objects exist only in `pending_writes`; nothing may be anchored before its flush.
            self.pending_writes = writes
        self._root_kuri = result.root_kuri
        self._cache = {}
        return result


def replay_delta(log: Any, view: DeltaAnchorView, *, rejected: Optional[list] = None) -> dict:
    """The O(commit) twin of `content.action_log.replay`: compute the leaf delta + commit `documents`
    for `log` against `view`'s current root, reading only the folders along the touched paths — NEVER a
    full leaf map. Returns `{"add": [...], "remove": [...], "documents": [...]}`; the caller feeds
    `add`/`remove` to `view.apply_delta`. Byte-for-byte equivalent to `replay` on well-formed bases (the
    equivalence harness pins this): same coalescing, same `MergeConflict` cases, same OCC compare-and-swap,
    same converged no-ops, same `documents` order.

    The one structural difference from `replay`: current state is read per-path from the tree (`view.
    classify`) instead of `book._leaves`, and the type-conflict checks run against the EFFECTIVE base (the
    tree minus THIS log's own removes) — computed here, not held in memory — so a log that deletes the last
    leaf under a folder and adds at the freed path is one legitimate write, exactly as in `replay`."""
    intent = _final_intent(log.actions)

    # DELETE pass — mirrors replay's: converged-delete no-op, delete-vs-modify MergeConflict on the pinned
    # leaf. `leaf_kuri_at` is None for an absent path AND for a path that is a folder / under a leaf — the
    # same set `replay` skips (its `current` holds leaves only).
    removes: list = []
    documents: list = []
    for path, a in sorted(intent.items()):
        if a.kind != DELETE:
            continue
        cur = view.leaf_kuri_at(path)
        if cur is None:
            continue                                              # converged: nothing (a leaf) to delete
        if a.leaf_kuri and cur != a.leaf_kuri:
            raise MergeConflict(f"delete-vs-modify conflict at {path!r}: the leaf changed on the "
                                f"rebased base since the delete was recorded — reconcile by hand "
                                f"(or via a pull_request); a replay never silently picks a winner")
        removes.append(path)
        documents.append({"path": path, "kuri": cur, "change": "removed"})
    removeset = set(removes)

    # ADD pass — checks against the EFFECTIVE base (tree minus `removeset`), in sorted-path order.
    adds: list = []
    for path, a in sorted(intent.items()):
        if a.kind != ADD:
            continue
        kind, khuri, hit = view.classify(path)
        # (b) path is now a FOLDER — but only a CONFLICT if that folder still holds a leaf AFTER this
        # log's removes (an emptied folder is gone in the effective base → the path is free).
        if kind == "folder" and _folder_survives(view, khuri, removeset):
            raise MergeConflict(f"type conflict replaying add at {path!r}: the path is now a FOLDER "
                                f"on the rebased base — reconcile by hand (or via a pull_request); "
                                f"a replay never silently picks a winner")
        # (a) a strict ANCESTOR is a leaf — a conflict unless this log removed that ancestor leaf.
        if kind == "under_leaf" and hit not in removeset:
            raise MergeConflict(f"type conflict replaying add at {path!r}: ancestor {hit!r} "
                                f"is now a LEAF on the rebased base — reconcile by hand (or via "
                                f"a pull_request); a replay never silently picks a winner")
        eff = None if path in removeset else view.leaf_kuri_at(path)
        if eff == a.leaf_kuri:
            continue                                              # converged: identical leaf already there
        if a.base_kuri and eff != a.base_kuri:
            # OCC compare-and-swap: computed from `base_kuri`, but the leaf moved on the rebased base →
            # STALE. First-writer-wins: drop it (or raise if the caller didn't opt into drop-and-continue).
            if rejected is None:
                raise MergeConflict(
                    f"stale-base update at {path!r}: expected base {a.base_kuri}, found "
                    f"{eff!r} on the rebased base — a concurrent write landed first")
            rejected.append(a)
            continue
        adds.append(a.add_tuple(path))
        documents.append({"path": path, "kuri": a.content_kuri or a.leaf_kuri,
                          "change": "modified" if eff else "added"})
    return {"add": adds, "remove": removes, "documents": documents}


def _folder_survives(view: DeltaAnchorView, folder_kuri: str, removeset: set) -> bool:
    """Does the folder at `folder_kuri` still hold ≥1 leaf AFTER `removeset` is applied? A folder with no
    removed descendant trivially survives (short-circuit — no walk); only a folder that this log emptied
    (or partially emptied) needs the bounded subtree walk. Mirrors `replay`'s `folders` set membership
    (an ancestor-folder of an EFFECTIVE leaf), computed lazily instead of from a full leaf map."""
    if not removeset:
        return True                                               # nothing removed → the folder keeps its leaves
    for lp, _k, _yt, _sz in navigate.walk_leaf_entries(view.store, folder_kuri):
        if lp not in removeset:
            return True                                           # a surviving leaf → the folder survives
    return False                                                  # every leaf under it was removed → emptied
