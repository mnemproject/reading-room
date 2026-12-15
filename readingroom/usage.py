"""Token usage for a conversation record: MEASURED from the agent's own session transcript, never estimated.

A `conversation` record (yettagam YIP-0033, 1.1.0) carries what its window used, as a whole (`usage`) and per
exchange (`exchanges[].usage`), split by agent and model, with the cost at save time (plan D2). This module is the
one place that reads the transcripts and the one place that adds usage up, so the record's own totals, a split's
recomputed totals and a report's totals all come from `aggregate()`.

The source is Claude Code's transcript of the session: `<projects>/<repo-slug>/<session_id>.jsonl`, and one file
per subagent under `<session_id>/subagents/` (with `agent-<id>.meta.json` naming its kind). Every assistant line
carries `message.id`, `message.model` and `message.usage`. One reply is written as several lines (one per content
block) that repeat the same id and the same usage, so summing lines counts a reply several times: each
`message.id` is counted ONCE.

The transcript is read on this machine only. Nothing of it but the sums goes into a record: no path, no text.

    measure(record)          → {"usage": window usage, "exchanges": [usage per exchange], "agents": {...}}
    fill(record)             → a copy of the record with usage filled in and each subagent listed as a participant
    recompute(record)        → the window usage again, from the exchanges the record holds (a split's records)
    problems(record)         → what is inconsistent about a record's usage (the gate in conversation.check)
    report(records, by=…)    → the stored usage of many records summed by actant, agent, model, month or day
    windows(now)             → rolling 5-hour and 7-day sums over every transcript on this machine (MC4)
"""
from __future__ import annotations

import copy
import glob
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

PRICES = Path(__file__).resolve().parent / "usage_prices.json"
SOURCE = "claude-code-transcript"
UNAVAILABLE = "unavailable"
MAIN = "main"
TOKENS = ("input", "cache_write", "cache_read", "output", "thinking", "web_searches", "web_fetches", "replies")
COST = "cost_usd_micros"
COUNTS = TOKENS + (COST,)
_SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


class UsageError(ValueError):
    """Usage that cannot be measured or does not add up. The message names it."""


# ------------------------------------------------------------------ where the transcripts are
def projects_root() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return Path(base) / "projects"


def transcripts(session_id: str, root: Optional[Path] = None) -> list:
    """[(path, agent)] for a session: its subagents' transcripts first, then its own. A subagent's kind comes from
    its `.meta.json` (`agentType`), else `subagent`. Found by session id under any project folder, so it does not
    depend on how the repo path is spelt as a folder name."""
    if not isinstance(session_id, str) or not _SESSION_RE.fullmatch(session_id):
        raise UsageError(f"session id {session_id!r} is not one (letters, digits, - and _ only)")
    root = Path(root) if root else projects_root()
    out = []
    for proj in sorted(glob.glob(str(root / "*"))):
        main = Path(proj) / f"{session_id}.jsonl"
        sub = Path(proj) / session_id / "subagents"
        for f in sorted(sub.rglob("agent-*.jsonl")) if sub.is_dir() else []:
            out.append((f, _agent_kind(f)))
        if main.is_file():
            out.append((main, MAIN))
    return out


def _agent_kind(f: Path) -> str:
    meta = f.with_name(f.name[:-len(".jsonl")] + ".meta.json")
    try:
        kind = json.loads(meta.read_text(encoding="utf-8")).get("agentType")
    except (OSError, ValueError, AttributeError):
        kind = None
    return kind if isinstance(kind, str) and _AGENT_RE.fullmatch(kind) else "subagent"


