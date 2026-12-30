"""AG2 (docs/design-machine-agents.md §2.5): chain registration for an agent environment.

    join request (deposit) → the custodian seats the agent → poll → bind the principal book → register the keys

It is the SAME join the person's own room runs (`JoinService`, `/api/join/<archive>/…`), run by the AGENT'S room over its own
vault: this module is the person's side of it. It reads and writes nothing secret. It sends three HTTP calls to the
agent's room (adopt its vault identity locally, then deposit / bind-principal / register) and, when the chain answered that
the principal book is bound, writes that channel into the agent's `environment.json`.

THE PERSON'S CLICK AND WORD ON EVERY CHAIN WRITE. `preview()` shows a target card with a fingerprint over the agent, the
archive, the step and (for a deposit) the intake. `act()` sends nothing unless the body carries the person's word, `yes`,
for THAT fingerprint; any other word, or a fingerprint for another step, agent or intake, is refused with nothing sent.
`poll` only reads the intake and needs no word. Nothing starts by itself: no timer, no startup hook.

THE AGENT'S ROOM REFUSES THE THREE WRITES WITHOUT A GATE TOKEN. `issue_gate()` leaves a one-time token file in the
agent's `room/` folder and `act()` sends it as a header; `consume_gate()` (called by the agent room's middleware) accepts it
once, for that step only, within a minute. So a call to the agent room's `/api/join/<archive>/deposit` that does not come
through the person's confirmed click is refused. This is a guard against doing it by accident, not a security boundary:
the files are the same user's (docs/agent-environments.md, "Not isolation").
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as _secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

from .chain_awake import ChainAsleep, State
from .environments import Environments, EnvironmentError_, _write

GATE_HEADER = "X-Mnem-Person-Word"
GATE_FILE = "registration-gate.json"
GATE_TTL = 60.0
#: step → the agent room route that makes the chain write (or sends the request)
WRITE_STEPS = {"deposit": "deposit", "bind": "bind-principal", "register": "register"}
_GATED = re.compile(r"^/api/join/[^/]+/(deposit|bind-principal|register)$")
_STEP_OF_ROUTE = {v: k for k, v in WRITE_STEPS.items()}
_WORD = "yes"


#: what a reply may carry back from the agent's room: scalars only, by name. A deposit receipt carries a poll token and a join
#: response carries paths and endpoints; none of that leaves the agent's room through here.
SHOWN = ("ok", "status", "uuid", "request", "address", "note", "warning", "backup_pending", "submitted", "known", "set", "channel",
         "expected", "registered")


def shown(body) -> dict:
    out = {}
    for k in SHOWN:
        v = (body or {}).get(k) if isinstance(body, dict) else None
        if isinstance(v, str):
            out[k] = v[:300]
        elif isinstance(v, (bool, int)) or v is None and k in (body or {}):
            out[k] = v
    return out


class RegistrationRefused(EnvironmentError_):
    """Nothing was sent."""


def gated_step(method: str, path: str) -> Optional[str]:
    """The step a request to an agent's room is, when it is one of the three gated writes."""
    if method.upper() != "POST":
        return None
    m = _GATED.match(path)
    return _STEP_OF_ROUTE[m.group(1)] if m else None


def _gate_path(env_dir: str) -> str:
    return os.path.join(env_dir, "room", GATE_FILE)


def issue_gate(env_dir: str, step: str, *, now: Optional[float] = None) -> str:
    token = _secrets.token_hex(16)
    rec = {"step": step, "sha256": hashlib.sha256(token.encode()).hexdigest(),
           "expires": (time.time() if now is None else now) + GATE_TTL}
    _write(_gate_path(env_dir), json.dumps(rec), 0o600)
    return token


def gate_holds(env_dir: str, step: str, token: Optional[str], *, now: Optional[float] = None) -> bool:
    """Whether `consume_gate` would say yes. Spends nothing."""
    try:
        with open(_gate_path(env_dir), encoding="utf-8") as f:
            return _gate_is(json.load(f), step, token, now)
    except (OSError, ValueError):
        return False


def _gate_is(rec: object, step: str, token: Optional[str], now: Optional[float]) -> bool:
    if not token or not isinstance(rec, dict) or rec.get("step") != step:
        return False
    if (time.time() if now is None else now) > float(rec.get("expires") or 0):
        return False
    return _secrets.compare_digest(hashlib.sha256(token.encode()).hexdigest(), str(rec.get("sha256") or ""))


def consume_gate(env_dir: str, step: str, token: Optional[str], *, now: Optional[float] = None) -> bool:
    """True once, for the one step the token was issued for. The file is removed FIRST, so a token is never usable twice,
    whatever happens next."""
    path = _gate_path(env_dir)
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        os.unlink(path)
    except (OSError, ValueError):
        return False
    return _gate_is(rec, step, token, now)


