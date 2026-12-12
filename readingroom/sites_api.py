"""Routes for "Open as website" (see sites.py for why a site has an origin of its own).

- `GET /site/<archive>/<book>/<folder…>/[?ref=<code ref>]` on the ROOM's origin is the stable local path the
  room links to: it checks the folder holds an index.html, records the site, and sends the browser to the
  site's own host, `http://s-<id>.localhost:<port>/`.
- every request whose Host is a site host is answered by `serve_site`, which `server.py` calls BEFORE any
  room route: a site host serves its files and nothing else.
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .browse import ChunkedMedia, parse_range
from .session import JoinError
import html as _html

from .sites import FRAMED_KINDS, SiteService, hosts_digest, site_host_label

#: on every response from a site host. No CORS header anywhere, so nothing else can read a site; the site
#: may not be framed by another origin (the room opens it in a tab of its own); local addresses never
#: leak in a Referer to whatever the site links to.
_SITE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "frame-ancestors 'self'",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-cache",
}


def _port(host: str) -> str:
    """The port of a Host header: digits only, else none (it goes into a CSP and an address; review finding 5)."""
    host = host or ""
    port = host.rsplit(":", 1)[1] if ":" in host and not host.endswith("]") else ""
    return port if port.isdigit() and len(port) <= 5 else ""


def deck_headers(host: str) -> dict:
    """A DECK's host (docs/presentations-plan.md §3): framed only by this room's player on this port; its fetches,
    images, fonts and media come only from its own folder. `'unsafe-inline'` because a self-contained deck is inline
    script and style by nature. NOT a seal: CSP does not govern a frame navigating itself (or WebRTC, or DNS
    prefetch), so a hostile deck can still send what it can read to the internet by navigating away; the player
    drops a deck that navigates (present.js). No X-Frame-Options: it cannot name another origin, and a
    browser that reads CSP lets `frame-ancestors` decide."""
    port = _port(host)
    p = f":{port}" if port else ""
    room = f"http://127.0.0.1{p} http://localhost{p}"
    out = {k: v for k, v in _SITE_HEADERS.items() if k != "X-Frame-Options"}
    out["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self' data:; connect-src 'self'; "
        "frame-src 'none'; worker-src 'none'; manifest-src 'none'; object-src 'none'; form-action 'none'; "
        f"base-uri 'none'; frame-ancestors {room}")
    out["Permissions-Policy"] = _PERMISSIONS   # only the ROOM goes full screen, label and all
    return out


_PERMISSIONS = ("camera=(), microphone=(), geolocation=(), usb=(), payment=(), serial=(), "
                "hid=(), bluetooth=(), display-capture=(), fullscreen=()")


def site_headers(host: str, granted: list = ()) -> dict:
    """A WEBSITE's host (D2a): its scripts run, but whatever they can read has nowhere to go. Everything is `'self'`
    (fetch, XHR, forms, base, frames, workers) apart from the hosts the person was shown and agreed to (`granted`, from
    the site's mnem-site.json), which join `connect-src` and `img-src` only. Framed only by the room, on this port.
    `'unsafe-inline'` for script and style, and nothing for eval: a static export (Next, Astro, hand-written pages) is
    inline script and style by nature, and an inline script is no more than a script from the site's own folder: the
    site is its author's code either way. What stops data leaving is connect-src/default-src/form-action, not script-src.
    NOT a seal, and \"sealed\" means only that fetch/XHR/forms/images stay on the site: CSP does not govern top-level
    navigation, window.open, meta refresh, WebRTC or DNS prefetch, which can still carry data out."""
    port = _port(host)
    p = f":{port}" if port else ""
    room = f"http://127.0.0.1{p} http://localhost{p}"
    extra = (" " + " ".join(granted)) if granted else ""
    out = {k: v for k, v in _SITE_HEADERS.items() if k != "X-Frame-Options"}
    out["Referrer-Policy"] = "no-referrer"
    out["Cross-Origin-Opener-Policy"] = "same-origin"
    out["Permissions-Policy"] = _PERMISSIONS     # a *.localhost site is a secure context: no camera, mic, location...
    out["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' data: blob:; "
        f"img-src 'self' data: blob:{extra}; media-src 'self' data: blob:; font-src 'self' data:; "
        f"connect-src 'self'{extra}; object-src 'none'; form-action 'self'; base-uri 'self'; "
        f"frame-ancestors {room}")
    return out


_CONSENT_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"


def _consent_page(archive, book, site, hosts, refused) -> Response:
    e = _html.escape
    rows = "".join(f"<li><code>{e(h)}</code></li>" for h in hosts)
    bad = "".join(f"<li><code>{e(h)}</code> - {e(why)}</li>" for h, why in refused)
    hidden = "".join(f"<input type=hidden name={k} value='{e(v, quote=True)}'>" for k, v in
                     (("archive", archive), ("book", book), ("folder", site.folder), ("ref", site.ref),
                      ("digest", hosts_digest(hosts))))
    body = (
        "<!doctype html><meta charset=utf-8><title>Open as website</title>"
        "<style>body{font:16px system-ui;max-width:38rem;margin:3rem auto;padding:0 1rem}"
        "code{background:#eee;padding:.1em .3em}button{font:inherit;padding:.5rem 1rem;margin-right:.5rem}</style>"
        f"<h1>This site wants to reach other hosts</h1><p>The folder <code>{e(site.folder)}</code> of "
        f"<code>{e(book)}</code> declares (in <code>mnem-site.json</code>) that its pages talk to:</p><ul>{rows}</ul>"
        + (f"<p>Refused, and never allowed:</p><ul>{bad}</ul>" if bad else "")
        + "<p>If you allow it, its scripts can send to, and load images from, exactly these hosts and nothing else. "
          "Without it the site's fetches, forms and images stay on its own folder. "
          "This is not a navigation seal: a page can still send data out by navigating or opening another window.</p>"
        + f"<form method=post action='/api/sites/consent'>{hidden}"
          "<button name=choice value=allow>Allow these hosts and open</button>"
          "<button name=choice value=deny>Open sealed</button></form>")
    return HTMLResponse(body, headers={"Content-Security-Policy": _CONSENT_CSP, "X-Frame-Options": "DENY",
                                       "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


def _plain(status: int, text: str) -> Response:
    return Response(content=text + "\n", status_code=status, media_type="text/plain; charset=utf-8",
                    headers=dict(_SITE_HEADERS))


def _site_url(request: Request, label: str) -> str:
    port = _port(request.headers.get("host") or "127.0.0.1")
    return f"http://{label}.localhost{':' + port if port else ''}/"


def mount_sites(app: FastAPI, svc: SiteService) -> None:
    app.state.sites = svc

    @app.get("/site/{archive}/{book}/{folder:path}")
    def open_site(archive: str, book: str, folder: str, request: Request, ref: str = ""):
        try:
            site = svc.open(archive, book, "/" + folder, ref)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        # declared hosts are SHOWN first: an unseen (or changed) list stops here until the person chooses
        hosts, refused = svc.declared(site)
        if (hosts or refused) and svc.registry.consented(site.label) not in (hosts_digest(hosts), "-" + hosts_digest(hosts)):
            return _consent_page(archive, book, site, hosts, refused)
        return RedirectResponse(_site_url(request, site.label), status_code=303)

    @app.post("/api/sites/consent")
    async def site_consent(request: Request):
        """The person's answer to the declared-hosts page. Same-origin writers only (the room's middleware)."""
        form = await request.form()
        g = lambda k: str(form.get(k) or "")
        try:
            site = svc.open(g("archive"), g("book"), g("folder") or "/", g("ref"))
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        hosts, _ = svc.declared(site)
        if g("digest") != hosts_digest(hosts):        # the manifest changed since it was shown: show it again
            return RedirectResponse(f"/site/{g('archive')}/{g('book')}{site.folder}" + (f"?ref={g('ref')}" if g("ref") else ""),
                                    status_code=303)
        # "-<digest>" = seen and declined: the site opens sealed and is not asked again until its list changes
        svc.registry.consent(site.label, hosts_digest(hosts) if g("choice") == "allow" else "-" + hosts_digest(hosts))
        return RedirectResponse(_site_url(request, site.label), status_code=303)

    @app.get("/api/archives/{archive}/books/{book}/site")
    def site_info(archive: str, book: str, request: Request, folder: str = "/", ref: str = ""):
        """The site address for a folder, without leaving the page — for a script or the CLI."""
        try:
            site = svc.open(archive, book, folder, ref)
        except JoinError as e:
            return JSONResponse(status_code=404, content={"error": str(e)})
        return {"label": site.label, "url": _site_url(request, site.label),
                "archive": archive, "book": book, "folder": site.folder, "ref": site.ref}


async def serve_site(request: Request, svc: Optional[SiteService]) -> Response:
    """Answer a request on a site host. Read-only: GET and HEAD, nothing else."""
    label = site_host_label(request.headers.get("host") or "")
    site = svc.registry.get(label) if (svc and label) else None
    if site is None:
        return _plain(404, "This site address is not open in this Reading Room. "
                           "Open the folder from its book and choose “Open as website”.")
    host = request.headers.get("host") or ""
    if site.kind in FRAMED_KINDS:
        base = deck_headers(host)
    else:
        try:
            granted = await run_in_threadpool(svc.granted_hosts, site)
        except JoinError:
            granted = []
        base = site_headers(host, granted)
    if request.method not in ("GET", "HEAD"):
        return Response(content="a site in a book is read-only\n", status_code=405,
                        media_type="text/plain; charset=utf-8", headers=dict(base))
    try:
        out = await run_in_threadpool(svc.resolve, site, request.url.path)
    except JoinError as e:
        return Response(content=f"the room could not read this from the book: {e}\n", status_code=502,
                        media_type="text/plain; charset=utf-8", headers=dict(base))
    if out[0] == "redirect":
        loc = out[1] + (("?" + request.url.query) if request.url.query else "")
        return Response(status_code=308, headers={**base, "Location": loc})
    _, data, ctype, status = out
    headers = dict(base, **{"Accept-Ranges": "bytes"})
    size = data.size if isinstance(data, ChunkedMedia) else len(data)
    rng = parse_range(request.headers.get("range"), size) if status == 200 else None
    if rng == "unsatisfiable":
        headers["Content-Range"] = f"bytes */{size}"
        return Response(content=b"", status_code=416, headers=headers)
    start, end = rng if rng else (0, size - 1)
    if rng:
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(max(0, end + 1 - start))
    if request.method == "HEAD":
        return Response(content=b"", status_code=status, media_type=ctype, headers=headers)
    if isinstance(data, ChunkedMedia):
        return StreamingResponse(data.iter_span(start, end + 1), status_code=status,
                                 media_type=ctype, headers=headers)
    return Response(content=bytes(data[start:end + 1]), status_code=status, media_type=ctype, headers=headers)
