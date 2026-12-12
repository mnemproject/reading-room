"""Licenses, license grants and the one license check the room calls (docs/licenses.md).

Every right on a media item is read from its license: play it, save it, port it, remix it, use it commercially,
sell it on. Two book-local yTypes carry that (`types/license.ytype`, `types/license_grant.ytype`), and one function
answers the only question the rest of the room asks:

    may(identity, right, item, ...) -> Decision      # truthy when allowed; .reason says why

It reads, in this order:

1. the `non_distributable` flag, on the record in hand or on the original item. It always wins: such an item is
   refused, every right, to anyone but the address whose book holds it and the license's licensor. A grant cannot
   lift it. Any value but absent or False counts as set.
2. the license's licensor (by SS58 address, never by a name): never limited by its own license.
3. the ORIGINAL item's license, through its `license_ref` (a copy's own license_ref and any inline license dict
   are never trusted). Missing, unreadable, malformed or not a license → stream-only. Outside its territories →
   nothing. Expired → stream-only.
4. a grant the identity holds for this item (by URI, or by content hash so a saved copy still matches). It counts
   only when it is from the licensor and made under the item's license; a purchase grant is capped at the rights
   the license put on sale; a store-sale grant (`sold_in`) also at the rights of the store price in effect at
   its granted_at, read from the licensor's book (`store_prices`; another version or unreadable: nothing), and a
   purchase under a license with no price of its own counts only with `sold_in`. Not revoked, started, not expired, and in a known territory when
   it has a territory rule. A grant adds rights; it never takes any away.

A malformed record never raises: it is refused (a malformed license is stream-only).

The function is pure: the caller brings the license resolver and the grants it has read from the person's book,
so it is the same check in the room, in a test and in a script. It checks what a record SAYS; who wrote it (the
signature, the book or chain write that carries it) is the caller's to check before it passes a grant in. No chain
write happens here.

Paths (path-authority approval, docs/licenses.md):
    /licenses/presets/<preset>.yobj                               flat, bounded by the 7 presets
    /licenses/custom/YYYY/MM/<slug>.yobj                          date shard to the month (a few a month)
    /licenses/grants/YYYY/MM/DD/HHMM-<slug>-<6hex>.yobj           date shard to the day (one per purchase)
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

TYPES_DIR = Path(__file__).parent / "types"
TYPE_NAMES = ("license", "license_grant", "store_price")
LICENSE_YTYPE = "/ytypes/license/"
GRANT_YTYPE = "/ytypes/license_grant/"

#: every right, in the order the design names them (mnembyte-hosting-design §11e)
RIGHTS = ("stream", "save", "port", "derive", "commercial", "resell")
#: what an item with no license, or one the room cannot read, may do
DEFAULT_RIGHTS = frozenset({"stream"})

#: The ready-made licenses: label, rights, Creative Commons conditions, legal code.
#: CC licenses let anyone copy, keep and pass the work on (save, port, and selling copies: resell); NC takes away
#: commercial and resell, ND takes away derive. "custom" carries the rights its author picks (stream if none).
PRESETS: dict[str, dict] = {
    "all-rights-reserved": {"label": "All rights reserved", "rights": ("stream",), "conditions": ()},
    "personal-use": {"label": "Personal use", "rights": ("stream", "save", "port"), "conditions": ()},
    "cc-by": {"label": "CC BY 4.0", "rights": RIGHTS, "conditions": ("by",),
              "legal_code": "https://creativecommons.org/licenses/by/4.0/legalcode"},
    "cc-by-sa": {"label": "CC BY-SA 4.0", "rights": RIGHTS, "conditions": ("by", "sa"),
                 "legal_code": "https://creativecommons.org/licenses/by-sa/4.0/legalcode"},
    "cc-by-nc": {"label": "CC BY-NC 4.0", "rights": ("stream", "save", "port", "derive"), "conditions": ("by", "nc"),
                 "legal_code": "https://creativecommons.org/licenses/by-nc/4.0/legalcode"},
    "cc-by-nd": {"label": "CC BY-ND 4.0", "rights": ("stream", "save", "port", "commercial", "resell"),
                 "conditions": ("by", "nd"),
                 "legal_code": "https://creativecommons.org/licenses/by-nd/4.0/legalcode"},
    "cc0": {"label": "CC0 1.0 (public domain)", "rights": RIGHTS, "conditions": (),
            "legal_code": "https://creativecommons.org/publicdomain/zero/1.0/legalcode"},
    "custom": {"label": "Custom", "rights": ("stream",), "conditions": ()},
}


class LicenseError(ValueError):
    """A license or grant that cannot be made as asked. The message names what is wrong."""


# ------------------------------------------------------------------ types
def type_doc(name: str) -> dict:
    if name not in TYPE_NAMES:
        raise LicenseError(f"{name!r} is not a license type ({', '.join(TYPE_NAMES)})")
    return json.loads((TYPES_DIR / f"{name}.ytype").read_text(encoding="utf-8"))


def local_loader() -> Callable[[str], Optional[dict]]:
    """A schema loader that knows the two license types and falls back to the yettagam bundle."""
    from content import schema as S
    docs = {n: type_doc(n) for n in TYPE_NAMES}

    def load(name: str):
        short = str(name).strip("/").split("/")[-1]
        return docs.get(short) or S._load(name)
    return load


def validate(record: dict) -> dict:
    """Strictly validate a license or grant record against its book-local type. Returns it; raises LicenseError."""
    from content import schema as S
    try:
        S.validate_yobj_strict(record, load=local_loader())
    except Exception as e:  # noqa: BLE001 — the validator's own error types vary; the message is what matters
        raise LicenseError(f"{record.get('ytype')} record does not validate: {e}") from None
    return record


def _base(name: str, *, slug: str, label: str, description: str = "") -> dict:
    import uuid as _uuid
    doc = type_doc(name)
    rec = {"ytype": f"/ytypes/{name}/", "ytype_label": doc["label"], "ytype_version": doc["$version"],
           "ytype_uri": f"https://yettagam.net/ytypes/{name}/{doc['$version']}/{name}.ytype",
           "uuid": str(_uuid.uuid4()), "name": slug, "label": label}
    if description:
        rec["description"] = description
    return rec


# ------------------------------------------------------------------ time and names
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: Any) -> Optional[datetime]:
    """RFC 3339 → aware datetime; None for absent. An unreadable time raises, so a typo never means 'for good'."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise LicenseError(f"{value!r} is not an RFC 3339 time") from None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def slugify(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (s[:limit].rstrip("-")) or "item"


