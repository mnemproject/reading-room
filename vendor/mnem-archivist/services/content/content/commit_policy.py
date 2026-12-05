"""The in-book `/policy/commit` yObj — the operational residue of the channel's commit policy.

The chain's `ChannelCommitPolicy` struct (granularity / authorized_committer / max_anchor_lag) is
the WALL; this yObj carries what the chain deliberately doesn't: checkpoint cadence (parameters,
operationally tuned, dispatch-unenforceable), client-side `path_overrides` for batch assembly, and
the PR workflow config. It lives IN the book it governs, at a well-known path, as a book-local
yType — so policy edits ride the book's own commit thread and are totally ordered with content
("which policy governed commit #47" has one answer), and a kilai clone carries its own policy
history. Bootstrap: no `/policy/commit` yet ⇒ `default_commit_policy()` (minimal declaration,
per-update anchoring).

The COMPOSITION RULE (client-enforced, the chain can't see cadence): a checkpoint window wider
than one commit (`every_n_commits > 1` or `every_seconds` set) requires the chain policy to name
an `authorized_committer` — two writers extending pending chains off-chain would fork with no wall
until anchor time. `validate_composition` is that refusal; `write_commit_policy` runs it before
filing.
"""
from __future__ import annotations

import json
from typing import Any, Optional, Sequence

from .book_local_types import define_local_type, local_type_path
from .navigate import NotInTree

COMMIT_POLICY_PATH = "/policy/commit"
COMMIT_POLICY_TYPE = "/ytypes/commit_policy/"   # book-local; graduate via YIP if it generalizes

GRANULARITIES = ("minimal", "content", "detailed")  # the in-book DECLARATION vocabulary (the chain
#                                                     enum is authoritative; "adhoc" is never declared —
#                                                     a legacy channel simply has no declaration)

# The book-local yType definition filed once per book (idempotent) before the first policy write.
COMMIT_POLICY_TYPE_DOC = {
    "name": "commit_policy",
    "label": "Commit policy",
    "description": "the book's commit-policy residue: granularity declaration, checkpoint cadence, "
                   "client-side path overrides, PR workflow config (chain struct is authoritative)",
    "inherits_from": ["/ytypes/base/"],
    "schema": {
        "type": "object",
        "properties": {
            "granularity": {"type": "string", "enum": list(GRANULARITIES),
                            "description": "declaration; the chain enum is authoritative"},
            "checkpoint": {
                "type": "object",
                "properties": {
                    "every_n_commits": {"type": "integer", "minimum": 1},
                    "every_seconds": {"type": ["integer", "null"], "minimum": 1},
                    "max_unanchored_bytes": {"type": ["integer", "null"], "minimum": 1},
                },
            },
            "path_overrides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["prefix", "granularity"],
                    "properties": {
                        "prefix": {"type": "string"},
                        "granularity": {"type": "string", "enum": list(GRANULARITIES)},
                    },
                },
            },
            "pr": {
                "type": "object",
                "properties": {
                    "request_book": {"type": "string"},
                    "auto_merge_fast_forward": {"type": "boolean"},
                },
            },
        },
    },
}


def default_commit_policy() -> dict:
    """The bootstrap policy for a book with no `/policy/commit` yet: `minimal` (cheapest, most
    private — the v6 default for new books) with per-update anchoring (checkpoint window 1)."""
    return {
        "granularity": "minimal",
        "checkpoint": {"every_n_commits": 1, "every_seconds": None, "max_unanchored_bytes": None},
        "path_overrides": [],
    }


def read_commit_policy(book: Any, *, key: bytes) -> dict:
    """The book's `/policy/commit` yObj, or `default_commit_policy()` when none is filed yet.
    Unknown/missing fields fall back to the defaults field-by-field, so a partial policy (an older
    writer) still reads whole."""
    try:
        raw = book.retrieve(COMMIT_POLICY_PATH, key=key)
    except (NotInTree, KeyError, FileNotFoundError):
        return default_commit_policy()
    policy = {**default_commit_policy(), **json.loads(raw)}
    policy["checkpoint"] = {**default_commit_policy()["checkpoint"], **(policy.get("checkpoint") or {})}
    return policy


def checkpoint_windowed(policy: dict) -> bool:
    """Whether this `/policy/commit` residue opens a checkpoint WINDOW wider than one commit
    (`every_n_commits > 1` or `every_seconds` set) — the condition that routes writes through the
    pending-chain pipeline (and that the composition rule gates on an on-chain committer).
    `max_unanchored_bytes` alone does NOT widen the window: with per-update anchoring nothing is
    ever unanchored, so the burst guard only means anything inside a real window."""
    cp = (policy or {}).get("checkpoint") or {}
    return (int(cp.get("every_n_commits") or 1) > 1) or bool(cp.get("every_seconds"))


def validate_composition(policy: dict, chain_policy: dict) -> None:
    """THE composition rule: a checkpoint window wider than one commit requires the CHAIN policy to
    name an `authorized_committer`. Raises ValueError — the client refuses to open a checkpoint
    window on an every-actant channel (two pending chains would fork with no wall until anchor)."""
    if checkpoint_windowed(policy) and not chain_policy.get("authorized_committer"):
        raise ValueError(
            "commit-policy composition rule: a checkpoint window (every_n_commits > 1 or "
            "every_seconds) requires the channel to have an authorized_committer on-chain — "
            "set one via set_channel_commit_policy (call 35) first; an every-actant channel "
            "must anchor per update.")


