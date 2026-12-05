"""The Reading Room server — FastAPI app factory + `readingroom serve` entrypoint.

Routes stay thin; features live in sibling modules and everything mnem-shaped is a verbatim
call into the mnem-archivist checkout (see archivist.py). One origin serves the UI, the JSON
API, and (later PRs) unsealed media bytes — which is also the whole CORS story: there is none.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import __version__
from .sites import site_host_label
from .metarium_api import serve_permalink
from .permalink import host_name
from .sites_api import serve_site
from .target_api import target_refusal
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

    def sweep() -> None:
        try:
            if svc.anchoring.owed_lanes():
                svc.anchoring.sweep_all()
        except Exception:  # noqa: BLE001 — an unreachable archive must not stop the room opening
            logging.getLogger("readingroom").exception("start-up anchor sweep failed")

    threading.Thread(target=sweep, name="anchor-sweep", daemon=True).start()
    headset = getattr(app.state, "headset", None)
    if headset is not None:
        await headset.autostart()              # on again only when the person ticked "keep on"
    try:
        yield
    finally:
        if headset is not None and headset.running:
            await headset.stop()
        svc.anchoring.close()
        _core = getattr(app.state, "core", None)
        if _core is not None:
            _core.close()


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
        from .session import request_pin
        with request_pin():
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


def create_app(config: Optional[Config] = None) -> FastAPI:
    cfg = config or Config.from_env()
    _import_chain_libs()          # on THIS thread, before the sweep thread and the request threads exist
    # no /docs or /redoc: they load CDN scripts on the room's origin, which nothing here should frame or run
    app = FastAPI(title="Reading Room", version=__version__, lifespan=_anchor_lifespan,
                  docs_url=None, redoc_url=None)
    app.state.config = cfg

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
        if (request.headers.get("host") or "").split(":")[0] not in _LOCAL_HOSTS:
            return JSONResponse(status_code=421, content={"error": "unrecognised Host"})
        sfs_any = request.headers.get("sec-fetch-site")
        if (sfs_any in ("same-site", "cross-site") and request.headers.get("sec-fetch-mode") != "navigate"
                and request.url.path.startswith(("/api/", "/media/", "/site/", "/present/"))):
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

    def render(name: str, **ctx) -> HTMLResponse:
        base = {"version": __version__, "chain_id": cfg.chain_id}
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
        return {"ok": True, "version": __version__}

    @app.get("/api/chain")
    def chain_status(archive: Optional[str] = None) -> JSONResponse:
        """The status-bar panel: the latest block read off the archive's own node, plus the bound
        operator's identity (address + free balance). Both degrade to {available: false, error: why}
        independently. No outside explorer is asked anything."""
        return JSONResponse({"chain_id": cfg.chain_id,
                             # `?archive=` scopes the identity + node reading to ONE joined archive
                             # (the commit sheet's, the browse spine's); unscoped = the bound archive
                             "identity": identity_svc.identity(archive),
                             "rpc_head": identity_svc.rpc_head(archive)})

    @app.get("/", response_class=HTMLResponse)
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
    from .code import CodeService
    from .code_api import mount_code
    code_svc = CodeService(book_svc, browse_svc)
    mount_join(app, join_svc, collect=browse_svc.collect_keys, forget=book_svc.forget_identity)
    from .identities_api import mount_identities
    mount_identities(app, join_svc, book_svc)
    # YOUR ARCHIVE'S SERVICES (A6): an archive that runs on this machine, through the arann CLI the room is set up with
    from .arann import ArannService
    from .arann_api import mount_arann
    app.state.arann = ArannService(join_svc, cli=cfg.arann_cli, home=cfg.arann_home)
    mount_arann(app, app.state.arann)
    # SIGNING IN THE BROWSER EXTENSION (readingroom/signing.py, E2): one queue per room; a page takes the jobs
    from .signing import QUEUE, mount_signing
    app.state.signing = QUEUE
    mount_signing(app, app.state.signing)
    mount_home(app, book_svc)
    # NAMESPACES (docs/namespaces-ui-plan.md, U1): the overview, one level at a time — synthesized from the
    # identity's projects until the archivist ships the namespace tree (its N1)
    from .namespaces import NamespaceService
    from .namespaces_api import mount_namespaces
    mount_namespaces(app, NamespaceService(book_svc.holdings))
    from .updates_api import mount_updates
    mount_updates(app, cfg.resolved_data_dir)
    # the browse page asks the code service ONE question — is this book a repository — so the page
    # it renders already carries the right default view
    mount_browse(app, browse_svc, code=code_svc)
    mount_code(app, code_svc)
    mount_staging(app, staging_svc)
    graph_svc = GraphService(book_svc, browse_svc, staging_svc)
    mount_graph(app, graph_svc)
    from .feed import FeedService
    from .feed_api import mount_feed
    mount_feed(app, FeedService(book_svc))
    from .card import CardService
    from .card_api import mount_card
    mount_card(app, CardService(book_svc, browse_svc, staging_svc))
    from .qrcard import QrCardService
    from .qrcard_api import mount_qrcards
    app.state.qrcards = QrCardService(book_svc, browse_svc, staging_svc)
    mount_qrcards(app, app.state.qrcards)
    from .bookmark import BookmarkTypes
    from .bookmark_api import mount_bookmark
    mount_bookmark(app, BookmarkTypes(staging_svc))
    from .conversation import ConversationService
    from .conversation_api import mount_conversation
    conversation_svc = ConversationService(book_svc, staging_svc, browse_svc)
    mount_conversation(app, conversation_svc)
    from .nft_mint_api import MintService, mount_nft_mint
    mount_nft_mint(app, MintService(book_svc, browse_svc, staging_svc))
    from .metarium import MetariumService
    from .metarium_api import mount_metarium
    metarium_svc = MetariumService(book_svc, browse_svc)
    app.state.metarium = metarium_svc
    mount_metarium(app, metarium_svc)
    from .studio import StudioService
    from .studio_api import mount_studio
    mount_studio(app, StudioService(book_svc, staging_svc, graph_svc, metarium_svc))
    # THE NAME REGISTRY (R2): every <name>.local, chains derived from the archives held, apps stored
    from .hosts import HostRegistry, mount_hosts
    from .metarium_api import _held
    app.state.hosts = HostRegistry(cfg.resolved_data_dir, lambda: _held(metarium_svc).keys())
    mount_hosts(app, app.state.hosts)
    from .drafts import DraftService, Jobs
    from .drafts_api import mount_drafts
    drafts_svc = DraftService(cfg.resolved_data_dir, books=book_svc, browse=browse_svc, metarium=metarium_svc)
    mount_drafts(app, drafts_svc, Jobs())
    from .draft_push import DraftPushService
    from .drafts_api import mount_draft_push
    mount_draft_push(app, DraftPushService(drafts_svc, books=book_svc, browse=browse_svc, staging=staging_svc,
                                           metarium=metarium_svc,
                                           exporter=(cfg.extra or {}).get("photos_exporter"),
                                           conversation=conversation_svc))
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
    mount_history(app, history_svc)
    # STUDIO (/studio): the room in X, Y, Z + T — introduction dates walked from each book's commits, read only
    from .studio_spaces import StudioSpacesService, mount_studio_spaces
    mount_studio_spaces(app, StudioSpacesService(history_svc))
    # A HEADSET (headset.py): a separate READ-ONLY listener for a paired headset, off by default; set up at /headset
    from .headset import HeadsetService
    from .headset_api import mount_headset
    from .localca import LocalCA

    def _ca():
        return LocalCA.for_data_dir(cfg.resolved_data_dir)

    app.state.headset = HeadsetService(cfg.resolved_data_dir, main_app=app, ca_factory=_ca)
    mount_headset(app, app.state.headset, _ca)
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
    mount_mailbox(app, MailboxService(book_svc, browse_svc), collect=browse_svc.collect_keys)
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
    # INSTALLED SERVICES (R3): an app from a book on its own https://<name>.local; its host is served ONLY here
    from .services import ServiceService, mount_services
    services_svc = ServiceService(cfg.resolved_data_dir, sites_svc, app.state.hosts,
                                  genesis_of=lambda archive: (_held(metarium_svc).get(archive) or {}).get("genesis"))
    app.state.serve_app = services_svc.serve
    app.state.name_had_app = services_svc.name_had_app
    app.state.services = services_svc
    mount_services(app, services_svc)
    # THE TARGET CARD: where work is about to land, shown before it lands (docs/target-card-plan.md)
    from .target import TargetService
    from .target_api import mount_targets
    mount_targets(app, TargetService(book_svc))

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

    return _ContextConfig(app, host=host, port=port, proxy_headers=False)


def room_config(app, host: str, port: int, **kw):
    """A uvicorn Config for one of the room's own listeners. `proxy_headers=False`: there is no proxy in front of
    the room, and uvicorn's default trusts `X-Forwarded-Proto`/`-For` from loopback, which is EVERY client here;
    left on, a page could claim `https` on the plain-http listener and pass the app host's https-only door."""
    import uvicorn
    return uvicorn.Config(app, host=host, port=port, proxy_headers=False, **kw)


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

    import uvicorn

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
    t = sub.add_parser("tls", help="the room's local certificate authority for https://<name>.local")
    t.add_argument("what", choices=["status", "init", "trust-command"])
    a = ap.parse_args()
    if a.cmd == "tls":
        raise SystemExit(tls_main(a.what, Config.from_env().resolved_data_dir))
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
    for port in [a.port] + ([a.tls_port] if (a.tls_cert or a.local_tls) else []):
        busy = port_in_use(a.host, port)
        if busy:
            raise SystemExit(busy)
    app = create_app(Config.from_env(host=a.host, port=a.port))
    # PERMALINK HOSTS (N3): each archive's <name>.local, published over mDNS (D1) while the room runs
    stop = None
    if not a.no_mdns:
        from .mdns import make_publisher, run_in_background
        pub = make_publisher(a.tls_port if (a.tls_cert or a.local_tls) else a.port)
        stop = run_in_background(pub, app.state.hosts.labels)      # every registry name, apps included (R2)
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
    try:
        asyncio.run(_serve_all(servers))
    except KeyboardInterrupt:
        pass                                    # Ctrl-C: the servers have shut down; end quietly
    finally:
        if stop is not None:
            stop.set()
            pub.stop()
        host = getattr(app.state, "services", None)
        if host is not None:
            host.apphost.stop_all()                    # command apps end with the room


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
