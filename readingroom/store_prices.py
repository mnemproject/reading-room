"""Pricing: one price per store (docs/licenses.md, "Store prices"; design §11h).

A creator sets ONE price for everything they sell in a store, and a sale in that store uses it instead of the
price in the item license's `price_terms`. One book-local yType carries it (`types/store_price.ytype`), and one
pure function answers the only question a sale asks:

    price_for(licensor_book, store, item_license, at) -> Sale     # truthy when it may be sold; .reason says why

The stores are the five media stores. The App Store keeps its own per-app terms (apps are not media items) and
the free feeds have no price: both are refused.

WHERE A PRICE COMES FROM (docs/licenses.md, hard requirement 3). Store prices are read only from the licensor's
own book, as pushed, and each counts only when the verified signer of the write that carries it is the license's
licensor. `price_for` takes a `LicensorBook`, a reader the caller builds over that book that yields each record
WITH its verified writer (`ShareLinkService.store_prices_book` is the room's). A loose list of records, which a buyer
could have written with `creator` set to anyone, is refused.

What a sale may grant is capped twice:
- by the license: the store price's rights INTERSECTED with the rights the item's license put on sale
  (`price_terms.rights`). A license with no `price_terms` puts nothing on sale and is refused, as is one that is
  expired, malformed, has no licensor, or an item marked `non_distributable`.
- by the store price itself, after the sale: the grant names the store_price record it was sold under (`sold_in`:
  its URI and version), and `licenses.may()` caps the grant at that record's rights too. A grant edited to claim
  more gets no more; a grant whose record cannot be read gets nothing beyond the license.

Money is integers: `amount_minor` in the currency's minor units, never a float. `parse_amount("1.99", "USD") == 199`
reads ASCII digits only, by the currency's exponent from a fixed ISO 4217 table, and refuses unknown codes.

VERSIONS. Each price is its own record, one per change, at
    /licenses/store-prices/<store>/YYYY-MM-DD-HHMM-<6hex>.yobj     (flat per store: a few changes a year)
so a price set for later never hides the one in effect now: a reader of the book as pushed lists the store's
folder and finds both. `effective_from` is now or later, never in the past. A purchase records the price it was
made under on its grant (`price`, `sold_in`), so past purchases keep what was paid.
"""
from __future__ import annotations

import hashlib
import re
import uuid as _uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from . import licenses as L

STORE_PRICE_YTYPE = "/ytypes/store_price/"

#: the media stores a price can be set for, with their labels and what each sells (§11h)
STORES: dict[str, str] = {
    "music-store": "Music store",
    "book-store": "Book store",
    "video-store": "Video store",
    "digital-image-store": "Digital image store",
    "photography-store": "Photography store",
}
#: the App Store keeps its own per-app terms (mnem-cloud/services/store): never priced here
APP_STORE = "app-store"
#: the free feeds: no price, ever
FEEDS = ("podcasts-feed", "videos-feed", "music-feed", "shorts-feed", "images-feed", "gallery-feed", "html-feed")

#: ISO 4217 active currencies and their minor-unit exponents. A fixed table: a code not in it is refused.
_TWO = ("AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BGN BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF CNY "
        "COP CRC CUP CVE CZK DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GTQ GYD HKD HNL HTG HUF IDR "
        "ILS INR IRR JMD KES KGS KHR KPW KYD KZT LAK LBP LKR LRD LSL MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK "
        "MXN MYR MZN NAD NGN NIO NOK NPR NZD PAB PEN PGK PHP PKR PLN QAR RON RSD RUB SAR SBD SCR SDG SEK SGD SHP "
        "SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TOP TRY TTD TWD TZS UAH USD UYU UZS VES WST XCD XCG YER ZAR "
        "ZMW ZWG").split()
CURRENCIES: dict[str, int] = {**{c: 2 for c in _TWO},
                              **{c: 0 for c in "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX VND VUV XAF XOF XPF".split()},
                              **{c: 3 for c in "BHD IQD JOD KWD LYD OMR TND".split()}}
#: a sanity ceiling on one price (10 billion major units of a 2-decimal currency): a typo never becomes a sale
MAX_MINOR = 10 ** 12


class StorePriceError(L.LicenseError):
    """A store price that cannot be made as asked. The message names what is wrong."""


