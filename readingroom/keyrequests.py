"""Keys on request: the room asks for the key of a book its seat opens (organization plan O17 K1, amended 2026-12-08).

A seat is not a key. The chain says an address is an ACTANT or LISTENER of a book's channel; the book's content key
reaches that address only when the custodian answers a `request_keys` request FILED AND SIGNED BY THAT ADDRESS (the key
is sealed to the address's own encryption key, so each machine address asks for itself). The custodian's loop no
longer delivers on a timer; `deliver_seated_keys` is a manual bulk tool.

WHAT THE ROOM DOES, on opening a book:
- `state(archive, book)` reads what it can: the key is held (nothing to do); the acting address holds NO seat on the
  book's channel (nothing to ask: say so); the address holds a seat and no key (a request can be made, or has been
  and is pending / delivered / refused). It reads the chain's member sets through the room's chain reader and the
  room's own filed log, and never a key.
- `sheet(...)` is what would be filed, shown first: the book, its channel, the seat, the acting identity and address,
  and a digest of exactly that.
- `file(archive, book, digest)` is the person's yes: it re-reads, checks the digest, refuses a second open request
  from the same address, and files ONE `request_keys` (params exactly `{scope: "book", book_uuid}`, target the book's
  uuid) through the room's existing request lane, which signs with the acting identity.

The request is a chain write under the person's key, so it is filed on their word, never on its own when a page
opens; the page shows the sheet and a button.

THE ANSWER is read back from the request book (`status`, and `result.request_keys` the custodian's hand writes into the
requester's window): `done` is delivered, and the room then COLLECTS the key (`BrowseService.collect_keys`, which
unwraps what the custodian sealed to this identity and files it in the keyring); `rejected` is a refusal with its reason
(final when the toolbox says so); anything else is still the custodian's, with the reason when the hand left one.
"""
from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Callable, Optional

from .namespaces import seat_of
from .session import JoinError

KIND = "request_keys"
STATES = ("has_key", "no_seat", "unknown", "ask", "pending", "delivered", "refused")
#: Statuses (physical.requests.REQUEST_STATUSES) that mean the custodian has not finished: `answered` is a relay's
#: interim state and `routed` is sent on to a human; neither is a refusal.
_OPEN = {None, "", "pending", "in_progress", "routed", "answered"}
#: Terminal and not a delivery: `rejected` (a final refusal or a decline), `closed`, `failed` (approved, attempted).
_REFUSED = {"rejected", "closed", "failed"}
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()
DIGEST_FIELDS = ("archive", "identity", "address", "book", "channel", "seat", "kind", "params")


class KeyRequestError(JoinError):
    """A request the room refuses to file (an API 400). Nothing was filed."""


class KeyRequestStale(KeyRequestError):
    """The sheet the person confirmed is not what would be filed now (an API 409). Nothing was filed."""