# ------------------------------------------------------------------ paths (path-authority)
def preset_path(preset: str) -> str:
    if preset not in PRESETS or preset == "custom":
        raise LicenseError(f"{preset!r} is not a ready-made preset; a custom license goes under custom_path()")
    return f"/licenses/presets/{preset}.yobj"


def custom_path(slug: str, when: Optional[datetime] = None) -> str:
    t = (when or _now()).astimezone(timezone.utc)
    return f"/licenses/custom/{t:%Y/%m}/{slugify(slug)}.yobj"


def grant_path(slug: str, purchase_ref: str, when: Optional[datetime] = None) -> str:
    """One grant per purchase, by day; the leaf carries 6 hex of the purchase reference so two purchases of the
    same item in the same minute never share a name."""
    t = (when or _now()).astimezone(timezone.utc)
    tag = hashlib.sha256(str(purchase_ref).encode()).hexdigest()[:6]
    return f"/licenses/grants/{t:%Y/%m/%d}/{t:%H%M}-{slugify(slug, 40)}-{tag}.yobj"


# ------------------------------------------------------------------ making records
def _rights(values: Iterable[str], what: str) -> list[str]:
    vals = list(values)
    bad = [v for v in vals if v not in RIGHTS]
    if bad:
        raise LicenseError(f"{what}: unknown right(s) {bad}; the rights are {', '.join(RIGHTS)}")
    return [r for r in RIGHTS if r in vals]          # canonical order, no duplicates


def _party(p: Any, what: str) -> dict:
    if isinstance(p, str):
        p = {"address": p}
    if not isinstance(p, dict) or not p.get("address"):
        raise LicenseError(f"{what} needs an address")
    return {k: str(v) for k, v in p.items() if k in ("address", "identity", "display_name") and v}


