"""Staging routes: upload, edit, delete, unstage, message, the review payload,
approve-and-push, and the commit view."""
from __future__ import annotations

import json

import os
import re
import tempfile

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .session import JoinError
from .staging import NoFee, CHUNK_THRESHOLD, GROUP_MAX, PLAIN_FILE_MAX, StagingService, UnlinkedItems, WaitingTargets, record_dest

#: Uploads larger than this are streamed to disk and sealed from there (never read into memory).
STREAM_THRESHOLD = CHUNK_THRESHOLD
_SPOOL_PIECE = 8 * 1024 * 1024


_EXT = re.compile(r"^\.[A-Za-z0-9]{1,10}$")


async def _spool_to_disk(file: UploadFile) -> str:
    """Copy an upload to a file of the room's own, 8 MiB at a time, and return its path. The web server has
    already spooled the body to a temporary file; reading it back in pieces keeps memory flat.

    The file lives in a FRESH private folder (`mkdtemp`, mode 0700) made for this upload alone: a shared,
    predictable folder under /tmp would let another local user swap the file for a symlink to a secret
    between the copy and the seal. It keeps the upload's extension (when it is a plain one) so the media
    probe can use it, never the name."""
    ext = os.path.splitext(file.filename or "")[1]
    where = tempfile.mkdtemp(prefix="reading-room-upload-")
    fd, path = tempfile.mkstemp(prefix="upload-", suffix=ext if _EXT.match(ext or "") else "", dir=where)
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                piece = await file.read(_SPOOL_PIECE)
                if not piece:
                    break
                out.write(piece)
    except BaseException:
        _remove_spool(path)
        raise
    finally:
        await file.close()                     # the server's own spool goes now, not after the seal
    return path


def _remove_spool(path: str) -> None:
    """Remove a spooled upload and its private folder."""
    for gone in (lambda: os.unlink(path), lambda: os.rmdir(os.path.dirname(path))):
        try:
            gone()
        except OSError:
            pass


def _err(e: JoinError) -> JSONResponse:
    from .inbox_automation import ProcessorRecordRefused
    return JSONResponse(status_code=403 if isinstance(e, ProcessorRecordRefused) else 409, content={"error": str(e)})


def _no_processor_record(request: Request, paths=(), folders=()) -> None:
    """An inbox processor's call never stages, edits or unstages a processor record (`/agent/inbox-processor.yobj`) or its type doc
    (readingroom/inbox_automation.py, `refuse_processor_record_write`); the route answers 403."""
    from .inbox_automation import refuse_processor_record_write
    refuse_processor_record_write(getattr(request.state, "room_processor", None), paths, folders)


