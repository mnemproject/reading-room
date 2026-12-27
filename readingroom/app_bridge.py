"""THE APP BRIDGE: how an installed command app reads the books the person let it read (docs/app-bridge.md).

A command app (readingroom/apphost.py) is otherwise cut off from the room on purpose: a scrubbed environment, a
loopback port, and a `.local` host the room only proxies INTO. An app that should sit on top of the room (a
dashboard over one channel, say) needs a sanctioned way back, and this is it:

- **Asked for in the manifest, consented on the install sheet.** `room.books` names each book by archive and
  channel with `read` access (services.py `_parse_room`; `stage` arrives with the write side). Installing a
  command app already needs the person's yes and the custodian's adoption of that exact version; the yes covers
  the books the sheet showed, and an update that asks for more books asks for the yes again.
- **A token per run.** The app host makes a fresh `MNEM_ROOM_TOKEN` for each start of a program that asked, and
  hands it with `MNEM_ROOM_URL` in the environment. The token dies with the run (`AppHost.by_room_token`): a stop,
  a crash, an update or a restart of the room each end it.
- **Programs only, never browsers.** `/app-api/` answers a bearer token and nothing else. A request carrying any
  browser signal (Origin, Referer, Sec-Fetch-*, a cookie) is refused before a route runs, so no web page, and
  no app's page on its own `.local` origin, can use a token it somehow learned. The room's cookie-less, Origin-
  based guard for `/api/` is NOT what protects this path.
- **Scoped at every call.** The book in the URL is checked against the RUNNING version's manifest: its archive
  and channel must be listed. The room resolves a book's channel from its own `books.json` (the coordinates the
  custodian delivered), never from the request.
- **Reads act as the archive's active identity**, through the same services the browser uses, with that
  identity's keys. Nothing here signs or writes: staging and the person-confirmed push are the write side
  (docs/app-bridge.md, R2).

Routes (all under `/app-api/v1`, `Authorization: Bearer <MNEM_ROOM_TOKEN>`):

    GET  /whoami                                         the app, and the active identity of each archive in scope
    GET  /books                                          the books in scope, resolved (uuid, label, key held)
    GET  /archives/{a}/books/{b}/head                    the book's anchored root (BookService.head)
    GET  /archives/{a}/books/{b}/index/{route}           the index's listing routes, signed as the identity:
                                                         list | recent | row | folders (query passed through)
    POST /archives/{a}/books/{b}/index/resolve           {"paths": [...]} → the index's resolve
    POST /archives/{a}/books/{b}/records                 {"kuris": [...]} → {records, errors}
    GET  /archives/{a}/books/{b}/object?kuri=            the stored object, unsealed when sealed
    GET  /archives/{a}/books/{b}/bytes?path=|kuri=       a leaf or the media a record points at (Range/206)
"""
from __future__ import annotations

import logging
import re
from typing import Optional

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .session import JoinError

log = logging.getLogger("readingroom.app_bridge")

PREFIX = "/app-api/"
#: the headers only a browser sends: any one of them on an /app-api/ request refuses it (a program sends none)
BROWSER_SIGNALS = ("origin", "referer", "cookie", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest",
                   "sec-fetch-user")
INDEX_ROUTES = ("list", "recent", "row", "folders")
#: the query parameters an index listing takes (index service, `/books/{b}/<route>`); anything else is dropped
INDEX_PARAMS = ("folder", "ytype", "limit", "order", "cursor", "prefix", "before", "since", "path", "parent",
                "after")
MAX_KURIS = 500
MAX_PATHS = 500
#: a content address as the store names it: anything else (an absolute path after the scheme, say) is refused here,
#: before it reaches a store that would join it onto a directory
KURI = re.compile(r"blake3://[0-9a-f]{64}")
#: EVERY path the bridge answers. The room's middleware lets a request under /app-api/ past the Origin rules only
#: when it matches one of these; anything else under the prefix is a 404 there, so a route added later elsewhere
#: (a catch-all, a mount) can never be reached through the bypass.
ROUTES = re.compile(r"/app-api/v1/(?:whoami|books|pushes/[A-Za-z0-9_-]{8,64}|archives/[^/]+/books/[^/]+/"
                    r"(?:head|index/(?:list|recent|row|folders|resolve)|records|object|bytes"
                    r"|stage/(?:record|file|blob|delete|unstage)|staged|pushes))")