# ------------------------------------------------------------------ money
def exponent(currency: str) -> int:
    cur = str(currency or "").upper()
    if cur not in CURRENCIES:
        raise StorePriceError(f"{currency!r} is not a currency this room prices in (ISO 4217)")
    return CURRENCIES[cur]


def parse_amount(text: Any, currency: str) -> int:
    """'1.99' USD → 199; '500' JPY → 500; '1.5' USD → 150. Parsed as ASCII text, never through a float; more decimals
    than the currency has, a sign, a non-ASCII digit, or anything but digits and one point is refused."""
    if not isinstance(text, str):
        raise StorePriceError("an amount is parsed from the text a person typed, never from a number or a float")
    exp = exponent(currency)
    s = str(text).strip()
    m = re.fullmatch(r"([0-9]{1,13})(?:\.([0-9]+))?", s)
    if not m:
        raise StorePriceError(f"{s!r} is not an amount (ASCII digits, and at most one point)")
    whole, frac = m.group(1), m.group(2) or ""
    if len(frac) > exp:
        raise StorePriceError(f"{currency.upper()} has {exp} decimal place(s); {s!r} has {len(frac)}")
    return int(whole) * 10 ** exp + int((frac + "0" * exp)[:exp] or 0)


def format_amount(amount_minor: int, currency: str) -> str:
    """199 USD → '1.99'; 500 JPY → '500'. Integer arithmetic only."""
    exp = exponent(currency)
    if exp == 0:
        return str(amount_minor)
    return f"{amount_minor // 10 ** exp}.{amount_minor % 10 ** exp:0{exp}d}"


def _price(p: Any) -> dict:
    """{amount_minor, currency} with amount_minor a whole number of minor units ≥ 1 (a store is paid)."""
    if not isinstance(p, dict):
        raise StorePriceError("a price is {amount_minor, currency}")
    amt, cur = p.get("amount_minor"), p.get("currency")
    if isinstance(amt, bool) or not isinstance(amt, int) or not 1 <= amt <= MAX_MINOR:
        raise StorePriceError("a store price's amount_minor is a whole number of minor units, at least 1 "
                              "(free items go to a feed)")
    if not isinstance(cur, str) or cur not in CURRENCIES:
        raise StorePriceError(f"{cur!r} is not a currency this room prices in (ISO 4217, upper case)")
    return {"amount_minor": amt, "currency": cur}


# ------------------------------------------------------------------ the store
def check_store(store: Any) -> str:
    """The store id, or StorePriceError naming why it has no store price (App Store, a feed, unknown)."""
    s = str(store or "")
    if s == APP_STORE:
        raise StorePriceError("the App Store keeps its own per-app terms; it has no store price")
    if s in FEEDS:
        raise StorePriceError(f"{s} is a free feed: it has no price")
    if s not in STORES:
        raise StorePriceError(f"{s!r} is not a store ({', '.join(STORES)})")
    return s


def store_price_folder(store: str) -> str:
    return f"/licenses/store-prices/{check_store(store)}/"


def store_price_path(store: str, effective_from: Any, version: str) -> str:
    """One record per price change: the leaf is when it starts (so the folder reads in order) and 6 hex of the
    record's uuid (two changes in one minute never clash)."""
    t = L._parse(effective_from)
    if t is None:
        raise StorePriceError("a store price path needs its effective_from")
    tag = hashlib.sha256(str(version).encode()).hexdigest()[:6]
    return f"{store_price_folder(store)}{t.astimezone(timezone.utc):%Y-%m-%d-%H%M}-{tag}.yobj"


