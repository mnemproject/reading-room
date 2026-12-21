"""Which machines are waiting to be admitted as mine: the room's client of the intake's MACHINE-REQUESTS lane
(archivist `docs/design/admit-this-address.md` §3, VA1/VA2; the lane is `content/machinerequestpackets.py`).

The room cannot read the directory (it is sealed to the custodian), so it asks. It signs one ask with the identity's own
key, deposits it at the intake and polls. The custodian's loop answers with a body that is SIGNED by the custodian and
SEALED to this identity's `enc_key`; the intake relays only an opaque envelope. This module therefore never shows a row
until all of these hold, in this order:

  1. the answer's poll is the one for THIS ask (the uuid the intake gave back);
  2. the envelope opens with THIS identity's enc key, with the ask's uuid as its context;
  3. `content.machinerequestpackets.verify_answer`: the signer is the custodian address this room already trusts (read
     from the chain-side whoami, NEVER from the intake or from the answer) and the signature verifies over the closed
     body, for this archive, this ask and this asker;
  4. every row is rebuilt from a closed set of keys, each value checked (a canonical address, a plain nickname, a known
     state), and anything else is dropped. A row that fails is not shown.

READ A FAILURE AS "CANNOT TELL", NEVER AS "NOTHING WAITS". A closed lane (501), a refused connection, a 4xx, a refusal,
an answer that fails any check above, a trusted custodian address that cannot be read: every one is `cannot_tell`, with
a reason, and the page says so and keeps the typed form. A missing badge never means none. Only a verified answer with no
rows is "none".

NEVER BLOCKS A PAGE. `waiting()` answers from a cache of at most one ask a minute per (archive, identity); a stale answer
is served while a background thread signs and polls. Nothing here logs a signature, a nonce, a poll token or an answer
body. An identity whose key is in a browser extension is not asked in the background (it would raise a popup)."""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
import urllib.parse
from typing import Any, Callable, Optional

from .address_kinds import _is_browser_signer, _urllib_get, _urllib_post

_LOG = logging.getLogger("readingroom.machine_requests")

TTL = 60.0                     # the badge and the page read from this cache: no more than one ask a minute
MAX_ROWS = 20                  # the lane's own limit; a longer list is dropped to this
STATES = ("no_deposit", "waiting", "held", "admitted", "seated", "declined", "expired", "revoked")
#: states from which the person may still admit (the sheet is offered); every other state is only shown
ADMITTABLE = ("waiting",)
KINDS_ASKED = ("unclassified", "cloud_vm", "cloud_run")
ORIGINS = ("console", "self")
_INVITE_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_UUID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_NICK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_FPRINT = re.compile(r"^[0-9a-f]{64}$")
_HANDLE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")
_NS = re.compile(r"^/[A-Za-z0-9._/-]{0,200}$")

#: what each refusal code of the lane means to the person (the codes are the archivist's `REFUSALS`)
REFUSED_TEXT = {
    "bad_request": "the custodian could not read the room's ask",
    "not_active": "this address is not an active identity here",
    "not_interactive": "this machine is not an interactive workstation of the person, so it cannot admit another",
    "rate_limited": "asked too often: try again in a minute",
    "unavailable": "your custodian cannot answer now",
    "too_old": "the ask was too old",
}

CANNOT_TELL = "cannot_tell"
CHECKING = {"state": "checking", "rows": [], "why": "asking your custodian"}

Post = Callable[[str, dict, float], tuple]
Get = Callable[[str, float], tuple]


def cannot_tell(why: str) -> dict:
    return {"state": CANNOT_TELL, "rows": [], "why": why}


