"""Share a folder: ask the archive's drive (mnemdrive) for a link into one folder of a book.

A drive link is a URL on the drive (`https://<drive>/l/<token>`): a READ link lets whoever holds it list and
download the folder; an UPLOAD link lets them drop files into it. The drive files the link's record in the book
as its own seat, so the room pushes nothing — but asking is still an act in the person's name, and it is signed
with their OWN identity:

  - the room is never given the drive's API bearer. Each ask is signed under `content.reqauth` (the chain key
    signs a ten-minute delegation for a throwaway device key; the device key signs the request), through the
    signing seam the room already pushes with (`signer_for`: the book's worktree signer). The key stays in its
    keyring;
  - the signed token is bound to the exact body, the book, and the DRIVE THE ROOM WAS TOLD ABOUT
    (`content.drive_sign`). The body names the drive URL from this room's own setting — never the name a server
    gives for itself — so an ask sent to the wrong host opens nothing on the right one;
  - the drive mints only when the signer is a WRITER of the book (an actant on its channel).

THE LINK IS SHOWN ONCE. The drive answers the URL to the mint and never again (its token is stored nowhere);
this module returns it to the caller and writes it to no file and no log.

NEEDS the archivist's `content.drive_sign` (in the vendored copy once it is bumped past the drive's signed
lane): without it `available()` is false, the page hides Share, and the routes answer 501.

The drive URL is a per-archive setting (the workspace's settings.json, `drive_base`).

IS THIS BOOK ON THE DRIVE? The drive answers `GET {drive}/status/{book}?channel=N` (public, unsigned) with a
`state`: `on` (its seat writes the book and holds the key), `key_pending` (seated, the key not yet delivered),
`off`, `unknown` (the drive does not serve this book) or `unreadable`. `status()` reads it — cached a minute
per (archive, identity, book), since the home page asks once per row, with a short timeout of its own; a drive
that cannot be reached is remembered per (archive, identity) for the same minute, so one failure answers every
row — and adds this room's own `connect_drive` ask for the book. `connect()` files that ask (`connect_drive`,
target = the book, params `{reason?}` only: the seat is never named by the requester), and only for a book this
room holds that a fresh read says is `off`, with no ask for it still waiting. Connecting is a chain write the
CUSTODIAN approves; the room only files the ask.
NEEDS the archivist's `connect_drive` request kind: without it `connect_supported()` is false and connect is
refused with a sentence.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Optional

from .residents import check_hands_url
from .session import JoinError

#: an ss58 address, as a drive's seat must be before it goes into a request to the custodian
_SS58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{46,48}")

SETTINGS_KEY = "drive_base"
UNAVAILABLE = ("sharing a folder needs the archivist's signed mnemdrive lane (content.drive_sign) — this room's "
               "vendored archivist predates it; update the room")
UNAVAILABLE_HELD = ("held files need the archivist's mnemdrive held-file lane (mnemdrive security S5a) — this room's "
                    "vendored archivist predates it; update the room")
#: the drive's own word for "my seat cannot write this book" — passed through so the page can offer the request
DRIVE_NOT_ACTANT = "drive_not_actant"
#: what the drive's status route may answer; anything else is read as `unreadable`
DRIVE_STATES = ("on", "key_pending", "off", "unknown", "unreadable")
#: how long a book's drive status is kept in memory (the home page asks once per row)
STATUS_TTL = 60.0
#: the status route is public and cheap; a drive that takes longer than this is answered as unreachable
STATUS_TIMEOUT = 4.0
#: what a book id looks like — a connect ask names a book, and only a real one
_BOOK_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.I)
CONNECT_UNSUPPORTED = ("connecting a book to mnemdrive needs the archivist's `connect_drive` request kind — "
                       "this room's vendored archivist predates it; update the room")
#: a request still waiting on the custodian, in `my_requests`' words
_WAITING = ("pending", "in_progress", "pending-anchor")


def _scan_view(got: dict) -> dict:
    """What the sheet shows of a folder scan: its state and, per book, the counts and the flagged paths."""
    out = {k: got[k] for k in ("state", "phase", "trigger") if k in got}
    books = got.get("books") if isinstance(got.get("books"), dict) else {}
    keep = ("scanned", "flagged", "cleared", "pushed")
    out["books"] = {str(b): {k: v[k] for k in keep if k in v} | {"failed": len(v.get("failed") or []),
                                                                  "skipped": len(v.get("skipped") or [])}
                    for b, v in books.items() if isinstance(v, dict)}
    return out


class DriveRefused(JoinError):
    """The drive said no. `status` is its HTTP status; `payload` is what the page may act on (never a secret)."""

    def __init__(self, message: str, *, status: int, payload: Optional[dict] = None):
        super().__init__(message)
        self.status, self.payload = status, dict(payload or {})


def check_drive_url(url: Any) -> str:
    """https://<host>[/…] — or http only to this machine. The same wall as every hosted URL the room is told."""
    try:
        return check_hands_url(url)
    except JoinError as e:
        raise JoinError(str(e).replace("the hands URL", "the mnemdrive URL")) from None


