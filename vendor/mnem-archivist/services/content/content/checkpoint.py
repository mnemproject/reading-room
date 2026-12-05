"""Checkpoint anchoring — the content-layer core of channel-commit-policy rollout step 4.

Decouples "commit into the book" from "anchor to the chain": each write still produces a
committer-SIGNED commit yObj chained via `previous_commit_kuri`; the committer just doesn't call the
chain every time. This module owns the pure pieces, seams injected (store/repository/verify), so the
stack and the watcher share one implementation:

- **The trigger set** (`checkpoint_due`): `every_n_commits` / `every_seconds` /
  `max_unanchored_bytes`, read off the book's `/policy/commit` residue (`commit_policy.py`) —
  whichever fires first. The `>MaxArikurisPerCommit` leaf-union trigger and the policy-edit /
  explicit flushes are the caller's (the stack's) — they need chain constants or ordering the
  trigger math doesn't.
- **Pending-head signing** (`sign_pending_head` / `verify_pending_head`): the committer's signature
  over the record's canonical JSON (signature-field-absent — the commit-signing discipline), so a
  recovering process can refuse a forged tail head.
- **The pending walk** (`walk_pending_tail` / `verify_pending_tail`): crash recovery's shape — the
  CHAIN gives the trusted base (the anchored root/commit, re-read at finality, never local state);
  the STORE gives the tail, walked from the pending-head record back to the base with every commit's
  committer signature verified. Content-addressed ⇒ re-anchoring after a crash is idempotent.
- **The window union** (`window_batch_kuris`): which kuris ride the ONE checkpoint anchor — the
  per-granularity batch of every window commit, unioned oldest-first. Intermediate commits stay
  reachable via `previous_commit_kuri`; intermediate roots stay reachable-from-root — neither is
  individually attested (that's the point: chain writes drop to O(1/N)).
- **Lane-2 reconcile** (`reconcile_anchor`): the watcher's anchor-event duty under two heads —
  (a) anchor on serving history → flip finality markers + verify the anchored window vs the store;
  (b) anchor ahead of serving → burst catch-up (the store-direct-writer fallback);
  (c) anchor NOT on serving history → divergence: the chain wins unconditionally — rebuild the
  projection from the book at the anchored root, QUARANTINE the orphaned pending tail for audit.
- **The re-thresholded alarm** (`check_anchor_lag`): `serving_head > anchored_head` is *healthy* on
  a checkpointing channel; the alarm is lag past the channel's on-chain `max_anchor_lag` (blocks,
  measured finalized-head − anchored block), plus divergence, plus the existing
  `RefreshIntegrityError` on a bad anchored root.
"""
from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from typing import Any, Optional, Sequence

from .commit import verify_commit_signature
from .commit_policy import assemble_batch_kuris
from .index_refresh import RefreshIntegrityError, project_delta, refresh_tree
from .navigate import walk_tree_entries
from .store import ContentError
from .tree import canonical_json

ANCHOR_LAG_KIND = "anchor_lag"      # integrity-alarm kinds the checkpoint lane owns
DIVERGENCE_KIND = "divergence"


class PendingChainBroken(ContentError):
    """The pending tail cannot be trusted: a commit is unreadable, unsigned, signed by a
    non-committer, cyclic, or the walk never reaches the chain-anchored base. Recovery must STOP
    and surface this — serving an unverifiable tail would let a forged record smuggle content past
    the committer wall."""


# ---- pending-head record signing (the committer's self-attestation) ----

def _record_dict(record: Any) -> dict:
    return asdict(record) if is_dataclass(record) else dict(record)


def sign_pending_head(record: Any, signer: Any) -> tuple[str, str]:
    """`(signer_address, signature_hex)` over the record's canonical JSON WITHOUT its `signature`
    field (the `signer` field set to the signing address first, so identity is inside the envelope)
    — the same discipline as commit signing. `record` is the dataclass or a dict."""
    payload = _record_dict(record)
    payload.pop("signature", None)
    payload["signer"] = str(getattr(signer, "ss58_address"))
    sig = signer.sign(canonical_json(payload).encode("utf-8"))
    return payload["signer"], (sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig))


