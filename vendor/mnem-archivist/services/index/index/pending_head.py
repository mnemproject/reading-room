"""The pending-head record: the ONE new persistent artifact
checkpoint anchoring needs — a small MUTABLE, committer-signed record beside the outbox pointing at
the latest PENDING commit kuri.

Under a checkpoint window the chain no longer carries the freshest head (the anchor lands once per
window, not per write), so the store must: the record names the pending tail's head (`pending_commit_
kuri`/`pending_root_kuri`), the last anchored base it extends (`anchored_*`), an anchor submitted but
not yet GRANDPA-final (`submitted_*`), and the open window's trigger counters. It serves two duties:

- **The local CAS point** — the committer's self-serialization. One commit pipeline per book:
  `advance(record, expected_pending=…)` writes ATOMICALLY iff the stored head still equals what the
  writer chained off, so a second pipeline (a crashed process's zombie, a mis-wired clone) loses the
  advance instead of forking the pending chain. This is the in-store twin of the chain's `from_kuri`
  CAS, guarding the window the chain can't see.
- **The recovery source** — chain gives the trusted base (the anchored root); this record names the
  tail's head, and recovery walks the pending chain forward from the anchor verifying committer
  signatures (`content.checkpoint`). Index rebuild and lane-2 catch-up read it too: without it a
  rebuilt index finds the anchor but not the tail.

The record is COMMITTER-SIGNED (`signer`/`signature`, canonical-JSON over the record without its
`signature` — the commit-signing discipline, helpers in `content.checkpoint`), so a recovering
process can refuse a record a non-committer forged. The store itself is dumb — persistence + the
CAS; signing/verifying lives with the content layer that owns canonical JSON.

Same Protocol + three impls as the outbox (in-memory, sqlite, Datastore); sqlite shares the outbox's
db file (a new table). NOT an outbox row: the outbox is append-per-commit for the lazy-chain drain,
this is one mutable row per channel for the checkpoint pipeline — different write models, siblings
on purpose.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, replace
from typing import Optional, Protocol, runtime_checkable


@dataclass(frozen=True)
class PendingHead:
    """One channel's checkpoint state: the pending tail's head + the anchored base it extends +
    the open window's trigger counters. `window_leaf_estimate` is the ADDITIVE (dedup-free) count
    of batch kuris across the window — an upper bound, so the >MaxArikurisPerCommit trigger fires
    EARLY, never late. `submitted_*` is an anchor included on-chain but not yet GRANDPA-final
    (the anchored base advances only on finality)."""

    book_uuid: str
    channel_id: int
    pending_commit_kuri: str
    pending_root_kuri: str
    pending_seq: int
    anchored_commit_kuri: Optional[str] = None
    anchored_root_kuri: Optional[str] = None
    submitted_commit_kuri: Optional[str] = None
    submitted_root_kuri: Optional[str] = None
    window_commits: int = 0
    window_bytes: int = 0
    window_leaf_estimate: int = 0
    window_opened_at: float = 0.0
    signer: Optional[str] = None
    signature: Optional[str] = None


@runtime_checkable
class PendingHeads(Protocol):
    """The pending-head store: one mutable record per channel, advanced by CAS."""

    def get(self, channel_id: int) -> Optional[PendingHead]: ...

    def advance(self, record: PendingHead, *, expected_pending: Optional[str]) -> bool:
        """ATOMIC compare-and-swap on the stored record's `pending_commit_kuri`: write `record` iff
        the current head equals `expected_pending` (None = no record stored yet). False = a raced
        pipeline already advanced it — the caller must NOT extend its stale head (the fork guard)."""
        ...

    def clear(self, channel_id: int) -> None: ...


class InMemoryPendingHeads:
    """Volatile — tests and in-process evals. The lock makes `advance` a real CAS across threads."""

    def __init__(self) -> None:
        self._rows: dict[int, PendingHead] = {}
        self._lock = threading.Lock()

    def get(self, channel_id: int) -> Optional[PendingHead]:
        return self._rows.get(int(channel_id))

    def advance(self, record: PendingHead, *, expected_pending: Optional[str]) -> bool:
        cid = int(record.channel_id)
        with self._lock:
            current = self._rows.get(cid)
            if (current.pending_commit_kuri if current else None) != expected_pending:
                return False
            self._rows[cid] = record
            return True

    def clear(self, channel_id: int) -> None:
        with self._lock:
            self._rows.pop(int(channel_id), None)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_heads (
    channel_id INTEGER PRIMARY KEY, book_uuid TEXT NOT NULL,
    pending_commit_kuri TEXT NOT NULL, pending_root_kuri TEXT NOT NULL, pending_seq INTEGER NOT NULL,
    anchored_commit_kuri TEXT, anchored_root_kuri TEXT,
    submitted_commit_kuri TEXT, submitted_root_kuri TEXT,
    window_commits INTEGER NOT NULL, window_bytes INTEGER NOT NULL,
    window_leaf_estimate INTEGER NOT NULL, window_opened_at REAL NOT NULL,
    signer TEXT, signature TEXT
);
"""

