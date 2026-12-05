"""The digest: a short reel cut from the videos in a book, played straight from the archive.

A digest is a CUT LIST, never a new video: `(video, start second, end second)` rows that the page plays
one after another from the archived media by ranged reads. Nothing is re-encoded and nothing is written.

The cuts come from the subtitle cues. Each video gets an equal share of the requested length; the share
is split into clips of about `CLIP` seconds, placed evenly across the video and snapped to the cue that
starts there, so a clip opens on a sentence and carries its text. A video with no subtitles still gets
evenly placed clips, marked as having no text.

Which videos: every `/ytypes/video/` record under `folder`, optionally only those whose path carries a
date (`…/YYYY-MM/DD/…`) on or after `since` — "what was collected since I last looked".
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

from .session import JoinError

CLIP = 12.0                  # target seconds per clip
MIN_SHARE = 6.0              # no video gets less than this, however many there are
EDGE = 0.05                  # skip the first and last 5% (titles, end cards)
LENGTHS = (60, 300)          # the lengths the page offers; any 10..1800 is accepted

_VTT_REC = re.compile(r"^(?P<stem>.+)\.(?P<lang>[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.vtt\.yobj$")
_VIDEO_REC = re.compile(r"^(?P<stem>.+)\.[A-Za-z0-9]+\.yobj$")
_DATE = re.compile(r"/(\d{4})-(\d{2})/(\d{2})(?:/|$)")
_TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
_TAG = re.compile(r"<[^>]+>")
_YPATH_HASH = re.compile(r"/([0-9a-f]{64})\.ydata$")


@dataclass
class Cue:
    start: float
    end: float
    text: str


@dataclass
class Video:
    path: str                          # the record's tree path
    stem: str
    title: str
    date: Optional[str]                # YYYY-MM-DD from the path, if it has one
    duration: float
    media_kuri: str
    mime: str
    lang: Optional[str] = None         # the subtitle language the cuts' text came from
    langs: list = field(default_factory=list)
    cues: list = field(default_factory=list)
    folder: str = "/"
    license: Optional[str] = None      # the folder's license.md text, as filed with the bookmark
    license_path: Optional[str] = None


def _ts(s: str) -> float:
    m = _TS.search(s)
    if not m:
        raise ValueError(s)
    h, mi, se, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(ms.ljust(3, "0")) / 1000


def parse_vtt(text: str) -> list:
    """WebVTT (or SRT) cues → [Cue], in file order. Styling tags are dropped; empty cues are skipped.
    A rolling auto-caption repeats lines across cues; consecutive duplicate lines are collapsed."""
    cues, last = [], ""
    for block in re.split(r"\r?\n\r?\n+", text.replace("﻿", "")):
        lines = [ln for ln in block.strip().splitlines() if ln.strip()]
        for i, ln in enumerate(lines):
            if "-->" in ln:
                a, _, b = ln.partition("-->")
                try:
                    start, end = _ts(a), _ts(b)
                except ValueError:
                    break
                body = [_TAG.sub("", x).strip() for x in lines[i + 1:]]
                body = [x for x in body if x and x != last]
                if body:
                    last = body[-1]
                    cues.append(Cue(start, end, " ".join(body)))
                break
    return cues


def plan(videos: list, seconds: float) -> list:
    """The cut list for `seconds` of digest over `videos` (in order). Pure: no I/O.

    Each video gets `seconds / n` (at least MIN_SHARE), split into round(share / CLIP) clips (at least 1)
    of share/k seconds each, anchored evenly across the middle of the video. With cues, a clip starts on
    the first cue at or after its anchor and runs over whole cues until it reaches its length (never past
    1.5× it, never past the next clip's anchor); without cues it is a plain [anchor, anchor + length]."""
    playable = [v for v in videos if v.duration and v.duration > 1]
    if not playable:
        return []
    share = max(MIN_SHARE, float(seconds) / len(playable))
    cuts = []
    for v in playable:
        share_v = min(share, v.duration)
        k = max(1, round(share_v / CLIP))
        length = share_v / k
        lo, hi = v.duration * EDGE, v.duration * (1 - EDGE)
        if hi - lo < length:
            lo, hi = 0.0, v.duration
        span = max(0.0, hi - lo - length)
        anchors = [lo + span * (i + 0.5) / k for i in range(k)]
        for i, a in enumerate(anchors):
            limit = anchors[i + 1] if i + 1 < k else v.duration
            cut = _cut_on_cues(v, a, length, limit) if v.cues else None
            if cut is None:
                end = min(a + length, v.duration)
                cut = {"start": round(a, 2), "end": round(end, 2), "text": ""}
            cuts.append({"video": v.path, "folder": v.folder, "title": v.title, "media_kuri": v.media_kuri,
                         "mime": v.mime, "license": v.license,
                         "lang": v.lang if cut["text"] else None, **cut})
    return cuts


def _cut_on_cues(v: Video, anchor: float, length: float, limit: float) -> Optional[dict]:
    first = next((i for i, c in enumerate(v.cues) if c.start >= anchor), None)
    if first is None or v.cues[first].start >= limit:
        return None
    start = v.cues[first].start
    texts, end = [], start
    for c in v.cues[first:]:
        if c.start >= limit or c.end - start > length * 1.5:
            break
        texts.append(c.text)
        end = c.end
        if end - start >= length:
            break
    if end - start < 1:
        end = min(start + length, v.duration)
    return {"start": round(start, 2), "end": round(end, 2), "text": " ".join(texts)}


def _date_of(path: str) -> Optional[str]:
    m = _DATE.search(path)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def _kuri_of(ypath: str) -> Optional[str]:
    m = _YPATH_HASH.search(ypath or "")
    return f"blake3://{m.group(1)}" if m else None


class DigestService:
    def __init__(self, browse):
        self.browse = browse

    # ---- reading the book ------------------------------------------------------------------------------
    def _entries(self, archive: str, book: str, folder: str) -> list:
        out, cursor = [], None
        while True:
            page = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=200)
            out += [e for e in page.get("entries", []) if e.get("path") != folder]
            cursor = page.get("next_cursor")
            if not cursor:
                return out

    def _walk(self, archive: str, book: str, folder: str, since: Optional[str]):
        """(folder, its entries) for every folder under `folder` that may hold videos on/after `since`."""
        stack = [folder]
        while stack:
            f = stack.pop()
            d = _date_of(f + "/")
            if since and d and d < since:
                continue
            entries = self._entries(archive, book, f)
            yield f, entries
            stack += sorted((e["path"] for e in entries if e.get("is_folder")), reverse=True)

    def _bytes(self, archive: str, book: str, kuri: str) -> bytes:
        data, _ = self.browse.read_kuri_bytes(archive, book, kuri)
        if not isinstance(data, (bytes, bytearray)):
            raise JoinError("a subtitle or oEmbed file is too large to read in one piece")
        return bytes(data)

    def _record(self, archive: str, book: str, entry: dict) -> dict:
        return self.browse.read_record(archive, book, entry["path"], entry.get("kuri"))

    def videos(self, archive: str, book: str, folder: str = "/", since: str = "",
               prefer: tuple = ("en",)) -> list:
        since = since.strip() or None
        if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            raise JoinError("since must be a date, YYYY-MM-DD")
        found = []
        seen: dict = {}                    # folder → its leaves by name; a parent is always walked first
        for f, entries in self._walk(archive, book, folder or "/", since):
            by_name = {e["path"].rsplit("/", 1)[-1]: e for e in entries if not e.get("is_folder")}
            seen[f] = by_name
            for name, e in by_name.items():
                if e.get("ytype") != "/ytypes/video/":
                    continue
                date = _date_of(e["path"])
                if since and date and date < since:
                    continue
                rec = self._record(archive, book, e)
                src = rec.get("source") or {}
                kuri = _kuri_of(src.get("ypath", ""))
                if not kuri:
                    continue
                m = _VIDEO_REC.match(name)
                stem = m.group("stem") if m else name
                subs = {}
                for n2, e2 in by_name.items():
                    mm = _VTT_REC.match(n2)
                    if mm and mm.group("stem") == stem:
                        subs[mm.group("lang")] = e2
                v = Video(path=e["path"], stem=stem, title=self._title(archive, book, by_name, rec, stem),
                          date=date, duration=float(rec.get("duration") or 0), media_kuri=kuri,
                          mime=src.get("mime_type") or "video/mp4", langs=sorted(subs), folder=f)
                v.license, v.license_path = self._license(archive, book, by_name)
                if v.license is None:          # the bookmark shape: media under content/, licence in bookmark.yobj
                    parent = f.rsplit("/", 1)[0] or "/"
                    for names in (by_name, seen.get(parent) if f.endswith("/content") else None):
                        if names and "bookmark.yobj" in names:
                            v.license, v.license_path = self._bookmark_licence(archive, book, names["bookmark.yobj"])
                            break
                lang = next((p for p in prefer if p in subs), None) or (sorted(subs)[0] if subs else None)
                if lang:
                    try:
                        srec = self._record(archive, book, subs[lang])
                        skuri = _kuri_of((srec.get("source") or {}).get("ypath", ""))
                        if skuri:
                            v.cues = parse_vtt(self._bytes(archive, book, skuri).decode("utf-8", "replace"))
                            v.lang = lang if v.cues else None
                    except (JoinError, ValueError):
                        v.cues = []
                found.append(v)
        found.sort(key=lambda v: (v.date or "", v.path))
        return found

    LICENSE_MAX = 4000

    def _license(self, archive, book, by_name) -> tuple:
        """The licence filed beside the video (`license.md`), so a digest never shows a clip without the
        terms it came with. (None, None) when the folder has none — the page says so rather than hiding it."""
        e = by_name.get("license.md.yobj")
        if not e:
            return None, None
        try:
            rec = self._record(archive, book, e)
            k = _kuri_of((rec.get("source") or {}).get("ypath", ""))
            if not k:
                return None, e["path"]
            text = self._bytes(archive, book, k).decode("utf-8", "replace").strip()
            if len(text) > self.LICENSE_MAX:
                text = text[: self.LICENSE_MAX] + "\n…"
            return text, e["path"]
        except (JoinError, ValueError):
            return None, e["path"]

    def _bookmark_licence(self, archive, book, entry) -> tuple:
        """A bookmark record's `licence` object, written out as the lines a reader needs."""
        try:
            lic = (self._record(archive, book, entry) or {}).get("licence") or {}
        except JoinError:
            return None, entry["path"]
        if not lic:
            return None, entry["path"]
        lines = [f"Source licence: {lic.get('source_licence', '?')}", f"Tier: {lic.get('tier', '?')}",
                 "Not distributable" if lic.get("non_distributable") else "Distributable"]
        if lic.get("notes"):
            lines.append(str(lic["notes"]))
        return "\n".join(lines), entry["path"]

    def _title(self, archive, book, by_name, rec, stem) -> str:
        """oEmbed's title when the folder has one (a YouTube bookmark does); else the record's label."""
        e = by_name.get("oembed.json.yobj")
        if e:
            try:
                orec = self._record(archive, book, e)
                okuri = _kuri_of((orec.get("source") or {}).get("ypath", ""))
                if okuri:
                    t = json.loads(self._bytes(archive, book, okuri)).get("title")
                    if t:
                        return str(t)
            except (JoinError, ValueError):
                pass
        return str(rec.get("label") or rec.get("title") or stem)

    # ---- the digest ------------------------------------------------------------------------------------
    def digest(self, archive: str, book: str, seconds: int = 60, folder: str = "/", since: str = "") -> dict:
        if not 10 <= int(seconds) <= 1800:
            raise JoinError("a digest is 10 to 1800 seconds long")
        vids = self.videos(archive, book, folder, since)
        cuts = plan(vids, seconds)
        return {
            "book": book, "folder": folder or "/", "since": since or None, "seconds": int(seconds),
            "length": round(sum(c["end"] - c["start"] for c in cuts), 1),
            "videos": [{"path": v.path, "title": v.title, "date": v.date, "duration": v.duration,
                        "media_kuri": v.media_kuri, "mime": v.mime, "subtitles": v.langs,
                        "cue_lang": v.lang, "cues": len(v.cues), "folder": v.folder,
                        "license": v.license, "license_path": v.license_path} for v in vids],
            "cuts": cuts,
        }
