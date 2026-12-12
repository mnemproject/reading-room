"""Namespace timelines (design: mnem-archivist docs/design/default-apps-and-app-builder.md §4.3, row T1).

A timeline is a FOLDER LIST (readingroom/lists.py) whose entries are all ONE yType and are dated:

    /timeline/list.yobj                              the marker: room_list 1.1.0, view timeline,
    /timelines/<name>/list.yobj                        item_ytype /ytypes/<name>/, dated true
    <folder>/<YYYY>/<MM>/<DD>/<name>.yobj            an entry (date shard to the day)
    <folder>/<YYYY>/<MM>/<DD>/<HH>/<name>.yobj       …or to the hour, once a day holds DIRECT_MAX (WIDEST-24) direct entries

THE ONE-TYPE RULE is the media lists' (readingroom/media_lists.py, #359) carried to a folder list, using the same
helpers (`type_name`, `ancestry_of`, `read_next`, `read_origin`) and the same two hooks on StagingService:

  * at WRITE time (`write_checks`): a record staged under a timeline's folder must be exactly the timeline's
    `item_ytype`, written `/ytypes/<name>/` (any other spelling names the same type to the gate and a different
    one to every reader that compares strings), at a date-shard path. The rule is EXACT, as for media lists: a
    subtype of `item_ytype` is refused. The marker's own `item_ytype` and `dated` are fixed when it is made, and a
    book-local type that inherits room_list is a marker (ancestry), not a way round the rule;
  * at /approve (`batch_checks`): the batch as it will land is checked again (items are unstaged, moved,
    re-staged as another type, the marker deleted and made again), and the shard bound is held: a day folder's direct
    entries (at most WIDEST-24) plus its hour folders (at most 24) stay within WIDEST, and each hour folder holds at
    most WIDEST. A marker ADDED where none is pushed is also held to what is already in the folder (empty, or only
    its own type; a bounded walk, a bigger folder is refused): at create time and again at /approve.

COST: a path outside `/timeline/` and `/timelines/<name>/` is rejected by a string test, so an unrelated push pays
nothing. The batch check is one pass over the pending log; only a batch that adds under a timeline folder reads the
marker (once per folder) and, when it is dated, lists the touched day/hour folders (once each).

Deleting a timeline's marker ends the timeline: the folder is a plain folder again (its records stay). That is the
person's own act, staged and pushed on their word like any other.

The VIEW (`TimelineService.page`) is the room's plain player for a timeline: dated entries newest first, a keyset
cursor, O(page + depth) listings — never a walk of the book. Each entry opens in the viewer it already has
(`/browse/…&open=1`).
"""
from __future__ import annotations

import re
from typing import Callable, Optional
from urllib.parse import quote

from .lists import (LIST_YTYPE, MARKER, TIMELINE_ROOT, TIMELINES_ROOT, ListService, is_timeline_folder,
                    timeline_folder_of)
from .media_lists import ancestry_of, read_next, read_origin, type_name
from .session import JoinError

WIDEST = 1000                      # entries in one folder (a day or an hour): the path authority's ceiling
HOURS = 24                         # a day's hour folders, which count toward the day folder's WIDEST
HOURS_OK = HOURS                  # (a test may narrow the day)
DIRECT_MAX = WIDEST - HOURS        # direct entries in a day, so its 24 hour folders always fit beside them
PAGE = 50
MAX_PAGE = 200
_YEAR, _TWO = re.compile(r"^\d{4}$"), re.compile(r"^\d{2}$")
_ENTRY = re.compile(r"^[a-z0-9][a-z0-9._-]{0,120}\.yobj$")


def shard_of(rel: str) -> Optional[tuple]:
    """`(day, hour or None)` — the shard a path RELATIVE to a dated timeline folder is in — or None when it is not at
    `YYYY/MM/DD/<name>.yobj` or `YYYY/MM/DD/HH/<name>.yobj` (a real month, day, hour and a plain entry name)."""
    seg = rel.split("/")
    if len(seg) not in (4, 5) or not _ENTRY.match(seg[-1]) or seg[-1] == MARKER:
        return None
    y, mo, d = seg[:3]
    hh = seg[3] if len(seg) == 5 else None
    if not (_YEAR.match(y) and _TWO.match(mo) and _TWO.match(d) and 1 <= int(mo) <= 12 and 1 <= int(d) <= 31):
        return None
    if hh is not None and not (_TWO.match(hh) and int(hh) <= 23):
        return None
    return (f"{y}/{mo}/{d}", hh)


