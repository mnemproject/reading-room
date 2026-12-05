"""podcasts — episodic audio as a mnem platform: a show is a book, episodes are audio
leaves, and a standards-compliant RSS 2.0 feed makes it a real podcast surface.

This is honest about what it is: **filed, then broadcast** — no live infra.
It composes entirely over primitives that already exist:

1. **The audio source** (`add_episode` + the `podcast` filer): an episode's audio lands as a normal
   `/ytypes/audio/` content leaf through the shared ingest machinery (`book.ingest_many` — sealed
   bytes, `duration` extracted by ffprobe), alongside a `podcast_episode` yObj (title, description,
   air date, the audio's blob envelope). The generic ingest spool (`content.inbox`) drains a
   `filer="podcast"` envelope straight into a show book — device → show, offline-tolerant.
2. **The feed** (`rss_feed`): a deterministic, dependency-free RSS 2.0 emitter — channel + item
   elements, `<enclosure>`s pointing at ALREADY-PINNED bytes (a broadcast episode's IPFS CID),
   everything escaped. A pure function: episodes in, XML out.
3. **The broadcast act** (`broadcast`): an EXPLICIT, redaction-gated egress — a podcast episode may
   name people/places, so `redaction` is REQUIRED (say what was removed, or "none needed") — that
   publishes one episode's audio through `content.publisher` (EP egress policy, verifiable bundle →
   pinned CID → the publication ledger) and records the resolved enclosure URL back on the episode,
   so the feed can reference bytes that are genuinely public. Never auto-publishes.
4. **The listing site** (`sync_site`): the platform's discovery surface — a `content.canvas` site
   listing the broadcast episodes (an inline `<audio>` player per episode + the subscribe link to
   the RSS feed), rebuilt deterministically from the book.

The feed and the site only ever show episodes that have been broadcast — you cannot enclose bytes
that are not yet public.
"""
from __future__ import annotations

import html as _html
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import UUID, uuid4, uuid5

from . import canvas, media_meta, publisher
from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .leaf import _safe_name
from .navigate import NotInTree
from .schema import validate_yobj

MANIFEST_PATH = "/podcast/manifest.yobj"
EPISODES_PREFIX = "/episodes/"
SHOW_YTYPE = "/ytypes/podcast_show/"
EPISODE_YTYPE = "/ytypes/podcast_episode/"
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
_UUID_NS = UUID("b7f4c2a8-1e63-4d95-8a02-9c5e7f3061d4")

# Common audio mimes → a friendly file extension for the in-bundle enclosure filename (cosmetic;
# the enclosure's `type` attribute carries the authoritative mime).
_MIME_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
             "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus", "audio/flac": "flac",
             "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav"}

_SHOW_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "podcast_show", "label": "Podcast Show",
    "description": "Book-local: a podcast's channel metadata — title, description, public link, "
                   "language, author, cover image, category, explicit flag. The RSS channel, as a "
                   "yObj; the book IS the show.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"title": {"type": "string"}, "description": {"type": "string"},
                              "link": {"type": "string"}, "language": {"type": "string"},
                              "author": {"type": "string"}, "image": {"type": "string"},
                              "category": {"type": "string"}, "explicit": {"type": "boolean"},
                              "copyright": {"type": "string"}},
               "required": ["title", "description", "link"]},
}

_EPISODE_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "podcast_episode", "label": "Podcast Episode",
    "description": "Book-local: one podcast episode — asserted air date, title, description, its "
                   "audio blob envelope (path/mime/size/duration), and (once broadcast) the "
                   "enclosure URL + CID that make its bytes public and the redaction note that "
                   "gated the egress.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"published_at": {"type": "string"}, "title": {"type": "string"},
                              "description": {"type": "string"}, "guid": {"type": "string"},
                              "audio": {"type": "object"}, "enclosure": {"type": "object"},
                              "cid": {"type": "string"}, "redaction": {"type": "string"},
                              "broadcast_at": {"type": "string"}},
               "required": ["published_at", "title", "audio"]},
}


