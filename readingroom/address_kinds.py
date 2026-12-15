"""What an address IS (person, machine, agent, department machine): the room's SOURCE INTERFACE, and how the room
reads an answer (organization plan Q2, O18). Nothing here reads the directory, signs or files.

THE SOURCE. An address-kind source is a callable `source(archive, addresses) -> {address: answer}`, at most
`MAX_ADDRESSES` addresses a call. The answer has the shape of the archivist's toolbox tool `directory_address_kind`
(archivist c4d895bf, #1297): `{kind: person|machine|agent|department_machine|unknown|conflict, status, handle?,
person?, machine?, machine_kind?, owner?, responsible?, reports_to?, person_status?, reason?, claims?}`. The room
cannot call that tool (it runs in the custodian's toolbox, with the directory key); the room will call a signed
custodian read route for it: the intake's ADDRESS-KIND LANE (archivist #1299, docs/directory.md "Asking from outside
the custodian"), which `IntakeAddressKinds` below asks. That lane answers ONLY `kind` and `status`, and only for the
asker's own address and addresses seated on a channel the asker also holds; every other address is `unknown`.

NEVER BLOCKS A PAGE. `IntakeAddressKinds` answers from a short cache; an address it has no settled answer for answers
`{kind: "checking"}` at once while a background thread signs one ask (at most 200 addresses), deposits it at the
intake and polls until the custodian's loop answers (about 30 s locally) or a bounded timeout. The next read shows the
kind. `checking` is "cannot tell" for every decision (a seat plan refuses only on a SETTLED `agent` or
`department_machine` answer).

READ `unknown`, `conflict`, A MISSING ANSWER, A SOURCE THAT RAISES OR A CLOSED ROUTE AS "CANNOT TELL" — NEVER AS
"NOT AN AGENT" (`cannot_tell`, `lookup`)."""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

_LOG = logging.getLogger("readingroom.address_kinds")

MAX_ADDRESSES = 200
MAX_CACHE = 20000          # answers kept at most, across archives and identities
KINDS = ("person", "machine", "agent", "department_machine", "unknown", "conflict")
#: What the pages show for each kind they can tell; anything else is "cannot tell".
LABELS = {"person": "person", "machine": "machine", "agent": "agent", "department_machine": "department machine"}
CANNOT_TELL_LABEL = "cannot tell"
CHECKING_LABEL = "checking"
CHECKING = {"kind": "checking", "status": "checking", "reason": "asking the custodian: cannot tell yet"}

Source = Callable[[str, list], dict]


def cannot_tell(answer: Optional[dict]) -> bool:
    """True unless the answer names one of the four kinds: unknown, conflict, anything else and None cannot tell."""
    return not isinstance(answer, dict) or answer.get("kind") not in LABELS


def label(answer: Optional[dict]) -> str:
    if isinstance(answer, dict) and answer.get("kind") == "checking":
        return CHECKING_LABEL
    return CANNOT_TELL_LABEL if cannot_tell(answer) else LABELS[answer["kind"]]


def unanswered(addresses: Any, why: str) -> dict:
    """Every address answered "cannot tell", with the reason."""
    return {x: {"kind": "unknown", "status": "unknown", "reason": f"{why}: cannot tell what it is"}
            for x in addresses}


def lookup(source: Optional[Source], archive: str, addresses: Any) -> dict:
    """`{address: answer}` for every address, from `source` in calls of at most MAX_ADDRESSES. Never raises: no source,
    a source that raises, or an answer that is missing or not a dict is "cannot tell" for that address."""
    wanted = list(dict.fromkeys(a for a in addresses or () if isinstance(a, str)))
    if source is None:
        return unanswered(wanted, "no address-kind source here")
    out: dict = {}
    for i in range(0, len(wanted), MAX_ADDRESSES):
        part = wanted[i:i + MAX_ADDRESSES]
        try:
            got = source(archive, part)
            got = got if isinstance(got, dict) else {}
        except Exception as exc:  # noqa: BLE001 — a failing source tells nothing: "cannot tell", never "not an agent"
            got, why = {}, f"the address-kind source failed ({type(exc).__name__})"
        else:
            why = "no answer for this address"
        for a in part:
            ans = got.get(a)
            out[a] = ans if isinstance(ans, dict) else unanswered([a], why)[a]
    return out


_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_NICK_MAX = 60


def lane_labels(answer: Any) -> dict:
    """The `slug` and `nickname` the custodian's lane gives for an active PERSON or MACHINE (never an agent, never an
    unknown), each only when it is a plain label: a slug of lowercase letters, digits, `.`, `_`, `-`; a nickname of
    printable ASCII without `@`, at most 60 characters. Anything else is left out, so a name that is not a label never
    reaches a page. The room never opens a sealed identity for a name; this is where a name comes from (PT5)."""
    if not isinstance(answer, dict) or answer.get("kind") not in ("person", "machine"):
        return {}
    out = {}
    slug, nick = answer.get("slug"), answer.get("nickname")
    if isinstance(slug, str) and _LABEL_RE.fullmatch(slug):
        out["slug"] = slug
    if (isinstance(nick, str) and 0 < len(nick) <= _NICK_MAX and "@" not in nick
            and all(" " <= c <= "~" for c in nick) and nick == nick.strip()):
        out["nickname"] = nick
    return out


