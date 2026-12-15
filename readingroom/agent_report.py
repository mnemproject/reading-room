"""AG4 (machine-agents design §2.4): the processor's `last_run` summary and the agent's daily `report`. NUMBERS AND LINKS ONLY.

Two small things, both pure (no network, no key, no file of its own; the caller keeps the one-line state):

  last_run_summary(...)  →  {"at", "counts"}  the heartbeat the processor record carries (the archivist's `inbox_processor`
                            `last_run`: exactly {at, counts}, counters named in lowercase letters and `_`, non-negative ints).
                            `failed_streak` is a counter, so the console's "failed twice" badge reads it from here.
  daily_report(...)      →  the closed `report` shape {kind, agent, day, counts, links}: the PRs and issues the agent touched that
                            day (codebook, kind, number, state, link) and counters. No title, body, comment, path or text.

Usage windows (MC4, `usage.windows`) arrive as extra counters (`usage_counts`): this module only checks they are counters.
Filing: `due_for_report` + `file_daily` say when to file (once a day, after the filer succeeded) and hand the report to an
injected filer; the intake that accepts the `report` kind from an agent address is AG7, not here.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

from . import agent_hygiene as hyg
from . import agent_work as work

KIND = "report"
MAX_COUNTS = 16                      # the same cap the archivist's `last_run.counts` holds
MAX_LINKS = 200
FAILED_TWICE = 2
_COUNT_NAME = re.compile(r"[a-z][a-z_]{0,31}\Z")
_AGENT = re.compile(r"[A-Za-z0-9]{1,64}\Z")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_STATES = ("assigned", "changes-requested", "pointed")
_LINK_KEYS = {"codebook", "kind", "number", "state", "link"}
_REPORT_KEYS = {"kind", "agent", "day", "counts", "links"}
_ISO = "%Y-%m-%dT%H:%M:%SZ"


class ReportError(ValueError):
    """Something that is not a number or a link was about to go into a heartbeat or a report. Names the field, never a value."""


def _utc(at: Optional[datetime]) -> datetime:
    at = at or datetime.now(timezone.utc)
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def check_counts(counts) -> dict:
    """Counters only: ≤16, short lowercase names, non-negative whole numbers (a bool, float, string or nested value is refused)."""
    if not isinstance(counts, dict) or len(counts) > MAX_COUNTS:
        raise ReportError(f"counts holds at most {MAX_COUNTS} counters")
    for k, v in counts.items():
        if not isinstance(k, str) or not _COUNT_NAME.match(k):
            raise ReportError("a counter is named in lowercase letters and _")
        if type(v) is not int or v < 0:
            raise ReportError(f"counter {k} is not a count")
    return {k: counts[k] for k in sorted(counts)}


def next_streak(previous: int, *, failed: bool) -> int:
    """Consecutive failed runs: a failure adds one, a good run resets it."""
    prev = previous if type(previous) is int and previous > 0 else 0
    return prev + 1 if failed else 0


def failed_twice(last_run: Optional[dict]) -> bool:
    """What the console badge reads: two failed runs in a row (design §2.4)."""
    counts = last_run.get("counts") if isinstance(last_run, dict) else None
    v = counts.get("failed_streak") if isinstance(counts, dict) else None
    return type(v) is int and v >= FAILED_TWICE


def last_run_summary(*, at: Optional[datetime] = None, touched: Iterable = (), failed: bool = False, previous_streak: int = 0,
                     usage_counts: Optional[dict] = None) -> dict:
    """The heartbeat: {at, counts}. Counts of work seen and outcomes, the failed streak, and (MC4) usage counters. Nothing else."""
    items = list(touched)
    counts = {"work_seen": len(items),
              "prs_touched": sum(1 for w in items if w.kind == "pr"),
              "issues_touched": sum(1 for w in items if w.kind == "issue"),
              "failed": 1 if failed else 0,
              "failed_streak": next_streak(previous_streak, failed=failed)}
    for k, v in (usage_counts or {}).items():
        if k in counts:
            raise ReportError(f"usage counter {k} collides with a run counter")
        counts[k] = v
    return {"at": _utc(at).strftime(_ISO), "counts": check_counts(counts)}


def daily_report(*, agent: str, day: str, touched: Iterable, runs: int = 0, failed_runs: int = 0,
                 usage_counts: Optional[dict] = None) -> dict:
    """The one `report` an agent files per day: the PRs and issues it touched (deduplicated), counters, links. No content."""
    if not isinstance(agent, str) or not _AGENT.match(agent):
        raise ReportError("agent is an address")
    if _day(day) is None:
        raise ReportError("day is a real day, YYYY-MM-DD")
    links = work.report_lines({(w.codebook, w.kind, w.number): w for w in touched}.values())[:MAX_LINKS]
    counts = {"runs": runs, "failed_runs": failed_runs,
              "prs_touched": sum(1 for x in links if x["kind"] == "pr"),
              "issues_touched": sum(1 for x in links if x["kind"] == "issue")}
    for k, v in (usage_counts or {}).items():
        if k in counts:
            raise ReportError(f"usage counter {k} collides with a report counter")
        counts[k] = v
    return check_report({"kind": KIND, "agent": agent, "day": day, "counts": check_counts(counts), "links": links})


def check_report(rep) -> dict:
    """The closed shape. Anything extra, or a link carrying more than its five fields, is refused (the gate before filing)."""
    if not isinstance(rep, dict) or set(rep) != _REPORT_KEYS or rep["kind"] != KIND:
        raise ReportError("a report is exactly {kind, agent, day, counts, links}")
    if not isinstance(rep["agent"], str) or not _AGENT.match(rep["agent"]) or _day(rep["day"]) is None:
        raise ReportError("a report names an agent address and a day")
    check_counts(rep["counts"])
    if not isinstance(rep["links"], list) or len(rep["links"]) > MAX_LINKS:
        raise ReportError(f"a report holds at most {MAX_LINKS} links")
    for x in rep["links"]:
        if not isinstance(x, dict) or set(x) != _LINK_KEYS:
            raise ReportError("a link is exactly {codebook, kind, number, state, link}")
        # as strict as the producer (`agent_work.see_work`): a codebook is an environment name, a state is one of three words,
        # a number is a small positive int and the link is rebuilt from them, so no field can carry free text
        if x["kind"] not in ("issue", "pr") or not isinstance(x["codebook"], str) or not hyg._NAME_RE.match(x["codebook"]) \
                or x["state"] not in _STATES or work._num(x["number"]) is None:
            raise ReportError("a link names a codebook, a kind, a number and one of the known states")
        if x["link"] != f"{x['codebook']}#{x['kind']}-{x['number']}":
            raise ReportError("a link is its codebook, kind and number")
    return rep


def _day(v) -> Optional[date]:
    """A real calendar day written YYYY-MM-DD (ASCII digits), else None."""
    if not isinstance(v, str) or not _DAY.match(v):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        return None


def _remembered(v, today: date) -> Optional[date]:
    """The remembered day, or None when it cannot be trusted: not a string, not a real day, or more than a day ahead of today
    (a clock jump saved a future day: that must not silence the agent for years). One day of slack covers a time-zone edge."""
    d = _day(v)
    return d if d is not None and d <= today + timedelta(days=1) else None


def due_for_report(last_filed_day, now: Optional[datetime] = None) -> Optional[str]:
    """Today's UTC day when no report has been filed for it yet, else None. A clock that went backwards (by up to a day) files
    nothing twice; a remembered day that is garbled or far in the future is treated as absent."""
    today = _utc(now).date()
    last = _remembered(last_filed_day, today)
    return today.isoformat() if last is None or today > last else None


def file_daily(report: dict, filer: Callable[[dict], object], last_filed_day) -> Optional[str]:
    """Hand the checked report to the filer and return the day to remember. THE FILER MUST RAISE ON FAILURE: its return value is
    not read (a falsy return is not a failure here), so a filer that reports failure by returning must be wrapped. The day is
    remembered only when the filer returned; a failure raises and the next run tries again. A day already filed is not filed twice.

    Not built here: a lock or a store. Two processes reading the same remembered day both file, so the intake (AG7) must drop a
    second report for the same (agent, day), and the remembered-day store (private file, atomic write, symlink handling) is AG7's
    to build and test. A remembered day that cannot be trusted is treated as absent (see `due_for_report`)."""
    check_report(report)
    today = _day(report["day"])
    last = _remembered(last_filed_day, today)
    if last is not None and today <= last:
        return last.isoformat()
    filer(report)
    return report["day"]


#: NOT to be put into any prompt before AG7: the `report` kind and the intake that accepts it from an agent address do not exist yet.
PROMPT_STEP = """Once a day (the UTC day), after your run: file ONE short `report` (kind report) to my custodian's Inbox: the PRs and issues you
touched today (codebook, kind, number, state, link) and counters (runs, failed runs, token windows). Numbers and links only: never a
title, a body, a comment, a path, an error text, any output or a secret. It is a report, not a question: nothing is asked of me.
File the failure message only on the run where your streak of failed runs reaches exactly 2 (one message per condition, not one per
run), and say only that two runs in a row failed."""
