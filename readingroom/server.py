"""The Reading Room server — FastAPI app factory + `readingroom serve` entrypoint.

Routes stay thin; features live in sibling modules and everything mnem-shaped is a verbatim
call into the mnem-archivist checkout (see archivist.py). One origin serves the UI, the JSON
API, and (later PRs) unsealed media bytes — which is also the whole CORS story: there is none.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import threading
import time
import contextlib
from contextlib import asynccontextmanager
from urllib.parse import parse_qs
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import BUILD, __version__
from .sites import site_host_label
from .kept_reading import DAY, stands
from .metarium_api import serve_permalink
from .permalink import host_name
from .session import JoinError
from .sites_api import serve_site
from .target_api import target_refusal
from .app_bridge import PREFIX as APP_BRIDGE_PREFIX, browser_refusal as app_bridge_browser_refusal
from .app_bridge import is_bridge_path as is_app_bridge_path
#: RE-EXPORTED: `Config` lives in wiring.py so the CLI can read the same env contract
#: without importing a web stack. Imported here under its old name because this is where
#: every caller already looks for it.
from .wiring import Config, Core

_UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
_STATIC = os.path.join(_UI, "static")

# STALE ASSETS (2026-11-29): after a restart onto new code, a browser kept the OLD cached /static/join.js beside the
# NEW join.html — /static went out with only ETag + Last-Modified, so the browser cached by heuristic and never asked
# — and the join screen's choices never rendered. Two guards: every page names its assets with a content hash
# (`static()` below, so new code is a new URL and an old cached copy is simply not asked for), and every /static
# answer says `Cache-Control: no-cache` (keep it, but revalidate before use — a cheap 304 on localhost).
_ASSET_HASHES: dict = {}


def static_url(rel: str, root: str = _STATIC) -> str:
    """`/static/<rel>?v=<content hash>` — the URL a template uses for one of the room's own files. The hash is of the
    file's bytes, cached by (path, mtime, size), so an edited file gets a new URL without a restart. A file that is
    not there gets its plain URL (the 404 then says so) rather than an error while the page renders."""
    path = os.path.join(root, rel)
    try:
        st = os.stat(path)
    except OSError:
        return f"/static/{rel}"
    key = (path, st.st_mtime_ns, st.st_size)
    digest = _ASSET_HASHES.get(key)
    if digest is None:
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:12]
        _ASSET_HASHES[key] = digest
    return f"/static/{rel}?v={digest}"


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}



def _same_origin(origin: str, request) -> bool:
    """`origin` (an Origin or a Referer) is this request's own origin: a local hostname, and the same host and port
    the request was sent to (`Host`; a missing port is the scheme's default)."""
    from urllib.parse import urlsplit
    o = urlsplit(origin)
    if (o.hostname or "") not in _LOCAL_HOSTS or o.scheme not in ("http", "https"):
        return False
    try:
        oport = o.port or (443 if o.scheme == "https" else 80)
    except ValueError:
        return False
    host = urlsplit("//" + (request.headers.get("host") or ""))
    try:
        hport = host.port or (443 if o.scheme == "https" else 80)
    except ValueError:
        return False
    return (host.hostname or "") == o.hostname and hport == oport


@asynccontextmanager
async def _anchor_lifespan(app: FastAPI):
    """Sweep what a previous run acked and never landed; drop this run's timers on the way out.

    The window's trigger is a timer in THIS process: close the room inside the cadence and nothing
    remembers to fire it. The actions are on disk, so the next start owes them — and it owes them NOW,
    not whenever the operator next happens to file something. `owed_lanes` reads only the filesystem,
    so an ordinary start dials nothing; the sweep itself clones and anchors, which is why it runs on
    its own thread rather than holding up the first page.

    On the way out the timers go and their windows keep their actions and no `.committed` mark — so
    shutting down loses nothing that was acked, it only defers it to the next start."""
    svc = app.state.books

    closing = threading.Event()

    def sweep() -> None:
        try:
            left = None
            while left is None or left:                 # again only for a chain that could not be woken: no timer comes back for it
                got = svc.anchoring.sweep_all(only=left, stop=closing)
                left = {r["lane"] for r in got if r.get("asleep") and r.get("lane")}
                if left and closing.wait(SWEEP_AGAIN):
                    return
        except Exception:  # noqa: BLE001 — an unreachable archive must not stop the room opening
            logging.getLogger("readingroom").exception("start-up anchor sweep failed")

    threading.Thread(target=sweep, name="anchor-sweep", daemon=True).start()
    automation = getattr(app.state, "inbox_automation", None)
    if automation is not None:
        automation.start()
    try:
        yield
    finally:
        if automation is not None:
            automation.close()
        closing.set()
        svc.anchoring.close()
        _core = getattr(app.state, "core", None)
        if _core is not None:
            _core.close()


#: seconds between two tries to anchor what an archive is owed whose chain could not be woken
SWEEP_AGAIN = 5 * 60.0
_ARCHIVE_PATH_RE = re.compile(r"^/api/archives/([^/]+)/")


def _room_host(host: str) -> bool:
    """The DNS-rebinding guard's own test: is this Host header one of the room's local names?"""
    return (host or "").split(":")[0] in _LOCAL_HOSTS


#: THE WRITES AN INBOX PROCESSOR MAY MAKE (docs/agent-inbox-processors-design.md §5), and nothing else: a call that
#: names a processor (its token) may POST/PUT/PATCH/DELETE only to these routes under /api/archives/<archive>/ —
#: staging in a book (upload, unstage, graph edges, a record edit), its own processor fields, its run, tasks, marks
#: and routes, and a push (`approve`) while that processor's push is on. Every other write is the person's: filing a
#: request, a seat change, crossings, NFTs, settings, switching identity. A new route is refused until it is added here.
PROCESSOR_WRITES = re.compile(
    r"^/api/archives/[^/]+/(?:"
    r"books/[^/]+/(?:upload|unstage|graph/batch|edit|inbox-processor|approve)"
    r"|inbox-processor/(?:run|tasks/mark|tasks/route)"
    r"|machine-mail/(?:send|reply|done)"
    r")/?$")
_APPROVE = re.compile(r"^/api/archives/[^/]+/books/[^/]+/approve/?$")
_READS = ("GET", "HEAD", "OPTIONS")


def _processor_check(scope) -> "tuple[Optional[tuple], Optional[str]]":
    """`(refusal, processor)` for a call that names an inbox processor (`X-Room-Processor-Token`, with or without
    `X-Room-Processor`); `(None, None)` for one that names none (the person). The TOKEN names the processor: the
    header alone names nothing, so one processor cannot pass for another. Then: acting as ANOTHER identity needs
    that identity's `may_act_for`; a write must be on the allow-list (`PROCESSOR_WRITES`); a push needs that
    identity's processor push on. What this cannot do: a call that sends neither header is the person's, and nothing
    on localhost tells a dishonest agent that leaves them off from the person (design §5)."""
    hdrs = scope.get("headers") or ()
    procs = [v.decode("latin-1").strip() for k, v in hdrs if k == b"x-room-processor"]
    toks = [v.decode("latin-1").strip() for k, v in hdrs if k == b"x-room-processor-token"]
    if not procs and not toks:
        return None, None
    path = scope.get("path") or ""
    m = _ARCHIVE_PATH_RE.match(path)
    state = getattr(scope.get("app"), "state", None)
    join = getattr(state, "join", None)
    automation = getattr(state, "inbox_automation", None)
    if m is None or join is None or automation is None:
        return (409, "a call that names an inbox processor is made only on an /api/archives/<archive>/ route"), None
    archive = m.group(1)
    try:
        if len(toks) != 1 or not toks[0]:
            return (403, "X-Room-Processor names nothing by itself: send exactly one X-Room-Processor-Token, the "
                         "token in the processor's own prompt"), None
        proc = automation.processor_by_token(archive, toks[0])
        if proc is None:
            return (403, "X-Room-Processor-Token names no processor of this archive in this room"), None
        if procs and (len(procs) != 1 or procs[0] != proc):
            return (403, "X-Room-Processor is not the processor its token names"), None
        ident = join.active_identity(archive)
        if ident != proc and not automation.may_act(archive, proc, ident):
            return (403, f"{proc}'s processor may only read and route {ident}'s items: that wallet's may_act_for "
                         "does not name it"), None
        if (scope.get("method") or "GET").upper() not in _READS:
            if not PROCESSOR_WRITES.match(path):
                return (403, "this is the person's to do, never an inbox processor's: mark the task "
                             "needs_person"), None
            if _APPROVE.match(path) and not automation.processor(archive, ident)["push"]:
                return (403, f"push is off for {ident}'s processor: leave the batch staged and mark the task "
                             "needs_person"), None
    except Exception as e:  # noqa: BLE001 — a check that cannot be made is a refusal, never a pass
        return (409, f"the processor check could not be made ({type(e).__name__}): nothing was done"), None
    return None, proc


class _IdentityPin:
    """Pure ASGI, so the pin is set in the very context the route runs in (Starlette copies it into
    the threadpool a sync route runs on): each archive's active identity is read once per request and
    held, so a switch landing mid-request cannot split it across two identities."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        from .session import _PIN, request_pin
        with request_pin():
            values = [v.decode("latin-1").strip() for k, v in scope.get("headers") or ()
                      if k == b"x-room-identity"]
            host = next((v.decode("latin-1") for k, v in scope.get("headers") or () if k == b"host"), "")
            # THE HOST GUARD FIRST: on a Host that is not the room's own (a rebound name, a site or permalink
            # host), the header is left alone and never looked up, so the guard below answers the same 421
            # (or the same page) whichever identity it names — no existence oracle, no identity I/O
            if values and _room_host(host):
                # ACT AS ONE IDENTITY FOR THIS REQUEST, without moving the machine's active pointer: an agent
                # working through every identity's inbox (inbox_automation) sends the task's identity here.
                # Only an /api/archives/<archive>/ route has an archive to pin, and only ONE non-empty
                # identity this room holds for that archive is accepted — a blank header, two headers, or an
                # identity it does not hold is refused, never ignored and never read as the active identity.
                ident = values[0] if len(values) == 1 else ""
                m = _ARCHIVE_PATH_RE.match(scope.get("path") or "")
                join = getattr(getattr(scope.get("app"), "state", None), "join", None)
                ok = False
                if ident and m and join is not None:
                    try:
                        ok = ident in join.identities(m.group(1))
                    except Exception:  # noqa: BLE001 — a bad archive name is a refusal like any other
                        ok = False
                if not ok:
                    why = ("send exactly one non-empty X-Room-Identity header" if not ident else
                           f"X-Room-Identity {ident!r}: this room holds no such identity for the archive in "
                           "this path")
                    await JSONResponse(status_code=409, content={"error": why})(scope, receive, send)
                    return
                _PIN.get()[m.group(1)] = ident
            refused, proc = _processor_check(scope) if _room_host(host) else (None, None)
            if refused is not None:
                status, why = refused
                await JSONResponse(status_code=status, content={"error": why})(scope, receive, send)
                return
            # the routes read WHICH processor this call is from here (request.state.room_processor), never from a
            # header; set on every request, so a state dict shared across requests never carries one over
            scope["state"] = {**(scope.get("state") or {}), "room_processor": proc}
            await self.app(scope, receive, send)


class _Websockets:
    """Pure ASGI, the outermost layer: a WEBSOCKET is answered here and nowhere else (R4b, plan §7.1). The room
    itself has no websocket routes, so the only websocket it takes is one to an installed app that runs a program,
    on that app's own `wss://<name>.local`, from a page of that same origin; it goes to the app's program through
    `services.serve_websocket`. Any other websocket (the room's own hosts, an archive's name, a site host, plain
    ws://, another origin's page) is refused at the handshake. HTTP passes through untouched."""

    def __init__(self, app, room=None) -> None:
        self.app = app
        self.room = room

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "websocket":
            await self.app(scope, receive, send)
            return
        state = self.room.state if self.room is not None else None
        host = next((v.decode("latin-1") for k, v in scope.get("headers") or () if k == b"host"), "")
        name = host_name(host)
        reg = getattr(state, "hosts", None)
        row = None
        if name and reg is not None and scope.get("scheme") == "wss":
            if reg.stale():
                from starlette.concurrency import run_in_threadpool
                await run_in_threadpool(reg.refresh)
            row = reg.resolve(name)
        services = getattr(state, "services", None)
        if row is None or row.kind != "app" or services is None:
            await send({"type": "websocket.close", "code": 1008})       # before accept: the handshake gets a 403
            return
        await services.serve_websocket(scope, receive, send, row)


#: Libraries the room imports lazily from MANY threads (the start-up sweep, request handlers, signing). Imported
#: once on the main thread before any of those exist: two threads importing `substrateinterface` at the same moment
#: tripped Python's import-deadlock detector (`_DeadlockError … substrateinterface.utils`), which aborts one import
#: half way and leaves the package half-initialised — every later sign or verify then failed with
#: `NameError: name 'base' is not defined` until the room restarted (2026-12-03).
_CHAIN_LIBS = ("substrateinterface", "scalecodec")


def _import_chain_libs() -> list:
    """Import the chain libraries now; return the ones this install does not have (an optional extra)."""
    import importlib
    missing = []
    for name in _CHAIN_LIBS:
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    return missing


def room_loopback_url(host: str, port: int) -> str:
    """Where an app on this computer reaches the room: the host the room listens on when that is an IPv4 loopback
    name, else 127.0.0.1 (a room bound to every interface still answers there). A room bound to ::1 ALONE is not
    offered to apps: its Host guard refuses a bracketed IPv6 Host (tests/test_hosts.py), so the address would 421."""
    h = (host or "").strip()
    if h == "localhost" or h.startswith("127."):
        return f"http://{h}:{port}"
    return f"http://127.0.0.1:{port}"

def _this_agent(cfg: Config) -> Optional[dict]:
    """The agent environment this room serves ({slug, department, path, port}), or None for the person's room."""
    if not cfg.agent_env:
        return None
    import json as _json
    try:
        with open(os.path.join(os.path.expanduser(cfg.agent_env), "environment.json"), encoding="utf-8") as f:
            env = _json.load(f)
    except (OSError, ValueError):
        return {"slug": os.path.basename(os.path.normpath(cfg.agent_env)), "department": "?", "path": None,
                "port": cfg.port}
    return {k: env.get(k) for k in ("slug", "department", "path", "port", "address")}


def create_app(config: Optional[Config] = None) -> FastAPI:
    cfg = config or Config.from_env()
    _import_chain_libs()          # on THIS thread, before the sweep thread and the request threads exist
    # no /docs or /redoc: they load CDN scripts on the room's origin, which nothing here should frame or run
    app = FastAPI(title="Reading Room", version=__version__, lifespan=_anchor_lifespan,
                  docs_url=None, redoc_url=None)
    app.state.config = cfg

    # A CHAIN THAT MAY BE ASLEEP is woken before an act a person confirmed is let in (readingroom/chain_awake.py). Added first, so it
    # is the innermost layer: every guard below has already let the request through.
    from .chain_awake import (ACTS, ONE_BATCH, BatchChanged, ChainAsleep, WakeFirst, archives_of, asleep_response, batches_of,
                              fingerprint)

    def wake_first(path: str, query: bytes = b"", batch: str = "") -> object:
        archives = archives_of(path, getattr(app.state, "draft_pushes", None), getattr(app.state, "app_pushes", None))
        if not archives:
            return False
        books, joining = app.state.books, ACTS.match(path)
        batches = batches_of(path, getattr(app.state, "draft_pushes", None))

        def staged() -> str:
            return fingerprint([(books.join.workspace(a), b) for a, b in batches]) if batches else ""

        def same() -> None:
            if batches and batch and staged() != batch:
                raise BatchChanged()
        same()                                  # before the chain is woken for it, too
        # a step of joining names its identity, whose answer from the custodian has the relay's address
        who = (parse_qs(query.decode("latin-1")).get("identity") or [""])[0].strip() if joining and joining["joining"] else ""
        try:
            with books.join.acting(archives[0], who) if who else contextlib.nullcontext():
                books.awake.first(*archives)
        except ChainAsleep as e:
            e.batch = batch or staged()
            # Register also saves the keys, which need no chain: when it cannot wake now, they are saved and the rest is told
            if e.state.coming or not (joining and joining["step"] == "register"):
                raise
        except JoinError:
            return False                        # an identity this room does not hold: the route refuses it
        same()
        return same if ONE_BATCH.match(path) else True

    app.add_middleware(WakeFirst, wake=wake_first)

    @app.middleware("http")
    async def local_origin_only(request, call_next):
        """The join/staging routes mint identities and release packets — a hostile web page
        must not be able to drive them via a cross-site form POST (no CORS preflight guards
        a simple form). Writers require a local Origin/Sec-Fetch-Site; every request needs a
        local Host (the DNS-rebinding guard)."""
        # A SITE HOST (`s-<id>.localhost`, "Open as website") is answered HERE, before any room route:
        # it serves that site's files and nothing else — never the UI, never /api (see sites.py)
        site_label = site_host_label(request.headers.get("host") or "")
        if site_label is not None:
            return await serve_site(request, getattr(app.state, "sites", None))
        # A PERMALINK HOST (`<name>.local`, docs/archive-name-build-plan.md N3) reads records and nothing else
        perma = host_name(request.headers.get("host") or "")
        if perma is not None:
            # an INSTALLED APP's name (R2's registry) is answered by the app host, never by the room; a name the
            # registry does not know is a permalink host, read afresh by the resolver
            reg = getattr(app.state, "hosts", None)
            if reg is not None and perma:
                if reg.stale():
                    from starlette.concurrency import run_in_threadpool
                    await run_in_threadpool(reg.refresh)       # off the loop; one refresher, the rest move on
                row = reg.resolve(perma)
                if row is not None and row.kind == "app":
                    if request.url.scheme != "https":
                        # an app is served ONLY over https: over plain http anyone who can point `<name>.local` at
                        # this computer could be same-origin with the app; the certificate is what proves the name
                        return JSONResponse(status_code=421,
                                            content={"error": f"{row.host} is served over https only"})
                    serve_app = getattr(app.state, "serve_app", None)    # R3 installs it
                    if serve_app is None:
                        return JSONResponse(status_code=503,
                                            content={"error": f"{row.host} is the app {row.target!r}, "
                                                              "which is not being served"})
                    return await serve_app(request, row)
            # D2 AS AMENDED (2026-11-30): a permalink is minted as http://<name>.local:8377/…; when the room serves
            # https this computer trusts, the visit goes there instead
            to = https_redirect(request, perma, getattr(app.state, "https_port", None))
            if to is not None:
                from starlette.responses import RedirectResponse
                return RedirectResponse(to, status_code=307)
            svc = getattr(app.state, "metarium", None)
            if svc is None:
                return JSONResponse(status_code=421, content={"error": "unrecognised Host"})
            # AN ARCHIVE'S .local HOST (R3 review): the room's permalink pages run no script, so a script read, a frame,
            # a worker on this origin is something else, possibly an app that once held this name; refuse it, never
            # be framed, and clear what an app left here (plan §8.1)
            from .services import ARCHIVE_HOST_HEADERS, CLEAR, archive_host_refusal
            if request.headers.get("sec-fetch-site") not in (None, "none"):
                why = archive_host_refusal(request)
                if why:
                    return JSONResponse(status_code=403, content={"error": why}, headers=ARCHIVE_HOST_HEADERS)
            known = reg is not None and bool(perma) and (r := reg.resolve(perma)) is not None and r.kind == "chain"
            resp = await serve_permalink(request, perma, svc, app.state.render, f"http://127.0.0.1:{cfg.port}",
                                         known=known)
            resp = resp if resp is not None else await call_next(request)
            for k, v in ARCHIVE_HOST_HEADERS.items():
                resp.headers[k] = v
            had_app = getattr(app.state, "name_had_app", None)
            if perma and had_app is not None and request.headers.get("sec-fetch-dest") == "document" and had_app(perma):
                resp.headers["Clear-Site-Data"] = CLEAR
            return resp
        if not _room_host(request.headers.get("host") or ""):
            return JSONResponse(status_code=421, content={"error": "unrecognised Host"})
        if request.url.path.startswith(APP_BRIDGE_PREFIX) or request.url.path == APP_BRIDGE_PREFIX.rstrip("/"):
            if not is_app_bridge_path(request.url.path):
                # only the bridge's own routes pass the bypass; nothing else under the prefix exists
                return JSONResponse(status_code=404, content={"error": "not an app bridge route"})
            # THE APP BRIDGE (readingroom/app_bridge.py) answers a running app's bearer token and nothing else: a
            # request carrying any browser signal is refused here, and the Origin rules below (which a local
            # program could satisfy by forging a header) are not what protects it
            why = app_bridge_browser_refusal(request.headers)
            if why:
                return JSONResponse(status_code=403, content={"error": why})
            return await call_next(request)
        sfs_any = request.headers.get("sec-fetch-site")
        if (sfs_any in ("same-site", "cross-site") and request.headers.get("sec-fetch-mode") != "navigate"
                and request.url.path.startswith(("/api/", "/media/", "/site/", "/present/", "/play/"))):
            # another origin's page (a site opened from a book among them) may LINK to the room, never
            # pull its data or media into itself as a subresource
            return JSONResponse(status_code=403, content={"error": "cross-site subresource refused"})
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            sfs = request.headers.get("sec-fetch-site")
            # SEC-FETCH-SITE IS ASKED FIRST (a lesson from an earlier dashboard): a
            # browser sends `Origin: null` on a navigation POST, which has no hostname and used to fall
            # into the cross-origin arm before the header that vindicates it was read. `Sec-Fetch-*` is
            # a forbidden-name header page script cannot forge; an Origin says less. The Origin is the
            # fallback for a client that sends no Sec-Fetch-Site (curl, an older browser, an agent).
            if sfs is not None:
                if sfs not in ("same-origin", "none"):
                    return JSONResponse(status_code=403, content={"error": "cross-site request refused"})
            elif origin and not _same_origin(origin, request):
                # the WHOLE origin, port included: another local web server (http://127.0.0.1:3000) is
                # another origin, and must not write here
                return JSONResponse(status_code=403, content={"error": "cross-origin request refused"})
            elif not origin:
                # FAIL CLOSED: a writer with no same-origin signal at all is refused — the
                # guarded act is signing a chain commit with the user's key
                return JSONResponse(status_code=403,
                                    content={"error": "writers require a same-origin signal "
                                             "(Origin, Referer, or Sec-Fetch-Site)"})
            # AG2: in an AGENT'S room the three chain writes of a join (deposit, bind-principal, register) need the
            # person's confirmed click, given in the person's room (agent_registration.py): a one-time gate token
            if cfg.agent_env:
                from .agent_registration import GATE_HEADER, consume_gate, gate_holds, gated_step
                step = gated_step(request.method, request.url.path)
                # woken before the one-time token is spent, so the same request can be sent again; never without the token
                if step in ("bind", "register") and gate_holds(os.path.expanduser(cfg.agent_env), step, request.headers.get(GATE_HEADER)):
                    from starlette.concurrency import run_in_threadpool
                    try:
                        await run_in_threadpool(wake_first, request.url.path, request.url.query.encode())
                    except ChainAsleep as e:
                        return asleep_response(e)
                if step and not consume_gate(os.path.expanduser(cfg.agent_env), step, request.headers.get(GATE_HEADER)):
                    return JSONResponse(status_code=403, content={
                        "error": "a chain write by an agent needs the person's word, given in the person's room "
                                 "(Environments, this agent, Register); nothing was sent"})
            # A CONFIRMED TARGET (target.py): a write that names the card the person said yes to is refused
            # when it resolves to another chain, channel, book or identity — checked here, before any route
            if request.headers.get("x-mnem-target") is not None:
                refused = await target_refusal(request, getattr(app.state, "targets", None))
                if refused is not None:
                    return refused
        return await call_next(request)

    # ONE IDENTITY PER REQUEST (session.request_pin): added after the origin guard, so it is the OUTER
    # layer and the pin is open before anything below it resolves a workspace
    app.add_middleware(_IdentityPin)
    # WEBSOCKETS (R4b): added last, so it is the outermost layer and sees a websocket before anything else does
    app.add_middleware(_Websockets, room=app)

    env = Environment(loader=FileSystemLoader(os.path.join(_UI, "templates")),
                      autoescape=select_autoescape(["html"]))
    env.globals["static"] = static_url
    from .address_invites import known_here
    env.globals["can_invite_address"] = known_here      # the links stay hidden until this room can file the ask
    app.state.templates = env
    app.mount("/static", StaticFiles(directory=_STATIC), name="static")

    @app.middleware("http")
    async def _static_revalidate(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    # THE SAME SERVICE GRAPH THE CLI BUILDS (wiring.Core) — one constructor, so the two
    # surfaces cannot drift apart in what they hand a service or which env var they read.
    core = Core(cfg)
    app.state.core = core

    # AN AGENT'S ROOM (docs/agent-environments.md): its bin/env names the folder it serves; every page shows the banner.
    # Its permalinks name ITS port; the person's room keeps the standard 8377 (D2), whatever port it was started on.
    from . import permalink as _permalink
    this_agent = _this_agent(cfg)
    _permalink.set_port(cfg.port if this_agent else _permalink.PORT)
    # the person's room: this one, unless this is an agent's room (whose bin/env names the person's)
    home_room_url = cfg.home_room_url or f"http://127.0.0.1:{_permalink.PORT if this_agent else cfg.port}"
    app.state.this_agent = this_agent

    def render(name: str, **ctx) -> HTMLResponse:
        base = {"version": __version__, "chain_id": cfg.chain_id, "agent": this_agent, "home_room_url": home_room_url}
        return HTMLResponse(env.get_template(name).render(**base, **ctx),
                            headers={"Content-Security-Policy": "frame-ancestors 'none'",
                                     "X-Frame-Options": "DENY"})

    app.state.render = render

    join_svc = core.join
    identity_svc = core.identity
    # PUBLISHED so the wiring can be ASSERTED rather than described. A test that checks only that
    # `app.state.core` is a Core passes while the server builds its own services beside it — which is
    # the two-wirings condition that produced the phantom-env-var bug in the first place.
    app.state.join = join_svc
    app.state.identity = identity_svc

    @app.get("/healthz")
    def healthz() -> dict:
        # which build answers: the updater's health check and `mnem doctor` read the version and line here
        env = getattr(app.state, "room_env", None)
        # `room` is this room's own random id (not a secret): a prompt written for one room checks it before acting
        return {"ok": True, "version": __version__, "line": BUILD["line"], "commit": BUILD["commit"],
                **({"room": env.room_id} if env else {})}

    chain_kept: dict = {}           # what the bar last read, per archive and identity (readingroom/kept_reading.py)

    @app.get("/api/chain")
    def chain_status(archive: Optional[str] = None, kept: int = 0, now: int = 0, quiet: int = 0) -> JSONResponse:
        """The status-bar panel: the latest block read off the archive's own node, plus the bound
        operator's identity (address + free balance). Both degrade to {available: false, error: why}
        independently. No outside explorer is asked anything.

        `kept=1` (a page that opens) answers what was last read while that stands, and asks nothing; `now=1` (a person's
        press, or an act that just landed) never answers from the short caches. Whether a chain sleeps changes by itself, so
        that is looked at again after five minutes (it wakes nothing), except for the front page (`quiet=1`), which asks
        little and shows how old it is. `read_at` says when it was read."""
        key = identity_svc._cache_key(archive)                                   # noqa: SLF001 - the same key as its own caches
        said = chain_kept.get(key)
        if kept and said and said["rpc_head"].get("phase") != "waking" and stands(
                said["read_at"], book_svc.awake.acted_at.get(archive or said["identity"].get("archive"), 0), time.time(),
                DAY if said["read"] and (said["rpc_head"].get("via") != "relay" or (quiet and said["rpc_head"].get("phase"))) else 300):
            return JSONResponse(said)
        if now:
            identity_svc.forget(archive)
        read_at = time.time()
        head = identity_svc.rpc_head(archive)
        if head.get("via") == "relay" and head.get("chain"):
            # reached through the relay: whether its chain sleeps, looked at without waking it
            state = book_svc.awake.look(head["chain"])
            head = {**head, "asleep": not state.awake, "phase": state.phase, "words": state.words}
        out = {"chain_id": cfg.chain_id, "read_at": read_at,
                             # `?archive=` scopes the identity + node reading to ONE joined archive
                             # (the commit sheet's, the browse spine's); unscoped = the bound archive
                             "identity": identity_svc.identity(archive),
                             "rpc_head": head}
        # one that failed is not shown for a day
        out["read"] = not out["identity"].get("error") and all(x.get("available") or x.get("via") == "relay" for x in (head, out["identity"].get("balance") or head))
        chain_kept[key] = out
        return JSONResponse(out)

    # the front page is `/` (front_api.py). The one before it stays here for one release, then goes
    @app.get("/old", response_class=HTMLResponse)
    def home() -> HTMLResponse:
        return render("home.html")

    from .books import BookService
    from .browse import BrowseService
    from .browse_api import mount_browse
    from .home_api import mount_home
    from .join_api import mount_join
    from .staging import StagingService
    from .staging_api import mount_staging
    book_svc = core.books
    from .graph import GraphService
    from .graph_api import mount_graph
    # reachable for the start-up sweep (and for a test that has to play "the room was closed"):
    # the lane's un-anchored windows are the one piece of room state that outlives the process
    app.state.books = book_svc
    browse_svc = BrowseService(book_svc)
    staging_svc = StagingService(book_svc)
    from .key_switch import KeySwitch
    from .key_switch_api import mount_key_switch
    app.state.key_switch = KeySwitch(browse_svc)
    mount_key_switch(app, app.state.key_switch, staging_svc.stage_lock)
    from .code import CodeService
    from .code_api import mount_code
    code_svc = CodeService(book_svc, browse_svc)
    mount_join(app, join_svc, collect=browse_svc.collect_keys, forget=book_svc.forget_identity,
               published=lambda archive: browse_svc.published_principal(archive))
    from .own_api import mount_own
    mount_own(app, join_svc)
    from .identities_api import mount_identities
    mount_identities(app, join_svc, book_svc)
    from .pq_status_api import mount_pq_status
    mount_pq_status(app, join_svc, book_svc, browse_svc)
    # YOUR ARCHIVE'S SERVICES (A6): an archive that runs on this machine, through the arann CLI the room is set up with
    from .arann import ArannService
    from .arann_api import mount_arann
    app.state.arann = ArannService(join_svc, cli=cfg.arann_cli, home=cfg.arann_home)
    mount_arann(app, app.state.arann)
    # SIGNING IN THE BROWSER EXTENSION (readingroom/signing.py, E2): one queue per room; a page takes the jobs
    from .signing import QUEUE, mount_signing
    app.state.signing = QUEUE
    mount_signing(app, app.state.signing)
    # the home page's namespace grouping reads the namespace tree, made below (app.state.namespaces)
    # "TRY MNEMBYTE" (readingroom/mnembyte_offer.py, hosting design §1a): the home's offer rides on the holdings it
    # already reads; the drafts page's "where should this go?" asks /api/mnembyte-offer. Opens a page, never signs.
    from . import mnembyte_offer
    from .mnembyte_offer_api import mount_mnembyte_offer
    # the person's answer: this archive's seats from the holdings, the others' in parallel within 2 s, kept 5 min
    person_writes_anywhere = mnembyte_offer.PersonWrites(lambda: getattr(app.state, "namespaces", None), join_svc)
    app.state.mnembyte_person = person_writes_anywhere
    mount_home(app, book_svc, namespaces=lambda: getattr(app.state, "namespaces", None),
               room=lambda: getattr(app.state, "room", None),
               offer=lambda archive, h: mnembyte_offer.view(
                   cfg.resolved_data_dir, cfg.mnembyte_url,
                   lambda: person_writes_anywhere(archive, h),
                   where="home"))
    mount_mnembyte_offer(app, cfg.resolved_data_dir, cfg.mnembyte_url)
    # CONNECT TO MNEMBYTE (docs/connect-protocol.md): a key of this room's own, let into the person's home by its code
    from .mnembyte_connect import MnembyteConnect
    from .mnembyte_connect_api import mount_mnembyte_connect
    from .mnembyte_home import Opener, connect_chain
    app.state.mnembyte_connect = MnembyteConnect(join_svc, cfg.resolved_data_dir, cfg.mnembyte_url,
                                                 opener=Opener(join_svc, chain=(cfg.extra or {}).get("home_chain") or connect_chain))
    mount_mnembyte_connect(app, app.state.mnembyte_connect)
    # THE BALANCE WATCH (readingroom/topup.py): reads only; the person's yes files the top_up through the route above
    from .topup import TopUpService
    from .topup_api import mount_topup

    def _relay_balance(archive: str, address: str):
        """The balance through the relay, for an archive whose node is private (the spine cannot read it): the
        request book's worktree gives the archive's own RelayMnembook (its URL and bearer, never another)."""
        from .nft_mint_api import RelayNftStorage, _on_relay
        rb = book_svc.request_book(archive)
        if not rb:
            return None
        kl, _signer = book_svc.worktree(archive, rb["book"])
        mb = kl.origin_stack.mnembook
        return RelayNftStorage(mb).free_balance(address) if _on_relay(mb) else int(mb.free_balance(address))

    app.state.topup = TopUpService(book_svc, identity_svc, relay_balance=_relay_balance)
    mount_topup(app, app.state.topup)
    # KEYS ON REQUEST (readingroom/keyrequests.py): a seated address with no key asks the custodian for it, on the
    # person's yes; the answer is read back and the delivered key collected
    from .keyrequests import KeyRequestService
    from .keyrequests_api import mount_keyrequests
    app.state.keyrequests = KeyRequestService(book_svc, collect=browse_svc.collect_keys,
                                              reader=book_svc.namespace_reader)
    mount_keyrequests(app, app.state.keyrequests)
    # NAMESPACES (docs/namespaces-ui-plan.md, U1 → U4 / NS4): the overview, one level at a time — the chain's
    # parent pointers place each held book; the records the room was given name the namespace channels
    from .namespaces import NamespaceService
    from .namespaces_api import mount_namespaces
    # keyed by (archive, ACTIVE IDENTITY): a switch must never show the last identity's tree
    # ARCHIVED BOOKS AND NAMESPACES (organization plan O11, O17; readingroom/lifecycle.py): the archive state, read
    # from the namespace books this identity holds, so the default listings leave archived ones out
    from .lifecycle import LifecycleStates
    from .seats import SeatService
    app.state.lifecycle = LifecycleStates(book_svc.namespace_book_states, identity=book_svc.join.active_identity)
    ns_svc = NamespaceService(book_svc.holdings, book_svc.namespace_reader, identity=book_svc.join.active_identity,
                              states=app.state.lifecycle, address=book_svc.join.address,
                              grants=book_svc.join.invite_grants,
                              grants_pending=book_svc.join.invite_grants_pending)
    app.state.namespaces = ns_svc
    # SEATS (O17): "seat me / seat someone / leave", staged and shown; signed with the person's own key (the same
    # chain signer as the principal-channel bind and the NFT transfers) only on their Confirm of that exact plan
    # WHAT AN ADDRESS IS (readingroom/address_kinds.py): asked of the custodian through the intake's signed
    # address-kind lane (archivist #1299), in the background; a page never waits — it shows "checking", then the kind.
    # Anything the custodian does not answer is "cannot tell", never "not an agent" (Q2, O18).
    from .address_kinds import IntakeAddressKinds
    app.state.address_kinds = IntakeAddressKinds(book_svc.join)
    app.state.seats = SeatService(ns_svc, book_svc.join, door=book_svc.chain_door,
                                  address_kinds=app.state.address_kinds)
    # THE NAMESPACE DESIGNER (readingroom/namespace_design.py): drafts here, one request on the person's yes. Mounted first:
    # /n/{archive}/{path} would swallow /n/<archive>/design
    from .namespace_design import NamespaceDesignService
    from .namespace_design_api import mount_namespace_design
    app.state.designs = NamespaceDesignService(ns_svc, book_svc, reader=book_svc.namespace_reader,
                                               address_kinds=app.state.address_kinds, custodian=book_svc.custodian_address)
    mount_namespace_design(app, app.state.designs, lambda: app.state.design_replies)
    mount_namespaces(app, ns_svc, seats=app.state.seats)
    # PEOPLE BY DEPARTMENT (readingroom/departments.py): each department's people and machines from the chain's seats
    # and the directory databook (when this identity holds its key). Read only.
    from .departments import DepartmentService, directory_from_books
    from .departments_api import mount_departments
    app.state.departments = DepartmentService(
        ns_svc, lambda archive: directory_from_books(ns_svc, browse_svc, archive), book_svc.namespace_reader,
        address_kinds=app.state.address_kinds)
    mount_departments(app, app.state.departments)
    # THIS MACHINE'S TOKEN BUDGETS (readingroom/budgets.py, MC5): typed, shown back as exact text, approved; kept per archive
    from .budgets import BudgetStore
    from .budgets_api import mount_budgets
    app.state.budgets = BudgetStore(os.path.join(cfg.resolved_data_dir, "machine-budgets"))
    mount_budgets(app, app.state.budgets, address=lambda archive: book_svc.join.address(archive))
    # THE ACTING PERSON'S TREE (readingroom/people_tree.py, PT5): their machines and agents; names only from the lane
    from .people_tree import PeopleTreeService
    from .people_tree_api import mount_people_tree
    app.state.people_tree = PeopleTreeService(
        lambda archive: directory_from_books(ns_svc, browse_svc, archive), lambda archive: book_svc.join.address(archive),
        app.state.address_kinds)
    mount_people_tree(app, app.state.people_tree)
    # THIS MACHINE'S ID (readingroom/machine_id.py): made once in the room's data dir (never the vault); its per-chain
    # fingerprint rides the join deposit, and the check warns when the directory lists the acting address elsewhere.
    # THE DIRECTORY PROFILE (readingroom/directory_profile.py): the person's own `update_whoami`, staged, shown, and
    # pushed + filed only on their yes.
    from .directory_profile import DirectoryProfileService, actant_pointer
    from .directory_profile_api import mount_directory_profile
    from .machine_id import MachineId, MachineService
    app.state.machine = MachineService(MachineId(cfg.resolved_data_dir), join_svc,
                                       lambda archive: directory_from_books(ns_svc, browse_svc, archive))
    try:
        app.state.machine.machine.load()          # made on the first start; the same on every start after
    except Exception:  # noqa: BLE001 — a damaged file is reported by the machine route, never a failed start
        pass
    app.state.directory_profile = DirectoryProfileService(
        book_svc, staging_svc, pointer=actant_pointer(book_svc, ns_svc, browse_svc),
        genesis=app.state.machine.genesis)
    mount_directory_profile(app, app.state.directory_profile, machine=app.state.machine)
    # MINTING THIS MACHINE'S IDENTITY AND REGISTERING IT (O16, B2): the key goes to the operator vault on the person's
    # click; the bundle is staged and shown, and pushed + filed (signed by the root) only on their yes
    from .machine_register import MachineRegisterService
    from .machine_register_api import mount_machine_register
    app.state.machine_register = MachineRegisterService(
        join_svc, book_svc, staging_svc, app.state.machine, lambda archive: directory_from_books(ns_svc, browse_svc, archive))
    mount_machine_register(app, app.state.machine_register)
    # AN EXISTING BOOK BECOMES A KILAI REPO (plan, then run on the person's yes; readingroom/repo_init.py)
    from .repo_init import RepoInitService
    from .repo_init_api import mount_repo_init
    app.state.repo_init = RepoInitService(book_svc, staging_svc)
    mount_repo_init(app, app.state.repo_init)
    from .updates_api import mount_updates
    mount_updates(app, cfg.resolved_data_dir)
    # AGENT ENVIRONMENTS (readingroom/environments.py): the Environments menu, /agents/new, and starting an agent's room.
    # Name candidates are minted in memory; only the picked seed is ever written, into the agent's own vault.
    from .environments import CandidateStore, Environments
    from .environments_api import mount_environments
    app.state.environments = Environments(
        cfg.agents_dir or os.path.join(cfg.resolved_data_dir, "agents"),
        scheduled_tasks_dir=cfg.scheduled_tasks_dir or os.path.join(cfg.resolved_data_dir, "scheduled-tasks"),
        home_url=home_room_url)
    app.state.agent_candidates = CandidateStore()
    mount_environments(app, app.state.environments, app.state.agent_candidates, deployments=lambda: join_svc.deployments(),
                       this_agent=this_agent, home_url=home_room_url)
    # THE ENVIRONMENT CHECK AND REMINDER (readingroom/environment_check.py): stat-only, information only, never blocks
    from .environment_check_api import mount_environment_check
    mount_environment_check(app, roots=lambda: [r for r in (cfg.archives_dir, app.state.environments.root) if r],
                            scheduled_tasks_dir=app.state.environments.scheduled_tasks_dir,
                            joined=lambda: join_svc.has_joined())
    # the browse page asks the code service ONE question — is this book a repository — so the page
    # it renders already carries the right default view
    mount_browse(app, browse_svc, code=code_svc)
    mount_code(app, code_svc)
    mount_staging(app, staging_svc)
    graph_svc = GraphService(book_svc, browse_svc, staging_svc)
    mount_graph(app, graph_svc)
    from .feed import FeedService
    from .feed_api import mount_feed
    app.state.feed = FeedService(book_svc)
    mount_feed(app, app.state.feed)
    from .card import CardService
    from .card_api import mount_card
    mount_card(app, CardService(book_svc, browse_svc, staging_svc))
    from .lists import ListService
    from .lists_api import mount_lists
    app.state.lists = ListService(book_svc, browse_svc, staging_svc)
    mount_lists(app, app.state.lists)
    from .timelines import TimelineService
    from .timelines_api import mount_timelines
    mount_timelines(app, TimelineService(app.state.lists))
    from .media_lists import MediaListService
    from .media_lists_api import mount_media_lists
    mount_media_lists(app, MediaListService(staging_svc, browse_svc))
    # STORE PRICES (§11h): one price per store per creator, staged; pushed on the review sheet
    from .store_prices import StorePriceService
    from .store_prices_api import mount_store_prices
    mount_store_prices(app, StorePriceService(book_svc, staging_svc, browse_svc))
    from .market import MarketService
    from .market_api import mount_market
    mount_market(app, MarketService(staging_svc, browse_svc))
    from .qrcard import QrCardService
    from .qrcard_api import mount_qrcards
    app.state.qrcards = QrCardService(book_svc, browse_svc, staging_svc)
    mount_qrcards(app, app.state.qrcards)
    from .bookmark import BookmarkTypes
    from .bookmark_api import mount_bookmark
    mount_bookmark(app, BookmarkTypes(staging_svc))
    from .web_archive import TYPE_NAMES as ARCHIVED_ARTICLE_TYPES
    from .web_archive_api import mount_web_archive
    mount_web_archive(app, BookmarkTypes(staging_svc, ARCHIVED_ARTICLE_TYPES))
    from .conversation import ConversationService
    from .conversation_api import mount_conversation
    conversation_svc = ConversationService(book_svc, staging_svc, browse_svc)
    mount_conversation(app, conversation_svc)
    from .nft_mint_api import MintService, mount_nft_mint
    mint_svc = MintService(book_svc, browse_svc, staging_svc)
    mount_nft_mint(app, mint_svc)
    from .metarium import MetariumService
    from .metarium_api import mount_metarium
    metarium_svc = MetariumService(book_svc, browse_svc)
    app.state.metarium = metarium_svc
    mount_metarium(app, metarium_svc)
    # MY NFTS (R7): what the identity owns, holds and sent away, read only; TRANSFER (R8) on the person's click
    from .nft_transfer import TransferService
    from .nft_wallet import WalletService
    from .nft_wallet_api import mount_nft_wallet
    app.state.nft_wallet = WalletService(mint_svc, browse_svc, metarium_svc)
    app.state.nft_transfer = TransferService(mint_svc, app.state.nft_wallet)
    mount_nft_wallet(app, app.state.nft_wallet, app.state.nft_transfer)
    # THE NAME REGISTRY (R2): every <name>.local, chains derived from the archives held, apps stored
    from .hosts import HostRegistry, mount_hosts
    from .metarium_api import _held
    app.state.hosts = HostRegistry(cfg.resolved_data_dir, lambda: _held(metarium_svc).keys())
    mount_hosts(app, app.state.hosts)
    from .drafts import DraftService, Jobs
    from .drafts_api import mount_drafts
    drafts_svc = DraftService(cfg.resolved_data_dir, books=book_svc, browse=browse_svc, metarium=metarium_svc)
    app.state.draft_jobs = Jobs()
    mount_drafts(app, drafts_svc, app.state.draft_jobs)
    from .draft_push import DraftPushService
    from .drafts_api import mount_draft_push
    app.state.draft_pushes = DraftPushService(drafts_svc, books=book_svc, browse=browse_svc, staging=staging_svc,
                                              metarium=metarium_svc,
                                              exporter=(cfg.extra or {}).get("photos_exporter"),
                                              conversation=conversation_svc)
    mount_draft_push(app, app.state.draft_pushes)
    from .residents import ResidentsService
    from .residents_api import mount_residents
    mount_residents(app, ResidentsService(book_svc, browse_svc, staging_svc))
    from .drive_links import DriveLinksService
    from .drive_links_api import mount_drive_links
    mount_drive_links(app, DriveLinksService(book_svc))
    from .mailbox import MailboxService
    from .history import HistoryService
    from .history_api import mount_history
    history_svc = HistoryService(book_svc, browse_svc)
    app.state.market.history = history_svc          # authorship for the market's ownership rule
    mount_history(app, history_svc)
    mint_svc.history = history_svc        # the mint sheet's authorship warning: who filed the record
    # SHARE LINKS (§11c): a magic URL for a media list or item, and "Save to my mnembyte" as its license allows
    from .share_links import ShareLinkService, install_log_redaction
    install_log_redaction()
    from .share_links_api import mount_share_links
    mount_share_links(app, ShareLinkService(staging_svc, app.state.media_lists, browse_svc, metarium_svc,
                                            history_svc, book_svc))
    # THE MAKING RECORD (docs/making-record.md): what a project used, written down as it is used
    from .making import MakingService
    from .making_api import mount_making
    mount_making(app, MakingService(cfg.resolved_data_dir, app.state.share_links, drafts_svc._off_limits))
    # KEEP THIS (docs/keep-this.md): versions of a project in the private library of the person's mnembyte home
    from .keep import KeepService
    from .keep_api import mount_keep

    def _library_balance(archive: str, book: str) -> tuple:
        """What the key that signs there has. A home has no request book, so its library's own way to the chain is asked."""
        _address, have, why = app.state.topup._balance(archive)
        if have is None and _address:
            from .nft_mint_api import RelayNftStorage, _on_relay
            try:
                kl, _signer = book_svc.worktree(archive, book)
                mb = kl.origin_stack.mnembook
                have = RelayNftStorage(mb).free_balance(_address) if _on_relay(mb) else int(mb.free_balance(_address))
            except Exception as e:  # noqa: BLE001 — unread is said, never 0
                why = f"it could not be read ({type(e).__name__})"
        return have, why
    mount_keep(app, KeepService(cfg.resolved_data_dir, app.state.making, balance=(cfg.extra or {}).get("keep_balance") or _library_balance,
                                refused=(cfg.extra or {}).get("keep_refused")))
    # FEEDS AND STORES FOR VISITORS (§11h): GET-only pages over T6 listings and T9 prices; the publish choice stages
    from .feeds import PublishChoiceService, VisitorService
    from .feeds_api import mount_feeds
    mount_feeds(app, VisitorService(book_svc, app.state.market, app.state.share_links, staging_svc),
                PublishChoiceService(staging_svc, browse_svc, app.state.market))
    from .profile import ProfileService
    from .profile_api import mount_profile
    mount_profile(app, ProfileService(book_svc, browse_svc, staging_svc))
    from .digest import DigestService
    from .digest_api import mount_digest
    mount_digest(app, DigestService(browse_svc))
    from .crossings import CrossingService
    from .crossings_api import mount_crossings
    mount_crossings(app, CrossingService(book_svc, staging_svc))
    from .mailbox_api import mount_mailbox
    mailbox_svc = MailboxService(book_svc, browse_svc, on_namespace_reply=ns_svc.forget)
    ns_svc.attach_services(mailbox_svc.delivered_services)    # design §6 PR 3: services under their code book
    mount_mailbox(app, mailbox_svc, collect=browse_svc.collect_keys)
    # THE NEW FRONT PAGE (docs/plans/2026/12/29/front-page/plan-v1.md), at `/`
    from .front import FrontService
    from .front_api import mount_front
    app.state.front = FrontService(book_svc, browse_svc, ns_svc, room=lambda: getattr(app.state, "room", None))
    book_svc.asker = app.state.front.asker
    mount_front(app, app.state.front)
    # OVER THE CHAINS: what changed since the person last looked, by namespace; the feed's commits on the front page's map
    from .overchains import OverChains
    from .overchains_api import mount_overchains
    app.state.overchains = OverChains(app.state.feed, app.state.front.view, book_svc._index_client)
    mount_overchains(app, app.state.overchains)
    from .namespace_design_reply import DesignReplies
    app.state.design_replies = DesignReplies(app.state.designs, mailbox_svc)
    # ME AND MY MACHINES (actants design §7, §13, Q12; row D): the self-invite, its cancel, the confirmation card,
    # and obeying the custodian's cleanup command. Both read the chain through the archive's own door.
    from .actants import ActantService
    from .actants_api import mount_actants
    from .cleanup import CleanupService
    def _chain(archive: str):
        return book_svc.namespace_reader(archive)        # looked up per call: one door, read when asked
    # WHICH MACHINES WAIT TO BE ADMITTED (readingroom/machine_requests.py): asked of the custodian through the intake's
    # signed machine-requests lane, in the background; the answer is checked against the custodian address read from
    # the chain-side whoami (never the intake) before any row is shown
    from .machine_requests import IntakeMachineRequests

    app.state.machine_requests = IntakeMachineRequests(join_svc, book_svc.custodian_address)
    app.state.actants = ActantService(join_svc, book_svc, chain=_chain, snapshot=ns_svc.snapshot, mailbox=mailbox_svc,
                                      machine_requests=app.state.machine_requests)
    app.state.cleanup = CleanupService(book_svc, browse_svc, staging_svc, mailbox_svc, chain=_chain)
    mount_actants(app, app.state.actants, app.state.cleanup)
    from .address_invites import AddressInvites, mount_address_invites
    mount_address_invites(app, AddressInvites(app.state.actants))         # /invite/<a>: ask for an invite for an address
    # AUTOMATED INBOX PROCESSING: the room applies every identity's mail on its own timer when the person
    # turns it on; the agent part (tasks + the prompt) is served beside it
    from .inbox_automation import InboxAutomation
    from .inbox_automation_api import mount_inbox_automation
    from . import room_env
    app.state.room_env = room_env.from_process(cfg.resolved_data_dir, cfg.port, room_loopback_url(cfg.host, cfg.port))
    # MACHINE MAIL (readingroom/machine_mail.py): this machine's own mailbox; what arrives is a task of the processor
    from .machine_mail import MachineMail
    from .machine_mail_api import mount_machine_mail
    from .mail_book import MailBook
    app.state.mail_book = MailBook(join_svc, book_svc, mailbox_svc)

    def _seated_on(archive: str, book: str) -> list:
        reader, why = book_svc.namespace_reader(archive)
        if reader is None:
            raise JoinError(why)                 # the relay door serves no seats: the book's name cards still stand
        try:
            ch = int(book_svc.coords(archive, book)["channel"])
            return [str(a) for a in reader.channel_actants(ch)]
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                close()
    app.state.machine_mail = MachineMail(join_svc, mailbox_svc, staging_svc, browse_svc, history_svc, graph_svc,
                                         nickname=app.state.actants.nickname, address_kinds=app.state.address_kinds,
                                         seated=_seated_on, mail_book=app.state.mail_book.ready)
    app.state.inbox_automation = InboxAutomation(mailbox_svc, cfg.resolved_data_dir,
                                                 room_loopback_url(cfg.host, cfg.port),
                                                 collect=browse_svc.collect_keys, staging=staging_svc,
                                                 env=app.state.room_env, machine_mail=app.state.machine_mail)
    mount_inbox_automation(app, app.state.inbox_automation)
    mount_machine_mail(app, app.state.machine_mail, app.state.inbox_automation, app.state.mail_book)
    # FR9: what an AI has filed under research/, with its date shard (read-only page over the existing GET routes)
    from .research_filed_api import mount_research_filed
    mount_research_filed(app)
    # FR1: the copy-only research starter (a prompt for the person to paste; launches nothing, writes nothing)
    from .starters_api import mount_starters
    mount_starters(app, lambda: getattr(app.state, "room_env", None), lambda: join_svc.deployments())
    # THE AGENT WIZARD (readingroom/wizards.py): conversations whose prompts the person accepts; the room calls no model
    from . import first_steps
    from .wizards import WizardService, real_archive_name
    from .wizards_api import mount_wizards
    app.state.wizards = WizardService(os.path.join(cfg.resolved_data_dir, "wizards"), join_svc.active_identity,
                                      real_name=lambda archive: real_archive_name(join_svc, archive),
                                      seen=lambda archive: first_steps.seen(book_svc, archive))
    mount_wizards(app, app.state.wizards)
    ns_svc.attach_writes(lambda archive, *seat: first_steps.note_seat(join_svc, archive, *seat))
    first_steps.mount_first_steps(app, book_svc, app.state.wizards, lambda: app.state.metarium.chains(), mail=first_steps.Mail(
        first_steps.mail_reader(join_svc, mailbox_svc, browse_svc.collect_keys, ns_svc), join_svc.active_identity))
    # THE ROOM PAGE (lists plan, L2): the principal book as lists; derived lists reuse home's reads
    from .room import RoomService
    from .room_api import mount_room
    app.state.room = RoomService(book_svc, browse_svc, staging_svc, app.state.lists, mailbox_svc.inbox,
                                   namespaces=lambda: getattr(app.state, "namespaces", None))
    mount_room(app, app.state.room)
    from .sites import SiteRegistry, SiteService
    from .sites_api import mount_sites
    sites_svc = SiteService(book_svc, browse_svc, staging_svc, code_svc,
                            SiteRegistry(os.path.join(cfg.resolved_data_dir, "sites.json")))
    mount_sites(app, sites_svc)
    # PRESENTATIONS: a deck folder played by the room's player, framed from the deck's own (stricter) site host
    from .presentations import PresentationService
    from .presentations_api import mount_presentations
    from .presentations import TYPE_NAMES as DECK_TYPES
    mount_presentations(app, PresentationService(sites_svc), BookmarkTypes(staging_svc, DECK_TYPES))
    # AI-SESSION REELS: an ai_session record played from its version folder's own (deck-policy) site host
    from .reels import ReelService
    from .reels_api import mount_reels
    mount_reels(app, ReelService(sites_svc))
    # INSTALLED SERVICES (R3): an app from a book on its own https://<name>.local; its host is served ONLY here
    from .services import ServiceService, mount_services
    services_svc = ServiceService(cfg.resolved_data_dir, sites_svc, app.state.hosts,
                                  genesis_of=lambda archive: (_held(metarium_svc).get(archive) or {}).get("genesis"))
    app.state.serve_app = services_svc.serve
    app.state.name_had_app = services_svc.name_had_app
    app.state.services = services_svc
    mount_services(app, services_svc)
    # THE APP BRIDGE: a command app that asked for books (and the person consented) reads them with a per-run token
    from .app_bridge import AppBridge, mount_app_bridge, mount_app_bridge_writes, mount_push_pages
    from .app_pushes import Owned, PushService, PushStore
    services_svc.apphost.room_url = room_loopback_url(cfg.host, cfg.port)
    push_svc = PushService(PushStore(cfg.resolved_data_dir), Owned(cfg.resolved_data_dir), staging_svc, book_svc)
    app.state.app_pushes = push_svc
    bridge = AppBridge(services_svc.apphost, book_svc, browse_svc, staging=staging_svc, pushes=push_svc)

    def _still_allowed(aid: str, archive: str, book: str):
        """None when the app is still installed and its installed version still gives `book` stage, else why."""
        rec = services_svc._record(aid)
        if rec is None:
            return "the app that asked has been uninstalled"
        manifest = ((rec.get("versions") or {}).get(rec.get("version")) or {}).get("manifest") or {}
        if not (manifest.get("room") or {}).get("books"):
            return "the app's installed version asks for no books"
        if bridge.scope(manifest, archive, book) != "stage":
            return "the app's installed version may no longer stage in this book"
        return None
    push_svc.still_allowed = _still_allowed
    staging_svc.app_owned_check = push_svc.app_staged_paths
    mount_app_bridge(app, bridge)
    mount_app_bridge_writes(app, bridge)
    app.state.app_bridge_browse = browse_svc
    app.state.app_bridge_staging = staging_svc
    mount_push_pages(app, push_svc)
    # THE TARGET CARD: where work is about to land, shown before it lands (docs/target-card-plan.md)
    from .target import TargetService
    from .target_api import mount_targets
    mount_targets(app, TargetService(book_svc, namespaces=ns_svc))
    # SET UP MY MNEMBYTE HOME (docs/mnembyte-setup.md): the same wizard, over what is really so in the person's home
    if this_agent is None:
        from .mnembyte_setup import MnembyteSetup
        from .mnembyte_setup_api import mount_mnembyte_setup
        app.state.mnembyte_setup = MnembyteSetup(app.state.mnembyte_connect, book_svc, staging_svc, app.state.market,
                                                 app.state.media_lists, app.state.targets, cfg.resolved_data_dir,
                                                 making=lambda: getattr(app.state, "making", None))
        mount_mnembyte_setup(app, app.state.mnembyte_setup)

    return app


_HTTPS_BASE: dict = {}


def https_base_for(name: str, tls_port: int, *, now: Optional[float] = None) -> str:
    """`https://<name>.local` when the installer's 443 forward goes to this room's https port, else
    `https://<name>.local:<tls_port>` (desktop.https_base). The forward is looked up at most every 30 s."""
    import time as _t
    from .desktop import forwarded_port, is_listening
    t = _t.monotonic() if now is None else now
    hit = _HTTPS_BASE.get(tls_port)
    if not hit or t - hit[0] > 30:
        hit = (t, forwarded_port() == tls_port and is_listening(443))
        _HTTPS_BASE[tls_port] = hit
    return f"https://{name}.local" if hit[1] else f"https://{name}.local:{tls_port}"


def https_redirect(request, name: str, https_port: Optional[int]) -> Optional[str]:
    """Where an http visit to a permalink host goes when this room serves trusted https: the same path and query
    on https. None when it stays (no trusted https, already https, not a read, or not an archive's name)."""
    if not https_port or not name or request.url.scheme != "http" or request.method not in ("GET", "HEAD"):
        return None
    q = request.url.query
    return https_base_for(name, https_port) + request.url.path + (f"?{q}" if q else "")


def https_config(app, host: str, port: int, context):
    """A uvicorn Config that serves `app` over TLS with a ready `ssl.SSLContext` (the local authority's SNI
    context, readingroom/localca.py) rather than one certificate file. uvicorn builds its context from files in
    `load()`; this sets the given one after, which every uvicorn the room supports honours (`Server` hands
    `config.ssl` to `create_server`)."""
    import uvicorn

    class _ContextConfig(uvicorn.Config):
        def load(self):
            super().load()
            self.ssl = context

    out = _ContextConfig(app, host=host, port=port, proxy_headers=False)
    from .share_links import install_log_redaction
    install_log_redaction()            # after uvicorn configures its loggers: a share link's secret is never logged
    return out


def room_config(app, host: str, port: int, **kw):
    """A uvicorn Config for one of the room's own listeners. `proxy_headers=False`: there is no proxy in front of
    the room, and uvicorn's default trusts `X-Forwarded-Proto`/`-For` from loopback, which is EVERY client here;
    left on, a page could claim `https` on the plain-http listener and pass the app host's https-only door."""
    import uvicorn

    from .share_links import install_log_redaction
    out = uvicorn.Config(app, host=host, port=port, proxy_headers=False, **kw)
    install_log_redaction()            # after uvicorn configures its loggers: a share link's secret is never logged
    return out


def permalink_hosts(app) -> set:
    """The `<name>.local` hosts the room serves right now, from the name registry (R2): one per archive it holds
    and one per installed app that is not in conflict. Read off the event loop by the TLS NameWatch and mDNS."""
    reg = getattr(app.state, "hosts", None)
    return set(reg.hosts()) if reg is not None else set()


def local_tls_wanted(flag, env, tls_cert: bool) -> bool:
    """Whether to serve https with the room's own authority. `--local-tls` / `--no-local-tls` decide; without
    either, `MNEM_ROOM_LOCAL_TLS` does, except that an mkcert certificate (`--tls-cert`, or `MNEM_ROOM_TLS_CERT`)
    wins over the environment, so an older setup still starts. `--local-tls` with any mkcert certificate (flag or
    environment) is an error."""
    if flag is not None:
        if flag and tls_cert:
            raise SystemExit("--local-tls and --tls-cert are two ways to serve https: pick one")
        return flag
    return (env or "") not in ("", "0") and not tls_cert


def tls_main(what: str, data_dir: str, out=None) -> int:
    """`readingroom tls status | init | trust-command`: the local authority from the terminal. `init` makes the
    authority (never trusts it); trusting it is the person's step, so this only prints the command."""
    import json as _json
    import shlex

    from .localca import LocalCA
    out = out or sys.stdout
    ca = LocalCA.for_data_dir(data_dir)
    if what == "status":
        print(_json.dumps(ca.status(), indent=2), file=out)
        return 0
    if what == "init":
        made = not ca.exists()
        ca.ensure()
        print(f"{'made' if made else 'already here'}: {ca.ca_path}", file=out)
        print(f"fingerprint (SHA-256): {ca.fingerprint()}", file=out)
    cmd = ca.trust_command()
    if what in ("init", "trust-command"):
        if cmd is None:
            print(ca.trust_hint(), file=out)
        else:
            if what == "init":
                print("to trust it (once, your system asks you to confirm):", file=out)
            print(shlex.join(cmd), file=out)
        return 0
    print(f"unknown: tls {what}", file=sys.stderr)
    return 2


def main() -> None:  # pragma: no cover — the console entrypoint
    import argparse

    from . import issue

    ap = argparse.ArgumentParser(prog="readingroom")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the Reading Room on localhost")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8377)
    s.add_argument("--i-understand-remote-exposure", action="store_true",
                   help="required to bind beyond localhost: this API mints identities and "
                        "signs with YOUR key, with no authentication of its own")
    s.add_argument("--no-mdns", action="store_true",
                   help="do not publish the archives' <name>.local permalink hosts over mDNS")
    s.add_argument("--tls-cert", default=os.environ.get("MNEM_ROOM_TLS_CERT"),
                   help="a certificate for the <name>.local hosts (mkcert; docs/local-permalinks.md)")
    s.add_argument("--tls-key", default=os.environ.get("MNEM_ROOM_TLS_KEY"))
    s.add_argument("--tls-port", type=int, default=8443,
                   help="the https port (forward 443 here once, so https://<name>.local/ reaches it)")
    s.add_argument("--local-tls", action=argparse.BooleanOptionalAction, default=None,
                   help="serve https for every <name>.local with the room's own local authority "
                        "(readingroom tls init; docs/desktop-app-plan.md §4) instead of an mkcert file; "
                        "MNEM_ROOM_LOCAL_TLS=1 turns it on, --no-local-tls off")
    sub.add_parser("build-check", help="is this build current? reads the public release feed, writes nothing")
    t = sub.add_parser("tls", help="the room's local certificate authority for https://<name>.local")
    t.add_argument("what", choices=["status", "init", "trust-command"])
    issue.add_parser(sub)       # `readingroom issue`: a prefilled GitHub issue link; --submit files on the person's word
    from . import headless_join
    headless_join.add_parser(sub)   # `readingroom join --headless`: a machine with no browser (actants design §8)
    from . import agent_cache
    agent_cache.add_parser(sub)     # `readingroom cache usage|bound|purge <slug>`: an agent's git cache (design §3.8, WK10)
    a = ap.parse_args()
    if a.cmd == "cache":
        raise SystemExit(agent_cache.main(a))
    if a.cmd == "join":
        raise SystemExit(headless_join.main(a))
    if a.cmd == "build-check":
        from . import freshness
        print(freshness.line_for_setup(freshness.check()))
        raise SystemExit(0)        # never fails a setup: setup must work offline
    if a.cmd == "tls":
        raise SystemExit(tls_main(a.what, Config.from_env().resolved_data_dir))
    if a.cmd == "issue":
        raise SystemExit(issue.dispatch(a))
    import uvicorn
    # without this every INFO line (the anchoring committer's progress among them) is dropped: the
    # module loggers inherit the root's WARNING (a lesson from an earlier dashboard)
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.i_understand_remote_exposure:
        raise SystemExit("refusing to bind beyond localhost: this is a personal, vault-signed "
                         "surface. Pass --i-understand-remote-exposure to override.")
    if bool(a.tls_cert) != bool(a.tls_key):
        raise SystemExit("--tls-cert and --tls-key go together")
    a.local_tls = local_tls_wanted(a.local_tls, os.environ.get("MNEM_ROOM_LOCAL_TLS"), bool(a.tls_cert))
    # an install from the zip updates itself (readingroom/update_loop.py): start on its verified payload, if any
    # (this re-executes and does not return), and settle an update left on trial
    from . import update_loop
    data_dir = Config.from_env().resolved_data_dir
    argv = sys.argv[1:]
    update_loop.boot(data_dir, argv)
    for port in [a.port] + ([a.tls_port] if (a.tls_cert or a.local_tls) else []):
        busy = port_in_use(a.host, port)
        if busy:
            raise SystemExit(busy)
    try:
        app = create_app(Config.from_env(host=a.host, port=a.port))
    except Exception as e:
        update_loop.startup_failed(data_dir, argv, e)      # a payload on trial: switch back (does not return)
        raise
    # PERMALINK HOSTS (N3): each archive's <name>.local, published over mDNS (D1) while the room runs
    stop = None
    if not a.no_mdns:
        from .mdns import make_publisher, run_in_background
        pub = make_publisher(a.tls_port if (a.tls_cert or a.local_tls) else a.port)
        stop = run_in_background(pub, app.state.hosts.labels)      # every registry name, apps included (R2)
    def before_exec() -> None:                       # an update restarts this process: end what it started
        if stop is not None:
            stop.set()
            pub.stop()
        host = getattr(app.state, "services", None)
        if host is not None:
            host.apphost.stop_all()
    update_loop.start(app, data_dir, argv=argv, port=a.port, host=a.host, before_exec=before_exec)
    servers = [uvicorn.Server(room_config(app, a.host, a.port))]
    if a.tls_cert:
        # https for the <name>.local hosts on its own port (D2); http on --port is unchanged
        servers.append(uvicorn.Server(room_config(app, a.host, a.tls_port,
                                                  ssl_certfile=a.tls_cert, ssl_keyfile=a.tls_key)))
        app.state.https_port = a.tls_port       # an mkcert certificate: its CA is trusted (mkcert -install)
    elif a.local_tls:
        # https for EVERY <name>.local, each with its own certificate from the room's authority (R1), chosen by
        # SNI on each handshake: a name joined while the room runs is served with no restart
        from .localca import LocalCA, LocalCAError
        ca = LocalCA.for_data_dir(app.state.config.resolved_data_dir)
        log = logging.getLogger("readingroom.tls")
        try:
            local_https(app, ca, a, log, servers, uvicorn)
        except LocalCAError as e:
            # a broken or lapsed authority must not take the room down: http keeps serving, https waits
            log.error("tls: https is off: %s (readingroom tls status)", e)
    import asyncio
    interrupted = False
    try:
        asyncio.run(_serve_all(servers))
    except KeyboardInterrupt:
        interrupted = True                      # Ctrl-C: the servers have shut down; end quietly
    finally:
        if stop is not None:
            stop.set()
            pub.stop()
        host = getattr(app.state, "services", None)
        if host is not None:
            host.apphost.stop_all()                    # command apps end with the room
        # a payload on trial: forgiven when the room came up and was stopped on purpose; failed (switched back,
        # re-executed) when it never came up, e.g. its lifespan raised after create_app (uvicorn exits)
        update_loop.shutting_down(data_dir, argv,
                                  came_up=interrupted or all(getattr(s, "started", False) for s in servers))


def local_https(app, ca, a, log, servers, uvicorn) -> None:  # pragma: no cover — part of the console entrypoint
    """Add the https listener served by the room's own authority to `servers`. Raises LocalCAError when the
    authority cannot be used (the caller keeps http serving)."""
    from .localca import NameWatch
    # the names are re-read OFF the event loop (reading the archives touches files); the handshake reads a set
    watch = NameWatch(lambda: permalink_hosts(app), on_error=lambda e: log.warning("tls names: %s", e)).start()
    ctx = ca.sni_context(lambda: watch.current, on_error=lambda e: log.warning("tls: %s", e))
    if ca.is_trusted() is False:
        log.warning("tls: this computer does not trust the room's authority yet; run `readingroom tls "
                    "trust-command` and run what it prints")
    servers.append(uvicorn.Server(https_config(app, a.host, a.tls_port, ctx)))
    if ca.is_trusted() is True:
        app.state.https_port = a.tls_port       # http permalinks redirect here only when nothing warns


def port_in_use(host: str, port: int) -> str:
    """One line saying `host:port` is taken, or "" when the room can bind it. Checked before anything starts, so a
    busy port is a sentence, not uvicorn's traceback from inside the event loop."""
    import socket
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # as uvicorn binds: a TIME_WAIT port is free
        try:
            s.bind((host, port))
        except OSError as e:
            return (f"port {port} on {host} is already in use ({e.strerror}). Stop what holds it "
                    f"(lsof -nP -iTCP:{port} -sTCP:LISTEN names it), or pick another port.")
    return ""


async def _serve_all(servers) -> None:  # pragma: no cover — the console entrypoint
    import asyncio
    await asyncio.gather(*(s.serve() for s in servers))


if __name__ == "__main__":  # pragma: no cover
    main()
