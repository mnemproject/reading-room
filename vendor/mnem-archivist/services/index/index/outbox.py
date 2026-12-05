"""The chain-write outbox (Track B #3): a durable, status-tracked queue of commit anchorings to post to
the chain — the transactional-outbox half of "API-first, lazy chain".

WHY a separate store (not the lookup-path projection): `Repository.put_book` is wholesale-replace, holding
only the CURRENT state — so a pending chain-write derived from it would be lost the moment the next commit
overwrites the projection. The outbox is INDEPENDENT and append-PER-COMMIT: one immutable row per commit,
written once, carrying the exact chain-write payload (the arikuris to file + the custodian-metadata CAS
pair) plus status — so no anchoring is ever lost as the projection mutates.

Correctness the worker relies on:
- ORDERED per channel by `seq`: the on-chain custodian update is a CAS (`from_kuri` == the channel's
  current root), so commit N's `to_root` is N+1's `from_root` — drained head-of-line, never skipping.
- IDEMPOTENT by `commit_kuri`: re-enqueue is a no-op; a row already on-chain (current == to_root) is just
  marked posted. A crash after the chain write but before `mark_posted` self-heals on the next drain.

Same Protocol + three impls as `Repository` (in-memory, sqlite, Datastore). The backend is just a wiring
choice, INDEPENDENT of where content lives: sqlite (a file beside the node) is the default on ANY node —
local box or cloud VM — and Datastore is an explicit opt-in for a serverless / multi-instance queue.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field, replace
from typing import Optional, Protocol, runtime_checkable

PENDING, POSTING, POSTED, FAILED = "pending", "posting", "posted", "failed"
DIVERTED = "diverted"  # B#3b: the anchoring was superseded — its state now rides a kilai rescue branch
_OPEN = (PENDING, FAILED)  # statuses the worker still needs to act on (diverted rows are done here)


@dataclass(frozen=True)
class ChainWrite:
    """One commit's chain-anchoring job: the arikuris to file + the custodian-metadata CAS pair + status.
    Carries the payload itself (small scalars), so the worker needs neither the projection nor the content
    store to post it — and the row survives any projection churn."""

    commit_kuri: str
    channel_id: int
    book_uuid: str
    seq: int
    to_root_kuri: str
    from_root_kuri: Optional[str] = None
    arikuris: tuple[str, ...] = ()       # kuris to file before the CAS (leaf, commit, root)
    commit_size: int = 0
    status: str = PENDING
    attempts: int = 0
    last_error: Optional[str] = None
    tx_hash: Optional[str] = None
    block_number: Optional[int] = None


@runtime_checkable
class Outbox(Protocol):
    def enqueue(self, write: ChainWrite) -> None: ...                  # idempotent on commit_kuri
    def get(self, commit_kuri: str) -> Optional[ChainWrite]: ...
    def pending(self, channel_id: int) -> list[ChainWrite]: ...        # open rows, ordered by seq
    def latest(self, channel_id: int) -> Optional[ChainWrite]: ...     # highest seq (any status) = queued head
    def all(self, channel_id: int) -> list[ChainWrite]: ...            # every row, ordered by seq
    def mark_posted(self, commit_kuri: str, *, tx_hash: Optional[str] = None,
                    block_number: Optional[int] = None) -> None: ...
    def mark_failed(self, commit_kuri: str, error: str) -> None: ...   # bumps attempts
    def mark_diverted(self, commit_kuri: str, note: str) -> None: ...  # B#3b: rode a rescue branch instead


class InMemoryOutbox:
    """Volatile queue — simplest impl; the local evals can drain in-process."""

    def __init__(self) -> None:
        self._rows: dict[str, ChainWrite] = {}

    def enqueue(self, write: ChainWrite) -> None:
        self._rows.setdefault(write.commit_kuri, write)  # idempotent: first enqueue wins

    def get(self, commit_kuri: str) -> Optional[ChainWrite]:
        return self._rows.get(commit_kuri)

    def _chan(self, channel_id: int) -> list[ChainWrite]:
        return sorted((w for w in self._rows.values() if w.channel_id == channel_id), key=lambda w: w.seq)

    def pending(self, channel_id: int) -> list[ChainWrite]:
        return [w for w in self._chan(channel_id) if w.status in _OPEN]

    def latest(self, channel_id: int) -> Optional[ChainWrite]:
        rows = self._chan(channel_id)
        return rows[-1] if rows else None

    def all(self, channel_id: int) -> list[ChainWrite]:
        return self._chan(channel_id)

    def mark_posted(self, commit_kuri, *, tx_hash=None, block_number=None) -> None:
        w = self._rows[commit_kuri]
        self._rows[commit_kuri] = replace(w, status=POSTED, tx_hash=tx_hash, block_number=block_number,
                                          last_error=None)

    def mark_failed(self, commit_kuri, error: str) -> None:
        w = self._rows[commit_kuri]
        self._rows[commit_kuri] = replace(w, status=FAILED, attempts=w.attempts + 1, last_error=error)

    def mark_diverted(self, commit_kuri, note: str) -> None:
        w = self._rows[commit_kuri]
        self._rows[commit_kuri] = replace(w, status=DIVERTED, last_error=note)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS chain_writes (
    commit_kuri TEXT PRIMARY KEY, channel_id INTEGER NOT NULL, book_uuid TEXT NOT NULL,
    seq INTEGER NOT NULL, to_root_kuri TEXT NOT NULL, from_root_kuri TEXT,
    arikuris TEXT NOT NULL, commit_size INTEGER NOT NULL, status TEXT NOT NULL,
    attempts INTEGER NOT NULL, last_error TEXT, tx_hash TEXT, block_number INTEGER
);
CREATE INDEX IF NOT EXISTS chain_writes_chan_seq ON chain_writes (channel_id, seq);
"""


