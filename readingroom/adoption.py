"""ADOPTION: how the room knows an archive's custodian adopted ONE version of an app that runs a program
(docs/desktop-app-plan.md §7.2; decided 2026-11-28: a custodian-signed statement).

An arikuri cannot say this: the pallet's `ArikuriInfo` holds only {kuri, topic, deleted}, not who filed it, so any
actant on the channel can file one, and a push on some channels files folder kuris by itself. Instead the custodian
SIGNS a small statement with the custodian key, and anyone pushes it into the book:

    <book>/.mnem/adoptions/<version folder>.json            (a code book: /worktrees/<branch>/.mnem/adoptions/…)

    {"statement": "mnem-adoption/1",
     "genesis": "0x…",              the chain
     "channel": 7,                  the book's channel
     "book": "<book uuid>",
     "folder": "/apps/echo/",       the app's folder in the book
     "kuri": "blake3://…",          the folder's kuri: exactly this version
     "custodian": "5F…",            the custodian's address
     "adopted_at": "2026-11-28T10:00:00Z",
     "expires_at": "2027-02-26T10:00:00Z",   after this the version is no longer adopted
     "signature": "0x…"}            sr25519 over b"mnem-adoption/v1\\n" + the canonical JSON of the fields above

The room accepts it only when the signature verifies against `custodian`, `custodian` IS the channel's custodian as
the room's own chain connection reports it, and every field names this chain, channel, book, folder and version.
The statement lives OUTSIDE the app's folder, so publishing it does not change the version it adopts. It is read
from the book's anchored tree (pushed, never staged); who pushed it does not matter, only who signed it.

WITHDRAWAL is by expiry (decided 2026-11-29). Every statement carries `expires_at`, at most a year after
`adopted_at` (90 days by default). Deleting a statement is not enough on its own: the signed bytes stay in the book's
history and any writer could push them back. An expired statement adopts nothing, wherever it is, so a custodian
withdraws a version by not signing it again; to keep adopting, they sign a fresh statement before the old one runs
out (a minute or more ahead) and push it over the old file. A statement cannot be cut short: until it expires, its bytes can be pushed back
over any later one, so a withdrawal takes effect when the LONGEST statement ever signed for that version runs out
(sign short statements for versions you may want to withdraw soon). The room re-reads the statement before every
start and, while the program runs, about once a minute in the background; it remembers when the last statement
that verified expires, and stops the program then even if the book cannot be read.

Signing is the custodian's act, done where the custodian key lives (`python -m readingroom.adoption sign`, given the
key through an environment variable the custodian sets; the room itself never holds a custodian key).
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable, Optional

FORMAT = "mnem-adoption/1"
DOMAIN = b"mnem-adoption/v1\n"
FIELDS = ("statement", "genesis", "channel", "book", "folder", "kuri", "custodian", "adopted_at", "expires_at")
ADOPTIONS_DIR = "/.mnem/adoptions/"
MAX_STATEMENT = 8 * 1024
DEFAULT_DAYS = 90             # how long a statement adopts, unless the custodian says otherwise
MAX_DAYS = 366                # the longest any statement may adopt: a withdrawal takes effect within this, at worst
FUTURE_SLACK = 24 * 3600      # a statement dated ahead of this computer's clock by more than a day is refused
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def statement_path(kuri: str, folder: str = "/", code_ref: bool = False) -> str:
    """Where the statement for this version goes: `.mnem/adoptions/` at the top of the tree the app lives in, i.e.
    the book's root, or for a code book the worktree holding the app (`/worktrees/<branch>/.mnem/adoptions/`), since
    a code book keeps plain files only under its worktrees."""
    from .services import version_dir
    parts = [p for p in (folder or "/").split("/") if p]
    if len(parts) >= 2 and parts[0] == "worktrees":
        base = f"/worktrees/{parts[1]}"
    elif code_ref:
        base = "/worktrees/main"            # an app installed from a commit's tree: the default branch's worktree
    else:
        base = ""
    return f"{base}{ADOPTIONS_DIR}{version_dir(kuri)}.json"


def _stamp(t: float) -> str:
    return time.strftime(STAMP, time.gmtime(t))


def _parse(stamp) -> Optional[int]:
    """Seconds since the epoch for a `YYYY-MM-DDTHH:MM:SSZ` stamp (UTC, exactly that spelling); else None."""
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", stamp, re.ASCII):
        return None
    import calendar
    try:
        t = time.strptime(stamp, STAMP)
    except ValueError:
        return None
    return calendar.timegm(t) if t.tm_sec < 60 else None      # no leap seconds: one spelling per instant


def unsigned(*, genesis: str, channel: int, book: str, folder: str, kuri: str, custodian: str,
             adopted_at: Optional[str] = None, days: int = DEFAULT_DAYS) -> dict:
    if type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ValueError(f"a statement adopts for 1 to {MAX_DAYS} days")
    start = _parse(adopted_at) if adopted_at else int(time.time())
    if start is None:
        raise ValueError(f"adopted_at must be written {STAMP}")
    return {"statement": FORMAT, "genesis": genesis, "channel": int(channel), "book": book, "folder": folder,
            "kuri": kuri, "custodian": custodian, "adopted_at": _stamp(start),
            "expires_at": _stamp(start + days * 86400)}


def message(stmt: dict) -> bytes:
    """What is signed: the domain tag, then the fields as canonical JSON (sorted keys, no spaces). The tag keeps an
    adoption signature from ever being replayed as anything else the custodian key signs."""
    return DOMAIN + json.dumps({k: stmt[k] for k in FIELDS}, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False).encode("utf-8")


def sign(stmt: dict, keypair) -> dict:
    """The statement with its signature (`keypair` is a substrateinterface Keypair for the custodian address)."""
    if keypair.ss58_address != stmt["custodian"]:
        raise ValueError("the key does not belong to the custodian the statement names")
    return {**stmt, "signature": "0x" + keypair.sign(message(stmt)).hex()}


def verify(raw: bytes, *, genesis: str, channel: int, book: str, folder: str, kuri: str,
           custodian: str, now: Optional[float] = None) -> tuple:
    """`(True, expires)` when `raw` is a statement, signed by `custodian`, adopting exactly this version, and in
    force `now` (`expires`: when it runs out, in epoch seconds); else `(False, why)`."""
    if len(raw) > MAX_STATEMENT:
        return False, "the adoption statement is too large"
    try:
        stmt = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, "the adoption statement is not JSON"
    if not isinstance(stmt, dict) or any(k not in stmt for k in FIELDS + ("signature",)):
        return False, "the adoption statement is missing fields"
    if type(stmt.get("channel")) is not int:            # not true, not 1.0: a whole number
        return False, "the adoption statement's channel is not a whole number"
    want = {"statement": FORMAT, "genesis": genesis, "channel": int(channel), "book": book, "folder": folder,
            "kuri": kuri}
    for k, v in want.items():
        if stmt.get(k) != v:
            return False, f"the adoption statement names a different {k}"
    if not _same_account(stmt.get("custodian"), custodian):
        return False, "the adoption statement names a different custodian"
    start, end = _parse(stmt.get("adopted_at")), _parse(stmt.get("expires_at"))
    if start is None or end is None:
        return False, f"the adoption statement's dates are not written {STAMP}"
    if not start < end <= start + MAX_DAYS * 86400:
        return False, f"the adoption statement must expire after it was signed, and within {MAX_DAYS} days"
    now = time.time() if now is None else now
    if start > now + FUTURE_SLACK:
        return False, "the adoption statement is dated in the future"
    if now >= end:
        return False, (f"the adoption statement expired at {stmt['expires_at']}: the custodian signs a new one to "
                       f"keep adopting this version")
    sig = stmt["signature"]
    if not isinstance(sig, str) or not re.fullmatch(r"0x[0-9a-fA-F]{128}", sig):
        return False, "the adoption statement's signature is malformed"
    try:
        from substrateinterface import Keypair
        # the statement's custodian IS the channel's (same account, checked above), in whichever spelling it uses
        ok = Keypair(ss58_address=stmt["custodian"]).verify(message(stmt), bytes.fromhex(sig[2:]))
    except Exception as e:  # noqa: BLE001 — anything that is not a clean verify is a no
        return False, f"the adoption statement could not be verified ({type(e).__name__})"
    return (True, end) if ok is True else (False, "the adoption statement is not signed by the custodian")


def _public_key(address: str) -> str:
    """The account's public key (hex), whatever ss58 network prefix the address was written with."""
    from substrateinterface.utils.ss58 import ss58_decode
    return ss58_decode(address)


