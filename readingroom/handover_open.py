"""HO4: the NEW machine opens a person's handover package BEFORE any identity exists (machine-agents design §6.3 door 1, §6.5).

What this does, and what it never does.

  peek  : the public header only (kind, time, package fingerprint, key-derivation settings), no passphrase. It says whether this
          room has opened that same package before.
  open  : the passphrase opens the package at the `person-handover` door (an agent's package is refused before any derivation),
          the manifest is shown for the person to confirm, and the inner ENCRYPTED backup file is handed to the page, which opens
          it in the browser with the same passphrase (Q18: one passphrase) and sends the keys to the existing `/restore`.
          A second open of the same package is a FINDING (shown, never hidden); it does not refuse.
  mark  : after a restore succeeds the package is marked restored.

The ledger is a small file of PUBLIC data: a package fingerprint, times and counts. It never holds a passphrase, a key, a word or any
part of the package. It is `<data_dir>/handover/used.json`, mode 0600 in a 0700 folder.

THE PASSPHRASE AND THE KEYS. Nothing here logs, stores or returns the passphrase, a word or a key, and no refusal carries them: every
refusal is one of this module's FIXED sentences (`sealed_package`'s own errors already are), raised outside any `except` so no
exception holds the passphrase or the plaintext as a cause or a context. The routes that call this must not log with captured locals
(`exc_info`, `stack_info`, `logging.exception`, a debug middleware): tests/test_handover_open.py scans for that.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Optional

from . import sealed_package as sp

DOOR = "person-handover"
#: a real package is a few kilobytes (a backup file is at most 4 KiB of ciphertext); anything bigger is not read
MAX_PACKAGE_CHARS = 256 * 1024
MAX_LEDGER = 500
_FP = re.compile(r"^[0-9a-f]{64}\Z")

# every sentence a caller may be shown; the route never shows anything else
MSG_TOO_BIG = "that file is too large to be a handover package"
MSG_NOT_PACKAGE = "that is not a mnem handover package"
MSG_WRONG_DOOR = "this package is not a person's handover package; it belongs to a different door"
MSG_CANNOT_OPEN = "the passphrase is wrong, or the package was changed: it does not open"
MSG_BUSY = "the room is opening another package: try again in a minute (if it keeps saying this, restart the room)"
MSG_FORBIDDEN = "this package holds something a handover package must not carry, so it was not opened"
MSG_REFUSED = "the package was not opened"
MSG_LEDGER = ("this room could not write its note of opened packages (the folder is not writable), so a second open of this package "
              "will not be flagged here")
MSG_NOT_MARKED = ("the identity is restored, but this room could not mark the package used")


class OpenRefused(Exception):
    """A refusal with a FIXED sentence and an HTTP status. Never carries content, a passphrase or a key."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _now() -> float:
    return time.time()


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _count(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**9 else 0


def _clean(rec: dict) -> dict:
    """A ledger entry as the room reads it: a damaged field becomes a safe value, never an exception later."""
    def text(v: Any) -> Optional[str]:
        return v if isinstance(v, str) and len(v) <= 40 else None
    return {"first_opened_at": text(rec.get("first_opened_at")) or "", "last_opened_at": text(rec.get("last_opened_at")),
            "opens": _count(rec.get("opens")), "restored_at": text(rec.get("restored_at"))}


class Ledger:
    """Which handover packages this room has opened and restored. Public data only."""

    def __init__(self, data_dir: str):
        self._dir = os.path.join(os.path.expanduser(data_dir), "handover")
        self._path = os.path.join(self._dir, "used.json")
        self._lock = threading.Lock()
        self._bound: dict = {}               # fingerprint -> the backup's address, in memory only, for the window between open and restore

    def bind(self, fingerprint: str, address: Any) -> None:
        """Remember which address an opened package's backup holds, so a restore marks it used only for THAT address."""
        if _FP.match(fingerprint or "") and isinstance(address, str) and address:
            with self._lock:
                self._bound.pop(fingerprint, None)       # rebinding moves it to the newest place; it never costs another entry its slot
                if len(self._bound) >= 50:
                    self._bound.pop(next(iter(self._bound)))
                self._bound[fingerprint] = address

    def _read(self) -> dict:
        try:
            with open(self._path, "rb") as fh:
                raw = fh.read(1_000_000)
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
        packages = data.get("packages") if isinstance(data, dict) else None
        if not isinstance(packages, dict):
            return {}
        return {k: _clean(v) for k, v in packages.items() if _FP.match(k) and isinstance(v, dict)}

    def _write(self, packages: dict) -> None:
        os.makedirs(self._dir, mode=0o700, exist_ok=True)
        os.chmod(self._dir, 0o700)
        if len(packages) > MAX_LEDGER:       # oldest first out: it is a record, not an archive
            keep = sorted(packages.items(), key=lambda kv: kv[1].get("first_opened_at", ""))[-MAX_LEDGER:]
            packages = dict(keep)
        tmp = f"{self._path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"packages": packages}, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def seen(self, fingerprint: str) -> Optional[dict]:
        with self._lock:
            return self._read().get(fingerprint)

    def record_open(self, fingerprint: str, now: Optional[float] = None) -> Optional[dict]:
        """Note an open. Returns what was recorded BEFORE (None on the first open of this package)."""
        if not _FP.match(fingerprint or ""):
            raise OpenRefused(MSG_REFUSED)
        t = _iso(now if now is not None else _now())
        with self._lock:
            packages = self._read()
            before = packages.get(fingerprint)
            rec = dict(before or {"first_opened_at": t, "opens": 0, "restored_at": None})
            rec["opens"] = int(rec.get("opens") or 0) + 1
            rec["last_opened_at"] = t
            packages[fingerprint] = rec
            self._write(packages)
            return dict(before) if before else None

    def mark_restored(self, fingerprint: str, address: Any = None, now: Optional[float] = None) -> bool:
        """The package's identity is restored on this machine. False when this room never opened that package in this run, or when
        `address` (the identity the restore made) is not the address the opened package's backup holds. Raises OSError if the note
        cannot be written (the caller treats that as best-effort)."""
        if not _FP.match(fingerprint or ""):
            return False
        with self._lock:
            want = self._bound.get(fingerprint)
        if not want or not isinstance(address, str) or address != want:
            return False
        t = _iso(now if now is not None else _now())
        with self._lock:
            packages = self._read()
            rec = packages.get(fingerprint)
            if rec is None:
                return False
            rec["restored_at"] = rec.get("restored_at") or t
            packages[fingerprint] = rec
            self._write(packages)
            return True


def _check_text(package: Any) -> str:
    if not isinstance(package, str) or not package.strip():
        raise OpenRefused(MSG_NOT_PACKAGE)
    if len(package) > MAX_PACKAGE_CHARS:
        raise OpenRefused(MSG_TOO_BIG, 413)
    return package


def _finding(before: dict) -> dict:
    restored = bool(before.get("restored_at"))
    first = str(before.get("first_opened_at"))
    if restored:
        text = ("an identity from this package was already restored on this machine (opened first " + first + "). Restoring it on another "
                "archive here is fine; if you did not do that, treat the package as copied: its passphrase is its whole protection.")
    else:
        text = ("this package was opened on this machine before (" + first + ") and no identity was restored then. A handover package is "
                "meant to be used once: if you did not open it, treat it as copied, because its passphrase is its whole protection.")
    return {"kind": "opened-before", "first_opened_at": before.get("first_opened_at"),
            "opens_before": int(before.get("opens") or 0), "restored_before": restored, "text": text}


def peek(package: Any, ledger: Ledger) -> dict:
    """The public header and whether this room has seen the package. No passphrase, nothing secret."""
    text = _check_text(package)
    bad, head = False, None
    try:
        head = sp.peek_header(text)
    except sp.PackageError:
        bad = True
    if bad or head is None:
        raise OpenRefused(MSG_NOT_PACKAGE)
    if head["kind"] != DOOR:
        raise OpenRefused(MSG_WRONG_DOOR)
    try:
        before = ledger.seen(head["package_fingerprint"])
    except (OSError, ValueError, TypeError):
        before = None
    return {"kind": head["kind"], "created_at": head["created_at"], "package_fingerprint": head["package_fingerprint"],
            "kdf": head["kdf"], "cipher": head["cipher"],
            "seen_before": bool(before), "finding": _finding(before) if before else None}


def _prefill(manifest: dict) -> dict:
    """What the join page fills in: ONLY the intake URL of an archive the manifest names with one (the choice of archive when there are several).
    The handle, the namespaces and the machine nicknames are shown, never filled in; an archive with only a `url` prefills nothing."""
    out = []
    for a in manifest.get("archives") or []:
        if isinstance(a, dict) and a.get("intake_url"):
            out.append({k: a[k] for k in ("name", "intake_url") if a.get(k)})
    return {"archives": out}


def open_for_join(package: Any, passphrase: Any, ledger: Ledger, *, now: Optional[float] = None) -> dict:
    """Open the package at the person's door. Returns the manifest, the still-ENCRYPTED inner backup (the page opens it with
    the same passphrase), the package fingerprint, a prefill for the join, and a finding when this package was opened before."""
    text = _check_text(package)
    err, opened = None, None
    try:
        opened = sp.open_package(text, passphrase, door=DOOR)
    except sp.WrongDoor:
        err = MSG_WRONG_DOOR
    except sp.CannotOpen:
        err = MSG_CANNOT_OPEN
    except sp.PackageBusy:
        err = MSG_BUSY
    except sp.ForbiddenContent:
        err = MSG_FORBIDDEN
    except sp.PackageError:
        err = MSG_NOT_PACKAGE
    except Exception:  # noqa: BLE001 - anything else is refused with a fixed sentence, never its text
        err = MSG_REFUSED
    if err is not None or opened is None:
        raise OpenRefused(err or MSG_REFUSED, 429 if err == MSG_BUSY else 409)
    note, before = None, None
    try:                                  # the note is best-effort: a room that cannot write it still opens the package, and says so
        before = ledger.record_open(opened.fingerprint, now)
    except (OSError, ValueError, TypeError):
        note = MSG_LEDGER
    ledger.bind(opened.fingerprint, opened.backup.get("address"))
    out = {"manifest": opened.manifest, "backup": opened.backup, "package_fingerprint": opened.fingerprint,
           "created_at": opened.created_at, "prefill": _prefill(opened.manifest),
           "finding": _finding(before) if before else None}
    if note:
        out["note"] = note
    return out
