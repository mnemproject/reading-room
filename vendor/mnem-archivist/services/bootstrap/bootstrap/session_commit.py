"""The session committer, W3 — the task-fired endpoint body
that turns one closed 18-second window into ONE anchor.

Never a resident loop: the app exposes `POST /commit-window` (OIDC-restricted to the task queue's SA
+ the daily janitor) whose handler calls `commit_window(...)`. Every step is RE-RUNNABLE: the
task queue's retry-with-backoff IS the re-drive — a crash at any arrow converges because the collect
order is deterministic, the replay is the §6 action-log (pinned nondeterminism ⇒ identical kuris ⇒
re-push is a no-op), the CAS arbitrates duplicate committers (same log + same base ⇒ identical root;
the loser's rebase finds no delta), and the `.committed` sentinel makes a re-fire a cheap no-op.

Composition, not new machinery: collect (`content.app_session.collect_actions`) → replay+rebase+
presence-gate+CAS+signed-summary = `Stack.anchor_actions` → mark. The
index watcher sees the anchor and refreshes its projection — the runtime does nothing for that.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

#: How long a `.committing` lease holds a window against another committer. Above the longest commit
#: measured (about a minute, on a client app's store) with room for a slow chain, and short enough that a
#: crashed claimant's window is re-driven within a few task retries. A commit that outlives it can be
#: overtaken; the chain's compare-and-swap is still the arbiter then, exactly as before the lease.
COMMIT_LEASE_SECONDS = 150.0

#: How long a pipelined lane waits for the lane before it — to publish (`PipelineStage.anchor_state`) and
#: to land (`PipelineStage.wait_turn`, once per anchor attempt). The default of `PipelineStage` and
#: `run_pipelined`, and one of the two numbers the keeper's cap is derived from.
PIPELINE_WAIT_SECONDS = 600.0


def keeper_max_seconds() -> float:
    """The longest a lease KEEPER renews for one pass, DERIVED from the waits a legitimately slow pass can
    make, so the cap can never end a live pass's lease: one `anchor_state` wait, plus a `wait_turn` for each
    anchor attempt (`stack.ANCHOR_MAX_ATTEMPTS` — a timed-out `wait_turn` is a Mismatch, which the delta loop
    retries into another), plus one lease TTL for the build and the submit around them. Finite on purpose:
    a head prepared and then abandoned must not hold its window for ever.

    **THE TRADE (SL5 gate, accepted).** The keeper proves the pass's THREAD is alive, not that it is making
    progress: a pass hung on a chain call holds its window up to this long rather than the 150 s TTL. That
    is bounded by the chain client's own read timeouts, which is where a hang must be ended."""
    from .stack import ANCHOR_MAX_ATTEMPTS
    return PIPELINE_WAIT_SECONDS * (1 + ANCHOR_MAX_ATTEMPTS) + COMMIT_LEASE_SECONDS

#: The stages one committer pass reports, in the order it reaches them. A pass that finds the window
#: already committed reports `already` instead; a pass that fails while holding the lease reports `refused`.
#: `read_chain` and `built` repeat on a retry after a lost compare-and-swap, since the pass really does read
#: the chain and rebuild again; an uncontended commit reports each stage exactly once.
STAGES = ("claimed", "collected", "read_chain", "built", "writing", "verifying", "submitted", "landed",
          "marked")


def report_stage(progress: Optional[Callable[[str, Any], Any]], stage: str, detail: Any = None) -> None:
    """Tell `progress` that the pass reached `stage`. **A PROGRESS CALLBACK NEVER BREAKS A COMMIT**: it is
    a display (the deck's stepper, a marker in the session store), so whatever it raises is logged at debug
    and dropped. A commit that failed because its progress bar could not be drawn would be the wrong way
    round."""
    if progress is None:
        return
    try:
        progress(stage, detail)
    except Exception:  # noqa: BLE001 — see the docstring: a display must not become the commit's failure
        logging.getLogger("session_commit").debug("progress callback raised at stage %s", stage,
                                                  exc_info=True)


class WindowBusy(RuntimeError):
    """Another committer holds a FRESH lease on this window. Not a failure: that committer is anchoring it
    now, and a retry after it finishes meets `.committed` and is a no-op. The Cloud Tasks committer answers
    503 on it (so the queue retries); a sweep reports the window not done and leaves it due.

    `busy` is a class attribute so a caller can recognise one without importing this module."""
    busy = True

    def __init__(self, window: int, held_by: Any, age: Optional[float]):
        self.window, self.held_by, self.age = int(window), held_by, age
        super().__init__(f"window {window} is being committed by {held_by!r} "
                         f"(lease {'?' if age is None else f'{age:.1f}'} s old, "
                         f"held for {COMMIT_LEASE_SECONDS:.0f} s) — retry after it finishes")