def verify_pending_head(record: Any, verify: Any) -> Optional[bool]:
    """Check a pending-head record's committer signature with an injected `verify(address,
    message_bytes, signature_hex) -> bool`. None when the record is unsigned (a caller that
    REQUIRES the signature treats None as failure)."""
    d = _record_dict(record)
    if not d.get("signature") or not d.get("signer"):
        return None
    payload = {k: v for k, v in d.items() if k != "signature"}
    return bool(verify(d["signer"], canonical_json(payload).encode("utf-8"), d["signature"]))


# ---- the trigger set ----

def checkpoint_due(checkpoint_cfg: Optional[dict], *, window_commits: int, window_bytes: int,
                   window_opened_at: float, now: float) -> Optional[str]:
    """Which checkpoint trigger (if any) says the open window must anchor NOW — the first of
    `every_n_commits` reached / `every_seconds` elapsed / `max_unanchored_bytes` exceeded, per the
    book's `/policy/commit` residue. An EMPTY window is never due (nothing to anchor). The
    leaf-union (>MaxArikurisPerCommit) and policy-edit/explicit flushes are caller-driven."""
    if window_commits <= 0:
        return None
    cp = checkpoint_cfg or {}
    if window_commits >= int(cp.get("every_n_commits") or 1):
        return "every_n_commits"
    if cp.get("every_seconds") and (now - float(window_opened_at)) >= float(cp["every_seconds"]):
        return "every_seconds"
    if cp.get("max_unanchored_bytes") and window_bytes >= int(cp["max_unanchored_bytes"]):
        return "max_unanchored_bytes"
    return None


# ---- the pending chain: walk, verify, union ----

def _commit_of(store: Any, kuri: str) -> Optional[dict]:
    try:
        return json.loads(bytes(store.get(kuri)).decode("utf-8"))
    except Exception:  # noqa: BLE001 — absent/undecodable: the caller names the failure
        return None


def walk_pending_tail(store: Any, *, head_kuri: str, base_commit_kuri: Optional[str],
                      max_walk: int = 10_000) -> list:
    """The pending tail as `[(kuri, commit), …]` OLDEST-FIRST: walk backward from `head_kuri` (the
    pending-head record's claim) via `previous_commit_kuri` until `base_commit_kuri` (the
    chain-anchored commit — EXCLUDED from the result), or clear to the first commit when the base is
    None (a book anchored never). Raises `PendingChainBroken` on an unreadable commit, a cycle, a
    walk past `max_walk`, or a tail that never reaches the base — the record and the chain disagree
    and nothing here may be trusted."""
    tail: list = []
    seen: set = set()
    kuri = head_kuri
    while kuri and kuri != base_commit_kuri:
        if kuri in seen:
            raise PendingChainBroken(f"pending chain cycles at {kuri}")
        if len(tail) >= max_walk:
            raise PendingChainBroken(
                f"pending chain from {head_kuri} exceeds {max_walk} commits without reaching the "
                f"anchored base {base_commit_kuri!r}")
        commit = _commit_of(store, kuri)
        if commit is None:
            raise PendingChainBroken(f"pending commit {kuri} unreadable from the store")
        seen.add(kuri)
        tail.append((kuri, commit))
        kuri = commit.get("previous_commit_kuri")
    if base_commit_kuri and kuri != base_commit_kuri:
        raise PendingChainBroken(
            f"pending chain from {head_kuri} ended without reaching the anchored base "
            f"{base_commit_kuri} — the record and the chain disagree")
    tail.reverse()
    return tail


def verify_pending_tail(tail: Sequence, *, committer: Optional[str], verify: Any) -> None:
    """Crash recovery's signature wall: every pending commit must be SIGNED by the channel's
    authorized committer, and the signature must verify (injected sr25519 `verify`). With
    `verify=None` only the signer-identity check runs (structural recovery — the content addresses
    still chain, but authenticity is unproven; callers that can verify, must)."""
    for kuri, commit in tail:
        signer = commit.get("signer")
        if committer and signer != committer:
            raise PendingChainBroken(
                f"pending commit {kuri} signed by {signer!r}, not the authorized committer "
                f"{committer!r}")
        if verify is not None:
            ok = verify_commit_signature(commit, verify)
            if ok is None:
                raise PendingChainBroken(f"pending commit {kuri} is unsigned — cannot recover a "
                                         f"tail the committer never attested")
            if not ok:
                raise PendingChainBroken(f"pending commit {kuri} carries a BAD signature")


