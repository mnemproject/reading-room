"""The custodian's own concierge memory — the story so far and the conversations about it.

The concierge serves the actants who mail it; it also serves the CUSTODIAN, who asks "what is happening, and
what do you want me to work on today?" Every morning the concierge writes the next chapter of the story — what
happened from yesterday to today, as a story, not statistics — after reading the story so far, and mails it to
the custodian alone. When the custodian talks to it (in a Claude chat, or by replying to the mail), the
conversation is summarized and kept, so the next conversation starts where the last one ended.

Kept in the directory databook (the concierge's own book), beside the actants' memory:

    /.memory/custodian/index.yobj                                      concierge_index — one line per story and
                                                                       conversation, newest first, BOUNDED: the
                                                                       context of last resort
    /.memory/custodian/stories/<YYYY-MM>/<DD>.yobj                     concierge_story — one chapter a day
    /.memory/custodian/conversations/<YYYY-MM>/<DD>/<hhmmss>-<channel>.yobj   conversation_summary

The limits are the design, not decoration: a chapter's `summary` is at most SUMMARY_WORDS words and a
conversation's at most CONVERSATION_WORDS, so the index — every summary ever written, up to INDEX_ROWS rows —
stays a context a session can always afford. `context` hands back the last few chapters and conversations
whole and everything older as its summary line, and drops whole chapters (oldest first) before it would
exceed its budget: "if there is too much context, use only the summary".

Pure builders and read/write over the same `read(path)` / `file(yobj, path)` pair `DirectoryBook` uses, so a
test, the custodian's seat and the concierge service answer the same way.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid5

from .schema import validate_yobj_strict

STORY_YTYPE = "/ytypes/concierge_story/"
CONVERSATION_YTYPE = "/ytypes/conversation_summary/"
INDEX_YTYPE = "/ytypes/concierge_index/"

ROOT = "/.memory/custodian"
INDEX_PATH = f"{ROOT}/index.yobj"
CHANNELS = ("chat", "email")
SUMMARY_WORDS = 120
CONVERSATION_WORDS = 200
STORY_WORDS = 2500
LINE_WORDS = 60
INDEX_ROWS = 400
CHARS_PER_WORD = 12                # a character cap beside every word cap: one 2 MB "word" is not one word
_LIST_ITEMS = 30

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z")       # fullmatch only
_UUID_NS = UUID("4a1d6e83-2f5c-4b9e-8d07-6c3e1a9f5b24")


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _strings(desc: str) -> dict:
    return {"type": "array", "items": {"type": "string"}, "description": desc}


def _doc(name: str, label: str, description: str, properties: dict, required: list) -> dict:
    return {"$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
            "$role": "type-definition", "name": name, "label": label, "description": description,
            "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
            "definition": {"predicateGroups": {}},
            "schema": {"type": "object", "properties": properties, "required": required}}


STORY_LOCAL_TYPE: dict = _doc(
    "concierge_story", "Concierge story",
    "One chapter of the custodian's story: what happened from the day before to this day, told as a story, "
    "written after reading the chapters before it. Its summary is what later chapters read when the whole "
    "story is too long. Book-local — the concierge's own memory.",
    {"date": _s("YYYY-MM-DD — the day this chapter brings the story to"),
     "story": _s("the chapter, markdown"),
     "summary": _s(f"the chapter in at most {SUMMARY_WORDS} words"),
     "questions": _strings("what the concierge wants the custodian to decide or answer"),
     "asks": _strings("what is waiting on the custodian — an approval, a merge, a click"),
     "threads": _strings("mail thread ids the chapter tells of"),
     "sources": _strings("what was read to write it (paths, PR numbers, run ids)"),
     "mailed": _s("the Gmail id of the morning mail that carried it"),
     "written_at": _s("ISO 8601"), "written_by": _s("the writing model's id")},
    ["date", "story", "summary", "written_at"])

CONVERSATION_LOCAL_TYPE: dict = _doc(
    "conversation_summary", "Conversation summary",
    "One conversation between the custodian and the concierge — in a chat or over mail — summarized: what was "
    "said, decided, asked and left to follow up. The optional context of the next conversation. Book-local.",
    {"at": _s("ISO 8601 — when the conversation ended"),
     "channel": {"type": "string", "enum": list(CHANNELS)},
     "summary": _s(f"the conversation in at most {CONVERSATION_WORDS} words"),
     "decisions": _strings("what the custodian decided"),
     "asks": _strings("what the custodian asked the concierge to do"),
     "follow_ups": _strings("what is left to do, and by whom"),
     "thread": _s("the mail thread id, for an email conversation"),
     "by": _s("the summarizing model's id")},
    ["at", "channel", "summary"])

INDEX_LOCAL_TYPE: dict = _doc(
    "concierge_index", "Concierge index",
    f"Every chapter and conversation as one line, newest first, at most {INDEX_ROWS} rows: the context a "
    "session can always afford. Derived — superseded in place on every write. Book-local.",
    {"rows": {"type": "array", "items": {"type": "object", "properties": {
        "kind": {"type": "string", "enum": ["story", "conversation"]}, "when": _s("a date or an ISO instant"),
        "path": _s("where the whole record is"), "summary": _s("its summary")},
        "required": ["kind", "when", "path", "summary"]}},
     "updated_at": _s("ISO 8601")},
    ["rows", "updated_at"])

LOCAL_TYPES: tuple = (STORY_LOCAL_TYPE, CONVERSATION_LOCAL_TYPE, INDEX_LOCAL_TYPE)


def _words(text: str) -> int:
    return len(str(text or "").split())


def _bounded(text: str, limit: int, what: str) -> str:
    if not isinstance(text, str):
        raise ValueError(f"{what} is text")
    t = text.strip()
    if not t:
        raise ValueError(f"{what} is required")
    if _words(t) > limit:
        raise ValueError(f"{what} is {_words(t)} words; at most {limit} — say it shorter")
    if len(t) > limit * CHARS_PER_WORD:
        raise ValueError(f"{what} is {len(t)} characters; at most {limit * CHARS_PER_WORD}")
    return t


def _items(values: Optional[Iterable[str]], what: str) -> list:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{what} is a list of lines")
    if any(not isinstance(v, str) for v in values):
        raise ValueError(f"every line of {what} is text")
    out = [v.strip() for v in values if v.strip()]
    if len(out) > _LIST_ITEMS:
        raise ValueError(f"{what} holds at most {_LIST_ITEMS} lines")
    for line in out:
        _bounded(line, LINE_WORDS, f"a line of {what}")
    return out


def parse_instant(s: str) -> datetime:
    """An ISO 8601 UTC instant (`YYYY-MM-DDTHH:MM:SS[.fff]Z`) as an aware datetime, or ValueError — the
    pattern AND the calendar (`2026-02-30`, `T25:00`, a trailing newline are all refused)."""
    if not isinstance(s, str) or not _ISO_RE.fullmatch(s):
        raise ValueError(f"an ISO 8601 UTC instant (YYYY-MM-DDTHH:MM:SSZ), got {s!r}")
    return datetime.fromisoformat(s[:-1]).replace(tzinfo=timezone.utc)


def instant_of(value) -> Optional[datetime]:
    """A record's timestamp as an aware datetime, tolerantly: any ISO 8601 with an offset or `Z` (milliseconds
    allowed), or a bare date (its first instant). None when it is neither — never a string comparison."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    try:
        if len(v) == 10:
            return datetime.combine(date.fromisoformat(v), datetime.min.time(), tzinfo=timezone.utc)
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _check_iso(s: str, what: str) -> str:
    try:
        parse_instant(s)
    except ValueError:
        raise ValueError(f"{what} is an ISO 8601 UTC instant, got {s!r}")
    return s