def _same_account(a, b) -> bool:
    """Two ss58 addresses name the same account (the chain may report a different network prefix than the
    custodian's signing tool writes)."""
    try:
        return isinstance(a, str) and isinstance(b, str) and _public_key(a) == _public_key(b)
    except Exception:  # noqa: BLE001 — an address that does not decode names no one
        return False


def chain_custodian(kl) -> Optional[str]:
    """The channel's custodian, read on the room's own chain connection. None when the chain door cannot say
    (the relay door has no such read yet)."""
    fn = getattr(kl.origin_stack.mnembook, "channel_custodian_of", None)
    if fn is None:
        return None
    return fn(kl.origin.channel_id)


class CustodianSigned:
    """The rule services.py asks: `adopted(src, kl, kuri) -> (True, expires) | (False | None, why)`. `read(src, path)`
    returns the bytes of a file in the book's anchored tree (or None); `custodian_of(kl)` the channel's custodian."""

    def __init__(self, read: Callable, custodian_of: Callable = chain_custodian, genesis_of: Callable = None):
        self._read = read
        self._custodian_of = custodian_of
        self._genesis_of = genesis_of or (lambda archive: None)

    def adopted(self, src, kl, kuri: str):
        try:
            custodian = self._custodian_of(kl)
        except Exception as e:  # noqa: BLE001 — not knowing is never a yes
            return None, f"could not read the channel's custodian ({type(e).__name__}: {e})"
        if not custodian:
            return None, "this archive's chain connection cannot say who the channel's custodian is"
        path = statement_path(kuri, src.folder, bool(src.ref))
        raw = self._read(src, path)
        if raw is None:
            return False, (f"no adoption statement for this version: the custodian signs one and it is pushed to "
                           f"{path} in the book")
        genesis = getattr(kl.origin, "chain_id", None) or self._genesis_of(src.archive)
        if not genesis:
            return None, "the room does not know this book's chain"
        return verify(raw, genesis=genesis, channel=kl.origin.channel_id, book=kl.origin.book_uuid,
                      folder=src.folder, kuri=kuri, custodian=custodian)