def stage_recorder(store: Any, window: int, *, by: str = "",
                   also: Optional[Callable[[str, Any], Any]] = None,
                   background: bool = False) -> Callable[[str, Any], None]:
    """A `progress` callback that records each stage as the window's STAGE MARKER in the session store
    (`content.app_session.write_stage`: `sessions/s<w>/.stage`, `.stage.1`, …), where a reader on ANY
    instance finds it (`window_status`) — the deck polls it while a Store blocks. Then `also`.

    **WHY A CHAIN OF ITS OWN, NOT THE LEASE'S.** Putting the stage into each renewed lease body would be
    one chain, but the lease is the correctness mechanism and every contender walks it generation by
    generation (`_top_generation`, one probe each): nine stage generations per commit would multiply that
    walk, and a stage per generation would make every stage a renewal — so either renewal stops being
    throttled or stages go unrecorded. Two chains keep the lease short and throttled and the stages whole;
    a reader pays one listing and one read either way.

    **`background=True` TAKES THE WRITES OFF THE COMMIT'S PATH.** Nine create-only puts to an object
    store are most of a second of a commit that is otherwise twelve; a display must not cost that. The
    markers then go out in order on one daemon thread (which exits when idle), each stamped with the
    moment its stage was reached, and `also` is still called inline. A marker can trail its stage by a
    write; the `.committed` sentinel, which is what `done` is read from, is never deferred.

    `already` is not recorded (the `.committed` sentinel answers every reader for that window) and a
    marker write that fails is dropped — this is a display, and `report_stage` swallows it anyway."""
    import threading

    from content.app_session import top_stage_generation, write_stage
    nxt: list = [None]

    def write(stage: str, detail: Any, at: float) -> None:
        try:
            if nxt[0] is None:
                # ABOVE WHAT IS THERE: a re-driven window already holds earlier passes' markers, and
                # starting at 0 stepped over each of them — past 64, every write gave up (`write_stage`)
                nxt[0] = top_stage_generation(store, window) + 1
            nxt[0] = write_stage(store, window, stage, detail, by=by, at=at, gen=nxt[0]) + 1
        except Exception:  # noqa: BLE001 — a display; see the docstring
            logging.getLogger("session_commit").debug("window %s: stage marker %s not written", window,
                                                      stage, exc_info=True)

    queue: list = []
    lock = threading.Lock()
    worker: list = [None]

    def drain() -> None:
        while True:
            with lock:
                if not queue:
                    worker[0] = None
                    return
                item = queue.pop(0)
            write(*item)

    def record(stage: str, detail: Any = None) -> None:
        try:
            if stage != "already":
                if not background:
                    write(stage, detail, time.time())
                else:
                    with lock:
                        queue.append((stage, detail, time.time()))
                        if worker[0] is None:
                            worker[0] = threading.Thread(target=drain, name=f"stage-{window}", daemon=True)
                            worker[0].start()
        finally:
            if also is not None:
                also(stage, detail)
    return record


@dataclass(frozen=True)
class PreparedWindow:
    """The head of one committer pass over `sessions/s<window>/`, done ahead of the anchor.

    Either `already` (the window carries `.committed`: the no-op answer `commit_window` returns as is) or
    `log` (this committer holds the `.committing` lease — generation `lease_gen`, as `claimant` — and the
    window's actions were collected AFTER taking it). A window leased by somebody else is never prepared:
    `prepare_window` raises `WindowBusy`."""
    window: int
    log: Any = None
    already: Optional[dict] = None
    claimant: Optional[str] = None
    lease_gen: Optional[int] = None
    #: The caller's `progress(stage, detail)` from `prepare_window`, carried to `commit_window(prepared=)`
    #: so a committer that prepares beside its build (e.g. a client app's own `commit_window`) reports every stage
    #: without threading the callback through the lane that commits.
    progress: Optional[Callable[[str, Any], Any]] = field(default=None, compare=False, repr=False)
    #: The live lease this pass holds, renewed as it goes (`_Lease.renew`). `lease_gen` stays the
    #: generation first taken; `lease.gen` is the one held now.
    lease: Optional["_Lease"] = field(default=None, compare=False, repr=False)

    def held_generation(self) -> Optional[int]:
        return self.lease.gen if self.lease is not None else self.lease_gen


def _already(store: Any, window: int) -> Optional[dict]:
    """The `.committed` sentinel's no-op answer, or None when the window is not marked."""
    from content.app_session import committed_key
    if not store.exists(committed_key(window)):
        return None
    mark = json.loads(store.get(committed_key(window)).decode("utf-8"))
    return {"done": True, "already": True, "root": mark.get("root"), "actions": mark.get("actions", 0)}


def lease_key(window: int, gen: int) -> str:
    """Generation `gen` of a window's lease. Generation 0 IS `.committing`, at the key the writer checks
    (`KilaiWindow._into_an_open_window`); a takeover or a release writes the next generation beside it."""
    from content.app_session import committing_key
    return committing_key(window) if int(gen) == 0 else f"{committing_key(window)}.{int(gen)}"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(float(t), tz=timezone.utc).isoformat()


def _lease_body(claimant: str, t: float, *, released: bool = False) -> bytes:
    body: dict = {"by": claimant, "at": _iso(t)}
    if released:
        body["released"] = True
    return json.dumps(body, sort_keys=True).encode("utf-8")


def _read_lease(store: Any, key: str) -> dict:
    """The lease at `key`, or `{}` for one that cannot be read as a lease — which counts as STALE: the
    pre-lease advisory claim was the bytes `{}`, and a leftover one must never block a window forever."""
    try:
        body = json.loads(store.get(key).decode("utf-8"))
    except Exception:  # noqa: BLE001 — an unreadable lease is no lease
        return {}
    return body if isinstance(body, dict) else {}


def _lease_age(lease: dict, now: float) -> Optional[float]:
    try:
        return float(now) - datetime.fromisoformat(str(lease["at"])).timestamp()
    except Exception:  # noqa: BLE001 — no `at` (the old `{}`), or not a time: stale
        return None


def _lease_is_fresh(lease: dict, now: float, lease_seconds: float) -> bool:
    if lease.get("released"):
        return False
    age = _lease_age(lease, now)
    return age is not None and age < float(lease_seconds)


