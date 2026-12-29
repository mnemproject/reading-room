"""Switch a book from the key this room holds to the one the custodian delivered.

A delivered key never replaces a held one by itself (`BrowseService.collect_keys`); the pages name the book
(`different_key`). Which key is right is not a matter of opinion: it is the one that opens what is in the book. So
`check` tries both on a sample of the book's sealed files, and `switch` puts the delivered key in place ONLY when it opens
some of them and the held one opens none, after keeping a copy of the keyring as it was. Anything less clear (a file that
could not be fetched, a book too large to list whole: no sample of a part says what the rest needs) changes nothing. No key
is returned, logged or put in an error."""
from __future__ import annotations

import json
import os
import time
from collections import deque
from datetime import datetime, timezone

from .session import JoinError

#: how much of a book one check looks at: listings asked for and how long that may take, sealed files tried, and the
#: largest one it will fetch
LISTINGS, SECONDS, SAMPLE, LARGEST = 1500, 90, 60, 8 * 1024 * 1024
#: files fetched at most, counting those that say nothing (cleartext, too large)
FETCHED = 4 * SAMPLE

#: what a check can answer; only DELIVERED can be switched to
DELIVERED, HELD, MIXED, NEITHER, NOTHING, SAME, UNSURE = ("delivered", "held", "mixed", "neither", "nothing", "same",
                                                          "unsure")