def main(argv=None) -> int:  # pragma: no cover — the custodian's terminal
    """`python -m readingroom.adoption sign --genesis … --channel … --book … --folder … --kuri … [--days 90]
    --custodian-uri-env NAME`: print a signed statement. The key comes from the environment variable the custodian
    names (a secret URI or mnemonic they set for this one command); nothing is read from any vault."""
    import argparse
    import os
    import sys
    ap = argparse.ArgumentParser(prog="readingroom.adoption")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sign")
    for f in ("genesis", "book", "folder", "kuri"):
        s.add_argument(f"--{f}", required=True)
    s.add_argument("--channel", type=int, required=True)
    s.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"how long this statement adopts the version (1 to {MAX_DAYS} days; default {DEFAULT_DAYS})")
    s.add_argument("--custodian-uri-env", required=True)
    a = ap.parse_args(argv)
    secret = os.environ.get(a.custodian_uri_env)
    if not secret:
        print(f"set {a.custodian_uri_env} to the custodian's secret URI or words first", file=sys.stderr)
        return 2
    from substrateinterface import Keypair
    kp = Keypair.create_from_mnemonic(secret) if " " in secret.strip() else Keypair.create_from_uri(secret)
    stmt = unsigned(genesis=a.genesis, channel=a.channel, book=a.book, folder=a.folder, kuri=a.kuri,
                    custodian=kp.ss58_address, days=a.days)
    print(json.dumps(sign(stmt, kp), indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
