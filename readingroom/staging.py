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

import contextlib
import io
import json
import mimetypes
import os
import re
from datetime import datetime, timezone
from typing import Iterable, Optional

from . import archivist, chain_awake, first_steps
from .blob_ledger import BlobLedger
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

#: The most files (`put_blobs`) or records (`stage_records`) one group holds: the stage lock is held for all of it.
GROUP_MAX = 100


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

# GRAPH COVERAGE (E3; archivist entities plan C.5, skill mnem-graph-review). Every `.yobj` staged as an add is an
# item, and an item with no `graph[]` edge asks for a second confirmation before the push. The ONE exemption the room
# decides from the batch itself is a conversation record (it composes its own edges): its ytype is `conversation`
# AND it sits at a conversation path (`conversation._PATH_RE`). Either alone is something a record can claim, so
# neither alone exempts. Code is not counted because it is not `.yobj` (a codebook's files are plain leaves); a
# `.yobj` under `/repo/` or `/worktrees/` is a record like any other.
CONVERSATION_YTYPE = "/ytypes/conversation/"
# ENTITY RECORDS are exempt too (2026-12-07: "Yes, exempt entities"), so a run can push the entities volume:
# an entity is what other records link TO, and a place or a thing may rightly stand with no edge of its own. The same
# rule as a conversation: the ytype AND the path of the entities layout (mnem-graph-review, plan B.2), each kind in
# its own folder, so neither a declared type nor a folder alone dodges the gate.
# STARS (room_star, readingroom/room.py): a starred book is one record in the principal book at `/lists/starred/<16 hex>.yobj`,
# and the first star also files the folder's `list.yobj` marker. A star points AT a book (its `book` field), it is not
# intake, and nobody links it. Exempt the same way: the ytype AND its layout path (a star type anywhere else, or a
# photo at a star path, is an item like any other); the marker only as `/lists/starred/list.yobj` of ytype room_list.
STAR_YTYPE = "/ytypes/room_star/"
STAR_LIST_YTYPE = "/ytypes/room_list/"
_STAR_PATH_RE = re.compile(r"/lists/starred/[0-9a-f]{16}\.yobj")
_STAR_MARKER_PATH = "/lists/starred/list.yobj"
# A CLEANUP ANSWER (Q12, actants design §3; readingroom/cleanup.py): this machine's signed `key_cleanup_done`, a PUBLIC
# leaf in its own principal book at `/cleanup/done/<command_id>.yobj`. It answers a custodian's command, links nothing
# and nobody links it. Exempt the same way: the ytype AND the path.
CLEANUP_DONE_YTYPE = "/ytypes/key_cleanup_done/"
_CLEANUP_DONE_PATH_RE = re.compile(r"/cleanup/done/[A-Za-z0-9-]{1,128}\.yobj")
# KEPT VERSIONS (readingroom/keep.py): a private version, its fingerprint and its project's making record, in a home's
# library. Private bookkeeping of one person's own work, never intake. Exempt the same way: the ytype AND its path.
_HEX2 = r"[0-9a-f]{2}"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ENTITY_LAYOUT = {
    "/ytypes/entity_individual/": re.compile(rf"/people/(?P<aa>{_HEX2})/(?P<u>{_UUID})\.yobj"),
    "/ytypes/entity_institution/": re.compile(rf"/organisations/(?P<aa>{_HEX2})/(?P<u>{_UUID})\.yobj"),
    "/ytypes/location/": re.compile(rf"/places/(?P<aa>{_HEX2})/(?P<u>{_UUID})\.yobj"),
    "/ytypes/thing/": re.compile(rf"/things/(?P<aa>{_HEX2})/(?P<u>{_UUID})\.yobj"),
    "/ytypes/event/": re.compile(r"/events/[0-9]{4}/[0-9]{2}/[0-9]{2}/[a-z0-9][a-z0-9-]{0,127}\.yobj"),
}


class NoFee(JoinError):
    """The chain did not take a save because the signing key cannot pay its fee. The batch is still staged: the log is cleared only
    after a push landed. Said here, on the one write path, so that no page shows the node's own error."""

    def __init__(self, raw: str):
        super().__init__("This save did not go through: this computer's key does not hold enough to pay the chain's fee. What you "
                         "prepared is still here. The archive's custodian can send the key some; a mnembyte home sends it by itself. "
                         "Try again in a few minutes.")
        self.raw = raw

    def payload(self) -> dict:
        return {"error": str(self), "reason": "chain_fee", "detail": self.raw}


class UnlinkedItems(JoinError):
    """The soft gate (C.5): the batch holds items with no edges and the push named no second confirmation for exactly
    those items. Not a refusal of the batch: the same push with `confirm_unlinked` naming them goes through."""

    def __init__(self, message: str, coverage: dict):
        super().__init__(message)
        self.coverage = coverage

    def payload(self) -> dict:
        return {"error": str(self), "needs": "confirm_unlinked", "unlinked": self.coverage["unlinked"],
                "coverage": self.coverage}


class WaitingTargets(JoinError):
    """No edge to nothing (C.3): the batch holds edges that point at records not pushed yet, staged for deletion, or not
    there. A refusal no confirmation lifts. It carries the coverage, so a script reads `needs: waiting_targets` and the
    `waiting_targets` themselves instead of parsing the message."""

    def __init__(self, message: str, coverage: dict):
        super().__init__(message)
        self.coverage = coverage

    def payload(self) -> dict:
        return {"error": str(self), "needs": "waiting_targets", "waiting_targets": self.coverage["waiting_targets"],
                "coverage": self.coverage}


def graph_exempt_kind(path: str, ytype: Optional[str]) -> Optional[str]:
    """"conversation", "entity", "star", "cleanup", "version", or None. Each needs the declared ytype AND the path that ytype lives at."""
    from .conversation import _PATH_RE
    from .keep_records import PATHS as VERSION_PATHS
    if not isinstance(path, str) or not isinstance(ytype, str):
        return None
    if ytype in VERSION_PATHS and VERSION_PATHS[ytype].fullmatch(path):
        return "version"
    if ytype == CONVERSATION_YTYPE and _PATH_RE.fullmatch(path):
        return "conversation"
    if ytype == CLEANUP_DONE_YTYPE and _CLEANUP_DONE_PATH_RE.fullmatch(path):
        return "cleanup"
    if (ytype == STAR_YTYPE and _STAR_PATH_RE.fullmatch(path)) or \
            (ytype == STAR_LIST_YTYPE and path == _STAR_MARKER_PATH):
        return "star"
    rx = ENTITY_LAYOUT.get(ytype)
    m = rx.fullmatch(path) if rx else None
    if m and (m.groupdict().get("aa") is None or m.group("u").startswith(m.group("aa"))):
        return "entity"
    return None


def is_graph_exempt(path: str, ytype: Optional[str]) -> bool:
    return graph_exempt_kind(path, ytype) is not None


