"""Which key exchange a TLS connection from this machine really uses (PQ9: post-quantum hybrid transport).

Traffic recorded today can be opened later if its key exchange was classical (X25519 or P-256 alone). The hybrid
group `X25519MLKEM768` closes that, and it needs BOTH ends: this Python's OpenSSL must offer it (3.5 or newer does),
and the server must pick it. Every client library the room uses (urllib, httpx, requests, websocket-client) goes
through the standard `ssl` module, so one reading of this Python covers them all.

Python before 3.15 cannot say which group was negotiated, so this reads it from the handshake itself: the
ClientHello (what we offered) and the ServerHello (what the server picked) are sent in the clear. The handshake is
completed with the ordinary certificate checks, then closed. No request, no credential, nothing after the handshake.

IT ONLY REPORTS. A connection without the hybrid group keeps working; nothing here refuses one. It says nothing
about WHO the server is: certificates are still classical everywhere.
"""
from __future__ import annotations

import socket
import ssl
import struct
import time
import urllib.parse
import urllib.request
from typing import Optional

HYBRID = "X25519MLKEM768"
#: IANA "TLS Supported Groups".
#: Known post-quantum: the hybrids, and ML-KEM alone. A group in neither table is "not recognised", never "classical".
_POST_QUANTUM = {0x11EC: HYBRID, 0x11EB: "SecP256r1MLKEM768", 0x11ED: "SecP384r1MLKEM1024",
                 0x11EE: "curveSM2MLKEM768", 0x0200: "ML-KEM-512", 0x0201: "ML-KEM-768", 0x0202: "ML-KEM-1024"}
_CLASSICAL = {0x001D: "X25519", 0x0017: "P-256", 0x0018: "P-384", 0x0019: "P-521", 0x001E: "X448"}
_SUPPORTED_GROUPS, _KEY_SHARE = 10, 51
_HANDSHAKE, _APPLICATION_DATA = 22, 23
_CLIENT_HELLO, _SERVER_HELLO = 1, 2
#: RFC 8446 4.1.3: a ServerHello with this random is a HelloRetryRequest, and the real one follows it.
_RETRY = bytes.fromhex("cf21ad74e59a6111be1d8c021e65b891c2a211167abb8c5e079e09e2c8a8339c")


def _name(group: int) -> str:
    return _POST_QUANTUM.get(group) or _CLASSICAL.get(group) or f"group 0x{group:04x}"


def _hello(records: bytes, kind: int) -> bytes:
    """The ClientHello or ServerHello in a run of TLS records, or b"" if there is none. Alerts and other plaintext
    records before it are skipped; after a HelloRetryRequest the ServerHello that follows is preferred."""
    out, found, p = b"", b"", 0
    while p + 5 <= len(records) and records[p] != _APPLICATION_DATA:
        n = struct.unpack_from(">H", records, p + 3)[0]
        if records[p] == _HANDSHAKE:
            out += records[p + 5:p + 5 + n]
        p += 5 + n
        while len(out) >= 4 and len(out) >= 4 + int.from_bytes(out[1:4], "big"):
            n = 4 + int.from_bytes(out[1:4], "big")
            message, out = out[:n], out[n:]
            if message[0] == kind:
                found = message
                if kind == _CLIENT_HELLO or message[6:38] != _RETRY:
                    return found
    return found


def _extensions(hello: bytes) -> dict:
    """`{type: body}` of a ClientHello or a ServerHello."""
    if not hello:
        return {}
    p = 4 + 2 + 32                                   # header, legacy_version, random
    p += 1 + hello[p]                                # legacy_session_id
    if hello[0] == _CLIENT_HELLO:
        p += 2 + struct.unpack_from(">H", hello, p)[0]   # cipher_suites
        p += 1 + hello[p]                                # compression methods
    else:
        p += 2 + 1                                       # the one cipher suite, the one compression method
    if p + 2 > len(hello):
        return {}                                    # TLS 1.2 may carry no extensions at all
    end = p + 2 + struct.unpack_from(">H", hello, p)[0]
    p += 2
    out = {}
    while p + 4 <= end:
        kind, n = struct.unpack_from(">HH", hello, p)
        out[kind] = hello[p + 4:p + 4 + n]
        p += 4 + n
    return out


