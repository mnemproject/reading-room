"""Feeds and stores for visitors (design §11h; docs/feeds.md): which free feeds and which paid stores an item appears
in, a browse surface over them, and a creator's per-channel publish choice.

Three parts, all built on the merged T6 listings (`market.py`) and T9 store prices (`store_prices.py`) and re-deriving
none of their rules:

1. `membership()` is PURE and deterministic. From one listing (with its channel, item and license, read by the caller
   through a `market.Context`), the channel's publish choice and the creator's store prices it answers, per
   destination, in or out and why. A destination is IN only when `market.check_listing` holds for it alone
   (ownership, non_distributable on the item or any file record, `stream_check` for a feed, `sale_check` for a
   store, the kind's allowed destinations) AND, for a store, `store_prices.price_for` finds a price in effect.
2. `VisitorService` walks the books this room can read, newest listing first, and answers one bounded page at a time.
3. `PublishChoiceService` stages the small per-channel record (`market_publish`), never pushes it.

The App Store is not here (its own per-app terms), and nothing here buys, signs or pulls from another chain.
"""
from __future__ import annotations

import base64
import heapq
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Iterator, Optional

from . import licenses as L
from . import market as M
from . import store_prices as P
from .session import JoinError

VERSION = "1.0.0"
PUBLISH = "market_publish"
PUBLISH_YTYPE = f"/ytypes/{PUBLISH}/"
PUBLISH_ROOT = "/market/publish/"
MAX_SCAN = 300                  # listings one page request may look at, whatever they turn out to be
MAX_PAGE = 60
DEFAULT_PAGE = 24
MAX_SOURCES = 40                # books one request may look into
MAX_BUYS = 6

#: market's store names → the store_prices store each sells at
def price_store(store: str) -> str:
    if store not in M.STORES:
        raise M.MarketError(f"{store!r} is not a store ({', '.join(M.STORES)})")
    return f"{store}-store"


def _destinations_of_medium() -> dict:
    out: dict = {"feed": {}, "store": {}}
    for medium, m in M.MEDIUMS.items():
        for k in m["kinds"].values():
            for f in k["feeds"]:
                out["feed"].setdefault(f, set()).add(medium)
            for s in k["stores"]:
                out["store"].setdefault(s, set()).add(medium)
    return out


#: which mediums can put anything in each feed / store (a cheap filter before any read)
MEDIUMS_OF = _destinations_of_medium()


# ------------------------------------------------------------------ the publish choice (staged, one per channel)
def publish_path(channel_path: str) -> str:
    """/market/publish/<channel-slug>.yobj: one flat record per channel, bounded by the channels (path-authority)."""
    return f"{PUBLISH_ROOT}{M.channel_slug(channel_path)}.yobj"


def check_choice(path: str, record: dict, read: Callable[[str], Optional[dict]]) -> None:
    """A publish choice names its channel (and is filed at that channel's slug), only known feeds and stores, each one
    some kind of the channel could go to."""
    if not path.startswith(PUBLISH_ROOT):
        raise M.MarketError(f"a publish choice is filed under {PUBLISH_ROOT}, not at {path}")
    ch = record.get("channel") if isinstance(record.get("channel"), dict) else {}
    cpath = str(ch.get("path") or "")
    if publish_path(cpath) != path:
        raise M.MarketError(f"the publish choice for {cpath or 'a channel'} is filed at "
                            f"{publish_path(cpath) if cpath.startswith('/') else PUBLISH_ROOT + '<channel-slug>.yobj'}")
    channel = read(cpath)
    if not isinstance(channel, dict) or M.type_of(channel) != M.CHANNEL:
        raise M.MarketError(f"{cpath} is not a market channel in this book")
    feeds, stores = record.get("feeds"), record.get("stores")
    for what, vals, known, labels in (("feed", feeds, M.FEEDS, M.FEED_LABELS), ("store", stores, M.STORES, M.STORE_LABELS)):
        if not isinstance(vals, list) or len(set(vals)) != len(vals):
            raise M.MarketError(f"a publish choice's {what}s are a list with no repeats")
        for v in vals:
            if v not in known:
                raise M.MarketError(f"{v!r} is not a {what} ({', '.join(known)})")
            ok = any(v in M.allowed_destinations(channel["medium"], k)[what + "s"] for k in channel.get("kinds") or ()
                     if k in M.kinds_of(channel["medium"]))
            if not ok:
                raise M.MarketError(f"{cpath} is a {channel['medium']} channel: nothing in it can go to the "
                                    f"{labels[v]}{' feed' if what == 'feed' else ''}")


