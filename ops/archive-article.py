#!/usr/bin/env python3
"""Archive one web article for internal research, into a local inbox laid out as the book's date shard
(readingroom/web_archive.py; mnem-archivist docs/design/security-namespace-and-agent.md §3).

    .venv/bin/python ops/archive-article.py URL --inbox ~/security-inbox [--tag csp --tag xss] [--publisher NAME]
    .venv/bin/python ops/archive-article.py URL --inbox ~/security-inbox --dry-run      # the path, robots, nothing written

It checks robots.txt first (our token `mnem-security-research` and the capture's `mnem-blog-capture` must both be
allowed; a site that can't be asked is a no), then captures the page with mnem-blog's `capture_refs.py` (HTML, a
screenshot, a PDF, source.json; public addresses only) into

    <inbox>/YYYY/MM/DD/<HHMM>-<slug>/        mirrored by save-folder under --to (default /articles)

and writes `article.yobj` (an archived_article record: hashes, publisher, tags, CVEs mentioned) beside it.

robots.txt is asked again, through capture_refs' `allow` hook, BEFORE any redirect hop or navigation to another
site is fetched. capture_refs must carry the DNS-pinning fix (`PINNED_DNS`), or this script refuses to run.

STAGING, ON REQUEST, AND NEVER A PUSH. With `--stage` (and --archive, --book, --target) it files the type into the
book (`POST …/archived-article-types`), runs `ops/save-folder.py --stage-only`, which stages through the running
room and SHOWS the batch, then joins each capture to its files (`POST …/graph/batch`: part:hasPart and
part:isPartOf), so the push needs no --confirm-unlinked. Pushing is the person's word: `save-folder.py <inbox> … --push`, run by them or on their
yes. This script has no push.

The copy is for internal research only and is never republished (the record says so, and the room's type refuses a
record that doesn't). Find capture_refs.py with --capture-script, $MNEM_ARCHIVIST_ROOT, or a sibling mnem-archivist
checkout.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from readingroom import web_archive as W  # noqa: E402

CAPTURE_REL = Path("skills/mnem-blog/scripts/capture_refs.py")


def find_capture_script(given: str | None) -> Path:
    cands = [Path(given)] if given else []
    if os.environ.get("MNEM_ARCHIVIST_ROOT"):
        cands.append(Path(os.environ["MNEM_ARCHIVIST_ROOT"]) / CAPTURE_REL)
    cands.append(ROOT.parent / "mnem-archivist" / CAPTURE_REL)
    for c in cands:
        if c.is_file():
            return c
    raise SystemExit("capture_refs.py not found: pass --capture-script, or set MNEM_ARCHIVIST_ROOT")


def load_capture(path: Path):
    spec = importlib.util.spec_from_file_location("capture_refs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not getattr(mod, "PINNED_DNS", False):
        raise SystemExit(f"{path} predates the DNS-pinning fix (mnem-archivist, capture_refs PINNED_DNS): update the "
                         "archivist checkout; a capture without it can be steered at this machine by DNS rebinding")
    if W.USER_AGENT not in mod.UA:                     # say who we are on every request the capture makes
        mod.UA = f"{mod.UA} {W.USER_AGENT}"
    return mod


def robots_fetcher(cap):
    """robots.txt through the capture's own public-only opener: a private address is refused like any page."""
    def fetch(url: str):
        why = cap.refuse_private(url)
        if why:
            raise RuntimeError(why)
        req = cap.urllib.request.Request(url, headers={"User-Agent": cap.UA})
        try:
            with cap._OPENER.open(req, timeout=cap.TIMEOUT) as r:
                return r.read(512 * 1024).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return None                            # no robots.txt: allowed, per the standard
            raise
    return fetch


