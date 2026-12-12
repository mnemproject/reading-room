""""Try mnembyte" — the offer of a space to work, for a person with nowhere to write (hosting design §1a).

WHERE IT SHOWS. On the home, when THE PERSON writes nowhere: in no archive the room holds does the identity it acts
as there have an `actant` seat on a namespace (read from the chain's member sets; an archived namespace counts, as
its seat stands). It also shows in the "where should this go?" step of a save (the drafts page's Connections). It
reads: OFFER_TEXT. The browse page's Upload has no such step (it stages into the folder that is open), so nothing
is drawn there.

WHAT THE BUTTON DOES. It opens mnembyte.net in the person's own browser, nothing more. The room never makes the
account, never fills a form, never sends who the person is: the link is the bare base URL plus a fixed path, with
no query string, no tracking parameters and no personal data, and the page opens it with `rel=noreferrer` so not
even the room's own address travels. While mnembyte is invite-only (design §0, decision 7) the button reads
"Join the waiting list" and opens the front page, whose form joins the list. When the person says an invite has
arrived, it reads "Accept your invite" and opens the sign-up page (`/signup`; the invite link in their mail carries
the token, the room never sees it).

WHEN IT DOES NOT SHOW.
- The person said "not now": remembered in the room's own working state (`<data dir>/mnembyte-offer.json`), never
  in a book, never on a chain. "Show it again" undoes it.
- The person has a namespace seat that writes (actant) in any archive, so they have a space already.
- Some archive's seats could not be read (its chain was not reachable, or its namespace tree failed) and none of
  the others shows a seat that writes: nothing is offered on a guess, the same rule the home follows for seats.

The base URL is the room's setting `MNEM_MNEMBYTE_URL` (wiring.Config, default https://mnembyte.net). A value that
is not a plain http(s) origin (with an optional path) falls back to the default rather than open something odd;
any query, fragment or user-info in it is dropped.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any, Callable, Iterable, Optional, Union
from urllib.parse import urlsplit, urlunsplit

DEFAULT_BASE_URL = "https://mnembyte.net"
#: The front page holds the waiting-list form (mnembyte.front: `_waitlist_form`, posting to /waitlist).
WAITLIST_PATH = "/"
#: Sign-up for an invited email (mnembyte.front: GET /signup; the mailed link adds the invite token itself).
SIGNUP_PATH = "/signup"
STATE_FILE = "mnembyte-offer.json"

OFFER_TEXT = ("Need a space to work? Try mnembyte: a channel and storage, pay for what you use, "
              "first 20 USD free for 6 months.")
WAITLIST_LABEL = "Join the waiting list"
INVITE_LABEL = "Accept your invite"


def base_url(raw: Optional[str]) -> str:
    """The configured base, reduced to scheme://host[:port][/path] with no trailing slash. Anything else, or
    nothing, is the default: a setting can point the room at a staging mnembyte, never smuggle a parameter in."""
    s = (raw or "").strip()
    if not s:
        return DEFAULT_BASE_URL
    try:
        u = urlsplit(s)
        host = u.hostname
        port = u.port
    except ValueError:
        return DEFAULT_BASE_URL
    if u.scheme not in ("https", "http") or not host:
        return DEFAULT_BASE_URL
    netloc = host if port is None else f"{host}:{port}"
    if ":" in host:                               # an IPv6 literal keeps its brackets
        netloc = f"[{host}]" if port is None else f"[{host}]:{port}"
    path = u.path.split(";", 1)[0].rstrip("/")   # a `;params` segment is dropped like a query
    return urlunsplit((u.scheme, netloc, path, "", ""))


def links(base: Optional[str]) -> dict:
    b = base_url(base)
    return {"waitlist": b + WAITLIST_PATH, "signup": b + SIGNUP_PATH}


# ---------------------------------------------------------------------------------------------- working state

def _path(data_dir: str) -> str:
    return os.path.join(data_dir, STATE_FILE)


def read_state(data_dir: str) -> dict:
    """{dismissed, dismissed_at, has_invite}. A missing or unreadable file is the default: offered, no invite."""
    try:
        with open(_path(data_dir), encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    at = raw.get("dismissed_at")
    return {"dismissed": isinstance(at, (int, float)) and not isinstance(at, bool),
            "dismissed_at": at if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
            "has_invite": raw.get("has_invite") is True}


def _write(data_dir: str, state: dict) -> dict:
    os.makedirs(data_dir, exist_ok=True)
    keep = {"dismissed_at": state.get("dismissed_at"), "has_invite": bool(state.get("has_invite"))}
    # a temp file of its OWN in the same folder, then one rename: two writes at once never share a half-written file
    fd, tmp = tempfile.mkstemp(prefix=STATE_FILE + ".", suffix=".tmp", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(keep, f)
        os.replace(tmp, _path(data_dir))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return read_state(data_dir)


def set_dismissed(data_dir: str, dismissed: bool, now: Optional[float] = None) -> dict:
    st = read_state(data_dir)
    st["dismissed_at"] = int(now if now is not None else time.time()) if dismissed else None
    return _write(data_dir, st)


def set_has_invite(data_dir: str, has_invite: bool) -> dict:
    st = read_state(data_dir)
    st["has_invite"] = bool(has_invite)
    return _write(data_dir, st)


# ---------------------------------------------------------------------------------------------- the decision

def person_writes(answers: Iterable[Optional[bool]]) -> Optional[bool]:
    """One answer per archive the room holds (True: a namespace seat that writes; False: none; None: unknown) →
    the person's. True as soon as any archive says so (the rest are not read); else None if any was unknown."""
    unknown = False
    for a in answers:
        if a is True:
            return True
        if a is None:
            unknown = True
    return None if unknown else False


