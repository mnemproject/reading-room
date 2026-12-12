"""Drafts: load a folder, a channel or Apple Photos; arrange it locally; push it to a channel; close it. History is kept.

A DRAFT is a local arrangement of things that already exist somewhere else. It is never pushed as itself and
never signed. It lives at `<data_dir>/drafts/<id>/`:

    draft.json        {id, name, state: open|closed, created, closed_at, origins[], connections[], last_pull}
    snapshots/<n>.json  what origin n held at its last pull: [{rel, ref, size, mtime, kind, meta}]
    tree.json         the LAYOUT: {draft path: node}. A node is a folder {"t": "dir"} or a POINTER
                      {"t": "item", "key", "o": <origin n>, "ref": …, "size", "kind", "meta"}. Pointers, not
                      copies: a draft over an external disk or a channel holds no bytes; they are read at push time.
    layout.json       what a pull must keep: {dropped: [keys], dropped_under: [paths], folder_map: [[from, to]…]}
    selection.json    {ticked: [refs], rounds: [[refs]…]}; a ref is an item KEY or "dir:<path>"
    collections/<name>.json  a named, re-openable pick: {name, label, keys: [item keys], children: [names], …}
    history.jsonl     every operation, append-only: the record of what was done (it is read, never replayed)
    views/            derived views a source may add (Apple Photos: places, visits, stories, previews)

AN ITEM'S IDENTITY IS ITS KEY, `<origin n>:<ref>` (the file path, the pinned metarium:// URI, the Photos id), never its
path. A pull keeps every item it already knows at the path the person put it, keeps dropped items dropped, and puts a
NEW item at its mirrored path (`/<mount>/<rel>`) carried through `folder_map`, the renames and moves of folders the
person made, so new files follow a moved folder. Nothing is replayed: an old operation can never land on a different
file that happens to sit at an old path. Collections and ticks are kept by key for the same reason.

An ORIGIN is where pointers come from:
    {"kind": "folder", "path": "/Volumes/HDD/…"}                    any folder on this machine, a disk included
    {"kind": "channel", "uri": "metarium://<genesis>/<ch>/<sub-path>"}   a book, or a sub-path of one
    {"kind": "apple-photos"}                                          the Photos library on this Mac
A removed origin keeps its slot (`removed: true`) so the numbers in item keys stay stable.

A CONNECTION is a push target, `metarium://<genesis>/<ch>/<sub-path>`, kept so the draft knows where it goes.
"""
from __future__ import annotations

import contextvars
import copy
import json
import os
import re
import threading
import time
import uuid
from typing import Callable, Optional

from .conversation import ConversationError, parse_uri

ORIGIN_KINDS = ("folder", "channel", "apple-photos")
RESERVED_IDS = ("jobs", "actions")                    # path segments the API uses beside /api/drafts/<id>
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_NAME_BAD = re.compile(r"[\x00-\x1f\x7f/\\]")


class DraftError(ValueError):
    """An operation a draft refuses. The message says why, in words a person can act on."""


def slug(s: str, limit: int = 56) -> str:
    """Leaves room for a `-<n>` suffix inside the 64-character id."""
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:limit].strip("-") or "draft"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def clean_path(p: str) -> str:
    """A draft path: absolute, `/`-separated, no empty, `.` or `..` segment, no control character."""
    if not isinstance(p, str) or not p.startswith("/"):
        raise DraftError(f"{p!r} is not a draft path (it must start with /)")
    if p == "/":
        return p
    segs = p.rstrip("/").split("/")[1:]
    for s in segs:
        if s in ("", ".", "..") or re.search(r"[\x00-\x1f\x7f\\]", s):
            raise DraftError(f"{p!r} has an empty, '.', '..' or control segment")
    return "/" + "/".join(segs)


def parent(p: str) -> str:
    return p.rsplit("/", 1)[0] or "/"


def under_path(p: str, prefix: str) -> bool:
    return prefix == "/" or p == prefix or p.startswith(prefix + "/")


