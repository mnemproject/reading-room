"""The anchoring lane — the room's writes ride an 18-second window and anchor ONCE, with the user's
own key.

Until now each filing was its own push: clone a throwaway worktree, stage the leaf, anchor, discard.
Two clicks a few hundred milliseconds apart were two genuinely concurrent pushes on ONE operator key,
racing for one channel lock and — before the per-key signing lock — for one nonce, where the loser was
simply lost. This module puts those filings on `bootstrap.kilai_window.KilaiWindow` instead: the ask
is sealed and recorded the moment it is made, the request path never touches the chain, and one
committer anchors the whole window a few seconds later.

The signing stays HERE. The window's committer is called in this process with the user's own signer,
so the commit yObj carries their address and signature exactly as the per-filing push did — nothing
moves to a server and no shared hand is introduced. Cross-operator contention is the anchor's existing
business: the rebase loop replays onto whatever the tree is now, and a window that loses the lock keeps
its actions and is retried by the next sweep rather than lost.

One lane per (archive, book). The worktree is PERSISTENT — unlike the throwaway dep dirs, because the
lane outlives a single filing — and the session store is a directory under the archive's workspace, so
an ask acked while the room was open still anchors after a restart (`sweep_due`, called at start-up).

`status()` is what the bottom bar reads. It says only what is true: how many asks are waiting, when
their window closes, whether a commit is in flight, and what the last one did. An ack is NOT an
anchor, and the bar is the one place that says so.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from typing import Any, Optional

from . import chain_awake
from .session import JoinError, _call

# What the bar shows after a commit lands, before it falls back to idle. Long enough to read, short
# enough that a stale "anchored" never sits under a fresh filing.
LANDED_LINGER_SECONDS = 12.0

# How long before a window whose anchor did not land is tried again. Long enough that a busy channel is
# not hammered, short enough that an operator watching the bar sees it resolve.
RETRY_DELAY_SECONDS = 20.0
#: How often a lane that signs in a browser extension looks again for an open room page to ask.
EXTENSION_WAIT_SECONDS = 30.0
#: How often a lane whose archive's chain is waking looks again, and how often when it cannot wake now (its owner paused it).
WAKING_SECONDS, ASLEEP_SECONDS = 15.0, 5 * 60.0


class Lane:
    """One book's window: the worktree, the session store, the committer, and the last outcome."""

    def __init__(self, archive: str, book: str, channel: int, window: Any, signer_address: str = "",
                 now: Optional[Any] = None, on_landed: Optional[Any] = None,
                 identity: Optional[str] = None, extension: bool = False, source: str = "",
                 wake: Optional[Any] = None):
        self.archive, self.book, self.channel = archive, book, channel
        self.identity = identity            # the identity whose key signs this lane's anchors
        self.window = window
        self._commit = window.commit          # the raw committer; `commit` below is what everything calls
        self._clock = now or time.time
        self._commit_guard = threading.Lock()
        # told when a window lands, so whoever recorded the filings can close their own record of them
        self._on_landed = on_landed
        self.signer_address = signer_address
        # AN IDENTITY HELD IN A BROWSER EXTENSION signs only with the person there (docs/extension-identity-plan.md
        # §5): its lane never anchors unattended. With no room page open that can sign with its wallet (`source`), a
        # due window waits and says so; the next such page is asked ONCE. A refusal or an unanswered popup is not
        # asked again by a timer — the bar says so, and "anchor now" asks again.
        self.extension = extension
        self.source = source
        self._wake = wake                   # () -> chain_awake.State: wakes a chain that sleeps, and says how it is
        self.committing = 0                 # how many actions the in-flight commit carries (0 = none)
        self.committing_window: Optional[int] = None    # …and WHICH window, so `status` can tell an
                                                        # anchor in progress from one nothing is doing
        self.keyed_at = 0                   # `Anchoring._forgotten` when it was built: another count now means the
                                            # book's key was switched, and this lane would seal with the old one
        self.last: Optional[dict] = None    # {at, ok, actions, root, commit_kuri, error}
        self._guard = threading.Lock()

    # -- the committer, wrapped so the bar can see it happening ------------------------------------

    def commit(self, window_id: int) -> dict:
        """Anchor one window, and let the bar watch it happen. This REPLACES `KilaiWindow.commit` on the
        instance (see `Anchoring._build`), so the timer, the start-up sweep and a flush all come through
        here — there is one place that knows a commit is in flight, and no path that bypasses it."""
        with self._commit_guard:              # ONE commit at a time on a lane: the timer, a flush and
            # the start-up sweep can all arrive together, and `anchor_window`'s non-delta path
            # shares a mutable TreeBook on the stack
            return self._commit_locked(int(window_id))

    def _commit_locked(self, window_id: int) -> dict:
        if self.extension:
            from .signing import QUEUE
            if not QUEUE.page_open(self.source or None):
                self._record({"at": self._clock(), "ok": False, "actions": 0, "root": None, "commit_kuri": None,
                              "empty": False, "waiting": True,
                              "error": "waiting for your signature — open the Reading Room in the browser with "
                                       + (self.source or "your wallet")})
                self.rearm(window_id, delay=EXTENSION_WAIT_SECONDS)
                return {"done": False, "waiting": True, "actions": 0}
        keys = self.window.store.list_keys(f"sessions/s{int(window_id)}/")
        # only the ACTIONS: `.committing` is written by the committer's first attempt and never removed,
        # so counting every key made a one-ask retry read "anchoring 2 filings…"
        actions = sum(1 for k in keys if k.endswith(".action"))
        if actions and self._wake is not None:
            state = self._wake()
            if not state.awake:             # nothing was signed; the filings are kept and the timer comes back for them
                from .chain_awake import SLEEPS, WAKING
                self._record({"at": self._clock(), "ok": False, "actions": actions, "root": None, "commit_kuri": None,
                              "empty": False, "waiting": True, "asleep": "waking" if state.coming else "asleep",
                              "error": f"{WAKING if state.coming else state.words or SLEEPS} What you filed is safe."})
                self.rearm(window_id, delay=WAKING_SECONDS if state.coming else ASLEEP_SECONDS)
                return {"done": False, "waiting": True, "actions": 0}
        pending = actions or 1
        with self._guard:
            self.committing, self.committing_window = pending, int(window_id)
        try:
            with chain_awake.acting():
                res = self._commit(window_id)
        except Exception as e:              # noqa: BLE001 — the bar must SHOW a failed anchor, and the
            from .signing import SigningError
            if self.extension and isinstance(e, SigningError):
                # THE PERSON SAID NO, OR DID NOT ANSWER. Asked once; a timer asking again every 20 s is a popup that
                # never goes away. The window stays owed, the bar says so, and "anchor now" asks again.
                self._record({"at": self._clock(), "ok": False, "actions": pending, "root": None,
                              "commit_kuri": None, "empty": False, "waiting": True,
                              "error": f"your wallet did not sign the anchor ({e}) — press “anchor now” to ask again"})
                raise
            self._record({"at": self._clock(), "ok": False, "actions": pending,
                          "root": None, "commit_kuri": None, "empty": False, "error": str(e)})
            # …and something must actually come back for it. Without this the only retry in a running
            # room was the operator pressing the button: a window's timer fires once (the client drops
            # the name as it fires) and nothing else sweeps an older failed window, so the bar said
            # "retrying" about a window nothing would touch again until the next start.
            self.rearm(window_id, delay=RETRY_DELAY_SECONDS)
            raise                           # the raise is still the caller's signal that it did not land
        finally:                            # signal `commit_due` and `flush` read
            with self._guard:
                self.committing, self.committing_window = 0, None
        self._record({"at": self._clock(), "ok": bool(res.get("done")),
                      "actions": res.get("actions", 0), "root": res.get("root"),
                      "commit_kuri": res.get("commit_kuri"), "empty": bool(res.get("empty")),
                      "error": None})
        if res.get("done") and self._on_landed is not None:
            try:
                self._on_landed(self.archive, int(window_id), res)
            except Exception:  # noqa: BLE001 — a bookkeeping failure must not un-land a landed anchor
                logging.getLogger("readingroom").exception("could not mark window %s landed", window_id)
        # the COMMITTER's own contract, returned unchanged — this stands in for `KilaiWindow.commit`,
        # and `commit_due`/`flush` read `done` off it
        return res

    def _scheduled_windows(self) -> set:
        """The windows a timer is still going to fire for — read from the task client by name, which is
        the same name `record_and_schedule` armed (`commit_task_name`)."""
        from content.app_session import commit_task_name

        pending = getattr(self.window.tasks, "pending", None)
        if not callable(pending):
            return set()
        names, out = set(pending()), set()
        for x in self.window.due():
            if commit_task_name(self.book, x) in names:
                out.add(x)
        return out

    def rearm(self, window_id: int, *, delay: float) -> bool:
        """Arm a fresh timer for a window whose anchor did not land, so "it will be retried" is a fact
        rather than a hope. `TimerTaskClient` drops a task's name as it fires, so the name is free to
        re-arm; a client that does not do names returns False and the start-up sweep stays the retry."""
        import json as _json

        from content.app_session import commit_task_name

        create = getattr(self.window.tasks, "create_named", None)
        if not callable(create):
            return False
        return bool(create(commit_task_name(self.book, int(window_id)),
                           fire_at=self._clock() + float(delay), url="local://commit-window",
                           payload=_json.dumps({"book": self.book, "w": int(window_id)},
                                               sort_keys=True).encode("utf-8")))

    def _record(self, summary: dict) -> None:
        with self._guard:
            self.last = summary

    def status(self, now: Optional[float] = None) -> dict:  # noqa: D401
        """This lane's line in the bar. `waiting` counts the OPEN window only — a closed window with
        actions is `owed`, which is a different sentence (it is late, not pending)."""
        from content.app_session import committed_key, session_name

        now = self._clock() if now is None else now
        # the window a NEW filing would join — `_window()`, not bare clock arithmetic, because a flush
        # raises the floor past the window it closed. Reading the clock here counted a just-flushed
        # window's actions as still waiting, and the bar said "1 filing anchoring in 12s" about an ask
        # that was already on chain.
        w = self.window._window()           # noqa: SLF001
        store = self.window.store
        waiting = 0 if store.exists(committed_key(w)) else sum(
            1 for k in store.list_keys(f"sessions/{session_name(w)}/") if k.endswith(".action"))
        # A closed window is not automatically LATE: its own timer is usually about to fire, and for the
        # two seconds of grace plus the length of a real chain round trip the bar turned copper and said
        # the window was owed after every ordinary filing — then offered “anchor now”, which is exactly
        # the concurrent commit the lane would rather not have. Owed means: closed, unanchored, and
        # nothing is coming for it.
        scheduled = self._scheduled_windows()
        with self._guard:
            committing, in_flight = self.committing, self.committing_window
            last = dict(self.last) if self.last else None
        # …and a window being anchored RIGHT NOW is not owed either — it is the most attended-to thing
        # in the lane. Live against one archive the bar read `owed: 2` beside `committing: 2` about the same
        # two windows: the state resolved correctly, the count overstated.
        owed = [x for x in self.window.due() if x not in scheduled and x != in_flight]
        # A window whose timer is armed sits in NO bucket: it is not `waiting` (it has closed), not
        # `owed` (something IS coming for it), and not yet `committing` (the grace has not elapsed).
        # For those seconds the bar fell through to idle and said "nothing waiting to anchor" about a
        # filing that was moments from chain — the countdown ran out and the room went blank. Count
        # what the armed windows hold so the spinner can run from the countdown's end to the receipt.
        pending = 0
        for x in scheduled:
            if x == in_flight or store.exists(committed_key(x)):
                continue
            pending += sum(1 for k in store.list_keys(f"sessions/{session_name(x)}/")
                           if k.endswith(".action"))
        closes_in = None
        if waiting:
            from content.app_session import window_close_at
            closes_in = max(0.0, window_close_at(w) - now)
        return {"archive": self.archive, "identity": self.identity, "book": self.book,
                "channel": self.channel,
                "waiting": waiting, "closes_in": closes_in, "owed": len(owed),
                "committing": committing, "last": last, "scheduled": len(scheduled),
                "scheduled_actions": pending}


