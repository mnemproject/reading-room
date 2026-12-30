"""What an archive says it can carry out: the request kinds in its intake's public answer.

A request can only be answered where the archive's own services know it. The archive says which in `GET /info/<archive>` of
its intake, as `"fulfils": ["invite_address", ...]`. The room holds the intake's address since the join. It asks when the
page that needs the answer is opened, keeps a yes for an hour and any other answer for ten minutes, and asks afresh right
before it files. No other page asks. An intake that does not answer is asked again after half a minute, and its silence never
puts out a yes that still holds: it may only be waking. Nothing is filed on that older yes.

Three answers, and only `yes` opens anything:

    yes       the list names the kind
    no        there is a list, and the kind is not in it
    unknown   no list (an archive that does not say), a malformed one, an answer for another archive or chain, no intake
              known here, or an intake that did not answer

Kinds this room does not know are ignored. Nothing private is sent: the question names the archive only."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .session import JoinError, _NoRedirect

_LOG = logging.getLogger("readingroom.archive_can")

#: the kinds the room files only where the archive says it can carry them out
NEEDS_A_YES = frozenset({"invite_address"})
YES, NO, UNKNOWN = "yes", "no", "unknown"
SAYS = {YES: None,
        NO: "This archive cannot do this yet.",
        UNKNOWN: "This room could not find out whether this archive can do this."}
KEEP_YES, KEEP_OTHER, KEEP_SILENCE = 3600.0, 600.0, 30.0
MAX_KINDS = 500
MAX_BYTES = 1 << 20


def _get(url: str, seconds: float) -> tuple:
    """`(status, json body or None)`. Raises when there is no answer. No redirect is followed: only the intake the room joined
    through speaks for the archive. `seconds` is for each read and for the whole body, however slowly it comes. A body
    that was cut off is no answer."""
    end, raw = time.monotonic() + seconds, b""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(req, timeout=seconds) as resp:  # noqa: S310 — the archive's own intake
            status, whole = resp.status, resp.headers.get("Content-Length")
            while chunk := resp.read1(8192):
                raw += chunk
                if len(raw) > MAX_BYTES:
                    return status, None
                if time.monotonic() > end:
                    raise TimeoutError("the answer took too long")
        if whole is not None and str(len(raw)) != whole.strip():
            raise ConnectionError("the answer was cut off")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


class ArchiveCannot(JoinError):
    """The archive did not say it can carry this out. Nothing was signed or filed."""


def kinds_of(body: Any, name: str, genesis: Any) -> Any:
    """The set of kinds in an intake's answer, or None when it does not say (or does not say it well)."""
    if not isinstance(body, dict) or body.get("deployment") != name:
        return None
    said = body.get("genesis")
    if genesis and str(said or "").lower().removeprefix("0x") != str(genesis).lower().removeprefix("0x"):
        return None
    kinds = body.get("fulfils")
    if not isinstance(kinds, list) or len(kinds) > MAX_KINDS or not all(isinstance(k, str) for k in kinds):
        return None
    return frozenset(kinds)


class ArchiveCan:
    """`join` is the room's JoinService (`archive_record`: the intake, its name for the archive, the chain)."""

    def __init__(self, join: Any, *, get: Callable[[str, float], tuple] = _get,
                 clock: Callable[[], float] = time.monotonic, timeout: float = 10.0) -> None:
        self._join, self._get, self._clock, self._timeout = join, get, clock, timeout
        #: (archive, intake, its name for the archive, chain) -> (asked at, kinds or None, was there no answer)
        self._kept: dict = {}
        self._lock = threading.Lock()

    def answer(self, archive: str, kind: str, *, fresh: bool = False) -> str:
        """`yes`, `no` or `unknown`. Never raises. `fresh` asks the intake now, whatever was kept."""
        try:
            rec = self._join.archive_record(archive) or {}
        except Exception as exc:  # noqa: BLE001 — not known, never a yes
            _LOG.info("%s: its intake could not be looked up (%s)", archive, type(exc).__name__)
            return UNKNOWN
        base, name, genesis = rec.get("intake"), rec.get("intake_name"), rec.get("genesis")
        if not base or not name:
            return UNKNOWN
        key = (archive, base, name, genesis)
        with self._lock:
            kept = self._kept.get(key)
        kinds, asked = (kept or (0, None))[1], self._clock()
        if fresh or not self._holds(kept, kind):
            answered, kinds = self._ask(archive, base, name, genesis)
            with self._lock:                            # looked at again: another question may have been answered meanwhile
                kept = self._kept.get(key)
                newer = kept is not None and kept[0] > asked
                if not newer and (answered or not (self._holds(kept, kind) and kind in (kept[1] or ()))):
                    self._kept[key] = (asked, kinds, not answered)      # silence never puts out a yes that still holds
        return UNKNOWN if kinds is None else YES if kind in kinds else NO

    def _holds(self, kept: Any, kind: str) -> bool:
        if kept is None:
            return False
        at, kinds, silent = kept
        return self._clock() - at < (KEEP_SILENCE if silent else KEEP_YES if kind in (kinds or ()) else KEEP_OTHER)

    def _ask(self, archive: str, base: str, name: str, genesis: Any) -> tuple:
        """`(did it answer, the kinds or None)`."""
        url = f"{str(base).rstrip('/')}/info/{urllib.parse.quote(str(name), safe='')}"
        try:
            status, body = self._get(url, self._timeout)
        except Exception as exc:  # noqa: BLE001 — a closed door is "not known"
            _LOG.info("%s: its intake did not answer (%s)", archive, type(exc).__name__)
            return False, None
        if status >= 500 or status == 429:
            return False, None
        return True, kinds_of(body, name, genesis) if status == 200 else None

    def need(self, archive: str, kind: str, *, fresh: bool = False) -> None:
        """Refuse unless the archive says yes. A kind that needs no yes passes, and nothing is asked."""
        if kind not in NEEDS_A_YES:
            return
        got = self.answer(archive, kind, fresh=fresh)
        if got != YES:
            raise ArchiveCannot(f"{SAYS[got]} Nothing was sent.")
