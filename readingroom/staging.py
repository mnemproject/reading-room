"""Staging: upload / edit / delete buffered on the shallow worktree, reviewed as a
commit summary (simple + advanced), pushed only on the user's approval — signed by the
user's own key.

The mechanics are kilai's, verbatim: `stage`/`stage_delete` buffer intent in the
`ActionLog` (blobs already durable in origin at stage time), the log + message persist
across restarts through ops/kilai.py's own helpers, and `push_shallow(signer=…)` lands
the whole batch as ONE delta commit whose yObj carries the user's signature. Uploads
follow the archivist PRESERVATION MODEL: the bytes (and a thumbnail for images) go to
the content store BY ADDRESS — `KilaiLocal.put_blob`, write-through to origin — and the
folder holds ONE yObj (`content.leaf.build_media_leaf`, ytype from `media_meta.classify`,
facts from `extract`) whose `source.ypath` / `thumbnail.ypath` name those blobs. No
content leaf, no thumbnail leaf, no date shard: a folder is records, and a record is
what a folder counts. The record's `derivative_kuris` ride its add, so the anchor
attests the bytes it points at.
"""
from __future__ import annotations

import io
import json
import mimetypes
import os
import re
from datetime import datetime, timezone
from typing import Optional

from . import archivist
from .books import BookService
from .session import JoinError, _call


#: A file larger than this goes to the store as a CHUNKED blob (`KilaiLocal.put_stream`): one sealed
#: chunk per write, the manifest last, rather than ONE sealed blob in ONE write-through request — which
#: a 613 MB video could not finish inside the store client's write timeout. The manifest's kuri is the
#: file's address (what `source.ypath` names); every chunk kuri and the manifest ride the record's add
#: as derivatives. Module-level so tests can lower it.
CHUNK_THRESHOLD = 32 * 1024 * 1024


#: A still larger than this gets no thumbnail on the streamed path (making one reads the picture whole).
LARGE_THUMBNAIL_MAX = 64 * 1024 * 1024

#: Chunks of one file sealed and written at once (`KilaiLocal.put_stream`'s `in_flight`), as mnemdrive does.
SEAL_IN_FLIGHT = 4


#: The review sheet shows at most this many characters of a staged text file (with a note when cut), and
#: diffs at most DIFF_LIMIT bytes of each side. Module-level so tests can lower them.
TEXT_LIMIT = 200_000
DIFF_LIMIT = 1_000_000
#: A diff longer than this many lines is cut, with a closing note line.
DIFF_LINES = 4000

_TEXT_MIMES = ("application/json", "application/xml", "application/yaml", "application/x-yaml",
               "application/javascript", "application/toml", "application/x-sh", "image/svg+xml")
_TEXT_EXTS = (".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml", ".vtt", ".srt",
              ".py", ".js", ".ts", ".html", ".css", ".xml", ".yobj", ".ytype", ".sh", ".ini", ".cfg", ".log")


def _looks_textual(mime: str, name: str, head: bytes) -> bool:
    """Text when the type or extension says so and the bytes agree (no NUL), or when an untyped blob is clean
    UTF-8. An SVG is text here: shown as its source, never rendered (it can carry script)."""
    if b"\x00" in head[:8192]:
        return False
    if mime.startswith("text/") or mime in _TEXT_MIMES or name.lower().endswith(_TEXT_EXTS):
        return True
    if mime != "application/octet-stream":
        return False
    try:
        head[:8192].decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start >= len(head[:8192]) - 3          # only a multibyte char cut at the sample's edge


def _pretty(obj) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False)


def _line_diff(old: str, new: str, old_name: str, new_name: str) -> list:
    """A unified line diff (3 lines of context), capped at DIFF_LINES with a closing note."""
    import difflib
    lines = [ln.rstrip("\n") for ln in difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=old_name, tofile=new_name, n=3)]
    if len(lines) > DIFF_LINES:
        lines = lines[:DIFF_LINES] + [f"… diff cut at {DIFF_LINES} lines"]
    return lines


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_URL_KEEP = set("abcdefghijklmnopqrstuvwxyz0123456789._-")


_LOCAL_PATH_KEYS = frozenset({"filename", "file", "path", "url"})
_LOCAL_ROOTS = ("/var/folders", "/tmp", "/private/var", "/private/tmp", "/Users/", "/home/", "/root/", "/Volumes/")


def _scrub_local_paths(obj):
    """Defence in depth on the way into a record: nothing that names THIS MACHINE may be filed. ffprobe's
    `format.filename` (the temp file's absolute path) reached `extracted_metadata` of an anchored record
    (2026-09-11); the archivist's extractor scrubs at the source now, and the room refuses to depend on
    every extractor doing so — a key that names a file/path, or a string under a temp/user root, is dropped."""
    import tempfile
    roots = tuple({*_LOCAL_ROOTS, tempfile.gettempdir().rstrip("/")})
    if isinstance(obj, dict):
        return {k: _scrub_local_paths(v) for k, v in obj.items()
                if str(k).lower() not in _LOCAL_PATH_KEYS and not (isinstance(v, str) and v.startswith(roots))}
    if isinstance(obj, list):
        return [_scrub_local_paths(v) for v in obj if not (isinstance(v, str) and v.startswith(roots))]
    return obj


def url_name(segment: str, keep_case: bool = False) -> str:
    """A URL-FRIENDLY path segment from whatever the operator typed or their OS named a file.

    A path in this room is a URL, a kuri-scan link, an `x:ui` lookup, a history row and a `source.ypath`
    someone will paste — and "kuri-1 copy.jpg" survives none of those unmangled ("%20", a shell quoting
    puzzle, a broken markdown link). So the SEGMENT is normalized once, at the door: accents folded to
    their base letters (NFKD), lowercased, WHITESPACE → `-` (a word boundary survives as a dash), every
    other character outside `[a-z0-9._-]` REMOVED; runs of `.`/`-`/`_` collapse to one, leading/trailing
    `.`/`-`/`_` are dropped. The operator's original name
    is kept where it belongs — the record's `label` — so nothing is lost; only the address is tidy. A name
    that normalizes to nothing is refused rather than becoming `-`.

    `keep_case`: everything above EXCEPT the lowercasing. For a segment that is an IDENTIFIER, where case is
    part of the name (a YouTube id such as `dQw4w9WgXcQ`, an Instagram shortcode): lowercased, it no longer names the
    thing, and two ids differing only in case would share a folder. Asked for by the filer, never guessed. A
    name that differs from an existing sibling ONLY in case is refused at upload (`StagingService`), because a
    case-insensitive disk (macOS, Windows) would fold the two into one on download."""
    import unicodedata
    folded = unicodedata.normalize("NFKD", str(segment or ""))
    ascii_ = "".join(ch for ch in folded if not unicodedata.combining(ch))
    if not keep_case:
        ascii_ = ascii_.lower()
    out: list = []
    for ch in ascii_:
        if ch.isspace():
            ch = "-"                                   # a space becomes a dash: "kuri-1 copy" → "kuri-1-copy"
        if ch not in _URL_KEEP and not (keep_case and "A" <= ch <= "Z"):
            continue                                   # every other special character is removed
        if ch in "._-" and out and out[-1] in "._-":
            if ch == "." :
                out[-1] = "."                          # an extension boundary wins over a dash/underscore
            continue
        out.append(ch)
    name = "".join(out).strip("._-")
    if not name:
        raise JoinError(f"{segment!r} normalizes to nothing URL-friendly — give it a name with letters or digits")
    return name


def record_dest(folder: str, filename: str, keep_case: bool = False) -> str:
    """Where an upload's RECORD goes: `/<folder>/<filename>.yobj` — the folder the operator chose, no date
    shard, every segment URL-friendly (`url_name`). Sharding is a codebook rule for leaves that ARE content;
    here the content is in the store by address and the folder holds only records, so a shard would bury
    the record under a date nobody navigates by. `.yobj` is appended unless the name already carries it
    (an import IS a record)."""
    base = _folder_base(folder, keep_case)
    raw = os.path.basename(filename).replace("\\", "_")
    if not raw or raw.startswith("."):
        raise JoinError("a filename is required (and it may not start with a dot)")
    is_record = raw.endswith(".yobj")
    name = url_name(raw[:-5] if is_record else raw, keep_case)
    return f"{base}/{name}.yobj"