def _top_generation(store: Any, window: int, start: int = 0) -> int:
    """The highest lease generation present, from `start` up — or -1 when the window was never claimed.
    Generations are written in order by create-only puts, so the first gap ends the chain."""
    from content.app_session import committing_key
    g = int(start)
    if g == 0 and not store.exists(committing_key(window)):
        return -1
    while store.exists(lease_key(window, g + 1)):
        g += 1
    return g


def _take_lease(store: Any, window: int, *, claimant: str, lease_seconds: float,
                now: Callable[[], float], held: Optional[dict] = None) -> int:
    """Hold `window`'s lease as `claimant`, returning the generation held; raise `WindowBusy` when a
    fresh lease is somebody else's.

    **NO STORE HERE CAN REPLACE AN OBJECT CONDITIONALLY, SO A TAKEOVER NEVER REPLACES ONE.** A
    `SessionStore` offers create-only `put_new` and nothing else that writes (GCS by
    `if_generation_match=0`, the file store by `O_CREAT|O_EXCL`); a delete-then-create would let two takers
    each delete the other's fresh lease. So the lease is a CHAIN of create-only generations — `.committing`,
    `.committing.1`, … — and the live lease is the highest. Taking over generation g (stale or released)
    means creating g+1, and a create-only put has exactly one winner: a second taker meets
    `PreoccupiedName`, re-reads, finds g+1 fresh and not its own, and is told busy."""
    from content.cloud_store import PreoccupiedName
    g = _top_generation(store, window)
    for _ in range(64):                       # generations only grow; this bound is never reached
        if g >= 0:
            lease = _read_lease(store, lease_key(window, g))
            if lease.get("by") == claimant and not lease.get("released"):
                if held is not None:              # the STORED `at`: the lease is as old as it was written
                    age = _lease_age(lease, now())
                    held["at"] = None if age is None else now() - age
                return g                          # this claimant again: an idempotent re-entry
            if _lease_is_fresh(lease, now(), lease_seconds):
                raise WindowBusy(window, lease.get("by"), _lease_age(lease, now()))
        try:
            store.put_new(lease_key(window, g + 1), _lease_body(claimant, now()))
            return g + 1
        except PreoccupiedName:
            g = _top_generation(store, window, start=g + 1)   # somebody took g+1 first: read theirs
    raise RuntimeError(f"window {window}: the lease chain would not settle")  # pragma: no cover