def kind_of(name: str, *, photos: bool = False) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in ("mov", "mp4", "m4v", "3gp", "avi", "mkv", "webm"):
        return "video"
    if ext == "png" and photos:
        return "screenshot"     # an iPhone PNG is a screen capture; a PNG on a disk is just an image
    if ext in ("jpg", "jpeg", "heic", "heif", "png", "gif", "webp", "tif", "tiff", "jp2", "dng", "raw"):
        return "image"
    if ext in ("mp3", "m4a", "wav", "flac", "aac", "ogg"):
        return "audio"
    if ext == "yobj":
        return "record"
    return "file"


def parse_target(uri: str) -> dict:
    """A metarium:// URI naming a book or a place in it. Unlike a record's URI it may stop at the channel
    (`metarium://<genesis>/<ch>` or `…/<ch>/`), meaning the whole book: path "/"."""
    m = re.fullmatch(r"metarium://(0x[0-9a-f]{64})/(0|[1-9][0-9]{0,8})/?", uri or "")
    if m:
        return {"genesis": m.group(1), "channel": int(m.group(2)), "path": "/", "kuri": None, "label": None}
    try:
        return parse_uri(uri)
    except ConversationError as e:
        raise DraftError(str(e)) from None


def item_key(o: int, ref) -> str:
    return f"{int(o)}:{ref}"