def _price(p: Any) -> dict:
    if not isinstance(p, dict):
        raise LicenseError("a price is {amount_minor, currency}")
    amt, cur = p.get("amount_minor"), str(p.get("currency", "")).upper()
    if isinstance(amt, bool) or not isinstance(amt, int) or amt < 0:
        raise LicenseError("a price's amount_minor is a whole number of minor units (cents), 0 or more")
    if not re.fullmatch(r"[A-Z]{3}", cur):
        raise LicenseError(f"{cur!r} is not an ISO 4217 currency code")
    return {"amount_minor": amt, "currency": cur}


def license_record(preset: str, *, licensor: Any = None, rights: Optional[Iterable[str]] = None,
                   attribution: str = "", territories: Optional[dict] = None, expires_at: Any = None,
                   price_terms: Optional[dict] = None, label: str = "", slug: str = "", notes: str = "") -> dict:
    """A license record from a preset. `rights` only for custom (the presets fix theirs)."""
    if preset not in PRESETS:
        raise LicenseError(f"{preset!r} is not a preset ({', '.join(PRESETS)})")
    p = PRESETS[preset]
    if rights is not None and preset != "custom":
        raise LicenseError(f"{preset} fixes its rights; choose custom to pick them")
    rs = _rights(rights if rights is not None else p["rights"], "license")
    rec = _base("license", slug=slug or preset, label=label or p["label"],
                description=f"{p['label']}: anyone may {', '.join(rs) or 'nothing'}.")
    rec["preset"] = preset
    rec["rights"] = rs
    if p["conditions"]:
        rec["conditions"] = list(p["conditions"])
    if p.get("legal_code"):
        rec["legal_code"] = p["legal_code"]
    if licensor is not None:
        rec["licensor"] = _party(licensor, "the licensor")
    if "by" in p["conditions"] and not attribution:
        raise LicenseError(f"{preset} needs the attribution text a user must show")
    if attribution:
        rec["attribution"] = attribution
    if territories:
        rec["territories"] = _territories(territories)
    if expires_at is not None:
        rec["expires_at"] = _iso(_parse(expires_at))
    if price_terms:
        pt = {"rights": _rights(price_terms.get("rights") or (), "price_terms"), "price": _price(price_terms.get("price"))}
        if not pt["rights"]:
            raise LicenseError("price_terms needs the rights a purchase adds")
        if price_terms.get("duration_days"):
            pt["duration_days"] = int(price_terms["duration_days"])
        rec["price_terms"] = pt
    if notes:
        rec["notes"] = notes
    return validate(rec)


def _territories(t: dict) -> dict:
    out = {}
    for k in ("include", "exclude"):
        codes = [str(c).upper() for c in (t.get(k) or ())]
        if any(not re.fullmatch(r"[A-Z]{2}", c) for c in codes):
            raise LicenseError(f"territories.{k} takes ISO 3166-1 alpha-2 codes, not {codes}")
        if codes:
            out[k] = sorted(set(codes))
    return out