class _Lease:
    """The lease one pass holds, and the KEEPER that renews it (SL5; the SL3 known limit).

    A pipelined lane holds its lease from `prepare_window` through its build, its wait for the lane before
    it to publish (`PipelineStage.anchor_state`) and its wait for that lane to land (`before_submit` →
    `wait_turn`) — each up to 600 s, and none of them reporting a stage. Unrenewed, another committer
    would take a live pass's window over and do the work twice. So while a pass holds its lease, a daemon
    KEEPER renews it every third of the TTL, whatever the pass is doing — by the only write a session store
    offers, a create-only `put_new` of generation g+1 carrying the same `by` and a fresh `at`. Stages do not
    renew: one mechanism, on a clock, covers the waits between stages and the waits inside them alike.

    **NEVER A STEAL.** The put is of the generation directly above the one this pass holds, so it succeeds
    only while this pass holds the TOP generation. When g+1 exists already it is READ: this pass's own (a
    put that created the object and then failed to say so) is adopted; anybody else's — a taker, a
    release — ends the renewal, and the chain's compare-and-swap is the arbiter, as for a stale lease.

    **IT NEVER BLOCKS THE COMMIT AND IT STOPS.** The keeper runs on its own thread from the claim; it stops
    when the pass marks the window, releases it, loses it, or ends, and after `keeper_max_seconds()` at the
    latest (with a WARNING: a lease the cap ends goes stale a TTL later). `stop()` takes the same lock
    `renew` holds, so once it returns no renewal is in flight — which is what lets `release_window` write its
    released generation without racing a renewal for the name. After a MARK nothing races: the pass stops
    with `stop(wait=False)` and does not sit behind an in-flight renewal put.

    **A FAILED RENEWAL BACKS OFF.** A put that raises (anything but `PreoccupiedName`: a full disk, a
    credential refresh, a GCS error the client does not retry) leaves the lease's age where it was; the
    keeper then retries every `lease_seconds / RENEW_RETRIES_PER_TICK`, not in a hot loop — four tries
    inside each third of the TTL, so a fault that clears while the lease still has two thirds of its life
    renews it in time — and says so at WARNING, at most once a minute."""

    #: Tries after a failed renewal within one TTL/3 tick (see the class docstring).
    RENEW_RETRIES_PER_TICK = 4
    #: The fewest seconds between two WARNINGs about failing renewals, per lease.
    WARN_EVERY_SECONDS = 60.0

    def __init__(self, window: int, claimant: str, gen: int, *, lease_seconds: float,
                 now: Callable[[], float], taken_at: Optional[float] = None):
        import threading
        self.window, self.claimant, self.gen = int(window), str(claimant), int(gen)
        self.lease_seconds = float(lease_seconds)
        self.now = now
        self.at = float(now() if taken_at is None else taken_at)
        self.lost = False
        self._lock = threading.Lock()
        self._stopped = False
        self._wake: Any = None
        self._keeper: Any = None
        self._warned_at: Optional[float] = None
        self.failures = 0

    def renew(self, store: Any) -> bool:
        """Write the next generation if the lease is older than a third of its TTL and this pass still
        holds the top one. True when a generation was written (or this pass's own was found there)."""
        from content.cloud_store import PreoccupiedName
        with self._lock:
            if self.lost or self._stopped:
                return False
            t = self.now()
            if t - self.at < self.lease_seconds / 3.0:
                return False
            key = lease_key(self.window, self.gen + 1)
            try:
                store.put_new(key, _lease_body(self.claimant, t))
            except PreoccupiedName:
                there = _read_lease(store, key)
                if there.get("by") == self.claimant and not there.get("released"):
                    self.gen += 1                  # ours: an earlier put landed and then reported failure
                    age = _lease_age(there, t)
                    self.at = t if age is None else t - age
                    return True
                self.lost = True                   # somebody else holds g+1: theirs, never taken back
                logging.getLogger("session_commit").info(
                    "window %s: lease generation %d was taken over; %s stops renewing", self.window,
                    self.gen + 1, self.claimant)
                return False
            self.gen += 1
            self.at = t
            return True

    def keep(self, store: Any, *, max_seconds: Optional[float] = None) -> None:
        """Start this pass's keeper, once. A no-op for a lease already kept, stopped or lost."""
        import threading
        if max_seconds is None:
            max_seconds = keeper_max_seconds()
        with self._lock:
            if self._keeper is not None or self._stopped or self.lost:
                return
            self._wake = threading.Event()
            self._keeper = threading.Thread(target=self._keep, args=(store, float(max_seconds)),
                                            name=f"lease-{self.window}", daemon=True)
            _KEPT.add(self)
            self._keeper.start()

    def _keep(self, store: Any, max_seconds: float) -> None:
        log = logging.getLogger("session_commit")
        end = time.monotonic() + max_seconds
        retry_at: Optional[float] = None         # set after a failed renewal: the backoff's next try
        while not self.lost and not self._stopped:
            left = end - time.monotonic()
            if left <= 0:
                # **SAID, NOT SILENT.** The lease goes stale a TTL from now and a rival may take it; the
                # holder's log is the one place that can say why a live-looking pass lost its window.
                log.warning("window %s: lease keeper for %s reached its %.0f s cap and stops renewing; "
                            "the lease goes stale in %.0f s", self.window, self.claimant, max_seconds,
                            self.lease_seconds)
                return
            if retry_at is not None:
                due = retry_at - time.monotonic()
            else:
                due = self.at + self.lease_seconds / 3.0 - self.now()
            if self._wake.wait(max(0.01, min(due, left))):
                return
            try:
                self.renew(store)
                retry_at = None
            except Exception as e:  # noqa: BLE001 — a store error is retried after a backoff; never the commit's
                self.failures += 1
                retry_at = time.monotonic() + self.lease_seconds / 3.0 / self.RENEW_RETRIES_PER_TICK
                t = time.monotonic()
                if self._warned_at is None or t - self._warned_at >= self.WARN_EVERY_SECONDS:
                    self._warned_at = t
                    log.warning("window %s: lease renewal by %s failed (%s: %s); %d failure(s) so far, "
                                "retrying every %.1f s", self.window, self.claimant, type(e).__name__, e,
                                self.failures, self.lease_seconds / 3.0 / self.RENEW_RETRIES_PER_TICK)

    def stop(self, *, wait: bool = True) -> None:
        """Stop renewing. With `wait` (the release path) it returns once no renewal is in flight — it takes
        `renew`'s lock. Without (after a mark, where nothing can race) it returns at once; a renewal already
        in flight completes on the keeper's thread, harmlessly, above a window that is marked."""
        if not wait:
            self._stopped = True
            if self._wake is not None:
                self._wake.set()
            return
        with self._lock:
            self._stopped = True
            if self._wake is not None:
                self._wake.set()


import weakref  # noqa: E402 — beside the one registry that needs it

#: Every lease whose keeper was started, weakly: `stop_all_keepers` is the test suite's teardown for
#: heads a test prepared and never committed or released (a crash, modelled) — in production such a head
#: is its process's to end, and the cap ends it at the latest.
_KEPT: "weakref.WeakSet[_Lease]" = weakref.WeakSet()


def stop_all_keepers() -> int:
    """Stop every live keeper without waiting; how many were running. For test teardown."""
    n = 0
    for lease in list(_KEPT):
        if lease._keeper is not None and lease._keeper.is_alive():
            n += 1
        lease.stop(wait=False)
    return n


def _lease_of(prepared: PreparedWindow, *, lease_seconds: float = COMMIT_LEASE_SECONDS,
              now: Callable[[], float] = time.time) -> Optional[_Lease]:
    """The prepared head's live lease — built here for a head made by hand (tests, older callers), which
    carries only `claimant` and `lease_gen`; its `at` is unknown, so its keeper renews it at once."""
    if prepared.lease is not None:
        return prepared.lease
    if prepared.lease_gen is None or not prepared.claimant:
        return None
    lease = _Lease(prepared.window, prepared.claimant, prepared.lease_gen, lease_seconds=lease_seconds,
                   now=now, taken_at=float("-inf"))
    object.__setattr__(prepared, "lease", lease)
    return lease


