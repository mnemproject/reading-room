"""Browse: the dropbox surface — folder listings from the index, record/media reads
through the shallow worktree (the ONE place bytes are unsealed for the browser).

Listings come from the index's own listing API (`GET /books/{b}/list` — keyset-paginated,
the projection every mnem read surface queries). NOTE: this rides the index's accept-both
UNSIGNED legacy listing lane; a deployment that sets require_list_auth will 403 it — the
signed listing lane is a later build. Leaf bytes come from
`KilaiLocal.read_shallow` (O(depth) at origin's live anchored root, unsealed with the book
key the operator holds). The media route adds what the gateway deliberately does not carry:
a per-file content type, HTTP Range (video seeking needs 206s), and a download disposition —
presentation concerns, on one localhost origin.
"""
from __future__ import annotations

import json
import os
import mimetypes
from typing import Optional, Tuple, Union

from .books import BookService
# the media pieces live in the shared channel viewer (mnembyte-hosting-design §6b), and stay importable from here
from .channel_viewer.media import UNSATISFIABLE, ChunkedMedia, parse_range  # noqa: F401 — re-exported
from .channel_viewer.render import media_of_record
from .session import JoinError, _call

# an asciicast v2 terminal recording: leaves, drive links and downloads carry its type, and the viewer opens it
# as a terminal (ui/static/terminal.js)
mimetypes.add_type("application/x-asciicast", ".cast")


def _media_by_kuri(kl, kuri: str) -> Union[bytes, ChunkedMedia]:
    """The bytes at `kuri` — or, when `kuri` names a chunked blob's MANIFEST, a `ChunkedMedia` over it.
    `read_kuri` names a manifest (`ChunkedBlobError`) rather than reassembling it; that is the signal."""
    from content import chunked
    try:
        return kl.read_kuri(kuri)
    except chunked.ChunkedBlobError as e:
        media = ChunkedMedia(kl._archiver(), e.manifest, kl.origin.channel_id, kl.key)
        media.manifest_kuri = kuri            # which file this is, for the making record (making.py)
        return media