def entry_path(folder: str, at, name: str, day_count: int = 0) -> str:
    """Where an entry made at `at` (a datetime) goes: `<folder>YYYY/MM/DD/<HHMM>-<name>.yobj`, or, once the day
    already holds `day_count` direct entries up to the cap (WIDEST - 24), `…/DD/HH/<MMSS>-<name>.yobj`. A day may
    hold both: the day folder's direct entries plus its hour folders never pass WIDEST."""
    if day_count >= DIRECT_MAX:
        return f"{folder}{at:%Y/%m/%d/%H}/{at:%M%S}-{name}.yobj"
    return f"{folder}{at:%Y/%m/%d}/{at:%H%M}-{name}.yobj"


def _is_marker_type(ytype, read: Callable[[str], Optional[dict]]) -> bool:
    """A marker is a room_list, or a book-local type that inherits it (ancestry, as media_lists.list_kind_of)."""
    return bool(ytype) and type_name(LIST_YTYPE) in ancestry_of(ytype, read)


def _marker_rules(path: str, rec: dict, before: Optional[dict]) -> None:
    """The timeline MARKER itself: its one spelling, its shape, and what is fixed when it is made."""
    folder = path[: -len(MARKER)]
    item = rec.get("item_ytype")
    if rec.get("ytype") != LIST_YTYPE:
        raise JoinError(f"{path} is the marker of a timeline: its type is {LIST_YTYPE}, not {rec.get('ytype')!r}")
    if before is not None and (before.get("item_ytype") or None) != (item or None):
        raise JoinError(f"{folder} holds {before.get('item_ytype')} entries; that is fixed when the timeline is made "
                        "— make a new timeline instead")
    if before is not None and bool(before.get("dated")) != bool(rec.get("dated")):
        raise JoinError(f"{folder} is {'' if before.get('dated') else 'not '}dated; that is fixed when the timeline "
                        "is made")
    if item is None:
        return                                           # an ordinary list marker at a timeline place: no rule
    name = type_name(item)
    if not isinstance(item, str) or not name or item != f"/ytypes/{name}/" or name in ("room_list", "list"):
        raise JoinError(f"a timeline names the ONE yType it holds as /ytypes/<name>/; its item_ytype is {item!r}")
    if rec.get("view") != "timeline":
        raise JoinError(f"a timeline is shown as a timeline (view), not {rec.get('view')!r}")
    if not isinstance(rec.get("dated"), bool):
        raise JoinError("a timeline says whether it is dated (true or false)")
    if rec.get("items"):
        raise JoinError("a timeline's entries are the records under its folder; its own items stay empty")


def _entry_rules(folder: str, marker: dict, path: str, ytype, dated_ok: bool = True) -> None:
    """ONE entry under a timeline's folder: its type, spelled one way and exactly the timeline's, and (for a dated
    timeline) its date-shard path."""
    want = marker["item_ytype"]
    if type_name(ytype) != type_name(want):
        raise JoinError(f"{path} is a {ytype or 'record with no type'}; the timeline {folder} holds {want} entries "
                        "only (one yType, fixed when it was made)")
    if ytype != want:
        raise JoinError(f"{path}: the type is spelled {ytype!r}; a timeline's entries are written {want} — any "
                        "other spelling names the same type to the gate and another to a reader")
    if not path.endswith(".yobj"):
        raise JoinError(f"{path}: a timeline holds records (.yobj) only")
    if marker.get("dated") and shard_of(path[len(folder):]) is None:
        raise JoinError(f"{path} is not in a date shard: a dated timeline's entries are at "
                        f"{folder}YYYY/MM/DD/<name>.yobj (or …/DD/HH/<name>.yobj for a busy day)")


