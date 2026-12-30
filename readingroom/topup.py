"""The balance watch: when the identity the room acts as runs low on an archive, ask the person whether to request a
top-up from the custodian (the archivist's `top_up` request kind, `physical.top_up`).

The room NEVER files on its own. This service only reads: the per-archive settings (when to ask and up to what
level), the balance, and whether a top-up is already open. The page shows what it says in a sheet, and only the
person's yes files the ask, through the room's ordinary request route (`POST /api/archives/<a>/requests`), which
refuses a second open top-up and a target other than the acting identity (`BookService._top_up_guard`).

On the custodian's side one standing rule funds the machine up to the lower of the level asked and the rule's cap,
sending only the shortfall, within its cool-down, per-period and budget limits; anything outside them waits for the
custodian. The answer comes back on the request (its status and `result`), and the new balance on the spine.

Settings live in the archive's `settings.json` under `top_up`: {enabled, below_mai, fund_to_mai, snoozed_until}.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional

from .kept_reading import DAY, stands
from .session import JoinError

PLANCKS_PER_MAI = 10**12
DEFAULT_BELOW_MAI = "2"
DEFAULT_FUND_TO_MAI = "5"
MAX_FUND_TO_MAI = Decimal(1000)
SNOOZE_HOURS = 24
#: an ask whose status the room could not read is treated as open for this long, then as lost
UNKNOWN_OPEN_DAYS = 7
#: `answered` is open too: a custodian's reply ("funding tomorrow") does not settle a request (the console keeps it
#: in Pending until it is closed), so a second ask must not slip in behind it
_OPEN = ("pending", "in_progress", "routed", "answered")


def _plancks(mai: Any) -> int:
    try:
        d = Decimal(str(mai).strip())
    except (InvalidOperation, ValueError):
        raise JoinError(f"{mai!r} is not an amount of MAI") from None
    if not d.is_finite() or d <= 0:
        raise JoinError("an amount of MAI is more than nothing")
    p = d * PLANCKS_PER_MAI
    if p != p.to_integral_value():
        raise JoinError(f"{mai} MAI is finer than a planck")
    return int(p)


def _mai(plancks: int) -> str:
    d = (Decimal(plancks) / PLANCKS_PER_MAI).normalize()
    return format(d, "f")


def find_open_top_up(entries: Any, address: str, now: datetime) -> Optional[dict]:
    """The top-up in the filed log (`BookService.my_requests`, statuses read live from the request book) that
    `address` asked for and the custodian has not settled. One whose status could not be read counts as open for
    `UNKNOWN_OPEN_DAYS`, so an unreadable book never lets a second ask through."""
    cutoff = (now - timedelta(days=UNKNOWN_OPEN_DAYS)).isoformat()
    for e in entries or ():
        if not isinstance(e, dict) or e.get("kind") != "top_up" or e.get("target") != address:
            continue
        if e.get("status") in _OPEN:
            return e
        if e.get("status_source") != "live" and not e.get("settled") and str(e.get("filed_at") or "") >= cutoff:
            return e
    return None


def top_up_supported() -> bool:
    """Whether the vendored archivist knows the `top_up` kind (its validator would refuse it otherwise)."""
    try:
        from physical.requests import REQUEST_KINDS
    except Exception:  # noqa: BLE001
        return False
    return "top_up" in REQUEST_KINDS


class TopUpService:
    def __init__(self, books: Any, identity: Any,
                 relay_balance: Optional[Callable[[str, str], Optional[int]]] = None,
                 now: Optional[Callable[[], datetime]] = None, clock: Callable[[], float] = time.time) -> None:
        self.books = books
        self.join = books.join
        self.identity = identity
        self._relay_balance = relay_balance
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._clock = clock
        self._cache: dict = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ settings
    def settings(self, archive: str) -> dict:
        raw = (self.join._read(archive, "settings.json") or {}).get("top_up")
        raw = raw if isinstance(raw, dict) else {}
        out = {"enabled": raw.get("enabled") is not False,
               "below_mai": str(raw.get("below_mai") or DEFAULT_BELOW_MAI),
               "fund_to_mai": str(raw.get("fund_to_mai") or DEFAULT_FUND_TO_MAI),
               "snoozed_until": raw.get("snoozed_until") or None,
               "explicit": bool(raw)}
        try:
            below, to = _plancks(out["below_mai"]), _plancks(out["fund_to_mai"])
            if below >= to:
                raise JoinError("")
        except JoinError:                      # a hand-edited file that does not read: the defaults
            out.update(below_mai=DEFAULT_BELOW_MAI, fund_to_mai=DEFAULT_FUND_TO_MAI)
        return out

    def _write(self, archive: str, top_up: dict) -> None:
        from content.keyring import atomic_write_text
        ws = self.join.workspace(archive)
        if not os.path.isdir(ws):
            raise JoinError(f"{archive}: no such archive in this room")
        settings = self.join._read(archive, "settings.json") or {}
        settings["top_up"] = top_up
        atomic_write_text(os.path.join(ws, "settings.json"), json.dumps(settings, indent=2), mode=0o600)
        with self._lock:
            for key in [k for k in self._cache if k[0] == archive]:
                del self._cache[key]

    def set_settings(self, archive: str, *, enabled: bool, below_mai: str, fund_to_mai: str) -> dict:
        below, to = _plancks(below_mai), _plancks(fund_to_mai)
        if below >= to:
            raise JoinError("the level to ask for is above the balance that starts the ask")
        if to > MAX_FUND_TO_MAI * PLANCKS_PER_MAI:
            raise JoinError(f"a top-up asks for at most {MAX_FUND_TO_MAI} MAI")
        cur = self.settings(archive)
        self._write(archive, {"enabled": bool(enabled), "below_mai": _mai(below), "fund_to_mai": _mai(to),
                              "snoozed_until": cur.get("snoozed_until")})
        return self.settings(archive)

    def snooze(self, archive: str, hours: int = SNOOZE_HOURS) -> dict:
        cur = self.settings(archive)
        until = (self._now() + timedelta(hours=max(1, min(int(hours), 24 * 30)))).isoformat()
        self._write(archive, {k: cur[k] for k in ("enabled", "below_mai", "fund_to_mai")} | {"snoozed_until": until})
        return self.settings(archive)

    # ------------------------------------------------------------------ the watch
    def _balance(self, archive: str) -> tuple:
        """(address, plancks or None, why) for the identity the room acts as on `archive`."""
        ident = self.identity.identity(archive) or {}
        self._last_identity = ident.get("identity")
        address = ident.get("address")
        if not ident.get("available") or not address:
            return None, None, ident.get("error") or "no identity is acting on this archive"
        bal = ident.get("balance") or {}
        if bal.get("available") and isinstance(bal.get("plancks"), int):
            return address, bal["plancks"], None
        if self._relay_balance is not None:
            try:
                got = self._relay_balance(archive, address)
                if isinstance(got, int):
                    return address, got, None
            except Exception as e:  # noqa: BLE001 — unread is said, never 0
                return address, None, f"{type(e).__name__}: {e}"
        return address, None, bal.get("error") or "the balance could not be read"

    def open_top_up(self, archive: str, address: str) -> Optional[dict]:
        """The top-up this identity already asked for and the custodian has not settled, if any."""
        return find_open_top_up(self.books.my_requests(archive), address, self._now())

    def check(self, archive: str, *, fresh: bool = False, kept: bool = False) -> dict:
        """What the sheet shows. `state`: unsupported | off | no_request_book | unread | ok | snoozed | open | low.
        Only `low` carries `ask`, the exact request the person confirms. Cached a minute per archive and identity; for a page
        that opens (`kept`) it stands as long as `kept_reading` says, and five minutes when it asks something of the person,
        waits for the custodian or could not be read."""
        key, now = (archive, self.join.active_identity(archive)), self._clock()
        with self._lock:
            hit = self._cache.get(key)
        if hit and not fresh:
            most = 60 if not kept else DAY if hit[1]["state"] in ("ok", "off", "snoozed", "unsupported") else 300
            acted = getattr(getattr(self.books, "awake", None), "acted_at", {}).get(archive, 0)
            over = hit[1]["state"] == "snoozed" and str(hit[1]["settings"]["snoozed_until"]) <= self._now().isoformat()
            if stands(hit[0], acted, now, most) and not over:
                return hit[1]
        out = self._check(archive)
        with self._lock:
            self._cache[key] = (now, out)
        return out

    def _check(self, archive: str) -> dict:
        s = self.settings(archive)
        below, to = _plancks(s["below_mai"]), _plancks(s["fund_to_mai"])
        out: dict = {"archive": archive, "settings": s, "below_plancks": below, "fund_to_plancks": to}
        if not top_up_supported():
            return {**out, "state": "unsupported",
                    "note": "this room's archivist does not know the top_up request yet"}
        if not s["enabled"]:
            return {**out, "state": "off"}
        address, plancks, why = self._balance(archive)
        out.update(address=address, identity=getattr(self, "_last_identity", None),
                   balance=None if plancks is None else
                   {"plancks": plancks, "mai": _mai(plancks)})
        if plancks is None:
            return {**out, "state": "unread", "note": why}
        if plancks >= below:
            return {**out, "state": "ok"}
        lane, why = self.books.request_lane(archive)
        if not lane:
            return {**out, "state": "no_request_book",
                    "note": why or "no request book is set for this archive, so no top-up can be asked for"}
        try:
            opened = self.open_top_up(archive, address)
        except JoinError as e:
            return {**out, "state": "unread", "note": f"whether a top-up is already open could not be read: {e}"}
        if opened:
            return {**out, "state": "open", "open": opened}
        snooze = s.get("snoozed_until")
        if snooze and str(snooze) > self._now().isoformat():
            return {**out, "state": "snoozed"}
        reason = (f"The balance of {address} on {archive} is {_mai(plancks)} MAI, below {s['below_mai']} MAI. "
                  f"Asked from the Reading Room's balance watch.")
        return {**out, "state": "low",
                "ask": {"kind": "top_up", "target": address, "amount": str(to),
                        "params": {"balance_seen": plancks, "reason": reason},
                        "label": f"Top up to {s['fund_to_mai']} MAI",
                        "description": reason}}


__all__ = ["TopUpService", "find_open_top_up", "top_up_supported"]
