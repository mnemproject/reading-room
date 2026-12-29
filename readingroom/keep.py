"""Keep this: versions of what a person makes, in their own private library (docs/keep-this.md).

`save()` reads a project's folder and keeps it as the next version. Everything that can stop it happens BEFORE anything is
sealed, in this order: how many files, passwords and keys, files that were taken down, what the library has already, how much one
commit can hold, the fee. Then the new files are sealed, and the version, its fingerprint and the making record are STAGED together.
Nothing reaches the chain until the person pushes what waits (`push`, or the review sheet).

A version is READ BACK only when a key of this computer signed the commit that wrote it, that commit was made from staged work, the
FIRST fingerprint our key wrote for that number agrees, and each file's bytes match its hash. Somebody else who can write in the library
(a custodian can) may put a record at a version's path; it is shown as not ours and never given back. An app of this room may stage one
there: what is on the chain is never replaced by what only waits, and what waits counts only when Keep this itself put it there.

State on this computer: `<data dir>/keep/<project>.json`, readable by its owner only: which library, the last number, the target the
person said yes to, what they leave out, and what they said is not a secret.
"""
from __future__ import annotations

import collections
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import keep_records as KR
from . import keep_secrets as KS
from .making import MakingError, MakingService, _same_folder, _same_or_inside, type_doc as making_type
from .session import JoinError
from .staging import CHUNK_THRESHOLD, GROUP_MAX

MAI = 10**12
#: measured on a chain of our own (mnembyte's docs/stage3-records.md, "The same on a real chain")
FEE_COMMIT, FEE_ADDRESS, FEE_OVER = 14 * 10**8, 225 * 10**6, 5 * 10**10
#: a commit holds 2,048 addresses; then a version is saved whole or not at all. A few are left for the commit's own
ONE_COMMIT = 2_040
#: a commit note is not sealed, so it says nothing about what was kept
NOTE = "Versions kept"
SKIP_DIRS = frozenset({"node_modules", "__pycache__"})
RENDERS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
           ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
           ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg"}
SMALL_RENDER = 512 * 1024            # a render this small is its own preview
PREVIEW_SECONDS = 60
READ = 1 << 20
WINDOWS = os.name == "nt"


class KeepError(JoinError):
    """Something "Keep this" refuses. The message says why, and what was left untouched."""

    def __init__(self, message: str, status: int = 409, **extra: Any):
        super().__init__(message)
        self.status, self.extra = status, extra


def mai(plancks: int) -> str:
    return f"{(Decimal(plancks) / MAI).quantize(Decimal('0.0001'))} MAI"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hasher():
    import blake3
    return blake3.blake3()


def _words(value: Any, what: str, limit: int) -> str:
    s = " ".join(str(value or "").split())
    if len(s) > limit:
        raise KeepError(f"{what} is at most {limit} characters. Nothing was kept", 400)
    return s


def _open(path: str):
    """A plain file, never through a link that took its place since the folder was read."""
    return os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb")


def _chunks(f) -> Iterator[bytes]:
    while chunk := f.read(READ):
        yield chunk