PLAIN_FILE_MAX = 32 * 1024 * 1024
_SEGMENT_OK = re.compile(r"[A-Za-z0-9._@+=-]+")
_WORKTREE = re.compile(r"/worktrees/[A-Za-z0-9._@+=-]+/")


def plain_file_path(path: str) -> str:
    """The exact book path a PLAIN file is staged at (`stage_file`): a file in a code book's working copy,
    `/worktrees/<branch>/…`, a leaf of raw bytes at its own path as kilai's `file` writes it. Refused: anything
    outside a worktree, an empty / `.` / `..` segment, a character outside a conservative set (no control
    characters: every segment must match whole), a `.git` segment in any case (git's own rule: a checkout
    must never be handed git configuration), and a `.yobj` in any case (a record goes through upload or edit,
    where it is validated)."""
    p = path or ""                                       # taken as given: no whitespace is trimmed away
    if not p.startswith("/") or p.endswith("/") or len(p) > 1024:
        raise JoinError("a plain file's path is absolute, names a file, and is at most 1024 characters")
    segs = p[1:].split("/")
    for s in segs:
        if s in ("", ".", "..") or not _SEGMENT_OK.fullmatch(s):
            raise JoinError(f"{p!r}: every segment is a plain name (letters, digits, . _ @ + = -), never empty, . or ..")
        if s.lower() == ".git":
            raise JoinError(f"{p}: a .git folder is never written into a working copy")
    if not _WORKTREE.match(p) or len(segs) < 3:
        raise JoinError(f"{p}: plain files are a code book's working copy, under /worktrees/<branch>/")
    if p.lower().endswith(".yobj"):
        raise JoinError(f"{p} is a record: upload or edit it, where it is validated against its type")
    return p


def _folder_base(folder: str, keep_case: bool = False) -> str:
    raw = folder.strip("/")
    segs = [seg for seg in raw.split("/")] if raw else []
    if not segs:
        segs = ["files"]
    if any(seg in ("", ".", "..") or any(c < " " for c in seg) for seg in segs):
        raise JoinError("folder must be a simple path — no empty, '.' or '..' segments "
                        "(an anchored path with them can never be resolved again)")
    return "/" + "/".join(url_name(seg, keep_case) for seg in segs)


