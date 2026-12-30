"""An archive whose chain node may be asleep: the room looks without waking it, and wakes it when a person's act needs it.

A self-hosted archive on Google Cloud can let its chain node sleep while nobody uses it. THE RELAY IS THE ROOM'S ONE WAY IN: the
room never asks the node or the service that starts it. The relay offers two things for this:

    a read with `X-Mnem-Look: 1`    never wakes the node and does not count as a use; while the node is not up the answer is
                                    503 {"asleep": true, "phase", "detail"}
    POST /chain/wake                wakes it, counts as a use, answers at once: {"awake", "phase", "words"}

A PAGE ONLY LOOKS (`look_only`). Every relay client of the room sends that header. While the chain sleeps nothing can be written
to it, and it goes to sleep only when the index has read all of it, so a book's root and latest commit are then the ones the index
gives (`BookService._stacks`), and the book opens from the index and the media.

AN ACT A PERSON CONFIRMS WAKES IT FIRST, before anything is checked or signed. There are two places:

  - `WakeFirst`, in front of the routes in `ACTS`. While the chain is not up the route is NOT entered: the answer is 503 with
    `X-Room-Asleep`, and nothing was done. The page (ui/static/awake.js) and the scripts (ops/_asleep.py) send the very same
    request again until it is let in, and every check of the route (the paths, the identity, the target card, the graph gate, a
    head that moved) runs then, after the wake. THE BATCH IS PINNED while they wait: the same request says nothing of what is
    staged, and minutes pass. The first answer gives a fingerprint of it (`X-Room-Batch`), which comes back with every try, and
    a batch that changed meanwhile is refused (`BatchChanged`). A page that is closed sends nothing more: what was staged
    stays staged.
  - `need`, where the room signs without a request in front of it, or one that is not in `ACTS` (`StagingService.approve`, the
    18-second window at start-up). It waits, for so long and no longer; and where a
    request does have somebody in front of it, it does not wait but says so at once, so that nothing is signed after they left.

Nothing here ever sends a signed act again: a request is repeated only while the answer to it was that it was not let in.

A relay without such a node, one from before this (404), and one that does not answer are all taken for awake: the act then goes on
as it did before there was any of this, and says itself what is wrong.
"""
from __future__ import annotations

import contextlib
import contextvars
import glob
import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

from .session import JoinError

HEADER = "X-Room-Asleep"
#: what was staged when the act was first not let in: sent back with each further try
BATCH = "X-Room-Batch"
#: how long an act waits for the chain. The relay's side gives up after ten minutes
WAIT = 12 * 60.0
STEP = 5.0
#: how long what the relay said is kept: seen by a page, awake after a wake, and a relay that has no such node
SEEN, WOKEN, NEVER = 10.0, 60.0, 10 * 60.0
COMING = ("waking", "stopping", "closing")

SLEEPS = "This archive's chain is asleep. It wakes when you save."
WAKING = "Waking the chain, this can take a few minutes."

#: THE ACTS A PERSON CONFIRMS that need the chain, under /api/archives/<archive>/. A read is never here, nor anything a page does by
#: itself. The two plans are: a mint or a transfer can only be shown from the chain. A route that pushes or files and is left out
#: is safe (`need`); one that signs in another way must be here. A machine's mail is not: it is only staged unless the person lets it
#: be pushed, and then it asks for the chain itself, before it stages (`MachineMail.send`).
ACTS = re.compile(
    r"^/api/archives/(?P<archive>[^/]+)/(?:"
    r"books/[^/]+/(?:approve|keep-push|keys/request|use-delivered-key|repo/run|drive/connect|nft/plan|nfts/(?:push|transfer|close|keep-landed))"
    r"|nfts/transfer/plan|requests|seats/[^/]+/run|me/confirm|crossings/commit|mail-book/file|namespace-designs/[^/]+/send"
    r"|machine/register/confirm|machines/(?:invite|cancel|confirm)/confirm"
    r")/?$|^/api/join/(?P<joining>[^/]+)/(?P<step>bind-principal|register)/?$")
#: the two confirmations whose archives are written in what they confirm, not in their path
DRAFT = re.compile(r"^/api/drafts/(?P<did>[^/]+)/push/(?P<pid>[^/]+)/confirm/?$")
APP = re.compile(r"^/api/app-pushes/(?P<pid>[^/]+)/confirm/?$")

#: the acts that push what is staged, and in which books: the named one, or any of the archive
ONE_BATCH = re.compile(r"^/api/archives/(?P<archive>[^/]+)/books/(?P<book>[^/]+)/approve/?$")
ANY_BATCH = re.compile(r"^/api/archives/(?P<archive>[^/]+)/(?:books/[^/]+/nfts/[^/]+|crossings/commit)/?$")

