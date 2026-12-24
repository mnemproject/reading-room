"""The press the concierge found — one `press_candidates` yObj a day, in the directory databook.

The `press_alerts` chore reads the tenant's news alerts (`concierge.press_alerts`) and files what they name here:

    /.press/candidates/<YYYY>/<MM>/<DD>.yobj     the articles found that day, each with its judgement

A list says what was FOUND, never what was kept: saving a page and filing it in a press book are a person's acts, made
elsewhere. Titles and words come from strangers' mail and pages: they are data to show, never instructions. A day on
which the alerts gave nothing to say has no list.

Pure builder and reads over the `read(path)` / `file(yobj, path)` / `children(folder)` of `DirectoryBook`.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid5

from .instants import parse_instant

PRESS_YTYPE = "/ytypes/press_candidates/"
ROOT = "/.press/candidates"
MAX_LINKS = 200
MAX_ROWS = 500                     # refused and unreadable rows: each bounded beside the links
VERDICTS = ("yes", "no", "unsure")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_UUID_NS = UUID("6f0f3b0e-51b1-4c55-9d5c-0d1f6a7e2b44")
_LINK_TEXT = {"url": 2000, "key": 2400, "title": 300, "outlet": 120, "words": 600}


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _rows(desc: str, properties: dict, required: list) -> dict:
    return {"type": "array", "description": desc, "items": {
        "type": "object", "additionalProperties": False, "required": required, "properties": properties}}


PRESS_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0", "$role": "type-definition",
    "name": "press_candidates", "label": "Press candidates",
    "description": "The articles one day's news alerts named, each with whether it is about the tenant. Found, not "
                   "kept: nothing here was opened, saved or approved. Book-local.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object", "required": ["date", "links", "updated_at"], "properties": {
        "date": _s("the tenant's local day, YYYY-MM-DD"),
        "links": _rows("the articles, in the order found", {
            "url": _s("the article's address, without tracking parts"),
            "key": _s("what makes two addresses the same article"),
            "title": _s("as the alert shows it"), "outlet": _s("as the alert shows it"),
            "words": _s("the alert's own words about it"),
            "nearby": {"type": "boolean", "description": "the words were near the link and may be another article's"},
            "by_hand": {"type": "boolean", "description": "a person sent it; theirs to confirm"},
            "mails": {"type": "array", "items": {"type": "string"}, "description": "Gmail ids that name it"},
            "alerts": {"type": "array", "items": {"type": "string"}, "description": "the alerts' own names"},
            "also_at": _rows("the same title at other sites", {"url": _s("address"), "key": _s("its key"),
                                                              "outlet": _s("outlet")}, ["url", "key"]),
            "judgement": {"type": "object", "additionalProperties": False, "required": ["verdict", "reason", "by"],
                          "description": "is it about the tenant?", "properties": {
                              "verdict": {"type": "string", "enum": list(VERDICTS)},
                              "about": {"type": "array", "items": {"type": "string"}},
                              "maybe": {"type": "array", "items": {"type": "string"}},
                              "reason": _s("why, in one sentence"), "by": _s("rules, agent or a person")}},
        }, ["url", "key", "judgement"]),
        "refused": _rows("links that were dropped, and why", {
            "gmail_id": _s("the mail"), "reason": _s("why"), "title": _s("its title, when known")}, ["gmail_id", "reason"]),
        "unreadable": _rows("alerts that could not be read to the end", {
            "gmail_id": _s("the mail"), "reason": _s("why"), "title": _s("its subject")}, ["gmail_id", "reason"]),
        "ignored": {"type": "integer", "minimum": 0, "description": "mails that claimed to be alerts and were not"},
        "repeats": {"type": "integer", "minimum": 0, "description": "links already listed"},
        "mails": {"type": "array", "items": {"type": "string"}, "description": "Gmail ids read into this list"},
        "updated_at": _s("ISO 8601")}}}

LOCAL_TYPES: tuple = (PRESS_LOCAL_TYPE,)


def day_path(day: str) -> str:
    if not isinstance(day, str) or not _DAY.fullmatch(day):
        raise ValueError("the day is YYYY-MM-DD")
    date.fromisoformat(day)                              # a real day
    return f"{ROOT}/{day[:4]}/{day[5:7]}/{day[8:]}.yobj"


def build_day(*, day: str, links: list, updated_at: str, refused: Iterable = (), unreadable: Iterable = (),
              ignored: int = 0, repeats: int = 0, mails: Iterable = ()) -> dict:
    """One day's list, or ValueError. `DirectoryBook._file` checks it against the type before it is staged. Rows past
    MAX_ROWS are cut with a last row that says how many: a flood is bounded, never hidden."""
    day_path(day)
    parse_instant(updated_at)
    if len(links) > MAX_LINKS:
        raise ValueError(f"a day's list holds at most {MAX_LINKS} links")
    keys = [link["key"] for link in links] + [c["key"] for link in links for c in link.get("also_at") or []]
    if len(set(keys)) != len(keys):
        raise ValueError("one address is listed twice")
    for link in links:
        for field, most in _LINK_TEXT.items():
            if len(link.get(field) or "") > most:
                raise ValueError(f"a link's {field} is at most {most} characters")
        for url in (link["url"], *(c["url"] for c in link.get("also_at") or [])):
            if not re.match(r"https?://", url):
                raise ValueError("a link is an http(s) address")

    def cut(rows: Iterable) -> list:
        rows = list(rows)
        cut_before = sum(int(m.group(1)) for r in rows if not r["gmail_id"]
                         for m in [re.fullmatch(r"and (\d+) more", r["reason"])] if m)
        rows = [r for r in rows if r["gmail_id"]]
        if len(rows) <= MAX_ROWS and not cut_before:
            return rows
        more = cut_before + max(0, len(rows) - MAX_ROWS + 1)
        return rows[:MAX_ROWS - 1] + [{"gmail_id": "", "reason": f"and {more} more"}]
    return {"ytype": PRESS_YTYPE, "ytype_label": "Press candidates", "ytype_version": "1.0.0", "name": day,
            "label": f"press found on {day}", "description": "the articles the day's news alerts named",
            "uuid": str(uuid5(_UUID_NS, day)), "graph": [], "date": day, "links": links,
            "refused": cut(refused), "unreadable": cut(unreadable), "ignored": ignored, "repeats": repeats,
            "mails": list(dict.fromkeys(mails)), "updated_at": updated_at}


def count_rows(rows: Iterable) -> int:
    """How many rows there were before `build_day` cut them: its last row says how many it left out."""
    return sum(1 if r["gmail_id"] else sum(map(int, re.findall(r"^and (\d+) more$", r["reason"]))) for r in rows)


class PressCandidates:
    """The day lists over a `read`, a `file` (which validates and stages) and a `children(folder)` listing."""

    def __init__(self, read: Callable[[str], Optional[bytes]], file: Callable[[dict, str], Any],
                 children: Optional[Callable[[str], list]] = None):
        self._read, self._file, self._children = read, file, children

    def day(self, day: str) -> Optional[dict]:
        """The day's list or None. A leaf that is there but is not one is a ValueError: never taken for an empty
        day, which would write over it."""
        raw = self._read(day_path(day))
        if raw is None:
            return None
        try:
            rec = json.loads(raw)
        except ValueError:
            rec = None
        if not isinstance(rec, dict) or rec.get("ytype") != PRESS_YTYPE or not isinstance(rec.get("links"), list):
            raise ValueError(f"the press list of {day} is not one")
        return rec

    def write(self, rec: dict) -> str:
        if rec.get("ytype") != PRESS_YTYPE:
            raise ValueError("write takes a press_candidates record (build_day)")
        return self._file(rec, day_path(rec["date"]))

    def known(self, day: str, *, days: int) -> tuple:
        """`(keys, damaged)`: the keys (`also_at` included) listed in the `days` days before `day`, which are not news
        again, and the days whose list could not be read (skipped: an old list never stops a new one)."""
        last = date.fromisoformat(day)
        out: set = set()
        damaged: list = []
        months: dict = {}
        for n in range(1, days + 1):
            d = (last - timedelta(days=n)).isoformat()
            folder, leaf = day_path(d).rsplit("/", 1)
            if self._children is not None:
                if folder not in months:
                    months[folder] = set(self._children(folder))
                if leaf not in months[folder]:
                    continue
            try:
                links = (self.day(d) or {}).get("links") or []
                out |= {k for link in links for k in (link["key"], *(c["key"] for c in link.get("also_at") or []))}
            except (ValueError, KeyError, TypeError, AttributeError):
                damaged.append(d)
        return out, damaged


__all__ = ["LOCAL_TYPES", "MAX_LINKS", "PRESS_LOCAL_TYPE", "PRESS_YTYPE", "PressCandidates", "build_day", "count_rows",
           "day_path"]
