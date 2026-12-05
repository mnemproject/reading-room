"""The catalog registry — skills, services, applications, platforms as a BOOK (catalog v2).

Every mnem application/platform is registered as an `application` yObj (the PRODUCT CARD — the
standard display method): **what · for who · how difficult · how costly · provocations**, plus the
wiring facts (home, filers, skill, status). a website can render info pages FROM these cards, the
in-mnem store lists them, and "what apps does this deployment serve?" is answered from the book —
rebuildable from the chain like everything else.

The card is a book-local yType (`/.ytypes/application`), validated through the one gate. The
`/apps/<id>.yobj` folder is FLAT — deliberately: the catalog is a BOUNDED set (dozens over the
system's life), the sanctioned YFF-0 case. The official catalog and its seeder live apart, in
`content.appstore_catalog`; every card, official or third-party, files through the same `register_app` gate.

**The card splits into a `listing`**: a listing is the OFFER —
`{referent, publisher, terms, venues[]}` typed by mode — while the `product` record
(physical/product.py) is the NAME (a listing references a product). The new `/ytypes/listing/` type +
`build_listing`/`register_listing`/`list_listings` live alongside the legacy card (which is kept
working, Phase 4 drains it); moving the card off `/ytypes/application/` resolves the double-claim on
that path (physical's registration record moved to `/ytypes/project/` the same phase).
"""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import UUID, uuid5

from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj_strict

APPS_PREFIX = "/apps/"
APPLICATION_YTYPE = "/ytypes/application/"          # DEPRECATED — the legacy card ytype
# The store card splits into `listing`: a listing is the OFFER —
# `{referent, publisher, terms, venues[]}`, TYPED BY MODE — while the `product` record (physical/product.py)
# is the NAME. A listing REFERENCES a product (product = name, listing = offer). Moving the card to
# `/ytypes/listing/` also RESOLVES the double-claim on `/ytypes/application/` (physical's registration record
# moved to `/ytypes/project/` in the same phase; both book-local `application` schemas are now retired).
LISTINGS_PREFIX = "/listings/"
LISTING_YTYPE = "/ytypes/listing/"
# mode = HOW the outcome reaches its consumer — mirrors app_registry.PROJECT_OUTCOME_MODES (closed).
LISTING_MODES = ("install", "deploy", "acquire", "fork")
# a listing's referent — WHAT is listed: a signed release, raw content (a post), or an event.
REFERENT_KINDS = ("release", "content", "event")
KINDS = ("skill", "service", "application", "widget", "platform")   # catalog v2 — checked at register time
STATUSES = ("planned", "alpha", "beta", "live")
# The DEVICE axis (orthogonal to `kind`): WHERE a card runs. A closed vocabulary re-checked at build
# time — the standard-display cards facet the home screen by it (a wall
# unenforced at authoring is no wall). Distinct from `kind="platform"` (a DISTRIBUTION surface).
DEVICE_PLATFORMS = ("ios", "android", "macos", "windows", "linux", "web", "tv")
_UUID_NS = UUID("3b1f7c52-9d84-4a6e-b217-58c0f4d92ae7")

_APPLICATION_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "application", "label": "Application",
    "description": "Book-local: a mnem application/platform product card — the standard display "
                   "method (what / for who / how difficult / how costly / provocations) + wiring.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"app_id": {"type": "string"}, "kind": {"type": "string"},
                              "tagline": {"type": "string"}, "what": {"type": "string"},
                              "for_who": {"type": "string"}, "difficulty": {"type": "object"},
                              "cost": {"type": "object"}, "provocations": {"type": "array"},
                              "home": {"type": "string"}, "filers": {"type": "array"},
                              "skill": {"type": "string"}, "platforms": {"type": "array"},
                              "status": {"type": "string"}, "official": {"type": "boolean"}},
               "required": ["app_id", "kind", "tagline", "what", "for_who", "status"]},
}