def release_window(store: Any, prepared: Optional[PreparedWindow], *,
                   now: Callable[[], float] = time.time) -> bool:
    """Give back the lease a FAILED pass holds, so the retry need not wait out the TTL. True when released.

    Only a lease this pass still holds: if a later generation exists, somebody took the window over and
    the lease is theirs. The release is a released generation written above ours (the store cannot
    delete safely either — see `_take_lease`), and `.committing` itself stays, so a writer still re-records
    out of a window a committer has started on. A window that was marked is never released: the
    `.committed` sentinel is what answers every later committer."""
    from content.cloud_store import PreoccupiedName
    if prepared is None or prepared.held_generation() is None or not prepared.claimant:
        return False
    if prepared.lease is not None:
        prepared.lease.stop()                  # no renewal may race the release for generation g+1
    # the generation held NOW: a pass that renewed holds a later one than it first took
    w, g = int(prepared.window), int(prepared.held_generation())
    if _already(store, w) is not None or store.exists(lease_key(w, g + 1)):
        return False
    if _read_lease(store, lease_key(w, g)).get("by") != prepared.claimant:
        return False
    try:
        store.put_new(lease_key(w, g + 1), _lease_body(prepared.claimant, now(), released=True))
    except PreoccupiedName:
        return False                           # taken over in between: theirs now
    return True


def prepare_window(store: Any, window: int, *, claimant: Optional[str] = None,
                   lease_seconds: float = COMMIT_LEASE_SECONDS,
                   now: Callable[[], float] = time.time,
                   progress: Optional[Callable[[str, Any], Any]] = None,
                   keep_alive: bool = True) -> PreparedWindow:
    """Steps 1–3 of `commit_window` — sentinel, claim, collect — which need only the session store and
    the window: not the stack, the clone or the chain. A committer with a lane to build first (a clone,
    a chain dial) runs this beside the build and hands the result to `commit_window(prepared=)`.

    **THE ORDER IS THE WRITER'S SAFETY, AND IT IS KEPT HERE: `.committing` IS WRITTEN, THEN THE WINDOW IS
    LISTED, THEN ITS RECORDS ARE READ.** A writer writes its action and only then checks for
    `.committing`/`.committed` (`KilaiWindow._into_an_open_window`); finding either, it re-records into
    the next window. That is sound only because every listing a committer collects from is made after
    its claim: an action the listing missed was written after the claim, so its writer sees the claim
    and moves on. A listing taken BEFORE the claim (`window_has_actions`'s, say) must never be reused
    here — an action written between that listing and the claim would pass the writer's check, be
    missed by the log, and be orphaned once `.committed` is written.

    Raises `WindowBusy` when another committer holds a fresh lease on the window — and reports nothing
    for it: the window's stages are its holder's to report, and a busy pass is not a refusal.

    `progress(stage, detail)` hears `claimed` and `collected` (or `already`); the returned head carries it
    on to `commit_window(prepared=)`, which reports the rest (see `STAGES`)."""
    claimant = claimant or f"{uuid.uuid4().hex}"
    # 1 + 2 · THE FRESH CLAIM, WITH THE SENTINEL READ BESIDE IT. Almost every pass is the first to
    #     reach its window, and for that pass the steps below were four serial session-store round trips —
    #     sentinel, the generation-0 probe, the create, the sentinel again — measured 0.68 s of a live Store.
    #     So generation 0 is CREATED first: a create-only put has exactly one winner, and the winner is the
    #     first pass ever to claim the window — nobody held a lease before it, so nobody can have marked it
    #     since (`.committed` is only ever written under a lease, `_mark`), and the re-check after a TAKEOVER
    #     has nothing to catch. The sentinel is still read, concurrently with the create, so a window
    #     marked by any other route is still the no-op it always was. A create that loses — somebody claimed
    #     the window first — takes the full path below, exactly as before, sentinel included.
    fresh, done = _claim_fresh(store, window, claimant, now)
    if done is not None:
        # Marked already. A generation 0 this pass may just have created is left where it is — a session
        # store cannot delete safely (see `_take_lease`) and a lease on a marked window is inert: every
        # committer answers from `.committed` first, and a writer that sees `.committing` re-records into
        # the next window, as it does for `.committed`.
        report_stage(progress, "already", {"root": done.get("root")})
        return PreparedWindow(window=int(window), already=done, progress=progress)
    if fresh is not None:
        lease = _Lease(window, claimant, fresh, lease_seconds=lease_seconds, now=now)
        return _claimed(store, window, claimant, fresh, lease, progress=progress, keep_alive=keep_alive)

    # 2 · CLAIM — a LEASE (`{by, at}` at `.committing`, taken over through later generations). The
    #     advisory claim it replaces let a Cloud Task and an inline Store anchor one window at once. A fresh
    #     lease held by somebody else is `WindowBusy`; a stale one (older than
    #     `lease_seconds`, released, or the old advisory `{}`) is taken over, so a crashed claimant
    #     never blocks the retry for longer than the TTL. The chain's CAS is still the last arbiter.
    #
    #     `claimant` names THIS PASS, not this process: the inline Store and the task that raced it ran
    #     on one instance, so a per-process id would have let both through as "the same claimant". A
    #     caller that re-enters its own pass (a retry of one prepared head) passes the same id.
    held: dict = {}
    gen = _take_lease(store, window, claimant=claimant, lease_seconds=lease_seconds, now=now, held=held)
    lease = _Lease(window, claimant, gen, lease_seconds=lease_seconds, now=now, taken_at=held.get("at"))

    # 2b · SENTINEL AGAIN, ONE HEAD. A stale lease is taken over from a holder that may only have been
    #      slow: if it marked `.committed` between step 1 and the takeover, this pass must no-op rather
    #      than replay and anchor a finished window a second time.
    done = _already(store, window)
    if done is not None:
        report_stage(progress, "already", {"root": done.get("root")})
        return PreparedWindow(window=int(window), already=done, progress=progress)
    return _claimed(store, window, claimant, gen, lease, progress=progress, keep_alive=keep_alive)


