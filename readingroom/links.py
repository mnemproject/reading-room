"""LINKS IN yObjs (docs/metarium-links-plan.md, L1 and L2): the one place that says what a stored link may be, and
how the room turns one into an address that opens on this machine.

A link stored in a record (a `graph[].yobj`, an action's `target`, an artifact's `target`, a card's `uri`) is one of:

    /research/notes/README.md                    the SAME book: a path from the channel's root, starting with `/`
    metarium://<genesis>/<channel>/<path>        ANOTHER channel or chain (optional `#<kuri>` pin)
    https://github.com/example/repo/pull/1      a page on the OUTSIDE web (kept with an archived copy, L6)

Never stored: a room URL (`http://127.0.0.1:<port>/…`, `localhost`), a `<name>.local` permalink, a path that starts
with a book's uuid (`/<book-uuid>/…`), plain `http://`, or a relative path without the leading `/`. Those are how
THIS machine reaches a record today; a pushed record cannot be edited, so it stores what never changes.

`classify` sorts a value for a WRITER (it refuses the forms above, naming why). `legacy` reads what older records
stored, for a READER: a `.local` permalink, a book-uuid path and a relative path are turned into the stored forms.
`to_local` is L2: the address a link opens at here, derived every time and never written back.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional

from .conversation import SCHEME, ConversationError, _clean_path, parse_uri

BOOK, METARIUM, EXTERNAL = "book", "metarium", "external"

_UUID_SEG = re.compile(r"^/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(/|$)", re.I)
_ROOM_HOST = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|$)", re.I)
_LOCAL_HOST = re.compile(r"^https?://[^/]+\.local(:\d+)?(/|$)", re.I)
_EXTERNAL = re.compile(r"^https://[^\s/?#]+\.[^\s/?#]+(/\S*)?$")


class LinkError(ValueError):
    """A value that is not a link a record may store. The message says why and what to store instead."""


@dataclass(frozen=True)
class Link:
    kind: str           # BOOK | METARIUM | EXTERNAL
    value: str          # what a record stores


def classify(value) -> Link:
    """What a WRITER may store. Raises LinkError naming the problem for anything L1 does not allow."""
    if not isinstance(value, str) or not value.strip():
        raise LinkError("a link is a non-empty string")
    v = value.strip()
    if any(ord(c) < 33 for c in v):
        raise LinkError(f"{value!r}: a link has no spaces or control characters")
    if v.startswith(SCHEME):
        try:
            parse_uri(v)
        except ConversationError as e:
            raise LinkError(str(e)) from None
        return Link(METARIUM, v)
    if _ROOM_HOST.match(v):
        raise LinkError(f"{v!r} is this room's own address, which no other machine can open: store the record's "
                        "path in its book (`/…`) or its metarium:// URI")
    if _LOCAL_HOST.match(v):
        raise LinkError(f"{v!r} is a .local address of this machine: store the record's metarium:// URI (the room "
                        "makes the .local address when it shows the link)")
    if v.startswith("http://"):
        raise LinkError(f"{v!r}: an outside page is linked over https")
    if v.startswith("https://"):
        if not _EXTERNAL.match(v):
            raise LinkError(f"{v!r} is not a web address")
        return Link(EXTERNAL, v)
    if v.startswith("/"):
        if _UUID_SEG.match(v):
            raise LinkError(f"{v!r} starts with a book's uuid: a path in the same book starts at the channel's "
                            "root (`/folder/x.yobj`); a record in another book is a metarium:// URI")
        if not _clean_path(v):
            raise LinkError(f"{v!r} is not a clean path in a book (no `.`/`..` segments, no `//`)")
        return Link(BOOK, v)
    raise LinkError(f"{v!r} is not a link: a path in the same book starts with `/`, another book is a metarium:// "
                    "URI, an outside page an https:// URL")


def legacy(value, *, book: Optional[str] = None, base_dir: str = "/",
           to_metarium: Optional[Callable[[str], Optional[str]]] = None) -> Optional[Link]:
    """What an OLDER record's link means, for a reader: the stored form it stands for, or None when it is not a
    link at all. A `/<this book's uuid>/x` path is `/x`; a relative `x` is resolved against `base_dir` (the record's
    folder); a `.local` permalink becomes the metarium:// URI `to_metarium` maps it to (None if it cannot)."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    if book and v.startswith(f"/{book}/"):
        v = v[len(book) + 1:]
    if _LOCAL_HOST.match(v):
        uri = to_metarium(v) if to_metarium else None
        return Link(METARIUM, uri) if uri else None
    if v and not v.startswith(("/", "https://", "http://", SCHEME)) and "://" not in v:
        v = ("/" + base_dir.strip("/") + "/" + v).replace("//", "/") if base_dir.strip("/") else "/" + v
    try:
        return classify(v)
    except LinkError:
        return None


def to_local(link: Link, *, book_href: Callable[[str], str],
             permalink: Optional[Callable[[str], Optional[str]]] = None) -> str:
    """Where `link` opens on this machine (L2), derived every time and never stored:
    - a same-book path → `book_href(path)` (the browse page with it selected);
    - a metarium:// URI → its permalink, `http://<name>.local:8377/<channel>/<path>`, when the room knows the chain
      (`permalink(uri)`), else this room's resolver `/metarium/<genesis>/<channel>/<path>`, which says honestly what
      it cannot open;
    - an outside page → itself."""
    if link.kind == BOOK:
        return book_href(link.value)
    if link.kind == EXTERNAL:
        return link.value
    p = parse_uri(link.value)
    if permalink:
        local = permalink(link.value)
        if local:
            return local
    from .metarium import local_path
    return local_path(p["genesis"], p["channel"], p["path"], p.get("kuri"))
