"""Open as website: a folder of a book that holds `index.html`, browsed as a site.

WHY EACH SITE HAS ITS OWN ORIGIN. A site is book-authored HTML and JavaScript. Served on the room's own
origin it would run same-origin with the signing API: a co-writer's page could stage and push with YOUR key
(the reason the media route refuses `text/html` inline). So a site is never served on the room's origin. It
is served at `http://s-<id>.localhost:<port>/`, a host of its own:

- its scripts are CROSS-SITE to the room (`s-<id>.localhost` and `127.0.0.1` share no registrable domain), so
  the room's writers refuse them on `Sec-Fetch-Site`, and its reads come back opaque (no CORS anywhere);
- that host answers ONLY the site's own files (`server.py` routes a `*.localhost` host here before any room
  route), so `/api/…` on the site's origin is a 404, never the room's API;
- one site cannot read another: each `(archive, book, folder, ref)` is its own origin, with its own storage;
- it is at the HOST ROOT, so absolute links (`/_next/static/…`, `/css/site.css`) resolve as they do on a
  real domain, as well as relative ones.

`*.localhost` resolves to loopback in Chrome, Edge, Firefox and Safari on current macOS without any DNS
(RFC 6761); the label is a hash, so the address is stable across restarts (the registry is kept on disk).

WHERE THE BYTES COME FROM. The book, through the room's own read path: the anchored tree at the book's live
root, with the batch STAGED in this room laid over it (so a site can be looked at before it is pushed), each
leaf unsealed with the book key exactly as the folder view does. A data-book upload is a record
(`index.html.yobj`) naming its bytes by address; the record is followed to the bytes. A code book is read
either from its working copy (`/worktrees/<branch>/…`, plain files) or, with `ref`, from a commit's tree.
Nothing is copied out of the archive; nothing here writes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Optional, Tuple, Union

from .browse import BrowseService, ChunkedMedia, _media_by_kuri
from .session import JoinError, _call

#: a site's host label: `s-` + 16 base32 characters (80 bits of a blake2b over the site's coordinates)
LABEL = re.compile(r"^s-[a-z2-7]{16}$")
SITE_HOST_SUFFIX = ".localhost"
#: how long one read of a book's live root is reused: a page and its 30 subresources then cost ONE chain
#: read, and a push shows up within a reload or two
ROOT_TTL = 3.0
_FOLDER_CACHE_MAX = 4096

# what a browser needs to RUN a site: the types it refuses as `application/octet-stream` + nosniff
# (a module script, a stylesheet, a font, wasm) are named here rather than left to the platform's table
_TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".cjs": "text/javascript; charset=utf-8",
    ".json": "application/json", ".map": "application/json", ".webmanifest": "application/manifest+json",
    ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
    ".xml": "application/xml", ".rss": "application/rss+xml", ".atom": "application/atom+xml",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".wasm": "application/wasm", ".pdf": "application/pdf", ".vtt": "text/vtt",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".wav": "audio/wav",
    ".flac": "audio/flac", ".opus": "audio/opus",
}


def content_type(name: str) -> str:
    ext = os.path.splitext(name.lower())[1]
    return _TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


@dataclass(frozen=True)
class Site:
    archive: str
    book: str
    folder: str          # "/" or "/a/b/" — the folder holding index.html
    ref: str = ""        # "" = the book's tree (uploads, a code book's working copy); else a code ref
    kind: str = ""       # "" = a website (Open as website); "deck" = a presentation, framed by the room's player
                         # under a stricter policy (docs/presentations-plan.md §3) — its own origin either way;
                         # "reel" = an AI session's version folder, framed by the reel player under that same policy

    @property
    def label(self) -> str:
        return site_label(self.archive, self.book, self.folder, self.ref, self.kind)


#: the kinds a site host may be; anything else in a hand-edited registry row is dropped
SITE_KINDS = ("", "deck", "reel")
#: the kinds framed by a room player under the deck host's stricter policy (sites_api.deck_headers)
FRAMED_KINDS = ("deck", "reel")


def site_label(archive: str, book: str, folder: str, ref: str = "", kind: str = "") -> str:
    # the kind joins the hash only when it is set, so every website's address from before decks stays the same;
    # a folder opened as a website and as a deck is two origins, each with its own headers
    parts = (archive, book, folder, ref) + (("kind:" + kind,) if kind else ())
    h = hashlib.blake2b("\0".join(parts).encode(), digest_size=10).digest()
    return "s-" + base64.b32encode(h).decode().lower()


def _segments(path: str, what: str) -> list:
    if any(c < " " or c in "\\\x7f" for c in path):
        raise JoinError(f"{what}: no control characters or backslashes")
    segs = [s for s in path.split("/") if s]
    if any(s in (".", "..") for s in segs):
        raise JoinError(f"{what}: no '.' or '..' segments")
    return segs


def norm_folder(folder: str) -> str:
    segs = _segments(folder or "/", "folder")
    return "/" + "".join(s + "/" for s in segs)


def site_host_label(host: str) -> Optional[str]:
    """`s-<id>` when `host` (a Host header, port and all) is a site host, else None. Any other
    `*.localhost` name is not ours and is refused by the caller."""
    name = (host or "").strip().lower()
    if name.startswith("["):
        return None
    name = name.rsplit(":", 1)[0] if ":" in name else name
    if not name.endswith(SITE_HOST_SUFFIX):
        return None
    label = name[: -len(SITE_HOST_SUFFIX)]
    return label if LABEL.match(label) else ""


class SiteRegistry:
    """label → Site, kept on disk (names only, never a key) so a bookmarked site address survives a
    restart of the room."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._sites: dict = {}
        try:
            with open(path, encoding="utf-8") as f:
                for label, row in (json.load(f) or {}).items():
                    try:
                        site = Site(**{k: row.get(k, "") or "" for k in ("archive", "book", "folder", "ref", "kind")})
                        ok = site.kind in SITE_KINDS and site.label == label
                    except (TypeError, AttributeError):
                        continue                         # one bad row never costs the others
                    if ok:          # a hand-edited row cannot point a label elsewhere
                        self._sites[label] = site
        except (OSError, ValueError, TypeError):
            pass

    def add(self, site: Site) -> str:
        label = site.label
        with self._lock:
            if self._sites.get(label) != site:
                self._sites[label] = site
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({k: asdict(v) for k, v in self._sites.items()}, f, indent=1, sort_keys=True)
                os.replace(tmp, self.path)
        return label

    def get(self, label: str) -> Optional[Site]:
        with self._lock:
            return self._sites.get(label)

    # what the person agreed to: label -> digest of the host list they were shown. A site whose manifest changes
    # no longer matches, so its new hosts are not added until the person is shown them.
    def consented(self, label: str) -> str:
        try:
            with open(self.path + ".consent", encoding="utf-8") as f:
                return str((json.load(f) or {}).get(label, ""))
        except (OSError, ValueError, TypeError, AttributeError):
            return ""

    def consent(self, label: str, digest: str) -> None:
        with self._lock:
            try:
                with open(self.path + ".consent", encoding="utf-8") as f:
                    rows = json.load(f) or {}
            except (OSError, ValueError):
                rows = {}
            rows[label] = digest
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".consent.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rows, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path + ".consent")


