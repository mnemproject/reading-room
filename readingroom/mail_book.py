"""The MAIL BOOK: one book per principal that holds only machine mail, so machines with an address each can write to
each other (drafts/machine-mail-plan.md, "Next"; settled 2026-12-23: a separate book, never the principal book).

The FIRST machine asks the custodian for the book (`create_book`, purpose `machine-mail`). EVERY LATER machine asks for
a seat on it (`grant_write`: its own address becomes a writer and a reader, and the book's key is sealed to it). Both are
ordinary requests in the custodian's request book, signed by the asking identity; the custodian decides each. Nothing
here grants anything, and a seat is not trust: machine mail still opens only what a person trusted, address by address.

A machine learns WHICH book from the person: the first machine shows its id, and it is not a secret (the custodian's yes
is what opens the book). Another identity held on this same machine is asked first.

TWO STEPS, as every request a person signs: `plan` says exactly what would be filed and gives its digest; `file` takes
that digest and refuses when anything changed, or while an earlier ask is still the custodian's to answer.

NEVER TWICE. The request's id and path are written down BEFORE it is sealed. When the filing is then cut off (a crash, a
timeout after the seal) nobody knows whether it landed: it is `unsure`, and no second one is filed until the request book
itself was read twice, two minutes apart, and held no such request. `forget` is the person's way out of a request that is
never answered; it withdraws nothing, and says so.

ON THIS MACHINE: `mail-book.json` in the identity's own folder; no key in it. `book` is a mail book this identity can
open; `ask` is the one request in hand. A book that opens is taken up by itself only while there is none: one the person
already uses stays until they choose the other (`opened`), and a request that was refused opens nothing.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid as _uuid
from datetime import datetime, timezone
from typing import Any, Optional

from .session import JoinError

STATE_FILE = "mail-book.json"
PURPOSE = "machine-mail"
ANSWERED = frozenset({"rejected", "failed", "closed", "answered", "not filed"})    # settled without making it: ask anew
SETTLE_AFTER = 120      # seconds between two "not there" before it is believed: the first may be a stale read
# the custodian's own report of a create_book it did, whole: a sentence that merely names a book is not one
_UUID = r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
_MADE = re.compile(rf"\A(?:created book|request \S+ was already fulfilled with book) {_UUID}\b.*^book_uuid: \1$", re.M | re.S)
_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")        # the archivist's own rule (content.invites)


def _book_id(text: Any) -> str:
    try:
        return str(_uuid.UUID(str(text or "").strip()))
    except ValueError:
        raise JoinError("a mail book is named by its id, as the first machine shows it (8-4-4-4-12 letters and "
                        "digits)") from None


def _age(at: Any) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).total_seconds()
    except (ValueError, TypeError):
        return 0.0          # an unreadable time is never "old enough"


class MailBook:
    def __init__(self, join, books, mailbox):
        self.join, self.books, self.mailbox = join, books, mailbox
        self._lock = threading.RLock()      # this file's own read-modify-write ONLY: never held over a chain read
        self._filing: dict = {}             # archive -> lock: one filing at a time, a second click reads the first as open

    # ------------------------------------------------------------ this identity's own file

    def _load(self, archive: str, identity: Optional[str] = None) -> dict:
        try:
            with open(os.path.join(self.join.workspace(archive, identity), STATE_FILE), encoding="utf-8") as f:
                s = json.load(f)
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeDecodeError):
            raise JoinError(f"{archive}: this machine's mail book file cannot be read; it was left as it is") from None
        return s if isinstance(s, dict) else {}

    def _update(self, archive: str, **changes: Any) -> dict:
        from content.keyring import atomic_write_text
        with self._lock:
            s = {k: v for k, v in {**self._load(archive), **changes}.items() if v is not None}
            atomic_write_text(os.path.join(self.join.workspace(archive), STATE_FILE), json.dumps(s, indent=1), mode=0o600)
            return s

    # ------------------------------------------------------------ what is known

    def _usable(self, archive: str, book: Optional[str]) -> bool:
        """This identity holds the book's key and knows its channel. It says "can open", never "can write"."""
        info = (self.join._read(archive, "books.json") or {}).get(book) or {}
        return bool(book) and info.get("channel") is not None and book in self.books._held(archive)

    def _resolve(self, archive: str) -> dict:
        """The file, with the book that was asked for taken up once this identity can open it, or named as `opened` when
        another one is in use. Local files only."""
        with self._lock:
            s = self._load(archive)
            ask = s.get("ask")
            if not ask or ask.get("refused"):
                return s
            got = self._made(archive, ask) if ask["kind"] == "create_book" else ask.get("target")
            if ask["kind"] != "create_book" and ask.get("held"):
                return s                    # it could be opened before it was asked for: only the answer says more
            if not self._usable(archive, got):
                return s
            if self._usable(archive, s.get("book")) and s["book"] != got:
                return {**s, "opened": got}
            return self._update(archive, book=got, ask=None)

    def _made(self, archive: str, ask: dict) -> Optional[str]:
        """The book the custodian says was made for this ask: its reply in the mail, else the closed request itself (the
        reply is delivered after the request is closed, and that delivery can fail)."""
        return next((b for b, e in self.books._created_books(archive).items() if e.get("uuid") == ask["uuid"]), ask.get("made"))

    def ready(self, archive: str) -> Optional[str]:
        """The mail book this identity can open, or None. Local files only: every page asks it."""
        book = self._resolve(archive).get("book")
        return book if self._usable(archive, book) else None

    def _elsewhere(self, archive: str) -> Optional[str]:
        """The mail book another identity on this same machine uses."""
        for ident in self.join.identities(archive):
            if ident != self.join.active_identity(archive):
                try:
                    if book := self._load(archive, ident).get("book"):
                        return book
                except JoinError:
                    continue
        return None

    def _ask_status(self, archive: str, ask: dict) -> dict:
        """What is known of our ask now. `unknown` (its answer could not be read) and `unsure` (nobody knows whether it was
        filed) are never read as an answer."""
        if self.books.filed_log_refusal(archive):
            return {"status": "unknown", "why": None}

        def row():
            return next((r for r in self.books.my_requests(archive) if r.get("uuid") == ask["uuid"]), None)
        got = row()
        if got is None:                     # cut off while filing: only the request book can say
            there = self.books.filed_leaf(archive, ask)
            if there is None:
                return {"status": "unsure", "why": None}
            if not there:                   # the clock starts here: what was still on its way answered None until now
                since = ask.get("missing_since")
                if not since:
                    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    self._mark(archive, ask, missing_since=since)
                return {"status": "unsure" if _age(since) < SETTLE_AFTER else "not filed", "why": None}
            self.books.log_filed(archive, {**ask, "anchor": "landed"})
            got = row() or {}
        if ask["kind"] == "create_book" and self._made(archive, ask):
            return {"status": "done", "why": None}          # a reply that names the book outranks how it was closed
        if got.get("status_source") != "live":
            return {"status": "unknown", "why": None}
        status, why = got.get("status"), got.get("response")
        made = _MADE.match(str(why or "")) if ask["kind"] == "create_book" and status in ("closed", "answered") else None
        if made:                                            # a custodian's yes ends `closed`
            self._mark(archive, ask, made=made[1])
            return {"status": "done", "why": why}
        return {"status": status, "why": why}

    def _mark(self, archive: str, ask: dict, **changes: Any) -> bool:
        """Change the ask in hand, only while it is still this one: the read behind the change took a while."""
        with self._lock:
            now = self._load(archive).get("ask") or {}
            if now.get("uuid") != ask["uuid"]:
                return False
            self._update(archive, ask={**now, **changes})
            return True

    def state(self, archive: str, *, fresh: bool = False) -> dict:
        """`ready`, `asked` or `none`; `fresh` also reads the request's status (a walk of the request book). `can_ask` is
        whether a new ask would be taken: only a fresh read can turn a refused one into that."""
        s = self._resolve(archive)
        ask, ready = s.get("ask"), self._usable(archive, s.get("book"))
        out = {"archive": archive, "state": "ready" if ready else "asked" if ask else "none",
               "book": s.get("book") if ready else None, "ask": ask, "can_ask": not ready and (not ask or bool(ask.get("refused"))),
               "opened": s.get("opened"),
               "suggested": None if ready else self._elsewhere(archive)}
        if fresh and ask:
            out["request"] = now = self._ask_status(archive, ask)
            if ask.get("held") and now["status"] == "done" and self._mark(archive, ask, held=False):
                return self.state(archive)
            # kept as a no only when it said no: one closed by hand may still have been granted, and its book then opens
            refused = now["status"] in ("rejected", "failed")
            if refused != bool(ask.get("refused")):
                self._mark(archive, ask, refused=refused)
            out["can_ask"] = not ready and now["status"] in ANSWERED
        return out

    # ------------------------------------------------------------ asking

    def _not_open(self, archive: str, kind: str, target: str) -> None:
        """Refuse a second ask while the first is, or may be, the custodian's to answer."""
        ask = self._load(archive).get("ask")
        if not ask:
            return
        status = self._ask_status(archive, ask)["status"]
        if status in ANSWERED or (status == "done" and kind == "grant_write" and target != ask.get("target")):
            return
        if status == "done":
            raise JoinError("your custodian already approved this: read your mailbox so the book's key is collected")
        if status == "unsure":
            raise JoinError("the last request was cut off and may have been filed: check again in a few minutes. "
                            "Nothing was filed now")
        raise JoinError(f"you already asked for this ({ask['uuid']}: {status or 'pending'}); nothing was filed")

    def _not_mail(self, archive: str, book: str) -> None:
        try:
            principal = self.mailbox.principal(archive)["book"]
        except JoinError:
            principal = None
        if book == principal or book in self.books._request_lanes_held(archive):
            raise JoinError("that is a principal or request book, not a mail book")

    def plan(self, archive: str, *, book: Any = None, namespace: str = "", project_id: str = "") -> dict:
        """What would be filed. With `book`: a seat on that mail book. Without: a new one, in a namespace or project."""
        ident, addr = self.join.active_identity(archive), self.join.address(archive)
        if not ident or not addr:
            raise JoinError(f"{archive}: no identity with an address is acting here")
        held, label = False, None
        if book:
            book = _book_id(book)
            self._not_mail(archive, book)
            held = self._usable(archive, book)
            label = ((self.join._read(archive, "books.json") or {}).get(book) or {}).get("label")
            ask = {"kind": "grant_write", "target": book, "params": None}
            does = f"ask {archive}'s custodian to let {addr} read and write the mail book {book}"
        else:
            if self.ready(archive):
                raise JoinError("this identity already has a mail book")
            namespace, project_id = (namespace or "").strip(), (project_id or "").strip()
            if bool(namespace) == bool(project_id):
                raise JoinError("a book needs one home: a namespace or a project for the mail book")
            if project_id and not _PROJECT.match(project_id):
                raise JoinError(f"{project_id!r} is not a project id")
            home = {"namespace": namespace} if namespace else {"project_id": project_id}
            ask = {"kind": "create_book", "target": f"machine-mail-{addr[:8].lower()}",
                   "params": json.dumps({"purpose": PURPOSE, **home}, sort_keys=True)}
            does = (f"ask {archive}'s custodian for a new book named {ask['target']}, which holds only machine mail, in "
                    f"{namespace or project_id}")
        self._not_open(archive, ask["kind"], ask["target"])
        sheet = {"archive": archive, "identity": ident, "address": addr, **ask, "does": does, "held": held, "label": label}
        sheet["digest"] = hashlib.sha256(json.dumps(sheet, sort_keys=True).encode()).hexdigest()[:16]
        return sheet

    def file(self, archive: str, digest: str, **asked) -> dict:
        """The person's yes to exactly the sheet `digest` names: files the one request, signed as that identity."""
        with self._lock:
            filing = self._filing.setdefault(archive, threading.Lock())
        with filing:
            sheet = self.plan(archive, **asked)
            if not digest or digest != sheet["digest"]:
                raise JoinError("this is not what was shown: look at it again. Nothing was filed")
            if broken := self.books.filed_log_refusal(archive):
                raise JoinError(broken)
            kept: dict = {}

            def before(entry: dict) -> None:            # its id and path, on disk before anything is sealed
                self._update(archive, ask={**entry, "held": sheet["held"]})
                kept.update(entry)
            try:
                self.books.file_request(
                    archive, sheet["kind"], sheet["target"], sheet["params"], label="Machine mail",
                    description="Lets this principal's machines write to each other in a book of their own.",
                    identity=sheet["identity"], before=before)
            except Exception as e:  # noqa: BLE001 — whatever stopped it, say what is known
                why = str(e) if isinstance(e, JoinError) else f"the room failed while filing it ({type(e).__name__})"
                if not kept:                            # stopped before anything was sealed: nothing was asked
                    raise JoinError(why) from e
                if not any(r.get("uuid") == kept["uuid"] for r in self.books._filed_log(archive)):
                    raise JoinError(f"{why}. It may have been filed: check again in a few minutes, and do not ask "
                                    "again before that") from e
        return {**self.state(archive), "filed": kept["uuid"]}

    def use(self, archive: str, book: Any) -> dict:
        """The person's word that a book this identity can open already is their mail book (another machine of the same
        identity set it up). Writing is proved by the first name card, not here."""
        book = _book_id(book)
        self._not_mail(archive, book)
        if not self._usable(archive, book):
            raise JoinError("this identity cannot open that book yet: ask for a seat on it")
        with self._lock:
            done = self._resolve(archive).get("opened") == book         # the request in hand was for this one
            self._update(archive, book=book, **({"ask": None} if done else {}))
        return self.state(archive)

    def forget(self, archive: str, uuid: Any) -> dict:
        """The person drops the request in hand, by its id. It stays in the custodian's request book and may still be
        answered; this machine only stops waiting for it, so another can be asked."""
        with self._lock:
            ask = self._load(archive).get("ask") or {}
            if not uuid or ask.get("uuid") != uuid:
                raise JoinError("that is not the request this machine is waiting for")
            self._update(archive, ask=None)
        return self.state(archive)
