"""The custodian's one reply to a design, opened ONE KEY AT A TIME.

The reply is an ordinary `correspondence_response` in the operator's principal book whose text is one JSON object
(contract v1, "Reply"): `{design_digest, status, results: [...], keys: [{book_uuid, channel, wrapped}]}`. Each `wrapped`
is that ONE book's content key sealed to this identity, in the envelope the room already opens elsewhere: a `keygrants`
record, or a Packet 2 keyring entry. Nothing here invents a seal.

ONE BAD KEY NEVER HIDES THE OTHERS. Every book is opened, saved and recorded on its own: `opened`, or `failed` with the
reason, or `waiting`. What is recorded is the outcome, never the key: a key goes only into this identity's keyring.
A key already in the ring is never replaced, and a reply whose digest is not the design this room sent opens nothing.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Any, Optional

from .namespace_design import SETTLE_AFTER, DesignError, NamespaceDesignService, _age, _now
from .session import JoinError


def parse_reply(text: Any) -> Optional[dict]:
    """The reply object in a response's text, or None when the text is an ordinary answer (a refusal, a question)."""
    if not isinstance(text, str) or not text.lstrip().startswith("{"):
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("design_digest"), str):
        return None
    for f in ("results", "keys"):
        doc[f] = [x for x in doc.get(f) or () if isinstance(x, dict)] if isinstance(doc.get(f), list) else []
    # a row that does not say which change it is about, in words, is left out: it must not hide the others
    doc["results"] = [r for r in doc["results"] if all(isinstance(r.get(f), str) for f in ("id", "op", "status"))]
    return doc


def _channel(v: Any) -> Optional[int]:
    if isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 10:
        v = int(v)
    return v if type(v) is int and v > 0 else None


#: What an older toolbox says of a move with contents: it refuses the whole design, and builds nothing.
_NO_CONTENTS = re.compile(r"cannot move a namespace with its contents", re.I)
DIFFERENT_KEY = ("this reply has a different key from the one you already had. Yours was kept; ask your custodian which one "
                 "is right")
CANNOT_YET = ("Your custodian’s tools cannot move a folder with its contents yet, so nothing in this design was built. The design is "
              "kept here: change it and send it again, for example with the books moved one by one, or ask your custodian to update "
              "their tools first")


