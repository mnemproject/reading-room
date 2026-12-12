"""Marketplace channels and listings (docs/mnembyte-hosting-design.md §11d, §11f, §11h; docs/market.md).

    market_channel    a seller's channel: a title, its MEDIUM (picked first, never changed) and the media kinds it takes
    market_listing    one media_item offered in a channel: its license, its category, where it goes (free feeds
                      and/or stores), listed or unlisted

Both are book-local yTypes (`readingroom/types/*.ytype`, governance §9b), filed into a book's `/.ytypes/` in the same
batch as the first record that needs them. The listing type is `market_listing`, not `listing`: yettagam already has a
`listing` (the store catalog's) and a book-local type of the same name would shadow it.

THE RULES, each enforced at write time for every record the room stages (StagingService.write_checks, whatever route
it came from) and again over the batch at /approve (StagingService.batch_checks):
  * a channel's medium is immutable: a new version of a channel with another medium is refused;
  * a channel's kinds are kinds of its medium;
  * a listing's category is its channel's medium and one of the channel's kinds, and its item's yType fits that kind;
  * its destinations are the ones `allowed_destinations(medium, kind)` gives (pure, below), at least one;
  * its license_ref is the item's own;
  * while it is LISTED: the seller is the license's licensor and wrote the item and the license if they are already
    in the book (verified commit signer); no non_distributable item or file goes anywhere; a feed needs a license
    that lets anyone stream it (`licenses.stream_check`), a store one a buyer may save the item under
    (`licenses.sale_check`), both through `may()`;
  * types that extend a market type meet the same rules (classified by ancestry);
  * at /approve, pushed listings that depend on what a batch touched are checked again (check_batch). Serving must
    still check each listing when it is read: other rooms' pushes are not seen here (docs/market.md).

No price lives here: a store's one price per store is the store's (a parallel build), and payments are not here.
Every write only STAGES; pushing is the normal /approve, on the person's word, after the target card.

Paths (path-authority approval in docs/market.md, and rows in .claude/skills/path-authority/SKILL.md):
    /market/channels/<slug>.yobj                                     flat, bounded: at most MAX_CHANNELS per book
    /market/listings/<channel-slug>/YYYY/MM/DD/<HHMM>-<slug>.yobj    name folder (the channel), date shard to the day
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid as _uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from .session import JoinError

VERSION = "1.0.0"
CHANNEL = "market_channel"
LISTING = "market_listing"
DEPENDENTS = "market_dependents"
TYPE_NAMES = (CHANNEL, LISTING, DEPENDENTS)
DEPENDENTS_YTYPE = f"/ytypes/{DEPENDENTS}/"
CHANNEL_YTYPE = f"/ytypes/{CHANNEL}/"
LISTING_YTYPE = f"/ytypes/{LISTING}/"
CHANNELS_ROOT = "/market/channels/"
LISTINGS_ROOT = "/market/listings/"
DEPS_ROOT = "/market/deps/"
MAX_DEP_PAGES = 50                   # pages one target's dependents may have: 50,000 listings share one record, at most
DEP_PAGE = 1000                      # listings per dependents page (path-authority: one record stays small)
MAX_CHANNELS = 200                   # the flat channels folder's bound (path-authority)
MAX_TAGS = 20
STATES = ("listed", "unlisted")

#: the free feeds and the stores a visitor browses (§11h "One creator, many stores")
FEEDS = ("podcasts", "videos", "music", "shorts", "images", "galleries")
STORES = ("music", "book", "video", "digital-image", "photography")
FEED_LABELS = {"podcasts": "Podcasts", "videos": "Videos", "music": "Music", "shorts": "Shorts",
               "images": "Images", "galleries": "Galleries"}
STORE_LABELS = {"music": "Music store", "book": "Book store", "video": "Video store",
                "digital-image": "Digital image store", "photography": "Photography store"}

_A, _V, _G, _I, _M = "audio_item", "video_item", "gif_item", "image_item", "media_item"


def _k(label: str, items: tuple, feeds: tuple, stores: tuple) -> dict:
    return {"label": label, "items": items, "feeds": feeds, "stores": stores}


def _same(labels: dict, items: tuple, feeds: tuple, stores: tuple) -> dict:
    return {k: _k(v, items, feeds, stores) for k, v in labels.items()}


#: medium → its label and its kinds; each kind → the item yTypes it can be, the feeds and the stores it may go to.
#: (§11d's kinds for the launch mediums, with Podcasts, Books and Photography for the feeds and stores of §11h.)
MEDIUMS: dict = {
    "video": {"label": "Video", "kinds": {
        **_same({"movie": "Movie", "short-film": "Short film", "documentary": "Documentary",
                 "series-episode": "Series episode", "music-video": "Music video", "concert": "Concert",
                 "lesson": "Tutorial or course lesson", "vlog": "Vlog", "animation": "Animation"},
                (_V,), ("videos",), ("video",)),
        "trailer": _k("Trailer", (_V,), ("videos",), ()),               # a trailer is shown, not sold
    }},
    "shorts": {"label": "Shorts", "kinds": _same(
        {"short": "Vertical short", "reel": "Reel", "clip": "Clip"}, (_V,), ("shorts",), ("video",))},
    "music": {"label": "Music", "kinds": _same(
        {"track": "Track", "album": "Album or EP", "stems": "Stems and samples", "loop": "Loop",
         "sound-effect": "Sound effect", "beat": "Beat", "ringtone": "Ringtone", "dj-mix": "DJ mix",
         "radio-show": "Radio show", "spoken-word": "Spoken word", "asmr": "ASMR", "meditation": "Meditation"},
        (_A,), ("music",), ("music",))},
    "podcasts": {"label": "Podcasts", "kinds": {
        "podcast-episode": _k("Podcast episode", (_A, _V), ("podcasts",), ()),
    }},
    "books": {"label": "Books", "kinds": {
        "audiobook": _k("Audiobook", (_A,), (), ("book",)),
        "ebook": _k("E-book", (_M,), (), ("book",)),
        "comic": _k("Comic", (_M, _I), (), ("book",)),
    }},
    "images": {"label": "Images", "kinds": {
        **_same({"illustration": "Illustration", "digital-painting": "Digital painting", "sticker": "Sticker",
                 "meme": "Meme", "wallpaper": "Wallpaper", "poster": "Poster", "comic-page": "Comic page",
                 "3d-render": "3D render", "pixel-art": "Pixel art", "generative-art": "Generative art"},
                (_I,), ("images", "galleries"), ("digital-image",)),
        "photo": _k("Photo", (_I,), ("images", "galleries"), ("digital-image", "photography")),
        "gif": _k("GIF", (_G,), ("images",), ("digital-image",)),
    }},
    "photography": {"label": "Photography", "kinds": {
        "photo": _k("Photo", (_I,), ("images", "galleries"), ("photography", "digital-image")),
    }},
    # VR and AR are sold only in the Video and Digital image stores until they have stores of their own (§11h)
    "vr": {"label": "VR", "kinds": {
        "360-video": _k("360° video", (_V,), ("videos",), ("video",)),
        "180-stereo-video": _k("180° stereo video", (_V,), ("videos",), ("video",)),
        "vr-experience": _k("VR experience (WebXR scene)", (_M,), (), ("video",)),
        "volumetric-capture": _k("Volumetric capture", (_M, _V), (), ("video",)),
        "360-photo": _k("360° photo", (_I,), ("images", "galleries"), ("digital-image",)),
    }},
    "ar": {"label": "AR", "kinds": {
        "ar-filter": _k("AR filter or lens", (_M,), (), ("digital-image",)),
        "ar-object": _k("AR object (glTF / USDZ)", (_M,), (), ("digital-image",)),
        "ar-scene": _k("AR scene", (_M,), (), ("digital-image",)),
        "ar-art": _k("AR art in a place", (_M, _I), (), ("digital-image",)),
    }},
}
#: the order a seller picks from: the five launch mediums first (§11f), then Images and the feeds' and stores' own
MEDIUMS = {m: MEDIUMS[m] for m in ("video", "shorts", "music", "vr", "ar", "images", "podcasts", "books", "photography")}
ALL_KINDS = frozenset(k for m in MEDIUMS.values() for k in m["kinds"])
_WORD = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class MarketError(JoinError):
    """A channel or listing that cannot be made as asked; the message names what is wrong."""


# ------------------------------------------------------------------ the pure rules
def kinds_of(medium: str) -> tuple:
    if medium not in MEDIUMS:
        raise MarketError(f"medium {medium!r} is not one of {', '.join(MEDIUMS)}")
    return tuple(MEDIUMS[medium]["kinds"])


def _kind(medium: str, kind: str) -> dict:
    kinds = MEDIUMS.get(medium, {}).get("kinds") if medium in MEDIUMS else None
    if kinds is None:
        raise MarketError(f"medium {medium!r} is not one of {', '.join(MEDIUMS)}")
    if kind not in kinds:
        raise MarketError(f"{kind!r} is not a kind of the {MEDIUMS[medium]['label']} medium "
                          f"({', '.join(kinds)})")
    return kinds[kind]


def allowed_destinations(medium: str, kind: str, category: Optional[dict] = None) -> dict:
    """THE DESTINATION RULE (pure): the free feeds and the stores a listing of `kind` in a `medium` channel may go to.
    `category` (genre, tags) is accepted so the rule can grow by it; today the medium and kind decide alone."""
    k = _kind(medium, kind)
    return {"feeds": list(k["feeds"]), "stores": list(k["stores"])}


def check_destinations(medium: str, kind: str, feeds: Iterable[str], stores: Iterable[str],
                       category: Optional[dict] = None) -> dict:
    """The destinations asked for, checked: each one must be allowed for the medium and kind, and there is at least
    one. Refuses naming every mismatch (`a video in the Music store`). Returns {feeds, stores} in canonical order."""
    feeds, stores = list(feeds or ()), list(stores or ())
    allowed = allowed_destinations(medium, kind, category)
    label = MEDIUMS[medium]["kinds"][kind]["label"].lower()
    bad = []
    for f in feeds:
        if f not in FEEDS:
            bad.append(f"{f!r} is not a feed ({', '.join(FEEDS)})")
        elif f not in allowed["feeds"]:
            bad.append(f"a {label} cannot go to the {FEED_LABELS[f]} feed")
    for s in stores:
        if s not in STORES:
            bad.append(f"{s!r} is not a store ({', '.join(STORES)})")
        elif s not in allowed["stores"]:
            bad.append(f"a {label} cannot be sold in the {STORE_LABELS[s]}")
    if bad:
        ok = [FEED_LABELS[f] + " feed" for f in allowed["feeds"]] + [STORE_LABELS[s] for s in allowed["stores"]]
        raise MarketError("; ".join(bad) + f". A {label} may go to: {', '.join(ok) or 'nowhere yet'}.")
    if not feeds and not stores:
        raise MarketError("a listing goes to at least one feed or store")
    return {"feeds": [f for f in FEEDS if f in feeds], "stores": [s for s in STORES if s in stores]}


def check_item_type(medium: str, kind: str, item_type: str) -> None:
    """The item's yType (by name) must fit the kind: a video_item is never a track."""
    k = _kind(medium, kind)
    if item_type not in k["items"]:
        raise MarketError(f"a {k['label'].lower()} is {' or '.join(_a(t) for t in k['items'])}; "
                          f"this item is {_a(item_type or 'record with no type')}")


