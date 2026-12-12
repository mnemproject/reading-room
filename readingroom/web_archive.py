"""Archived articles: one web article captured for internal research, filed under a date shard
(mnem-archivist docs/design/security-namespace-and-agent.md §3).

A capture lives in one folder:

    <area>/YYYY/MM/DD/<HHMM>-<slug>/
        page.html  page.png  page.pdf   a web page, as served, screenshotted and printed  ┐ from mnem-blog's
        content.<ext>                   anything that is not a page                         │ capture_refs.py
        source.json                     what the capture did (its own log)                  ┘
        article.yobj                    the archived_article record (ytype /ytypes/archived_article/)

The path, as the path authority approved it (skill path-authority):

    path:     <area>/YYYY/MM/DD/<HHMM>-<slug>/article.yobj   (area /articles in the kilai/security/archives book)
    holds:    one folder per captured article, its capture and its record
    growth:   a research agent, ~5-50 a day → ~2,000-18,000 a year
    scheme:   date shard to the day, leaf starts with the UTC time; a same-minute clash gets -2, -3 …
    widest:   one day's captures (≤ ~200 on the busiest day); YYYY ≤ 31 days, MM ≤ 12
    verdict:  APPROVED (CHANGED from <YYYY-MM>/<DD>: the room's date shards are YYYY/MM/DD everywhere)

The copy is for INTERNAL research only: the record says `use: internal-research` and `republish: false`, and
a page that robots.txt disallows for our user agent is never captured. The publisher keeps every right.

This module is pure: it computes paths, reads robots.txt through a fetch function it is given, fingerprints a
folder and builds and checks the record. It never stages and never pushes; `ops/archive-article.py` captures,
and the room's `ops/save-folder.py --stage-only` stages.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import unicodedata
import urllib.parse
import urllib.robotparser
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from .bookmark import TYPES_DIR, _wall_enums, type_doc

TYPE_NAME = "archived_article"
YTYPE = f"/ytypes/{TYPE_NAME}/"
TYPE_NAMES = (TYPE_NAME,)
RECORD_NAME = "article.yobj"
DEFAULT_AREA = "/articles"
USER_AGENT = "mnem-security-research"          # the token robots.txt rules are matched against
AGENTS = (USER_AGENT, "mnem-blog-capture")      # ours, and the one capture_refs.py already sends
CVE_RE = re.compile(r"\bCVE-(\d{4})-(\d{4,7})\b", re.I)
_AREA_RE = re.compile(r"^(/[a-z0-9][a-z0-9-]{0,62})+$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_ARTEFACT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
MAX_SLUG = 48


class ArchiveError(ValueError):
    pass


# ------------------------------------------------------------------ the path
def slug(url: str) -> str:
    """host + path, ASCII, lower case, hyphens: the same shape the room stores (no dots, so no `..`)."""
    p = urllib.parse.urlsplit(url)
    raw = f"{(p.hostname or 'x').removeprefix('www.')}-{urllib.parse.unquote(p.path)}"
    ascii_ = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", ascii_)[:MAX_SLUG]
    return s.strip("-") or "article"


def article_dir(at: datetime, url: str, *, area: str = DEFAULT_AREA, taken: Iterable[str] = ()) -> str:
    """`<area>/YYYY/MM/DD/<HHMM>-<slug>` for a capture at `at` (UTC). `taken`: folders already used (a re-run in
    the same minute of the same URL gets `-2`, `-3` …, never the earlier folder)."""
    area = "/" + area.strip("/")
    if not _AREA_RE.fullmatch(area):
        raise ArchiveError(f"area {area!r}: lower case letters, digits and hyphens, one or more /segments")
    if at.tzinfo is None:
        raise ArchiveError("the capture time must be timezone-aware (UTC)")
    at = at.astimezone(timezone.utc)
    base = f"{area}/{at:%Y/%m/%d}/{at:%H%M}-{slug(url)}"
    taken = set(taken)
    out, n = base, 1
    while out in taken:
        n += 1
        out = f"{base}-{n}"
    return out


# ------------------------------------------------------------------ robots.txt
def robots_verdict(url: str, fetch: Callable[[str], Optional[str]], *, agents: tuple = AGENTS) -> dict:
    """What robots.txt says for `url`. `fetch(robots_url)` returns its text, or None when there is none (a 404:
    everything allowed, as the robots standard says). A fetch that RAISES is a refusal: unknown is not yes. Allowed
    only when EVERY one of `agents` may fetch it (our research token and the capture script's own)."""
    p = urllib.parse.urlsplit(url)
    robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
    out = {"checked": True, "allowed": False, "robots_url": robots_url, "user_agent": " ".join(agents)}
    try:
        text = fetch(robots_url)
    except Exception as e:  # noqa: BLE001 — any failure to read is a no
        out["note"] = f"robots.txt could not be read ({str(e)[:120]}); not captured"
        return out
    if text is None:
        out.update(allowed=True, note="no robots.txt")
        return out
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(text.splitlines())
    out["allowed"] = all(rp.can_fetch(a, url) for a in agents)
    if not out["allowed"]:
        out["note"] = "disallowed by robots.txt; not captured"
    return out


# ------------------------------------------------------------------ the record
def cves_in(text: str) -> list[str]:
    return sorted({f"CVE-{y}-{n}" for y, n in CVE_RE.findall(text or "")})


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fingerprint(folder: Path) -> list[dict]:
    """Every regular file directly in `folder` except the record itself, sorted by name. A symlink or a
    subfolder is refused: the capture writes flat files only, so anything else is not ours."""
    out = []
    for p in sorted(Path(folder).iterdir(), key=lambda q: q.name):
        if p.name == RECORD_NAME:
            continue
        if p.is_symlink() or not p.is_file():
            raise ArchiveError(f"{p.name}: not a plain file; a capture folder holds plain files only")
        if not _ARTEFACT_RE.fullmatch(p.name):
            raise ArchiveError(f"{p.name}: not a clean file name")
        out.append({"name": p.name, "size": p.stat().st_size, "sha256": _sha256(p),
                    "mime_type": mimetypes.guess_type(p.name)[0] or "application/octet-stream"})
    return out


def _page_text(folder: Path) -> str:
    """The captured text the CVE scan reads: page.html, else a text content file. Bounded (8 MB)."""
    for name in ("page.html", "content.txt", "content.html", "content.md"):
        p = Path(folder) / name
        if p.is_file():
            with open(p, "rb") as f:
                return f.read(8 << 20).decode("utf-8", "replace")
    return ""


def clean_tags(tags: Iterable[str]) -> list[str]:
    tags = sorted({t.strip().lower() for t in tags if t.strip()})
    bad = [t for t in tags if not _TAG_RE.fullmatch(t)]
    if bad:
        raise ArchiveError(f"tags {bad}: lower case letters, digits and hyphens, at most 40")
    return tags


def build(folder: Path, source: dict, robots: dict, *, publisher_name: str = "", tags: Iterable[str] = (),
          archived_by: str = "", name: str = "") -> dict:
    """The archived_article record for a capture folder. `source` is capture_refs' source.json dict. `name`: the
    folder the capture will be filed as (`0930-example-com-a-b`), when it is built in a working folder first."""
    if not robots.get("checked") or not robots.get("allowed"):
        raise ArchiveError("robots.txt did not allow this capture; nothing is filed")
    folder = Path(folder)
    final = source.get("final_url") or source["url"]
    host = (urllib.parse.urlsplit(final).hostname or "").removeprefix("www.")
    tags = clean_tags(tags)
    artefacts = fingerprint(folder)
    if not any(a["name"] != "source.json" for a in artefacts):
        raise ArchiveError("the capture kept nothing (see source.json's `failed`); nothing to file")
    publisher = {"host": host}
    if publisher_name:
        publisher["name"] = publisher_name
    title = (source.get("title") or "").strip()
    rec = {
        "ytype": YTYPE, "ytype_label": "Archived article", "ytype_version": type_doc(TYPE_NAME)["$version"],
        "name": name or folder.name,      # the FINAL folder's name when the capture was made aside
        "label": title[:200] or host or folder.name,
        "description": f"Archived for internal research from {host}: {title[:200] or final}",
        "uuid": str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"{final}#{source.get('captured_at', '')}")),
        "graph": [],
        "source_url": source["url"], "final_url": final, "title": title, "publisher": publisher,
        "fetched_at": source["captured_at"], "content_type": source.get("content_type") or "",
        "artefacts": artefacts, "failed": dict(source.get("failed") or {}), "robots": dict(robots),
        "use": "internal-research", "republish": False, "tags": tags, "cves": cves_in(_page_text(folder)),
    }
    if archived_by:
        rec["archived_by"] = archived_by
    return check(rec, folder=folder)


