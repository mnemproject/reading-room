"""INSTALLED SERVICES: an artwork or application from a book, served on its own `https://<name>.local`
(docs/desktop-app-plan.md §7, §8, §8.1; R3: static apps).

WHAT "INSTALL" MEANS. A folder in a book that holds a `mnem-service.json` manifest is read from the book's
ANCHORED tree (what was pushed, never the staged overlay: an install is pinned to something that exists on the
chain), copied into the room's own data dir, and given a `.local` name in the name registry (readingroom/hosts.py).

    ~/.mnem-reading-room/apps/<id>/
        install.json                     what is installed, from where, under which name; one entry per version
        versions/<version folder>/       the files, exactly as the book held them at that version

- **The version is the folder's kuri.** It is content-addressed, so the same kuri is the same files; a push that
  changes anything under the folder changes it, and the Services panel then offers an update. The person presses
  Update; the previous version (its files AND its manifest) is kept for one-click switch back.
- **What the person looked at is what is installed.** The install sheet shows a version; installing (or updating)
  names that version, and is refused if the book moved on in between.
- **The id** is a hash of where the app comes from `(archive, book, folder, ref)`, so installing the same source
  again is an update, never a second copy.
- **Nothing is written to any chain.** Installing is local.

THE MANIFEST (`mnem-service/1`):

    {"manifest": "mnem-service/1", "name": "lighthouse", "title": "Lighthouse", "kind": "static",
     "static": {"root": "dist", "index": "index.html", "fallback": "index.html"}}

`name` is the suggested `.local` label (the person may pick another at install). `static.root` is the folder inside
the app that is served (default: the app's folder itself); `fallback` (optional) is the file a single-page app
answers for any path it does not hold. `kind: "command"` is R4 and refused here.

SERVING (plan §8, §8.1). An app's host never reaches the room: the middleware hands it to `serve()` (over https
only), and `serve()` answers from the copied files alone, GET and HEAD only, with headers that keep it in its own
origin. **No `.local` origin the room serves ever gets a service worker**: a registration fetch is refused on app
hosts and on archive hosts alike. A `.local` name can change hands (an app uninstalled and the name reused, or an
archive joined under a name an app held); a worker left behind would keep running code on the new owner's origin,
which on an archive's host means next to the person's decrypted records. Without workers, what a previous owner can
leave is data (storage, cookies, cache): the first response after a name changes owner carries `Clear-Site-Data`,
and an archive host whose name an app once held sends it on every page (see `name_had_app`).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from typing import Iterator, Optional

from .hosts import HostError, HostRegistry, valid_label
from .session import JoinError, _call

log = logging.getLogger("readingroom.services")

MANIFEST = "mnem-service.json"
FORMAT = "mnem-service/1"
KINDS = ("static", "command")
#: an app larger than this is refused at install (files and bytes), so a mistaken folder cannot fill the disk
MAX_FILES = 20_000
MAX_BYTES = 2 * 1024 ** 3
MAX_MANIFEST = 64 * 1024
_ID = re.compile(r"^a-[a-z2-7]{16}$")
#: names Windows will not let a file have (any extension): CON.txt is the console, not a file
_WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)\s*(\..*)?$", re.IGNORECASE)
CLEAR = '"cache", "cookies", "storage"'


class ServiceError(ValueError):
    """An app that cannot be installed, updated or served as asked. The message says why (the person's to fix)."""


class ServiceNotFound(ServiceError):
    pass


def room_books_phrase(manifest: dict) -> str:
    """", and it may read …" for a command app that asks for books (the app bridge), said on every consent."""
    books = (manifest.get("room") or {}).get("books") or []
    if not books:
        return ""
    said = "; ".join(f"{b['archive']} channel {b['channel']} "
                     + ("(read, and stage its own changes; their bytes are uploaded to the book's store when staged, "
                         "and nothing is published until you confirm the push)" if b["access"] == "stage"
                        else "(read)") for b in books)
    return f", and it may read these books as you (the identity active in each archive): {said}"


def room_widens(new: Optional[dict], old: Optional[dict]) -> bool:
    """Whether `new` (a manifest's `room`) asks for anything `old` did not: a book (archive, channel) it did not
    list, or more access to one it did. An update that widens needs the person's yes again."""
    rank = {a: i for i, a in enumerate(("read", "stage"))}
    had = {(b["archive"], b["channel"]): rank[b["access"]] for b in ((old or {}).get("books") or [])}
    return any((b["archive"], b["channel"]) not in had or rank[b["access"]] > had[(b["archive"], b["channel"])]
               for b in ((new or {}).get("books") or []))


class ConsentNeeded(ServiceError):
    """An app that runs a program is installed only with the person's yes for that install."""


class VersionMoved(ServiceError):
    """The book moved on between looking at an app and installing it: look again."""


def app_id(archive: str, book: str, folder: str, ref: str = "") -> str:
    h = hashlib.blake2b("\0".join(("mnem-service", archive, book, folder, ref)).encode(), digest_size=10).digest()
    return "a-" + base64.b32encode(h).decode().lower()


def version_dir(kuri: str) -> str:
    """The folder a version is kept in: the kuri's hex (`blake3://<hex>` → `blake3-<hex>`), or a hash of it. A kuri
    holds `:` and `/`, which are not one folder name (and `:` is not allowed in one on Windows)."""
    scheme, _, rest = (kuri or "").partition("://")
    if rest and re.fullmatch(r"[a-z0-9]{1,16}", scheme) and re.fullmatch(r"[0-9a-f]{16,128}", rest):
        return f"{scheme}-{rest}"
    return "k-" + hashlib.blake2b((kuri or "").encode(), digest_size=16).hexdigest()


def _clean_rel(path: str, what: str) -> list:
    """The segments of a relative path inside an app, refusing anything that could leave it, or that a filesystem
    would read as something else: `..`, a drive (`D:`), an NTFS stream (`a:b`), a device (`CON`, `nul.txt`), a
    trailing dot or space (Windows drops them, so two names become one), a segment too long for a filesystem."""
    if not isinstance(path, str) or any(c < " " or c in "\\\x7f:" for c in path) or path.startswith("/"):
        raise ServiceError(f"{what}: {path!r} must be a plain relative path")
    segs = [s for s in path.split("/") if s]
    for s in segs:
        if s in (".", ".."):
            raise ServiceError(f"{what}: {path!r} may not use '.' or '..'")
        if s[-1] in ". " or _WIN_RESERVED.match(s) or len(s.encode("utf-8")) > 255:
            raise ServiceError(f"{what}: {s!r} cannot be a file name on every computer")
    return segs


def parse_manifest(raw: bytes) -> dict:
    """The manifest, checked and with defaults filled in. Raises ServiceError naming the first problem."""
    try:
        m = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ServiceError(f"{MANIFEST} is not JSON ({e})") from None
    if not isinstance(m, dict):
        raise ServiceError(f"{MANIFEST} must be a JSON object")
    if m.get("manifest") != FORMAT:
        raise ServiceError(f"{MANIFEST} must say \"manifest\": \"{FORMAT}\"")
    name = m.get("name")
    if not valid_label(name):
        raise ServiceError(f"{MANIFEST}: name {name!r} must be a .local label (lower-case letters, digits, hyphens)")
    title = m.get("title", name)
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ServiceError(f"{MANIFEST}: title must be text of at most 200 characters")
    kind = m.get("kind")
    if kind not in KINDS:
        raise ServiceError(f"{MANIFEST}: kind must be one of {', '.join(KINDS)}")
    if m.get("service_worker", False) is not False:
        raise ServiceError(f"{MANIFEST}: service workers are not allowed: a .local name can change hands, and a "
                           "worker would keep running on whatever answers that name next")
    if kind == "command":
        return {"manifest": FORMAT, "name": name, "title": title.strip(), "kind": kind,
                "command": _parse_command(m.get("command")), "room": _parse_room(m.get("room"))}
    if m.get("room") is not None:
        raise ServiceError(f"{MANIFEST}: only a command app may ask for the room (a static app has no program to "
                           "hand a token to)")
    st = m.get("static") or {}
    if not isinstance(st, dict):
        raise ServiceError(f"{MANIFEST}: static must be an object")
    root = st.get("root", "")
    index = st.get("index", "index.html")
    fallback = st.get("fallback")
    root_segs = _clean_rel(root, "static.root") if root else []
    index_segs = _clean_rel(index, "static.index")
    if not index_segs:
        raise ServiceError("static.index must name a file")
    fb_segs = _clean_rel(fallback, "static.fallback") if fallback is not None else None
    if fb_segs is not None and not fb_segs:
        raise ServiceError("static.fallback must name a file")
    return {"manifest": FORMAT, "name": name, "title": title.strip(), "kind": kind,
            "static": {"root": "/".join(root_segs), "index": "/".join(index_segs),
                       "fallback": "/".join(fb_segs) if fb_segs else None}}


def _parse_command(c) -> dict:
    """`command`: {"argv": ["python", …], "root": "", "health": "/health", "python": {"requirements": "…"}}. The
    first word must be `python`: the room runs it with a virtualenv made for the app (other runtimes later). No
    shell: the words are passed to the program as they are."""
    if not isinstance(c, dict):
        raise ServiceError(f"{MANIFEST}: a command app needs a \"command\" object")
    argv = c.get("argv")
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 64
            or not all(isinstance(a, str) and a and len(a) <= 1024 and "\x00" not in a for a in argv)):
        raise ServiceError(f"{MANIFEST}: command.argv must be a list of 1 to 64 words")
    if argv[0] != "python":
        raise ServiceError(f"{MANIFEST}: command.argv must start with \"python\" (the only runtime so far)")
    root = c.get("root", "")
    root_segs = _clean_rel(root, "command.root") if root else []
    health = c.get("health", "/")
    if not isinstance(health, str) or not health.startswith("/") or any(x in health for x in ("..", "\\", "#", " ")):
        raise ServiceError(f"{MANIFEST}: command.health must be a path like /health")
    py = c.get("python") or {}
    if not isinstance(py, dict):
        raise ServiceError(f"{MANIFEST}: command.python must be an object")
    unknown = set(py) - {"requirements", "wheelhouse"}
    if unknown:
        raise ServiceError(f"{MANIFEST}: command.python has {', '.join(sorted(unknown))}, which the room does not know")
    reqs = py.get("requirements")
    req_segs = _clean_rel(reqs, "command.python.requirements") if reqs else None
    return {"argv": list(argv), "root": "/".join(root_segs), "health": health,
            "python": {"requirements": "/".join(req_segs) if req_segs else None,
                       "wheelhouse": _parse_wheelhouse(py["wheelhouse"]) if "wheelhouse" in py else None}}


