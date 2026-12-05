"""Headset: a separate, READ-ONLY listener so a paired headset (a Meta Quest) can open Studio. Off by default.

WHY A SECOND LISTENER. The room's own API reads every archive, mints identities and signs chain writes with the
person's key, and it has no login: it binds to localhost and refuses anything wider. A headset is another device,
so it must never reach that API. This module is the only thing a headset can talk to:

- **Read only, by construction.** `HeadsetGate` is its own ASGI app. It answers a handful of its own pages
  (pairing, a check page) and forwards ONLY `GET`/`HEAD` requests whose path matches `READ_ROUTES` to the room,
  in process, with the request's cookies, origin and fetch metadata stripped. Nothing that writes, stages, signs,
  mints or reads keys is reachable: those routes are not in the allowlist, so they are a 404 here.
- **Only the books the person picked.** Every forwarded book route names its archive and book, and both must be
  in the person's pick. The archive list, the holdings and the feed are filtered to that pick, and the fields a
  headset has no need for (account addresses, seats, request books) are dropped.
- **Only paired devices.** The setup screen (on the room, localhost only) shows a short code and a QR. A device
  that opens the listener and enters the code gets a random session token in an HttpOnly, Secure, SameSite=Strict
  cookie; the room keeps only its SHA-256. Anything without a live token gets the pairing page and nothing else.
  Removing a device deletes its token: its next request is refused.
- **Off by default, off after a restart.** The listener runs only while the person has switched it on. A restart
  leaves it off unless they ticked "keep on".
- **USB first.** Over a cable (`adb reverse`) the listener stays on 127.0.0.1 and the headset uses
  `http://localhost:<port>`, already a secure context: no certificate, nothing on the network.
- **Wi-Fi, only after the certificate is trusted.** The listener serves https from the room's own authority
  (`localca.py`, a CRITICAL name constraint: `.local`, `.localhost`, loopback) for its own `<name>.local`, binds only
  a PRIVATE network address (never a public one; the setup screen shows which), and never serves the authority's certificate itself: a headset must not fetch the
  thing that makes a connection trustworthy over a connection it cannot yet trust (anyone on the Wi-Fi could answer
  for `<name>.local` and hand over their own authority). The certificate goes onto the headset over USB, checked by
  its fingerprint against the room's screen, and only then is the headset paired.

The person does every step by clicking it on the setup screen (`headset_api.py`); nothing here runs on its own.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from typing import Optional
from urllib.parse import parse_qs, urlsplit

STATE_FILE = "headset.json"
COOKIE = "rr_headset"
PAIR_TTL = 300                 # seconds a pairing code lives
PAIR_TRIES = 5                 # wrong codes before the code is withdrawn
DEFAULT_PORT = 8460
MAX_DEVICES = 8

_SEG = r"[^/?#]+"
# the ONLY room routes a headset reaches (GET/HEAD). Everything else is a 404 on the listener.
READ_ROUTES = [
    ("page", re.compile(r"^/studio$")),
    ("static", re.compile(r"^/static/studio-xr\.js$")),
    ("static", re.compile(r"^/static/vendor/three/three\.module\.js$")),
    ("archives", re.compile(r"^/api/archives$")),
    ("holdings", re.compile(rf"^/api/archives/(?P<a>{_SEG})/holdings$")),
    ("feed", re.compile(rf"^/api/archives/(?P<a>{_SEG})/feed$")),
    ("book", re.compile(rf"^/api/archives/(?P<a>{_SEG})/books/(?P<b>{_SEG})/"
                        r"(?:studio/introduced|list|record|history)$")),
    ("media", re.compile(rf"^/media/(?P<a>{_SEG})/(?P<b>{_SEG})$")),
]
# request headers a forwarded read keeps; everything else (cookies, origin, fetch metadata, auth) is dropped
_KEEP_HEADERS = {b"accept", b"accept-encoding", b"accept-language", b"range", b"if-none-match",
                 b"if-modified-since", b"if-range", b"user-agent"}
_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"private, no-store"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def default_label() -> str:
    """`studio-<this computer>`: the listener's own `.local` name (never one of the archives' permalink names)."""
    host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().split(".")[0].lower()).strip("-") or "room"
    return ("studio-" + host)[:50].rstrip("-")


def _private(ip: str) -> bool:
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (a.is_private or a.is_link_local) and not a.is_loopback


def lan_address() -> str:
    """This computer's address on the network the default route uses ("" when offline). A UDP `connect` sends
    nothing; it only asks the system which source address it would use."""
    with contextlib.suppress(OSError):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))          # TEST-NET-1: never routed anywhere, nothing is sent
            ip = s.getsockname()[0]
            if _private(ip):                     # private ranges only, never public; a VPN on a private range can
                                                 # still match, so the setup screen shows the address it chose
                return ip
    return ""


class HeadsetError(Exception):
    pass


class HeadsetService:
    """The listener's state (one JSON file in the room's data dir) and its life. Thread-safe."""

    def __init__(self, data_dir: str, *, main_app=None, ca_factory=None, label: Optional[str] = None):
        self.path = os.path.join(data_dir, STATE_FILE)
        self.main_app = main_app
        self._ca_factory = ca_factory
        self._lock = threading.RLock()
        self._code: Optional[dict] = None        # {"code", "expires", "tries"}: memory only, never on disk
        self._server = None                       # the running uvicorn.Server, or None
        self._task = None
        self._publisher = None
        self.label = label or default_label()
        self.state = self._load()
        # OFF AFTER A RESTART: whatever the last run did, this run starts with the listener off; `autostart()`
        # turns it back on only when the person ticked "keep on"
        self.state["on"] = False

    # ------------------------------------------------------------------ state

    def _load(self) -> dict:
        base = {"devices": {}, "books": [], "keep_on": False, "on": False, "mode": "usb", "port": DEFAULT_PORT,
                "setup_done": False, "steps": {}}
        with contextlib.suppress(OSError, ValueError):
            with open(self.path, encoding="utf-8") as f:
                got = json.load(f)
            if isinstance(got, dict):
                base.update({k: got[k] for k in base if k in got})
        if not isinstance(base["devices"], dict):
            base["devices"] = {}
        books = []
        for item in base["books"] if isinstance(base["books"], list) else []:
            if isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(x, str) and x for x in item):
                books.append([item[0], item[1]])
        base["books"] = books
        base["devices"] = {k: v for k, v in base["devices"].items() if isinstance(v, dict)}
        return base

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # it holds token hashes: owner only
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=1)
        os.replace(tmp, self.path)

    @property
    def running(self) -> bool:
        return self._server is not None

    def host(self) -> str:
        return f"{self.label}.local"

    def url(self) -> str:
        if self.state["mode"] == "usb":
            return f"http://localhost:{self.state['port']}"
        return f"https://{self.host()}:{self.state['port']}"

    def status(self) -> dict:
        with self._lock:
            devs = [{"id": i, "name": d.get("name", ""), "paired_at": d.get("paired_at"), "last_seen": d.get("last_seen"),
                     "secure_context": d.get("secure_context"), "xr": d.get("xr")}
                    for i, d in sorted(self.state["devices"].items(), key=lambda kv: kv[1].get("paired_at") or 0)]
            steps = {
                "listener": self.running,
                "paired": bool(devs),
                "certificate": any(d.get("secure_context") for d in devs),
                "vr": any(d.get("xr") for d in devs),
            }
            if all(steps.values()) and not self.state["setup_done"]:
                self.state["setup_done"] = True
                self._save()
            return {"on": self.running, "keep_on": self.state["keep_on"], "mode": self.state["mode"],
                    "port": self.state["port"], "host": self.host(), "address": lan_address(), "url": self.url(),
                    "devices": devs, "books": self.state["books"], "steps": steps,
                    "setup_done": self.state["setup_done"],
                    "pairing": ({"expires_in": max(0, int(self._code["expires"] - time.time()))}
                                if self._code and self._code["expires"] > time.time() else None)}

    def set_books(self, books: list) -> list:
        clean = []
        for item in books or []:
            if isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(x, str) and x for x in item):
                if [item[0], item[1]] not in clean:
                    clean.append([item[0], item[1]])
        with self._lock:
            self.state["books"] = clean[:500]
            self._save()
            return self.state["books"]

    def allowed(self, archive: str, book: Optional[str] = None) -> bool:
        with self._lock:
            if book is None:
                return any(a == archive for a, _ in self.state["books"])
            return [archive, book] in self.state["books"]

    def picked_books(self, archive: str) -> set:
        with self._lock:
            return {b for a, b in self.state["books"] if a == archive}

    # ------------------------------------------------------------------ pairing

    def new_code(self) -> dict:
        """A fresh six-digit code for the next device, valid PAIR_TTL seconds. Shown on the room's own screen."""
        with self._lock:
            if len(self.state["devices"]) >= MAX_DEVICES:
                raise HeadsetError(f"{MAX_DEVICES} devices are paired already: remove one first")
            code = f"{secrets.randbelow(10**6):06d}"
            self._code = {"code": code, "expires": time.time() + PAIR_TTL, "tries": 0}
            return {"code": code, "expires_in": PAIR_TTL, "url": f"{self.url()}/pair"}

    def pair(self, code: str, user_agent: str = "") -> Optional[str]:
        """The session token for a device that entered the live code, or None. Wrong codes count; after
        PAIR_TRIES the code is withdrawn and a new one must be shown on the room."""
        with self._lock:
            c = self._code
            if not c or c["expires"] < time.time():
                self._code = None
                return None
            if not hmac.compare_digest(str(code or "").strip().encode("utf-8"), c["code"].encode("ascii")):
                c["tries"] += 1
                if c["tries"] >= PAIR_TRIES:
                    self._code = None
                return None
            self._code = None                                  # one code pairs one device
            token = secrets.token_urlsafe(32)
            dev_id = secrets.token_hex(6)
            self.state["devices"][dev_id] = {"token_sha256": _sha(token), "name": _device_name(user_agent),
                                             "paired_at": int(time.time()), "last_seen": int(time.time())}
            self._save()
            return token

    def device_for(self, token: Optional[str]) -> Optional[str]:
        if not token:
            return None
        h = _sha(token)
        with self._lock:
            for dev_id, d in self.state["devices"].items():
                if hmac.compare_digest(d.get("token_sha256", ""), h):
                    return dev_id
        return None

    def touch(self, dev_id: str) -> None:
        with self._lock:
            d = self.state["devices"].get(dev_id)
            if d and time.time() - (d.get("last_seen") or 0) > 60:
                d["last_seen"] = int(time.time())
                self._save()

    def report(self, dev_id: str, secure_context: bool, xr: bool) -> None:
        with self._lock:
            d = self.state["devices"].get(dev_id)
            if d is None:
                return
            d["secure_context"], d["xr"] = bool(secure_context), bool(xr)
            self._save()

    def remove(self, dev_id: str) -> bool:
        with self._lock:
            gone = self.state["devices"].pop(dev_id, None) is not None
            if gone:
                self._save()
            return gone

    # ------------------------------------------------------------------ the listener's life

    def configure(self, *, mode: Optional[str] = None, port: Optional[int] = None, keep_on: Optional[bool] = None) -> None:
        with self._lock:
            if mode is not None:
                if mode not in ("wifi", "usb"):
                    raise HeadsetError("mode is wifi or usb")
                if self.running and mode != self.state["mode"]:
                    raise HeadsetError("switch the listener off before changing how the headset connects")
                self.state["mode"] = mode
            if port is not None:
                if not (1024 <= int(port) <= 65535):
                    raise HeadsetError("the port must be between 1024 and 65535")
                if self.running and int(port) != self.state["port"]:
                    raise HeadsetError("switch the listener off before changing its port")
                self.state["port"] = int(port)
            if keep_on is not None:
                self.state["keep_on"] = bool(keep_on)
            self._save()

    def _bind_address(self) -> str:
        if self.state["mode"] == "usb":
            return "127.0.0.1"                      # adb reverse reaches localhost; nothing on the network sees it
        ip = lan_address()
        if not ip:
            raise HeadsetError("this computer's network address is not a private one (a VPN, or no Wi-Fi?): join "
                               "the same home or office Wi-Fi as the headset, or use the USB cable")
        return ip

    def _ssl_context(self):
        if self.state["mode"] == "usb":
            return None
        if self._ca_factory is None:
            raise HeadsetError("the room's certificate authority is not available")
        ca = self._ca_factory()
        if not ca.exists():
            raise HeadsetError("create the room's certificate authority first (step 1)")
        return ca.sni_context(lambda: [self.host()])

    async def start(self) -> dict:
        """Switch the listener on, in the room's own event loop. The person's click; never automatic except
        `autostart()` after they ticked "keep on"."""
        import uvicorn
        from .server import https_config, port_in_use, room_config
        with self._lock:
            if self.running:
                return self.status()
            host, port = self._bind_address(), self.state["port"]
            busy = port_in_use(host, port)
            if busy:
                raise HeadsetError(busy)
            gate = HeadsetGate(self, self.main_app)
            ctx = self._ssl_context()
            cfg = https_config(gate, host, port, ctx) if ctx is not None else room_config(gate, host, port)
            cfg.lifespan = "off"
            # OUR socket, bound here: a port taken between the check and the bind is an OSError for the person,
            # not uvicorn's sys.exit inside the room's own event loop
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host, port))
                server = _QuietServer(cfg)
            except OSError as e:
                sock.close()
                raise HeadsetError(f"could not open {host}:{port}: {e.strerror or e}")
            except BaseException:
                sock.close()
                raise
            self._server = server
            self.state["on"] = True
            self._save()

        async def serve():
            try:
                await server.serve(sockets=[sock])
            except BaseException as e:  # noqa: BLE001 — SystemExit included: the room must never go down with it
                server.started = False
                return e
            finally:
                sock.close()

        task = asyncio.get_running_loop().create_task(serve())
        self._task = task
        for _ in range(50):                              # up to ~5 s
            if server.started or task.done():
                break
            await asyncio.sleep(0.1)
        if task.done() and not server.started:
            err = task.result()
            with self._lock:
                if self._server is server:
                    self._server, self._task = None, None
                    self.state["on"] = False
                    self._save()
            raise HeadsetError(f"the listener did not start: {err}")
        if self._server is not server:                   # switched off while it was starting
            return self.status()
        if self.state["mode"] == "wifi":
            self._publish(host)
        return self.status()

    async def stop(self) -> dict:
        with self._lock:
            server, task = self._server, self._task
            self._server, self._task = None, None
            self.state["on"] = False
            self._save()
        self._unpublish()
        if server is not None:
            server.should_exit = True
            server.force_exit = True                     # do not wait: new requests stop now. A response already
                                                         # streaming (a long video) still runs to its end
            if task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(task, timeout=10)
        return self.status()

    async def autostart(self) -> None:
        """On room start: on again ONLY when the person ticked "keep on". A failure leaves it off and says why."""
        if not self.state.get("keep_on"):
            return
        with contextlib.suppress(HeadsetError, OSError):
            await self.start()

    def _publish(self, address: str) -> None:
        """Publish `<label>.local` → this computer's LAN address while the listener is on (macOS `dns-sd`,
        Linux `avahi-publish`); without a responder the headset can use the address from the setup screen."""
        import shutil
        import sys
        from .mdns import Publisher

        def command(name: str, port: int):
            if sys.platform == "darwin" and shutil.which("dns-sd"):
                return ["dns-sd", "-P", name, "_https._tcp", "local", str(port), f"{name}.local", address]
            if shutil.which("avahi-publish"):
                return ["avahi-publish", "-a", "-R", f"{name}.local", address]
            return None

        with contextlib.suppress(Exception):
            self._publisher = Publisher(self.state["port"], command_for=command)
            self._publisher.sync([self.label])

    def _unpublish(self) -> None:
        p, self._publisher = self._publisher, None
        if p is not None:
            with contextlib.suppress(Exception):
                p.stop()


