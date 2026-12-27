"""Lists (docs/lists-and-feeds-build-plan.md §2, PR L1): a list is a FOLDER holding a `list.yobj` marker.

    <folder>/list.yobj      ytype /ytypes/room_list/ (book-local, inherits yettagam /ytypes/list/)

The marker carries what the room shows (`label`), what the room does with the list (`role`), how it is shown
(`view`, folder by default) and in what order (`sort`). Its members are what sits under the folder, so the
marker's own `items[]` stays empty. `source` (optional, a metarium:// URI) says the members live elsewhere.

The type ships in `readingroom/types/room_list.ytype` and is filed into a book's `/.ytypes/` the way the archive
card's type is (card.ensure_local_type: staged when absent or older, in the same batch, before the marker).
Writes only STAGE; pushing is `/approve`, on the person's word.

Discovery never walks a whole book: `find` lists `/lists/` and `/collections/` through the index, and their child
folders to two levels below each root.
"""
from __future__ import annotations

import uuid as _uuid
from datetime import datetime, timezone
from typing import Optional

from .books import BookService
from .browse import BrowseService
from .session import JoinError
from .staging import StagingService

LIST_TYPE_NAME = "room_list"
LIST_YTYPE = f"/ytypes/{LIST_TYPE_NAME}/"
MARKER = "list.yobj"
ROLES = ("my-feed", "likes", "bookmarks", "subscriptions", "starred", "ingress", "actants", "ai-sessions",
         "custom")
VIEWS = ("folder", "timeline", "feed", "inbox", "cards", "table")
SORTS = ("name", "newest")
ROOTS = ("/lists/", "/collections/", "/timeline/", "/timelines/")
TYPE_VERSION = "1.1.0"             # room_list 1.1.0: + item_ytype, dated (additive; 1.0.0 lists read unchanged)
TIMELINE_ROOT = "/timeline/"       # a book's own timeline: the marker is /timeline/list.yobj
TIMELINES_ROOT = "/timelines/"     # further timelines: /timelines/<name>/list.yobj
FIND_DEPTH = 2                     # folders below each root that are looked at
_NAME_SORTED_VIEWS = ("folder", "cards", "table")


def timeline_folder_of(path: str) -> Optional[str]:
    """The timeline folder a path is in (`/timeline/` or `/timelines/<name>/`), or None. A timeline is ONLY at one of
    these two places (design E7): that is what keeps both discovery and the one-type check a string test, never a
    walk up the tree."""
    if path.startswith(TIMELINE_ROOT):
        return TIMELINE_ROOT
    if path.startswith(TIMELINES_ROOT):
        seg = path[len(TIMELINES_ROOT):].split("/", 1)
        if len(seg) == 2 and seg[0]:
            return f"{TIMELINES_ROOT}{seg[0]}/"
    return None


def is_timeline_folder(folder: str) -> bool:
    return timeline_folder_of(folder) == folder


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_sort(view: str) -> str:
    return "name" if view in _NAME_SORTED_VIEWS else "newest"


def norm_folder(folder: str) -> str:
    """A list folder in ONE spelling: absolute, ending in `/`. A missing trailing `/` is added; the book root,
    `.`/`..`/empty segments, dot-segments (`/.ytypes/`, hidden folders) and control characters are refused."""
    raw = folder if isinstance(folder, str) else ""
    if not raw.startswith("/"):
        raise JoinError(f"a list folder is an absolute path in the book, like /lists/reading/: {folder!r}")
    canon = StagingService._canonical(raw, "list folder", folder_ok=True)
    if canon == "/":
        raise JoinError("a list is a folder inside the book, not the book root")
    if any(seg.startswith(".") for seg in canon.split("/") if seg):
        raise JoinError(f"a list folder may not be (or sit under) a dot-folder such as /.ytypes/: {folder!r}")
    return canon + "/"


def _check_label(label) -> str:
    label = (label or "").strip() if isinstance(label, str) else ""
    if not 1 <= len(label) <= 80 or any(ord(c) < 32 or ord(c) == 127 for c in label):
        raise JoinError("a list label is 1–80 characters with no control characters")
    return label


def _check_enum(value: str, allowed: tuple, what: str) -> str:
    if value not in allowed:
        raise JoinError(f"{what} {value!r} is not one of {', '.join(allowed)}")
    return value