MAX_WHEELS = 2000
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _parse_wheelhouse(house) -> dict:
    """`command.python.wheelhouse`: the wheels the app carries, by the computer they are for (R9):

        {"any": [{"file": "wheels/idna-3.10-py3-none-any.whl", "sha256": "<64 hex>"}, …],
         "macos-arm64": […], "macos-x86_64": […], "windows-x86_64": […], "linux-x86_64": […], …}

    A computer installs the `any` wheels and its own, offline, each checked against its SHA-256 here. Paths are
    relative to command.root, as the requirements file is. A file name is one wheel: the same name never has two
    hashes. `any` holds only pure-Python wheels (`-none-any.whl`)."""
    from .apphost import WHEEL_PLATFORMS, wheel_name, wheel_tags
    what = "command.python.wheelhouse"
    if not isinstance(house, dict):
        raise ServiceError(f"{MANIFEST}: {what} must be an object of computer → wheels")
    out: dict = {}
    hashes: dict = {}
    count = 0
    for plat, wheels in house.items():
        if plat not in WHEEL_PLATFORMS:
            raise ServiceError(f"{MANIFEST}: {what} names {plat!r}; it may name {', '.join(WHEEL_PLATFORMS)}")
        if not isinstance(wheels, list):
            raise ServiceError(f"{MANIFEST}: {what}.{plat} must be a list of wheels")
        files: list = []
        for w in wheels:
            count += 1
            if count > MAX_WHEELS:
                raise ServiceError(f"{MANIFEST}: {what} lists more than {MAX_WHEELS} wheels")
            if not isinstance(w, dict) or set(w) != {"file", "sha256"}:
                raise ServiceError(f"{MANIFEST}: each wheel in {what}.{plat} must be "
                                   "{\"file\": …, \"sha256\": …} and nothing else")
            segs = _clean_rel(w["file"], f"{what}.{plat}")
            if not segs:
                raise ServiceError(f"{MANIFEST}: {what}.{plat}: a wheel must name a file")
            name = segs[-1]
            try:
                wheel_name(name)
                _py, abi, tag = wheel_tags(name)
            except ValueError as e:
                raise ServiceError(f"{MANIFEST}: {what}.{plat}: {e}") from None
            if plat == "any" and (abi != "none" or tag != "any"):
                raise ServiceError(f"{MANIFEST}: {what}.any holds only pure-Python wheels (…-none-any.whl), "
                                   f"not {name}")
            sha = w["sha256"]
            if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
                raise ServiceError(f"{MANIFEST}: {what}.{plat}: the sha256 of {name} must be 64 lower-case hex digits")
            if hashes.setdefault(name, sha) != sha:
                raise ServiceError(f"{MANIFEST}: {what} gives {name} two different SHA-256s")
            if name in files:
                raise ServiceError(f"{MANIFEST}: {what}.{plat} lists {name} twice")
            files.append(name)
        out[plat] = [{"file": "/".join(_clean_rel(w["file"], what)), "sha256": w["sha256"]} for w in wheels]
    return out


#: what an app may ask of the room's books (docs/app-bridge.md): read them, or also stage changes into them
ROOM_ACCESS = ("read", "stage")  # stage: put changes into the room's staging; the PERSON confirms each push
MAX_ROOM_BOOKS = 16
_ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _parse_room(r) -> Optional[dict]:
    """`room`: what a command app asks of the room, shown on the install sheet and consented with it (the app
    bridge, docs/app-bridge.md). `{"books": [{"archive": "mummai", "channel": 21, "access": "read" | "stage"}]}`.
    A book is named by its ARCHIVE and CHANNEL, the two things an app's author knows and a person can check on the
    sheet; the room resolves the book from them at each call. Absent: the app gets no token and no room address."""
    if r is None:
        return None
    if not isinstance(r, dict) or set(r) - {"books"}:
        raise ServiceError(f"{MANIFEST}: room must be an object with only \"books\"")
    books = r.get("books")
    if not isinstance(books, list) or not 1 <= len(books) <= MAX_ROOM_BOOKS:
        raise ServiceError(f"{MANIFEST}: room.books must list 1 to {MAX_ROOM_BOOKS} books")
    out, seen = [], set()
    for b in books:
        if not isinstance(b, dict) or set(b) - {"archive", "channel", "access"}:
            raise ServiceError(f"{MANIFEST}: each room book is {{archive, channel, access}}")
        archive, channel, access = b.get("archive"), b.get("channel"), b.get("access", "read")
        if not isinstance(archive, str) or not _ARCHIVE_NAME.match(archive):
            raise ServiceError(f"{MANIFEST}: room book archive {archive!r} is not an archive name")
        if isinstance(channel, bool) or not isinstance(channel, int) or not 0 <= channel < 2 ** 32:
            raise ServiceError(f"{MANIFEST}: room book channel {channel!r} must be a channel number")
        if access not in ROOM_ACCESS:
            raise ServiceError(f"{MANIFEST}: room book access must be one of {', '.join(ROOM_ACCESS)}")
        if (archive, channel) in seen:
            raise ServiceError(f"{MANIFEST}: room book {archive} channel {channel} is listed twice")
        seen.add((archive, channel))
        out.append({"archive": archive, "channel": channel, "access": access})
    return {"books": out}


def _norm_folder(folder: str) -> str:
    segs = _clean_rel((folder or "").strip("/"), "folder") if (folder or "").strip("/") else []
    return "/" + "".join(s + "/" for s in segs)


def _inside(base: str, path: str) -> bool:
    b, p = os.path.realpath(base), os.path.realpath(path)
    return p == b or p.startswith(b + os.sep)


def _atomic_json(path: str, data) -> None:
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass
class Source:
    archive: str
    book: str
    folder: str           # "/a/b/"
    ref: str = ""         # a code book's branch / tag / commit; "" = the book's anchored tree

    def as_dict(self) -> dict:
        return {"archive": self.archive, "book": self.book, "folder": self.folder, "ref": self.ref}