def summary(answer: Optional[dict]) -> dict:
    """The few fields a sheet shows and a seat plan's digest covers: what the address is, never why."""
    a = answer if isinstance(answer, dict) else {}
    out = {k: a.get(k) for k in ("kind", "status", "handle", "owner", "machine", "machine_kind", "person",
                                 "responsible") if a.get(k) is not None}
    out["label"] = label(answer)
    return out


# ---- the intake's address-kind lane ---------------------------------------------------------------------------------

def _urllib_post(url: str, body: dict, timeout: float) -> tuple:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    return _urllib_send(req, timeout)


def _urllib_get(url: str, timeout: float) -> tuple:
    return _urllib_send(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout)


def _urllib_send(req: Any, timeout: float) -> tuple:
    """`(status, json body or {})`. A refused connection or a timeout raises (the caller reads it as cannot tell)."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — the archive's own intake
            raw, status = resp.read(1 << 20), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(1 << 16), e.code
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


class IntakeAddressKinds:
    """An address-kind source over the archive's intake (`source(archive, addresses) -> {address: answer}`).

    `join` is the room's JoinService: `archive_record(archive)` names the intake (`intake`), the intake's name for the
    archive (`intake_name`) and the chain (`genesis`); `address(archive)` is the asker; `chain_signer(archive)` signs
    the ask with the identity's own key, which never leaves the signer (only the signature's hex is sent; nothing
    here logs a signature, a nonce or a token). An identity whose key is in a browser extension is not asked for in
    the background (it would raise a popup per ask): its answers are "cannot tell".

    The ask's bytes come from the archivist's own `content.addresskindpackets.claim_msg`, so the format cannot drift.
    Every failure (lane closed 501, refused connection, timeout, 4xx incl. a replayed nonce 409 or the rate limit 429,
    a refusal, an answer that never comes) is "cannot tell" for the asked addresses, cached like any answer so a
    failing lane is not asked again at once."""

    def __init__(self, join: Any, *, post: Callable[[str, dict, float], tuple] = _urllib_post,
                 get: Callable[[str, float], tuple] = _urllib_get, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, spawn: Optional[Callable[[Callable], None]] = None,
                 ttl: float = 60.0, poll_every: float = 3.0, timeout: float = 120.0,
                 http_timeout: float = 10.0, nonce: Callable[[], str] = lambda: secrets.token_urlsafe(24)) -> None:
        self._join, self._post, self._get = join, post, get
        self._clock, self._sleep, self._spawn = clock, sleep, spawn or _thread
        self._ttl, self._every, self._timeout, self._http = ttl, poll_every, timeout, http_timeout
        self._nonce = nonce
        self._cache: dict = {}            # (archive, identity, address) -> (at, answer)
        self._asking: set = set()         # (archive, identity, address) with an ask in flight
        self._lock = threading.Lock()

    def _identity(self, archive: str) -> Any:
        try:
            return self._join.active_identity(archive)
        except Exception:  # noqa: BLE001
            return None

    def __call__(self, archive: str, addresses: Any) -> dict:
        """NON-BLOCKING, as the identity the room acts as NOW. A fresh settled answer from the cache; an expired one is
        still served (marked `stale`) while a background ask refreshes it, so a settled answer never turns back into
        `checking`; `checking` only for an address never answered, which a background ask settles."""
        wanted = list(dict.fromkeys(a for a in addresses or () if isinstance(a, str)))
        ident = self._identity(archive)
        now = self._clock()
        out, missing = {}, []
        with self._lock:
            self._evict(now)
            for a in wanted:
                key = (archive, ident, a)
                hit = self._cache.get(key)
                if hit and now - hit[0] < self._ttl:
                    out[a] = hit[1]
                    continue
                out[a] = dict(hit[1], stale=True) if hit else dict(CHECKING)
                if key not in self._asking:
                    self._asking.add(key)
                    missing.append(a)
        for i in range(0, len(missing), MAX_ADDRESSES):
            part = missing[i:i + MAX_ADDRESSES]
            self._spawn(lambda part=part: self._settle(archive, ident, part))
        return out

    def _evict(self, now: float) -> None:
        """Under the lock: drop entries long past their use (kept 10 TTLs to serve stale), and bound the cache."""
        for k in [k for k, (at, _a) in self._cache.items() if now - at > 10 * self._ttl]:
            self._cache.pop(k, None)
        if len(self._cache) > MAX_CACHE:
            for k, _v in sorted(self._cache.items(), key=lambda kv: kv[1][0])[:len(self._cache) - MAX_CACHE]:
                self._cache.pop(k, None)

    def forget(self, archive: str) -> None:
        with self._lock:
            for k in [k for k in self._cache if k[0] == archive]:
                self._cache.pop(k, None)

    def _settle(self, archive: str, ident: Any, part: list) -> None:
        try:
            got = self.ask(archive, part, identity=ident)
        except Exception as exc:  # noqa: BLE001 — cannot tell, never "not an agent"
            got = unanswered(part, f"the custodian could not be asked ({type(exc).__name__})")
        now = self._clock()
        with self._lock:
            for a in part:
                ans = got.get(a)
                self._cache[(archive, ident, a)] = (now, ans if isinstance(ans, dict) else
                                                    unanswered([a], "no answer for this address")[a])
                self._asking.discard((archive, ident, a))

    def ask(self, archive: str, addresses: list, *, identity: Any = None) -> dict:
        """BLOCKING: one signed ask for at most MAX_ADDRESSES addresses, AS `identity` (the one the request acted as,
        never whichever is active when the thread runs), polled until answered or the timeout. Returns
        `{address: answer}`; every failure is a cannot-tell answer for every address. An address the intake would
        refuse the whole ask for is answered "cannot tell" on its own and left out of the ask."""
        from content import addresskindpackets as akp  # noqa: PLC0415
        if len(addresses) > MAX_ADDRESSES:
            raise ValueError(f"at most {MAX_ADDRESSES} addresses per ask")
        # the intake's own pattern for an address (content.addresskindpackets), so the formats cannot drift
        bad = [a for a in addresses if not akp._ADDRESS_RE.fullmatch(a)]
        out_bad = unanswered(bad, "not an address the custodian can be asked about")
        addresses = [a for a in addresses if a not in out_bad]
        if not addresses:
            return out_bad

        def fail(why: str) -> dict:
            _LOG.info("address-kind ask for %s: cannot tell (%s)", archive, why)
            return {**unanswered(addresses, why), **out_bad}
        rec = self._join.archive_record(archive) or {}
        base, dep, genesis = rec.get("intake"), rec.get("intake_name"), rec.get("genesis")
        asker = self._join.address(archive, identity)
        if not (base and dep and genesis and asker):
            return fail("this archive has no intake, chain or address here")
        if (self._join.signer_of(archive, identity) or {}).get("kind") != "vault":
            return fail("this identity's key is in a browser extension, which is not asked in the background")
        created_at = akp.iso(int(self._clock()))
        nonce = self._nonce()
        msg = akp.claim_msg(dep, genesis, asker, created_at, nonce, addresses)
        signer = self._join.chain_signer(archive, identity,
                                         what="the Reading Room: ask your custodian what addresses are")
        if _is_browser_signer(signer):
            return fail("this identity's key is in a browser extension, which is not asked in the background")
        if getattr(signer, "ss58_address", None) != asker:
            return fail("the key for this identity does not sign as its address")
        sig = signer.sign(msg)
        sig = sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)
        packet = {"asker": asker, "genesis": genesis, "created_at": created_at, "nonce": nonce,
                  "addresses": list(addresses), "signature": sig}
        root = base.rstrip("/") + "/address-kind/" + urllib.parse.quote(dep, safe="")
        try:
            status, body = self._post(root, packet, self._http)
        except Exception as exc:  # noqa: BLE001 — a closed door, a refused connection, a timeout
            return fail(f"the intake could not be reached ({type(exc).__name__})")
        if status == 501 or body.get("status") == "unavailable":
            return fail("the custodian's address-kind lane is closed")
        if status != 200 or not body.get("uuid") or not body.get("poll_token"):
            return fail(f"the intake refused the ask (HTTP {status})")
        poll = (f"{root}/{urllib.parse.quote(str(body['uuid']), safe='')}?"
                + urllib.parse.urlencode({"token": body["poll_token"]}))
        deadline = self._clock() + self._timeout
        while True:
            try:
                status, ans = self._get(poll, self._http)
            except Exception as exc:  # noqa: BLE001
                return fail(f"the intake could not be reached ({type(exc).__name__})")
            if status != 200:
                return fail(f"the intake refused the poll (HTTP {status})")
            if ans.get("status") == "answered":
                results = ans.get("results") if isinstance(ans.get("results"), dict) else {}
                out = {}
                for a in addresses:
                    r = results.get(a)
                    kind = r.get("kind") if isinstance(r, dict) else None
                    if kind not in KINDS:
                        out[a] = unanswered([a], "the custodian gave no answer for this address")[a]
                    else:
                        out[a] = {"kind": kind, "status": r.get("status") or "unknown", **lane_labels(r)}
                return {**out, **out_bad}
            if ans.get("status") == "refused":
                return fail(f"the custodian refused the ask ({ans.get('reason_code') or 'no reason'})")
            if self._clock() >= deadline:
                return fail("the custodian did not answer in time")
            self._sleep(self._every)


def _is_browser_signer(signer: Any) -> bool:
    try:
        from .signing import BrowserSigner  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return False
    return isinstance(signer, BrowserSigner)


def _thread(fn: Callable) -> None:
    threading.Thread(target=fn, name="address-kind-ask", daemon=True).start()