def _offered(client_hello: bytes) -> list:
    body = _extensions(client_hello).get(_SUPPORTED_GROUPS, b"")
    return [_name(g) for (g,) in struct.iter_unpack(">H", body[2:])]


def _picked(server_hello: bytes) -> Optional[int]:
    """The number of the group the server picked, or None (below TLS 1.3 the ServerHello does not name one)."""
    body = _extensions(server_hello).get(_KEY_SHARE, b"")
    return struct.unpack_from(">H", body)[0] if len(body) >= 2 else None


def offered_here(context: Optional[ssl.SSLContext] = None) -> list:
    """The groups this Python offers, read from a ClientHello that is made and never sent."""
    out = ssl.MemoryBIO()
    tls = (context or ssl.create_default_context()).wrap_bio(ssl.MemoryBIO(), out, server_hostname="localhost")
    try:
        tls.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return _offered(_hello(out.read(), _CLIENT_HELLO))


def negotiated(host: str, port: int = 443, *, timeout: float = 5.0,
               context: Optional[ssl.SSLContext] = None) -> dict:
    """One verified handshake with `host`: `{version, group, offered, kind}`, `kind` being "post-quantum",
    "classical" or "unknown". Raises what the socket or the certificate check raises. `timeout` bounds each address
    tried, as it does for the door's own dial, and then the handshake as a whole."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = (context or ssl.create_default_context()).wrap_bio(incoming, outgoing, server_hostname=host)
    sent, received = b"", b""
    with socket.create_connection((host, port), timeout) as conn:
        deadline = time.monotonic() + timeout        # after the connect: a dead IPv6 route may have used one up
        while True:
            try:
                tls.do_handshake()
                done = True
            except ssl.SSLWantReadError:
                done = False
            data = outgoing.read()
            sent += data
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("the TLS handshake did not finish in time")
            conn.settimeout(left)
            if data:
                conn.sendall(data)
            if done:
                break
            got = conn.recv(65536)
            if not got:
                raise ConnectionError("the server closed the connection during the TLS handshake")
            received += got
            incoming.write(got)
    group, version = _picked(_hello(received, _SERVER_HELLO)), tls.version()
    if group in _POST_QUANTUM:
        kind = "post-quantum"
    elif group in _CLASSICAL or version != "TLSv1.3":    # nothing below TLS 1.3 has a post-quantum exchange
        kind = "classical"
    else:
        kind = "unknown"
    return {"version": version, "group": None if group is None else _name(group),
            "offered": _offered(_hello(sent, _CLIENT_HELLO)), "kind": kind}


def here_line() -> tuple:
    """`(ok, words)`: whether this Python offers the hybrid group at all."""
    if HYBRID in offered_here():
        return True, f"{ssl.OPENSSL_VERSION} offers {HYBRID}"
    return False, (f"{ssl.OPENSSL_VERSION} does not offer {HYBRID} (OpenSSL 3.5 or newer normally does): "
                   f"connections still work, with a classical key exchange")


def line(url: str, *, timeout: float = 5.0, context: Optional[ssl.SSLContext] = None) -> str:
    """One plain line about the connection to `url`. Never raises: a reading that failed is said."""
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port or 443
        if parts.scheme != "https" or not host:
            return "no TLS (plain http)"
        if urllib.request.getproxies().get("https") and not urllib.request.proxy_bypass(parts.netloc):
            return "not checked: this machine reaches it through a proxy"
        got = negotiated(host, port, timeout=timeout, context=context)
    except ssl.SSLCertVerificationError:
        return "not checked: the server's certificate could not be verified"
    except TimeoutError:
        return "not checked: no answer in time"
    except Exception as e:  # noqa: BLE001 — a report, not a gate
        return f"not checked ({type(e).__name__})"
    used = got["group"] or f"{got['version']} key exchange"
    if got["kind"] == "post-quantum":
        return f"{used} (post-quantum{' hybrid' if 'MLKEM' in used else ''})"
    if got["kind"] == "unknown":
        return f"{used} (not recognised: it may or may not be post-quantum)"
    if HYBRID in got["offered"]:
        return f"{used} (classical: the server did not pick the hybrid this machine offered)"
    return f"{used} (classical: this machine's {ssl.OPENSSL_VERSION} does not offer the hybrid)"