def check_write(staging, archive: str, book: str, path: str, record) -> None:
    """StagingService.write_checks: every record staged meets the timeline rules (callers hold the stage lock).
    A no-op, by a string test alone, for any path outside a timeline's folder."""
    if not isinstance(record, dict):
        return
    folder = timeline_folder_of(path)
    if folder is None:
        if (type_name(record.get("ytype")) == type_name(LIST_YTYPE) and record.get("item_ytype")
                and path.endswith("/" + MARKER)):
            raise JoinError(f"{path}: a list that holds ONE yType is a timeline, and a timeline is at /timeline/ or "
                            "/timelines/<name>/")
        return
    read = lambda p: read_next(staging, archive, book, p)            # noqa: E731
    if path == folder + MARKER:
        if not _is_marker_type(record.get("ytype"), read):
            if record.get("item_ytype"):
                raise JoinError(f"{path}: only a room_list marker can name a timeline's yType")
            return
        before = read(path) or read_origin(staging, archive, book, path)
        _marker_rules(path, record, before if isinstance(before, dict) else None)
        return
    marker = read(folder + MARKER)
    if not isinstance(marker, dict) or not marker.get("item_ytype") or not _is_marker_type(marker.get("ytype"), read):
        return                                                       # no timeline here: an ordinary folder
    _entry_rules(folder, marker, path, record.get("ytype"))


def check_batch(staging, archive: str, book: str, list_folder: Optional[Callable[[str], list]] = None,
                page_lister: Optional[Callable[[str], list]] = None) -> None:
    """THE RULES AT /approve, over the batch as it will land (see the module note). Raises JoinError; nothing is
    pushed. `list_folder(folder)` lists a folder (all pages) for the shard bound; None skips only that bound.
    `page_lister(folder)` is ONE page (with `.more`) for the already-there check of a newly added marker."""
    kl, _ = staging._kl(archive, book)
    last: dict = {}
    for a in kl.pending_log.actions:
        last[a.path] = a
    touched = [p for p in last if timeline_folder_of(p)]
    if not touched:
        return                                                       # nothing under a timeline: no read at all

    def read(p: str) -> Optional[dict]:
        a = last.get(p)
        if a is not None and a.kind != "add":
            return None
        try:
            return staging.current_record(archive, book, p)
        except JoinError as e:
            if "NotInTree" in str(e):
                return None
            raise
    origin = lambda p: read_origin(staging, archive, book, p)        # noqa: E731

    markers: dict = {}                                               # folder -> marker | None
    days: dict = {}                                                  # (folder, day) -> {"direct": set, "hours": set}
    for p in sorted(touched):
        folder = timeline_folder_of(p)
        a = last[p]
        if p == folder + MARKER:
            if a.kind == "add":
                rec = read(p)
                if isinstance(rec, dict) and _is_marker_type(rec.get("ytype"), read):
                    try:
                        before = origin(p)
                        _marker_rules(p, rec, before)
                        if before is None and rec.get("item_ytype") and page_lister is not None:
                            check_existing(folder, rec["item_ytype"], page_lister,
                                           lambda q: last.get(q) is not None and last[q].kind != "add",
                                           dated=bool(rec.get("dated")))
                    except JoinError as e:
                        raise JoinError(f"the timeline {folder} no longer holds to its rule in this batch: {e}. "
                                        "Nothing was pushed") from None
            continue
        if folder not in markers:
            m = read(folder + MARKER)
            ok = isinstance(m, dict) and m.get("item_ytype") and _is_marker_type(m.get("ytype"), read)
            markers[folder] = m if ok else None
        marker = markers[folder]
        if marker is None or a.kind != "add" or not p.endswith(".yobj"):
            if marker is not None and a.kind == "add":
                raise JoinError(f"the timeline {folder} holds records (.yobj) only: {p}. Nothing was pushed")
            continue
        rec = read(p)                                    # the record itself: its spelling is what a reader sees
        try:
            _entry_rules(folder, marker, p, rec.get("ytype") if isinstance(rec, dict) else a.ytype)
        except JoinError as e:
            raise JoinError(f"the timeline {folder} no longer holds to its rule in this batch: {e}. Nothing was "
                            "pushed — put the record back, or change the timeline, then push") from None
        shard = shard_of(p[len(folder):]) if marker.get("dated") else None
        if shard:
            day, hh = shard
            d = days.setdefault((folder, day), {"direct": set(), "hours": {}})
            if hh is None:
                d["direct"].add(p)
            else:
                d["hours"].setdefault(hh, set()).add(p)
    if list_folder is None or not days:
        return
    for (folder, day), batch in sorted(days.items()):
        _shard_bound(folder, day, batch, last, list_folder)