#: a website declares the other hosts it talks to in this file, in its own folder: {"hosts": ["https://api.example.com"]}.
#: The room shows them to the person before opening the site; only then do they join `connect-src` and `img-src`.
SITE_MANIFEST = "mnem-site.json"
MAX_DECLARED_HOSTS = 8
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".home.arpa", ".corp", ".intranet",
                     ".test", ".invalid", ".example", ".onion", ".arpa")
_DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")


def declared_origin(raw) -> str:
    """`https://host[:port]` for one declared host, or raise ValueError saying why it is refused: https only, a plain
    DNS name with a dot (no IPs, no localhost, no private or single-label names), no wildcard, no path, no credentials."""
    from urllib.parse import urlsplit
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 253:
        raise ValueError("not a host")
    raw = raw.strip()
    if "*" in raw:
        raise ValueError("wildcards are not allowed")
    if any(c <= " " or c in "\\;,'\"<>`" for c in raw):
        raise ValueError("not a host")
    u = urlsplit(raw)
    if u.scheme != "https":
        raise ValueError("the scheme must be https")
    if "@" in u.netloc:
        raise ValueError("no credentials")
    if u.path not in ("", "/") or u.query or u.fragment:
        raise ValueError("an origin only: no path, query or fragment")
    try:
        port = u.port
    except ValueError:
        raise ValueError("bad port")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("port out of range")
    name = (u.hostname or "").rstrip(".").lower()
    if not name or u.netloc.startswith("["):
        raise ValueError("no IP addresses")
    if re.fullmatch(r"[0-9a-fx.:]+", name) and re.search(r"\d", name) and not _DNS_NAME.fullmatch(name):
        raise ValueError("no IP addresses")
    if name == "localhost" or name.endswith(_PRIVATE_SUFFIXES) or "." not in name:
        raise ValueError("no localhost, private or single-label names")
    if not _DNS_NAME.fullmatch(name):
        raise ValueError("not a public DNS name")
    return f"https://{name}" + (f":{port}" if port and port != 443 else "")