def grant_record(*, item_uri: str, rights: Iterable[str], from_: Any, to: Any, granted_at: Any = None,
                 expires_at: Any = None, license_uri: str = "", content_hash: str = "", item_label: str = "",
                 price: Optional[dict] = None, purchase: Optional[dict] = None, territories: Optional[dict] = None,
                 notes: str = "", sold_in: Optional[dict] = None) -> dict:
    """A license_grant record: `rights` on `item_uri` from `from_` to `to`."""
    if not str(item_uri).startswith("metarium://"):
        raise LicenseError("a grant names its item by metarium:// URI")
    rs = _rights(rights, "grant")
    if not rs:
        raise LicenseError("a grant needs at least one right")
    when = _parse(granted_at) or _now()
    label = item_label or re.sub(r"\.yobj$", "", str(item_uri).rstrip("/").rsplit("/", 1)[-1])
    rec = _base("license_grant", slug=slugify(label), label=f"Grant: {label}",
                description=f"{', '.join(rs)} on {item_uri}, granted {_iso(when)}.")
    rec["item"] = {"uri": str(item_uri)}
    if content_hash:
        rec["item"]["content_hash"] = content_hash
    if item_label:
        rec["item"]["label"] = item_label
    if license_uri:
        rec["license"] = license_uri
    rec.update(rights=rs, granted_at=_iso(when))
    rec["from"], rec["to"] = _party(from_, "the grantor"), _party(to, "the holder")
    if expires_at is not None:
        rec["expires_at"] = _iso(_parse(expires_at))
    if territories:
        rec["territories"] = _territories(territories)
    if price is not None:
        rec["price"] = _price(price)
    if purchase is not None:
        if not purchase.get("provider") or not purchase.get("reference"):
            raise LicenseError("a purchase is {provider, reference}: the provider's own id, never a card number")
        rec["purchase"] = {"provider": str(purchase["provider"]), "reference": str(purchase["reference"])}
    if sold_in is not None:
        keys = ("store", "effective_from", "store_price", "store_price_version", "store_price_commit")
        if not all(sold_in.get(k) for k in keys):
            raise LicenseError("a store sale names its store, effective_from, and the store price's URI, version "
                               "and commit")
        rec["sold_in"] = {k: str(sold_in[k]) for k in keys}
    if notes:
        rec["notes"] = notes
    return validate(rec)


def grant_from_purchase(license: dict, *, item_uri: str, buyer: Any, purchase: dict, license_uri: str,
                        content_hash: str = "", item_label: str = "", at: Any = None, store: Optional[str] = None,
                        store_prices: Any = None, item: Optional[dict] = None,
                        source: Optional[dict] = None) -> dict:
    """The grant a completed purchase makes in the buyer's book, from the licensor to the buyer, naming the
    provider's purchase reference. Called once the payment provider says the purchase is paid; it moves no money.

    Bought directly (no `store`): the license's price_terms rights, its price, its duration, its territories.
    Bought in a store (`store`, with `store_prices`, a store_prices.LicensorBook over the licensor's own book): the
    store price in effect at `at` OVERRIDES the license's price (the license need carry no price of its own), and
    the rights are the store price's capped at the license's price_terms.rights. The grant names the store_price it
    was sold under (`sold_in`: URI and version), and may() caps it at that record's rights as well. It records the
    price it was made under, so a later price change never touches it. The license's duration and territories still
    apply. Refused (LicenseError, never another error) when the terms are malformed or price_for refuses: the App
    Store, a feed, a non_distributable item, a license that puts nothing on sale, no price in effect."""
    if not str(license_uri or "").startswith("metarium://"):
        raise LicenseError("a purchase grant names the license it was bought under by metarium:// URI (license_uri)")
    if not isinstance(license, dict):
        raise LicenseError("a purchase is made under a license record")
    pt = license.get("price_terms")
    if not pt:
        raise LicenseError("this license is not for sale (it has no price_terms)")
    if not isinstance(pt, dict):
        raise LicenseError("this license's price_terms are malformed")
    if not _address(license.get("licensor")):
        raise LicenseError("a license for sale needs its licensor, who the grant is from")
    when = _parse(at) or _now()
    if store is None and store_prices is not None:
        raise LicenseError("store prices were given without the store the sale was made in")
    sold_in = None
    if store is not None:
        from .store_prices import price_for
        sale = price_for(store_prices, store, license, when, item=item, source=source)
        if not sale:
            raise LicenseError(f"not for sale in {store}: {sale.reason}")
        rights, price, duration = list(sale.rights), sale.price, sale.duration_days
        if not sale.commit:
            raise LicenseError(f"not for sale in {store}: the commit that wrote the store price is not known "
                               "(it sells once it is pushed)")
        sold_in = {"store": sale.store, "effective_from": sale.effective_from, "store_price": sale.uri,
                   "store_price_version": sale.version, "store_price_commit": sale.commit}
    else:
        if any(_flag(r.get("non_distributable")) for r in (item, source) if isinstance(r, dict)):
            raise LicenseError("the item is marked non_distributable: it is never sold")
        try:
            rights, price, duration = pt["rights"], _price(pt["price"]), pt.get("duration_days")
        except (KeyError, TypeError) as e:
            raise LicenseError(f"this license's price_terms are malformed ({type(e).__name__}: {e})") from None
    if duration is not None and (isinstance(duration, bool) or not isinstance(duration, int) or duration < 1):
        raise LicenseError("this license's duration_days is not a whole number of days, 1 or more")
    expires = when + timedelta(days=duration) if duration else None
    return grant_record(item_uri=item_uri, rights=rights, from_=license["licensor"], to=buyer,
                        granted_at=when, expires_at=expires, license_uri=license_uri, content_hash=content_hash,
                        item_label=item_label, price=price, purchase=purchase,
                        territories=license.get("territories"), sold_in=sold_in)