def file_type_choices() -> list:
    """The categories an upload link may be limited to, for the Share sheet: name, label, whether a new link
    takes it by default (`content.drive_types`, the drive's own table)."""
    from content import drive_types as dt
    return [{"name": c, "label": dt.LABELS[c], "default": c in dt.DEFAULT_TYPES} for c in dt.CATEGORIES]


def parse_types(raw: Any) -> Optional[list]:
    """The mint form's `types`: empty or `any` → None (any file, as before the filter); otherwise a comma list
    of categories, checked against the table (`JoinError` names the unknown ones)."""
    from content import drive_types as dt
    text = str(raw or "").strip()
    if not text or text.lower() == "any":
        return None
    try:
        return dt.normalize_types([t for t in text.split(",") if t.strip()])
    except ValueError as e:
        raise JoinError(f"that link cannot be asked for: {e}") from None


class DriveLinksService:
    def __init__(self, books, *, http: Any = None, clock: Callable[[], float] = time.time):
        self.books = books
        self._http, self.clock = http, clock
        self._status_cache: dict = {}      # (archive, identity, book) -> (at, drive's answer)
        self._requests_cache: dict = {}    # (archive, identity) -> (at, my_requests rows)
        self._unreachable: dict = {}       # (archive, identity) -> (at, the unreachable answer)
        self._lock = threading.Lock()      # guards the three maps above
        self._asked_locks: dict = {}       # (archive, identity) -> Lock: one my_requests read at a time

    # ------------------------------------------------------------------ the setting
    def drive(self, archive: str) -> dict:
        settings = self.books.join._read(archive, "settings.json") or {}
        return {"url": settings.get(SETTINGS_KEY) or None}

    def set_drive(self, archive: str, url: Optional[str]) -> dict:
        from content.keyring import atomic_write_text
        ws = self.books.join.workspace(archive)
        if not os.path.isdir(ws):
            raise JoinError(f"{archive}: no such archive in this room")
        settings = self.books.join._read(archive, "settings.json") or {}
        if url:
            settings[SETTINGS_KEY] = check_drive_url(url)
        else:
            settings.pop(SETTINGS_KEY, None)
        self._forget(archive)               # another drive answers for these books now
        atomic_write_text(os.path.join(ws, "settings.json"), json.dumps(settings, indent=2), mode=0o600)
        return self.drive(archive)

    def _url(self, archive: str) -> str:
        url = self.drive(archive)["url"]
        if not url:
            raise JoinError(f"{archive}: no mnemdrive URL is set — set it in the Share sheet "
                            f"(your custodian knows it: https://drive.<their domain>)")
        return check_drive_url(url)

    # ------------------------------------------------------------------ transport + signing (the seams)
    @staticmethod
    def available() -> bool:
        """Whether the archivist this room runs on carries the drive's signed lane (`content.drive_sign`)."""
        try:
            import content.drive_sign  # noqa: F401
            return True
        except ImportError:
            return False

    @staticmethod
    def held_supported() -> bool:
        """Whether the archivist this room runs on carries the drive's held-file lane (mnemdrive security S5a)."""
        try:
            from content import drive_sign as ds
        except ImportError:
            return False
        return hasattr(ds, "HELD_DECIDE_SCOPE")

    @staticmethod
    def scan_supported() -> bool:
        """Whether the archivist this room runs on carries the drive's folder scan (mnemdrive security S6)."""
        try:
            from content import drive_sign as ds
        except ImportError:
            return False
        return hasattr(ds, "SCAN_SCOPE")

    @staticmethod
    def connect_supported() -> bool:
        """Whether the archivist this room runs on knows the `connect_drive` request kind."""
        try:
            from physical import requests as preq
        except ImportError:
            return False
        return "connect_drive" in tuple(getattr(preq, "REQUEST_KINDS", ()) or ())

    @property
    def http(self):
        if self._http is None:
            import httpx
            self._http = httpx.Client(timeout=60, follow_redirects=False)
        return self._http

    def signer_for(self, archive: str, book: str):
        """THE SIGNING SEAM: the signer this room pushes `book` with (its worktree's). Only `.ss58_address` and
        `.sign(message)` are used — the key stays where it is."""
        return self.books.worktree(archive, book)[1]

    def _envelope(self, archive: str, book: str, scope: str, body: dict) -> dict:
        from content.drive_sign import signed_envelope
        signer = self.signer_for(archive, book)
        address = getattr(signer, "ss58_address", None)
        if not address:
            raise JoinError(f"{archive}: no identity to sign with — join first")

        def chain_sign(message: bytes) -> str:
            sig = signer.sign(message)
            return sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig).removeprefix("0x")
        return signed_envelope(address, chain_sign, scope, body, now=int(self.clock()),
                               nonce=secrets.token_urlsafe(18))

    @staticmethod
    def _call(what: str, send: Callable[[], Any]):
        """One request to the drive. A drive that cannot be reached, or stops answering, is a sentence on the
        sheet, never a 500 — and a mint that timed out may still have made a link, so the sentence says
        where to look."""
        try:
            return send()
        except OSError as e:                     # httpx.TransportError is not an OSError; caught below
            raise JoinError(f"mnemdrive could not be reached for {what} ({type(e).__name__}); if you were "
                            f"making a link, check the live links before making another") from None
        except Exception as e:  # noqa: BLE001 — httpx's transport errors, without importing httpx here
            if type(e).__module__.split(".")[0] == "httpx":
                raise JoinError(f"mnemdrive could not be reached for {what} ({type(e).__name__}); if you "
                                f"were making a link, check the live links before making another") from None
            raise

    @staticmethod
    def _answer(r, what: str) -> dict:
        try:
            got = r.json()
        except ValueError:
            got = {}
        got = got if isinstance(got, dict) else {}
        if r.status_code >= 400:
            detail = got.get("detail")
            if got.get("code") == DRIVE_NOT_ACTANT:
                if not _SS58.fullmatch(str(got.get("seat") or "")):
                    raise DriveRefused("mnemdrive says it cannot write this book, without a seat address",
                                       status=r.status_code)
                if DriveLinksService.connect_supported():
                    advice = ("Connect this book to mnemdrive from the mnemdrive sheet (it files connect_drive for "
                              "the custodian to approve), then share again.")
                else:
                    advice = "Ask the custodian to grant it write (grant_write) on this book, then share again."
                raise DriveRefused(
                    f"mnemdrive cannot write this book yet: its seat {got.get('seat')} is not a writer here. "
                    f"{advice}",
                    status=r.status_code, payload={"code": DRIVE_NOT_ACTANT, "seat": got.get("seat")})
            if r.status_code == 401:
                detail = ("mnemdrive did not accept the signature — check the mnemdrive URL is mnemdrive's own "
                          "address and this machine's clock is right")
            raise DriveRefused(f"mnemdrive refused {what} ({r.status_code}): {detail or (r.text or '')[:300]}",
                               status=r.status_code)
        return got

    def _coords(self, archive: str, book: str) -> tuple:
        return self._url(archive), int(self.books.coords(archive, book)["channel"])

    # ------------------------------------------------------------------ what the page asks
    def about(self, archive: str) -> dict:
        """The drive's seat and whether it takes signed asks — unsigned, public. `named` is what the drive
        calls itself: when it is not the URL this room was told, signed asks will be refused, and the page
        says which URL to set. A URL that is one of the drive's other `names` still matches; `prefer` then
        names its main address, which the page suggests gently (minting stays allowed)."""
        url = self._url(archive)
        r = self._call("its description", lambda: self.http.get(url + "/signed/about"))
        if r.status_code != 200:
            raise JoinError(f"{url} did not answer as mnemdrive ({r.status_code}) — check the mnemdrive URL")
        got = r.json() if callable(getattr(r, "json", None)) else {}
        got = got if isinstance(got, dict) else {}
        named = got.get("drive") if isinstance(got.get("drive"), str) else None
        # a drive may answer at more than one name (an old name kept for links already sent): an ask bound to
        # any of them is bound to it. Older drives list none, and their one name is `drive`.
        names = [n.rstrip("/") for n in (got.get("names") or [named]) if isinstance(n, str) and n]
        matches = url in names or url == (named or "").rstrip("/")
        out = {"url": url, "named": named, "names": names, "matches": matches,
               "seat": got.get("seat") or None, "signed": got.get("signed") is True}
        # the file-type categories this drive can limit an upload link to; an older drive lists none and
        # refuses the field, so the sheet does not offer a filter it would not keep
        types = got.get("types")
        out["types"] = [t for t in types if isinstance(t, str)] if isinstance(types, list) else []
        if out["matches"] and named and url != named.rstrip("/"):
            out["prefer"] = named
        return out

    def _guard_identity(self, archive: str, expect_identity: Optional[str], what: str, again: str) -> None:
        """An act confirmed as one identity is never done by another."""
        acting = self.books.join.active_identity(archive)
        if expect_identity and expect_identity != acting:
            now = acting or "no identity (several are here and none is chosen)"
            raise JoinError(f"you confirmed this {what} as {expect_identity}, and the room now acts as {now} — "
                            f"nothing was asked. Switch back, or {again}.")

    def mint(self, archive: str, book: str, *, mode: str, folder: str, who: str, ttl_days: int,
             expect_identity: Optional[str] = None, types: Optional[list] = None) -> dict:
        """Ask for a link. `expect_identity` is the identity the person was shown when they confirmed: an ask
        confirmed as one identity is never signed by another. `types` limits an upload link to those file-type
        categories (`content.drive_types`); None takes any file."""
        from content import drive_sign as ds
        if "@" in (who or ""):
            # the link's record is anchored in the book for good: it names a person, it never holds an address
            raise JoinError("“who is it for” is a name, not an email — the link's record stays in the book; "
                            "send the link to their address yourself")
        self._guard_identity(archive, expect_identity, "link", "open Share again")
        url, channel = self._coords(archive, book)
        try:
            body = ds.mint_body(drive=url, book=book, channel=channel, mode=mode, path=folder, who=who,
                                ttl_days=ttl_days, allow_types=types)
        except ValueError as e:
            raise JoinError(f"that link cannot be asked for: {e}") from None
        env = self._envelope(archive, book, ds.MINT_SCOPE, body)
        r = self._call("the link", lambda: self.http.post(url + "/signed/links", json=env))
        said = getattr(r, "text", "") or ""
        if types and r.status_code == 400 and "unknown field" in said and "allow_types" in said:
            raise DriveRefused("this mnemdrive cannot limit file types yet — choose “any file”, or wait until "
                               "mnemdrive is updated; no link was made", status=400)
        got = self._answer(r, "the link")
        if not isinstance(got.get("url"), str) or not got.get("jti"):
            raise JoinError("mnemdrive answered without a link")
        if not got["url"].startswith(url + "/l/"):
            raise JoinError("mnemdrive answered with a link that is not on mnemdrive — it was not shown")
        return {"url": got["url"], "jti": got["jti"], "mode": got.get("mode"), "path": got.get("path"),
                "expires_at": got.get("expires_at"), "for": who, "types": list(body.get("allow_types") or [])}

    def links(self, archive: str, book: str, folder: str = "/") -> dict:
        """The live links at or under `folder` — status only; the drive never repeats a link's URL."""
        from content import drive_sign as ds
        url, channel = self._coords(archive, book)
        try:
            body = ds.list_body(drive=url, book=book, channel=channel, path=folder or "/")
        except ValueError as e:
            raise JoinError(f"that folder cannot be listed: {e}") from None
        env = self._envelope(archive, book, ds.LIST_SCOPE, body)
        got = self._answer(self._call("the list of links", lambda: self.http.get(
            url + "/signed/links", headers={ds.HEADER: ds.to_header(env)})), "the list of links")
        keep = ("jti", "mode", "path", "issued_at", "expires_at", "ttl_days", "issued_for", "issued_by",
                "issued_by_address", "allow_types", "bytes_uploaded", "files_uploaded", "downloads", "last_used_at",
                "mine")
        rows = [{k: r[k] for k in keep if k in r} for r in got.get("links") or [] if isinstance(r, dict)]
        return {"links": rows, "folder": folder or "/"}

    def revoke(self, archive: str, book: str, jti: str, reason: Optional[str] = None) -> dict:
        from content import drive_sign as ds
        url, channel = self._coords(archive, book)
        try:
            body = ds.revoke_body(drive=url, book=book, channel=channel, jti=jti, reason=reason or None)
        except ValueError as e:
            raise JoinError(f"that link cannot be revoked: {e}") from None
        env = self._envelope(archive, book, ds.REVOKE_SCOPE, body)
        r = self._call("the revoke", lambda: self.http.post(f"{url}/signed/links/{jti}/revoke", json=env))
        got = self._answer(r, "the revoke")
        return {"jti": got.get("jti") or jti, "revoked_at": got.get("revoked_at")}

    # ------------------------------------------------------------------ files the drive's threat scan held
    def held(self, archive: str, book: str, folder: str = "/") -> dict:
        """The files mnemdrive HELD at or under `folder` (a scan found something in them): never sealed into the
        book, kept in quarantine for a writer of the book to release or discard. The finding's name is shown
        here — a writer may read the scan record anyway."""
        from content import drive_sign as ds
        if not self.held_supported():
            raise JoinError(UNAVAILABLE_HELD)
        url, channel = self._coords(archive, book)
        try:
            body = ds.held_list_body(drive=url, book=book, channel=channel, path=folder or "/")
        except ValueError as e:
            raise JoinError(f"that folder cannot be listed: {e}") from None
        env = self._envelope(archive, book, ds.HELD_LIST_SCOPE, body)
        got = self._answer(self._call("the held files", lambda: self.http.get(
            url + "/signed/held", headers={ds.HEADER: ds.to_header(env)})), "the held files")
        keep = ("path", "size", "verdict", "findings", "scanned_at", "held_object", "allowed_category", "engine",
                "coverage", "release")
        rows = [{k: r[k] for k in keep if k in r} for r in got.get("held") or [] if isinstance(r, dict)]
        return {"held": rows, "folder": folder or "/"}

    def decide(self, archive: str, book: str, *, path: str, held_object: str, action: str,
               expect_identity: Optional[str] = None) -> dict:
        """Release (seal it into the book as it is — an override, not scanned again) or discard (drop it) ONE held
        file. A chain write signed with the person's key: the page asks first, and names the identity it showed."""
        from content import drive_sign as ds
        if not self.held_supported():
            raise JoinError(UNAVAILABLE_HELD)
        self._guard_identity(archive, expect_identity, "decision", "open the held files again")
        url, channel = self._coords(archive, book)
        try:
            body = ds.decide_body(drive=url, book=book, channel=channel, path=path, held_object=held_object,
                                  action=action)
        except ValueError as e:
            raise JoinError(f"that cannot be decided: {e}") from None
        env = self._envelope(archive, book, ds.HELD_DECIDE_SCOPE, body)
        got = self._answer(self._call("the decision", lambda: self.http.post(url + "/signed/held/decide",
                                                                              json=env)), "the decision")
        keep = ("state", "path", "kuri", "disposition", "decided_by", "decided_at", "detail")
        return {k: got[k] for k in keep if k in got}

    def scan(self, archive: str, book: str, folder: str, *, expect_identity: Optional[str] = None) -> dict:
        """Ask mnemdrive to scan `folder` again now (older files included). It files a new scan record for each file
        in ONE commit in the book — a chain write the drive's seat makes, asked for in the person's name."""
        from content import drive_sign as ds
        if not self.scan_supported():
            raise JoinError(UNAVAILABLE_HELD)
        self._guard_identity(archive, expect_identity, "scan", "open the Share sheet again")
        url, channel = self._coords(archive, book)
        try:
            body = ds.scan_body(drive=url, book=book, channel=channel, path=folder or "/")
        except ValueError as e:
            raise JoinError(f"that folder cannot be scanned: {e}") from None
        env = self._envelope(archive, book, ds.SCAN_SCOPE, body)
        got = self._answer(self._call("the scan", lambda: self.http.post(url + "/signed/scan", json=env)),
                           "the scan")
        return _scan_view(got)

    def scan_status(self, archive: str, book: str, folder: str) -> dict:
        from content import drive_sign as ds
        if not self.scan_supported():
            raise JoinError(UNAVAILABLE_HELD)
        url, channel = self._coords(archive, book)
        try:
            body = ds.scan_body(drive=url, book=book, channel=channel, path=folder or "/")
        except ValueError as e:
            raise JoinError(f"that folder cannot be read: {e}") from None
        env = self._envelope(archive, book, ds.SCAN_SCOPE, body)
        got = self._answer(self._call("the scan", lambda: self.http.get(
            url + "/signed/scan", headers={ds.HEADER: ds.to_header(env)})), "the scan")
        return _scan_view(got)

    # ------------------------------------------------------------------ is the book on the drive?
    def _ident(self, archive: str):
        """The identity acting on `archive`: part of every cache key here, because two identities on one
        archive have two drive settings, two holdings and two filed logs."""
        return self.books._ident(archive)

    def _forget(self, archive: str, book: Optional[str] = None) -> None:
        with self._lock:
            for k in list(self._status_cache):
                if k[0] == archive and (book is None or k[2] == book):
                    self._status_cache.pop(k, None)
            for k in list(self._requests_cache):
                if k[0] == archive:
                    self._requests_cache.pop(k, None)
            for k in list(self._unreachable):
                if k[0] == archive:
                    self._unreachable.pop(k, None)

    def _status_get(self, url: str):
        """THE STATUS READ: its own short timeout, never the 60 s the signed asks get — the home page asks
        once per row, and a drive that hangs must not hold a worker per row for a minute."""
        return self.http.get(url, timeout=STATUS_TIMEOUT)

    def _drive_status(self, archive: str, book: str, *, fresh: bool = False) -> dict:
        """What the drive says about this book — never raises: every failure is a state with a reason. An
        answer marked `_keep: False` is not cached (a book with no coordinates: any GET could name one).
        A drive found unreachable is remembered per (archive, identity) for STATUS_TTL — one failure
        answers every row — unless `fresh`."""
        from urllib.parse import quote
        url = self.drive(archive)["url"]
        if not url:
            return {"state": "no_drive", "reason": "no mnemdrive URL is set for this archive"}
        try:
            url = check_drive_url(url)
            channel = int(self.books.coords(archive, book)["channel"])
        except (JoinError, ValueError, TypeError, KeyError) as e:
            return {"state": "unreadable", "drive": url, "reason": str(e), "_keep": False}
        dkey = (archive, self._ident(archive))
        if not fresh:
            with self._lock:
                down = self._unreachable.get(dkey)
            if down and self.clock() - down[0] < STATUS_TTL and down[1].get("drive") == url:
                return dict(down[1])
        try:
            r = self._call("the book's status", lambda: self._status_get(
                f"{url}/status/{quote(book, safe='')}?channel={channel}"))
        except JoinError as e:
            return self._down(dkey, {"state": "unreachable", "drive": url, "reason": str(e).split(";")[0]})
        if r.status_code == 404:
            return {"state": "unsupported", "drive": url,
                    "reason": "this mnemdrive does not report a book's status (an older mnemdrive)"}
        try:
            got = r.json()
        except ValueError:
            got = None
        if r.status_code != 200 or not isinstance(got, dict):
            return self._down(dkey, {"state": "unreachable", "drive": url,
                                     "reason": f"mnemdrive answered {r.status_code}"})
        state = got.get("state")
        if state not in DRIVE_STATES:
            return {"state": "unreadable", "drive": url, "reason": f"mnemdrive answered a state it should not: "
                                                                  f"{str(state)[:40]!r}"}
        seat = got.get("seat")
        out = {"state": state, "drive": url, "seat": seat if isinstance(seat, str) and _SS58.fullmatch(seat) else None,
               "read_links": got.get("read_links") is not False}
        if state == "unreadable":
            out["reason"] = "mnemdrive could not read this book's seats on the chain"
        return out

    def _down(self, dkey: tuple, answer: dict) -> dict:
        with self._lock:
            self._unreachable[dkey] = (self.clock(), dict(answer))
        return answer

    def _filed(self, archive: str) -> list:
        """This room's filed-request log (requests-filed.json) — a damaged one reads as no asks."""
        try:
            with open(os.path.join(self.books.join.workspace(archive), "requests-filed.json"),
                      encoding="utf-8") as f:
                log = json.load(f)
        except (OSError, ValueError, JoinError):
            return []
        return [e for e in log if isinstance(e, dict)] if isinstance(log, list) else []

    def _asked_lock(self, rkey: tuple):
        with self._lock:
            return self._asked_locks.setdefault(rkey, threading.Lock())

    def _asked(self, archive: str, book: str, *, fresh: bool = False) -> Optional[dict]:
        """The newest of THIS room's asks to put `book` on the drive: a `connect_drive` naming it, or the
        `create_book` with `drive: true` whose reply made it. Its live status costs a request-book read, so
        it is only read when such an ask exists, kept for a minute per (archive, identity), and read by one
        caller at a time — the rows of the home page that arrive together share one read."""
        try:
            created = self.books._created_books(archive)
        except Exception:  # noqa: BLE001 — a mailbox that cannot be read names no created book
            created = {}
        mine = [e for e in self._filed(archive) if isinstance(e.get("uuid"), str) and (
            (e.get("kind") == "connect_drive" and e.get("target") == book)
            or (e.get("kind") == "create_book" and e.get("drive") is True
                and (created.get(book) or {}).get("uuid") == e["uuid"]))]
        if not mine:
            return None
        newest = max(mine, key=lambda e: str(e.get("filed_at") or ""))
        rkey = (archive, self._ident(archive))
        with self._asked_lock(rkey):
            with self._lock:
                at, rows = self._requests_cache.get(rkey, (None, None))
            if fresh or at is None or self.clock() - at >= STATUS_TTL:
                try:
                    rows = self.books.my_requests(archive)
                except Exception:  # noqa: BLE001 — the ask stands; its status is simply not known
                    rows = []
                with self._lock:
                    self._requests_cache[rkey] = (self.clock(), rows)
        live = next((r for r in rows or [] if r.get("uuid") == newest["uuid"]), {})
        status = live.get("status") or live.get("status_source") or "unknown"
        return {"kind": newest["kind"], "uuid": newest["uuid"], "status": status,
                "waiting": status in _WAITING}

    def status(self, archive: str, book: str) -> dict:
        """`{state, seat, drive, read_links, asked, reason?}` for the chip and the row marker."""
        key = (archive, self._ident(archive), book)
        with self._lock:
            hit = self._status_cache.get(key)
        if hit and self.clock() - hit[0] < STATUS_TTL:
            got = hit[1]
        else:
            got = self._drive_status(archive, book)
            if got.pop("_keep", True):
                with self._lock:
                    self._status_cache[key] = (self.clock(), got)
        out = {"state": got["state"], "seat": got.get("seat"), "drive": got.get("drive"),
               "read_links": got.get("read_links"), "asked": self._asked(archive, book)}
        if got.get("reason"):
            out["reason"] = got["reason"]
        return out

    def connect(self, archive: str, book: str, *, reason: Optional[str] = None,
                expect_identity: Optional[str] = None) -> dict:
        """File `connect_drive` for `book` in the person's name. The custodian approves it; the drive's seat is
        read by the fulfiller from the custodian's own configuration, so nothing here names an address.

        Filed only for a book this room holds (a uuid with coordinates), that a FRESH read of mnemdrive says
        is `off`, and that has no ask of this room's still waiting on the custodian."""
        if not self.connect_supported():
            raise JoinError(CONNECT_UNSUPPORTED)
        self._url(archive)                               # no drive URL: a sentence, before anything is filed
        self._guard_identity(archive, expect_identity, "ask", "open the mnemdrive sheet again")
        if not _BOOK_UUID.match(book or ""):
            raise JoinError(f"{book!r} is not a book id — nothing was asked")
        self.books.coords(archive, book)                 # a book this room holds, or a sentence
        self._forget(archive, book)
        now = self._drive_status(archive, book, fresh=True)
        if now.pop("_keep", True):
            with self._lock:
                self._status_cache[(archive, self._ident(archive), book)] = (self.clock(), now)
        state = now["state"]
        if state == "on":
            raise JoinError("this book is already on mnemdrive — nothing was asked")
        if state == "key_pending":
            raise JoinError("mnemdrive is already seated on this book and waits for its key — nothing was asked")
        if state != "off":
            raise JoinError(f"mnemdrive did not say this book is off it ({state}"
                            f"{': ' + now['reason'] if now.get('reason') else ''}) — nothing was asked. "
                            f"Try again once mnemdrive answers.")
        asked = self._asked(archive, book, fresh=True)
        if asked and asked.get("waiting"):
            raise JoinError(f"an ask to put this book on mnemdrive is already waiting on the custodian "
                            f"({asked['kind']} {str(asked['uuid'])[:8]}, {asked['status']}) — nothing was asked")
        params = {"reason": reason.strip()} if reason and reason.strip() else None
        entry = self.books.file_request(archive, "connect_drive", book,
                                        json.dumps(params) if params else None, None,
                                        "connect this book to mnemdrive", None)
        self._forget(archive, book)
        return entry
