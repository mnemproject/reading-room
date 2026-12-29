"""The making record: what went into a project, written down while it is made (docs/making-record.md).

A MAKING is one project folder on this computer plus the list of works used in it. Three things can happen to a work:

    looked at    it was opened. Kept on this computer only, never saved to a book.
    in it        it is part of the project (the song in the film).
    made with    a tool or a skill the project was made with.

`use()` is the one step that puts a work into the project: it asks the license, writes the entry, and only then copies
the ORIGINAL's bytes into the folder. A refused license leaves no copy and no entry. `check()` compares the folder's
files with every work that was opened through the room while the making was open, and names a match that is not on the
list. `save()` stages the record in the maker's own book; it refuses while a match is unanswered or a copy unfinished.

What it cannot see: a file read from the disk by another program, an edited copy (only identical bytes match), and
anything that never passed through this room. The page and the record say so.

Every license answer is `ShareLinkService.decide`, so the original, its license, its licensor's authorship and the
grants are read exactly as "Save to my mnembyte" reads them. The one addition is the maker's OWN work: the room never
concludes that by itself. The maker says so (`mine`), the entry is marked `stated`, and the room refuses the statement when
anything on the record contradicts it (`_not_mine`).

State: `<data dir>/making/<id>.json`, one file per making, readable by its owner only. Saved records go to
`/making/YYYY/MM/DD/<HHMM>-<slug>-<6hex>.yobj` (path-authority approval in docs/making-record.md).
"""
from __future__ import annotations

import errno
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import licenses as L
from . import media_lists as ML
from .session import JoinError

TYPE_NAME = "making"
YTYPE = "/ytypes/making/"
ROOT = "/making"
KINDS = ("in", "with")
#: what a work's license must allow before the room copies it into a project
NEEDS = {"in": ("save", "derive"), "with": ("save",)}
EDGE = {"in": "part:hasComponent", "with": "rel:dependsOn"}
#: records that stand for somebody else's page or video: filing one never makes it the filer's own work
OUTSIDE_TYPES = ("bookmark", "archived_article")
#: fields that say a record came from somewhere else, or that somebody set terms on it
ORIGIN_FIELDS = ("copy_of", "source_url", "url", "final_url", "original_url", "origin", "license_ref", "license", "licence")
#: names a coding tool would load by itself: a stranger's file never lands under one
TOOL_NAMES = frozenset({"claude.md", "claude.local.md", "agents.md", "gemini.md", "conftest.py", "sitecustomize.py"})
MAX_SEEN = 2000              # works and files remembered as opened, per making
MAX_FILES = 20_000           # files looked at in one project folder
SKIP_DIRS = frozenset({"node_modules", "__pycache__"})

_ID = re.compile(r"[0-9]{8}-[0-9]{4}-[0-9a-f]{6}")
_HEX = re.compile(r"/([0-9a-f]{64})\.[a-z0-9]+$", re.I)
_KURI = re.compile(r"blake3://[0-9a-f]{64}")


class MakingError(JoinError):
    """A step the making record refuses. The message says why, and what was left untouched."""

    def __init__(self, message: str, status: int = 409, **extra: Any):
        super().__init__(message)
        self.status, self.extra = status, extra