# ------------------------------------------------------------------ the check
@dataclass(frozen=True)
class Decision:
    """The answer to may(): truthy when allowed. `by` names what decided it (non_distributable, licensor, license,
    default, grant, refused); `reason` says it in words; `grant` is the grant that allowed it, when one did."""
    allowed: bool
    right: str
    by: str
    reason: str
    grant: Optional[dict] = None

    def __bool__(self) -> bool:
        return self.allowed


_BAD = (LicenseError, TypeError, AttributeError, ValueError, KeyError)


def _address(party: Any) -> str:
    return str(party.get("address") or "") if isinstance(party, dict) else ""


def _is(identity: str, party: Any) -> bool:
    """Match by SS58 address only. A party's `identity` is a local name anyone can write, so it never matches."""
    return bool(identity) and identity == _address(party)


def _flag(value: Any) -> bool:
    """non_distributable is set unless it is absent or exactly False: a malformed flag fails closed."""
    return value is not None and value is not False


def _codes(terr: dict, key: str) -> list:
    v = terr.get(key) or []
    if not isinstance(v, list) or not all(isinstance(c, str) for c in v):
        raise LicenseError(f"territories.{key} is not a list of codes")
    return [c.upper() for c in v]


def _in_territory(terr: Any, territory: Optional[str], *, strict: bool = False) -> bool:
    """`exclude` wins over `include`; an empty `include` means worldwide. An unknown territory fails an include
    list (we cannot show it is inside); it passes an exclude-only rule, unless `strict` (grants), where any
    territory rule needs a known territory. Malformed territories raise (the caller refuses)."""
    if terr in (None, {}):
        return True
    if not isinstance(terr, dict):
        raise LicenseError("territories is not an object")
    include, exclude = _codes(terr, "include"), _codes(terr, "exclude")
    t = (territory or "").upper()
    if not t:
        return not include and not (strict and exclude)
    return t not in exclude and (not include or t in include)


def _rights_list(value: Any) -> frozenset:
    """A record's rights: a list of strings, else malformed (raises). Unknown names are ignored, never matched
    as substrings."""
    if not isinstance(value, list) or not all(isinstance(r, str) for r in value):
        raise LicenseError("rights is not a list of right names")
    return frozenset(r for r in value if r in RIGHTS)


def _read_license(source: dict, resolve: Optional[Callable[[str], Any]]) -> Optional[dict]:
    """The license the ORIGINAL item names by license_ref, resolved by the caller; None when there is none or it
    cannot be read as a license (stream-only). An inline license dict on a record is never trusted."""
    ref = source.get("license_ref")
    if not ref or resolve is None:
        return None
    try:
        lic = resolve(ref)
    except Exception:  # noqa: BLE001 — an unreadable license is a missing one: stream-only
        return None
    if not isinstance(lic, dict) or lic.get("ytype") not in (None, LICENSE_YTYPE):
        return None
    try:
        _rights_list(lic.get("rights"))
    except LicenseError:
        return None
    return lic