_ACTING: "contextvars.ContextVar[bool]" = contextvars.ContextVar("room_chain_act", default=False)
#: true while an HTTP request is being answered: somebody waits for it, and closing the page would not stop it
_ASKED: "contextvars.ContextVar[bool]" = contextvars.ContextVar("room_chain_asked", default=False)


@dataclass(frozen=True)
class State:
    awake: bool
    phase: str = ""
    words: str = ""                 # for a person, as the relay gave them

    @property
    def coming(self) -> bool:
        return not self.awake and self.phase in COMING


UP, DOWN = State(True), State(False, "asleep")


class ChainAsleep(JoinError):
    """The chain is not up, so this was not done. `state` is what the relay said."""

    def __init__(self, archive: str, state: State, text: str = "") -> None:
        super().__init__(text or state.words or SLEEPS)
        self.archive, self.state, self.batch = archive, state, ""

    def payload(self) -> dict:
        """The answer in front of an act: nothing was done, and the same request may be sent again."""
        if self.state.coming:
            text = f"{WAKING} Nothing was done yet, and what is staged is safe. Send the same request again in a few seconds."
        else:
            text = f"{self.state.words or SLEEPS} Nothing was done, and what is staged is safe."
        return {"error": text, "asleep": True, "waking": self.state.coming, "phase": self.state.phase, "words": self.state.words,
                "archive": self.archive}


class BatchChanged(JoinError):
    """What is staged is not what was confirmed before the chain was woken."""

    def __init__(self) -> None:
        super().__init__("what is staged changed while the chain was waking up, so nothing was stored. Look at it again, then confirm it")


#: inside an act that waited: raises `BatchChanged` when the batch is not the one that was confirmed
_SAME: "contextvars.ContextVar[Optional[Callable[[], None]]]" = contextvars.ContextVar("room_chain_same_batch", default=None)


def same_batch() -> None:
    """Asked by the push itself, under its stage lock."""
    check = _SAME.get()
    if check is not None:
        check()


def fingerprint(places: Any) -> str:
    """Of the staged changes in `places` ([(workspace, book or None for all)]), from the logs on disk. Each staged change has its
    own content and time in there, so the same path staged again is another batch."""
    h = hashlib.sha256()
    for workspace, book in places:
        base = os.path.join(workspace, "worktrees")
        logs = [os.path.join(base, book, "pending-log.json")] if book else sorted(glob.glob(os.path.join(glob.escape(base), "*", "pending-log.json")))
        for path in logs:
            try:
                with open(path, encoding="utf-8") as f:
                    held = f.read()
            except FileNotFoundError:
                continue
            if held.strip() not in ("", "[]"):       # an empty log and none at all are the same
                h.update(json.dumps([path, held]).encode())
    return h.hexdigest()[:32]


@contextlib.contextmanager
def acting() -> Iterator[None]:
    """While something is being signed: only the chain itself says what its state is, never the index in its place."""
    token = _ACTING.set(True)
    try:
        yield
    finally:
        _ACTING.reset(token)


_CHAIN_ONLY: "contextvars.ContextVar[bool]" = contextvars.ContextVar("room_chain_only", default=False)


@contextlib.contextmanager
def chain_only() -> Iterator[None]:
    """Like `acting`, the index is never asked in the chain's place; but this only looks, and wakes nothing."""
    token = _CHAIN_ONLY.set(True)
    try:
        yield
    finally:
        _CHAIN_ONLY.reset(token)