class KeySwitch:
    def __init__(self, browse):
        self.browse, self.books, self.join = browse, browse.books, browse.books.join

    # ------------------------------------------------------------------ the two keys

    def _delivered(self, archive: str, book: str) -> bytes:
        """The key the custodian's grants for `book` open to: every leaf, merged, read now."""
        from content.keygrants import keyring_book_of, merge_grants, unwrap_content_key
        pb = self.books.principal_book(archive)
        if not pb:
            raise JoinError(f"{archive}: no principal book known, so there is no delivered key to compare")
        if book == pb["book"]:
            raise JoinError("this is your own principal book, where your keys are delivered; its key is not switched here")
        if not self.join.keys(archive).get("enc_public_hex"):
            raise JoinError(f"{archive}: this identity has no key to open a delivery with")
        paths, kuris, unlisted = self.browse.keyring_leaves(archive, pb["book"])
        if unlisted:
            raise JoinError("not every delivered key could be listed; nothing was changed. Try again")

        def is_for(path):
            try:
                return keyring_book_of(path) == book
            except Exception:  # noqa: BLE001 — a leaf that is not a grant
                return False
        mine = [p for p in paths if is_for(p)]
        if not mine:
            raise JoinError("your custodian has not delivered a key for this book")
        kl, _ = self.books.worktree(archive, pb["book"])
        try:
            recs = [json.loads(self.browse._bytes_at_kuri(kl, kuris[p]) if kuris.get(p)
                               else self.browse._leaf_bytes(kl, p)) for p in mine]
        except Exception as e:  # noqa: BLE001 — the type only: nothing of the grant
            raise JoinError(f"the delivered key could not be read ({type(e).__name__}); nothing was changed. "
                            "Try again") from None
        try:
            key = unwrap_content_key(merge_grants(recs, book), self.join.reader_private(archive),
                                     bytes.fromhex(self.join.keys(archive)["enc_public_hex"]))
        except Exception as e:  # noqa: BLE001 — sealed to an earlier key, or to somebody else
            raise JoinError(f"the delivered key does not open with this identity ({type(e).__name__})") from None
        if len(key) != 32:
            raise JoinError("what your custodian delivered is not a book key")
        return key

    def _held(self, archive: str, book: str) -> bytes:
        from content.keyring import KeyRing
        path = self.join.keyring_path(archive)
        ring = KeyRing.load(path) if path and os.path.exists(path) else KeyRing({})
        if book not in ring.book_uuids():
            raise JoinError("this room holds no key of its own for this book, so there is nothing to switch")
        return ring.key_for(book)

    # ------------------------------------------------------------------ trying them

    def _files(self, archive: str, book: str) -> tuple:
        """`(the kuris to try, in order, whether the whole book was listed)`: folder by folder from the top, every page.
        A file listed without an address cannot be tried, so with one the book is not whole."""
        unnamed = False
        found, seen, todo, asked, until = [], {"/"}, deque(["/"]), 0, time.monotonic() + SECONDS
        while todo:
            at, cursor, files = todo.popleft(), None, []
            while True:
                if asked >= LISTINGS or time.monotonic() > until:
                    return self._spread([*found, files] if files else found), False
                asked += 1
                page = self.browse.list_folder(archive, book, at, cursor=cursor, limit=2000)
                for e in page.get("entries") or []:
                    path = str(e.get("path") or "").rstrip("/")
                    if not path or path == at.rstrip("/"):
                        continue
                    if not e.get("is_folder"):
                        if e.get("kuri"):
                            files.append((path, e["kuri"]))
                        else:
                            unnamed = True
                    elif path not in seen:
                        seen.add(path)
                        todo.append(path)
                was, cursor = cursor, page.get("next_cursor")
                if not cursor:
                    break
                if cursor == was:
                    raise JoinError(f"the index gave the same page of {at} twice; nothing was changed. Try again")
            if files:
                found.append(files)
        return self._spread(found), not unnamed

    @staticmethod
    def _spread(found: list) -> list:
        """The files in the order to try them, and no more than one more than a check ever fetches: by turns one spread
        over all files by path, and one of each folder."""
        def even(xs):                           # first, last, middle, then the middles between: any start of it is spread
            out, gaps = [xs[0], xs[-1]] if xs else [], deque([(0, len(xs) - 1)])
            while gaps and len(out) <= FETCHED:
                a, b = gaps.popleft()
                if b - a > 1:
                    m = (a + b) // 2
                    out.append(xs[m])
                    gaps += [(a, m), (m, b)]
            return out
        found = sorted(found)
        by_file = even(sorted({k: (p, k) for files in found for p, k in files}.values()))      # copies are one file
        by_folder = even([files[len(files) // 2] for files in found])
        out = []
        for i, f in enumerate(by_file):
            out += [f, *by_folder[i:i + 1]]
        return list(dict.fromkeys(k for _, k in out))

    def _sealed(self, kl, kuri: str):
        """The sealed bytes behind a listed file; None for cleartext, which no book key opens; "large" when too large."""
        store = kl._proxy_store()
        raw = bytes(store.get(kuri))
        content = kl._content_kuri(store, kuri, raw=raw)
        if content != kuri:
            try:
                source = json.loads(raw).get("source") or {}
                size = next((int(source[k]) for k in ("size", "size_bytes", "bytes") if source.get(k)), 0)
            except (ValueError, TypeError, AttributeError):
                size = 0
            if size > LARGEST:
                return "large"
            raw = bytes(store.get(content))
        try:
            json.loads(raw)
            return None
        except (ValueError, UnicodeDecodeError):
            return raw

    def _try(self, archive: str, book: str, held: bytes, delivered: bytes) -> dict:
        from content.archiver import _context
        from content.chunked import manifest_context
        from content.crypto import DecryptionError, unseal
        kl, _ = self.books.worktree(archive, book)
        channel = kl.origin.channel_id

        def opens(raw, key):
            for context in (_context(channel), manifest_context(channel)):      # a file, or the list of a large one's parts
                try:
                    unseal(raw, key, context=context)
                    return True
                except DecryptionError:
                    pass
            return False
        n = {"tried": 0, "held": 0, "delivered": 0, "neither": 0, "unread": 0, "large": 0}
        root, listed_at = self._root(archive, book), self._index_root(archive, book)
        kuris, whole = self._files(archive, book)
        # the index follows the chain by minutes: a listing of any other state of the book lacks what was filed since
        n["behind"] = not listed_at == root == self._index_root(archive, book)
        n["whole"] = whole and not n["behind"]
        if len(kuris) > FETCHED:                # cleartext files are fetched too, and say nothing: not without end
            kuris = kuris[:FETCHED]
            cut = True
        else:
            cut = False
        again: list = []
        for turn in (0, 1):                     # what could not be fetched is asked for once more, at the end
            for kuri in kuris if turn == 0 else again:
                if (n["held"] and n["delivered"]) or len(again) >= SAMPLE or (turn == 0 and n["tried"] >= SAMPLE):
                    break
                try:
                    raw = self._sealed(kl, kuri)
                except Exception:  # noqa: BLE001 — not fetched: it says nothing about either key
                    if turn == 0:
                        again.append(kuri)
                    continue
                if turn:
                    n["unread"] -= 1
                if raw is None:
                    continue
                if raw == "large":
                    n["large"] += 1
                    continue
                n["tried"] += 1
                by = [k for k, key in (("held", held), ("delivered", delivered)) if opens(raw, key)]
                for k in by or ["neither"]:
                    n[k] += 1
            if turn == 0:
                n["unread"] = len(again)
        if cut and n["tried"] < SAMPLE:
            n["whole"] = False
        return n

    @staticmethod
    def _answer(n: dict) -> str:
        if n["held"]:
            return MIXED if n["delivered"] else HELD
        if n["unread"]:
            return UNSURE                       # one of them may need the held key
        if n["large"] > n["tried"]:
            return UNSURE                       # most of what is sealed was not tried
        if not n["whole"]:
            return UNSURE                       # what was not listed may need the held key, however clean the sample is
        if n["delivered"]:
            return DELIVERED
        return NEITHER if n["tried"] else NOTHING

    def _compare(self, archive: str, book: str) -> tuple:
        held, delivered = self._held(archive, book), self._delivered(archive, book)
        if held == delivered:
            return held, delivered, {"book": book, "opens": SAME}
        n = self._try(archive, book, held, delivered)
        return held, delivered, {"book": book, "opens": self._answer(n), "counts": n}

    def check(self, archive: str, book: str) -> dict:
        """Which of the two keys opens the book: `{book, opens, counts, busy}`. Changes nothing. `busy` says what must be
        finished before a switch, None when nothing is in the way."""
        with self._as_now(archive):
            out = self._compare(archive, book)[2]
            out["busy"] = self._busy(archive, book) if out["opens"] == DELIVERED else None
            return out

    def _as_now(self, archive: str):
        """The identity acting now, for the whole of one check or switch: a switch of identity half way must not put one
        identity's key in another's keyring."""
        return self.join.acting(archive, self.join.active_identity(archive) or "")

    # ------------------------------------------------------------------ switching

    def _busy(self, archive: str, book: str):
        """Work in this book that is already sealed with the held key, and would land unreadable after a switch."""
        from . import archivist
        kl, _ = self.books.worktree(archive, book)
        saved = archivist.core_ops("kilai").load_pending_log(self._dir(archive, book))
        if kl.pending_log.actions or saved.actions:
            return "changes are staged in this book, sealed with the key you hold. Remove them first (download what you " \
                   "want to keep), then stage them again after the switch"
        lane = self._lane(archive, book)
        if lane is not None:
            s = lane.status()
            if any(s[k] for k in ("waiting", "owed", "scheduled", "scheduled_actions", "committing")):
                return "something you filed in this book is still being anchored. Try again in a minute"
        return None

    def _dir(self, archive: str, book: str) -> str:
        return os.path.join(self.join.workspace(archive), "worktrees", book)

    def _lane(self, archive: str, book: str):
        """The write lane of this book, when it ever had one: filings it accepted are on disk until they land."""
        channel = int(self.books.coords(archive, book)["channel"])
        lane = self.books.anchoring.open_lane(archive, book, channel)
        if lane is None and os.path.isdir(os.path.join(self.join.workspace(archive), "lanes", f"{book}-{channel}")):
            lane = self.books.anchoring.lane(archive, book, channel)
        return lane

    def switch(self, archive: str, book: str, stage_lock) -> dict:
        """Put the delivered key in place of the held one. Both are tried again here, so an old answer on a page
        decides nothing. The trying is done before any lock is taken; under the locks, the two keys and the book's root
        must still be the ones that were tried. `stage_lock` is `StagingService.stage_lock`: nothing is staged with the
        old key meanwhile, and `Anchoring.no_filing` that nothing is filed with it."""
        from content.keyring import KeyRing

        from .books import ring_to_add_to
        changed = "the keyring or the book changed while the keys were compared; nothing was changed. Try again"
        with self._as_now(archive):
            root = self._root(archive, book)
            held, delivered, out = self._compare(archive, book)
            if out["opens"] == UNSURE:
                raise JoinError("the keys were compared again and this time it is not clear which one is right; the key you "
                                "had was kept. Check the keys again")
            if out["opens"] != DELIVERED:
                raise JoinError("the keys were compared again and your custodian's is not the only one that opens this "
                                "book; the key you had was kept")
            self._lane(archive, book)               # opened before filing is held, which opening one would wait for
            with stage_lock(archive, book), self.books.anchoring.no_filing(archive, book):
                busy = self._busy(archive, book)
                if busy:
                    raise JoinError(busy)
                if self._root(archive, book) != root or self._delivered(archive, book) != delivered:
                    raise JoinError(changed)
                saving = False
                try:
                    with self.join._identity_lock(archive):
                        path = self.join.keyring_path(archive)
                        ring = ring_to_add_to(path)
                        if book not in ring.book_uuids() or ring.key_for(book) != held:
                            raise JoinError(changed)
                        backup = self._keep(path)
                        self._set_blobs_aside(archive, book, backup)
                        ring.set(book, delivered)
                        saving = True
                        try:
                            ring.save(path)
                        except OSError as e:
                            raise JoinError(f"the keyring could not be saved ({type(e).__name__}), so the key you had "
                                            "was kept") from None
                        if KeyRing.load(path).key_for(book) != delivered:
                            raise JoinError(f"the keyring could not be saved; the copy from before is {backup}")
                finally:                            # whatever the keyring holds now, nothing goes on with the key from before
                    if saving:                      # not under the identity lock: others take these locks the other way round
                        self.books.forget_book(archive, book)
            self._settled(archive, book)
        return {"book": book, "switched": True, "backup": backup, "counts": out["counts"],
                "different_key": self.books.different_keys(archive)}

    def _index_root(self, archive: str, book: str):
        """The root the index's listings are read at; None while it knows none (a new book, or one it is rebuilding)."""
        said = self.books.head(archive, book)
        if said.get("error"):
            raise JoinError(f"{said['error']}; the keys were not compared. Try again")
        return said.get("root_kuri")

    def _root(self, archive: str, book: str):
        kl, _ = self.books.worktree(archive, book)
        try:
            return kl._origin_root()
        except Exception as e:  # noqa: BLE001 — the type only
            raise JoinError(f"the book could not be read ({type(e).__name__}); nothing was changed. Try again") from None

    def _set_blobs_aside(self, archive: str, book: str, backup: str) -> None:
        """The list of files put into the book ahead of their records (`BlobLedger`): they are sealed with the old key, so
        a record must not name one any more. An importer that asks is told to put the file again. Done before the keyring
        is saved: a list set aside for nothing costs one more upload, one left behind costs a file nobody can open."""
        from .blob_ledger import DB, LEGACY
        for name in (DB, LEGACY):
            path = os.path.join(self._dir(archive, book), name)
            if os.path.exists(path):
                try:
                    os.replace(path, f"{path}.{backup.split('.')[-2]}")
                except OSError as e:
                    raise JoinError(f"the list of files uploaded ahead could not be set aside ({type(e).__name__}), so the "
                                    "key you had was kept") from None

    @staticmethod
    def _keep(path: str) -> str:
        """A copy of the keyring as it is, beside it, as a merge keeps one (`migrate._merge_keyring`). Its name."""
        from content.keyring import atomic_write_bytes
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        name = f"{os.path.splitext(os.path.basename(path))[0]}.pre-switch-{stamp}.json"
        keep = os.path.join(os.path.dirname(path), name)
        if os.path.lexists(keep):
            raise JoinError("a copy of the keyring with this time already exists; nothing was changed. Try again")
        with open(path, "rb") as f:
            now = f.read()
        try:
            atomic_write_bytes(keep, now, mode=0o600)
            with open(keep, "rb") as f:
                same = f.read() == now
        except OSError:
            same = False
        if not same:
            raise JoinError("the keyring could not be copied first, so nothing was changed")
        return name

    def _settled(self, archive: str, book: str) -> None:
        """The notice goes at once; the next collection compares again by itself (the keyring changed)."""
        try:
            checks = self.books.key_checks(archive)
            if isinstance(checks.get(book), dict):
                checks[book] = {**checks[book], "differs": False}
                self.books.save_key_checks(archive, checks)
        except (OSError, ValueError):
            pass