def _license_rights(lic: Optional[dict], t: datetime, territory: Optional[str]) -> tuple:
    """(rights, by, why) the license gives anyone. Territory first (outside it: nothing), then expiry (expired:
    stream-only). A malformed license is stream-only."""
    if lic is None:
        return DEFAULT_RIGHTS, "default", "no readable license: stream only"
    try:
        if not _in_territory(lic.get("territories"), territory):
            return frozenset(), "license", "the license does not cover this territory"
        expires = _parse(lic.get("expires_at"))
        if expires is not None and t >= expires:
            return DEFAULT_RIGHTS, "default", "the license expired: stream only"
        return _rights_list(lic["rights"]), "license", f"the license ({lic.get('preset', '?')})"
    except _BAD:
        return DEFAULT_RIGHTS, "default", "the license is malformed: stream only"


STORE_PRICE_YTYPE = "/ytypes/store_price/"


def _store_price_rights(g: dict, lic: dict, store_prices: Any) -> frozenset:
    """The rights of the store price a grant was sold under (store_prices.grant_rights): the version it names, read
    from the licensor's book history, and the one in effect at its granted_at. Anything else allows nothing."""
    try:
        from .store_prices import grant_rights
        granted = _parse(g.get("granted_at"))
        if granted is None:
            return frozenset()
        got = grant_rights(store_prices, g.get("sold_in"), _address(lic.get("licensor")), granted)
        return got if got is not None else frozenset()
    except _BAD:
        return frozenset()


def _has_price(pt: Any) -> bool:
    try:
        _price((pt or {}).get("price"))
        return True
    except _BAD:
        return False


def _grant_rights(g: Any, *, identity: str, lic: Optional[dict], license_ref: str, uri: str, chash: str,
                  t: datetime, territory: Optional[str], store_prices: Any = None) -> frozenset:
    """The rights grant `g` gives `identity` on this item now; empty when it does not apply. A grant counts only
    when it is from the license's licensor (by address) and made under that license (its `license` is the
    original item's license_ref). A purchase grant is capped at what the license put on sale (price_terms.rights);
    a grant with no purchase is the licensor's own gift and is not capped. Anything malformed counts for nothing."""
    try:
        if not isinstance(g, dict) or g.get("ytype") not in (None, GRANT_YTYPE) or lic is None:
            return frozenset()
        if not _is(identity, g.get("to")):
            return frozenset()
        licensor = _address(lic.get("licensor"))
        if not licensor or _address(g.get("from")) != licensor:
            return frozenset()
        if not license_ref or g.get("license") != license_ref:
            return frozenset()
        it = g.get("item")
        if not isinstance(it, dict):
            return frozenset()
        if not ((uri and it.get("uri") == uri) or (chash and it.get("content_hash") == chash)):
            return frozenset()
        rights = _rights_list(g.get("rights"))
        pt = lic.get("price_terms") or {}
        if g.get("purchase") is not None:
            rights &= _rights_list(pt.get("rights", []))
            # a license with no price of its own is sold only in a store: a purchase grant under it without
            # `sold_in` (stripped, or never there) is not one the licensor could have made
            if g.get("sold_in") is None and not _has_price(pt):
                return frozenset()
        if g.get("sold_in") is not None:
            rights &= _store_price_rights(g, lic, store_prices)
        start, end, revoked = _parse(g.get("granted_at")), _parse(g.get("expires_at")), _parse(g.get("revoked_at"))
        if start is None or t < start or (end is not None and t >= end) or (revoked is not None and t >= revoked):
            return frozenset()
        if not _in_territory(g.get("territories"), territory, strict=True):
            return frozenset()
        return rights
    except _BAD:
        return frozenset()


def _same_record(a: dict, b: dict) -> bool:
    """The same record twice: the same object; else the same metarium:// uri (which names the book) when both
    have one; else, only when neither has a uri, the same path. A copy at the same path in another book is a
    different record."""
    if a is b:
        return True
    ua, ub = a.get("uri"), b.get("uri")
    if ua and ub:
        return ua == ub
    if ua or ub:
        return False
    return bool(a.get("path")) and a.get("path") == b.get("path")