class KeepService:
    def __init__(self, data_dir: str, making: MakingService, *, balance: Optional[Callable[[str, str], tuple]] = None,
                 refused: Optional[Callable[[list], set]] = None):
        """`balance(archive, book)` → `(plancks or None, why)`. `refused(hashes)` → those of them that were taken down; None while
        no site can be asked, and every answer then says so."""
        self.dir = os.path.join(os.path.realpath(os.path.expanduser(data_dir)), "keep")
        self.making, self.balance, self.refused = making, balance, refused
        s = making.shares
        self.books, self.browse, self.staging, self.history = s.books, s.browse, s.staging, s.history
        self._salt = secrets.token_hex(16)                  # for what is said before there is a project; the first ones made use it too
        self._lock = threading.RLock()                      # one save at a time: two would work out the same number
        self._records: collections.OrderedDict = collections.OrderedDict()
        self._clean: dict = {}                              # (name, hash) already looked at for secrets, and nothing found → why only partly
        self._prints: dict = {}                             # (address, project, number) → the fingerprint of a record that was checked whole
        self._checked: set = set()                          # addresses whose bytes were compared with their hash: they never change
        self.staging.batch_checks.append(self.check_batch)

    # ---------------------------------------------------------------- where
    def homes(self) -> list:
        """The private library of each mnembyte home this computer was let into."""
        out = []
        for a in self.books.archives():
            name = a["name"]
            try:
                pb = self.books.private_book(name) if self.books.is_home(name) else None
            except JoinError:
                pb = None
            if pb:
                out.append({"archive": name, "book": pb["book"], "label": pb.get("label") or "your library"})
        return out

    def _home(self, archive: str, book: str = "") -> dict:
        h = next((h for h in self.homes() if h["archive"] == archive and book in ("", h["book"])), None)
        if h is None:
            raise KeepError("versions are kept only in the private library of your own mnembyte home. Nothing was kept", 403)
        return h

    # ---------------------------------------------------------------- this computer's notes about a project
    def _state(self, project: str) -> dict:
        KR.making_path(project)
        try:
            with open(os.path.join(self.dir, project + ".json"), encoding="utf-8") as f:
                s = json.load(f)
        except FileNotFoundError:
            s = {}
        except ValueError:
            raise KeepError(f"this computer's notes about project {project} are damaged; nothing was changed") from None
        return {"id": project, "archive": "", "book": "", "last": 0, "target": "", "salt": self._salt,
                "leave_out": [], "not_secret": [], "staged": {}, "making": "", **s}

    def _write(self, s: dict) -> None:
        from content.keyring import atomic_write_text
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        atomic_write_text(os.path.join(self.dir, s["id"] + ".json"), json.dumps(s, indent=1, ensure_ascii=False), mode=0o600)

    def _made_on(self, folder: str) -> Optional[dict]:
        return next((m for m in self.making._all() if m.get("folder") and not m.get("closed_at") and _same_folder(m["folder"], folder)), None)

    def target_of(self, folder: str) -> str:
        """The target card's fingerprint the person said yes to for the project on this folder, or ""."""
        m = self._made_on(self.making._folder(folder))
        return self._state(m["id"])["target"] if m else ""

    # ---------------------------------------------------------------- what the library holds, and what of it is ours
    def _signers(self, archive: str) -> set:
        """The addresses of this computer's own keys on that archive."""
        join = self.books.join
        return {a for a in (join.address(archive, i) for i in join.identities(archive)) if a}

    def _json_at(self, kl, kuri: str, staged: bool = False) -> Any:
        if kuri in self._records:
            self._records.move_to_end(kuri)
            return self._records[kuri]
        try:
            rec = self.staging._staged_record(kl, kuri) if staged else json.loads(self.browse._bytes_at_kuri(kl, kuri))
        except Exception:  # noqa: BLE001 - whatever the store or the key says, this record cannot be read
            return None
        if rec is not None:
            self._records[kuri] = rec
            if len(self._records) > 1024:
                self._records.popitem(last=False)
        return rec

    def _library(self, archive: str, book: str) -> dict:
        """`{"versions": {project: {number: {rec, state, commit}}}, "strange": [...], "titles": {project: title},
        "makings": {project: record}, "taken": {project: {number}}, "own": {project: {number}}, "first": {(project, number): fingerprint or
        None}}`. `state` is `waiting` (staged here) or `kept`. `taken`: something is there, whoever wrote it; `own`: our key did."""
        kl, _ = self.staging._kl(archive, book)
        mine, last, taken, own = collections.defaultdict(list), {}, collections.defaultdict(set), collections.defaultdict(set)
        signers = self._signers(archive)
        for top in ("/versions/", "/version-prints/", "/making/"):
            for w in self.history.written_under(archive, book, top):
                last[w["path"]] = w
                if w["verified"] and w["staged"] and w["signer"] in signers:
                    mine[w["path"]].append(w)                # our own writes, oldest first, whatever somebody else put there since
        with self.staging.stage_lock(archive, book):
            waiting = {a.path: a.content_kuri for a in kl.pending_log.actions if a.kind == "add"}

        def kept(path: str) -> list:
            """Our writes to this path that are on the chain, newest first; none when we took it out last."""
            ws = mine.get(path) or [{"change": "removed"}]
            return [] if ws[-1]["change"] == "removed" else [w for w in reversed(ws) if w["change"] in ("added", "modified")]

        def print_in(rec: Any, project: str, n: int) -> Optional[str]:
            ok = isinstance(rec, dict) and (rec.get("project_id"), rec.get("number")) == (project, n)
            return rec.get("fingerprint") if ok else None
        versions, strange, makings, first, states = collections.defaultdict(dict), [], {}, {}, {}
        for path in sorted({*last, *waiting}):
            if path.startswith("/making/"):
                rec = next((self._json_at(kl, w["kuri"]) for w in kept(path)), None)
                if path in waiting:
                    rec = self._json_at(kl, waiting[path], staged=True)
                if isinstance(rec, dict) and KR.ID.fullmatch(str(rec.get("making_id"))) and KR.making_path(rec["making_id"]) == path:
                    makings[rec["making_id"]] = rec
                continue
            at = KR.at_version_path(path)
            if at is None:
                at = KR.at_version_path(path, "version-prints")
                if at:
                    taken[at[0]].add(at[1])
                continue
            project, n = at
            taken[project].add(n)
            prints = KR.print_path(project, n)
            ours, written = kept(path), [w for w in mine.get(prints, ()) if w["change"] in ("added", "modified")]
            if mine.get(path) or written:
                own[project].add(n)
                # the FIRST one we wrote says what this number is; a later one, also of ours, changes nothing
                first[at] = print_in(self._json_at(kl, written[0]["kuri"]), project, n) if written else None
            found, why = None, ""
            for w in ours:
                rec = self._json_at(kl, w["kuri"])
                print_, wrong = self._print_of(w["kuri"], rec, project, n)
                if print_ and print_ == first[at]:
                    found = {"rec": rec, "state": "kept", "commit": w["commit"], "written_over": last[path]["commit"] != w["commit"]}
                    break
                why = why or wrong or "it does not match its fingerprint"
            if not found and not ours and path in waiting:
                rec = self._json_at(kl, waiting[path], staged=True)
                print_, why = self._print_of(waiting[path], rec, project, n)
                want = first.get(at) or print_in(self._json_at(kl, waiting.get(prints, ""), staged=True), project, n)
                if project not in states:
                    states[project] = self._state(project)["staged"]
                if print_ and print_ != want:
                    why = "it does not match its fingerprint"
                elif print_ and states[project].get(str(n)) != self._what(rec):
                    why = "it waits here, and Keep this did not put it there"
                elif print_:
                    found = {"rec": rec, "state": "waiting", "commit": "", "written_over": False}
            if found:
                versions[project][n] = found
            elif ours or path in waiting:
                strange.append({"project": project, "number": n, "why": why})
            elif not (last[path]["change"] == "removed" and (path in mine or last[path]["signer"] in signers)):          # else we took it out
                strange.append({"project": project, "number": n, "why": "no key of this computer wrote it"})
        return {"versions": {p: dict(sorted(v.items())) for p, v in versions.items()}, "strange": strange, "makings": makings,
                "taken": taken, "own": own, "first": first}

    def _print_of(self, kuri: str, rec: Any, project: str, n: int) -> tuple:
        """`(fingerprint, "")` of a record that is whole and that version's, or `("", why not)`."""
        at = (kuri, project, n)
        if at not in self._prints:
            if rec is None:
                return "", "it cannot be read"
            try:
                self._prints[at] = KR.fingerprint(KR.checked(rec, project, n))
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                return "", str(e)
        return self._prints[at], ""

    @classmethod
    def _what(cls, rec: dict) -> str:
        """What Keep this staged, and where its files are: a fingerprint alone does not say at which address a file is."""
        return KR.digest(KR.canonical([KR.fingerprint(rec), sorted([f["hash"], f["kuri"]] for f in cls._parts(rec))]))

    @staticmethod
    def _next(state: dict, lib: dict, project: str, staged: set) -> int:
        """Our own highest number and one more, past every number that something is at already. Somebody else's record uses up no number but
        its own: one at 99,999 stops nothing."""
        there = lib["taken"].get(project, set()) | {at[1] for p in staged for top in ("versions", "version-prints")
                                                    if (at := KR.at_version_path(p, top)) and at[0] == project}
        n = max([state["last"], *lib["own"].get(project, ())]) + 1
        while n in there:
            n += 1
        if n > KR.MOST_VERSIONS:
            raise KeepError(f"this project has {KR.MOST_VERSIONS:,} versions, which is the most there can be. Nothing was kept")
        return n

    @staticmethod
    def _parts(rec: dict) -> list:
        return [*rec["files"], *([rec["render"]] if rec.get("render") else [])]

    def _known(self, lib: dict) -> dict:
        """hash → {kuri, size, state} of every file the library has, what is on the chain first."""
        out: dict = {}
        for state in ("kept", "waiting"):
            for v in (v for p in lib["versions"].values() for v in p.values() if v["state"] == state):
                for f in self._parts(v["rec"]):
                    out.setdefault(f["hash"], {"kuri": f["kuri"], "size": f["size"], "state": state})
        return out

    def _one(self, archive: str, project: str, n: int) -> dict:
        h = self._home(archive)
        lib = self._library(archive, h["book"])
        v = lib["versions"].get(project, {}).get(n)
        if v is None:
            odd = next((s for s in lib["strange"] if (s["project"], s["number"]) == (project, n)), None)
            raise KeepError(f"version {n} is not given back: {odd['why']}" if odd else f"there is no version {n} of this project", 404)
        return v

    # ---------------------------------------------------------------- reading the folder
    @staticmethod
    def _same_name(p: str) -> str:
        """Two spellings of one name are one: letters' case, and an accent written as one sign or as two."""
        return unicodedata.normalize("NFC", unicodedata.normalize("NFC", p).casefold())

    def _asked_out(self, folder: str, x: str) -> str:
        """What the person wants left out, as a path in the project: they may give the full path, or `dist/*` for a folder."""
        x = os.path.expanduser(x)
        if os.path.isabs(x):
            up, name = os.path.split(os.path.normpath(x))
            x = os.path.relpath(os.path.join(os.path.realpath(up), name), folder)
        x = os.path.normpath(x).replace(os.sep, "/")
        return self._same_name(re.sub(r"(/\*{1,2})+$", "", x))

    def _walk(self, folder: str, leave_out: list) -> tuple:
        """`(files, left_out, unmatched)`: every file of the project by its path in it, what is not part of a version, by name, and what the
        person wanted left out that is not there."""
        files, left = [], []
        asked = {x: self._asked_out(folder, x) for x in leave_out}
        gone = set(asked.values())

        def out(rel: str) -> bool:
            return self._same_name(rel.replace(os.sep, "/")) in gone

        def unreadable(e: OSError) -> None:
            raise KeepError(f"{e.filename or folder} could not be opened, so the version would not be whole. Nothing was kept")
        for root, dirs, names in os.walk(folder, onerror=unreadable):
            keep = []
            for d in sorted(dirs):
                p = os.path.join(root, d)
                rel = os.path.relpath(p, folder)
                why = ("a link" if os.path.islink(p) else "hidden" if d.startswith(".") else "you leave it out" if out(rel) else
                       "made by a tool, and can be made again" if d in SKIP_DIRS else "")
                if why:
                    left.append({"path": rel + "/", "why": why})
                else:
                    keep.append(d)
            dirs[:] = keep
            for n in sorted(names):
                p = os.path.join(root, n)
                rel = os.path.relpath(p, folder)
                why = ("a link" if os.path.islink(p) else "a file that holds keys or passwords" if self._key_file(p, n) else
                       "hidden" if n.startswith(".") else "Finder's own" if n == "Icon\r" else "you leave it out" if out(rel) else "not an ordinary file" if not os.path.isfile(p) else "")
                if why:
                    left.append({"path": rel, "why": why})
                    continue
                rel = rel.replace(os.sep, "/")
                if not KR.safe_path(rel):
                    shown = rel.encode("utf-8", "backslashreplace").decode()
                    raise KeepError(f"the name of {shown!r} has a character that another computer could not give back. Rename it. Nothing was kept")
                files.append({"path": rel, "at": p})
                if len(files) > KR.MOST_FILES:
                    raise KeepError(f"this project has more than {KR.MOST_FILES:,} files, which is the most one version holds. Leave out "
                                    "what is made by a tool. Nothing was kept")
        names = {self._same_name(x["path"].rstrip("/").replace(os.sep, "/")) for x in left}
        return files, left, [x for x, p in asked.items() if not any(p == n or p.startswith(n + "/") for n in names)]

    @staticmethod
    def _key_file(path: str, name: str) -> bool:
        if KS.key_name(name):
            return True
        if not name.lower().endswith(".key") or os.path.islink(path) or not os.path.isfile(path):
            return False
        try:
            with open(path, "rb") as f:
                return f.read(2) != b"PK"                    # a Keynote presentation is a zip; a key is not
        except OSError:
            return True

    @staticmethod
    def _hash(path: str, see: Optional[Callable[[bytes], None]] = None) -> tuple:
        h, size = _hasher(), 0
        try:
            with _open(path) as f:
                for chunk in _chunks(f):
                    h.update(chunk)
                    size += len(chunk)
                    if see:
                        see(chunk)
        except OSError as e:
            raise KeepError(f"{path} could not be read ({e.strerror or e}). Nothing was kept") from e
        return "blake3:" + h.hexdigest(), size

    def _look_for_secrets(self, files: list, texts: dict, known: dict, state: dict, not_secret: list) -> list:
        """Stops when something looks like a password, a key or a token. Says where and what kind, never the value. Returns the files that
        were looked at only in part, and why."""
        hits, partly = [], []
        for f in files:
            at = (os.path.basename(f["path"]), f["hash"])
            if f["hash"] in known:
                continue                                     # looked at when it was first kept
            if at in self._clean:
                partly += [{"path": f["path"], "why": self._clean[at]}] if self._clean[at] else []
                continue
            scan = KS.Scan(f["path"])
            if self._hash(f["at"], scan.feed)[0] != f["hash"]:
                raise KeepError(f"{f['path']} changed while it was being kept. Nothing was kept; try again")
            found = [(k, line, KS.finding_id(state["salt"], f["path"], k, v)) for k, line, v in scan.found()]
            if not found:
                self._clean[at] = scan.partly
            partly += [{"path": f["path"], "why": scan.partly}] if scan.partly else []
            hits += [{"id": i, "file": f["path"], "line": line, "kind": k} for k, line, i in found]
        for f in files:                                      # a name is kept too; it is told without the part that looks like a secret
            scan = KS.Scan("a name")
            scan.feed(f["path"].encode("utf-8", "replace"))
            shown, found = f["path"], list(scan.found())
            for _k, _l, v in found:
                shown = shown.replace(v, "…")
            hits += [{"id": KS.finding_id(state["salt"], "a name", k, v), "file": f"the name of {shown}", "line": 0, "kind": k} for k, _l, v in found]
        for what, text in texts.items():
            scan = KS.Scan(what)
            scan.feed(text.encode("utf-8", "replace"))
            hits += [{"id": KS.finding_id(state["salt"], what, k, v), "file": what, "line": 0, "kind": k} for k, _l, v in scan.found()]
        allowed = set(state["not_secret"]) | (set(not_secret) & {h["id"] for h in hits})
        state["not_secret"] = sorted(allowed)
        hits = [h for h in hits if h["id"] not in allowed]
        if hits:
            shown = "; ".join(f"{h['file']}{', line ' + str(h['line']) if h['line'] else ''}: this looks like {h['kind']}" for h in hits[:5])
            more = f"; and {len(hits) - 5} more" if len(hits) > 5 else ""
            raise KeepError(f"Nothing was kept. {shown}{more}. Take it out of the project (a version cannot be taken back once it is on the "
                            "chain). If it is not a secret, say so", secrets=hits[:200], secrets_count=len(hits))
        return partly

    def _ask_taken_down(self, hashes: set) -> dict:
        if self.refused is None:
            return {"asked": False, "note": "No site could be asked whether one of these files was taken down."}
        try:
            down = {str(x) for x in self.refused(sorted(hashes))}
        except Exception as e:  # noqa: BLE001 - no answer is not a yes
            raise KeepError(f"could not ask whether one of these files was taken down ({type(e).__name__}). Nothing was kept; try again") from e
        if down:
            raise KeepError("a file in this project was taken down, so it cannot be kept", 403, taken_down=sorted(down))
        return {"asked": True}

    # ---------------------------------------------------------------- the render
    def _render(self, path: str, full: bool, work: str) -> Optional[dict]:
        """The picture, film or sound of this version: a small preview of it, or all of it when asked."""
        if not path:
            return None
        p = os.path.realpath(os.path.expanduser(path))
        mime = RENDERS.get(os.path.splitext(p)[1].lower())
        if mime is None:
            raise KeepError(f"a render is a picture, a film or a sound ({', '.join(sorted(RENDERS))}). Nothing was kept", 400)
        if not os.path.isfile(p):
            raise KeepError(f"there is no file {path}. Nothing was kept", 400)
        if any(_same_or_inside(p, off) for off in self.making._off_limits()):
            raise KeepError(f"{path} is in a folder that keeps keys or the room's own data. Nothing was kept", 400)
        whole, size = self._hash(p)
        out = {"at": p, "hash": whole, "size": size, "mime_type": mime, "of": whole, "full": True}
        if full or size <= SMALL_RENDER:
            return out
        at, mime = self._preview(p, mime, work)
        h, small = self._hash(at)
        return {"at": at, "hash": h, "size": small, "mime_type": mime, "of": whole, "full": False}

    @staticmethod
    def _preview(p: str, mime: str, work: str) -> tuple:
        try:
            if mime.startswith("image/"):
                from PIL import Image, ImageOps
                at = os.path.join(work, "preview.jpg")
                with Image.open(p) as im:
                    im = ImageOps.exif_transpose(im)
                    im.thumbnail((1280, 1280))
                    if im.mode in ("RGBA", "LA", "P"):
                        im = im.convert("RGBA")
                        paper = Image.new("RGB", im.size, "white")
                        paper.paste(im, mask=im.getchannel("A"))
                        im = paper
                    im.convert("RGB").save(at, quality=82)
                return at, "image/jpeg"
            sound = mime.startswith("audio/")
            at = os.path.join(work, "preview." + ("mp3" if sound else "mp4"))
            how = ["-vn", "-b:a", "96k"] if sound else ["-vf", "scale='min(640,iw)':-2", "-c:v", "libx264", "-crf", "30", "-preset", "veryfast",
                                                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"]
            subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file", "-i", p,
                            "-t", str(PREVIEW_SECONDS), "-map_metadata", "-1", "-fflags", "+bitexact", *how, at],
                           check=True, capture_output=True, timeout=600)
            return at, "audio/mpeg" if sound else "video/mp4"
        except Exception as e:  # noqa: BLE001 - no ffmpeg, a broken file: the person decides, nothing is guessed
            raise KeepError(f"no small preview of {os.path.basename(p)} could be made ({type(e).__name__}). Nothing was kept. Give another "
                            "render, or keep this one whole (full render)", needs="full_render") from e

    # ---------------------------------------------------------------- what it costs
    @staticmethod
    def _addresses(size: int) -> int:
        from content.chunked import chunk_size_for
        return 1 if size <= CHUNK_THRESHOLD else -(-size // chunk_size_for(size)) + 1

    @staticmethod
    def _waiting_addresses(kl) -> set:
        return {k for a in kl.pending_log.actions if a.kind == "add" for k in (a.content_kuri, *(a.derivative_kuris or ()))}

    def _cost(self, archive: str, book: str, addresses: int, saving: bool = False) -> dict:
        """The fee of one commit with this many new addresses, and whether the key that signs can pay it. Refuses when it cannot."""
        if addresses > ONE_COMMIT:
            raise KeepError(f"what waits here is {addresses:,} pieces, and one push holds {ONE_COMMIT:,}, so it could be saved in part only. "
                            + ("Push what waits first, or keep fewer new files at once. Nothing was kept" if saving else
                               "Take something off what waits (on the library's review page), push, and keep that again. Nothing was sent"),
                            needs="push_first" if saving else "take_off")
        fee = FEE_COMMIT + FEE_ADDRESS * addresses
        have, why = self.balance(archive, book) if self.balance else (None, "nothing here can read it")
        out = {"addresses": addresses, "fee": mai(fee), "fee_plancks": fee, "needs": mai(fee + FEE_OVER),
               "balance": mai(have) if have is not None else None, "balance_note": "" if have is not None else why or "it could not be read"}
        if have is not None and have < fee + FEE_OVER:
            raise KeepError(f"there is not enough to pay for this: it takes {mai(fee)} and {mai(FEE_OVER)} has to stay over, and this computer's "
                            f"key has {mai(have)}. Nothing was sent", 402, cost=out)
        return out

    # ---------------------------------------------------------------- save
    def save(self, archive: str, book: str, folder: str, *, title: str = "", notes: str = "", tool: str = "", render: str = "",
             full_render: bool = False, leave_out: Optional[list] = None, not_secret: Optional[list] = None, target: str = "") -> dict:
        """Keep the folder as the project's next version. Staged, not pushed."""
        self._home(archive, book)
        title, notes, tool = _words(title, "a title", 120), _words(notes, "a note", 1000), _words(tool, "the tool's name", 120)
        with self._lock, tempfile.TemporaryDirectory(prefix="keep-") as work:
            folder = self.making._folder(folder)
            m = self._made_on(folder)
            if m is None:
                title = title or " ".join(os.path.basename(folder).split())[:120]
                # before there is a project: a title that is refused is written down nowhere, so another one can be given
                self._look_for_secrets([], {"the title": title}, {}, {"salt": self._salt, "not_secret": []}, not_secret or [])
                m = self.making.start(title, folder)
            m = self.making._read(m["id"])
            self.making._finished(m)
            project, state = m["id"], self._state(m["id"])
            if state["book"] and (state["archive"], state["book"]) != (archive, book):
                raise KeepError(f"this project is kept in {state['archive']}. Nothing was kept")
            if leave_out is not None:
                state["leave_out"] = sorted({x.strip() for x in leave_out if x.strip()})
            state = {**state, "archive": archive, "book": book, "target": target or state["target"]}
            self._write(state)                               # what the person said holds, also when this save is refused (and so does the salt)
            files, left, unmatched = self._walk(folder, state["leave_out"])
            shot = self._render(render, full_render, work)
            if not files:
                raise KeepError("there is nothing in this folder to keep. Nothing was kept", left_out=left[:200])
            if len(files) + bool(shot) > KR.MOST_FILES:
                raise KeepError(f"a version has at most {KR.MOST_FILES:,} files, its render included. Nothing was kept")
            for f in files:
                f["hash"], f["size"] = self._hash(f["at"])
                f["mime_type"] = mimetypes.guess_type(f["path"])[0] or ""
            lib = self._library(archive, book)
            known = self._known(lib)
            texts = {k: v for k, v in (("the title", m["title"]), ("the note", notes), ("the tool's name", tool)) if v}
            partly = self._look_for_secrets([*files, *([{**shot, "path": "the render"}] if shot else [])], texts, known, state, not_secret or [])
            self._write(state)
            every = [*files, *([shot] if shot else [])]
            asked = self._ask_taken_down({f["hash"] for f in every} | ({shot["of"]} if shot else set()))
            before = lib["versions"].get(project, {})
            newest = before[max(before)]["rec"] if before else None
            if newest and newest["kuri"] == KR.layer_hash(files) and newest.get("notes", "") == notes and \
                    (not shot or (newest.get("render") or {}).get("hash") == shot["hash"]):
                raise KeepError(f"nothing changed since version {newest['number']}, so there is nothing to keep", unchanged=newest["number"], project=project)
            new = list({f["hash"]: f for f in every if f["hash"] not in known}.values())
            kl, _ = self.staging._kl(archive, book)
            waiting = self._waiting_addresses(kl)
            records = 3 + (0 if lib["versions"] else 3)      # the version, its fingerprint, the making; and their types, once
            self._cost(archive, book, len(waiting) + records + sum(self._addresses(f["size"]) for f in new), saving=True)
            self._next(state, lib, project, self.staging.staged_paths(archive, book))          # there is a number for it
            making, gaps = self._making_record(m)
            for f, put in zip(new, self._seal(archive, book, new)):
                known[f["hash"]] = {"kuri": put["kuri"], "size": f["size"], "state": "new"}
            n = self._stage(archive, book, project, state, making, lib, files, shot, known, [known[f["hash"]]["kuri"] for f in new],
                            sum(f["size"] for f in new), notes, tool)
            cost = self._cost(archive, book, len(self._waiting_addresses(kl)), saving=True)
        rec = self._one(archive, project, n)["rec"]
        return {"project": project, "title": m["title"], "number": n, "archive": archive, "book": book, "files": len(files),
                "new_files": len(new), "new_bytes": rec["new_bytes"], "kept_once": len(files) - sum(f["hash"] in {x["hash"] for x in new} for f in files),
                "changed": self.changes(newest, rec), "render": bool(shot), "render_is_a_preview": bool(shot and not shot["full"]),
                "left_out": left[:200], "left_out_count": len(left), "leave_out_unmatched": unmatched, "partly_checked": partly[:200],
                "partly_checked_count": len(partly), "making_gaps": gaps, "taken_down": asked, "cost": cost,
                "page": f"/keep/{archive}/{project}",
                "note": "It waits on this computer. Nothing is on the chain until you push what waits."}

    def _making_record(self, m: dict) -> tuple:
        """The making record as it is now. A private version is kept even when a work in it is not on the list yet: the answer says so,
        and so does the record. (Saving a making by itself still refuses that.)"""
        gaps = {}
        try:
            c = self.making.check(m["id"])
            unlisted = [x["file"] for x in c["unlisted"]]
            if unlisted or c["unread"] or c["skipped"] or c["partial"]:
                gaps = {"unlisted": unlisted[:50], "works": c["unread"] + len(unlisted), "places": c["skipped_count"], "partial": c["partial"]}
        except MakingError as e:
            gaps = {"unlisted": [], "works": 0, "places": 0, "partial": True, "error": str(e)}
        gap = {**{k: gaps[k] for k in ("works", "places", "partial")}, "why": "kept as a private version before everything was answered"} if gaps else None
        return self.making.record(self.making._read(m["id"]), gap), gaps

    def _seal(self, archive: str, book: str, new: list) -> list:
        """The new files into the library's store, each compared again with the hash everything above was asked about."""
        def changed(f: dict) -> KeepError:
            return KeepError(f"{f.get('path') or 'the render'} changed while it was being kept. Nothing was kept; try again")
        out: dict = {}
        group: list = []

        def flush() -> None:
            if group:
                for (f, _d), put in zip(group, self.staging.put_blobs(archive, book, [d for _f, d in group])):
                    out[f["hash"]] = put
                group.clear()
        for f in new:
            try:
                with _open(f["at"]) as src:
                    if f["size"] > CHUNK_THRESHOLD:
                        h = _hasher()
                        put = self.staging.put_file(archive, book, src, f["size"], h.update)
                        if "blake3:" + h.hexdigest() != f["hash"]:
                            raise changed(f)
                        out[f["hash"]] = put
                        continue
                    data = src.read(CHUNK_THRESHOLD + 1)
            except OSError as e:
                raise changed(f) from e
            if KR.digest(data) != f["hash"]:
                raise changed(f)
            if len(group) == GROUP_MAX or sum(len(d) for _f, d in group) + len(data) > CHUNK_THRESHOLD:
                flush()
            group.append((f, data))
        flush()
        return [out[f["hash"]] for f in new]

    def _stage(self, archive: str, book: str, project: str, state: dict, making: dict, lib: dict, files: list, shot: Optional[dict],
               known: dict, sealed: list, new_bytes: int, notes: str, tool: str) -> int:
        from content.tree import canonical_json

        from .card import ensure_local_type

        def part(f: dict) -> dict:
            return {"kuri": known[f["hash"]]["kuri"], "hash": f["hash"], "size": f["size"], **({"mime_type": f["mime_type"]} if f["mime_type"] else {})}
        with self.staging.stage_lock(archive, book):
            for name, doc in ((KR.VERSION, KR.type_doc(KR.VERSION)), (KR.PRINT, KR.type_doc(KR.PRINT)), (KR.MAKING, making_type())):
                ensure_local_type(self.staging, archive, book, name, doc)
            # never a number that was used, by us or by anybody: not one that was unstaged, not one a stranger's record sits at
            n = self._next(state, lib, project, self.staging.staged_paths(archive, book))
            try:
                rec = KR.version_record(project, n, _now(), [{"path": f["path"], **part(f)} for f in files], render=part(shot) if shot else None,
                                        tool=tool, notes=notes, new_bytes=new_bytes)
                KR.checked(rec, project, n)
            except ValueError as e:
                raise KeepError(f"this version could not be written down ({e}). Nothing was kept") from e
            items = [(KR.version_path(project, n), rec, sealed), (KR.print_path(project, n), KR.print_record(rec), [])]
            old = lib["makings"].get(project)
            if old is None or {**old, "saved_at": ""} != {**making, "saved_at": ""}:
                items.append((KR.making_path(project), making, []))
                state = {**state, "making": KR.digest(canonical_json(making).encode())}
            state = {**state, "last": n, "staged": {**state["staged"], str(n): self._what(rec)}}
            self._write(state)                               # first: a number that was used once is not used again, whatever comes next
            self.staging.stage_records(archive, book, [{"path": p, "data": canonical_json(r).encode(), "derivatives": d} for p, r, d in items])
        return n

    # ---------------------------------------------------------------- before any push of this library, whoever asks for it
    def check_batch(self, archive: str, book: str) -> None:
        """Under the stage lock, before anything is signed: a file that is shared with a version nobody pushed goes along with one that
        is; nothing in it was taken down since; one commit holds it; the key can pay."""
        kl, _ = self.staging._kl(archive, book)
        waiting = {a.path: a for a in kl.pending_log.actions if a.kind == "add" and KR.at_version_path(a.path)}
        prints = {a.path: a for a in kl.pending_log.actions if a.kind == "add" and KR.at_version_path(a.path, "version-prints")}
        if not waiting and not prints:
            return
        lib = self._library(archive, book)
        for path, a in sorted({**waiting, **prints}.items()):
            at = KR.at_version_path(path) or KR.at_version_path(path, "version-prints")
            if at in lib["first"]:                           # our key wrote this number before: only the very same version may go there
                rec = self._json_at(kl, a.content_kuri, staged=True)
                now = self._print_of(a.content_kuri, rec, *at)[0] if path in waiting else rec.get("fingerprint") if isinstance(rec, dict) else ""
                old = lib["versions"].get(at[0], {}).get(at[1])  # the fingerprint does not say at which address a file is: that may not move either
                moved = path in waiting and now and old and old["state"] == "kept" and self._what(rec) != self._what(old["rec"])
                if not now or now != lib["first"][at] or moved:
                    raise KeepError(f"what waits at {path} would replace version {at[1]}, which is kept already and is something else. Take it off "
                                    "what waits. Nothing was sent")
        on_chain = {f["kuri"] for p in lib["versions"].values() for v in p.values() if v["state"] == "kept" for f in self._parts(v["rec"])}
        held = on_chain | {k for a in kl.pending_log.actions if a.kind == "add" for k in a.derivative_kuris or ()}
        hashes, actions = set(), list(kl.pending_log.actions)
        for path, a in sorted(waiting.items()):
            project, n = KR.at_version_path(path)
            v = lib["versions"].get(project, {}).get(n)
            if v is None:
                why = next((s["why"] for s in lib["strange"] if (s["project"], s["number"]) == (project, n)), "it is not whole any more")
                raise KeepError(f"version {n} waits here and cannot be sent: {why}. Take it off what waits, and keep it again. Nothing was sent")
            hashes |= {f["hash"] for f in self._parts(v["rec"])}
            missing = list(dict.fromkeys(f["kuri"] for f in self._parts(v["rec"]) if f["kuri"] not in held))
            if missing:
                more, size = self.staging._expand_derivatives(archive, book, missing)
                held |= set(more)
                i = next(i for i, x in enumerate(actions) if x is a)
                actions[i] = replace(a, derivative_kuris=(*(a.derivative_kuris or ()), *more), size=int(a.size or 0) + size)
        if actions != kl.pending_log.actions:
            kl.pending_log.actions = actions
            self.staging._save(archive, book, kl)
        self._ask_taken_down(hashes)
        self._cost(archive, book, len(self._waiting_addresses(kl)))

    def waiting(self, archive: str) -> dict:
        """What a push would send now, all of it, and what it costs. `batch` names exactly this, for `push`."""
        h = self._home(archive)
        book = h["book"]
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            actions = list(kl.pending_log.actions)
            keys = [self.staging.action_key(a) for a in actions]
            addresses = len(self._waiting_addresses(kl))
        identity = self.books.join.active_identity(archive)
        lib = self._library(archive, book)
        rows = [{"project": p, "title": self._title(p, lib), "number": n, "notes": v["rec"].get("notes", ""), "files": len(v["rec"]["files"])}
                for p, vs in lib["versions"].items() for n, v in vs.items() if v["state"] == "waiting"]
        shown = {p for r in rows for p in (KR.version_path(r["project"], r["number"]), KR.print_path(r["project"], r["number"]))}
        others = [f"{a.kind} {a.path}" for a in actions if not (a.kind == "add" and (a.path in shown or self._ours(kl, a)))]
        try:
            cost = self._cost(archive, book, addresses)
        except KeepError as e:
            cost = {**(e.extra.get("cost") or {}), "problem": str(e)}
        return {**h, "versions": rows, "others": others, "changes": len(keys), "cost": cost,
                "identity": identity, "commit_note": NOTE, "review": f"/browse/{archive}/{book}",
                "batch": hashlib.sha256(json.dumps([identity, keys]).encode()).hexdigest()[:16] if keys else ""}

    def _ours(self, kl, a) -> bool:
        """Is what waits there exactly what Keep this stages beside a version: a type, or the making record as it wrote it? Only then does the
        list of what waits leave it out."""
        for name, doc in ((KR.VERSION, KR.type_doc(KR.VERSION)), (KR.PRINT, KR.type_doc(KR.PRINT)), (KR.MAKING, making_type())):
            if a.path == f"/.ytypes/{name}.ytype":
                return self._json_at(kl, a.content_kuri, staged=True) == doc
        m = KR.PATHS[f"/ytypes/{KR.MAKING}/"].fullmatch(a.path)
        rec = self._json_at(kl, a.content_kuri, staged=True) if m else None
        if not isinstance(rec, dict) or not KR.ID.fullmatch(str(rec.get("making_id"))) or KR.making_path(rec["making_id"]) != a.path:
            return False
        from content.tree import canonical_json
        return self._state(rec["making_id"])["making"] == KR.digest(canonical_json(rec).encode())

    def push(self, archive: str, book: str, batch: str) -> dict:
        """Send exactly the batch the person was shown (`waiting`), as one commit signed by this computer's key."""
        self._home(archive, book)
        with self.staging.stage_lock(archive, book):
            now = self.waiting(archive)
            if not now["batch"]:
                raise KeepError("nothing waits here. Nothing was sent")
            if batch != now["batch"]:
                raise KeepError("what waits here is not what you were shown. Look again, then push. Nothing was sent", waiting=now)
            self.staging.refuse_app_staged(archive, book)    # `approve` leaves this to whoever names the actions, as here
            kl, _ = self.staging._kl(archive, book)
            out = self.staging.approve(archive, book, NOTE, expect_identity=now["identity"],
                                       expect_actions=[self.staging.action_key(a) for a in kl.pending_log.actions])
        if out["kind"] == "fast_forward" and not out.get("commit_kuri") and not self.staging.staged_paths(archive, book):
            return {"commit": "", "versions": [], "not_heard": [], "note": "All of this was on the chain already, so nothing was sent. Nothing waits any more."}
        if out["kind"] != "fast_forward" or not out.get("commit_kuri"):
            raise KeepError("the push did not land as it was. What was not sent still waits", push={k: out.get(k) for k in ("kind", "conflicts")})
        # a push that landed is not yet a version that can be given back: ask the book itself
        lib = self._library(archive, book)
        heard = [r for r in now["versions"] if (lib["versions"].get(r["project"], {}).get(r["number"]) or {}).get("state") == "kept"]
        missing = [r["number"] for r in now["versions"] if r not in heard]
        return {"commit": out["commit_kuri"], "versions": heard, "not_heard": missing,
                "note": f"version {', '.join(map(str, missing))} was sent and does not read back yet: look again" if missing else "Kept, and read back from the library.",
                **({"warning": out["state_warning"]} if out.get("state_warning") else {})}

    # ---------------------------------------------------------------- looking
    def _title(self, project: str, lib: dict) -> str:
        try:
            return self.making._read(project)["title"]
        except JoinError:
            return str((lib["makings"].get(project) or {}).get("title") or project)

    @staticmethod
    def changes(old: Optional[dict], new: dict) -> dict:
        a, b = ({f["path"]: f["hash"] for f in (r or {"files": []})["files"]} for r in (old, new))
        return {"added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)), "changed": sorted(p for p in a.keys() & b.keys() if a[p] != b[p]),
                "same": sum(1 for p in a.keys() & b.keys() if a[p] == b[p])}

    def _space(self, versions: dict) -> dict:
        """Distinct addresses, never the sum of `new_bytes`: that is too small once the version that first brought a file is gone."""
        size, users, by_path = {}, collections.Counter(), collections.defaultdict(set)
        for v in versions.values():
            for k in {f["kuri"] for f in self._parts(v["rec"])}:
                users[k] += 1
            for f in self._parts(v["rec"]):
                size[f["kuri"]] = f["size"]
                by_path[f.get("path") or "(renders)"].add(f["kuri"])
        rows = sorted(((sum(size[k] for k in ks), p, len(ks)) for p, ks in by_path.items()), key=lambda r: (-r[0], r[1]))
        return {"bytes": sum(size.values()), "files": len(size), "if_nothing_were_shared": sum(f["size"] for v in versions.values() for f in self._parts(v["rec"])),
                "largest": [{"path": p, "bytes": b, "copies": c} for b, p, c in rows[:20]],
                "only_in": {n: sum(size[k] for k in {f["kuri"] for f in self._parts(v["rec"])} if users[k] == 1) for n, v in versions.items()}}

    def projects(self) -> dict:
        out, errors = [], []
        homes = self.homes()
        for h in homes:
            try:
                lib = self._library(h["archive"], h["book"])
            except JoinError as e:
                errors.append({"archive": h["archive"], "error": str(e)})
                continue
            for p, vs in lib["versions"].items():
                top = vs[max(vs)]
                out.append({"project": p, "archive": h["archive"], "title": self._title(p, lib), "versions": len(vs), "newest": max(vs),
                            "saved_at": top["rec"]["saved_at"], "waiting": sum(v["state"] == "waiting" for v in vs.values()),
                            "render": max((n for n, v in vs.items() if v["rec"].get("render")), default=0), "bytes": self._space(vs)["bytes"]})
        return {"homes": homes, "projects": sorted(out, key=lambda p: p["saved_at"], reverse=True), "errors": errors}

    def project(self, archive: str, project: str) -> dict:
        h = self._home(archive)
        lib = self._library(archive, h["book"])
        vs = lib["versions"].get(project)
        strange = [s for s in lib["strange"] if s["project"] == project]
        if not vs and not strange:
            raise KeepError("there is no such project here", 404)
        vs, rows, before = vs or {}, [], None
        space = self._space(vs)
        for n, v in vs.items():
            r = v["rec"]
            rows.append({"number": n, "saved_at": r["saved_at"], "notes": r.get("notes", ""), "tool": r.get("tool", ""), "state": v["state"],
                         "files": len(r["files"]), "bytes": sum(f["size"] for f in r["files"]), "only_here": space["only_in"][n],
                         "render": (r.get("render") or {}).get("mime_type", ""), "changes": self.changes(before, r), "written_over": v["written_over"]})
            before = r
        folder = ""
        try:
            folder = self.making._read(project)["folder"]
        except JoinError:
            pass
        return {**h, "project": project, "title": self._title(project, lib), "folder": folder, "versions": rows[::-1], "strange": strange,
                "space": {k: v for k, v in space.items() if k != "only_in"}, "making": f"/making/{project}" if folder else ""}

    # ---------------------------------------------------------------- getting one back
    def _bytes(self, archive: str, book: str, f: dict) -> Iterator[bytes]:
        """The file's bytes, compared with its hash: the last piece is given only when all of it matched."""
        h, held = _hasher(), None
        for chunk in self.making._chunks(archive, book, f["kuri"]):
            h.update(chunk)
            if held is not None:
                yield held
            held = bytes(chunk)
        if "blake3:" + h.hexdigest() != f["hash"]:
            raise KeepError(f"{f.get('path') or 'the render'} is not what was kept, so it is not given back")
        yield held or b""

    def render(self, archive: str, project: str, n: int) -> tuple:
        """`(bytes or a chunked file, type)` of a version's render, its hash compared once for each address."""
        r = self._one(archive, project, n)["rec"].get("render")
        if not r or r.get("mime_type") not in RENDERS.values():
            raise KeepError(f"version {n} has no render", 404)
        book = self._home(archive)["book"]
        if r["kuri"] not in self._checked:
            for _ in self._bytes(archive, book, r):
                pass
            self._checked.add(r["kuri"])
        return self.browse.read_kuri_bytes(archive, book, r["kuri"])[0], r["mime_type"]

    def _new_folder(self, to: str) -> str:
        raw = os.path.expanduser(str(to or "").strip())
        if not raw or not os.path.isabs(raw):
            raise KeepError("give the full path of a new folder to put it in", 400)
        parent, name = os.path.split(raw.rstrip("/" + os.sep))
        parent = os.path.realpath(parent)
        p = os.path.join(parent, name)
        if os.path.lexists(p):
            raise KeepError(f"{p} is there already. A version is only ever put in a new folder, so that nothing of yours is written over")
        if not name or name.startswith(".") or not os.path.isdir(parent):
            raise KeepError(f"{p} cannot be made: give a new folder's name inside a folder that is there", 400)
        if any(part.startswith(".") for part in Path(parent).parts[1:]):
            raise KeepError(f"{p} is in a hidden folder; choose an ordinary one", 400)
        if any(_same_or_inside(parent, off) for off in self.making._off_limits()):
            raise KeepError(f"{p} is in a folder that keeps keys or the room's own data", 400)
        return p

    def bring_back(self, archive: str, project: str, n: int, to: str = "") -> dict:
        """Version `n`, byte for byte, in a new folder. All of it or nothing."""
        v = self._one(archive, project, n)
        rec, book = v["rec"], self._home(archive)["book"]
        if not to:
            try:
                base = self.making._read(project)["folder"]
            except JoinError:
                raise KeepError("give the full path of a new folder to put it in", 400) from None
            to = f"{base} version {n}"
            for i in range(2, 100):
                if not os.path.lexists(to):
                    break
                to = f"{base} version {n} ({i})"
        p = self._new_folder(to)
        bad = next((f["path"] for f in rec["files"] if not KR.windows_can_hold(f["path"])), "") if WINDOWS else ""
        if bad:
            raise KeepError(f"Windows cannot hold a file called {bad}. Bring this version back on a Mac or on Linux. Nothing was put there")
        folded = collections.Counter(unicodedata.normalize("NFC", f["path"]).casefold() for f in rec["files"])
        work = tempfile.mkdtemp(prefix=".keep-", dir=os.path.dirname(p))
        try:
            os.chmod(work, 0o755)
            for f in rec["files"]:
                at = os.path.join(work, *f["path"].split("/"))
                os.makedirs(os.path.dirname(at), exist_ok=True)
                try:
                    out = open(at, "xb")
                except FileExistsError:
                    if folded[unicodedata.normalize("NFC", f["path"]).casefold()] < 2:
                        raise
                    raise KeepError(f"this disk cannot hold {f['path']} beside a file whose name differs only in its letters' case. Nothing was "
                                    "put there; choose another disk") from None
                with out:
                    for chunk in self._bytes(archive, book, f):
                        out.write(chunk)
            # it was not there a moment ago (`_new_folder`). If something came since: Windows refuses; elsewhere a file, a link or a folder with
            # anything in it refuses, and an empty folder is taken over. Nothing is ever written over
            os.rename(work, p)
        except BaseException as e:
            shutil.rmtree(work, ignore_errors=True)
            if isinstance(e, OSError):
                raise KeepError(f"version {n} could not be put in {p} ({e.strerror or e}). Nothing was left there") from e
            raise
        return {"folder": p, "number": n, "files": len(rec["files"]), "bytes": sum(f["size"] for f in rec["files"]), "state": v["state"]}