def coverage_of(rows, exempt_paths=()) -> dict:
    """`rows`: (path, record-or-None) for each staged ADD of a `.yobj`. A record that cannot be read back counts as an
    item with no edges (unknown is never read as linked). The line is the one the plan names:
    "35 items, 112 edges, 0 items with none"."""
    items = edges = exempt = 0
    unlinked: list = []
    kinds: dict = {}
    exempt_paths = set(exempt_paths or ())
    for path, record in rows:
        ytype = record.get("ytype") if isinstance(record, dict) else None
        kind = "named" if path in exempt_paths else graph_exempt_kind(path, ytype)
        if kind:
            exempt += 1
            kinds[kind] = kinds.get(kind, 0) + 1
            continue
        items += 1
        n = len(record.get("graph") or []) if isinstance(record, dict) and isinstance(record.get("graph"), list) else 0
        edges += n
        if not n:
            unlinked.append(path)
    line = f"{items} item{'s' if items != 1 else ''}, {edges} edge{'s' if edges != 1 else ''}, " \
           f"{len(unlinked)} item{'s' if len(unlinked) != 1 else ''} with none"
    if kinds:
        line += "; " + ", ".join(f"{n} exempt ({k})" for k, n in sorted(kinds.items()))
    return {"items": items, "edges": edges, "with_edges": items - len(unlinked), "without_edges": len(unlinked),
            "unlinked": sorted(unlinked), "exempt": exempt, "exempt_kinds": kinds, "line": line}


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
#: A tap's SHELF-RECORD BUNDLE (the archivist's `physical.shelf_filing.bundle_path`): one JSON file per disk
#: series, sealed in the operator's OWN principal book, which the custodian's toolbox reads when it fulfils a
#: `file_shelf_records` request. Exactly this shape and nothing else outside a worktree.
_SHELF_BUNDLE = re.compile(r"/shelf-records/[A-Z]{3}-S[1-9][0-9]*\.json")
#: A person's own proposed change to their directory identity (`content.directory_identity.PROPOSAL_PATH`): a plain
#: JSON file sealed in THEIR principal book, which the custodian's `update_whoami` reads and hashes. Staged ONLY by
#: `stage_identity_proposal` (readingroom/directory_profile.py), never through `stage_file` (the API, the app bridge).
IDENTITY_PROPOSAL = "/identity.proposed.json"