# --- time helpers (pure; deterministic — no clock reads) -----------------------------------------

def _iso(when: Any) -> str:
    """Normalize a datetime or ISO string to a UTC `…Z` second-precision string (the stored + shard
    form — string order == time order), mirroring `content.timeline`."""
    if isinstance(when, str):
        when = datetime.fromisoformat(when.replace("Z", "+00:00"))
    if not isinstance(when, datetime):
        raise ValueError(f"published_at must be a datetime or ISO string, got {type(when).__name__}")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_RFC822_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RFC822_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _rfc822(iso: str) -> str:
    """ISO-Z → the RFC-822 date RSS `pubDate` wants (e.g. `Sat, 04 Jul 2026 22:00:00 +0000`). Pure,
    locale-independent (hand-formatted, not `strftime` which localizes day/month names)."""
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    return (f"{_RFC822_DAYS[dt.weekday()]}, {dt.day:02d} {_RFC822_MONTHS[dt.month - 1]} "
            f"{dt.year:04d} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d} +0000")


def _ext(mime_type: str) -> str:
    return _MIME_EXT.get((mime_type or "").split(";")[0].strip().lower(),
                         (mime_type or "").split("/")[-1].split(";")[0].strip() or "bin")


# --- filing (the book side) ----------------------------------------------------------------------