def _shard_bound(folder: str, day: str, batch: dict, last: dict, list_folder: Callable[[str], list]) -> None:
    """One day folder: its direct entries (the batch's added to the book's, a delete in the batch not counted) are at
    most DIRECT_MAX (WIDEST - 24), so that its direct entries plus its hour folders (at most 24) never pass WIDEST;
    a day that reaches the cap sends new entries to `DD/HH/`. Each hour folder holds at most WIDEST."""
    base = f"{folder}{day}/"
    where = f"{folder}{day}"

    def gone(p):
        a = last.get(p)
        return a is not None and a.kind != "add"
    try:
        listed = list_folder(base)
    except JoinError as e:
        raise JoinError(f"could not list {base} to check the shard bound, so nothing was pushed: {e}") from None
    files = {e["path"] for e in listed if not e.get("is_folder") and (e.get("path") or "").endswith(".yobj")
             and not gone(e["path"])} | batch["direct"]
    hours = {e["path"].rstrip("/").rsplit("/", 1)[-1] for e in listed if e.get("is_folder")} | set(batch["hours"])
    if len(hours) > HOURS_OK or len(files) + len(hours) > WIDEST:
        raise JoinError(f"{where} would hold {len(files)} entries directly and {len(hours)} hour folders, more than "
                        f"{WIDEST} in one folder. Nothing was pushed")
    if len(files) > DIRECT_MAX:
        raise JoinError(f"{where} would hold {len(files)} entries directly (the cap is {DIRECT_MAX}, so its hour "
                        f"folders fit under {WIDEST}): file the rest by hour, {where}/HH/<name>.yobj. Nothing was "
                        "pushed")
    for hh in sorted(batch["hours"]):
        try:
            hl = list_folder(f"{base}{hh}/")
        except JoinError as e:
            raise JoinError(f"could not list {base}{hh}/ to check the shard bound, so nothing was pushed: {e}") from None
        n = len({e["path"] for e in hl if not e.get("is_folder") and not gone(e["path"])} | batch["hours"][hh])
        if n > WIDEST:
            raise JoinError(f"{where}/{hh} would hold {n} entries (the ceiling is {WIDEST} in one folder): make a "
                            "second timeline. Nothing was pushed")


# ------------------------------------------------------------------ what is already in the folder
MAX_WALK = 40                      # listings a "what is already here" check may make; a bigger folder is refused


def check_existing(folder: str, item_ytype: str, list_folder: Callable[[str], list],
                   gone: Callable[[str], bool] = lambda p: False, dated: bool = True) -> None:
    """A timeline may only be made over a folder that is EMPTY or holds nothing but its own type: the rule is applied
    to what is there, not only to what is added later. It reads the INDEX, so a record pushed moments before and not
    yet indexed is not seen (a race within one person's own pushes), and it matches by type NAME (the index holds no
    spelling). In a dated timeline a record outside a date shard is refused too (the view never shows it, the shard
    bound never counts it). Bounded: at most MAX_WALK listings, one page each; a folder
    with more (or a listing with another page) is refused in words, never walked. `list_folder(folder)` returns ONE
    page of entries and says so with `more`. Files the batch deletes (`gone`) are not there."""
    want = type_name(item_ytype)
    todo, walked = [folder], 0
    while todo:
        cur = todo.pop()
        walked += 1
        if walked > MAX_WALK:
            raise JoinError(f"{folder} already holds too much to check (more than {MAX_WALK} folders): start the "
                            "timeline in an empty folder, or give it another name")
        page = list_folder(cur)
        if getattr(page, "more", False):
            raise JoinError(f"{cur} already holds more than one page of records: too many to check that each is "
                            f"{item_ytype}. Start the timeline in an empty folder, or give it another name")
        for e in page:
            p = (e.get("path") or "")
            if p == folder + MARKER or gone(p):
                continue
            if e.get("is_folder"):
                todo.append(p.rstrip("/") + "/")
            elif type_name(e.get("ytype")) != want:
                raise JoinError(f"{folder} already holds {p} ({e.get('ytype') or 'not a record'}); a timeline holds "
                                f"{item_ytype} entries only. Move it out first, or start the timeline elsewhere")
            elif dated and shard_of(p[len(folder):]) is None:
                raise JoinError(f"{folder} already holds {p}, which is not in a date shard ({folder}YYYY/MM/DD/"
                                "<name>.yobj): the view would never show it and the shard bound never counts it. "
                                "Move it into a shard first, or start the timeline elsewhere")