class StagingService:
    def __init__(self, books: BookService):
        self.books = books
        # callables (archive, book) that may refuse an approve with a JoinError: a lane that keeps its own staged
        # work in a book (the NFT mint signs chain calls BEFORE its commit) says "not through the plain push"
        self.approve_guards: list = []

    # ------------------------------------------------------------- plumbing

    def _kilai_ops(self):
        return archivist.ops_module("kilai")

    def stage_lock(self, archive: str, book: str):
        """The per-book staging lock (re-entrant): every read-modify-write over the pending
        log holds it — two tabs adding edges must serialize, never silently lose one."""
        return self.books._build_lock(("stage", archive, book))

    def pinned_root(self, archive: str, book: str):
        """Read the book's anchored root from the chain ONCE and answer every root read with it until the block
        ends. Hold the stage lock around it. For a batch of new records (a sheet of QR cards): each record's
        checks (is the path free, is a card locked, its previous version, its type) read the root again, and on a
        slow chain node that was ~5 chain reads per card, about a minute for 8 cards. Pinned, the whole sheet sees
        one consistent tree; the push still compares against the live chain, so nothing lands on a stale base.
        Re-entrant: an inner pin keeps the outer one's root."""
        from contextlib import contextmanager

        @contextmanager
        def pin():
            kl, _ = self._kl(archive, book)
            if "_origin_root" in vars(kl):          # already pinned by an outer block
                yield kl._origin_root()
                return
            root = kl._origin_root()
            kl._origin_root = lambda: root
            try:
                yield root
            finally:
                del kl._origin_root
        return pin()

    @staticmethod
    def _canonical(path: str, what: str, *, folder_ok: bool = False) -> str:
        """A write path in ONE spelling: absolute, with no empty, `.` or `..` segment and no control character
        (one trailing `/` is dropped where the caller allows it). Refused, never normalised: `/a/./b` is not `/a/b` to
        every check that reads the path, so a gate keyed on the canonical form could be walked around."""
        raw = path if isinstance(path, str) else ""
        body = raw[1:] if raw.startswith("/") else raw
        if folder_ok and body.endswith("/"):
            body = body[:-1]
        segs = body.split("/") if body else []
        if not segs or any(seg in ("", ".", "..") or any(ord(c) < 32 or ord(c) == 127 for c in seg)
                           for seg in segs):
            raise JoinError(f"the {what} must be a simple path — no empty, '.' or '..' segments: {path!r}")
        return "/" + "/".join(segs)

    def _refuse_locked_card(self, archive: str, book: str, path: str) -> None:
        """A LOCKED QR card's folder is final (readingroom/qrcard.py): nothing at or under it may be staged."""
        from .qrcard import refuse_if_locked
        refuse_if_locked(self, archive, book, path)

    @staticmethod
    def _refuse_qrcards_case(path: str) -> None:
        """`/QRCARDS/…` (any case but exactly `qrcards`) is the cards' folder on a case-insensitive disk."""
        from .qrcard import refuse_case_variant
        refuse_case_variant(path)

    def _dep_dir(self, archive: str, book: str) -> str:
        return os.path.join(self.books.join.workspace(archive), "worktrees", book)

    def _kl(self, archive: str, book: str):
        kl, signer = self.books.worktree(archive, book)
        # restore buffered intent across restarts — the CLI's own persistence
        if not kl.pending_log.actions:
            kl.pending_log = self._kilai_ops().load_pending_log(self._dep_dir(archive, book))
        return kl, signer

    def _save(self, archive: str, book: str, kl) -> None:
        self._kilai_ops().save_pending_log(self._dep_dir(archive, book), kl.pending_log)

    # ------------------------------------------------------------------ verbs

    def upload(self, archive: str, book: str, folder: str, filename: str,
               data: bytes, keep_case: bool = False, derivatives: Optional[list] = None) -> dict:
        """Stage the content leaf + its companion metadata yObj (+ a thumbnail for images
        when ffmpeg is present) into one shard bucket. Nothing anchors until approval."""
        with self.stage_lock(archive, book):
            return self._upload_locked(archive, book, folder, filename, data, keep_case, derivatives)


    def upload_file(self, archive: str, book: str, folder: str, filename: str, path: str,
                    keep_case: bool = False) -> dict:
        """`upload` for a file ALREADY ON DISK (a large upload, spooled there by the route): it is never read
        into memory. Sealed from the file a chunk at a time (several in flight), its record DECLARES the
        chunked layout (docs/flat-commit-fee-plan.md), and video/audio are probed in place."""
        with self.stage_lock(archive, book):
            return self._upload_file_locked(archive, book, folder, filename, path, keep_case)

    def stage_file(self, archive: str, book: str, path: str, data: bytes) -> dict:
        """Stage ONE plain file at its exact book path — added, or replacing the FILE that is there — as a leaf
        of raw bytes, the way kilai's `file` edits a code book (`/worktrees/<branch>/…`). Buffered like every
        other staged change: nothing reaches the chain until the person approves the batch. Refused at the
        door, never at approve: a path where a folder is (anchored, or one a staged file would make), and a
        path under a file (anchored and not staged away, or staged) — a tree may not hold both."""
        from content import navigate
        from content.action_log import ADD, DELETE
        dest = plain_file_path(path)
        self._refuse_qrcards_case(dest)
        self._refuse_locked_card(archive, book, dest)
        if len(data) > PLAIN_FILE_MAX:
            raise JoinError(f"{dest}: a plain file is staged whole, at most {PLAIN_FILE_MAX} bytes")
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            staged: dict = {}
            for a in kl.pending_log.actions:              # the log's net intent per path (last wins)
                staged[a.path] = getattr(a, "kind", "")
            parts = dest.strip("/").split("/")
            for i in range(1, len(parts)):
                anc = "/" + "/".join(parts[:i])
                if staged.get(anc) == ADD:
                    raise JoinError(f"{dest} can't exist: {anc} is a staged file, not a folder")
            for p, kind in staged.items():
                if kind == ADD and p.startswith(dest + "/"):
                    raise JoinError(f"{dest} can't be a file: {p} is staged under it")
            root = kl._origin_root()
            if root:
                kind, _k, hit = _call(navigate.classify, kl._proxy_store(), root, dest, cache={})
                if kind == "folder":
                    raise JoinError(f"{dest} is a folder; a file can't replace it")
                if kind == "under_leaf" and staged.get(hit) != DELETE:
                    raise JoinError(f"{dest} can't exist: {hit} is a file, not a folder")
            clash = self._case_clash(archive, book, kl, dest, strict=False)
            if clash:
                raise JoinError(f"{dest} differs only in case from {clash}, which is already here")
            kuri = _call(kl.stage, dest, data, recorded_at=_now())
            self._save(archive, book, kl)
            return {"paths": [dest], "kuri": kuri, "size": len(data)}

    def _upload_file_locked(self, archive: str, book: str, folder: str, filename: str, path: str,
                            keep_case: bool) -> dict:
        from content import media_meta
        from content.files import ypath_for
        from content.leaf import build_document_leaf, build_media_leaf
        from content.tree import canonical_json
        kl, _ = self._kl(archive, book)
        now = _now()
        dest = record_dest(folder, filename, keep_case)
        self._refuse_qrcards_case(dest)
        self._refuse_locked_card(archive, book, dest)
        clash = self._case_clash(archive, book, kl, dest, strict=keep_case)
        if clash:
            raise JoinError(f"{dest} differs only in case from {clash}, which is already here. On a case-insensitive "
                            "disk they would be one file; rename one, or file into the existing name")
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        name = os.path.basename(filename)
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            put = _call(kl.put_stream, f, size_hint=size, in_flight=SEAL_IN_FLIGHT)
        if int(put["size"]) != size:
            raise JoinError(f"{name}: sealed {put['size']} bytes of a {size}-byte file — nothing was staged")
        media_kuri = put["kuri"]
        derivatives = list(put["derivative_kuris"])
        chunked = {"chunks": int(put["chunks"]), "size": int(put["size"])}
        facts: dict = {}
        if mime.startswith("image/") and size > LARGE_THUMBNAIL_MAX:
            # a still is read WHOLE to extract and to thumbnail it; above this size that is the in-memory
            # processing this path exists to avoid, so it is filed as a document and says why
            facts = {"extraction_note": f"a still over {LARGE_THUMBNAIL_MAX // (1024 * 1024)} MiB is not "
                                        f"read whole for its metadata or a thumbnail"}
        elif media_meta.extraction_available(mime):
            try:
                facts = media_meta.extract_path(os.path.abspath(path), mime)
            except media_meta.MetadataExtractionError as e:
                facts = {"extraction_note": str(e)}
        thumb_kuri = None
        held_bytes = size
        if mime.startswith("image/") and media_meta.thumbnail_available() and size <= LARGE_THUMBNAIL_MAX:
            try:
                with open(path, "rb") as f:
                    thumb = media_meta.make_thumbnail(f.read(), mime)
                thumb_kuri = _call(kl.put_blob, thumb)
                derivatives.append(thumb_kuri)
                held_bytes += len(thumb)
            except media_meta.MetadataExtractionError as e:
                facts.setdefault("extraction_note", str(e))
        extracted = _scrub_local_paths(dict(facts.get("extracted_metadata") or {}))
        if facts.get("extraction_note"):
            extracted["extraction_note"] = facts["extraction_note"]
        extracted["uploaded_at"] = now
        extracted["uploaded_via"] = "reading room"
        description = f"{media_meta.classify(mime).strip('/').split('/')[-1]} uploaded via the Reading Room"
        try:
            record = build_media_leaf(book, media_kuri, mime_type=mime, size=size,
                                      dimensions=facts.get("dimensions"), duration=facts.get("duration"),
                                      extracted_metadata=extracted,
                                      thumbnail=ypath_for(book, thumb_kuri) if thumb_kuri else None,
                                      label=name, description=description, chunked=chunked)
        except Exception:  # noqa: BLE001 — YObjValidationError: the concrete type's needs are unmet
            record = build_document_leaf(book, media_kuri, mime_type=mime, label=name,
                                         description=description + " (document: the media type's "
                                                     "required extraction was unavailable)", chunked=chunked)
            record["extracted_metadata"] = extracted
            if thumb_kuri:
                record["thumbnail"] = {"ypath": ypath_for(book, thumb_kuri)}
        _call(kl.stage_record, dest, canonical_json(record).encode(), recorded_at=now,
              derivative_kuris=derivatives, derivative_bytes=held_bytes)
        self._save(archive, book, kl)
        stored = self._staged_record(kl, kl.pending_log.actions[-1].content_kuri)
        return {"paths": [dest], "companion": stored, "record": stored,
                "media_kuri": media_kuri, "thumbnail_kuri": thumb_kuri,
                "derivative_kuris": derivatives, "chunked": True,
                "normalized_name": os.path.basename(dest)[:-5], "original_name": name}

    def _case_clash(self, archive: str, book: str, kl, dest: str, *, strict: bool,
                    ignore: Optional[str] = None) -> Optional[str]:
        """The existing path, if any, that differs from `dest` ONLY in case at some segment — anchored
        (from the index) or staged (from the pending log). On a case-insensitive disk the two would fold into
        one on download, and as names they would be two things that read as one. `strict`: an index that
        can't answer refuses (a keep-case upload introduces mixed case, so it must be checked); otherwise
        the check is skipped and the result says so. `ignore`: a path (and everything under it) that is on
        its way out — a move's source — so a case-only rename is not refused for clashing with itself."""
        from .browse import BrowseService
        segs = dest.strip("/").split("/")
        staged = {a.path for a in kl.pending_log.actions}
        browse = BrowseService(self.books)
        for i in range(len(segs)):
            parent = "/" + "/".join(segs[:i])
            mine = parent.rstrip("/") + "/" + segs[i]
            names = set()
            for p in staged:                                # each staged path's name at THIS depth, same parent
                parts = p.strip("/").split("/")
                if len(parts) > i and parts[:i] == segs[:i]:
                    names.add("/" + "/".join(parts[:i + 1]))
            try:
                listing = browse.list_folder(archive, book, parent if parent != "/" else "/", limit=1000)
                names |= {e.get("path", "").rstrip("/") for e in listing.get("entries") or []}
            except JoinError:
                if strict:
                    raise JoinError("can't check this name against the folder (the index did not answer); a "
                                    "keep-case upload is refused rather than risk a name that differs only in case")
            for other in names:
                o = other.rstrip("/")
                if ignore and (o == ignore or o.startswith(ignore.rstrip("/") + "/")):
                    continue
                if o != mine and o.casefold() == mine.casefold():
                    return o
        return None

    def _upload_locked(self, archive: str, book: str, folder: str, filename: str,
                       data: bytes, keep_case: bool = False, derivatives: Optional[list] = None) -> dict:
        from content import media_meta
        from content.files import ypath_for
        from content.leaf import build_document_leaf, build_media_leaf
        from content.tree import canonical_json
        kl, _ = self._kl(archive, book)
        now = _now()
        dest = record_dest(folder, filename, keep_case)
        self._refuse_qrcards_case(dest)
        self._refuse_locked_card(archive, book, dest)
        clash = self._case_clash(archive, book, kl, dest, strict=keep_case)
        if clash:
            raise JoinError(f"{dest} differs only in case from {clash}, which is already here. On a case-insensitive "
                            "disk they would be one file; rename one, or file into the existing name")
        if filename.endswith(".yobj"):
            # an uploaded `.yobj` IS a record (an import): it stages at its own path and kilai's gate
            # validates it against its ytype (book-local first, then yettagam); invalid bytes are a
            # refusal, never sealed
            if derivatives:
                # a record that HOLDS files by address: every blob (and chunk) it names rides the add
                kuris, held = self._expand_derivatives(archive, book, derivatives)
                _call(kl.stage_record, dest, data, recorded_at=now, derivative_kuris=kuris, derivative_bytes=held)
            else:
                _call(kl.stage, dest, data, recorded_at=now)
            self._save(archive, book, kl)
            record = self._staged_record(kl, kl.pending_log.actions[-1].content_kuri)
            return {"paths": [dest], "companion": record, "record": record}

        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        name = os.path.basename(filename)             # the operator's name, kept as the record's label
        # 1 · THE BYTES, BY ADDRESS. Sealed with the book key and stored write-through to origin, durable
        #     before any anchor; the record below names them and the anchor attests them. Nothing is put
        #     at a tree path — the folder will hold the record and nothing else.
        #     Over CHUNK_THRESHOLD the bytes go as a chunked blob: the manifest's kuri is the address the
        #     record names (the same /<book>/files/blake3/… form), and EVERY chunk kuri plus the manifest
        #     rides the add, so the anchor attests the chunks as well as the manifest.
        chunked = None
        if len(data) > CHUNK_THRESHOLD:
            put = _call(kl.put_stream, io.BytesIO(data), size_hint=len(data), in_flight=SEAL_IN_FLIGHT)
            media_kuri = put["kuri"]
            derivatives = list(put["derivative_kuris"])
            chunked = {"chunks": int(put["chunks"]), "size": int(put["size"])}
        else:
            media_kuri = _call(kl.put_blob, data)
            derivatives = [media_kuri]
        facts: dict = {}
        if media_meta.extraction_available(mime):
            try:
                facts = media_meta.extract(data, mime)
            except media_meta.MetadataExtractionError as e:
                facts = {"extraction_note": str(e)}
        thumb_kuri = None
        held_bytes = len(data)             # the SOURCE STATISTICS: every byte the record holds by address
        if mime.startswith("image/") and media_meta.thumbnail_available():
            try:
                thumb = media_meta.make_thumbnail(data, mime)
                thumb_kuri = _call(kl.put_blob, thumb)
                derivatives.append(thumb_kuri)
                held_bytes += len(thumb)
            except media_meta.MetadataExtractionError as e:
                facts.setdefault("extraction_note", str(e))
        # 2 · THE RECORD — the archivist's own media leaf: the right ytype for the mime with the gate's
        #     requirements (an image needs dimensions + a thumbnail); when those are not met it is an
        #     honest `document`, never an invalid image. `source.ypath` is the self-contained
        #     /<book>/files/blake3/… address, so a copy of this record elsewhere is a shortcut.
        extracted = _scrub_local_paths(dict(facts.get("extracted_metadata") or {}))
        for k in ("extraction_note",):
            if facts.get(k):
                extracted[k] = facts[k]
        extracted["uploaded_at"] = now
        extracted["uploaded_via"] = "reading room"
        description = f"{media_meta.classify(mime).strip('/').split('/')[-1]} uploaded via the Reading Room"
        try:
            record = build_media_leaf(book, media_kuri, mime_type=mime, size=len(data),
                                      dimensions=facts.get("dimensions"), duration=facts.get("duration"),
                                      extracted_metadata=extracted,
                                      thumbnail=ypath_for(book, thumb_kuri) if thumb_kuri else None,
                                      label=name, description=description, chunked=chunked)
        except Exception:  # noqa: BLE001 — YObjValidationError: the concrete type's needs are unmet
            record = build_document_leaf(book, media_kuri, mime_type=mime, label=name,
                                         description=description + " (document: the media type's "
                                                     "required extraction was unavailable)", chunked=chunked)
            record["extracted_metadata"] = extracted
            if thumb_kuri:
                record["thumbnail"] = {"ypath": ypath_for(book, thumb_kuri)}
        # 3 · ONE LEAF. The record is staged at the operator's folder + filename; the blobs it points at ride
        #     the add as derivatives, so the push files their arikuris with the record's.
        #     `derivative_bytes` carries the source statistics: the leaf's size — the folder item, every
        #     ancestor total, the commit's size_bytes — is the record PLUS the media and thumbnail it names,
        #     so a 4 MB picture never reads as a 2 KB entry.
        _call(kl.stage_record, dest, canonical_json(record).encode(), recorded_at=now,
              derivative_kuris=derivatives, derivative_bytes=held_bytes)
        self._save(archive, book, kl)
        stored = self._staged_record(kl, kl.pending_log.actions[-1].content_kuri)
        return {"paths": [dest], "companion": stored, "record": stored,
                "media_kuri": media_kuri, "thumbnail_kuri": thumb_kuri,
                "derivative_kuris": derivatives, "chunked": len(data) > CHUNK_THRESHOLD,
                "normalized_name": os.path.basename(dest)[:-5], "original_name": name}

    # ------------------------------------------------------------------ objects: bytes by address + a typed record
    # An importer (a capture VM, say) files records that HOLD several files by address — a record and
    # the two PDFs it holds, a web capture and its WARC. Two steps, both through the room (the one writer):
    #   1. `put_blob` seals each file into the store by content address (write-through, durable before any
    #      anchor) and returns its `ypath`; the room remembers what it put for this book.
    #   2. `upload` of the `.yobj` with `derivatives` = those kuris stages it with `kilai.stage_record`, so the
    #      push files every blob (every chunk of a chunked one) as an arikuri of the same commit.
    # A record may only name blobs this room put for this book — anything else is a refusal, never an
    # anchor vouching for bytes nobody sealed here.

    def _blobs_path(self, archive: str, book: str) -> str:
        return os.path.join(self._dep_dir(archive, book), "blobs-put.json")

    def _blobs(self, archive: str, book: str) -> dict:
        try:
            with open(self._blobs_path(archive, book), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def put_blob(self, archive: str, book: str, data: bytes) -> dict:
        """Seal `data` into the book's store by content address; nothing is staged. Returns
        `{kuri, ypath, size, derivative_kuris}` — `ypath` is what a record's by-address field names."""
        from content.files import ypath_for
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            if len(data) > CHUNK_THRESHOLD:
                put = _call(kl.put_stream, io.BytesIO(data), size_hint=len(data))
                kuri, derivatives = put["kuri"], list(put["derivative_kuris"])
            else:
                kuri = _call(kl.put_blob, data)
                derivatives = [kuri]
            blobs = self._blobs(archive, book)
            blobs[kuri] = {"size": len(data), "derivative_kuris": derivatives}
            os.makedirs(os.path.dirname(self._blobs_path(archive, book)), exist_ok=True)
            tmp = self._blobs_path(archive, book) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(blobs, f)
            os.replace(tmp, self._blobs_path(archive, book))
        return {"kuri": kuri, "ypath": ypath_for(book, kuri), "size": len(data), "derivative_kuris": derivatives}

    def _expand_derivatives(self, archive: str, book: str, kuris: list) -> tuple[list, int]:
        blobs = self._blobs(archive, book)
        out, total = [], 0
        for k in kuris:
            if k not in blobs:
                raise JoinError(f"{k} was not put into this book through this room — put the file first "
                                f"(POST …/blob), then name the kuri it returned")
            out.extend(blobs[k]["derivative_kuris"])
            total += int(blobs[k]["size"])
        return list(dict.fromkeys(out)), total

    def stage_type(self, archive: str, book: str, name: str, doc: dict) -> dict:
        """File a book-local type doc at `/.ytypes/<name>.ytype` (kilai's local-first gate then validates
        records of that type in this book).

        Refused: a name the global yettagam bundle or the room's own shipped types already use (a local
        type SHADOWS a global one, and the caller picks the version, so a version check cannot protect
        them); a doc that is not a well-formed type (no `inherits_from`, a schema JSON-Schema rejects);
        and a MAJOR-version change against the book's copy, staged or anchored, in either direction (a
        major bump can drop what filed records rely on; that is an explicit migration, not an upload).

        Skipped (with the reason) when the same or a newer version is already staged or anchored: never a
        downgrade. A newer MINOR/PATCH replaces an older one staged in this batch. A book copy whose
        `$version` is undeclared or unparseable counts as the oldest, and is upgraded (the archivist's
        `book_local_types._semver` rule)."""
        from content.book_local_types import _semver, _version_declared, local_type_path
        from content.schema import available
        from content.tree import canonical_json

        from .bookmark import TYPE_NAMES as BOOKMARK_TYPES
        from .card import CARD_TYPE_NAME
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name or ""):
            raise JoinError("a type name is lowercase letters, digits and _ (e.g. field_note)")
        if not isinstance(doc, dict) or doc.get("name") != name or doc.get("$role") != "type-definition":
            raise JoinError("the type doc must be a type-definition whose `name` is the one given")
        from .presentations import TYPE_NAMES as DECK_TYPES
        if name in BOOKMARK_TYPES or name in DECK_TYPES or name in (CARD_TYPE_NAME, "ytype") or available(name):
            raise JoinError(f"`{name}` is a shipped or global type; a book-local type may not shadow it — "
                            f"pick another name")
        inherits = doc.get("inherits_from")
        if (not isinstance(inherits, list) or not inherits
                or not all(isinstance(x, str) and re.fullmatch(r"/ytypes/[a-z][a-z0-9_]*/", x) for x in inherits)):
            raise JoinError("a type doc names its parents in `inherits_from` (e.g. [\"/ytypes/base/\"])")
        if not _version_declared(doc.get("$version")):
            raise JoinError("a type doc declares `$version` as MAJOR.MINOR.PATCH")
        schema = doc.get("schema")
        try:
            import jsonschema
            if not isinstance(schema, dict):
                raise jsonschema.SchemaError("not an object")
            jsonschema.validators.validator_for(schema).check_schema(schema)
        except jsonschema.SchemaError as e:
            raise JoinError(f"the type's `schema` is not a valid JSON Schema: {e.message}") from None
        mine = _semver(doc["$version"])

        def compare(other: dict, where: str):
            """None to go ahead, else the skip reason; raises on a MAJOR change."""
            raw = other.get("$version") if isinstance(other, dict) else None
            if not _version_declared(raw):
                return None                                       # undeclared/unparseable: the oldest
            theirs = _semver(raw)
            if theirs[0] != mine[0]:
                raise JoinError(f"{where} holds {name} {raw}; {doc['$version']} changes the MAJOR version, "
                                f"which is a migration, not an upload")
            if theirs >= mine:
                return f"version {raw} is already {where}"
            return None

        path = local_type_path(name)
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            pending = [a for a in kl.pending_log.actions if a.path == path and a.kind == "add" and a.content_kuri]
            if pending:
                staged = json.loads(_call(kl._archiver().retrieve, pending[-1].content_kuri,
                                          kl.origin.channel_id, key=kl.key))
                why = compare(staged, "staged in this batch")
                if why:
                    return {"path": path, "staged": False, "why": why}
                kl.pending_log.actions = [a for a in kl.pending_log.actions if a.path != path]
            try:
                existing = json.loads(_call(kl.read_shallow, path))
            except JoinError as e:
                if "NotInTree" not in str(e):
                    raise
                existing = None
            except ValueError:
                existing = None                                   # an unreadable doc counts as the oldest
            if existing is not None:
                why = compare(existing, "in the book")
                if why:
                    if pending:
                        self._save(archive, book, kl)
                    return {"path": path, "staged": False, "why": why}
            _call(kl.stage, path, canonical_json(doc).encode(), recorded_at=_now(), ytype="/ytypes/ytype/")
            self._save(archive, book, kl)
        return {"path": path, "staged": True}

    def edit_record(self, archive: str, book: str, path: str, record: dict) -> dict:
        """Re-stage a mutated record at the SAME path (an edit = a new immutable leaf).
        The ytype gate is KILAI's (`KilaiLocal.stage` validates every `.yobj` against its declared
        type, resolved book-local first — `/.ytypes/<name>.ytype` — then yettagam, schema required):
        a record that fails it is a refusal here, never a note, never a fallback."""
        from content.cascade import normalize_path
        from content.tree import canonical_json

        path = normalize_path(self._canonical(path, "record path", folder_ok=True))  # one trailing / is tolerated
        if not record.get("ytype"):
            raise JoinError("the record has no ytype — every yObj declares one")
        if not path.endswith(".yobj"):
            raise JoinError("a record is staged at a `.yobj` path — that is what the gate validates")
        self._refuse_qrcards_case(path)
        with self.stage_lock(archive, book):
            self._refuse_locked_card(archive, book, path)
            kl, _ = self._kl(archive, book)
            # restage_record is kilai's EDIT: it carries the source statistics (the media + thumbnail
            # bytes the leaf holds by address) and re-names the blobs, so a rename of a 4 MB picture's
            # record does not shrink the folder, its stats and the commit to the yObj alone
            _call(kl.restage_record, path, canonical_json(record).encode(), recorded_at=_now())
            self._save(archive, book, kl)
        return {"path": path}

    def delete(self, archive: str, book: str, path: str) -> dict:
        from .qrcard import refuse_whole_folder
        path = self._canonical(path, "path to delete", folder_ok=True)
        refuse_whole_folder(path, "deleted")
        with self.stage_lock(archive, book):
            self._refuse_locked_card(archive, book, path)
            kl, _ = self._kl(archive, book)
            _call(kl.stage_delete, path, recorded_at=_now())
            self._save(archive, book, kl)
        return {"path": path}

    def unstage(self, archive: str, book: str, path: str) -> dict:
        from content.cascade import normalize_path
        path = normalize_path(path)
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            kl.pending_log.actions = [a for a in kl.pending_log.actions if a.path != path]
            self._save(archive, book, kl)
        return {"path": path}

    def unstage_many(self, archive: str, book: str, prefix: str = "", *, everything: bool = False,
                     expect_count: Optional[int] = None) -> dict:
        """Unstage every staged action AT or UNDER `prefix` (a folder), or the whole batch when `everything`.
        One lock, one save — the per-path `unstage` rewrites the whole log on every call, which is quadratic
        for a batch of thousands (a superseded 6 271-row code import was the case that asked for this).

        Guards, because this discards work the operator staged:
          * no prefix and not `everything` → refused (an empty prefix never means "all" by accident);
          * `expect_count` (optional) → refused unless exactly that many actions would be removed, so a
            caller acts on the batch it LOOKED at, not one that grew since (like `approve`'s expect_paths).
        Nothing on chain changes; the bytes stay in the store by address, unreferenced."""
        from content.cascade import normalize_path
        if not prefix and not everything:
            raise JoinError("say which: a folder prefix to unstage under, or everything (all=yes)")
        norm = normalize_path(prefix).rstrip("/") if prefix else ""

        def hit(path: str) -> bool:
            return everything if not norm else (path == norm or path.startswith(norm + "/"))

        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            before = kl.pending_log.actions
            gone = [a for a in before if hit(a.path)]
            if expect_count is not None and len(gone) != int(expect_count):
                raise JoinError(f"refused: {len(gone)} staged action(s) match, not the {int(expect_count)} you "
                                f"expected — look at the batch again before discarding it")
            kl.pending_log.actions = [a for a in before if not hit(a.path)]
            if gone:
                self._save(archive, book, kl)
        return {"removed": len(gone), "remaining": len(kl.pending_log.actions), "prefix": norm or "/",
                "everything": bool(everything and not norm)}

    def move(self, archive: str, book: str, src: str, dst: str, *, keep_case: bool = True,
             copy: bool = False) -> dict:
        """Move a record (or a folder, recursively — every leaf under it) from `src` to `dst` WITHOUT
        re-uploading: each record's bytes are staged at the new path unchanged, so its `source.ypath` /
        `thumbnail.ypath` still name the same sealed blobs, and the old path is retired. Nothing anchors
        until approval; the review shows an add at each new path and a removal at each old one.

        Refused: a `src` or `dst` that is not a simple path (an empty, `.` or `..` segment — refused, never
        normalised: `/a//b` sliced against its leaves would land them in the wrong place); a missing `src`;
        a `dst` that already exists (anchored or staged) or would sit under a file (anchored or staged);
        `dst` equal to or inside `src`; a folder moving to a `.yobj` name, or a record to a name without
        one; a `dst` that differs only in case from an existing name; and anything under `/.ytypes/` on
        either side (a type doc is the book's schema, not a file to rename). `dst` segments are URL-friendly
        (`url_name`), keeping case unless `keep_case` is False.

        A move BACK onto a path whose anchored leaf this batch retired (A→B→A) restores that leaf — the
        pending delete is dropped and nothing is staged — when the bytes are the anchored ones, so the
        round trip leaves no "modified" row behind.

        `copy=True` is the same staging with the old path KEPT: each record lands at `dst` too, naming the
        same sealed blobs, so one video can sit in several folders (a theme) while the store holds it once.
        The review shows only the adds."""
        from content import navigate
        from content.action_log import ADD, DELETE

        def segments(path: str, what: str) -> list:
            raw = (path or "").strip()
            raw = raw[1:] if raw.startswith("/") else raw
            raw = raw[:-1] if raw.endswith("/") else raw
            segs = raw.split("/") if raw else []
            if not segs or any(seg in ("", ".", "..") or any(c < " " for c in seg) for seg in segs):
                raise JoinError(f"the {what} must be a simple path — no empty, '.' or '..' segments")
            return segs

        src_segs, dst_segs = segments(src, "source"), segments(dst, "destination")
        src = "/" + "/".join(src_segs)
        typed = "/" + "/".join(dst_segs)              # as typed: url_name would strip the dot off `.ytypes`
        dst = "/" + "/".join(url_name(seg, keep_case) for seg in dst_segs)
        for p in (src, typed, dst):
            if p == "/.ytypes" or p.startswith("/.ytypes/"):
                raise JoinError(f"{p} can't be moved to or from: /.ytypes/ (the book's own types) stays put")
        if dst == src:
            raise JoinError(f"{src} is already at {dst}")
        if dst.startswith(src + "/"):
            raise JoinError(f"{dst} is inside {src} — a folder can't be moved into itself")
        from .qrcard import refuse_copy_in
        for p in (typed, dst):                         # any case: /qrcards, /QRCARDS, /QrCards …
            refuse_copy_in(p, "copied" if copy else "moved")
        if not copy:
            from .qrcard import refuse_whole_folder
            refuse_whole_folder(src, "moved")

        with self.stage_lock(archive, book):
            if not copy:
                self._refuse_locked_card(archive, book, src)  # a copy OUT of a locked card leaves it whole
            self._refuse_locked_card(archive, book, dst)
            kl, _ = self._kl(archive, book)
            # ONE ROOT for the whole move: every anchored read below (structure, record bytes, source
            # statistics, ytypes) describes the same tree, never a commit that landed half-way through
            root = kl._origin_root()
            store = kl._proxy_store()
            under = lambda p, base: p == base or p.startswith(base + "/")  # noqa: E731
            staged: dict = {}                                 # the log's net intent per path (last wins)
            for a in kl.pending_log.actions:
                staged[a.path] = a
            kind_of = lambda p: getattr(staged.get(p), "kind", "")  # noqa: E731

            def anchored_leaves(path: str) -> dict:
                """{leaf path: Child} — the anchored leaf at `path`, or every anchored leaf under the folder
                at `path` — read at the pinned root. The Child carries the folder item's size and ytype."""
                if not root:
                    return {}
                kind, _k, _hit = _call(navigate.classify, store, root, path, cache={})
                if kind == "leaf":
                    parent = path.rsplit("/", 1)[0] or "/"
                    return {c.label: c for c in _call(navigate.list_folder, store, root, parent)
                            if c.label == path and not c.is_folder}
                if kind != "folder":
                    return {}
                out: dict = {}

                def walk(folder_kuri):
                    for c in _call(navigate.children, store, folder_kuri):
                        if not c.is_folder:
                            out[c.label] = c
                        elif c.kuri:
                            walk(c.kuri)
                walk(_call(navigate.resolve, store, root, path))
                return out

            # ---- the destination must be free
            # nothing ABOVE it may be a file: a staged add at any proper ancestor (the anchored tree can't see
            # those, and an unborn book has no tree at all) …
            parts = dst.strip("/").split("/")
            for i in range(1, len(parts)):
                anc = "/" + "/".join(parts[:i])
                if kind_of(anc) == ADD:
                    raise JoinError(f"{dst} can't exist: {anc} is a staged file, not a folder")
            at_dst: dict = {}
            if root:
                kind, _k, hit = _call(navigate.classify, store, root, dst, cache={})
                if kind == "under_leaf":                # … or an anchored one
                    raise JoinError(f"{dst} can't exist: {hit} is a file, not a folder")
                if kind in ("leaf", "folder"):
                    at_dst = anchored_leaves(dst)
                    # free only where every anchored leaf there is already staged for deletion
                    if not at_dst or any(kind_of(p) != DELETE for p in at_dst):
                        raise JoinError(f"{dst} already exists — move to a new name, or delete it first")
            if any(a.kind == ADD and under(p, dst) for p, a in staged.items()):
                raise JoinError(f"{dst} is already staged — move to a new name, or unstage it first")
            clash = self._case_clash(archive, book, kl, dst, strict=keep_case, ignore=src)
            if clash:
                raise JoinError(f"{dst} differs only in case from {clash}, which is already here. On a "
                                "case-insensitive disk they would be one file; choose another name")

            # ---- every leaf under `src`: anchored (minus staged deletes) ∪ staged adds
            anchored = anchored_leaves(src)
            leaves = {p for p in anchored if kind_of(p) in ("", ADD)}
            leaves |= {p for p, a in staged.items() if a.kind == ADD and under(p, src)}
            if not leaves:
                raise JoinError(f"{src} is not here (nothing anchored or staged at that path)")
            if src in leaves:
                if dst.endswith(".yobj") != src.endswith(".yobj"):
                    raise JoinError("a record moves to a `.yobj` path, and a plain file to a path without one")
            elif dst.endswith(".yobj"):
                raise JoinError(f"{src} is a folder — it can't move to a `.yobj` name, which is a record's")

            # ---- PLAN every leaf before staging any, so a read failure stages nothing
            plan = []
            for p in sorted(leaves):
                new = dst + p[len(src):]
                a = staged.get(p)
                if a is not None and a.kind == ADD:
                    data = _call(kl._archiver().retrieve, a.content_kuri, kl.origin.channel_id, key=kl.key)
                    kuris = list(a.derivative_kuris or ())
                    held = max(0, int(a.size or 0) - len(data))
                    ytype = a.ytype or None
                else:
                    child = anchored[p]
                    data = _call(kl.read_shallow, p, root=root)
                    kuris = self._edges_of(data)
                    # the SOURCE STATISTICS from the same pinned folder item — not `source_bytes_at`, which
                    # re-reads the live root and could subtract one tree's record from another tree's item
                    held = max(0, int(child.size or 0) - len(data))
                    ytype = child.ytype or None          # a plain file keeps the ytype it was filed under
                restore = False
                if not copy and new in at_dst and kind_of(new) == DELETE:
                    # A→B→A: the leaf going back is the one this batch retired — drop the delete, stage nothing
                    restore = _call(kl.read_shallow, new, root=root) == data
                plan.append((p, new, data, kuris, held, ytype, restore))

            # ---- STAGE: the new paths first, then retire the old ones. A refusal part-way (kilai's ytype gate)
            #      restores the log as it was — the blobs already in the store are content-addressed and harmless.
            before = list(kl.pending_log.actions)
            now = _now()
            moved = []
            try:
                for old, new, data, kuris, held, ytype, restore in plan:
                    if restore:
                        kl.pending_log.actions = [x for x in kl.pending_log.actions if x.path != new]
                    elif new.endswith(".yobj"):
                        # DERIVATIVE KURIS. kilai files a record's arikuris from its add's `derivative_kuris`,
                        # and retiring the old path below REMOVES any pending add there. So:
                        #  - a record that was only STAGED re-declares its add's derivatives verbatim (for a
                        #    chunked source: every chunk + the manifest), or the push would anchor a record
                        #    whose chunks it never attested;
                        #  - an ANCHORED record re-declares the blobs its record names (source + thumbnail),
                        #    exactly as kilai's own edit (`restage_record`) does. Its chunks were filed by the
                        #    commit that introduced it; arikuris are filed per channel and a path delete never
                        #    retires one, so they stay attested — and no blob is downloaded to find them.
                        # `derivative_bytes` carries the source statistics, as an edit does.
                        _call(kl.stage_record, new, data, recorded_at=now,
                              derivative_kuris=kuris, derivative_bytes=held)
                    elif ytype:
                        _call(kl.stage, new, data, recorded_at=now, ytype=ytype)
                    else:
                        _call(kl.stage, new, data, recorded_at=now)
                    if copy:
                        pass                  # a copy keeps the original where it is
                    elif old in anchored:
                        _call(kl.stage_delete, old, recorded_at=now)
                    else:                     # only ever staged: the undo is to drop it, not to delete it
                        kl.pending_log.actions = [x for x in kl.pending_log.actions if x.path != old]
                    moved.append({"from": old, "to": new, **({"restored": True} if restore else {})})
            except BaseException:
                kl.pending_log.actions = before
                raise
            self._save(archive, book, kl)
        return {"src": src, "dst": dst, ("copied" if copy else "moved"): moved}

    @staticmethod
    def _edges_of(record: bytes) -> list:
        """The blobs a record names by address — its `source.ypath` / `thumbnail.ypath` kuris (a chunked
        source's address is its manifest) — by the same parse kilai's `restage_record` uses."""
        from content import navigate
        out: list = []
        for field in ("source", "thumbnail"):
            try:
                edge = navigate.leaf_source(record, field=field)
            except ValueError:
                continue                  # a tree-path source (pre-preservation model) names no blob
            if edge and edge[1] not in out:
                out.append(edge[1])
        return out

    def set_message(self, archive: str, book: str, message: str) -> dict:
        dep_dir = self._dep_dir(archive, book)
        os.makedirs(dep_dir, exist_ok=True)
        if not message.strip():
            # a blank message DISCARDS the buffered note (the abort button's half of the session
            # reset), removing the file the way a landed push does — writing an empty one would
            # leave a stale artefact behind for the next reader to interpret
            self._kilai_ops().clear_pending_message(dep_dir)
            return {"message": ""}
        self._kilai_ops().save_pending_message(dep_dir, message)
        return {"message": message}

    # ------------------------------------------------------------------ review

    def pending(self, archive: str, book: str) -> dict:
        """The commit-summary preview. Simple = one row per path (net intent, derived
        added/modified, size); advanced = per-row staged detail (kuri, the yObj JSON for
        records, the raw action) + the batch view (count, bytes, the CAS base)."""
        kl, signer = self._kl(archive, book)
        ops = self._kilai_ops()
        rows = []
        total = 0
        cls_cache: dict = {}
        for action in kl.pending_log.actions:
            row = {"path": action.path, "kind": action.kind,
                   "recorded_at": action.recorded_at or None,
                   "kuri": action.content_kuri or None,
                   "ytype": action.ytype or None}
            if action.kind == "add":
                # derived change: shallow staging has no MODIFY kind — an O(depth) read at
                # origin's live root says whether this is an edit (display-only, honest)
                row["change"] = ("modified"
                                 if self._exists_at_origin(kl, action.path, cls_cache)
                                 else "added")
                if action.size:
                    row["size"] = action.size
                    total += action.size
                if action.path.endswith(".yobj"):
                    row["record"] = self._staged_record(kl, action.content_kuri)
            else:
                row["change"] = "removed"
            rows.append(row)
        return {"rows": rows, "count": len(rows), "total_bytes": total,
                "message": ops.load_pending_message(self._dep_dir(archive, book)),
                # the fork's last OBSERVED origin root (the push re-reads the live root
                # inside its rebase loop — this is context, not the pin)
                "clone_base": getattr(kl.origin, "known_root", None),
                # WHO WILL SIGN. The batch lives in this identity's worktree and its key signs the push;
                # the sheet shows it, and sends it back with the approval (`expect_identity`)
                "identity": self.books.join.active_identity(archive),
                # the ADDRESS or nothing — never `str()` of a signing object, whatever it may print
                "signer": getattr(signer, "ss58_address", None)}

    # ------------------------------------------------------- what is approved

    def staged_content(self, archive: str, book: str, path: str) -> dict:
        """WHAT THE PERSON IS SIGNING, for one row of the review sheet: the file itself, not its path.

        A staged `.yobj` record that names its bytes by address (`source.ypath`, the preservation model) is
        shown as THOSE bytes — the markdown, the picture — typed by the record's `source.mime_type`; any
        other staged leaf (an imported record, a plain file a move re-staged) is shown as its own bytes.
        Text comes back as text (capped at `TEXT_LIMIT`, with a note); an image as a by-kuri media URL the
        sheet loads through `/media`; anything else as a "binary, N bytes, type" line with a download link.

        For a MODIFIED row the version at the book's head is read the same way, and the response carries a
        unified line diff (`diff`) when both sides are text; when the record changed but its bytes did not
        (a rename, an edited title) the diff is the two records' JSON instead (`record_diff`), so a change
        is always shown as a change. A REMOVED row shows the head version: what will stop being there.

        Read-only, and every byte here is unsealed by the room with the book key it already holds — the same
        path the browser's media route takes. Nothing is logged."""
        from content.cascade import normalize_path
        path = normalize_path(path)
        kl, _ = self._kl(archive, book)
        action = None
        for a in kl.pending_log.actions:
            if a.path == path:
                action = a                                # net intent: the last action at the path wins
        if action is None:
            raise JoinError(f"{path} is not staged in {book}")
        out: dict = {"path": path}
        head = None
        if action.kind == "add":
            out["change"] = "modified" if self._exists_at_origin(kl, path) else "added"
            staged_raw = _call(kl.read_kuri, action.content_kuri)
            out.update(self._describe(kl, book, path, staged_raw))
            if out["change"] == "modified":
                head = self._head_version(kl, book, path)
        else:
            out["change"] = "removed"
            head = self._head_version(kl, book, path)
            if head is not None:
                out.update({k: v for k, v in head.items() if not k.startswith("_")})
            return out
        if head is None:
            return out
        out["head"] = {k: head.get(k) for k in ("kind", "mime", "size", "media_kuri") if head.get(k) is not None}
        if out.get("kind") == "text" and head.get("kind") == "text" and out.get("media_kuri") != head.get("media_kuri"):
            out["diff"] = _line_diff(head.get("_full", ""), out.get("_full", ""), "head", "staged")
            out["diff_truncated"] = bool(head.get("_cut") or out.get("_cut"))
        if out.get("record") is not None and head.get("record") is not None and out["record"] != head["record"]:
            out["record_diff"] = _line_diff(_pretty(head["record"]), _pretty(out["record"]), "head", "staged")
        out["same_bytes"] = bool(out.get("media_kuri") and out.get("media_kuri") == head.get("media_kuri"))
        out.pop("_full", None)
        out.pop("_cut", None)
        return out

    def _head_version(self, kl, book: str, path: str) -> Optional[dict]:
        """The version at the book's head, described like a staged one — None when it cannot be read."""
        from .browse import BrowseService
        try:
            raw = _call(BrowseService._leaf_bytes, kl, path)
        except Exception:  # noqa: BLE001 — not anchored (or unreadable): no head side to show
            return None
        return self._describe(kl, book, path, raw)

    def _describe(self, kl, book: str, path: str, raw: bytes) -> dict:
        """{kind, mime, size, name, text?, truncated?, media_kuri?, record?} for one leaf's bytes. `_full` /
        `_cut` (the text up to DIFF_LIMIT, and whether it was cut there) are internal, for the diff."""
        from .browse import ChunkedMedia, _media_by_kuri
        name = os.path.basename(path)
        record = None
        data = raw
        mime = None
        media_kuri = None
        if path.endswith(".yobj"):
            try:
                record = json.loads(raw)
            except ValueError:
                record = None
            src = (record.get("source") or {}) if isinstance(record, dict) else {}
            ypath = src.get("ypath") if isinstance(src, dict) else None
            if isinstance(ypath, str) and "/files/blake3/" in ypath:
                from content.files import parse_ypath
                try:
                    book_of, media_kuri = parse_ypath(ypath)
                except (ValueError, TypeError):
                    book_of, media_kuri = None, None
                if book_of == book and media_kuri:
                    data = _call(_media_by_kuri, kl, media_kuri)
                    mime = src.get("mime_type")
                    name = (record.get("label") if isinstance(record.get("label"), str) else None) or name[:-5]
                else:
                    media_kuri = None
        if mime is None:
            # a record with no store-addressed bytes IS the content (an imported or metadata record)
            mime = "application/json" if record is not None else mimetypes.guess_type(name)[0]
        mime = mime or "application/octet-stream"
        size = data.size if isinstance(data, ChunkedMedia) else len(data)
        out: dict = {"name": name, "mime": mime, "size": size}
        if media_kuri:
            out["media_kuri"] = media_kuri
        if record is not None:
            out["record"] = record
        if mime.startswith("image/") and media_kuri:
            out["kind"] = "image"
            return out
        head = (data.read_range(0, min(size, DIFF_LIMIT + 4)) if isinstance(data, ChunkedMedia)
                else bytes(data[:DIFF_LIMIT + 4]))
        if not _looks_textual(mime, name, head):
            out["kind"] = "binary"
            return out
        cut = size > DIFF_LIMIT
        full = head[:DIFF_LIMIT].decode("utf-8", errors="replace") if cut else head.decode("utf-8", errors="replace")
        out["kind"] = "text"
        out["text"] = full[:TEXT_LIMIT]
        out["truncated"] = cut or len(full) > TEXT_LIMIT
        out["shown_chars"] = len(out["text"])
        out["_full"], out["_cut"] = full, cut
        return out

    def _exists_at_origin(self, kl, path: str, cache: dict = None) -> bool:
        """Structure-only: navigate.classify NEVER descends into a leaf — a 1 GB staged
        video must not be downloaded and unsealed to answer an added/modified chip."""
        try:
            from content import navigate
            root = kl.origin.known_root
            if not root:
                return False
            kind, _kuri, _hit = navigate.classify(kl._proxy_store(), root, path,
                                                  cache=cache if cache is not None else {})
            return kind == "leaf"
        except Exception:  # noqa: BLE001 — unknown structure reads as new
            return False

    def _staged_record(self, kl, content_kuri: str):
        """The staged yObj's JSON for the advanced view — the staged blob is already
        durable in the store (write-through at stage time); unseal it with the book key
        under the channel context, exactly as retrieve would."""
        if not content_kuri:
            return None
        try:
            from content.archiver import _context
            from content.crypto import unseal
            raw = kl._proxy_store().get(content_kuri)
            return json.loads(unseal(raw, kl.key, context=_context(kl.origin.channel_id)))
        except Exception:  # noqa: BLE001 — the view degrades to the kuri alone
            return None

    def approve(self, archive: str, book: str, message: Optional[str] = None,
                expect_paths: Optional[list] = None, expect_identity: Optional[str] = None) -> dict:
        """The user's approval — push the whole staged batch as ONE commit, signed by the
        user's key. Returns the push outcome + the anchored commit rendered for the
        receipt view."""
        # THE APPROVAL IS ALSO ABOUT A SIGNER. A batch reviewed as one identity and approved after a
        # switch would be pushed from the OTHER identity's worktree with ITS key — and `expect_paths`
        # cannot tell, since two identities can stage the same paths. A caller that names the identity
        # it reviewed under is refused when the room now acts as another; nothing is pushed.
        acting = self.books.join.active_identity(archive)
        if expect_identity and expect_identity != acting:
            now = acting or "no identity (several are here and none is chosen)"
            raise JoinError(f"you reviewed this batch as {expect_identity}, and the room now acts as "
                            f"{now} — nothing was pushed. Switch back, or review the batch again.")
        for guard in self.approve_guards:
            guard(archive, book)
        lock = self.stage_lock(archive, book)
        lock.acquire()
        try:
            return self._approve_locked(archive, book, message, expect_paths)
        finally:
            lock.release()

    def _approve_locked(self, archive: str, book: str, message: Optional[str] = None,
                        expect_paths: Optional[list] = None) -> dict:
        kl, signer = self._kl(archive, book)
        ops = self._kilai_ops()
        dep_dir = self._dep_dir(archive, book)
        if not kl.pending_log.actions:
            raise JoinError("nothing staged — upload or edit first")
        # THE APPROVAL IS ABOUT A SET. A reviewer confirmed the paths they were shown, and a second tab or
        # a concurrent upload can move the pending log under them — so a caller that names what it
        # reviewed gets refused rather than silently storing something else under that confirmation.
        # Optional: a caller that names nothing (the CLI lane) approves the log as it stands, as before.
        if expect_paths:
            have = sorted({a.path for a in kl.pending_log.actions})
            want = sorted({p.strip() for p in expect_paths if p.strip()})
            if have != want:
                added = [p for p in have if p not in want]
                gone = [p for p in want if p not in have]
                raise JoinError(
                    "the staged batch changed since you reviewed it, so nothing was stored — "
                    + (f"now also staged: {', '.join(added)}. " if added else "")
                    + (f"no longer staged: {', '.join(gone)}. " if gone else "")
                    + "Re-open the sheet to review what is there now.")
        # the commit message is the USER's — it travels in the commit yObj (summary.title) and is what
        # every reader of the book sees in the feed; a push never falls back to a machine default
        msg = (message or ops.load_pending_message(dep_dir) or "").strip()
        if not msg:
            raise JoinError("a commit message is required — say what this batch is before pushing")
        res = _call(kl.push_shallow, signer=signer, committed_at=_now(), message=msg)
        out = {"kind": res.kind, "origin_root": res.origin_root,
               "commit_kuri": getattr(res, "commit_kuri", None),
               "conflicts": [str(c) for c in (getattr(res, "conflicts", None) or [])]}
        if res.kind == "fast_forward":
            # the push LANDED — nothing after this line may turn it into an error
            try:
                self._save(archive, book, kl)      # persist the cleared log FIRST
                ops.clear_pending_message(dep_dir)
            except Exception as e:  # noqa: BLE001
                out["state_warning"] = (f"pushed, but local staging state was not fully "
                                        f"cleared ({type(e).__name__}) — re-open review "
                                        "before staging more")
            if out["commit_kuri"]:
                try:
                    out["commit"] = self.commit_view(archive, book, out["commit_kuri"])
                except Exception as e:  # noqa: BLE001
                    out["receipt_error"] = f"{type(e).__name__}: {e}"
        return out

    def current_record(self, archive: str, book: str, path: str, kuri: Optional[str] = None) -> dict:
        """The record as the NEXT push would land it: the staged version when a pending
        add exists at the path, else the one at origin's live root. Editors must read
        this — an edit computed from origin over a staged edit silently discards it.
        A path staged for DELETION refuses (an edge to it would land dangling), and a
        staged blob that cannot be read back refuses rather than falling through to
        origin (that fallthrough is exactly the silent-discard this exists to prevent)."""
        from content.cascade import normalize_path
        path = normalize_path(path)
        kl, _ = self._kl(archive, book)
        for action in reversed(kl.pending_log.actions):
            if action.path != path:
                continue
            if action.kind != "add":
                raise JoinError(f"{path} is staged for deletion — unstage that first")
            staged = self._staged_record(kl, action.content_kuri)
            if staged is None:
                raise JoinError(f"the staged version of {path} cannot be read back — "
                                "unstage it or push before editing again")
            return staged
        # nothing staged at the path: the ANCHORED record. With the leaf's kuri from the index listing this
        # is a store read by address (no chain root, no walk — see BrowseService.read_record); a bare path
        # falls back to the shallow walk.
        from .browse import BrowseService
        raw = _call(BrowseService._bytes_at_kuri, kl, kuri) if kuri else _call(kl.read_shallow, path)
        try:
            return json.loads(raw)
        except ValueError as e:  # incl. UnicodeDecodeError: a raw content leaf
            raise JoinError(f"{path} is not a JSON record ({type(e).__name__}) — "
                            "records end in .yobj; content leaves have companions") from e

    def commit_view(self, archive: str, book: str, kuri: str) -> dict:
        """The anchored commit yObj, rendered (commit yObjs are CLEARTEXT — readable
        without the content key)."""
        channel = int(self.books.coords(archive, book)["channel"])
        origin, _local, _key, _signer = self.books._stacks(archive, book, channel)
        raw = _call(origin.book_store(book).get, kuri)
        try:
            commit = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as e:
            raise JoinError(f"{kuri} is not a commit yObj (sealed content)") from e
        if "seq" not in commit or "root_kuri" not in commit:
            raise JoinError(f"{kuri} is not a commit yObj")
        from content.commit import head_summary
        return {"kuri": kuri, "summary": head_summary(commit, kuri=kuri),
                "seq": commit.get("seq"), "committed_at": commit.get("committed_at"),
                "signer": commit.get("signer"), "signature": commit.get("signature"),
                "message": (commit.get("summary") or {}).get("title"),
                "documents": commit.get("documents") or [],
                "size_delta_bytes": commit.get("size_delta_bytes")}
