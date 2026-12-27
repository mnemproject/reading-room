"""Connecting this Reading Room to a home on mnembyte, the room's half (plan step 2.4). docs/connect-protocol.md is the
contract with the site; the pages are `mnembyte_connect_api.py`.

THE KEY. Each connection has a key of its own, minted here, for one site and one home. It is kept where every identity's keys are,
in the operator vault, written by the archivist's own `VaultSink` with the `machine` mark that `machine_register` uses:
no words are shown, no backup is asked for, and it is never offered for adoption. This module opens it only to sign
(`JoinService._checked_keys`), and no answer, file, log line or error here carries it.

THE FILES. `<data dir>/mnembyte-connect/<archive>/<identity>/` holds `seat.json` (which vault identity) and `connection.json`
(public facts and the state). It is outside `join/` on purpose: until the home is opened there is no archive to list.
The code a person types is kept in memory until it is sent, and nowhere else.

THE STATES of a connection. `unsent`: the key was made and no site has it, so the next attempt uses it. `unsure`: it was sent and
no clear answer came, so it is never used again. `lost`: it was never sent, and does not open any more. `waiting`,
`connecting`, `connected`, `declined`, `removing`, `removed`: the site's words. `forgotten`: the person disconnected here.

OPENING THE HOME is behind `HomeOpener` (`mnembyte_home.Opener`). Without one the page says so."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import secrets
import shutil
import threading
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol
from urllib.parse import urlsplit

from .session import NO_BACKUP_NOTE, machine_mark

log = logging.getLogger("readingroom.mnembyte_connect")

DEFAULT_SITE = "https://mnembyte.net"
FIRST_LINE = "mnembyte-connect/1"
CHECK_LINE = "mnembyte-connect-check/1"
ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
CODE = re.compile(f"[{ALPHABET}]{{12}}")
PLAN_SECONDS = 10 * 60
TIMEOUT = 20.0                                              # for one read
DEADLINE = 40.0                                             # for the whole answer, however it trickles in
MAX_ANSWER = 1024 * 1024
LABEL = "reading-room"
FOLDER = "mnembyte-connect"
RECORD = "connection.json"

UNSENT, UNSURE, FORGOTTEN, LOST = "unsent", "unsure", "forgotten", "lost"
LIVE = ("waiting", "connecting", "connected")
OPEN = (*LIVE, "removing")                                  # the site may still say something new about it
SITE_STATES = (*OPEN, "declined", "removed")
#: The site read the message and says the key was not connected: the same key may be sent again.
NOT_CONNECTED = ("limit", "form", "site", "signature", "clock", "code", "closed")


class ConnectError(Exception):
    """Refused. `word` is a key of `mnembyte_connect_words.PROBLEMS`; it carries nothing the site sent."""

    def __init__(self, word: str):
        super().__init__(word)
        self.word = word


class HomeOpener(Protocol):
    """Joining the home by the room's usual path, once the site has something to join (`opening`).

    `mnembyte_home.Opener` checks `opening` against the chain, keeps it in the vault as this identity's join answer, and seats the
    same vault identity in `join/<archive>/<identity>`; from then on the home is an archive like any other. `folder` is the
    connection's own and stays where it is. It keeps no sealed key in the data folder. It is safe to ask again. It
    answers the room's own path to show (`/browse/…`), or raises: a `ConnectError` with the word that says why."""

    def open(self, *, archive: str, identity: str, folder: str, home: dict, opening: dict) -> str: ...

    def close(self, *, archive: str, identity: str) -> None:
        """The key is over: the home is no longer an archive here. Safe to ask again, also for a home that was never opened."""


# ---- what both sides agree on ----------------------------------------------------------------------------------

