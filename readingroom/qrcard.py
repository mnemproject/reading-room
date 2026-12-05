"""QR cards: printable placeholders for files that will be uploaded later.

A QR card is a slot in a book: its own folder `/qrcards/<id>/` (the ID in lower case), holding a small `card.yobj` (a book-local
`qr_card` record) and, later, whatever is uploaded through the card. The printed card carries a QR of the
card's PERMALINK, never a drive link:

    https://<archive name>.local/<channel>/qrcards/<id>

A drive's upload link expires and is shown once; paper lasts. So the QR names the card, and whoever serves the
permalink decides where a scan goes, from the card record:

  - `redirect.to = "upload"`       an open card: the scanner is sent to upload into the card's folder;
  - `redirect.to = "ipfs"`         a filled card: the IPFS copy of what it holds (by CID) — the usual case;
  - `redirect.to = "original_url"` a card that stands for something on the web: that page.

The `.local` link is the only thing a QR opens; there is no public twin host and no shortener (settled
2026-11-27). The life of a card:

  1. OPEN: made on a sheet, printed. Its QR is the bare permalink.
  2. FILLED: by an upload into its folder (the room's ordinary upload), or by `attach`, which points it at a
     record or file already in the book. It carries the IPFS CID(s) and/or the original public URL of what it
     holds, and `redirect.to` names which one a scan goes to.
  3. LOCKED: `lock` stages the card's FINAL record. From then on the room refuses to re-stage, replace, attach
     to, upload into or move that card (`refuse_if_locked`, also called by the staging service); a change is a
     new card. The QR of a locked card carries what it holds in a URL fragment, which no browser sends to a
     server, so the link still resolves to the record:

         https://<archive name>.local/<channel>/qrcards/<id>#cid=<cid>&url=<url-encoded original URL>

     with only the parts that exist. Locking, like every write here, is only staged; pushing is the person's word.

WHAT THE RECORD STORES (docs/metarium-links-plan.md L4, 2026-11-30): a card made from then on keeps its chain address,
`uri` = `metarium://<genesis>/<channel>/qrcards/<id>`, and NO permalink; the QR's http link is DERIVED from it when the
card is shown or printed (`http://<name>.local:8377/<channel>/qrcards/<id>`). A card made before keeps its stored
`permalink`, because that is what is printed on it. `attached` keeps only the target's `path` in this book.

The permalink is minted by `readingroom.permalink.permalink_for` (docs/archive-name-build-plan.md, N2), the one
builder the whole room uses, so a card names its folder exactly as the resolver, the browse link and every other
record do. There is no per-archive override: an archive whose name is not a slug has no permalink, and its cards
cannot be made until it is re-joined under one.

The record never carries a link's secret. Making a card STAGES its record (and, once per book, the `qr_card`
type doc) through the same pipeline as every edit; nothing reaches the chain until the person pushes it in
review. Each card ID is short and readable by eye (`K7Q-3XF`), so a card pasted on a paper map can be named by
hand as well as by its QR.
"""
from __future__ import annotations

import re
import secrets
import uuid as _uuid
from urllib.parse import quote
from datetime import datetime, timezone
from typing import Optional

from .card import ensure_local_type
from .conversation import format_uri
from .permalink import permalink_for
from .session import JoinError

TYPE_NAME = "qr_card"
YTYPE = f"/ytypes/{TYPE_NAME}/"
ROOT = "/qrcards"
RECORD = "card.yobj"
#: no 0/O, 1/I/L or U: a card ID is read off paper by a person as often as by a camera
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
ID_LEN = 6
MAX_BATCH = 200                 # an A2 sheet of 40 mm squares holds 108; A1 more, made in parts
REDIRECTS = ("upload", "ipfs", "original_url")
_ID_RE = re.compile(rf"^[{ALPHABET}]{{{ID_LEN}}}$")
#: a card's folder name: the ID in LOWER case, because the room's upload makes every folder segment URL-friendly
#: (`url_name` lowercases), and an upload into `/qrcards/K7Q3XF/` would clash by case with the card's own folder
_DIR_RE = re.compile(rf"^[{ALPHABET.lower()}]{{{ID_LEN}}}$")
#: one level of a card's folder: the ID is kept as THREE folders of two characters (`/qrcards/k7/q3/xf/`), so no
#: folder ever holds more than 30 × 30 entries however many cards a book has
_SHARD_RE = re.compile(rf"^[{ALPHABET.lower()}]{{2}}$")
# a CIDv0 (Qm…, base58) or a CIDv1 in base32 (b…) — the two forms IPFS tools print
_CID_RE = re.compile(r"^(Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{20,})$")

TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$role": "type-definition",
    "$version": "1.1.0",
    "name": TYPE_NAME,
    "label": "QR Card",
    "description": "A printable placeholder for files to be uploaded later: a folder of its own in the book, "
                   "named on paper by a QR of the card's permalink. The record says where a scan of the "
                   "permalink goes — the card's upload, the IPFS copy of what it holds, or an original URL.",
    "kind": "concrete",
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "card_id": {"type": "string", "description": "the short ID printed on the card"},
            "uri": {"type": "string", "description": "the card's chain address, metarium://<genesis>/<channel>/qrcards/<id>; "
                                                    "its QR link is made from it when the card is printed"},
            "permalink": {"type": "string", "description": "cards made before 1.1.0: the link printed on the card"},
            "folder": {"type": "string", "description": "the card's folder in this book; uploads land here"},
            "state": {"type": "string", "enum": ["open", "filled", "locked"]},
            "locked": {"type": "boolean", "description": "a final record: the room refuses any later change"},
            "locked_at": {"type": "string"},
            "qr": {"type": "string", "description": "what a locked card's QR encodes: the permalink and a "
                                                    "#cid=…&url=… fragment"},
            "attached": {"type": "object", "description": "the record or file in this book the card stands for",
                         "properties": {"path": {"type": "string"}, "permalink": {"type": "string"}}},
            "redirect": {"type": "object", "properties": {"to": {"type": "string", "enum": list(REDIRECTS)}}},
            "ipfs": {"type": "array", "items": {"type": "string"}, "description": "CIDs of what the card holds"},
            "original_url": {"type": "string"},
            "batch": {"type": "string", "description": "the printed sheet this card was made on"},
            "created_at": {"type": "string"},
        },
        "required": ["card_id", "folder", "redirect"],
        "anyOf": [{"required": ["uri"]}, {"required": ["permalink"]}],
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def display_id(card_id: str) -> str:
    """`K7Q3XF` → `K7Q-3XF`, the way it is printed."""
    return f"{card_id[:3]}-{card_id[3:]}"


def normalize_id(raw: str) -> str:
    """What a person types back (`k7q-3xf`, `K7Q 3XF`) → the stored ID. Refuses anything else."""
    cid = re.sub(r"[\s-]", "", str(raw or "")).upper()
    if not _ID_RE.match(cid):
        raise JoinError(f"{raw!r} is not a card ID (six characters, like K7Q-3XF)")
    return cid


def card_dir(card_id: str) -> str:
    """The card's folder, where its record and its uploads live: `/qrcards/k7/q3/xf` (no trailing slash), the ID in
    lower case cut into three folders of two characters. Cards made before 2026-11-30 live at `legacy_dir`."""
    c = card_id.lower()
    return f"{ROOT}/{c[0:2]}/{c[2:4]}/{c[4:6]}"


def legacy_dir(card_id: str) -> str:
    """Where a card made before the three-level folders lives: `/qrcards/k7q3xf`. Still read, never made."""
    return f"{ROOT}/{card_id.lower()}"