def parse_declared(raw) -> Tuple[list, list]:
    """(accepted origins, [(entry, reason)] refused) from a `mnem-site.json`; nothing declared → ([], [])."""
    if not raw:
        return [], []
    try:
        doc = json.loads(bytes(raw)[:65536])
    except (ValueError, TypeError):
        return [], [("mnem-site.json", "is not valid JSON")]
    hosts = doc.get("hosts") if isinstance(doc, dict) else None
    if hosts is None:
        return [], []
    if not isinstance(hosts, list):
        return [], [("hosts", "must be a list")]
    ok, bad = [], []
    for h in hosts:
        try:
            o = declared_origin(h)
        except ValueError as e:
            bad.append((str(h)[:80], str(e)))
            continue
        if o in ok:
            continue
        if len(ok) >= MAX_DECLARED_HOSTS:
            bad.append((o, f"more than {MAX_DECLARED_HOSTS} hosts"))
            continue
        ok.append(o)
    return sorted(ok), bad


def hosts_digest(hosts: list) -> str:
    return hashlib.sha256("\n".join(sorted(hosts)).encode()).hexdigest()[:32]


class _Missing(Exception):
    pass


class SiteService:
    def __init__(self, books, browse: BrowseService, staging, code, registry: SiteRegistry):
        self.books, self.browse, self.staging, self.code, self.registry = books, browse, staging, code, registry
        self._lock = threading.Lock()
        self._roots: dict = {}       # (archive, identity, book, ref) -> (t, view)
        self._kids: dict = {}        # (archive, identity, book) -> {folder_kuri: [Child]} (content-addressed)

    # ------------------------------------------------------------------ opening

    def open(self, archive: str, book: str, folder: str, ref: str = "") -> Site:
        """Register the site at `folder` (refused unless an index.html is there) and return it."""
        site = Site(archive, book, norm_folder(folder), (ref or "").strip())
        if self.lookup(site, site.folder + "index.html") is None:
            where = f"{site.folder} at {site.ref}" if site.ref else site.folder
            raise JoinError(f"{where} holds no index.html — a folder opens as a website when it has one")
        self.registry.add(site)
        return site

    def declared(self, site: Site) -> Tuple[list, list]:
        """The hosts the site's `mnem-site.json` declares: (accepted, refused). Websites only."""
        if site.kind:
            return [], []
        try:
            got = self.lookup(site, site.folder + SITE_MANIFEST)
        except JoinError:
            return [], []
        if got is None or got == "folder" or isinstance(got, ChunkedMedia):
            return [], []
        return parse_declared(bytes(got))

    def granted_hosts(self, site: Site) -> list:
        """The declared hosts the person has been shown and agreed to (matched by digest), else none."""
        hosts, _ = self.declared(site)
        if hosts and self.registry.consented(site.label) == hosts_digest(hosts):
            return hosts
        return []

    # ------------------------------------------------------------------ the book as a file tree

    def _view(self, site: Site) -> dict:
        """What one request reads through: the store, the kilai worktree, the tree root, and (for the book's
        own tree) the staged overlay. Reused for ROOT_TTL seconds."""
        ident = self.books.join.active_identity(site.archive)
        key = (site.archive, ident, site.book, site.ref)
        now = time.monotonic()
        with self._lock:
            hit = self._roots.get(key)
        if hit and now - hit[0] < ROOT_TTL:
            return hit[1]
        if site.ref:
            store, kl, root = self.code._tree_root(site.archive, site.book, site.ref)
            staged = {}
        else:
            kl, _ = self.staging._kl(site.archive, site.book)
            store = kl._proxy_store()
            root = _call(kl._origin_root)
            staged = {}
            for a in kl.pending_log.actions:          # net intent per path, last wins
                staged[a.path] = a
        view = {"store": store, "kl": kl, "root": root, "staged": staged,
                "kids": self._kid_cache(site.archive, ident, site.book)}
        with self._lock:
            self._roots[key] = (now, view)
        return view

    def _kid_cache(self, archive: str, ident, book: str) -> dict:
        with self._lock:
            cache = self._kids.setdefault((archive, ident, book), {})
            if len(cache) > _FOLDER_CACHE_MAX:
                cache.clear()
            return cache

    def _kind(self, view: dict, path: str) -> Tuple[str, Optional[str], object]:
        """("leaf", kuri, None) | ("staged", None, action) | ("folder", None, None) | ("absent", None, None)."""
        from content import navigate
        from content.action_log import ADD, DELETE
        act = view["staged"].get(path)
        if act is not None and act.kind == ADD:
            return "staged", None, act
        prefix = path.rstrip("/") + "/"
        if any(p.startswith(prefix) and a.kind == ADD for p, a in view["staged"].items()):
            return "folder", None, None
        if not view["root"]:
            return "absent", None, None
        kind, kuri, _ = _call(navigate.classify, view["store"], view["root"], path, cache=view["kids"])
        if kind == "leaf" and act is not None and act.kind == DELETE:
            return "absent", None, None
        return (kind if kind in ("leaf", "folder") else "absent"), kuri, None

    def _bytes(self, site: Site, view: dict, kind: str, kuri, act) -> Union[bytes, ChunkedMedia]:
        kl = view["kl"]
        if kind == "staged":
            return _call(kl.read_kuri, act.content_kuri)
        if site.ref:
            return self.code._bytes(kl, kuri)
        return _call(BrowseService._bytes_at_kuri, kl, kuri)

    def _record_media(self, site: Site, view: dict, raw: bytes) -> Union[bytes, ChunkedMedia, None]:
        """An upload's record names its bytes by address (`source.ypath`): follow it, in this book only."""
        try:
            from content.files import parse_ypath
            rec = json.loads(raw)
            ypath = (rec.get("source") or {}).get("ypath") if isinstance(rec, dict) else None
            if isinstance(ypath, str) and "/files/blake3/" in ypath:
                book_of, kuri = parse_ypath(ypath)
                if book_of == site.book:
                    return _call(_media_by_kuri, view["kl"], kuri)
        except (ValueError, KeyError, TypeError):
            pass
        return None

    def lookup(self, site: Site, path: str):
        """The bytes of the FILE at book path `path` — a plain leaf, a staged file, or an upload's record
        (`path + ".yobj"`, followed to its bytes) — or "folder", or None."""
        view = self._view(site)
        kind, kuri, act = self._kind(view, path)
        if kind in ("leaf", "staged"):
            return self._bytes(site, view, kind, kuri, act)
        if kind == "folder":
            return "folder"
        if site.ref:
            return None
        kind, kuri, act = self._kind(view, path + ".yobj")
        if kind in ("leaf", "staged"):
            media = self._record_media(site, view, self._bytes(site, view, kind, kuri, act))
            if media is not None:
                return media
        return None

    # ------------------------------------------------------------------ one request

    def resolve(self, site: Site, url_path: str):
        """A URL path on the site's host → ("file", data, content_type, status) | ("redirect", location).

        `/` and `/dir/` read `index.html`; `/about` reads `about`, then `about.html` (a static export with no
        trailing slashes), and redirects to `/about/` when `about` is a folder (so relative links inside it
        resolve against it). Nothing found → the site's own `404.html` with a 404, or a plain 404."""
        segs = _segments(url_path or "/", "path")
        rel = "/".join(segs)
        base = site.folder
        if not segs or url_path.endswith("/"):
            got = self.lookup(site, base + rel + ("/" if rel else "") + "index.html")
            if got is not None and got != "folder":
                return ("file", got, content_type("index.html"), 200)
        else:
            got = self.lookup(site, base + rel)
            if got == "folder":
                inner = self.lookup(site, base + rel + "/index.html")
                if inner is not None and inner != "folder":
                    return ("redirect", "/" + rel + "/")
            elif got is not None:
                return ("file", got, content_type(segs[-1]), 200)
            else:
                html = self.lookup(site, base + rel + ".html")
                if html is not None and html != "folder":
                    return ("file", html, content_type("x.html"), 200)
        missing = self.lookup(site, base + "404.html")
        if missing is not None and missing != "folder":
            return ("file", missing, content_type("404.html"), 404)
        return ("file", b"not found in this site\n", "text/plain; charset=utf-8", 404)