def _a(word: str) -> str:
    return ("an " if str(word)[:1].lower() in "aeiou" else "a ") + str(word)


def _words(values: Iterable[str], what: str, limit: int) -> list:
    out = []
    for v in values or ():
        v = str(v).strip().lower()
        if not v:
            continue
        if not _WORD.match(v):
            raise MarketError(f"{what} {v!r}: lower-case letters, digits and hyphens, at most 40")
        if v not in out:
            out.append(v)
    if len(out) > limit:
        raise MarketError(f"at most {limit} {what}s")
    return out


def category(medium: str, kind: str, genre: str = "", tags: Iterable[str] = ()) -> dict:
    _kind(medium, kind)
    out = {"medium": medium, "kind": kind}
    g = _words([genre], "genre", 1) if genre else []
    if g:
        out["genre"] = g[0]
    t = _words(tags, "tag", MAX_TAGS)
    if t:
        out["tags"] = t
    return out


# ------------------------------------------------------------------ paths (path-authority)
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(text: str) -> str:
    from .media_lists import slug as _slug
    return _slug(text)


def channel_path(title: str) -> str:
    return f"{CHANNELS_ROOT}{slug(title)}.yobj"


def channel_slug(path: str) -> str:
    m = re.fullmatch(r"/market/channels/([a-z0-9-]+)\.yobj", path or "")
    if not m:
        raise MarketError(f"{path!r} is not a market channel's path (/market/channels/<slug>.yobj)")
    return m.group(1)


def listing_path(channel: str, title: str, at: datetime) -> str:
    return f"{LISTINGS_ROOT}{channel_slug(channel)}/{at:%Y/%m/%d}/{at:%H%M}-{slug(title)}.yobj"


# ------------------------------------------------------------------ the write-time check
def type_of(record: Any) -> str:
    from .media_lists import type_name
    return type_name(record.get("ytype")) if isinstance(record, dict) else ""


def market_kind_of(ytype: Any, read: Callable[[str], Optional[dict]]) -> str:
    """CHANNEL or LISTING when the type IS one or extends one (by ancestry, as media lists are classified: a book's
    own type that inherits market_channel is a channel and meets every channel rule); "" otherwise."""
    from .media_lists import ancestry_of
    if not ytype:
        return ""
    try:
        chain = ancestry_of(ytype, read)
    except JoinError:
        raise
    except Exception:  # noqa: BLE001 — a chain that does not resolve is not a market type; kilai's gate says why
        return ""
    for name in TYPE_NAMES:
        if name in chain:
            return name
    return ""


def _is_type(record: Any, name: str, read: Callable[[str], Optional[dict]]) -> bool:
    return isinstance(record, dict) and market_kind_of(record.get("ytype"), read) == name


def _is_license(record: Any, read: Callable[[str], Optional[dict]]) -> bool:
    from .media_lists import ancestry_of
    return isinstance(record, dict) and "license" in ancestry_of(record.get("ytype"), read)


