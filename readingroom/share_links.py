"""Share a media list or item by a magic URL, and save it to your own mnembyte when its LICENSE allows
(docs/mnembyte-hosting-design.md §11c, docs/licenses.md "Hard requirements for the wiring ticket").

THE LINK. A `share_link` yObj in the OWNER's book names one media list or one media item (by path), the rights the
link offers (`stream` always; `save` when the owner says so), an optional expiry, and the SHA-256 of a secret. The
URL carries the secret, `/s/<archive>/<book>/<link_id>?k=<secret>`, and is shown ONCE: the secret is stored
nowhere. Creating and revoking a link are STAGED writes; the link opens only once its record is pushed (a link
staged and never pushed opens nothing), and a STAGED revoke (or delete) already refuses on this room. Opening it
renders the matching player, read-only, over the book AS PUSHED: nothing staged is ever shown through a link.

THE LICENSE CHECK (`licenses.may`) is called for every item the link shows (`stream`, as nobody in particular) and
for every item a visitor saves (`save`, as the visitor's own address). This module is the caller docs/licenses.md
holds to two requirements, and meets them here:

1. SOURCE: READ FROM THE LICENSOR'S BOOK. The original is the shared record itself, or, when that record is a copy
   (`copy_of.source_uri`), the record that URI names, read from ITS book as pushed. The license is resolved from
   where the original names it (a path in the original's book, or a metarium:// URI), as pushed. Each counts only
   when the verified signer of the newest commit that wrote it (`HistoryService.writer_of`, the ancestry index) is the license's
   licensor: a license filed by anyone else is no license (stream only), and an original filed by anyone else is
   no original (stream only). A copy's own `license_ref` is never read. The record in hand passed to `may()` is the
   prospective copy (the visitor's record, with its own uri), never the original, so a record never vouches for
   itself.
2. GRANTS: VERIFY AUTHORSHIP. Grants are read from `/licenses/grants/` in the visitor's book and in the original's
   book, as pushed, and one is passed to `may()` only when the verified signer of the newest commit that wrote it is
   the grant's own `from` address. A grant the holder filed themself, however correct its fields, never reaches
   `may()`.

Authorship comes from the book's signed commits; `writer` is injectable so a test (or a future signed-grant lane)
can supply it.

SAVING. Each item the license allows is copied into the visitor's chosen book: its bytes are read from the shared
book and staged as new file records, and a media item of the same kind is staged over them with
`copy_of {source_uri, license_ref, content_hash, saved_at, allowed_by, grant?, share_link}`. A shared list is saved
as a list of the same kind, order and view, holding the copies, with `copy_of` naming the original list. Items the
license refuses are not saved, and the answer says why for each. Nothing is pushed: the visitor reviews the batch
and pushes on their word. (Saving a stream-only item as a REFERENCE that plays from the source is not built yet.)

Paths (path-authority approval in the PR, and rows in .claude/skills/path-authority/SKILL.md):
    /share/links/<2>/<2>/<2>/<link_id>.yobj                   ID shard on the 16-hex link id (256 per level)
    /media/saved/<medium>/YYYY/MM/DD/<HHMM>-<slug>.yobj        date shard: one day's saves (+ their file records,
                                                               <HHMM>-<slug>--<file>.yobj, beside them)
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import tempfile
import threading
import time
import uuid as _uuid
from datetime import datetime, timezone
from typing import Callable, Optional

from . import licenses as L
from . import media_lists as ML
from .session import JoinError

LINK_ROOT = "/share/links/"
SAVED_ROOT = "/media/saved/"
LINK_YTYPE = "/ytypes/share_link/"
LINK_TYPE_VERSION = "1.0.0"
LINK_RIGHTS = ("stream", "save")
_LINK_ID = re.compile(r"^[0-9a-f]{16}$")
ITEM_PLAYER = {"audio_item": "audio", "video_item": "video", "gif_item": "gif", "image_item": "gallery"}
ITEM_MEDIUM = {v: k for k, v in ML.ITEM_KINDS.items()}
MAX_GRANTS = 2000            # grant records read per book for one check; past it, the rest are not read (said)
MAX_HOPS = 4                 # copy_of hops followed to reach an original
OPEN_TTL = 10.0              # seconds a link's reading is reused for its media requests


class ShareLinkError(JoinError):
    """A refusal with an HTTP status: 404 for a link that opens nothing, 403 for a right the link does not offer."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


NO_LINK = "this link opens nothing: it is wrong, or it was never pushed"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def link_path(link_id: str) -> str:
    if not _LINK_ID.match(link_id or ""):
        raise ShareLinkError(NO_LINK, 404)
    return f"{LINK_ROOT}{link_id[0:2]}/{link_id[2:4]}/{link_id[4:6]}/{link_id}.yobj"


def token_hash(secret: str) -> str:
    return hashlib.sha256(str(secret).encode("utf-8")).hexdigest()


