"""Typed media lists (docs/mnembyte-hosting-design.md §11b, §11d): a list holds items of ONE yType, fixed when it is
made, and each list kind opens in its own player.

    media_item ← audio_item | video_item | gif_item | image_item        one piece of media, its file(s) by address
    list ← media_list ← audio_playlist | video_playlist | gif_playlist | image_gallery | custom_playlist

The types ship in `readingroom/types/*.ytype` and are filed into a book's `/.ytypes/` (parent first) in the same
batch as the first record that needs them (card.ensure_local_type's rule: staged when absent or older).

THE ONE-TYPE RULE is enforced twice, both at write time:
  * by the types: each list kind fixes `items[].ytype` (a const), each item kind fixes its files' mime types, so
    kilai's gate refuses a list that DECLARES a wrong item, however the record arrives;
  * by the room's staging path (`check_list_write`, called from StagingService for every record it stages): each
    entry is READ, and its real yType (and, for a custom playlist, each file's type) must match. `item_ytype` and
    `file_types` are fixed at creation: an edit that changes them is refused.

Paths (path-authority approval in the PR, and a row in .claude/skills/path-authority/SKILL.md):
    /media/items/<medium>/YYYY/MM/DD/<HHMM>-<slug>.yobj      date shard: one day's items per folder
    /media/lists/<medium>/<slug>.yobj                          flat per medium: one person's hand-made lists

Writes only STAGE; pushing is `/approve`, on the person's word.
"""
from __future__ import annotations

import json
import mimetypes
import re
from functools import lru_cache
import uuid as _uuid
from datetime import datetime, timezone
from typing import Callable, Optional

from .session import JoinError

VERSION = "1.0.0"
ITEM_BASE = "media_item"
LIST_BASE = "media_list"

# medium → item type, and the mime rule its files meet (the item types say the same in their schema)
ITEM_KINDS = {"audio": "audio_item", "video": "video_item", "gif": "gif_item", "image": "image_item"}
ITEM_LABELS = {"audio_item": "Audio item", "video_item": "Video item", "gif_item": "GIF item",
               "image_item": "Image item", "media_item": "Media item"}
_MIME_RULE = {"audio_item": ("audio/", "audio (audio/*)"), "video_item": ("video/", "video (video/*)"),
              "gif_item": ("image/gif", "a GIF (image/gif)"), "image_item": ("image/", "an image (image/*)")}

