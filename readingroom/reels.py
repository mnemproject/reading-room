"""AI-session reels: a record of type `/ytypes/ai_session/` played as the storyboard it points at (docs/ai-session-player.md).

An `ai_session` record is one of three kinds (its `kind` field), all book-local (`/.ytypes/ai_session.ytype`):

- `session`  — `…/<sid>/session.yobj`: the session, with `versions: [{at, path, link, title}]`;
- `version`  — `…/<sid>/<YYYY>/<MM>/<DD>/<HH-MM>/version.yobj`: one kept storyboard, its folder holding the files
  (`fragments`), the `scenes`, the `playlist`, and optionally the `entry` to play;
- `timeline` — `/collections/ai-sessions/timeline/…/session.yobj`: a day's pointer, whose `graph[]` references a
  version by its `metarium://` coordinates.

Each resolves to ONE version folder and the entry inside it: a timeline to the version it references (in this
same book only: same chain, same channel), a session to its latest version (max `at`), a version to itself.

The entry is book-authored script, so it is played exactly like a deck (presentations.py): on a site host of its
OWN (`http://s-<id>.localhost:<port>/<entry>`, sites.py), at the VERSION FOLDER, so its relative URLs (`source/…`,
`voice/…`) read the folder's files; under the deck host's policy (framed only by this room's player, nothing but its
own folder). What the records say is read HERE, on the room's side, and handed to the player as data; the player
never runs the reel's code and the reel never sees the records.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from .presentations import ASPECTS, _text
from .session import JoinError
from .sites import ChunkedMedia, Site, SiteService, _segments, norm_folder

YTYPES = ("/ytypes/ai_session/", "ai_session")
KINDS = ("session", "version", "timeline")
SITE_KIND = "reel"
#: the entries a version plays when it names none, in order: a built reel, else the storyboard's source frame
DEFAULT_ENTRIES = ("reel.html", "source/frame.html")
MAX_RECORD = 2 * 1024 * 1024
MAX_VERSIONS = 500
#: how many rows of a session's versions[] are read at all (the newest MAX_VERSIONS of them are kept)
MAX_VERSION_ROWS = 20000
MAX_DURATION = 6 * 3600.0


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= MAX_DURATION else None


def _hex(kuri: str) -> str:
    return (kuri or "").split("://", 1)[-1].lower()


def record_path(path: str) -> str:
    """A record's book path: absolute, clean segments, a `.yobj` leaf. Raises JoinError in words."""
    segs = _segments(path or "", "path")
    if not segs or not segs[-1].endswith(".yobj"):
        raise JoinError("an AI session plays from a record: a path ending in .yobj")
    return "/" + "/".join(segs)


def parse(raw: bytes, path: str) -> dict:
    """A record's bytes → the record, checked to be an `ai_session` of a known kind."""
    if len(raw) > MAX_RECORD:
        raise JoinError(f"{path} is larger than {MAX_RECORD // 1024} KiB")
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise JoinError(f"{path} is not JSON: {e}") from None
    except RecursionError:
        raise JoinError(f"{path} is nested too deeply to read") from None
    if not isinstance(rec, dict) or rec.get("ytype") not in YTYPES:
        raise JoinError(f"{path} is not an AI session record (its ytype should be {YTYPES[0]})")
    if rec.get("kind") not in KINDS:
        raise JoinError(f"{path} is an AI session record of no kind the room plays "
                        f"(kind should be one of {', '.join(KINDS)})")
    return rec


def when(at) -> Optional[datetime]:
    """An ISO 8601 `at` → an aware UTC datetime (a time with no zone is taken as UTC), or None when it is missing or
    unreadable. `2026-12-06T10:46:00+05:30` and `2026-12-06T05:16:00Z` are the same moment."""
    if not isinstance(at, str) or not at.strip() or len(at) > 64:
        return None
    s = at.strip()
    if s[-1] in "Zz":
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def session_versions(rec: dict) -> list:
    """A session's `versions[]` → [{at, path, title}] in this book, oldest first, the newest MAX_VERSIONS kept.
    Ordered by `at` as a moment in time (time zones compared in UTC); when any row's `at` is missing or unreadable,
    the record's own order is the order (the last listed is the latest). A row whose path is not a clean `.yobj`
    path is left out (the record still holds it)."""
    rows = []
    for i, v in enumerate(rec.get("versions") if isinstance(rec.get("versions"), list) else []):
        if i >= MAX_VERSION_ROWS:
            break
        if not isinstance(v, dict) or not isinstance(v.get("path"), str):
            continue
        try:
            p = record_path(v["path"])
        except JoinError:
            continue
        rows.append((when(v.get("at")), i, {"at": _text(v.get("at"), 40), "path": p,
                                            "title": _text(v.get("title"), 300)}))
    if all(r[0] is not None for r in rows):
        rows.sort(key=lambda r: (r[0], r[1]))
    return [r[2] for r in rows][-MAX_VERSIONS:]          # sorted FIRST, then the newest kept


def latest(versions: list) -> dict:
    """The latest of `session_versions()` (already oldest first)."""
    if not versions:
        raise JoinError("this AI session lists no versions to play")
    return versions[-1]