class SqliteOutbox:
    """Persistent queue — survives a restart (a crash mid-drain leaves the open row for the next pass)."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)

    @staticmethod
    def _row(r) -> ChainWrite:
        return ChainWrite(commit_kuri=r[0], channel_id=r[1], book_uuid=r[2], seq=r[3], to_root_kuri=r[4],
                          from_root_kuri=r[5], arikuris=tuple(json.loads(r[6])), commit_size=r[7],
                          status=r[8], attempts=r[9], last_error=r[10], tx_hash=r[11], block_number=r[12])

    def enqueue(self, write: ChainWrite) -> None:
        with self._conn:  # INSERT OR IGNORE -> idempotent on the commit_kuri PK
            self._conn.execute(
                "INSERT OR IGNORE INTO chain_writes (commit_kuri, channel_id, book_uuid, seq, to_root_kuri,"
                " from_root_kuri, arikuris, commit_size, status, attempts, last_error, tx_hash, block_number)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (write.commit_kuri, write.channel_id, write.book_uuid, write.seq, write.to_root_kuri,
                 write.from_root_kuri, json.dumps(list(write.arikuris)), write.commit_size, write.status,
                 write.attempts, write.last_error, write.tx_hash, write.block_number))

    def get(self, commit_kuri: str) -> Optional[ChainWrite]:
        r = self._conn.execute("SELECT * FROM chain_writes WHERE commit_kuri=?", (commit_kuri,)).fetchone()
        return self._row(r) if r else None

    def pending(self, channel_id: int) -> list[ChainWrite]:
        cur = self._conn.execute(
            "SELECT * FROM chain_writes WHERE channel_id=? AND status IN (?,?) ORDER BY seq",
            (channel_id, PENDING, FAILED))
        return [self._row(r) for r in cur]

    def latest(self, channel_id: int) -> Optional[ChainWrite]:
        r = self._conn.execute(
            "SELECT * FROM chain_writes WHERE channel_id=? ORDER BY seq DESC LIMIT 1", (channel_id,)).fetchone()
        return self._row(r) if r else None

    def all(self, channel_id: int) -> list[ChainWrite]:
        cur = self._conn.execute("SELECT * FROM chain_writes WHERE channel_id=? ORDER BY seq", (channel_id,))
        return [self._row(r) for r in cur]

    def mark_posted(self, commit_kuri, *, tx_hash=None, block_number=None) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE chain_writes SET status=?, tx_hash=?, block_number=?, last_error=NULL"
                " WHERE commit_kuri=?", (POSTED, tx_hash, block_number, commit_kuri))

    def mark_failed(self, commit_kuri, error: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE chain_writes SET status=?, attempts=attempts+1, last_error=? WHERE commit_kuri=?",
                (FAILED, error, commit_kuri))

    def mark_diverted(self, commit_kuri, note: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE chain_writes SET status=?, last_error=? WHERE commit_kuri=?",
                               (DIVERTED, note, commit_kuri))

    def close(self) -> None:
        self._conn.close()


_KIND = "ArchivistChainWrite"


class DatastoreOutbox:
    """Opt-in serverless / multi-instance queue — over the same injected `DatastoreClient` the
    Datastore-backed Repository uses."""

    def __init__(self, client) -> None:
        self.client = client

    @staticmethod
    def _to_props(w: ChainWrite) -> dict:
        d = asdict(w)
        d["arikuris"] = list(w.arikuris)
        return d

    @staticmethod
    def _from_props(p: dict) -> ChainWrite:
        p = dict(p)
        p["arikuris"] = tuple(p.get("arikuris") or ())
        return ChainWrite(**p)

    def enqueue(self, write: ChainWrite) -> None:
        if self.client.fetch(_KIND, write.commit_kuri) is None:  # idempotent: first enqueue wins
            self.client.upsert(_KIND, write.commit_kuri, self._to_props(write))

    def get(self, commit_kuri: str) -> Optional[ChainWrite]:
        p = self.client.fetch(_KIND, commit_kuri)
        return self._from_props(p) if p is not None else None

    def _chan(self, channel_id: int) -> list[ChainWrite]:
        rows = [self._from_props(p) for p in self.client.query(_KIND, equals={"channel_id": channel_id})]
        return sorted(rows, key=lambda w: w.seq)

    def pending(self, channel_id: int) -> list[ChainWrite]:
        return [w for w in self._chan(channel_id) if w.status in _OPEN]

    def latest(self, channel_id: int) -> Optional[ChainWrite]:
        rows = self._chan(channel_id)
        return rows[-1] if rows else None

    def all(self, channel_id: int) -> list[ChainWrite]:
        return self._chan(channel_id)

    def mark_posted(self, commit_kuri, *, tx_hash=None, block_number=None) -> None:
        p = self.client.fetch(_KIND, commit_kuri)
        w = replace(self._from_props(p), status=POSTED, tx_hash=tx_hash, block_number=block_number,
                    last_error=None)
        self.client.upsert(_KIND, commit_kuri, self._to_props(w))

    def mark_failed(self, commit_kuri, error: str) -> None:
        p = self.client.fetch(_KIND, commit_kuri)
        w = self._from_props(p)
        w = replace(w, status=FAILED, attempts=w.attempts + 1, last_error=error)
        self.client.upsert(_KIND, commit_kuri, self._to_props(w))

    def mark_diverted(self, commit_kuri, note: str) -> None:
        p = self.client.fetch(_KIND, commit_kuri)
        w = replace(self._from_props(p), status=DIVERTED, last_error=note)
        self.client.upsert(_KIND, commit_kuri, self._to_props(w))