class ServiceService:
    """Installs, updates, rolls back, renames, uninstalls and serves static apps. `sites` is the room's SiteService
    (its read path into books); `hosts` the name registry."""

    def __init__(self, data_dir: str, sites, hosts: HostRegistry, apphost=None, adoption=None,
                 genesis_of=None):
        from .adoption import CustodianSigned
        from .apphost import AppHost
        self.apphost = apphost or AppHost()
        self._genesis_of = genesis_of or (lambda archive: None)
        # the custodian-signed statement (readingroom/adoption.py; 2026-11-28)
        self.adoption = adoption or CustodianSigned(self._read_anchored, genesis_of=self._genesis_of)
        self._adoption_locks: dict = {}
        self._adoption_cache: dict = {}               # (aid, version) -> (checked at, True|False|None, why)
        self._adopted_until: dict = {}               # (aid, version) -> when the last statement that verified expires
        self._adoption_refreshing: dict = {}         # (aid, version) -> when its background re-check began
        self.root = os.path.join(os.path.expanduser(data_dir), "apps")
        self.sites = sites
        self.hosts = hosts
        self._locks_lock = threading.Lock()
        self._app_locks: dict = {}                    # one per app: install / update / rename / rollback / uninstall
        self._hist_lock = threading.Lock()            # names.json (also touched while serving)
        self._history_path = os.path.join(self.root, "names.json")
        self._reconcile()
        for pid in self.apphost.reap(self.root):        # programs a previous room left running
            log.info("services: ended pid %s, left running by a previous room", pid)

    def _app_lock(self, aid: str) -> threading.Lock:
        """Everything that changes one app (its copy AND its commit) runs under that app's lock, so an uninstall,
        rename or second install cannot interleave with an install in progress; different apps never wait on each
        other (a 2 GB copy of one app does not hold up the rest of the room)."""
        with self._locks_lock:
            return self._app_locks.setdefault(aid, threading.Lock())

    def _reconcile(self) -> None:
        """At start: release a name the registry gives an app that is GONE (its folder is absent) or whose record,
        read successfully, gives another name (a crash between two writes). A record that cannot be read right now
        (locked, unreadable, from an older room) leaves the name alone; so does an id this version does not know."""
        if not os.path.isdir(self.root):
            return                                    # no apps folder at all: nothing to say about any name
        owners = {}
        for n, entry in self.hosts.apps().items():
            aid = entry.get("app")
            if not _ID.match(aid or "") or aid in owners:
                continue
            folder = os.path.join(self.root, aid)
            try:
                os.lstat(folder)
            except FileNotFoundError:
                owners[aid] = None                    # gone: its names go too
                continue
            except OSError:
                continue                              # cannot tell right now: keep its names
            rec = self._record(aid)
            if rec is not None and isinstance(rec.get("name"), str):
                owners[aid] = rec["name"]
        try:
            gone = self.hosts.reconcile(owners)
        except HostError as e:
            log.warning("services: could not tidy the name table: %s", e)
            return
        for n in gone:
            log.info("services: released %s.local (its app no longer holds it)", n)

    # ── reading a book folder (anchored only) ──────────────────────────────────────────────────────────────

    def _open(self, src: Source):
        """`(store, kl, folder_kuri)` of the folder in the book's anchored tree (or the ref's tree)."""
        from content import navigate
        if src.ref:
            store, kl, root = self.sites.code._tree_root(src.archive, src.book, src.ref)
        else:
            kl, _ = self.sites.staging._kl(src.archive, src.book)
            store = kl._proxy_store()
            root = _call(kl._origin_root)
        if not root:
            raise ServiceError(f"{src.book} has nothing pushed yet; an app is installed from what is on the chain")
        try:
            folder_kuri = navigate.resolve(store, root, src.folder)
        except navigate.NotInTree:
            where = f"{src.folder} at {src.ref}" if src.ref else src.folder
            raise ServiceError(f"{where} is not in {src.book} (staged files are not installed until pushed)") from None
        return store, kl, folder_kuri

    def _files(self, src: Source, store, kl, folder_kuri: str) -> Iterator[tuple]:
        """`(relative path, bytes | ChunkedMedia)` for every file under the folder. A data-book upload is a record
        (`x.yobj`) naming its bytes by address: it is followed, in this book only, and written as `x`."""
        from content import navigate

        from .browse import BrowseService
        from .sites import Site
        site = Site(src.archive, src.book, src.folder, src.ref)
        entries = _call(lambda: list(navigate._walk_leaf_entries_from(store, folder_kuri)))
        if len(entries) > MAX_FILES:
            raise ServiceError(f"the app has more than {MAX_FILES} files")
        for label, kuri, _ytype, size in entries:
            if isinstance(size, int) and size > MAX_BYTES:
                raise ServiceError(f"{label} is larger than {MAX_BYTES // 1024 ** 3} GB")
            rel = label[len(src.folder):] if label.startswith(src.folder) else label.lstrip("/")
            data = _call(BrowseService._bytes_at_kuri, kl, kuri)
            if not src.ref and rel.endswith(".yobj"):
                media = self.sites._record_media(site, {"kl": kl}, data)
                if media is not None:
                    yield rel[: -len(".yobj")], media
                    continue
            yield rel, data

    def _manifest_at(self, src: Source, store, kl, folder_kuri: str) -> dict:
        from content import navigate

        from .browse import BrowseService
        from .sites import Site
        for name in (MANIFEST, MANIFEST + ".yobj"):
            try:
                kuri = navigate.resolve(store, folder_kuri, name)
            except navigate.NotInTree:
                continue
            raw = _call(BrowseService._bytes_at_kuri, kl, kuri)
            if name.endswith(".yobj"):
                media = self.sites._record_media(Site(src.archive, src.book, src.folder, src.ref), {"kl": kl}, raw)
                if media is None:
                    continue
                if not isinstance(media, bytes):
                    if media.size > MAX_MANIFEST:
                        raise ServiceError(f"{MANIFEST} is larger than {MAX_MANIFEST // 1024} KB")
                    media = media.read_range(0, media.size)
                raw = media
            if len(raw) > MAX_MANIFEST:
                raise ServiceError(f"{MANIFEST} is larger than {MAX_MANIFEST // 1024} KB")
            return parse_manifest(raw)
        raise ServiceError(f"{src.folder} holds no {MANIFEST}; an app's folder names itself in one")

    def _read_anchored(self, src, path: str) -> Optional[bytes]:
        """The bytes of the file at `path` in the book's ANCHORED tree (pushed, never staged), following a data-book
        upload record; None when there is none. Used for adoption statements, which live outside any app folder."""
        from content import navigate

        from .browse import BrowseService
        from .sites import Site
        kl, _ = self.sites.staging._kl(src.archive, src.book)
        store = kl._proxy_store()
        root = _call(kl._origin_root)
        if not root:
            return None
        for p in (path, path + ".yobj"):
            try:
                kuri = navigate.resolve(store, root, p)
            except navigate.NotInTree:
                continue
            raw = _call(BrowseService._bytes_at_kuri, kl, kuri)
            if p.endswith(".yobj"):
                media = self.sites._record_media(Site(src.archive, src.book, "/", ""), {"kl": kl}, raw)
                if media is None:
                    continue
                raw = media if isinstance(media, bytes) else media.read_range(0, min(media.size, 64 * 1024))
            return raw
        return None

    def adoption_template(self, src, kl, folder_kuri: str) -> dict:
        """What the custodian signs for this version, and where the signed statement goes (shown in the sheet)."""
        from .adoption import chain_custodian, statement_path, unsigned
        try:
            custodian = chain_custodian(kl)
        except Exception:  # noqa: BLE001
            custodian = None
        return {"path": statement_path(folder_kuri, src.folder, bool(src.ref)),
                "unsigned": unsigned(genesis=getattr(kl.origin, "chain_id", None) or self._genesis_of(src.archive),
                                     channel=kl.origin.channel_id, book=kl.origin.book_uuid, folder=src.folder,
                                     kuri=folder_kuri, custodian=custodian or "")}

    def _adopted(self, src, kl, folder_kuri: str):
        """`(adopted, why, until)`: whether the archive's custodian adopted THIS version of the app (the rule is
        `self.adoption`'s), and for a yes when that adoption runs out (epoch seconds, or None when the rule does not
        say). A failure to ask is (None, why, None), never a yes."""
        try:
            ok, why = self.adoption.adopted(src, kl, folder_kuri)
        except Exception as e:  # noqa: BLE001 — a failure to ask (chain, network, a damaged tree) is never a yes
            return None, f"could not check whether this version is adopted ({e})", None
        if ok is True:
            return True, None, (why if isinstance(why, (int, float)) and not isinstance(why, bool) else None)
        return (None if ok is None else False), why, None

    def preview(self, archive: str, book: str, folder: str, ref: str = "") -> dict:
        """What installing this folder would do: the manifest, the version, the id, and whether the suggested name
        is free (the install sheet shows this before the person says yes, and installs exactly this version)."""
        src = Source(archive, book, _norm_folder(folder), (ref or "").strip())
        store, kl, folder_kuri = self._open(src)
        manifest = self._manifest_at(src, store, kl, folder_kuri)
        aid = app_id(src.archive, src.book, src.folder, src.ref)
        installed = self._record(aid)
        name = installed["name"] if installed else manifest["name"]
        try:
            self.hosts.check(name, aid)
            free, why = True, None
        except HostError as e:
            free, why = False, str(e)
        row = self._history().get(name) or {}
        reused = bool(row.get("ever")) and row.get("app") != aid
        runs = manifest["kind"] == "command"
        adopted, adopted_why, _until = self._adopted(src, kl, folder_kuri) if runs else (None, None, None)
        return {"id": aid, "source": src.as_dict(), "version": folder_kuri, "manifest": manifest, "name": name,
                "name_free": free, "name_problem": why, "name_used_before": reused, "installed": installed,
                "runs_program": runs, "adopted": adopted, "adopted_problem": adopted_why,
                "adoption": self.adoption_template(src, kl, folder_kuri) if runs and adopted is not True else None}

    # ── storage ────────────────────────────────────────────────────────────────────────────────────────────

    def _dir(self, aid: str) -> str:
        if not _ID.match(aid or ""):
            raise ServiceNotFound(f"no app {aid!r}")
        return os.path.join(self.root, aid)

    def _record(self, aid: str) -> Optional[dict]:
        try:
            with open(os.path.join(self._dir(aid), "install.json"), encoding="utf-8") as f:
                rec = json.load(f)
        except (FileNotFoundError, ValueError, ServiceNotFound):
            return None
        except OSError as e:
            log.warning("services: cannot read %s's record: %s", aid, e)
            return None
        return rec if isinstance(rec, dict) and isinstance(rec.get("versions"), dict) else None

    def _write_record(self, aid: str, rec: dict) -> None:
        _atomic_json(os.path.join(self._dir(aid), "install.json"), rec)

    def _copy(self, src: Source, store, kl, folder_kuri: str, dest: str) -> int:
        """Copy every file of the folder into `dest` (made fresh, via a temp folder, under the app's lock); returns
        the bytes written."""
        tmp = f"{dest}.partial-{secrets.token_hex(4)}"
        os.makedirs(tmp)
        total = 0
        try:
            for rel, data in self._files(src, store, kl, folder_kuri):
                segs = _clean_rel(rel, "file")
                if not segs:
                    continue
                path = os.path.join(tmp, *segs)
                if not _inside(tmp, path):                   # belt and braces over _clean_rel
                    raise ServiceError(f"file {rel!r} would land outside the app")
                try:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "xb") as f:
                        chunks = [bytes(data)] if isinstance(data, (bytes, bytearray)) else data.iter_span(0, data.size)
                        for chunk in chunks:
                            total += len(chunk)
                            if total > MAX_BYTES:
                                raise ServiceError(f"the app is larger than {MAX_BYTES // 1024 ** 3} GB")
                            f.write(chunk)
                except FileExistsError:
                    raise ServiceError(f"two files in the app become {rel!r} on this computer (names differing only "
                                       "in case, or a record next to its own file)") from None
                except (IsADirectoryError, NotADirectoryError):
                    raise ServiceError(f"{rel!r} is both a file and a folder in the app") from None
                except OSError as e:
                    raise ServiceError(f"could not write {rel!r}: {e.strerror or e}") from None
            os.replace(tmp, dest)
            return total
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    # ── who has answered each name (Clear-Site-Data) ───────────────────────────────────────────────────────

    def _history(self) -> dict:
        try:
            with open(self._history_path, encoding="utf-8") as f:
                h = json.load(f)
            return h if isinstance(h, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}
        except OSError as e:
            log.warning("services: cannot read %s: %s", self._history_path, e)
            return {}

    def _save_history(self, h: dict) -> None:
        os.makedirs(self.root, exist_ok=True)
        _atomic_json(self._history_path, h)

    def _note_owner(self, name: str, aid: Optional[str]) -> None:
        """Remember who answers `name` now (an app id, or None after it leaves). When that changes from one app to
        another, the next response on the name clears what the last one left. Called only AFTER the registry has
        given the name to `aid` (a refused or failed claim must never mark another app's name for clearing)."""
        with self._hist_lock:
            h = self._history()
            row = h.get(name) or {}
            if row.get("app") == aid and "app" in row:
                return
            had = bool(row.get("app")) or bool(row.get("ever"))
            h[name] = {"app": aid, "clear": bool(aid) and had or bool(row.get("clear")), "ever": had or bool(aid)}
            self._save_history(h)

    def _take_clear(self, name: str) -> bool:
        with self._hist_lock:
            h = self._history()
            row = h.get(name)
            if not row or not row.get("clear"):
                return False
            row["clear"] = False
            try:
                self._save_history(h)
            except OSError as e:
                log.warning("services: cannot save %s: %s", self._history_path, e)
            return True

    def name_had_app(self, name: str) -> bool:
        """Whether an app has ever answered `name`. An archive host with such a name clears site data on every page
        and refuses script reads, so nothing an app left on that origin can see the person's records."""
        return bool((self._history().get(name) or {}).get("ever"))

    # ── install / update / rollback / rename / uninstall ───────────────────────────────────────────────────

    def install(self, archive: str, book: str, folder: str, ref: str = "", name: Optional[str] = None,
                version: Optional[str] = None, consent: bool = False) -> dict:
        """Install (or update, when already installed) the app in `folder`, at `version` when given (the one the
        person looked at: refused with VersionMoved if the book has moved on). Raises ServiceError / HostError
        (nothing changed) when it cannot."""
        src = Source(archive, book, _norm_folder(folder), (ref or "").strip())
        aid = app_id(src.archive, src.book, src.folder, src.ref)
        with self._app_lock(aid):
            return self._install(src, aid, name, version, consent)

    def _install(self, src: Source, aid: str, name: Optional[str], version: Optional[str],
                 consent: bool = False, agreed: Optional[dict] = None) -> dict:
        """`agreed`: on an update, the manifest the person already agreed to run (the installed version's). Its yes
        carries over to the new version unless the new one asks the room for more (`room_widens`)."""
        store, kl, folder_kuri = self._open(src)
        if version and version != folder_kuri:
            raise VersionMoved(f"the book changed since you looked (now {folder_kuri[:20]}…); look again")
        manifest = self._manifest_at(src, store, kl, folder_kuri)
        if manifest["kind"] == "command":
            # A PROGRAM runs on this computer as the person: only a version the custodian adopted (a statement the
            # custodian signed, readingroom/adoption.py), and only with the person's yes, given for this install
            if not consent and agreed is not None and agreed.get("kind") == "command":
                if room_widens(manifest.get("room"), agreed.get("room")):
                    raise ConsentNeeded("this version asks the room for more than the one you agreed to"
                                        + room_books_phrase(manifest))
            elif not consent:
                raise ConsentNeeded("this app runs a program on your computer as you" + room_books_phrase(manifest))
            ok, why, _until = self._adopted(src, kl, folder_kuri)
            if ok is not True:
                raise ServiceError(f"this version of the app is not adopted by the archive's custodian: {why}")
        rec = self._record(aid)
        name = name or (rec["name"] if rec else manifest["name"])
        self.hosts.check(name, aid)                          # refuse before copying anything
        base = self._dir(aid)
        versions = os.path.join(base, "versions")
        os.makedirs(versions, exist_ok=True)
        dest = os.path.join(versions, version_dir(folder_kuri))
        created = not os.path.isdir(dest)                    # under the app lock: no other install races this
        size = self._copy(src, store, kl, folder_kuri, dest) if created else None
        try:
            self._check_files(aid, dest, manifest)
        except BaseException:
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            raise
        known = ((rec or {}).get("versions") or {}).get(folder_kuri) or {}
        versions_map = dict((rec or {}).get("versions") or {})
        versions_map[folder_kuri] = {"manifest": manifest, "title": manifest["title"],
                                     "size": size if size is not None else known.get("size")}
        previous = rec["version"] if rec and rec["version"] != folder_kuri else (rec or {}).get("previous")
        keep = {folder_kuri, previous} - {None}
        new = {"id": aid, "name": name, "kind": manifest["kind"], "source": src.as_dict(),
               "version": folder_kuri, "previous": previous,
               "versions": {k: v for k, v in versions_map.items() if k in keep},
               "installed": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        old_name = rec["name"] if rec else None
        moved = claimed = False
        try:
            if old_name and old_name != name and self._holds(old_name, aid):
                self.hosts.move(old_name, name, aid)
                moved = True
            elif not self._holds(name, aid):
                self.hosts.claim(name, aid)
                claimed = True
            self._write_record(aid, new)
        except BaseException:
            if created:
                shutil.rmtree(dest, ignore_errors=True)      # only the folder THIS call made
            try:
                if moved:
                    self.hosts.move(name, old_name, aid, check=False)    # the record still says old_name
                elif claimed:
                    self.hosts.release(name)                 # only a name THIS call took, never another's
            except HostError as e:
                log.warning("services: %s.local could not be put back (%s); tidied at the next start", name, e)
            if not rec:
                shutil.rmtree(base, ignore_errors=True)
            raise
        if rec and rec["kind"] == "command" and (rec["version"] != folder_kuri or rec["name"] != name):
            self.apphost.stop(aid)                           # the next visit starts the new version
        self._note_owner(name, aid)                          # after the registry gave it: never on a refusal
        if old_name and old_name != name:
            self._note_owner(old_name, None)
        self._prune(aid, keep={version_dir(v) for v in keep})
        return self._public(new)

    def _check_files(self, aid: str, dest: str, manifest: dict) -> None:
        """The copied version can be served (static: its index is there) or run (command: its root is there, and
        its virtualenv is made now, so a requirement that does not install fails the install, not the first visit)."""
        if manifest["kind"] == "static":
            st = manifest["static"]
            root = os.path.join(dest, *st["root"].split("/")) if st["root"] else dest
            if not os.path.isfile(os.path.join(root, *st["index"].split("/"))):
                raise ServiceError(f"the app's index ({st['root'] or '.'}/{st['index']}) is not among its files")
            return
        from .apphost import AppHostError
        cmd = manifest["command"]
        root = os.path.join(dest, *cmd["root"].split("/")) if cmd["root"] else dest
        if not os.path.isdir(root):
            raise ServiceError(f"the app's command.root ({cmd['root']}) is not among its files")
        try:
            self.apphost.ensure_venv(self._dir(aid), root, manifest)
        except AppHostError as e:
            raise ServiceError(str(e)) from None

    def _code_root(self, rec: dict, manifest: dict) -> str:
        base = os.path.join(self._dir(rec["id"]), "versions", version_dir(rec["version"]))
        root = manifest["command"]["root"]
        return os.path.join(base, *root.split("/")) if root else base

    ADOPTION_TTL = 60.0          # a yes is trusted for a minute
    ADOPTION_NO_TTL = 10.0       # a no (or a failure to ask) is remembered briefly, so a page's 20 requests ask once

    ADOPTION_HUNG = 120.0        # a background re-check still going after this is presumed hung; another may start

    def _adoption_fresh(self, key) -> bool:
        """Whether the cached answer may be used without asking again: a yes for a minute, a no or a failure to ask
        for 10 s; but a yes whose statement runs out within the minute is re-asked every 10 s, so a renewal the
        custodian pushed in time is found before the expiry stops the program."""
        hit = self._adoption_cache.get(key)
        if hit is None:
            return False
        age = time.monotonic() - hit[0]
        if hit[1] is not True:
            return age < self.ADOPTION_NO_TTL
        until = self._adopted_until.get(key)
        if until is not None and until - time.time() < self.ADOPTION_TTL:
            return age < self.ADOPTION_NO_TTL
        return age < self.ADOPTION_TTL

    def _ask_adoption(self, rec: dict, key) -> None:
        """Ask the book now and remember the answer. Only the book itself is opened, not the app's folder: a writer
        who moves the folder away cannot turn an expired adoption into "could not check"."""
        began = time.monotonic()
        src = Source(**rec["source"])
        try:
            kl, _ = self.sites.staging._kl(src.archive, src.book)
            ok, why, until = self._adopted(src, kl, rec["version"])
        except Exception as e:  # noqa: BLE001 — never a yes
            ok, why, until = None, f"could not check whether this version is adopted ({e})", None
        with self._locks_lock:
            hit = self._adoption_cache.get(key)
            if hit is not None and hit[0] > began:
                return                                       # a check that began later already answered
            if ok is True and until is not None:
                self._adopted_until[key] = until
            elif ok is False:
                self._adopted_until.pop(key, None)
            self._adoption_cache[key] = (began, ok, why)    # stamped when the read BEGAN

    def _adoption_now(self, rec: dict, *, wait: bool = True):
        """`(True | False | None, why)` for this version. A cached answer is reused (a yes for a minute, a no or a
        failure to ask for 10 s). Past that, `wait` asks the book now, one check at a time per version; without
        `wait` (a program already running) the cached answer is returned at once and ONE re-check runs in the
        background. Whatever the book says, a version is not adopted after the expiry of the last statement that
        verified for it: an outage cannot carry a program past its adoption."""
        key = (rec["id"], rec["version"])
        if not self._adoption_fresh(key):
            if wait:
                with self._locks_lock:
                    lock = self._adoption_locks.setdefault(key, threading.Lock())
                with lock:                                   # the others wait for this one's answer
                    if not self._adoption_fresh(key):
                        self._ask_adoption(rec, key)
            else:
                now = time.monotonic()
                with self._locks_lock:
                    began = self._adoption_refreshing.get(key)
                    start = began is None or now - began > self.ADOPTION_HUNG   # a hung check does not block
                    if start:
                        self._adoption_refreshing[key] = now
                if start:
                    def refresh():
                        try:
                            self._ask_adoption(rec, key)
                        finally:
                            with self._locks_lock:
                                if self._adoption_refreshing.get(key) == now:
                                    del self._adoption_refreshing[key]
                    threading.Thread(target=refresh, name="adoption-check", daemon=True).start()
        hit = self._adoption_cache.get(key)
        ok, why = (hit[1], hit[2]) if hit else (None, "not checked yet")
        until = self._adopted_until.get(key)
        if until is not None and time.time() >= until:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
            return False, (f"the adoption statement expired at {stamp}: the custodian signs a new one to keep "
                           f"adopting this version")
        return ok, why

    def _adoption_refusal(self, rec: dict, *, running: bool) -> Optional[str]:
        """None when this version may run; else why not. A start needs a yes, asked now. A program already running
        is judged without waiting (the cached answer, re-checked in the background) and is stopped only on a
        definite no or a lapsed expiry, never because the book could not be read just then."""
        ok, why = self._adoption_now(rec, wait=not running)
        if ok is True or (running and ok is None):
            return None
        if ok is None:
            return f"could not check whether the archive's custodian adopted this version: {why}"
        return f"this version is no longer adopted by the archive's custodian: {why}"

    def _still_adopted(self, rec: dict) -> None:
        """A yes, asked now, or AppHostError naming why (switching back to a previous version)."""
        from .apphost import AppHostError
        why = self._adoption_refusal(rec, running=False)
        if why:
            raise AppHostError(why)

    def _adoption_gate(self, rec: dict):
        """What the app host asks, under its start lock, before every start and restart (`running=False`), and on
        its watch about every 2 s while the program runs (`running=True`): None, or why it may not run."""
        return lambda running: self._adoption_refusal(rec, running=running)

    def _ensure_running(self, rec: dict, *, retry: bool = False):
        from .apphost import AppHostError
        aid, version, name = rec["id"], rec["version"], rec["name"]
        if self.apphost.running(aid, version) is not None:
            why = self._adoption_refusal(rec, running=True)
            if why:
                log.warning("services: stopping %s: %s", name, why)
                self.apphost.stop(aid, version=version, why=why)
                raise AppHostError(why)
        manifest = rec["versions"][version]["manifest"]

        def still_current():
            now = self._record(aid)
            return now is not None and now["version"] == version and now["name"] == name

        return self.apphost.start(aid, version, name, self._dir(aid), version_dir(version),
                                  self._code_root(rec, manifest), manifest, retry_failed=retry,
                                  still_current=still_current, allowed=self._adoption_gate(rec))

    def start(self, aid: str) -> dict:
        """Start (or restart after a failure) a command app now."""
        with self._app_lock(aid):
            rec = self._require(aid)
            if rec["kind"] != "command":
                raise ServiceError("only an app that runs a program is started or stopped")
            self.apphost.stop(aid)
        from .apphost import AppHostError
        try:
            self._ensure_running(rec, retry=True)
        except AppHostError as e:
            raise ServiceError(str(e)) from None
        return {"id": aid, **self.apphost.status(aid)}

    def stop(self, aid: str) -> dict:
        self._require(aid)
        self.apphost.stop(aid)
        return {"id": aid, **self.apphost.status(aid)}

    def _holds(self, name: str, aid: str) -> bool:
        return (self.hosts.apps().get(name) or {}).get("app") == aid

    def _prune(self, aid: str, keep: set) -> None:
        """Remove the versions not in `keep` (version folders), and every virtualenv no kept version uses. A
        virtualenv is named by what it is made of (apphost.VenvPlan), so the kept versions' are asked for their
        names; when one cannot say (no Python for apps here, a file missing), no virtualenv is removed."""
        from .apphost import AppHostError
        base = self._dir(aid)
        folder = os.path.join(base, "versions")
        if os.path.isdir(folder):
            for v in os.listdir(folder):
                if v not in keep and ".partial-" not in v:
                    shutil.rmtree(os.path.join(folder, v), ignore_errors=True)
        venvs = os.path.join(base, "venvs")
        rec = self._record(aid)
        if not os.path.isdir(venvs) or rec is None or rec.get("kind") != "command":
            return
        used = set()
        try:
            for kuri, v in rec["versions"].items():
                manifest = v.get("manifest") or {}
                if version_dir(kuri) in keep and manifest.get("kind") == "command":
                    used.add(self.apphost.venv_key(self._code_root({**rec, "version": kuri}, manifest), manifest))
        except (AppHostError, OSError) as e:
            log.warning("services: %s: keeping every virtualenv (%s)", aid, e)
            return
        used.add(self.apphost.venv_in_use(aid))          # the program running now keeps its own, whatever changed
        from .apphost import remove_venv
        for v in os.listdir(venvs):
            if v not in used and ".partial-" not in v:
                remove_venv(os.path.join(venvs, v))

    def check_update(self, aid: str) -> dict:
        rec = self._require(aid)
        _store, _kl, folder_kuri = self._open(Source(**rec["source"]))
        return {"id": aid, "installed": rec["version"], "available": folder_kuri,
                "update": folder_kuri != rec["version"]}

    def update(self, aid: str, version: Optional[str] = None, consent: bool = False) -> dict:
        with self._app_lock(aid):
            rec = self._require(aid)                         # read under the lock: a rename just now is seen
            s = rec["source"]
            src = Source(s["archive"], s["book"], s["folder"], s["ref"])
            # pressing Update on an app the person ALREADY agreed to run (a command app) is their yes for its new
            # version, whose adoption is still checked, UNLESS the new version asks the room for more books or more
            # access (then `_install` asks again); a static app whose new version runs a program needs a yes
            agreed = (rec.get("versions") or {}).get(rec["version"], {}).get("manifest")
            return self._install(src, aid, rec["name"], version, consent=consent, agreed=agreed)

    def rollback(self, aid: str) -> dict:
        """Switch back to the previous version (its files and its manifest); the current one becomes the previous."""
        with self._app_lock(aid):
            rec = self._require(aid)
            prev = rec.get("previous")
            if (not prev or prev not in rec["versions"]
                    or not os.path.isdir(os.path.join(self._dir(aid), "versions", version_dir(prev)))):
                raise ServiceError("there is no previous version to switch back to")
            if (rec["versions"][prev].get("manifest") or {}).get("kind") == "command":
                from .apphost import AppHostError
                try:
                    self._adoption_cache.pop((aid, prev), None)
                    self._still_adopted({**rec, "version": prev})
                except AppHostError as e:
                    raise ServiceError(str(e)) from None
            rec["version"], rec["previous"] = prev, rec["version"]
            self._write_record(aid, rec)
            self.apphost.stop(aid)
            return self._public(rec)

    def rename(self, aid: str, name: str) -> dict:
        with self._app_lock(aid):
            rec = self._require(aid)
            if name == rec["name"]:
                return self._public(rec)
            old = rec["name"]
            self.hosts.move(old, name, aid)                  # one save: both names change, or neither
            rec["name"] = name
            try:
                self._write_record(aid, rec)
            except OSError:
                try:
                    self.hosts.move(name, old, aid, check=False)     # put the name back: the record says `old`
                except HostError as e:
                    log.warning("services: %s.local could not be put back (%s); tidied at the next start", old, e)
                raise
            self._note_owner(name, aid)
            self._note_owner(old, None)
            self.apphost.stop(aid)                           # it was told its name at start
            return self._public(rec)

    def uninstall(self, aid: str) -> None:
        with self._app_lock(aid):
            rec = self._require(aid)
            if self._holds(rec["name"], aid):
                self.hosts.release(rec["name"])              # a failed save raises: the files stay
            self._note_owner(rec["name"], None)
            # the record goes FIRST: a start already on its way then finds the app gone (still_current) and does not
            # spawn into a folder about to be deleted
            try:
                os.replace(os.path.join(self._dir(aid), "install.json"),
                           os.path.join(self._dir(aid), "install.json.removed"))
            except OSError:
                pass
            self.apphost.stop(aid)
            shutil.rmtree(self._dir(aid), ignore_errors=True)

    def _require(self, aid: str) -> dict:
        rec = self._record(aid)
        if rec is None:
            raise ServiceNotFound(f"no app {aid!r}")
        return rec

    @staticmethod
    def _public(rec: dict) -> dict:
        cur = rec["versions"].get(rec["version"]) or {}
        return {"id": rec["id"], "name": rec["name"], "kind": rec["kind"], "source": rec["source"],
                "version": rec["version"], "previous": rec.get("previous"), "installed": rec.get("installed"),
                "title": cur.get("title"), "size": cur.get("size"), "manifest": cur.get("manifest")}

    def list(self) -> list:
        out = []
        if os.path.isdir(self.root):
            rows = {r.target: r for r in self.hosts.rows() if r.kind == "app"}
            for aid in sorted(os.listdir(self.root)):
                if not _ID.match(aid):
                    continue
                rec = self._record(aid)
                if rec is None:
                    continue
                row = rows.get(aid)
                pub = self._public(rec)
                pub.pop("manifest", None)
                out.append({**pub, "host": f"{rec['name']}.local", "url": f"https://{rec['name']}.local/",
                            "state": row.state if row else "unnamed",
                            "program": self.apphost.status(aid) if rec["kind"] == "command" else None})
        return out

    # ── serving ────────────────────────────────────────────────────────────────────────────────────────────

    def _served_root(self, rec: dict, manifest: dict) -> str:
        base = os.path.join(self._dir(rec["id"]), "versions", version_dir(rec["version"]))
        root = manifest["static"]["root"]
        return os.path.join(base, *root.split("/")) if root else base

    def resolve_file(self, rec: dict, url_path: str):
        """A URL path → ("file", path, status) | ("redirect", location) | ("missing",). Never leaves the app."""
        manifest = (rec["versions"].get(rec["version"]) or {}).get("manifest")
        if not manifest or manifest.get("kind") != "static":
            return ("missing",)
        try:
            segs = _clean_rel(url_path.lstrip("/"), "path")
        except ServiceError:
            return ("missing",)
        root = self._served_root(rec, manifest)
        st = manifest["static"]

        def file_at(parts):
            p = os.path.join(root, *parts)
            return p if _inside(root, p) and os.path.isfile(p) and not os.path.islink(p) else None

        index = st["index"].split("/")
        if not segs or url_path.endswith("/"):
            got = file_at(segs + index)
            if got:
                return ("file", got, 200)
        else:
            got = file_at(segs)
            if got:
                return ("file", got, 200)
            if os.path.isdir(os.path.join(root, *segs)) and file_at(segs + index):
                return ("redirect", "/" + "/".join(segs) + "/")
            got = file_at(segs[:-1] + [segs[-1] + ".html"])
            if got:
                return ("file", got, 200)
        if st.get("fallback"):
            got = file_at(st["fallback"].split("/"))
            if got:
                return ("file", got, 200)
        got = file_at(["404.html"])
        if got:
            return ("file", got, 404)
        return ("missing",)

    async def serve(self, request, row):
        """The app host (`app.state.serve_app`): only this app's files, only GET/HEAD, the §8 headers on EVERY
        response (errors included). Never falls through to the room."""
        from fastapi.responses import PlainTextResponse
        headers = dict(SECURITY_HEADERS)
        try:
            rec = self._record(row.target) if _ID.match(row.target or "") else None
            if rec is not None and rec.get("kind") == "command":
                return await self._proxy(request, row, rec)
            resp = self._answer(request, row, headers)
        except Exception as e:  # noqa: BLE001 — a failure is a 500 that still carries the headers
            log.warning("services: serving %s%s failed: %s", row.host, request.scope.get("path"), e)
            return PlainTextResponse("this app could not be served\n", status_code=500, headers=headers)
        if resp.status_code < 500 and getattr(resp, "app_installed", False) and self._take_clear(row.name):
            resp.headers["Clear-Site-Data"] = CLEAR
        return resp

    async def _proxy(self, request, row, rec):
        """A command app: the request goes to its program on 127.0.0.1:<port>, streamed both ways. The room sets
        Host, the service key and X-Forwarded-Proto/Host and drops any a client sent (and any header name with an
        underscore, which some servers fold into a dash name); refuses a write from another site; never goes
        through an HTTP proxy the room was started with; rewrites a redirect to the program's own loopback
        address back to a path; drops CORS headers (plan §8: none are ever sent); and lays the own-origin headers
        over the response (the app's CSP is kept, `frame-ancestors 'self'` added beside it)."""
        import httpx
        from fastapi.responses import PlainTextResponse, StreamingResponse
        from starlette.concurrency import run_in_threadpool

        from .apphost import AppHostError
        plain = dict(SECURITY_HEADERS)
        if request.headers.get("service-worker"):
            return PlainTextResponse("no service workers on a .local name\n", status_code=403, headers=plain)
        raw_path = request.scope.get("raw_path") or request.scope.get("path", "/").encode()
        if not raw_path.startswith(b"/") or raw_path.startswith(b"//"):
            return PlainTextResponse("a request for a path is all an app takes\n", status_code=400, headers=plain)
        host = request.headers.get("host") or row.host
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            sfs = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            # both must agree when present: Sec-Fetch-Site (unforgeable by page script) and the Origin
            ok = (sfs is None or sfs in ("same-origin", "none")) and \
                origin in (None, f"https://{host}", f"https://{row.host}")
            if not ok:
                return PlainTextResponse("a write from another site is refused\n", status_code=403, headers=plain)
        try:
            run = await run_in_threadpool(self._ensure_running, rec)
        except AppHostError as e:
            return PlainTextResponse(f"{row.host} is not running:\n{e}\n", status_code=503, headers=plain)
        query = request.scope.get("query_string") or b""
        try:
            url = httpx.URL(scheme="http", host="127.0.0.1", port=run.port, raw_path=raw_path + (b"?" + query
                                                                                              if query else b""))
        except Exception:  # noqa: BLE001 — anything httpx will not take as a path is refused, not a 500
            return PlainTextResponse("a request for a path is all an app takes\n", status_code=400, headers=plain)
        conn_named = {t.strip().lower().encode() for t in (request.headers.get("connection") or "").split(",")
                      if t.strip()}
        fwd = [(k, v) for k, v in request.headers.raw
               if k.lower() not in _HOP_REQ and k.lower() not in conn_named and b"_" not in k
               and not k.lower().startswith(b"x-forwarded-")]
        fwd += [(b"host", host.encode("latin-1")), (b"x-mnem-service-key", run.key.encode()),
                (b"x-forwarded-proto", b"https"), (b"x-forwarded-host", host.encode("latin-1"))]
        has_body = (request.headers.get("content-length") not in (None, "", "0")
                    or "chunked" in (request.headers.get("transfer-encoding") or "").lower())
        client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None), follow_redirects=False,
                                   trust_env=False, verify=False)     # loopback http: no proxy, no TLS context
        try:
            up = await client.send(client.build_request(request.method, url, headers=fwd,
                                                        content=request.stream() if has_body else None),
                                   stream=True)
        except Exception as e:  # noqa: BLE001 — the program did not answer: 502 with the headers
            await client.aclose()
            return PlainTextResponse(f"{row.host} did not answer ({type(e).__name__})\n", status_code=502,
                                     headers=plain)

        import anyio
        from starlette.background import BackgroundTask

        async def close():
            with anyio.CancelScope(shield=True):             # a disconnect must not skip closing
                await up.aclose()
                await client.aclose()

        async def body():
            try:
                async for chunk in up.aiter_raw():
                    yield chunk
            finally:                                         # done, error, disconnect
                await close()

        # the background task closes too, for a response cancelled before its body was ever iterated
        out = StreamingResponse(body(), status_code=up.status_code, background=BackgroundTask(close))
        up_conn = {t.strip().lower().encode() for t in (up.headers.get("connection") or "").split(",") if t.strip()}
        keep = []
        for k, v in up.headers.raw:
            lk = k.lower()
            if lk in _HOP_RESP or lk in _OURS or lk in up_conn or lk.startswith(b"access-control-"):
                continue
            if lk == b"location":
                v = _local_location(v, run.port)
            keep.append((lk, v))
        ours = [(k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items() if k != "Cache-Control"]
        if not any(k == b"cache-control" for k, _ in keep):
            ours.append((b"cache-control", b"no-cache"))
        out.raw_headers = keep + ours
        if self._take_clear(row.name):
            out.raw_headers.append((b"clear-site-data", CLEAR.encode()))
        return out

    async def serve_websocket(self, scope, receive, send, row):
        """A WEBSOCKET to a command app (R4b): only on its own `wss://<name>.local`, only from a page of that origin
        (or a client that sends no Origin), relayed to its program on 127.0.0.1:<port> with the service key and the
        forwarding headers set by the room exactly as `_proxy` does, never through an HTTP proxy the room was
        started with. A refusal comes before the handshake is accepted, so the browser sees a failed handshake;
        after that, either side closing closes the other, and a program that stops (Stop, an update, an expired
        adoption) ends its websockets."""
        from starlette.concurrency import run_in_threadpool
        from websockets.asyncio.client import connect

        from .apphost import AppHostError

        async def refuse(why: str):
            log.info("services: websocket to %s refused: %s", row.host, why)
            await send({"type": "websocket.close", "code": 1008})

        rec = self._record(row.target) if _ID.match(row.target or "") else None
        if rec is None or rec.get("kind") != "command":
            return await refuse("this app runs no program")
        headers = scope.get("headers") or []
        host = next((v.decode("latin-1") for k, v in headers if k == b"host"), row.host)
        origin = next((v.decode("latin-1") for k, v in headers if k == b"origin"), None)
        if origin is not None and origin not in (f"https://{host}", f"https://{row.host}"):
            return await refuse("another site's page")                # cross-site websocket hijacking
        raw_path = scope.get("raw_path") or scope.get("path", "/").encode()
        if not raw_path.startswith(b"/") or raw_path.startswith(b"//") or not _WS_PATH.match(raw_path):
            return await refuse("not a path")
        first = await receive()
        if first.get("type") != "websocket.connect":
            return
        try:
            run = await run_in_threadpool(self._ensure_running, rec)
        except AppHostError as e:
            return await refuse(str(e).splitlines()[0] if str(e) else "not running")
        query = scope.get("query_string") or b""
        if not re.fullmatch(re.escape(row.host) + r"(:\d{1,5})?", host):
            host = row.host                                  # the registry's name is what the program is told
        # the URI names the app's host, so that is the Host the program sees; the socket goes to its loopback port
        uri = f"ws://{host}" + (raw_path + (b"?" + query if query else b"")).decode("latin-1")
        protocols = [p.strip() for k, v in headers if k == b"sec-websocket-protocol"
                     for p in v.decode("latin-1").split(",") if p.strip()]
        conn_named = {t.strip().lower().encode() for k, v in headers if k == b"connection"
                      for t in v.decode("latin-1").split(",") if t.strip()}
        fwd = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in headers
               if k.lower() not in _HOP_REQ and k.lower() not in conn_named and b"_" not in k
               and not k.lower().startswith((b"x-forwarded-", b"sec-websocket-"))]
        fwd += [("X-Mnem-Service-Key", run.key), ("X-Forwarded-Proto", "https"),
                ("X-Forwarded-Host", host)]
        try:
            # proxy=None: a room started with HTTPS_PROXY/ALL_PROXY set must not send the key to that proxy
            up = await connect(uri, additional_headers=fwd, subprotocols=protocols or None, proxy=None,
                               max_size=WS_MAX_MESSAGE, open_timeout=10, user_agent_header=None,
                               ping_interval=None,       # the room pings the browser; a busy program is not cut off
                               logger=_WS_LOG, host="127.0.0.1", port=run.port)
        except Exception as e:  # noqa: BLE001 — the program would not take it: the handshake fails
            return await refuse(f"the app did not accept the websocket ({type(e).__name__})")
        try:
            await self._relay_websocket(rec, up, protocols, receive, send, refuse)
        finally:
            import anyio
            with anyio.CancelScope(shield=True):             # whatever happened, the program's side is closed
                try:
                    await up.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _relay_websocket(self, rec, up, protocols, receive, send, refuse):
        """Accept the page's websocket and pump messages both ways until either side closes. (The program's
        handshake response headers, e.g. Set-Cookie, are not passed to the page: a websocket handshake carries
        none a page can use.)"""
        import asyncio

        from websockets.exceptions import ConnectionClosed
        if up.subprotocol is not None and up.subprotocol not in protocols:
            await up.close(1002)
            return await refuse("the app chose a subprotocol the page did not offer")
        await send({"type": "websocket.accept", "subprotocol": up.subprotocol})   # may raise: the page left
        closed = {"browser": False}

        async def browser_to_app():
            while True:
                m = await receive()
                if m["type"] == "websocket.receive":
                    await up.send(m["text"] if m.get("text") is not None else (m.get("bytes") or b""))
                elif m["type"] == "websocket.disconnect":
                    closed["browser"] = True
                    code = m.get("code") or 1001
                    await up.close(code if _sendable(code) else 1001)       # 1005/1006: the page went away
                    return

        async def app_to_browser():
            try:
                async for data in up:
                    if isinstance(data, str):
                        await send({"type": "websocket.send", "text": data})
                    else:
                        await send({"type": "websocket.send", "bytes": data})
            except ConnectionClosed:
                pass

        tasks = [asyncio.ensure_future(browser_to_app()), asyncio.ensure_future(app_to_browser())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 — a dead side is already closed
                    pass        # (a cancellation of THIS task still ends it: the caller's finally closes upstream)
            if not closed["browser"]:
                code = up.close_code
                if not _sendable(code):
                    # the program went without a close frame: stopped on purpose (Stop, an update, an expired
                    # adoption) is "going away"; anything else is an error
                    code = 1001 if self.apphost.status(rec["id"]).get("state") == "stopped" else 1011
                try:
                    await send({"type": "websocket.close", "code": code,
                                "reason": (up.close_reason or "")[:120]})
                except Exception:  # noqa: BLE001 — the browser went at the same moment
                    pass

    def _answer(self, request, row, headers):
        from fastapi.responses import PlainTextResponse, RedirectResponse

        from .sites import content_type
        rec = self._record(row.target) if _ID.match(row.target or "") else None
        if rec is None:
            return PlainTextResponse(f"{row.host} is not installed\n", status_code=404, headers=headers)
        resp = self._answer_installed(request, rec, headers)
        resp.app_installed = True                            # only then may it carry the one-shot clear
        return resp

    def _answer_installed(self, request, rec, headers):
        from fastapi.responses import PlainTextResponse, RedirectResponse

        from .sites import content_type
        if request.method not in ("GET", "HEAD"):
            return PlainTextResponse("an installed app only serves its files\n", status_code=405,
                                     headers={**headers, "Allow": "GET, HEAD"})
        if request.headers.get("service-worker"):
            return PlainTextResponse("no service workers on a .local name\n", status_code=403, headers=headers)
        path = request.scope.get("path") or "/"              # decoded, untruncated (url.path stops at a %3F)
        got = self.resolve_file(rec, path)
        if got[0] == "redirect":
            q = request.scope.get("query_string", b"").decode("latin-1")
            return RedirectResponse(got[1] + (f"?{q}" if q else ""), status_code=301, headers=headers)
        if got[0] == "missing":
            return PlainTextResponse("not found in this app\n", status_code=404, headers=headers)
        _, fpath, status = got
        return _FileResponse(fpath, status_code=status, media_type=content_type(fpath), headers=headers)


#: the largest websocket message relayed either way (the room's own server takes up to uvicorn's 16 MB)
WS_MAX_MESSAGE = 16 * 1024 * 1024
_WS_PATH = re.compile(rb"^[\x21-\x7e]*$")              # printable ASCII, no spaces or controls


#: the websocket client's own logger, held at INFO: at DEBUG it would log the handshake, service key included
_WS_LOG = logging.getLogger("readingroom.services.ws")
_WS_LOG.setLevel(logging.INFO)


def _sendable(code) -> bool:
    """A close code a peer may send (RFC 6455 §7.4: 1005, 1006 and 1015 are reserved for reporting)."""
    return isinstance(code, int) and (code in (1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013,
                                               1014) or 3000 <= code <= 4999)


#: request headers never passed to an app's program (hop-by-hop, or the room's own to set)
_HOP_REQ = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te", b"trailer",
            b"transfer-encoding", b"upgrade", b"host", b"x-mnem-service-key", b"forwarded"}