def _device_name(ua: str) -> str:
    ua = ua or ""
    for needle, name in (("OculusBrowser", "Meta Quest browser"), ("Quest", "Meta Quest"), ("Pico", "Pico"),
                         ("Android", "Android device"), ("iPhone", "iPhone"), ("Macintosh", "Mac"),
                         ("Windows", "Windows PC")):
        if needle in ua:
            return name
    return "a device"


class _QuietServer:
    """uvicorn.Server that never touches signal handlers: it runs inside the room's own loop, beside its servers."""

    def __new__(cls, config):
        import uvicorn

        class Quiet(uvicorn.Server):
            @contextlib.contextmanager
            def capture_signals(self):            # uvicorn >= 0.29
                yield

            def install_signal_handlers(self):   # older uvicorn
                return None

        return Quiet(config)


# ---------------------------------------------------------------------------------------------- the gate

def _route(path: str):
    for kind, rx in READ_ROUTES:
        m = rx.match(path)
        if m:
            return kind, m.groupdict()
    return None, {}


def _cookie(scope) -> Optional[str]:
    for k, v in scope.get("headers") or []:
        if k == b"cookie":
            for part in v.decode("latin-1").split(";"):
                name, _, val = part.strip().partition("=")
                if name == COOKIE:
                    return val
    return None


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k == name:
            return v.decode("latin-1")
    return ""