def _spelled(record: dict) -> None:
    name = type_of(record)
    if name in TYPE_NAMES and record.get("ytype") != f"/ytypes/{name}/":
        raise MarketError(f"a {name} is spelled /ytypes/{name}/, not {record.get('ytype')!r}")


def check_channel(path: str, record: dict, prior: Optional[dict], read: Callable[[str], Optional[dict]]) -> None:
    """A channel's medium and kinds; and its medium never changes (`prior` is the channel at that path before this
    write: as staged, else as pushed)."""
    if not path.startswith(CHANNELS_ROOT):
        raise MarketError(f"a market channel is filed under {CHANNELS_ROOT}, not at {path}")
    channel_slug(path)
    medium = record.get("medium")
    kinds = record.get("kinds")
    allowed = kinds_of(str(medium))
    if not isinstance(kinds, list) or not kinds:
        raise MarketError("a channel accepts at least one kind")
    bad = [k for k in kinds if k not in allowed]
    if bad:
        raise MarketError(f"{', '.join(map(str, bad))} not a kind of the {MEDIUMS[medium]['label']} medium "
                          f"({', '.join(allowed)})")
    if _is_type(prior, CHANNEL, read) and prior.get("medium") != medium:
        raise MarketError(f"a channel's medium is fixed: {path} is a {prior.get('medium')} channel and stays one "
                          "(make a new channel for another medium)")


class Context:
    """What the listing check reads: records as the batch will land them, the seller, this book's coordinates, and
    `pushed_author(path)`: None when nothing is at `path` in the book yet (this room's own batch writes it), else the
    VERIFIED signer of the newest commit that wrote it ("" when unknown)."""

    def __init__(self, read: Callable[[str], Optional[dict]], seller: str, item_uri: Callable[[str], str],
                 pushed_author: Optional[Callable[[str], Optional[str]]] = None):
        self.read, self.seller, self.item_uri = read, seller, item_uri
        self.pushed_author = pushed_author or (lambda p: None)


def _license_path(ref: str, ctx: Context) -> str:
    """A license_ref names a record in THIS book: by path, or by this book's metarium:// URI."""
    if isinstance(ref, str) and ref.startswith("/"):
        return ref
    if isinstance(ref, str) and ref.startswith("metarium://"):
        from .conversation import ConversationError, parse_uri
        try:
            p = parse_uri(ref)["path"]
        except ConversationError as e:
            raise MarketError(str(e)) from None
        if ctx.item_uri(p) != ref.split("?", 1)[0].split("#", 1)[0]:
            raise MarketError("a listing's license is a record in this book (its path or this book's metarium:// URI)")
        return p
    raise MarketError("a listing names its license by path or metarium:// URI (license_ref)")


def path_of(ref: str, ctx: Context) -> str:
    """The book path a license_ref names (a path, or this book's metarium:// URI)."""
    return _license_path(ref, ctx)


def _flagged(value: Any) -> bool:
    """non_distributable is set unless absent or exactly False (licenses.may's own reading)."""
    return value is not None and value is not False


def _owned(what: str, path: str, ctx: Context) -> None:
    """A record already in the book counts as the seller's only when the seller wrote it (verified)."""
    author = ctx.pushed_author(path)
    if author is not None and author != ctx.seller:
        raise MarketError(f"{what} {path} was written by {author or 'someone this room cannot verify'}, not by you "
                          f"({ctx.seller or 'no identity'}): only its author can list it")


def check_listing(path: str, record: dict, ctx: Context) -> None:
    """Every rule a listing meets (the module docstring's list). The PUBLIC rules (ownership, non_distributable, the
    license allowing public streaming for a feed and a sale for a store) hold while the listing is `listed`; an
    unlisted listing goes nowhere, so it is the way to step a listing out before changing its item."""
    if not path.startswith(LISTINGS_ROOT):
        raise MarketError(f"a market listing is filed under {LISTINGS_ROOT}, not at {path}")
    ch = record.get("channel") if isinstance(record.get("channel"), dict) else {}
    cpath = str(ch.get("path") or "")
    cslug = channel_slug(cpath)
    if not path.startswith(f"{LISTINGS_ROOT}{cslug}/"):
        raise MarketError(f"a listing of {cpath} is filed under {LISTINGS_ROOT}{cslug}/")
    channel = ctx.read(cpath)
    if not _is_type(channel, CHANNEL, ctx.read):
        raise MarketError(f"{cpath} is not a market channel in this book")
    cat = record.get("category") if isinstance(record.get("category"), dict) else {}
    medium, kind = cat.get("medium"), cat.get("kind")
    if medium != channel.get("medium") or ch.get("medium") != channel.get("medium"):
        raise MarketError(f"{cpath} is a {channel.get('medium')} channel; this listing says {medium!r}")
    if kind not in (channel.get("kinds") or ()):
        raise MarketError(f"{cpath} takes {', '.join(channel.get('kinds') or ())}; not {kind!r}")
    # the item
    it = record.get("item") if isinstance(record.get("item"), dict) else {}
    ipath, iuri = str(it.get("path") or ""), str(it.get("uri") or "")
    if not ipath.startswith("/") or iuri != ctx.item_uri(ipath):
        raise MarketError("a listing's item is a media item in this book, named by its metarium:// URI")
    item = ctx.read(ipath)
    if not item:
        raise MarketError(f"{ipath} is not in this book (or is staged for deletion)")
    from .media_lists import ITEM_BASE, ancestry_of
    if ITEM_BASE not in ancestry_of(item.get("ytype"), ctx.read):
        raise MarketError(f"{ipath} is not a media item")
    check_item_type(medium, kind, type_of(item))
    if it.get("ytype") != item.get("ytype"):
        raise MarketError(f"the listing says its item is {it.get('ytype')}; {ipath} is {item.get('ytype')}")
    # the license is the item's own
    ref = record.get("license_ref")
    if not ref or ref != item.get("license_ref"):
        raise MarketError(f"a listing is under its item's license: {ipath} names "
                          f"{item.get('license_ref') or 'no license'}, the listing {ref or 'none'}")
    lpath = _license_path(ref, ctx)
    lic = ctx.read(lpath)
    if not _is_license(lic, ctx.read):
        raise MarketError(f"{ref} is not a license record in this book")
    dest = record.get("destinations") if isinstance(record.get("destinations"), dict) else {}
    check_destinations(medium, kind, dest.get("feeds") or (), dest.get("stores") or (), cat)
    if record.get("state") not in STATES:
        raise MarketError(f"a listing is {' or '.join(STATES)}")
    if record["state"] != "listed":
        return
    # PUBLIC: who may list it, and whether its license lets it go out at all
    _owned("the item", ipath, ctx)
    _owned("the license", lpath, ctx)
    flagged = [ipath] if _flagged(item.get("non_distributable")) else []
    for f in item.get("files") or ():
        fp = f.get("path") if isinstance(f, dict) else None
        if isinstance(fp, str) and fp.startswith("/"):
            leaf = ctx.read(fp)
            if isinstance(leaf, dict) and _flagged(leaf.get("non_distributable")):
                flagged.append(fp)
    if flagged:
        raise MarketError(f"{', '.join(flagged)} is marked non_distributable: it can go to no feed and no store")
    from .licenses import sale_check, stream_check
    luri = ctx.item_uri(lpath)
    if dest.get("feeds"):
        d = stream_check(lic, item=item, item_uri=iuri, license_uri=luri, seller=ctx.seller)
        if not d:
            raise MarketError(f"a free feed needs a license that lets anyone stream it: {d.reason}")
    if dest.get("stores"):
        d = sale_check(lic, item=item, item_uri=iuri, license_uri=luri, seller=ctx.seller)
        if not d:
            raise MarketError(f"a store listing needs a license that allows a sale: {d.reason}")