def write_commit_policy(book: Any, policy: dict, *, key: bytes, signer: Any,
                        chain_policy: dict) -> str:
    """Validate + file the policy at `/policy/commit` (defining the book-local yType first when the
    book doesn't carry it yet). Returns the filed leaf kuri. The CALLER anchors the book — and MUST
    do so immediately (flush-before-flip: the commit that lands a policy edit forces an anchor;
    that anchor is the boundary between old and new policy). `chain_policy` is the channel's
    on-chain `ChannelCommitPolicy` (the client reader's dict) for the composition rule."""
    merged = {**default_commit_policy(), **dict(policy)}
    merged["checkpoint"] = {**default_commit_policy()["checkpoint"], **(merged.get("checkpoint") or {})}
    if merged["granularity"] not in GRANULARITIES:
        raise ValueError(f"unknown granularity declaration {merged['granularity']!r} "
                         f"(want one of {GRANULARITIES})")
    for o in merged.get("path_overrides") or ():
        if o.get("granularity") not in GRANULARITIES:
            raise ValueError(f"path_override {o.get('prefix')!r} has unknown granularity "
                             f"{o.get('granularity')!r}")
    validate_composition(merged, chain_policy)
    # file_arikuri=False on BOTH leaves: standalone `add_arikuri` is rejected on Minimal/Content/
    # Detailed channels — the caller's anchor carries them (batch) or leaves them reachable-from-
    # root (thin), exactly like any other content under the v6 dispatch table.
    if not book.has_path(local_type_path("commit_policy")):
        define_local_type(book, COMMIT_POLICY_TYPE_DOC, key=key, signer=signer,
                          file_arikuri=False)
    return book.file(COMMIT_POLICY_PATH, json.dumps(merged).encode("utf-8"),
                     key=key, signer=signer, ytype=COMMIT_POLICY_TYPE, file_arikuri=False)


def policy_stamp(chain_policy: dict, book_policy: Optional[dict] = None) -> dict:
    """The per-commit POLICY STAMP (commit yType 2.3.0 / YIP-0020): the policy this commit is
    built under, recorded ON the commit — audit authority for history. Policies change
    mid-history; the stamp lets a verifier (including an offline kilai clone with no chain
    access) know which rules governed each commit without replaying the policy thread.

    `chain_policy` is the channel's `ChannelCommitPolicy` (the client reader's dict — the wall):
    `granularity` lowercases the chain enum; `write_model` derives from the
    `authorized_committer` Option (the Option IS the write-model enum — None = every_actant).
    `book_policy` is the in-book `/policy/commit` residue (the instruction) when the caller can
    read it (it needs the book key); omitted ⇒ the default per-update cadence (`checkpoint_n` 1
    — accurate for every anchor-per-call path)."""
    checkpoint = ((book_policy or {}).get("checkpoint") or {})
    return {
        "granularity": str(chain_policy.get("granularity") or "AdHoc").lower(),
        "checkpoint_n": int(checkpoint.get("every_n_commits") or 1),
        "write_model": ("single_committer" if chain_policy.get("authorized_committer")
                        else "every_actant"),
    }


def effective_granularity(path: str, channel_granularity: str, policy: Optional[dict]) -> str:
    """The granularity governing ONE path: the longest matching `path_overrides` prefix wins, else
    the channel's own tier. Client-side only — path strings never go on-chain; on-chain admission
    is always the channel-level enum."""
    base = channel_granularity.lower()
    best = None
    for o in ((policy or {}).get("path_overrides") or ()):
        prefix = o.get("prefix") or ""
        if path.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, o.get("granularity"))
    return (best[1] if best else base)


def assemble_batch_kuris(*, channel_granularity: str, policy: Optional[dict],
                         documents: Sequence[dict] = (), changed: Sequence[dict] = ()) -> list:
    """Granularity-driven BATCH ASSEMBLY (client-side): which
    kuris ride the commit extrinsic's `arikuris`.

    - `minimal`  → nothing rides (the plain call carries no batch at all — callers on a Minimal
      channel never reach assembly, but a per-path `minimal` override drops that leaf here);
    - `content`  → every changed LEAF (`documents[].kuri`, skipping `removed`) rides;
    - `detailed` → leaves + the changed FOLDER list-yObjs (`changed[].kuri`) ride;
    - `adhoc`    → the legacy shape: leaves ride (folder yObjs never did on adhoc channels).
    Per-path overrides adjust individual leaves/folders; the channel tier gates what is even
    admissible on-chain (an override can only narrow within it)."""
    out: list = []
    for d in documents:
        if d.get("change") == "removed" or not d.get("kuri"):
            continue
        eff = effective_granularity(d.get("path") or "", channel_granularity, policy)
        if eff in ("content", "detailed", "adhoc"):
            out.append(d["kuri"])
    if channel_granularity.lower() == "detailed":
        for c in changed:
            if not c.get("kuri"):
                continue
            if effective_granularity(c.get("path") or "", channel_granularity, policy) == "detailed":
                out.append(c["kuri"])
    seen: set = set()
    return [k for k in out if not (k in seen or seen.add(k))]