_COLS = ("channel_id", "book_uuid", "pending_commit_kuri", "pending_root_kuri", "pending_seq",
         "anchored_commit_kuri", "anchored_root_kuri", "submitted_commit_kuri",
         "submitted_root_kuri", "window_commits", "window_bytes", "window_leaf_estimate",
         "window_opened_at", "signer", "signature")


class SqlitePendingHeads:
    """Persistent — a table beside the outbox (same db file); the CAS rides sqlite's row-level
    UPDATE…WHERE atomicity, so two processes sharing the file cannot both advance one head."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)

    @staticmethod
    def _row(r) -> PendingHead:
        return PendingHead(**{c: r[i] for i, c in enumerate(_COLS)})

    def get(self, channel_id: int) -> Optional[PendingHead]:
        r = self._conn.execute(
            f"SELECT {', '.join(_COLS)} FROM pending_heads WHERE channel_id=?",
            (int(channel_id),)).fetchone()
        return self._row(r) if r else None

    def advance(self, record: PendingHead, *, expected_pending: Optional[str]) -> bool:
        vals = asdict(record)
        vals["channel_id"] = int(record.channel_id)
        with self._conn:
            if expected_pending is None:
                cur = self._conn.execute(
                    f"INSERT OR IGNORE INTO pending_heads ({', '.join(_COLS)}) "
                    f"VALUES ({', '.join(':' + c for c in _COLS)})", vals)
            else:
                sets = ", ".join(f"{c}=:{c}" for c in _COLS if c != "channel_id")
                vals["_expected"] = expected_pending
                cur = self._conn.execute(
                    f"UPDATE pending_heads SET {sets} "
                    f"WHERE channel_id=:channel_id AND pending_commit_kuri=:_expected", vals)
            return cur.rowcount == 1

    def clear(self, channel_id: int) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM pending_heads WHERE channel_id=?", (int(channel_id),))

    def close(self) -> None:
        self._conn.close()


_KIND = "ArchivistPendingHead"


class DatastorePendingHeads:
    """Opt-in serverless store — over the same injected `DatastoreClient` the Datastore outbox uses.
    The fetch-compare-upsert is only as atomic as the client (the outbox's existing discipline);
    single-committer channels make real contention a config error, not a race to win."""

    def __init__(self, client) -> None:
        self.client = client

    def get(self, channel_id: int) -> Optional[PendingHead]:
        p = self.client.fetch(_KIND, str(int(channel_id)))
        return PendingHead(**{k: p.get(k) for k in _COLS}) if p is not None else None

    def advance(self, record: PendingHead, *, expected_pending: Optional[str]) -> bool:
        cid = str(int(record.channel_id))
        current = self.client.fetch(_KIND, cid)
        head = current.get("pending_commit_kuri") if current else None
        if head != expected_pending:
            return False
        self.client.upsert(_KIND, cid, asdict(record))
        return True

    def clear(self, channel_id: int) -> None:
        self.client.delete(_KIND, str(int(channel_id)))


def record_as_json(record: PendingHead) -> str:
    """The record as stable JSON (sorted keys) — the ops/inspection dump shape."""
    return json.dumps(asdict(record), sort_keys=True)


def with_window_reset(record: PendingHead, *, opened_at: float) -> PendingHead:
    """The record after a flush: the window counters reset (a new window opens at the flush), the
    heads untouched — the flush caller then stamps `submitted_*` itself."""
    return replace(record, window_commits=0, window_bytes=0, window_leaf_estimate=0,
                   window_opened_at=float(opened_at))