def effective(destinations: dict, choice: Optional[dict]) -> dict:
    """The listing's own destinations narrowed by the channel's choice (none = no narrowing)."""
    d = destinations if isinstance(destinations, dict) else {}
    out = {"feeds": [f for f in M.FEEDS if f in (d.get("feeds") or ())],
           "stores": [s for s in M.STORES if s in (d.get("stores") or ())]}
    if isinstance(choice, dict):
        out["feeds"] = [f for f in out["feeds"] if f in (choice.get("feeds") or ())]
        out["stores"] = [s for s in out["stores"] if s in (choice.get("stores") or ())]
    return out


# ------------------------------------------------------------------ membership (pure)
@dataclass(frozen=True)
class Membership:
    """Where one listing appears. `feeds` and `stores` are in canonical order; `offers[store]` is what the store
    page shows (price, what a purchase adds); `refused` says, per destination ("feed:music", "store:book"), why not."""
    feeds: tuple = ()
    stores: tuple = ()
    offers: dict = field(default_factory=dict, compare=True)
    refused: dict = field(default_factory=dict, compare=True)

    def __bool__(self) -> bool:
        return bool(self.feeds or self.stores)


def store_offer(store: str, lic: dict, lic_uri: str, item: dict, item_uri: str, book: Any,
                resolve: Optional[Callable[[str], Any]], now: datetime) -> dict:
    """What a visitor sees in a store for one item, or raises M.MarketError saying why it is not for sale.

    The price is `price_for` (T9: the store's one price, capped at what the license puts on sale). The rights are
    asked of `may()`: the purchase grant is made exactly as a sale would make it, and `buys` are the rights that
    grant allows and that anyone, with no grant, does not already have."""
    sale = P.price_for(book, price_store(store), lic, now, item=item, source=item)
    if not sale:
        raise M.MarketError(f"no sale in the {M.STORE_LABELS[store]}: {sale.reason}")
    chash = str(item.get("content_hash") or "")
    source = {**item, "uri": item_uri, "license_ref": lic_uri}
    copy: dict = {"content_hash": chash} if chash else {"uri": item_uri + "#copy"}
    if "non_distributable" in item:
        copy["non_distributable"] = item["non_distributable"]

    def res(ref: str):
        return lic if ref == lic_uri else (resolve(ref) if resolve else None)
    terr = L._probe_territory(lic.get("territories"))
    try:
        grant = L.grant_from_purchase(lic, item_uri=item_uri, buyer=L._PROBE_BUYER,
                                      purchase={"provider": "probe", "reference": "feeds"}, license_uri=lic_uri,
                                      content_hash=chash, at=now, store=price_store(store), store_prices=book,
                                      item=item, source=item)

        def rights(grants: list) -> set:
            return {r for r in L.RIGHTS if L.may(L._PROBE_BUYER, r, copy, source=source, item_uri=item_uri,
                                                 resolve=res, grants=grants, territory=terr, now=now,
                                                 store_prices=book)}
        anyone, bought = rights([]), rights([grant])
    except (L.LicenseError, *L._BAD) as e:
        raise M.MarketError(f"no sale in the {M.STORE_LABELS[store]}: {e}") from None
    if "save" not in bought:
        raise M.MarketError(f"no sale in the {M.STORE_LABELS[store]}: a purchase would not let the buyer keep it")
    cur = sale.price["currency"]
    return {"store": store, "label": M.STORE_LABELS[store], "currency": cur,
            "amount_minor": sale.price["amount_minor"], "amount": P.format_amount(sale.price["amount_minor"], cur),
            "buys": [r for r in L.RIGHTS if r in bought and r not in anyone],
            "included": [r for r in L.RIGHTS if r in anyone], "duration_days": sale.duration_days,
            "effective_from": sale.effective_from, "store_price": sale.uri}


