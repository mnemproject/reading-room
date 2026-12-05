"""Commit-manifest ↔ chain reconciliation — the async-drain trust check.

Async ingest files content locally + drains the arikuris to the chain in the background, so we need a way
to prove **none are missing**: the commit yObjs are the durable, content-addressed record of every kuri a
book PROMISES the chain, so we walk the commit chain to get the expected arikuri set and diff it against
what's actually anchored. Nothing is hand-listed — the manifest derives from the root.

`expected ⊇` { every commit's `documents[].kuri` (the content arikuris) + the commit's own kuri + its
`root_kuri` } — matching the arikuri invariant (content kuris + commit + root). `missing(expected, on_chain)`
== 0 means the chain holds everything the history promises.
"""
from __future__ import annotations

import json
from typing import Any, Iterable


def expected_arikuris(store: Any, head_commit_kuri: "str | None") -> set:
    """Walk the commit chain back from `head_commit_kuri` (via `previous_commit_kuri`) → the union of every
    commit's content kuris (`documents[].kuri`) + the commit's own kuri + its `root_kuri`. Stops if a commit
    isn't in the local store (synced elsewhere) — reconcile what we can prove. Cycle-guarded."""
    out: set = set()
    seen: set = set()
    k = head_commit_kuri
    while k and k not in seen:
        seen.add(k)
        try:
            commit = json.loads(bytes(store.get(k)))
        except Exception:  # noqa: BLE001 — commit yObj not in our store; stop the walk
            break
        out.add(k)
        if commit.get("root_kuri"):
            out.add(commit["root_kuri"])
        for d in commit.get("documents", []) or []:
            if d.get("kuri"):
                out.add(d["kuri"])
        k = commit.get("previous_commit_kuri")
    return out


def missing(expected: Iterable[str], on_chain: Iterable[str]) -> set:
    """The expected arikuris NOT yet anchored on-chain. Empty == fully reconciled (no kuri is missing)."""
    return set(expected) - set(on_chain)