# ------------------------------------------------------------------ the record
def store_price_record(store: str, *, creator: Any, price: dict, rights: Iterable[str],
                       effective_from: Any = None, license: Optional[dict] = None, notes: str = "") -> dict:
    """A store_price record. With `license` (a license the creator sells under), its rights must be ones that
    license puts on sale: a store price never offers more than the license allows."""
    s = check_store(store)
    who = L._party(creator, "the creator")
    pr = _price(price)
    rs = L._rights(rights, "store price")
    if not rs:
        raise StorePriceError("a store price needs the rights a sale grants")
    if license is not None:
        on_sale = set((license.get("price_terms") or {}).get("rights") or ())
        over = [r for r in rs if r not in on_sale]
        if over:
            raise StorePriceError(f"the license does not put {', '.join(over)} on sale; a store price cannot "
                                  "grant more than the license allows")
    when = L._parse(effective_from) or L._now()
    doc = L.type_doc("store_price")
    rec = {"ytype": STORE_PRICE_YTYPE, "ytype_label": doc["label"], "ytype_version": doc["$version"],
           "ytype_uri": f"https://yettagam.net/ytypes/store_price/{doc['$version']}/store_price.ytype",
           "uuid": str(_uuid.uuid4()), "name": s, "label": f"{STORES[s]} price",
           "description": f"{STORES[s]}: {format_amount(pr['amount_minor'], pr['currency'])} {pr['currency']} "
                          f"for {', '.join(rs)}, from {L._iso(when)}.",
           "store": s, "creator": who, "price": pr, "rights": rs, "effective_from": L._iso(when)}
    if notes:
        rec["notes"] = notes
    return L.validate(rec)


# ------------------------------------------------------------------ the resolver
def _entry(entry: Any) -> Optional[tuple]:
    """(uri, record, writer, commit) from a reader's entry of 3 or 4; None when it is neither."""
    if isinstance(entry, tuple) and len(entry) == 4:
        return entry
    if isinstance(entry, tuple) and len(entry) == 3:
        return (*entry, "")
    return None


@dataclass(frozen=True)
class LicensorBook:
    """The licensor's own book, as a reader of its store prices: `read(store)` yields `(uri, record, writer,
    commit)` for each record in that store's folder AS PUSHED, where `writer` is the VERIFIED signer of the newest
    commit that wrote it and `commit` that commit's kuri (the caller verifies; "" when unknown). Only a record
    whose writer and `creator` are both the
    license's licensor counts. A buyer's or holder's records never come through here (hard requirement 3).

    `version(uri, uuid, commit)` returns `(record, writer)` for the store price with that uuid AS COMMIT `commit`
    WROTE IT, where the commit is in this book's history and verifiably signed (the room: HistoryService.version_at,
    over its ancestry index), or None. A grant is checked against that, so
    a later edit or delete of the record never takes a past purchase away."""
    read: Callable[[str], Iterable[tuple]]
    version: Optional[Callable[[str, str, str], Optional[tuple]]] = None


@dataclass(frozen=True)
class Sale:
    """The answer to price_for(): truthy when the item may be sold in the store. `price` is {amount_minor,
    currency}; `rights` what the sale grants (already capped by the license); `capped` the rights the store price
    asked for that the license does not put on sale; `record` the store_price in effect."""
    allowed: bool
    store: str
    reason: str
    price: Optional[dict] = None
    rights: tuple = ()
    capped: tuple = ()
    duration_days: Optional[int] = None
    effective_from: str = ""
    uri: str = ""
    version: str = ""
    commit: str = ""
    record: Optional[dict] = field(default=None, compare=False)

    def __bool__(self) -> bool:
        return self.allowed


def _no(store: Any, reason: str) -> Sale:
    return Sale(False, str(store or ""), reason)