def _refusal(e: Exception) -> str:
    return str(e) if isinstance(e, JoinError) else f"could not be checked ({type(e).__name__})"


def membership(path: str, listing: Any, ctx: "M.Context", *, choice: Optional[dict] = None, book: Any = None,
               resolve: Optional[Callable[[str], Any]] = None, now: Any = None) -> Membership:
    """Where `listing` (at `path`, in a book read through `ctx`) appears. Pure: the caller's reads (ctx.read, resolve,
    book) are the only inputs, so the same book gives the same answer. Fails closed: anything that cannot be checked
    is out, with the reason.

    ctx.seller must be the VERIFIED author of the listing (the room passes `history.last_writer`); the book's
    `LicensorBook` supplies the store prices (read from the licensor's own book, by their verified writer)."""
    t = L._parse(now) if now is not None else L._now()
    if not isinstance(listing, dict) or not isinstance(listing.get("destinations"), dict):
        return Membership(refused={"listing": "not a market listing"})
    if listing.get("state") != "listed":
        return Membership(refused={"listing": "unlisted"})
    refused: dict = {}
    want = effective(listing["destinations"], choice)
    for what in ("feeds", "stores"):
        for d in listing["destinations"].get(what) or ():
            if d not in want[what]:
                refused[f"{what[:-1]}:{d}"] = "the channel's publish choice leaves it out"
    feeds, stores, offers = [], [], {}
    for what, names in (("feed", want["feeds"]), ("store", want["stores"])):
        for name in names:
            key = f"{what}:{name}"
            one = {"feeds": [name], "stores": []} if what == "feed" else {"feeds": [], "stores": [name]}
            try:
                M.check_listing(path, {**listing, "destinations": one}, ctx)
                if what == "store":
                    lpath = M.path_of(listing["license_ref"], ctx)
                    lic = ctx.read(lpath)
                    offers[name] = store_offer(name, lic, ctx.item_uri(lpath), ctx.read(listing["item"]["path"]),
                                               listing["item"]["uri"], book, resolve, t)
            except (JoinError, KeyError, TypeError, ValueError, AttributeError, L.LicenseError) as e:
                refused[key] = _refusal(e)
                continue
            (feeds if what == "feed" else stores).append(name)
    return Membership(tuple(feeds), tuple(stores), offers, refused)


# ------------------------------------------------------------------ the browse surface
def _enc(t: tuple) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(t)).encode()).decode().rstrip("=")


def _dec(cursor: str) -> tuple:
    try:
        t = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if (isinstance(t, list) and len(t) == 4 and all(isinstance(x, str) for x in t)
                and re.fullmatch(r"\d{4}/\d{2}/\d{2}/[^/]+", t[0])):
            return tuple(t)
    except (ValueError, TypeError):
        pass
    raise M.MarketError("that is not a page cursor from this list")