def _check_date(s: str) -> str:
    if not isinstance(s, str) or not _DATE_RE.match(s):
        raise ValueError(f"date is YYYY-MM-DD, got {s!r}")
    date.fromisoformat(s)
    return s


def story_path(day: str) -> str:
    d = _check_date(day)
    return f"{ROOT}/stories/{d[:7]}/{d[8:]}.yobj"


def conversation_path(at: str, channel: str, summary: str = "") -> str:
    """`…/<YYYY-MM>/<DD>/<hhmmss>-<channel>-<6 hex of the summary>.yobj` — two conversations in one second on
    one channel do not overwrite each other (the same conversation filed twice does)."""
    _check_iso(at, "at")
    if channel not in CHANNELS:
        raise ValueError(f"channel is one of {CHANNELS}")
    tag = hashlib.sha256(str(summary).encode("utf-8")).hexdigest()[:6]
    return f"{ROOT}/conversations/{at[:7]}/{at[8:10]}/{at[11:13]}{at[14:16]}{at[17:19]}-{channel}-{tag}.yobj"


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


def build_story(*, day: str, story: str, summary: str, written_at: str, written_by: Optional[str] = None,
                questions=None, asks=None, threads=None, sources=None, mailed: Optional[str] = None) -> dict:
    d = _check_date(day)
    if date.fromisoformat(d) > parse_instant(_check_iso(written_at, "written_at")).date() + timedelta(days=1):
        raise ValueError(f"a chapter is not written ahead of its day ({d} is after {written_at[:10]})")
    rec = {"ytype": STORY_YTYPE, "ytype_label": "Concierge story", "name": d, "label": f"the story, {d}",
           "description": f"the custodian's story brought to {d}",
           "uuid": str(uuid5(_UUID_NS, f"story|{d}")), "graph": [],
           "date": d, "story": _bounded(story, STORY_WORDS, "the story"),
           "summary": _bounded(summary, SUMMARY_WORDS, "the summary"),
           "questions": _items(questions, "questions"), "asks": _items(asks, "asks"),
           "threads": _items(threads, "threads"), "sources": _items(sources, "sources"),
           "written_at": _check_iso(written_at, "written_at")}
    if written_by:
        rec["written_by"] = str(written_by)[:200]
    if mailed and str(mailed).strip():
        rec["mailed"] = str(mailed).strip()[:200]
    validate_yobj_strict(rec, load=resolver())
    return rec