def check_record(path: str, record: Any, ctx: Context, prior: Callable[[str], Optional[dict]]) -> None:
    """The write-time hook: does nothing for records that are neither a channel nor a listing (nor extend one)."""
    if not isinstance(record, dict):
        return
    name = market_kind_of(record.get("ytype"), ctx.read)
    if not name:
        return
    _spelled(record)
    if name == CHANNEL:
        check_channel(path, record, prior(path), ctx.read)
    elif name == DEPENDENTS:
        check_dependents(path, record, prior(path), ctx.read)
    else:
        check_listing(path, record, ctx)


# ------------------------------------------------------------------ the room's side
def _context(staging, archive: str, book: str, writer: Optional[Callable[[str, str, str], str]] = None,
             read: Optional[Callable[[str], Optional[dict]]] = None) -> Context:
    from .conversation import ConversationError, format_uri
    from .media_lists import read_next, read_origin
    books = staging.books
    seller = books.join.address(archive) or ""
    genesis = (books.join.join_response(archive) or {}).get("genesis") or ""
    try:
        channel = int(books.coords(archive, book)["channel"])
    except (JoinError, KeyError, TypeError, ValueError):
        channel = None

    def item_uri(p: str) -> str:
        if not genesis or channel is None:
            raise MarketError("this archive names no chain (genesis) or this book no channel, so a listing cannot "
                              "name its item by metarium:// URI")
        try:
            return format_uri(genesis, channel, p)
        except ConversationError as e:
            raise MarketError(str(e)) from None

    authors: dict = {}

    def pushed_author(p: str) -> Optional[str]:
        if p in authors:                      # one shared license, a thousand listings: verified once
            return authors[p]
        got: Optional[str]
        if read_origin(staging, archive, book, p) is None:
            got = None
        elif writer is None:
            got = ""
        else:
            try:
                got = writer(archive, book, p) or ""
            except JoinError:
                got = ""
        authors[p] = got
        return got
    return Context(read or (lambda p: read_next(staging, archive, book, p)), seller, item_uri, pushed_author)


def check_write(staging, archive: str, book: str, path: str, record, writer=None) -> None:
    """StagingService.write_checks: every record staged meets the market rules (callers hold the stage lock)."""
    if not isinstance(record, dict) or not record.get("ytype"):
        return
    from .media_lists import read_next, read_origin
    read = lambda p: read_next(staging, archive, book, p)          # noqa: E731
    if not market_kind_of(record.get("ytype"), read):
        return
    ctx = _context(staging, archive, book, writer)

    def prior(p):
        return read_next(staging, archive, book, p) or read_origin(staging, archive, book, p)
    check_record(path, record, ctx, prior)


#: the most dependent listings one /approve re-checks; past it that batch (only) is refused, naming the count
MAX_RECHECK = 5000


# ------------------------------------------------------------------ the dependents index (reverse edges)
def dep_head(target: str) -> str:
    """Where the dependents of `target` are listed: a hash shard, 256 × 256 folders, one head per target."""
    h = hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]
    return f"{DEPS_ROOT}{h[:2]}/{h[2:4]}/{h}.yobj"


def dep_page(target: str, n: int) -> str:
    """Page n (≥ 2) of a target's dependents; the head is page 1."""
    return dep_head(target)[:-5] + f"-{int(n)}.yobj"


def targets_of(listing: Any, read: Callable[[str], Optional[dict]], ctx: Optional[Context] = None) -> set:
    """What a listing depends on: its channel, its item, its license and its item's file records (paths)."""
    if not isinstance(listing, dict):
        return set()
    out = set()
    cp = (listing.get("channel") or {}).get("path") if isinstance(listing.get("channel"), dict) else None
    ip = (listing.get("item") or {}).get("path") if isinstance(listing.get("item"), dict) else None
    for p in (cp, ip):
        if isinstance(p, str) and p.startswith("/"):
            out.add(p)
    ref = listing.get("license_ref")
    if isinstance(ref, str) and ref.startswith("/"):
        out.add(ref)
    elif isinstance(ref, str) and ctx is not None:
        try:
            out.add(path_of(ref, ctx))
        except MarketError:
            pass
    item = read(ip) if isinstance(ip, str) and ip.startswith("/") else None
    for f in (item or {}).get("files") or ():
        fp = f.get("path") if isinstance(f, dict) else None
        if isinstance(fp, str) and fp.startswith("/"):
            out.add(fp)
    return out


def _page_count(head: dict, target: str) -> int:
    """The head's page count: absent means 1; otherwise an integer (a JSON integer, never 2.0, true or a string) in
    1..MAX_DEP_PAGES. Anything else refuses, so a malformed head can neither hide later pages nor cost a walk."""
    n = head.get("pages", 1)
    if type(n) is not int or not 1 <= n <= MAX_DEP_PAGES:
        raise MarketError(f"the dependents index of {target} says it has {n!r} pages; a page count is a whole number "
                          f"from 1 to {MAX_DEP_PAGES}")
    return n


def _dep_pages(target: str, read: Callable[[str], Optional[dict]], limit: Optional[int] = None) -> list:
    """[(path, record)] of a target's dependents records, head first; [] when nothing depends on it. Each page the
    head declares must exist (a missing one refuses, naming it: the index is whole or it is not trusted), and at most
    MAX_DEP_PAGES are read. With `limit`, reading stops once the pages read hold more listings than that."""
    head = read(dep_head(target))
    if not isinstance(head, dict):
        return []
    out = [(dep_head(target), head)]
    held = len(head.get("listings") or ())
    for n in range(2, _page_count(head, target) + 1):
        if limit is not None and held > limit:
            break
        rec = read(dep_page(target, n))
        if not isinstance(rec, dict):
            raise MarketError(f"page {n} of the dependents index of {target} is missing, so the listings that depend "
                              "on it cannot all be found. Nothing was pushed")
        out.append((dep_page(target, n), rec))
        held += len(rec.get("listings") or ())
    return out


def dependents(target: str, read: Callable[[str], Optional[dict]], limit: Optional[int] = None) -> list:
    """The listings that named `target` when they were staged (a superset: a listing since deleted or changed is
    still named; the caller re-reads each). `limit` stops the reading once more than that many are held."""
    seen, out = set(), []
    for _p, rec in _dep_pages(target, read, limit):
        for lp in rec.get("listings") or ():
            if isinstance(lp, str) and lp not in seen:
                seen.add(lp)
                out.append(lp)
    return out


def _indexed(listing: str, target: str, read: Callable[[str], Optional[dict]]) -> bool:
    """Is `listing` among `target`'s dependents? The head and the last page first (where an add lands), then the
    rest only when needed."""
    pages = _dep_pages(target, read)
    if not pages:
        return False
    order = [pages[0], pages[-1]] + pages[1:-1]
    return any(listing in (rec.get("listings") or ()) for _p, rec in order)