def card_id_of(path: str) -> Optional[tuple]:
    """`(CARD_ID, record path)` for a path at or under a card's folder, in either form; None for any other path."""
    m = _CARD_PATH_RE.match(path or "")
    if m:
        cid = (m[1] + m[2] + m[3]).upper()
        return cid, f"{card_dir(cid)}/{RECORD}"
    m = _LEGACY_PATH_RE.match(path or "")
    if m:
        cid = m[1].upper()
        return cid, f"{legacy_dir(cid)}/{RECORD}"
    return None


def card_permalink(archive: str, channel: int, card_id: str) -> Optional[str]:
    """What a card's QR encodes: the room's own permalink of the card's folder, `/qrcards/<ID>`. None when the
    archive's name is not a slug (it has no permalink host)."""
    return permalink_for(archive, channel, card_dir(card_id))


def check_original_url(url: str) -> str:
    """The public page a card stands for: an https:// URL with a host and no credentials. A query is allowed (a
    public page often has one); whitespace and control characters are not, and it is at most 2048 characters."""
    from urllib.parse import urlsplit
    u = str(url or "").strip()
    bad = JoinError("the original URL must be an https:// link (a host, no spaces, no user:password@)")
    if len(u) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in u):
        raise bad
    try:
        parts = urlsplit(u)
    except ValueError:
        raise bad from None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise bad
    return u


def qr_payload(rec: dict, link: str) -> str:
    """What the card's QR encodes: its link (`link`: the derived permalink, or a pre-1.1.0 card's stored one), plus
    `#cid=…&url=…` once it is LOCKED (only the parts that exist). An open or unlocked card's QR is the bare link."""
    if not rec.get("locked"):
        return link
    parts = []
    if rec.get("ipfs"):
        parts.append("cid=" + rec["ipfs"][0])
    if rec.get("original_url"):
        parts.append("url=" + quote(rec["original_url"], safe=""))
    return link + ("#" + "&".join(parts) if parts else "")


_SEG2 = rf"([{ALPHABET}{ALPHABET.lower()}]{{2}})"
_CARD_PATH_RE = re.compile(rf"^{ROOT}/{_SEG2}/{_SEG2}/{_SEG2}(?:/|$)")
_LEGACY_PATH_RE = re.compile(rf"^{ROOT}/([{ALPHABET}{ALPHABET.lower()}]{{{ID_LEN}}})(?:/|$)")


def _anchored_record(staging, archive: str, book: str, path: str) -> Optional[dict]:
    """The record ANCHORED at `path` (origin's live root), or None when nothing is anchored there: an unborn
    book, or a genuine NotInTree. Every other failure (the chain, the store, an unseal, bytes that are not a
    record) RAISES, so a caller deciding a lock fails closed. A seam the tests replace to play a flaky read."""
    import json

    from content.navigate import NotInTree
    kl, _ = staging._kl(archive, book)
    root = kl._origin_root()
    if not root:
        return None
    try:
        raw = kl.read_shallow(path, root=root)
    except NotInTree:
        return None
    rec = json.loads(raw)
    if not isinstance(rec, dict):
        raise ValueError(f"{path} is not a record")
    return rec


def _staged_card(staging, archive: str, book: str, path: str) -> Optional[dict]:
    """The record STAGED at `path` (the log's last action there), None when none is staged or the last action
    is a delete. A staged add that cannot be read back raises."""
    kl, _ = staging._kl(archive, book)
    last = None
    for a in kl.pending_log.actions:
        if a.path == path:
            last = a
    if last is None or last.kind != "add":
        return None
    rec = staging._staged_record(kl, last.content_kuri)
    if not isinstance(rec, dict):
        raise ValueError(f"the staged version of {path} cannot be read back")
    return rec


def _is_locked(rec: Optional[dict]) -> bool:
    return bool(rec and rec.get("ytype") == YTYPE and rec.get("locked"))


