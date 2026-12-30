"""Where this person is seated, from the archive's relay: for a room that cannot ask the chain itself.

A self-hosted archive's chain answers only on its own network, and the relay in front of it is no way to query it. It answers one
question about access: which channels is the address that ASKS seated on, and as what (chain-relay `seats.py`). The person's own
key signs the question, on this computer; the signature names the archive and the minute, is good for nothing else, and writes
nothing. An identity held in a browser wallet is not asked to sign for a page that opens: it keeps the plain line of before.

It only looks: a sleeping chain is not woken by it and does not stay up for it.
"""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from .session import JoinError

TIMEOUT = 15.0
SEATS = ("actant", "listener")


class NotNow(Exception):
    """The relay can answer this and did not this time. Its text is for a person."""


def words(genesis: str, address: str, at: int) -> str:
    """What is signed: byte for byte the relay's own `seats.words`."""
    return f"Which places am I seated on?\narchive {genesis}\naddress {address}\nat {at}"


def _http(url: str, headers: dict, timeout: float) -> tuple:  # pragma: no cover - the real thing
    """(status, body); (0, b"") when nothing answered."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:  # noqa: S310 - the archive's own relay
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        except (OSError, ValueError, http.client.HTTPException):
            return e.code, b""
    except (OSError, ValueError, http.client.HTTPException):
        return 0, b""


def ask(books: Any, archive: str, *, http: Callable[[str, dict, float], tuple] = _http, clock: Callable[[], float] = time.time) -> Optional[dict]:
    """`{address, complete, why, seats}`, or None when this way cannot say: another door to the chain, an older relay, a
    wallet identity. Raises NotNow when it could and did not."""
    try:
        return _ask(books, archive, books.join.active_identity(archive), http, clock)
    except JoinError:                       # no identity yet, or no key to sign with: this way cannot say
        return None


def _ask(books: Any, archive: str, identity: Any, http: Callable, clock: Callable[[], float]) -> Optional[dict]:
    door = books._relay_door(archive)
    genesis = str(books.join.join_response(archive).get("genesis") or "").lower()
    if not door or not genesis:
        return None
    signer = books.join.chain_signer(archive, identity, what=f"the Reading Room: your seats on {archive}")
    if getattr(signer, "extension", False):
        return None
    if books.join.active_identity(archive) != identity:
        raise NotNow("the room began to act as someone else meanwhile")     # its token is not sent with this one's name
    url, token = door
    address, at = signer.ss58_address, int(clock())
    code, raw = http(url.rstrip("/") + "/chain/my-seats", {
        "Accept": "application/json", "User-Agent": "mnem-reading-room", "X-Mnem-Look": "1", "X-Mnem-Address": address, "X-Mnem-Archive": genesis, "X-Mnem-At": str(at),
        "X-Mnem-Signature": signer.sign(words(genesis, address, at).encode()).hex(),
        **({"Authorization": f"Bearer {token}"} if token else {})}, TIMEOUT)
    if code == 404:
        return None
    try:
        got = json.loads(raw)
    except ValueError:
        got = None
    got = got if isinstance(got, dict) else {}
    if code != 200:
        raise NotNow("the chain is asleep" if got.get("asleep") is True else str(got["detail"]) if code == 403 and got.get("detail")
                     else "the archive's relay did not answer" if not code else f"the archive's relay answered HTTP {code}")
    if got.get("address") != address or not isinstance(got.get("complete"), bool) or not _right(got.get("seats")):
        raise NotNow("the archive's relay gave an answer this room does not understand")
    return got


def _right(seats: Any) -> bool:
    def channel(c: Any) -> bool:
        return type(c) is int and c > 0
    return isinstance(seats, list) and all(
        isinstance(s, dict) and channel(s.get("channel")) and s.get("seat") in SEATS and isinstance(s.get("namespace"), bool)
        and (s.get("above") is None or isinstance(s["above"], list) and all(map(channel, s["above"])))
        and isinstance(s.get("book"), (str, type(None))) for s in seats)


def as_read(got: dict, channels: Any, namespaces_also: Any = (), told: Any = ()) -> tuple:
    """`got` as `NamespaceService._read_chain` answers for a chain it read itself. What the relay did not speak of, a channel
    the person has no seat on, is not known to be anywhere: it stays where a record puts it."""
    held, me = set(channels), got["address"]
    mine = {s["channel"]: s for s in got["seats"]}
    # as there, a place is drawn only once it is known where: not one whose folders were not read, and not the folders of a
    # book this room does not hold
    spaces = {c for c, s in mine.items() if s["namespace"] and s["above"] is not None}
    spaces |= {a for c, s in mine.items() if c in held or c in spaces for a in s["above"] or ()}
    anc = {c: list(s["above"]) for c, s in mine.items() if s["above"] is not None and (c in held or c in spaces)}
    known = held | set(namespaces_also) | set(told) | {a for c in held for a in anc.get(c, ())}
    failed = {c: "the relay says only where you have a seat" for c in held if c not in anc}
    everywhere = held | spaces | set(anc)
    members = {c: {"actants": {me} if c in mine and mine[c]["seat"] == "actant" else set(),
                   "listeners": {me} if c in mine and mine[c]["seat"] == "listener" else set()}
               for c in everywhere if c in mine or got["complete"]}
    ended = {c for c in {*namespaces_also, *told} if c in mine and not mine[c]["namespace"]} if got.get("namespaces") is not False else set()
    return anc, failed, None, members, spaces, ended, {
        "known": got["complete"], "why": got.get("why"), "only": (spaces | {a for c in spaces for a in anc.get(c, ())}) - known,
        "books": {c: mine[c]["book"] for c in spaces if c in mine and mine[c]["book"]}}