def window_batch_kuris(tail: Sequence, *, channel_granularity: str,
                       policy: Optional[dict]) -> list:
    """The leaf union across the window — which kuris ride the ONE checkpoint anchor's `arikuris`:
    each window commit's per-granularity batch (`assemble_batch_kuris`, honoring `path_overrides`),
    unioned oldest-first. Intermediate commit/root kuris deliberately do NOT ride (reachable via
    `previous_commit_kuri` / from the final root)."""
    out: list = []
    seen: set = set()
    for _kuri, commit in tail:
        for k in assemble_batch_kuris(channel_granularity=channel_granularity, policy=policy,
                                      documents=commit.get("documents") or (),
                                      changed=commit.get("changed") or ()):
            if k not in seen:
                seen.add(k)
                out.append(k)
    return out


# ---- lane 2: the watcher's reconcile under two heads ----

def _walk_back(store: Any, head_kuri: Optional[str], *, stop_at: Optional[str],
               max_walk: int) -> tuple[list, bool]:
    """`([(kuri, commit), …] newest-first, reached_stop)` — tolerant backward walk: an unreadable
    commit or a cycle just ENDS the walk (classification degrades to 'diverged', which is the safe
    verdict — chain-wins), unlike the recovery walk which must hard-fail."""
    out: list = []
    seen: set = set()
    kuri = head_kuri
    while kuri and kuri != stop_at and len(out) < max_walk:
        if kuri in seen:
            return out, False
        commit = _commit_of(store, kuri)
        if commit is None:
            return out, False
        seen.add(kuri)
        out.append((kuri, commit))
        kuri = commit.get("previous_commit_kuri")
    return out, (kuri == stop_at and stop_at is not None)


def commit_landing_root(store: Any, head_kuri: Optional[str], root_kuri: str, *,
                        max_walk: int = 10_000) -> Optional[str]:
    """The newest commit at or behind `head_kuri` whose `root_kuri` is `root_kuri`, or None (not on
    that history within `max_walk`, or the walk hit an unreadable commit)."""
    commits, _ = _walk_back(store, head_kuri, stop_at=None, max_walk=max_walk)
    return next((k for k, c in commits if c.get("root_kuri") == root_kuri), None)


def classify_anchor(store: Any, *, serving_commit: Optional[str], anchored_commit: Optional[str],
                    max_walk: int = 10_000) -> str:
    """Where the just-anchored commit sits relative to the serving head:
    `current` (same commit) / `behind_serving` (on serving history — a healthy pending tail
    remains) / `ahead_of_serving` (serving is behind the chain — burst catch-up) / `diverged`
    (neither history contains the other — the committer revoked served-pending state)."""
    if not serving_commit or serving_commit == anchored_commit:
        return "current"
    _, found = _walk_back(store, serving_commit, stop_at=anchored_commit, max_walk=max_walk)
    if found:
        return "behind_serving"
    _, found = _walk_back(store, anchored_commit, stop_at=serving_commit, max_walk=max_walk)
    if found:
        return "ahead_of_serving"
    return "diverged"


def _verify_leaves(store: Any, root_kuri: str, leaf_kuris) -> None:
    missing = sorted({k for k in leaf_kuris if not store.has(k)})
    if missing:
        raise RefreshIntegrityError(
            f"anchored tree {root_kuri} references {len(missing)} leaf blob(s) absent from the "
            f"store (first: {missing[0]})", root_kuri=root_kuri, missing=missing,
            kind="missing_leaf")