# list kind → (the item type it holds, its folder under /media/lists/, its player, its label, layouts)
LIST_KINDS = {
    "audio_playlist": ("audio_item", "audio", "audio", "Audio playlist", ("list",)),
    "video_playlist": ("video_item", "video", "video", "Video playlist", ("list", "grid")),
    "gif_playlist": ("gif_item", "gif", "gif", "GIF playlist", ("sequence", "wall")),
    "image_gallery": ("image_item", "image", "gallery", "Image gallery", ("grid", "sequence")),
    "custom_playlist": ("media_item", "custom", None, "Custom playlist",
                        ("list", "sequence", "wall", "grid", "cards", "timeline")),
}
PLAYERS = {v[2]: k for k, v in LIST_KINDS.items() if v[2]}          # player → the ONE list kind it opens
LIST_YTYPES = {f"/ytypes/{k}/": k for k in LIST_KINDS}
ITEM_YTYPES = {f"/ytypes/{t}/": t for t in (*ITEM_KINDS.values(), ITEM_BASE)}
ITEMS_ROOT = "/media/items/"
LISTS_ROOT = "/media/lists/"
MAX_ITEMS = 2000                     # one list; a longer one is two lists
_FILE_TYPE = re.compile(r"^[a-z0-9]{1,8}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _a(word: str) -> str:
    return ("an " if str(word)[:1].lower() in "aeiou" else "a ") + str(word)


def _iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(text: str) -> str:
    """A path segment from a title: lower case, hyphens, at most 60 characters."""
    from .staging import url_name
    try:
        s = url_name(text).replace(".", "-").replace("_", "-")
    except Exception:  # noqa: BLE001 — a name that normalizes to nothing
        s = ""
    s = re.sub(r"-{2,}", "-", s).strip("-")[:60].strip("-")
    if not s:
        raise JoinError(f"{text!r} makes no usable name — use letters or digits")
    return s


def item_path(medium: str, title: str, at: datetime, root: str = ITEMS_ROOT) -> str:
    return f"{root}{medium}/{at:%Y/%m/%d}/{at:%H%M}-{slug(title)}.yobj"


def list_path(kind: str, label: str) -> str:
    return f"{LISTS_ROOT}{LIST_KINDS[kind][1]}/{slug(label)}.yobj"


def type_names_for(name: str) -> tuple:
    """The book-local types a record of `name` needs, parents first (filing order)."""
    if name in LIST_KINDS or name == LIST_BASE:
        return (LIST_BASE, name) if name != LIST_BASE else (LIST_BASE,)
    if name == ITEM_BASE:
        return (ITEM_BASE,)
    return (ITEM_BASE, name)


def _ext(name: str) -> str:
    base = (name or "").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


_GENERIC_MIMES = ("", "application/octet-stream", "binary/octet-stream")


def file_types_of(f: dict) -> set:
    """What one file of an item IS, as file types. The mime type decides when it names one (`audio/flac` → flac,
    `audio/mpeg` → mp3, …): a file called `x.flac` that is `video/mp4` is mp4, not flac. Only a file with no
    specific mime type falls back to its own extension (minus a record's `.yobj`)."""
    mime = (f.get("mime_type") or "").split(";")[0].strip().lower()
    if mime not in _GENERIC_MIMES:
        out = {x.lstrip(".") for x in (mimetypes.guess_all_extensions(mime) or [])}
        sub = mime.split("/")[-1]
        if _FILE_TYPE.match(sub):
            out.add(sub)
        return out
    out = set()
    for n in (f.get("name"), f.get("path")):
        n = n or ""
        if n.endswith(".yobj"):
            n = n[:-5]
        e = _ext(n)
        if e:
            out.add(e)
    return out


def check_mime(item_type: str, mime: str, what: str) -> None:
    prefix, says = _MIME_RULE[item_type]
    mime = (mime or "").split(";")[0].strip().lower()
    ok = mime == prefix if not prefix.endswith("/") else mime.startswith(prefix)
    if not ok:
        raise JoinError(f"{what} is {mime or 'of no known type'}; every file of a {item_type} is {says}")


# ------------------------------------------------------------------ which type a record is
def type_name(ytype) -> str:
    """The type's NAME, the way kilai's gate resolves it (by its last segment): `/ytypes/x/`, `/ytypes/x`, `x` and
    `ytypes/x/` all name x. Every check here keys on this, never on the string as written."""
    from mnem_core.schema import ytype_name
    return ytype_name(str(ytype or "")) if ytype else ""


MEDIA_NAMES = frozenset((*LIST_KINDS, LIST_BASE, *ITEM_KINDS.values(), ITEM_BASE))


@lru_cache(maxsize=None)
def _shipped_doc(name: str) -> Optional[dict]:
    from .bookmark import TYPES_DIR
    p = TYPES_DIR / f"{name}.ytype"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


@lru_cache(maxsize=4096)
def _known_chain(name: str) -> Optional[tuple]:
    """The ancestry (names, nearest first) of a type this room ships or the yettagam bundle holds; None when the
    type is neither (a book's own type, read from its /.ytypes/)."""
    from mnem_core import schema as S

    def load(n):
        n = type_name(n)
        return _shipped_doc(n) or S._load(n)
    if not (_shipped_doc(name) or S.available(name)):
        return None
    try:
        return tuple(type_name(t) for t in S.ancestry(f"/ytypes/{name}/", load))
    except Exception:  # noqa: BLE001 — a chain that does not resolve is not a media type here; the gate says why
        return (name,)


def ancestry_of(ytype, read: Callable[[str], Optional[dict]]) -> tuple:
    """The type's ancestry by NAME, nearest first. Shipped and bundled types resolve without a read; a book-local
    type is read from `/.ytypes/<name>.ytype` (as the next push lands it), parent by parent."""
    name = type_name(ytype)
    if not name:
        return ()
    known = _known_chain(name)
    if known is not None:
        return known
    out, todo = [], [name]
    while todo and len(out) < 32:
        n = todo.pop(0)
        if n in out:
            continue
        out.append(n)
        k = _known_chain(n)
        if k is not None:
            out.extend(x for x in k[1:] if x not in out)
            continue
        doc = read(f"/.ytypes/{n}.ytype")
        for parent in (doc or {}).get("inherits_from") or []:
            todo.append(type_name(parent))
    return tuple(out)


def list_kind_of(record: dict, read: Callable[[str], Optional[dict]]) -> Optional[str]:
    """The media-list kind a record is (its own type, or the nearest one it inherits): one of LIST_KINDS, LIST_BASE
    for a book-local list type that inherits media_list directly, or None for any other record."""
    if not isinstance(record, dict) or not record.get("ytype"):
        return None
    for n in ancestry_of(record["ytype"], read):
        if n in LIST_KINDS or n == LIST_BASE:
            return n
    return None


def check_spelling(record) -> None:
    """A media list or item type is written ONE way, `/ytypes/<name>/`: any other spelling names the same type to
    the gate, and would name a different one to every reader that compares strings."""
    if not isinstance(record, dict):
        return
    raw = record.get("ytype")
    name = type_name(raw)
    if name in MEDIA_NAMES and raw != f"/ytypes/{name}/":
        raise JoinError(f"the type {raw!r} is spelled /ytypes/{name}/ — a media type is written one way only")


class ItemRuleError(JoinError):
    """A refusal about ONE entry of a list: `item` is the path it references."""

    def __init__(self, message: str, item: str = ""):
        super().__init__(message)
        self.item = item


# ------------------------------------------------------------------ the write-time rule
def check_list_write(path: str, record: dict, read: Callable[[str], Optional[dict]],
                     prior: Optional[Callable[[str], Optional[dict]]] = None) -> None:
    """THE ONE-TYPE RULE. Called by StagingService for every record it stages, and again for the whole batch at
    `/approve`; a no-op for any record that is not a media list. `read(path)` is a record as the next push lands
    it, or None when there is none; `prior(path)` is the list as it was before this write (default: `read`).
    Raises JoinError, saying which item and why, when:

      * the type is a media type spelled any way but `/ytypes/<name>/`;
      * an entry's declared ytype is not the list's item type, or the record it points at is of another type
        (or is missing, or cannot be read: unknown is not "the right type"). The rule is EXACT: an item whose
        type merely inherits from the list's item type is refused too;
      * a custom playlist's item has a file whose type is not among the list's file_types;
      * the list's kind, `item_ytype` or `file_types` differ from the list's own as it was made (fixed at
        creation). A book-local type that inherits a list kind (or media_list) is a list and is held to this."""
    check_spelling(record)
    kind = list_kind_of(record, read)
    if not kind:
        return
    if kind == LIST_BASE and type_name(record.get("ytype")) == LIST_BASE:
        raise JoinError("a media list is made as one of its kinds (" + ", ".join(LIST_KINDS) + "), which fixes "
                        "the one type its items are")
    if kind == LIST_BASE:
        want_yt = record.get("item_ytype")
        want = type_name(want_yt)
        if not want or want_yt != f"/ytypes/{want}/" or want == LIST_BASE or want in LIST_KINDS:
            raise JoinError(f"a media list names the ONE item type it holds as /ytypes/<name>/; "
                            f"its item_ytype is {want_yt!r}")
    else:
        want = LIST_KINDS[kind][0]
        want_yt = f"/ytypes/{want}/"
        if record.get("item_ytype") != want_yt:
            raise JoinError(f"a {kind} holds {want_yt} items only; its item_ytype is {record.get('item_ytype')!r}")
    file_types = None
    if kind == "custom_playlist":
        file_types = record.get("file_types")
        if (not isinstance(file_types, list) or not file_types
                or not all(isinstance(t, str) and _FILE_TYPE.match(t) for t in file_types)):
            raise JoinError("a custom playlist names its file types (like mp3, flac): lower case, 1–8 letters/digits")
    before = (prior or read)(path)
    if before is not None:
        if before.get("ytype") != record.get("ytype"):
            raise JoinError(f"{path} is a {before.get('ytype')}; a list's kind is fixed when it is made — make a new "
                            "list instead")
        if before.get("item_ytype") != record.get("item_ytype"):
            raise JoinError(f"{path} holds {before.get('item_ytype')} items; that is fixed when the list is made")
        if kind == "custom_playlist" and sorted(before.get("file_types") or []) != sorted(file_types):
            raise JoinError(f"{path} takes {', '.join(before.get('file_types') or [])} files; that is fixed "
                            "when the list is made")
    items = record.get("items")
    if not isinstance(items, list):
        raise JoinError("a media list's items is a list of references")
    if len(items) > MAX_ITEMS:
        raise JoinError(f"a media list holds at most {MAX_ITEMS} items; make a second list")
    seen: dict = {}
    for n, ref in enumerate(items, 1):
        where = f"item {n}"
        if not isinstance(ref, dict) or not isinstance(ref.get("yobj"), str):
            raise JoinError(f"{where} is not a reference ({{yobj, ytype}})")
        target = ref["yobj"]
        where = f"item {n} ({target})"
        if not target.startswith("/") or not target.endswith(".yobj"):
            raise ItemRuleError(f"{where}: an item is a record in this book (a /….yobj path); items in other "
                                "books come with sharing and saving", target)
        declared = ref.get("ytype")
        if want != ITEM_BASE and declared != want_yt:
            raise ItemRuleError(f"{where} is declared {declared!r}; this {kind} takes {want_yt} items only", target)
        if want == ITEM_BASE and declared not in ITEM_YTYPES:
            raise ItemRuleError(f"{where} is declared {declared!r}; a custom playlist takes media items only", target)
        if target not in seen:
            try:
                seen[target] = read(target)
            except JoinError as e:
                raise ItemRuleError(f"{where} could not be read to check its type, so nothing was staged: {e}",
                                    target) from None
        rec = seen[target]
        if rec is None:
            raise ItemRuleError(f"{where} does not exist (or is staged for deletion, or moved); add items that are "
                                "there", target)
        actual = rec.get("ytype")
        if actual != declared:
            raise ItemRuleError(f"{where} is a {actual}, not the {declared} it is declared as", target)
        if want == ITEM_BASE:
            for f in rec.get("files") or []:
                got = file_types_of(f if isinstance(f, dict) else {})
                if not got & set(file_types):
                    raise ItemRuleError(f"{where} has a {'/'.join(sorted(got)) or 'typeless'} file; this playlist "
                                        f"takes {', '.join(file_types)} only", target)


def read_next(staging, archive: str, book: str, path: str) -> Optional[dict]:
    """The record at `path` as the next push lands it, or None when there is none (never staged and not in the
    book, or staged for deletion). Any other failed read refuses: unknown is not absent. Callers hold the stage
    lock when they act on the answer."""
    kl, _ = staging._kl(archive, book)
    for a in reversed(kl.pending_log.actions):
        if a.path == path:
            if a.kind != "add":
                return None
            break
    try:
        return staging.current_record(archive, book, path)
    except JoinError as e:
        if "NotInTree" in str(e):
            return None
        raise


def read_origin(staging, archive: str, book: str, path: str) -> Optional[dict]:
    """The record at `path` as it is in the book NOW (the last push), ignoring anything staged; None when absent."""
    from .session import _call
    kl, _ = staging._kl(archive, book)
    try:
        return json.loads(_call(kl.read_shallow, path))
    except JoinError as e:
        if "NotInTree" in str(e):
            return None
        raise
    except ValueError:
        return None


def check_write(staging, archive: str, book: str, path: str, record) -> None:
    """The write-time hook (StagingService._check_typed_list): spelling for every media type, the one-type rule
    for a media list. The list "before" this write is the staged one, or — when the batch deletes it — the one in
    the book, so a delete and a re-add with another kind in one batch is still a change of kind."""
    if not isinstance(record, dict) or not record.get("ytype"):
        return
    read = lambda p: read_next(staging, archive, book, p)          # noqa: E731

    def prior(p):
        return read(p) or read_origin(staging, archive, book, p)
    check_list_write(path, record, read, prior)


def _media_relevant(ytype: str, read: Callable[[str], Optional[dict]]) -> tuple:
    """(is a list, is an item) for a type, from its NAME: shipped and bundled types resolve with no read at all;
    only a book's own (unbundled) type is read, from /.ytypes/."""
    chain = ancestry_of(ytype, read) if ytype else ()
    return (any(n in LIST_KINDS or n == LIST_BASE for n in chain), ITEM_BASE in chain)


def check_batch(staging, archive: str, book: str, list_folder=None) -> None:
    """THE RULE AT /approve, over the batch as it will land. Items change after a list is staged (unstaged, moved,
    deleted, re-staged as another type) and a list can be deleted and made again at its path in one batch; each
    check at write time saw only its own moment. So, under the stage lock, before anything is signed:

      * every media list the batch adds is checked against the batch's end state, and against the list in the
        book (its kind, item type and file types are fixed when it was made);
      * when the batch deletes any record, or adds one in the item area (/media/items/) or of a media item type,
        every list in the list area (/media/lists/<medium>/, read with `list_folder`) that references a touched
        path is checked too.

    COST: one pass over the pending log. Which adds matter is decided from the `ytype` each action already
    records, so a batch of photos and documents is checked without reading a single record; only adds of a media
    type, or of a book's own unbundled type (its /.ytypes/ doc is read to learn its ancestry), are read.

    Raises JoinError naming the list and the item; nothing is pushed. Known limit: a list kept OUTSIDE
    /media/lists/ is re-checked only when it is itself in the batch (its player still marks a missing item)."""
    kl, _ = staging._kl(archive, book)
    last: dict = {}
    for a in kl.pending_log.actions:
        last[a.path] = a
    if not last:
        return

    def read(p: str) -> Optional[dict]:
        # the batch's end state, from the map above: no rescan of the pending log per read
        a = last.get(p)
        if a is not None and a.kind != "add":
            return None
        try:
            return staging.current_record(archive, book, p)
        except JoinError as e:
            if "NotInTree" in str(e):
                return None
            raise
    origin = lambda p: read_origin(staging, archive, book, p)      # noqa: E731
    checked: set = set()

    def check(p: str, rec: dict) -> None:
        try:
            check_list_write(p, rec, read, origin)
        except JoinError as e:
            item = getattr(e, "item", "")
            why = ""
            if item and item not in last:
                touched = sorted(x for x in last if x.endswith(".yobj"))
                why = (f" ({item} itself is not in this batch: it was already missing or of another type before it; "
                       f"this batch touched {', '.join(touched[:5])}{' …' if len(touched) > 5 else ''})")
            raise JoinError(f"the media list {p} no longer holds to its rule in this batch: {e}{why}. Nothing was "
                            "pushed — put the item back, or change the list, then push") from None
        checked.add(p)

    touches_items = False
    relevant: dict = {}                        # ytype -> (is a list, is an item), for this batch
    for p, a in last.items():
        if not p.endswith(".yobj"):
            continue
        if a.kind != "add":
            touches_items = True               # a deleted (or moved-away) record may be an item a list points at
            continue
        if p.startswith(ITEMS_ROOT):
            touches_items = True
        yt = a.ytype or ""
        if yt not in relevant:                 # once per type per /approve: a book-local type's ancestry is a read
            relevant[yt] = _media_relevant(yt, read)
        is_list, is_item = relevant[yt]
        if is_item:
            touches_items = True
        if not is_list:
            continue                           # not a media list: never read
        rec = read(p)
        if isinstance(rec, dict) and list_kind_of(rec, read):
            check(p, rec)
    if not touches_items or list_folder is None:
        return
    for medium in sorted({v[1] for v in LIST_KINDS.values()}):
        for e in list_folder(f"{LISTS_ROOT}{medium}/"):
            p = e.get("path") or ""
            if e.get("is_folder") or not p.endswith(".yobj") or p in checked:
                continue
            rec = read(p)
            if not isinstance(rec, dict) or not list_kind_of(rec, read):
                continue
            if any(isinstance(r, dict) and r.get("yobj") in last for r in rec.get("items") or []):
                check(p, rec)


# ------------------------------------------------------------------ the service
def _edge(predicate: str, ytype: str, label: str, yobj: str, yobj_label: str) -> dict:
    return {"predicate": predicate, "ytype": ytype or "/ytypes/base/", "ytype_label": label or "Record",
            "yobj": yobj, "yobj_label": yobj_label or yobj.rsplit("/", 1)[-1]}


def _media_kuri(src: dict) -> Optional[str]:
    if src.get("kuri"):
        return src["kuri"]
    m = re.search(r"/blake3/[0-9a-f]{2}/[0-9a-f]{2}/([0-9a-f]{64})\.[a-z0-9]+$", src.get("ypath") or "", re.I)
    return f"blake3://{m.group(1).lower()}" if m else None


class MediaListService:
    def __init__(self, staging, browse=None):
        self.staging = staging
        self.browse = browse
        checks = getattr(staging, "batch_checks", None)
        if isinstance(checks, list):
            checks.append(self.check_batch)

    def _list_folder(self, archive: str, book: str, folder: str) -> list:
        entries, cursor = [], None
        while True:
            page = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=500)
            entries.extend(page.get("entries") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                return entries

    def check_batch(self, archive: str, book: str) -> None:
        """The one-type rule over the batch at /approve (StagingService.batch_checks)."""
        lf = (lambda folder: self._list_folder(archive, book, folder)) if self.browse is not None else None
        check_batch(self.staging, archive, book, list_folder=lf)

    # ---------------------------------------------------------------- reads
    def read(self, archive: str, book: str, path: str) -> Optional[dict]:
        return read_next(self.staging, archive, book, path)

    def _ensure_types(self, archive: str, book: str, name: str) -> list:
        from .bookmark import type_doc
        from .card import ensure_local_type
        out = []
        for n in type_names_for(name):
            staged = ensure_local_type(self.staging, archive, book, n, type_doc(n))
            if staged:
                out.append(staged)
        return out

    def _stage(self, archive: str, book: str, path: str, rec: dict, typed: list) -> dict:
        """Stage one record; when it is refused, take back the type docs this call staged."""
        try:
            return self.staging.edit_record(archive, book, path, rec)
        except Exception:
            for t in reversed(typed):
                self.staging.unstage(archive, book, t)
            raise

    def _free_path(self, archive: str, book: str, path: str) -> str:
        stem = path[:-5]
        for n in range(1, 100):
            p = path if n == 1 else f"{stem}-{n}.yobj"
            if self.read(archive, book, p) is None:
                return p
        raise JoinError(f"too many records named like {path}; choose another title")

    # ---------------------------------------------------------------- items
    def create_item(self, archive: str, book: str, medium: str, title: str, files: list, *,
                    creator: str = "", license_ref: Optional[str] = None, cover: str = "",
                    root: str = ITEMS_ROOT, extra: Optional[dict] = None, at: Optional[datetime] = None) -> dict:
        """Stage a media item over files already in the book (their media leaves: an upload's record). The item
        names each file by address; nothing is copied. The files' types must fit the medium. `root` and `extra`
        are for a saved copy (share_links.py): its own area, and its `copy_of`."""
        if medium not in ITEM_KINDS:
            raise JoinError(f"medium {medium!r} is not one of {', '.join(ITEM_KINDS)}")
        item_type = ITEM_KINDS[medium]
        title = (title or "").strip()
        if not 1 <= len(title) <= 200 or any(ord(c) < 32 for c in title):
            raise JoinError("an item's title is 1–200 characters with no control characters")
        if not files:
            raise JoinError("an item names at least one file (the path of an uploaded file's record)")
        license_ref = (license_ref or "").strip() or None
        if license_ref and (any(ord(c) < 33 for c in license_ref)
                            or not (license_ref.startswith("/") or license_ref.startswith("metarium://"))):
            raise JoinError("license_ref is the path or metarium:// URI of a license record")
        at = at or _now()
        entries, graph, total = [], [], 0
        duration, dims = None, None
        for p in files:
            p = (p or "").strip()
            leaf = self.read(archive, book, p) if p.startswith("/") else None
            if not leaf:
                raise JoinError(f"{p or 'a file'} is not a record in this book; upload the file first")
            src = leaf.get("source") if isinstance(leaf.get("source"), dict) else {}
            if not (src.get("ypath") or src.get("kuri")):
                raise JoinError(f"{p} holds no media (it names no file by address)")
            name = leaf.get("label") or p.rsplit("/", 1)[-1].removesuffix(".yobj")
            mime = src.get("mime_type") or leaf.get("mime_type") or mimetypes.guess_type(name)[0] or ""
            check_mime(item_type, mime, p)
            size = leaf.get("file_size_bytes", leaf.get("size"))
            e = {"path": p, "name": name, "mime_type": mime}
            if src.get("ypath"):
                e["ypath"] = src["ypath"]
            k = _media_kuri(src)
            if k:
                e["kuri"] = k
            if isinstance(size, int) and size >= 0:
                e["size"] = size
                total += size
            entries.append(e)
            if duration is None and isinstance(leaf.get("duration"), (int, float)):
                duration = leaf["duration"]
            if dims is None and isinstance(leaf.get("dimensions"), dict):
                dims = {k2: v for k2, v in leaf["dimensions"].items() if k2 in ("width", "height") and isinstance(v, int)}
            graph.append(_edge("rel:references", leaf.get("ytype") or "", leaf.get("ytype_label") or "", p, name))
        path = self._free_path(archive, book, item_path(medium, title, at, root))
        rec = {"ytype": f"/ytypes/{item_type}/", "ytype_label": ITEM_LABELS[item_type], "ytype_version": VERSION,
               "name": path.rsplit("/", 1)[-1][:-5], "label": title,
               "description": f"{ITEM_LABELS[item_type].lower()} {title!r}: {len(entries)} file(s) by address",
               "uuid": str(_uuid.uuid4()), "graph": graph, "title": title, "files": entries,
               "license_ref": license_ref, "created_at": _iso(at)}
        if creator.strip():
            rec["creator"] = creator.strip()[:200]
        if entries[0].get("kuri"):
            rec["content_hash"] = "blake3:" + entries[0]["kuri"].split("://", 1)[-1]
        if total:
            rec["size"] = total
        if duration is not None:
            rec["duration"] = duration
        if dims:
            rec["dimensions"] = dims
        rec.update(extra or {})
        if cover.strip():
            c = cover.strip()
            crec = self.read(archive, book, c) if c.startswith("/") else None
            csrc = (crec or {}).get("source") or {}
            rec["cover"] = {"path": c, **({"ypath": csrc["ypath"]} if csrc.get("ypath") else {}),
                            **({"kuri": _media_kuri(csrc)} if _media_kuri(csrc) else {}),
                            **({"mime_type": csrc["mime_type"]} if csrc.get("mime_type") else {})}
        with self.staging.stage_lock(archive, book):
            typed = self._ensure_types(archive, book, item_type)
            out = self._stage(archive, book, path, rec, typed)
        return {"path": path, "type_docs_staged": typed, "staged": out, "item": rec}

    # ---------------------------------------------------------------- lists
    def create_list(self, archive: str, book: str, kind: str, label: str, *, layout: str = "",
                    file_types: Optional[list] = None, items: Optional[list] = None,
                    extra: Optional[dict] = None, free_name: bool = False) -> dict:
        """Stage a list. `extra` and `free_name` are for a saved copy (share_links.py): its `copy_of`, and a free
        name (`<slug>-2`, …) when the label is taken, rather than a refusal."""
        if kind not in LIST_KINDS:
            raise JoinError(f"list kind {kind!r} is not one of {', '.join(LIST_KINDS)}")
        item_type, _folder, _player, kind_label, layouts = LIST_KINDS[kind]
        label = (label or "").strip()
        if not 1 <= len(label) <= 80 or any(ord(c) < 32 for c in label):
            raise JoinError("a list label is 1–80 characters with no control characters")
        layout = layout or layouts[0]
        if layout not in layouts:
            raise JoinError(f"a {kind} is shown as {', '.join(layouts)}; not {layout!r}")
        path = list_path(kind, label)
        at = _now()
        rec = {"ytype": f"/ytypes/{kind}/", "ytype_label": kind_label, "ytype_version": VERSION,
               "name": path.rsplit("/", 1)[-1][:-5], "label": label,
               "description": f"{kind_label.lower()} {label!r}: {item_type} items, in order, by reference",
               "uuid": str(_uuid.uuid4()), "graph": [], "item_ytype": f"/ytypes/{item_type}/",
               "view": {"layout": layout}, "items": [], "created_at": _iso(at), **(extra or {})}
        if kind == "custom_playlist":
            fts = sorted({(t or "").strip().lower().lstrip(".") for t in (file_types or []) if (t or "").strip()})
            if not fts:
                raise JoinError("a custom playlist names the file types it takes (like mp3, flac)")
            rec["file_types"] = fts
        with self.staging.stage_lock(archive, book):
            if free_name:
                path = self._free_path(archive, book, path)
                rec["name"] = path.rsplit("/", 1)[-1][:-5]
            if self.read(archive, book, path) is not None:
                raise JoinError(f"{path} is already a list; choose another name, or add to that one")
            if items:
                self._fill(archive, book, rec, items)
            typed = self._ensure_types(archive, book, kind)
            out = self._stage(archive, book, path, rec, typed)
        return {"path": path, "type_docs_staged": typed, "staged": out, "list": rec}

    def _fill(self, archive: str, book: str, rec: dict, item_paths: list) -> None:
        """Set the list's items to `item_paths`, in that order, as references (the type check is the staging
        path's, so a wrong one refuses there with the same words as any other write)."""
        refs, graph = [], [g for g in rec.get("graph") or [] if g.get("predicate") != "part:hasPart"]
        for n, p in enumerate(item_paths):
            p = (p or "").strip()
            it = self.read(archive, book, p) if p.startswith("/") else None
            ytype = (it or {}).get("ytype") or ""
            label = (it or {}).get("title") or (it or {}).get("label") or p.rsplit("/", 1)[-1]
            refs.append({"yobj": p, "ytype": ytype, "yobj_label": str(label)[:200], "order": n})
            if it and not any(g["yobj"] == p for g in graph):
                graph.append(_edge("part:hasPart", ytype, it.get("ytype_label") or "", p, str(label)))
        rec["items"], rec["graph"] = refs, graph

    def set_items(self, archive: str, book: str, path: str, item_paths: list) -> dict:
        """Replace the list's items with `item_paths` IN THAT ORDER (add, remove and reorder are all this)."""
        with self.staging.stage_lock(archive, book):
            rec = self.read(archive, book, path)
            kind = list_kind_of(rec, lambda p: self.read(archive, book, p)) if rec else None
            if not kind or kind == LIST_BASE and type_name(rec.get("ytype")) == LIST_BASE:
                raise JoinError(f"{path} is not a media list")
            self._fill(archive, book, rec, item_paths)
            rec["updated_at"] = _iso(_now())
            typed = self._ensure_types(archive, book, kind) if kind in LIST_KINDS else []
            out = self._stage(archive, book, path, rec, typed)
        return {"path": path, "staged": out, "count": len(rec["items"])}

    def add_items(self, archive: str, book: str, path: str, item_paths: list) -> dict:
        with self.staging.stage_lock(archive, book):
            rec = self.read(archive, book, path)
            if not rec or not list_kind_of(rec, lambda p: self.read(archive, book, p)):
                raise JoinError(f"{path} is not a media list")
            have = [r.get("yobj") for r in rec.get("items") or []]
            return self.set_items(archive, book, path, have + list(item_paths))

    # ---------------------------------------------------------------- the player's reading
    def open(self, archive: str, book: str, path: str, player: str,
             read: Optional[Callable[[str], Optional[dict]]] = None) -> dict:
        """The list as `player` plays it: refused unless the list is that player's ONE kind. Each item comes with
        what plays (the first file) and its cover; an item that can no longer be read is listed with an error.
        `read` (default: the book as the next push lands it) is how a share link reads the book as PUSHED."""
        read = read or (lambda p: self.read(archive, book, p))
        want = PLAYERS.get(player)
        if not want:
            raise JoinError(f"there is no {player!r} player")
        if not path.startswith("/") or not path.endswith(".yobj"):
            raise JoinError("open a list by its record path (/….yobj)")
        rec = read(path)
        if rec is None:
            raise JoinError(f"{path} is not in this book")
        kind = list_kind_of(rec, read)
        if kind != want or rec.get("ytype") != f"/ytypes/{type_name(rec.get('ytype'))}/":
            what = kind or rec.get("ytype") or "record with no type"
            raise JoinError(f"the {player} player plays {_a(want)} only; {path} is {_a(what)}")
        out = []
        for ref in rec.get("items") or []:
            p = ref.get("yobj") or ""
            row = {"path": p, "title": ref.get("yobj_label") or p.rsplit("/", 1)[-1]}
            try:
                it = read(p)
            except JoinError as e:
                it, row["error"] = None, str(e)
            if it is None:
                row.setdefault("error", "this item is no longer in the book")
            elif it.get("ytype") != f"/ytypes/{LIST_KINDS[want][0]}/":
                row["error"] = f"this item is a {it.get('ytype')}, not a {LIST_KINDS[want][0]}"
            else:
                files = [f for f in it.get("files") or [] if isinstance(f, dict)]
                row.update({"title": it.get("title") or row["title"], "creator": it.get("creator") or "",
                            "duration": it.get("duration"), "license_ref": it.get("license_ref"),
                            "files": [{"kuri": f.get("kuri") or "", "path": f.get("path") or "",
                                       "name": f.get("name") or "", "mime_type": f.get("mime_type") or ""}
                                      for f in files]})
                if isinstance(it.get("cover"), dict):
                    c = it["cover"]
                    row["cover"] = {"kuri": c.get("kuri") or "", "path": c.get("path") or "",
                                    "mime_type": c.get("mime_type") or ""}
            out.append(row)
        return {"path": path, "kind": want, "player": player, "label": rec.get("label") or "",
                "view": rec.get("view") or {}, "item_ytype": rec.get("item_ytype"), "items": out}