def _claim_fresh(store: Any, window: int, claimant: str, now: Callable[[], float]) -> tuple:
    """`(0, sentinel)` when this pass CREATED generation 0 of `window`'s lease, `(None, sentinel)` when the
    name was taken — the sentinel (`_already`) read CONCURRENTLY with the create, so the pair costs one
    round trip of latency. A create that raises for any other reason propagates, as the full path's did."""
    from concurrent.futures import ThreadPoolExecutor

    from content.cloud_store import PreoccupiedName
    with ThreadPoolExecutor(max_workers=1) as pool:
        sentinel = pool.submit(_already, store, window)
        try:
            store.put_new(lease_key(window, 0), _lease_body(claimant, now()))
            gen = 0
        except PreoccupiedName:
            gen = None
        finally:
            done = sentinel.result()
    return gen, done


def _claimed(store: Any, window: int, claimant: str, gen: int, lease: "_Lease", *,
             progress: Optional[Callable[[str, Any], Any]], keep_alive: bool) -> PreparedWindow:
    """Steps 2c–3 for a pass that holds `window`'s lease at generation `gen`: report, keep, collect."""
    from content.app_session import collect_actions
    report_stage(progress, "claimed", {"generation": gen})
    # THE KEEPER STARTS WITH THE CLAIM (`_Lease`): the head may wait beside a lane's build and then in the
    # pipeline long before any stage is reported. `keep_alive=False` is for a caller renewing by hand.
    if keep_alive:
        lease.keep(store)

    # 3 · COLLECT — deterministic (recorded_at, key) order; every committer derives the same log
    try:
        log = collect_actions(store, window)
    except BaseException:
        lease.stop()
        raise
    report_stage(progress, "collected", {"actions": len(getattr(log, "actions", ()) or ())})
    return PreparedWindow(window=int(window), log=log, claimant=claimant, lease_gen=gen,
                          progress=progress, lease=lease)


def commit_window(stack: Any, book_uuid: str, channel_id: int, window: int, *, store: Any,
                  signer: Any, committed_at: str,
                  on_committed: Optional[Callable[[list, str], Any]] = None,
                  pipeline: Optional["PipelineStage"] = None,
                  prepared: Optional[PreparedWindow] = None,
                  claimant: Optional[str] = None,
                  message: Optional[str] = None,
                  progress: Optional[Callable[[str, Any], Any]] = None) -> dict:
    """One committer pass over `sessions/s<window>/` (see the module docstring). `store` is the
    book's `content.app_session.SessionStore`; `on_committed(documents, root)` is the optional
    post-anchor hook (e.g. the PUBLIC MIRROR write, itself gated on the ANCHORED visibility marking —
    content-plane §7; the hook runs after the CAS so the marking it re-reads is the anchored one).

    Returns `{done, root, commit_kuri?, actions, already?, empty?}`. Raises when the anchor did not
    land (contention exhausted) or on a merge-unsafe log (`content.action_log.MergeConflict` — §10
    rule 6: surfaced, never silently dropped) — a raise IS the retry signal to the task queue. Raises
    `WindowBusy` when another committer holds the window's lease; a pass that fails after taking the
    lease gives it back (`release_window`) before the raise, so its retry is not held off by itself.

    `message` (optional) is the committer's own account of this window — a git-style commit message the
    person typed when they Stored. It is mapped to the commit yObj's `summary` object
    (`content.kilai_types.commit_summary_from_message`: first line → `title`, the rest → `body`) and rides
    the anchor onto the commit. None (every machine-driven pass — sweep, task retry, drain) leaves the
    commit summary-less, exactly as before. It becomes part of the content-addressed commit; it is the
    Store note, not secret.

    `progress(stage, detail)` hears each stage the pass reaches, in `STAGES` order — or `already` for a
    no-op, `refused` (with the reason) for a pass that failed holding the lease. Unset, a `prepared`
    head's own callback is used. Whatever the callback raises is dropped (`report_stage`). The
    lease is RENEWED throughout by its keeper (`_Lease`), whether or not anybody is listening."""
    if progress is None and prepared is not None:
        progress = prepared.progress
    if prepared is None:
        prepared = prepare_window(store, window, claimant=claimant,       # 1–3 · sentinel, claim, collect
                                  progress=progress)
    else:
        if int(prepared.window) != int(window):
            raise ValueError(f"prepared for window {prepared.window}, asked to commit window {window}")
        if prepared.already is None:
            # **A SUPPLIED HEAD IS SECONDS OLD.** It was taken beside the lane's build, so a duplicate
            # committer had that long to finish this window. One HEAD re-checks the sentinel: the CAS would
            # catch a second anchor anyway, but a finished window should cost no replay and no chain call.
            done = _already(store, window)
            if done is not None:
                report_stage(progress, "already", {"root": done.get("root")})
                if prepared.lease is not None:
                    prepared.lease.stop(wait=False)   # finished by somebody else: nothing left to keep
                prepared = PreparedWindow(window=int(window), already=done)
    if prepared.already is not None:
        return dict(prepared.already)
    lease = _lease_of(prepared)
    if lease is not None:
        lease.keep(store)                          # a hand-built head's keeper; a no-op if already kept

    def stage(name: str, detail: Any = None) -> None:
        report_stage(progress, name, detail)

    try:
        return _commit_prepared(stack, book_uuid, channel_id, window, prepared, store=store, signer=signer,
                                committed_at=committed_at, on_committed=on_committed, pipeline=pipeline,
                                message=message, stage=stage)
    except BaseException as failure:
        if isinstance(failure, Exception):
            report_stage(progress, "refused", {"reason": f"{type(failure).__name__}: {failure}"})
        # EVERY store call in this branch is inside the guard, the sentinel check included (it is in
        # `release_window`): a store error here must never replace the failure that is the retry signal
        # (a `MergeConflict`, say, which the task queue and the operator both need to see as itself).
        try:
            release_window(store, prepared)
        except Exception:  # noqa: BLE001 — never mask the failure that is the retry signal
            logging.getLogger("session_commit").exception(
                "window %s: could not release the lease after a failed commit", window)
        raise
    finally:
        # marked, or failed and already released (which stopped it WAITING): the pass is over. No wait
        # here — an in-flight renewal put must not add its duration to a Store that has landed
        if lease is not None:
            lease.stop(wait=False)


