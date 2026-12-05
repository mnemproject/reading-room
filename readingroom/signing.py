"""SIGNING IN THE BROWSER EXTENSION (docs/extension-identity-plan.md, E2): how the room asks an identity held in a
browser extension to sign, while vendored code calls `signer.sign(bytes)` synchronously, deep inside a push.

The room hands that code a `BrowserSigner`. Its `.sign()` puts a JOB on the `SigningQueue` and blocks until a room
page answers it, or a deadline passes. Every room page runs a small agent (ui/static/signing.js) that long-polls
the queue, asks the extension to sign (the person approves in the extension's popup), and posts the signature
back. The room CHECKS every signature against the address and the exact bytes before vendored code ever sees it:
an extension that signed something else is refused here, not by the chain later.

Two kinds of job, because an extension has two ways to sign:
- `raw`: off-chain bytes (a commit record, a delegation, an envelope): the extension's `signRaw`, which wraps the
  bytes in `<Bytes>…</Bytes>`. The room records which form came back (`BrowserSigner.last_wrapped`): verifiers on
  substrateinterface ≥ 1.9 accept the wrapping, a strict `sr25519.verify` does not, and which verifiers each write
  reaches is checked per consumer in E3 (plan §7.3).
- `payload`: an extrinsic: the extension's `signPayload` over the fields `MnembookClient.extension_payload`
  builds; the signature is checked against the payload bytes the chain will check (hashed when over 256 bytes).

Nothing is signed with no page open: a job waits only while a page has polled in the last `PAGE_SEEN` seconds,
and otherwise fails at once with a sentence. The queue lives in this process and holds no secret.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from fastapi import Form, Request   # the routes' annotations are resolved against this module (postponed)

#: How long a job waits for the person to approve it in the extension.
DEADLINE = 120.0
#: A page counts as open when it polled the queue this recently.
PAGE_SEEN = 30.0
#: How long one poll waits for a job before answering "nothing".
POLL_WAIT = 25.0
#: A freshly taken job goes back to waiting unless its page claims it (its first `hold`) this soon: a `take` left
#: behind by a page that navigated away (the room cannot see the disconnect through its middleware) takes a job
#: no one will answer, and this hands it on within seconds.
CLAIM = 3.0
#: A claimed job goes back to waiting unless its page keeps holding it this often. Long, because a background
#: tab's timers are slowed to about once a minute.
LEASE = 75.0


class SigningError(Exception):
    """A signature that was not made: refused in the extension, timed out, no page open, or not the right one."""


@dataclass
class Job:
    id: str
    archive: str
    identity: str
    address: str
    source: str                   # the extension's name in window.injectedWeb3
    kind: str                     # "raw" | "payload"
    data: str                     # raw: the bytes as 0x-hex; payload: the payload bytes as 0x-hex (what is checked)
    payload: Optional[dict]       # payload: the SignerPayloadJSON the extension signs
    what: str                     # one line the page shows ("Push 3 files to Photos")
    created: float = field(default_factory=time.monotonic)
    deadline: float = DEADLINE
    claimed: bool = False         # its page held it at least once since it was last taken
    state: str = "waiting"        # waiting | taken | signed | refused | expired
    held_at: float = 0.0          # when its page last said it holds it (taken jobs)
    signature: Optional[bytes] = None
    wrapped: bool = False         # a raw signature made over <Bytes>data</Bytes> (as extensions' signRaw does)
    why: str = ""
    done: threading.Event = field(default_factory=threading.Event)

    def public(self) -> dict:
        return {"id": self.id, "archive": self.archive, "address": self.address, "source": self.source,
                "kind": self.kind, "data": self.data if self.kind == "raw" else None, "payload": self.payload,
                "what": self.what, "seconds_left": max(0, int(self.deadline - (time.monotonic() - self.created)))}


def verify_raw(address: str, data: bytes, signature: bytes) -> Optional[bool]:
    """`False` (plain), `True` (over `<Bytes>data</Bytes>`, the wrapping extensions' signRaw adds) or None when the
    signature is neither: the room records which form it holds, so a consumer that verifies strictly can be told."""
    import sr25519  # noqa: PLC0415
    from substrateinterface.utils.ss58 import ss58_decode
    try:
        pub = bytes.fromhex(ss58_decode(address))
        if sr25519.verify(signature, data, pub):
            return False
        if sr25519.verify(signature, b"<Bytes>" + data + b"</Bytes>", pub):
            return True
    except Exception:  # noqa: BLE001
        pass
    return None


def verify_payload(address: str, payload_bytes: bytes, signature: bytes) -> bool:
    """The chain's own check: the signature is over the payload, or over its blake2-256 when it is over 256 bytes.
    No `<Bytes>` wrapping is accepted here (the chain does not accept it)."""
    import sr25519  # noqa: PLC0415 — shipped with substrateinterface
    from substrateinterface.utils.ss58 import ss58_decode
    msg = hashlib.blake2b(payload_bytes, digest_size=32).digest() if len(payload_bytes) > 256 else payload_bytes
    try:
        return bool(sr25519.verify(signature, msg, bytes.fromhex(ss58_decode(address))))
    except Exception:  # noqa: BLE001
        return False


def _signature_bytes(text: str, kind: str) -> bytes:
    raw = bytes.fromhex(text[2:] if str(text).startswith("0x") else str(text))
    if kind == "payload" and len(raw) == 65 and raw[0] == 1:
        raw = raw[1:]                 # MultiSignature::Sr25519 — the type byte extensions put first
    if len(raw) != 64:
        raise SigningError("the extension returned something that is not an sr25519 signature")
    return raw


class _AnySource(tuple):
    def __contains__(self, item):
        return True


_ANY = _AnySource()


class SigningQueue:
    """The jobs. `ask` must run on a worker thread, never the event loop: the page's `take` route waits on the
    loop, and a job asked for from the loop would block it."""

    def __init__(self):
        self._lock = threading.Condition()
        self._jobs: dict = {}
        self._page_seen = 0.0
        self._source_seen: dict = {}       # wallet name → when a page that can sign with it last polled

    # the room's side
    def ask(self, *, archive: str, identity: str, address: str, source: str, kind: str, data: bytes,
            payload: Optional[dict] = None, what: str = "", deadline: float = DEADLINE,
            with_form: bool = False):
        """A signature by `address` over `data` (raw) or over the payload bytes `data` (payload), made in the
        browser extension. Blocks until the page answers or `deadline` passes. Raises SigningError."""
        if kind not in ("raw", "payload") or (kind == "payload" and not payload):
            raise SigningError("an unknown kind of signing")
        with self._lock:
            if time.monotonic() - self._page_seen > PAGE_SEEN:
                raise SigningError("this identity signs in its browser extension: open the Reading Room in your "
                                   "browser (with the extension) and try again")
            job = Job(id=secrets.token_hex(12), archive=archive, identity=identity, address=address, source=source,
                      kind=kind, data="0x" + bytes(data).hex(), payload=payload, what=what[:200], deadline=deadline)
            self._jobs[job.id] = job
            self._lock.notify_all()
        try:
            if not job.done.wait(deadline):
                with self._lock:                      # an answer that lands at the same moment wins, or loses, whole
                    if job.state in ("waiting", "taken"):
                        job.state, job.why = "expired", "it was not approved in the extension in time"
            if job.state != "signed":
                raise SigningError(f"not signed: {job.why or job.state}")
            return (job.signature, job.wrapped) if with_form else job.signature
        finally:
            with self._lock:
                self._jobs.pop(job.id, None)
                self._lock.notify_all()

    # the page's side
    def try_take(self, *, sources: tuple, archive: Optional[str] = None) -> Optional[dict]:
        """The oldest waiting job this page can sign (its extension is one of `sources`), marked taken; or None.
        A taken job whose page stopped holding it (`hold`) goes back to waiting first. Any call marks a page as
        open. Never blocks: the route waits between calls, so a page that went away takes nothing."""
        now = time.monotonic()
        with self._lock:
            self._page_seen = now
            for name in (sources if isinstance(sources, (tuple, list)) else ()):   # wallets the pages can sign with
                if isinstance(name, str):
                    self._source_seen[name] = now
            for job in self._jobs.values():
                if job.state == "taken" and now - job.held_at > (LEASE if job.claimed else CLAIM):
                    job.state = "waiting"             # its page went away: another page may take it
            for job in sorted(self._jobs.values(), key=lambda j: j.created):
                if job.state == "waiting" and job.source in sources and (archive is None or job.archive == archive):
                    job.state, job.held_at, job.claimed = "taken", now, False
                    return job.public()
        return None

    def hold(self, job_id: str) -> bool:
        """The page still has this job open in the extension's popup (it says so every few seconds)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "taken":
                return False
            job.held_at = self._page_seen = time.monotonic()
            job.claimed = True
            return True

    def next(self, *, archive: Optional[str] = None, wait: float = POLL_WAIT, sources: tuple = None) -> Optional[dict]:
        """`try_take` until a job comes or `wait` passes (for callers on a thread; the page's route waits on the
        event loop instead). `sources` None: any extension."""
        end = time.monotonic() + wait
        while True:
            job = self.try_take(sources=sources if sources is not None else _ANY, archive=archive)
            if job is not None:
                self.hold(job["id"])                  # a caller on a thread is the page itself: it claims at once
                return job
            if time.monotonic() >= end:
                return None
            time.sleep(min(0.2, max(0.0, end - time.monotonic())))

    def answer(self, job_id: str, *, signature: Optional[str] = None, refused: str = "") -> dict:
        """The page's answer: a signature, or why it was not made. A signature is CHECKED here; one that does not
        verify fails the job (the extension signed something else)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state not in ("waiting", "taken"):
                return {"ok": False, "error": "that signing request is no longer open"}
            if refused or not signature:
                job.state, job.why = "refused", (refused or "refused in the extension")[:200]
                job.done.set()
                return {"ok": True}
            try:
                sig = _signature_bytes(signature, job.kind)
            except (ValueError, SigningError) as e:
                job.state, job.why = "refused", str(e)[:200]
                job.done.set()
                return {"ok": False, "error": job.why}
            data = bytes.fromhex(job.data[2:])
            if job.kind == "raw":
                form = verify_raw(job.address, data, sig)
                good = form is not None
                job.wrapped = bool(form)
            else:
                good = verify_payload(job.address, data, sig)
            if not good:
                job.state, job.why = "refused", "the extension's signature is not over what the room asked it to sign"
                job.done.set()
                return {"ok": False, "error": job.why}
            job.state, job.signature = "signed", sig
            job.done.set()
            return {"ok": True}

    def page_open(self, source: Optional[str] = None) -> bool:
        """A room page polled lately — one that can sign with `source` (a wallet's name) when it is named."""
        now = time.monotonic()
        if source is None:
            return now - self._page_seen <= PAGE_SEEN
        return now - self._source_seen.get(source, float("-inf")) <= PAGE_SEEN


#: The room's one queue (the server mounts it; the services that sign read it from here).
QUEUE = SigningQueue()


class BrowserSigner:
    """What vendored code is handed in place of a `Keypair` for an identity held in a browser extension: the same
    two members it uses, `ss58_address` and `sign(data)`, the second asking the extension through the queue."""

    def __init__(self, queue: SigningQueue, *, archive: str, identity: str, address: str, source: str,
                 what: str = ""):
        self.queue, self.archive, self.identity, self.source, self.what = queue, archive, identity, source, what
        self.ss58_address = address
        self.extension = True             # a seam the extrinsic path checks (it must use signPayload instead)
        self.last_wrapped = False         # the last raw signature was over <Bytes>…</Bytes> (consumers told, E3)

    def sign(self, data) -> bytes:
        if isinstance(data, str):
            data = bytes.fromhex(data[2:]) if data.startswith("0x") else data.encode("utf-8")
        elif hasattr(data, "data"):        # a ScaleBytes
            data = bytes(data.data)
        sig, self.last_wrapped = self.queue.ask(archive=self.archive, identity=self.identity,
                                                address=self.ss58_address, source=self.source, kind="raw",
                                                data=bytes(data), what=self.what, with_form=True)
        return sig

    def sign_payload(self, payload_bytes: bytes, payload: dict, what: str = "") -> bytes:
        return self.queue.ask(archive=self.archive, identity=self.identity, address=self.ss58_address,
                              source=self.source, kind="payload", data=bytes(payload_bytes), payload=payload,
                              what=what or self.what)


def mount_signing(app, queue: SigningQueue) -> None:
    """The page's agent (ui/static/signing.js), all over POST so the room's writer guard applies to every call
    (a navigation, a frame or an image from another site cannot take a job), and each carrying `X-Mnem-Agent`,
    which only a script on the room's own page can send:

        POST /api/signing/take        {sources: "mnempass,talisman"} → a job (200) or nothing yet (204)
        POST /api/signing/{id}/hold   the page still has it open in the extension
        POST /api/signing/{id}        {signature} or {refused}

    `take` waits on the event loop (no worker thread held). The room cannot see a page disconnect through its
    middleware, so a job a page took must be claimed at once (`hold`) or it goes back to waiting (`CLAIM`)."""
    import asyncio

    from fastapi.responses import JSONResponse, Response

    def _agent(request: Request):
        if request.headers.get("x-mnem-agent") != "1":
            return JSONResponse({"error": "only the room's own page signs"}, status_code=403)
        return None

    @app.post("/api/signing/take")
    async def take(request: Request, sources: str = Form(""), archive: str = Form("")):
        refused = _agent(request)
        if refused:
            return refused
        names = tuple(n for n in (x.strip()[:60] for x in sources.split(",")) if n)
        if not names:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        loop = asyncio.get_running_loop()
        end = loop.time() + POLL_WAIT
        while True:
            if await request.is_disconnected():          # seen when no middleware hides it; CLAIM covers the rest
                return Response(status_code=204)
            job = queue.try_take(sources=names, archive=archive or None)
            if job is not None:
                return JSONResponse(job, headers={"Cache-Control": "no-store"})
            if loop.time() >= end:
                return Response(status_code=204, headers={"Cache-Control": "no-store"})
            await asyncio.sleep(0.25)

    @app.post("/api/signing/{job_id}/hold")
    async def hold(request: Request, job_id: str):
        refused = _agent(request)
        if refused:
            return refused
        ok = queue.hold(job_id)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 409)

    @app.post("/api/signing/{job_id}")
    async def answer(request: Request, job_id: str, signature: str = Form(""), refused: str = Form("")):
        bad = _agent(request)
        if bad:
            return bad
        out = queue.answer(job_id, signature=signature or None, refused=refused)
        return JSONResponse(out, status_code=200 if out.get("ok") else 409)