def local_loader() -> Callable[[str], Optional[dict]]:
    from content import schema as S
    docs = {TYPE_NAME: type_doc(TYPE_NAME)}

    def load(name: str):
        short = str(name).strip("/").split("/")[-1]
        return docs.get(short) or S._load(name)
    return load


def check(record: dict, *, folder: Optional[Path] = None) -> dict:
    """Validate strictly against the shipped type, wall its x:enum, and hold the two promises (internal use, never
    republished). With `folder`, re-hash every artefact: the record names exactly the files beside it."""
    from content import schema as S
    if record.get("ytype") != YTYPE:
        raise ArchiveError(f"ytype must be {YTYPE}, not {record.get('ytype')!r}")
    load = local_loader()
    try:
        S.validate_yobj_strict(record, load=load)
    except Exception as e:  # noqa: BLE001 — the archivist's own error, passed on verbatim
        raise ArchiveError(str(e)) from None
    errs: list[str] = []
    _wall_enums(record, S.resolve_schema(YTYPE, load=load), "", errs)
    if record.get("republish") is not False or record.get("use") != "internal-research":
        errs.append("an archived article is for internal research only and is never republished")
    if not (record.get("robots") or {}).get("allowed"):
        errs.append("robots.txt did not allow this capture")
    names = [a["name"] for a in record.get("artefacts") or []]
    if len(set(names)) != len(names) or RECORD_NAME in names:
        errs.append("artefacts: a name twice, or the record itself listed")
    if record.get("cves") != sorted(set(record.get("cves") or [])):
        errs.append("cves: sorted, once each")
    if folder is not None and not errs:
        have = {a["name"]: a for a in fingerprint(Path(folder))}
        want = {a["name"]: a for a in record["artefacts"]}
        if set(have) != set(want):
            errs.append(f"artefacts differ from the folder: {sorted(set(have) ^ set(want))}")
        else:
            errs += [f"{n}: changed since capture" for n in want
                     if (have[n]["sha256"], have[n]["size"]) != (want[n]["sha256"], want[n]["size"])]
    if errs:
        raise ArchiveError("; ".join(errs))
    return record


def graph_items(book_dir: str, record: dict) -> list[dict]:
    """The edges that join an article to its files, as `POST …/graph/batch` items: the article `part:hasPart` each
    file's record, and each file's record `part:isPartOf` the article. Every staged item then has an edge, so a
    day's push needs no `--confirm-unlinked`. Record paths are the room's own (`staging.record_dest`)."""
    from .staging import record_dest
    article = f"{book_dir}/{RECORD_NAME}"
    files = [record_dest(book_dir, a["name"]) for a in record.get("artefacts") or []]
    return [{"path": article, "add_edges": [{"predicate": "part:hasPart", "target": f} for f in files]}] + \
        [{"path": f, "add_edges": [{"predicate": "part:isPartOf", "target": article}]} for f in files]


def write(folder: Path, record: dict) -> Path:
    out = Path(folder) / RECORD_NAME
    out.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return out


__all__ = ["AGENTS", "ArchiveError", "DEFAULT_AREA", "RECORD_NAME", "TYPES_DIR", "TYPE_NAMES", "USER_AGENT", "YTYPE",
           "article_dir", "build", "check", "clean_tags", "graph_items", "cves_in", "fingerprint", "robots_verdict", "slug", "write"]
