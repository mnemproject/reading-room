"""The generic publish-first ingest spool — ANY book's device-upload inbox, with pluggable FILERS.

Generalized from the timeline inbox: the timeline is ONE book type,
not a mandatory write surface, so the spool/drain split it proved is promoted to a book-agnostic
primitive. A submitting device is DONE the moment its envelope is spooled (fast ack, offline-tolerant
server side); the deployment's drain worker files it into the book asynchronously.

What varies per book type is only the DRAIN-TIME FILER — how spooled items become book content:

    default    each item files at its OWN `path` via `book.ingest_many` (rich media/document
               leaves, one cascade for the batch) — the generic "put these files there" write.
    timeline   `content.timeline.post` — MP policy, `timeline_post` yObj, YFF shard routing.

The registry is a closed vocabulary CHECKED AT DRAIN TIME (the x:enum lesson — an edge check alone
is not a wall): an unknown filer settles that envelope to `failed/` and never blocks the queue.

The spool is a local directory, week-sharded like every growing folder (YFF-1):

    <spool>/pending/W<week>/<ticket>.json    the envelope {ticket, filer, params, items: [refs]}
    <spool>/pending/W<week>/<ticket>.d/N.bin the item bytes
    <spool>/done/<ticket>.json               {status: done, path, …filer-specific}
    <spool>/failed/<ticket>.json             {status: failed, error} (bytes kept for retry)

Submission is crash-safe: item bytes land first, the envelope is written to a temp file and
rename()d last — a ticket either exists completely or not at all. Processing is idempotent per
ticket (a processed ticket leaves `pending/`). Pre-generalization timeline envelopes
(`{post, photos}`) are still drained (they normalize to `filer="timeline"`).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Optional
from uuid import uuid4

from .yff import week_number

_PENDING, _DONE, _FAILED = "pending", "done", "failed"


# --- filers (the drain-time write strategies; closed vocabulary) --------------------------------
#
# A filer is `f(book, items, params, *, key, signer, file_arikuri, by) -> record-fields`. `by` is
# the R3-AUTHENTICATED chain address the index edge stamped on the envelope (None for local/CLI
# submits) — a filer that binds content to its author (e.g. `request`) enforces against it.
# The registry is open for deployment-registered filers (physical.requests registers `request`);
# membership is still the closed-vocab wall, checked at drain.

def _file_default(book: Any, items: list, params: dict, *, key: bytes, signer: Any,
                  file_arikuri: bool, by: Optional[str] = None) -> dict:
    """The generic filer: every item names its OWN destination `path`; the batch ingests with ONE
    cascade (`book.ingest_many`). No book-type assumptions — this is `stack.commit`'s batch shape."""
    for it in items:
        if not it.get("path"):
            raise ValueError("default filer: every item needs a `path`")
    root_kuri, _kuris, docs = book.ingest_many(
        [{"path": it["path"], "data": it["data"], "mime_type": it["mime_type"],
          "native_path": it.get("label")} for it in items],
        key=key, signer=signer, file_arikuri=file_arikuri)
    paths = [d["path"] for d in docs]
    return {"path": paths[0], "paths": paths, "root_kuri": root_kuri}


def _file_timeline(book: Any, items: list, params: dict, *, key: bytes, signer: Any,
                   file_arikuri: bool, by: Optional[str] = None) -> dict:
    """The timeline filer: one envelope = one `timeline.post` (MP policy applied, YFF-sharded)."""
    from . import timeline  # lazy: keep the generic spool importable without timeline's deps
    out = timeline.post(book, items, posted_at=params.get("posted_at"),
                        caption=params.get("caption"), policy=params.get("policy"),
                        key=key, signer=signer, file_arikuri=file_arikuri)
    return {"path": out["path"], "posted_at": out["post"]["posted_at"]}


def _file_podcast(book: Any, items: list, params: dict, *, key: bytes, signer: Any,
                  file_arikuri: bool, by: Optional[str] = None) -> dict:
    """The podcast filer (PLAT-3): one envelope = one `podcasts.add_episode` — the first item's audio
    becomes a sealed audio leaf + a `podcast_episode` yObj. `params` carries the episode fields
    (title required; description/published_at/guid optional). Filing only — broadcasting the bytes is
    a separate, redaction-gated egress act (`podcasts.broadcast`)."""
    from . import podcasts  # lazy: keep the generic spool importable without podcasts' deps
    if len(items) != 1:
        raise ValueError(f"podcast filer: one envelope = one episode = one audio item (got "
                         f"{len(items)}); split multiple episodes into separate envelopes")
    if not params.get("title") or not params.get("published_at"):
        raise ValueError("podcast filer: an episode needs `title` and `published_at` (the air date) "
                         "in params")
    audio = items[0]
    out = podcasts.add_episode(book, audio["data"], mime_type=audio["mime_type"],
                               title=params["title"], published_at=params.get("published_at"),
                               description=params.get("description"), guid=params.get("guid"),
                               key=key, signer=signer, file_arikuri=file_arikuri)
    return {"path": out["path"], "published_at": out["episode"]["published_at"]}