def digest_of(sheet: dict) -> str:
    body = {k: sheet.get(k) for k in DIGEST_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def params_for(book: str) -> dict:
    return {"scope": "book", "book_uuid": book}


def _result_of(entry: dict) -> dict:
    r = (entry.get("result") or {}).get(KIND)
    return r if isinstance(r, dict) else {}


class KeyRequestService:
    """`books` is BookService; `collect(archive)` is BrowseService.collect_keys; `reader(archive)` is
    BookService.namespace_reader (`(reader, None)` or `(None, why)`)."""

    def __init__(self, books: Any, collect: Optional[Callable[[str], dict]] = None,
                 reader: Optional[Callable[[str], tuple]] = None) -> None:
        self.books = books
        self._collect = collect
        self._reader = reader or getattr(books, "namespace_reader", None)

    # -- reads -------------------------------------------------------------------------------------
    def _channel(self, archive: str, book: str) -> Optional[int]:
        try:
            info = (self.books.join._read(archive, "books.json") or {}).get(book) or {}
            if info.get("channel") is not None:
                return int(info["channel"])
        except Exception:  # noqa: BLE001 — a coordinate not read is asked of the chain below
            pass
        try:
            ch = self.books.channel_of(archive, book)
            return int(ch) if ch is not None else None
        except Exception:  # noqa: BLE001 — the door cannot answer: unknown, never "no seat"
            return None

    def _seat(self, archive: str, channel: int, address: str) -> tuple:
        """`(seat | None, why)`: the address's OWN seat on the book's channel, read from the chain. `why` is set
        when the chain could not be read, which is not the same as "no seat"."""
        if self._reader is None:
            return None, "this room has no chain reader"
        reader, why = self._reader(archive)
        if reader is None:
            return None, why or "the chain cannot be read here"
        try:
            members = {channel: {"actants": set(reader.channel_actants(channel)),
                                 "listeners": set(reader.channel_listeners(channel))}}
        except Exception as exc:  # noqa: BLE001 — a seat not read is unknown
            return None, f"could not read the seats on channel {channel}: {type(exc).__name__}: {exc}"
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        return seat_of(members, channel, address), None

    def _me(self, archive: str) -> tuple:
        identity = self.books.join.active_identity(archive)
        address = self.books.join.address(archive, identity) if identity else None
        return identity, address

    def _label(self, archive: str, book: str) -> Optional[str]:
        try:
            for b in self.books.books(archive):
                if b.get("uuid") == book:
                    return b.get("label")
        except Exception:  # noqa: BLE001 — a label is decoration
            pass
        return None

    def _entries(self, archive: str, book: str) -> list:
        """This identity's filed `request_keys` for the book, newest first. A log that cannot be read raises
        KeyRequestError: unreadable is unknown, never "not asked" (a duplicate could be filed over it)."""
        try:
            log = self.books.my_requests(archive)
        except Exception as exc:  # noqa: BLE001
            raise KeyRequestError(f"the room could not read its filed requests ({type(exc).__name__}: {exc}); "
                                  "nothing was filed") from exc
        return [e for e in log if e.get("kind") == KIND and e.get("target") == book]

    def sheet(self, archive: str, book: str) -> dict:
        identity, address = self._me(archive)
        channel = self._channel(archive, book)
        seat, why = (None, "the book's channel is not known") if channel is None else \
            self._seat(archive, channel, address) if address else (None, "no identity acts here")
        sheet = {"archive": archive, "book": book, "label": self._label(archive, book), "identity": identity,
                 "address": address, "channel": channel, "seat": seat, "seat_why": why, "kind": KIND,
                 "params": params_for(book)}
        sheet["digest"] = digest_of(sheet)
        return sheet

    def state(self, archive: str, book: str, *, collect: bool = True) -> dict:
        """`{state, ...}`, `state` one of STATES. `collect=False` reads without unwrapping a delivered key."""
        if book in self.books._held(archive):
            return {"state": "has_key", "book": book}
        sheet = self.sheet(archive, book)
        base = {"book": book, "channel": sheet["channel"], "address": sheet["address"],
                "identity": sheet["identity"], "seat": sheet["seat"]}
        if not sheet["address"]:
            return {**base, "state": "unknown", "why": sheet["seat_why"] or "no identity acts here"}
        # THE REQUEST LOG FIRST: an answer already given (a delivery above all) stands whether or not the chain can
        # be read now or the seat is still held (a delivered key is never taken back)
        try:
            entries = self._entries(archive, book)
        except KeyRequestError as exc:
            return {**base, "state": "unknown", "why": str(exc)}
        if entries:
            e = entries[0]            # newest first (my_requests sorts)
            res, status = _result_of(e), e.get("status")
            row = {**base, "request": {"uuid": e.get("uuid"), "filed_at": e.get("filed_at"), "status": status,
                                       "status_source": e.get("status_source")}}
            if e.get("status_source") == "pending-anchor":
                return {**row, "state": "pending", "why": "filed; anchoring on the chain"}
            if status == "done":
                got = None
                if collect and self._collect is not None:
                    try:
                        got = self._collect(archive)
                    except Exception as exc:  # noqa: BLE001 — the answer stands; the pick-up is retried
                        got = {"errors": {book: f"{type(exc).__name__}: {exc}"}}
                if book in self.books._held(archive):
                    v1 = book in ((got or {}).get("v1_for_born_native") or [])
                    return {**row, "state": "has_key", "delivered": True, **({"v1_for_born_native": True} if v1 else {})}
                err = (got or {}).get("errors", {}).get(book)
                return {**row, "state": "delivered", "collected": False,
                        "why": "your custodian delivered the key; the room has not unwrapped it yet"
                               + (f" ({err})" if err else "")}
            if status in _REFUSED or (res.get("status") == "refused" and res.get("final")):
                final = bool(res.get("final", status == "rejected"))
                return {**row, "state": "refused", "final": final, "sheet": sheet, "code": res.get("code"),
                        "why": res.get("reason") or e.get("response") or f"your custodian answered {status}"}
            if status in _OPEN:
                why = res.get("reason") if res.get("status") in ("refused", "deferred", "failed") else None
                return {**row, "state": "pending", "code": res.get("code"),
                        "why": (f"with your custodian: {why}" if why else "with your custodian")}
            return {**row, "state": "pending", "why": f"status {status}"}
        if sheet["seat"] is None:
            if sheet["seat_why"]:
                return {**base, "state": "unknown", "why": sheet["seat_why"]}
            return {**base, "state": "no_seat",
                    "why": (f"{sheet['address']} holds no seat on this book, so there is no key to ask for. "
                            "An actant above it can seat this address; the key follows the seat on request.")}
        return {**base, "state": "ask", "sheet": sheet}

    # -- the person's yes ---------------------------------------------------------------------------
    def file(self, archive: str, book: str, digest: Optional[str]) -> dict:
        """File the ONE request the sheet showed. Refuses (400/409) when the digest is not the current sheet, when
        the address holds no seat, when its key is already held, or when a request of this address is open."""
        with self._lock_for(archive, book):
            return self._file_locked(archive, book, digest)

    def _lock_for(self, archive: str, book: str) -> threading.Lock:
        """One lock per (archive, identity, book): the state check and the filing are one step, so two tabs (or a
        retry) file once and the second reads the first as pending."""
        with _LOCKS_GUARD:
            return _LOCKS.setdefault((archive, self.books.join.active_identity(archive), book), threading.Lock())

    def _file_locked(self, archive: str, book: str, digest: Optional[str]) -> dict:
        cur = self.state(archive, book, collect=False)
        if cur["state"] == "has_key":
            raise KeyRequestError("the room already holds this book's key: nothing to ask for")
        if cur["state"] in ("no_seat", "unknown"):
            raise KeyRequestError(cur.get("why") or "this address holds no seat on the book")
        if cur["state"] in ("pending", "delivered"):
            raise KeyRequestError(f"a request for this book's key from {cur['address']} is already "
                                  f"{cur['state']}: nothing was filed")
        sheet = self.sheet(archive, book)
        if not digest or digest != sheet["digest"]:
            raise KeyRequestStale("what would be filed is not what the sheet showed: nothing was filed; "
                                  "read the sheet again")
        entry = self.books.file_request(archive, KIND, book, json.dumps(params_for(book)),
                                        description="a seated address asks for the key of its book")
        return {"filed": True, "request": {k: entry.get(k) for k in ("uuid", "path", "filed_at", "anchor")},
                "address": sheet["address"], "book": book, "state": "pending",
                "note": "filed from this address; the custodian answers, and the key is picked up when delivered"}