def _check_source(source: str) -> str:
    source = (source or "").strip()
    if source and (not source.startswith("metarium://") or any(ord(c) < 33 for c in source)):
        raise JoinError(f"a list's source is a metarium:// URI: {source!r}")
    return source


def _summary(folder: str, rec: dict, path: str) -> dict:
    return {"folder": folder, "label": rec.get("label") or "", "role": rec.get("role") or "custom",
            "view": rec.get("view") or "folder",
            "sort": rec.get("sort") or default_sort(rec.get("view") or "folder"),
            "source": rec.get("source") or "", "path": path,
            "item_ytype": rec.get("item_ytype") or None, "dated": bool(rec.get("dated"))}


class ListService:
    def __init__(self, books: BookService, browse: BrowseService, staging: StagingService):
        self.books = books
        self.browse = browse
        self.staging = staging
        self.folder_check = None       # (archive, book, folder, item_ytype, dated): set by TimelineService

    # ------------------------------------------------------------------ writes (stage only)
    def _ensure_type(self, archive: str, book: str) -> Optional[str]:
        from .bookmark import type_doc
        from .card import ensure_local_type
        return ensure_local_type(self.staging, archive, book, LIST_TYPE_NAME, type_doc(LIST_TYPE_NAME))

    def create(self, archive: str, book: str, folder: str, label: str, role: str = "custom",
               view: str = "folder", sort: str = "", source: str = "", item_ytype: str = "",
               dated: Optional[bool] = None) -> dict:
        folder = norm_folder(folder)
        label = _check_label(label)
        role = _check_enum(role or "custom", ROLES, "role")
        if item_ytype:                       # a timeline: shown as one, dated unless the caller says otherwise
            view = view or "timeline"
            dated = True if dated is None else bool(dated)
        view = _check_enum(view or "folder", VIEWS, "view")
        sort = _check_enum(sort or default_sort(view), SORTS, "sort")
        source = _check_source(source)
        path = folder + MARKER
        name = folder.rstrip("/").rsplit("/", 1)[-1]
        rec = {"ytype": LIST_YTYPE, "ytype_label": "List", "ytype_version": "1.0.0",
               "name": name, "label": label,
               "description": f"list {label!r}: the folder {folder} and what is under it",
               "uuid": str(_uuid.uuid4()), "graph": [], "items": [],
               "role": role, "view": view, "sort": sort, "created_at": _now()}
        if source:
            rec["source"] = source
        if item_ytype:
            if view != "timeline" or not is_timeline_folder(folder):
                raise JoinError("a list that holds ONE yType is a timeline: at /timeline/ or /timelines/<name>/, "
                                f"shown as a timeline — not {folder} ({view})")
            rec.update(item_ytype=item_ytype, dated=dated, ytype_version=TYPE_VERSION)
        with self.staging.stage_lock(archive, book):
            if item_ytype:
                self._check_item_type(archive, book, item_ytype)
                if self.folder_check is not None:
                    self.folder_check(archive, book, folder, item_ytype, dated)    # what is already there is held to it
            if self._read_marker(archive, book, path) is not None:
                raise JoinError(f"{folder} is already a list ({path}) — edit it instead")
            typed = self._ensure_type(archive, book)      # the type first, in the same batch
            out = self._stage_marker(archive, book, path, rec, typed)
        return {"path": path, "type_doc_staged": typed, "staged": out}

    def _check_item_type(self, archive: str, book: str, item_ytype: str) -> None:
        """A timeline's yType is one the book can resolve: shipped with the room, in the yettagam bundle, or the
        book's own (`/.ytypes/<name>.ytype`, as the next push lands it). Unknown is refused, in words."""
        from .media_lists import _known_chain, read_next, type_name
        name = type_name(item_ytype)
        if not name or item_ytype != f"/ytypes/{name}/":
            raise JoinError(f"a timeline names its yType as /ytypes/<name>/: {item_ytype!r}")
        if name in ("room_list", "list", "base") or name == type_name(LIST_YTYPE):
            raise JoinError(f"{item_ytype} is a list, not an entry: a timeline holds records, one type of them")
        if _known_chain(name) is None and read_next(self.staging, archive, book, f"/.ytypes/{name}.ytype") is None:
            raise JoinError(f"this book has no yType {item_ytype}: not one the room ships, not in yettagam, and "
                            f"not in the book's /.ytypes/ — add the type first, then start the timeline")

    def _read_marker(self, archive: str, book: str, path: str) -> Optional[dict]:
        """The record at `path` as the next push would land it, or None when there is none (never staged and not
        in the book — kilai's NotInTree — or staged for deletion). Any other failed read is a refusal that says
        so: a read that failed is not "absent" (card.ensure_local_type's rule)."""
        kl, _ = self.staging._kl(archive, book)
        for a in reversed(kl.pending_log.actions):
            if a.path == path:
                if a.kind != "add":
                    return None                   # staged for deletion: no marker after the push
                break
        try:
            return self.staging.current_record(archive, book, path)
        except JoinError as e:
            if "NotInTree" in str(e):
                return None
            raise JoinError(f"could not read {path} to check it, so nothing was staged: {e}") from None

    def _stage_marker(self, archive: str, book: str, path: str, rec: dict, typed: Optional[str]) -> dict:
        """Stage the marker; when the gate refuses it, take back the type doc this call staged, so a refusal
        never leaves a lone /.ytypes/room_list.ytype in the batch."""
        try:
            return self.staging.edit_record(archive, book, path, rec)
        except Exception:
            if typed:
                self.staging.unstage(archive, book, typed)
            raise

    def edit(self, archive: str, book: str, folder: str, *, label: Optional[str] = None,
             role: Optional[str] = None, view: Optional[str] = None, sort: Optional[str] = None,
             source: Optional[str] = None) -> dict:
        """Re-stage the marker with the given fields changed (None = unchanged; source "" clears it)."""
        folder = norm_folder(folder)
        path = folder + MARKER
        with self.staging.stage_lock(archive, book):
            rec = self._read_marker(archive, book, path)
            if rec is None:
                raise JoinError(f"{folder} is not a list (no {MARKER} there) — create it first")
            if rec.get("ytype") != LIST_YTYPE:
                raise JoinError(f"{path} is not a list marker")
            if label is not None:
                rec["label"] = _check_label(label)
            if role is not None:
                rec["role"] = _check_enum(role, ROLES, "role")
            if view is not None:
                rec["view"] = _check_enum(view, VIEWS, "view")
            if sort is not None:
                rec["sort"] = _check_enum(sort, SORTS, "sort") if sort else default_sort(rec.get("view") or "folder")
            if source is not None:
                src = _check_source(source)
                if src:
                    rec["source"] = src
                else:
                    rec.pop("source", None)
            rec["updated_at"] = _now()
            typed = self._ensure_type(archive, book)      # a book whose type doc was never pushed
            out = self._stage_marker(archive, book, path, rec, typed)
        return {"path": path, "staged": out, "list": _summary(folder, rec, path)}

    # ------------------------------------------------------------------ reads
    def _listing(self, archive: str, book: str, folder: str, memo: Optional[dict] = None) -> list:
        """Every entry of one folder (all pages). `memo` ({folder: entries}), when given, is shared by the
        reads of one request (the room page's find() and its starred read), so no folder is listed twice."""
        if memo is not None and folder in memo:
            return memo[folder]
        entries, cursor = [], None
        while True:
            page = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=500)
            entries.extend(page.get("entries") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                break
        if memo is not None:
            memo[folder] = entries
        return entries

    def _staged_marker(self, archive: str, book: str, path: str) -> Optional[dict]:
        """The marker as the next push would land it, when one is staged (a staged delete hides it)."""
        kl, _ = self.staging._kl(archive, book)
        for a in reversed(kl.pending_log.actions):
            if a.path == path:
                if a.kind != "add":
                    return {}
                return self.staging.current_record(archive, book, path)
        return None

    def _marker_in(self, archive: str, book: str, folder: str, entries: list) -> Optional[dict]:
        path = folder + MARKER
        for e in entries:
            if not e.get("is_folder") and e.get("path") == path:
                rec = self.browse.read_record(archive, book, path, e.get("kuri"))
                return rec if rec.get("ytype") == LIST_YTYPE else None
        return None

    def marker(self, archive: str, book: str, folder: str) -> Optional[dict]:
        """The list marker of one folder (staged first, else one listing read), or None."""
        folder = norm_folder(folder)
        path = folder + MARKER
        staged = self._staged_marker(archive, book, path)
        if staged is not None:
            if staged.get("ytype") != LIST_YTYPE:
                return None
            return {**_summary(folder, staged, path), "staged": True}
        rec = self._marker_in(archive, book, folder, self._listing(archive, book, folder))
        return _summary(folder, rec, path) if rec else None

    def resolve_book(self, archive: str, book: Optional[str] = None) -> str:
        """`book`, or the archive's private book (`BookService.private_book`) when none is named."""
        if book:
            return book
        pb = self.books.private_book(archive)
        if not pb:
            raise JoinError("no principal book is known for this archive yet — name a book (?book=)")
        return pb["book"]

    @staticmethod
    def _in_scope(folder: str) -> bool:
        """A folder find() looks at: a root, or a folder at most FIND_DEPTH levels below one."""
        if folder == TIMELINE_ROOT or is_timeline_folder(folder):
            return True                                  # a timeline is at exactly these places, never deeper
        for root in ROOTS:
            if root in (TIMELINE_ROOT, TIMELINES_ROOT):
                continue
            if folder.startswith(root):
                return len([s for s in folder[len(root):].split("/") if s]) <= FIND_DEPTH
        return False

    def find(self, archive: str, book: Optional[str] = None, listings: Optional[dict] = None) -> list:
        """The lists in a book (default: the principal book), from `/lists/` and `/collections/` and their
        folders to FIND_DEPTH levels below. Never a whole-book walk. The pending log is overlaid: a staged marker
        in scope appears (`staged: true`), a staged delete removes one. A marker that cannot be read is returned
        with an `error` rather than dropped (unknown is not 'no list'); a listing that fails refuses the whole
        call (JoinError), never answers [].

        Known limits, handled in a later PR:
          * N1, cost on keyed lists: each folder down to FIND_DEPTH is listed, so a keyed list sharded as
            `/lists/actants/<aa>/<bb>/` costs one listing per first-level shard folder (`<aa>/`, up to 256 for
            hex shards; the `<bb>/` level is below FIND_DEPTH and is not listed here)
            on every call. A per-book cache, or the index's `list?ytype=` read, would bound it.
            The room's starred read (readingroom/room.py `starred`) is flat: 1 listing of /lists/starred/ (shared
            with this walk) + one batched record read, whatever the number of stars.
          * Markers deeper than FIND_DEPTH below a root, or outside the roots, are not found (by design)."""
        book = self.resolve_book(archive, book)
        out: list = []
        stack = [(root, 0) for root in ROOTS]
        while stack:
            folder, depth = stack.pop()
            entries = self._listing(archive, book, folder, listings)     # a missing folder lists as empty
            path = folder + MARKER
            if any(not e.get("is_folder") and e.get("path") == path for e in entries):
                try:
                    rec = self._marker_in(archive, book, folder, entries)
                    if rec:
                        out.append(_summary(folder, rec, path))
                except JoinError as e:
                    out.append({"folder": folder, "path": path, "error": str(e)})
            if depth < FIND_DEPTH and folder != TIMELINE_ROOT and not is_timeline_folder(folder):
                # a timeline's folders are its date shards: the walk stops at the marker (and `/timelines/` is
                # looked at one level down, for the `<name>/` folders, whose own listing it reads above)
                for e in entries:
                    p = (e.get("path") or "").rstrip("/")
                    if e.get("is_folder") and p and p + "/" != folder and p.startswith(folder.rstrip("/") + "/"):
                        stack.append((p + "/", depth + 1))
        by_folder = {x["folder"]: x for x in out}
        self._overlay_pending(archive, book, by_folder)
        return sorted(by_folder.values(), key=lambda x: x["folder"])

    def _overlay_pending(self, archive: str, book: str, by_folder: dict) -> None:
        """Staged markers in scope, from the local pending log (no chain or index read beyond the staged leaf)."""
        kl, _ = self.staging._kl(archive, book)
        last: dict = {}
        for a in kl.pending_log.actions:
            if a.path.endswith("/" + MARKER):
                last[a.path] = a.kind
        for path, kind in last.items():
            folder = path[: -len(MARKER)]
            if not self._in_scope(folder):
                continue
            if kind != "add":
                by_folder.pop(folder, None)
                continue
            try:
                rec = self.staging.current_record(archive, book, path)
            except JoinError as e:
                by_folder[folder] = {"folder": folder, "path": path, "error": str(e), "staged": True}
                continue
            if rec.get("ytype") == LIST_YTYPE:
                by_folder[folder] = {**_summary(folder, rec, path), "staged": True}
            else:
                by_folder.pop(folder, None)