def in_effect(licensor_book: Any, store: str, licensor: str, t: datetime) -> tuple:
    """((effective_from, price, rights, record, uri, commit), "") for the licensor's store price in effect at `t`
    (the
    latest effective_from not after it), else (None, why). Only records whose verified writer and `creator` are
    the licensor count. A malformed one of theirs, two different prices from the same moment, or a reader that
    fails or is not a LicensorBook refuses rather than fall back. Used for a sale (price_for) and to check a
    grant's version (licenses.may), so the two can never disagree about which price was in effect."""
    if not isinstance(licensor_book, LicensorBook):
        return None, "store prices are read from the licensor's own book (a LicensorBook), never from loose records"
    if store not in STORES or not licensor:
        return None, "no store or no licensor to read a store price for"
    try:
        entries = list(licensor_book.read(store) or ())
    except Exception as e:  # noqa: BLE001 — an unreadable book is no price, never a guess
        return None, f"the licensor's store prices could not be read ({type(e).__name__}): not for sale"
    mine = []
    for raw in entries:
        entry = _entry(raw)
        if entry is None:
            return None, "the licensor's book reader gave something that is not (uri, record, writer, commit)"
        uri, rec, writer, commit = entry
        if not isinstance(rec, dict) or rec.get("ytype") != STORE_PRICE_YTYPE or rec.get("store") != store:
            continue                       # not a store price, or another store's
        if writer != licensor or L._address(rec.get("creator")) != licensor:
            continue                       # not written by the licensor: it never sets their price
        try:
            price = _price(rec.get("price"))
            rights = L._rights_list(rec.get("rights"))
            start = L._parse(rec.get("effective_from"))
        except L._BAD as e:
            return None, f"a store price for {store} is malformed ({e}); nothing is sold until it is fixed"
        version = rec.get("uuid")
        if start is None or not rights or not isinstance(version, str) or not version \
                or not isinstance(uri, str) or not uri.startswith("metarium://"):
            return None, (f"a store price for {store} lacks effective_from, rights, a uuid or a metarium:// URI; "
                          "nothing is sold until it is fixed")
        if start <= t:
            mine.append((start, price, rights, rec, uri, commit if isinstance(commit, str) else ""))
    if not mine:
        return None, f"the creator has no {STORES[store]} price in effect"
    latest = max(m[0] for m in mine)
    current = [m for m in mine if m[0] == latest]
    if len({(m[1]["amount_minor"], m[1]["currency"], m[2]) for m in current}) > 1:
        return None, f"two different {STORES[store]} prices start at the same time; nothing is sold until one goes"
    return current[0], ""


def grant_rights(licensor_book: Any, sold_in: Any, licensor: str, granted_at: datetime) -> Optional[frozenset]:
    """The rights of the store price a grant was sold under, or None (the grant adds nothing).

    The version the grant names (`sold_in`: store_price URI, uuid and the commit that wrote it) is read from that
    commit in the licensor's book history, as written (the commit must be in the book's ancestry and verifiably
    signed; no walk from the head), and must be valid, by the licensor, for the grant's store, with the
    effective_from the grant names, not
    after `granted_at`. It must also be the one IN EFFECT at `granted_at`: no other licensor version of that store
    in the book starts after it and not after `granted_at` (a grant repointed at an older, broader version fails).
    Only versions starting no later than `granted_at` are weighed: a later record, malformed or in a currency this
    room does not know, cannot touch a past purchase. A malformed one that was itself in effect at `granted_at`
    refuses, because then the named version was not the one in effect."""
    if not isinstance(licensor_book, LicensorBook) or licensor_book.version is None or not licensor:
        return None
    if not isinstance(sold_in, dict):
        return None
    store, ref, version = sold_in.get("store"), sold_in.get("store_price"), sold_in.get("store_price_version")
    commit = sold_in.get("store_price_commit")
    if store not in STORES or not isinstance(ref, str) or not ref.startswith("metarium://") \
            or not isinstance(version, str) or not version or not isinstance(commit, str) or not commit:
        return None
    try:
        got = licensor_book.version(ref, version, commit)
    except Exception:  # noqa: BLE001 — a history that cannot be read is no version: the grant adds nothing
        return None
    if not isinstance(got, tuple) or len(got) != 2:
        return None
    rec, writer = got
    try:
        if not isinstance(rec, dict) or rec.get("ytype") != STORE_PRICE_YTYPE or rec.get("uuid") != version:
            return None
        if rec.get("store") != store or writer != licensor or L._address(rec.get("creator")) != licensor:
            return None
        _price(rec.get("price"))
        rights = L._rights_list(rec.get("rights"))
        start = L._parse(rec.get("effective_from"))
        if not rights or start is None or start != L._parse(sold_in.get("effective_from")) or start > granted_at:
            return None
    except L._BAD:
        return None

    # was it the one in effect at granted_at? Weigh only the licensor's versions that start by then
    try:
        entries = list(licensor_book.read(store) or ())
    except Exception:  # noqa: BLE001 — unknown is not "nothing newer": refuse
        return None
    for raw in entries:
        entry = _entry(raw)
        if entry is None:
            continue
        _uri, other, other_writer, _commit = entry
        if not isinstance(other, dict) or other.get("ytype") != STORE_PRICE_YTYPE or other.get("store") != store:
            continue
        if other_writer != licensor or L._address(other.get("creator")) != licensor or other.get("uuid") == version:
            continue
        try:
            o_start = L._parse(other.get("effective_from"))
        except L.LicenseError:
            continue                     # no readable start: it was never in effect, so it sold nothing
        if o_start is None or o_start > granted_at or o_start < start:
            continue                     # later than the purchase, or superseded by the named one
        if o_start > start:
            return None                  # a newer version was in effect at granted_at (valid or not)
        try:                             # the same moment: only an identical price leaves the grant standing
            if (_price(other.get("price")) != _price(rec.get("price"))
                    or L._rights_list(other.get("rights")) != rights):
                return None
        except L._BAD:
            return None
    return rights