def _commit_prepared(stack: Any, book_uuid: str, channel_id: int, window: int, prepared: PreparedWindow, *,
                     store: Any, signer: Any, committed_at: str,
                     on_committed: Optional[Callable[[list, str], Any]],
                     pipeline: Optional["PipelineStage"],
                     message: Optional[str] = None,
                     stage: Callable[[str, Any], Any]) -> dict:
    """Steps 4–7 of `commit_window` for a window whose lease this pass holds (its keeper renews it). `stage`
    reports; the anchor calls it at each of its own steps (`read_chain` … `landed`). `message`, if given,
    is mapped to the commit `summary` and rides the anchor onto the commit yObj."""
    log = prepared.log
    from content.kilai_types import commit_summary_from_message
    summary = commit_summary_from_message(message)   # None → no summary, today's behaviour

    if not log.actions:
        # a closed window with no actions (janitor sweep litter, a pre-ACK crash) — mark against the
        # live root so the sentinel records what the world looked like; nothing to anchor
        root = stack.mnembook.channel_custodian_metadata(channel_id)
        _mark(store, window, root=root, commit_kuri=None, actions=0)
        stage("marked", {"root": root, "commit_kuri": None, "actions": 0})
        return {"done": True, "empty": True, "root": root, "actions": 0}

    # 4–5 · PREPARE + COMMIT — the whole §6 content-plane pipeline in one call: file the net adds'
    # arikuris once, replay the log onto the live base (rebase on contention), push the closure
    # (create-only, size+crc32c recorded), presence-gate the FINAL closure incl. the signed
    # commit-summary (actions_count = len(log.actions)), CAS the root. `anchor_window` routes a
    # delta-safe book through the O(commit) anchor_actions_delta and everything else through the
    # result-identical full anchor_actions — transparent to this caller.
    res = stack.anchor_window(book_uuid, channel_id, log, signer=signer, committed_at=committed_at,
                              summary=summary, progress=stage,
                              **({"pipeline": pipeline} if pipeline is not None else {}))
    if not getattr(res, "landed", False):
        raise RuntimeError(f"window {window} anchor did not land on {book_uuid} (contention "
                           f"exhausted) — retryable; the task queue's backoff is the re-drive")

    # 6 · MARK — the recovery sentinel {root}; a concurrent committer marking first is fine
    _mark(store, window, root=res.root_kuri, commit_kuri=res.commit_kuri, actions=len(log.actions))
    stage("marked", {"root": res.root_kuri, "commit_kuri": res.commit_kuri, "actions": len(log.actions)})

    # OCC: actions dropped as stale-base (a concurrent write to the same path won the race). Surface them —
    # they were optimistically ACK'd to their author, so a caller may want to notify/re-drive; we at least
    # log + report, never silently lose. `applied = actions filed − rejected`.
    rejected = list(getattr(res, "rejected", ()) or ())
    if rejected:
        logging.getLogger("session_commit").info(
            "window %s on %s: dropped %d stale-base update(s) (first-writer-wins): %s",
            window, book_uuid, len(rejected), [a.path for a in rejected])

    # 7 · MIRROR (public content only) — the caller's hook, gated on the ANCHORED marking. Only the
    # APPLIED adds mirror (a dropped update never landed, so its content must not be mirrored as live).
    if on_committed is not None:
        _dropped_paths = {a.path for a in rejected}
        docs = [{"path": a.path, "kuri": a.content_kuri or a.leaf_kuri, "kind": a.kind}
                for a in log.actions if a.path not in _dropped_paths]
        on_committed(docs, res.root_kuri)

    return {"done": True, "root": res.root_kuri, "commit_kuri": res.commit_kuri,
            "actions": len(log.actions), "applied": len(log.actions) - len(rejected),
            "rejected": [{"path": a.path, "leaf_kuri": a.leaf_kuri, "base_kuri": a.base_kuri}
                         for a in rejected]}


