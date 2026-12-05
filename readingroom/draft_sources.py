"""The readers a draft pulls from. Each returns a SNAPSHOT: [{rel, ref, size, mtime, kind, meta}], where `rel` is
the item's path inside the origin (mirrored under the origin's mount folder) and `ref` is how to reach its bytes
again at push time: a file path, a `metarium://…#kuri`, or an Apple Photos identifier. No reader copies bytes.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from typing import Optional

from .drafts import DraftError, kind_of

#: names a disk carries that are never a person's files
_SKIP = {".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems", ".DocumentRevisions-V100",
         "$RECYCLE.BIN", "System Volume Information", ".DS_Store", "Thumbs.db", "desktop.ini"}
PHOTOS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "photos")


def scan_folder(origin: dict) -> list:
    """Every file under a folder (an external disk too). Hidden and system entries are skipped; symlinks are
    not followed, so a link cannot pull in a folder outside the one the person chose."""
    root = origin["path"]
    if not os.path.isdir(root):
        raise DraftError(f"{root} is not there any more (is the disk mounted?)")
    out = []
    for d, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in _SKIP)
        for f in sorted(files):
            if f.startswith(".") or f in _SKIP:
                continue
            p = os.path.join(d, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not os.path.isfile(p) or os.path.islink(p):
                continue
            out.append({"rel": os.path.relpath(p, root).replace(os.sep, "/"), "ref": p, "size": st.st_size,
                        "mtime": int(st.st_mtime), "kind": kind_of(f), "meta": {}})
    return out


def scan_channel(origin: dict, browse, metarium) -> list:
    """Every record under a channel's sub-path, from the index listing (paged, recursive). `ref` pins each one
    to its leaf kuri, so a push copies exactly the version that was pulled."""
    from .conversation import format_uri
    from .drafts import parse_target
    if browse is None or metarium is None:
        raise DraftError("this room cannot read channels here (no archive services)")
    parts = parse_target(origin["uri"])
    try:
        where = metarium.locate(parts["genesis"], parts["channel"])
    except Exception as e:  # noqa: BLE001 - JoinError names the archive or key this room lacks
        raise DraftError(str(e)) from None
    base = "/" + parts["path"].strip("/")
    out, todo = [], [base]
    while todo:
        folder = todo.pop()
        cursor = None
        while True:
            try:
                # the index names a folder with its trailing slash ("/me/photos/"); without it the page is empty
                page = browse.list_folder(where["archive"], where["book"], folder.rstrip("/") + "/", cursor=cursor)
            except Exception as e:  # noqa: BLE001
                raise DraftError(f"reading {folder} on channel {parts['channel']}: {e}") from None
            for e in page.get("entries") or []:
                path = "/" + (e.get("path") or "").strip("/")     # the index may answer relative or with a /
                if path == folder:
                    continue
                if e.get("is_folder"):
                    todo.append(path)
                    continue
                rel = path[len(base):].lstrip("/") if base != "/" else path.lstrip("/")
                kuri = e.get("kuri")
                out.append({"rel": rel, "ref": format_uri(parts["genesis"], parts["channel"], path, kuri=kuri),
                            "size": e.get("size"), "mtime": None, "kind": kind_of(path),
                            "meta": {"ytype": e.get("ytype"), "archive": where["archive"], "book": where["book"],
                                     "path": path, "kuri": kuri}})
            cursor = page.get("next_cursor") or page.get("cursor")
            if not cursor:
                break
    out.sort(key=lambda r: r["rel"])
    return out


def _local(iso: str) -> dt.datetime:
    # Photos hands JXA the wall clock it shows; JXA read it in this Mac's zone. Undo that.
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def photos_dump(timeout: int = 600) -> dict:
    """Ask Photos for every item's id, time, location, filename and favourite (≈6 s for tens of thousands of items). macOS asks
    the person once to let the room control Photos."""
    r = subprocess.run(["osascript", "-l", "JavaScript", os.path.join(PHOTOS_DIR, "photos-dump.js")],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise DraftError("Photos did not answer: " + (r.stderr.strip()[-300:] or "no output") +
                         " (allow the app to control Photos in System Settings → Privacy → Automation)")
    return json.loads(r.stdout)


def scan_apple_photos(origin: dict, dump: Optional[dict] = None) -> list:
    """The Photos library as pointers, laid out by date: `YYYY-MM/DD/<filename>`. The pictures stay in iCloud
    Photos and on the phone; `ref` is the Photos identifier. `origin["dump_file"]` reads a saved dump instead
    of asking Photos (adoption, tests)."""
    if dump is None:
        if origin.get("dump_file"):
            with open(origin["dump_file"], encoding="utf-8") as f:
                dump = json.load(f)
        else:
            dump = photos_dump()
    out = []
    for x in dump.get("items") or []:
        name = x.get("f") or (x["id"].split("/")[0] + ".bin")
        lat, lon = (x.get("loc") or [None, None])[:2]
        if x.get("lt") or x.get("t"):
            # `lt` is the wall clock Photos shows, independent of where this Mac is today; a dump older than `lt`
            # only has UTC, read back in the zone the Mac is in now
            t = dt.datetime.fromisoformat(x["lt"]) if x.get("lt") else _local(x["t"])
            rel = f"{t:%Y-%m}/{t:%d}/{name}"
            taken = t.isoformat(timespec="seconds")
        else:
            rel, taken = f"undated/{name}", None
        out.append({"rel": rel, "ref": x["id"], "size": None, "mtime": None,
                    "kind": kind_of(name, photos=True),
                    "meta": {"taken_at": taken, "lat": lat, "lon": lon, "favourite": bool(x.get("fav")),
                             "photos_id": x["id"], "filename": name}})
    out.sort(key=lambda r: (r["meta"]["taken_at"] or "", r["rel"]))
    return out


_EXPORT_JS = """
function run(argv){
  const P = Application('Photos');
  const ids = $.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, null).js.trim().split('\\n');
  P.export(ids.map(i => P.mediaItems.byId(i)), {to: Path(argv[1]), usingOriginals: argv[2] === 'originals'});
  return 'ok';
}
"""


def export_photos(items: list, dest: str, *, originals: bool = True, batch: int = 6) -> dict:
    """Export Apple Photos items ({id, filename}) into `dest`; returns {id: exported file path}. A COPY: the
    picture stays in Photos. Photos fetches each original from iCloud first and an Apple Event gives up after
    two minutes, so items go in small batches with distinct names (each exported file maps back by its stem),
    and whatever a batch did not deliver is retried one at a time."""
    import tempfile
    os.makedirs(dest, exist_ok=True)
    js = os.path.join(dest, ".export.js")
    with open(js, "w", encoding="utf-8") as f:
        f.write(_EXPORT_JS)
    stem = lambda n: os.path.splitext(n)[0].lower()  # noqa: E731
    want = {x["id"]: x["filename"] for x in items}
    got: dict = {}

    def run(group: list) -> None:
        tmp = tempfile.mkdtemp(prefix="export-", dir=dest)
        ids = os.path.join(tmp, ".ids")
        with open(ids, "w", encoding="utf-8") as f:
            f.write("\n".join(group))
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        try:
            subprocess.run(["osascript", "-l", "JavaScript", js, ids, out, "originals" if originals else "current"],
                           check=True, capture_output=True, timeout=900)
        except subprocess.SubprocessError:
            pass                                    # what arrived is kept; the rest is retried alone
        files = os.listdir(out)
        for pid in group:
            name = want[pid]
            exact = [f for f in files if f.lower() == name.lower()]
            same = exact or [f for f in files if stem(f) == stem(name)]
            if same:
                final = os.path.join(dest, f"{pid.split('/')[0][:8].lower()}-{same[0]}")
                os.replace(os.path.join(out, same[0]), final)
                got[pid] = final

    batches: list = []
    for pid in want:
        for b in batches:
            if len(b) < batch and stem(want[pid]) not in {stem(want[x]) for x in b}:
                b.append(pid)
                break
        else:
            batches.append([pid])
    for b in batches:
        run(b)
    for pid in [p for p in want if p not in got]:
        run([pid])
    return got