def price_for(licensor_book: LicensorBook, store: str, item_license: dict, at: Any = None, *,
              item: Optional[dict] = None, source: Optional[dict] = None) -> Sale:
    """The price and rights of one sale of an item in `store`, at time `at`.

    licensor_book   a LicensorBook over the licensor's own book (never loose records: a buyer can write a record
                    naming anyone as its creator). Every version in the store's folder is read; the one in effect
                    at `at` (latest effective_from not after it) is used.
    store           one of STORES; the App Store and the free feeds are refused.
    item_license    the item's license as read from the licensor's book (its original's license_ref).
    item, source    the record in hand and the original: `non_distributable` on either refuses the sale.

    The store price overrides the license's price; the rights are the store price's capped at what the license
    put on sale. Never raises: anything malformed is refused (fail closed)."""
    try:
        s = check_store(store)
    except L.LicenseError as e:
        return _no(store, str(e))
    if not isinstance(licensor_book, LicensorBook):
        return _no(s, "store prices are read from the licensor's own book (a LicensorBook), never from loose "
                      "records")
    try:
        t = L._parse(at) or L._now()
    except L.LicenseError:
        return _no(s, f"at={at!r} is not an RFC 3339 time")
    for rec in (item, source):
        if isinstance(rec, dict) and L._flag(rec.get("non_distributable")):
            return _no(s, "the item is marked non_distributable: it is never sold")

    # the license: readable, in date, with a licensor, putting rights on sale
    lic = item_license
    try:
        if not isinstance(lic, dict) or lic.get("ytype") not in (None, L.LICENSE_YTYPE):
            return _no(s, "no readable license: the item is not for sale")
        L._rights_list(lic.get("rights"))
        licensor = L._address(lic.get("licensor"))
        if not licensor:
            return _no(s, "the license names no licensor, so nobody can sell under it")
        expires = L._parse(lic.get("expires_at"))
        if expires is not None and t >= expires:
            return _no(s, "the license expired: the item is not for sale")
        pt = lic.get("price_terms")
        if not pt:
            return _no(s, "the license puts no rights on sale (it has no price_terms)")
        if not isinstance(pt, dict):
            return _no(s, "the license's price_terms are malformed")
        on_sale = L._rights_list(pt.get("rights"))
        if not on_sale:
            return _no(s, "the license puts no rights on sale")
        duration = pt.get("duration_days")
        if duration is not None and (isinstance(duration, bool) or not isinstance(duration, int) or duration < 1):
            return _no(s, "the license's duration_days is malformed")
    except L._BAD:
        return _no(s, "the license is malformed: the item is not for sale")

    # the store prices: the licensor's own, from their book, for this store, in effect at `at`
    found, why = in_effect(licensor_book, s, licensor, t)
    if found is None:
        return _no(s, why)
    start, price, rights, rec, uri, commit = found

    granted = tuple(r for r in L.RIGHTS if r in rights and r in on_sale)
    capped = tuple(r for r in L.RIGHTS if r in rights and r not in on_sale)
    if not granted:
        return Sale(False, s, "the store price grants nothing the license puts on sale", capped=capped,
                    record=rec)
    amount = format_amount(price["amount_minor"], price["currency"])
    return Sale(True, s, f"{STORES[s]}: {amount} {price['currency']} for {', '.join(granted)}", price=dict(price),
                rights=granted, capped=capped, duration_days=duration, effective_from=L._iso(start), uri=uri,
                version=rec["uuid"], commit=commit, record=rec)