def may(identity: str, right: str, item: dict, *, source: Optional[dict], item_uri: str = "",
        resolve: Optional[Callable[[str], Any]] = None, grants: Iterable[dict] = (), holder: str = "",
        territory: Optional[str] = None, now: Any = None, store_prices: Any = None) -> Decision:
    """May `identity` (an SS58 address) do `right` on `item`?

    item       the record in hand (a media_item, an imported_file, a saved copy): its `content_hash`, `uri` and
               `non_distributable` are read.
    source     REQUIRED: the ORIGINAL item as its licensor published it, read by the caller from the licensor's
               book (found from the copy's content hash or source). Its `license_ref` is the one read (a holder's
               copy may point anywhere), and its `non_distributable` counts too. A record cannot vouch for itself:
               when `source` is the same record as `item` (same object; same uri; same path when neither has a uri), or not a record at all, the
               license is not read and the item is stream-only (non_distributable still applies).
    item_uri   the original item's metarium:// URI (or item["uri"]), to match grants.
    resolve    turns `license_ref` into the license record, read from where the licensor filed it; without it,
               the license is unknown (stream-only).
    grants     the license_grant records the identity holds. The CALLER must pass only grants it has checked
               were authored by their grantor (the book or chain write that carries them); this function checks
               what a record says, not who wrote it.
    holder     the address whose book holds the item: the only one, with the licensor, a non_distributable item
               is open to.
    territory  ISO 3166-1 alpha-2 of where the identity is, when known.
    store_prices  a store_prices.LicensorBook over the licensor's own book. A store-sale grant (`sold_in`) counts
               only when it names the licensor's store price in effect at its `granted_at`, and is capped at that
               price's rights; without this reader such a grant adds nothing.
    now        the time to judge expiry at (default: now, UTC).

    Never raises on a malformed record: it refuses (or, for a malformed license, gives stream-only).
    """
    if right not in RIGHTS:
        raise LicenseError(f"{right!r} is not a right ({', '.join(RIGHTS)})")
    item = item if isinstance(item, dict) else {}
    vouched = isinstance(source, dict) and not _same_record(source, item)
    src = source if vouched else item
    try:
        t = _parse(now) or _now()
    except LicenseError:
        raise LicenseError(f"now={now!r} is not an RFC 3339 time") from None
    lic = _read_license(src, resolve) if vouched else None
    is_licensor = bool(lic) and _is(identity, lic.get("licensor"))
    is_holder = bool(identity) and identity == holder

    # 1. non_distributable always wins (on the copy or on the original)
    if (_flag(item.get("non_distributable")) or _flag(src.get("non_distributable"))) and not (is_holder or is_licensor):
        return Decision(False, right, "non_distributable",
                        "the item is marked non_distributable: it is not open to anyone but its holder")

    # 2. the licensor is never limited by its own license
    if is_licensor:
        return Decision(True, right, "licensor", "the identity is the license's licensor")

    # 3. the item's license
    base, by, why = _license_rights(lic, t, territory)
    if not vouched:
        why = "no original was given to read the license from (a record cannot vouch for itself): stream only"
    if right in base:
        return Decision(True, right, by, f"{why} allows {right}")

    # 4. a grant the identity holds, from the licensor, under this license
    uri = item_uri or str(src.get("uri") or item.get("uri") or "")
    chash = str(src.get("content_hash") or item.get("content_hash") or "")
    ref = str(src.get("license_ref") or "")
    for g in grants or ():
        if right in _grant_rights(g, identity=identity, lic=lic, license_ref=ref, uri=uri, chash=chash,
                                  t=t, territory=territory, store_prices=store_prices):
            return Decision(True, right, "grant", f"a grant from the licensor allows {right}", grant=g)
    return Decision(False, right, "refused", f"{why} does not allow {right}, and no grant the identity holds does")


# ------------------------------------------------------------------ may it be sold?
#: where a buyer is assumed to be when a license has a territory rule and names no included territory
_PROBE_TERRITORIES = ("US", "GB", "IN", "SG", "DE", "FR", "JP", "BR", "AU", "CA")
#: the would-be buyer may() is asked about: never the licensor, never the holder
_PROBE_BUYER = "buyer:hypothetical"


def _probe_territory(terr: Any) -> Optional[str]:
    """A territory a buyer could be in under `terr`: the first included one, else one not excluded."""
    if not isinstance(terr, dict) or not terr:
        return None
    try:
        include, exclude = _codes(terr, "include"), _codes(terr, "exclude")
    except LicenseError:
        return None
    if include:
        return next((c for c in include if c not in exclude), None)
    return next((c for c in _PROBE_TERRITORIES if c not in exclude), None)