def build_conversation(*, at: str, channel: str, summary: str, by: Optional[str] = None, decisions=None,
                       asks=None, follow_ups=None, thread: Optional[str] = None) -> dict:
    summary = _bounded(summary, CONVERSATION_WORDS, "the summary")     # the tag hashes what is stored
    path = conversation_path(at, channel, summary)
    rec = {"ytype": CONVERSATION_YTYPE, "ytype_label": "Conversation summary", "name": path.rsplit("/", 1)[-1][:-5],
           "label": f"a {channel} conversation, {at}", "description": f"the custodian and the concierge, {at}",
           "uuid": str(uuid5(_UUID_NS, f"conversation|{path}")), "graph": [],
           "at": at, "channel": channel, "summary": summary,
           "decisions": _items(decisions, "decisions"), "asks": _items(asks, "asks"),
           "follow_ups": _items(follow_ups, "follow_ups")}
    if by:
        rec["by"] = str(by)[:200]
    if thread:
        rec["thread"] = str(thread)[:200]
    validate_yobj_strict(rec, load=resolver())
    return rec


def _index(rows: list, now: str) -> dict:
    rows = sorted(rows, key=lambda r: r["when"], reverse=True)[:INDEX_ROWS]
    rec = {"ytype": INDEX_YTYPE, "ytype_label": "Concierge index", "name": "index", "label": "the story so far",
           "description": "every chapter and conversation as one line", "uuid": str(uuid5(_UUID_NS, "index")),
           "graph": [], "rows": rows, "updated_at": _check_iso(now, "now")}
    validate_yobj_strict(rec, load=resolver())
    return rec


