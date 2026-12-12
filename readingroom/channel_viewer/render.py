"""What the browse view shows, decided once for the room and every hosted viewer: the breadcrumbs of a folder, a
listing row, which viewer an item opens in (markdown with Rendered | Raw, an image, a player, a PDF, text, a
reading of a record, or a download), and which blob a record's media is.

Pure functions over plain data: no I/O, no service, nothing of the room's.
"""
from __future__ import annotations

import json
import mimetypes
import posixpath
from typing import Optional, Tuple

# an asciicast v2 terminal recording (the room registers the same type in browse.py)
mimetypes.add_type("application/x-asciicast", ".cast")

#: The most text a page carries inline for a markdown or text viewer; past it the viewer offers the download.
MAX_INLINE_TEXT = 512 * 1024

MARKDOWN_EXT = (".md", ".markdown", ".mdown")
TEXT_EXT = (".txt", ".csv", ".tsv", ".log", ".json", ".yaml", ".yml", ".toml", ".ini", ".py", ".js", ".ts",
            ".css", ".sh", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".rb", ".sql", ".vtt", ".srt", ".ytype")
#: The media lists a record can be (readingroom/media_lists.py LIST_KINDS), shown as a reading of their items.
LIST_YTYPES = ("audio_playlist", "video_playlist", "gif_playlist", "image_gallery", "custom_playlist")


def breadcrumbs(folder: str, root_label: str = "/") -> list:
    """`/a/b/` → `[(root_label, "/"), ("a", "/a/"), ("b", "/a/b/")]` — each crumb a confined folder."""
    crumbs = [(root_label, "/")]
    acc = "/"
    for seg in [s for s in (folder or "/").split("/") if s]:
        acc += seg + "/"
        crumbs.append((seg, acc))
    return crumbs


def entry_row(entry: dict) -> dict:
    """One listing entry as the page shows it: its name, its confined path, folder or not, its type and size."""
    path = str(entry.get("path") or "")
    is_folder = bool(entry.get("is_folder"))
    name = posixpath.basename(path.rstrip("/")) or path
    row = {"name": name, "path": path, "is_folder": is_folder, "ytype": entry.get("ytype"),
           "size": entry.get("size")}
    if is_folder:
        row["folder"] = path if path.endswith("/") else path + "/"
    return row


def human_size(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def type_name(ytype) -> str:
    """The last segment of a yType (`/ytypes/x/` → `x`)."""
    return [s for s in str(ytype or "").split("/") if s][-1] if ytype and str(ytype).strip("/") else ""


def media_of_record(record, book: str, path: str = "") -> Optional[Tuple[str, str]]:
    """`(kuri, mime)` of the media a record points at by address IN `book` (`source.ypath` naming
    `/<book>/files/blake3/…`), or None. A ypath into another book is None: the viewer never follows it. The mime
    is the record's own `source.mime_type`, else a guess from the record's name without `.yobj`."""
    if not isinstance(record, dict):
        return None
    try:
        from content.files import parse_ypath
        src = record.get("source") or {}
        ypath = src.get("ypath") if isinstance(src, dict) else None
        if isinstance(ypath, str) and "/files/blake3/" in ypath:
            book_of, kuri = parse_ypath(ypath)
            if book_of == book:
                stem = path[:-5] if path.endswith(".yobj") else path
                return kuri, (src.get("mime_type") or mimetypes.guess_type(stem)[0]
                              or "application/octet-stream")
    except (ValueError, KeyError, TypeError):
        pass
    return None


def kind_of_mime(mime: str, name: str = "") -> str:
    """The viewer a type opens in."""
    m = (mime or "").split(";")[0].strip().lower()
    low = name.lower()
    if m == "text/markdown" or low.endswith(MARKDOWN_EXT):
        return "markdown"
    if m in ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    if m == "application/pdf":
        return "pdf"
    if m.startswith("text/") and m not in ("text/html", "text/xml") or m == "application/json" \
            or low.endswith(TEXT_EXT):
        return "text"
    return "download"


def guess_mime(path: str) -> str:
    low = path.lower()
    if low.endswith(MARKDOWN_EXT):
        return "text/markdown"
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def decode_text(data: bytes) -> Optional[str]:
    """`data` as UTF-8 text when it is text and small enough to carry inline, else None."""
    if len(data) > MAX_INLINE_TEXT:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def view_of(path: str, data: bytes, book: str) -> dict:
    """What the page shows for the item at `path` whose readable bytes are `data`:

    - a `.yobj` record → a **reading** (its title, type, description, the record as JSON) and, when it points at
      media in this book, the media's own viewer under it (`media_kind`, `media_mime`);
    - any other leaf → its viewer by type (`kind`), with the text inline for markdown and text.
    """
    if path.endswith(".yobj"):
        try:
            record = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            record = None
        if isinstance(record, dict):
            media = media_of_record(record, book, path)
            tn = type_name(record.get("ytype"))
            view = {"kind": "reading", "record": record, "ytype": tn,
                    "title": record.get("title") or record.get("label") or record.get("name")
                    or posixpath.basename(path),
                    "description": record.get("description") or "",
                    "json": json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True),
                    "is_list": tn in LIST_YTYPES, "items": []}
            if view["is_list"]:
                view["items"] = [{"title": (it or {}).get("title") or (it or {}).get("path") or "",
                                  "path": (it or {}).get("path") or ""}
                                 for it in (record.get("items") or []) if isinstance(it, dict)][:2000]
            if media:
                view["media_kind"] = kind_of_mime(media[1], path[:-5])
                view["media_mime"] = media[1]
            return view
    mime = guess_mime(path)
    kind = kind_of_mime(mime, path)
    view = {"kind": kind, "mime": mime, "size": len(data)}
    if kind in ("markdown", "text"):
        text = decode_text(data)
        if text is None:
            view["kind"] = "download"
        else:
            view["text"] = text
    return view