def refuse_if_locked(staging, archive: str, book: str, path: str) -> None:
    """Refuse any write at or under a LOCKED card's folder. Cheap for every other path (a regex miss).

    For a card's path it FAILS CLOSED: the card is locked when EITHER its anchored record or its staged one is,
    so staging a delete over a pushed lock (or moving it away) never makes it open again; and a record that
    cannot be read, anchored or staged, counts as locked. Only a genuine "nothing there" is no card."""
    from content.cascade import normalize_path
    found = card_id_of(normalize_path(path or "/"))
    if not found:
        return
    card_id, rec_path = found
    try:
        locked = _is_locked(_anchored_record(staging, archive, book, rec_path)) or \
            _is_locked(_staged_card(staging, archive, book, rec_path))
    except Exception as e:  # noqa: BLE001 — fail closed: an unknown is treated as final
        raise JoinError(f"card {display_id(card_id)}: its record could not be read ({type(e).__name__}: {e}), "
                        f"so whether it is locked is unknown and nothing in {card_dir(card_id)}/ is staged. "
                        "Try again once the archive answers") from None
    if locked:
        raise JoinError(f"card {display_id(card_id)} is locked: its record is final, so nothing in "
                        f"{card_dir(card_id)}/ can be staged, replaced, moved, deleted or attached. "
                        "Make a new card instead")


def refuse_whole_folder(path: str, what: str) -> None:
    """`/qrcards` itself, or any ancestor of it (the book's root), is never moved or deleted as a whole: that
    would retire every card's record at once, locked ones included. Cards are moved or deleted one at a time,
    where `refuse_if_locked` decides."""
    from content.cascade import normalize_path
    p = normalize_path(path or "/")
    if p == "/" or p == ROOT or ROOT.startswith(p.rstrip("/") + "/"):
        raise JoinError(f"{p} holds the QR cards ({ROOT}), so it is not {what} as a whole: "
                        "move or delete cards one at a time")


def _top_segment(path: str) -> str:
    from content.cascade import normalize_path
    return normalize_path(path or "/").strip("/").split("/", 1)[0]


def refuse_case_variant(path: str) -> None:
    """A write whose top folder is `qrcards` in another case (`/QRCARDS/…`, `/QrCards/…`) is refused: on a
    case-insensitive disk it is the same folder as `/qrcards/`, where only the card API writes. Narrow on
    purpose: the general case-clash rule for other folders is unchanged."""
    top = _top_segment(path)
    if top.lower() == ROOT.strip("/") and top != ROOT.strip("/"):
        raise JoinError(f"/{top} differs from {ROOT} only in case, and {ROOT} is where the QR cards live: "
                        "nothing is staged there")


def refuse_copy_in(dst: str, what: str) -> None:
    """Nothing is copied or moved INTO `/qrcards/` (any case): cards are made only by the card API. A copied
    `card.yobj` would carry another card's ID (listed twice), and a locked one would seal a folder that no card
    owns. Copying OUT stays allowed."""
    top = _top_segment(dst)
    if top.lower() == ROOT.strip("/"):
        raise JoinError(f"{dst} is in {ROOT}, where cards are made only from the QR cards page: nothing is "
                        f"{what} into it")


