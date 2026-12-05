"""Stamp what a landed window wrote with the commit that landed it, on the archive's index.

WHY. The custodian console decides a request only once it can show who FILED it, and it reads that from the
index: the row's `created_commit` names the signed commit that added the path, and the console then checks
that commit's signature and its `added` row (archivist `autoapprover/requester_binding.py`). A row with no
`created_commit` cannot be decided at all: "the index has no filing stamp … ask the requester to re-file it".

The room's lane is a shallow gateway worktree, so it never projects into the deployment's index itself
(archivist `bootstrap/kilai.py`, `local_refresh`): the deployment's chain watcher does, and it stamps a row
only when its chain read of the commit head works beside the root. When that read fails (a slow or
unreachable node), the watcher still projects the row, unstamped, and nothing later fills it: the next
refresh diffs from the new root and never revisits a path it already holds. That is how request
614fc34f on mnembyte (2026-12-02) landed undecidable.

WHAT THIS DOES. After a window lands, the room reads the commit it just signed (cleartext, from the
lane's own store), and for each path that commit added or modified it waits for the index to project the
row AT THAT KURI, then stamps it through the index's signed stamp route (`POST
/books/{book}/projection/stamp`, the same write `TreeBook.record_commit` makes for its own rows),
signed by the identity that filed. The index applies it FILL-IF-ABSENT: a row the watcher stamped is left
exactly as it is. The stamp names only the commit this room signed, and the console re-verifies
everything from that commit's own signed bytes, so the stamp is a pointer, never evidence.

A row the index has not projected yet is tried again on a backoff (`DELAYS`, about eight minutes in all);
a row whose kuri moved on meanwhile is someone else's later write and is left alone."""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Iterable, Optional

_LOG = logging.getLogger("readingroom.filing_stamp")

#: Seconds to wait before each look at the index: the watcher projects a landed root within seconds when
#: the chain is healthy, and these cover a slow one without holding a thread for long.
DELAYS = (3, 7, 15, 30, 60, 120, 240)


def commit_rows(commit: dict) -> tuple[dict, dict, set]:
    """`(stamp, rows, added)` from a commit yObj: the stamp `{kuri?, committed_at}` is filled by the caller
    with the commit's own kuri; `rows` is `{path: kuri}` for every path it ADDED or MODIFIED; `added` the
    paths it added (the only rows whose unknown `created_*` a stamp may fill)."""
    if not isinstance(commit, dict) or commit.get("ytype") not in (None, "/ytypes/commit/"):
        raise ValueError("not a commit yObj")
    rows, added = {}, set()
    for d in commit.get("documents") or ():
        if not isinstance(d, dict):
            continue
        path, kuri, change = d.get("path"), d.get("kuri"), d.get("change")
        if path and kuri and change in ("added", "modified"):
            rows[str(path)] = str(kuri)
            if change == "added":
                added.add(str(path))
    return {"committed_at": commit.get("committed_at")}, rows, added


def plan(rows: dict, added: Iterable[str], read_row: Callable[[str], Optional[dict]]) -> dict:
    """Look at each row on the index: `stamp` (projected at this kuri, missing a stamp this commit owns),
    `done` (already stamped), `waiting` (not projected yet), `moved` (projected at another kuri: a later
    write — never ours to stamp)."""
    added = set(added)
    out: dict = {"stamp": {}, "done": [], "waiting": [], "moved": []}
    for path, kuri in rows.items():
        row = read_row(path)
        if not row:
            out["waiting"].append(path)
        elif row.get("kuri") != kuri:
            out["moved"].append(path)
        elif row.get("changed_commit") and (path not in added or row.get("created_commit")):
            out["done"].append(path)
        else:
            out["stamp"][path] = kuri
    return out


