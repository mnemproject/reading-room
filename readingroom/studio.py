"""The graph studio's SCENE: one record and what it stands on, as renderer-free data (docs/graph-studio-plan.md).

A scene is centred on a FOCUS record and reaches out a bounded number of hops along its edges:

  - a record's own `graph[]` (the base type's edge: predicate + object),
  - a deck's `slides[]`: each slide is a node of its own, joined to the deck by a structural `part:hasPart`,
    carrying the slide's `graph[]` (typed edges) or the older `links[]` (`{uri, label}`, read as
    `rel:references`),
  - what points BACK at a record, from the backlink cache (landed state as of its last rebuild, said so).

The output, `studio-scene/1`, knows nothing about a screen. The SVG board and a three.js depth view both read
the same document; only the drawing differs.

What this module promises every renderer:

  - every string that came from a record is a plain JSON string, capped and stripped of control characters;
    a renderer sets it as TEXT and never as markup;
  - every `href` was built HERE, from the room's own routes (`/metarium/…`, `/media/…`, `/present/…`), except a
    `web` node's https URL, which a renderer opens in a new tab with no opener and no referrer;
  - a target that cannot be read is a node of kind `unreadable` carrying the reason, never silently dropped;
  - the walk is bounded (hops and nodes), and `truncated` says when it stopped early.

It reads only what the browser can already read, through the same services, and writes nothing.
"""
from __future__ import annotations

import re
from typing import Callable, Optional
from urllib.parse import quote

from .session import JoinError

FORMAT = "studio-scene/1"
DEFAULT_HOPS = 2
MAX_HOPS = 3
DEFAULT_NODES = 300
MAX_NODES = 600

_DECK_YTYPES = ("/ytypes/deck/", "deck")
_MIME_RE = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")
# C0 (bar tab, newline) and C1 controls, DEL, line/paragraph separators, and the bidi marks that can make one
# string read as another (a link that looks like a different domain).
_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
REF_MAX = 1000                  # longest edge target taken as a reference; longer is shown as text only
EDGES_PER_NODE = 4              # the edge budget, as a multiple of the node cap

# How much of a record's prose a scene carries. The drawer reads the whole record through the room's record
# route when it needs more; a scene of a few hundred nodes must stay small enough to send and to lay out.
LABEL_MAX = 200
TEXT_MAX = 2000
NOTES_MAX = 4000


def text(value, limit: int) -> Optional[str]:
    """A record's string as scene text: a str or nothing, control characters (bar tab and newline) removed,
    capped at `limit` with an ellipsis. Numbers and objects are not coerced: a field that is not text is not
    shown as text."""
    if not isinstance(value, str):
        return None
    s = _CTRL.sub("", value).strip()
    if not s:
        return None
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def ytype_name(ytype) -> str:
    """`/ytypes/bookmark/` → `bookmark`; `deck` → `deck`."""
    if not isinstance(ytype, str):
        return ""
    return ytype.strip("/").rsplit("/", 1)[-1].lower()


def is_deck(record: dict) -> bool:
    return isinstance(record, dict) and record.get("ytype") in _DECK_YTYPES


def kind_of(record: dict) -> str:
    """The node's kind, from the record's ytype first and its media type second: the shape a renderer draws.
    One of: deck, conversation, collection, bookmark, video, audio, picture, document, record. A bookmark that
    holds a video IS a video on the board (its ytype still rides in the node's `ytype`)."""
    name = ytype_name(record.get("ytype"))
    if name in ("deck", "conversation"):
        return name
    if name in ("collection", "list"):
        return "collection"
    mime = str(((record.get("source") or {}) if isinstance(record.get("source"), dict) else {})
               .get("mime_type") or "").lower()
    if name == "video" or mime.startswith("video/"):
        return "video"
    if name == "audio" or mime.startswith("audio/"):
        return "audio"
    if name in ("image", "picture", "photo") or mime.startswith("image/"):
        return "picture"
    if name in ("document", "text", "note") or mime.startswith("text/") or mime == "application/pdf":
        return "document"
    if name == "bookmark":
        return "bookmark"
    return "record"


