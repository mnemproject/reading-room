"""The single-channel limit, as path grammar: every folder and path a viewer request names is brought to one
canonical in-channel form here, or refused. Nothing a request says can name another book, another channel, a
content address or a parent of the channel's root.

What is refused, and why:
- a `..` or `.` segment, a backslash, a NUL or any control character: the shapes of a traversal, whatever the
  backend below would make of them;
- anything with a scheme (`metarium://`, `blake3://`, `mnem://`, `https://`, `file:`), unless it is a metarium
  URI of THIS viewer's own genesis and channel, which is the same path said the long way;
- a `/<book>/files/blake3/…` ypath: a store address in some book, never a path in this channel's tree.
"""
from __future__ import annotations

import re
from typing import Optional

MAX_PATH_CHARS = 1024

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_YPATH = re.compile(r"^/?[^/]+/files/blake3/", re.I)
# the channel number only in its canonical spelling: `01` is refused, not read as 1
_METARIUM = re.compile(r"^metarium://([^/?#]+)/(0|[1-9][0-9]{0,18})(/[^?#]*)?(?:[?#].*)?$")


class OutsideChannel(ValueError):
    """A request named something that is not a path inside this viewer's one channel."""


def _segments(raw: str) -> list:
    if not isinstance(raw, str):
        raise OutsideChannel("a path is text")
    if len(raw) > MAX_PATH_CHARS:
        raise OutsideChannel("that path is too long")
    if _CONTROL.search(raw) or "\\" in raw:
        raise OutsideChannel("a path cannot carry control characters or backslashes")
    if _SCHEME.match(raw) or raw.startswith("//"):
        raise OutsideChannel("that names something outside this channel")
    if _YPATH.match(raw):
        raise OutsideChannel("a store address is not a path in this channel")
    segs = [s for s in raw.split("/") if s != ""]
    if any(s in (".", "..") for s in segs):
        raise OutsideChannel("a path cannot step out of its folder")
    return segs


def confine_folder(folder: Optional[str]) -> str:
    """`folder` as the index spells a folder: `/` or `/a/b/` (leading and trailing slash). Refuses an escape."""
    segs = _segments(folder or "/")
    return "/" + "".join(s + "/" for s in segs)


def confine_path(path: str) -> str:
    """`path` as the index spells a leaf: `/a/b.yobj`. Refuses an escape and the root itself."""
    segs = _segments(path or "")
    if not segs:
        raise OutsideChannel("a path names a file, not the channel's root")
    return "/" + "/".join(segs)


def parent_folder(path: str) -> str:
    """The folder a confined leaf path sits in (`/a/b.yobj` → `/a/`)."""
    head = path.rsplit("/", 1)[0]
    return head + "/" if head else "/"


def confine_select(select: str, *, genesis: Optional[str] = None, channel: Optional[int] = None) -> str:
    """A `select=` value as a confined leaf path. A plain path is confined as any other; a `metarium://` URI is
    accepted only when it names this viewer's own genesis and channel (both known), and then stands for its path.
    Every other URI, a ypath, a content address, is refused: `select=` can never point the viewer at another
    book."""
    if isinstance(select, str) and select.startswith("metarium://"):
        m = _METARIUM.match(select)
        if not m or genesis is None or channel is None:
            raise OutsideChannel("that metarium address is not in this channel")
        if m.group(1) != genesis or int(m.group(2)) != int(channel):
            raise OutsideChannel("that metarium address names another channel")
        from urllib.parse import unquote
        return confine_path(unquote(m.group(3) or ""))
    return confine_path(select)


def within(folder: str, path: str) -> bool:
    """Whether `path` is a direct or deeper child of the confined `folder` (a listing's defence in depth)."""
    return isinstance(path, str) and path.startswith(folder) and path.rstrip("/") != folder.rstrip("/")