def verify_anchor_window(store: Any, prev_anchored_root: Optional[str],
                         anchored_root: str, stats: Any = None) -> None:
    """The anchored-window store verification — the finality flip's integrity check, O(window
    delta): every leaf the window added must have durable bytes behind it (the same blind spot
    `refresh_tree(verify_leaves=True)` HEAD-checks, but WITHOUT touching the projection — under
    checkpointing the projection legitimately serves a newer pending root). Falls back to a
    wholesale walk when the previous anchored base is unknown/unreadable. Raises
    `RefreshIntegrityError` (the existing deterministic data-loss signal). `stats` (optional dict) is
    filled with `{"path", "leaf_heads"}` for the watcher's per-anchor metrics — diagnostic only."""
    if prev_anchored_root:
        leaves: set = set()
        try:
            project_delta(store, prev_anchored_root, anchored_root, collect_leaves=leaves)
            _verify_leaves(store, anchored_root, leaves)
            if stats is not None:
                stats.update(path="verify_window", leaf_heads=len(leaves))
            return
        except ContentError as e:
            if isinstance(e, RefreshIntegrityError):
                raise
            # base unreadable — verify the whole target tree instead
    try:
        entries = list(walk_tree_entries(store, anchored_root))
    except ContentError as e:
        raise RefreshIntegrityError(
            f"anchored tree {anchored_root} is unreadable from the store ({e})",
            root_kuri=anchored_root, kind="unreadable_tree") from e
    leaf_kuris = [kuri for kind, _p, kuri, _yt, _sz in entries if kind == "leaf"]
    _verify_leaves(store, anchored_root, leaf_kuris)
    if stats is not None:
        stats.update(path="verify_window_wholesale", leaf_heads=len(leaf_kuris))


def reconcile_anchor(store: Any, repository: Any, book_uuid: str, channel_id: int, *,
                     anchored_root: str, anchored_commit: Optional[str],
                     block_number: Optional[int] = None, at: float = 0.0,
                     max_walk: int = 10_000, stats: Any = None) -> dict:
    """Lane 2 — the anchor event's refresh, repurposed as RECONCILE (the two-head model). Returns
    `{"case": …, …}`; raises `RefreshIntegrityError` when the anchored state fails store
    verification (the caller alarms exactly as it does for a failed refresh today).

    Every refresh here is handed `anchored_commit`, so the rows it projects are stamped with the
    commit(s) that changed them (`index_refresh.refresh_tree`'s `commit`).

    - `catch_up`: no serving head recorded (legacy/cold book) or the anchor is AHEAD of serving —
      project the anchored root (the fallback lane for store-direct writers) and record both heads.
    - `finality_flip`: the anchor is ON serving history — verify the anchored window vs the store,
      flip the finality markers, leave the serving projection alone (`pending: True` when a pending
      tail remains ahead of it).
    - `diverged`: the anchor is on NEITHER history — the committer exercised the revocable zone.
      The chain wins, unconditionally: quarantine the orphaned pending tail (audit — reads were
      served off it), REBUILD the projection wholesale at the anchored root, reset both heads to
      the anchor, and raise the `divergence` integrity alarm (cleared by the operator after
      review, not by the next healthy refresh).
    - `head_unknown`: no `anchored_commit` was given, a serving head IS recorded, and no commit on the
      serving history landed `anchored_root`. Nothing is written: the caller retries once it can
      read the commit head (see below).

    AN UNNAMED ANCHORED COMMIT IS NOT A DIVERGENCE. `classify_anchor` cannot place a commit it is not
    given: walking back from "no commit" finds nothing, so a missing `anchored_commit` used to read
    as `diverged` on any book with a serving head. A failed head read (an RPC blip) then
    quarantined the book's history, rebuilt it wholesale with no stamp (every `changed_*` blanked),
    reset both heads to "", and raised an operator-only divergence alarm. Now the commit that landed
    `anchored_root` is looked up on the serving history (it is there whenever the anchor is
    current or behind serving), and when it is not there the outcome is `head_unknown`, never
    `diverged`."""
    two_headed = hasattr(repository, "book_heads")
    heads = repository.book_heads(book_uuid) if two_headed else None
    serving_commit = (heads or {}).get("serving_commit_kuri")

    if two_headed and serving_commit and not anchored_commit:
        anchored_commit = commit_landing_root(store, serving_commit, anchored_root, max_walk=max_walk)
        if anchored_commit is None:
            return {"case": "head_unknown"}

    if not two_headed:
        n = refresh_tree(store, repository, book_uuid, anchored_root, verify_leaves=True, stats=stats,
                         commit=anchored_commit or None)
        return {"case": "catch_up", "paths": n}

    rel = classify_anchor(store, serving_commit=serving_commit, anchored_commit=anchored_commit,
                          max_walk=max_walk) if serving_commit else "ahead_of_serving"

    if rel in ("current", "behind_serving"):
        verify_anchor_window(store, (heads or {}).get("anchored_root_kuri"), anchored_root, stats=stats)
        if rel == "current" and repository.root_kuri(book_uuid) != anchored_root:
            # serving == anchored but the projection drifted (a missed lane-1 write) — heal it
            refresh_tree(store, repository, book_uuid, anchored_root, verify_leaves=False, stats=stats,
                         commit=anchored_commit or None)
        repository.record_anchored_head(book_uuid, commit_kuri=anchored_commit or "",
                                        root_kuri=anchored_root, block_number=block_number, at=at)
        return {"case": "finality_flip", "pending": rel == "behind_serving"}

    if rel == "ahead_of_serving":
        n = refresh_tree(store, repository, book_uuid, anchored_root, verify_leaves=True, stats=stats,
                         commit=anchored_commit or None)
        if anchored_commit:
            repository.record_serving_head(book_uuid, commit_kuri=anchored_commit,
                                           root_kuri=anchored_root, at=at)
            repository.record_anchored_head(book_uuid, commit_kuri=anchored_commit,
                                            root_kuri=anchored_root, block_number=block_number,
                                            at=at)
        return {"case": "catch_up", "paths": n}

    # diverged — the chain wins. Quarantine first (the audit record of what was served), then
    # rebuild: walk the orphaned tail from the serving head back to the last agreed base.
    orphans, _ = _walk_back(store, serving_commit,
                            stop_at=(heads or {}).get("anchored_commit_kuri"), max_walk=max_walk)
    rows = [{"commit_kuri": k, "root_kuri": c.get("root_kuri") or "", "seq": c.get("seq") or 0}
            for k, c in reversed(orphans)]           # oldest-first for the auditor
    quarantined = repository.quarantine_pending_tail(
        book_uuid, rows, reason=f"divergence: chain anchored {anchored_commit or anchored_root} "
                                f"off the serving history (served-pending state revoked)", at=at)
    n = refresh_tree(store, repository, book_uuid, anchored_root, from_root=None,
                     commit=anchored_commit or None,
                     verify_leaves=True, stats=stats)   # from_root=None → wholesale: the chain's tree, whole
    repository.record_serving_head(book_uuid, commit_kuri=anchored_commit or "",
                                   root_kuri=anchored_root, at=at)
    repository.record_anchored_head(book_uuid, commit_kuri=anchored_commit or "",
                                    root_kuri=anchored_root, block_number=block_number, at=at)
    repository.raise_integrity_alarm(
        book_uuid=book_uuid, channel_id=int(channel_id), root_kuri=anchored_root,
        missing_kuri=serving_commit or "", kind=DIVERGENCE_KIND, at=at)
    return {"case": "diverged", "quarantined": quarantined, "paths": n}