def fragment_names(rec: dict, folder: str) -> list:
    """The version's fragments as file names inside its folder (`source/frame.html`), an upload's `.yobj` dropped."""
    out = []
    for f in rec.get("fragments") if isinstance(rec.get("fragments"), list) else []:
        p = f.get("path") if isinstance(f, dict) else None
        if not isinstance(p, str) or not p.startswith(folder):
            continue
        rel = p[len(folder):]
        rel = rel[:-len(".yobj")] if rel.endswith(".yobj") else rel
        try:
            segs = _segments(rel, "fragment")
        except JoinError:
            continue
        if segs:
            out.append("/".join(segs))
    return out


def choose_entry(rec: dict, folder: str, exists) -> str:
    """The file the version plays: its `entry`, else `reel.html` when a fragment is named so, else
    `source/frame.html` when there is one. `exists(name)` asks the folder. Raises JoinError in words."""
    named = rec.get("entry")
    if named is not None:
        if not isinstance(named, str) or not named.strip():
            raise JoinError("the version's entry must be the name of an .html file inside its folder")
        segs = _segments(named, "entry")
        if not segs or not segs[-1].lower().endswith((".html", ".htm")):
            raise JoinError("the version's entry must be an .html file inside its folder")
        entry = "/".join(segs)
        if not exists(entry):
            raise JoinError(f"the version names {entry}, which is not in {folder}")
        return entry
    frags = fragment_names(rec, folder)
    if "reel.html" in frags and exists("reel.html"):
        return "reel.html"
    if exists("source/frame.html"):
        return "source/frame.html"
    raise JoinError(f"this version has nothing to play yet: it names no entry, and {folder} holds neither "
                    "reel.html nor source/frame.html")


def duration(rec: dict) -> Optional[float]:
    """Seconds, from what the version says: `duration`, else its scenes (start + d, or the sum of d), else the end
    of its playlist. None when it says nothing the room can read."""
    d = _num(rec.get("duration")) or _num(rec.get("duration_seconds"))
    if d:
        return d
    scenes = [s for s in rec.get("scenes") if isinstance(s, dict)] if isinstance(rec.get("scenes"), list) else []
    ends, total = [], 0.0
    for s in scenes:
        sd = _num(s.get("d")) or _num(s.get("duration"))
        if sd is None:
            continue
        total += sd
        st = _num(s.get("start"))
        if st is not None:
            ends.append(st + sd)
    if ends or total:
        return min(MAX_DURATION, max(ends + [total]))
    play = rec.get("playlist") if isinstance(rec.get("playlist"), list) else []
    ends = [e for e in (_num(p.get("end")) for p in play if isinstance(p, dict)) if e is not None]
    return max(ends) if ends else None