def build_application(app_id: str, name: str, *, kind: str, tagline: str, what: str, for_who: str,
                      status: str, home: Optional[str] = None, difficulty: Optional[dict] = None,
                      cost: Optional[dict] = None, provocations: Optional[list] = None,
                      filers: Optional[list] = None, skill: Optional[str] = None,
                      platforms: Optional[list] = None, official: bool = False) -> dict:
    """A schema-valid product card. Closed vocabularies (`kind`, `status`) are checked HERE, at
    build/decision time — never trusted from authoring."""
    if kind not in KINDS:
        raise ValueError(f"kind {kind!r} not in {KINDS}")
    if status not in STATUSES:
        raise ValueError(f"status {status!r} not in {STATUSES}")
    for dev in (platforms or []):
        if dev not in DEVICE_PLATFORMS:
            raise ValueError(f"device platform {dev!r} not in {DEVICE_PLATFORMS}")
    card = {
        "ytype": APPLICATION_YTYPE, "ytype_label": "Application",
        "name": name, "label": name, "description": tagline,
        "uuid": str(uuid5(_UUID_NS, f"application:{app_id}")),
        "graph": [], "app_id": app_id, "kind": kind, "tagline": tagline,
        "what": what, "for_who": for_who, "status": status, "official": official,
    }
    for k, v in (("home", home), ("difficulty", difficulty), ("cost", cost),
                 ("provocations", provocations), ("filers", filers), ("skill", skill),
                 ("platforms", platforms)):
        if v is not None:
            card[k] = v
    return card


def _ensure_type(book: Any, *, key: bytes, signer: Any) -> None:
    try:
        book.resolve(local_type_path("application"))
    except NotInTree:
        define_local_type(book, _APPLICATION_TYPE_DOC, key=key, signer=signer)


def app_path(app_id: str) -> str:
    return f"{APPS_PREFIX}{app_id}.yobj"       # flat — the catalog is a BOUNDED set (YFF-0 sanctioned)