def check_anchor_lag(repository: Any, *, book_uuid: str, channel_id: int,
                     max_anchor_lag: Optional[int], finalized_block: Optional[int],
                     at: float = 0.0) -> Optional[int]:
    """The re-thresholded staleness alarm: a pending tail (`serving != anchored`) is HEALTHY on a
    checkpointing channel — the alarm is the anchor running more than the channel's on-chain
    `max_anchor_lag` blocks behind the finalized head (the custodian's policing bound). Raises/
    clears the `anchor_lag` integrity alarm (kind-scoped — never touches data-loss alarms) and
    returns the lag when alarmed, None otherwise. No bound / no finality reading / never-anchored
    → nothing to measure (the divergence + verify lanes own those)."""
    heads = repository.book_heads(book_uuid) if hasattr(repository, "book_heads") else None
    if not heads:
        return None
    pending = heads.get("serving_commit_kuri") and (
        heads["serving_commit_kuri"] != heads.get("anchored_commit_kuri"))
    anchored_block = heads.get("anchored_block")
    if pending and max_anchor_lag is not None and finalized_block is not None \
            and anchored_block is not None:
        lag = int(finalized_block) - int(anchored_block)
        if lag > int(max_anchor_lag):
            repository.raise_integrity_alarm(
                book_uuid=book_uuid, channel_id=int(channel_id),
                root_kuri=heads.get("anchored_root_kuri") or "", missing_kuri="",
                kind=ANCHOR_LAG_KIND, at=at)
            return lag
    repository.clear_integrity_alarms(book_uuid, kind=ANCHOR_LAG_KIND)
    return None