def check_dependents(path: str, record: dict, prior: Optional[dict],
                     read: Optional[Callable[[str], Optional[dict]]] = None) -> None:
    """A dependents record only GROWS, for the target its path names: dropping a listing from it would hide that
    listing from the re-check at /approve."""
    if not path.startswith(DEPS_ROOT):
        raise MarketError(f"a market dependents record is filed under {DEPS_ROOT}, not at {path}")
    target = record.get("target")
    if not isinstance(target, str) or not target.startswith("/"):
        raise MarketError("a dependents record names its target by path")
    head = dep_head(target)
    if path != head and not re.fullmatch(re.escape(head[:-5]) + r"-[2-9][0-9]*\.yobj", path):
        raise MarketError(f"the dependents of {target} are filed at {head} (and its pages), not at {path}")
    listings = record.get("listings")
    if not isinstance(listings, list) or not all(isinstance(x, str) for x in listings):
        raise MarketError("a dependents record lists listing paths")
    if len(listings) > DEP_PAGE:
        raise MarketError(f"a dependents page holds at most {DEP_PAGE} listings")
    if path == head:
        _page_count(record, target)                      # a malformed count refuses before it is compared
    if isinstance(prior, dict) and prior.get("ytype"):
        if prior.get("target") != target:
            raise MarketError(f"{path} lists the dependents of {prior.get('target')}, and only of it")
        gone = [x for x in prior.get("listings") or () if x not in listings]
        if gone:
            raise MarketError(f"a dependents record only grows: this write drops {', '.join(gone[:3])}")
        if path == head and type(prior.get("pages")) is int and record.get("pages", 1) < prior["pages"]:
            raise MarketError("a dependents record's pages only grow")
    if path == head:
        n = _page_count(record, target)
        if n > 1 and read is not None:
            for k in range(2, n + 1):                    # every declared page: in the book or in this batch
                page = read(dep_page(target, k))
                if not isinstance(page, dict) or page.get("target") != target:
                    raise MarketError(f"the dependents head of {target} says {n} pages, but page {k} does not exist "
                                      "(stage the pages first, then the head)")
    elif "pages" in record:
        raise MarketError("only a dependents head carries a page count")


def check_batch(staging, archive: str, book: str, *, writer=None, list_folder=None) -> None:
    """THE RULES AT /approve, over the batch as it will land, under the stage lock, before anything is signed:

      * every channel, listing and dependents record the batch adds (or a type extending one) is checked against the
        batch's end state; a channel's medium against the channel in the book; a dependents record never shrinks
        and is never deleted;
      * every listing the batch adds is in the dependents index of each thing it newly depends on, so a later
        change to that thing finds it (the market routes stage both; a listing staged by hand without them is
        refused here);
      * when the batch adds a channel, the channels folder stays within MAX_CHANNELS;
      * when the batch DELETES a record, or adds a media item, a license or a channel, the listings that depend on
        THAT path (the dependents index, read from the tree, never the index service) are checked again, and the
        push is refused naming the listing. A path nothing depends on (a brand-new item) costs one read.

    COST: one pass over the pending log; adds are classified from the `ytype` each action records, so a batch of
    photos and documents reads nothing. Then O(touched paths × their dependents): one head read per touched path,
    and per dependent its listing, item and file records. Authorship is verified again only for the paths this
    batch writes (a pushed record nobody touched kept the author it was checked with). At most MAX_RECHECK
    dependents per batch; past it THAT batch is refused, naming the count; every other batch still pushes.

    Known limit: this sees only THIS room's batch. A change pushed from another room, or a non_distributable flag
    set on a file record by a later batch, is not seen here: feeds and stores re-check a listing when they serve it
    (docs/market.md)."""
    from .media_lists import ITEM_BASE, ancestry_of, read_origin
    kl, _ = staging._kl(archive, book)
    last: dict = {}
    for a in kl.pending_log.actions:
        last[a.path] = a
    if not last:
        return
    memo: dict = {}
    from .session import _call

    def read(p: str) -> Optional[dict]:
        """The record as the batch will land it, straight off the worktree held above: a path the batch writes is its
        staged bytes, any other is the pushed leaf. (current_record re-resolves the worktree and rescans the whole
        pending log for every read: that, once per dependent, is what made this quadratic.)"""
        if p in memo:
            return memo[p]
        a = last.get(p)
        got = None
        if a is not None and a.kind != "add":
            pass
        elif a is not None:
            got = staging._staged_record(kl, a.content_kuri)
            if got is None:
                raise JoinError(f"the staged version of {p} cannot be read back — unstage it or push first")
        else:
            got = _pushed(p)
        memo[p] = got
        return got

    pushed_memo: dict = {}

    def _pushed(p: str) -> Optional[dict]:
        if p not in pushed_memo:
            try:
                pushed_memo[p] = json.loads(_call(kl.read_shallow, p))
            except JoinError as e:
                if "NotInTree" not in str(e):
                    raise
                pushed_memo[p] = None
            except ValueError:
                pushed_memo[p] = None
        return pushed_memo[p]
    origin = _pushed

    def prefetch(paths) -> None:
        """Read many PUSHED leaves at once. One read_shallow per leaf decodes the leaf's whole folder every time
        (the tree lists a folder's entries to find one), so N dependents in one folder cost N x the folder's width.
        Here each distinct folder is decoded ONCE for its leaves' addresses and the leaves are read by address in
        one batch. Anything unexpected falls back to the per-path read, which is slower and the same answer."""
        want = sorted({q for q in paths if q not in pushed_memo and q not in last})
        if len(want) < 8:
            return
        try:
            from mnem_core import navigate
            store, root = kl._proxy_store(), kl._origin_root()
            if not root:
                return
            by_folder: dict = {}
            for q in want:
                by_folder.setdefault(q.rsplit("/", 1)[0] or "/", []).append(q)
            addr: dict = {}
            for folder, qs in by_folder.items():
                try:
                    kids = {navigate._leaf_segment(c.label): c.kuri for c in
                            navigate.children(store, navigate.resolve(store, root, folder)) if c.kuri}
                except Exception:  # noqa: BLE001 — a folder that is absent has no leaves to prefetch
                    continue
                for q in qs:
                    if kids.get(q.rsplit("/", 1)[-1]):
                        addr[q] = kids[q.rsplit("/", 1)[-1]]
            got = kl.read_shallow_many(addr, root=root)
            for q in addr:
                try:
                    pushed_memo[q] = json.loads(got[q])
                except (JoinError, ValueError):
                    pass                       # left unread: the per-path read gives the real answer
                except Exception:  # noqa: BLE001 — a per-path failure is raised again when that path is read
                    pass
        except Exception:  # noqa: BLE001 — the prefetch is an optimisation only
            return
    ctx = None
    real = None

    def context() -> Context:
        nonlocal ctx, real
        if ctx is None:
            real = _context(staging, archive, book, writer, read=read)
            # a pushed record this batch does not touch kept the author it was verified with
            ctx = Context(read, real.seller, real.item_uri,
                          lambda p: real.pushed_author(p) if p in last else None)
        return ctx

    def fail(p: str, e: Exception, why: str = "") -> None:
        raise MarketError(f"{p} no longer holds to the market's rules in this batch: {e}{why}. Nothing was pushed — "
                          "unlist or change the listing in the same batch, or undo the change") from None

    checked: set = set()
    touched: list = []
    new_listings: list = []
    channel_added = False
    for p, a in last.items():
        if not p.endswith(".yobj"):
            continue
        if a.kind != "add":
            if p.startswith(DEPS_ROOT):
                raise MarketError(f"{p} is part of the market's dependents index and is never deleted. Nothing was "
                                  "pushed")
            touched.append(p)
            continue
        try:
            chain = ancestry_of(a.ytype or "", read) if a.ytype else ()
        except Exception:  # noqa: BLE001 — an unresolvable type is kilai's to refuse
            chain = ()
        kind = next((n for n in TYPE_NAMES if n in chain), "")
        if kind:
            rec = read(p)
            if rec is not None:
                try:
                    check_record(p, rec, context(), origin)
                except JoinError as e:
                    fail(p, e)
                checked.add(p)
                if kind == LISTING:
                    new_listings.append((p, rec))
            if kind == CHANNEL:
                touched.append(p)
                channel_added = True
        elif ITEM_BASE in chain or "license" in chain:
            touched.append(p)
    # every listing the batch adds is findable from what it newly depends on
    for p, rec in new_listings:
        before = origin(p)
        old = targets_of(before, origin) if before else set()
        for t in sorted(targets_of(rec, read, context()) - old):
            if not _indexed(p, t, read):
                raise MarketError(f"{p} is not in the market's dependents index for {t}, so a later change to {t} "
                                  "could not find it. Stage listings through the market routes (publish). Nothing "
                                  "was pushed")
    if channel_added:
        have = {p for p in (list_folder(CHANNELS_ROOT) if list_folder else ()) if p.endswith(".yobj")}
        have |= {p for p, a in last.items() if p.startswith(CHANNELS_ROOT) and p.endswith(".yobj") and a.kind == "add"}
        have -= {p for p, a in last.items() if a.kind != "add"}
        if len(have) > MAX_CHANNELS:
            raise MarketError(f"this batch would leave {len(have)} channels; a book holds at most {MAX_CHANNELS}. "
                              "Nothing was pushed")
    # the dependents of what this batch touched, and only those
    todo: dict = {}
    for t in touched:
        for lp in dependents(t, read, MAX_RECHECK):
            if lp not in checked:
                todo.setdefault(lp, set()).add(t)
    if len(todo) > MAX_RECHECK:
        raise MarketError(f"this batch changes what {len(todo)} listings depend on; one push re-checks at most "
                          f"{MAX_RECHECK}. Push the change in smaller batches, or list new items under a new license "
                          "instead of changing one this many listings share. Nothing was pushed")
    prefetch(todo)
    for lp, via in todo.items():
        rec = read(lp)
        if not _is_type(rec, LISTING, read):
            continue                                   # deleted since, or no longer a listing: nothing to hold
        if not (targets_of(rec, read, context()) & via):
            continue                                   # it no longer depends on what was touched
        try:
            check_listing(lp, rec, context())
        except JoinError as e:
            fail(lp, e, f" (this batch changed {', '.join(sorted(via))})")
        checked.add(lp)