def _http(method: str, url: str, token: Optional[str], timeout: float) -> tuple:  # pragma: no cover - the real thing
    """(status, body); (0, b"") when nothing answered."""
    head = {"accept": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    req = urllib.request.Request(url, method=method, headers=head, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the archive's own relay
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        except (OSError, ValueError, http.client.HTTPException):        # an error whose own answer breaks off
            return e.code, b""
    except (OSError, ValueError, http.client.HTTPException):
        return 0, b""


def _dict(raw: Any) -> dict:
    try:
        got = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return got if isinstance(got, dict) else {}


class ChainAwake:
    """`door(archive)` gives (relay url, its token), or None when this room does not reach that chain through a relay."""

    def __init__(self, door: Callable[[str], Optional[tuple]], *, http: Callable[..., tuple] = _http,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self._door, self._http, self._clock, self._sleep = door, http, clock, sleep
        self._guard = threading.Lock()
        self.acted_at: dict = {}                    # archive -> when the room last did something on it (time.time)
        self._said: dict = {}                       # relay url -> (state, until, whether a wake may trust it)

    def _kept(self, url: str, waking: bool) -> Optional[State]:
        with self._guard:
            state, until, woken = self._said.get(url, (None, 0.0, False))
        return state if state is not None and self._clock() < until and (woken or not waking) else None

    def _keep(self, url: str, state: State, seconds: float, woken: bool) -> State:
        with self._guard:
            self._said[url] = (state, self._clock() + seconds, woken)
        return state

    def _ask(self, archive: str, method: str, path: str) -> State:
        try:
            door = self._door(archive)
        except Exception:  # noqa: BLE001 - an archive that cannot be read says so itself, where it is used
            return UP
        if not door:
            return UP
        url, token = door
        waking = method == "POST"
        kept = self._kept(url, waking)
        if kept is not None:
            return kept
        code, raw = self._http(method, url.rstrip("/") + path, token, 40.0 if waking else 8.0)
        got = _dict(raw)
        if code == 404 or (code == 200 and got.get("keeper") is False):
            return self._keep(url, UP, NEVER, True)
        if code != 200 or not isinstance(got.get("awake"), bool):
            return self._keep(url, UP, SEEN, False)
        state = State(got["awake"], str(got.get("phase") or ""), str(got.get("words") or ""))
        sure = waking and state.awake and state.phase == "awake"        # without a phase, the relay itself could not ask
        return self._keep(url, state, WOKEN if sure else 0.0 if waking else SEEN, sure)

    def look(self, archive: str) -> State:
        """How the chain is, for a page. Never wakes it."""
        return self._ask(archive, "GET", "/chain/state")

    def acted(self, archive: str) -> None:
        """Something is being done on this chain, or just was: a balance read before it is not the balance (kept_reading.py)."""
        self.acted_at[archive] = time.time()

    def wake(self, archive: str) -> State:
        """A person's act needs the chain. Asks once and does not wait."""
        self.acted(archive)
        return self._ask(archive, "POST", "/chain/wake")

    def asleep_after_all(self, archive: str) -> None:
        """A read was just told that the chain sleeps: what a wake said before is over."""
        with contextlib.suppress(Exception):
            door = self._door(archive)
            if door:
                with self._guard:
                    self._said.pop(door[0], None)

    def first(self, *archives: str) -> None:
        """In front of an act: wake the chain (every one of them at once), and refuse the act while one is not up."""
        states = [(a, self.wake(a)) for a in dict.fromkeys(archives)]
        # one that cannot wake now is told first: waiting for the others would not help
        for archive, state in sorted(states, key=lambda s: s[1].coming):
            if not state.awake:
                raise ChainAsleep(archive, state)

    def need(self, archive: str, wait: float = WAIT, wake: Optional[Callable[[], State]] = None,
             stop: Optional[threading.Event] = None) -> None:
        """The same where nobody can send it again: wait up to `wait` seconds. Raises before anything is signed. While a request is
        being answered it does not wait: a person who closed the page would find it signed minutes later. `stop`: the room closes."""
        end = self._clock() + wait
        while True:
            state = wake() if wake else self.wake(archive)
            if state.awake:
                return
            if not state.coming:
                raise ChainAsleep(archive, state, ChainAsleep(archive, state).payload()["error"])
            if _ASKED.get():
                raise ChainAsleep(archive, state, f"{WAKING} Nothing was signed, and what is staged is safe. Try again in a few "
                                                  "minutes.")
            if self._clock() + STEP > end:
                raise ChainAsleep(archive, state, f"The chain has not woken up in {int(wait // 60)} minutes. Nothing was done, and what "
                                                  "is staged is safe. Try again.")
            if stop is None:
                self._sleep(STEP)
            elif stop.wait(STEP):
                raise ChainAsleep(archive, state, "The room was closed. Nothing was signed, and what is staged is safe.")


def _asleep_in(e: BaseException) -> Optional[State]:
    """What the relay said, when `e` is a relay read that was refused because the chain sleeps."""
    cause = e.__cause__
    if not isinstance(cause, urllib.error.HTTPError) or cause.code != 503:
        return None
    try:
        got = _dict(cause.read())
    except Exception:  # noqa: BLE001 - an answer that breaks off is no answer
        return None
    return State(False, str(got.get("phase") or ""), str(got.get("detail") or "")) if got.get("asleep") is True else None


def look_only(mb: Any, archive: str, awake: "Optional[ChainAwake]" = None, *, root: Optional[Callable[[], Any]] = None,
              commit: Optional[Callable[[], Any]] = None) -> Any:
    """Make a relay client one that never wakes the chain by reading it. `root` and `commit` give the book's root and latest commit
    as the index has them, and are asked only while the chain sleeps and nothing is being signed. Any other client is left as
    it is."""
    from mnembook.relay_client import RelayMnembook
    if not isinstance(mb, RelayMnembook) or getattr(mb, "_looks_only", False):
        return mb
    headers, get = mb._headers, mb._http_get                                      # noqa: SLF001 - its own seams

    def read(url: str) -> dict:
        try:
            return get(url)
        except Exception as e:  # noqa: BLE001 - only the one refusal is told apart
            state = _asleep_in(e)
            if state is None:
                raise
            if awake is not None:
                awake.asleep_after_all(archive)
            raise ChainAsleep(archive, state) from e

    def instead(real: Callable, index: Optional[Callable[[], Any]]) -> Callable:
        def ask(channel: int) -> Any:
            try:
                return real(channel)
            except ChainAsleep:
                if index is None or _ACTING.get() or _CHAIN_ONLY.get():
                    raise
                return index()
        return ask

    # what an act reads belongs to the act: it is a use, and the relay waits for the chain rather than say that it sleeps
    mb._headers = lambda: headers() if _ACTING.get() else {**headers(), "X-Mnem-Look": "1"}     # noqa: SLF001
    mb._http_get = read                                                          # noqa: SLF001
    mb.channel_custodian_metadata = instead(mb.channel_custodian_metadata, root)
    mb.channel_commit_head = instead(mb.channel_commit_head, commit)
    mb._looks_only = True                                                       # noqa: SLF001
    return mb


def asleep_response(e: ChainAsleep) -> Any:
    from starlette.responses import JSONResponse
    body = e.payload()
    return JSONResponse(status_code=503, content=body, headers={
        HEADER: "waking" if body["waking"] else "no", "Retry-After": str(int(STEP)), "Cache-Control": "no-store",
        **({BATCH: e.batch} if e.batch else {})})


def archives_of(path: str, drafts: Any = None, app_pushes: Any = None) -> list:
    """The archives a POST to `path` signs on, when it is one of the acts; empty for everything else."""
    m = ACTS.match(path)
    if m:
        return [m["archive"] or m["joining"]]
    try:
        m = DRAFT.match(path)
        if m and drafts is not None:
            plan = drafts._load(m["did"], m["pid"])                             # noqa: SLF001
            return [b["archive"] for b in plan["books"] if b.get("staged")] if plan.get("state") == "staged" else []
        m = APP.match(path)
        if m and app_pushes is not None:
            rec = app_pushes.store.get(m["pid"]) or {}
            return [rec["archive"]] if rec.get("status") == "pending" else []
    except Exception:  # noqa: BLE001 - what is wrong with it, the route itself says
        return []
    return []


def batches_of(path: str, drafts: Any = None) -> list:
    """[(archive, book or None for every book)]: whose staged changes a POST to `path` pushes without naming what they hold."""
    for pattern in (ONE_BATCH, ANY_BATCH):
        m = pattern.match(path)
        if m:
            return [(m["archive"], m.groupdict().get("book"))]
    m = DRAFT.match(path)
    if m and drafts is not None:
        with contextlib.suppress(Exception):
            return [(b["archive"], b["book"]) for b in drafts._load(m["did"], m["pid"])["books"] if b.get("staged")]     # noqa: SLF001
    return []


class WakeFirst:
    """Pure ASGI, the innermost layer: every guard of the room (the local Host, the same-origin signal, the pinned identity, what an
    inbox processor may do) has let the request through before the chain is woken for it. `wake(path, query, batch)` raises ChainAsleep, or
    BatchChanged when what is staged is not `batch` any more, and says whether the request is an act; one that is let in runs as one
    (`acting`). It may give a check instead of True, which the push asks once more under its own lock (`same_batch`)."""

    def __init__(self, app: Any, wake: Callable[[str, bytes, str], Any]) -> None:
        self.app, self.wake = app, wake

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        act: Any = False
        if scope.get("method") == "POST":
            from starlette.concurrency import run_in_threadpool
            batch = next((v.decode("latin-1") for k, v in scope.get("headers") or [] if k == BATCH.lower().encode()), "")
            try:
                act = await run_in_threadpool(self.wake, scope.get("path") or "", scope.get("query_string") or b"", batch)
            except ChainAsleep as e:
                await asleep_response(e)(scope, receive, send)
                return
            except BatchChanged as e:
                from starlette.responses import JSONResponse
                await JSONResponse(status_code=409, content={"error": str(e), "batch_changed": True})(scope, receive, send)
                return
        token, same = _ASKED.set(True), _SAME.set(act if callable(act) else None)
        try:
            with acting() if act else contextlib.nullcontext():
                await self.app(scope, receive, send)
        finally:
            _SAME.reset(same)
            _ASKED.reset(token)