#: response headers never passed back (hop-by-hop), and the own-origin ones the room sets itself (an app's CSP is
#: kept: the room's frame-ancestors policy is ADDED as a second header, and browsers enforce both)
_HOP_RESP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te", b"trailer",
             b"transfer-encoding", b"upgrade"}
_OURS = {b"x-frame-options", b"cross-origin-opener-policy", b"cross-origin-resource-policy",
         b"x-content-type-options", b"referrer-policy", b"clear-site-data"}


def _local_location(value: bytes, port: int) -> bytes:
    """A redirect the program sends to its own loopback address (`http://127.0.0.1:<port>/x`) becomes the path
    `/x`: the browser stays on `https://<name>.local`, behind the proxy, and never learns the port."""
    for prefix in (f"http://127.0.0.1:{port}".encode(), f"http://localhost:{port}".encode()):
        if value.lower().startswith(prefix):
            rest = value[len(prefix):].lstrip(b"/\\")      # never `//host` or `/\host` (protocol-relative)
            return b"/" + rest
    return value


def _range_ok(value: Optional[str], size: int) -> bool:
    """Whether a Range header is one Starlette will answer with a 206 (else it builds a bare 416/400 response that
    drops our headers): `bytes=` with well-formed, satisfiable ranges."""
    if not value:
        return True
    if size <= 0:
        return False                                  # Starlette answers any range on an empty file with a 416
    m = re.fullmatch(r"\s*bytes\s*=\s*(.+)", value)
    if not m:
        return False
    for part in m.group(1).split(","):
        pm = re.fullmatch(r"\s*(\d*)\s*-\s*(\d*)\s*", part)
        if not pm or (pm.group(1) == "" and pm.group(2) == ""):
            return False
        start, end = pm.group(1), pm.group(2)
        if start and (int(start) >= size or (end and int(end) < int(start))):
            return False
        if not start and int(end) == 0:
            return False
    return True