class BrowseService:
    def __init__(self, books: BookService):
        self.books = books

    def list_folder(self, archive: str, book: str, folder: str = "/",
                    cursor: Optional[str] = None, limit: int = 200) -> dict:
        import httpx
        params = {"folder": folder or "/", "limit": limit}
        if cursor:
            params["cursor"] = cursor
        try:
            r = self.books.index_listing(archive, book, "list", params)
        except (httpx.HTTPError, OSError) as e:
            raise JoinError(f"index unreachable: {type(e).__name__}") from e
        if r.status_code == 421:
            hint = (r.json() or {}).get("detail") or r.json()
            raise JoinError(f"this index does not serve {book} — it answered 421: {hint}")
        if r.status_code != 200:
            raise JoinError(f"the index refused the listing ({r.status_code}): {r.text[:200]}")
        try:
            page = r.json()
        except ValueError:
            page = None
        if not isinstance(page, dict) or not isinstance(page.get("entries"), list):     # never taken for an empty folder
            raise JoinError(f"the index's answer for {folder or '/'} is not a listing")
        return page

    def list_all(self, archive: str, book: str, folder: str, limit: int = 500) -> list:
        """Every entry of a folder, page after page. For a caller that takes the listing as the whole folder: delivered
        keys and messages lie in up to 256 shard folders a level, and one page is fewer. A page that fails fails it all,
        so a part is never taken for the whole."""
        out: list = []
        cursor, seen = None, set()
        while True:
            page = self.list_folder(archive, book, folder, cursor=cursor, limit=limit)
            out.extend(page.get("entries") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                return out
            if cursor in seen:
                raise JoinError(f"the index refused the listing of {folder}: it gave the same page twice")
            seen.add(cursor)

    def read_record(self, archive: str, book: str, path: str, kuri: Optional[str] = None) -> dict:
        """The record at `path`. With `kuri` — the leaf's address the INDEX listing already handed the
        caller — the read is store-only: no chain-root read, no tree walk. The index IS the path→kuri
        lookup (O(1) from its projection); re-deriving the same kuri by walking from the live root put the
        chain websocket on every record open, and a half-open socket then wedged the whole browser
        (2026-09-10). The walk stays as the fallback for a caller that holds a bare path."""
        kl, _ = self.books.worktree(archive, book)
        raw = _call(self._bytes_at_kuri, kl, kuri) if kuri else _call(self._leaf_bytes, kl, path)
        try:
            return json.loads(raw)
        except ValueError as e:
            raise JoinError(f"{path} is not a JSON record ({e}) — use the media route") from e

    @staticmethod
    def _leaf_bytes(kl, path: str) -> bytes:
        """The bytes behind a tree path, whether the leaf is SEALED or PUBLIC.

        NOT EVERY LEAF IN A KEYED BOOK IS SEALED WITH ITS KEY. Delivered envelopes — a curated discovery
        share, a custodian's reply in `/correspondence` — are PUBLIC leaves: cleartext JSON whose payload
        is sealed to the OPERATOR's X25519 key, precisely so the custodian can write into a book whose
        content key it does not hold. `read_shallow` unseals with the book key unconditionally, so on such
        a leaf it raised "cannot unseal … on channel N: content sealed under a different channel or read
        with the wrong per-book key" — a sentence that sent the reader to check a keyring that was right.
        The mailbox learned this first (`MailboxService._raw`); the browse read now applies the same rule.

        DISCRIMINATE BY PARSE, never by a leading byte: a sealed blob is `nonce || ciphertext` with a random
        12-byte nonce, so ~0.8% of sealed leaves begin with `{`. A parse either yields JSON or it does not;
        what does not parse is unsealed. And the CONTENT kuri is read in both branches — a source-bearing
        leaf is a cleartext wrapper naming the sealed bytes elsewhere."""
        from content import navigate
        root = kl._origin_root()
        if not root:
            raise navigate.NotInTree("origin book is empty (nothing anchored yet)")
        store = kl._proxy_store()
        return BrowseService._bytes_at_kuri(kl, navigate.resolve(store, root, path))

    @staticmethod
    def _bytes_at_kuri(kl, leaf_kuri: str, raw: Optional[bytes] = None) -> bytes:
        """The bytes behind a LEAF kuri (from the index listing or a resolved path), in ONE store read:
        the leaf's bytes (or `raw`, when a batch already fetched them) decide whether it is a cleartext
        source-bearing wrapper — then its content is read once — and the bytes in hand are parsed or
        unsealed in place. The earlier shape read the same kuri three times (to find the content kuri,
        to read it, and again inside `retrieve`); cache hits made it free, not tidy."""
        from content.archiver import _context
        from content.crypto import DecryptionError, unseal
        store = kl._proxy_store()
        raw = bytes(store.get(leaf_kuri)) if raw is None else bytes(raw)
        content_kuri = kl._content_kuri(store, leaf_kuri, raw=raw)
        if content_kuri != leaf_kuri:
            raw = bytes(store.get(content_kuri))
        try:
            json.loads(raw)
            return raw
        except (ValueError, UnicodeDecodeError):
            pass
        try:
            return unseal(raw, kl.key, context=_context(kl.origin.channel_id))
        except DecryptionError as e:
            raise DecryptionError(f"cannot unseal {content_kuri} on channel {kl.origin.channel_id}: the blob "
                                  f"is present but the content key or the channel context does not match "
                                  f"what sealed it") from e

    def read_records(self, archive: str, book: str, kuris: list) -> dict:
        """MANY records by their listing kuris in one batch — the folder's records for the tiles' thumbnails
        and the link picker. `store.read_batch` collapses the misses into ONE gateway round trip (the
        book-grant batch, `CachingProxyBackend.read_batch`); anything it did not serve is read singly.
        Returns `{"records": {kuri: record}, "errors": {kuri: why}}` — one bad leaf never fails the folder.

        THEN WARMS THE THUMBNAILS: every record's `thumbnail.ypath` names a blob in this book by address,
        and the browser is about to ask for each one as an <img>. One more batch here, in the background,
        puts them in the local cache so those requests are cache hits instead of one mint + one GET each
        (the per-object signed fetch is the real cost of a cold folder: 1.5–2.5 s per object, measured)."""
        import threading
        from content.files import parse_ypath
        kl, _ = self.books.worktree(archive, book)
        store = kl._proxy_store()
        wanted = [k for k in dict.fromkeys(kuris) if k and k.startswith("blake3://")]
        fetched = _call(store.read_batch, wanted) if wanted else {}
        records: dict = {}
        errors: dict = {}
        thumbs: list = []
        for k in wanted:
            try:
                raw = self._bytes_at_kuri(kl, k, fetched.get(k))
                rec = json.loads(raw)
                if not isinstance(rec, dict):
                    raise ValueError("not a JSON object")
                records[k] = rec
                yp = (rec.get("thumbnail") or {}).get("ypath")
                if yp:
                    try:
                        b, tk = parse_ypath(yp)
                        if b == book and not store.backend.cache.exists(tk) if hasattr(store.backend, "cache") else b == book:
                            thumbs.append(tk)
                    except (ValueError, TypeError):
                        pass
            except Exception as e:  # noqa: BLE001 — per-leaf: a sealed-elsewhere or non-record leaf is reported, not fatal
                errors[k] = f"{type(e).__name__}: {e}"
        if thumbs:
            def warm():
                try:
                    store.read_batch(thumbs)     # write-through into the local cache; best effort
                except Exception:  # noqa: BLE001 — a warm-up must never surface
                    pass
            threading.Thread(target=warm, name="rr-thumb-warm", daemon=True).start()
        return {"records": records, "errors": errors, "thumbnails_warming": len(thumbs)}

    def read_yobj(self, archive: str, book: str, kuri: str) -> dict:
        """The RAW stored object behind a listing entry, by content address — a folder's list
        yObj, a record, or a leaf's wrapper. The listing names all three the same way (a kuri),
        so `read_kuri` (a shallow read of ANY stored object, unsealed with the book key) serves
        all three and the caller never has to know which it asked for.

        A payload that is not JSON is an ANSWER, not a failure: the store holds bytes as
        readily as records, and refusing them would hide the very object the operator asked to
        see. `is_json` false + `record` None lets the panel say "binary content" instead."""
        kl, _ = self.books.worktree(archive, book)
        data = _call(self._stored_bytes, kl, kuri)
        try:
            record, is_json = json.loads(data), True
        except ValueError:
            record, is_json = None, False
        return {"kuri": kuri, "size": len(data), "is_json": is_json, "record": record}

    @staticmethod
    def _stored_bytes(kl, kuri: str) -> bytes:
        """The bytes stored at `kuri`, sealed or not. `read_kuri` unseals unconditionally, which
        is right for a leaf and WRONG for a folder: a folder's list yObj is cleartext canonical
        JSON by construction (`content.cascade.cascade` — the folder yObjs are what make the tree
        walkable, so they are never sealed), and unsealing one fails with a DecryptionError
        naming the channel context. Hence the cleartext read is the FALLBACK, not the first move:
        sealed is the norm, and reading raw first would decide by inspection what an unseal
        decides by proof. An absent blob raises before either branch — a missing object is a
        replication fact, not a key one, and must not be reported as cleartext."""
        from content.crypto import DecryptionError
        try:
            return kl.read_kuri(kuri)
        except DecryptionError:
            return bytes(kl._proxy_store().get(kuri))

    def stored_object(self, archive: str, book: str, kuri: str) -> Tuple[bytes, bool]:
        """`(bytes, unsealed)` for the object stored at `kuri` in `book`: unsealed with the book key when that opens
        it (a record), else the stored bytes as they are (a folder's list yObj or a commit, which are cleartext, or
        a sealed object this key does not open). `_stored_bytes`'s order. The app bridge's object read."""
        from content.crypto import DecryptionError
        kl, _ = self.books.worktree(archive, book)

        def read(kl, kuri):
            try:
                return kl.read_kuri(kuri), True
            except DecryptionError:
                return bytes(kl._proxy_store().get(kuri)), False
        return _call(read, kl, kuri)

    def published_principal(self, archive: str) -> Optional[dict]:
        """The acting identity's PUBLISHED principal record (its `/principals/*.yobj` in its principal book, the one whose
        `principal_id` is its address), or None when it cannot be read. Public data only; never raises. A born-native
        restore checks the PQ words it is given against this record's PQ-seed `enc_keys[]` entry (N5)."""
        try:
            pb = self.books.principal_book(archive)
            addr = self.books.join.address(archive)
            if not pb or not addr:
                return None
            for e in self.list_all(archive, pb["book"], "/principals"):
                path = e.get("path")
                if e.get("is_folder") or not path or not str(path).endswith(".yobj"):
                    continue
                try:
                    rec = self.read_record(archive, pb["book"], path)
                except Exception:  # noqa: BLE001 — one unreadable leaf is not the principal
                    continue
                if isinstance(rec, dict) and rec.get("ytype") == "/ytypes/principal/" \
                        and str(rec.get("principal_id") or "") == addr:
                    return rec
        except Exception:  # noqa: BLE001 — unknown is reported as None; the caller decides what that means
            return None
        return None

    def keyring_leaves(self, archive: str, principal_book: str) -> tuple:
        """Every `.yobj` under `/keyring` of the principal book, flat or role-grouped
        (`/keyring/<role>/<aa>/<bb>/<project>/<book>.yobj`): `(paths, {path: kuri}, whether a folder could not be
        listed)`. Raises when `/keyring` itself cannot be."""
        leaves: list = []
        kuris: dict = {}
        unlisted = False
        stack = ["/keyring"]
        while stack:
            folder = stack.pop()
            try:
                entries = self.list_all(archive, principal_book, folder)
            except JoinError:
                if folder == "/keyring":
                    raise
                unlisted = True
                continue
            for e in entries:
                path = e.get("path")
                if not path or path == folder:
                    continue
                if e.get("is_folder"):
                    stack.append(path)
                elif path.endswith(".yobj"):
                    leaves.append(path)
                    kuris[path] = e.get("kuri")
        return leaves, kuris, unlisted

    def collect_keys(self, archive: str) -> dict:
        """Collect every content key the custodian has SEALED TO THIS OPERATOR and not yet held.

        A granted seat is half a grant: the chain lets the operator FETCH the sealed bytes, and the content
        key — sealed to their X25519 key and filed into their PRINCIPAL BOOK under `/keyring/…` by the
        custodian's fulfilment — lets them READ. Until that grants leaf is unwrapped into this room's
        keyring the row keeps saying `no key`, and the CLI's `ops/collect-keys.py` was the only thing that
        unwrapped it. This is the room's own hand for it: walk `/keyring` in the principal book (grants
        leaves are PUBLIC leaves — cleartext envelopes, their payload the sealed key — so `_leaf_bytes`
        reads them), unwrap what is addressed to us, MERGE into the workspace keyring (never replace: a
        keyring that loses a key is a book lost forever), and record the book's coordinates if unknown.

        Keys already held are never replaced; a delivered key that DIFFERS from the held one is named in
        `different_key` (`_check_held`), `unchecked` says that some are still to be compared, and `retry` that
        something could not be read, so ask again later. A leaf that will not unwrap (sealed to another key, another
        principal's leaf) is reported by book, never raised — one bad leaf must not stop the others.

        `v1_for_born_native` names the collected books whose grant was sealed v1 (X25519 alone) although this
        identity was born post-quantum native: ANY of the book's leaves counts, not only the one that opened, since a
        v1 copy on the chain exposes the same content key. The key is kept: refusing it here would take the book away
        and protect nothing, since the v1 bytes are already filed. It is empty for any other identity, and says
        nothing about keys held before this pass (`pq_status` reads those). It is also remembered with the book
        (`BookService.record_granted`), because a held key is never collected again and the caller that happened to
        collect it (a key request's poll, the inbox processor) may have nobody to tell."""
        from content.keygrants import keyring_book_of, merge_grants, scheme_for, unwrap_content_key
        from content.keyring import atomic_write_text

        from .books import ring_to_add_to
        from .pq_status import SCHEME_V2, own_grant_is_v1

        pb = self.books.principal_book(archive)
        if not pb:
            raise JoinError(f"{archive}: no principal book known — nothing to collect from")
        keys = self.books.join.keys(archive) or {}
        if not keys.get("enc_private_hex") or not keys.get("enc_public_hex"):
            raise JoinError(f"{archive}: no X25519 keypair in the join workspace — a grant is sealed to the "
                            f"key the join minted")
        # the 96-byte hybrid private key: a grant sealed v2 (post-quantum) opens only with it, and a v1 grant still
        # opens with the same value. A born-native identity's comes from its PQ seed ALONE (N5); one restored from its
        # account words alone opens only what is sealed to those words' own key
        enc_priv, enc_pub = self.books.join.reader_private(archive), bytes.fromhex(keys["enc_public_hex"])
        del keys
        held = self.books._held(archive)

        try:
            leaves, kuris, unlisted = self.keyring_leaves(archive, pb["book"])
        except JoinError:
            return {"collected": [], "skipped": sorted(held), "errors": {}, "v1_for_born_native": [],
                    "different_key": self.books.different_keys(archive), "unchecked": False, "retry": True,
                    "note": "no /keyring folder in the principal book yet — nothing delivered"}

        by_book: dict = {}
        held_leaves: dict = {}
        new_leaves: dict = {}
        errors: dict = {}
        kl, _ = self.books.worktree(archive, pb["book"])
        for path in leaves:
            try:
                book = keyring_book_of(path)
            except Exception:  # noqa: BLE001 — a leaf whose name is not a book uuid is not a grant
                continue
            if book in held:
                held_leaves.setdefault(book, []).append(path)
                continue
            try:
                new_leaves.setdefault(book, []).append(path)
                by_book.setdefault(book, []).append(json.loads(self._leaf_bytes(kl, path)))
            except Exception as exc:  # noqa: BLE001
                errors[book] = f"could not read {path}: {type(exc).__name__}: {exc}"

        ws = self.books.join.workspace(archive)
        got: dict = {}
        coords_path = os.path.join(ws, "books.json")
        coords = self.books.join._read(archive, "books.json") or {}
        collected: list = []
        born_native = self.books.join.born_native(archive)
        v1_grants: list = []
        for book, recs in by_book.items():
            grants = merge_grants(recs, book)
            if grants is None:
                errors[book] = "the keyring leaves carry no grants for this book"
                continue
            try:
                key = unwrap_content_key(grants, enc_priv, enc_pub)
            except Exception as exc:  # noqa: BLE001 — sealed to somebody else, or a stale key
                errors[book] = f"the grant did not unwrap with this identity's key ({type(exc).__name__})"
                continue
            got[book] = key
            collected.append(book)
            # the grant that opened is what its label says; any other leaf is judged by its bytes
            if born_native and (scheme_for(grants, enc_pub) != SCHEME_V2 or any(
                    own_grant_is_v1(rec, enc_pub.hex()) for rec in recs
                    if isinstance(rec, dict) and rec.get("book_uuid") == book)):
                v1_grants.append(book)
            if book not in coords:
                # the coordinates every read needs: the channel from the chain's own book→channel map
                # (`coords()` refuses an unknown one), a label that says what this is until a share or the
                # custodian names it better
                coords[book] = {"channel": self.books.channel_of(archive, book),
                                "label": f"granted book {book[:8]}…"}
        # A key HELD with no coordinate: a seat brought into a fresh room (a container, a new machine, an
        # identity adopted from the vault) arrives with its keyring and an empty working folder, so every book it
        # can read has no channel and `coords()` refuses it, and the skip above never revisits a held key.
        # Record it as unknown here; the backfill below asks the chain for the channel.
        for book in held:
            if book != pb["book"] and book not in coords:
                coords[book] = {"channel": None, "label": f"granted book {book[:8]}…"}
        # BACKFILL: a coordinate recorded before the chain could be asked stays unknown forever otherwise,
        # and an unknown channel is a book the room can list but never open
        filled: list = []
        for book, info in coords.items():
            if isinstance(info, dict) and info.get("channel") is None:
                ch = self.books.channel_of(archive, book)
                if ch is not None:
                    info["channel"] = ch
                    filled.append(book)
        if collected:
            # under the identity lock, as every keyring write (see `JoinService.register_keys`)
            with self.books.join._identity_lock(archive):
                ring_path = self.books.join.keyring_path(archive)
                ring = ring_to_add_to(ring_path)
                for book, key in got.items():
                    # saved by somebody else since this pass began: theirs stays (never `has`, which a catch-all key
                    # answers for any book)
                    if book in ring.book_uuids():
                        collected.remove(book)
                        held_leaves[book] = new_leaves[book]
                    else:
                        ring.set(book, key)
                v1_grants = [b for b in v1_grants if b in collected]
                if collected:
                    ring.save(ring_path)
        if got or filled:
            # read again under the lock: a reply opened meanwhile has saved its book's own name, and only what is
            # missing there is added
            with self.books.join._identity_lock(archive):
                now = self.books.join._read(archive, "books.json") or {}
                for book, info in coords.items():
                    if book not in now:
                        now[book] = info
                    elif isinstance(info, dict) and isinstance(now[book], dict) and now[book].get("channel") is None:
                        now[book]["channel"] = info.get("channel")
                atomic_write_text(coords_path, json.dumps(now, indent=2), mode=0o600)
        if collected:
            # WHAT ARRIVED, AND WHEN — so the books list can say "new" until this identity opens it. In
            # the identity's own folder: a grant sealed to one identity is news to that identity only.
            # LAST, and never fatal: the key and the coordinates are what make the book readable and
            # listed, and a badge that fails to save must cost the badge, never the book.
            try:
                self.books.record_granted(archive, collected, v1=v1_grants)
            except (OSError, ValueError):
                pass
        different, unchecked, retry = [], False, True
        try:
            if not unlisted:                    # else a book would be judged on part of its leaves
                unchecked, retry = self._check_held(archive, kl, held_leaves, kuris, enc_priv, enc_pub)
        except Exception:  # noqa: BLE001 — a notice: losing it costs the notice, never the collection
            pass
        try:
            different = self.books.different_keys(archive)
        except Exception:  # noqa: BLE001 — as above
            pass
        return {"collected": collected, "skipped": sorted(held), "errors": errors, "channels_filled": filled,
                "v1_for_born_native": v1_grants, "different_key": different, "unchecked": unchecked, "retry": retry}

    #: held books whose delivered key one collection compares; the rest wait for the next one
    CHECK_HELD_AT_MOST = 40

    def _check_held(self, archive: str, kl, held_leaves: dict, kuris: dict, enc_priv: bytes, enc_pub: bytes) -> tuple:
        """Does the key the archive delivers for a book ALREADY held match the held one? The held key stays either
        way: which of the two opens the book is the custodian's to say. The delivered key is the one a fresh room
        would collect (every leaf, merged). A book is read again only when its leaves or the keyring changed, and the
        answer is remembered in `key-checks.json` without either key. A grant that does not open says nothing.
        `(more books are waiting for the next pass, a grant could not be read)`."""
        from content.keygrants import merge_grants, unwrap_content_key
        from content.keyring import KeyRing

        ring_path = self.books.join.keyring_path(archive)
        if not held_leaves or not ring_path or not os.path.exists(ring_path):
            return False, False
        stamp, ring, old = os.stat(ring_path).st_mtime_ns, KeyRing.load(ring_path), self.books.key_checks(archive)
        new, todo, retry = {}, [], False
        for book, paths in held_leaves.items():
            seen = {"leaves": sorted([p, kuris.get(p)] for p in paths), "ring": stamp}
            was = old.get(book) if isinstance(old.get(book), dict) else None
            if was is not None:
                new[book] = was
            same = was is not None and {k: was.get(k) for k in seen} == seen and all(k for _, k in seen["leaves"])
            unread = same and was.get("unread") is True
            if not same or unread:
                todo.append((2 if unread else 1 if was else 0, book, paths, seen))
        todo.sort(key=lambda t: t[:2])                  # no answer yet first, what would not read last time last
        for _, book, paths, seen in todo[:self.CHECK_HELD_AT_MOST]:
            differs = (new.get(book) or {}).get("differs") is True
            try:
                recs = [json.loads(self._bytes_at_kuri(kl, kuris[p]) if kuris.get(p) else self._leaf_bytes(kl, p))
                        for p in paths]
            except Exception:  # noqa: BLE001 — unread is not an answer: the last one stands, and it is asked again
                new[book] = {**seen, "differs": differs, "unread": True}
                retry = True
                continue
            try:
                grants = merge_grants(recs, book)
                differs = grants is not None and unwrap_content_key(grants, enc_priv, enc_pub) != ring.key_for(book)
            except Exception:  # noqa: BLE001 — sealed to an earlier key, or to somebody else
                differs = False
            new[book] = {**seen, "differs": differs}
        if new != old:
            self.books.save_key_checks(archive, new)
        waiting = todo[self.CHECK_HELD_AT_MOST:]
        return any(t[0] < 2 for t in waiting), retry or bool(waiting)

    def read_bytes(self, archive: str, book: str, path: str, leaf: str = "") -> Tuple[Union[bytes, "ChunkedMedia"], str]:
        """The bytes at a tree path — and, for a RECORD that points at media by address, the media. Under
        the preservation model the folder holds the yObj and the picture lives in the store by kuri, so a
        page that asks for "the image at /pictures/kuri.png.yobj" (an archive card's cover, a legacy link)
        gets the picture, typed by the record's own `source.mime_type`, not 2 KB of JSON. A record without
        a store-addressed source (a plain metadata record) is returned as itself. Media stored as a chunked
        blob comes back as a `ChunkedMedia` (see `read_kuri_bytes`).

        `leaf` is the path's own address, when the caller has it from a listing: then nothing walks the book's tree for it."""
        kl, _ = self.books.worktree(archive, book)
        try:
            data = _call(self._bytes_at_kuri, kl, leaf) if leaf else _call(self._leaf_bytes, kl, path)
        except JoinError:
            if leaf:                # one exact version was asked for: a staged file at its path is another one
                raise
            # not on the anchored tree yet — a record STAGED in this session (an archive card's cover placed
            # before the store) still has its bytes: the pending add pins the record's kuri
            from content.cascade import normalize_path
            staged = next((a for a in kl.pending_log.actions
                           if a.kind == "add" and a.path == normalize_path(path)), None)
            if staged is None:
                raise
            data = _call(kl.read_kuri, staged.content_kuri)
        if path.endswith(".yobj"):
            try:
                # which blob a record's media is: the shared viewer's rule (channel_viewer.render), one code base
                found = media_of_record(json.loads(data), book, path)
                if found:
                    return _call(_media_by_kuri, kl, found[0]), found[1]
            except (ValueError, KeyError, TypeError):
                pass
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return data, ctype

    def read_kuri_bytes(self, archive: str, book: str, kuri: str,
                        name_hint: str = "") -> Tuple[Union[bytes, ChunkedMedia], str]:
        """The media a record points at, by content address (`KilaiLocal.read_kuri`): its
        `source.ypath` is the store's sharded object name, not a tree path. The type is the
        caller's problem (the record's `source.mime_type` rides in as the route's type_hint);
        `name_hint` only feeds the mimetypes guess as a fallback. A chunked blob (a large upload)
        comes back as a `ChunkedMedia` for the route to stream, never as one buffer."""
        kl, _ = self.books.worktree(archive, book)
        data = _call(_media_by_kuri, kl, kuri)
        ctype = (mimetypes.guess_type(name_hint)[0] if name_hint else None) or "application/octet-stream"
        return data, ctype


class _RoomObjects:
    """The `ObjectSource` for one room book: leaf bytes by kuri through the shallow worktree (`_bytes_at_kuri`,
    sealed or public leaves alike), media by kuri (`_media_by_kuri`, a chunked blob streamed)."""

    def __init__(self, svc: BrowseService, archive: str, book: str):
        self.svc, self.archive, self.book = svc, archive, book

    def _read(self, fn, kuri: str):
        from .channel_viewer.reader import ReaderError
        try:
            kl, _ = self.svc.books.worktree(self.archive, self.book)
            return _call(fn, kl, kuri)
        except JoinError as e:
            raise ReaderError(str(e)) from e

    def leaf_bytes(self, kuri: str) -> bytes:
        return self._read(BrowseService._bytes_at_kuri, kuri)

    def media_bytes(self, kuri: str):
        return self._read(_media_by_kuri, kuri)


def room_channel_reader(svc: BrowseService, archive: str, book: str, *, genesis: Optional[str] = None,
                        channel: Optional[int] = None, label: str = ""):
    """A channel viewer reader (`readingroom.channel_viewer`) over ONE book this room holds: listings and path
    lookups from the index projection (signed by the acting identity, as the browse view's), bytes unsealed with
    the book key the room holds. The way to run the hosted viewer's UI over a room book."""
    from .channel_viewer.reader import IndexChannelReader
    return IndexChannelReader(
        book,
        list_page=lambda params: svc.books.index_listing(archive, book, "list", params),
        resolve_paths=lambda paths: svc.books.index_resolve(archive, book, paths),
        objects=_RoomObjects(svc, archive, book), genesis=genesis, channel=channel, label=label)