class _Page(list):
    more = False


# ------------------------------------------------------------------ the service
def view_href(archive: str, book: str, folder: str) -> str:
    return f"/timeline/{quote(archive, safe='')}/{quote(book, safe='')}?folder={quote(folder, safe='/')}"


def entry_href(archive: str, book: str, path: str) -> str:
    """An entry in the viewer it already has: browse's, open on the record."""
    parent = path.rsplit("/", 1)[0] + "/"
    return (f"/browse/{quote(archive, safe='')}/{quote(book, safe='')}?folder={quote(parent, safe='/')}"
            f"&select={quote(path, safe='/')}&open=1")


class TimelineService:
    def __init__(self, lists: ListService):
        self.lists = lists
        self.staging = lists.staging
        self.browse = lists.browse
        if isinstance(getattr(self.staging, "write_checks", None), list):
            self.staging.write_checks.append(self._write_check)
        lists.folder_check = self._folder_check
        if isinstance(getattr(self.staging, "batch_checks", None), list):
            self.staging.batch_checks.append(self.check_batch)

    def _write_check(self, archive: str, book: str, path: str, record) -> None:
        check_write(self.staging, archive, book, path, record)

    def check_batch(self, archive: str, book: str) -> None:
        lf = (lambda folder: self.lists._listing(archive, book, folder)) if self.browse is not None else None
        pl = (lambda folder: self._one_page(archive, book, folder)) if self.browse is not None else None
        check_batch(self.staging, archive, book, list_folder=lf, page_lister=pl)

    def _one_page(self, archive: str, book: str, folder: str) -> list:
        page = self.browse.list_folder(archive, book, folder, limit=500)
        out = _Page(page.get("entries") or [])
        out.more = bool(page.get("next_cursor"))
        return out

    def _folder_check(self, archive: str, book: str, folder: str, item_ytype: str, dated: bool = True) -> None:
        """At create time (ListService.folder_check): the folder is empty or already holds only `item_ytype`."""
        if self.browse is None:
            return
        pushed = read_origin(self.staging, archive, book, folder + MARKER)
        if pushed is not None:
            return                                           # a marker is already there: the marker rules apply
        kl, _ = self.staging._kl(archive, book)
        gone = {a.path for a in kl.pending_log.actions if a.kind != "add"}
        check_existing(folder, item_ytype, lambda f: self._one_page(archive, book, f), gone.__contains__, dated=dated)

    # ---------------------------------------------------------------- start (STAGES the marker, nothing else)
    @staticmethod
    def folder_for(name: str = "") -> str:
        """`/timeline/` (the book's own timeline) or `/timelines/<name>/`."""
        name = (name or "").strip().lower()
        if not name or name == "timeline":
            return TIMELINE_ROOT
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}", name):
            raise JoinError("a timeline's name is lower-case letters, digits and hyphens (at most 60)")
        return f"{TIMELINES_ROOT}{name}/"

    def start(self, archive: str, book: str, item_ytype: str, label: str = "", name: str = "") -> dict:
        """Start a timeline: stage the room_list type doc (1.1.0, when absent or older) and the marker. Never the
        entries, never a push — that is the person's step on the review sheet."""
        folder = self.folder_for(name)
        label = (label or "").strip() or f"{type_name(item_ytype) or 'records'} timeline".replace("_", " ")
        out = self.lists.create(archive, book, folder, label, view="timeline", item_ytype=(item_ytype or "").strip(),
                                dated=True)
        return {**out, "folder": folder, "item_ytype": item_ytype.strip(), "href": view_href(archive, book, folder),
                "pushed": False}

    # ---------------------------------------------------------------- the view
    def page(self, archive: str, book: str, folder: str, cursor: str = "", limit: int = PAGE) -> dict:
        """One page of a dated timeline, newest first. `cursor` is the last entry's path below the folder."""
        from .lists import norm_folder
        folder = norm_folder(folder)
        m = self.lists.marker(archive, book, folder)
        if not m or not m.get("item_ytype") or not is_timeline_folder(folder):
            raise JoinError(f"{folder} is not a timeline (no list.yobj naming its one yType)")
        if not m.get("dated"):
            raise JoinError(f"{folder} is a timeline that is not dated: it has no order to show")
        limit = min(max(1, int(limit or PAGE)), MAX_PAGE)
        cur = [s for s in (cursor or "").split("/") if s]
        if cursor and shard_of(cursor) is None:
            raise JoinError(f"{cursor!r} is not a position in this timeline")
        memo: dict = {}
        entries, more = [], False
        for rel, e in self._walk(archive, book, folder, cur, memo):
            if len(entries) == limit:
                more = True
                break
            day, hh = shard_of(rel)
            name = rel.rsplit("/", 1)[-1][:-5]
            clock = (name[:4] if hh is None else (hh + name[:2]))
            time = f"{clock[:2]}:{clock[2:4]}" if len(clock) == 4 and clock.isdigit() else ""
            entries.append({"path": e["path"], "rel": rel, "date": day.replace("/", "-"), "time": time,
                            "label": name, "ytype": e.get("ytype") or m["item_ytype"],
                            "href": entry_href(archive, book, e["path"])})
        return {"folder": folder, "label": m.get("label") or folder, "item_ytype": m["item_ytype"],
                "entries": entries, "next_cursor": entries[-1]["rel"] if more and entries else None,
                "staged": self.staged_count(archive, book, folder)}

    def _walk(self, archive: str, book: str, folder: str, cur: list, memo: dict):
        """Entries below `folder`, newest first, strictly after `cur` (a path split into segments). Lazy: a caller
        that stops after a page has listed only the folders on the way to it."""
        def level(base: str, depth: int, cur: list):
            # order is by NAME, newest first: in a day that holds direct entries AND hour folders, a direct `1405-x`
            # sorts before hour folder `14` (not strict hour order); a cursor resumes in the same order
            ents = self.lists._listing(archive, book, base, memo)
            kids = []
            for e in ents:
                p = (e.get("path") or "").rstrip("/")
                name = p.rsplit("/", 1)[-1]
                if e.get("is_folder"):
                    if depth < 4 and (_YEAR if depth == 0 else _TWO).match(name):
                        kids.append((name, True, e))
                elif depth >= 3 and _ENTRY.match(name) and name != MARKER:
                    kids.append((name, False, e))
            for name, is_folder, e in sorted(kids, key=lambda k: k[0], reverse=True):
                c = cur[0] if cur else None
                if c is not None and name > c:
                    continue
                inner = cur[1:] if c is not None and name == c else []
                if is_folder:
                    yield from level(f"{base}{name}/", depth + 1, inner)
                elif c is None or name < c:
                    yield (base[len(folder):] + name), e
        yield from level(folder, 0, cur)

    def staged_count(self, archive: str, book: str, folder: str) -> int:
        """Entries staged under the folder and not pushed (the view shows pushed ones: the review sheet shows these)."""
        kl, _ = self.staging._kl(archive, book)
        last: dict = {}
        for a in kl.pending_log.actions:
            if a.path.startswith(folder) and a.path != folder + MARKER:
                last[a.path] = a.kind
        return sum(1 for k in last.values() if k == "add")