class Anchoring:
    """The room's lanes, one per (archive, identity, book) — get-or-create, and the status the bar polls.

    A lane belongs to the identity that opened it: its worktree, its session store and its signer are
    that identity's, and it keeps them after a switch. So the key carries the identity, and anything a
    lane does later — on its own timer, or in the start-up sweep — runs `acting` as that identity, never
    as whichever identity happens to be active by then."""

    def __init__(self, books: Any, now: Optional[Any] = None):
        self.books = books
        self._now = now or time.time      # injectable: a test moves the clock instead of waiting out 18s
        self._lanes: dict = {}
        self._forgotten: dict = {}       # (archive, identity, book) -> how often its lanes were forgotten
        self._guard = threading.Lock()
        # after a window lands, its rows are stamped on the index with the commit that landed them —
        # the stamp the custodian console reads to show who filed a request (readingroom/filing_stamp.py)
        from .filing_stamp import FilingStamper
        self.stamper = FilingStamper(books)

    # -- lanes -------------------------------------------------------------------------------------

    def lane(self, archive: str, book: str, channel: int) -> Lane:
        """The lane for one book, built once. Building clones a shallow worktree (an O(1) clone that
        pulls nothing), so the first filing of a session pays for it and every later one does not."""
        identity = self.books.join.active_identity(archive)
        key = (archive, identity, book, int(channel))
        fp = self.books.door_fingerprint(archive) if hasattr(self.books, "door_fingerprint") else None
        with self._guard:
            lane = self._lanes.get(key)
        if lane is not None and getattr(lane, "door_fp", fp) == fp:
            return lane
        # built OUTSIDE the registry lock — a clone dials the relay, and holding the lock across it
        # would stall the status poll the bar is making at the same moment
        with self.books._build_lock(("lane",) + key):   # noqa: SLF001 — the room's own per-key lock
            with self._guard:
                lane = self._lanes.get(key)
            if lane is not None and getattr(lane, "door_fp", fp) == fp:
                return lane
            if lane is not None:
                # built through another door or endpoints (the archive moved, or the door changed): close it
                # and build again. Its acked filings are on disk (`lanes/<book>-<ch>/session`) and the new
                # lane anchors them, through the door the archive has now.
                with self._guard:
                    self._lanes.pop(key, None)
                try:
                    lane.window.close()
                except Exception:               # noqa: BLE001 — nothing acked is lost: it is on disk
                    pass
            while True:
                with self._guard:
                    before = self._forgotten.get(key[:3], 0)
                lane = self._build(archive, identity, book, int(channel))
                lane.door_fp, lane.keyed_at = fp, before
                with self._guard:
                    if self._forgotten.get(key[:3], 0) == before:
                        self._lanes[key] = lane
                        break
                lane.window.close()              # the book's key was switched while this was built: build with the new one
        return lane

    def open_lane(self, archive: str, book: str, channel: int) -> Optional[Lane]:
        """The lane this book has open now, or None. Never builds one."""
        with self._guard:
            return self._lanes.get((archive, self.books.join.active_identity(archive), book, int(channel)))

    def no_filing(self, archive: str, book: str):
        """The lock every filing into this book records under (`_recorded_under_it`). Held while the book's key is
        switched, so a filing is sealed and counted before the switch looks, or refused after it."""
        return self.books._build_lock(("filing", archive, book))   # noqa: SLF001 — the room's own per-key lock

    def forget(self, archive: str, identity: Optional[str], book: str) -> None:
        """Close this book's lanes, built with a key that is no longer the book's; the next filing builds one again.
        What a lane accepted is on disk. A lane being built meanwhile is not kept (`lane`)."""
        with self._guard:
            self._forgotten[(archive, identity, book)] = self._forgotten.get((archive, identity, book), 0) + 1
            gone = [self._lanes.pop(k) for k in list(self._lanes) if k[:3] == (archive, identity, book)]
        for lane in gone:
            try:
                lane.window.close()
            except Exception:                   # noqa: BLE001 — nothing acked is lost: it is on disk
                pass

    def _recorded_under_it(self, lane: Lane) -> None:
        """Every way to record into the lane's window takes the book's filing lock, and refuses once the
        book's lanes were forgotten after this one was built (even one a door change had already dropped): whoever took it
        before the switch would seal with the old key."""
        def under(record):
            def recorded(*a, **k):
                as_filer = self.books.join.acting(lane.archive, lane.identity) if lane.identity else contextlib.nullcontext()
                with as_filer, self.no_filing(lane.archive, lane.book):
                    with self._guard:
                        now = self._forgotten.get((lane.archive, lane.identity, lane.book), 0)
                    if now != lane.keyed_at:
                        raise JoinError("this book's key was switched while this was being filed; nothing was filed. "
                                        "Try again")
                    return record(*a, **k)
            return recorded
        for name in ("record_add", "record_many", "record_delete", "record_media"):
            setattr(lane.window, name, under(getattr(lane.window, name)))

    def _build(self, archive: str, identity: Optional[str], book: str, channel: int) -> Lane:
        from bootstrap.kilai_window import KilaiWindow
        from content.app_session import FileSessionStore
        from content.kilai import KilaiLocal

        ws = self.books.join.workspace(archive)
        # PERSISTENT, unlike `_fresh_dep_dir`: the lane outlives the filing that opened it, and the
        # session store beside it is what makes an acked ask survive closing the room
        dep_dir = os.path.join(ws, "lanes", f"{book}-{channel}")
        os.makedirs(dep_dir, exist_ok=True)
        origin, local, key, signer = _call(self.books._stacks_for,  # noqa: SLF001
                                           archive, book, channel, dep_dir)
        kl = _call(KilaiLocal.clone, origin_book_uuid=book, origin_channel_id=channel,
                   origin_stack=origin, local_stack=local, key=key,
                   project_path=os.path.join(dep_dir, "clone-project.json"),
                   signer=signer, shallow=True)
        address = getattr(signer, "ss58_address", "") or ""
        window = KilaiWindow(kl, store=FileSessionStore(os.path.join(dep_dir, "session")),
                             signer=signer, author=address or "operator", now=self._now)
        lane_of: dict = {}
        lane = Lane(archive, book, channel, window, signer_address=address, now=self._now,
                    on_landed=self._landed_then_stamped(archive, identity, lane_of), identity=identity,
                    extension=callable(getattr(signer, "sign_payload", None)),
                    source=str(getattr(signer, "source", "") or ""),
                    wake=self._wake_as(archive, identity))
        lane_of["lane"] = lane
        self._recorded_under_it(lane)
        # every commit goes through the Lane: the timer fires `window.commit`, `commit_due` and `flush`
        # call it too, so rebinding it here is what makes ALL of them visible to the bar
        window.commit = lane.commit
        return lane

    def _wake_as(self, archive: str, identity: Optional[str]):
        """Wake the archive's chain, as the lane's own identity (its Packet 2 has the relay's address and token)."""
        awake = getattr(self.books, "awake", None)
        if awake is None:
            return None

        def wake():
            try:
                with self.books.join.acting(archive, identity) if identity else contextlib.nullcontext():
                    return awake.wake(archive)
            except Exception:  # noqa: BLE001 — whatever is wrong, the commit says so itself, and arms the timer again
                return chain_awake.UP
        return wake

    def _landed_then_stamped(self, archive: str, identity: Optional[str], lane_of: dict):
        """The lane's landing hook: close the room's own record of the window's filings, then stamp the
        rows it wrote on the index (in the background — the index projects them on its own clock).
        `lane_of["lane"]` is filled once the lane exists: the hook is built before it."""
        mark = self._landed_as(archive, identity)

        def landed(arch: str, window: int, res: dict) -> None:
            try:
                if mark is not None:
                    lane = lane_of.get("lane")
                    mark(arch, window, res, **({"book": lane.book} if lane is not None else {}))
            finally:
                if lane_of.get("lane") is not None:
                    self.stamper.landed(lane_of["lane"], window, res)
        return landed

    def _landed_as(self, archive: str, identity: Optional[str]):
        """`mark_window_anchored`, run as the lane's own identity: it fires on the lane's timer thread,
        long after the request that filed, and the filing log it closes is that identity's."""
        mark = getattr(self.books, "mark_window_anchored", None)
        if mark is None:
            return None
        if identity is None:
            return mark

        def landed(*a, **kw):
            with self.books.join.acting(archive, identity):
                return mark(*a, **kw)
        return landed

    # -- start-up ----------------------------------------------------------------------------------

    def _owed_on_disk(self) -> list:
        """What the disk says is owed DURING A RUN — the ordinary clock rule, so a window that is still
        open is not counted as late."""
        try:
            return self.owed_lanes(cold=False)
        except Exception:  # noqa: BLE001 — the bar must never take a page down
            return []

    def owed_lanes(self, *, cold: bool = True) -> list:
        """Every lane directory on disk that holds an un-anchored window, read WITHOUT opening a lane
        (no clone, no chain) — a directory walk of `<workspace>/lanes/<book>-<ch>/session`. This is what
        makes the start-up sweep affordable: the room can tell whether it owes anything before deciding
        to dial the relay for it."""
        from content.app_session import FileSessionStore, open_windows, window_id

        # At a COLD START nothing is holding any window open: the timer that would have closed the
        # current one died with the process that armed it. So every window with actions and no
        # `.committed` mark is owed here, the current one included — a floor of "now + 1". (During a
        # RUN the open window is genuinely open and `Lane.due` uses the ordinary clock rule.) Without
        # this, a room closed inside the cadence reported nothing owed until the clock happened to pass
        # the window, and an operator who filed and quit saw their ask sit.
        floor = window_id(self._now()) + 1 if cold else 0
        out = []
        join = self.books.join
        for archive in join.deployments():
            # EVERY identity's lanes, not the active one's: an owed window was acked under the identity
            # that filed it, and it is owed whichever identity the room has switched to since
            try:
                idents = join.identities(archive)
            except JoinError:
                # an archive whose workspace cannot be read owes nothing we can find — and it must not
                # stop the sweep from anchoring every OTHER archive's owed windows
                continue
            for identity in idents:
                base = os.path.join(join.workspace(archive, identity), "lanes")
                if not os.path.isdir(base):
                    continue
                for name in sorted(os.listdir(base)):
                    book, _, ch = name.rpartition("-")
                    if not (book and ch.isdigit()):
                        continue
                    store = FileSessionStore(os.path.join(base, name, "session"))
                    due = open_windows(store, now=self._now(), floor=floor)
                    if due:
                        out.append({"archive": archive, "identity": identity, "book": book,
                                    "channel": int(ch), "windows": due})
        return out

    def sweep_all(self, only: Optional[set] = None, stop: Optional[threading.Event] = None) -> list:
        """Anchor every window a previous run acked and never landed, across every archive.

        A local lane's trigger is a timer in THIS process: quit the room within the window and nothing
        remembers to fire it. Sweeping only when a lane happens to be re-opened would leave an operator
        who filed once and closed the app with an ask that never anchors until they happen to file
        again. So the room sweeps at start-up — and only when `owed_lanes` says there is something to
        sweep, so the ordinary start dials nothing.

        `only`: the lanes to try (`lane` of a result), so that a later pass leaves the others alone: a wallet that said no is not
        asked again, and a window that is open now is not closed early. `stop`: the room closes."""
        results, later = [], []

        def lane_of(owed: dict) -> tuple:
            return owed["archive"], owed.get("identity"), owed["book"], owed["channel"]
        for owed in self.owed_lanes():
            if only is not None and lane_of(owed) not in only:
                continue
            try:
                results.extend(self.sweep_due(owed["archive"], owed["book"], owed["channel"],
                                              identity=owed.get("identity")))
            except chain_awake.ChainAsleep:     # its lane could not even be opened: woken after the others are done
                later.append(owed)
            except Exception as e:  # noqa: BLE001 — one unreachable archive must not stop the others
                results.append({"done": False, "archive": owed["archive"], "error": str(e)})
        wakes = {lane_of(owed): self._wake_as(owed["archive"], owed.get("identity")) for owed in later}
        if len(wakes) > 1:                      # all of them at once, so that a slow one does not hold up the next
            for wake in wakes.values():
                wake()
        for owed in later:
            try:
                self.books.awake.need(owed["archive"], wake=wakes[lane_of(owed)], stop=stop)
                results.extend(self.sweep_due(owed["archive"], owed["book"], owed["channel"],
                                              identity=owed.get("identity")))
            except chain_awake.ChainAsleep as e:
                results.append({"done": False, "archive": owed["archive"], "error": str(e), "asleep": True, "lane": lane_of(owed)})
            except Exception as e:  # noqa: BLE001 — one unreachable archive must not stop the others
                results.append({"done": False, "archive": owed["archive"], "error": str(e)})
        return results

    def flush(self, archive: Optional[str] = None) -> list:
        """Anchor now, without waiting out the cadence — every open lane, or one archive's.

        The window is there so a burst costs one anchor, not so a lone ask waits. An operator who filed
        one thing and wants it on chain presses this; a test uses the same path instead of sleeping.
        `KilaiWindow.flush` raises the window floor first, so an ask filed a second later opens the next
        window rather than joining one already closed."""
        with self._guard:
            lanes = [ln for ln in self._lanes.values() if archive is None or ln.archive == archive]
        out = []
        for ln in lanes:
            w = ln.window._window()             # noqa: SLF001 — the window it is about to close
            try:
                landed = ln.window.flush()      # raises the floor, then commits — through `Lane.commit`
            except Exception as e:              # noqa: BLE001 — reported, never fatal to the caller
                out.append({"done": False, "archive": ln.archive, "error": str(e)})
                continue
            out.append({"done": all(r.get("done") for r in landed), "archive": ln.archive,
                        "window": w, "anchored": sum(r.get("actions", 0) for r in landed)})
        return out

    def sweep_due(self, archive: str, book: str, channel: int,
                  identity: Optional[str] = None) -> list:
        """Anchor anything a previous run acked and never landed. A local lane has no task queue to
        remember its trigger, so this sweep IS the retry.

        It goes through `flush`, not `due` — at a cold start the window that was open when the room
        closed has no timer either, so it has to be closed too, and `flush` is what closes one safely
        (it raises the floor first, so a filing arriving a moment later opens the next window instead
        of joining the one just committed)."""
        if identity is not None:
            with self.books.join.acting(archive, identity):     # the identity that owes it signs it
                lane = self.lane(archive, book, channel)
        else:
            lane = self.lane(archive, book, channel)
        return lane.window.flush()

    # -- the bar -----------------------------------------------------------------------------------

    def status(self) -> dict:
        """Every open lane's state, plus the ONE sentence the bar shows. Nothing here is invented: a
        lane with nothing waiting and no recent commit reports idle, never 'anchored'."""
        with self._guard:
            lanes = list(self._lanes.values())
        rows = [ln.status() for ln in lanes]
        waiting = sum(r["waiting"] for r in rows)
        committing = sum(r["committing"] for r in rows)
        armed = sum(r["scheduled_actions"] for r in rows)
        # Lanes that are OPEN know their own state. A lane that never opened this run — the start-up
        # sweep could not reach the relay, or it is still cloning — knows nothing, and the bar used to
        # read "idle · nothing waiting to anchor" over an acked ask sitting un-anchored on disk. The
        # filesystem is the truth about what is owed, and reading it costs no chain call.
        open_books = {(r["archive"], r.get("identity"), r["book"]) for r in rows}
        unopened = [o for o in self._owed_on_disk()
                    if (o["archive"], o.get("identity"), o["book"]) not in open_books]
        owed = sum(r["owed"] for r in rows) + sum(len(o["windows"]) for o in unopened)
        closes = [r["closes_in"] for r in rows if r["closes_in"] is not None]
        # A lane whose last anchor FAILED with a retry armed is also, by construction, a lane with a
        # scheduled window — so this has to be read before `armed` below, or the bar reports a calm
        # "anchoring…" over an attempt that just did not land. A failure outranks both an imminent
        # retry and the next window's countdown: it is the one reading the reader must not miss.
        failed = [r["last"] for r in rows if r["last"] and not r["last"]["ok"] and r["scheduled"]]
        # A WALLET LANE WAITING ON THE PERSON (E5): not a failure and not an anchor in motion — it needs them
        asking = [r["last"] for r in rows if r["last"] and not r["last"]["ok"] and r["last"].get("waiting")]
        state, note, last = "idle", "", None
        if committing:
            state = "anchoring"
            note = f"anchoring {committing} {_filings(committing)}…"
        elif asking:
            last = max(asking, key=lambda x: x["at"])
            state = last.get("asleep") or "signature"
            note = last["error"]
        elif owed:
            state = "owed"
            note = f"{owed} {'window' if owed == 1 else 'windows'} owed — retrying"
        elif failed:
            last = max(failed, key=lambda x: x["at"])
            state = "failed"
            note = "the last anchor did not land — trying again shortly"
        elif armed:
            # closed, unanchored, and its timer is about to fire: the same sentence as `committing`,
            # because from the reader's side it is the same event — the filing is on its way and
            # there is nothing to do. Ahead of `waiting` for the reason `committing` is: an anchor in
            # motion outranks the next window's countdown.
            state = "anchoring"
            note = f"anchoring {armed} {_filings(armed)}…"
        elif waiting:
            state = "waiting"
            secs = int(min(closes)) if closes else 0
            note = f"{waiting} {_filings(waiting)} anchoring in {secs}s"
        else:
            # A LANDED reading is news and fades; a FAILED one is a condition and stays until the
            # retry it promises has actually run. Expiring it on the same timer left the bar reading
            # idle, for the seconds between the linger and the retry, over a window that had not
            # anchored — the same lie in a smaller window.
            recent = [r["last"] for r in rows if r["last"]
                      and self._now() - r["last"]["at"] < LANDED_LINGER_SECONDS]
            if recent:
                last = max(recent, key=lambda x: x["at"])
                if last["ok"] and not last.get("empty"):
                    state = "landed"
                    note = f"anchored {last['actions']} {_filings(last['actions'])}"
                elif not last["ok"]:
                    state = "failed"
                    note = "the last anchor did not land — it will be retried"
        return {"state": state, "note": note, "waiting": waiting, "committing": committing,
                "scheduled_actions": armed,
                "owed": owed, "last": last, "lanes": rows,
                # the bar counts down locally between polls, so it needs the soonest close at the TOP
                # level — reading it per lane meant the seconds only moved when a poll answered
                "closes_in": min(closes) if closes else None}

    def close(self) -> None:
        with self._guard:
            lanes, self._lanes = list(self._lanes.values()), {}
        for ln in lanes:
            try:
                ln.window.close()
            except Exception:               # noqa: BLE001 — shutdown loses nothing that was acked
                pass


def _filings(n: int) -> str:
    return "filing" if n == 1 else "filings"