class PipelineStage:
    """One lane's place in a pipeline of lanes anchoring on ONE channel.

    Each lane's anchor is a compare-and-swap on the same custodian metadata, signed by that lane's person,
    so the SUBMITS must land in lane order — but nothing before the submit has to wait. As soon as a lane
    has built its commit it `publish`es the state it will leave AND every object that state needs and that
    is not yet durable — its own and those it inherited from the lanes before it. The next lane may build
    on that state, reading those objects from memory while they are still being written, and waits for the
    lane before it only at its own submit — by which point they are durable.

    **LANE ORDER IS TRANSITIVE.** A lane is `finished` only once it AND every lane before it are: a lane that
    raised early, had nothing to do, or was already committed still holds its successor until the lanes
    before it are done (a test gate: otherwise lane 3 raced lane 1 past a failed lane 2).

    **A PREDICTION IS CHECKED ONLY WHERE IT WAS USED.** `anchor_state()` hands a lane its predecessor's
    predicted state and marks this attempt as BUILT ON IT; `before_submit` then requires the predecessor to
    have landed exactly that root AND commit head — the pallet compares only the root, so a duplicate
    committer landing the same root would otherwise leave this lane chained to a commit that never landed.
    A retry reads the live chain (`reading_live()`), and a base read live is left to the pallet's own
    compare-and-swap — a lane is never refused for building on what the chain actually says."""

    def __init__(self, predecessor: Optional["PipelineStage"] = None, *,
                 timeout: float = PIPELINE_WAIT_SECONDS):
        import threading
        self._pred = predecessor
        self._timeout = float(timeout)
        self._cond = threading.Condition()
        self.predicted: Optional[dict] = None
        self.objects: dict = {}                  # every not-yet-durable object `predicted` needs
        self.landed_root: Any = None
        self.landed_head: Any = None
        self.finished = False
        self.used_prediction = False             # this lane's CURRENT attempt is built on the predecessor's

    def anchor_state(self) -> Optional[dict]:
        pred = self._pred
        self.used_prediction = False
        if pred is None:
            return None
        with pred._cond:
            pred._cond.wait_for(lambda: pred.predicted is not None or pred.finished, timeout=self._timeout)
            predicted = pred.predicted
            landed_elsewhere = pred.finished and (predicted is None
                                                  or pred.landed_root != predicted.get("root")
                                                  or pred.landed_head != predicted.get("head"))
        if predicted is None or landed_elsewhere:
            return None
        self.used_prediction = True
        return {k: predicted[k] for k in ("root", "head", "size", "policy")}

    def reading_live(self) -> None:
        """This lane's next attempt reads the live chain: no prediction, no inherited objects."""
        self.used_prediction = False

    def predecessor_objects(self, base: Any) -> dict:
        pred = self._pred
        if pred is None or not base or not self.used_prediction:
            return {}
        with pred._cond:
            if pred.predicted is not None and pred.predicted.get("root") == base:
                return dict(pred.objects)
        return {}

    def publish(self, prepared: dict, objects: dict) -> None:
        """This lane's commit is built: the state it will leave, and every object that state needs that is
        not yet durable (the caller includes what it inherited, so lane 3 can read lane 1's objects)."""
        with self._cond:
            self.predicted = dict(prepared)
            self.objects = dict(objects)
            self._cond.notify_all()

    def wait_turn(self) -> None:
        """Wait for the lane before this one (and so every lane before it) to be finished."""
        from mnembook.client import ChainError
        pred = self._pred
        if pred is None:
            return
        with pred._cond:
            if not pred._cond.wait_for(lambda: pred.finished, timeout=self._timeout):
                raise ChainError("pipeline: the lane before this one did not finish in time — Mismatch")

    def before_submit(self, prepared: dict) -> None:
        from mnembook.client import ChainError
        self.wait_turn()
        pred = self._pred
        if pred is None or not self.used_prediction:
            return
        with pred._cond:
            predicted = pred.predicted or {}
            if not (pred.landed_root == predicted.get("root") == prepared.get("base")
                    and pred.landed_head == predicted.get("head") == prepared.get("prev")):
                raise ChainError("pipeline: the lane this commit was built on did not land where it said "
                                 "— Mismatch")

    def done(self, landed_root: Any, landed_head: Any = None) -> None:
        with self._cond:
            self.landed_root = landed_root
            self.landed_head = landed_head
            self.finished = True
            self._cond.notify_all()


def run_pipelined(lanes: list, *, timeout: float = PIPELINE_WAIT_SECONDS) -> list:
    """Run lane callables — each `lane(stage) -> dict`, typically `lambda st: window.commit(w, pipeline=st)` —
    as a pipeline on one channel. Returns one entry per lane, in order: the lane's result dict, or the
    exception it raised (a person's failure is their own; the others still run).

    Lane k+1's store work overlaps lane k's submit and landing; the submits land in lane order. A lane is
    `done` for the pipeline only once its whole commit returned — anchored, index refreshed, marked — AND
    the lane before it is done, so the order holds past a lane that failed or had nothing to do."""
    from concurrent.futures import ThreadPoolExecutor
    stages: list = []
    for _ in lanes:
        stages.append(PipelineStage(stages[-1] if stages else None, timeout=timeout))

    def run(i: int):
        landed = head = None
        try:
            out = lanes[i](stages[i])
            if isinstance(out, dict) and out.get("done"):
                landed, head = out.get("root"), out.get("commit_kuri")
            return out
        except Exception as e:  # noqa: BLE001 — returned, not raised: one lane is not the others
            return e
        finally:
            try:
                stages[i].wait_turn()            # TRANSITIVE: never finished before the lanes before it
            except Exception:  # noqa: BLE001 — a timed-out predecessor must not keep this lane unfinished
                pass
            stages[i].done(landed, head)
    if not lanes:
        return []
    with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
        return list(pool.map(run, range(len(lanes))))


def _mark(store: Any, window: int, *, root: Any, commit_kuri: Any, actions: int) -> None:
    from content.app_session import committed_key
    from content.cloud_store import PreoccupiedName
    payload = json.dumps({"root": root, "commit_kuri": commit_kuri, "actions": int(actions)},
                         sort_keys=True).encode("utf-8")
    try:
        store.put_new(committed_key(window), payload)
    except PreoccupiedName:
        pass   # another committer marked first — same log, same converged root