def new_link() -> tuple:
    """(link_id, secret): 16 hex of public id, and a 32-byte url-safe secret."""
    return secrets.token_hex(8), secrets.token_urlsafe(32)


def saved_folder(medium: str, at: datetime) -> str:
    return f"{SAVED_ROOT}{medium}/{at:%Y/%m/%d}"


def _kuris(rec: dict) -> list:
    return [f.get("kuri") or "" for f in rec.get("files") or [] if isinstance(f, dict)]


def same_files(copy: dict, original: dict) -> bool:
    """Does `copy` name exactly the original's files: the same content hash (present), the same file addresses in
    the same order (all present)? Cheap, and only true for a record over the very same stored bytes: an address is
    the store's, so the same bytes uploaded again have another one (`ShareLinkService.same_bytes` compares those)."""
    ch = original.get("content_hash")
    ks = _kuris(original)
    return bool(ch) and copy.get("content_hash") == ch and bool(ks) and all(ks) and _kuris(copy) == ks


def _type(rec) -> str:
    return ML.type_name((rec or {}).get("ytype")) if isinstance(rec, dict) else ""


class ShareLinkService:
    def __init__(self, staging, media_lists, browse, metarium, history, books,
                 writer: Optional[Callable[[str, str, str], str]] = None):
        self.staging, self.media, self.browse = staging, media_lists, browse
        self.metarium, self.history, self.books = metarium, history, books
        self._writer_fn = writer
        self._open_cache: dict = {}
        self._digests: dict = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- reads
    def pushed(self, archive: str, book: str, path: str) -> Optional[dict]:
        """The record at `path` as the book holds it NOW (the last push); None when absent."""
        return ML.read_origin(self.staging, archive, book, path)

    def writer(self, archive: str, book: str, path: str) -> str:
        """The VERIFIED signer of the newest commit that wrote `path` (added or modified it), or "" when unknown."""
        if self._writer_fn is not None:
            return self._writer_fn(archive, book, path) or ""
        try:
            # the ancestry index (history.writer_of): a lookup, so a busy book never outgrows a walk from its head
            got = self.history.writer_of(archive, book, path)
        except JoinError:
            return ""
        return got.get("signer") or "" if got.get("known") else ""

    def uri(self, archive: str, book: str, path: str) -> str:
        return self.metarium.link_for(archive, book, path)["uri"]

    def _where(self, uri: str) -> Optional[tuple]:
        """(archive, book, path) a metarium:// URI names, in a book this room holds a key for; None otherwise."""
        from .conversation import ConversationError, parse_uri
        try:
            p = parse_uri(uri)
            loc = self.metarium.locate(p["genesis"], p["channel"])
        except (ConversationError, JoinError):
            return None
        return loc["archive"], loc["book"], p["path"]

    def _digest(self, archive: str, book: str, kuri: str) -> str:
        """SHA-256 of the plaintext bytes at `kuri` in a book (an address names fixed bytes: cached)."""
        key = (archive, book, kuri)
        if key in self._digests:
            return self._digests[key]
        from .browse import ChunkedMedia
        data, _ = self.browse.read_kuri_bytes(archive, book, kuri)
        h = hashlib.sha256()
        for chunk in (data.iter_all() if isinstance(data, ChunkedMedia) else (bytes(data),)):
            h.update(chunk)
        if len(self._digests) > 4096:
            self._digests.clear()
        self._digests[key] = h.hexdigest()
        return self._digests[key]

    def same_bytes(self, copy: dict, at: tuple, original: dict, where: tuple, *, deep: bool) -> bool:
        """Does the record shared at `at` hold the original's bytes? The same files (`same_files`) say yes at once;
        otherwise, when `deep`, each file's plaintext is read from both books and compared (a save pays this, once
        per file). Not deep, other addresses are not the original's."""
        if same_files(copy, original):
            return True
        if not deep:
            return False
        a, b = _kuris(copy), _kuris(original)
        if not a or len(a) != len(b) or not all(a) or not all(b):
            return False
        try:
            return all(self._digest(at[0], at[1], x) == self._digest(where[0], where[1], y) for x, y in zip(a, b))
        except JoinError:
            return False

    # ---------------------------------------------------------------- the owner's side: make, revoke, list
    def _target(self, archive: str, book: str, path: str, rec: Optional[dict]) -> dict:
        """What a link to `path` opens: {path, ytype, label, player}. Refuses a record no player opens."""
        if rec is None:
            raise ShareLinkError(f"{path} is not in this book", 404)
        name = _type(rec)
        read = lambda p: ML.read_next(self.staging, archive, book, p)      # noqa: E731
        kind = ML.list_kind_of(rec, read)
        if kind:
            player = ML.LIST_KINDS.get(kind, (None, None, None))[2]
            if not player or rec.get("ytype") != f"/ytypes/{kind}/":
                raise ShareLinkError(f"{path} is {ML._a(kind)}, and no player opens it yet: share an audio or video "
                                     "playlist, a GIF playlist or an image gallery, or one item")
        elif name in ITEM_PLAYER and rec.get("ytype") == f"/ytypes/{name}/":
            player = ITEM_PLAYER[name]
        else:
            raise ShareLinkError(f"{path} is {ML._a(name or 'record with no type')}; a share link opens one media "
                                 "list or one media item")
        return {"path": path, "ytype": rec["ytype"], "label": str(rec.get("title") or rec.get("label") or "")[:200],
                "player": player}

    def create(self, archive: str, book: str, path: str, *, rights=("stream",), expires_at=None,
               note: str = "") -> dict:
        """Stage a share link for the list or item at `path`. Returns the URL with its secret, ONCE."""
        asked = set(rights or ("stream",))
        bad = sorted(asked - set(LINK_RIGHTS))
        rights = [r for r in LINK_RIGHTS if r in asked]
        if bad or "stream" not in rights:
            raise ShareLinkError("a share link offers stream, and save when you choose; " +
                                 (f"not {', '.join(bad)}" if bad else "stream is always one of them"))
        at = _now()
        exp = None
        if expires_at not in (None, ""):
            try:
                exp = L._parse(expires_at)
            except L.LicenseError as e:
                raise ShareLinkError(str(e)) from None
            if exp <= at:
                raise ShareLinkError("the expiry is in the past; leave it empty for a link that lasts until revoked")
        note = (note or "").strip()
        if len(note) > 200 or any(ord(c) < 32 for c in note):
            raise ShareLinkError("a link's note is at most 200 characters, no control characters")
        if not (path or "").startswith("/") or not path.endswith(".yobj"):
            raise ShareLinkError("share a record by its path (/….yobj)")
        link_id, secret = new_link()
        lp = link_path(link_id)
        with self.staging.stage_lock(archive, book):
            target = self._target(archive, book, path, ML.read_next(self.staging, archive, book, path))
            try:
                target["uri"] = self.uri(archive, book, path)
            except JoinError:
                pass
            rec = {"ytype": LINK_YTYPE, "ytype_label": "Share link", "ytype_version": LINK_TYPE_VERSION,
                   "name": link_id, "label": f"Share link: {target['label'] or path.rsplit('/', 1)[-1]}"[:200],
                   "description": f"a magic URL for {path} ({', '.join(rights)}); the secret is not stored",
                   "uuid": str(_uuid.uuid4()),
                   "graph": [ML._edge("rel:references", target["ytype"], "", path, target["label"])],
                   "link_id": link_id, "token_sha256": token_hash(secret), "target": target, "rights": rights,
                   "created_at": _iso(at)}
            if exp is not None:
                rec["expires_at"] = _iso(exp)
            if note:
                rec["note"] = note
            from .bookmark import type_doc
            from .card import ensure_local_type
            typed = ensure_local_type(self.staging, archive, book, "share_link", type_doc("share_link"))
            try:
                staged = self.staging.edit_record(archive, book, lp, rec)
            except Exception:
                if typed:
                    self.staging.unstage(archive, book, typed)
                raise
        return {"path": lp, "link_id": link_id, "secret": secret, "url": share_url(archive, book, link_id, secret),
                "rights": rights, "expires_at": rec.get("expires_at"), "target": target,
                "type_docs_staged": [typed] if typed else [], "staged": staged,
                "note": "STAGED: the link opens once you push this batch. The URL is shown once; the secret is "
                        "stored nowhere — revoke and make a new link if it is lost."}

    def revoke(self, archive: str, book: str, link_id: str) -> dict:
        lp = link_path(link_id)
        with self.staging.stage_lock(archive, book):
            rec = ML.read_next(self.staging, archive, book, lp)
            if not isinstance(rec, dict) or _type(rec) != "share_link":
                raise ShareLinkError(f"there is no share link {link_id} in this book", 404)
            if rec.get("revoked_at"):
                return {"path": lp, "link_id": link_id, "revoked_at": rec["revoked_at"], "staged": None,
                        "note": "already revoked"}
            rec = {**rec, "revoked_at": _iso(_now())}
            staged = self.staging.edit_record(archive, book, lp, rec)
        with self._lock:
            self._open_cache.clear()
        return {"path": lp, "link_id": link_id, "revoked_at": rec["revoked_at"], "staged": staged,
                "note": "STAGED: this room already refuses the link; push so every reader of the book sees it revoked"}

    def links(self, archive: str, book: str, limit: int = 500) -> dict:
        """The book's share links as the next push lands them (no secrets: there are none to show)."""
        out, todo = [], [LINK_ROOT]
        while todo and len(out) < limit:
            folder = todo.pop(0)
            try:
                entries = self.media._list_folder(archive, book, folder) if self.browse is not None else []
            except JoinError:
                entries = []
            for e in entries:
                p = e.get("path") or ""
                if e.get("is_folder"):
                    todo.append(p if p.endswith("/") else p + "/")
                elif p.endswith(".yobj"):
                    rec = ML.read_next(self.staging, archive, book, p)
                    if isinstance(rec, dict) and _type(rec) == "share_link":
                        out.append({k: rec.get(k) for k in ("link_id", "target", "rights", "created_at",
                                                             "expires_at", "revoked_at", "note")} | {"path": p})
        return {"links": out}

    # ---------------------------------------------------------------- the visitor's side: open a link
    def resolve_link(self, archive: str, book: str, link_id: str, secret: str) -> dict:
        """The link record, when the URL's secret opens it and it is live. 404 for anything that opens nothing
        (the same words for a wrong secret and a missing link); 410 for a revoked or expired one."""
        lp = link_path(link_id)
        try:
            rec = self.pushed(archive, book, lp)
        except JoinError:
            rec = None
        if (not isinstance(rec, dict) or _type(rec) != "share_link" or rec.get("link_id") != link_id
                or not isinstance(rec.get("token_sha256"), str)
                or not hmac.compare_digest(rec["token_sha256"], token_hash(secret or ""))):
            raise ShareLinkError(NO_LINK, 404)
        try:
            nxt = ML.read_next(self.staging, archive, book, lp)
        except JoinError:
            nxt = None
        if rec.get("revoked_at") or not isinstance(nxt, dict) or nxt.get("revoked_at"):
            raise ShareLinkError("this link was revoked by its owner", 410)
        try:
            exp = L._parse(rec.get("expires_at"))
        except L.LicenseError:
            raise ShareLinkError(NO_LINK, 404) from None
        if exp is not None and _now() >= exp:
            raise ShareLinkError("this link has expired", 410)
        rights = rec.get("rights")
        if not isinstance(rights, list) or "stream" not in rights:
            raise ShareLinkError(NO_LINK, 404)
        target = rec.get("target") if isinstance(rec.get("target"), dict) else {}
        if not str(target.get("path") or "").startswith("/"):
            raise ShareLinkError(NO_LINK, 404)
        return {"path": lp, "record": rec, "rights": [r for r in LINK_RIGHTS if r in rights], "target": target}

    def open(self, archive: str, book: str, link_id: str, secret: str) -> dict:
        """The shared list (or the one item, as a list of one) as its player plays it, read from the book AS
        PUSHED. Each item is checked against its license for `stream`; an item the license refuses is listed with
        the reason and nothing to play."""
        link = self.resolve_link(archive, book, link_id, secret)
        tpath = link["target"]["path"]
        read = lambda p: self.pushed(archive, book, p)          # noqa: E731
        rec = read(tpath)
        if rec is None:
            raise ShareLinkError("what this link shares is no longer in the book", 410)
        try:
            target = self._target(archive, book, tpath, rec)
        except ShareLinkError as e:
            raise ShareLinkError(str(e), 410) from None
        player = target["player"]
        if _type(rec) in ITEM_PLAYER:
            info = self._item_info(tpath, rec, player)
        else:
            info = self.media.open(archive, book, tpath, player, read=read)
        for row in info["items"]:
            if row.get("error"):
                continue
            it = read(row["path"])
            d, _why = self.decide("", "stream", archive, book, row["path"], it)
            row["stream"] = {"allowed": bool(d), "by": d.by, "reason": d.reason}
            if not d:
                row["error"] = f"not playable: {d.reason}"
                row["files"] = []
                row.pop("cover", None)
        info["share"] = {"link_id": link_id, "rights": link["rights"], "save": "save" in link["rights"],
                         "expires_at": link["record"].get("expires_at"), "target": tpath}
        return info

    @staticmethod
    def _item_info(path: str, it: dict, player: str) -> dict:
        files = [f for f in it.get("files") or [] if isinstance(f, dict)]
        row = {"path": path, "title": it.get("title") or path.rsplit("/", 1)[-1], "creator": it.get("creator") or "",
               "duration": it.get("duration"), "license_ref": it.get("license_ref"),
               "files": [{"kuri": f.get("kuri") or "", "path": f.get("path") or "", "name": f.get("name") or "",
                          "mime_type": f.get("mime_type") or ""} for f in files]}
        if isinstance(it.get("cover"), dict):
            c = it["cover"]
            row["cover"] = {"kuri": c.get("kuri") or "", "path": c.get("path") or "", "mime_type": c.get("mime_type") or ""}
        return {"path": path, "kind": _type(it), "player": player, "label": it.get("title") or "",
                "view": {}, "item_ytype": it.get("ytype"), "items": [row]}

    def open_cached(self, archive: str, book: str, link_id: str, secret: str) -> dict:
        """`open` for a link's media requests (a video asks for many ranges). The LINK is checked on every request
        (secret, revoke on this room, expiry: local and cheap); only the reading of its items and their licenses
        is reused, for OPEN_TTL seconds. So a revoke pushed from ANOTHER room is seen here at the next read of the
        book, and a license change at most OPEN_TTL seconds late."""
        self.resolve_link(archive, book, link_id, secret)
        key = (archive, book, link_id, token_hash(secret or ""))
        now = time.monotonic()
        with self._lock:
            hit = self._open_cache.get(key)
            if hit and now - hit[0] < OPEN_TTL:
                return hit[1]
        info = self.open(archive, book, link_id, secret)
        with self._lock:
            if len(self._open_cache) > 256:
                self._open_cache.clear()
            self._open_cache[key] = (now, info)
        return info

    def media_allowed(self, archive: str, book: str, link_id: str, secret: str, kuri: str) -> bool:
        """Is `kuri` one of the files (or covers) of an item this link plays? Nothing else of the book is served."""
        if not kuri:
            return False
        info = self.open_cached(archive, book, link_id, secret)
        for row in info["items"]:
            if row.get("error"):
                continue
            if any(f.get("kuri") == kuri for f in row.get("files") or []):
                return True
            if (row.get("cover") or {}).get("kuri") == kuri:
                return True
        return False

    # ---------------------------------------------------------------- the license check, wired
    def original(self, archive: str, book: str, path: str, rec: Optional[dict]) -> tuple:
        """(original record with its `uri` and `path`, (archive, book, path) it was read from, why) — the record
        the licensor published, read from ITS book as pushed. A copy leads to the record its `copy_of.source_uri`
        names. (None, None, why) when it cannot be read here."""
        where, cur = (archive, book, path), rec
        for _ in range(MAX_HOPS):
            if not isinstance(cur, dict):
                return None, None, "the original cannot be read here"
            src = (cur.get("copy_of") or {}).get("source_uri") if isinstance(cur.get("copy_of"), dict) else None
            if not src:
                try:
                    u = self.uri(*where)
                except JoinError:
                    u = ""
                out = {**cur, "uri": u, "path": where[2]}
                ref = cur.get("license_ref")
                if isinstance(ref, str) and ref.startswith("/"):
                    # a path names a license in the original's OWN book: as a URI it is one name everywhere, the
                    # one a grant made under it carries (`license`), and the one a copy records
                    out["license_ref"] = self._safe_uri(where[0], where[1], ref) or ref
                return out, where, ""
            nxt = self._where(str(src))
            if nxt is None:
                return None, None, f"this is a copy, and its original ({src}) is in a book this room cannot read"
            try:
                cur = self.pushed(*nxt)
            except JoinError:
                cur = None
            where = nxt
        return None, None, "this copy's chain of sources is too long to follow"

    def resolver(self, archive: str, book: str) -> Callable[[str], Optional[dict]]:
        """license_ref → the license record, read AS PUSHED from where the original names it (a path in the
        original's book, or a metarium:// URI), and only when the license's licensor wrote it (verified)."""
        def resolve(ref: str) -> Optional[dict]:
            ref = str(ref or "")
            if ref.startswith("metarium://"):
                where = self._where(ref)
            elif ref.startswith("/"):
                where = (archive, book, ref)
            else:
                where = None
            if where is None:
                return None
            lic = self.pushed(*where)
            if not isinstance(lic, dict):
                return None
            # a license counts when its licensor wrote it; a store_price (a store-sale grant's `sold_in`, which
            # may() reads through this same resolver) when its creator did
            author = L._address(lic.get("creator") if lic.get("ytype") == L.STORE_PRICE_YTYPE
                                else lic.get("licensor"))
            if not author or self.writer(*where) != author:
                return None
            return lic
        return resolve

    def store_prices_book(self, archive: str, book: str):
        """The licensor's book as a store_prices.LicensorBook: each store_price in a store's folder AS PUSHED, with
        the VERIFIED signer of the newest write that carries it (docs/licenses.md, hard requirement 3)."""
        from .store_prices import LicensorBook, store_price_folder

        def read(store: str):
            out = []
            for e in self.media._list_folder(archive, book, store_price_folder(store)) if self.browse else []:
                path = e.get("path") or ""
                if e.get("is_folder") or not path.endswith(".yobj"):
                    continue
                rec = self.pushed(archive, book, path)
                if not isinstance(rec, dict):
                    continue
                # who wrote it and in which commit, from the book's ancestry index
                try:
                    w = self.history.writer_of(archive, book, path)
                except JoinError:
                    w = {}
                writer = self.writer(archive, book, path)
                out.append((self.uri(archive, book, path), rec, writer, w.get("commit") or ""))
            return out

        def version(uri: str, uuid: str, commit: str):
            """That uuid's record AS `commit` WROTE IT, the commit in this book's history and verifiably signed."""
            where = self._where(uri)
            if where is None or where[:2] != (archive, book):
                return None
            try:
                got = self.history.version_at(archive, book, where[2], uuid, commit)
            except JoinError:
                return None
            return (got["record"], got["signer"]) if got.get("known") else None
        return LicensorBook(read, version)

    def grants(self, identity: str, books: list, *, item_uri: str, content_hash: str,
               cache: Optional[dict] = None) -> tuple:
        """(grants whose authorship by their grantor is VERIFIED, notes). Read from /licenses/grants/ of each book
        as pushed; a grant counts only when the verified signer of the newest commit that wrote it is its own
        `from` address. Only grants to `identity` for this item (by uri or content hash) are looked at."""
        out, notes, seen = [], [], set()
        if not identity:
            return out, notes
        cache = {} if cache is None else cache
        for archive, book in books:
            if (archive, book) in seen:
                continue
            seen.add((archive, book))
            key = (identity, archive, book)
            if key not in cache:
                cache[key] = self._grants_in(identity, archive, book)
            held, book_notes = cache[key]
            notes += book_notes
            for g in held:
                it = g.get("item") if isinstance(g.get("item"), dict) else {}
                if (item_uri and it.get("uri") == item_uri) or (content_hash and it.get("content_hash") == content_hash):
                    out.append(g)
        return out, notes

    def _grants_in(self, identity: str, archive: str, book: str) -> tuple:
        """(every grant to `identity` in this book whose authorship by its grantor is VERIFIED, notes). Read once
        per save (`grants(cache=…)`), however many items it checks."""
        out, notes, read, todo = [], [], 0, ["/licenses/grants/"]
        while todo:
            folder = todo.pop(0)
            try:
                entries = self.media._list_folder(archive, book, folder) if self.browse is not None else []
            except JoinError:
                entries = []
            for e in entries:
                p = e.get("path") or ""
                if e.get("is_folder"):
                    todo.append(p if p.endswith("/") else p + "/")
                    continue
                if not p.endswith(".yobj"):
                    continue
                if read >= MAX_GRANTS:
                    notes.append(f"more than {MAX_GRANTS} grants in {book}: the rest were not read")
                    return out, notes
                read += 1
                try:
                    g = self.pushed(archive, book, p)
                except JoinError:
                    continue
                if not isinstance(g, dict) or _type(g) != "license_grant" or L._address(g.get("to")) != identity:
                    continue
                grantor = L._address(g.get("from"))
                if not grantor or self.writer(archive, book, p) != grantor:
                    notes.append(f"a grant at {p} was not written by its grantor, so it does not count")
                    continue
                try:
                    g = {**g, "_uri": self.uri(archive, book, p)}
                except JoinError:
                    g = {**g, "_uri": ""}
                out.append(g)
        return out, notes

    def decide(self, identity: str, right: str, archive: str, book: str, path: str, rec: Optional[dict], *,
               in_hand_uri: str = "", grant_books: tuple = (), now=None, grant_cache: Optional[dict] = None,
               deep: bool = False) -> tuple:
        """may(identity, right) on the record shared at (archive, book, path), with the source, the license and the
        grants read as the requirements say. Returns (Decision, context).

        A COPY IS ONLY ITS ORIGINAL WHEN IT HOLDS THE ORIGINAL'S BYTES: `copy_of` is written by the holder, so a
        record that names an original but does not hold its bytes (the same files; or, with `deep`, as a save
        asks, the same plaintext read from both books) is checked against nothing (stream only). An original that names no content hash cannot be matched to anything, so it too is
        stream only. (And a save copies the ORIGINAL's bytes, from the original's book: `_copy_item`.)"""
        rec = rec if isinstance(rec, dict) else {}
        original, where, why = self.original(archive, book, path, rec)
        ctx: dict = {"original": original, "where": where, "why": why, "notes": []}
        resolve = self.resolver(where[0], where[1]) if where else None
        source = original
        if (original is not None and where != (archive, book, path)
                and not self.same_bytes(rec, (archive, book, path), original, where, deep=deep)):
            source, original, resolve = None, None, None
            ctx["original"], ctx["where"], where = None, None, None
            ctx["why"] = "this copy does not hold its original's bytes"
        if original is not None and not original.get("content_hash"):
            source, ctx["why"] = None, "the original names no content hash, so it cannot be matched"
        if original is not None and original.get("license_ref") and resolve is not None:
            lic = resolve(original["license_ref"])
            ctx["license"] = lic
            if lic is not None and self.writer(*where) != L._address(lic.get("licensor")):
                source, ctx["why"] = None, "the original was not written by its license's licensor"
        # the record in hand: what the visitor gets (a transport or a saved copy), never the original itself
        in_hand = {"uri": in_hand_uri, "content_hash": rec.get("content_hash") or ""}
        if "non_distributable" in rec:
            in_hand["non_distributable"] = rec["non_distributable"]
        item_uri = (original or {}).get("uri") or ""
        chash = str((original or {}).get("content_hash") or "") if source is not None else ""
        books = list(grant_books) + ([(where[0], where[1])] if where else [])
        grants, notes = (self.grants(identity, books, item_uri=item_uri, content_hash=chash, cache=grant_cache)
                         if identity and source is not None else ([], []))
        ctx["notes"] += notes
        ctx["grants_passed"] = grants
        try:
            holder = self.writer(archive, book, path)
        except JoinError:
            holder = ""
        # store prices are read from the book that holds the original, by their verified writer (requirement 3)
        store_prices = self.store_prices_book(where[0], where[1]) if where else None
        d = L.may(identity, right, in_hand, source=source, item_uri=item_uri, resolve=resolve, grants=grants,
                  holder=holder, now=now, store_prices=store_prices)
        if source is None and ctx["why"] and d.by in ("default", "refused"):
            d = L.Decision(d.allowed, d.right, d.by, f"{ctx['why']}: stream only" +
                           ("" if d.allowed else f", so {right} is not allowed"), d.grant)
        return d, ctx

    # ---------------------------------------------------------------- the visitor's side: save
    def save(self, dest_archive: str, dest_book: str, archive: str, book: str, link_id: str, secret: str) -> dict:
        """Save what the link shares into the visitor's own book (dest), item by item as each license allows.
        Stages only; returns what was staged and, for each item not saved, why."""
        link = self.resolve_link(archive, book, link_id, secret)
        if "save" not in link["rights"]:
            raise ShareLinkError("this link offers streaming only; its owner did not offer saving", 403)
        identity = self.books.join.address(dest_archive) or ""
        if not identity:
            raise ShareLinkError(f"there is no identity on {dest_archive} to save as")
        tpath = link["target"]["path"]
        read = lambda p: self.pushed(archive, book, p)          # noqa: E731
        rec = read(tpath)
        if rec is None:
            raise ShareLinkError("what this link shares is no longer in the book", 410)
        self._target(archive, book, tpath, rec)
        is_list = _type(rec) not in ITEM_PLAYER
        refs = [(r.get("yobj"), r) for r in rec.get("items") or [] if isinstance(r, dict)] if is_list else [(tpath, {})]
        link_uri = ""
        try:
            link_uri = self.uri(archive, book, link["path"])
        except JoinError:
            pass
        at = _now()
        saved, refused, staged_paths = [], [], []
        grant_cache: dict = {}                       # each book's grants are read once for the whole save
        for p, _ref in refs:
            it = read(p) if isinstance(p, str) and p.startswith("/") else None
            if not isinstance(it, dict) or _type(it) not in ITEM_PLAYER:
                refused.append({"path": p, "reason": "this item is no longer in the book (or is not a media item)"})
                continue
            d, ctx = self.decide(identity, "save", archive, book, p, it, grant_books=((dest_archive, dest_book),),
                                 in_hand_uri=self._dest_uri(dest_archive, dest_book, it, at), grant_cache=grant_cache,
                                 deep=True)
            if not d:
                refused.append({"path": p, "title": it.get("title"), "reason": d.reason, "by": d.by,
                                "notes": ctx["notes"]})
                continue
            try:
                out = self._copy_item(dest_archive, dest_book, ctx, d, at, link_uri)
            except JoinError as e:
                refused.append({"path": p, "title": it.get("title"), "reason": f"could not be copied: {e}"})
                continue
            saved.append({"from": p, "path": out["path"], "title": it.get("title"), "allowed_by": d.by,
                          "reason": d.reason})
            staged_paths += out["staged_paths"]
        list_copy = None
        if is_list and saved:
            kind = ML.type_name(rec.get("ytype"))
            try:
                lu = self.uri(archive, book, tpath)
            except JoinError:
                lu = ""
            view = rec.get("view") if isinstance(rec.get("view"), dict) else {}
            layout = view.get("layout") or ""
            if layout not in ML.LIST_KINDS[kind][4]:
                layout = ""
            extra: dict = {}
            if lu:
                extra["copy_of"] = {"source_uri": lu, "saved_at": _iso(at), **({"share_link": link_uri} if link_uri else {})}
            if view:
                extra["view"] = {**view, "layout": layout or ML.LIST_KINDS[kind][4][0]}
            made = self.media.create_list(
                dest_archive, dest_book, kind, str(rec.get("label") or "Saved list")[:80], layout=layout,
                items=[s["path"] for s in saved], free_name=True, extra=extra)
            list_copy = made["path"]
            staged_paths += made.get("type_docs_staged", []) + [made["path"]]
        return {"dest": {"archive": dest_archive, "book": dest_book}, "identity": identity, "saved": saved,
                "refused": refused, "list": list_copy, "staged_paths": staged_paths,
                "note": ("STAGED, not pushed: review the batch, then push on your word." if saved else
                         "nothing was saved")}

    def _dest_uri(self, dest_archive: str, dest_book: str, it: dict, at: datetime) -> str:
        """The uri the copy will have in the visitor's book: the record in hand for the save check."""
        medium = ITEM_MEDIUM.get(_type(it), "image")
        try:
            p = ML.item_path(medium, str(it.get("title") or "item"), at, SAVED_ROOT)
            return self.uri(dest_archive, dest_book, p)
        except JoinError:
            return f"metarium://unplaced/{dest_book}{SAVED_ROOT}"

    def _copy_item(self, dest_archive: str, dest_book: str, ctx: dict, d, at: datetime, link_uri: str) -> dict:
        """Copy the ORIGINAL (the record the license check was about) into the visitor's book: its bytes are read
        from the ORIGINAL's book by the original's own file addresses, never from the record that was shared, and
        each file read must be the bytes its address names. The copy's `copy_of` therefore describes exactly what
        was copied."""
        from .browse import ChunkedMedia
        original, where = ctx.get("original"), ctx.get("where")
        if not isinstance(original, dict) or not where:
            raise JoinError("there is no original to copy")
        archive, book, path = where
        it = original
        if _type(it) not in ITEM_MEDIUM:
            raise JoinError(f"the original {path} is not a media item")
        medium = ITEM_MEDIUM[_type(it)]
        title = str(it.get("title") or "item")
        folder = saved_folder(medium, at)
        stem = f"{at:%H%M}-{ML.slug(title)}"
        uploaded: list = []
        try:
            for n, f in enumerate([f for f in it.get("files") or [] if isinstance(f, dict)]):
                kuri = f.get("kuri") or ""
                if not kuri:
                    raise JoinError(f"file {n + 1} of {path} names no content address")
                data, _ctype = self.browse.read_kuri_bytes(archive, book, kuri, name_hint=f.get("name") or "")
                fname = os.path.basename(str(f.get("name") or f"file-{n + 1}")) or f"file-{n + 1}"
                if "." not in fname:
                    import mimetypes
                    fname += mimetypes.guess_extension(f.get("mime_type") or "") or ""
                name = f"{stem}--{fname}"
                if isinstance(data, ChunkedMedia):
                    with tempfile.NamedTemporaryFile(delete=False) as tmp:
                        for chunk in data.iter_all():
                            tmp.write(chunk)
                    try:
                        up = self.staging.upload_file(dest_archive, dest_book, folder, name, tmp.name)
                    finally:
                        os.unlink(tmp.name)
                else:
                    up = self.staging.upload(dest_archive, dest_book, folder, name, data)
                uploaded.append(up["paths"][0])
            if not uploaded:
                raise JoinError(f"{path} has no files to copy")
            lic_uri = None
            ref = original.get("license_ref")
            if ref and where:
                lic_uri = ref if str(ref).startswith("metarium://") else self._safe_uri(where[0], where[1], ref)
            copy_of = {"source_uri": original.get("uri") or "", "license_ref": lic_uri, "saved_at": _iso(at),
                       "allowed_by": d.by}
            if original.get("content_hash"):
                copy_of["content_hash"] = original["content_hash"]
            if d.grant and d.grant.get("_uri"):
                copy_of["grant"] = d.grant["_uri"]
            if link_uri:
                copy_of["share_link"] = link_uri
            if not copy_of["source_uri"]:
                raise JoinError("the original has no metarium:// URI to record as the copy's source")
            made = self.media.create_item(dest_archive, dest_book, medium, title, uploaded,
                                          creator=str(it.get("creator") or ""), license_ref=lic_uri,
                                          root=SAVED_ROOT, extra={"copy_of": copy_of}, at=at)
        except Exception:
            for p in reversed(uploaded):
                try:
                    self.staging.unstage(dest_archive, dest_book, p)
                except JoinError:
                    pass
            raise
        return {"path": made["path"], "staged_paths": uploaded + made.get("type_docs_staged", []) + [made["path"]]}

    def _safe_uri(self, archive: str, book: str, path: str) -> Optional[str]:
        try:
            return self.uri(archive, book, path)
        except JoinError:
            return None


_SECRET_IN_URL = re.compile(r"([?&]k=)[^&\s\"]*")


def redact(text: str) -> str:
    """A URL (or a log line) with a share link's secret (`k=`) replaced by `REDACTED`."""
    return _SECRET_IN_URL.sub(r"\1REDACTED", text) if isinstance(text, str) else text


class RedactSecrets:
    """A logging filter for uvicorn's access log: a share link's secret travels in the URL's `k=`, and the access
    log would keep it. The line is logged with the secret replaced."""

    def filter(self, record) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        return True


def install_log_redaction() -> None:
    """Add RedactSecrets to uvicorn's access logger, once (uvicorn's own logging config keeps a logger's filters)."""
    import logging
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactSecrets) for f in lg.filters):
        lg.addFilter(RedactSecrets())


def share_url(archive: str, book: str, link_id: str, secret: str) -> str:
    from urllib.parse import quote
    return f"/s/{quote(archive, safe='')}/{quote(book, safe='')}/{link_id}?k={quote(secret, safe='')}"