def _iso_ok(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and _ISO.fullmatch(v) else None


def clean_row(raw: Any) -> Optional[dict]:
    """One row rebuilt from a closed set of keys; None when it is not a row the room can show. The address check is the
    one the archivist's own `is_canonical_address` makes, because this address is what the person may sign."""
    from content import directory_machine as dm  # noqa: PLC0415
    if not isinstance(raw, dict):
        return None
    state = raw.get("state")
    inv = raw.get("invite_id")
    if state not in STATES or not (isinstance(inv, str) and _INVITE_ID.fullmatch(inv)):
        return None
    addr = raw.get("address")
    if state == "no_deposit":
        addr = None
    elif not (isinstance(addr, str) and dm.is_canonical_address(addr)):
        return None                                  # a row that cannot name a real address is not shown
    dep_uuid = raw.get("deposit_uuid")
    nick = raw.get("nickname")
    fp = raw.get("machine_fingerprint")
    ns = [n for n in (raw.get("namespaces") or []) if isinstance(n, str) and _NS.fullmatch(n)][:20] \
        if isinstance(raw.get("namespaces"), list) else []
    admitted = raw.get("admitted") if isinstance(raw.get("admitted"), dict) else None
    if admitted is not None:
        a_addr, a_by = admitted.get("address"), admitted.get("by")
        admitted = ({"address": a_addr, "by": a_by}
                    if all(isinstance(x, str) and dm.is_canonical_address(x) for x in (a_addr, a_by)) else None)
    n_dep = raw.get("deposits_on_invite")
    return {
        "invite_id": inv,
        "origin": raw.get("origin") if raw.get("origin") in ORIGINS else None,
        "deposit_uuid": dep_uuid if isinstance(dep_uuid, str) and _UUID.fullmatch(dep_uuid) else None,
        "address": addr,
        "address_short": (addr[:8] + "…" + addr[-4:]) if addr else None,
        "nickname": nick if isinstance(nick, str) and _NICK.fullmatch(nick) else None,   # the machine's OWN claim
        "machine_fingerprint": fp if isinstance(fp, str) and _FPRINT.fullmatch(fp) else None,
        "machine_kind_asked": raw.get("machine_kind_asked") if raw.get("machine_kind_asked") in KINDS_ASKED else None,
        "namespaces": ns,
        "deposited_at": _iso_ok(raw.get("deposited_at")),
        "invite_expires_at": _iso_ok(raw.get("invite_expires_at")),
        "deposits_on_invite": n_dep if isinstance(n_dep, int) and not isinstance(n_dep, bool) and 0 <= n_dep <= 10**6
        else None,
        "first_use": raw.get("first_use") is True,
        "state": state,
        "hold_until": _iso_ok(raw.get("hold_until")),
        "admitted": admitted,
        "admittable": state in ADMITTABLE,
    }


def clean_body(body: Any) -> Optional[dict]:
    """The verified body, reduced to what the page may show: `{handle, as_of, rows, truncated}`; None when its shape is
    not the closed one."""
    if not isinstance(body, dict) or body.get("status") != "answered" or not isinstance(body.get("requests"), list):
        return None
    person = body.get("person") if isinstance(body.get("person"), dict) else {}
    handle = person.get("handle")
    cleaned = [clean_row(x) for x in body["requests"][:MAX_ROWS]]
    rows = [r for r in cleaned if r]
    return {"dropped": len(cleaned) - len(rows), "handle": handle if isinstance(handle, str) and _HANDLE.fullmatch(handle) else None,
            "as_of": _iso_ok(body.get("as_of")), "rows": rows, "truncated": body.get("truncated") is True}


class IntakeMachineRequests:
    """The machine-requests source over the archive's intake.

    `join` is the room's JoinService (`archive_record`, `address`, `active_identity`, `signer_of`, `chain_signer`,
    `keys`). `trusted_custodian(archive) -> Optional[str]` is the custodian address this room trusts, from the
    chain-side whoami (`BookService.live_whoami`), never from the intake. `verify(address, msg, sig_hex) -> bool` is
    sr25519 verification."""

    def __init__(self, join: Any, trusted_custodian: Callable[[str], Optional[str]], *,
                 verify: Optional[Callable[[str, bytes, str], bool]] = None, post: Post = _urllib_post,
                 get: Get = _urllib_get, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, spawn: Optional[Callable[[Callable], None]] = None,
                 ttl: float = TTL, poll_every: float = 3.0, timeout: float = 90.0, http_timeout: float = 10.0,
                 nonce: Callable[[], str] = lambda: secrets.token_urlsafe(24)) -> None:
        self._join, self._trusted = join, trusted_custodian
        self._verify = verify or _sr25519_verify
        self._post, self._get = post, get
        self._clock, self._sleep, self._spawn = clock, sleep, spawn or _spawn_thread
        self._ttl, self._every, self._timeout, self._http = ttl, poll_every, timeout, http_timeout
        self._nonce = nonce
        self._cache: dict = {}                # (archive, identity) -> (at, result)
        self._kept: dict = {}                 # (archive, identity) -> the last ANSWERED result (a failure never erases it)
        self._asking: set = set()
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- the page's read: never blocks
    def waiting(self, archive: str, *, fresh: bool = False) -> dict:
        """`{state: checking|answered|cannot_tell, rows, why?, handle?, as_of?, checked_at?, truncated?, stale?}` for the
        identity acting NOW. `fresh=True` (the person pressed Check now) skips the cache but is still non-blocking and
        still bounded to one ask in flight."""
        try:
            ident = self._join.active_identity(archive)
        except Exception:  # noqa: BLE001
            ident = None
        key, now = (archive, ident), self._clock()
        with self._lock:
            hit = self._cache.get(key)
            fresh_hit = hit and now - hit[0] < self._ttl and not fresh
            if fresh_hit:
                return dict(hit[1])
            out = dict(hit[1], stale=True) if hit else dict(CHECKING)
            if key not in self._asking:
                self._asking.add(key)
                start = True
            else:
                start = False
        if start:
            try:
                self._spawn(lambda: self._settle(archive, ident))
            except Exception as exc:  # noqa: BLE001 — never leave the key marked "asking": the page would say checking forever
                with self._lock:
                    self._asking.discard(key)
                return cannot_tell(f"could not start the check ({type(exc).__name__})")
        return out

    def check_now(self, archive: str) -> dict:
        """BLOCKING: an answer asked for NOW, for the one moment a sheet is built. One ask in flight per identity: when
        one is already running (the page's own re-poll) this waits for it and returns what it settled, instead of
        sending a second signed ask on top of it (the intake allows 12 a minute)."""
        try:
            ident = self._join.active_identity(archive)
        except Exception:  # noqa: BLE001
            ident = None
        key = (archive, ident)
        with self._lock:
            mine = key not in self._asking
            if mine:
                self._asking.add(key)
        began = self._clock()
        if mine:
            self._settle(archive, ident)                 # drops the mark when it is done, whatever happened
        else:
            deadline = began + self._timeout + 5
            while True:
                with self._lock:
                    if key not in self._asking:
                        break
                if self._clock() >= deadline:
                    return cannot_tell("your custodian is still being asked: try again in a moment")
                self._sleep(0.2)
        with self._lock:
            hit = self._cache.get(key)
        if not hit or hit[0] < began:                    # never an answer older than the moment this call began
            return cannot_tell("no fresh answer yet: try again in a moment")
        return dict(hit[1])

    def last_answered(self, archive: str) -> Optional[dict]:
        """The latest VERIFIED answer this room holds for the acting identity, however old (the caller checks its
        `checked_at`), or None. What a sheet may be built from: never a row the room did not verify."""
        try:
            ident = self._join.active_identity(archive)
        except Exception:  # noqa: BLE001
            return None
        with self._lock:
            hit = self._cache.get((archive, ident))
        if hit and hit[1].get("state") == "answered":
            return dict(hit[1])
        with self._lock:
            keep = self._kept.get((archive, ident))
        return dict(keep) if keep else None

    def forget(self, archive: str) -> None:
        with self._lock:
            for k in [k for k in self._cache if k[0] == archive]:
                self._cache.pop(k, None)
            for k in [k for k in self._kept if k[0] == archive]:
                self._kept.pop(k, None)

    def _settle(self, archive: str, ident: Any) -> None:
        try:
            got = self.ask(archive, identity=ident)
        except Exception as exc:  # noqa: BLE001 — cannot tell, never "nothing waits"
            got = cannot_tell(f"the custodian could not be asked ({type(exc).__name__})")
        now = self._clock()
        got["checked_at"] = _stamp(now)
        with self._lock:
            self._cache[(archive, ident)] = (now, got)
            if got.get("state") == "answered":
                self._kept[(archive, ident)] = got
            self._asking.discard((archive, ident))

    # ---------------------------------------------------------------- the ask: blocking
    def ask(self, archive: str, *, identity: Any = None) -> dict:
        """BLOCKING: one signed ask, polled until answered or the timeout, as `identity` (the one acting when the call
        began). Returns `{state: "answered", rows, handle, as_of, truncated}`, `{state: "refused", code, why}` or
        `{state: "cannot_tell", why}`. Never raises for a lane failure."""
        from content import machinerequestpackets as mrp  # noqa: PLC0415
        rec = self._join.archive_record(archive) or {}
        base, dep, genesis = rec.get("intake"), rec.get("intake_name"), rec.get("genesis")
        asker = self._join.address(archive, identity)
        if not (base and dep and genesis and asker):
            return cannot_tell("this archive has no intake, chain or address here")
        if (self._join.signer_of(archive, identity) or {}).get("kind") != "vault":
            return cannot_tell("this identity's key is in a browser extension, which is not asked in the background")
        trusted = None
        try:
            trusted = self._trusted(archive)
        except Exception:  # noqa: BLE001
            trusted = None
        if not trusted:
            return cannot_tell("the room cannot read your custodian's address from the chain, so it could not check an "
                               "answer; nothing is shown")
        created_at = mrp.iso(int(self._clock()))
        nonce = self._nonce()
        signer = self._join.chain_signer(archive, identity, what="the Reading Room: ask your custodian which machines "
                                                                "are waiting to be admitted")
        if _is_browser_signer(signer):
            return cannot_tell("this identity's key is in a browser extension, which is not asked in the background")
        if getattr(signer, "ss58_address", None) != asker:
            return cannot_tell("the key for this identity does not sign as its address")
        sig = signer.sign(mrp.claim_msg(dep, genesis, asker, created_at, nonce))
        sig = sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)
        packet = {"asker": asker, "genesis": genesis, "created_at": created_at, "nonce": nonce, "signature": sig}
        root = base.rstrip("/") + "/machine-requests/" + urllib.parse.quote(dep, safe="")
        try:
            status, body = self._post(root, packet, self._http)
        except Exception as exc:  # noqa: BLE001 — a closed door, a refused connection, a timeout
            return cannot_tell(f"the intake could not be reached ({type(exc).__name__})")
        if status == 501 or body.get("status") == "unavailable":
            return cannot_tell("your custodian's machine-requests lane is closed")
        if status == 503:
            return cannot_tell("the intake is holding as many machine requests as it will: try again later "
                               "(this does NOT mean none is waiting)")
        if status != 200 or not body.get("uuid") or not body.get("poll_token"):
            return cannot_tell(f"the intake refused the ask (HTTP {status})")
        uuid = str(body["uuid"])
        if uuid != mrp.request_uuid(dep, asker, nonce):
            # the room picked the nonce, so it knows which ask this is. An intake that hands back another ask's uuid
            # and token (an older, genuinely signed answer) is not believed.
            return cannot_tell("the intake answered a different ask than the one the room made")
        poll = (f"{root}/{urllib.parse.quote(uuid, safe='')}?"
                + urllib.parse.urlencode({"token": body["poll_token"]}))
        deadline = self._clock() + self._timeout
        while True:
            try:
                status, ans = self._get(poll, self._http)
            except Exception as exc:  # noqa: BLE001
                return cannot_tell(f"the intake could not be reached ({type(exc).__name__})")
            if status != 200:
                return cannot_tell(f"the intake refused the poll (HTTP {status})")
            if ans.get("uuid") != uuid:
                return cannot_tell("the intake answered a different ask")
            if ans.get("status") == "refused":
                code = ans.get("reason_code") if ans.get("reason_code") in REFUSED_TEXT else "unavailable"
                return {"state": "refused", "rows": [], "code": code, "why": REFUSED_TEXT[code]}
            if ans.get("status") == "answered":
                return self._open(archive, identity, dep=dep, genesis=genesis, asker=asker, uuid=uuid, ans=ans,
                                  trusted=trusted, asked_at=created_at)
            if self._clock() >= deadline:
                return cannot_tell("your custodian did not answer in time")
            self._sleep(self._every)

    def _open(self, archive: str, identity: Any, *, dep: str, genesis: str, asker: str, uuid: str, ans: dict,
              trusted: str, asked_at: str) -> dict:
        """Unseal, verify, then rebuild: the only door by which a row reaches the page."""
        from content import machinerequestpackets as mrp  # noqa: PLC0415
        from content.keywrap import unwrap_key_any  # noqa: PLC0415
        sealed = ans.get("sealed")
        if not isinstance(sealed, str):
            return cannot_tell("the answer carries nothing sealed")
        try:
            keys = self._join.keys(archive, identity) or {}
            if not keys.get("enc_private_hex"):
                return cannot_tell("this identity has no key to open the answer with")
            del keys
            # the PQ-seed bundle for a born-native identity (N5), else the words' bundle or the 32-byte key
            payload = unwrap_key_any(bytes.fromhex(sealed), self._join.reader_private(archive, identity),
                                     context=mrp.seal_context(uuid))
            body = mrp.answer_body(bytes(payload))
        except Exception as exc:  # noqa: BLE001 — sealed to another key, another ask, or damaged
            _LOG.info("machine-requests answer for %s did not open (%s)", archive, type(exc).__name__)
            return cannot_tell("the answer did not open with this identity's key")
        answer = {"uuid": ans.get("uuid"), "deployment": dep, "created_at": ans.get("created_at"),
                  "signature": ans.get("signature"), "signer": ans.get("signer")}
        if not mrp.verify_answer(answer, body, trusted, genesis=genesis, asker=asker, verify=self._verify,
                                 expected_uuid=uuid):
            return cannot_tell("the answer is not signed by your custodian's address: it is not shown")
        if body.get("deployment") != dep:
            return cannot_tell("the answer is for another archive")
        made = ans.get("created_at")
        t_made, t_asked = mrp.parse_ts(made) if isinstance(made, str) else None, mrp.parse_ts(asked_at)
        if t_made is None or t_asked is None or t_made < t_asked - mrp.MAX_SKEW_SECONDS:
            return cannot_tell("the answer is older than the ask it claims to answer")
        shown = clean_body(body)
        if shown is None:
            return cannot_tell("the answer is not in the shape the room knows")
        if shown.get("dropped"):
            return cannot_tell(f"{shown['dropped']} of the machines your custodian listed could not be read, so the "
                               "list is not shown (this does NOT mean none is waiting)")
        return {"state": "answered", **shown}


# ---------------------------------------------------------------------------------------------------------------------

def _sr25519_verify(address: str, msg: bytes, sig_hex: str) -> bool:
    from substrateinterface import Keypair  # noqa: PLC0415
    try:
        return bool(Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig_hex.removeprefix("0x"))))
    except Exception:  # noqa: BLE001
        return False


def _stamp(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _spawn_thread(fn: Callable) -> None:
    threading.Thread(target=fn, name="machine-requests-ask", daemon=True).start()


__all__ = ["IntakeMachineRequests", "clean_row", "clean_body", "cannot_tell", "STATES", "ADMITTABLE", "REFUSED_TEXT"]