# ------------------------------------------------------------------ staging (the room's "Your store prices")
class StorePriceService:
    """Read and STAGE a creator's store prices in a book. Pushing is /approve, on the person's word, after the
    target card; nothing here signs."""

    def __init__(self, books, staging, browse=None):
        self.books = books
        self.staging = staging
        self.browse = browse

    def _creator(self, archive: str) -> dict:
        from .session import JoinError
        join = self.books.join
        address = (join.state(archive) or {}).get("address")
        if not address:
            raise JoinError("no active identity with an address on this archive; join it first")
        ident = join.active_identity(archive)
        out = {"address": str(address)}
        if ident:
            out["identity"] = str(ident)
        return out

    def versions(self, archive: str, book: str, store: str) -> list:
        """[(path, record)] of every store_price version in the store's folder as the next push lands it: the
        book's own (pushed) plus anything staged."""
        from .media_lists import read_next
        folder = store_price_folder(store)
        paths = set()
        if self.browse is not None:
            cursor = None
            while True:
                page = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=500)
                for e in page.get("entries") or []:
                    p = e.get("path") or ""
                    if not e.get("is_folder") and p.endswith(".yobj"):
                        paths.add(p)
                cursor = page.get("next_cursor")
                if not cursor:
                    break
        kl, _ = self.staging._kl(archive, book)
        for a in kl.pending_log.actions:
            if a.path.startswith(folder) and a.path.endswith(".yobj"):
                paths.add(a.path)
        out = []
        for p in sorted(paths):
            rec = read_next(self.staging, archive, book, p)
            if isinstance(rec, dict) and rec.get("ytype") == STORE_PRICE_YTYPE:
                out.append((p, rec))
        return out

    @staticmethod
    def _row(path: str, rec: dict) -> dict:
        p = rec.get("price") or {}
        try:
            shown = format_amount(int(p.get("amount_minor")), str(p.get("currency")))
        except (TypeError, ValueError, L.LicenseError):
            shown = "?"
        return {"path": path, "amount": shown, "amount_minor": p.get("amount_minor"), "currency": p.get("currency"),
                "rights": rec.get("rights") or [], "effective_from": rec.get("effective_from")}

    def list(self, archive: str, book: str) -> dict:
        now = L._now()
        rows = []
        for s, label in STORES.items():
            row = {"store": s, "label": label, "folder": store_price_folder(s), "set": False, "scheduled": []}
            try:
                versions = self.versions(archive, book, s)
            except Exception as e:  # noqa: BLE001 — shown as unknown; a stage is still checked on its own
                row["error"] = f"could not read ({type(e).__name__})"
                rows.append(row)
                continue
            timed = []
            for path, rec in versions:
                try:
                    timed.append((L._parse(rec.get("effective_from")), path, rec))
                except L.LicenseError:
                    continue
            current = max((x for x in timed if x[0] is not None and x[0] <= now), default=None, key=lambda x: x[0])
            if current is not None:
                row.update(set=True, **self._row(current[1], current[2]))
            row["scheduled"] = [self._row(p, r) for t, p, r in sorted(timed, key=lambda x: x[0] or now)
                                if t is not None and t > now]
            rows.append(row)
        return {"stores": rows, "rights": list(L.RIGHTS), "app_store": "the App Store keeps its own per-app terms",
                "review": f"/review/{archive}/{book}"}

    def stage(self, archive: str, book: str, store: str, *, amount: Any, currency: str, rights: Iterable[str],
              effective_from: Any = None, notes: str = "") -> dict:
        """Stage a new version of the store's price at its own path. It starts now, or at a later effective_from;
        a time in the past is refused, so a price never reaches back over purchases already made."""
        from .card import ensure_local_type
        cur = str(currency or "").strip().upper()
        minor = parse_amount(amount, cur)
        now = L._now()
        when = L._parse(effective_from) if effective_from not in (None, "") else now
        if when < now:
            raise StorePriceError("effective_from is in the past; a new price starts now or later")
        rec = store_price_record(store, creator=self._creator(archive), price={"amount_minor": minor, "currency": cur},
                                 rights=list(rights), effective_from=when, notes=notes)
        path = store_price_path(store, rec["effective_from"], rec["uuid"])
        with self.staging.stage_lock(archive, book):
            typed = ensure_local_type(self.staging, archive, book, "store_price", L.type_doc("store_price"))
            try:
                out = self.staging.edit_record(archive, book, path, rec)
            except Exception:
                if typed:
                    self.staging.unstage(archive, book, typed)
                raise
        return {"path": path, "type_docs_staged": [typed] if typed else [], "staged": out, "record": rec,
                "review": f"/review/{archive}/{book}"}
