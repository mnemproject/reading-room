"""Is this build too old to mint an identity on? (docs/design/room-release-carries-pq-words.md §2, RP3/RP4/RP6.)

`freshness(build, record, now)` is a PURE function: the room's own build record, the newest release record of its
line (already verified, or None when the feed could not be read) and a clock in, a plain verdict out. It reads no
file and makes no call. `read_record` is the one place that touches the feed, and it only reads.

Phase 1 only: age, and "a newer build exists". The signed `security_floor` epoch (phase 2) needs a release record
that signs a new field; until the archivist's schema carries one, the room has nothing authenticated to compare.

The verdict is a WARNING, never a lock: an air-gapped machine must still be able to proceed.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from . import updates

#: A build older than this many days warns before a mint (open question 1 of the design: 14).
MAX_AGE_DAYS = 14

CURRENT, OLD, NEWER, SOURCE, UNCHECKED = "current", "old", "newer", "source", "unchecked"
#: the verdicts that put a warning in front of the person
WARNS = (OLD, NEWER)

_WHEN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _built(build: dict) -> Optional[datetime]:
    raw = build.get("built_at") or ""
    if not _WHEN.fullmatch(raw):
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)


def _day(t: datetime) -> str:
    return f"{t.day} {t:%B %Y}"


def _days(n: int) -> str:
    return "today" if n < 1 else ("1 day ago" if n == 1 else f"{n} days ago")


def freshness(build: dict, record: Optional[dict], now: datetime, *, max_age_days: int = MAX_AGE_DAYS,
              unchecked_why: str = "") -> dict:
    """The verdict: `{status, warn, build, summary, message}`. `summary` is the one quiet line for the page;
    `message` is the warning in plain words ("" when there is none)."""
    line = build.get("line")
    version = build.get("version", "")
    if line == "source" or not build.get("built_at"):
        commit = (build.get("commit") or "")[:7]
        label = f"run from source{f', commit {commit}' if commit else ''}"
        return dict(status=SOURCE, warn=False, build=dict(build), summary=f"This room is {label}.", message="")
    built = _built(build)
    age = max(0, (now - built).days) if built else None
    when = f"built {_days(age)} ({_day(built)})" if built else "of an unknown date"
    summary = f"This room is build {version}, {when}."

    out = dict(build=dict(build), age_days=age)
    # the record says what exists; one that cannot be read, or has expired, says nothing about newer builds
    too_old = age is not None and age > max_age_days
    # a record that cannot be read, or has expired, says nothing about newer builds, but the build's OWN age is known
    why = ""
    if record is None:
        why = unchecked_why or "could not check for a newer build"
    else:
        try:
            expired = now > updates.expires_at(record)
        except updates.UpdateError:
            expired = True
        if expired:
            why = "the release feed is out of date, so it cannot say whether a newer build exists"
    if why:
        if too_old:
            msg = (f"This room was built {age} days ago, and {why}. It may be missing recent changes: update it, "
                   "or ask whoever shared it whether to wait for a newer build.")
            return dict(out, status=OLD, warn=True, summary=summary + f" ({why}.)", message=msg)
        return dict(out, status=UNCHECKED, warn=False, summary=summary + f" ({why}.)", message="")
    if updates.newer(record.get("version", ""), version):
        try:
            when = _day(updates.released_at(record))
        except Exception:        # a signed record with a malformed released_at must not break the join page
            when = "date unknown"
        msg = (f"A newer Reading Room exists ({record['version']}, {when}). "
               "Update before you join, so the identity you mint is made by the current code.")
        return dict(out, status=NEWER, warn=True, summary=summary, message=msg)
    if age is not None and age > max_age_days:
        msg = (f"This room was built {age} days ago, and the public feed has nothing newer. It may be missing "
               "recent changes: ask whoever shared it whether to wait for a newer build.")
        return dict(out, status=OLD, warn=True, summary=summary, message=msg)
    return dict(out, status=CURRENT, warn=False, summary=summary, message="")


def read_record(line: str, *, timeout: float = 5.0) -> tuple:
    """(record, why): the newest verified, unexpired-or-not record of `line`, or (None, the reason). Read only."""
    try:
        feed = updates.FEEDS.get(line) or ""
        keys = updates.PUBLIC_KEYS
        if not feed or not keys.get(line):
            return None, "no release feed is set for this build"
        raw = updates.fetch(feed, limit=updates.MAX_FEED_BYTES, feed=feed, timeout=timeout)
        return updates.verify_record(raw, keys=keys, line=line), ""
    except updates.UpdateError as e:
        return None, f"the release feed was not usable ({e})"
    except Exception as e:  # noqa: BLE001 - offline, DNS, TLS, a timeout: all just "could not reach"
        return None, f"could not reach {updates.FEED_BASE.split('/')[2]} ({type(e).__name__})"


def check(build: Optional[dict] = None, *, now: Optional[datetime] = None, reader=None,
          max_age_days: int = MAX_AGE_DAYS) -> dict:
    """The verdict for this running room: reads the feed once (a source checkout is not checked at all)."""
    if build is None:
        from . import BUILD
        build = BUILD
    now = now or datetime.now(timezone.utc)
    if build.get("line") == "source" or not build.get("built_at"):
        return freshness(build, None, now)
    record, why = (reader or read_record)(build["line"])
    return freshness(build, record, now, max_age_days=max_age_days, unchecked_why=why)


def line_for_setup(v: dict) -> str:
    """The one line `readingroom build-check` prints (and setup shows): `build  <what>  <verdict>`."""
    b = v["build"]
    if v["status"] == SOURCE:
        commit = (b.get("commit") or "")[:7]
        return f"build      run from source{f' ({commit})' if commit else ''}   no feed check needed; you have the code you cloned"
    built = (b.get("built_at") or "")[:10] or "unknown date"
    head = f"build      {b.get('version')} ({built}, {b.get('line')})"
    tail = {CURRENT: "current", UNCHECKED: "could not check against the release feed",
            NEWER: "OLD: a newer build exists. Update before you mint an identity.",
            OLD: "OLD: built a while ago and the feed has nothing newer. Ask before you mint an identity."}[v["status"]]
    return f"{head}   {tail}"
