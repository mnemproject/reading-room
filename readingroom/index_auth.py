"""SIGNED LISTINGS: the `X-Mnem-Token` + `X-Mnem-Delegation` headers the room sends on the index's path routes
(`GET /books/{b}/list|recent|row|folders`, `POST /books/{b}/resolve`).

Those routes show a book's path tree, so the index checks the pair against the book's read ACL; an index that
requires it (`INDEX_REQUIRE_LIST_AUTH`), and the arann network door in front of a friend's local archive
(mnem-archivist `services/arann/arann/door.py`, `INDEX_SIGNED`), answer them only signed. Without the pair a
room on another device would see no folders and no timeline there.

ONE DELEGATION PER SESSION. The chain key signs one delegation for an ephemeral device key, and the device key
signs each listing. The delegation is the process's one `SessionDelegate` for the identity, the same one
`bootstrap.kilai.build_stacks` hands the gateway's reads (same address, same TTL), so an identity held in a
browser extension approves one popup per session for listings and reads together, never one per folder.

SIGNING IS AN AID, NEVER A NEW WAY TO FAIL. When no signature can be made (the popup refused, no room page open
to ask, a call on the event loop that must not wait for one) the listing goes unsigned; when the index refuses
the signed one (403: an index with no chain verifier wired) it is asked again unsigned. Either way the index
decides, exactly as it did before this module.

The headers are the shape `content.reqauth.list_request_headers` makes (the token's `kuri` is `list:<route>`).
This module builds them from the reqauth primitives the vendored archivist already has.
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlsplit

_LOG = logging.getLogger("readingroom.index_auth")

LIST_ROUTES = ("list", "recent", "row", "folders", "resolve")


def _on_event_loop() -> bool:
    import asyncio
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _delegate(signer: Any):
    """The process's session delegate for `signer` — the one the gateway's reads use (`build_stacks`)."""
    from content.reqauth import session_delegate
    from mnembook.client import is_extension_signer

    def sign(message: bytes) -> str:
        sig = signer.sign(message)
        return sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig).removeprefix("0x")
    return session_delegate(signer.ss58_address, sign,
                            ttl_seconds=4 * 3600 if is_extension_signer(signer) else 3600)


def listing_headers(signer: Any, book: str, route: str, *, now: Optional[int] = None) -> Optional[dict]:
    """The signed headers for one `route` listing of `book` by `signer`, or None when none can be made."""
    if signer is None or route not in LIST_ROUTES:
        return None
    from mnembook.client import is_extension_signer
    if is_extension_signer(signer) and _on_event_loop():
        # the page answers a signing job through the loop; asking from the loop would wait on itself
        return None
    from content.reqauth import sign_request
    ts = int(time.time()) if now is None else int(now)
    try:
        device, delegation = _delegate(signer).device_and_delegation(signer.ss58_address, ts)
        tok = sign_request(device, book, "list:" + route, ts, secrets.token_hex(8))
    except Exception as e:  # noqa: BLE001 — a refused popup or no page open: unsigned, the index decides
        _LOG.warning("could not sign the %s listing of %s (%s: %s) — asking unsigned", route, book,
                     type(e).__name__, e)
        return None
    return {
        "X-Mnem-Token": json.dumps({"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                                    "signature": tok.signature}, separators=(",", ":")),
        "X-Mnem-Delegation": json.dumps({"address": delegation.address, "device_pub": delegation.device_pub,
                                         "expiry": delegation.expiry, "signature": delegation.signature},
                                        separators=(",", ":")),
    }


def _route_of(url: str) -> tuple[str, str]:
    """`(book, route)` of an index URL `…/books/<book>/<route>[?…]`, or `("", "")`."""
    parts = urlsplit(url).path.rstrip("/").split("/")
    if len(parts) >= 3 and parts[-3] == "books" and parts[-1] in LIST_ROUTES:
        return unquote(parts[-2]), parts[-1]
    return "", ""


def signed_get(signer: Any, get: Callable[..., tuple]) -> Callable[[str], tuple]:
    """A `get(url) -> (status, body)` for `content.index_sync.IndexReadClient` that signs the listing routes
    with `signer` and asks once more unsigned on a 403; every other route goes through untouched.
    `get(url, headers=None)` is the transport."""
    def call(url: str):
        book, route = _route_of(url)
        headers = listing_headers(signer, book, route) if route else None
        if headers is None:
            return get(url)
        status, body = get(url, headers=headers)
        return get(url) if status == 403 else (status, body)
    return call


def urllib_get(timeout: float) -> Callable[..., tuple]:
    """The `(status, body)` transport `IndexReadClient` uses, with request headers."""
    import urllib.error
    import urllib.request

    def get(url: str, headers: Optional[dict] = None):
        req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — the archive's own index
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read() or b"{}")
            except ValueError:
                body = {}
            return e.code, body if isinstance(body, dict) else {}
    return get