class DraftService:
    """The one writer of `<root>/drafts`. Sources are injectable (`sources={"apple-photos": fn}`) so tests run
    without a Photos library; `books`/`browse`/`metarium` are the room's services, needed for channel origins
    and connections only."""

    def __init__(self, root: str, *, books=None, browse=None, metarium=None,
                 sources: Optional[dict] = None) -> None:
        self.data_dir = os.path.realpath(os.path.expanduser(root))
        self.root = os.path.join(self.data_dir, "drafts")
        self.books, self.browse, self.metarium = books, browse, metarium
        from . import draft_sources
        self.sources = {"folder": draft_sources.scan_folder,
                        "channel": lambda origin: draft_sources.scan_channel(origin, browse, metarium),
                        "apple-photos": draft_sources.scan_apple_photos}
        self.sources.update(sources or {})
        self._locks: dict = {}
        self._guard = threading.Lock()

    # ---------------------------------------------------------------- storage
    def _dir(self, did: str) -> str:
        if not isinstance(did, str) or not _ID_RE.fullmatch(did) or did in RESERVED_IDS:
            raise DraftError(f"{did!r} is not a draft id")
        return os.path.join(self.root, did)

    def _lock(self, did: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(did, threading.RLock())

    def _read(self, did: str, name: str, default=None):
        try:
            with open(os.path.join(self._dir(did), name), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default

    def _write(self, did: str, name: str, obj) -> None:
        p = os.path.join(self._dir(did), name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.{uuid.uuid4().hex[:6]}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)

    def _log(self, did: str, op: str, args: dict, **extra) -> dict:
        row = {"at": _now(), "op": op, "args": args, **extra}
        with open(os.path.join(self._dir(did), "history.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return row

    def _meta(self, did: str) -> dict:
        m = self._read(did, "draft.json")
        if not m:
            raise DraftError(f"no draft {did!r}")
        return m

    def _open_meta(self, did: str) -> dict:
        m = self._meta(did)
        if m.get("state") == "closed":
            raise DraftError(f"draft {did!r} is closed; reopen it to change it")
        return m

    def _layout_state(self, did: str) -> dict:
        s = self._read(did, "layout.json") or {}
        return {"dropped": s.get("dropped") or [], "dropped_under": s.get("dropped_under") or [],
                "folder_map": s.get("folder_map") or []}

    # ---------------------------------------------------------------- drafts
    def list(self) -> list:
        out = []
        if not os.path.isdir(self.root):
            return out
        for did in sorted(os.listdir(self.root)):
            if not _ID_RE.fullmatch(did) or did in RESERVED_IDS:
                continue
            m = self._read(did, "draft.json")
            if not m:
                continue
            tree = self._read(did, "tree.json", {})
            sel = self._read(did, "selection.json", {}) or {}
            out.append({**m, "items": sum(1 for n in tree.values() if n.get("t") == "item"),
                        "ticked": len(sel.get("ticked") or []), "collections": self.collections(did)})
        out.sort(key=lambda d: (d.get("state") == "closed", d["id"]))
        return out

    def create(self, name: str, origins: Optional[list] = None, *, pull: bool = True) -> dict:
        if not isinstance(name, str) or not name.strip() or _NAME_BAD.search(name):
            raise DraftError("a draft needs a name (no slash or control characters)")
        checked, mounts = [], set()
        for o in origins or []:
            c = self._check_origin(o)
            if c["mount"] in mounts:
                raise DraftError(f"two sources would share /{c['mount']}; give one another mount")
            mounts.add(c["mount"])
            checked.append(c)
        base = slug(name)
        if base in RESERVED_IDS:
            base += "-draft"
        with self._guard:
            os.makedirs(self.root, exist_ok=True)
            did, n = base, 2
            while os.path.exists(os.path.join(self.root, did)):
                did, n = f"{base}-{n}", n + 1
            self._dir(did)                                  # validate BEFORE anything is made
            os.makedirs(os.path.join(self.root, did))
        meta = {"id": did, "name": name.strip(), "state": "open", "created": _now(), "closed_at": None,
                "origins": checked, "connections": [], "last_pull": None}
        self._write(did, "draft.json", meta)
        self._write(did, "tree.json", {"/": {"t": "dir"}})
        self._log(did, "create", {"name": meta["name"], "origins": checked})
        if pull and checked:
            self.pull(did)
        return self.get(did)

    def _check_origin(self, o: dict) -> dict:
        if not isinstance(o, dict) or o.get("kind") not in ORIGIN_KINDS:
            raise DraftError(f"an origin is one of {', '.join(ORIGIN_KINDS)}")
        k = o["kind"]
        if k == "folder":
            p = os.path.realpath(os.path.expanduser(str(o.get("path") or "")))
            if not os.path.isdir(p):
                raise DraftError(f"{p} is not a folder on this machine (is the disk mounted?)")
            for off in self._off_limits():
                if under_path(p, off) or under_path(off, p):
                    raise DraftError(f"{p} holds (or is inside) {off}, which a draft may not read")
            mount = o.get("mount") or os.path.basename(p.rstrip("/")) or "folder"
            return {"kind": k, "path": p, "mount": self._mount(mount)}
        if k == "channel":
            parts = parse_target(str(o.get("uri") or ""))
            if self.metarium is not None:
                try:
                    self.metarium.locate(parts["genesis"], parts["channel"])
                except Exception as e:  # noqa: BLE001 - a JoinError names what this room does not hold
                    raise DraftError(str(e)) from None
            mount = o.get("mount") or (parts["path"].rstrip("/").rsplit("/", 1)[-1]) or f"channel-{parts['channel']}"
            return {"kind": k, "uri": o["uri"], "mount": self._mount(mount)}
        out = {"kind": k, "mount": self._mount(o.get("mount") or "photos")}
        if o.get("dump_file"):                       # a saved dump instead of asking Photos (adoption, tests)
            out["dump_file"] = os.path.realpath(os.path.expanduser(str(o["dump_file"])))
        return out

    def _off_limits(self) -> list:
        """Folders a draft may never read: the operator vault (keys) and the room's own data folder, PLUS the
        default homes of every vault and room on this machine and the whole agents root (docs/agent-environments.md).
        An agent's room has its own MNEM_OPERATOR_VAULT, so the person's vault must be refused by its default path
        too, and the person's room must never draft an agent's seed."""
        out = [self.data_dir]
        for env, default in (("MNEM_OPERATOR_VAULT", "~/.mnem-vault"), ("MNEM_VAULT", None),
                             ("MNEM_AGENTS_DIR", "~/.mnem-agents")):
            v = os.environ.get(env) or default
            if v:
                out.append(os.path.realpath(os.path.expanduser(v)))
        for default in ("~/.mnem-vault", "~/mnem", "~/.mnem-reading-room", "~/.mnem-agents"):
            out.append(os.path.realpath(os.path.expanduser(default)))
        return list(dict.fromkeys(out))

    @staticmethod
    def _mount(m: str) -> str:
        m = str(m).strip().strip("/")
        if not m or _NAME_BAD.search(m) or m in (".", ".."):
            raise DraftError(f"{m!r} cannot be a mount folder name")
        return m

    def add_origin(self, did: str, origin: dict) -> dict:
        """Add a source and pull it. Refused if its mount folder already exists in the draft (a renamed folder
        may sit there). If the first pull fails, the origin is taken out again and the error says why."""
        with self._lock(did):
            m = self._open_meta(did)
            o = self._check_origin(origin)
            if any(x.get("mount") == o["mount"] and not x.get("removed") for x in m["origins"]) \
                    or ("/" + o["mount"]) in self._read(did, "tree.json", {}):
                raise DraftError(f"/{o['mount']} is already in this draft; give this source another mount")
            m["origins"].append(o)
            self._write(did, "draft.json", m)
            self._log(did, "add_origin", {"origin": o})
        try:
            return self.pull(did)
        except DraftError as e:
            with self._lock(did):
                m = self._meta(did)
                m["origins"][-1]["removed"] = True
                self._write(did, "draft.json", m)
                self._log(did, "remove_origin", {"origin": len(m["origins"]) - 1}, why=str(e))
            raise DraftError(f"that source was not added: {e}") from None

    def remove_origin(self, did: str, index: int) -> dict:
        """Take a source out. Its items leave the draft at the next rebuild; its slot stays so keys stay stable."""
        with self._lock(did):
            m = self._open_meta(did)
            if not (0 <= int(index) < len(m["origins"])) or m["origins"][int(index)].get("removed"):
                raise DraftError("no such source on this draft")
            m["origins"][int(index)]["removed"] = True
            self._write(did, "draft.json", m)
            self._log(did, "remove_origin", {"origin": int(index)})
            res = self._rebuild(did, m)
            return {**self.get(did), "rebuild": res}

    def check_origin(self, did: str, origin: dict) -> dict:
        """The synchronous half of add_origin, for a route that runs the pull as a job."""
        m = self._open_meta(did)
        o = self._check_origin(origin)
        if any(x.get("mount") == o["mount"] and not x.get("removed") for x in m["origins"]) \
                or ("/" + o["mount"]) in self._read(did, "tree.json", {}):
            raise DraftError(f"/{o['mount']} is already in this draft; give this source another mount")
        return o

    def get(self, did: str) -> dict:
        m = self._meta(did)
        tree = self._read(did, "tree.json", {})
        sel = self._read(did, "selection.json", {}) or {}
        k2p = self._key_paths(tree)
        return {**m, "items": sum(1 for n in tree.values() if n.get("t") == "item"),
                "folders": sum(1 for n in tree.values() if n.get("t") == "dir"),
                "selection": {"ticked": self._resolve(sel.get("ticked") or [], tree, k2p),
                              "rounds": [self._resolve(r, tree, k2p) for r in sel.get("rounds") or []],
                              "saved_at": sel.get("saved_at")},
                "collections": self.collections(did)}

    def history(self, did: str, limit: int = 500) -> list:
        self._meta(did)
        p = os.path.join(self._dir(did), "history.jsonl")
        if not os.path.exists(p):
            return []
        rows = []
        with open(p, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    rows.append({"op": "unreadable", "args": {}, "note": "a history line was cut short"})
        return rows[-max(1, int(limit)):]

    # ---------------------------------------------------------------- the tree
    def tree(self, did: str) -> dict:
        self._meta(did)
        return self._read(did, "tree.json", {"/": {"t": "dir"}})

    @staticmethod
    def _key_paths(tree: dict) -> dict:
        return {n["key"]: p for p, n in tree.items() if n.get("t") == "item" and n.get("key")}

    @staticmethod
    def _resolve(refs: list, tree: dict, k2p: dict) -> list:
        """Stored refs (item keys, "dir:<path>") → current draft paths, skipping what is gone."""
        out = []
        for r in refs:
            if not isinstance(r, str):
                continue
            if r.startswith("dir:"):
                if tree.get(r[4:], {}).get("t") == "dir":
                    out.append(r[4:])
            elif r in k2p:
                out.append(k2p[r])
        return list(dict.fromkeys(out))

    @staticmethod
    def _refs(paths: list, tree: dict) -> list:
        """Draft paths → stable refs to store."""
        out = []
        for p in paths:
            n = tree.get(p)
            if not n:
                continue
            out.append(n["key"] if n.get("t") == "item" else f"dir:{p}")
        return list(dict.fromkeys(out))

    def children(self, did: str, folder: str = "/") -> dict:
        """One folder's direct children, folders first: what a tree view opens a level at a time. A folder row
        carries how many items sit anywhere under it."""
        folder = clean_path(folder)
        tree = self.tree(did)
        if tree.get(folder, {}).get("t") != "dir":
            raise DraftError(f"{folder} is not a folder in this draft")
        pre = "/" if folder == "/" else folder + "/"
        kids, counts = {}, {}
        for p, n in tree.items():
            if p == folder or not p.startswith(pre):
                continue
            head = p[len(pre):].split("/", 1)[0]
            child = pre + head
            if child not in kids:
                kids[child] = tree.get(child, {"t": "dir"})
            if n.get("t") == "item" and child != p:
                counts[child] = counts.get(child, 0) + 1
        rows = [{"path": p, "name": p.rsplit("/", 1)[-1], **n,
                 **({"count": counts.get(p, 0)} if n.get("t") == "dir" else {})} for p, n in kids.items()]
        rows.sort(key=lambda r: (r["t"] != "dir", r["name"].lower()))
        return {"folder": folder, "rows": rows}

    def under(self, did: str, paths: list) -> list:
        """Every ITEM path at or under the given paths, in tree order: what a ticked folder stands for."""
        tree = self.tree(did)
        out = []
        for p in paths:
            p = clean_path(p)
            if tree.get(p, {}).get("t") == "item":
                out.append(p)
            else:
                out += sorted(q for q, n in tree.items() if n.get("t") == "item" and under_path(q, p) and q != p)
        return list(dict.fromkeys(out))

    # ---------------------------------------------------------------- pull + rebuild
    def pull(self, did: str) -> dict:
        """Read every source again (outside the draft's lock: a disk walk or a Photos dump takes a while), then
        rebuild: known items stay where the person put them, dropped stays dropped, new items arrive."""
        m = self._open_meta(did)
        snaps = {}
        for i, o in enumerate(m["origins"]):
            if o.get("removed"):
                continue
            fn = self.sources.get(o["kind"])
            if not fn:
                raise DraftError(f"no reader for {o['kind']} sources on this machine")
            snaps[i] = fn(o)
        with self._lock(did):
            m = self._open_meta(did)
            for i, snap in snaps.items():
                self._write(did, f"snapshots/{i}.json", snap)
            m["last_pull"] = _now()
            self._write(did, "draft.json", m)
            res = self._rebuild(did, m)
            summary = {"origins": [{"origin": i, "mount": m["origins"][i]["mount"], "items": len(s)}
                                   for i, s in snaps.items()], **res}
            self._log(did, "pull", {}, result=summary)
            return {**self.get(did), "pull": summary}

    def reapply(self, did: str) -> dict:
        """Rebuild from the last pull without reading any source (after a source was removed, say)."""
        with self._lock(did):
            m = self._open_meta(did)
            res = self._rebuild(did, m)
            self._log(did, "reapply", {}, result=res)
            return {**self.get(did), "reapply": res}

    @staticmethod
    def _mapped(path: str, folder_map: list) -> str:
        """A mirrored path carried through the person's folder moves, in the order they made them."""
        for src, dst in folder_map:
            if under_path(path, src) and src != "/":
                path = dst + path[len(src):]
        return path

    def _rebuild(self, did: str, m: dict) -> dict:
        cur = self._read(did, "tree.json", {"/": {"t": "dir"}})
        state = self._layout_state(did)
        dropped = set(state["dropped"])
        k2p = self._key_paths(cur)
        new = {p: n for p, n in cur.items() if n.get("t") == "dir"}
        new["/"] = {"t": "dir"}
        added, kept, skipped = 0, 0, []
        live = set()
        for i, o in enumerate(m["origins"]):
            if o.get("removed"):
                continue
            mount = self._mapped("/" + o["mount"], state["folder_map"])
            if not any(under_path(mount, d) for d in state["dropped_under"]):
                self._mkdirs(new, mount)
            for it in self._read(did, f"snapshots/{i}.json", []) or []:
                key = item_key(i, it["ref"])
                live.add(key)
                if key in dropped:
                    continue
                node = {"t": "item", "key": key, "o": i, "ref": it["ref"], "size": it.get("size"),
                        "kind": it.get("kind"), "meta": it.get("meta") or {}}
                if key in k2p:
                    p = k2p[key]
                    kept += 1
                else:
                    try:
                        p = self._mapped(clean_path(f"/{o['mount']}/{it['rel'].strip('/')}"), state["folder_map"])
                    except DraftError:
                        skipped.append({"rel": it.get("rel"), "why": "a name a draft path cannot hold"})
                        continue
                    if any(under_path(p, d) for d in state["dropped_under"]):
                        continue
                    added += 1
                p = self._free(new, p, key)
                try:
                    self._mkdirs(new, parent(p))
                except DraftError as e:
                    skipped.append({"rel": it.get("rel"), "why": str(e)})
                    continue
                new[p] = node
        gone = [k for k in k2p if k not in live]
        self._write(did, "tree.json", new)
        return {"items": sum(1 for n in new.values() if n.get("t") == "item"), "new": added, "kept": kept,
                "gone": len(gone), "skipped": skipped}

    @staticmethod
    def _free(tree: dict, p: str, key: str) -> str:
        """`p`, or `p` with a short suffix from the key when something else already sits there."""
        if p not in tree:
            return p
        tag = uuid.uuid5(uuid.NAMESPACE_URL, key).hex
        stem, dot, ext = p.rpartition(".")
        for n in (6, 10, 16, 32):
            q = f"{stem}-{tag[:n]}.{ext}" if dot and "/" not in ext else f"{p}-{tag[:n]}"
            if q not in tree:
                return q
        raise DraftError(f"no free name near {p}")

    # ---------------------------------------------------------------- layout operations
    @staticmethod
    def _mkdirs(tree: dict, path: str) -> None:
        cur = ""
        for s in [s for s in path.split("/") if s]:
            cur += "/" + s
            n = tree.get(cur)
            if n is None:
                tree[cur] = {"t": "dir"}
            elif n.get("t") != "dir":
                raise DraftError(f"{cur} is an item, not a folder")

    @staticmethod
    def _relocate(tree: dict, src: str, dst: str, state: dict) -> None:
        if dst in tree:
            raise DraftError(f"{dst} already exists")
        moving = {q: n for q, n in tree.items() if under_path(q, src)}
        for q in moving:
            del tree[q]
        for q, n in moving.items():
            tree[dst + q[len(src):]] = n
        if moving.get(src, {}).get("t") == "dir":
            state["folder_map"].append([src, dst])           # new files under src follow it to dst

    def _apply(self, tree: dict, state: dict, op: str, a: dict) -> None:
        if op == "mkdir":
            self._mkdirs(tree, clean_path(a["path"]))
        elif op == "move":
            dst = clean_path(a["into"])
            if tree.get(dst, {}).get("t") != "dir":
                raise DraftError(f"{dst} is not a folder")
            for src in a["paths"]:
                src = clean_path(src)
                if src not in tree:
                    raise DraftError(f"{src} is not in the draft")
                if src == "/" or under_path(dst, src):
                    raise DraftError(f"cannot move {src} into itself")
                self._relocate(tree, src, (dst.rstrip("/") + "/" + src.rsplit("/", 1)[-1]), state)
        elif op == "rename":
            src = clean_path(a["path"])
            name = str(a["name"])
            if not name or _NAME_BAD.search(name) or name in (".", ".."):
                raise DraftError(f"{name!r} cannot be a name")
            if src not in tree or src == "/":
                raise DraftError(f"{src} is not in the draft")
            self._relocate(tree, src, parent(src).rstrip("/") + "/" + name, state)
        elif op == "drop":
            for p in a["paths"]:
                p = clean_path(p)
                if p == "/" or p not in tree:
                    raise DraftError(f"{p} is not in the draft")
                if tree[p].get("t") == "dir":
                    state["dropped_under"].append(p)          # files that later arrive here stay out too
                for q in [q for q in tree if under_path(q, p)]:
                    if tree[q].get("t") == "item":
                        state["dropped"].append(tree[q]["key"])
                    del tree[q]
        else:
            raise DraftError(f"unknown operation {op}")

    def _layout(self, did: str, op: str, args: dict) -> dict:
        """Apply on copies; only when the whole operation succeeds is it logged, then written."""
        with self._lock(did):
            self._open_meta(did)
            tree = copy.deepcopy(self._read(did, "tree.json", {"/": {"t": "dir"}}))
            state = copy.deepcopy(self._layout_state(did))
            self._apply(tree, state, op, args)
            self._log(did, op, args)
            self._write(did, "layout.json", state)
            self._write(did, "tree.json", tree)
            return {"ok": True, "op": op}

    def mkdir(self, did: str, path: str) -> dict:
        return self._layout(did, "mkdir", {"path": clean_path(path)})

    def move(self, did: str, paths: list, into: str) -> dict:
        return self._layout(did, "move", {"paths": [clean_path(p) for p in paths], "into": clean_path(into)})

    def rename(self, did: str, path: str, name: str) -> dict:
        return self._layout(did, "rename", {"path": clean_path(path), "name": name})

    def drop(self, did: str, paths: list) -> dict:
        return self._layout(did, "drop", {"paths": [clean_path(p) for p in paths]})

    # ---------------------------------------------------------------- selection + collections
    def select(self, did: str, ticked: list, rounds: Optional[list] = None) -> dict:
        if not isinstance(rounds or [], list) or not all(
                isinstance(r, list) and all(isinstance(p, str) for p in r) for r in rounds or []):
            raise DraftError("rounds is a list of lists of draft paths")
        if not all(isinstance(p, str) for p in ticked or []):
            raise DraftError("ticked is a list of draft paths")
        with self._lock(did):
            self._open_meta(did)
            tree = self._read(did, "tree.json", {})
            t = self._refs(ticked or [], tree)
            r = [self._refs(rr, tree) for rr in rounds or []]
            self._write(did, "selection.json", {"ticked": t, "rounds": r, "saved_at": _now()})
            self._log(did, "select", {"ticked": len(t), "rounds": [len(x) for x in r]})
            return {"ticked": len(t), "rounds": len(r)}

    def collections(self, did: str) -> list:
        d = os.path.join(self._dir(did), "collections")
        if not os.path.isdir(d):
            return []
        out = []
        for f in sorted(os.listdir(d)):
            if f.endswith(".json") and _ID_RE.fullmatch(f[:-5]):
                c = self._read(did, f"collections/{f}", {})
                out.append({"name": c.get("name"), "label": c.get("label"), "items": len(c.get("keys") or []),
                            "children": c.get("children") or [], "saved_at": c.get("saved_at")})
        return out

    def collection(self, did: str, name: str) -> dict:
        """A saved collection with `items` resolved to the members' CURRENT paths (moved items follow)."""
        if not isinstance(name, str) or not _ID_RE.fullmatch(name):
            raise DraftError(f"{name!r} is not a collection name")
        c = self._read(did, f"collections/{name}.json")
        if c is None:
            raise DraftError(f"no collection {name!r} in this draft")
        tree = self.tree(did)
        items = self._resolve(c.get("keys") or [], tree, self._key_paths(tree))
        return {**c, "items": items, "missing": len(c.get("keys") or []) - len(items)}

    def _reaches(self, did: str, start: str, target: str, depth: int = 0) -> bool:
        if start == target:
            return True
        if depth > 64:
            return True
        c = self._read(did, f"collections/{start}.json") or {}
        return any(self._reaches(did, k, target, depth + 1) for k in c.get("children") or [])

    def save_collection(self, did: str, name: str, *, label: str = "", items: Optional[list] = None,
                        children: Optional[list] = None, note: str = "", extra: Optional[dict] = None) -> dict:
        """A named, re-openable pick. `items` are draft paths (a folder stands for everything under it), kept by
        item key so a later move or pull never swaps a member; `children` are other collections, so they nest."""
        name = slug(name, 64)
        with self._lock(did):
            self._open_meta(did)
            tree = self._read(did, "tree.json", {})
            paths = self.under(did, items or [])
            keys = [tree[p]["key"] for p in paths]
            kids = list(dict.fromkeys(slug(c, 64) for c in children or []))
            for k in kids:
                self.collection(did, k)
                if self._reaches(did, k, name):
                    raise DraftError(f"{k} already holds {name}; a collection cannot hold itself")
            c = {"name": name, "label": label or name, "keys": keys, "children": kids, "note": note,
                 "saved_at": _now(), **(extra or {})}
            self._write(did, f"collections/{name}.json", c)
            self._log(did, "save_collection", {"name": name, "items": len(keys), "children": kids})
            return self.collection(did, name)

    # ---------------------------------------------------------------- connections + lifecycle
    def connect(self, did: str, uri: str, label: str = "") -> dict:
        with self._lock(did):
            m = self._open_meta(did)
            parts = parse_target(uri)
            where = None
            if self.metarium is not None:
                from .session import JoinError
                try:
                    where = self.metarium.locate(parts["genesis"], parts["channel"])
                except JoinError as e:
                    raise DraftError(str(e)) from None
            conn = {"uri": uri, "label": label or (where or {}).get("label") or uri,
                    "archive": (where or {}).get("archive"), "book": (where or {}).get("book"),
                    "sub_path": "/" + parts["path"].strip("/"), "added": _now(), "last_push": None}
            m["connections"] = [c for c in m["connections"] if c["uri"] != uri] + [conn]
            self._write(did, "draft.json", m)
            self._log(did, "connect", {"uri": uri, "label": conn["label"]})
            return conn

    def disconnect(self, did: str, uri: str) -> dict:
        with self._lock(did):
            m = self._open_meta(did)
            if not any(c["uri"] == uri for c in m["connections"]):
                raise DraftError("that connection is not on this draft")
            m["connections"] = [c for c in m["connections"] if c["uri"] != uri]
            self._write(did, "draft.json", m)
            self._log(did, "disconnect", {"uri": uri})
            return {"ok": True}

    def note_push(self, did: str, uri: str, result: dict) -> None:
        """Record a push against its connection (called by the push path once a commit is read back)."""
        with self._lock(did):
            m = self._meta(did)
            for c in m["connections"]:
                if c["uri"] == uri:
                    c["last_push"] = {"at": _now(), **{k: result.get(k) for k in ("commit", "paths", "books")}}
            self._write(did, "draft.json", m)
            self._log(did, "push", {"uri": uri}, result=result)

    def close(self, did: str) -> dict:
        with self._lock(did):
            m = self._open_meta(did)
            m.update(state="closed", closed_at=_now())
            self._write(did, "draft.json", m)
            self._log(did, "close", {})
            return m

    def reopen(self, did: str) -> dict:
        with self._lock(did):
            m = self._meta(did)
            if m.get("state") != "closed":
                return m
            m.update(state="open", closed_at=None)
            self._write(did, "draft.json", m)
            self._log(did, "reopen", {})
            return m

    def item(self, did: str, path: str) -> dict:
        n = self.tree(did).get(clean_path(path))
        if not n or n.get("t") != "item":
            raise DraftError(f"{path} is not an item in the draft")
        return n

    def origin_of(self, did: str, node: dict) -> dict:
        return self._meta(did)["origins"][node["o"]]

    def views_dir(self, did: str) -> str:
        p = os.path.join(self._dir(did), "views")
        os.makedirs(p, exist_ok=True)
        return p


class Jobs:
    """Background work for the slow sources (a Photos dump, a disk walk): one thread per job, status by id. The
    thread runs in a copy of the request's context, so it keeps the identity the request was pinned to."""

    def __init__(self, keep: int = 200) -> None:
        self._jobs: dict = {}
        self._lock = threading.Lock()
        self.keep = keep

    def start(self, kind: str, fn: Callable[[], dict], *, draft: Optional[str] = None) -> dict:
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "kind": kind, "draft": draft, "state": "running", "started": _now(), "ended": None,
               "result": None, "error": None}
        with self._lock:
            self._jobs[jid] = job
            while len(self._jobs) > self.keep:
                old = next((k for k, j in self._jobs.items() if j["state"] != "running"), None)
                if not old:
                    break
                del self._jobs[old]
        snapshot = dict(job)

        def run():
            upd = {}
            try:
                upd = {"state": "done", "result": fn()}
            except DraftError as e:
                upd = {"state": "failed", "error": str(e)}
            except Exception as e:  # noqa: BLE001 - surface any failure to the page, never lose it
                upd = {"state": "failed", "error": f"{type(e).__name__}: {e}"}
            with self._lock:
                job.update(upd, ended=_now())

        ctx = contextvars.copy_context()
        threading.Thread(target=lambda: ctx.run(run), daemon=True).start()
        return snapshot

    def list(self, draft: Optional[str] = None) -> list:
        with self._lock:
            return [dict(j) for j in self._jobs.values() if draft is None or j["draft"] == draft]