class SceneSource:
    """What the builder may ask of the room, so the builder itself is a pure walk over records.

    `read(path)` returns the record as the next push would land it (staged over anchored) or raises JoinError;
    `staged(path)` says whether that answer is a staged version; `incoming(path)` lists cached backlinks;
    `to_metarium(url)` turns a `<name>.local` permalink into a metarium:// URI or raises."""

    def __init__(self, *, archive: str, book: str, genesis: Optional[str], channel: Optional[int],
                 read: Callable[[str], dict], staged: Callable[[str], bool] = lambda p: False,
                 incoming: Callable[[str], list] = lambda p: [],
                 to_metarium: Optional[Callable[[str], str]] = None):
        self.archive, self.book, self.genesis, self.channel = archive, book, genesis, channel
        self.read, self.staged, self.incoming = read, staged, incoming
        self.to_metarium = to_metarium


class SceneBuilder:
    def __init__(self, src: SceneSource, *, hops: int = DEFAULT_HOPS, max_nodes: int = DEFAULT_NODES):
        self.src = src
        self.hops = max(0, min(MAX_HOPS, int(hops)))
        self.max_nodes = max(1, min(MAX_NODES, int(max_nodes)))
        self.nodes: dict = {}
        self.edges: list = []
        self._edge_keys: set = set()
        self.groups: list = []
        self.truncated = False
        self._queue: list = []          # (node id, hop) still to expand

    # ------------------------------------------------------------------ hrefs (built here, never taken)
    def _q(self, s: str) -> str:
        return quote(s, safe="")

    def _open_href(self, path: str) -> Optional[str]:
        from .metarium import local_path
        if self.src.genesis and self.src.channel is not None:
            return local_path(self.src.genesis, self.src.channel, path)
        return f"/browse/{self._q(self.src.archive)}/{self._q(self.src.book)}"

    def _media_href(self, ypath, mime: Optional[str], name: str) -> Optional[str]:
        """`/media/…?kuri=` for a blob this book names by address, or None. A ypath naming ANOTHER book is not
        served from here (its bytes are sealed under that book's key)."""
        if not isinstance(ypath, str):
            return None
        try:
            from content.files import parse_ypath
            book_uuid, kuri = parse_ypath(ypath)
        except (ValueError, ImportError):
            return None
        if book_uuid != self.src.book:
            return None
        href = (f"/media/{self._q(self.src.archive)}/{self._q(self.src.book)}"
                f"?kuri={self._q(kuri)}&path={self._q(name)}")
        if mime and _MIME_RE.match(mime):
            href += f"&type_hint={self._q(mime)}"
        return href

    def _present_href(self, deck_path: str, at: Optional[int] = None) -> str:
        folder = deck_path.rsplit("/", 1)[0] or ""
        href = (f"/present/{self._q(self.src.archive)}/{self._q(self.src.book)}"
                f"{quote(folder, safe='/-._~')}/")
        return href + (f"?at={int(at)}" if at else "")

    # ------------------------------------------------------------------ targets
    def resolve(self, target) -> dict:
        """An edge's object → {id, kind, path?, uri?, href?, where?}. Same-book records come back with `path`
        (and are read); everything else is a card."""
        from urllib.parse import urlsplit

        from .conversation import ConversationError, _clean_path, parse_uri
        from .metarium import local_path
        if not isinstance(target, str) or not target.strip():
            return self._reference(target)
        t = target.strip()
        # A target too long to be a real reference, or one carrying a control or bidi character, is shown as
        # what it is: a reference, under a hashed id, its text cleaned. It never becomes an id, a uri or a link.
        if len(t) > REF_MAX or _CTRL.search(t) or any(ord(c) < 33 for c in t):
            return self._reference(t)
        try:
            parts = urlsplit(t)
            host = (parts.hostname or "").rstrip(".")
        except ValueError:
            return self._reference(t)
        if parts.scheme.lower() in ("http", "https") and host.endswith(".local"):
            # a room-local name: resolved through the room, or a card with no link — never a live web link
            if self.src.to_metarium:
                try:
                    t = self.src.to_metarium(t)
                except Exception:   # noqa: BLE001 — an archive this room does not hold: a card, not an error
                    return {"id": t, "kind": "chain", "where": text(host, LABEL_MAX), "href": None}
            else:
                return {"id": t, "kind": "chain", "where": text(host, LABEL_MAX), "href": None}
        if t.startswith("metarium://"):
            try:
                p = parse_uri(t)
            except ConversationError:
                return self._reference(t)
            if p["genesis"] == self.src.genesis and p["channel"] == self.src.channel:
                return self._record_target(p["path"])
            where = f"ch{p['channel']}" + ("" if p["genesis"] == self.src.genesis else
                                           f" · chain {p['genesis'][:10]}…")
            return {"id": t.split("?", 1)[0].split("#", 1)[0], "kind": "chain", "uri": t, "where": where,
                    "href": local_path(p["genesis"], p["channel"], p["path"], p.get("kuri")),
                    "label": text(p.get("label"), LABEL_MAX)}
        if parts.scheme == "https" and host:
            return {"id": t, "kind": "web", "href": t, "where": text(host, LABEL_MAX)}
        if t.startswith("/") and _clean_path(t):
            return self._record_target(t)
        return self._reference(t)

    @staticmethod
    def _reference(value) -> dict:
        """A target the room cannot follow: shown as text, under an id derived from it (so two different
        unfollowable targets stay two nodes), with no link."""
        import hashlib
        raw = value if isinstance(value, str) else repr(value)
        digest = hashlib.blake2s(raw.encode("utf-8", "replace"), digest_size=8).hexdigest()
        return {"id": f"ref:{digest}", "kind": "reference",
                "label": text(raw, LABEL_MAX) if isinstance(value, str) else "(not a reference)"}

    def _record_target(self, path: str) -> dict:
        from content.cascade import normalize_path

        from .conversation import _clean_path
        path = normalize_path(path)
        if not _clean_path(path) or len(path) > REF_MAX:
            return self._reference(path)
        out = {"id": path, "kind": "record", "path": path, "href": self._open_href(path)}
        if self.src.genesis and self.src.channel is not None:
            from .conversation import ConversationError, format_uri
            try:
                out["uri"] = format_uri(self.src.genesis, self.src.channel, path)
            except ConversationError:
                pass
        return out

    # ------------------------------------------------------------------ nodes and edges
    def _room(self) -> bool:
        if len(self.nodes) >= self.max_nodes:
            self.truncated = True
            return False
        return True

    def _add_node(self, node: dict) -> Optional[dict]:
        have = self.nodes.get(node["id"])
        if have is not None:
            if have.get("hop", 0) > node.get("hop", 0):
                have["hop"] = node["hop"]
            return have
        if not self._room():
            return None
        self.nodes[node["id"]] = node
        return node

    def _add_edge(self, a: str, b: str, rel, source: str, extra: Optional[dict] = None) -> None:
        from content.predicates import CLOSED_PREDICATES
        rel_s = text(rel, 80) or "rel:references"
        key = (a, b, rel_s, (extra or {}).get("valid_from"))
        if key in self._edge_keys or a == b:
            return
        if len(self.edges) >= self.max_nodes * EDGES_PER_NODE:
            self.truncated = True
            return
        self._edge_keys.add(key)
        e = {"from": a, "to": b, "rel": rel_s, "source": source}
        if rel_s not in CLOSED_PREDICATES:
            e["known"] = False              # shown as written, flagged: the write gate would refuse it
        for k, v in (extra or {}).items():
            if v is not None:
                e[k] = v
        self.edges.append(e)

    def _record_node(self, path: str, hop: int, hint: Optional[dict] = None) -> Optional[dict]:
        """Read the record at `path` into a node (or an `unreadable` node), add it, and queue it for expansion."""
        if path in self.nodes:
            return self._add_node({"id": path, "hop": hop})
        base = self._record_target(path)
        if base["kind"] != "record":
            return self._card_node(base, hop)
        if not self._room():            # BEFORE the read: a full board reads nothing more
            return None
        try:
            rec = self.src.read(path)
            if not isinstance(rec, dict):
                raise JoinError(f"{path} is not a record")
        except JoinError as e:
            node = {**base, "kind": "unreadable", "hop": hop,
                    "label": text((hint or {}).get("label"), LABEL_MAX) or path.rsplit("/", 1)[-1],
                    "error": text(str(e), 400), "actions": []}
            return self._add_node(node)
        node = self._describe(base, rec, hop)
        node = self._add_node(node)
        if node is not None:
            node["_rec"] = rec
            self._queue.append((node["id"], hop))
        return node

    def _describe(self, base: dict, rec: dict, hop: int) -> dict:
        path = base["path"]
        kind = kind_of(rec)
        node = {**base, "kind": kind, "hop": hop,
                "label": text(rec.get("label"), LABEL_MAX) or text(rec.get("name"), LABEL_MAX)
                or path.rsplit("/", 1)[-1],
                "ytype": text(rec.get("ytype"), 120) or "",
                "staged": bool(self.src.staged(path))}
        body = {}
        for field in ("summary", "description"):
            v = text(rec.get(field), TEXT_MAX)
            if v:
                body[field] = v
        if body:
            node["text"] = body
        actions = []
        media = {}
        src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
        mime = str(src.get("mime_type") or "").lower() or None
        thumb = rec.get("thumbnail") if isinstance(rec.get("thumbnail"), dict) else {}
        t_href = self._media_href(thumb.get("ypath"), "image/jpeg", "thumbnail.jpg")
        if t_href:
            media["thumbnail"] = t_href
        if kind in ("video", "audio", "picture") and mime and _MIME_RE.match(mime) and len(mime) <= 100:
            p_href = self._media_href(src.get("ypath"), mime, text(src.get("filename"), 200) or "media")
            if p_href:
                media["play"] = p_href
                media["type"] = mime
                actions.append({"do": "play" if kind != "picture" else "view"})
        if media:
            node["media"] = media
        if kind == "deck":
            actions.insert(0, {"do": "present", "href": self._present_href(path)})
        actions.append({"do": "open", "href": base.get("href")})
        node["actions"] = actions
        return node

    def _card_node(self, target: dict, hop: int, label=None, ytype=None) -> Optional[dict]:
        node = {k: v for k, v in target.items() if v is not None}
        node["hop"] = hop
        node["label"] = (text(label, LABEL_MAX) or target.get("label")
                         or (target.get("where") if target["kind"] == "chain" else None)
                         or text(target["id"], LABEL_MAX))
        if ytype:
            node["ytype"] = text(ytype, 120)
        acts = []
        if target.get("href"):
            acts.append({"do": "open_external" if target["kind"] == "web" else "open", "href": target["href"]})
        node["actions"] = acts
        return self._add_node(node)

    def _target_node(self, target_ref, hop: int, label=None, ytype=None) -> Optional[dict]:
        t = self.resolve(target_ref)
        if t["kind"] == "record":
            return self._record_node(t["path"], hop, {"label": label})
        return self._card_node(t, hop, label, ytype)

    # ------------------------------------------------------------------ expansion
    def _expand(self, nid: str, hop: int) -> None:
        node = self.nodes.get(nid)
        rec = node.pop("_rec", None) if node else None
        if rec is None:
            return
        if hop >= self.hops:
            node["more"] = bool(rec.get("graph") or rec.get("slides") or self.src.incoming(nid))
            return
        if is_deck(rec):
            self._expand_slides(node, rec, hop)
        self._expand_graph(nid, rec.get("graph"), hop, "graph")
        for e in self.src.incoming(nid) or []:
            if not isinstance(e, dict):
                continue
            other = self._target_node(e.get("from"), hop + 1, e.get("from_label"), e.get("from_ytype"))
            if other is not None:
                self._add_edge(other["id"], nid, e.get("predicate"), "backlink",
                               {"valid_from": text(e.get("valid_from"), 40),
                                "valid_until": text(e.get("valid_until"), 40)})

    def _expand_graph(self, nid: str, graph, hop: int, source: str) -> None:
        for e in graph if isinstance(graph, list) else []:
            if not isinstance(e, dict):
                continue
            other = self._target_node(e.get("yobj"), hop + 1, e.get("yobj_label"), e.get("ytype"))
            if other is None:
                continue
            self._add_edge(nid, other["id"], e.get("predicate"), source,
                           {"valid_from": text(e.get("valid_from"), 40), "valid_until": text(e.get("valid_until"), 40),
                            "note": text(e.get("note"), TEXT_MAX)})

    def _expand_slides(self, deck: dict, rec: dict, hop: int) -> None:
        slides = rec.get("slides") if isinstance(rec.get("slides"), list) else []
        members_by_slide = []
        for i, s in enumerate(slides, start=1):
            if not isinstance(s, dict):
                continue
            sid = f"slide:{i}:{deck['id']}"     # never a path (a path starts with /), so never a record's id
            node = {"id": sid, "kind": "slide", "hop": hop, "parent": deck["id"], "order": i,
                    "label": text(s.get("title"), LABEL_MAX) or f"slide {i}",
                    "staged": deck.get("staged", False),
                    "actions": [{"do": "present", "href": self._present_href(deck["path"], i)}]}
            notes = text(s.get("notes"), NOTES_MAX)
            if notes:
                node["text"] = {"notes": notes}
            if self._add_node(node) is None:
                break
            self._add_edge(deck["id"], sid, "part:hasPart", "structure")
            before = {e["to"] for e in self.edges if e["from"] == sid}
            self._expand_graph(sid, s.get("graph"), hop, "slide")
            for link in s.get("links") if isinstance(s.get("links"), list) else []:
                if isinstance(link, dict):
                    other = self._target_node(link.get("uri"), hop + 1, link.get("label"))
                    if other is not None:
                        self._add_edge(sid, other["id"], "rel:references", "slide")
            members = [e["to"] for e in self.edges if e["from"] == sid and e["to"] not in before]
            members_by_slide.append((sid, i, members))
        for sid, i, members in members_by_slide:
            if members:
                self.groups.append({"id": f"{sid}/sources", "anchor": sid, "members": members,
                                    "label": f"slide {i} · {len(members)} source" + ("" if len(members) == 1 else "s")})
        for link in rec.get("links") if isinstance(rec.get("links"), list) else []:
            if isinstance(link, dict):
                other = self._target_node(link.get("uri"), hop + 1, link.get("label"))
                if other is not None:
                    self._add_edge(deck["id"], other["id"], "rel:references", "graph")

    def build(self, focus: str) -> dict:
        root = self._record_node(focus, 0)
        if root is None or root["kind"] in ("unreadable", "reference", "chain"):
            raise JoinError((root or {}).get("error") or f"{focus} could not be read")
        while self._queue:
            nid, hop = self._queue.pop(0)
            self._expand(nid, hop)
        for n in self.nodes.values():
            n.pop("_rec", None)
            if n.get("kind") in ("record", "deck", "conversation", "collection", "bookmark", "video", "audio",
                                 "picture", "document") and "more" not in n:
                n["more"] = False
        return {"format": FORMAT, "focus": root["id"],
                "nodes": list(self.nodes.values()), "edges": self.edges, "groups": self.groups,
                "truncated": self.truncated, "limits": {"hops": self.hops, "nodes": self.max_nodes}}