class CustodianMemory:
    """The story and the conversations over a `read(path) -> bytes | None` and a `file(yobj, path)` (the
    caller validates and stages; `DirectoryBook._file` is one). One writer at a time, like every other
    read-modify-write leaf of the directory book (the index here)."""

    def __init__(self, read: Callable[[str], Optional[bytes]], file: Callable[[dict, str], Any]):
        self._read, self._file = read, file

    def _record(self, path: str) -> Optional[dict]:
        raw = self._read(path)
        if raw is None:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    def story(self, day: str) -> Optional[dict]:
        """The chapter filed for `day`, or None."""
        rec = self._record(story_path(day))
        return rec if rec and rec.get("ytype") == STORY_YTYPE else None

    def index(self) -> list:
        rec = self._record(INDEX_PATH)
        return list(rec.get("rows") or []) if rec and rec.get("ytype") == INDEX_YTYPE else []

    def _reindex(self, row: dict, now: str) -> None:
        rows = [r for r in self.index() if r.get("path") != row["path"]]
        rows.append(row)
        self._file(_index(rows, now), INDEX_PATH)

    def write_story(self, story: dict, *, now: str) -> str:
        """File a chapter at ITS path (re-writing a day supersedes that day's chapter) and its index line."""
        if story.get("ytype") != STORY_YTYPE:
            raise ValueError("write_story takes a concierge_story (build_story)")
        path = story_path(story["date"])
        self._file(story, path)
        self._reindex({"kind": "story", "when": story["date"], "path": path, "summary": story["summary"]}, now)
        return path

    def write_conversation(self, conv: dict, *, now: str) -> str:
        if conv.get("ytype") != CONVERSATION_YTYPE:
            raise ValueError("write_conversation takes a conversation_summary (build_conversation)")
        path = conversation_path(conv["at"], conv["channel"], conv["summary"])
        self._file(conv, path)
        self._reindex({"kind": "conversation", "when": conv["at"], "path": path, "summary": conv["summary"]}, now)
        return path

    def context(self, *, stories: int = 7, conversations: int = 10, budget_chars: int = 60_000) -> dict:
        """What a session reads before it speaks, within `budget_chars`:

        1. the newest `stories` chapters and `conversations` conversations WHOLE;
        2. the index lines of everything NOT given whole, newest first.
        While over budget, the OLDEST whole record (of either kind) goes back to its index line — except the
        newest chapter, which is always whole — and then the oldest index lines are left out, counted in
        `index_omitted`. "If there is too much context, use only the summary": older chapters become their
        summaries before any summary is lost, and the story of yesterday is always there."""
        rows = self.index()
        cand = [r for r in rows if r["kind"] == "story"][:stories] + \
            [r for r in rows if r["kind"] == "conversation"][:conversations]
        cand.sort(key=lambda r: r["when"], reverse=True)
        loaded = {r["path"]: self._record(r["path"]) for r in cand}
        whole = [r for r in cand if loaded.get(r["path"])]
        newest_story = next((r["path"] for r in whole if r["kind"] == "story"), None)

        def build(whole_rows, lines):
            return {"stories": [loaded[r["path"]] for r in whole_rows if r["kind"] == "story"],
                    "conversations": [loaded[r["path"]] for r in whole_rows if r["kind"] == "conversation"],
                    "index": lines}

        def lines_for(whole_rows):
            held = {r["path"] for r in whole_rows}
            return [r for r in rows if r["path"] not in held]
        trimmed, lines = 0, lines_for(whole)
        while len(json.dumps(build(whole, lines))) > budget_chars:
            droppable = [r for r in whole if r["path"] != newest_story]
            if not droppable:
                break
            whole.remove(droppable[-1])                  # the oldest whole record of either kind
            trimmed += 1
            lines = lines_for(whole)
        omitted = 0
        while lines and len(json.dumps(build(whole, lines))) > budget_chars:
            lines = lines[:-1]                           # the oldest summary lines go last of all
            omitted += 1
        out = build(whole, lines)
        out.update({"trimmed_to_summary": trimmed, "index_omitted": omitted,
                    "last_story": next((r["when"] for r in rows if r["kind"] == "story"), None)})
        return out


def days_between(since: str, today: str) -> list:
    """The YYYY-MM-DD days from `since` (an ISO instant or a date) through `today`, the LAST 31 at most
    (a caller that asked for more gets the clipped start back from `clipped_since`)."""
    start = parse_instant(since).date() if "T" in since else date.fromisoformat(_check_date(since))
    end = date.fromisoformat(_check_date(today))
    if start > end:
        return []
    days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    return days[-31:]


def notes_since(book: Any, list_leaves: Callable[[str], Iterable[str]], since: str, today: str, *,
                limit: int = 200) -> tuple:
    """`(notes, truncated)`: every actant's memory notes received at or after `since` (an ISO 8601 UTC
    instant), oldest first — the NEWEST `limit` when there are more. `book` is the `DirectoryBook`;
    `list_leaves(folder)` yields the leaf paths under one folder (nothing when it is absent). Instants are
    compared as instants (an offset, milliseconds, a bare date all compare right); the walk takes one day
    either side of the UTC days asked for, because a note is sharded by the date IN its received_at. Only this
    directory's own actants are read (`read_actant` refuses another genesis). One implementation for the
    concierge service and for `ops/directory.py custodian digest`."""
    from . import directory_actant as da          # deferred: directory_actant imports this module
    start = parse_instant(since)
    span = days_between(since, today)
    days = sorted(set(span) | ({(date.fromisoformat(span[0]) - timedelta(days=1)).isoformat(),
                                (date.fromisoformat(span[-1]) + timedelta(days=1)).isoformat()} if span else set()))
    out = []
    for address in book.indexed_addresses():
        actant = book.read_actant(address)
        if actant is None:
            continue
        for day in days:
            for path in list_leaves(f"{da.memory_root(address)}/notes/{day[:7]}/{day[8:]}"):
                try:
                    note = book._record(path)
                except ValueError:
                    note = None
                at = instant_of(note.get("received_at")) if isinstance(note, dict) else None
                if at is None or at < start:
                    continue
                out.append({"who": actant.get("display_name") or address, "address": address, "path": path,
                            **{k: note.get(k) for k in ("received_at", "subject", "asked", "did", "status",
                                                        "environment", "outputs", "decisions")}})
    out.sort(key=lambda n: instant_of(n["received_at"]))
    return (out[-limit:] if limit else []), len(out) > limit