def check_site(raw: Optional[str]) -> str:
    """The site's origin, exactly as it is signed. `ConnectError("bad_site")` for anything that is not plainly one: a setting
    that is wrong is said, never replaced by a guess."""
    text = (raw or "").strip() or DEFAULT_SITE
    try:
        u = urlsplit(text)
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        raise ConnectError("bad_site") from None
    local = host in ("localhost", "127.0.0.1", "::1")
    if u.scheme not in ("https", "http") or (u.scheme == "http" and not local) or "@" in u.netloc \
            or u.path not in ("", "/") or "?" in text or "#" in text or "\\" in text \
            or not (host == "::1" or re.fullmatch(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", host)):
        raise ConnectError("bad_site")
    name = f"[{host}]" if ":" in host else host
    return f"{u.scheme}://{name}" + (f":{port}" if port and port != {"https": 443, "http": 80}[u.scheme] else "")


def clean_code(raw: Any) -> str:
    """The code as it is signed. What a person may type for it: capitals, dashes, spaces, o for 0, i or l for 1."""
    text = re.sub(r"[\s\-\u2010-\u2015]", "", str(raw or "")).lower().translate(str.maketrans("oil", "011"))
    if not CODE.fullmatch(text):
        raise ConnectError("bad_code")
    return text


def clean_name(raw: Any) -> str:
    from content.nickname import check_nickname
    try:
        return check_nickname(str(raw or "").strip())
    except ValueError:
        raise ConnectError("bad_name") from None


def check_of(site: str, address: str, enc_public: str, enc_keys: list) -> str:
    lines = "\n".join([CHECK_LINE, site, address, enc_public, enc_keys[0]["key"]])
    n = int.from_bytes(hashlib.sha256(lines.encode()).digest()[:8], "big") >> 4
    text = "".join(ALPHABET[n >> shift & 31] for shift in range(55, -1, -5))
    return "-".join(text[i:i + 4] for i in (0, 4, 8))


def archive_name(site: str) -> str:
    """The name this home's archive has here. Never `mnembyte`: a person may already hold the site's own archive by that name."""
    if site == DEFAULT_SITE:
        return "mnembyte-home"
    slug = re.sub(r"[^a-z0-9]+", "-", site.split("://", 1)[1]).strip("-")[:40].strip("-")
    return f"home-{slug}-{hashlib.sha256(site.encode()).hexdigest()[:6]}"


# ---- what the site answers is checked before it is believed or shown -------------------------------------------

def _plain(value: Any, most: int = 120) -> str:
    """Text from the site as one short line without control, direction or invisible format characters."""
    if not isinstance(value, str):
        raise ValueError("not text")
    text = "".join(ch for ch in value if unicodedata.category(ch)[0] != "C" and unicodedata.category(ch) not in ("Zl", "Zp"))
    if not text.strip():
        raise ValueError("empty")
    return text.strip()[:most]


def _named(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("not a home or a channel")
    got = value.get("id")
    if not isinstance(got, str) or not 0 < len(got) <= 200 or not got.isprintable():
        raise ValueError("not an id")
    return {"id": got, "name": _plain(value.get("name"))}


def _home(value: Any) -> dict:
    """`claimed` only when the site says so AND the name looks like an `@name`: anything else is a name somebody chose."""
    got = _named(value)
    return {**got, "claimed": value.get("claimed") is True and re.fullmatch(r"@[a-z0-9_]{3,30}", got["name"]) is not None}


class _NotSent(Exception):
    """No connection was made, so the site has nothing."""


def within(seconds: float, act: Callable[[], Any]) -> Any:
    """What `act` answers or raises, or a TimeoutError after `seconds`: whoever answers a byte at a time must not hold this room. `act`
    then goes on by itself until its own time-outs end it, so it only reads."""
    said: queue.Queue = queue.Queue()

    def job() -> None:
        try:
            said.put((act(), None))
        except Exception as e:  # noqa: BLE001 — raised again below, in the thread that asked
            said.put((None, e))
    threading.Thread(target=job, daemon=True).start()
    try:
        got, problem = said.get(timeout=seconds)
    except queue.Empty:
        raise TimeoutError("no whole answer in time") from None
    if problem is not None:
        raise problem
    return got


def http_post(url: str, body: bytes) -> tuple:
    """`_post`, given up after `DEADLINE`."""
    return within(DEADLINE, lambda: _post(url, body))


def _post(url: str, body: bytes) -> tuple:
    """`(status, JSON object)`. `_NotSent` when nothing left this computer; any other failure is a ValueError or an httpx one."""
    import httpx
    local = url.startswith("http://")                       # a test site on this computer: never through a proxy
    try:
        with httpx.Client(follow_redirects=False, timeout=TIMEOUT, trust_env=not local) as client, \
                client.stream("POST", url, content=body, headers={"content-type": "application/json",
                                                                  "accept": "application/json",
                                                                  "accept-encoding": "identity"}) as r:
            if r.headers.get("content-encoding"):           # a few bytes of it could unpack to all of this computer's memory
                raise ValueError("a compressed answer")
            got, start = bytearray(), time.monotonic()
            for piece in r.iter_raw():
                got += piece
                if len(got) > MAX_ANSWER or time.monotonic() - start > DEADLINE:
                    raise ValueError("too long an answer")
            status = r.status_code
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise _NotSent(type(e).__name__) from None
    said = json.loads(bytes(got))
    if not isinstance(said, dict):
        raise ValueError("not an answer")
    return status, said


# ---- the service -----------------------------------------------------------------------------------------------

class MnembyteConnect:
    def __init__(self, join: Any, data_dir: str, site: Optional[str], *, opener: Optional[HomeOpener] = None,
                 post: Callable[[str, bytes], tuple] = http_post, clock: Callable[[], float] = time.time):
        self.join, self._raw_site, self.opener, self.post, self.clock = join, site, opener, post, clock
        self.base = os.path.join(data_dir, FOLDER)
        self._lock = threading.Lock()                       # one act at a time: two tabs cannot send two keys
        self.before_close: Callable[[], None] = lambda: None    # the last moment at which this key can still look into the home
        self._plans: dict = {}                              # token -> (code, name, until), in memory only

    @property
    def site(self) -> str:
        return check_site(self._raw_site)

    # ---- the record -------------------------------------------------------------------------------------------

    def _all(self) -> list:
        """`[(folder, record)]` for this site, the newest last. A record that does not read is not a connection."""
        where, out = os.path.join(self.base, archive_name(self.site)), []
        for name in (os.listdir(where) if os.path.isdir(where) else []):
            if name.startswith("."):
                continue                                    # a mint that did not finish
            try:
                with open(os.path.join(where, name, RECORD), encoding="utf-8") as f:
                    rec = json.load(f)
                if rec["site"] == self.site and isinstance(rec["made"], (int, float)) and isinstance(rec["state"], str):
                    out.append((os.path.join(where, name), rec))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return sorted(out, key=lambda x: x[1]["made"])

    def _save(self, folder: str, rec: dict, **new: Any) -> dict:
        from content.keyring import atomic_write_text
        rec = {**rec, **new}
        atomic_write_text(os.path.join(folder, RECORD), json.dumps(rec, indent=2), mode=0o600)
        return rec

    def current(self) -> Optional[dict]:
        """The connection to show: the one that is open, else the last one that was sent. Public facts only. It takes no lock:
        a record is replaced whole, and the page must show while an act waits for the site."""
        got = [rec for _, rec in self._all() if rec["state"] not in (UNSENT, LOST)]
        if not got:
            return None
        rec = next((x for x in reversed(got) if x["state"] in OPEN), got[-1])       # a clock set back changes no order
        return {k: rec.get(k) for k in ("site", "name", "address", "check", "state", "home", "channels", "identity")}

    def _live(self) -> tuple:
        for folder, rec in reversed(self._all()):
            if rec["state"] in OPEN:
                return folder, rec
        raise ConnectError("none")

    # ---- the key ----------------------------------------------------------------------------------------------

    def _mint(self) -> tuple:
        """A new key in the operator vault, and its folder here. `(folder, record)`; on any failure nothing is left."""
        from content.seed_words import new_mnemonic
        from substrateinterface import Keypair

        from . import pqnative
        from .session import _call
        site, archive = self.site, archive_name(self.site)
        jr = self.join._load()
        with self.join._identity_lock(archive):
            words = new_mnemonic()
            pair = Keypair.create_from_mnemonic(words, ss58_format=42)
            pq = pqnative.new_pq_keys(bytes(pair.public_key))
            made = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            keys = {"name": archive, "sr25519_address": pair.ss58_address, "sr25519_mnemonic": words,
                    "enc_public_hex": pq["enc_public_hex"], "enc_private_hex": pq["enc_private_hex"],
                    "enc_derivation": pq["enc_derivation"], "pq_native": dict(pq["pq_native"]),
                    "profile": {"device": LABEL, "machine": {
                        "name": LABEL, "site": site, "minted_at": made,
                        "backup": f"none kept: a key for one home on {site} is {NO_BACKUP_NOTE}; a lost machine is removed "
                                  "there and connected again with a new key"}}}
            where = os.path.join(self.base, archive)
            for folder in (self.base, where):
                os.makedirs(folder, mode=0o700, exist_ok=True)
            staging = os.path.join(where, f".minting-{secrets.token_hex(4)}")
            os.makedirs(staging, mode=0o700)
            sink = jr.VaultSink(self.join._ns(archive, LABEL, dep_dir=staging), archive)
            try:
                root, identity = _call(sink, keys, pq_words=pq["pq_words"])
                jr.vcli.write_workspace_seat(staging, deployment=archive, identity=identity, address=pair.ss58_address, root=root)
                rec = self._save(staging, {}, site=site, archive=archive, identity=identity, address=pair.ss58_address,
                                 state=UNSENT, made=self.clock())
                folder = os.path.join(where, identity)
                os.rename(staging, folder)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                sink.rollback()
                raise
        return folder, rec

    def _signed(self, folder: str, rec: dict, **fields: Any) -> tuple:
        """`(request body, public keys)`. The keys come from the vault, never from the record beside the seat."""
        from substrateinterface import Keypair

        from . import pqnative
        def ours(vault_record: Optional[dict]) -> None:     # None: no seat, so the keys would be read from beside it
            if (machine_mark(vault_record) or {}).get("site") != self.site:
                raise ValueError("not a key this page made for this site")
        if any(os.path.lexists(os.path.join(folder, name)) for name in ("join-keys.json", "pq-words.json")):
            raise ValueError("keys beside the seat")
        _, keys = self.join._checked_keys(folder, guard=ours)
        pair = Keypair.create_from_mnemonic(keys["sr25519_mnemonic"], ss58_format=42)
        public = {"address": pair.ss58_address, "enc_public": keys["enc_public_hex"]}
        del keys
        if public["address"] != rec["address"]:
            raise ValueError("the record names another key")
        if fields["act"] == "connect":
            entry = pqnative.entry_for(self.join._pq_words_in(folder), account_public=bytes(pair.public_key),
                                       enc_public_hex=public["enc_public"])
            if entry is None:
                raise ValueError("no post-quantum key")
            public["enc_keys"] = [{k: entry[k] for k in ("scheme", "key", "derivation") if k in entry}]
            fields.update(enc_public=public["enc_public"], enc_keys=public["enc_keys"])
        text = FIRST_LINE + "\n" + json.dumps({**fields, "site": self.site, "address": public["address"],
                                               "time": int(self.clock())}, ensure_ascii=False)
        signature = "0x" + pair.sign(text.encode("utf-8")).hex()
        return json.dumps({"message": text, "signature": signature}).encode(), public

    def _retire(self, folder: str, state: str) -> None:
        """Mark the vault's record of a key that will not be used again. Its keys stay there, as every retired one's do. Which
        one it is comes from the folder's name and the vault's own mark, never from the record in the folder."""
        from content import operator_vault as ov
        try:
            root, archive, identity = self.join._vault_root(), archive_name(self.site), os.path.basename(folder)
            got = ov.read_identity(root, archive, identity)
            if (machine_mark(got) or {}).get("site") == self.site:
                ov.write_identity(root, archive, identity,
                                  {**got, "status": "retired", "retired_reason": f"mnembyte connection: {state}"})
        except (ov.VaultError, OSError, ValueError):
            log.warning("mnembyte connect: a key that is over could not be marked retired in the vault", exc_info=True)

    # ---- connecting -------------------------------------------------------------------------------------------

    def review(self, code: Any, name: Any) -> dict:
        """What will be sent, and where. Nothing is sent and no key is made. The answer's `token` is good for one send."""
        site, code, name = self.site, clean_code(code), clean_name(name)
        with self._lock:
            if any(rec["state"] in OPEN for _, rec in self._all()):
                raise ConnectError("live")
            now = self.clock()
            self._plans = {k: v for k, v in self._plans.items() if v[3] > now}
            token = secrets.token_urlsafe(24)
            self._plans[token] = (site, code, name, now + PLAN_SECONDS)
        return {"site": site, "name": name, "token": token}

    def _ready(self, code: str, name: str) -> tuple:
        """`(folder, record, body, public keys)`, with the key that was never sent if there is one and it still opens."""
        for folder, rec in self._all():
            if rec["state"] == UNSENT:
                try:
                    return folder, rec, *self._signed(folder, rec, act="connect", code=code, name=name)
                except Exception as e:  # noqa: BLE001 — as in `send`; no site has it, so a new one does as well
                    log.warning("mnembyte connect: an unsent key does not open (%s); making another", type(e).__name__)
                    self._save(folder, rec, state=LOST)
        folder, rec = self._mint()
        return folder, rec, *self._signed(folder, rec, act="connect", code=code, name=name)

    def send(self, token: Any) -> None:
        """Send what `review` showed: the person's yes. A `ConnectError` says what came of it."""
        with self._lock:
            site, code, name, until = self._plans.pop(str(token), ("", "", "", 0.0))
            if self.clock() >= until or site != self.site:
                raise ConnectError("stale")
            if any(rec["state"] in OPEN for _, rec in self._all()):
                raise ConnectError("live")
            try:
                folder, rec, body, public = self._ready(code, name)
            except Exception as e:  # noqa: BLE001 — the reason may be about a key: its kind is logged, never its text
                log.warning("mnembyte connect: no key to send (%s)", type(e).__name__)
                raise ConnectError("no_key") from None
            # written down before it leaves: if this program ends now, the key counts as sent
            rec = self._save(folder, rec, state=UNSURE, name=name, made=self.clock(),
                             check=check_of(site, public["address"], public["enc_public"], public["enc_keys"]))
            try:
                status, said = self.post(site + "/api/connect", body)
            except _NotSent:
                self._save(folder, rec, state=UNSENT)
                raise ConnectError("offline") from None
            except Exception as e:  # noqa: BLE001 — sent, and no clear answer: `unsure`, which the page explains
                log.warning("mnembyte connect: no clear answer (%s)", type(e).__name__)
                return self._retire(folder, UNSURE)
            word = said.get("error")
            if 400 <= status < 500 and word in NOT_CONNECTED:
                self._save(folder, rec, state=UNSENT)
                raise ConnectError(word)
            try:
                if status != 200 or said["state"] != "waiting" or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", said["machine"]):
                    raise ValueError("not a waiting machine")
                self._save(folder, rec, state="waiting", machine=said["machine"], home=_home(said["home"]))
            except (ValueError, TypeError, KeyError):
                self._retire(folder, UNSURE)

    def ask(self) -> None:
        """Ask the site how it stands, because the person pressed."""
        with self._lock:
            self._ask(*self._live())

    def _ask(self, folder: str, rec: dict) -> tuple:
        """`(record, opening)`, the record brought up to date."""
        try:
            body, _ = self._signed(folder, rec, act="status", machine=rec["machine"])
        except Exception as e:  # noqa: BLE001 — as in `send`
            log.warning("mnembyte connect: the key did not open (%s)", type(e).__name__)
            raise ConnectError("no_key") from None
        try:
            status, said = self.post(self.site + "/api/connect/status", body)
            word = said.get("error")
            if status != 200:
                raise ConnectError(word if word in ("limit", "clock", "unknown", "closed") else "ask_failed")
            state = said["state"]
            if state not in SITE_STATES:
                raise ValueError("not a state")
            new: dict = {"state": state, "channels": []}
            if state in LIVE:
                if _home(said["home"])["id"] != rec["home"]["id"]:
                    raise ConnectError("other_home")
                if not isinstance(said["channels"], list) or not isinstance(said["opening"], (dict, type(None))):
                    raise ValueError("not channels and an opening")
                new.update(home=_home(said["home"]), channels=[_named(x) for x in said["channels"][:500]])
        except ConnectError:
            raise
        except Exception as e:  # noqa: BLE001 — no answer, or not one of ours
            log.warning("mnembyte connect: no clear answer about the machine (%s)", type(e).__name__)
            raise ConnectError("ask_failed") from None
        if state not in LIVE:                               # before it is written down: cut short here, the next look does it again
            self._close(folder)
        rec = self._save(folder, rec, **new)
        if state not in OPEN:
            self._retire(folder, state)
        return rec, said["opening"] if state == "connected" else None

    def open(self, home_id: Any) -> Optional[str]:
        """Open the home the person says is theirs (`home_id` is the one the page named). The room's path to show."""
        with self._lock:
            folder, rec = self._live()
            if str(home_id) != (rec.get("home") or {}).get("id"):
                raise ConnectError("stale")
            rec, opening = self._ask(folder, rec)
            if rec["state"] != "connected":
                raise ConnectError("not_yet")
            if self.opener is None:
                raise ConnectError("not_built")
            if opening is None:
                raise ConnectError("open_failed")
            try:
                return self.opener.open(archive=archive_name(self.site), identity=os.path.basename(folder), folder=folder,
                                        home=rec["home"], opening=opening)
            except ConnectError:
                raise
            except Exception as e:  # noqa: BLE001 — the opening holds the home's sealed keys: never its text in a log
                log.warning("mnembyte connect: the home was not opened (%s)", type(e).__name__)
                raise ConnectError("open_failed") from None

    def _close(self, folder: str) -> None:
        try:
            self.before_close()
        except Exception as e:  # noqa: BLE001 — it never keeps the person from disconnecting
            log.warning("mnembyte connect: the last look failed (%s)", type(e).__name__)
        if self.opener is not None:
            try:
                self.opener.close(archive=archive_name(self.site), identity=os.path.basename(folder))
            except Exception as e:  # noqa: BLE001
                log.warning("mnembyte connect: the home could not be put aside (%s)", type(e).__name__)
                raise ConnectError("not_closed") from None

    def forget(self) -> None:
        """Stop using the key here. The site is not told: only the person, signed in there, can take the machine out."""
        with self._lock:
            folder, rec = self._live()
            self._close(folder)
            self._save(folder, rec, state=FORGOTTEN)
            self._retire(folder, FORGOTTEN)
