"""Graph: typed edges between records, and the app-local backlink cache.

An edge is the base schema's own `graph[]` triple — `{predicate, ytype, ytype_label,
yobj, yobj_label}` with the predicate drawn from `content.predicates.CLOSED_PREDICATES`
(the write gate refuses anything else). "Add a relationship" is therefore just an EDIT:
the mutated record re-stages at its own path through the staging pipeline, reviewed and
user-signed like every other write. Reverse edges are derived, never stored (the base
schema's rule) — the index deliberately projects no edges and cannot open sealed leaves,
so this app keeps a local sqlite backlink cache rebuilt by scanning the records it can
already read. The cache is a throwaway view: delete it and rebuild freely.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from .books import BookService
from .browse import BrowseService
from .session import JoinError, _call
from .staging import StagingService


def predicate_groups() -> dict:
    """The closed vocabulary, grouped by namespace — the picker's data (the schema's own
    x:ui hint is a predicate-selector grouped by namespace)."""
    from content.predicates import CLOSED_PREDICATES
    groups: dict = {}
    for p in sorted(CLOSED_PREDICATES):
        groups.setdefault(p.split(":", 1)[0], []).append(p)
    return groups


class GraphService:
    def __init__(self, books: BookService, browse: BrowseService, staging: StagingService):
        self.books = books
        self.browse = browse
        self.staging = staging
        self._db_path = os.path.join(books.root, "graph-cache.db")

    def _scope(self, archive: str) -> str:
        """The value the cache's `archive` column holds: `<archive>/<identity>` — the edges are read out
        of one identity's books, and another identity on the same archive may hold none of them."""
        return f"{archive}/{self.books.join.active_identity(archive)}"

    # ------------------------------------------------------------------ write

    def add_edge(self, archive: str, book: str, path: str, predicate: str,
                 target_path: str, valid_from: Optional[str] = None) -> dict:
        """Append one edge to the record at `path`, targeting the record at `target_path`
        (same book — the lookup-path form the schema names). The target is READ first so
        the edge carries its real ytype + label — the object-picker guard, which is the
        only referential check the system has (a wrong target on an immutable yObj is
        permanent)."""
        from content.cascade import normalize_path
        from content.predicates import CLOSED_PREDICATES
        if predicate not in CLOSED_PREDICATES:
            raise JoinError(f"{predicate!r} is not in the closed predicate vocabulary")
        # A record cannot be its own object. This belongs HERE and not only in the picker: the UI's guard
        # protects the operator using the UI, and an edge sealed onto an immutable record is permanent —
        # so the refusal has to sit on the write path every caller shares.
        # L1 (docs/metarium-links-plan.md): this sheet links two records in the SAME book, so the edge stores the
        # target's path from the channel's root; anything else is refused here, naming what to store instead
        from .links import BOOK, LinkError, classify
        try:
            kind = classify(target_path).kind
        except LinkError as e:
            raise JoinError(str(e)) from None
        if kind != BOOK:
            # Q-A8 (entities plan, settled 2026-12-05): the one-edge sheet keeps its same-book rule; an edge to a
            # record in ANOTHER book is written by the batch re-stage (`POST …/graph/batch`), metarium:// only
            raise JoinError(f"{target_path} is not a record in this book: this link sheet joins two records in the "
                            "same book. A record in another book is linked by its metarium:// URI through the batch "
                            "re-stage (POST …/graph/batch)")
        if normalize_path(path) == normalize_path(target_path):
            raise JoinError(f"{path} cannot reference itself — an edge relates two records")
        if valid_from:
            try:
                datetime.fromisoformat(valid_from.replace("Z", "+00:00"))
            except ValueError as e:
                raise JoinError(f"valid_from must be an RFC-3339 date-time, "
                                f"got {valid_from!r}") from e
        # ONE lock across the whole read-modify-write: two tabs adding edges must
        # serialize — last-write-per-path would silently drop one
        with self.staging.stage_lock(archive, book):
            record = self.staging.current_record(archive, book, path)
            target = self.staging.current_record(archive, book, target_path)
            if not target.get("ytype"):
                raise JoinError(f"{target_path} declares no ytype — it cannot be an "
                                "edge target")
            edge = {"predicate": predicate,
                    "ytype": target["ytype"],
                    "ytype_label": target.get("ytype_label") or target["ytype"],
                    "yobj": target_path,
                    "yobj_label": target.get("label") or target.get("name")
                                  or target_path.rsplit("/", 1)[-1]}
            if valid_from:
                edge["valid_from"] = valid_from
            edges = record.get("graph") or []
            if any(e.get("predicate") == predicate and e.get("yobj") == target_path
                   and e.get("valid_from") == edge.get("valid_from") for e in edges):
                raise JoinError("that exact edge already exists on the record")
            record["graph"] = edges + [edge]
            out = self.staging.edit_record(archive, book, path, record)  # the real gate
        # the backlink cache stays a view of LANDED state only — a staged edge is shown
        # by the caller from this response, never asserted as an existing backlink
        return {"edge": edge, "staged": out}

    def remove_edge(self, archive: str, book: str, path: str, predicate: str,
                    target_path: str, valid_from: Optional[str] = None) -> dict:
        """Drop one edge from the record at `path` — the twin of :meth:`add_edge`, and an EDIT like any
        other: the mutated record re-stages at its own path, to be reviewed and pushed under the
        operator's own signature. Nothing is erased from the archive; the edge stops being asserted by
        the record's NEXT version, and every anchored version that carried it still does.

        Matched on the triple the writer chose — predicate + target + `valid_from` — because a record may
        legitimately carry the same predicate to the same object with different validity, and removing
        "the first one that looks close" would silently drop the wrong assertion. An edge that is not
        there is a refusal, never a silent no-op: the caller believes something about the record that is
        not true, and on an immutable record that belief is worth interrupting.

        The SAME lock as add_edge spans the whole read-modify-write: two tabs editing edges must
        serialize, or last-write-per-path drops one of them without a word."""
        with self.staging.stage_lock(archive, book):
            record = self.staging.current_record(archive, book, path)
            edges = list(record.get("graph") or [])
            want = (predicate, target_path, valid_from or None)
            kept = [e for e in edges
                    if (e.get("predicate"), e.get("yobj"), e.get("valid_from") or None) != want]
            if len(kept) == len(edges):
                raise JoinError(f"{path} carries no {predicate} edge to {target_path}"
                                + (f" valid from {valid_from}" if valid_from else "")
                                + " — nothing to remove (it may already be unstaged, or live on the "
                                  "other record)")
            record["graph"] = kept
            out = self.staging.edit_record(archive, book, path, record)   # the real gate
        return {"removed": len(edges) - len(kept), "remaining": len(kept), "staged": out}

    # ------------------------------------------------------------ batch (E3)

    #: The fields of one batch item. Anything else is refused, never ignored: a caller that sent `graph`
    #: expecting it to replace the edges must be told it did nothing.
    BATCH_FIELDS = frozenset({"path", "label", "description", "add_edges", "remove_edges"})
    BATCH_MAX = 2000

    def _metarium(self):
        from .metarium import MetariumService
        return MetariumService(self.books, self.browse)

    def _edge_target(self, archive: str, book: str, src: str, target, staged_here: dict) -> tuple:
        """(the value the edge stores, the target record) for one batch edge — or a refusal naming why.

        The target is READ, as `add_edge` reads it, so the edge carries the target's own ytype and label and never
        points at nothing (graph review C.3). A plain path is a record in THIS book: its staged version (this batch's
        own edit first, then the pending log) or its anchored one. A `metarium://` URI (Q-A8, through
        `links.classify`) is a record in another book or on another chain that this room holds: located the way the
        resolver locates it and read the same way, staged or anchored, so an entity staged in the entities volume a
        moment ago is a valid target. An https page, a room address, a `.local` permalink and a book-uuid path are
        refused by `classify`, naming what to store instead."""
        from content.cascade import normalize_path

        from .conversation import ConversationError, parse_uri
        from .links import BOOK, METARIUM, LinkError, classify
        try:
            link = classify(target)
        except LinkError as e:
            raise JoinError(str(e)) from None
        if link.kind == BOOK:
            p = normalize_path(link.value)
            if p == src:
                raise JoinError(f"{src} cannot reference itself — an edge relates two records")
            record = staged_here.get(p)
            if record is None:
                record = self.staging.current_record(archive, book, p)
            return p, record
        if link.kind != METARIUM:
            raise JoinError(f"{link.value} is a page on the web, not a record: an edge points at a record in this "
                            "book (`/…`) or in another book (its metarium:// URI)")
        try:
            parts = parse_uri(link.value)
        except ConversationError as e:
            raise JoinError(str(e)) from None
        if parts.get("kuri"):
            raise JoinError(f"{link.value}: an edge names the record, not one version of it — drop the #kuri pin")
        # THIS BOOK is decided by the chain coordinates, never by which archive `locate` found first: two archives on
        # this machine may hold the same chain and channel, and a URI naming this book through the other one is still
        # this book (and through it a self-edge)
        here_genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        try:
            here_channel = int(self.books.coords(archive, book)["channel"])
        except (JoinError, KeyError, TypeError, ValueError):
            here_channel = None
        if here_genesis == parts["genesis"] and here_channel == parts["channel"]:
            raise JoinError(f"{link.value} names a record in THIS book: store its path, {parts['path']}, "
                            "not a metarium:// URI")
        where = self._metarium().locate(parts["genesis"], parts["channel"])   # JoinError names what is not held
        record = self.staging.current_record(where["archive"], where["book"], parts["path"])
        return self._canonical_uri(parts), record

    @staticmethod
    def _canonical_uri(parts: dict) -> str:
        """ONE spelling per record, as a book path has one: `metarium://<genesis>/<channel>/<normalised path>`, no
        label, no kuri, the path encoded the one way `format_uri` encodes it. `<uri>`, `<uri>?l=x`, `<uri>/` and a
        %-escaped spelling are the same record, so they are the same edge (and a permanent record keeps no odd
        spelling of it)."""
        from content.cascade import normalize_path

        from .conversation import format_uri
        return format_uri(parts["genesis"], parts["channel"], normalize_path(parts["path"]))

    def _stored_target(self, target) -> object:
        """The form an edge's `yobj` takes for comparison: a book path normalised, a metarium:// URI canonical (see
        `_canonical_uri`), anything else as it is (a removal of an odd edge an older writer stored)."""
        from content.cascade import normalize_path

        from .conversation import ConversationError, parse_uri
        from .links import BOOK, METARIUM, LinkError, classify
        try:
            link = classify(target)
        except LinkError:
            return target
        if link.kind == BOOK:
            return normalize_path(link.value)
        if link.kind == METARIUM:
            try:
                return self._canonical_uri(parse_uri(link.value))
            except ConversationError:
                return target
        return link.value

    def restage_batch(self, archive: str, book: str, items: list) -> dict:
        """Label, describe and link MANY staged (or anchored) records in one call, all or nothing (graph review
        round, plan C.5; E3).

        Each item is `{path, label?, description?, add_edges?: [{predicate, target, valid_from?}],
        remove_edges?: [{predicate, target, valid_from?}]}`. The records are READ and WRITTEN under one stage
        lock (`staging.edit_records`), so a browser tab adding an edge to the same record waits instead of being
        overwritten — the race of reading `/staged` and posting `/edit` as two calls. Everything is checked before
        anything is staged: a closed predicate, a target that exists and declares a ytype, no self-edge, no edge
        twice, a removal that matches an edge that is there. One refusal stages nothing.

        Targets: a path in this book, or a `metarium://` URI to a record in another book or chain the room holds
        (`_edge_target`). The one-edge sheet (`add_edge`) keeps its same-book rule (Q-A8)."""
        from content.cascade import normalize_path
        from content.predicates import CLOSED_PREDICATES
        if not isinstance(items, list) or not items:
            raise JoinError("the batch is a non-empty list of records to re-stage")
        if len(items) > self.BATCH_MAX:
            raise JoinError(f"a batch holds at most {self.BATCH_MAX} records; send it in parts")

        def edges_of(item: dict, key: str, where: str) -> list:
            raw = item.get(key)
            if raw is None:
                return []
            if not isinstance(raw, list):
                raise JoinError(f"{where}: `{key}` is a list of edges")
            out = []
            for e in raw:
                if not isinstance(e, dict) or set(e) - {"predicate", "target", "valid_from"}:
                    raise JoinError(f"{where}: each of `{key}` is {{predicate, target, valid_from?}}")
                if not isinstance(e.get("predicate"), str) or e["predicate"] not in CLOSED_PREDICATES:
                    raise JoinError(f"{where}: {e.get('predicate')!r} is not in the closed predicate vocabulary")
                vf = e.get("valid_from") or None
                if vf is not None:
                    try:
                        datetime.fromisoformat(str(vf).replace("Z", "+00:00"))
                    except ValueError:
                        raise JoinError(f"{where}: valid_from must be an RFC-3339 date-time, got {vf!r}") from None
                out.append((e["predicate"], e.get("target"), vf))
            return out

        plan = []
        for n, item in enumerate(items):
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise JoinError(f"item {n + 1}: each item is an object with a `path`")
            extra = set(item) - self.BATCH_FIELDS
            if extra:
                raise JoinError(f"item {n + 1}: unknown field(s) {', '.join(sorted(extra))} — an item takes "
                                f"{', '.join(sorted(self.BATCH_FIELDS))}; nothing was staged")
            path = normalize_path(self.staging._canonical(item["path"], "record path"))
            for k in ("label", "description"):
                if k in item and (not isinstance(item[k], str) or not item[k].strip()):
                    raise JoinError(f"{path}: `{k}` is a non-empty string when it is given")
            adds, removes = edges_of(item, "add_edges", path), edges_of(item, "remove_edges", path)
            if not (adds or removes or "label" in item or "description" in item):
                raise JoinError(f"{path}: the item changes nothing (no label, description or edges)")
            plan.append((path, item, adds, removes))

        written, summary = [], []
        with self.staging.stage_lock(archive, book):
            records = {}
            for path, item, _, _ in plan:
                if path in records:
                    raise JoinError(f"{path} is named twice in one batch; nothing was staged")
                records[path] = self.staging.current_record(archive, book, path)
                if not records[path].get("ytype"):
                    raise JoinError(f"{path} declares no ytype; nothing was staged")
                for k in ("label", "description"):
                    if k in item:
                        records[path][k] = item[k].strip()
            for path, item, adds, removes in plan:
                record = records[path]
                edges = list(record.get("graph") or [])
                for pred, target, vf in removes:
                    stored = self._stored_target(target)
                    keep = [e for e in edges
                            if (e.get("predicate"), self._stored_target(e.get("yobj")), e.get("valid_from") or None)
                            != (pred, stored, vf)]
                    if len(keep) == len(edges):
                        raise JoinError(f"{path} carries no {pred} edge to {target}; nothing was staged")
                    edges = keep
                added = []
                for pred, target, vf in adds:
                    stored, tgt = self._edge_target(archive, book, path, target, records)
                    if not tgt.get("ytype"):
                        raise JoinError(f"{target} declares no ytype — it cannot be an edge target; "
                                        "nothing was staged")
                    if any((e.get("predicate"), self._stored_target(e.get("yobj")), e.get("valid_from") or None)
                           == (pred, stored, vf) for e in edges):
                        raise JoinError(f"{path} already carries {pred} → {stored}; nothing was staged")
                    edge = {"predicate": pred, "ytype": tgt["ytype"],
                            "ytype_label": tgt.get("ytype_label") or tgt["ytype"], "yobj": stored,
                            "yobj_label": tgt.get("label") or tgt.get("name") or stored.rsplit("/", 1)[-1]}
                    if vf:
                        edge["valid_from"] = vf
                    edges.append(edge)
                    added.append(edge)
                record["graph"] = edges
                written.append((path, record))
                summary.append({"path": path, "added": added, "removed": len(removes), "edges": len(edges)})
            out = self.staging.edit_records(archive, book, written)     # the real gate, all or nothing
        return {"records": summary, "count": out["count"],
                "edges_added": sum(len(s["added"]) for s in summary),
                "edges_removed": sum(s["removed"] for s in summary)}

    def candidate(self, archive: str, book: str, path: str, kuri: Optional[str] = None) -> dict:
        """What the object-picker needs to show about a candidate target, read the way an edge write will
        read it — `current_record`, so a record STAGED in this session is a valid target and is described
        by its staged version rather than by a stale anchored one.

        `linkable` is the picker's own gate, mirroring `add_edge`'s: an edge target must declare a ytype
        (`add_edge` refuses one that does not), so the picker says so BEFORE the operator commits to a
        predicate rather than refusing at save time."""
        record = self.staging.current_record(archive, book, path, kuri)   # kuri: the listing's, store-only
        ytype = record.get("ytype")
        return {"path": path, "ytype": ytype,
                "ytype_label": record.get("ytype_label") or ytype,
                "label": record.get("label") or record.get("name") or path.rsplit("/", 1)[-1],
                "description": record.get("description"),
                "has_source": bool((record.get("source") or {}).get("ypath")),
                "edges": len(record.get("graph") or []),
                "linkable": bool(ytype),
                "reason": None if ytype else "this record declares no ytype, so it cannot be an edge target"}

    # ------------------------------------------------------------------ cache

    def _db(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        try:
            con = sqlite3.connect(self._db_path)
            os.chmod(self._db_path, 0o600)   # harvested from sealed books: owner-only
            con.execute("""CREATE TABLE IF NOT EXISTS edges (
                archive TEXT, book TEXT, src TEXT, predicate TEXT, target TEXT,
                src_label TEXT, target_label TEXT,
                valid_from TEXT DEFAULT '', valid_until TEXT DEFAULT '',
                PRIMARY KEY (archive, book, src, predicate, target, valid_from, valid_until))""")
            # WHEN the view was built, and against WHICH root. A derived view whose age nobody can see is
            # the worst kind: a reader takes an empty `incoming` for "nothing points here" when it may
            # only mean "never scanned". Recording the root the scan saw lets a reader compare it with the
            # book's live root and be told the view is behind — the same signal the mailbox keys on.
            con.execute("""CREATE TABLE IF NOT EXISTS rebuilds (
                archive TEXT, book TEXT, rebuilt_at TEXT, root_kuri TEXT,
                records_scanned INTEGER, edges INTEGER, records_unreadable INTEGER DEFAULT 0,
                PRIMARY KEY (archive, book))""")
            # The map colours a node by its ytype. Added after the first caches were built, so an older
            # cache gains the columns empty and fills them on its next rebuild.
            have = {r[1] for r in con.execute("PRAGMA table_info(edges)")}
            for col in ("src_ytype", "target_ytype"):
                if col not in have:
                    con.execute(f"ALTER TABLE edges ADD COLUMN {col} TEXT DEFAULT ''")
            return con
        except (sqlite3.Error, OSError) as e:
            raise JoinError(f"graph cache unavailable ({type(e).__name__}) — delete "
                            f"{self._db_path} and rebuild; the cache is disposable") from e

    @staticmethod
    def _rows_for(archive: str, book: str, src: str, edges: list, src_ytype: str = "",
                  src_label: str = "") -> list:
        return [(archive, book, src, e.get("predicate"), e.get("yobj"),
                 src_label or src.rsplit("/", 1)[-1], e.get("yobj_label"),
                 e.get("valid_from") or "", e.get("valid_until") or "",
                 src_ytype or "", e.get("ytype") or "")
                for e in edges or []]

    def rebuild(self, archive: str, book: str) -> dict:
        """Rescan every readable record in the book and rebuild its edge rows — the
        derived view, rebuilt from the source of record (never trusted, always cheap
        to throw away)."""
        # THE ROOT IS READ FIRST. A book anchored while the walk runs must be recorded as the OLDER root,
        # so the view reads as behind rather than claiming to cover a commit it never saw.
        root = (self.books.head(archive, book) or {}).get("root_kuri")
        scanned = 0
        unreadable = 0
        entries_seen = 0
        rows: list = []
        for path, total in self._walk_records(archive, book, "/"):
            entries_seen = total
            try:
                record = self.browse.read_record(archive, book, path)
            except JoinError:
                # A LEAF THAT WILL NOT UNSEAL IS NOT AUTOMATICALLY A HOLE. A gitbook's structural leaves —
                # `/repo/refs/…`, `/repo/meta/repo.yobj`, its commits — are CLEARTEXT by design
                # (`content.gitbook`), so `read_record`'s unseal fails on every one of them. Counting
                # those would make any book carrying a repo permanently "incomplete" and the warning
                # worthless. So try the cleartext read: if it parses, the leaf was readable and simply
                # carries no `graph[]`, which is not a hole. Only a leaf that yields neither is one.
                if self._reads_as_cleartext(archive, book, path):
                    scanned += 1
                    continue
                unreadable += 1
                continue
            scanned += 1
            rows.extend(self._rows_for(self._scope(archive), book, path, record.get("graph") or [],
                                       record.get("ytype") or "",
                                       record.get("label") or record.get("name") or ""))
        if not scanned:
            with contextlib.closing(self._db()) as con:
                had = con.execute("SELECT COUNT(*) FROM edges WHERE archive=? AND book=?",
                                  (self._scope(archive), book)).fetchone()[0]
            if entries_seen or had:
                raise JoinError("the walk read zero records on a book that previously had "
                                "edges (or lists entries) — a stale projection reads as "
                                "UNKNOWN, never as zero; refresh the index and rebuild")
        # swap in ONE transaction only after a complete walk — a mid-walk failure must
        # never leave a truncated cache behind
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with contextlib.closing(self._db()) as con, con:
            con.execute("DELETE FROM edges WHERE archive=? AND book=?", (self._scope(archive), book))
            con.executemany("INSERT OR REPLACE INTO edges (archive, book, src, predicate, target, src_label, "
                            "target_label, valid_from, valid_until, src_ytype, target_ytype) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            con.execute("INSERT OR REPLACE INTO rebuilds VALUES (?,?,?,?,?,?,?)",
                        (self._scope(archive), book, now, root, scanned, len(rows), unreadable))
        return {"records_scanned": scanned, "records_unreadable": unreadable, "edges": len(rows),
                "rebuilt_at": now, "root_kuri": root, "complete": unreadable == 0}

    def _reads_as_cleartext(self, archive: str, book: str, path: str) -> bool:
        """Whether `path` is a CLEARTEXT structural leaf rather than a record this operator cannot read.

        The distinction decides whether a failed unseal counts as a hole in the reverse view. A gitbook
        stores its refs, tags, commits and repo meta as cleartext yObjs, so a book holding a repo would
        otherwise report a dozen unreadable "records" on every rebuild and never look complete again."""
        import json as _json
        try:
            from content import navigate
            kl, _ = self.staging._kl(archive, book)
            store = kl._proxy_store()
            root = kl.origin.known_root
            if not root:
                return False
            _json.loads(bytes(store.get(navigate.resolve(store, root, path))).decode("utf-8"))
            return True
        except Exception:  # noqa: BLE001 — anything else means it is genuinely not readable as a record
            return False


    def _walk_records(self, archive: str, book: str, folder: str, depth: int = 0,
                      seen: Optional[list] = None):
        """Yield (record_path, entries_seen_so_far). Pages through next_cursor; a depth
        past any sane shard layout refuses rather than recursing away. (A book-wide
        ?ytype= query is the O(page) alternative once record types are known.)"""
        if depth > 12:
            raise JoinError(f"folder nesting deeper than 12 at {folder} — refusing the walk")
        counter = seen if seen is not None else [0]
        cursor = None
        while True:
            listing = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=500)
            for entry in listing.get("entries") or []:
                counter[0] += 1
                if entry.get("is_folder"):
                    yield from self._walk_records(archive, book, entry["path"],
                                                  depth + 1, counter)
                elif entry.get("path", "").endswith(".yobj"):
                    yield entry["path"], counter[0]
            cursor = listing.get("next_cursor")
            if not cursor:
                break

    # ------------------------------------------------------------------- read

    def edges_of(self, archive: str, book: str, path: str) -> dict:
        """Forward edges as the NEXT push would land them, reverse edges from the local cache (the derived
        view — 'reverse edges are derived at read time and never stored').

        Outgoing reads through `staging.current_record`, the same view `add_edge`/`remove_edge` write
        against, so an edge STAGED in this session is visible. Reading the anchored record instead showed
        an operator who had just added a link a record with no link on it, and answered a follow-up edit
        from a version that had already moved — the silent-discard `current_record` exists to prevent.
        `staged` says which version the answer came from, so a caller never has to guess."""
        outgoing: Optional[list] = None
        outgoing_error = None
        staged = False
        try:
            from content.cascade import normalize_path
            record = self.staging.current_record(archive, book, path)
            outgoing = record.get("graph") or []
            want = normalize_path(path)
            staged = any(a.path == want and a.kind == "add"
                         for a in self.staging._kl(archive, book)[0].pending_log.actions)
        except JoinError as e:   # unreadable is UNKNOWN, never "no relationships"
            outgoing_error = str(e)
        incoming = self.incoming(archive, book, path)
        out = {"path": path, "outgoing": outgoing if outgoing is not None else [],
               "outgoing_staged": staged, "incoming": incoming,
               "backlinks": self.backlink_state(archive, book),
               "incoming_note": "derived from the LAST REBUILD of landed state — a "
                                "staged edge is not a backlink yet"}
        if outgoing_error:
            out["outgoing_error"] = outgoing_error
        return out

    def incoming(self, archive: str, book: str, path: str) -> list:
        """What points at `path`, from the backlink cache: the LANDED state as of its last rebuild (read
        `backlink_state` beside it, so an empty list is never taken for "nothing does")."""
        with contextlib.closing(self._db()) as con:
            rows = con.execute(
                "SELECT src, predicate, src_label, valid_from, valid_until, src_ytype FROM edges "
                "WHERE archive=? AND book=? AND target=? ORDER BY src",
                (self._scope(archive), book, path)).fetchall()
        return [{"from": r[0], "predicate": r[1], "from_label": r[2],
                 **({"valid_from": r[3]} if r[3] else {}),
                 **({"valid_until": r[4]} if r[4] else {}),
                 **({"from_ytype": r[5]} if r[5] else {})} for r in rows]

    def channel_map(self, archive: str, book: str) -> dict:
        """The whole channel as one graph: every edge the last rebuild found, with the records at either end.

        Read from the backlink cache, so it is the LANDED state as of that rebuild — `backlinks` says how old
        and whether the book has moved since, and an unbuilt view is said to be unbuilt rather than drawn as
        an empty channel. Records that carry no edge and are pointed at by none are not on the map.

        A node is one of three kinds, decided by the edge target's own form:
          - `record`: a lookup path in this book (or a metarium:// URI naming this same chain and channel);
          - `chain`: a metarium:// URI naming another channel or chain — drawn, never followed here;
          - `web`: an https URL.
        Every node carries `href`, where the room opens it (the metarium resolver for a record), or None."""
        from .conversation import ConversationError, parse_uri
        from .metarium import MetariumService, local_path
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        channel = int(row["channel"]) if row and row.get("channel") is not None else None
        with contextlib.closing(self._db()) as con:
            rows = con.execute(
                "SELECT src, predicate, target, src_label, target_label, valid_from, valid_until, "
                "src_ytype, target_ytype FROM edges WHERE archive=? AND book=? ORDER BY src, predicate, target",
                (self._scope(archive), book)).fetchall()

        nodes: dict = {}

        def node(ref: str, label: Optional[str], ytype: str) -> str:
            kind, nid, href, where = "record", ref, None, None
            if isinstance(ref, str) and ref.startswith("metarium://"):
                try:
                    p = parse_uri(ref)
                except ConversationError:
                    p = None
                if p and p["genesis"] == genesis and channel is not None and p["channel"] == channel:
                    nid = p["path"]                       # the same record, however it was spelled
                    label = label or p.get("label")
                else:
                    kind = "chain"
                    if p:
                        label = label or p.get("label")
                        where = f"ch{p['channel']}" + ("" if p["genesis"] == genesis else
                                                       f" · chain {p['genesis'][:10]}…")
                        href = local_path(p["genesis"], p["channel"], p["path"], p.get("kuri"))
            elif isinstance(ref, str) and ref.startswith(("https://", "http://")):
                kind = "web"
                href = MetariumService.href_for(ref, genesis=genesis or "", channel=channel or 0)
                where = ref.split("/", 3)[2] if ref.count("/") >= 2 else None
            if kind == "record" and genesis and channel is not None and isinstance(nid, str) \
                    and nid.startswith("/"):
                href = MetariumService.href_for(nid, genesis=genesis, channel=channel)
            n = nodes.get(nid)
            if n is None:
                n = nodes[nid] = {"id": nid, "kind": kind, "label": None, "ytype": "", "href": href,
                                  "folder": (nid.rsplit("/", 1)[0] or "/") if kind == "record" else None,
                                  "where": where}
            if label and (not n["label"] or n["label"] == nid.rsplit("/", 1)[-1]):
                n["label"] = label
            if ytype and not n["ytype"]:
                n["ytype"] = ytype
            return nid

        edges, predicates = [], {}
        for src, pred, target, src_label, target_label, vf, vu, s_yt, t_yt in rows:
            a = node(src, src_label, s_yt or "")
            b = node(target, target_label, t_yt or "")
            e = {"from": a, "to": b, "predicate": pred}
            if vf:
                e["valid_from"] = vf
            if vu:
                e["valid_until"] = vu
            edges.append(e)
            predicates[pred] = predicates.get(pred, 0) + 1
        for n in nodes.values():
            n["label"] = n["label"] or (n["id"].rsplit("/", 1)[-1] if n["kind"] == "record" else n["id"])
        return {"archive": archive, "book": book, "channel": channel,
                "book_label": row.get("label") if row else None,
                "nodes": list(nodes.values()), "edges": edges,
                "predicates": dict(sorted(predicates.items(), key=lambda kv: (-kv[1], kv[0]))),
                "backlinks": self.backlink_state(archive, book)}

    def backlink_state(self, archive: str, book: str) -> dict:
        """What the reverse view IS, so a reader is never left inferring it from an empty list.

        `built` false means NEVER SCANNED — an empty `incoming` then says nothing at all about what
        points at a record, which is the difference between "nothing does" and "we have not looked".
        `stale` compares the root the scan saw with the book's live root: edges are the one thing the
        index deliberately does not project, so this view can only ever be as fresh as its last walk."""
        with contextlib.closing(self._db()) as con:
            row = con.execute("SELECT rebuilt_at, root_kuri, records_scanned, edges, records_unreadable "
                              "FROM rebuilds WHERE archive=? AND book=?",
                              (self._scope(archive), book)).fetchone()
        if not row:
            return {"built": False, "complete": False, "stale": True,
                    "note": "the reverse view has never been built for this book, so nothing can be said "
                            "about what points at a record — rebuild it to find out"}
        live = (self.books.head(archive, book) or {}).get("root_kuri")
        unreadable = row[4] or 0
        out = {"built": True, "rebuilt_at": row[0], "root_kuri": row[1], "live_root": live,
               "records_scanned": row[2], "edges": row[3], "records_unreadable": unreadable,
               "complete": unreadable == 0}
        # THREE STATES, and the middle one is the whole point: `stale` is None when the comparison could
        # not be made. `books.head` does not raise — it returns `{error}` with no root — so a `bool(live)`
        # guard turned "the index did not answer" into "current", which is the authoritative negative this
        # view exists to avoid. A rebuild made while the index was down stamps a NULL root, and every read
        # afterwards would have claimed to be current, permanently.
        if not live or not row[1]:
            out["stale"] = None
            out["note"] = ("could not compare this view with the book — the index did not answer, so "
                           "whether it is current is unknown")
        elif live != row[1]:
            out["stale"] = True
            out["note"] = "the book has moved since this view was built, so a newer edge may be missing"
        else:
            out["stale"] = False
            out["note"] = "built against the book's current root"
        if unreadable:
            out["note"] += (f" — but {unreadable} record(s) could not be read, so this view has holes and "
                            "an empty list under it means nothing")
        return out