class VisitorService:
    """The pages `/feeds/<feed>` and `/stores/<store>`: the listings of the books this room can read, newest first, one
    bounded page at a time. GET only. Everything is read AS PUSHED and checked again on every read (docs/market.md,
    "Serving must check again"): a listing that no longer holds is not shown.

    Cost of a page: the channels folder of each source book (≤200 entries), one record read per channel, the day
    folders of the channels that can hold the thing, and at most MAX_SCAN listings (each read once, with its item,
    license and writers). Nothing walks a book."""

    def __init__(self, books, market: "M.MarketService", shares, staging=None):
        self.books, self.market, self.shares = books, market, shares
        self.staging = staging or market.staging

    # -------------------------------------------------------------- what is readable
    def sources(self, archive: Optional[str] = None, book: Optional[str] = None) -> list:
        out: list = []
        for a in self.books.archives():
            if archive and a["name"] != archive:
                continue
            if not a.get("identity"):
                continue
            try:
                rows = self.books.books(a["name"])
            except JoinError:
                continue
            for b in rows:
                if b.get("has_key") and (not book or b["uuid"] == book):
                    out.append((a["name"], b["uuid"]))
        return out[:MAX_SOURCES]

    # -------------------------------------------------------------- the walk
    def _subs(self, archive: str, book: str, folder: str) -> list:
        names = sorted((str(e.get("path") or "").rstrip("/").rsplit("/", 1)[-1]
                        for e in self.market._folder(archive, book, folder) if e.get("is_folder")), reverse=True)
        return [n for n in names if n]

    def _days(self, archive: str, book: str, cslug: str, before: Optional[str]) -> Iterator[tuple]:
        """(rel, archive, book, cslug) of a channel's listings, newest first, from the day of `before` back. Folders are
        listed lazily: a page that stops early never lists the older ones."""
        root = f"{M.LISTINGS_ROOT}{cslug}/"
        b = before.split("/")[:3] if before else None
        for y in self._subs(archive, book, root):
            if b and y > b[0]:
                continue
            for m in self._subs(archive, book, f"{root}{y}/"):
                if b and (y, m) > (b[0], b[1]):
                    continue
                for d in self._subs(archive, book, f"{root}{y}/{m}/"):
                    if b and (y, m, d) > tuple(b):
                        continue
                    folder = f"{root}{y}/{m}/{d}/"
                    leaves = sorted((str(e.get("path") or "").rsplit("/", 1)[-1]
                                     for e in self.market._folder(archive, book, folder)
                                     if not e.get("is_folder") and str(e.get("path", "")).endswith(".yobj")),
                                    reverse=True)
                    for leaf in leaves:
                        yield (f"{y}/{m}/{d}/{leaf}", archive, book, cslug)

    def _channels(self, archive: str, book: str, cache: dict) -> dict:
        """{slug: channel record} of the book's pushed channels."""
        key = ("channels", archive, book)
        if key not in cache:
            out = {}
            try:
                paths = self.market._records(archive, book, M.CHANNELS_ROOT, 0, M.MAX_CHANNELS + 1)
            except JoinError:
                paths = []
            for p in paths[:M.MAX_CHANNELS]:
                try:
                    rec = self.shares.pushed(archive, book, p)
                    if isinstance(rec, dict) and M.type_of(rec) == M.CHANNEL:
                        out[M.channel_slug(p)] = (p, rec)
                except JoinError:
                    continue
            cache[key] = out
        return cache[key]

    # -------------------------------------------------------------- one listing
    def _ctx(self, archive: str, book: str, cache: dict, seller: str) -> "M.Context":
        """A market.Context over the book AS PUSHED, with the listing's VERIFIED author as the seller."""
        base = cache.get(("ctx", archive, book))
        if base is None:
            reads: dict = {}

            def read(p: str):
                if p not in reads:
                    reads[p] = self.shares.pushed(archive, book, p)
                return reads[p]
            base = cache[("ctx", archive, book)] = M._context(self.staging, archive, book, self.shares.writer, read=read)
        return M.Context(base.read, seller, base.item_uri, base.pushed_author)

    def _choice(self, archive: str, book: str, cpath: str, seller: str, cache: dict) -> Optional[dict]:
        """The channel's publish choice, when its verified writer is the seller (anyone else's is ignored)."""
        key = ("choice", archive, book, cpath)
        if key not in cache:
            got = None
            try:
                p = publish_path(cpath)
                rec = self.shares.pushed(archive, book, p)
                if (isinstance(rec, dict) and M.type_of(rec) == PUBLISH and isinstance(rec.get("channel"), dict)
                        and rec["channel"].get("path") == cpath and self.shares.writer(archive, book, p) == seller):
                    got = rec
            except JoinError:
                got = None
            cache[key] = got
        return cache[key]

    def judge(self, archive: str, book: str, cslug: str, rel: str, cache: dict) -> Optional[tuple]:
        """(listing path, listing record, Membership) for one listing, or None when it is not a listing at all."""
        path = f"{M.LISTINGS_ROOT}{cslug}/{rel}"
        try:
            rec = self.shares.pushed(archive, book, path)
        except JoinError:
            return None
        if not isinstance(rec, dict) or M.type_of(rec) != M.LISTING:
            return None
        seller = self.shares.writer(archive, book, path)
        if not seller:
            return path, rec, Membership(refused={"listing": "its author cannot be verified"})
        cpath = (rec.get("channel") or {}).get("path") if isinstance(rec.get("channel"), dict) else ""
        ctx = self._ctx(archive, book, cache, seller)
        choice = self._choice(archive, book, cpath, seller, cache) if isinstance(cpath, str) and cpath else None
        if ("book", archive, book) not in cache:
            cache[("book", archive, book)] = (self.shares.store_prices_book(archive, book),
                                              self.shares.resolver(archive, book))
        sp, resolve = cache[("book", archive, book)]
        return path, rec, membership(path, rec, ctx, choice=choice, book=sp, resolve=resolve)

    # -------------------------------------------------------------- a page
    def page(self, kind: str, name: str, *, archive: Optional[str] = None, book: Optional[str] = None,
             cursor: str = "", limit: int = DEFAULT_PAGE, genre: str = "", tag: str = "") -> dict:
        """One page of a feed (`kind` "feed") or a store (`kind` "store"): {items, next_cursor, scanned, ...}.
        Newest first; `cursor` is opaque; at most MAX_SCAN listings are looked at, and when that runs out first the
        page is short and still has a `next_cursor`."""
        known = M.FEEDS if kind == "feed" else M.STORES
        if name not in known:
            raise M.MarketError(f"{name!r} is not a {kind} ({', '.join(known)})")
        limit = max(1, min(int(limit or DEFAULT_PAGE), MAX_PAGE))
        after = _dec(cursor) if cursor else None
        cache: dict = {}
        gens: list = []
        titles: dict = {}
        for a, b in self.sources(archive, book):
            for cslug, (cpath, ch) in self._channels(a, b, cache).items():
                if ch.get("medium") in MEDIUMS_OF[kind].get(name, ()):
                    titles[(a, b, cslug)] = ch.get("title") or cslug
                    gens.append(self._days(a, b, cslug, after[0] if after else None))
        merged = heapq.merge(*gens, reverse=True)
        items: list = []
        scanned, last = 0, None
        for t in merged:
            if after and t >= after:
                continue
            scanned += 1
            last = t
            rel, a, b, cslug = t
            got = self.judge(a, b, cslug, rel, cache)
            if got is not None:
                path, rec, mem = got
                cat = rec.get("category") if isinstance(rec.get("category"), dict) else {}
                if name in (mem.feeds if kind == "feed" else mem.stores) \
                        and (not genre or cat.get("genre") == genre) and (not tag or tag in (cat.get("tags") or ())):
                    items.append(self._row(kind, name, a, b, path, rec, mem, titles.get((a, b, cslug), cslug)))
            if len(items) >= limit or scanned >= MAX_SCAN:
                break
        more = last is not None and next(merged, None) is not None and (len(items) >= limit or scanned >= MAX_SCAN)
        return {"kind": kind, "name": name, "label": (M.FEED_LABELS if kind == "feed" else M.STORE_LABELS)[name],
                "items": items, "next_cursor": _enc(last) if more else "", "scanned": scanned,
                "complete": not more}

    @staticmethod
    def _row(kind: str, name: str, archive: str, book: str, path: str, rec: dict, mem: Membership, channel: str) -> dict:
        from urllib.parse import quote
        it = rec.get("item") if isinstance(rec.get("item"), dict) else {}
        ipath = str(it.get("path") or "")
        folder = ipath.rsplit("/", 1)[0] + "/" if "/" in ipath else "/"
        row = {"title": rec.get("title"), "listing": path, "archive": archive, "book": book, "channel": channel,
               "category": rec.get("category") or {}, "created_at": rec.get("created_at"),
               "item": ipath, "item_ytype": it.get("ytype"),
               # the existing viewer renders the item by its type (the browse page, `open=1`)
               "view": f"/browse/{quote(archive)}/{quote(book)}?folder={quote(folder)}&select={quote(ipath)}&open=1",
               "also_in": {"feeds": list(mem.feeds), "stores": list(mem.stores)}}
        if kind == "store":
            row["offer"] = mem.offers.get(name)
        return row


