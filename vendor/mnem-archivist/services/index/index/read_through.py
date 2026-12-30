"""A READ-THROUGH view over an index Repository: reads delegate to the wrapped (shared, master)
repository; every WRITE is a silent no-op.

WHY THIS EXISTS. A `Stack` whose repository IS the deployment's shared index (the managed Datastore
one) turns an innocent READ into a destructive write: `TreeBook.load` ends with an unconditional
`_write_through` → `put_book`, and `DatastoreRepository.put_book` is a whole-book DELETE-then-reinsert.
So a read-only ops command (`kilai pr list`, a whoami read) would delete-and-reinsert the PUBLIC index
one entity at a time from a laptop — a Ctrl-C mid-way leaves the deployment's index truncated. That is
strictly worse than the stale-local-cache hazard the shared-index move set out to remove.

The fix that keeps the "one common index, no local cache" model AND is safe: read the shared index,
never write it on load. The real projection update still flows through the R3-authorized door
(`content.index_sync.RemoteIndexRepository`, actant-gated + audited) on push — see `ops/kilai.py`'s
`_sync_projection`. The write-through on load is a FOLLOWER-node convenience (a node keeping its OWN
sqlite fresh); when the repository is the master it is pure hazard, so here it is inert.

POSTURE — fail loud on the unclassified. Reads are an explicit allowlist (delegated); writes are an
explicit denylist (no-op — and `put_book`/`refresh_paths`/`remove_book` MUST no-op rather than raise,
because `TreeBook.load` calls them without a try). Any method in NEITHER set raises: a new repository
method must be deliberately classified read-or-write, because the failure modes are asymmetric — a
mis-delegated new WRITE silently mutates the production index (data loss), while a mis-blocked new READ
raises in a test. Loud-and-caught beats silent-and-destructive.
"""
from __future__ import annotations

from typing import Any

# Reads — delegated verbatim to the wrapped repository.
_READS = frozenset({
    "root_kuri", "root_kuris", "kuri_for", "paths", "children", "entries_by_ytype", "book_heads",
    "public_feed", "get_api_participant", "channel_acl", "acl_channel_for_book", "acl_cursor",
    "acl_channel_count", "integrity_alarms", "quarantined_tail", "request_metrics",
    "refresh_stats", "sweep_stat", "path_facts", "book_facts", "recent", "leaf_row",
})
# Writes — silently no-op'd. Includes the projection mutators `TreeBook.load` triggers
# (put_book/refresh_paths/remove_book) plus every other mutator on the Repository protocol, so nothing
# on this stack can reach the shared master.
_WRITES = frozenset({
    "put_book", "refresh_paths", "remove_book", "set_root", "put_row_facts", "stamp_rows",
    "put_public_post", "remove_public_post", "put_api_participant",
    "apply_acl_snapshot", "record_acl_heads", "set_acl_paused", "advance_acl_cursor", "clear_acl",
    "raise_integrity_alarm", "clear_integrity_alarms", "record_serving_head", "record_anchored_head",
    "quarantine_pending_tail", "bump_request_metrics", "record_refresh_stat", "record_sweep_stat",
})


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


class ReadThroughIndexRepository:
    """Wrap a Repository so reads pass through and writes are inert. Construct over the SHARED master
    repository (e.g. `DatastoreRepository(client)`)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        # __getattr__ runs only for attributes not found normally, so `_inner` (set in __init__) is safe.
        if name in _WRITES:
            return _noop
        if name in _READS:
            return getattr(self._inner, name)
        raise AttributeError(
            f"ReadThroughIndexRepository: {name!r} is not classified as a read or a write. "
            "Add it to _READS (delegate) or _WRITES (no-op) in index/read_through.py — deliberately, "
            "because a mis-classified write would silently mutate the shared master index."
        )