class ReelService:
    """Resolves an `ai_session` record to a version folder and its entry, read through the site read path (staged
    work laid over the live tree, an upload's record followed to its bytes), and opens the folder as a REEL site."""

    def __init__(self, sites: SiteService):
        self.sites = sites

    # ------------------------------------------------------------------ reading

    def _raw(self, site: Site, path: str) -> Optional[bytes]:
        got = self.sites.lookup(site, path)
        if got is None or got == "folder":
            return None
        if isinstance(got, ChunkedMedia):
            if got.size > MAX_RECORD:
                raise JoinError(f"{path} is larger than {MAX_RECORD // 1024} KiB")
            got = b"".join(got.iter_all())
        return bytes(got)

    def _record(self, site: Site, path: str) -> dict:
        raw = self._raw(site, path)
        if raw is None:
            raise JoinError(f"{path} is not in this book")
        return parse(raw, path)

    def _coords(self, archive: str, book: str):
        """(genesis, channel) of this book, or (None, None) when the room does not know them yet."""
        books = self.sites.books
        try:
            genesis = (books.join.join_response(archive) or {}).get("genesis")
            row = next((b for b in books.books(archive) if b.get("uuid") == book), None)
            ch = row.get("channel") if row else None
            channel = int(ch) if ch is not None and not isinstance(ch, bool) else None
        except Exception:  # noqa: BLE001 — unknown (or unreadable) coordinates refuse the timeline below, in words
            return None, None
        return genesis, channel

    def _current_kuri(self, site: Site, path: str) -> str:
        """The kuri of the record now at `path` (the anchored leaf's, or a staged change's), "" when unknown."""
        try:
            kind, kuri, act = self.sites._kind(self.sites._view(site), path)
        except Exception:  # noqa: BLE001 — a note is all this feeds; no answer is no note
            return ""
        if kind == "leaf":
            return kuri or ""
        if kind == "staged":
            return getattr(act, "content_kuri", "") or ""
        return ""

    def _timeline_target(self, archive: str, book: str, rec: dict, path: str) -> tuple:
        """(version path, pinned kuri or "") a timeline record references, in THIS book. Refused in words otherwise."""
        from .conversation import ConversationError, parse_uri
        edges = [e for e in (rec.get("graph") if isinstance(rec.get("graph"), list) else [])
                 if isinstance(e, dict) and e.get("predicate") == "rel:references"
                 and isinstance(e.get("yobj"), str) and e["yobj"].startswith("metarium://")]
        if not edges:
            raise JoinError(f"{path} references no version (a rel:references edge to a metarium:// address)")
        edges.sort(key=lambda e: not e["yobj"].split("#")[0].split("?")[0].endswith("/version.yobj"))
        try:
            uri = parse_uri(edges[0]["yobj"])
        except ConversationError as e:
            raise JoinError(f"{path} references a version by an address the room cannot read: {e}") from None
        genesis, channel = self._coords(archive, book)
        if genesis is None or channel is None:
            raise JoinError("the room does not know this book's chain and channel yet, so it cannot tell whether "
                            "the timeline's version is in it")
        if uri["genesis"].lower() != str(genesis).lower() or uri["channel"] != channel:
            raise JoinError(f"this timeline entry points at a version in another book (chain {uri['genesis'][:10]}…, "
                            f"channel {uri['channel']}); the room plays a version only from the book that holds "
                            "the timeline")
        return record_path(uri["path"]), uri.get("kuri") or ""

    def _session_for(self, site: Site, version_path: str, rec: dict) -> tuple:
        """(session path, versions) for a version, best effort: `…/<sid>/<YYYY>/<MM>/<DD>/<HH-MM>/version.yobj` sits
        five levels under its `<sid>/session.yobj`. ("", []) when there is no such session record."""
        segs = version_path.strip("/").split("/")
        if len(segs) < 6:
            return "", []
        sp = "/" + "/".join(segs[:-5] + ["session.yobj"])
        try:
            srec = self._record(site, sp)
        except JoinError:
            return "", []
        sid = rec.get("session_id")
        if srec.get("kind") != "session" or (sid and srec.get("session_id") and srec["session_id"] != sid):
            return "", []
        vers = session_versions(srec)
        return (sp, vers) if any(v["path"] == version_path for v in vers) else ("", [])

    # ------------------------------------------------------------------ resolving

    def open(self, archive: str, book: str, path: str, version: str = "") -> dict:
        """record path (+ optionally the version to play, a path from the session's list) → {site, reel}."""
        path = record_path(path)
        reader = Site(archive, book, "/", "", SITE_KIND)
        rec = self._record(reader, path)
        kind = rec["kind"]
        session_path, versions, pinned, note, target = "", [], "", "", ""
        if kind == "session":
            session_path, versions = path, session_versions(rec)
            want = None
            if version:
                vp = record_path(version)
                want = next((v for v in versions if v["path"] == vp), None)
                if want is None:
                    raise JoinError(f"{vp} is not one of this session's versions")
            vpath = (want or latest(versions))["path"]
        elif kind == "timeline":
            vpath, pinned = self._timeline_target(archive, book, rec, path)
            target = vpath
        else:
            vpath = path
        vrec = rec if vpath == path else self._record(reader, vpath)
        if vrec.get("kind") != "version":
            raise JoinError(f"{vpath} is not a version record (its kind is {vrec.get('kind')!r})")
        if kind != "session":
            session_path, versions = self._session_for(reader, vpath, vrec)
            if version and versions:          # the picker on a timeline's or a version's page names a sibling
                vp = record_path(version)
                if vp != vpath:
                    if not any(v["path"] == vp for v in versions):
                        raise JoinError(f"{vp} is not one of this session's versions")
                    vpath, vrec = vp, self._record(reader, vp)
                    if vrec.get("kind") != "version":
                        raise JoinError(f"{vp} is not a version record")
        if pinned and vpath == target:
            # the timeline pinned the version it saw (`#kuri`): it still plays the version as it is now, and says so
            # when that is not the one the entry was written against (not asked once the picker moves off it)
            now = self._current_kuri(reader, vpath)
            if now and _hex(now) != _hex(pinned):
                note = "this version changed since the timeline entry"
        folder = norm_folder(vpath.rsplit("/", 1)[0] or "/")
        if folder == "/":
            raise JoinError("a version lives in a folder of its own, not at the top of the book")
        site = Site(archive, book, folder, "", SITE_KIND)

        def exists(name: str) -> bool:
            got = self.sites.lookup(site, folder + name)
            return got is not None and got != "folder"

        entry = choose_entry(vrec, folder, exists)
        self.sites.registry.add(site)
        return {"site": site, "reel": {
            "kind": kind, "record": path,
            "label": _text(vrec.get("title"), 300) or _text(vrec.get("label"), 300) or _text(rec.get("title"), 300),
            "session_label": _text(rec.get("title"), 300) if kind == "session" else "",
            "summary": _text(vrec.get("description"), 2000) or _text(vrec.get("summary"), 2000),
            "at": _text(vrec.get("at"), 40),
            "version": vpath, "folder": folder, "entry": entry,
            "aspect": vrec.get("aspect") if vrec.get("aspect") in ASPECTS else "9:16",
            "duration": duration(vrec),
            "session": session_path, "versions": versions,
            "pinned_kuri": pinned, "note": note,
        }}