try:
    from fastapi.responses import FileResponse as _BaseFileResponse
except ImportError:  # pragma: no cover
    _BaseFileResponse = object


class _FileResponse(_BaseFileResponse):
    """A FileResponse that answers a Range it cannot satisfy with the WHOLE file (allowed by RFC 9110) instead of a
    bare 416/400 without the app host's headers. A satisfiable Range still gets its 206."""

    async def __call__(self, scope, receive, send):
        headers = [(k, v) for k, v in scope.get("headers", []) if k != b"range"]
        rng = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"range"), None)
        if rng is not None:
            try:
                size = os.stat(self.path).st_size
            except OSError:
                size = -1
            if size < 0 or not _range_ok(rng, size):
                scope = {**scope, "headers": headers}
        started = False

        async def tracked(message):
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await super().__call__(scope, receive, tracked)
        except (RuntimeError, OSError):
            if started:
                raise                                  # headers already sent: nothing clean left to say
            # the file went away between choosing it and sending it (pruned, uninstalled): Starlette fails before
            # starting the response, so a 500 that keeps the app host's headers can still be sent
            from fastapi.responses import PlainTextResponse
            keep = {k: v for k, v in self.headers.items() if k.lower() not in ("content-length", "content-type",
                                                                                "etag", "last-modified")}
            await PlainTextResponse("this app could not be served\n", status_code=500, headers=keep)(scope, receive, send)


