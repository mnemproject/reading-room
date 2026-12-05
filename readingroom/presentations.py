"""Presentations: a folder of a book that holds a deck, played full screen by the room (docs/presentations-plan.md).

A presentation is a folder holding `deck.yobj` (a record of type `/ytypes/deck/`, readingroom/types/deck.ytype) and the deck it
names (`entry`, default `index.html`). The deck is book-authored HTML and script, so it is played exactly like a
website from a book (sites.py): on a host of its OWN, never the room's origin. A deck's host differs from a website's
in two ways only, both in `sites_api`:

- it may be framed by this room's player (`frame-ancestors` names the room's origin on this port), and
- it may reach nothing but its own folder (a `default-src 'self'` policy: no CDN, no network, no workers).

What the record says (title, notes, links) is read HERE, on the room's side, and handed to the player as data. The
deck never sees the record and the player never runs the deck's code.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from .session import JoinError
from .sites import ChunkedMedia, Site, SiteService, _segments, norm_folder

RECORD = "deck.yobj"
TYPE_NAMES = ("deck",)          # shipped in readingroom/types/, filed into a book's /.ytypes/ before a deck.yobj
YTYPES = ("/ytypes/deck/", "deck")
ASPECTS = ("16:9", "4:3", "16:10", "1:1", "9:16")
#: the object of an edge the player can open: a chain coordinate, or a record's permalink on a `<name>.local` host
# a genesis is hex; a path is segments with no `.`/`..` (or their %2e spellings), so a link can never climb out of the
# resolver into another room route when the browser normalises it (review finding 3)
_SEG = r"(?!\.{1,2}(?:[/?#]|$))(?![^/?#]*%2[eE])[^\s/?#]+"
_METARIUM = re.compile(r"^metarium://0x[0-9a-fA-F]{1,128}/\d{1,10}(/" + _SEG + r")*/?(\?[^\s#]*)?(#[^\s]*)?$")
_PERMALINK = re.compile(r"^https?://[a-z][a-z0-9-]{0,62}\.local(:\d{1,5})?(/" + _SEG + r")*/?(\?[^\s#]*)?$")
MAX_RECORD = 512 * 1024
MAX_SLIDES = 500
MAX_EDGES = 50
_PRED = re.compile(r"^[a-z]+:[A-Za-z]+$")


def link_ok(uri) -> bool:
    return isinstance(uri, str) and len(uri) <= 2048 and bool(_METARIUM.match(uri) or _PERMALINK.match(uri))


def _text(v, n: int) -> str:
    return v.strip()[:n] if isinstance(v, str) else ""


def _edges(raw) -> list:
    """A graph[] (the base type's edge: predicate, ytype, yobj, labels) → the edges whose object the room can open:
    a metarium:// URI or a .local permalink. A lookup path inside this book, or anything else, is left out here
    (the record still holds it; a graph page reads the record whole)."""
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or not link_ok(e.get("yobj")):
            continue
        pred = e.get("predicate") if isinstance(e.get("predicate"), str) and _PRED.match(e["predicate"]) else ""
        out.append({"predicate": pred, "yobj": e["yobj"], "label": _text(e.get("yobj_label"), 200) or e["yobj"],
                    "ytype": _text(e.get("ytype"), 120), "ytype_label": _text(e.get("ytype_label"), 120),
                    "note": _text(e.get("note"), 500)})
        if len(out) >= MAX_EDGES:
            break
    return out


def parse_record(raw: bytes) -> dict:
    """The record's bytes → what the player is given: only known fields, each typed and bounded. Raises JoinError
    when it is not a deck record."""
    if len(raw) > MAX_RECORD:
        raise JoinError(f"{RECORD} is larger than {MAX_RECORD // 1024} KiB")
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise JoinError(f"{RECORD} is not JSON: {e}") from None
    except RecursionError:
        raise JoinError(f"{RECORD} is nested too deeply to read") from None
    if not isinstance(rec, dict) or rec.get("ytype") not in YTYPES:
        raise JoinError(f"{RECORD} is not a deck record (its ytype should be {YTYPES[0]})")
    entry = rec.get("entry") if isinstance(rec.get("entry"), str) and rec.get("entry") else "index.html"
    segs = _segments(entry, "entry")
    if not segs or not segs[-1].lower().endswith((".html", ".htm")):
        raise JoinError("the presentation's entry must be an .html file inside its folder")
    cover = rec.get("cover") if isinstance(rec.get("cover"), str) else ""
    if cover:
        try:
            cover = "/".join(_segments(cover, "cover"))
        except JoinError:
            cover = ""
    given = rec.get("given_at") if isinstance(rec.get("given_at"), dict) else {}
    slides = []
    for i, s in enumerate(rec.get("slides") if isinstance(rec.get("slides"), list) else []):
        if i >= MAX_SLIDES:
            break
        s = s if isinstance(s, dict) else {}
        slides.append({"n": i + 1, "id": _text(s.get("id"), 80), "title": _text(s.get("title"), 300),
                       "notes": _text(s.get("notes"), 8000), "graph": _edges(s.get("graph"))})
    return {
        "name": _text(rec.get("name"), 200),
        "label": _text(rec.get("label"), 300) or _text(rec.get("name"), 200),
        "summary": _text(rec.get("summary"), 2000) or _text(rec.get("description"), 2000),
        "author": rec["author"] if link_ok(rec.get("author")) else "",
        "given_at": {"date": _text(given.get("date"), 40), "place": _text(given.get("place"), 200),
                     "event": _text(given.get("event"), 200)},
        "language": _text(rec.get("language"), 35),
        "protocol": 1 if rec.get("protocol") == 1 else 0,
        "entry": "/".join(segs),
        "cover": cover,
        "aspect": rec.get("aspect") if rec.get("aspect") in ASPECTS else "16:9",
        "slides": slides,
        "graph": _edges(rec.get("graph")),
    }


class PresentationService:
    """Reads a folder's presentation record through the site read path (staged work laid over the live tree, an
    upload's record followed to its bytes) and opens the folder as a DECK site."""

    def __init__(self, sites: SiteService):
        self.sites = sites

    def _raw(self, site: Site, path: str) -> Optional[bytes]:
        got = self.sites.lookup(site, path)
        if got is None or got == "folder":
            return None
        if isinstance(got, ChunkedMedia):
            if got.size > MAX_RECORD:
                raise JoinError(f"{RECORD} is larger than {MAX_RECORD // 1024} KiB")
            got = b"".join(got.iter_all())
        return bytes(got)

    def open(self, archive: str, book: str, folder: str) -> dict:
        site = Site(archive, book, norm_folder(folder), "", "deck")
        if site.folder == "/":
            # a deck reads everything under its folder (staged work included): the whole book is too much to hand it
            raise JoinError("a presentation lives in a folder of its own, not at the top of the book")
        raw = self._raw(site, site.folder + RECORD)
        if raw is None:
            raise JoinError(f"{site.folder} holds no {RECORD} — a folder plays as a presentation when it has one")
        deck = parse_record(raw)
        got = self.sites.lookup(site, site.folder + deck["entry"])
        if got is None or got == "folder":
            raise JoinError(f"the presentation names {deck['entry']}, which is not in {site.folder}")
        self.sites.registry.add(site)
        return {"site": site, "deck": deck}