def _offer(license: Any, *, item: dict, item_uri: str, license_uri: str, seller: str, sale: bool,
           now: Any = None) -> Decision:
    """may() asked for a would-be buyer (sale: may they SAVE it after a purchase) or any visitor (feed: may they
    STREAM it from the license alone). The seller must be the license's licensor either way."""
    right = "save" if sale else "stream"
    if not isinstance(license, dict) or license.get("ytype") not in (None, LICENSE_YTYPE):
        return Decision(False, right, "refused", "a listing needs a license record")
    if not seller or not _is(seller, license.get("licensor")):
        return Decision(False, right, "refused",
                        "the seller is not this license's licensor: only who holds the rights can list under it")
    item = item if isinstance(item, dict) else {}
    chash = str(item.get("content_hash") or "")
    # the item as its licensor publishes it, naming the license by the URI a grant is made under
    source = {**item, "uri": item_uri, "license_ref": license_uri}
    copy = {"content_hash": chash} if chash else {"uri": item_uri + "#copy"}
    if "non_distributable" in item:
        copy["non_distributable"] = item["non_distributable"]
    grants: list = []
    if sale and license.get("price_terms"):
        try:
            grants.append(grant_from_purchase(license, item_uri=item_uri, buyer=_PROBE_BUYER,
                                              purchase={"provider": "probe", "reference": "sale-check"},
                                              license_uri=license_uri, content_hash=chash, at=now))
        except _BAD:
            pass
    try:
        d = may(_PROBE_BUYER, right, copy, source=source, item_uri=item_uri,
                resolve=lambda ref: license if ref == license_uri else None, grants=grants,
                territory=_probe_territory(license.get("territories")), now=now)
    except LicenseError as e:
        return Decision(False, right, "refused", str(e))
    if d and (sale or d.by == "license"):
        how = ("its license lets anyone save it" if d.by == "license" else "a purchase grants save") if sale \
            else "its license lets anyone stream it"
        return Decision(True, right, d.by, f"{'a buyer may keep it' if sale else 'anyone may play it'}: {how}",
                        grant=d.grant)
    if sale:
        return Decision(False, right, d.by,
                        f"a buyer could not keep it ({d.reason}); a store listing needs a license that lets a buyer "
                        "save the item, publicly or through price_terms rights")
    return Decision(False, right, d.by, f"not everyone may stream it ({d.reason})")


def stream_check(license: Any, *, item: dict, item_uri: str, license_uri: str, seller: str,
                 now: Any = None) -> Decision:
    """May `seller` put `item` in a FREE feed under `license`? Only when the license itself (not a fallback for an
    expired, malformed or missing one) lets anyone stream it, the item is not non_distributable, and the seller is
    the licensor: every rule is may()'s."""
    return _offer(license, item=item, item_uri=item_uri, license_uri=license_uri, seller=seller, sale=False, now=now)


def sale_check(license: Any, *, item: dict, item_uri: str, license_uri: str, seller: str,
               now: Any = None) -> Decision:
    """May `seller` offer `item` for sale under `license` (a store listing, design §11f, §11h)?

    A sale lands the item in the buyer's drive (§11f), so it is allowed when a buyer who completes a purchase may
    SAVE the item. This asks may() exactly that, with the grant a purchase would make (grant_from_purchase), so every
    rule is may()'s own: non_distributable, territories, expiry, the purchase cap at price_terms.rights. Nothing here
    reads or sets a price: what a store charges is the store's (one price per store), never this check's.

    It also needs `seller` (an SS58 address) to be the license's licensor: selling with a license you do not hold is
    refused. `license_uri` is the license's metarium:// URI (the grant is made under it); `item_uri` the item's.
    Returns a Decision (truthy when the sale is allowed); never raises on a malformed license or item."""
    return _offer(license, item=item, item_uri=item_uri, license_uri=license_uri, seller=seller, sale=True, now=now)