def mount_staging(app: FastAPI, svc: StagingService) -> None:
    @app.get("/review/{archive}/{book}", response_class=HTMLResponse)
    def review_page(archive: str, book: str) -> HTMLResponse:
        # THE TARGET first (target.py): the push sheet names the chain, channel, book and identity it signs for
        card = None
        targets = getattr(app.state, "targets", None)
        if targets is not None:
            try:
                card = targets.card(archive, book, action="push the staged batch")
            except Exception:  # noqa: BLE001 — the sheet still works; the card is the guard rail, not the road
                card = None
        return app.state.render("review.html", archive=archive, book=book, card=card)

    @app.post("/api/archives/{archive}/books/{book}/upload")
    async def upload(archive: str, book: str, request: Request, folder: str = Form("/files"),
                     file: UploadFile = File(...), keep_case: str = Form(""), derivatives: str = Form("")):
        # `derivatives`: newline-separated kuris from POST …/blob — only for a `.yobj` that holds them
        try:
            # the path the upload WOULD stage (an imported `.yobj` at its own name, any other file's record beside it),
            # and the raw join of what was sent; never the folder itself, so `/` and `/agent/` stay open
            dests = [f"{folder}/{file.filename or ''}"]
            try:
                dests.append(record_dest(folder, file.filename or "", keep_case.strip().lower() in
                                         ("1", "true", "yes", "on")))
            except JoinError:
                pass                                # the upload refuses that name itself
            _no_processor_record(request, paths=dests)
            keep = keep_case.strip().lower() in ("1", "true", "yes", "on")
            ders = [k.strip() for k in derivatives.split("\n") if k.strip()]
            name = file.filename or "upload.bin"
            if ders and not name.endswith(".yobj"):
                raise JoinError("`derivatives` go with a `.yobj` record that names those blobs")
            if not name.endswith(".yobj") and (file.size is None or file.size > STREAM_THRESHOLD):
                # A LARGE FILE NEVER COMES INTO MEMORY: it is copied from the server's spool to a file of the
                # room's own in pieces, sealed from there a chunk at a time, and its media probed in place.
                path = await _spool_to_disk(file)
                try:
                    return await run_in_threadpool(svc.upload_file, archive, book, folder, name, path,
                                                   keep_case=keep)
                finally:
                    _remove_spool(path)
            data = await file.read()
            return svc.upload(archive, book, folder, name, data, keep_case=keep, derivatives=ders or None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/file")
    async def stage_file(archive: str, book: str, path: str = Form(...), file: UploadFile = File(...)):
        """Stage ONE plain file at its EXACT path (a code book's files: `/worktrees/main/app.yaml`), added or
        replacing what is there — raw bytes, not a record. Pushed only when the batch is approved."""
        try:
            data = await file.read(PLAIN_FILE_MAX + 1)
            return await run_in_threadpool(svc.stage_file, archive, book, path, data)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/blob")
    async def blob(archive: str, book: str, file: UploadFile = File(...)):
        """Seal one file into the book's store BY ADDRESS (nothing staged) → {kuri, ypath, size,
        derivative_kuris}. A record then names the `ypath` and is uploaded with `derivatives`."""
        try:
            return svc.put_blob(archive, book, await file.read())
        except JoinError as e:
            return _err(e)

    def _no_constant(c):
        raise json.JSONDecodeError(f"{c} is not JSON", c, 0)

    @app.post("/api/archives/{archive}/books/{book}/blobs")
    async def blobs(archive: str, book: str, file: list[UploadFile] = File(...)):
        """`…/blob` for a GROUP, in one write: up to GROUP_MAX parts named `file` → {blobs: [{kuri, ypath, size,
        derivative_kuris}]}, in the order sent."""
        try:
            if len(file) > GROUP_MAX or sum(f.size or 0 for f in file) > CHUNK_THRESHOLD:
                raise JoinError(f"a group is at most {GROUP_MAX} files and {CHUNK_THRESHOLD} bytes in all")
            datas = [await f.read() for f in file]
            return {"blobs": await run_in_threadpool(svc.put_blobs, archive, book, datas)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/stage-records")
    async def stage_records(archive: str, book: str, request: Request):
        """Stage a GROUP of records, all or none. JSON {items: [{path, text, derivatives?}]}: `text` is the record's
        own bytes, `derivatives` the kuris `…/blob(s)` gave for what it holds → {staged: [{path, kuri}]}."""
        try:
            try:
                body = json.loads(await request.body())
                json.dumps(body, ensure_ascii=False).encode()          # (a lone surrogate is text no file can hold)
            except ValueError:
                body = None
            items = body.get("items") if isinstance(body, dict) else None
            if not isinstance(items, list) or not all(
                    isinstance(i, dict) and set(i) <= {"path", "text", "derivatives"}
                    and isinstance(i.get("path"), str) and i["path"].startswith("/") and isinstance(i.get("text"), str)
                    and isinstance(i.get("derivatives") or [], list)
                    and all(isinstance(k, str) for k in i.get("derivatives") or []) for i in items):
                raise JoinError("send {items: [{path, text, derivatives?}]}")
            _no_processor_record(request, paths=[i["path"] for i in items])
            return {"staged": await run_in_threadpool(svc.stage_records, archive, book, [
                {"path": i["path"], "data": i["text"].encode(), "derivatives": i.get("derivatives")} for i in items])}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/types")
    def types(archive: str, book: str, name: str = Form(...), doc: str = Form(...)):
        """File a book-local type doc at /.ytypes/<name>.ytype (skipped if that version or newer is there)."""
        try:
            return svc.stage_type(archive, book, name, json.loads(doc, parse_constant=_no_constant))
        except json.JSONDecodeError as e:
            return _err(JoinError(f"doc is not valid JSON: {e}"))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/edit")
    def edit(archive: str, book: str, request: Request, path: str = Form(...), record: str = Form(...)):
        try:
            _no_processor_record(request, paths=[path])
            return svc.edit_record(archive, book, path, json.loads(record))
        except json.JSONDecodeError as e:
            return _err(JoinError(f"record is not valid JSON: {e}"))
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/delete")
    def delete(archive: str, book: str, path: str = Form(...)):
        try:
            return svc.delete(archive, book, path)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/move")
    def move(archive: str, book: str, src: str = Form(...), dst: str = Form(...)):
        # a POST like every writer here: the app's origin guard (server.local_origin_only) refuses it
        # without a same-origin signal
        try:
            return svc.move(archive, book, src, dst)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/copy")
    def copy(archive: str, book: str, src: str = Form(...), dst: str = Form(...)):
        """Stage a record (or a folder of them) at a second path, pointing at the same sealed blobs —
        nothing re-uploaded, the original kept. How one video is filed under a theme."""
        try:
            return svc.move(archive, book, src, dst, copy=True)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/unstage")
    def unstage(archive: str, book: str, request: Request, path: str = Form(...)):
        try:
            _no_processor_record(request, folders=[path])
            return svc.unstage(archive, book, path)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/unstage-all")
    def unstage_all(archive: str, book: str, prefix: str = Form(""), all: str = Form(""),
                    expect_count: str = Form("")):
        """Unstage a whole folder (`prefix`), or the whole batch (`all=yes`), in one call. `expect_count`
        guards against discarding a batch that changed since it was looked at."""
        try:
            count = int(expect_count) if expect_count.strip() else None
        except ValueError:
            return _err(JoinError("expect_count must be a whole number"))
        try:
            return svc.unstage_many(archive, book, prefix, everything=all.strip().lower() == "yes",
                                    expect_count=count)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/message")
    # `Form("")` rather than `Form(...)`: an empty message is a DISCARD, not a missing field — the
    # abort button posts it to clear the persisted note, and a required field would refuse that.
    def message(archive: str, book: str, message: str = Form("")):
        try:
            return svc.set_message(archive, book, message)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/pending")
    def pending(archive: str, book: str):
        try:
            return svc.pending(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/staged")
    def staged(archive: str, book: str, path: str):
        """One staged row's CONTENT (and, for a modified row, its diff against the head) — what the review
        sheet shows so an approval is given knowing what it signs. A reader like `/pending`: the app's Host
        guard applies, and the bytes never reach a log."""
        try:
            return JSONResponse(content=svc.staged_content(archive, book, path),
                                headers={"Cache-Control": "no-store"})
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/approve")
    def approve(archive: str, book: str, request: Request, message: str = Form(""), expect_paths: str = Form(""),
                identity: str = Form(""), expect_required: str = Form(""), confirm_unlinked: str = Form("")):
        # THE SECOND CONFIRMATION IS THE PERSON'S: a call from an inbox processor (its token, resolved by the room's
        # guard) never sends it (docs/agent-inbox-processors-design.md §5)
        if confirm_unlinked.strip() and getattr(request.state, "room_processor", None):
            return JSONResponse(status_code=403, content={
                "error": "confirm_unlinked is the person's second confirmation, never an inbox processor's: leave the "
                         "batch staged and mark the task needs_person"})
        if getattr(request.state, "room_processor", None):
            try:
                app.state.machine_mail.check_processor_push(archive, book)
            except JoinError as e:
                return JSONResponse(status_code=403, content={"error": str(e)})
        # `confirm_unlinked` (one path per line): the SECOND confirmation for items with no edges (E3's soft gate,
        # staging.approve). Without it a batch holding such items answers 409 with `needs: confirm_unlinked`.
        try:
            # a caller that says its review is REQUIRED (ops/converse.py) never has an empty one read as "no
            # review": absent stays the CLI lane's "approve the log as it stands", present-but-empty refuses
            if expect_required.strip().lower() in ("1", "true", "yes", "on") and not expect_paths.strip():
                raise JoinError("an empty review (no paths named) approves nothing — nothing was pushed")
            return svc.approve(archive, book, message or None,
                               expect_paths.split("\n") if expect_paths.strip() else None,
                               expect_identity=identity or None,
                               confirm_unlinked=[p for p in confirm_unlinked.split("\n") if p.strip()] or None)
        except (UnlinkedItems, WaitingTargets, NoFee) as e:      # `needs: confirm_unlinked` / `waiting_targets`; `reason: chain_fee`
            return JSONResponse(status_code=409, content=e.payload())
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/commit/{kuri:path}")
    def commit_view(archive: str, book: str, kuri: str):
        try:
            return svc.commit_view(archive, book, kuri)
        except JoinError as e:
            return _err(e)