def fingerprint(env: dict, step: str, intake_url: str = "", nonce: str = "") -> str:
    body = json.dumps([env["slug"], env["address"], env["deployment"], step, intake_url, nonce], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _intake(url) -> str:
    if not isinstance(url, str) or len(url.strip()) > 2048:
        raise RegistrationRefused("the intake link is the archive's address (http or https)")
    p = urllib.parse.urlparse(url.strip())
    if p.scheme not in ("http", "https") or not p.netloc:
        raise RegistrationRefused("the intake link is the archive's address (http or https)")
    return url.strip()


def _http(method: str, url: str, form: Optional[dict] = None, headers: Optional[dict] = None, timeout: float = 120.0):
    data = urllib.parse.urlencode(form).encode() if form is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Origin": url.split("/api/")[0], "Sec-Fetch-Site": "same-origin", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read(4 << 20).decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(1 << 20).decode("utf-8"))
        except ValueError:
            return e.code, {"error": f"the agent's room answered {e.code}"}
    except (OSError, ValueError) as e:
        raise RegistrationRefused(f"the agent's room did not answer ({type(e).__name__})") from None


NONCE_TTL = 60.0


class AgentRegistration:
    def __init__(self, envs: Environments, *, call: Callable = _http, running: Optional[Callable] = None,
                 now: Callable[[], float] = time.time) -> None:
        self.envs = envs
        self._call = call
        self._running = running or (lambda env: envs.view(env)["running"])
        self._now = now
        self._nonces: dict = {}                       # (slug, step, intake) -> (nonce, expires); in memory only
        self._lock = threading.Lock()
        self._slug_locks: dict = {}

    def _slug_lock(self, slug: str) -> threading.Lock:
        with self._lock:
            return self._slug_locks.setdefault(slug, threading.Lock())

    # the target card the person confirms; each card mints ONE nonce (a minute, in memory), part of its fingerprint
    def preview(self, slug: str, step: str, intake_url: str = "") -> dict:
        if step not in WRITE_STEPS:
            raise RegistrationRefused(f"a step is one of {', '.join(WRITE_STEPS)}")
        env = self.envs.read(slug)
        intake = _intake(intake_url) if step == "deposit" else ""
        nonce = _secrets.token_hex(8)
        with self._lock:
            now = self._now()
            self._nonces = {k: v for k, v in self._nonces.items() if v[1] > now}
            self._nonces[(slug, step, intake)] = (nonce, now + NONCE_TTL)
        says = {"deposit": "Send this agent's join request to the archive's intake (a signed request; the custodian decides).",
                "bind": "Point this agent's address at its principal book on the chain (one signed chain write, by the agent's key).",
                "register": "Register: point this agent's address at its principal book on the chain (a signed chain write, the same "
                            "one as the bind step, when not already set) and unwrap the keys the custodian delivered into this "
                            "agent's own vault."}[step]
        return {"slug": slug, "agent": env.get("name"), "address": env["address"], "deployment": env["deployment"],
                "department": env.get("department"), "step": step, "intake_url": intake or None, "says": says,
                "principal_channel": env.get("principal_channel"), "expires_in": int(NONCE_TTL),
                "fingerprint": fingerprint(env, step, intake, nonce),
                "confirm": f"send {{\"confirm\": {{\"word\": \"{_WORD}\", \"fingerprint\": <fingerprint>}}}} to act"}

    def _take(self, slug: str, step: str, intake: str, conf) -> str:
        """Spend the card's nonce if `conf` is the person's word for exactly it; refuse (nothing sent) otherwise. The nonce is
        removed FIRST: a replayed or double-clicked word finds nothing."""
        env = self.envs.read(slug)
        with self._lock:
            held = self._nonces.pop((slug, step, intake), None)
        ok = (isinstance(conf, dict) and str(conf.get("word", "")).strip().lower() == _WORD and held is not None
              and held[1] > self._now() and conf.get("fingerprint") == fingerprint(env, step, intake, held[0]))
        if not ok:
            raise RegistrationRefused(f"nothing was sent: this needs the person's word, `{_WORD}`, for a card you have just "
                                      "been shown (a card is good for one use and a minute): ask for the card again")
        return held[0]

    def _base(self, slug: str) -> str:
        view = self.envs.start(slug)
        url = view.get("url") if isinstance(view, dict) else None
        if not url:
            raise RegistrationRefused("the agent's room has no address to talk to")
        return url.rstrip("/")

    def _ok(self, status: int, body: dict):
        if status >= 400 or (isinstance(body, dict) and body.get("error")):
            raise RegistrationRefused(str((body or {}).get("error") or f"refused ({status})"))
        return body

    def _held(self, base: str, env: dict) -> list:
        _, held = self._call("GET", f"{base}/api/archives/{env['deployment']}/identities")
        return [r for r in (held or {}).get("identities") or [] if r.get("address") == env["address"]]

    def _adopt(self, base: str, env: dict) -> str:
        """Local only, no chain: the agent's room takes its vault identity as a seat. Returns the NAME of the ONE held
        identity whose address is the card's: every later call names it (`?identity=`), so the agent room's ACTIVE identity,
        which another route could have switched, is never the one that signs."""
        dep = env["deployment"]
        if not self._held(base, env):
            _, held = self._call("GET", f"{base}/api/archives/{dep}/identities")
            mine = [v for v in (held or {}).get("vault") or [] if v.get("address") == env["address"]]
            if len(mine) != 1:
                raise RegistrationRefused("the agent's vault does not offer exactly one identity for its address")
            self._ok(*self._call("POST", f"{base}/api/archives/{dep}/identities/adopt", {"identity": mine[0]["identity"]}))
        return self._the_one(base, env)

    def _the_one(self, base: str, env: dict) -> str:
        rows = self._held(base, env)
        if len(rows) != 1 or not isinstance(rows[0].get("identity"), str) or not rows[0]["identity"]:
            raise RegistrationRefused("the agent's room does not hold exactly one identity for the agent's address: nothing was sent")
        return rows[0]["identity"]

    def act(self, slug: str, step: str, body: Optional[dict] = None) -> dict:
        body = body if isinstance(body, dict) else {}
        intake = _intake(body.get("intake_url") or "") if step == "deposit" else ""
        if step not in WRITE_STEPS:
            raise RegistrationRefused(f"a step is one of {', '.join(WRITE_STEPS)}")
        with self._slug_lock(slug):                       # one write per agent at a time
            nonce = self._take(slug, step, intake, body.get("confirm"))
            env = self.envs.read(slug)
            base = self._base(slug)
            dep = env["deployment"]
            ident = self._adopt(base, env)
            token = issue_gate(self.envs.env_dir(slug), step)
            try:
                form = {"intake_url": intake} if step == "deposit" else {}
                status, got = self._call("POST", f"{base}/api/join/{dep}/{WRITE_STEPS[step]}?identity={urllib.parse.quote(ident)}",
                                         form, {GATE_HEADER: token})
                if status == 503 and isinstance(got, dict) and got.get("asleep") is True and got.get("waking") is True:
                    # its chain is waking and nothing was done, so the card is good for one more minute: the page sends the same
                    # word again until the agent's room lets it in, and a page that is closed sends nothing
                    with self._lock:
                        self._nonces[(slug, step, intake)] = (nonce, self._now() + NONCE_TTL)
                    raise ChainAsleep(dep, State(False, str(got.get("phase") or "waking"), str(got.get("words") or "")))
                out = self._ok(status, got)
            finally:
                try:
                    os.unlink(_gate_path(self.envs.env_dir(slug)))       # an unused token never waits around
                except OSError:
                    pass
            out = shown(out)
            if step in ("bind", "register"):
                out = self._with_channel(slug, out, base, ident)
            return out

    def _with_channel(self, slug: str, out: dict, base: str, ident: str) -> dict:
        try:
            out["principal_channel"] = self._learn(slug, base, ident)
        except EnvironmentError_:
            out["principal_channel"] = None
            out["note"] = ("the write went through; the chain could not be read just now, so the channel is not recorded yet: "
                           "it is learned on the next poll (do not repeat the step)")
        return out

    def poll(self, slug: str) -> dict:
        """Ask the intake whether the custodian answered. A read: no word, and NOTHING is started or adopted here: the agent's
        room must be running and must already hold its identity (deposit does that)."""
        env = self.envs.read(slug)
        if not self._running(env):
            raise RegistrationRefused("the agent's room is not running: start it first (poll starts nothing)")
        base = f"http://127.0.0.1:{int(env['port'])}"
        ident = self._the_one(base, env)
        out = shown(self._ok(*self._call("POST", f"{base}/api/join/{env['deployment']}/poll?identity={urllib.parse.quote(ident)}", {})))
        return self._with_channel(slug, out, base, ident)

    def learn_principal_channel(self, slug: str) -> Optional[int]:
        env = self.envs.read(slug)
        base = self._base(slug)
        return self._learn(slug, base, self._the_one(base, env))

    def _learn(self, slug: str, base: str, ident: str) -> Optional[int]:
        """Write the channel into `environment.json` ONLY when the chain answered that the address is bound to it. A
        packet that merely names a channel, or an unanswered read, writes nothing. (`ch >= 0`: channel 0 is not a book
        channel, and the mutant `ch > 0` is equivalent for any answer the chain gives.)"""
        env = self.envs.read(slug)
        st = self._ok(*self._call("GET", f"{base}/api/join/{env['deployment']}/principal-channel?identity={urllib.parse.quote(ident)}"))
        ch = st.get("channel")
        if st.get("known") is True and st.get("set") is True and type(ch) is int and ch >= 0:
            if env.get("principal_channel") != ch:
                self.envs._update(slug, {"principal_channel": ch})
            return ch
        return None