def robots_gate(cap, first: dict):
    """`allow(url) -> reason` for capture_refs, asked BEFORE each redirect hop and navigation is fetched: robots.txt
    of that URL's site, once per site. `seen` keeps every verdict, for the record."""
    seen = {first["robots_url"]: first}

    def allow(url: str) -> str:
        p = urllib.parse.urlsplit(url)
        robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
        v = seen.get(robots_url)
        if v is None:
            v = seen[robots_url] = W.robots_verdict(url, robots_fetcher(cap))
        if not v["allowed"]:
            return f"robots.txt at {robots_url} does not allow it"
        return ""
    allow.seen = seen
    return allow


LINKED = ".archive-article-linked.json"


def link_staged(inbox: Path, area: str, api: str, headers: dict, post) -> list[str]:
    """Join every capture in the inbox to its files (`graph/batch`), once each: a ledger in the inbox remembers
    which folders are joined. Returns the folders joined now."""
    ledger_path = inbox / LINKED
    done = set(json.loads(ledger_path.read_text())) if ledger_path.is_file() else set()
    joined = []
    for rec_path in sorted(inbox.rglob(W.RECORD_NAME)):
        rel = rec_path.parent.relative_to(inbox)
        if any(part.startswith(".") for part in rel.parts):
            continue
        book_dir = f"{area}/{rel.as_posix()}"
        if book_dir in done:
            continue
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        r = post(f"{api}/graph/batch", data={"items": json.dumps(W.graph_items(book_dir, rec))}, headers=headers,
                 timeout=60)
        if r.status_code != 200:
            raise SystemExit(f"joining {book_dir} to its files failed: {r.status_code} {r.text[:300]}")
        done.add(book_dir)
        joined.append(book_dir)
        ledger_path.write_text(json.dumps(sorted(done), indent=1) + "\n", encoding="utf-8")
    return joined


def _origin(url: str) -> tuple:
    p = urllib.parse.urlsplit(url)
    return (p.scheme, (p.hostname or "").lower(), p.port)