FILERS = {"default": _file_default, "timeline": _file_timeline, "podcast": _file_podcast}


# --- the spool -----------------------------------------------------------------------------------

class Spool:
    """The deployment-side ingest spool. `submit` is the fast publish-first ack; `status` answers
    the device's poll; `process_pending` (module fn) drains into a book via the envelope's filer."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        for d in (_PENDING, _DONE, _FAILED):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)

    # --- submit (device-facing) -----------------------------------------------------------------

    def submit(self, items: list, *, filer: str = "default", params: Optional[dict] = None,
               book_uuid: Optional[str] = None, authenticated: Optional[str] = None,
               now: Optional[float] = None) -> str:
        """Spool one envelope: `items` = [{data, mime_type, …filer-specific refs (path/label/alt)}],
        `params` = filer-specific envelope fields (timeline: posted_at/caption/policy).
        `book_uuid` is the DESTINATION book this envelope is bound for — a single deployment spool
        mixes envelopes for every book that accepts ingress, so the drain scopes to its own book by
        this tag (`process_pending(..., book_uuid=…)`). An untagged envelope (None) is drained by any
        book — backward-compat for pre-tagging spools; the index edge always tags now.
        `authenticated` is the chain address the EDGE verified (the R3 delegation's address) — it is
        server-stamped, never client-supplied, and rides the envelope as `by` for filers that bind
        content to its author. Returns the ticket. Bytes first, envelope rename last. The filer is
        validated at DRAIN, not here — the spool persists faithfully; the wall is at the decision."""
        if not items:
            raise ValueError("an envelope needs at least one item")
        for it in items:
            if "data" not in it or not it.get("mime_type"):
                raise ValueError("every item needs `data` and `mime_type`")
        ticket = uuid4().hex
        shard = os.path.join(self.root, _PENDING, f"W{week_number(now if now is not None else time.time())}")
        d = os.path.join(shard, f"{ticket}.d")
        os.makedirs(d, exist_ok=True)
        refs = []
        for i, it in enumerate(items):
            fn = os.path.join(d, f"{i}.bin")
            with open(fn, "wb") as fh:
                fh.write(it["data"])
            # refs are RELATIVE to the spool root — a spool must be relocatable (mirrored to the
            # custodian's machine for a remote drain, moved between disks) without path surgery
            refs.append({"file": os.path.relpath(fn, self.root),
                         **{k: v for k, v in it.items() if k != "data" and v is not None}})
        envelope = {"ticket": ticket, "filer": filer, "params": dict(params or {}), "items": refs,
                    **({"book_uuid": book_uuid} if book_uuid else {}),
                    **({"by": authenticated} if authenticated else {})}
        tmp = os.path.join(shard, f".{ticket}.json.tmp")
        with open(tmp, "w") as fh:
            json.dump(envelope, fh)
        os.rename(tmp, os.path.join(shard, f"{ticket}.json"))
        return ticket

    # --- status (device-facing poll) --------------------------------------------------------------

    def status(self, ticket: str) -> dict:
        for state in (_DONE, _FAILED):
            fn = os.path.join(self.root, state, f"{ticket}.json")
            if os.path.exists(fn):
                with open(fn) as fh:
                    return json.load(fh)
        if self._find_pending(ticket):
            return {"ticket": ticket, "status": "pending"}
        return {"ticket": ticket, "status": "unknown"}

    # --- internals --------------------------------------------------------------------------------

    def _find_pending(self, ticket: str) -> Optional[str]:
        pend = os.path.join(self.root, _PENDING)
        for shard in os.listdir(pend):
            fn = os.path.join(pend, shard, f"{ticket}.json")
            if os.path.exists(fn):
                return fn
        return None

    def pending(self) -> list:
        """Pending envelope paths, oldest shard first, submission order within a shard (mtime)."""
        out = []
        pend = os.path.join(self.root, _PENDING)
        for shard in sorted(os.listdir(pend)):
            sd = os.path.join(pend, shard)
            names = [n for n in os.listdir(sd) if n.endswith(".json")]
            names.sort(key=lambda n: os.path.getmtime(os.path.join(sd, n)))
            out.extend(os.path.join(sd, n) for n in names)
        return out

    def _settle(self, envelope_path: str, record: dict, *, keep_bytes: bool) -> None:
        with open(envelope_path) as fh:
            env = json.load(fh)
        state = _FAILED if record["status"] == "failed" else _DONE
        with open(os.path.join(self.root, state, f"{env['ticket']}.json"), "w") as fh:
            json.dump(record, fh)
        os.unlink(envelope_path)
        if not keep_bytes:
            d = envelope_path[: -len(".json")] + ".d"
            for n in os.listdir(d):
                os.unlink(os.path.join(d, n))
            os.rmdir(d)


def _normalize(env: dict) -> tuple:
    """`(filer, params, item_refs)` from an envelope — tolerating the pre-generalization timeline
    shape `{post, photos}` so a live spool drains across the upgrade."""
    if "items" in env:
        return env.get("filer", "default"), env.get("params") or {}, env["items"]
    return "timeline", env.get("post") or {}, env["photos"]


def process_pending(spool: Spool, book: Any, *, key: bytes, signer: Any, limit: Optional[int] = None,
                    file_arikuri: bool = True, settle: bool = True,
                    book_uuid: Optional[str] = None) -> list:
    """Drain the spool into `book`: each pending envelope is dispatched to its FILER (closed vocab,
    checked HERE at decision time). A failed envelope is settled into `failed/` WITH its bytes
    (retryable) and never blocks the rest. Returns the settled status records.

    `book_uuid` SCOPES the drain: a single deployment spool mixes envelopes for every book that
    accepts ingress, so when more than one does, draining `book` must file ONLY the envelopes bound
    for it — else it silently MISFILES the others' requests into `book`. When `book_uuid` is set,
    an envelope tagged with a DIFFERENT book is SKIPPED (left pending for its own book's drain); an
    UNTAGGED envelope (no `book_uuid` — a pre-tagging legacy submit) still drains here, treated as
    "any book". When `book_uuid` is None every pending envelope drains regardless of tag (the
    legacy/`--all` shape). `limit` counts only the envelopes actually PROCESSED, not those skipped.

    `settle=True` (default — the timeline drain + every current caller) settles each envelope inline the
    moment its filer returns. But a filer only files a leaf into the LOCAL tree (+ its leaf arikuri); it
    does NOT anchor the channel root, so an inline `done` means *filed*, not *reachable from the live chain
    root* — the lost-write bug (a request settled `done` yet absent from `channel_custodian_metadata`).

    `settle=False` is DEFERRED-SETTLE: file every envelope but do NOT settle the ones that filed
    successfully — instead each `done` record carries an internal `_env_path` (its pending envelope path)
    so the caller can ANCHOR the whole batch ONCE, VERIFY the root landed, then `settle_records(spool, …)`
    each `done`/`failed`. A filer that RAISES (bad filer, missing path, imposter requester) is still
    settled `failed` immediately even in deferred mode — it filed nothing onto the tree, so there is no
    anchor to wait for and no lost-write risk. This is `ops/ingest.py`'s file-all → anchor → verify →
    settle shape; timeline's drain (and any other caller) keeps the inline default untouched."""
    results = []
    for env_path in spool.pending():
        if limit is not None and len(results) >= limit:   # limit counts PROCESSED, not skipped
            break
        with open(env_path) as fh:
            env = json.load(fh)
        # Book-scope: skip (leave pending) an envelope tagged for a DIFFERENT book — its own book's
        # drain will file it. An untagged envelope has no `book_uuid` → drained by any book.
        if book_uuid is not None:
            env_book = env.get("book_uuid")
            if env_book is not None and env_book != book_uuid:
                continue
        try:
            filer_id, params, refs = _normalize(env)
            filer = FILERS.get(filer_id)
            if filer is None:
                raise ValueError(f"unknown filer {filer_id!r} (registered: {sorted(FILERS)})")
            items = []
            for r in refs:
                # relative ref → resolve against THIS spool root (relocatable); absolute = a
                # pre-relocatable envelope, honored as written
                fn = r["file"] if os.path.isabs(r["file"]) else os.path.join(spool.root, r["file"])
                with open(fn, "rb") as fh:
                    items.append({"data": fh.read(), **{k: v for k, v in r.items() if k != "file"}})
            out = filer(book, items, params, key=key, signer=signer, file_arikuri=file_arikuri,
                        by=env.get("by"))
            record = {"ticket": env["ticket"], "status": "done", **out}
            if settle:
                spool._settle(env_path, record, keep_bytes=False)
            else:
                record["_env_path"] = env_path   # defer: the caller settles AFTER a confirmed anchor
        except Exception as e:  # noqa: BLE001 — settle + continue: one bad envelope never blocks the queue
            record = {"ticket": env["ticket"], "status": "failed", "error": f"{type(e).__name__}: {e}"}
            spool._settle(env_path, record, keep_bytes=True)   # never filed → settle now even in deferred mode
        results.append(record)
    return results


def settle_records(spool: Spool, records: list) -> None:
    """Settle the DEFERRED `done` records `process_pending(..., settle=False)` returned — AFTER the caller
    anchored the batch and confirmed the root landed. Each record's internal `_env_path` names its pending
    envelope; `status` decides `done/` (bytes dropped) vs `failed/` (bytes kept, retryable). A record
    already settled inline (`failed`, no `_env_path`) is skipped. The `_env_path` key is stripped so the
    persisted record stays clean. This is the second half of file-all → anchor → verify → SETTLE: a `done`
    written here means the batch's root is reachable from the live chain, not merely filed locally."""
    for record in records:
        env_path = record.pop("_env_path", None)
        if env_path is None:
            continue   # already settled inline (a filer that raised) — nothing deferred
        spool._settle(env_path, record, keep_bytes=(record["status"] == "failed"))