class MarketService:
    """`history` (HistoryService) gives authorship: the verified signer of the newest commit that wrote a record
    (`last_writer`, as share links use it). `writer` replaces it (a test)."""

    def __init__(self, staging, browse=None, history=None,
                 writer: Optional[Callable[[str, str, str], str]] = None):
        self.staging = staging
        self.browse = browse
        self.history = history
        self._writer_fn = writer
        for hooks, fn in ((getattr(staging, "write_checks", None), self._write_check),
                          (getattr(staging, "batch_checks", None), self._batch_check)):
            if isinstance(hooks, list):
                hooks.append(fn)

    def writer(self, archive: str, book: str, path: str) -> str:
        """The VERIFIED signer of the newest commit that wrote `path`, or "" when unknown (which never matches)."""
        if self._writer_fn is not None:
            return self._writer_fn(archive, book, path) or ""
        if self.history is None:
            return ""
        try:
            got = self.history.last_writer(archive, book, path)
        except JoinError:
            return ""
        return (got.get("signer") or "") if got.get("known") else ""

    def _write_check(self, archive: str, book: str, path: str, record) -> None:
        check_write(self.staging, archive, book, path, record, writer=self.writer)

    def _batch_check(self, archive: str, book: str) -> None:
        def list_folder(folder: str, depth: int = 0) -> list:
            return self._records(archive, book, folder, depth, MAX_RECHECK + 1)
        check_batch(self.staging, archive, book, writer=self.writer,
                    list_folder=list_folder if self.browse is not None else None)

    # ---------------------------------------------------------------- reads
    def read(self, archive: str, book: str, path: str) -> Optional[dict]:
        from .media_lists import read_next
        return read_next(self.staging, archive, book, path)

    def _folder(self, archive: str, book: str, folder: str) -> list:
        if self.browse is None:
            return []
        entries, cursor = [], None
        while True:
            try:
                page = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=500)
            except JoinError as e:
                if any(w in str(e) for w in ("NotInTree", "(404)")) or "not found" in str(e).lower():
                    return entries
                raise
            entries.extend(page.get("entries") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                return entries

    def _records(self, archive: str, book: str, folder: str, depth: int, limit: int) -> list:
        """Record paths under `folder`, `depth` folder levels down, newest folders first (a date shard reads back
        from today); at most `limit`."""
        out: list = []
        entries = self._folder(archive, book, folder)
        subs = sorted((e for e in entries if e.get("is_folder")), key=lambda e: e.get("path") or "", reverse=True)
        if depth == 0:
            leaves = sorted((str(e.get("path")) for e in entries
                             if not e.get("is_folder") and str(e.get("path", "")).endswith(".yobj")), reverse=True)
            return leaves[:limit]
        for s in subs:
            p = s.get("path") or ""
            out.extend(self._records(archive, book, p if p.endswith("/") else p + "/", depth - 1, limit - len(out)))
            if len(out) >= limit:
                break
        return out

    def _pending_under(self, archive: str, book: str, root: str) -> list:
        kl, _ = self.staging._kl(archive, book)
        return [a.path for a in kl.pending_log.actions if a.kind == "add" and a.path.startswith(root)
                and a.path.endswith(".yobj")]

    def channels(self, archive: str, book: str, *, listings: int = 200) -> dict:
        """The book's channels, each with its listings (newest first), as the next push lands them."""
        paths = sorted(set(self._records(archive, book, CHANNELS_ROOT, 0, MAX_CHANNELS + 50))
                       | set(self._pending_under(archive, book, CHANNELS_ROOT)))
        out = []
        for p in paths:
            rec = self.read(archive, book, p)
            if not rec or type_of(rec) != CHANNEL:
                continue
            cs = channel_slug(p)
            root = f"{LISTINGS_ROOT}{cs}/"
            lps = sorted(set(self._records(archive, book, root, 3, listings))
                         | set(self._pending_under(archive, book, root)), reverse=True)[:listings]
            rows = []
            for lp in lps:
                lr = self.read(archive, book, lp)
                if lr and type_of(lr) == LISTING:
                    rows.append({"path": lp, "title": lr.get("title"), "state": lr.get("state"),
                                 "category": lr.get("category"), "destinations": lr.get("destinations"),
                                 "item": lr.get("item"), "license_ref": lr.get("license_ref")})
            out.append({"path": p, "title": rec.get("title"), "medium": rec.get("medium"),
                        "kinds": rec.get("kinds"), "about": rec.get("about") or "", "listings": rows})
        return {"channels": out}

    def licenses(self, archive: str, book: str) -> list:
        """The licenses a seller can pick: the presets and custom licenses filed in this book."""
        from .licenses import PRESETS
        paths = set(self._records(archive, book, "/licenses/presets/", 0, 50))
        paths |= set(self._records(archive, book, "/licenses/custom/", 2, 200))
        paths |= {p for p in self._pending_under(archive, book, "/licenses/") if not p.startswith("/licenses/grants/")}
        out = []
        for p in sorted(paths):
            rec = self.read(archive, book, p)
            if rec and type_of(rec) == "license":
                out.append({"path": p, "label": rec.get("label") or PRESETS.get(rec.get("preset"), {}).get("label"),
                            "preset": rec.get("preset"), "rights": rec.get("rights"),
                            "for_sale": bool(rec.get("price_terms")),
                            "licensor": (rec.get("licensor") or {}).get("address")})
        return out

    @staticmethod
    def vocabulary() -> dict:
        return {"mediums": [{"medium": m, "label": v["label"],
                             "kinds": [{"kind": k, "label": d["label"], "items": list(d["items"]),
                                        "feeds": list(d["feeds"]), "stores": list(d["stores"])}
                                       for k, d in v["kinds"].items()]} for m, v in MEDIUMS.items()],
                "feeds": [{"feed": f, "label": FEED_LABELS[f]} for f in FEEDS],
                "stores": [{"store": s, "label": STORE_LABELS[s]} for s in STORES], "states": list(STATES)}

    # ---------------------------------------------------------------- writes (stage only)
    def _ensure_types(self, archive: str, book: str, names: Iterable[str]) -> list:
        from .bookmark import type_doc
        from .card import ensure_local_type
        out = []
        for n in names:
            staged = ensure_local_type(self.staging, archive, book, n, type_doc(n))
            if staged:
                out.append(staged)
        return out

    def _rollback(self, archive: str, book: str, staged: list) -> None:
        for p in reversed(staged):
            try:
                self.staging.unstage(archive, book, p)
            except JoinError:
                pass

    def create_channel(self, archive: str, book: str, medium: str, title: str, *, kinds: Optional[list] = None,
                       about: str = "") -> dict:
        allowed = kinds_of(medium)
        title = (title or "").strip()
        if not 1 <= len(title) <= 80 or any(ord(c) < 32 for c in title):
            raise MarketError("a channel's title is 1–80 characters with no control characters")
        kinds = [k for k in (kinds or []) if k] or list(allowed)
        path = channel_path(title)
        at = _now()
        rec = {"ytype": CHANNEL_YTYPE, "ytype_label": "Market channel", "ytype_version": VERSION,
               "name": path.rsplit("/", 1)[-1][:-5], "label": title,
               "description": f"{MEDIUMS[medium]['label']} channel {title!r}",
               "uuid": str(_uuid.uuid4()), "graph": [], "title": title, "medium": medium,
               "kinds": [k for k in allowed if k in kinds] if set(kinds) <= set(allowed) else kinds,
               "created_at": _iso(at)}
        if about.strip():
            rec["about"] = about.strip()[:2000]
        with self.staging.stage_lock(archive, book):
            if self.read(archive, book, path) is not None:
                raise MarketError(f"{path} is already a channel; choose another title")
            have = set(self._records(archive, book, CHANNELS_ROOT, 0, MAX_CHANNELS + 1)) \
                | set(self._pending_under(archive, book, CHANNELS_ROOT))
            if len(have) >= MAX_CHANNELS:
                raise MarketError(f"a book holds at most {MAX_CHANNELS} channels")
            typed = self._ensure_types(archive, book, (CHANNEL,))
            try:
                self.staging.edit_record(archive, book, path, rec)
            except Exception:
                self._rollback(archive, book, typed)
                raise
        return {"path": path, "type_docs_staged": typed, "channel": rec}

    def edit_channel(self, archive: str, book: str, path: str, *, title: Optional[str] = None,
                     kinds: Optional[list] = None, about: Optional[str] = None, medium: Optional[str] = None) -> dict:
        """Change a channel's title, kinds or about. Its medium never changes: naming another one is refused."""
        with self.staging.stage_lock(archive, book):
            rec = self.read(archive, book, path)
            if not rec or type_of(rec) != CHANNEL:
                raise MarketError(f"{path} is not a market channel")
            if medium and medium != rec.get("medium"):
                raise MarketError(f"a channel's medium is fixed: {path} is a {rec.get('medium')} channel and stays "
                                  "one (make a new channel for another medium)")
            rec = dict(rec)
            if title is not None and title.strip():
                rec["title"] = rec["label"] = title.strip()[:80]
            if kinds:
                rec["kinds"] = list(kinds)
            if about is not None:
                rec["about"] = about.strip()[:2000]
            rec["updated_at"] = _iso(_now())
            self.staging.edit_record(archive, book, path, rec)
        return {"path": path, "channel": rec}

    def _plan_license(self, archive: str, book: str, ref: str, preset: str, *, seller: str, attribution: str,
                      rights: Optional[list]) -> tuple:
        """(path, record to stage or None): `ref` when picked, else a new license from `preset` (the existing license
        type and presets only; no price_terms are ever made here), with the seller as licensor. A preset the book
        already holds is picked, never overwritten."""
        from . import licenses as L
        if ref:
            if ref.startswith("/"):
                rec = self.read(archive, book, ref)
                if not rec or type_of(rec) != "license":
                    raise MarketError(f"{ref} is not a license record in this book")
            return ref, None
        if not preset:
            raise MarketError("pick a license (license_ref) or a preset to make one (license_preset)")
        if not seller:
            raise MarketError(f"{archive}: no identity to be the licensor — join first")
        try:
            rec = L.license_record(preset, licensor=seller, attribution=attribution,
                                   rights=rights if preset == "custom" else None)
        except L.LicenseError as e:
            raise MarketError(str(e)) from None
        if preset == "custom":
            path = self._free(archive, book, L.custom_path(f"custom-{_now():%d%H%M}"))
        else:
            path = L.preset_path(preset)
            if self.read(archive, book, path) is not None:
                return path, None
        return path, rec

    def publish(self, archive: str, book: str, *, channel: str, item: str, kind: str, title: str = "",
                license_ref: str = "", license_preset: str = "", attribution: str = "",
                license_rights: Optional[list] = None, genre: str = "", tags: Iterable[str] = (),
                feeds: Iterable[str] = (), stores: Iterable[str] = (), state: str = "listed") -> dict:
        """Stage a listing: the channel, the license (picked, or made from a preset), the category and the
        destinations. When the item has no license yet it is given this one (staged too); an item under another
        license is refused. Every rule is checked BEFORE anything is staged, so a refusal stages nothing. Nothing is
        pushed: that is /approve, on the person's word, after the target card."""
        if state not in STATES:
            raise MarketError(f"a listing is {' or '.join(STATES)}")
        with self.staging.stage_lock(archive, book):
            ch = self.read(archive, book, channel)
            if not ch or type_of(ch) != CHANNEL:
                raise MarketError(f"{channel} is not a market channel in this book")
            medium = ch["medium"]
            cat = category(medium, kind, genre, tags)
            dest = check_destinations(medium, kind, feeds, stores, cat)
            it = self.read(archive, book, item) if str(item).startswith("/") else None
            if not it:
                raise MarketError(f"{item or 'the item'} is not a media item in this book")
            check_item_type(medium, kind, type_of(it))
            ctx = _context(self.staging, archive, book, self.writer)
            ref, lic_new = self._plan_license(archive, book, license_ref.strip(), license_preset.strip(),
                                              seller=ctx.seller, attribution=attribution, rights=license_rights)
            have_ref = it.get("license_ref")
            if have_ref and have_ref != ref:
                raise MarketError(f"{item} is under {have_ref}; list it under that license, or change the "
                                  "item's license first")
            item_new = None if have_ref else {**it, "license_ref": ref}
            at = _now()
            t = (title or it.get("title") or it.get("label") or "").strip()[:200] or "item"
            path = self._free(archive, book, listing_path(channel, t, at))
            rec = {"ytype": LISTING_YTYPE, "ytype_label": "Market listing", "ytype_version": VERSION,
                   "name": path.rsplit("/", 1)[-1][:-5], "label": t,
                   "description": f"{MEDIUMS[medium]['kinds'][kind]['label'].lower()} {t!r} in {ch.get('title')}",
                   "uuid": str(_uuid.uuid4()), "title": t,
                   "graph": [_edge("rel:references", it, item), _edge("rel:references", ch, channel)],
                   "channel": {"path": channel, "medium": medium, "title": ch.get("title") or ""},
                   "item": {"uri": ctx.item_uri(item), "path": item, "ytype": it.get("ytype"), "label": t,
                            **({"content_hash": it["content_hash"]} if it.get("content_hash") else {})},
                   "license_ref": ref, "category": cat, "destinations": dest, "state": state,
                   "created_at": _iso(at)}
            # the whole listing, checked as the batch would hold it, before anything is staged
            overlay = {p: r for p, r in ((path_of(ref, ctx), lic_new), (item, item_new)) if r is not None}
            check_listing(path, rec, Context(lambda p: overlay.get(p) or ctx.read(p), ctx.seller, ctx.item_uri,
                                              ctx.pushed_author))
            staged: list = []
            try:
                if lic_new is not None:
                    staged.extend(self._ensure_types(archive, book, ("license",)))
                    self.staging.edit_record(archive, book, ref, lic_new)
                    staged.append(ref)
                if item_new is not None:
                    self.staging.edit_record(archive, book, item, item_new)
                staged.extend(self._ensure_types(archive, book, (LISTING,)))
                self.staging.edit_record(archive, book, path, rec)
                restore: list = []
                staged.extend(self._index(archive, book, path, targets_of(rec, lambda q: self.read(archive, book, q),
                                                                          ctx), restore))
            except Exception:
                for rp, old in reversed(restore if "restore" in locals() else []):
                    try:
                        self.staging.edit_record(archive, book, rp, old)
                    except Exception:  # noqa: BLE001 — the first error is the one the person needs
                        pass
                if item_new is not None:
                    try:
                        self.staging.edit_record(archive, book, item, it)
                    except Exception:  # noqa: BLE001 — the first error is the one the person needs
                        pass
                self._rollback(archive, book, staged)
                raise
        return {"path": path, "license_ref": ref, "item_license_set": item_new is not None,
                "type_docs_staged": [p for p in staged if p.startswith("/.ytypes/")], "listing": rec}

    def _index(self, archive: str, book: str, listing: str, targets: Iterable[str], restore: list) -> list:
        """Add `listing` to the dependents index of each target (stage lock held). Returns the NEW paths staged
        (to unstage on failure); `restore` collects (path, old record) for records that existed (to put back)."""
        new: list = []
        typed = False
        for t in sorted(targets):
            head_p = dep_head(t)
            head = self.read(archive, book, head_p)
            if not typed:
                new.extend(self._ensure_types(archive, book, (DEPENDENTS,)))
                typed = True
            if head is None:
                rec = self._dep_record(t, [listing], pages=1)
                self.staging.edit_record(archive, book, head_p, rec)
                new.append(head_p)
                continue
            pages = _page_count(head, t)
            last_p = head_p if pages == 1 else dep_page(t, pages)
            last = head if pages == 1 else (self.read(archive, book, last_p) or self._dep_record(t, [], None))
            if listing in (head.get("listings") or ()) or listing in (last.get("listings") or ()):
                continue
            if len(last.get("listings") or ()) < DEP_PAGE:
                restore.append((last_p, last)) if self.read(archive, book, last_p) is not None else new.append(last_p)
                self.staging.edit_record(archive, book, last_p, {**last, "listings": list(last.get("listings") or ())
                                                                 + [listing]})
            else:
                if pages >= MAX_DEP_PAGES:
                    raise MarketError(f"{t} already has {pages * DEP_PAGE} listings under it, the most one record can "
                                      "carry; list new items under a new license (or a new channel)")
                page_p = dep_page(t, pages + 1)
                self.staging.edit_record(archive, book, page_p, self._dep_record(t, [listing], None))
                new.append(page_p)
                restore.append((head_p, head))
                self.staging.edit_record(archive, book, head_p, {**head, "pages": pages + 1})
        return new

    @staticmethod
    def _dep_record(target: str, listings: list, pages: Optional[int]) -> dict:
        rec = {"ytype": DEPENDENTS_YTYPE, "ytype_label": "Market dependents", "ytype_version": VERSION,
               "name": dep_head(target).rsplit("/", 1)[-1][:-5], "label": f"Listings that depend on {target}"[:200],
               "description": f"the market listings that depend on {target}", "uuid": str(_uuid.uuid4()),
               "graph": [], "target": target, "listings": listings}
        if pages is not None:
            rec["pages"] = pages
        return rec

    def _free(self, archive: str, book: str, path: str) -> str:
        stem = path[:-5]
        for n in range(1, 100):
            p = path if n == 1 else f"{stem}-{n}.yobj"
            if self.read(archive, book, p) is None:
                return p
        raise MarketError(f"too many listings named like {path}; choose another title")

    def set_state(self, archive: str, book: str, path: str, state: str) -> dict:
        if state not in STATES:
            raise MarketError(f"a listing is {' or '.join(STATES)}")
        with self.staging.stage_lock(archive, book):
            rec = self.read(archive, book, path)
            if not rec or type_of(rec) != LISTING:
                raise MarketError(f"{path} is not a market listing")
            rec = {**rec, "state": state, "updated_at": _iso(_now())}
            self.staging.edit_record(archive, book, path, rec)
        return {"path": path, "state": state}


def _edge(predicate: str, rec: dict, path: str) -> dict:
    return {"predicate": predicate, "ytype": rec.get("ytype") or "/ytypes/base/",
            "ytype_label": rec.get("ytype_label") or "Record", "yobj": path,
            "yobj_label": str(rec.get("title") or rec.get("label") or path.rsplit("/", 1)[-1])[:200]}