def taken_dirs(inbox: Path, area: str, day_rel: str) -> set[str]:
    day = inbox / day_rel
    return {f"{area}/{day_rel}/{p.name}" for p in day.iterdir()} if day.is_dir() else set()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("--inbox", required=True, help="the local folder that mirrors --to in the book")
    ap.add_argument("--to", default=W.DEFAULT_AREA, help=f"the area in the book (default {W.DEFAULT_AREA})")
    ap.add_argument("--tag", action="append", default=[], help="a topic tag (repeat)")
    ap.add_argument("--publisher", default="", help="the publication's name, when known")
    ap.add_argument("--by", default="", help="who archives it: an address or handle (never a key)")
    ap.add_argument("--capture-script", default=None)
    ap.add_argument("--dry-run", action="store_true", help="show the path and what robots.txt says; write nothing")
    ap.add_argument("--stage", action="store_true", help="then stage through the running room (never pushes)")
    ap.add_argument("--archive"), ap.add_argument("--book")
    ap.add_argument("--target", help="the target card's fingerprint the person said yes to (X-Mnem-Target)")
    ap.add_argument("--room", default=os.environ.get("READING_ROOM_URL", "http://127.0.0.1:8377"))
    a = ap.parse_args(argv)
    if a.stage and not (a.archive and a.book and a.target):
        ap.error("--stage needs --archive, --book and --target (show the target card first and wait for yes)")

    try:
        tags = W.clean_tags(a.tag)                      # refused BEFORE anything is fetched or written
    except W.ArchiveError as e:
        ap.error(str(e))
    cap = load_capture(find_capture_script(a.capture_script))
    area = "/" + a.to.strip("/")
    inbox = Path(a.inbox).expanduser()
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    forecast = W.article_dir(now, a.url, area=area)     # the final folder is named from the capture's own time
    robots = W.robots_verdict(a.url, robots_fetcher(cap))
    print(f"path:    {forecast}/{W.RECORD_NAME}  (the minute is the capture's)\nrobots:  "
          f"{'allowed' if robots['allowed'] else 'NOT allowed'} ({robots.get('note') or robots['robots_url']})")
    if not robots["allowed"]:
        print("not captured: robots.txt did not allow it", file=sys.stderr)
        return 2
    if a.dry_run:
        return 0

    # CAPTURE ASIDE, in a dot folder save-folder never reads (it skips dot names at every level), and move it into
    # the shard only once its record is written. A failed or killed run therefore never leaves a record-less
    # capture where a later --stage would upload it.
    work = inbox / ".capturing" / uuid.uuid4().hex
    work.parent.mkdir(parents=True, exist_ok=True)
    try:
        allow = robots_gate(cap, robots)                # asked BEFORE each redirect hop or navigation is fetched
        src = cap.capture(a.url, str(work), allow=allow)
        final = src.get("final_url") or a.url
        if _origin(final) != _origin(a.url):            # a backstop: the final site must have said yes too
            second = allow.seen.get(f"{urllib.parse.urlsplit(final).scheme}://"
                                    f"{urllib.parse.urlsplit(final).netloc}/robots.txt")
            if not (second and second["allowed"]):
                print(f"not kept: redirected to {final}, whose robots.txt was not asked or said no", file=sys.stderr)
                return 2
            robots = dict(second, note=f"allowed at {robots['robots_url']} and, before the redirect was followed, "
                                       f"at {second['robots_url']}")
        if any("robots.txt" in str(v) for v in (src.get("failed") or {}).values()):
            print(f"not kept: {src['failed']}", file=sys.stderr)
            return 2
        at = datetime.strptime(src["captured_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        day_rel = f"{at:%Y/%m/%d}"
        book_dir = W.article_dir(at, a.url, area=area, taken=taken_dirs(inbox, area, day_rel))
        local = inbox / book_dir[len(area) + 1:]
        rec = W.build(work, src, robots, publisher_name=a.publisher, tags=tags, archived_by=a.by,
                      name=local.name)
        W.write(work, rec)
        local.parent.mkdir(parents=True, exist_ok=True)
        os.rename(work, local)
    except W.ArchiveError as e:
        print(f"archive-article: {e}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(str(work) + ".tmp", ignore_errors=True)
    print(f"wrote:   {book_dir}/{W.RECORD_NAME}\nlocal:   {local}\n         {len(rec['artefacts'])} file(s), CVEs "
          f"{rec['cves'] or 'none'}" + (f", failed {sorted(rec['failed'])}" if rec["failed"] else ""))

    if not a.stage:
        print(f"next:    show the target card, then\n         .venv/bin/python ops/archive-article.py … --stage "
              f"--archive <a> --book <uuid> --target <fp>   (stages; the push stays the person's)")
        return 0
    import httpx
    api = f"{a.room.rstrip('/')}/api/archives/{a.archive}/books/{a.book}"
    r = httpx.post(f"{api}/archived-article-types", headers={"Origin": a.room.rstrip("/"), "X-Mnem-Target": a.target},
                   timeout=60)
    if r.status_code != 200:
        print(f"filing the type failed: {r.status_code} {r.text[:300]}", file=sys.stderr)
        return 1
    print(f"types:   {json.dumps(r.json().get('staged'))}")
    cmd = [sys.executable, str(ROOT / "ops" / "save-folder.py"), str(inbox), "--archive", a.archive, "--book", a.book,
           "--to", area, "--room", a.room, "--target", a.target, "--stage-only"]
    rc = subprocess.call(cmd)
    if rc == 0:
        joined = link_staged(inbox, area, api, {"Origin": a.room.rstrip("/"), "X-Mnem-Target": a.target}, httpx.post)
        print(f"edges:   {len(joined)} capture(s) joined to their files (part:hasPart / part:isPartOf)")
        print("staged. Show the batch to the person; push only on their word:\n"
              f"  .venv/bin/python ops/save-folder.py {inbox} --archive {a.archive} --book {a.book} --push "
              f"--target {a.target} -m \"<their message>\"")
    return rc


if __name__ == "__main__":
    sys.exit(main())