Writable = Union[None, bool, Callable[[], Optional[bool]]]


def view(data_dir: str, base: Optional[str], writable: Writable = None, where: str = "home") -> dict:
    """What a page draws. `where` is `home` (shown only when the person writes nowhere) or `save` (the "where
    should this go?" step: shown unless dismissed). `writable` is the person's answer (`person_writes`), or a
    callable giving it, called only when the answer matters (not dismissed, on the home): reading every archive's
    seats is not paid for an offer that will not show. `show` is the whole decision; the rest is what to draw."""
    st = read_state(data_dir)
    lk = links(base)
    if st["dismissed"]:
        show, why = False, "dismissed"
    elif where == "save":
        show, why = True, "save"
    else:
        try:
            w = writable() if callable(writable) else writable
        except Exception:  # noqa: BLE001 — seats that cannot be read are unknown, never "none"
            w = None
        if w is None:
            show, why = False, "seats unknown"
        elif w:
            show, why = False, "has a namespace to write in"
        else:
            show, why = True, "no namespace to write in"
    invite = st["has_invite"]
    return {"show": show, "why": why, "where": where, "text": OFFER_TEXT,
            "button": INVITE_LABEL if invite else WAITLIST_LABEL,
            "url": lk["signup"] if invite else lk["waitlist"],
            "links": lk, "has_invite": invite, "dismissed": st["dismissed"], "invite_only": True}


# ---------------------------------------------------------------------------------------------- the person, cached

#: How long one archive's answer is kept. A seat granted meanwhile arrives as a reply, which drops the namespace
#: tree (`NamespaceService.forget`) and so these answers too: each carries the tree's generation.
PERSON_TTL = 300.0
#: The most the home waits on the OTHER archives' seats. A chain that hangs answers "unknown" (no offer), never a
#: slow home. Its read goes on in a daemon thread and fills that archive's answer when it ends; until then no
#: second read is started for it (it reads as unknown), so a hung chain holds one thread, not one per visit.
OTHERS_BUDGET = 2.0


class PersonWrites:
    """"Does the person write anywhere?" for the home's offer. One answer PER ARCHIVE (True / False / None for
    unknown), each kept PERSON_TTL seconds for its (archive, identity, tree generation), combined when asked: the
    archive being viewed from the holdings just read, every other archive with an identity seated from its kept
    answer, or read IN PARALLEL within OTHERS_BUDGET, at most one read in flight per archive. An archive with no
    identity here gives no seat and is not read."""

    def __init__(self, namespaces: Callable[[], Any], join: Any, ttl: float = PERSON_TTL,
                 budget: float = OTHERS_BUDGET, clock: Callable[[], float] = time.monotonic) -> None:
        import threading
        self._ns, self._join, self._ttl, self._budget, self._clock = namespaces, join, ttl, budget, clock
        self._cond = threading.Condition()
        self._answers: dict = {}          # (archive, identity) -> (at, generation, answer)
        self._inflight: set = set()       # (archive, identity) with a read running

    def _seated(self) -> Optional[list]:
        try:
            out = []
            for name in self._join.deployments():
                ident = self._join.state(name).get("identity")
                if ident:
                    out.append((name, ident))
            return out
        except Exception:  # noqa: BLE001 — the archives cannot be listed: unknown
            return None

    @staticmethod
    def _one(ns: Any, name: str, holdings: Optional[dict] = None) -> Optional[bool]:
        try:
            return ns.writes_somewhere(name, holdings)
        except Exception:  # noqa: BLE001 — unknown, never "none"
            return None

    def _kept(self, key: tuple, gen: Any) -> tuple:
        """(found, answer) for a kept answer still good for this generation. Call with the lock held."""
        hit = self._answers.get(key)
        if hit is not None and hit[1] == gen and self._clock() - hit[0] < self._ttl:
            return True, hit[2]
        return False, None

    def __call__(self, archive: str, holdings: Optional[dict] = None) -> Optional[bool]:
        import threading
        ns = self._ns() if callable(self._ns) else self._ns
        if ns is None:
            return None
        gen = getattr(ns, "_generation", None)
        seated = self._seated()
        here = self._one(ns, archive, holdings)
        if seated is not None:
            mine = [k for k in seated if k[0] == archive]
            with self._cond:
                for k in mine:
                    self._answers[k] = (self._clock(), gen, here)
        if here is True:
            return True
        if seated is None:
            return None
        others = [k for k in seated if k[0] != archive]
        started = []
        with self._cond:
            for k in others:
                if not self._kept(k, gen)[0] and k not in self._inflight:
                    self._inflight.add(k)
                    started.append(k)

        fresh: dict = {}                    # what the reads THIS call started answered

        def read(key: tuple) -> None:
            a = self._one(ns, key[0])
            with self._cond:
                fresh[key] = a
                self._answers[key] = (self._clock(), gen, a)
                self._inflight.discard(key)
                self._cond.notify_all()

        for k in started:
            threading.Thread(target=read, args=(k,), daemon=True, name=f"mnembyte-offer:{k[0]}").start()
        deadline = time.monotonic() + self._budget
        with self._cond:
            while True:
                answers = [here]
                pending = False
                for k in others:
                    if k in started:
                        if k in fresh:
                            answers.append(fresh[k])
                        else:
                            answers.append(None)
                            pending = True
                        continue
                    found, a = self._kept(k, gen)
                    answers.append(a if found else None)   # an earlier read still in flight: unknown meanwhile
                person = person_writes(answers)
                left = deadline - time.monotonic()
                if person is True or not pending or left <= 0:
                    return person
                self._cond.wait(left)