class StudioService:
    def __init__(self, books, staging, graph, metarium=None):
        self.books = books
        self.staging = staging
        self.graph = graph
        self.metarium = metarium

    def scene(self, archive: str, book: str, focus: str, hops: int = DEFAULT_HOPS,
              max_nodes: int = DEFAULT_NODES) -> dict:
        from content.cascade import normalize_path

        from .conversation import ConversationError, _clean_path, format_uri
        from .metarium import _permalink_or_none
        if not isinstance(focus, str) or not focus.startswith("/"):
            raise JoinError("focus must be a record's path in the book, starting with /")
        focus = normalize_path(focus)
        if not _clean_path(focus) or len(focus) > REF_MAX:
            raise JoinError("focus must be a clean path: no empty, '.' or '..' segment and no control character")
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        if row is None:
            raise JoinError(f"this room holds no book {book!r} on {archive!r}")
        channel = int(row["channel"]) if row.get("channel") is not None else None

        kl, _ = self.staging._kl(archive, book)
        last: dict = {}
        for a in kl.pending_log.actions:            # the log's net intent per path: the last action wins
            last[a.path] = getattr(a, "kind", "")
        staged_adds = {p for p, kind in last.items() if kind == "add"}

        def read(path: str) -> dict:
            return self.staging.current_record(archive, book, path)

        def spellings(path: str) -> list:
            """Every form an edge may name this record by: the cache keeps targets as written."""
            out = [path]
            if genesis and channel is not None:
                try:
                    out.append(format_uri(genesis, channel, path))
                except ConversationError:
                    pass
                link = _permalink_or_none(archive, channel, path)
                if link:
                    out += [link, link.replace("https://", "http://", 1)]
            return out

        def incoming(path: str) -> list:
            if not path.startswith("/"):
                return []
            rows: list = []
            try:
                for spelt in spellings(path):
                    rows += self.graph.incoming(archive, book, spelt)
            except JoinError:
                return []
            return rows

        src = SceneSource(archive=archive, book=book, genesis=genesis, channel=channel, read=read,
                          staged=lambda p: p in staged_adds, incoming=incoming,
                          to_metarium=self.metarium.to_metarium if self.metarium else None)
        # A deck is a folder: a focus naming the folder opens its deck.yobj.
        if not focus.endswith(".yobj"):
            try:
                read(focus)
            except JoinError:
                focus = focus.rstrip("/") + "/deck.yobj"
        out = SceneBuilder(src, hops=hops, max_nodes=max_nodes).build(focus)
        out.update({"archive": archive, "book": book, "channel": channel,
                    "book_label": text(row.get("label"), LABEL_MAX),
                    "backlinks": self.graph.backlink_state(archive, book)})
        return out