def stamp_until_projected(book: str, commit_kuri: str, commit: dict, *,
                          read_row: Callable[[str], Optional[dict]],
                          push: Callable[..., Any],
                          delays: Iterable[float] = DELAYS,
                          sleep: Callable[[float], None] = time.sleep) -> dict:
    """Stamp `commit`'s rows on the index as they appear there. Returns the last look: `{stamped, done,
    waiting, moved}` (paths). `push(book, rows, commit=, added=)` is `RemoteIndexRepository.stamp_rows`."""
    stamp, rows, added = commit_rows(commit)
    stamp["kuri"] = commit_kuri
    stamp = {k: v for k, v in stamp.items() if v}
    pending, stamped, done, moved = dict(rows), [], [], []
    for delay in [0.0, *delays]:
        if delay:
            sleep(delay)
        look = plan(pending, added, read_row)
        if look["stamp"]:
            push(book, dict(look["stamp"]), commit=stamp, added=sorted(p for p in look["stamp"] if p in added))
            stamped += sorted(look["stamp"])
        done += look["done"]
        moved += look["moved"]
        pending = {p: rows[p] for p in look["waiting"]}
        if not pending:
            break
    return {"stamped": stamped, "done": done, "waiting": sorted(pending), "moved": moved}


class FilingStamper:
    """The room side: given a landed lane window, read its commit and stamp its rows in the background.

    `index_for(archive) -> (read_row(book, path), push(book, rows, commit=, added=))` is the seam; the
    default reads the archive's index over HTTP and pushes through `RemoteIndexRepository`, signed by the
    lane's own signer (the identity that filed)."""

    def __init__(self, books: Any, *, index_for: Optional[Callable] = None,
                 delays: Iterable[float] = DELAYS, sleep: Callable[[float], None] = time.sleep,
                 background: bool = True):
        self.books = books
        self._index_for = index_for or self._http_index
        self.delays = tuple(delays)
        self._sleep = sleep
        self.background = background
        self.last: dict = {}             # {(archive, book, window): outcome} — what tests and status read

    def landed(self, lane: Any, window: int, result: dict) -> None:
        commit_kuri = result.get("commit_kuri")
        if not commit_kuri or result.get("empty") or result.get("already"):
            return                       # nothing new landed: nothing of ours to stamp
        if self.background:
            threading.Thread(target=self._run, args=(lane, int(window), str(commit_kuri)), daemon=True,
                             name=f"stamp-{lane.book[:8]}-{window}").start()
        else:
            self._run(lane, int(window), str(commit_kuri))

    def _run(self, lane: Any, window: int, commit_kuri: str) -> None:
        key = (lane.archive, lane.book, window)
        try:
            out = self._stamp(lane, commit_kuri)
            if out["waiting"]:
                _LOG.warning("window %s on %s: %d row(s) never appeared on the index to be stamped: %s",
                             window, lane.book, len(out["waiting"]), out["waiting"])
        except Exception as e:  # noqa: BLE001 — a stamp is an aid; a landed anchor stays landed
            _LOG.exception("could not stamp window %s on %s with %s", window, lane.book, commit_kuri)
            out = {"error": str(e)}
        self.last[key] = out

    def _stamp(self, lane: Any, commit_kuri: str) -> dict:
        kl = lane.window.kilai
        commit = json.loads(bytes(kl.local_stack.book_store(lane.book).get(commit_kuri)).decode("utf-8"))
        read_row, push = self._index_for(lane)
        return stamp_until_projected(lane.book, commit_kuri, commit,
                                     read_row=lambda path: read_row(lane.book, path), push=push,
                                     delays=self.delays, sleep=self._sleep)

    def _http_index(self, lane: Any):
        from content.index_sync import IndexReadClient, RemoteIndexRepository
        if lane.identity is not None:
            with self.books.join.acting(lane.archive, lane.identity):
                base = self.books._response(lane.archive).get("content_index")   # noqa: SLF001
        else:
            base = self.books._response(lane.archive).get("content_index")       # noqa: SLF001
        if not base:
            raise RuntimeError(f"{lane.archive}: the join response names no content_index")
        signer = lane.window.signer

        def chain_sign(message: bytes) -> str:
            sig = signer.sign(message)
            return sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig).removeprefix("0x")
        # the row read is a LISTING route: signed by the filer, as a friend's archive door requires
        from .index_auth import signed_get, urllib_get
        reader = IndexReadClient(base, timeout=10.0, get=signed_get(signer, urllib_get(10.0)))
        pusher = RemoteIndexRepository(base_url=base, address=signer.ss58_address, chain_sign=chain_sign)
        return reader.row, pusher.stamp_rows