class QrCardService:
    def __init__(self, books, browse, staging):
        self.books = books
        self.browse = browse
        self.staging = staging

    # ------------------------------------------------------------------ where the cards point
    def where(self, archive: str, channel: Optional[int]) -> dict:
        """What this book's cards point at, for the page: `<prefix>/<ID>`, or None with the reason."""
        if channel is None:
            return {"prefix": None, "reason": "this book has no channel in the room yet"}
        prefix = permalink_for(archive, channel, ROOT)
        if not prefix:
            return {"prefix": None, "reason": f"the archive name {archive!r} cannot be a .local host name; "
                                              "re-join it under its intake name to make cards"}
        return {"prefix": prefix, "reason": None}

    def _channel(self, archive: str, book: str) -> int:
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        if not row or row.get("channel") is None:
            raise JoinError("this book has no channel in the room yet, so its cards cannot have a permalink")
        return int(row["channel"])

    @staticmethod
    def _path(card_id: str) -> str:
        """Where a NEW card's record goes (the three-level folder)."""
        return f"{card_dir(card_id)}/{RECORD}"

    @staticmethod
    def _rec_path(rec: dict) -> str:
        """Where THIS card's record is: its own `folder` (a pre-2026-11-30 card is in its flat folder)."""
        folder = str(rec.get("folder") or card_dir(rec["card_id"]) + "/")
        return folder.rstrip("/") + "/" + RECORD

    def _read(self, archive: str, book: str, card_id: str) -> tuple:
        """`(record path, record)` of card `card_id`, in its three-level folder or (older cards) its flat one."""
        first = None
        for path in (self._path(card_id), f"{legacy_dir(card_id)}/{RECORD}"):
            try:
                rec = self.staging.current_record(archive, book, path)
            except JoinError as e:
                first = first or e
                continue
            if rec.get("ytype") != YTYPE:
                raise JoinError(f"{path} is not a QR card")
            return path, rec
        raise first

    # ------------------------------------------------------------------ make
    def create(self, archive: str, book: str, count: int = 1, title: str = "") -> dict:
        """Make `count` cards on one sheet: each a fresh ID, its own folder, a staged record."""
        try:
            count = int(count)
        except (TypeError, ValueError):
            raise JoinError("how many cards is a whole number") from None
        if not 1 <= count <= MAX_BATCH:
            raise JoinError(f"a sheet holds 1 to {MAX_BATCH} cards")
        title = (title or "").strip()
        if len(title) > 80 or any(ord(c) < 32 for c in title):
            raise JoinError("a card title is one line of at most 80 characters")
        channel = self._channel(archive, book)
        genesis = self._genesis(archive)
        if not card_permalink(archive, channel, "222222"):
            raise JoinError(self.where(archive, channel)["reason"] + " (a card's QR is its permalink, and a "
                            "printed card cannot be changed afterwards)")
        now = _now()
        batch = str(_uuid.uuid4())
        made = []
        # one chain read for the whole sheet (staging.pinned_root): every card's checks read the same root
        with self.staging.stage_lock(archive, book), self.staging.pinned_root(archive, book):
            typed = ensure_local_type(self.staging, archive, book, TYPE_NAME, TYPE_DOC)
            taken = set()
            for n in range(count):
                card_id = self._fresh_id(archive, book, taken)
                taken.add(card_id)
                label = (f"{title} · {n + 1}" if count > 1 else title) if title else f"card {display_id(card_id)}"
                rec = {"ytype": YTYPE, "ytype_label": "QR Card", "name": card_id, "label": label,
                       "description": f"QR card {display_id(card_id)}: a placeholder for files to be uploaded",
                       "uuid": str(_uuid.uuid4()), "graph": [],
                       "card_id": card_id,
                       "uri": format_uri(genesis, channel, card_dir(card_id)),
                       "folder": f"{card_dir(card_id)}/",
                       "state": "open", "redirect": {"to": "upload"}, "ipfs": [],
                       "batch": batch, "created_at": now}
                self.staging.edit_record(archive, book, self._path(card_id), rec)
                made.append(self._view(rec, staged=True, archive=archive, book=book))
        return {"batch": batch, "cards": made, "type_doc_staged": typed}

    def _fresh_id(self, archive: str, book: str, taken: set) -> str:
        for _ in range(20):
            cid = "".join(secrets.choice(ALPHABET) for _ in range(ID_LEN))
            if cid in taken:
                continue
            try:
                self._read(archive, book, cid)  # either folder form: an ID is never given twice
            except JoinError:
                return cid                      # nothing there, staged or landed
        raise JoinError("could not find a free card ID — try again")

    # ------------------------------------------------------------------ change where a scan goes
    def update(self, archive: str, book: str, card_id: str, *, label: Optional[str] = None,
               redirect_to: Optional[str] = None, original_url: Optional[str] = None,
               ipfs: Optional[str] = None) -> dict:
        """Edit a card: its title, what it holds (CIDs, an original URL) and where a scan goes. An edit is a
        staged re-record like any other; the printed permalink never changes. Refused once the card is locked."""
        card_id = normalize_id(card_id)
        with self.staging.stage_lock(archive, book):
            rec = self._unlocked(archive, book, card_id)
            self._apply(rec, label=label, redirect_to=redirect_to, original_url=original_url, ipfs=ipfs)
            self.staging.edit_record(archive, book, self._rec_path(rec), rec)
        return self._view(rec, staged=True, archive=archive, book=book)

    def attach(self, archive: str, book: str, card_id: str, target: str, *, redirect_to: Optional[str] = None,
               original_url: Optional[str] = None, ipfs: Optional[str] = None) -> dict:
        """Fill a card with a record or file ALREADY in this book, instead of an upload. The card keeps the
        target's path (and its permalink); what it holds (CIDs, original URL) is given here, or taken from the
        target record's own `ipfs` / `original_url` when it has them. Refused once the card is locked."""
        from content.cascade import normalize_path

        from .conversation import _clean_path
        card_id = normalize_id(card_id)
        target = str(target or "").strip()
        if not _clean_path(target) or target.endswith("/"):
            raise JoinError(f"{target!r} is not a path to a record or file in this book")
        target = normalize_path(target)
        if card_id_of(target) and card_id_of(target)[0] == card_id:
            raise JoinError("a card cannot be attached to its own record")
        with self.staging.stage_lock(archive, book):
            rec = self._unlocked(archive, book, card_id)
            held = self._target(archive, book, target)
            rec["attached"] = {"path": target}      # a path in this book (L1): its local address is made when shown
            if ipfs is None and held.get("ipfs"):
                ipfs = self._held_cids(held["ipfs"], target)
            if original_url is None and held.get("original_url"):
                try:
                    original_url = check_original_url(held["original_url"]) if isinstance(
                        held["original_url"], str) else check_original_url("")
                except JoinError as e:
                    raise JoinError(f"{target}'s own original_url cannot be used: {e}. Give the original URL "
                                    "here instead") from None
            if redirect_to is None and (rec.get("redirect") or {}).get("to") == "upload":
                redirect_to = "ipfs" if (ipfs or rec.get("ipfs")) else ("original_url" if (original_url or
                                                                       rec.get("original_url")) else None)
            self._apply(rec, redirect_to=redirect_to, original_url=original_url, ipfs=ipfs)
            self.staging.edit_record(archive, book, self._rec_path(rec), rec)
        return self._view(rec, staged=True, archive=archive, book=book)

    def lock(self, archive: str, book: str, card_id: str) -> dict:
        """Stage the card's FINAL record. It must hold something to point at (a CID or an original URL); a scan
        then goes to `redirect.to`, never to an upload again, and the QR carries `#cid=…&url=…`. Nothing about
        the card can be staged after this; pushing the lock is the person's word, like every push."""
        card_id = normalize_id(card_id)
        with self.staging.stage_lock(archive, book):
            rec = self._unlocked(archive, book, card_id)
            if not (rec.get("ipfs") or rec.get("original_url")):
                raise JoinError("a card is locked once it holds something: give it an IPFS CID or the original "
                                "URL first (upload into it, or attach a record)")
            if (rec.get("redirect") or {}).get("to") not in ("ipfs", "original_url"):
                rec["redirect"] = {"to": "ipfs" if rec.get("ipfs") else "original_url"}
            rec["locked"] = True
            rec["locked_at"] = _now()
            rec["state"] = "locked"
            rec.pop("qr", None)                     # derived when shown (L4), never stored
            self.staging.edit_record(archive, book, self._rec_path(rec), rec)
        return self._view(rec, staged=True, archive=archive, book=book)

    @staticmethod
    def _held_cids(value, target: str) -> str:
        """The target record's own `ipfs` (a CID, or a list of them) as the text `_apply` reads; anything else
        is refused naming where it came from."""
        cids = value if isinstance(value, list) else [value]
        if not cids or not all(isinstance(c, str) and _CID_RE.match(c) for c in cids):
            raise JoinError(f"{target}'s own ipfs field is not a list of IPFS CIDs, so it cannot fill the card. "
                            "Give the CID here instead")
        return " ".join(cids)

    def _unlocked(self, archive: str, book: str, card_id: str) -> dict:
        path, rec = self._read(archive, book, card_id)
        refuse_if_locked(self.staging, archive, book, path)     # anchored OR staged lock; fails closed
        if rec.get("locked"):
            raise JoinError(f"card {display_id(card_id)} is locked: its record is final and cannot be changed "
                            "or attached. Make a new card instead")
        return rec

    def _target(self, archive: str, book: str, target: str) -> dict:
        """The attach target, which must exist in the book as the next push would land it. A record gives its
        JSON (for its `ipfs` / `original_url`); a plain file gives {}."""
        if target.endswith(".yobj"):
            try:
                return self.staging.current_record(archive, book, target)
            except JoinError as e:
                raise JoinError(f"nothing to attach at {target}: {e}") from None
        kl, _ = self.staging._kl(archive, book)
        staged = None
        for a in kl.pending_log.actions:
            if a.path == target:
                staged = a.kind
        if staged == "add" or (staged is None and self.staging._exists_at_origin(kl, target)):
            return {}
        raise JoinError(f"nothing to attach at {target}: no record or file there in this book")

    @staticmethod
    def _apply(rec: dict, *, label: Optional[str] = None, redirect_to: Optional[str] = None,
               original_url: Optional[str] = None, ipfs: Optional[str] = None) -> None:
        if label is not None:
            label = label.strip()
            if not label or len(label) > 80 or any(ord(c) < 32 for c in label):
                raise JoinError("a card title is one line of 1 to 80 characters")
            rec["label"] = label
        if ipfs is not None:
            cids = [c for c in re.split(r"[\s,]+", ipfs.strip()) if c]
            bad = [c for c in cids if not _CID_RE.match(c)]
            if bad:
                raise JoinError(f"not an IPFS CID: {bad[0]!r} (expected Qm… or b…)")
            rec["ipfs"] = list(dict.fromkeys(cids))
        if original_url is not None:
            if original_url.strip():
                rec["original_url"] = check_original_url(original_url)
            else:
                rec.pop("original_url", None)
        if redirect_to is not None:
            if redirect_to not in REDIRECTS:
                raise JoinError(f"a scan goes to one of {', '.join(REDIRECTS)}")
            rec["redirect"] = {"to": redirect_to}
        to = (rec.get("redirect") or {}).get("to")
        if to == "ipfs" and not rec.get("ipfs"):
            raise JoinError("a scan cannot go to IPFS before the card holds a CID")
        if to == "original_url" and not rec.get("original_url"):
            raise JoinError("a scan cannot go to the original URL before the card has one")
        rec["state"] = "filled" if (rec.get("ipfs") or rec.get("original_url") or rec.get("attached")) else "open"

    # ------------------------------------------------------------------ read
    def get(self, archive: str, book: str, card_id: str) -> dict:
        card_id = normalize_id(card_id)
        path, rec = self._read(archive, book, card_id)
        return self._view(rec, staged=self._is_staged(archive, book, path), archive=archive, book=book)

    def list(self, archive: str, book: str) -> dict:
        """Every card in the book: the landed ones from the index, plus any staged here and not pushed yet.
        An index that does not answer is said, never shown as 'no cards'."""
        ids, error = {}, None                         # CARD_ID → its record path

        def folders(path: str) -> list:
            names, cursor = [], None
            while True:
                listing = self.browse.list_folder(archive, book, path, cursor=cursor, limit=500)
                names += [e.get("path", "").rstrip("/").rsplit("/", 1)[-1]
                          for e in listing.get("entries") or [] if e.get("is_folder")]
                cursor = listing.get("next_cursor")
                if not cursor:
                    return names
        try:
            for a in folders(ROOT + "/"):
                if _DIR_RE.match(a):                                     # a card made before the three levels
                    ids[a.upper()] = f"{legacy_dir(a)}/{RECORD}"
                elif _SHARD_RE.match(a):
                    for b in filter(_SHARD_RE.match, folders(f"{ROOT}/{a}/")):
                        for c in filter(_SHARD_RE.match, folders(f"{ROOT}/{a}/{b}/")):
                            ids[(a + b + c).upper()] = f"{card_dir(a + b + c)}/{RECORD}"
        except JoinError as e:
            if "not found" not in str(e).lower() and "404" not in str(e):
                error = str(e)
        staged = self._staged_ids(archive, book)
        try:
            channel = self._channel(archive, book)
        except JoinError:
            channel = None
        cards = []
        # one chain read for the whole list (staging.pinned_root): each card's record read would otherwise read the
        # book's root again — 8 cards took ~15 s on a slow node
        with self.staging.stage_lock(archive, book), self.staging.pinned_root(archive, book):
            for cid, path in sorted({**ids, **staged}.items()):
                try:
                    rec = self.staging.current_record(archive, book, path)
                except JoinError:
                    continue
                if rec.get("ytype") == YTYPE:
                    cards.append(self._view(rec, staged=cid in staged, archive=archive, book=book, channel=channel))
        cards.sort(key=lambda c: (c.get("created_at") or "", c["card_id"]), reverse=True)
        out = {"cards": cards, "where": self.where(archive, channel)}
        if error:
            out["error"] = error
        return out

    def qr_svg(self, archive: str, book: str, card_id: str) -> bytes:
        from .metarium import qr_svg
        qr = self.get(archive, book, card_id)["qr"]
        if not qr:
            raise JoinError("this card has no link to print yet: its archive's name or channel is not known here")
        return qr_svg(qr)

    def _staged_ids(self, archive: str, book: str) -> dict:
        """CARD_ID → record path of every card record staged here (either folder form)."""
        kl, _ = self.staging._kl(archive, book)
        out = {}
        for a in kl.pending_log.actions:
            found = card_id_of(a.path) if a.kind == "add" and a.path.endswith("/" + RECORD) else None
            if found and found[1] == a.path:
                out[found[0]] = a.path
        return out

    def _is_staged(self, archive: str, book: str, path: str) -> bool:
        from content.cascade import normalize_path
        kl, _ = self.staging._kl(archive, book)
        want = normalize_path(path)
        return any(a.path == want and a.kind == "add" for a in kl.pending_log.actions)

    def _genesis(self, archive: str) -> str:
        g = (self.books.join.join_response(archive) or {}).get("genesis")
        if not g:
            raise JoinError("this archive names no chain (genesis) in the room yet, so a card has no chain address")
        return g

    def _link(self, archive: str, book: str, rec: dict, channel: Optional[int] = None) -> Optional[str]:
        """The link a card's QR encodes: a pre-1.1.0 card's stored `permalink` (what is printed on it), else the
        permalink made now from its `uri` (L2: derived, never stored)."""
        if rec.get("permalink"):
            return rec["permalink"]
        try:
            ch = channel if channel is not None else self._channel(archive, book)
            return card_permalink(archive, ch, rec["card_id"])
        except JoinError:
            return None

    def _view(self, rec: dict, *, staged: bool, archive: str, book: str, channel: Optional[int] = None) -> dict:
        keep = ("card_id", "label", "uri", "folder", "state", "redirect", "ipfs", "original_url",
                "attached", "batch", "created_at", "locked_at")
        out = {k: rec[k] for k in keep if k in rec}
        link = self._link(archive, book, rec, channel)
        out["permalink"] = link
        out["locked"] = bool(rec.get("locked"))
        out["qr"] = qr_payload(rec, link) if link else None
        out["display_id"] = display_id(rec["card_id"])
        out["path"] = self._rec_path(rec)
        out["staged"] = staged
        return out