def _file_yobj(book: Any, path: str, yobj: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ book-local type) then seal + file — the timeline/canvas convention."""
    validate_yobj(yobj, require_schema=True, load=book_local_resolver(book, key=key))
    return book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=yobj["ytype"])


def _ensure_types(book: Any, *, key: bytes, signer: Any) -> None:
    for doc in (_SHOW_TYPE_DOC, _EPISODE_TYPE_DOC):
        try:
            book.resolve(local_type_path(doc["name"]))
        except NotInTree:
            define_local_type(book, doc, key=key, signer=signer)


def start_show(book: Any, *, title: str, description: str, link: str, language: str = "en",
               author: Optional[str] = None, image: Optional[str] = None,
               category: Optional[str] = None, explicit: bool = False,
               copyright: Optional[str] = None, key: bytes, signer: Any) -> dict:
    """Start a podcast on `book`: register the book-local types + file the show manifest (the RSS
    channel metadata). `title`/`description`/`link` are the RSS-required channel fields. Refuses a
    book that already has a show (one show per book, like a timeline/site)."""
    try:
        read_record(book, MANIFEST_PATH, key=key)
        raise ValueError("book already has a podcast show (manifest present)")
    except NotInTree:
        pass
    _ensure_types(book, key=key, signer=signer)
    show = {
        "ytype": SHOW_YTYPE, "ytype_label": "Podcast Show",
        "name": "podcast-show", "label": title, "description": description,
        "uuid": str(uuid5(_UUID_NS, f"podcast_show:{getattr(book, 'book_uuid', 'book')}")),
        "graph": [], "title": title, "link": link, "language": language, "explicit": bool(explicit),
        **({"author": author} if author else {}),
        **({"image": image} if image else {}),
        **({"category": category} if category else {}),
        **({"copyright": copyright} if copyright else {}),
    }
    _file_yobj(book, MANIFEST_PATH, show, key=key, signer=signer)
    return show


def read_show(book: Any, *, key: bytes) -> dict:
    try:
        return read_record(book, MANIFEST_PATH, key=key)
    except NotInTree:
        raise ValueError("book has no podcast show; call start_show first") from None


def add_episode(book: Any, audio: bytes, *, mime_type: str, title: str, published_at: Any,
                description: Optional[str] = None, guid: Optional[str] = None,
                key: bytes, signer: Any, file_arikuri: bool = True) -> dict:
    """File one episode: ingest its audio as a sealed `/ytypes/audio/` leaf (duration extracted by
    ffprobe via the shared `ingest_many`) and file the `podcast_episode` yObj. `published_at` is the
    asserted AIR DATE (the feed's `pubDate`); the episode id is date-compact so lexical order ≈ time
    order (the atproto TID lesson). This is filing only — publishing the bytes is `broadcast`."""
    read_show(book, key=key)                        # a show must exist (raises otherwise)
    if not (mime_type or "").lower().startswith("audio/"):
        raise ValueError(f"an episode needs audio bytes; got mime_type={mime_type!r}")
    published_iso = _iso(published_at)
    dt = datetime.fromisoformat(published_iso.replace("Z", "+00:00"))
    ep_id = f"{dt:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    base = f"{EPISODES_PREFIX}{published_iso[:7]}/{ep_id}"
    audio_path = f"{base}/audio.{_ext(mime_type)}"

    meta = media_meta.extract(audio, mime_type)     # duration for the blob envelope + itunes:duration
    book.ingest_many([{"path": audio_path, "data": audio, "mime_type": mime_type,
                       "native_path": title}], key=key, signer=signer, file_arikuri=file_arikuri)

    envelope = {"path": audio_path, "mime_type": mime_type, "size_bytes": len(audio)}
    if meta.get("duration") is not None:
        envelope["duration"] = meta["duration"]
    episode = {
        "ytype": EPISODE_YTYPE, "ytype_label": "Podcast Episode",
        "name": _safe_name(ep_id), "label": title,
        "description": description or title,
        "uuid": str(uuid5(_UUID_NS, f"podcast_episode:{getattr(book, 'book_uuid', 'book')}:{ep_id}")),
        "graph": [], "published_at": published_iso, "title": title, "audio": envelope,
        "guid": guid or ep_id,
    }
    _file_yobj(book, f"{base}/episode.yobj", episode, key=key, signer=signer)
    return {"path": f"{base}/episode.yobj", "episode": episode}


def read_episodes(book: Any, *, key: bytes, newest_first: bool = True,
                  broadcast_only: bool = False) -> list:
    """Every episode yObj, ordered by asserted air date. `broadcast_only` keeps just the episodes
    whose bytes are public (they carry an `enclosure`) — what the feed and the site show."""
    eps = [read_record(book, p, key=key) for p, _k in book.walk()
           if p.startswith(EPISODES_PREFIX) and p.endswith("/episode.yobj")]
    if broadcast_only:
        eps = [e for e in eps if e.get("enclosure")]
    eps.sort(key=lambda e: (e.get("published_at") or "", e.get("guid") or ""), reverse=newest_first)
    return eps


# --- the feed (pure; deterministic; dependency-free) --------------------------------------------

# Characters legal in XML 1.0 char data are #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] |
# [#x10000-#x10FFFF]. `html.escape` leaves illegal C0 control chars (a stray \x00/\x07 in scraped
# or pasted metadata) untouched — they cannot be escaped, only dropped, or the whole feed is
# not well-formed and every podcast client rejects it. Strip them BEFORE escaping.
_XML_ILLEGAL = re.compile(
    "[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _clean(s: Any) -> str:
    return _XML_ILLEGAL.sub("", "" if s is None else str(s))


def _esc(s: Any) -> str:
    """Escape element text (& < >), first dropping XML-illegal control chars."""
    return _html.escape(_clean(s), quote=False)


def _att(s: Any) -> str:
    """Escape an attribute value (& < > \" '), first dropping XML-illegal control chars."""
    return _html.escape(_clean(s), quote=True)


def rss_feed(show: dict, episodes: list, *, self_link: Optional[str] = None) -> str:
    """The watchable artifact of a podcast: a deterministic, standards-compliant RSS 2.0 feed for
    `show` (the channel) over `episodes` (each an already-BROADCAST `podcast_episode` — it MUST carry
    an `enclosure` {url, length, type}, i.e. its bytes are pinned). Everything is escaped (a title is
    content, never markup). A pure function: same inputs → identical XML, no clock, no network.

    Raises if no episode is enclosable — an empty feed is a mistake, not a feed."""
    items = [e for e in episodes if (e.get("enclosure") or {}).get("url")]
    if not items:
        raise ValueError("no broadcast episodes to feed — an episode must be broadcast (its bytes "
                         "pinned) before it can be enclosed")
    items = sorted(items, key=lambda e: (e.get("published_at") or "", e.get("guid") or ""), reverse=True)

    ch = [f"<title>{_esc(show.get('title'))}</title>",
          f"<link>{_esc(show.get('link'))}</link>",
          f"<description>{_esc(show.get('description'))}</description>",
          f"<language>{_esc(show.get('language') or 'en')}</language>",
          f"<itunes:explicit>{'true' if show.get('explicit') else 'false'}</itunes:explicit>",
          f"<lastBuildDate>{_rfc822(items[0]['published_at'])}</lastBuildDate>"]
    if self_link:
        ch.append(f'<atom:link href="{_att(self_link)}" rel="self" type="application/rss+xml"/>')
    if show.get("author"):
        ch.append(f"<itunes:author>{_esc(show['author'])}</itunes:author>")
    if show.get("image"):
        ch.append(f'<itunes:image href="{_att(show["image"])}"/>')
    if show.get("category"):
        ch.append(f'<itunes:category text="{_att(show["category"])}"/>')
    if show.get("copyright"):
        ch.append(f"<copyright>{_esc(show['copyright'])}</copyright>")

    item_xml = []
    for e in items:
        enc = e["enclosure"]
        parts = [f"<title>{_esc(e.get('title'))}</title>",
                 f"<description>{_esc(e.get('description') or e.get('title'))}</description>",
                 f"<pubDate>{_rfc822(e['published_at'])}</pubDate>",
                 f'<guid isPermaLink="false">{_esc(e.get("guid"))}</guid>',
                 f'<enclosure url="{_att(enc["url"])}" length="{int(enc.get("length") or 0)}" '
                 f'type="{_att(enc.get("type") or "audio/mpeg")}"/>']
        dur = (e.get("audio") or {}).get("duration")
        if dur is not None:
            parts.append(f"<itunes:duration>{int(round(float(dur)))}</itunes:duration>")
        if e.get("description"):
            parts.append(f"<itunes:summary>{_esc(e['description'])}</itunes:summary>")
        item_xml.append("<item>" + "".join(parts) + "</item>")

    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<rss version="2.0" xmlns:itunes="{ITUNES_NS}" '
            'xmlns:atom="http://www.w3.org/2005/Atom">\n'
            "<channel>" + "".join(ch) + "".join(item_xml) + "</channel>\n</rss>\n")


def feed_xml(book: Any, *, key: bytes, self_link: Optional[str] = None) -> str:
    """The book-reading convenience: emit the RSS feed for the show over its BROADCAST episodes (whose
    enclosures already carry their pinned IPFS URLs, resolved at `broadcast` time)."""
    return rss_feed(read_show(book, key=key),
                    read_episodes(book, key=key, broadcast_only=True), self_link=self_link)


# --- the broadcast act (explicit, redaction-gated egress via the publisher) ---------------------

def broadcast(book: Any, episode_path: str, *, redaction: str, published_at: str, gateway: str,
              key: bytes, signer: Any, pinner: Callable[[dict, dict], str],
              policy: str = "EP-1") -> dict:
    """The podcast egress act — EXPLICIT and redaction-gated (run only after operator confirmation):
    publish ONE episode's AUDIO through `content.publisher` (verifiable bundle → pinned CID → the
    publication ledger), then record the resolved `<enclosure>` URL + CID back onto the episode so the
    feed can reference bytes that are genuinely public. `redaction` is REQUIRED — a podcast may name
    people/places; say what was removed, or explicitly "none needed". Returns the publication yObj.
    NEVER auto-publishes: the caller (the podcasts skill / the request loop) gates the confirm.

    Only the audio leaf is published (NOT the whole episode folder): its bytes are immutable, so
    re-broadcasting (e.g. after a redaction edit) yields the SAME CID + a stable enclosure URL, and
    the mutable episode metadata (which the feed carries anyway) never leaks into the public bundle."""
    if not (redaction or "").strip():
        raise ValueError("broadcast requires a redaction note — say what was removed, or explicitly "
                         "'none needed'; a podcast episode may name people, places, private detail")
    if not published_at or len(published_at) < 10:
        raise ValueError("published_at must be a full ISO date/datetime — it is the shard key for "
                         "the publication ledger")
    episode = read_record(book, episode_path, key=key)   # raises NotInTree on a bad path
    if episode.get("ytype") != EPISODE_YTYPE or not (episode.get("audio") or {}).get("path"):
        raise ValueError(f"{episode_path} is not a podcast episode (no audio) — broadcast a "
                         "`podcast_episode` yObj filed by add_episode")
    audio_path = episode["audio"]["path"]
    audio_rel = audio_path.rsplit("/", 1)[-1]

    pub = publisher.publish(book, audio_path, key=key, signer=signer, published_at=published_at,
                            pinner=pinner, policy=policy, name=f"episode-{episode['name']}")

    enclosure = {"url": f"{gateway.rstrip('/')}/ipfs/{pub['cid']}/{audio_rel}",
                 "length": episode["audio"].get("size_bytes") or 0,
                 "type": episode["audio"]["mime_type"]}
    updated = {**episode, "enclosure": enclosure, "cid": pub["cid"], "redaction": redaction,
               "broadcast_at": published_at}
    _file_yobj(book, episode_path, updated, key=key, signer=signer)
    return pub


# --- the listing site (the platform's canvas discovery surface) ---------------------------------

def _listing_body(show: dict, episodes: list, *, feed_url: Optional[str]) -> str:
    """The episodes page body (canvas trusts the BODY as author HTML; we escape every interpolated
    value anyway — deterministic + defensive). Newest first, an inline player per episode."""
    head = [f"<h2>{_esc(show.get('title'))}</h2>",
            f"<p>{_esc(show.get('description'))}</p>"]
    if feed_url:
        head.append(f'<p>Subscribe: <a href="{_att(feed_url)}">RSS feed</a></p>')
    if not episodes:
        head.append("<p><em>No episodes broadcast yet.</em></p>")
    rows = []
    for e in episodes:
        enc = e.get("enclosure") or {}
        rows.append(
            "<section>"
            f"<h3>{_esc(e.get('title'))}</h3>"
            f"<small>{_esc(_rfc822(e['published_at']))}</small>"
            f"<p>{_esc(e.get('description') or e.get('title'))}</p>"
            f'<audio controls preload="none" src="{_att(enc.get("url"))}"></audio>'
            "</section>")
    return "".join(head) + "".join(rows)


def sync_site(book: Any, *, key: bytes, signer: Any, feed_url: Optional[str] = None) -> dict:
    """Build (or refresh) the platform's canvas listing site on this book: a `home` page listing the
    BROADCAST episodes with an inline player each + the subscribe link. Idempotent — re-run after each
    broadcast to regenerate the surface from the book. Returns the site manifest."""
    show = read_show(book, key=key)
    try:
        canvas.read_manifest(book, key=key)
    except ValueError:
        canvas.start_site(book, title=show.get("title") or "Podcast",
                          footer=show.get("copyright"), key=key, signer=signer)
    body = _listing_body(show, read_episodes(book, key=key, broadcast_only=True), feed_url=feed_url)
    canvas.put_page(book, "home", body, title="Episodes", key=key, signer=signer)
    return canvas.read_manifest(book, key=key)