#: a blob the bridge seals in one piece (read into memory); larger media waits for a streamed route
MAX_BLOB = 256 * 1024 * 1024
#: a JSON body through the bridge (a record, a delete, a push request), refused on Content-Length before it is parsed
MAX_JSON = 8 * 1024 * 1024


def is_bridge_path(path: str) -> bool:
    return ROUTES.fullmatch(path or "") is not None


def _kuri_ok(k) -> bool:
    return isinstance(k, str) and KURI.fullmatch(k) is not None


def browser_refusal(headers) -> Optional[str]:
    """Why a request to /app-api/ is refused before any route runs, or None. Called by the room's middleware."""
    for h in BROWSER_SIGNALS:
        if headers.get(h) is not None:
            return f"the app bridge answers programs, not browsers (the request sent {h.title()})"
    return None


def _refuse(status: int, why: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": why})


class AppBridge:
    """Answers the bridge's routes for the run a token belongs to. `apphost` finds the run; `books` and `browse` are
    the room's own services (the same ones its pages use)."""

    def __init__(self, apphost, books, browse, staging=None, pushes=None):
        self.apphost = apphost
        self.books = books
        self.browse = browse
        self.staging = staging
        self.pushes = pushes

    # ── who is asking, and for what ────────────────────────────────────────────────────────────────────────

    def run_of(self, request: Request):
        """`(run, manifest)` for the bearer token, or a JSONResponse refusal."""
        auth = request.headers.get("authorization") or ""
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return _refuse(401, "the app bridge needs Authorization: Bearer <MNEM_ROOM_TOKEN>")
        run = self.apphost.by_room_token(token.strip())
        current = getattr(run, "_still_current", None) if run is not None else None
        if run is None or (current is not None and not current()):
            # an app uninstalled, updated or renamed under a run that has not been stopped yet loses its token NOW
            return _refuse(401, "this token is not a running app's (it ends when the program stops or restarts)")
        manifest = run._args[6]
        if not (manifest.get("room") or {}).get("books"):
            return _refuse(403, "this app's manifest asks for no books")
        return run, manifest

    def _rows(self, archive: str) -> list:
        try:
            return self.books.books(archive)
        except Exception as e:  # noqa: BLE001 — an archive this room has not joined lists no books
            log.info("app bridge: %s lists no books (%s: %s)", archive, type(e).__name__, e)
            return []

    def scope(self, manifest: dict, archive: str, book: str) -> Optional[str]:
        """The access (`read` | `stage`) the manifest gives `book` in `archive`, or None. The book's channel is the
        room's own record of it, so a book cannot claim a channel to get in."""
        wanted = {b["channel"]: b["access"] for b in manifest["room"]["books"] if b["archive"] == archive}
        if not wanted:
            return None
        row = next((r for r in self._rows(archive) if r.get("uuid") == book), None)
        ch = _channel(row) if row is not None else None
        return wanted.get(ch) if ch is not None else None

    def gate_stage(self, request: Request, archive: str, book: str):
        """`gate`, and the manifest must give the book `stage` access (the person consented to it)."""
        g = self.gate(request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        if g[2] != "stage" or self.staging is None:
            return _refuse(403, f"this app may read book {book} but was not given staging in it")
        return g

    def gate(self, request: Request, archive: str, book: str):
        """`(run, manifest, access)` when this run may read `book`, else a JSONResponse refusal. The refusal does
        not say whether the book exists: out of scope is out of scope."""
        got = self.run_of(request)
        if isinstance(got, JSONResponse):
            return got
        run, manifest = got
        access = self.scope(manifest, archive, book)
        if access is None:
            return _refuse(403, f"book {book} in {archive} is not one this app was given")
        return run, manifest, access

    # ── answers ────────────────────────────────────────────────────────────────────────────────────────────

    def whoami(self, run, manifest) -> dict:
        archives = sorted({b["archive"] for b in manifest["room"]["books"]})
        out = []
        for a in archives:
            try:
                addr = self.books.join.address(a) or None
            except Exception:  # noqa: BLE001 — not joined here: no identity to report
                addr = None
            out.append({"archive": a, "address": addr})
        return {"app": {"id": run.aid, "name": run._args[2], "version": run.version}, "archives": out}

    def scoped_books(self, manifest) -> list:
        out = []
        for b in manifest["room"]["books"]:
            row = next((r for r in self._rows(b["archive"]) if _channel(r) == b["channel"]), None)
            out.append({"archive": b["archive"], "channel": b["channel"], "access": b["access"],
                        "book": row["uuid"] if row else None, "label": row.get("label") if row else None,
                        "has_key": bool(row and row.get("has_key"))})
        return out


def _channel(row: dict) -> Optional[int]:
    """A `books()` row's channel as an int, or None: ONE normalisation for scope checks and the books listing."""
    v = row.get("channel")
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


async def _body(request: Request):
    """The JSON body, read AFTER the token and scope are checked (a refused caller learns nothing from validation)."""
    try:
        return await request.json()
    except ValueError:
        return None


def _index_response(r) -> Response:
    """The index's answer as it came (status and JSON body), so an app reading through the bridge sees the same
    404/405/421 an index client would and can fall back exactly as it would have."""
    ctype = r.headers.get("content-type") or "application/json"
    return Response(content=r.content, status_code=r.status_code, media_type=ctype.split(";")[0])


def mount_app_bridge(app: FastAPI, bridge: AppBridge) -> None:
    v1 = PREFIX + "v1"

    @app.get(v1 + "/whoami")
    def whoami(request: Request):
        got = bridge.run_of(request)
        if isinstance(got, JSONResponse):
            return got
        return bridge.whoami(*got)

    @app.get(v1 + "/books")
    def books(request: Request):
        got = bridge.run_of(request)
        if isinstance(got, JSONResponse):
            return got
        return {"books": bridge.scoped_books(got[1])}

    @app.get(v1 + "/archives/{archive}/books/{book}/head")
    def head(archive: str, book: str, request: Request):
        g = bridge.gate(request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        return bridge.books.head(archive, book)

    @app.get(v1 + "/archives/{archive}/books/{book}/index/{route}")
    def index_listing(archive: str, book: str, route: str, request: Request):
        g = bridge.gate(request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        if route not in INDEX_ROUTES:
            return _refuse(404, f"the bridge passes the index routes {', '.join(INDEX_ROUTES)} and resolve")
        params = {k: v for k, v in request.query_params.items() if k in INDEX_PARAMS}
        try:
            r = bridge.books.index_listing(archive, book, route, params)
        except Exception as e:  # noqa: BLE001 — transport: said as a gateway failure, never a 500
            return _refuse(502, f"index unreachable: {type(e).__name__}")
        return _index_response(r)

    @app.post(v1 + "/archives/{archive}/books/{book}/index/resolve")
    async def index_resolve(archive: str, book: str, request: Request):
        g = await run_in_threadpool(bridge.gate, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        body = await _body(request)
        paths = body.get("paths") if isinstance(body, dict) else None
        if (not isinstance(paths, list) or len(paths) > MAX_PATHS
                or not all(isinstance(p, str) and p.startswith("/") for p in paths)):
            return _refuse(400, f"paths must be a list of at most {MAX_PATHS} absolute paths")
        try:
            r = await run_in_threadpool(bridge.books.index_resolve, archive, book, paths)
        except Exception as e:  # noqa: BLE001
            return _refuse(502, f"index unreachable: {type(e).__name__}")
        return _index_response(r)

    @app.post(v1 + "/archives/{archive}/books/{book}/records")
    async def records(archive: str, book: str, request: Request):
        g = await run_in_threadpool(bridge.gate, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        body = await _body(request)
        kuris = body.get("kuris") if isinstance(body, dict) else None
        if not isinstance(kuris, list) or len(kuris) > MAX_KURIS or not all(_kuri_ok(k) for k in kuris):
            return _refuse(400, f"kuris must be a list of at most {MAX_KURIS} blake3:// content addresses")
        try:
            got = await run_in_threadpool(bridge.browse.read_records, archive, book, kuris)
        except JoinError as e:
            return _refuse(409, str(e))
        return {"records": got.get("records") or {}, "errors": got.get("errors") or {}}

    def _note(archive: str, book: str, **served) -> None:
        making = getattr(app.state, "making", None)
        if making is not None:
            making.note_served(archive, book, **served)          # what a project's check compares with (making.py)

    @app.get(v1 + "/archives/{archive}/books/{book}/object")
    def stored_object(archive: str, book: str, request: Request, kuri: str = ""):
        g = bridge.gate(request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        if not _kuri_ok(kuri):
            return _refuse(400, "kuri must be a blake3:// content address")
        try:
            data, unsealed = bridge.browse.stored_object(archive, book, kuri)
        except JoinError as e:
            return _refuse(409, str(e))
        if unsealed and data[:1] not in (b"{", b"["):          # a record or a folder list is not a file somebody made
            _note(archive, book, data=data, path=kuri)
        # `X-Mnem-Unsealed: 0` says the bytes are as stored: a cleartext folder or commit, OR a sealed object this
        # identity's key does not open. The app tells those apart; the room does not guess.
        return Response(content=data, media_type="application/octet-stream",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                                 "X-Mnem-Unsealed": "1" if unsealed else "0"})

    @app.get(v1 + "/archives/{archive}/books/{book}/bytes")
    def stored_bytes(archive: str, book: str, request: Request, path: str = "", kuri: str = ""):
        from .browse import ChunkedMedia, parse_range
        g = bridge.gate(request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        if kuri and not _kuri_ok(kuri):
            return _refuse(400, "kuri must be a blake3:// content address")
        try:
            if kuri:
                data, ctype = bridge.browse.read_kuri_bytes(archive, book, kuri, name_hint=path)
            elif path:
                data, ctype = bridge.browse.read_bytes(archive, book, path)
            else:
                return _refuse(400, "path or kuri is required")
        except JoinError as e:
            return _refuse(409, str(e))
        _note(archive, book, kuri=kuri, path=path, data=data)
        headers = {"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        size = data.size if isinstance(data, ChunkedMedia) else len(data)
        rng = parse_range(request.headers.get("range"), size)
        if rng == "unsatisfiable":
            headers["Content-Range"] = f"bytes */{size}"
            return Response(content=b"", status_code=416, headers=headers)
        if isinstance(data, ChunkedMedia):
            if rng:
                start, end = rng
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                headers["Content-Length"] = str(end + 1 - start)
                return StreamingResponse(data.iter_span(start, end + 1), status_code=206, media_type=ctype,
                                         headers=headers)
            headers["Content-Length"] = str(size)
            return StreamingResponse(data.iter_all(), media_type=ctype, headers=headers)
        if rng:
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            return Response(content=data[start:end + 1], status_code=206, media_type=ctype, headers=headers)
        return Response(content=data, media_type=ctype, headers=headers)


# ── the write side (R2): stage, then ask the PERSON to push ────────────────────────────────────────────────────


def _too_big(request: Request, limit: int, slack: int = 1024 * 1024) -> Optional[JSONResponse]:
    """Refuse a body larger than `limit` (plus room for the multipart framing) BEFORE it is parsed or spooled. A
    request with no Content-Length (chunked) is refused too: the bridge takes sized bodies only."""
    try:
        n = int(request.headers.get("content-length") or "")
    except ValueError:
        return _refuse(411, "the bridge takes a body with a Content-Length")
    if n > limit + slack:
        return _refuse(413, f"at most {limit} bytes through the bridge")
    return None


def mount_app_bridge_writes(app: FastAPI, bridge: AppBridge) -> None:
    """The staging routes and push requests for apps given `stage` access (readingroom/app_pushes.py)."""
    v1 = PREFIX + "v1"
    base = v1 + "/archives/{archive}/books/{book}"

    async def _staged(fn, *a):
        try:
            return await run_in_threadpool(fn, *a)
        except JoinError as e:
            return _refuse(409, str(e))

    @app.post(base + "/stage/record")
    async def stage_record(archive: str, book: str, request: Request):
        g = await run_in_threadpool(bridge.gate_stage, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        too_big = _too_big(request, MAX_JSON, slack=0)
        if too_big:
            return too_big
        body = await _body(request)
        path = body.get("path") if isinstance(body, dict) else None
        record = body.get("record") if isinstance(body, dict) else None
        if not isinstance(path, str) or not isinstance(record, dict):
            return _refuse(400, "a record is {\"path\": \"/….yobj\", \"record\": {…}}")
        return await _staged(bridge.pushes.stage, g[0].aid, archive, book, path,
                             lambda: bridge.staging.edit_record(archive, book, path, record))

    @app.post(base + "/stage/file")
    async def stage_file(archive: str, book: str, request: Request):
        from .staging import PLAIN_FILE_MAX
        g = await run_in_threadpool(bridge.gate_stage, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        too_big = _too_big(request, PLAIN_FILE_MAX)
        if too_big:
            return too_big
        async with request.form() as form:
            path, up = form.get("path"), form.get("file")
            if not isinstance(path, str) or up is None or not hasattr(up, "read"):
                return _refuse(400, "a file is multipart: path, file")
            data = await up.read(PLAIN_FILE_MAX + 1)
        return await _staged(bridge.pushes.stage, g[0].aid, archive, book, path,
                             lambda: bridge.staging.stage_file(archive, book, path, data))

    @app.post(base + "/stage/blob")
    async def stage_blob(archive: str, book: str, request: Request):
        g = await run_in_threadpool(bridge.gate_stage, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        too_big = _too_big(request, MAX_BLOB)
        if too_big:
            return too_big
        async with request.form() as form:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                return _refuse(400, "a blob is multipart: file")
            data = await up.read(MAX_BLOB + 1)
        if len(data) > MAX_BLOB:
            return _refuse(413, f"a blob through the bridge is at most {MAX_BLOB} bytes for now")
        return await _staged(bridge.staging.put_blob, archive, book, data)

    @app.post(base + "/stage/delete")
    async def stage_delete(archive: str, book: str, request: Request):
        g = await run_in_threadpool(bridge.gate_stage, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        too_big = _too_big(request, MAX_JSON, slack=0)
        if too_big:
            return too_big
        body = await _body(request)
        path = body.get("path") if isinstance(body, dict) else None
        if not isinstance(path, str):
            return _refuse(400, "a delete is {\"path\": \"/…\"}")
        return await _staged(bridge.pushes.stage, g[0].aid, archive, book, path,
                             lambda: bridge.staging.delete(archive, book, path))

    @app.post(base + "/stage/unstage")
    async def stage_unstage(archive: str, book: str, request: Request):
        g = await run_in_threadpool(bridge.gate_stage, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        too_big = _too_big(request, MAX_JSON, slack=0)
        if too_big:
            return too_big
        body = await _body(request)
        path = body.get("path") if isinstance(body, dict) else None
        if not isinstance(path, str):
            return _refuse(400, "an unstage is {\"path\": \"/…\"}")
        return await _staged(bridge.pushes.unstage, g[0].aid, archive, book, path)

    @app.get(base + "/staged")
    def staged(archive: str, book: str, request: Request):
        g = bridge.gate_stage(request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        try:
            return {"rows": bridge.pushes.staged_rows(g[0].aid, archive, book)}      # the app's OWN rows only
        except JoinError as e:
            return _refuse(409, str(e))

    @app.post(base + "/pushes")
    async def file_push(archive: str, book: str, request: Request):
        from .app_pushes import public
        g = await run_in_threadpool(bridge.gate_stage, request, archive, book)
        if isinstance(g, JSONResponse):
            return g
        too_big = _too_big(request, MAX_JSON, slack=0)
        if too_big:
            return too_big
        run, _manifest, _access = g
        body = await _body(request)
        body = body if isinstance(body, dict) else {}
        try:
            rec = await run_in_threadpool(lambda: bridge.pushes.file(
                aid=run.aid, app_name=run._args[2], archive=archive, book=book, paths=body.get("paths"),
                message=body.get("message")))
        except JoinError as e:
            return _refuse(409, str(e))
        return {**public(rec), "push_id": rec["id"],
                "confirm_url": f"{bridge.apphost.room_url}/apps/push/{rec['id']}"}

    @app.get(v1 + "/pushes/{pid}")
    def push_status(pid: str, request: Request):
        from .app_pushes import public
        got = bridge.run_of(request)
        if isinstance(got, JSONResponse):
            return got
        rec = bridge.pushes.store.get(pid) if bridge.pushes is not None else None
        if rec is None or rec["aid"] != got[0].aid:
            return _refuse(404, "no such push request from this app")
        return public(rec)


def mount_push_pages(app: FastAPI, pushes) -> None:
    """The PERSON's side, on the room's own origin (the room's same-origin guard applies to the writes):
    the confirm page, and confirm / cancel."""
    from fastapi.responses import HTMLResponse

    def _card(archive: str, book: str, app_name: str):
        targets = getattr(app.state, "targets", None)
        if targets is None:
            return None
        try:
            return targets.card(archive, book, action=f"push what {app_name} staged")
        except Exception:  # noqa: BLE001 — the page still works; the card is the guard rail
            return None

    @app.get("/apps/push/{pid}", response_class=HTMLResponse)
    def confirm_page(pid: str):
        rec = pushes.store.get(pid)
        if rec is None:
            return HTMLResponse("<p>No such push request.</p>", status_code=404)
        return app.state.render("app_push.html", pid=pid, push=rec,
                                card=_card(rec["archive"], rec["book"], rec["app"]))

    @app.get("/api/app-pushes")
    def list_pending():
        from .app_pushes import public
        return {"pushes": [public(r) for r in pushes.store.pending()]}

    @app.get("/api/app-pushes/{pid}")
    def view(pid: str):
        try:
            return pushes.view(pid)
        except KeyError:
            return _refuse(404, "no such push request")

    @app.get("/api/app-pushes/{pid}/changes/{index}")
    def pinned(pid: str, index: int):
        """One change's PINNED content (the bytes the request would push), as text when it is small UTF-8."""
        browse = getattr(app.state, "app_bridge_browse", None)
        try:
            change, text, size = pushes.pinned_content(pid, index, browse)
        except KeyError:
            return _refuse(404, "no such change")
        except JoinError as e:
            return _refuse(409, str(e))
        return JSONResponse({**change, "text": text, "size": size}, headers={"Cache-Control": "no-store"})

    @app.post("/api/app-pushes/{pid}/confirm")
    def confirm(pid: str):
        try:
            return pushes.confirm(pid)
        except KeyError:
            return _refuse(404, "no such push request")
        except JoinError as e:
            return _refuse(409, str(e))

    @app.post("/api/app-pushes/{pid}/cancel")
    def cancel(pid: str):
        try:
            return pushes.cancel(pid)
        except KeyError:
            return _refuse(404, "no such push request")
        except JoinError as e:
            return _refuse(409, str(e))
