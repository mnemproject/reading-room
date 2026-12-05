"""Routes for `metarium://` resolution (readingroom/metarium.py).

    GET /metarium/hello                                  the chains this room serves (for a browser extension)
    GET /metarium/qr?uri=metarium://… | https://<name>.local/…   a printable QR of the link, as SVG
    GET /metarium/map?link=…                             one record's two names: {uri (metarium://), permalink}
    GET /metarium/<genesis>/<channel>/<path>[?kuri=&l=]  the record: a label page, or `?format=json`
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .conversation import ConversationError, check_parts, parse_channel, parse_uri
from .metarium import MetariumService, qr_svg
from .permalink import PermalinkError, host_name, is_permalink
from .session import JoinError


def _cross_site(request: Request) -> bool:
    """A hostile page could probe which chains and books this room holds by loading /metarium/… as a script or an
    image and watching load/error. Anything cross-site that is not a top-level navigation is refused (the
    extension's own fetches say `none`, and a scanned link opened in a tab is a `document`)."""
    sfs = request.headers.get("sec-fetch-site")
    return sfs in ("cross-site", "same-site") and request.headers.get("sec-fetch-dest") != "document"


def _refuse() -> JSONResponse:
    return JSONResponse({"error": "cross-site request refused"}, status_code=403)


def mount_metarium(app: FastAPI, svc: MetariumService) -> None:
    @app.get("/metarium/hello")
    def hello(request: Request):
        if _cross_site(request):
            return _refuse()
        return {"app": "mnem-reading-room", "scheme": "metarium://<genesis>/<channel>/<path>[?l=<label>][#<kuri>]",
                "resolve": "/metarium/<genesis>/<channel>/<path>?kuri=<kuri>", "chains": svc.chains()}

    @app.get("/metarium/qr")
    def qr(request: Request, uri: str):
        if _cross_site(request) and request.headers.get("sec-fetch-dest") != "image":
            return _refuse()
        try:
            if len(uri) > 2000:
                raise ConversationError("that link is too long for a QR code")
            if not is_permalink(uri):          # a permalink, or a metarium:// URI (which says what is wrong)
                parse_uri(uri)
            return Response(qr_svg(uri), media_type="image/svg+xml",
                            headers={"Content-Disposition": 'inline; filename="metarium-qr.svg"'})
        except (ConversationError, JoinError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    @app.get("/metarium/map")
    def map_link(request: Request, link: str):
        """The two names of one record, from either: `metarium://<genesis>/<channel>/<path>` (the chain-checked
        identity) and `https://<name>.local/<channel>/<path>` (the permalink), through the archive this room holds
        on that chain. A version pin or label on a metarium:// link is not carried into the permalink."""
        if _cross_site(request):
            return _refuse()
        try:
            if is_permalink(link):
                return {"uri": svc.to_metarium(link), "permalink": link}
            p = parse_uri(link)
            return {"uri": link, "permalink": svc.to_permalink(p["genesis"], p["channel"], p["path"])}
        except (ConversationError, PermalinkError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except JoinError as e:
            return JSONResponse({"error": str(e)}, status_code=404)

    @app.get("/api/archives/{archive}/books/{book}/metarium")
    def link(request: Request, archive: str, book: str, path: str):
        """The metarium:// URI of a record in a book this room holds, and the resolver page that shows it."""
        try:
            return svc.link_for(archive, book, path)
        except (JoinError, ConversationError) as e:
            return JSONResponse({"error": str(e)}, status_code=409)

    @app.get("/metarium/{genesis}/{channel}/{path:path}")
    def resolve(request: Request, genesis: str, channel: str, path: str, kuri: Optional[str] = None,
                l: Optional[str] = None, format: str = ""):
        if _cross_site(request):
            return _refuse()
        page = {}
        if host_name(request.headers.get("host") or ""):      # an edge followed on a permalink host: same bare page
            page = {"permalink_view": True, "room": f"http://127.0.0.1:{app.state.config.port}"}
        return answer(svc, app.state.render, genesis, channel, path, kuri, l, format, **page)


def answer(svc: MetariumService, render, genesis: str, channel: str, path: str, kuri: Optional[str],
           l: Optional[str], format: str, **page):
    """The record at (genesis, channel, path) as a page, or JSON with `format=json`: what both
    `/metarium/<genesis>/…` and a permalink host answer. `path` is ALREADY percent-decoded: take the parts as
    they are, never re-parse them as a URI (a decoded `?`, `#` or `%` in a file name would be read twice)."""
    try:
        p = {"genesis": genesis, "channel": parse_channel(channel), "path": "/" + path, "kuri": kuri or None,
             "label": l}
        check_parts(p)
    except ConversationError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = svc.resolve(p["genesis"], p["channel"], p["path"], p["kuri"], label=l)
    if format == "json":
        return JSONResponse(out, status_code=200 if out["found"] else 404)
    resp = render("metarium.html", r=out, **page)
    resp.status_code = 200 if out["found"] else 404
    return resp


# ------------------------------------------------------------------ https://<name>.local (N3)
# A PERMALINK HOST answers reads of records and nothing else. The room's UI and /api stay on 127.0.0.1: a
# `.local` name is announced on the network (mDNS), so it gets no writer, no identity and no data route.
PASS_THROUGH = ("/static/", "/metarium/")      # the page's own files, the QR, and edge links to other records


async def serve_permalink(request: Request, name: str, svc: MetariumService, render, room: str, *,
                          known: bool = False):
    """Answer a request whose Host is `<name>.local`. Returns None for a path the room serves unchanged
    (PASS_THROUGH, GET only), else the response. `room` is the room's own origin, for links back into it. `known`
    says the name registry already holds `name` as an archive, which spares a read of the archives for the page's
    QR and edge links."""
    from starlette.concurrency import run_in_threadpool
    if request.method not in ("GET", "HEAD"):
        return JSONResponse({"error": "a permalink host only reads"}, status_code=405)
    if _cross_site(request):
        return _refuse()
    path = request.url.path
    if path.startswith("/static/"):
        return None                                # the page's own files: public, the same on every host
    if known and path.startswith(PASS_THROUGH):
        return None
    held = await run_in_threadpool(_held, svc)
    if path.startswith(PASS_THROUGH):
        # /metarium/ reads records with the person's keys: only on a name this room holds. A `.local` name anyone
        # can point at 127.0.0.1 (an mDNS spoofer, a rebinding page) must not reach it (R2 review)
        if name and name in held:
            return None
        return JSONResponse({"error": "unrecognised Host"}, status_code=421)
    page = {"permalink_view": True, "room": room}
    if not name or name not in held:
        resp = render("permalink_host.html", archive=name, held=held, unknown=True, **page)
        resp.status_code = 404
        return resp
    genesis = held[name]["genesis"]
    bits = path.lstrip("/").split("/", 1)
    if not bits[0]:
        return render("permalink_host.html", archive=name, held=held, unknown=False,
                      channels=held[name]["channels"], **page)
    if len(bits) < 2 or not bits[1]:
        # `/<channel>` alone names a book, not a record: say so on a page, and link the book in the room
        return await run_in_threadpool(_channel_page, svc, render, name, held, bits[0], **page)
    q = request.query_params
    return await run_in_threadpool(answer, svc, render, genesis, bits[0], bits[1], None, None,
                                   q.get("format", ""), **page)


def _channel_page(svc: MetariumService, render, name: str, held: dict, channel: str, **page):
    """The page for `https://<name>.local/<channel>/` with no path: 200 with a link to that book in the room when
    this identity holds it, 404 when it does not, 400 when `<channel>` is not a channel number."""
    try:
        c = parse_channel(channel)
    except ConversationError:
        c = None
    browse = None
    if c is not None:
        try:
            where = svc.locate(held[name]["genesis"], c)
            browse = f"/browse/{where['archive']}/{where['book']}"
        except JoinError:
            pass
    resp = render("permalink_host.html", archive=name, held=held, unknown=False, channels=held[name]["channels"],
                  channel=channel, channel_ok=c is not None, browse=browse, **page)
    resp.status_code = 200 if browse else (404 if c is not None else 400)
    return resp


def _held(svc: MetariumService) -> dict:
    """{name: {genesis, channels}} for each archive this room holds whose name is a permalink host."""
    from .session import permalink_host
    out = {}
    for c in svc.chains():
        if permalink_host(c["archive"]):
            out[c["archive"]] = {"genesis": c["genesis"], "channels": c["channels"]}
    return out