def register_app(book: Any, card: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ application, book-local) + file the card at `/apps/<id>.yobj`. Re-filing an
    id replaces its card (upgrade = a new version of the same leaf). Returns the leaf kuri."""
    _ensure_type(book, key=key, signer=signer)
    validate_yobj_strict(card, load=book_local_resolver(book, key=key))
    if card.get("kind") not in KINDS or card.get("status") not in STATUSES:   # the wall, re-checked
        raise ValueError("card has an unregistered kind/status")
    return book.file(app_path(card["app_id"]), json.dumps(card).encode("utf-8"),
                     key=key, signer=signer, ytype=APPLICATION_YTYPE)


def list_apps(book: Any, *, key: bytes) -> list:
    """Every registered card, APP-n/PLAT-n order."""
    cards = [read_record(book, path, key=key)
             for path, _k in book.walk() if path.startswith(APPS_PREFIX) and path.endswith(".yobj")]
    rank = {k: i for i, k in enumerate(KINDS)}
    return sorted(cards, key=lambda c: (rank.get(c.get("kind"), 99), _num(c.get("app_id"))))


def get_app(book: Any, app_id: str, *, key: bytes) -> dict:
    return read_record(book, app_path(app_id), key=key)


# --- the LISTING (the store card, split) ----------------------

_LISTING_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "listing", "label": "Listing",
    "description": "Book-local: a thing made discoverable — the OFFER (referent / publisher / terms / "
                   "venues[]), typed by mode (install|deploy|acquire|fork). References a `product` (the "
                   "NAME) by product_ref. Splits the legacy `application` card and frees /ytypes/application/.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"listing_id": {"type": "string"}, "mode": {"type": "string",
                                                                         "x:enum": list(LISTING_MODES)},
                              "referent": {"type": "object",
                                           "properties": {"kind": {"type": "string",
                                                                   "x:enum": list(REFERENT_KINDS)},
                                                          "ref": {"type": "string"}},
                                           "required": ["kind"]},
                              "publisher": {"type": "string"}, "product_ref": {"type": "string"},
                              "terms": {"type": "object"}, "venues": {"type": "array"},
                              "kind": {"type": "string"}, "tagline": {"type": "string"},
                              "what": {"type": "string"}, "for_who": {"type": "string"},
                              "difficulty": {"type": "object"}, "cost": {"type": "object"},
                              "provocations": {"type": "array"}, "home": {"type": "string"},
                              "filers": {"type": "array"}, "skill": {"type": "string"},
                              "platforms": {"type": "array"}, "status": {"type": "string"},
                              "official": {"type": "boolean"}},
               "required": ["listing_id", "mode", "tagline", "what", "for_who", "status"]},
}


def build_listing(listing_id: str, name: str, *, mode: str, tagline: str, what: str, for_who: str,
                  status: str, referent: Optional[dict] = None, publisher: Optional[str] = None,
                  product_ref: Optional[str] = None, terms: Optional[dict] = None,
                  venues: Optional[list] = None, kind: Optional[str] = None,
                  home: Optional[str] = None, difficulty: Optional[dict] = None,
                  cost: Optional[dict] = None, provocations: Optional[list] = None,
                  filers: Optional[list] = None, skill: Optional[str] = None,
                  platforms: Optional[list] = None, official: bool = False) -> dict:
    """A schema-valid `listing` — the store card split into the OFFER envelope. Closed vocabularies (`mode`,
    `status`, `referent.kind`, device `platforms`) are checked HERE, at
    build/decision time — never trusted from authoring. `product_ref` links the NAME (a `product` record);
    `venues[]` is where the listing is placed; `terms` carries license/price. `uuid` is deterministic on
    listing_id (re-filing supersedes)."""
    if mode not in LISTING_MODES:
        raise ValueError(f"mode {mode!r} not in {LISTING_MODES}")
    if status not in STATUSES:
        raise ValueError(f"status {status!r} not in {STATUSES}")
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind {kind!r} not in {KINDS}")
    if referent is not None and referent.get("kind") not in REFERENT_KINDS:
        raise ValueError(f"referent.kind {referent.get('kind')!r} not in {REFERENT_KINDS}")
    for dev in (platforms or []):
        if dev not in DEVICE_PLATFORMS:
            raise ValueError(f"device platform {dev!r} not in {DEVICE_PLATFORMS}")
    if venues is not None and not all(isinstance(v, str) for v in venues):
        raise ValueError("venues must be a list of venue ids (strings)")
    listing = {
        "ytype": LISTING_YTYPE, "ytype_label": "Listing",
        "name": name, "label": name, "description": tagline,
        "uuid": str(uuid5(_UUID_NS, f"listing:{listing_id}")),
        "graph": [], "listing_id": listing_id, "mode": mode, "tagline": tagline,
        "what": what, "for_who": for_who, "status": status, "official": official,
    }
    for k, v in (("referent", referent), ("publisher", publisher), ("product_ref", product_ref),
                 ("terms", terms), ("venues", venues), ("kind", kind), ("home", home),
                 ("difficulty", difficulty), ("cost", cost), ("provocations", provocations),
                 ("filers", filers), ("skill", skill), ("platforms", platforms)):
        if v is not None:
            listing[k] = v
    return listing


def _ensure_listing_type(book: Any, *, key: bytes, signer: Any) -> None:
    try:
        book.resolve(local_type_path("listing"))
    except NotInTree:
        define_local_type(book, _LISTING_TYPE_DOC, key=key, signer=signer)


def listing_path(listing_id: str) -> str:
    return f"{LISTINGS_PREFIX}{listing_id}.yobj"   # flat — the catalog is a BOUNDED set (YFF-0 sanctioned)


def register_listing(book: Any, listing: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ listing, book-local) + file the listing at `/listings/<id>.yobj`. Re-filing an id
    replaces it (a new version of the same offer). Returns the leaf kuri."""
    _ensure_listing_type(book, key=key, signer=signer)
    validate_yobj_strict(listing, load=book_local_resolver(book, key=key))
    if listing.get("mode") not in LISTING_MODES or listing.get("status") not in STATUSES:  # the wall, re-checked
        raise ValueError("listing has an unregistered mode/status")
    return book.file(listing_path(listing["listing_id"]), json.dumps(listing).encode("utf-8"),
                     key=key, signer=signer, ytype=LISTING_YTYPE)


def list_listings(book: Any, *, key: bytes) -> list:
    """Every registered listing, listing_id order."""
    listings = [read_record(book, path, key=key)
                for path, _k in book.walk() if path.startswith(LISTINGS_PREFIX) and path.endswith(".yobj")]
    return sorted(listings, key=lambda ls: _num(ls.get("listing_id")))


def get_listing(book: Any, listing_id: str, *, key: bytes) -> dict:
    return read_record(book, listing_path(listing_id), key=key)


def _num(app_id: Optional[str]) -> int:
    try:
        return int(str(app_id).rsplit("-", 1)[-1])
    except (ValueError, AttributeError):
        return 1_000_000
