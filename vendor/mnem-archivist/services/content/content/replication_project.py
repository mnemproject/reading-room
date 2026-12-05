"""A RESUMABLE replication project (the durable record of one book → destination copy).

A long replication of a large book must survive a crash/stop and answer "how far are we?" without holding
the whole copied set in memory. This is the small JSON that tracks it:

  - the **snapshot**: the book + the `root_kuri` (from the latest commit yObj — the commit is both the
    point-in-time and the work-list) so a resume copies exactly the same tree;
  - **live progress** (folders/leaves/blobs/bytes/pruned) — the status surface (read the JSON, don't tail a
    script);
  - the **resume frontier**: the set of FULLY-COPIED subtree tips (folder kuris) — O(folders), NOT the
    O(leaves) set of every copied node. On resume the walk skips a recorded tip without reading it.

`run()` drives the content-aware `sync_tree`, persisting the frontier as each subtree completes and progress
periodically, with an atomic (tmp+replace) write so a crash never leaves a torn file. Re-running after a
crash resumes from the frontier (+ `dest.has()` for the un-flushed tail). Pure of the chain: the caller
(the stack, holding the commit-thread lock) resolves the latest commit → `root_kuri` and seeds the project.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field

from .replicate import SyncReport, sync_tree


@dataclass
class ReplicationProject:
    book_uuid: str
    root_kuri: str
    dest: str                                   # a label for the destination (bucket/path) — for the record
    channel_id: int | None = None
    commit_kuri: str | None = None              # the latest-commit snapshot point (provenance)
    home_book_uuid: str | None = None           # set => content-aware (port sealed blobs); None => index book
    started_at: str | None = None
    progress: dict = field(default_factory=lambda: {"folders": 0, "leaves": 0, "blobs": 0,
                                                     "bytes": 0, "pruned": 0})
    done_tips: list = field(default_factory=list)   # completed subtree (folder) kuris — the resume frontier
    done: bool = False

    # ---- persistence (atomic; the file IS the status + resume surface) ----
    def save(self, path: str) -> None:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2, sort_keys=True)
        os.replace(tmp, path)                   # atomic — a crash never leaves a torn project file

    @classmethod
    def load(cls, path: str) -> "ReplicationProject":
        with open(path, encoding="utf-8") as f:
            return cls(**json.load(f))

    @classmethod
    def open(cls, path: str, **seed) -> "ReplicationProject":
        """Resume the project at `path` if it exists (and targets the same root), else start a fresh one
        from `seed` and write it. A root mismatch means the book advanced — start clean (a new snapshot)."""
        if os.path.exists(path):
            proj = cls.load(path)
            if proj.root_kuri == seed.get("root_kuri", proj.root_kuri):
                return proj
        proj = cls(**seed)
        proj.save(path)
        return proj

    # ---- run (drives the content-aware streaming sync, resumable) ----
    def run(self, src, dest, *, path: str, flush_every: int = 500) -> SyncReport:
        """Replicate the snapshot `src -> dest`, resuming from the persisted frontier. Persists the frontier
        on every completed subtree and progress every `flush_every` nodes; on completion marks `done`. Safe
        to call again after a crash — it skips the recorded tips and `dest.has()`-prunes the rest."""
        tips = set(self.done_tips)
        seen_since_flush = [0]

        def on_subtree_done(folder_kuri: str) -> None:
            if folder_kuri not in tips:
                tips.add(folder_kuri)
                self.done_tips = sorted(tips)
                self.save(path)                 # frontier advanced — persist (O(folders) writes)

        def on_progress(rep: SyncReport) -> None:
            self.progress = {"folders": rep.folders, "leaves": rep.leaves, "blobs": rep.blobs,
                             "bytes": rep.bytes, "pruned": rep.pruned}
            seen_since_flush[0] += 1
            if seen_since_flush[0] >= flush_every:
                seen_since_flush[0] = 0
                self.save(path)

        # Takes `sync_tree`'s (now parallel) default deliberately: this is the FULL-copy path — a clone of a
        # book down from the media gateway, an accession up into a bucket — where the transfer is the cost
        # and the worker pool is the whole point. The frontier survives it: `on_subtree_done` / `on_progress`
        # are invoked under the sync's own lock (serialized), so the tips + the atomic save stay correct,
        # and a tip is still only reported once its entire subtree is durable.
        report = sync_tree(src, dest, self.root_kuri, home_book_uuid=self.home_book_uuid,
                           done_subtrees=tips, on_subtree_done=on_subtree_done, on_progress=on_progress)
        self.progress = {"folders": report.folders, "leaves": report.leaves, "blobs": report.blobs,
                         "bytes": report.bytes, "pruned": report.pruned}
        self.done = True
        self.save(path)
        return report