def type_doc() -> dict:
    return json.loads((Path(__file__).parent / "types" / f"{TYPE_NAME}.ytype").read_text(encoding="utf-8"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any, what: str, limit: int, required: bool = True) -> str:
    s = " ".join(str(value or "").split())
    if not s and required:
        raise MakingError(f"say {what}", 400)
    if len(s) > limit:
        raise MakingError(f"{what} is at most {limit} characters", 400)
    return s


def _slug(title: str) -> str:
    """A title in letters that make no path (夜の電車, இரவு) still names a project."""
    try:
        return ML.slug(title)
    except JoinError:
        return "project"


def record_path(m: dict) -> str:
    d, hm, tail = m["id"].split("-")
    return f"{ROOT}/{d[:4]}/{d[4:6]}/{d[6:]}/{hm}-{_slug(m['title'])}-{tail}.yobj"


def _files_of(rec: dict) -> list:
    """The stored files a record names, by address: a media item's `files`, or an uploaded file's `source`. An address
    that is not one is returned as "" (a record is somebody else's input), so a use of it is refused."""
    def ok(k: Any) -> str:
        return k if isinstance(k, str) and _KURI.fullmatch(k) else ""
    if isinstance(rec.get("files"), list):
        return [{"kuri": ok(f.get("kuri")), "name": _with_ending(str(f.get("name") or ""), f.get("mime_type"))}
                for f in rec["files"] if isinstance(f, dict)]
    src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
    kuri = ok(src.get("kuri"))
    if not kuri:
        hit = _HEX.search(str(src.get("ypath") or ""))
        kuri = f"blake3://{hit[1].lower()}" if hit else ""
    names = [str(src.get("file_name") or ""), str(rec.get("label") or ""), str(rec.get("name") or "")]
    name = next((n for n in names if os.path.splitext(n)[1]), next((n for n in names if n), ""))
    return [{"kuri": kuri, "name": _with_ending(name, src.get("mime_type"))}] if kuri else []


def _with_ending(name: str, mime: Any) -> str:
    """A name an app can open: a renamed upload ("Interview with Dr. Rao") gets its type's ending back."""
    if not name or mimetypes.guess_type(name)[0] or not isinstance(mime, str):
        return name
    return name + (mimetypes.guess_extension(mime) or "")


def _safe_name(name: str, fallback: str) -> str:
    """A plain file name: no folders, no hidden files, nothing a shell or Finder treats specially."""
    base = re.split(r"[/\\]", name or "")[-1]
    base = "".join(c for c in base if c.isprintable() and c not in ':*?"<>|').strip(" .")
    stem, ext = os.path.splitext(base)
    if len(ext.encode()) > 16:
        stem, ext = (base[:60], "")
    while len((stem + ext).encode()) > 180 and stem:
        stem = stem[:-1]
    name = (stem + ext).strip(" .") or fallback
    return f"copied-{name}" if name.casefold() in TOOL_NAMES else name


def _ancestors(p: str) -> set:
    """(device, inode) of a folder and every folder above it: how the disk itself tells folders apart, so letter case
    and links make no difference."""
    out = set()
    for q in (Path(p), *Path(p).parents):
        try:
            st = os.stat(q)
        except OSError:
            continue
        out.add((st.st_dev, st.st_ino))
    return out


def _same_folder(a: Any, b: str) -> bool:
    try:
        return a == b or os.path.samefile(a, b)
    except (OSError, TypeError):
        return False


def _same_or_inside(inner: str, outer: str) -> bool:
    try:
        st = os.stat(outer)
    except OSError:                                  # not there: only its name can be compared
        a, b = inner.casefold(), outer.casefold()
        return a == b or a.startswith(b + os.sep)
    return (st.st_dev, st.st_ino) in _ancestors(inner)


class MakingService:
    def __init__(self, data_dir: str, shares, off_limits: Callable[[], list]):
        self.dir = os.path.join(os.path.realpath(os.path.expanduser(data_dir)), "making")
        self.shares, self._off_limits = shares, off_limits
        self._lock = threading.RLock()
        self._digests: dict = {}
        self._open: Optional[set] = None            # ids of open makings, so an idle room pays nothing per file served

    # ---------------------------------------------------------------- the state file
    def _file(self, mid: str) -> str:
        if not isinstance(mid, str) or not _ID.fullmatch(mid):
            raise MakingError("there is no such making", 404)
        return os.path.join(self.dir, mid + ".json")

    def _read(self, mid: str) -> dict:
        try:
            with open(self._file(mid), encoding="utf-8") as f:
                m = json.load(f)
            if not isinstance(m, dict) or m.get("id") != mid or not isinstance(m.get("uses"), list):
                raise ValueError(mid)
            return m
        except FileNotFoundError:
            raise MakingError("there is no such making", 404) from None
        except ValueError:
            raise MakingError(f"the record of making {mid} is damaged; nothing was changed") from None

    def _write(self, m: dict) -> None:
        from content.keyring import atomic_write_text
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        atomic_write_text(self._file(m["id"]), json.dumps(m, indent=1, ensure_ascii=False), mode=0o600)

    def _all(self) -> list:
        out = []
        for n in sorted(os.listdir(self.dir), reverse=True) if os.path.isdir(self.dir) else []:
            if _ID.fullmatch(n[:-5]) and n.endswith(".json"):
                try:
                    out.append(self._read(n[:-5]))
                except MakingError as e:
                    out.append({"id": n[:-5], "title": "(damaged)", "error": str(e), "uses": [], "closed_at": ""})
        return out

    def _folder(self, folder: str) -> str:
        raw = os.path.expanduser(str(folder or "").strip())
        if not raw or not os.path.isabs(raw):
            raise MakingError("give the project folder's full path", 400)
        p = os.path.realpath(raw)
        if not os.path.isdir(p):
            raise MakingError(f"{p} is not a folder on this computer", 400)
        home = os.path.realpath(os.path.expanduser("~"))
        if _same_or_inside(home, p) or p == "/Volumes" or p.startswith("/System/"):   # /System/Volumes/Data is the disk
            raise MakingError("choose a folder for this project alone, not your whole home folder or disk", 400)
        if any(part.startswith(".") for part in Path(p).parts[1:]):
            raise MakingError(f"{p} is in a hidden folder; choose an ordinary one", 400)
        for off in self._off_limits():
            if _same_or_inside(p, off) or _same_or_inside(off, p):
                raise MakingError(f"{p} holds, or is inside, a folder that keeps keys or the room's own data", 400)
        return p

    # ---------------------------------------------------------------- start, list, end
    def start(self, title: str, folder: str, *, for_sale: bool = False) -> dict:
        title = _text(title, "what you are making", 120)
        folder, at = self._folder(folder), _now()
        with self._lock:
            for m in self._all():
                if _same_folder(m.get("folder"), folder) and not m.get("closed_at"):
                    raise MakingError(f"“{m['title']}” is already open on that folder", making=m["id"])
            m = {"id": f"{at:%Y%m%d-%H%M}-{secrets.token_hex(3)}", "title": title, "folder": folder,
                 "for_sale": bool(for_sale), "started_at": _iso(at), "closed_at": "", "uuid": str(_uuid.uuid4()),
                 "uses": [], "looked": [], "served": [], "set_aside": [], "saved": None}
            self._write(m)
            self._open = None
        return self.get(m["id"])

    def list(self) -> list:
        return [{"id": m["id"], "title": m["title"], "folder": m.get("folder", ""), "started_at": m.get("started_at", ""),
                 "closed_at": m.get("closed_at") or "", "saved": m.get("saved"), "error": m.get("error", ""),
                 "in": sum(u["kind"] == "in" and not u.get("removed") for u in m["uses"]),
                 "with": sum(u["kind"] == "with" and not u.get("removed") for u in m["uses"])} for m in self._all()]

    def get(self, mid: str) -> dict:
        m = self._read(mid)
        return {**{k: v for k, v in m.items() if k != "served"}, "opened_files": len(m.get("served") or []),
                "path": record_path(m), "uses": [{**u, "problem": self._problem(u, m["for_sale"])} for u in m["uses"]]}

    @staticmethod
    def _problem(u: dict, for_sale: bool) -> str:
        """In words, what the license answer in this entry does not cover; "" when it covers the use."""
        if u.get("removed"):
            return ""
        if u.get("state") == "copying":
            return "the copy did not finish: take it off the list, then use it again"
        if u.get("how") == "outside":
            return "" if u.get("license") else "nobody has checked what this work allows"
        rights = u.get("rights") or {}
        need = NEEDS[u["kind"]] + (("commercial",) if for_sale and u["kind"] == "in" else ())
        missing = [r for r in need if not (rights.get(r) or {}).get("allowed")]
        if missing == ["commercial"]:
            return "you may use it, but not in something you sell"
        return f"its license does not allow: {', '.join(missing)}" if missing else ""

    def _editable(self, mid: str) -> dict:
        m = self._read(mid)
        if m.get("closed_at"):
            raise MakingError("this making is closed; reopen it to change it")
        return m

    def settings(self, mid: str, *, for_sale: Optional[bool] = None, closed: Optional[bool] = None) -> dict:
        with self._lock:
            m = self._read(mid)
            if for_sale is not None:
                m["for_sale"] = bool(for_sale)
            if closed is not None:
                if not closed and any(o["id"] != mid and _same_folder(o.get("folder"), m["folder"]) and not o.get("closed_at")
                                      for o in self._all()):
                    raise MakingError("another making is open on that folder")
                m["closed_at"] = _iso(_now()) if closed else ""
                self._open = None
            self._write(m)
        return self.get(mid)

    # ---------------------------------------------------------------- one work, and what may be done with it
    def _place(self, archive: str, book: str, path: str, uri: str) -> tuple:
        if uri:
            where = self.shares._where(uri)
            if where is None:
                raise MakingError("that link is not in a book this room can read", 404)
            return where
        if not (archive and book and str(path).startswith("/")):
            raise MakingError("name the work: its metarium:// link, or archive, book and path", 400)
        if "//" in path or any(part in (".", "..") for part in path.split("/")):
            raise MakingError("that is not a path in a book", 400)
        return archive, book, path

    def _not_mine(self, rec: Optional[dict], where: Optional[tuple], identity: str, files: bool = True) -> str:
        """Why the maker may NOT say this record is their own work, or "" when nothing on it contradicts them. Being
        the signer is not enough: a saved copy, a re-sealed record and a wrapped file are signed by whoever filed them."""
        from .share_links import SAVED_ROOT
        if not rec or not where or not identity:
            return "the original cannot be read here"
        if str(where[2]).startswith(SAVED_ROOT):
            return "it is a copy you saved from somebody else"
        if any(rec.get(k) for k in ORIGIN_FIELDS) or L._flag(rec.get("non_distributable")):
            return "the record names a license or where it came from"
        kind = ML.type_name(rec.get("ytype"))
        if any(t in kind for t in OUTSIDE_TYPES):
            return "the record is a bookmark of somebody's page"
        src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
        if any(src.get(k) for k in ("url", "uri", "original_url", "final_url", "source_url")):
            return "the record says where its file came from"
        if any(isinstance(g, dict) and g.get("predicate") in ("identity:replicates", "axiom:derivedFrom")
               for g in rec.get("graph") or []):
            return "the record says it was copied from another one"
        if self.shares.writer(*where) != identity:
            return "you did not file it"
        for f in (rec.get("files") or []) if files else []:
            p = f.get("path") if isinstance(f, dict) else ""
            if not isinstance(p, str) or not p.startswith("/"):
                return "one of its files names no record, so who filed it is unknown"
            try:
                inner = self.shares.pushed(where[0], where[1], p)
            except JoinError:
                inner = None
            why = self._not_mine(inner if isinstance(inner, dict) else None, (where[0], where[1], p), identity, files=False)
            if not why and (not f.get("kuri") or [x["kuri"] for x in _files_of(inner)] != [f["kuri"]]):
                why = "its record is about another file"
            if why:
                return f"its file {p.rsplit('/', 1)[-1]}: {why}"
        return ""

    def _grant_books(self, archive: str) -> tuple:
        """The maker's own private book on the work's archive: where a license they were given is kept. Only that one:
        a grant names the maker's address there, and asking every archive would make each look wait for all of them."""
        try:
            pb = self.shares.books.principal_book(archive)
        except JoinError:
            pb = None
        return ((archive, pb["book"]),) if pb else ()

    def _answer(self, archive: str, book: str, path: str, mine: bool = False) -> dict:
        """The work at a place, and what the maker may do with it now, right by right. `mine` is the maker saying that
        it is their own work."""
        s = self.shares
        rec = s.pushed(archive, book, path)
        if not isinstance(rec, dict):
            raise MakingError(f"{path} is not a record in that book (only what is pushed counts)", 404)
        identity = s.books.join.address(archive) or ""
        rights, ctx, cache, grant_books = {}, {}, {}, self._grant_books(archive)
        for r in L.RIGHTS:
            d, ctx = s.decide(identity, r, archive, book, path, rec, grant_books=grant_books, grant_cache=cache, deep=True)
            rights[r] = {"allowed": bool(d), "by": d.by, "reason": d.reason}
        original, where = ctx.get("original"), ctx.get("where")
        # asked only when it matters: it reads the record of every file
        needed = mine or not all(rights[x]["allowed"] for x in ("save", "derive", "commercial"))
        not_mine = self._not_mine(original, where, identity) if needed else "its license already allows it"
        if mine:
            if not_mine:
                raise MakingError(f"this cannot be listed as your own work: {not_mine}", 403)
            rights = {r: {"allowed": True, "by": "stated", "reason": "you said this is your own work"} for r in L.RIGHTS}
        shown, lic = original or rec, ctx.get("license")
        owner = commit = ""
        if where:
            owner = s.writer(*where)
            try:
                commit = s.history.writer_of(*where).get("commit") or ""
            except JoinError:
                pass
        work = {"title": str(shown.get("title") or shown.get("label") or shown.get("name") or path.rsplit("/", 1)[-1])[:200],
                "uri": (original or {}).get("uri") or s._safe_uri(archive, book, path) or "", "ytype": str(shown.get("ytype") or ""),
                "creator": shown["creator"][:200] if isinstance(shown.get("creator"), str) else "", "owner": owner,
                "content_hash": str(shown.get("content_hash") or ""), "commit": commit}
        license_ = None
        if isinstance(lic, dict) and owner and L._address(lic.get("licensor")) == owner:   # else: somebody else's terms
            ref = str((original or {}).get("license_ref") or "")
            license_ = {"uri": ref, "label": str(lic.get("label") or ""), "preset": str(lic.get("preset") or ""),
                        "attribution": str(lic.get("attribution") or "")}
        return {"record": rec, "work": work, "license": license_, "rights": rights,
                "original": original, "where": where, "hand": (archive, book, path), "can_be_mine": not not_mine}

    # ---------------------------------------------------------------- looked at
    def look(self, mid: str, archive: str = "", book: str = "", path: str = "", uri: str = "") -> dict:
        """Open a work while making: the record, whose it is and what its license allows. Remembered on this computer."""
        self._editable(mid)
        a = self._answer(*self._place(archive, book, path, uri))
        src = a["original"] or a["record"]
        where = a["where"] or a["hand"]
        entry = {"at": _iso(_now()), "work": a["work"], "place": list(a["hand"]),
                 "files": [[where[0], where[1], f["kuri"]] for f in _files_of(src) if f["kuri"]]}
        with self._lock:
            m = self._editable(mid)
            kept = [e for e in m["looked"] if e["place"] != entry["place"] or e["files"] != entry["files"]]
            m["served_full"] = bool(m.get("served_full")) or len(kept) >= MAX_SEEN
            m["looked"] = kept[-(MAX_SEEN - 1):] + [entry]
            self._write(m)
        return {"record": a["record"], "work": a["work"], "license": a["license"], "rights": a["rights"], "can_be_mine": a["can_be_mine"],
                "may_use": {k: all(a["rights"][r]["allowed"] for r in need) for k, need in NEEDS.items()}}

    def note_served(self, archive: str, book: str, *, kuri: str = "", path: str = "", data: Any = None) -> None:
        """The room gave out a book's file. While a making is open it is remembered, so `check` can recognise it. It is
        remembered by what the bytes ARE (an address, or their digest), because a path can be written again."""
        try:
            if self._open is not None and not self._open:
                return                               # nothing is being made: no lock, no reading
            if not kuri and isinstance(data, (bytes, bytearray)):
                kuri = f"sha256:{hashlib.sha256(data).hexdigest()}:{len(data)}"
            elif not kuri and _KURI.fullmatch(str(getattr(data, "manifest_kuri", "") or "")):
                kuri = data.manifest_kuri
            elif not kuri:
                kuri = next((f["kuri"] for f in _files_of(self.shares.pushed(archive, book, path) or {}) if f["kuri"]), "")
            if kuri:
                self._note_served([archive, book, kuri, path])
        except Exception:  # noqa: BLE001 - remembering must never stop the room from serving a file
            pass

    def _note_served(self, key: list) -> None:
        with self._lock:
            if self._open is None:
                self._open = {m["id"] for m in self._all() if not m.get("closed_at") and not m.get("error")}
            for mid in self._open:
                try:
                    m = self._read(mid)
                    if any(s[:3] == key[:3] for s in m["served"]):
                        continue
                    if len(m["served"]) >= MAX_SEEN:
                        if m.get("served_full"):
                            continue
                        m["served_full"] = True
                    else:
                        m["served"].append(key)
                    self._write(m)
                except (JoinError, OSError, LookupError, TypeError):
                    continue                         # one damaged file never stops the others from remembering

    # ---------------------------------------------------------------- use: check, write down, copy
    def _entry(self, a: dict, kind: str, what_for: str, how: str) -> dict:
        return {"id": secrets.token_hex(4), "kind": kind, "for": what_for, "at": _iso(_now()), "how": how, "state": "done",
                "work": a["work"], "license": a["license"], "rights": a["rights"], "files": [], "corrections": []}

    @staticmethod
    def _kind(kind: str) -> str:
        if kind not in KINDS:
            raise MakingError("say whether the work is `in` the project, or the project is made `with` it", 400)
        return kind

    def use(self, mid: str, kind: str, what_for: str, *, archive: str = "", book: str = "", path: str = "",
            uri: str = "", mine: bool = False) -> dict:
        """Put a work into the project: ask its license, write the entry, copy the original's files into the folder."""
        kind, what_for = self._kind(kind), _text(what_for, "what it is used for", 300)
        m = self._editable(mid)
        folder = self._folder(m["folder"])
        if folder != m["folder"]:
            raise MakingError(f"{m['folder']} now leads somewhere else; nothing was copied")
        a = self._answer(*self._place(archive, book, path, uri), mine=mine)
        need = NEEDS[kind] + (("commercial",) if m["for_sale"] and kind == "in" else ())
        for r in need:
            if not a["rights"][r]["allowed"]:
                raise MakingError(f"“{a['work']['title']}” was not copied: {a['rights'][r]['reason']}", 403, can_be_mine=a["can_be_mine"],
                                  right=r, work=a["work"], rights=a["rights"], license=a["license"])
        if not a["where"] or not a["original"]:
            raise MakingError(f"“{a['work']['title']}” was not copied: its original cannot be read here", 403)
        files = _files_of(a["original"])
        if not files or not all(f["kuri"] for f in files):
            raise MakingError(f"“{a['work']['title']}” has no files to copy", 409)
        e = self._entry(a, kind, what_for, "copied")
        e["state"] = "copying"
        with self._lock:                             # written down BEFORE a byte lands: a crash leaves an entry, never a stray copy
            m = self._editable(mid)
            for u in m["uses"]:
                if not u.get("removed") and u["kind"] == kind and u["work"].get("uri") and \
                        u["work"]["uri"] == a["work"]["uri"] and u["work"].get("content_hash") == a["work"]["content_hash"]:
                    raise MakingError(f"“{a['work']['title']}” is already on the list", use=u["id"])
            m["uses"].append(e)
            self._write(m)
        landed: list = []
        try:
            for n, f in enumerate(files):
                self._copy(a["where"], f, folder, f"{ML.slug(a['work']['title'])}-{n + 1}", mid, e["id"], landed)
            self._set_use(mid, e["id"], files=landed, state="done")
        except BaseException as err:
            for d in landed:
                try:
                    os.unlink(os.path.join(folder, d["name"]))
                except OSError:
                    pass
            try:
                with self._lock:
                    m = self._read(mid)
                    m["uses"] = [u for u in m["uses"] if u["id"] != e["id"]]
                    self._write(m)
            except (JoinError, OSError):
                pass                                 # the entry stays marked "copying": shown, and it blocks saving
            if isinstance(err, OSError):
                raise MakingError(f"“{a['work']['title']}” was not copied: {err.strerror or err}") from err
            raise
        m = self._read(mid)
        e = next(u for u in m["uses"] if u["id"] == e["id"])
        return {**e, "problem": self._problem(e, m["for_sale"]), "folder": folder}

    def _set_use(self, mid: str, use_id: str, **fields: Any) -> None:
        with self._lock:
            m = self._read(mid)
            for u in m["uses"]:
                if u["id"] == use_id:
                    u.update(json.loads(json.dumps(fields)))
            self._write(m)

    def _chunks(self, archive: str, book: str, ref: str):
        """The bytes at an address. A store that fails part-way (a missing chunk) is an ordinary "could not be read"."""
        try:
            yield from self._raw_chunks(archive, book, ref)
        except (JoinError, OSError, GeneratorExit):
            raise
        except Exception as e:  # noqa: BLE001 - whatever the store raises, the caller has one thing to do about it
            raise MakingError(f"the file could not be read ({type(e).__name__})") from e

    def _raw_chunks(self, archive: str, book: str, ref: str):
        from .browse import ChunkedMedia
        if ref.startswith("blake3://"):
            data, _ = self.shares.browse.read_kuri_bytes(archive, book, ref)
        else:
            data, _ = self.shares.browse.read_bytes(archive, book, ref)
        if isinstance(data, ChunkedMedia):
            yield from data.iter_all()
        else:
            yield data

    def _copy(self, where: tuple, f: dict, folder: str, fallback: str, mid: str, use_id: str, landed: list) -> None:
        """One file into the folder under its own name, or the next free one. Never over a file that is there. Its digest
        is in the entry before the file has its name, so after a crash `check` knows a finished copy. (On a disk without
        links a crash can leave a cut-off file, which `check` does not recognise; the entry still says "copying".)"""
        h, size = hashlib.sha256(), 0
        fd, tmp = tempfile.mkstemp(prefix=".making-", dir=folder)
        try:
            with os.fdopen(fd, "wb") as out:
                for chunk in self._chunks(where[0], where[1], f["kuri"]):
                    h.update(chunk)
                    size += len(chunk)
                    out.write(chunk)
            os.chmod(tmp, 0o644)
            stem, ext = os.path.splitext(_safe_name(f["name"], fallback))
            entry = {"name": f"{stem}{ext}", "sha256": h.hexdigest(), "size": size, "kuri": f["kuri"]}
            self._set_use(mid, use_id, files=[*landed, entry])
            for n in range(1, 1000):
                name = f"{stem}{ext}" if n == 1 else f"{stem} {n}{ext}"
                if self._claim(tmp, os.path.join(folder, name)):
                    break
            else:
                raise MakingError(f"no free name for {stem}{ext} in the project folder")
            landed.append({**entry, "name": name})
        finally:
            os.unlink(tmp)
        self._digests[(where[0], where[1], f["kuri"])] = (h.hexdigest(), size)

    @staticmethod
    def _claim(tmp: str, target: str) -> bool:
        """Give a finished file its name; False when the name is taken. Some disks (exFAT) have no links: there the
        name is taken first, exclusively, and the bytes are copied in."""
        try:
            os.link(tmp, target, follow_symlinks=False)
            return True
        except FileExistsError:
            return False
        except OSError as e:
            if e.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS):
                raise
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            return False
        try:
            with os.fdopen(fd, "wb") as out, open(tmp, "rb") as src:
                shutil.copyfileobj(src, out, 1 << 20)
        except BaseException:
            os.unlink(target)
            raise
        return True

    # ---------------------------------------------------------------- list what is already there, and corrections
    def declare(self, mid: str, kind: str, what_for: str, *, archive: str = "", book: str = "", path: str = "",
                uri: str = "", outside: Optional[dict] = None, files: Optional[list] = None, mine: bool = False) -> dict:
        """List a work without copying it: it is already in the project, or it is in no book this room reads. The
        license's answer is written down either way, so a use it does not cover shows as one."""
        kind, what_for = self._kind(kind), _text(what_for, "what it is used for", 300)
        m = self._editable(mid)
        if outside is not None:
            url = _text(outside.get("url"), "its web address", 500, required=False)
            if url and not re.match(r"https?://", url):
                raise MakingError("a web address starts with https://", 400)
            terms = _text(outside.get("license"), "its license", 200, required=False)
            e = {"id": secrets.token_hex(4), "kind": kind, "for": what_for, "at": _iso(_now()), "how": "outside", "state": "done",
                 "work": {"title": _text(outside.get("title"), "the work's title", 200),
                          "creator": _text(outside.get("creator"), "who made it", 200), **({"url": url} if url else {})},
                 "license": {"label": terms} if terms else None, "rights": {}, "files": [], "corrections": []}
        else:
            e = self._entry(self._answer(*self._place(archive, book, path, uri), mine=mine), kind, what_for, "declared")
        e["files"] = [self._project_file(m["folder"], n) for n in files or []]
        with self._lock:
            m = self._editable(mid)
            m["uses"].append(e)
            self._write(m)
        return {**e, "problem": self._problem(e, m["for_sale"])}

    def _project_file(self, folder: str, name: str) -> dict:
        p = os.path.realpath(os.path.join(folder, str(name)))
        if not p.startswith(os.path.realpath(folder) + os.sep) or not os.path.isfile(p):
            raise MakingError(f"{name} is not a file in the project folder", 400)
        sha, size = self._hash_file(p)
        return {"name": os.path.relpath(p, os.path.realpath(folder)), "sha256": sha, "size": size}

    def correct(self, mid: str, use_id: str, why: str, *, kind: str = "", what_for: str = "",
                removed: Optional[bool] = None) -> dict:
        """Change an entry. What it said before stays beside it, with the reason."""
        why = _text(why, "why it changes", 300)
        with self._lock:
            m = self._editable(mid)
            u = next((u for u in m["uses"] if u["id"] == use_id), None)
            if u is None:
                raise MakingError("there is no such entry", 404)
            new = {}
            if kind and self._kind(kind) != u["kind"]:
                new["kind"] = kind
            if what_for and _text(what_for, "what it is used for", 300) != u["for"]:
                new["for"] = _text(what_for, "what it is used for", 300)
            if removed is not None and bool(removed) != bool(u.get("removed")):
                new["removed"] = bool(removed)
            if not new:
                raise MakingError("nothing would change", 400)
            u["corrections"].append({"at": _iso(_now()), "why": why, "was": {k: u.get(k, False) for k in new}})
            u.update(new)
            self._write(m)
        return self.get(mid)

    def set_aside(self, mid: str, file: str, why: str) -> dict:
        """Say that a matching file is not a use of the work it matches, and why."""
        why = _text(why, "why this file is not that work", 300)
        m = self._editable(mid)
        f = self._project_file(m["folder"], file)
        with self._lock:
            m = self._editable(mid)
            m["set_aside"].append({"file": f["name"], "sha256": f["sha256"], "why": why, "at": _iso(_now())})
            self._write(m)
        return self.get(mid)

    # ---------------------------------------------------------------- compare the folder with what was opened
    @staticmethod
    def _hash_file(p: str) -> tuple:
        h, size = hashlib.sha256(), 0
        with open(p, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
                size += len(chunk)
        return h.hexdigest(), size

    def _digest(self, archive: str, book: str, ref: str) -> tuple:
        if ref.startswith("sha256:"):                # the bytes were digested as they were given out
            _, sha, size = ref.split(":")
            return sha, int(size)
        key = (archive, book, ref)
        if key not in self._digests:
            h, size = hashlib.sha256(), 0
            for chunk in self._chunks(archive, book, ref):
                h.update(chunk)
                size += len(chunk)
            self._digests[key] = (h.hexdigest(), size)
        return self._digests[key]

    def check(self, mid: str) -> dict:
        """Compare the project's files with every work opened while it was made. Finds identical files only."""
        m = self._read(mid)
        folder = m["folder"]
        if not os.path.isdir(folder):
            raise MakingError(f"{folder} is not there any more, so the project could not be compared")
        known, unread = {}, 0                        # sha256 → what it is
        sizes: set = set()
        named = {tuple(f): e for e in m["looked"] for f in e["files"]}
        served = {tuple(x[:3]): x[3] for x in m["served"]}
        for ref in list(named) + [k for k in served if k not in named]:
            try:
                sha, size = self._digest(*ref)
            except (JoinError, OSError):
                unread += 1
                continue
            if size:
                sizes.add(size)
                e = named.get(ref)
                if sha not in known or e:
                    known[sha] = {"title": e["work"]["title"], "uri": e["work"]["uri"], "place": e["place"]} if e else \
                                 {"title": "", "uri": "", "place": [ref[0], ref[1], served.get(ref, "")]}
        for u in m["uses"]:                          # what the list itself put here, and what was taken off it
            for f in u["files"]:
                known.setdefault(f["sha256"], {"title": u["work"].get("title", ""), "uri": u["work"].get("uri", ""),
                                               "place": ["", "", ""]})
        listed = {f["sha256"] for u in m["uses"] if not u.get("removed") for f in u["files"]}
        aside = {(x["file"], x["sha256"]) for x in m["set_aside"]}
        wanted = sizes | {f["size"] for u in m["uses"] for f in u["files"]}
        found, unlisted, seen, partial = set(), [], 0, False
        skipped: list = []                           # folders that cannot be read, and links to somewhere else
        for root, dirs, names in os.walk(folder, onerror=lambda e: skipped.append(e.filename or folder)):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
            skipped += [os.path.join(root, d) for d in dirs if os.path.islink(os.path.join(root, d))]
            for n in sorted(names):
                p = os.path.join(root, n)
                if n.startswith("."):
                    continue
                if os.path.islink(p):
                    skipped.append(p)
                    continue
                if not os.path.isfile(p):
                    continue
                seen += 1
                if seen > MAX_FILES:
                    partial = True
                    break
                try:
                    if os.path.getsize(p) not in wanted:
                        continue
                    sha, _ = self._hash_file(p)
                except OSError:
                    skipped.append(p)
                    continue
                found.add(sha)
                rel = os.path.relpath(p, folder)
                if sha in known and sha not in listed and (rel, sha) not in aside:
                    unlisted.append({"file": rel, "sha256": sha, "work": known[sha]})
            if partial:
                break
        gone = [{"use": u["id"], "title": u["work"].get("title", ""), "files": [f["name"] for f in u["files"] if f["sha256"] not in found]}
                for u in m["uses"] if not u.get("removed") and any(f["sha256"] not in found for f in u["files"])]
        return {"unlisted": unlisted, "changed_or_gone": gone, "files_seen": min(seen, MAX_FILES), "compared_with": len(known),
                "unread": unread, "skipped": [os.path.relpath(x, folder) for x in skipped][:50], "skipped_count": len(skipped), "partial": partial or bool(m.get("served_full")),
                "note": "This finds identical files only. An edited copy, a file another program fetched, hidden files and "
                        "node_modules do not show."}

    # ---------------------------------------------------------------- save
    def record(self, m: dict, not_compared: Optional[dict] = None) -> dict:
        doc, uses = type_doc(), []
        for u in m["uses"]:
            uses.append({k: v for k, v in u.items() if k != "state" and (k != "removed" or v)})
        graph, linked = [], set()
        for u in uses:
            uri = u["work"].get("uri") or ""
            key = (EDGE[u["kind"]], uri)
            if uri.startswith("metarium://") and not u.get("removed") and key not in linked:
                linked.add(key)
                name = ML.type_name(u["work"].get("ytype")) or "base"
                graph.append({"predicate": key[0], "ytype": f"/ytypes/{name}/", "ytype_label": name.replace("_", " ").capitalize(),
                              "yobj": uri, "yobj_label": u["work"].get("title") or uri})
        return {"ytype": YTYPE, "ytype_label": doc["label"], "ytype_version": doc["$version"],
                "ytype_uri": f"https://yettagam.net/ytypes/{TYPE_NAME}/{doc['$version']}/{TYPE_NAME}.ytype", "uuid": m["uuid"],
                "name": _slug(m["title"]), "label": m["title"], "description": f"What went into “{m['title']}”", "graph": graph,
                "making_id": m["id"], "title": m["title"], "started_at": m["started_at"], "saved_at": _iso(_now()),
                "for_sale": m["for_sale"], "uses": uses,
                # the file and its digest would name a work that was only looked at: those stay on this computer
                "set_aside": [{"why": x["why"], "at": x["at"]} for x in m["set_aside"]],
                **({"not_compared": not_compared} if not_compared else {})}

    def destinations(self) -> list:
        """The maker's own private (principal) book on each archive this room has joined."""
        out, books = [], self.shares.books
        for a in books.archives():
            try:
                pb = books.principal_book(a["name"])
            except JoinError:
                pb = None
            if pb:
                out.append({"archive": a["name"], "book": pb["book"], "label": pb.get("label") or "your private book"})
        return out

    @staticmethod
    def _finished(m: dict) -> None:
        if any(u.get("state") == "copying" and not u.get("removed") for u in m["uses"]):
            raise MakingError("a copy is not finished. Wait for it, or take that entry off the list. Nothing was saved")

    def save(self, mid: str, archive: str, book: str, *, not_compared_why: str = "") -> dict:
        """Stage the record in the maker's own private book. Not pushed."""
        from .card import ensure_local_type
        if not any(d["archive"] == archive and d["book"] == book for d in self.destinations()):
            raise MakingError("a making record is kept in your own private book only. Nothing was saved")
        staging = self.shares.staging
        self._finished(self._read(mid))
        found = self.check(mid)
        if found["unlisted"]:
            n = len(found["unlisted"])
            raise MakingError(f"{n} file{'s' if n > 1 else ''} in the project match{'' if n > 1 else 'es'} a work that is not on "
                              "the list. List each one, or say why it is not that work. Nothing was saved", unlisted=found["unlisted"])
        gap = None
        if found["unread"] or found["skipped"] or found["partial"]:
            why = _text(not_compared_why, "why", 300, required=False)
            if not why:
                raise MakingError("not everything could be compared, so a missing work might not show. Fix that and compare "
                                  "again, or say why it is fine. Nothing was saved", needs_reason=True, check=found)
            gap = {"works": found["unread"], "places": found["skipped_count"], "partial": found["partial"], "why": why}
        with self._lock:
            m = self._read(mid)
            self._finished(m)                        # a use that began while the folder was compared
            path, rec = record_path(m), self.record(m, gap)
        with staging.stage_lock(archive, book):      # outside our lock: a push can hold this one for a long time
            ensure_local_type(staging, archive, book, TYPE_NAME, type_doc())
            staging.edit_record(archive, book, path, rec)
        with self._lock:
            m = self._read(mid)
            m["saved"] = {"archive": archive, "book": book, "path": path, "at": rec["saved_at"]}
            self._write(m)
        return {"path": path, "archive": archive, "book": book, "check": found,
                "note": "STAGED, not pushed: review the batch, then push on your word."}
