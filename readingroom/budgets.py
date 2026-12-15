"""MC5 (machine-agents design §7.3, §7.5): this machine's token BUDGETS, and the out-of-budget exception message.

The budgets are the PERSON'S settings. They type three whole numbers (a 5-hour budget, a 7-day budget, a buffer percent), the
room shows back the exact text with a digest, and only an approval that names that digest keeps them. A change is a new
approval. They are kept per archive, one file each, and are never shared across archives (§7.6: identical numbers in two
archives could link them). No plan's numbers are in this code; the limits below only keep the typing sane.

WHERE THEY GO NEXT is not here: the design puts the approved budgets in the custodian's `capacity.yobj`, written by a
custodian-toolbox tool on the person's approval, and no such tool exists yet. Until it does, the budgets live on this
machine and the machine reads its own (the decision maker reads only its own budgets, §7.5). Nothing here writes the chain,
signs, or reads a key.

THE EXCEPTION MESSAGE is what the machine tells its PERSON when it stops claiming because a window is full: which window,
the counts (used, budget, percent) and when it expects to resume, which is the agent software's own words when it gives
some, else the next window edge the caller computed, else "not known" (never an invented time). Counts and one short
printable line only: no content of any work. (The closed `out_of_budget` pointer note to peers is WK7's, not this.)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime
from typing import Any, Optional

MAX_TOKENS = 10 ** 12
MAX_BUFFER = 50
FIELDS = ("budget_5h_tokens", "budget_week_tokens", "buffer_percent")
WINDOWS = {"five_hour": "5-hour", "seven_day": "7-day"}
MAX_UNTIL = 140
_ARCHIVE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DIGITS = re.compile(r"[0-9]{1,15}")
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


class BudgetError(ValueError):
    """A draft, an archive name or a message input that is refused. The message says why."""


class BudgetStale(BudgetError):
    """The approval names a digest that is not the draft's: what was shown is not what is being approved."""


def _whole(v: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool):
        raise BudgetError(f"{name} must be a whole number")
    if isinstance(v, str) and _DIGITS.fullmatch(v.strip()):
        v = int(v.strip())
    if not isinstance(v, int):
        raise BudgetError(f"{name} must be a whole number")
    if not lo <= v <= hi:
        raise BudgetError(f"{name} must be between {lo:,} and {hi:,}")
    return v


def check(draft: Any) -> dict:
    """The three numbers, normalised; raises BudgetError naming the first problem. A week below the 5 hours is refused."""
    if not isinstance(draft, dict):
        raise BudgetError("the budgets are three numbers: budget_5h_tokens, budget_week_tokens, buffer_percent")
    extra = sorted(str(k) for k in draft if k not in FIELDS)
    if extra or any(k not in draft for k in FIELDS):
        raise BudgetError("the budgets are exactly " + ", ".join(FIELDS) + (f" (not {', '.join(extra)})" if extra else ""))
    out = {"budget_5h_tokens": _whole(draft["budget_5h_tokens"], "the 5-hour budget", 1, MAX_TOKENS),
           "budget_week_tokens": _whole(draft["budget_week_tokens"], "the 7-day budget", 1, MAX_TOKENS),
           "buffer_percent": _whole(draft["buffer_percent"], "the buffer", 0, MAX_BUFFER)}
    if out["budget_week_tokens"] < out["budget_5h_tokens"]:
        raise BudgetError("the 7-day budget cannot be smaller than the 5-hour budget")
    return out


def sheet(draft: Any, archive: Any) -> dict:
    """What the person is asked to approve: the checked values, the exact text, and the digest of both. The text and the digest
    name the ARCHIVE, so what was shown for one archive can never approve another's settings."""
    v = check(draft)
    archive = _archive(archive)
    text = (f"For {archive}: 5-hour budget: {v['budget_5h_tokens']:,} tokens; 7-day budget: {v['budget_week_tokens']:,} tokens; "
            f"buffer: {v['buffer_percent']}%. Kept on this machine for this archive only; changing it is a new approval.")
    digest = hashlib.sha256(json.dumps([v, text], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"values": v, "text": text, "digest": digest}


def _archive(name: Any) -> str:
    if not isinstance(name, str) or not _ARCHIVE.fullmatch(name) or ".." in name:
        raise BudgetError("not an archive name")
    return name


class BudgetStore:
    """One JSON file per archive under `root`. Reads are strict: a damaged or foreign file is "no budgets"."""

    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)
        self._lock = threading.Lock()

    def _path(self, archive: str) -> str:
        return os.path.join(self.root, f"{_archive(archive)}.json")

    def get(self, archive: str) -> Optional[dict]:
        path = self._path(archive)             # a bad archive name raises BudgetError; a bad FILE is "no budgets"
        if os.path.islink(path):               # a planted link is never followed
            return None
        try:
            with open(path, encoding="utf-8") as f:
                rec = json.load(f)
            if not isinstance(rec, dict) or set(rec) != set(FIELDS) | {"set_by", "approved_at"}:
                return None
            if not isinstance(rec["set_by"], str) or not isinstance(rec["approved_at"], str):
                return None
            if check({k: rec[k] for k in FIELDS}) != {k: rec[k] for k in FIELDS}:
                return None
            return rec
        except (OSError, ValueError):          # BudgetError is a ValueError: a file that fails the check is no budgets
            return None

    def approve(self, archive: str, draft: Any, digest: Any, *, set_by: str, now: str) -> dict:
        path = self._path(archive)
        s = sheet(draft, archive)
        if digest != s["digest"]:
            raise BudgetStale("these are not the numbers that were shown: review them again before approving")
        rec = {**s["values"], "set_by": str(set_by), "approved_at": str(now)}
        with self._lock:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.root, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(rec, f, sort_keys=True)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return rec


def _line(v: Any) -> str:
    s = "".join(c if " " <= c <= "~" else " " for c in v if isinstance(v, str))
    return " ".join(s.split())[:MAX_UNTIL]


def out_of_budget_exception(*, window: str, used: Any, budget: Any, software_message: Optional[str] = None,
                            edge: Optional[str] = None) -> dict:
    """The message to the person (see the module doc). `edge` is an ISO time `YYYY-MM-DDTHH:MM:SSZ`."""
    if window not in WINDOWS:
        raise BudgetError(f"window must be one of {', '.join(WINDOWS)}")
    if isinstance(used, bool) or not isinstance(used, int) or used < 0:
        raise BudgetError("used must be a whole number, zero or more")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
        raise BudgetError("budget must be a whole number, one or more")
    if edge is not None and not (isinstance(edge, str) and _ISO.fullmatch(edge) and _valid_time(edge)):
        raise BudgetError("edge must be a UTC time like 2026-12-15T13:00:00Z")
    percent = used * 100 // budget
    said = _line(software_message) if isinstance(software_message, str) else ""
    if said:
        until, src = said, "software"
    elif edge:
        until, src = edge, "window_edge"
    else:
        until, src = None, "unknown"
    when = {"software": f"the agent software says: {until}", "window_edge": f"it expects to resume about {until}",
            "unknown": "when it resumes is not known"}[src]
    line = (f"This machine is out of its {WINDOWS[window]} budget ({used:,} of {budget:,} tokens, {percent}%); "
            f"it is claiming no new work, and {when}.")
    return {"kind": "exception", "reason": "out_of_budget", "window": window, "used": used, "budget": budget,
            "percent": percent, "until": until, "until_source": src, "line": line}


def _valid_time(s: str) -> bool:
    try:
        datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except ValueError:
        return False