# ------------------------------------------------------------------ the replies
def _ts(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


#: One reply's count above this is not a token count (a corrupt or hostile line): it is read as 0, never clamped, so a
#: planted number cannot move a budget. Below it, a sum stays far inside what JSON readers hold exactly.
MAX_COUNT = 10 ** 9


def _int(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 < v < MAX_COUNT else 0


def _lines(fh):
    """The lines, streamed; a read that fails part way is a UsageError like a failed open."""
    try:
        yield from fh
    except OSError as e:
        raise UsageError(f"cannot read a transcript ({type(e).__name__})") from None


def replies(files: Iterable) -> dict:
    """{message.id: {"at", "agent", "model", "speed", "usage"}}, each reply once. The first file to hold an id
    names its agent (subagents are listed first, so a subagent's reply that a parent transcript also carries stays
    the subagent's). Lines with no id, no usage or no real model (`<synthetic>`) are not replies."""
    out: dict = {}
    for path, agent in files:
        try:
            fh = open(path, encoding="utf-8", errors="replace")    # a half-written multibyte tail is not a crash
        except OSError as e:
            raise UsageError(f"cannot read a transcript ({type(e).__name__})") from None
        with fh:
            for line in _lines(fh):
                try:
                    d = json.loads(line)
                except (ValueError, RecursionError):
                    continue                    # a line cut short while the session writes, or nested past what json reads
                if not isinstance(d, dict) or d.get("type") != "assistant":
                    continue
                m = d.get("message")
                if not isinstance(m, dict):
                    continue
                mid, model, u = m.get("id"), m.get("model"), m.get("usage")
                if not isinstance(mid, str) or not isinstance(u, dict) or not isinstance(model, str) \
                        or not model or model.startswith("<"):
                    continue
                at = _ts(d.get("timestamp"))
                if mid in out or at is None:
                    continue
                out[mid] = {"at": at, "agent": agent if agent != MAIN or not d.get("isSidechain") else "subagent",
                            "model": model, "speed": u.get("speed") or "standard", "usage": u}
    return out


def counts(u: dict) -> dict:
    """One reply's usage in the record's fields."""
    stu = u.get("server_tool_use") if isinstance(u.get("server_tool_use"), dict) else {}
    otd = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
    return {"input": _int(u.get("input_tokens")), "cache_write": _int(u.get("cache_creation_input_tokens")),
            "cache_read": _int(u.get("cache_read_input_tokens")), "output": _int(u.get("output_tokens")),
            "thinking": min(_int(otd.get("thinking_tokens")), _int(u.get("output_tokens"))),
            "web_searches": _int(stu.get("web_search_requests")), "web_fetches": _int(stu.get("web_fetch_requests")),
            "replies": 1}


# ------------------------------------------------------------------ prices
def load_prices(path: Optional[Path] = None) -> dict:
    with open(path or PRICES, encoding="utf-8") as f:
        table = json.load(f)
    if not isinstance(table.get("models"), dict) or not table.get("name") or not table.get("date"):
        raise UsageError("the price table needs a name, a date and models")
    return table


def table_name(table: dict) -> str:
    return f"{table['name']} {table['date']}"


def price(u: dict, model: str, speed: str, table: dict) -> Optional[float]:
    """What one reply cost, in micro-dollars (a float; rows round once). None when the table has no rate for this
    model at this speed: unpriced, never guessed."""
    rates = table["models"].get(model)
    if not isinstance(rates, dict):
        return None
    if speed == "fast":
        if not isinstance(rates.get("fast"), dict):
            return None
        rates = {**rates, **rates["fast"]}
    c = counts(u)
    above = rates.get("above")
    if isinstance(above, dict) and c["input"] + c["cache_write"] + c["cache_read"] > int(above.get("tokens") or 0):
        rates = {**rates, **{k: v for k, v in above.items() if k != "tokens"}}
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    w1h = min(_int(cc.get("ephemeral_1h_input_tokens")), c["cache_write"])
    w5m = c["cache_write"] - w1h                     # no split given: the default 5-minute write
    return (c["input"] * rates["input"] + w5m * rates["cache_write_5m"] + w1h * rates["cache_write_1h"]
            + c["cache_read"] * rates["cache_read"] + c["output"] * rates["output"]
            + c["web_searches"] * float(rates.get("web_search") or 0) * 1000)


# ------------------------------------------------------------------ adding up
def aggregate(rows: Iterable[dict]) -> list:
    """Rows summed per (agent, model), in first-seen order. A cost is present on a result row when any of its
    rows had one; a row without one adds nothing to it."""
    out: dict = {}
    for r in rows:
        k = (r.get("agent"), r.get("model"))
        cur = out.setdefault(k, {"agent": k[0], "model": k[1], **{f: 0 for f in TOKENS}})
        for f in TOKENS:
            cur[f] += r.get(f) or 0
        if r.get(COST) is not None:
            cur[COST] = cur.get(COST, 0) + r[COST]
    return list(out.values())


def totals(rows: Iterable[dict]) -> dict:
    rows = list(rows)
    t = {f: sum(r.get(f) or 0 for r in rows) for f in TOKENS}
    if any(r.get(COST) is not None for r in rows):
        t[COST] = sum(r.get(COST) or 0 for r in rows)
    return t


def _block(rows: list) -> dict:
    rows = aggregate(rows)
    return {"totals": totals(rows), "by": rows}


def measured(record: dict) -> bool:
    u = record.get("usage")
    return isinstance(u, dict) and u.get("source") != UNAVAILABLE and "totals" in u


# ------------------------------------------------------------------ measuring one record
def _spans(record: dict, now: datetime) -> tuple:
    """(opened, [(n, start)], end): replies from `opened` to `end` belong to the exchange whose span holds them;
    those before the first exchange's `at` belong to the first."""
    ex = record.get("exchanges") or []
    w = record.get("window") or {}
    opened = _ts(w.get("opened_at"))
    starts = [(x.get("n"), _ts(x.get("at"))) for x in ex]
    if opened is None or not starts or any(t is None for _, t in starts):
        raise UsageError("usage is measured from window.opened_at and each exchange's at, and one is missing")
    end = _ts(w.get("closed_at")) or now
    return min([opened] + [t for _, t in starts]), starts, end


def measure(record: dict, *, root: Optional[Path] = None, prices: Optional[dict] = None,
            now: Optional[datetime] = None) -> dict:
    """{"usage": window usage, "exchanges": {n: exchange usage}, "agents": {agent: [models]}} for the record's
    window, read from its session's transcripts. No session id or no transcript: `source: unavailable`, no
    numbers (and no exchange usage)."""
    now = now or datetime.now(timezone.utc)
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    sid = (record.get("environment") or {}).get("session_id")
    files = transcripts(sid, root) if sid else []
    if not files:
        return {"usage": {"source": UNAVAILABLE, "measured_at": at}, "exchanges": {}, "agents": {}}
    table = prices or load_prices()
    opened, starts, end = _spans(record, now)
    buckets: dict = {n: {} for n, _ in starts}
    for r in replies(files).values():
        if r["at"] < opened or r["at"] > end:
            continue
        n = starts[0][0]
        for n_, t in sorted(starts, key=lambda s: s[1]):     # by time: the latest start at or before the reply
            if r["at"] >= t:
                n = n_
        k = (r["agent"], r["model"])
        row = buckets[n].setdefault(k, {"agent": k[0], "model": k[1], **{f: 0 for f in TOKENS}, "_cost": 0.0,
                                        "_unpriced": False})
        for f, v in counts(r["usage"]).items():
            row[f] += v
        p = price(r["usage"], r["model"], r["speed"], table)
        if p is None:
            row["_unpriced"] = True
        else:
            row["_cost"] += p
    per, agents, unpriced = {}, {}, []
    for n, rows in buckets.items():
        out = []
        for row in rows.values():
            cost, bad = row.pop("_cost"), row.pop("_unpriced")
            if bad:
                if row["model"] not in unpriced:
                    unpriced.append(row["model"])
            else:
                row[COST] = int(round(cost))
            out.append(row)
            agents.setdefault(row["agent"], [])
            if row["model"] not in agents[row["agent"]]:
                agents[row["agent"]].append(row["model"])
        per[n] = _block(out)
    whole = _block([r for b in per.values() for r in b["by"]])
    return {"usage": {"source": SOURCE, "measured_at": at, "prices": table_name(table), "unpriced": unpriced,
                      **whole},
            "exchanges": per, "agents": agents}


def fill(record: dict, *, root: Optional[Path] = None, prices: Optional[dict] = None,
         now: Optional[datetime] = None, product: str = "Claude Code") -> dict:
    """A copy of the record with its usage measured and filled in, replacing any it had, and each agent that spent
    tokens in the window listed as a participant (`agent_kind`)."""
    m = measure(record, root=root, prices=prices, now=now)
    rec = copy.deepcopy(record)
    rec["usage"] = m["usage"]
    for x in rec.get("exchanges") or []:
        x.pop("usage", None)
        if x.get("n") in m["exchanges"]:
            x["usage"] = m["exchanges"][x["n"]]
    parts = rec.setdefault("participants", [])
    agents = [p for p in parts if isinstance(p, dict) and p.get("role") == "agent"]
    if m["agents"].get(MAIN) and agents and not any(p.get("agent_kind") == "main" for p in agents):
        agents[0]["agent_kind"] = "main"
    named = {p.get("name") for p in agents}
    for agent, models in m["agents"].items():
        if agent == MAIN or agent in named:
            continue
        parts.append({"role": "agent", "name": agent, "product": product, "model": models[0],
                      "agent_kind": "subagent"})
    return rec


# ------------------------------------------------------------------ a split's records
def recompute(record: dict) -> dict:
    """The window usage of a record from the exchanges it holds (a chain's record after `split`): never copied
    from the whole conversation, which would put another chain's spend in this chain's book."""
    u = record.get("usage")
    if not measured(record):
        return u
    rows = [r for x in record.get("exchanges") or [] for r in ((x.get("usage") or {}).get("by") or [])]
    whole = _block(rows)
    unpriced = [m for m in (u.get("unpriced") or []) if any(r["model"] == m for r in whole["by"])]
    return {**{k: v for k, v in u.items() if k not in ("totals", "by", "unpriced")}, "unpriced": unpriced, **whole}


def drop_idle_subagents(record: dict) -> None:
    """After a split: a subagent participant that spent nothing in this record's exchanges did not work here."""
    if not measured(record):
        return
    spent = {r.get("agent") for r in record["usage"].get("by") or []}
    record["participants"] = [p for p in record.get("participants") or []
                              if not (isinstance(p, dict) and p.get("agent_kind") == "subagent"
                                      and p.get("name") not in spent)]


# ------------------------------------------------------------------ the gate
def _same(a: dict, b: dict) -> bool:
    return all((a.get(f) or 0) == (b.get(f) or 0) for f in COUNTS) and (COST in a) == (COST in b)


def problems(record: dict) -> list:
    """What does not add up. A measured record: every exchange has usage; each block's totals are the sum of its
    rows; the window's rows are its exchanges' rows summed; thinking sits inside output. An unavailable one carries
    no numbers anywhere. (Negative and fractional counts are the schema's to refuse.)"""
    u = record.get("usage")
    ex = record.get("exchanges") or []
    errs = []
    if u is None:
        if any("usage" in x for x in ex):
            errs.append("exchanges carry usage but the record has no window usage")
        return errs
    if not isinstance(u, dict):
        return ["usage is an object"]
    if u.get("source") == UNAVAILABLE or "totals" not in u:
        if "totals" in u or u.get("by"):
            errs.append("usage says it is unavailable but carries numbers")
        if any("usage" in x for x in ex):
            errs.append("exchanges carry usage but the window's usage is unavailable")
        return errs

    def block(b: dict, where: str) -> None:
        rows = b.get("by") or []
        if not _same(b.get("totals") or {}, totals(rows)):
            errs.append(f"{where}.totals are not the sum of {where}.by")
        keys = [(r.get("agent"), r.get("model")) for r in rows]
        if len(keys) != len(set(keys)):
            errs.append(f"{where}.by lists one agent and model twice")
        for i, r in enumerate(rows):
            if (r.get("thinking") or 0) > (r.get("output") or 0):
                errs.append(f"{where}.by[{i}]: thinking is part of output, so it cannot be more")

    block(u, "usage")
    for i, x in enumerate(ex):
        xu = x.get("usage")
        if not isinstance(xu, dict):
            errs.append(f"exchanges[{i}] has no usage, but the window's usage is measured")
            continue
        block(xu, f"exchanges[{i}].usage")
    if not errs:
        whole = _block([r for x in ex for r in (x["usage"].get("by") or [])])
        if not _same(u["totals"], whole["totals"]):
            errs.append("usage.totals are not the sum of the exchanges' usage")
        mine = {(r["agent"], r["model"]): r for r in u.get("by") or []}
        theirs = {(r["agent"], r["model"]): r for r in whole["by"]}
        if set(mine) != set(theirs) or any(not _same(mine[k], theirs[k]) for k in mine):
            errs.append("usage.by is not the exchanges' usage summed by agent and model")
    return errs


def summary(u: Optional[dict]) -> str:
    """One line for a person: tokens in and out, and the cost when there is one."""
    if not isinstance(u, dict) or "totals" not in u:
        return "usage: unavailable (no transcript for this session on this machine)"
    t = u["totals"]
    inp = t.get("input", 0) + t.get("cache_write", 0) + t.get("cache_read", 0)
    cost = f" · ${t[COST] / 1e6:,.2f} at {u.get('prices')}" if COST in t else ""
    miss = f" · unpriced: {', '.join(u['unpriced'])}" if u.get("unpriced") else ""
    return (f"usage: {t.get('replies', 0)} replies · {inp:,} in ({t.get('cache_read', 0):,} from cache) · "
            f"{t.get('output', 0):,} out{cost}{miss}")


# ------------------------------------------------------------------ reports
BY = ("actant", "agent", "model", "month", "day")


def _day(value: Optional[str], *, end: bool = False) -> Optional[datetime]:
    """A report bound: a full RFC 3339 instant, or a date (`2026-12-01`, UTC) that counts WHOLE: as `since` it
    starts at that day's first second, as `until` (`end`) it runs through that day's last."""
    if not value:
        return None
    if "T" in value.upper():
        t = _ts(value)
    else:
        t = _ts(f"{value}T00:00:00Z")
        if t is not None and end:
            from datetime import timedelta
            t += timedelta(days=1)
    if t is None:
        raise UsageError(f"{value!r} is not a date (YYYY-MM-DD) or an RFC 3339 instant")
    return t


def report(records: Iterable[dict], *, by: str = "actant", since: Optional[str] = None,
           until: Optional[str] = None, once: bool = False) -> dict:
    """Sum what the records STORED (tokens and the cost fixed at save; never repriced), grouped `by`:

        actant   the person's identity, then each agent and model that worked for it
        agent    each agent (main, and each subagent kind), models merged
        model    each model
        month    the month each window opened in (UTC), and day likewise

    A record without measured usage (a 1.0.0 record, or `source: unavailable`) is counted, not added.
    `once` (the local all-chains view): an exchange marked `shared` is in two chains' records with its full usage,
    so it is added the first time it is seen, by its time and the person's words."""
    if by not in BY:
        raise UsageError(f"by is one of {', '.join(BY)}, not {by!r}")
    s, u = _day(since), _day(until, end=True)
    groups: dict = {}
    seen: set = set()
    n_records = unmeasured = 0
    tables, unpriced, shared = set(), set(), 0
    for rec in records:
        t = _ts((rec.get("window") or {}).get("opened_at"))
        if t is None or (s and t < s) or (u and t >= u):
            continue
        n_records += 1
        if not measured(rec):
            unmeasured += 1
            continue
        uu = rec["usage"]
        if uu.get("prices"):
            tables.add(uu["prices"])
        unpriced.update(uu.get("unpriced") or [])
        rows = []
        for x in rec.get("exchanges") or []:
            xu = x.get("usage") or {}
            if xu.get("shared"):
                if once:
                    k = (x.get("at"), str((x.get("person") or {}).get("text") or ""))
                    if k in seen:
                        continue
                    seen.add(k)
                shared += 1
            rows.extend(xu.get("by") or [])
        identity = (rec.get("environment") or {}).get("identity") or "unknown"
        for r in rows:
            if by == "actant":
                key = (identity, r.get("agent"), r.get("model"))
            elif by == "agent":
                key = (r.get("agent"),)
            elif by == "model":
                key = (r.get("model"),)
            else:
                key = (t.strftime("%Y-%m") if by == "month" else t.strftime("%Y-%m-%d"),)
            g = groups.setdefault(key, [])
            g.append(r)
    names = {"actant": ("identity", "agent", "model"), "agent": ("agent",), "model": ("model",),
             "month": ("month",), "day": ("day",)}[by]
    out_rows = [{**dict(zip(names, k)), **totals(v)} for k, v in groups.items()]
    order = (lambda r: r[names[0]]) if by in ("month", "day") else \
        (lambda r: (-(r.get(COST) or 0), -(r["input"] + r["cache_write"] + r["cache_read"] + r["output"])))
    out_rows.sort(key=order)
    return {"by": by, "since": since, "until": until, "records": n_records, "unmeasured": unmeasured,
            "shared_exchanges": shared, "prices": sorted(tables), "unpriced": sorted(unpriced),
            "totals": totals([r for v in groups.values() for r in v]), "rows": out_rows}


# ------------------------------------------------------------------ rolling windows (machine-agents design §7.4, MC4)
WINDOWS = {"five_hour": timedelta(hours=5), "seven_day": timedelta(days=7)}
WINDOW_FIELDS = ("input", "cache_write", "cache_read", "output")


def _window_files(root: Path, now: datetime) -> list:
    """Every transcript (a session's own and its subagents') last written inside the longest window: an older file
    cannot hold a reply inside it. A file whose date cannot be read is left out, not guessed."""
    horizon = (now - max(WINDOWS.values())).timestamp()
    out = []
    # a walk that follows no link, and only regular files: a symlink would read outside the folder and a FIFO named
    # *.jsonl would block open() for ever
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.endswith(".jsonl"):
                continue
            f = os.path.join(dirpath, name)
            try:
                st = os.lstat(f)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_mtime >= horizon:
                out.append((f, MAIN))
    return out


def windows(now: Optional[datetime] = None, *, root: Optional[Path] = None) -> dict:
    """Rolling 5-hour and 7-day token sums for THIS machine: MEASURED from the agent software's own transcripts, each
    reply once. Counts only: no path, text, model, session or project name leaves this function.

        {"source": "claude-code-transcript", "at": <iso>, "five_hour": {input, cache_write, cache_read, output, replies},
         "seven_day": {...}}                       or      {"source": "unavailable"}   (no numbers: never a guess)

    A reply counts in a window when `now - length < at <= now`: the old edge is open, the new edge closed. A reply
    stamped after `now` (the transcript's clock ran ahead) is in no window. A garbled or half-written line is skipped; a
    transcript that cannot be opened is skipped; when no transcript can be read, or none holds a single reply, the
    answer is `unavailable`."""
    now = (now or datetime.now(timezone.utc))
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    root = Path(root) if root else projects_root()
    seen: dict = {}
    readable = 0
    for f in _window_files(root, now):
        try:
            found = replies([f])
        except UsageError:
            continue
        readable += 1
        for k, v in found.items():
            seen.setdefault(k, v)       # the first file to hold an id keeps it (as `replies` says)
    if not readable or not seen:
        return {"source": UNAVAILABLE}
    out: dict = {"source": SOURCE, "at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    for name, length in WINDOWS.items():
        total = {k: 0 for k in WINDOW_FIELDS + ("replies",)}
        for r in seen.values():
            if now - length < r["at"] <= now:
                c = counts(r["usage"])
                for k in WINDOW_FIELDS + ("replies",):
                    total[k] += c[k]
        out[name] = total
    return out


def window_counts(w: dict) -> dict:
    """The sums as `last_run` / `report` counters (lowercase letters and _; `agent_report` checks them): e.g.
    five_hour_input, seven_day_output. When the numbers are unavailable the only counter is usage_unavailable: 1."""
    if not isinstance(w, dict) or w.get("source") != SOURCE:
        return {"usage_unavailable": 1}
    try:
        c = {f"{name}_{k}": w[name][k] for name in WINDOWS for k in WINDOW_FIELDS}
    except (KeyError, TypeError):
        return {"usage_unavailable": 1}
    return c if all(type(v) is int and v >= 0 for v in c.values()) else {"usage_unavailable": 1}