def plain_file_path(path: str) -> str:
    """The exact book path a PLAIN file is staged at (`stage_file`): a file in a code book's working copy,
    `/worktrees/<branch>/…`, a leaf of raw bytes at its own path as kilai's `file` writes it — or a tap's
    shelf-record bundle, `/shelf-records/<SID>.json` (`ops/shelf.py file --stage`). Refused: anything
    outside a worktree but that bundle, an empty / `.` / `..` segment, a character outside a conservative set (no control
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
    if _SHELF_BUNDLE.fullmatch(p):
        return p
    if not _WORKTREE.match(p) or len(segs) < 3:
        raise JoinError(f"{p}: plain files are a code book's working copy, under /worktrees/<branch>/ "
                        f"(or a tap's shelf-record bundle, /shelf-records/<SID>.json)")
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
        # checks of the WHOLE batch as it will land, run under the stage lock before anything is signed (the media
        # lists' one-type rule: readingroom/media_lists.py check_batch). Each raises JoinError to refuse the push.
        self.batch_checks: list = []
        # checks of ONE record at write time, `(archive, book, path, record)`, run under the stage lock for every record
        # staged here, whatever route it came from (the market's channel and listing rules: readingroom/market.py).
        # Each raises JoinError to refuse the write.
        self.write_checks: list = []
        #: `(archive, book) -> [path…]`: paths where an installed APP's staged change sits in this book's batch (the app
        #: bridge, readingroom/app_pushes.py). A caller that pins no actions cannot approve a batch holding them.
        self.app_owned_check = None

    # ------------------------------------------------------------- plumbing

    def _kilai_ops(self):
        return archivist.core_ops("kilai")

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
        """Replaced whole, never written in place: a room that dies part way keeps the log it had. The archivist's
        own writer makes the bytes (its file, its format), in a folder of its own beside the real one."""
        dep_dir = self._dep_dir(archive, book)
        scratch = os.path.join(dep_dir, ".pending-log.new")
        os.makedirs(scratch, exist_ok=True)
        self._kilai_ops().save_pending_log(scratch, kl.pending_log)
        os.replace(os.path.join(scratch, "pending-log.json"), os.path.join(dep_dir, "pending-log.json"))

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
        return self._stage_plain(archive, book, plain_file_path(path), data)

    def stage_identity_proposal(self, archive: str, book: str, data: bytes) -> dict:
        """Stage the person's identity proposal at `/identity.proposed.json` — in their PRINCIPAL book only. Not
        reachable through `stage_file` (no route or app can put a proposal there)."""
        pb = self.books.principal_book(archive) or {}
        if not pb.get("book") or pb["book"] != book:
            raise JoinError(f"{IDENTITY_PROPOSAL} is staged only in your principal book")
        return self._stage_plain(archive, book, IDENTITY_PROPOSAL, data)

    def stage_machine_bundle(self, archive: str, book: str, path: str, data: bytes) -> dict:
        """Stage the person's machine bundle (`register_machine`) or address bundle (`add_machine_address`) at its
        fixed path (`content.directory_machine`) — in their PRINCIPAL book only, and only at those two path shapes.
        Not reachable through `stage_file`."""
        from content import directory_machine as dm
        pb = self.books.principal_book(archive) or {}
        if not pb.get("book") or pb["book"] != book:
            raise JoinError("a machine bundle is staged only in your principal book")
        if not (dm.machine_of_bundle_path(path) or dm.machine_of_address_bundle_path(path)):
            raise JoinError(f"{path} is not a machine bundle path")
        return self._stage_plain(archive, book, path, data)

    def stage_cleanup_done(self, archive: str, book: str, path: str, data: bytes) -> dict:
        """Stage this machine's signed answer to a cleanup command (`readingroom.cleanup`) at
        `/cleanup/done/<command_id>.yobj` in its PRINCIPAL book only, as a PUBLIC leaf: the custodian reads the answer
        raw (`Databook.read_public`), as the command itself was delivered. Validated against the shared book-local
        type (`content.key_cleanup.KEY_CLEANUP_DONE_TYPE_DOC`) before a byte is stored. Nothing reaches the chain until
        the person pushes the batch. Not reachable through `stage_file`."""
        from content.action_log import ActionLog
        from content.cascade import normalize_path
        from content.key_cleanup import KEY_CLEANUP_DONE_TYPE_DOC
        from mnem_core.schema import _load, ytype_name
        pb = self.books.principal_book(archive) or {}
        if not pb.get("book") or pb["book"] != book:
            raise JoinError("a cleanup answer is staged only in your principal book")
        if not _CLEANUP_DONE_PATH_RE.fullmatch(path or ""):
            raise JoinError(f"{path} is not a cleanup answer path")
        if len(data) > PLAIN_FILE_MAX:
            raise JoinError(f"{path}: too large for a cleanup answer")

        def load(name: str) -> dict:
            return KEY_CLEANUP_DONE_TYPE_DOC if ytype_name(name) == "key_cleanup_done" else _load(ytype_name(name))

        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            p = normalize_path(path)
            data, ytype, facts = _call(kl._validated_record_facts, p, data, CLEANUP_DONE_YTYPE, load)
            with kl.staged_writes() as wb:         # durable at origin before the action is recorded
                kuri = wb.archiver.archive(data, wb.channel_id, key=kl.key, public=True)
            action = ActionLog().record_add(p, leaf_kuri=kuri, ytype=ytype, size=len(data), content_kuri=kuri,
                                            recorded_at=_now(), facts=facts)
            kl.pending_log.actions = [a for a in kl.pending_log.actions if a.path != p] + [action]
            self._save(archive, book, kl)
            return {"paths": [p], "kuri": kuri, "size": len(data), "public": True}

    def _stage_plain(self, archive: str, book: str, dest: str, data: bytes) -> dict:
        from content import navigate
        from content.action_log import ADD, DELETE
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
                    ignore: Optional[str] = None, also: Iterable[str] = (),
                    listings: Optional[dict] = None) -> Optional[str]:
        """The existing path, if any, that differs from `dest` ONLY in case at some segment — anchored
        (from the index) or staged (from the pending log). On a case-insensitive disk the two would fold into
        one on download, and as names they would be two things that read as one. `strict`: an index that
        can't answer refuses (a keep-case upload introduces mixed case, so it must be checked); otherwise
        the check is skipped and the result says so. `ignore`: a path (and everything under it) that is on
        its way out — a move's source — so a case-only rename is not refused for clashing with itself.
        `also`: paths about to be staged with this one (the rest of a group). `listings`: a caller's dict that keeps
        each folder's anchored names for the calls of ONE group, so a folder is asked for once, not once a record."""
        from .browse import BrowseService
        segs = dest.strip("/").split("/")
        staged = {a.path for a in kl.pending_log.actions} | set(also)
        browse = BrowseService(self.books)
        listings = {} if listings is None else listings

        def anchored(folder: str) -> Optional[set]:
            """The names the index lists in `folder`, or None when it did not answer."""
            if folder not in listings:
                try:
                    listings[folder] = {e.get("path", "").rstrip("/")
                                        for e in browse.list_all(archive, book, folder, limit=2000)}   # the index's most: asked per file
                except JoinError:
                    listings[folder] = None
            return listings[folder]

        for i in range(len(segs)):
            parent = "/" + "/".join(segs[:i])
            mine = parent.rstrip("/") + "/" + segs[i]
            names = set()
            for p in staged:                                # each staged path's name at THIS depth, same parent
                parts = p.strip("/").split("/")
                if len(parts) > i and parts[:i] == segs[:i]:
                    names.add("/" + "/".join(parts[:i + 1]))
            here = anchored(parent)
            if here is not None:
                names |= here
            elif strict:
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
            try:
                imported = json.loads(data)
            except ValueError:
                imported = None                    # not JSON: kilai's gate says so
            self._check_typed_list(archive, book, dest, imported)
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

    def _blobs(self, archive: str, book: str) -> BlobLedger:
        return BlobLedger(self._dep_dir(archive, book))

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
            self._blobs(archive, book).add(kuri, len(data), derivatives)
        return {"kuri": kuri, "ypath": ypath_for(book, kuri), "size": len(data), "derivative_kuris": derivatives}

    def put_file(self, archive: str, book: str, f, size: int, observe=None) -> dict:
        """`put_blob` for an open file of any size, a chunk at a time and never whole in memory. `observe(bytes)` sees each
        chunk as it is read, for a hash of the caller's own."""
        from content.files import ypath_for
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            put = _call(kl.put_stream, f, size_hint=size, in_flight=SEAL_IN_FLIGHT, observe=observe)
            self._blobs(archive, book).add(put["kuri"], int(put["size"]), list(put["derivative_kuris"]))
        return {"kuri": put["kuri"], "ypath": ypath_for(book, put["kuri"]), "size": int(put["size"]),
                "derivative_kuris": list(put["derivative_kuris"])}

    # The same two steps for a GROUP. One at a time, an importer's record costs ~10 round trips (each folder on its
    # path listed again, the root read again, two writes, the record read back), seconds each: days for 100,000
    # records. A group shares ONE bulk write, one root and one listing per folder. Every check is the single one's.

    def put_blobs(self, archive: str, book: str, datas: list) -> list:
        """`put_blob` for up to GROUP_MAX files, sealed into ONE bulk write: all of them durable, or none answered
        for. Same answers, in order. A file over CHUNK_THRESHOLD, or a group over it in total, is refused: such a
        file goes through `put_blob`, a chunk at a time."""
        from content.files import ypath_for
        if not datas or len(datas) > GROUP_MAX:
            raise JoinError(f"a group is 1 to {GROUP_MAX} files, not {len(datas)}")
        if sum(len(d) for d in datas) > CHUNK_THRESHOLD:
            raise JoinError(f"a group of files is at most {CHUNK_THRESHOLD} bytes in all; send fewer at once, and a "
                            "larger file on its own (POST …/blob)")

        def seal(kl) -> list:
            with kl.staged_writes() as b:
                return [b.archiver.archive(d, b.channel_id, key=kl.key) for d in datas]
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            kuris = _call(seal, kl)                # returned only once every one is durable at origin
            ledger = self._blobs(archive, book)
            for kuri, d in zip(kuris, datas):
                ledger.add(kuri, len(d), [kuri])
        return [{"kuri": k, "ypath": ypath_for(book, k), "size": len(d), "derivative_kuris": [k]}
                for k, d in zip(kuris, datas)]

    def stage_records(self, archive: str, book: str, items: list) -> list:
        """Stage a group of `.yobj` records, ALL OF THEM OR NONE: `[{path, data, derivatives?}]` →
        `[{path, kuri}]`. What `upload` does for one record (the place, a locked card, a name that differs only in
        case, the write checks, kilai's gate, the blobs it holds), with every record checked before any is sealed.
        A path must already be written the way an upload would write it; it is refused, never changed."""
        from dataclasses import replace
        from mnem_core.book_write import seal_add_action
        from mnem_core.kilai import DEFAULT_LEAF_YTYPE
        if not items or len(items) > GROUP_MAX:
            raise JoinError(f"a group is 1 to {GROUP_MAX} records, not {len(items)}")
        if sum(len(i["data"]) for i in items) > CHUNK_THRESHOLD:
            raise JoinError(f"a group of records is at most {CHUNK_THRESHOLD} bytes in all; send fewer at once")
        now = _now()
        with self.stage_lock(archive, book), self.pinned_root(archive, book) as root:
            kl, _ = self._kl(archive, book)
            resolver = kl._local_type_resolver(root=root or None)
            listings: dict = {}
            ready: dict = {}
            for it in items:
                dest, data = it["path"], it["data"]
                if not dest.endswith(".yobj") or record_dest(*dest.rsplit("/", 1)) != dest:
                    raise JoinError(f"{dest!r} is not a record's path as this room writes them; nothing was staged")
                if dest in ready:
                    raise JoinError(f"{dest} is in this group twice; nothing was staged")
                self._refuse_qrcards_case(dest)
                self._refuse_locked_card(archive, book, dest)
                clash = self._case_clash(archive, book, kl, dest, strict=False, also=ready, listings=listings)
                if clash:
                    raise JoinError(f"{dest} differs only in case from {clash}; nothing was staged")
                try:
                    record = json.loads(data)
                except ValueError:
                    record = None                  # not JSON: kilai's gate says so
                self._check_typed_list(archive, book, dest, record)
                kuris, held = self._expand_derivatives(archive, book, it.get("derivatives") or [])
                ready[dest] = (*_call(kl._validated_record_facts, dest, data, DEFAULT_LEAF_YTYPE, resolver=resolver),
                               tuple(kuris), held)

            sealed: dict = {}

            def seal() -> list:
                with kl.staged_writes() as b:
                    out = []
                    for dest, (data, ytype, facts, kuris, held) in ready.items():
                        kuri, act = seal_add_action(b.archiver, b.channel_id, dest, data, key=kl.key, ytype=ytype,
                                                  recorded_at=now, facts=facts)
                        out.append(replace(act, derivative_kuris=kuris, size=int(act.size) + held))
                        sealed[kuri] = b.archiver.store.get(kuri)
                return out
            actions = _call(seal)                  # all durable at origin; only now does the log name them
            before = list(kl.pending_log.actions)
            try:
                kl.pending_log.actions = [a for a in before if a.path not in ready] + actions
                self._save(archive, book, kl)
            except BaseException:
                kl.pending_log.actions = before    # all or none: the log as it was, not one a restart would lose
                raise
            # the sheet reads every staged record; `upload` leaves each in the read cache by reading it back. The
            # records only: a file's bytes are never kept here (`cache_writes=False`, books.py)
            remember = getattr(getattr(kl._proxy_store(), "backend", None), "remember", None)
            if callable(remember):
                remember(sealed.items())
        return [{"path": a.path, "kuri": a.content_kuri} for a in actions]

    def _expand_derivatives(self, archive: str, book: str, kuris: list) -> tuple[list, int]:
        blobs = self._blobs(archive, book)
        out, total = [], 0
        for k in kuris:
            put = blobs.get(k)
            if put is None:
                raise JoinError(f"{k} was not put into this book through this room — put the file first "
                                f"(POST …/blob), then name the kuri it returned")
            out.extend(put["derivative_kuris"])
            total += put["size"]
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
        # private names come from mnem-core itself: `content.book_local_types` re-exports only `_semver` of them
        from mnem_core.book_local_types import _semver, _version_declared, local_type_path
        from content.schema import available
        from content.tree import canonical_json

        from .bookmark import TYPE_NAMES as BOOKMARK_TYPES
        from .card import CARD_TYPE_NAME
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name or ""):
            raise JoinError("a type name is lowercase letters, digits and _ (e.g. field_note)")
        if not isinstance(doc, dict) or doc.get("name") != name or doc.get("$role") != "type-definition":
            raise JoinError("the type doc must be a type-definition whose `name` is the one given")
        from .presentations import TYPE_NAMES as DECK_TYPES
        from .lists import LIST_TYPE_NAME
        from .room import STAR_TYPE_NAME
        if (name in BOOKMARK_TYPES or name in DECK_TYPES
                or name in (CARD_TYPE_NAME, LIST_TYPE_NAME, STAR_TYPE_NAME, "ytype")
                or available(name)):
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

    def _check_typed_list(self, archive: str, book: str, path: str, record) -> None:
        """A media list holds items of ONE yType (readingroom/media_lists.py, design §11b): every record staged
        through this service meets the rule here, at write time, whatever route or UI it came from — a media type
        spelled any way but `/ytypes/<name>/` is refused, and a book-local type that inherits a list kind is a
        list. The batch is checked again at /approve (`batch_checks`). Callers hold the stage lock."""
        from .media_lists import check_write
        check_write(self, archive, book, path, record)
        for check in self.write_checks:
            check(archive, book, path, record)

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
            self._check_typed_list(archive, book, path, record)
            kl, _ = self._kl(archive, book)
            # restage_record is kilai's EDIT: it carries the source statistics (the media + thumbnail
            # bytes the leaf holds by address) and re-names the blobs, so a rename of a 4 MB picture's
            # record does not shrink the folder, its stats and the commit to the yObj alone
            _call(kl.restage_record, path, canonical_json(record).encode(), recorded_at=_now())
            self._save(archive, book, kl)
        return {"path": path}

    def edit_records(self, archive: str, book: str, items: list) -> dict:
        """Re-stage MANY records at their own paths under ONE stage lock and ONE save, all or nothing (E3).

        `items` is a list of `(path, record)`. Every record is checked before any is written (the path's one
        spelling, `.yobj`, a declared ytype, a locked card, no path twice); then each goes through kilai's own
        gate (`restage_record`, the same one `edit_record` uses). The first refusal puts the pending log back
        exactly as it was and saves nothing, so a batch is never half-staged: the refusal names the record and
        says nothing was staged. Blobs a refused record had already sealed stay in the store by address,
        unreferenced, which is what the store is for.

        A caller that reads the records it edits must read them under `stage_lock` too (the lock is re-entrant):
        `GraphService.restage_batch` does, so an edge added in another tab between the read and the write waits
        for the batch instead of being lost."""
        from content.cascade import normalize_path
        from content.tree import canonical_json

        if not isinstance(items, list) or not items:
            raise JoinError("a batch re-stage names at least one record")
        checked, seen = [], set()
        for path, record in items:
            path = normalize_path(self._canonical(path, "record path", folder_ok=True))
            if not isinstance(record, dict) or not record.get("ytype"):
                raise JoinError(f"{path}: the record has no ytype — every yObj declares one; nothing was staged")
            if not path.endswith(".yobj"):
                raise JoinError(f"{path}: a record is staged at a `.yobj` path; nothing was staged")
            if path in seen:
                raise JoinError(f"{path} is named twice in one batch; nothing was staged")
            seen.add(path)
            self._refuse_qrcards_case(path)
            checked.append((path, canonical_json(record).encode()))
        with self.stage_lock(archive, book):
            for path, _ in checked:
                self._refuse_locked_card(archive, book, path)
            for path, record in items:
                self._check_typed_list(archive, book, normalize_path(self._canonical(path, "record path",
                                                                                     folder_ok=True)), record)
            kl, _ = self._kl(archive, book)
            before = list(kl.pending_log.actions)
            try:
                for path, data in checked:
                    try:
                        _call(kl.restage_record, path, data, recorded_at=_now())
                    except JoinError as e:
                        raise JoinError(f"{path}: {e} — nothing in this batch was staged") from e
                # INSIDE the rollback: a save that fails must not leave the batch in memory for the next write
                # to save under someone else's action
                self._save(archive, book, kl)
            except BaseException:
                kl.pending_log.actions = before          # all or nothing: the log as it was, unsaved
                raise
        return {"paths": [p for p, _ in checked], "count": len(checked)}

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
        re-uploading: each record is staged at the new path with the same bytes, so its `source.ypath` /
        `thumbnail.ypath` still name the same sealed blobs (the one change: a plain-path `graph[]` edge to a record
        that moves with it is re-pointed to its new path), and the old path is retired. Nothing anchors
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
                if not copy and new.endswith(".yobj"):
                    # a MOVE re-points the plain-path edges of the records it moves that name a record moved with
                    # them (a record linking to its sibling in the same folder): the old path is retired, so the edge
                    # would point at nothing. ONLY records that really land at the new path: a sibling staged for
                    # deletion is not among `leaves`, its edge keeps the old path and the gate still refuses it.
                    # A copy keeps them (they still name the originals, which stay).
                    data = self._repoint_moved_edges(data, {q: dst + q[len(src):] for q in leaves})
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
                self._save(archive, book, kl)      # inside the rollback: a failed save leaves nothing in memory
            except BaseException:
                kl.pending_log.actions = before
                raise
        return {"src": src, "dst": dst, ("copied" if copy else "moved"): moved}

    @staticmethod
    def _repoint_moved_edges(record: bytes, moved: dict) -> bytes:
        """`record` with each `graph[]` edge whose plain-path `yobj` names a record in `moved` ({old path: new path},
        the leaves a move really lands) re-pointed to its new path; the bytes unchanged when no edge does (or the
        record is not a JSON object). An edge to anything else, even under the moved folder, is left as it is."""
        from content.cascade import normalize_path
        from content.tree import canonical_json
        try:
            rec = json.loads(record)
        except (ValueError, UnicodeDecodeError):
            return record
        edges = rec.get("graph") if isinstance(rec, dict) else None
        if not isinstance(edges, list):
            return record
        changed = False
        for e in edges:
            t = e.get("yobj") if isinstance(e, dict) else None
            if isinstance(t, str) and t.startswith("/"):
                try:
                    new = moved.get(normalize_path(t))
                except Exception:  # noqa: BLE001 — a path that does not normalise names nothing moved
                    new = None
                if new:
                    e["yobj"] = new
                    changed = True
        return canonical_json(rec).encode() if changed else record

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
                # graph coverage (E3, C.5): the line the sheet shows and the soft gate in `approve` keys on
                "coverage": self._coverage_with_waiting(archive, book,
                                                        [(r["path"], r.get("record")) for r in rows
                                                         if r["kind"] == "add" and r["path"].endswith(".yobj")],
                                                        kl=kl),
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

    #: How long `waiting_targets` waits for ANOTHER book's stage lock (once per book per call) before reading its
    #: pending log without it.
    OTHER_BOOK_LOCK_WAIT = 2.0

    #: What each kind of waiting target asks the person to do (the sheet's line and the refusal both say it).
    WAITING_FIX = {"staged, not pushed": "push that book first",
                   "staged for deletion there": "unstage the deletion there, or drop the edge",
                   "deletion not pushed there": "push that book first",
                   "staged for deletion in this batch": "unstage the deletion, drop the edge, or (if it was moved) point it at the new path",
                   "not in that book": "drop the edge, or point it at a record that is there",
                   "not in this book": "drop the edge, or point it at a record that is there",
                   "could not be read": "try again when that book opens; nothing can be checked until then"}

    def _pending_actions(self, archive: str, book: str, kl) -> list:
        """Another book's staged actions, READ ONLY: its in-memory log when it holds one, else a copy loaded from
        disk into a local. Never `_kl`, which assigns a loaded log to `kl.pending_log` when the in-memory one is
        empty: read between a push clearing that log and saving it, it would put the pushed batch back."""
        if kl.pending_log.actions:
            return list(kl.pending_log.actions)
        return list(self._kilai_ops().load_pending_log(self._dep_dir(archive, book)).actions)

    #: `ctx["live"]` when the live root could not be read: every target of that book that nothing staged decides
    #: answers `unknown` at once, so a relay that hangs is waited for once per book per call, not once per target.
    _LIVE_FAILED = "live root unreadable"

    @staticmethod
    def _staged_state(actions, tp: str) -> str:
        """`deleted` when the last staged action at `tp` or above it is a deletion, else `anchored` (read: not
        refused). For an edge that is checked only against this batch (a same-book edge stored as a plain path)."""
        last = None
        for a in actions:
            if a.path == tp or tp.startswith(a.path.rstrip("/") + "/"):
                last = a.kind
        return "deleted" if last is not None and last != "add" else "anchored"

    @classmethod
    def _target_state(cls, actions, kl, tp: str, ctx: dict) -> str:
        """Where `tp` stands in one book: `deleted` (the last staged action at it or above it is a deletion),
        `anchored` (origin holds it as a leaf or a folder, so a staged add at it is an edit), `added` (not at origin,
        and staged as an add, or a folder this batch makes by staging under it), `absent`, or `unknown` (nothing
        staged at it and origin unreadable).

        Origin is read at the LIVE root (`_origin_root()`, once per book per call, kept in `ctx`), never at the
        worktree's `known_root` alone: that moves only when this room pushes the book, so a record another writer
        pushed (a teammate, another machine, the concierge, the CLI) is absent at it and there at the live root, and
        one another writer DELETED is still there at it and gone at the live root. A live root that cannot be read
        is remembered in `ctx` and answers `unknown` for the book's remaining targets."""
        from content import navigate
        last = None
        under = False
        for a in actions:
            if a.path == tp or tp.startswith(a.path.rstrip("/") + "/"):
                last = a.kind
            elif a.kind == "add" and a.path.startswith(tp.rstrip("/") + "/"):
                under = True
        if last is not None and last != "add":
            return "deleted"
        cache = ctx.setdefault("cache", {})
        try:
            if "live" not in ctx:
                try:
                    ctx["live"] = kl._origin_root()
                except Exception:  # noqa: BLE001 — an origin that cannot be read says nothing either way
                    ctx["live"] = cls._LIVE_FAILED
            if ctx["live"] == cls._LIVE_FAILED:
                kind = "unknown"
            else:
                root = ctx["live"] or kl.origin.known_root          # an empty live root: the last root this room saw
                kind = navigate.classify(kl._proxy_store(), root, tp, cache=cache)[0] if root else "absent"
        except Exception:  # noqa: BLE001 — a root whose tree cannot be read says nothing either way
            kind = "unknown"
        if kind in ("leaf", "folder"):
            return "anchored"                   # there; a staged add at it is an edit, which never removes it
        if last == "add" or under:
            return "added"
        return kind if kind == "unknown" else "absent"

    def waiting_targets(self, archive: str, book: str, rows, kl=None) -> list:
        """Edges in `rows` ((path, record) of this batch of `book`) whose metarium:// target is not a record that is
        there, in a book this room holds: staged in ANOTHER book and not pushed there yet (pushing this book first
        would land an edge pointing at nothing; entities are pushed FIRST), staged for deletion (there or in this
        batch), or neither anchored nor staged as an add (it was deleted, or never was). Graph review C.3: "an edge
        points at a record that exists, or one staged in the same push", so a target staged as an add in THIS batch
        is not waiting (a conversation's rel:creates edge to its own .cast). THIS book is decided the way
        `graph._edge_target` decides it, by chain genesis + channel, never by which archive `locate` finds.

        Read-only. Each other book is read ONCE per call, for all its targets: under its stage lock when that lock is
        free within `OTHER_BOOK_LOCK_WAIT`, otherwise without it (a possibly stale read). Two pushes, of X linking to
        Y and of Y linking to X, each hold their own book's lock while they check, and waiting on each other's would
        deadlock them. A book that cannot be opened is reported (`could not be read`), never fails the sheet."""
        from content.cascade import normalize_path

        from .conversation import ConversationError, parse_uri
        from .metarium import MetariumService
        here_genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        try:
            here_channel = int(self.books.coords(archive, book)["channel"])
        except (JoinError, KeyError, TypeError, ValueError):
            here_channel = None
        located: dict = {}
        edges: list = []          # (from path, target, where, here, normalised path, is a conversation log, plain path)
        for path, record in rows:
            # a CONVERSATION record is a log: its edges name what the session acted on, and a record it deleted (or
            # staged and dropped) is still what it acted on. It is held only for what the push order can still
            # change (a target staged in another book and not pushed there, added or deleted), never for a target
            # that is not there, nor for one deleted in its own batch.
            log = graph_exempt_kind(path, record.get("ytype") if isinstance(record, dict) else None) == "conversation"
            for e in (record.get("graph") or []) if isinstance(record, dict) else []:
                target = e.get("yobj") if isinstance(e, dict) else None
                if isinstance(target, str) and target.startswith("/"):
                    # a SAME-BOOK edge is stored as a plain path (graph/batch). Only a deletion staged in this very
                    # batch is checked for it (see `plain` below): older records may hold plain edges that point at
                    # nothing, and refusing every one of them would hold pushes that never touched them
                    try:
                        tp_plain = normalize_path(target)
                    except Exception:  # noqa: BLE001 — a path that does not normalise is not checked here
                        continue
                    edges.append((path, target, {"archive": archive, "book": book, "label": None}, True, tp_plain,
                                  log, True))
                    continue
                if not isinstance(target, str) or not target.startswith("metarium://"):
                    continue
                try:
                    parts = parse_uri(target)
                except ConversationError:
                    continue
                here = here_genesis == parts["genesis"] and here_channel == parts["channel"]
                if here:
                    where = {"archive": archive, "book": book, "label": None}
                else:
                    key = (parts["genesis"], parts["channel"])
                    if key not in located:
                        try:
                            located[key] = MetariumService(self.books, None).locate(*key)
                        except JoinError:
                            located[key] = None  # a book this room does not hold: nothing it can say about it
                    where = located[key]
                    if not where:
                        continue
                edges.append((path, target, where, here, normalize_path(parts["path"]), log, False))

        states: dict = {}          # ((archive, book), path) -> state
        by_book: dict = {}
        origin_needed = {(e[2]["archive"], e[2]["book"], e[4]) for e in edges if not e[6]}
        for _f, _t, where, here, tp, _l, _p in edges:
            by_book.setdefault((where["archive"], where["book"], here), set()).add(tp)
        for (a_, b_, here), paths in by_book.items():
            ctx: dict = {}
            if here:
                k = kl if kl is not None else self._kl(archive, book)[0]
                for tp in paths:
                    if (a_, b_, tp) in origin_needed:
                        states[((a_, b_), tp)] = self._target_state(k.pending_log.actions, k, tp, ctx)
                    else:      # only plain-path edges name it: a staged deletion is all that is checked, no chain read
                        states[((a_, b_), tp)] = self._staged_state(k.pending_log.actions, tp)
                continue
            lock = self.stage_lock(a_, b_)
            held = lock.acquire(timeout=self.OTHER_BOOK_LOCK_WAIT)
            try:
                try:
                    k2 = self.books.worktree(a_, b_)[0]
                    actions = self._pending_actions(a_, b_, k2)
                except Exception:  # noqa: BLE001 — another book that will not open never fails THIS book's sheet
                    k2 = None
                for tp in paths:
                    states[((a_, b_), tp)] = ("unreadable" if k2 is None
                                              else self._target_state(actions, k2, tp, ctx))
            finally:
                if held:
                    lock.release()

        out = []
        for path, target, where, here, tp, log, plain in edges:
            st = states[((where["archive"], where["book"]), tp)]
            if st == "anchored" or (st == "added" and here):
                continue
            if plain and st != "deleted":
                continue
            if log and (st in ("absent", "unknown") or (st == "deleted" and here)):
                continue
            why = {"added": "staged, not pushed",
                   "deleted": ("staged for deletion in this batch" if here else
                               "deletion not pushed there" if log else "staged for deletion there"),
                   "absent": "not in this book" if here else "not in that book",
                   "unknown": "could not be read", "unreadable": "could not be read"}[st]
            out.append({"from": path, "target": target, "archive": where["archive"], "book": where["book"],
                        "book_label": "this book" if here else where.get("label"),
                        "why": why, "fix": self.WAITING_FIX[why]})
        return out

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
        except Exception:  # noqa: BLE001 — the view degrades to the kuri alone
            return None
        try:
            return json.loads(unseal(raw, kl.key, context=_context(kl.origin.channel_id)))
        except Exception:  # noqa: BLE001
            pass
        try:
            # a PUBLIC leaf (a cleanup answer, `stage_cleanup_done`) is stored plaintext: read it as it is
            obj = json.loads(bytes(raw))
            return obj if isinstance(obj, dict) else None
        except Exception:  # noqa: BLE001 — the view degrades to the kuri alone
            return None

    @staticmethod
    def action_key(a) -> list:
        """One staged action as the app bridge pins it: `[kind, path, leaf_kuri, content_kuri, recorded_at]`. The leaf
        kuri is the exact leaf an add puts (or a delete expects); `recorded_at` makes each staging its own, so the same
        bytes staged again (by the person, after the app's was unstaged) is a different action."""
        return [a.kind, a.path, a.leaf_kuri or "", a.content_kuri or "", a.recorded_at or ""]

    def actions_at(self, archive: str, book: str, paths) -> list:
        """The staged actions at `paths`, in log order, as `action_key`s (the acting identity's batch)."""
        from content.cascade import normalize_path
        want = {normalize_path(p) for p in paths}
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            return [self.action_key(a) for a in kl.pending_log.actions if a.path in want]

    def staged_paths(self, archive: str, book: str) -> set:
        """Every path with a staged action, straight from the pending log (no origin or store reads, unlike `pending`)."""
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            return {a.path for a in kl.pending_log.actions}

    def unstage_exact(self, archive: str, book: str, keys: list) -> list:
        """Unstage exactly the actions named by `keys` (`action_key`s) that are still staged, in one locked pass;
        anything else at those paths (the person's own re-stage) stays. Returns the keys removed."""
        want = [tuple(k) for k in keys]
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            kept, removed = [], []
            pool = list(want)
            for a in kl.pending_log.actions:
                k = tuple(self.action_key(a))
                if k in pool:
                    pool.remove(k)
                    removed.append(list(k))
                else:
                    kept.append(a)
            if removed:
                kl.pending_log.actions = kept
                self._save(archive, book, kl)
            return removed

    def refuse_app_staged(self, archive: str, book: str) -> None:
        """Under the stage lock: refuse a push from anywhere but the app's own request while an app has changes staged in this book."""
        if self.app_owned_check is None:
            return
        try:
            theirs = self.app_owned_check(archive, book)
        except OSError as e:
            raise JoinError(f"could not check whether an app staged changes here ({e}); nothing was pushed")
        if theirs:
            raise JoinError(
                f"an app staged changes in this book ({', '.join(theirs[:5])}"
                f"{' …' if len(theirs) > 5 else ''}); an app can still change them while you read, so they are "
                "pushed only from that app's own push request (Services → the request), which pins exactly "
                "what you read. Cancel that request or unstage them first. Nothing was pushed.")

    def approve(self, archive: str, book: str, message: Optional[str] = None,
                expect_paths: Optional[list] = None, expect_identity: Optional[str] = None,
                expect_actions: Optional[list] = None, confirm_unlinked: Optional[list] = None,
                graph_exempt: Optional[str] = None, graph_exempt_paths: Optional[list] = None) -> dict:
        """The user's approval — push the whole staged batch as ONE commit, signed by the
        user's key. Returns the push outcome + the anchored commit rendered for the
        receipt view.

        THE SOFT GATE (E3; entities plan C.5, skill mnem-graph-review). A batch holding items with no `graph[]` edge
        is pushed only with `confirm_unlinked` naming EXACTLY those items (a second confirmation, for this batch
        only); otherwise `UnlinkedItems` is raised before anything is signed, carrying the coverage. It lives here,
        on the one write path, so the review page, the browse sheet, a draft push and the scripts all meet it.
        `graph_exempt` is for the room's own callers that push system records rather than intake (an NFT ledger
        entry, an app's pinned push): a reason, never reachable over HTTP, and recorded with the push like a
        confirmation is. With `graph_exempt_paths` the exemption covers ONLY those paths (a crossing's own records)
        and everything else in the batch meets the gate as usual."""
        # THE APPROVAL IS ALSO ABOUT A SIGNER. A batch reviewed as one identity and approved after a
        # switch would be pushed from the OTHER identity's worktree with ITS key — and `expect_paths`
        # cannot tell, since two identities can stage the same paths. A caller that names the identity
        # it reviewed under is refused when the room now acts as another; nothing is pushed.
        # A CHAIN THAT SLEEPS IS WOKEN BEFORE ANYTHING IS CHECKED, so that every check below is about the batch, the signer and the
        # head as they are when it is signed. From a page it is awake already (chain_awake.ACTS).
        awake = getattr(self.books, "awake", None)
        if awake is not None:
            awake.need(archive)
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
            # UNDER THE STAGE LOCK: checked earlier, an app's write could slip in between the check and the lock, and a
            # caller that sends no paths (the review page) would push it unseen
            if expect_actions is None:
                self.refuse_app_staged(archive, book)
            with chain_awake.acting():
                for check in self.batch_checks:
                    check(archive, book)
                return self._approve_locked(archive, book, message, expect_paths, expect_actions,
                                            confirm_unlinked, graph_exempt, graph_exempt_paths)
        finally:
            lock.release()

    def _coverage_with_waiting(self, archive: str, book: str, rows, exempt_paths=(), kl=None) -> dict:
        cov = coverage_of(rows, exempt_paths)
        cov["waiting_targets"] = self.waiting_targets(archive, book, rows, kl=kl)
        unpushed = [w for w in cov["waiting_targets"] if w["why"] == "staged, not pushed"]
        if unpushed:
            books = sorted({w.get("book_label") or w["book"] for w in unpushed})
            cov["line"] += (f"; {len(unpushed)} edge(s) point at records not pushed yet in "
                            f"{', '.join(books)}: push that first")
        for why in sorted({w["why"] for w in cov["waiting_targets"]} - {"staged, not pushed"}):
            these = [w for w in cov["waiting_targets"] if w["why"] == why]
            books = sorted({w.get("book_label") or w["book"] for w in these})
            cov["line"] += (f"; {len(these)} edge(s) point at records {why} ({', '.join(books)}): "
                            f"{self.WAITING_FIX[why]}")
        return cov

    def batch_coverage(self, archive: str, book: str) -> dict:
        """The coverage of the staged batch as `pending` shows it, without the rows (no origin read per row): the line,
        the items with no edge, and `waiting_targets`. For a page that shows the line and asks for no second
        confirmation (an app's push request, Services)."""
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            return self._coverage_with_waiting(archive, book, self._batch_rows(kl), kl=kl)

    def _batch_rows(self, kl) -> list:
        return [(a.path, self._staged_record(kl, a.content_kuri)) for a in kl.pending_log.actions
                if a.kind == "add" and a.path.endswith(".yobj")]

    def check_graph_gate(self, archive: str, book: str, confirm_unlinked: Optional[list] = None) -> dict:
        """The soft gate as `approve` would meet it now, without pushing: the coverage, or `UnlinkedItems`. For a
        caller that pushes several books and must refuse before the FIRST is signed (a draft push)."""
        with self.stage_lock(archive, book):
            kl, _ = self._kl(archive, book)
            return self._graph_gate(kl, confirm_unlinked, None, archive=archive, book=book)

    def _graph_gate(self, kl, confirm_unlinked: Optional[list], exempt: Optional[str],
                    exempt_paths: Optional[list] = None, archive: Optional[str] = None,
                    book: Optional[str] = None) -> dict:
        """The coverage of the staged batch and what let it through, or `UnlinkedItems` (see `approve`).

        A confirmation must name EXACTLY the items with no edges now: a missing item, an extra one, or a list sent
        when no item lacks edges any more is refused, because the person confirmed a list that is not this batch."""
        rows = self._batch_rows(kl)
        scoped = exempt and exempt_paths is not None
        cov = (self._coverage_with_waiting(archive, book, rows, exempt_paths if scoped else (), kl=kl)
               if archive and book else coverage_of(rows, exempt_paths if scoped else ()))
        gate = {"coverage": cov}
        # NO EDGE TO NOTHING (C.3), a refusal and not a confirmation: this batch links to a record that is only staged
        # in another book (push that book first: the entities volume before the content book), or to one that is
        # staged for deletion, or is not there at all (unstage the deletion, or drop the edge). Nothing was pushed.
        waiting = cov.get("waiting_targets") or []
        if waiting:
            shown = "; ".join(f"{w['from']} → {w['target']} ({w['why']} in {w.get('book_label') or w['book']}: "
                              f"{w.get('fix') or self.WAITING_FIX.get(w['why'], '')})"
                              for w in waiting[:5]) + (" …" if len(waiting) > 5 else "")
            what = ("are not pushed yet" if all(w["why"] == "staged, not pushed" for w in waiting)
                    else "are not pushed yet, or are not there to point at")
            raise WaitingTargets(f"{len(waiting)} edge(s) in this batch point at records that {what}: {shown}. "
                                 "No pushed edge may point at nothing. Nothing was pushed.", cov)
        if exempt and not scoped:
            gate["exempt"] = exempt
            return gate
        if scoped:
            gate["exempt"] = exempt
            gate["exempt_paths"] = sorted(set(exempt_paths))
        named = sorted({p.strip() for p in (confirm_unlinked or []) if p and p.strip()})
        if named == cov["unlinked"]:
            if named:
                gate["confirmed_unlinked"] = cov["unlinked"]
            return gate
        shown = ", ".join(cov["unlinked"][:8]) + (" …" if len(cov["unlinked"]) > 8 else "")
        if named:
            extra = sorted(set(named) - set(cov["unlinked"]))
            raise UnlinkedItems(
                f"{cov['line']}: the items with no edges are not the ones you confirmed"
                + (f" ({shown})" if shown else "")
                + (f"; you also confirmed {', '.join(extra[:8])}, which is not an item with no edges in this batch"
                   if extra else "")
                + ", so nothing was pushed. Look at the batch again and confirm the items that have none now.", cov)
        raise UnlinkedItems(
            f"{cov['line']}: {shown}. The graph review round links each item before a push. If this batch is thin "
            "for a good reason, push again confirming these items (confirm_unlinked). Nothing was pushed.", cov)

    def _record_gate(self, archive: str, book: str, gate: dict, out: dict) -> None:
        """A push that went through the soft gate on a second confirmation, or on an exemption, is recorded: in the
        push's own answer, and in an append-only log beside the book's worktree (`graph-gate.jsonl`)."""
        out["graph_gate"] = gate
        if not (gate.get("confirmed_unlinked") or gate.get("exempt")):
            return
        try:
            who = self.books.join.active_identity(archive)
        except Exception:  # noqa: BLE001 — the push landed; the record of it never turns it into an error
            who = None
        line = {"at": _now(), "identity": who, "book": book,
                "commit_kuri": out.get("commit_kuri"), "coverage": gate["coverage"]["line"],
                **({"confirmed_unlinked": gate["confirmed_unlinked"]} if gate.get("confirmed_unlinked") else {}),
                **({"exempt": gate["exempt"]} if gate.get("exempt") else {}),
                **({"exempt_paths": gate["exempt_paths"]} if gate.get("exempt_paths") else {})}
        try:
            dep_dir = self._dep_dir(archive, book)
            os.makedirs(dep_dir, exist_ok=True)
            with open(os.path.join(dep_dir, "graph-gate.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(line, sort_keys=True) + "\n")
        except OSError as e:
            out["state_warning"] = ((out.get("state_warning") + "; ") if out.get("state_warning") else "") + \
                f"pushed, but the second confirmation was not written to the local log ({type(e).__name__})"

    def _approve_locked(self, archive: str, book: str, message: Optional[str] = None,
                        expect_paths: Optional[list] = None, expect_actions: Optional[list] = None,
                        confirm_unlinked: Optional[list] = None, graph_exempt: Optional[str] = None,
                        graph_exempt_paths: Optional[list] = None) -> dict:
        chain_awake.same_batch()            # what was confirmed before the chain was woken, checked where nothing can change it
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
        # THE APPROVAL IS ALSO ABOUT CONTENT (the app bridge, readingroom/app_pushes.py): a caller that pinned each
        # action (`action_key`: kind, path, leaf, bytes) is refused when anything was re-staged since, even at the
        # same paths — checked here, under the stage lock, so nothing can change between this check and the push
        if expect_actions is not None:
            have_actions = [self.action_key(a) for a in kl.pending_log.actions]
            if have_actions != [list(k) for k in expect_actions]:
                raise JoinError("what is staged changed since you looked (the same paths, different content or "
                                "changes), so nothing was stored — look again")
        # the commit message is the USER's — it travels in the commit yObj (summary.title) and is what
        # every reader of the book sees in the feed; a push never falls back to a machine default
        msg = (message or ops.load_pending_message(dep_dir) or "").strip()
        if not msg:
            raise JoinError("a commit message is required — say what this batch is before pushing")
        # the soft gate, UNDER THE STAGE LOCK and before the signature: what is confirmed is what is pushed
        gate = self._graph_gate(kl, confirm_unlinked, graph_exempt, graph_exempt_paths, archive=archive, book=book)
        try:
            res = _call(kl.push_shallow, signer=signer, committed_at=_now(), message=msg)
        except Exception as e:
            if "inability to pay some fees" in str(e).lower():
                raise NoFee(f"{e}") from e
            raise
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
            self._record_gate(archive, book, gate, out)
            if out["commit_kuri"]:
                try:
                    out["commit"] = self.commit_view(archive, book, out["commit_kuri"])
                except Exception as e:  # noqa: BLE001
                    out["receipt_error"] = f"{type(e).__name__}: {e}"
            view = out.get("commit") or {}
            with contextlib.suppress(Exception):      # a note for `head`, never worth a landed push
                self.books.note_push(archive, book, out["commit_kuri"], out["origin_root"], view.get("seq"),
                                     view.get("from_root_kuri"))
            with contextlib.suppress(Exception):      # and one for the person's first steps
                first_steps.note_push(self.books.join, archive, self.books.coords(archive, book).get("label"), book,
                                      out["commit_kuri"], _now())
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
                "from_root_kuri": commit.get("from_root_kuri"),
                "signer": commit.get("signer"), "signature": commit.get("signature"),
                "message": (commit.get("summary") or {}).get("title"),
                "documents": commit.get("documents") or [],
                "size_delta_bytes": commit.get("size_delta_bytes")}