def _path(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and v.startswith("/") else None


def places(r: dict, undone: bool) -> Optional[str]:
    """Where a folder moved with its contents was and is, in one sentence. None when the reply does not say (only a move with
    contents gets a new channel, and an older toolbox sends no old place)."""
    old, new, was, now = _path(r.get("old_path")), _path(r.get("path")), _channel(r.get("old_channel")), _channel(r.get("channel"))
    if r.get("op") != "move_namespace" or not old:
        return None

    def at(path: str, ch: Optional[int]) -> str:
        return f"{path} (ch{ch})" if ch else path
    if r["status"] == "undone" or (undone and r["status"] == "skipped"):
        return f"It is at {at(old, was)}, as before."
    if r["status"] not in ("done", "skipped") or not new:
        return None
    if undone:                                  # a part stayed: the reply's own words say what is where
        return f"It was not put back whole. Old place: {at(old, was)}. New place: {at(new, now if now != was else None)}."
    return f"Old place: {at(old, was)}, retired. New place: {at(new, now if now != was else None)}."


def went_along(r: dict, undone: bool) -> list:
    """The folders inside one that moved with its contents, as the reply names them: `[{old_path, path, old_channel, channel}]`.
    An entry that does not fit this move is left out, and only that one. After a build a folder keeps its place below the one
    that moved. After an undo that kept a part, `path` is where the folder is now, wherever that is."""
    out = []
    for f in r["folders"] if isinstance(r.get("folders"), list) else ():
        if not isinstance(f, dict):
            continue
        old, new, was, now = _path(f.get("old_path")), _path(f.get("path")), f.get("old_channel"), f.get("channel")
        if not (old and new and old.startswith(r["old_path"] + "/") and all(type(c) is int and c > 0 for c in (was, now))) or was == now:
            continue
        row = {"old_path": old, "path": new, "old_channel": was, "channel": now}
        if (undone or new == r["path"] + old[len(r["old_path"]):]) and row not in out:
            out.append(row)
    return out


def _agreed(folders: list, used: set) -> None:
    """Leave out every entry that something else in the reply speaks against: a change's own path or channel (`used`), or
    another entry. Of two entries that cannot both be true nothing here tells which is wrong, so both go."""
    def marks(f: dict) -> tuple:
        return f["path"], ("old", f["old_path"]), f["old_channel"], f["channel"]
    count = Counter(m for row in folders for f in row.get("folders") or () for m in marks(f))
    for row in folders:
        if row.get("folders"):
            row["folders"] = [f for f in row["folders"] if all(count[m] == 1 and m not in used for m in marks(f))]


def reply_facts(text: Any) -> Optional[dict]:
    """What the mailbox's summary keeps of a design's reply: which folders it says were made, moved or retired, and which
    books were made or moved. After an UNDO only `done` counts: there `skipped` says a change was never made."""
    doc = parse_reply(text)
    if doc is None:
        return None
    folders, books, retired, moved = [], {}, [], {}
    undone = doc.get("status") == "undone"
    counts = ("done",) if undone else ("done", "skipped")
    # what the reply says of each change itself comes before what it lists as gone along
    used = {c for r in doc["results"] for c in (_channel(r.get("channel")), _channel(r.get("old_channel"))) if c}
    used |= {r["path"] for r in doc["results"] if r["op"] in ("make_namespace", "move_namespace") and r["status"] in counts and _path(r.get("path"))}
    for r in doc["results"]:
        ch, path = _channel(r.get("channel")), r.get("path")
        if r["status"] not in counts:
            continue
        if r.get("op") in ("make_namespace", "move_namespace") and isinstance(path, str) and path.startswith("/"):
            row = {"path": path, "channel": ch, "book_uuid": r.get("book_uuid")}
            if r["op"] == "move_namespace" and not _path(r.get("old_path")):
                row["moved"] = True             # empty, and on its own channel still
            elif r["op"] == "move_namespace" and r["old_path"] != path:
                # moved with its contents: the old folder is retired. Not so sure after an undo, which may have left it standing;
                # a folder inside is listed only when its old one is gone
                row["folders"] = went_along(r, undone)
                if not undone:
                    row.update(old_path=r["old_path"], old_channel=_channel(r.get("old_channel")))
            folders.append(row)
        elif r.get("op") == "make_book" and isinstance(r.get("book_uuid"), str):
            books[r["book_uuid"]] = path if isinstance(path, str) else None
        elif r["op"] == "retire_namespace":
            retired.append({"path": path if isinstance(path, str) else None, "channel": ch})
        elif r["op"] == "move_book" and ch and isinstance(path, str) and path.startswith("/"):
            moved[str(ch)] = path               # the folder that holds it now
    _agreed(folders, used)
    made = sum(1 for r in doc["results"] if r["status"] in counts)
    return {"digest": doc["design_digest"], "status": str(doc.get("status") or "")[:40], "namespaces": folders, "books": books,
            "retired": retired, "moved_books": moved, "keys": len(doc["keys"]), "sentence": f"Your folder design is {str(doc.get('status') or 'answered')[:40]}: {made} of "
            f"{len(doc['results'])} changes made, {len(doc['keys'])} book key{'' if len(doc['keys']) == 1 else 's'} to open."}


class DesignReplies:
    def __init__(self, designs: NamespaceDesignService, mailbox: Any) -> None:
        self.designs, self.mailbox = designs, mailbox
        self.books, self.join = designs.books, designs.join

    # -- finding it --------------------------------------------------------------------------------------------
    def _read(self, archive: str, d: dict) -> tuple:
        """`(the opened response payload | None, the reply object | None)` for this design's request."""
        uuid = (d.get("sent") or {}).get("uuid")
        if not uuid:
            raise DesignError("this design has not been sent, so there is no reply to read")
        rows = [r for r in self.mailbox.inbox(archive).get("items") or []
                if r.get("request_uuid") == uuid and r.get("lane") == "correspondence"]
        if not rows:
            return None, None
        row = rows[0]                           # one leaf per request: a second delivery replaces the first
        item = self.mailbox.open_item(archive, row["lane"], row["kuri"], row["path"])
        if item.get("error") or not item.get("payload"):
            raise DesignError(f"the custodian's reply is here but did not open: {item.get('error') or 'it is empty'}")
        return item["payload"], parse_reply(item["payload"].get("response"))

    def _names(self, d: dict, doc: dict) -> dict:
        """`{book uuid: (name, purpose, folder)}` from the ops this room sent, by the reply's op ids."""
        ops = {o["id"]: o for o in d["sent"]["params"]["ops"] if o["op"] == "make_book"}
        return {r["book_uuid"]: (ops[r["id"]]["name"], ops[r["id"]]["purpose"], ops[r["id"]]["namespace"])
                for r in doc["results"] if r.get("id") in ops and isinstance(r.get("book_uuid"), str)}

    def _view(self, archive: str, d: dict, payload: Optional[dict], doc: Optional[dict]) -> dict:
        out = {"id": d["id"], "request_uuid": d["sent"]["uuid"], "answered": payload is not None}
        if payload is None:
            # what the request's own leaf says now, or None: then nothing is claimed about it
            now = self.books.request_status(archive, d["sent"]["uuid"])
            note = {"pending": "your custodian has not answered yet",
                    "in_progress": "your custodian approved this design and it is being built now; that can take several minutes, "
                                   "and the reply comes when it ends",
                    # just filed: the request book does not show it at once, and that is no fault to report
                    None: "this design was sent, and there is no reply yet" if _age(d["sent"].get("filed_at")) < SETTLE_AFTER else
                          "there is no reply yet, and the room could not read where the request stands"}.get(
                        now, f"the request is marked {now}, and there is no reply yet")
            return {**out, "request_status": now, "note": note}
        out.update(request_status=payload.get("status"), responded_at=payload.get("responded_at"))
        if doc is None:
            text = str(payload.get("response") or "")
            asked = any(o.get("with_contents") for o in d["sent"]["params"]["ops"])
            return {**out, "text": text, "results": [], "keys": [],
                    "note": CANNOT_YET if asked and out["request_status"] == "rejected" and _NO_CONTENTS.search(text) else None}
        matches = doc["design_digest"] == d["sent"]["digest"]
        names, kept, held = self._names(d, doc), d.get("reply_keys") or {}, self.books._held(archive)
        what = {o["id"]: o for o in d["sent"]["params"]["ops"]}
        rows, seen = [], set()
        for k in doc["keys"]:
            book = k.get("book_uuid")
            if not isinstance(book, str) or not book or book in seen:
                continue
            seen.add(book)
            name, purpose, folder = names.get(book, (None, None, None))
            rec = kept.get(book) or {}
            status = "opened" if book in held else "failed" if rec.get("status") == "failed" else "waiting"
            why = rec.get("why") if status == "failed" else DIFFERENT_KEY if book in held and self._differs(archive, k) else None
            rows.append({"book_uuid": book, "channel": _channel(k.get("channel")), "name": name, "purpose": purpose,
                         "namespace": folder, "status": status, "why": why})
        opened = sum(1 for r in rows if r["status"] == "opened")
        return {**out, "status": doc.get("status"), "matches": matches,
                "note": None if matches else "this reply is for a different design than the one this room sent, so its keys are "
                                             "left closed. Ask your custodian about it",
                "results": [{"id": r.get("id"), "op": r.get("op"), "status": r.get("status"), "path": r.get("path"),
                             "channel": _channel(r.get("channel")), "why": r.get("why"), "old_path": _path(r.get("old_path")),
                             "old_channel": _channel(r.get("old_channel")), "place": places(r, doc.get("status") == "undone"),
                             "name": (what.get(r.get("id")) or {}).get("name")} for r in doc["results"]],
                "keys": rows, "opened": opened, "of": len(rows), "summary": f"{opened} of {len(rows)} opened" if rows else None}

    def get(self, archive: str, did: str) -> dict:
        d = self.designs.load(archive, did)
        return self._view(archive, d, *self._read(archive, d))

    def reopen(self, archive: str, did: str, body: Optional[dict] = None) -> dict:
        """A design the custodian REJECTED goes back to being a draft, to change and send again. Nothing else reopens."""
        with self.designs.lock(archive, did):
            d = self.designs.load(archive, did)
            payload, doc = self._read(archive, d)
            if payload is None or payload.get("status") != "rejected" or (doc or {}).get("keys"):
                raise DesignError("only a design your custodian rejected can be opened again; start a new one instead")
            d["past"] = (d.get("past") or []) + [{k: v for k, v in d["sent"].items() if k != "params"}]
            d.update(status="open", sent=None, preview=None, revision=d["revision"] + 1)
            d.pop("reply_keys", None)
            self.designs.save(archive, d)
            return self.designs.view(archive, d)

    # -- opening it ----------------------------------------------------------------------------------------------
    def _unwrap(self, archive: str, k: dict) -> tuple:
        """`(the content key, was it sealed v1 to a born-native identity)`; raises on a key that does not open."""
        from content.keygrants import scheme_for, unwrap_content_key, unwrap_keyring_entry

        from .pq_status import SCHEME_V2
        book, wrapped = k["book_uuid"], k.get("wrapped")
        if not isinstance(wrapped, dict):
            raise ValueError("the reply carries no sealed key for it")
        if (wrapped.get("book_uuid") or wrapped.get("bookUUID")) != book:
            raise ValueError("the sealed key is for another book")
        keys = self.join.keys(archive) or {}
        if not keys.get("enc_public_hex"):
            raise ValueError("this identity's key is not on this machine")
        enc_pub, enc_priv = bytes.fromhex(keys["enc_public_hex"]), self.join.reader_private(archive)
        del keys
        if "grants" in wrapped:
            key, scheme = unwrap_content_key(wrapped, enc_priv, enc_pub), scheme_for(wrapped, enc_pub)
        else:
            key, scheme = unwrap_keyring_entry(wrapped, enc_priv), wrapped.get("scheme")
        if len(key) != 32:
            raise ValueError("what it opened to is not a book key")
        return key, bool(self.join.born_native(archive)) and scheme != SCHEME_V2

    def _differs(self, archive: str, k: dict) -> bool:
        """Is the key this reply carries another one than the key held? The held key is kept; a reply key that does
        not open says nothing."""
        from content.keyring import KeyRing
        try:
            return self._unwrap(archive, k)[0] != KeyRing.load(self.join.keyring_path(archive)).key_for(k["book_uuid"])
        except Exception:  # noqa: BLE001 — a notice, never a reason to lose the reply
            return False

    def _keep(self, archive: str, k: dict, key: bytes, v1: bool, label: str) -> None:
        """Into this identity's keyring and book list, as `BrowseService.collect_keys` does: merged, never replaced."""
        from content.keyring import atomic_write_text

        from .books import ring_to_add_to
        book, channel = k["book_uuid"], _channel(k.get("channel"))
        with self.join._identity_lock(archive):
            ring_path = self.join.keyring_path(archive)
            ring = ring_to_add_to(ring_path)
            if book not in ring.book_uuids():           # (never `has`: a catch-all key answers it for any book)
                ring.set(book, key)
                ring.save(ring_path)
            coords = self.join._read(archive, "books.json") or {}
            if not (coords.get(book) or {}).get("channel"):
                coords[book] = {"channel": channel, "label": label}
                atomic_write_text(os.path.join(self.join.workspace(archive), "books.json"), json.dumps(coords, indent=2),
                                  mode=0o600)
        try:
            self.books.record_granted(archive, [book], v1=[book] if v1 else [])
        except (OSError, ValueError):
            pass                                # the "new" badge: losing it costs the badge, never the book

    def open(self, archive: str, did: str, body: Optional[dict] = None) -> dict:
        """Open every key not open yet, or with `{"book": uuid}` just that one."""
        only = (body or {}).get("book")
        with self.designs.lock(archive, did):
            d = self.designs.load(archive, did)
            payload, doc = self._read(archive, d)
            if doc is None:
                raise DesignError("there is no reply with keys yet")
            if doc["design_digest"] != d["sent"]["digest"]:
                raise DesignError("this reply is for a different design than the one this room sent; no key was opened")
            names, held, kept, did_any = self._names(d, doc), self.books._held(archive), dict(d.get("reply_keys") or {}), False
            todo = [k for k in doc["keys"] if isinstance(k.get("book_uuid"), str) and k["book_uuid"]
                    and (only is None or k["book_uuid"] == only)]
            if only is not None and not todo:
                raise DesignError(f"this reply has no key for {only}")
            for k in todo:
                book = k["book_uuid"]
                if book in held:
                    kept[book] = {"status": "opened", "at": _now()}
                    continue
                name, purpose, folder = names.get(book, (None, None, None))
                label = f"{purpose} book · {folder}/{name}" if name else f"granted book {book[:8]}…"
                try:
                    if _channel(k.get("channel")) is None:
                        raise ValueError("the reply does not say which channel it is on")
                    key, v1 = self._unwrap(archive, k)
                    self._keep(archive, k, key, v1, label)
                except OSError as e:
                    kept[book] = {"status": "failed", "at": _now(),
                                  "why": f"this machine could not save the key ({e.strerror or type(e).__name__}); try again"}
                except Exception as e:  # noqa: BLE001 — this book's failure is this book's: said, kept, and the next is tried
                    words = str(e) if isinstance(e, (JoinError, ValueError)) and str(e) else "it was not sealed to this identity's key"
                    kept[book] = {"status": "failed", "why": words, "at": _now()}
                else:
                    kept[book] = {"status": "opened", "at": _now()}
                    held.add(book)
                    did_any = True
                d["reply_keys"] = kept
                self.designs.save(archive, d)   # after EACH key: a room that stops half way remembers what it did
            d["reply_keys"] = kept
            self.designs.save(archive, d)
            if did_any:
                self.designs.namespaces.forget(archive)
            return self._view(archive, d, payload, doc)