# ------------------------------------------------------------------ the creator's choice (stage only)
class PublishChoiceService:
    """Stage a channel's publish choice in the creator's own book. Pushing is /approve, on the person's word."""

    def __init__(self, staging, browse=None, market: Optional["M.MarketService"] = None):
        self.staging, self.browse, self.market = staging, browse, market
        hooks = getattr(staging, "write_checks", None)
        if isinstance(hooks, list):
            hooks.append(self._write_check)

    def _write_check(self, archive: str, book: str, path: str, record) -> None:
        if not isinstance(record, dict) or M.type_of(record) != PUBLISH:
            return
        from .media_lists import read_next
        if record.get("ytype") != PUBLISH_YTYPE:
            raise M.MarketError(f"a {PUBLISH} is spelled {PUBLISH_YTYPE}, not {record.get('ytype')!r}")
        check_choice(path, record, lambda p: read_next(self.staging, archive, book, p))

    def read(self, archive: str, book: str, path: str) -> Optional[dict]:
        from .media_lists import read_next
        return read_next(self.staging, archive, book, path)

    def choices(self, archive: str, book: str) -> dict:
        """Each channel with the choice staged or pushed for it (none = publishes wherever its listings say)."""
        out = []
        for cp in self.market._records(archive, book, M.CHANNELS_ROOT, 0, M.MAX_CHANNELS + 1)[:M.MAX_CHANNELS]:
            ch = self.read(archive, book, cp)
            if not ch or M.type_of(ch) != M.CHANNEL:
                continue
            ch_choice = self.read(archive, book, publish_path(cp))
            out.append({"channel": cp, "title": ch.get("title"), "medium": ch.get("medium"),
                        "path": publish_path(cp),
                        "feeds": (ch_choice or {}).get("feeds") if ch_choice else None,
                        "stores": (ch_choice or {}).get("stores") if ch_choice else None,
                        "set": ch_choice is not None})
        return {"channels": out}

    def set(self, archive: str, book: str, channel: str, feeds: Iterable[str], stores: Iterable[str]) -> dict:
        from .bookmark import type_doc
        from .card import ensure_local_type
        import uuid as _uuid
        feeds, stores = list(feeds or ()), list(stores or ())
        bad = [f"{v!r} is not a {w} ({', '.join(k)})" for w, vals, k in (("feed", feeds, M.FEEDS),
                                                                      ("store", stores, M.STORES))
               for v in vals if v not in k]
        if bad:
            raise M.MarketError("; ".join(bad))
        feeds, stores = [f for f in M.FEEDS if f in feeds], [s for s in M.STORES if s in stores]
        path = publish_path(channel)
        with self.staging.stage_lock(archive, book):
            ch = self.read(archive, book, channel)
            if not ch or M.type_of(ch) != M.CHANNEL:
                raise M.MarketError(f"{channel} is not a market channel in this book")
            prior = self.read(archive, book, path)
            now = M._iso(M._now())
            rec = {"ytype": PUBLISH_YTYPE, "ytype_label": "Market publish choice", "ytype_version": VERSION,
                   "name": path.rsplit("/", 1)[-1][:-5], "label": f"Publish choice: {ch.get('title')}"[:200],
                   "description": f"which feeds and stores {ch.get('title')!r} publishes to",
                   "uuid": (prior or {}).get("uuid") or str(_uuid.uuid4()),
                   "graph": [M._edge("rel:references", ch, channel)], "channel": {"path": channel},
                   "feeds": feeds, "stores": stores, "created_at": (prior or {}).get("created_at") or now,
                   **({"updated_at": now} if prior else {})}
            check_choice(path, rec, lambda p: self.read(archive, book, p))
            typed = ensure_local_type(self.staging, archive, book, PUBLISH, type_doc(PUBLISH))
            try:
                self.staging.edit_record(archive, book, path, rec)
            except Exception:
                if typed:
                    self.staging.unstage(archive, book, typed)
                raise
        return {"path": path, "type_docs_staged": [typed] if typed else [], "choice": rec,
                "review": f"/review/{archive}/{book}"}