def _drop_addresses(obj):
    """An account address (ss58) in any text keeps only its first 8 characters."""
    rx = re.compile(r"\b5[1-9A-HJ-NP-Za-km-z]{47}\b")
    if isinstance(obj, str):
        return rx.sub(lambda m: m.group(0)[:8] + "…", obj)
    if isinstance(obj, list):
        return [_drop_addresses(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _drop_addresses(v) for k, v in obj.items()}
    return obj


class HeadsetGate:
    """The listener's whole surface (an ASGI app). See the module docstring for what it lets through."""

    def __init__(self, svc: HeadsetService, room_app):
        self.svc, self.room = svc, room_app

    # -------- what the listener answers for itself

    def _hosts_ok(self, scope) -> bool:
        host = (_header(scope, b"host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if self.svc.state["mode"] == "usb":
            return host in {"localhost", "127.0.0.1"}
        return host == self.svc.host().lower()

    def _same_origin(self, scope) -> bool:
        sfs = _header(scope, b"sec-fetch-site")
        if sfs:
            return sfs == "same-origin"
        origin = _header(scope, b"origin") or _header(scope, b"referer")
        if not origin:
            return False
        h = (urlsplit(origin).hostname or "").lower()
        return h == (_header(scope, b"host") or "").rsplit(":", 1)[0].strip("[]").lower()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            msg = await receive()
            while msg["type"] != "lifespan.shutdown":
                await send({"type": msg["type"] + ".complete"})
                msg = await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["type"] != "http":                      # no websockets on the headset listener
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        method, path = scope["method"], scope["path"]
        if not self._hosts_ok(scope):
            return await _send(send, 421, b'{"error":"unrecognised Host"}', b"application/json")
        dev = self.svc.device_for(_cookie(scope))
        if path == "/pair":
            if method == "GET":
                return await _send(send, 200, _pair_page(), b"text/html; charset=utf-8")
            if method == "POST":
                if not self._same_origin(scope):
                    return await _send(send, 403, b'{"error":"cross-origin request refused"}', b"application/json")
                body = await _read_body(receive, 4096)
                code = (parse_qs(body.decode("utf-8", "replace")).get("code") or [""])[0]
                token = self.svc.pair(code, _header(scope, b"user-agent"))
                if not token:
                    return await _send(send, 403, _pair_page("That code is not right, or it has expired. "
                                                               "Show a new one on the room."), b"text/html; charset=utf-8")
                secure = "; Secure" if self.svc.state["mode"] == "wifi" else ""
                cookie = f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000{secure}"
                return await _send(send, 303, b"", b"text/plain", extra=[(b"location", b"/check"),
                                                                         (b"set-cookie", cookie.encode())])
            return await _send(send, 405, b'{"error":"method not allowed"}', b"application/json")
        if dev is None:
            # unpaired: the pairing page for a person, a refusal for anything else
            if method == "GET" and path in ("/", "/check", "/studio"):
                return await _send(send, 303, b"", b"text/plain", extra=[(b"location", b"/pair")])
            return await _send(send, 401, b'{"error":"this device is not paired with the room"}', b"application/json")
        self.svc.touch(dev)
        if path == "/" and method in ("GET", "HEAD"):
            return await _send(send, 303, b"", b"text/plain", extra=[(b"location", b"/studio")])
        if path == "/check" and method == "GET":
            return await _send(send, 200, _check_page(), b"text/html; charset=utf-8")
        if path == "/report" and method == "POST":
            if not self._same_origin(scope):
                return await _send(send, 403, b'{"error":"cross-origin request refused"}', b"application/json")
            body = await _read_body(receive, 1024)
            with contextlib.suppress(ValueError):
                got = json.loads(body or b"{}")
                if isinstance(got, dict):
                    self.svc.report(dev, got.get("secure_context") is True, got.get("xr") is True)
            return await _send(send, 200, b'{"ok":true}', b"application/json")
        if method not in ("GET", "HEAD"):
            return await _send(send, 405, b'{"error":"the headset listener is read only"}', b"application/json")
        kind, parts = _route(path)
        if kind is None:
            return await _send(send, 404, b'{"error":"not on the headset listener"}', b"application/json")
        if "b" in parts and not self.svc.allowed(parts["a"], parts["b"]):
            return await _send(send, 403, b'{"error":"this book is not shared with the headset"}', b"application/json")
        if kind in ("holdings", "feed") and not self.svc.allowed(parts["a"]):
            return await _send(send, 403, b'{"error":"this archive is not shared with the headset"}', b"application/json")
        return await self._forward(scope, receive, send, kind, parts)

    # -------- forwarding a read to the room, in process

    async def _forward(self, scope, receive, send, kind, parts):
        if self.room is None:
            return await _send(send, 503, b'{"error":"the room is not attached"}', b"application/json")
        headers = [(k, v) for k, v in scope.get("headers") or [] if k in _KEEP_HEADERS]
        headers.append((b"host", b"127.0.0.1"))
        inner = dict(scope)
        from urllib.parse import quote
        # the room routes on EXACTLY the path the gate checked: its raw form is rebuilt from it, never passed on
        inner.update({"headers": headers, "scheme": "http", "server": ("127.0.0.1", 0),
                      "client": ("127.0.0.1", 0), "root_path": "",
                      "raw_path": quote(scope["path"], safe="/").encode("ascii")})
        # every JSON read is held back and checked; only the page, the two scripts and media stream straight through
        filtering = kind in ("archives", "holdings", "feed", "book")
        captured = {"status": 200, "headers": [], "body": b""}

        held = {"on": False}

        async def relay(message):
            if message["type"] == "http.response.start" and kind == "media" and message["status"] >= 400:
                held["on"] = True                       # an error from /media is JSON: hold it and shorten it too
                captured["status"] = message["status"]
                return
            if held["on"]:
                if message["type"] == "http.response.body":
                    captured["body"] += message.get("body", b"")
                return
            if message["type"] == "http.response.start":
                hs = [(k, v) for k, v in message.get("headers") or [] if k.lower() != b"set-cookie"]
                if filtering:
                    captured["status"], captured["headers"] = message["status"], hs
                    return
                hs = [(k, v) for k, v in hs if k.lower() not in {h for h, _ in _SECURITY_HEADERS}]
                await send({"type": "http.response.start", "status": message["status"],
                            "headers": hs + _SECURITY_HEADERS})
                return
            if message["type"] == "http.response.body" and filtering:
                captured["body"] += message.get("body", b"")
                return
            await send(message)

        await self.room(inner, receive, relay)
        if held["on"]:
            try:
                data = json.loads(captured["body"] or b"null")
            except ValueError:
                data = {"error": "the room could not serve this file"}
            return await _send(send, captured["status"], json.dumps(_drop_addresses(data)).encode(), b"application/json")
        if filtering:
            try:
                data = json.loads(captured["body"] or b"null")
            except ValueError:
                # never pass on what could not be read and filtered
                return await _send(send, 502, b'{"error":"the room\'s answer could not be read"}', b"application/json")
            if captured["status"] == 200:
                data = self._filter(kind, parts, data)
            body = json.dumps(_drop_addresses(data), ensure_ascii=False).encode()
            await _send(send, captured["status"], body, b"application/json")

    def _filter(self, kind, parts, data):
        if kind == "archives":
            rows = data if isinstance(data, list) else data.get("archives", [])
            keep = []
            for a in rows:
                if not self.svc.allowed(str(a.get("name"))):
                    continue
                keep.append({"name": a.get("name"), "permalink_host": a.get("permalink_host"), "step": a.get("step"),
                             "identity": str(a.get("identity") or "").split("--")[0],
                             "books": len(self.svc.picked_books(str(a.get("name")))),
                             "endpoints": {"genesis": (a.get("endpoints") or {}).get("genesis")}})
            return keep
        archive = parts["a"]
        picked = self.svc.picked_books(archive)
        if kind == "holdings":
            projects = []
            for p in data.get("projects") or []:
                books = [_book(b) for b in p.get("books") or [] if b.get("uuid") in picked]
                if books:
                    projects.append({"project_id": p.get("project_id"), "project_uuid": p.get("project_uuid"),
                                     "roles": p.get("roles") or [], "from_share": p.get("from_share"), "books": books})
            ungrouped = []
            for g in data.get("ungrouped") or []:
                books = [_book(b) for b in g.get("books") or [] if b.get("uuid") in picked]
                if books:
                    ungrouped.append({"purpose": g.get("purpose"), "books": books})
            return {"projects": projects, "ungrouped": ungrouped}
        if kind == "feed":
            rows = [_drop_addresses({k: v for k, v in r.items() if k != "signer"})
                    for r in data.get("rows") or [] if r.get("book") in picked]
            return {"rows": rows, "next_cursor": None}
        return data


def _book(b: dict) -> dict:
    return {k: b.get(k) for k in ("uuid", "channel", "label", "kind", "purpose", "has_key") if k in b}


def _unq(s: str) -> str:
    from urllib.parse import unquote
    return unquote(s)


async def _read_body(receive, limit: int) -> bytes:
    body = b""
    while True:
        msg = await receive()
        body += msg.get("body", b"")
        if len(body) > limit:
            return body[:limit]
        if not msg.get("more_body"):
            return body


async def _send(send, status: int, body: bytes, ctype: bytes, extra=None):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode())]
                + _SECURITY_HEADERS + (extra or [])})
    await send({"type": "http.response.body", "body": body})