#: every response on an app's host (plan §8): its own origin, nobody else's frame, no sniffing, no referrer
SECURITY_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'self'",
    "X-Frame-Options": "SAMEORIGIN",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}

#: every response on an ARCHIVE's .local host: never framed (not even by its own origin, where an app may once have
#: run), its popups cut from whoever opened them, no referrer
ARCHIVE_HOST_HEADERS = {
    "Cache-Control": "no-store",                       # a later owner of the name must find no record in the cache
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "noopener-allow-popups",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
#: what a browser may load from an archive's .local host: pages, and the images/styles/fonts they use. Never a
#: script read (`fetch`, a worker, a frame): the room's permalink pages run no script, so a script reading one is
#: something else running on that origin
ARCHIVE_HOST_DESTS = ("document", "image", "style", "font")


def archive_host_refusal(request) -> Optional[str]:
    """Why a request to an archive's .local host is refused, or None. Requests without Sec-Fetch-Dest (curl, the
    mnempass extension's own reads) are not browsers' script reads and pass."""
    if request.headers.get("service-worker"):
        return "no service workers on a .local name"
    dest = request.headers.get("sec-fetch-dest")
    if dest is not None and dest not in ARCHIVE_HOST_DESTS:
        return f"an archive's .local name serves pages, not {dest} requests"
    return None


def mount_services(app, svc: ServiceService) -> None:
    """The Services panel (`/services`) and its API. Writes go through the room's same-origin guard like every
    other write; installing writes nothing to any chain."""
    from fastapi import Form
    from fastapi.responses import HTMLResponse, JSONResponse
    from starlette.concurrency import run_in_threadpool

    from .hosts import HostSaveError

    def _err(e: Exception) -> JSONResponse:
        if isinstance(e, ServiceNotFound):
            return JSONResponse({"error": str(e)}, status_code=404)
        if isinstance(e, (HostSaveError, OSError)):
            return JSONResponse({"error": str(e)}, status_code=503)
        if isinstance(e, (HostError, VersionMoved)):
            return JSONResponse({"error": str(e)}, status_code=409)
        if isinstance(e, ConsentNeeded):
            return JSONResponse({"error": str(e), "consent_needed": True}, status_code=428)
        return JSONResponse({"error": str(e)}, status_code=400)

    async def _run(fn, *a, **kw):
        try:
            return await run_in_threadpool(fn, *a, **kw)
        except (ServiceError, HostError, JoinError, OSError) as e:
            return _err(e)

    @app.get("/services", response_class=HTMLResponse)
    def services_page() -> HTMLResponse:
        return app.state.render("services.html")

    @app.get("/api/services")
    async def list_services():
        out = await _run(svc.list)
        return out if isinstance(out, JSONResponse) else {"services": out}

    @app.post("/api/services/preview")
    async def preview(archive: str = Form(...), book: str = Form(...), folder: str = Form(...),
                      ref: str = Form("")):
        return await _run(svc.preview, archive, book, folder, ref)

    @app.post("/api/services/install")
    async def install(archive: str = Form(...), book: str = Form(...), folder: str = Form(...),
                      ref: str = Form(""), name: str = Form(""), version: str = Form(""), consent: str = Form("")):
        return await _run(svc.install, archive, book, folder, ref, name or None, version or None, consent == "yes")

    @app.get("/api/services/{aid}/check")
    async def check(aid: str):
        return await _run(svc.check_update, aid)

    @app.post("/api/services/{aid}/update")
    async def update(aid: str, version: str = Form(""), consent: str = Form("")):
        return await _run(svc.update, aid, version or None, consent == "yes")

    @app.post("/api/services/{aid}/start")
    async def start(aid: str):
        return await _run(svc.start, aid)

    @app.post("/api/services/{aid}/stop")
    async def stop(aid: str):
        return await _run(svc.stop, aid)

    @app.post("/api/services/{aid}/rollback")
    async def rollback(aid: str):
        return await _run(svc.rollback, aid)

    @app.post("/api/services/{aid}/rename")
    async def rename(aid: str, name: str = Form(...)):
        return await _run(svc.rename, aid, name)

    @app.delete("/api/services/{aid}")
    async def uninstall(aid: str):
        out = await _run(svc.uninstall, aid)
        return out if isinstance(out, JSONResponse) else {"uninstalled": aid}