_STYLE = ("body{margin:0;background:#0f1a22;color:#ece3d0;font:16px/1.5 -apple-system,system-ui,sans-serif;display:flex;"
          "min-height:100vh;align-items:center;justify-content:center}main{max-width:520px;padding:32px}"
          "h1{font-size:26px;margin:0 0 8px}p{color:#9fb0b7}input{font:600 34px/1 ui-monospace,Menlo,monospace;"
          "letter-spacing:.3em;width:8ch;padding:10px 14px;border-radius:10px;border:1px solid #2a3d49;background:#16252f;"
          "color:#ece3d0}button,a.b{font:600 16px/1 system-ui;background:#d1a648;color:#0f1a22;border:0;border-radius:999px;"
          "padding:12px 20px;margin-left:10px;cursor:pointer;text-decoration:none;display:inline-block}"
          ".err{color:#c0603f}.ok{color:#d1a648}")


def _pair_page(error: str = "") -> bytes:
    from html import escape
    err = f'<p class="err">{escape(error)}</p>' if error else ""
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Pair with the Reading Room</title><style>{_STYLE}</style><main><h1>Pair this headset</h1>"
            f"<p>Enter the six-digit code the Reading Room shows on its <b>Set up a headset</b> screen.</p>{err}"
            f"<form method=post action=/pair><input name=code inputmode=numeric autocomplete=one-time-code "
            f"pattern='[0-9]{{6}}' maxlength=6 required autofocus><button>Pair</button></form>"
            f"<p>Only the books chosen on the room are shared with a paired device, and only to read.</p></main>"
            "<script>const c=(location.hash||'').slice(1);if(/^[0-9]{6}$/.test(c)){"
            "document.querySelector('input[name=code]').value=c;history.replaceState(null,'','/pair');}</script>"
            ).encode()


def _check_page() -> bytes:
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Headset check</title><style>{_STYLE}</style><main><h1>Paired</h1><p id=s>Checking this browser…</p>"
            "<p><a class=b href=/studio>Open Studio</a></p></main><script>"
            "(async()=>{let xr=false;try{xr=!!(navigator.xr&&await navigator.xr.isSessionSupported('immersive-vr'))}catch(e){}"
            "const sc=window.isSecureContext;"
            "await fetch('/report',{method:'POST',headers:{'content-type':'application/json'},"
            "body:JSON.stringify({secure_context:sc,xr})}).catch(()=>{});"
            "document.getElementById('s').innerHTML=(sc?'<span class=ok>Secure connection: yes.</span> ':"
            "'<span class=err>This page is not a secure context: the certificate is not trusted yet.</span> ')+"
            "(xr?'<span class=ok>Enter VR: available.</span>':'<span class=err>Enter VR: not available in this browser.</span>');"
            "})();</script>").encode()
