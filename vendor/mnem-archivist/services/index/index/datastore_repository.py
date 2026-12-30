"""Datastore-backed lookup-path Repository (Track B — the cloud projection store for the index).

Same `Repository` surface as `InMemoryRepository` / `SqliteRepository`, over Google Cloud Datastore — so
"cloud" is just another wiring of the same index, same resolve surface. Two kinds mirror the sqlite
two-table design: an `ArchivistBook` entity (the `root_kuri`) and one `ArchivistPath` entity per logical
path (`book_uuid`, `path`, `kuri`). Like the cloud storage backend, the Datastore CLIENT is INJECTED (a
`DatastoreClient` Protocol), so the repository logic is unit-tested against an in-memory fake and the heavy
`google-cloud-datastore` dependency stays lazy + optional (only the real adapter imports it).

It remains a cache, not the source of truth (rebuildable from a `root_kuri` via `navigate.walk_leaves`),
so swapping sqlite → Datastore changes durability/locality, never correctness.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, runtime_checkable

from . import datastore_indexes
from .repository import (DEFAULT_CHILDREN_LIMIT, DEFAULT_FEED_LIMIT, DEFAULT_RECENT_LIMIT, ENTRY_FIELDS,
                         FEED_FACTS, FEED_FIELDS, LEVEL_FIELDS, MAX_CHILDREN_LIMIT, MAX_FEED_LIMIT,
                         MAX_RECENT_LIMIT, PUBLIC_VISIBILITY, STAMP_FIELDS, BadRecentQuery, _cursor_b64,
                         _cursor_unb64, _facts_row, _norm_map,
                         feed_cursor, normalize_path, parent_of, filled_facts, recent_row,
                         row_facts, stated_facts)

# IX2b: the Datastore backend's `/recent` cursor is its NATIVE `next_page_token` (opaque bytes from
# `query.fetch(...)`), stamped with this tag so a cursor another backend minted — or a stale IX2
# app-minted `(changed_at, path)` token — is refused rather than mis-resumed. The route never opens it;
# `DatastoreRepository.recent` mints it (`_encode_ds_cursor`) and consumes it (`_decode_ds_cursor`).
_DATASTORE_CURSOR_TAG = "ds"


def _encode_ds_cursor(token: "Optional[bytes]") -> Optional[str]:
    """The opaque wire form of Datastore's native `next_page_token` (bytes), tagged; None → None."""
    if not token:
        return None
    return _cursor_b64(_DATASTORE_CURSOR_TAG.encode("ascii") + b"\x00" + token)


def _decode_ds_cursor(token: Optional[str]) -> "Optional[bytes]":
    """The native `start_cursor` bytes a `_encode_ds_cursor` token carries; None for no token;
    `BadRecentQuery` for a token another backend minted (wrong tag) or one that is not base64url."""
    if not token:
        return None
    body = _cursor_unb64(token)
    prefix = _DATASTORE_CURSOR_TAG.encode("ascii") + b"\x00"
    if not body.startswith(prefix):
        raise BadRecentQuery("cursor was minted by another index backend")
    return body[len(prefix):]

_BOOK_KIND = "ArchivistBook"
_PATH_KIND = "ArchivistPath"
_PARTICIPANT_KIND = "ArchivistApiParticipant"
_ACL_KIND = "ArchivistChannelAcl"
_ACL_BOOK_KIND = "ArchivistAclBook"
_ACL_CURSOR_KIND = "ArchivistAclCursor"
_ACL_CURSOR_NAME = "cursor"   # the single cursor entity
_INTEGRITY_KIND = "ArchivistIntegrityAlarm"
_HEADS_KIND = "ArchivistBookHeads"                 # the two-head row (serving vs anchored, step 4)
_QUARANTINE_KIND = "ArchivistQuarantinedCommit"    # divergence audit: served-then-revoked commits

# Datastore indexes EVERY property unless told otherwise, at two built-in index writes each (ascending and
# descending), and `ArchivistPath` has a row for every path of every book. These are the ones no query
# filters, sorts, or keysets on, so indexing them buys nothing: `kuri` and `size` are payload read off a
# row already found, and `posted_at` is served by the feed but never queried (the feed sorts on
# `feed_cursor`, which leads with it). Excluding them makes a path row CHEAPER than it was before this
# change, even though the change adds properties.
#
# `is_folder` WAS here ("a rendered flag") and is INDEXED since IX2: `recent` pages LEAVES only, and a
# folder's kuri moves with every change beneath it, so without the filter folders would crowd every page.
# A row written before the change keeps `is_folder` unindexed — invisible to `recent` — until it is
# rewritten; `DatastoreRepository.reindex_paths` (ops/backfill-index-facts.py --reindex) rewrites them.
_PATH_UNINDEXED = ("kuri", "size", "posted_at",
                   # IX1b: the two commit KURIS are payload (a row names its commits; nothing asks "rows of
                   # commit X" — that is the commit's own `documents`). The levels, `ytypes` (a LIST
                   # property: one index entry per member) and both `*_at` times stay indexed: they are
                   # what IX2's "under a prefix, of a type or ancestor type, newest changed first" filters
                   # and sorts on.
                   "created_commit", "changed_commit")

# Datastore caps the entities in one mutation call (500); stay under it with room to spare.
_DELETE_CHUNK = 250
# …and the keys in one lookup call (1000).
_LOOKUP_CHUNK = 1000

_EMPTY_HEADS = {"serving_commit_kuri": None, "serving_root_kuri": None,
                "anchored_commit_kuri": None, "anchored_root_kuri": None,
                "anchored_block": None, "updated_at": 0.0}


# An ancestor = the (kind, id) of an entity-group ROOT (here always the book, `(_BOOK_KIND, book_uuid)`).
# A book-scoped entity (path, participant) lives UNDER its book's ancestor → one entity group per book:
# strongly-consistent + transactional per-book writes, and ancestor queries scoped to that one group.
# None → a ROOT/global entity: the book entity itself, and the cross-book ACL projection.
Ancestor = "Optional[tuple[str, str]]"


@runtime_checkable
class DatastoreClient(Protocol):
    """The slice of Datastore the repository uses — ancestor-aware: upsert/fetch/delete by (kind, name)
    under an optional `ancestor`, equality + keyset-page queries scoped to an `ancestor`. Injected so the
    repository is testable without GCP."""

    def upsert(self, kind: str, name: str, props: dict, *, ancestor: Ancestor = None,
               exclude_from_indexes: "tuple[str, ...]" = ()) -> None:
        """`exclude_from_indexes` names the properties Datastore must NOT index. Datastore indexes every
        property by default and charges an index write for each (two — ascending and descending — per
        built-in single-property index), so an unfiltered, unsorted property is pure cost."""
        ...
    def fetch(self, kind: str, name: str, *, ancestor: Ancestor = None) -> Optional[dict]: ...
    def fetch_many(self, kind: str, names: Iterable[str]) -> dict[str, dict]:
        """`fetch` for many ROOT entities (no ancestor), as few lookups as Datastore allows: `{name: props}`,
        a name with no entity left out."""
        ...
    def query(self, kind: str, *, equals: Mapping[str, str], ancestor: Ancestor = None) -> list[dict]: ...
    def query_page(self, kind: str, *, equals: Mapping[str, str], limit: int,
                   after: Optional[str] = None, order: str = "path", descending: bool = False,
                   ancestor: Ancestor = None) -> "tuple[list[dict], bool]":
        """A keyset page WITHIN `ancestor`: rows matching `equals`, ordered by `order`, with `order >
        after` (`<` when `descending`) when given, capped at `limit`. Returns `(rows, has_more)`.
        `children` builds on this — an ANCESTOR query (scoped to the book's group), needing a composite
        index `(<equals...>, <order>)`. A DESCENDING sort needs its OWN composite index in Datastore
        (direction is part of the index), so each direction used is declared in deploy/index.yaml."""
        ...
    def query_cursor(self, kind: str, *, equals: Mapping[str, object],
                     order: "tuple[tuple[str, bool], ...]", limit: int, before: Optional[object] = None,
                     since: Optional[object] = None, start_cursor: "Optional[bytes]" = None,
                     ancestor: Ancestor = None) -> "tuple[list[dict], Optional[bytes]]":
        """IX2b — a NATIVE-CURSOR page WITHIN `ancestor` (IX2's `recent`): rows matching `equals`, ordered
        by `order = ((f1, f1_descending), (f2, f2_descending))`, capped at `limit`, resuming AFTER
        `start_cursor` (an opaque token from a prior page). `before` is an INCLUSIVE range bound on `f1` in
        the order's starting direction (`f1 <= before` when descending); `since` is the matching INCLUSIVE
        bound in the OTHER direction (`f1 >= since` when descending). Both are on the SAME property `f1`, so
        the pair is a single-property RANGE that binds on EVERY page — no keyset OR, no multi-property
        inequality, so this needs only single-property-range support that every Datastore database has.
        Returns `(rows, next_cursor)`: `next_cursor` is the opaque token
        that resumes exactly after the last returned row, or None when no further row exists. A row lacking
        an order property is not in the result (Datastore does not index a property an entity lacks). Needs
        the SAME composite `(<equals…>, f1 [desc], f2 [asc])` IX2 declared — the OR is simply gone.

        SEAM: `start_cursor`/`next_cursor` are only valid for the SAME query shape (same `equals`, `order`
        and `before`); a stable `/recent` pagination session (what a client app does) keeps them fixed. The fake
        (`InMemoryDatastore`) models the token as a logical `(f1, f2)` resume position; the real client
        passes Datastore's own `next_page_token` bytes straight through — either way opaque to the caller."""
        ...
    def reindex_all(self, kind: str, *, ancestor: Ancestor = None,
                    exclude_from_indexes: "tuple[str, ...]" = (), dry_run: bool = False) -> int:
        """Rewrite every entity of `kind` under `ancestor` whose stored exclusion set differs from
        `exclude_from_indexes`, changing ONLY which properties are indexed (every value kept as stored);
        returns how many differ (and were rewritten, unless `dry_run`). A per-entity transaction on real
        Datastore, so a concurrent writer is never overwritten with a stale copy."""
        ...
    def delete(self, kind: str, name: str, *, ancestor: Ancestor = None) -> None: ...
    def delete_where(self, kind: str, *, equals: Mapping[str, str], ancestor: Ancestor = None) -> None: ...
    def names(self, kind: str, *, ancestor: Ancestor = None) -> list[str]:
        """The key NAMES of `kind` under `ancestor` — a keys-only read, so no property is paid for."""
        ...
    def delete_many(self, kind: str, names: Iterable[str], *, ancestor: Ancestor = None) -> None:
        """Delete these names under `ancestor`, in commits Datastore accepts (≤ 500 entities each)."""
        ...
    def update_if(self, kind: str, name: str, *, ancestor: Ancestor = None, expect: Mapping[str, object],
                  patch: Mapping[str, object], exclude_from_indexes: "tuple[str, ...]" = ()) -> bool:
        """ATOMIC read-check-write of ONE entity: when it exists and every `expect` property equals the
        stored value, set each `patch` property (a None value REMOVES it) and write it back; otherwise write
        nothing. Returns whether it wrote. Real Datastore runs it in a TRANSACTION (a concurrent write to the
        entity group aborts it, and it retries), so a writer that moved the entity in between is never
        overwritten with a stale copy. Every other property is kept exactly as stored."""
        ...


def _eq(stored, wanted) -> bool:
    """Datastore equality: on a LIST property it matches when ANY member equals the value (each member is
    its own index entry) — the semantics `ytypes` relies on for "of this type or any descendant"."""
    if isinstance(stored, list):
        return wanted in stored
    return stored == wanted


class InMemoryDatastore:
    """An in-memory `DatastoreClient` — tests + a local simulation of the cloud projection store. Keys by
    `(ancestor, kind, name)`, so a KEY operation (fetch/delete/upsert) addresses exactly one entity and two
    books' `/manifest.yobj` are two entities.

    TWO THINGS IT MODELS THAT AN OBVIOUS FAKE GETS WRONG, both of which decide real designs:

    * AN ANCESTOR IS A KEY PREFIX, NOT A PARTITION. A QUERY given an ancestor sees only that group; a
      query given NONE sees **every** entity of the kind, ancestored or not. This fake used to treat the
      ancestor as a partition (`key[0] == ancestor`), which made ancestored rows invisible to an
      ancestor-less query and so made cross-book queries look impossible over `ArchivistPath` — they were
      always possible (`_query` already passes `ancestor=None` through). `public_feed` is exactly that
      query, and it is only expressible because this is how Datastore actually behaves.
    * `exclude_from_indexes` IS HONOURED. An unindexed property is INVISIBLE to queries in real Datastore
      — an entity is simply not returned by a filter or a sort on it. A fake that recorded the exclusion
      list and queried anyway would let a repository ship an index budget its rows cannot serve, and the
      first symptom would be an empty page in production."""

    #: `indexes=` default: the service's own declarations (`deploy/index.yaml`).
    DECLARED = object()

    def __init__(self, indexes: Any = DECLARED) -> None:
        self._e: dict[tuple, dict] = {}                # (ancestor, kind, name) -> props
        self._unindexed: dict[tuple, frozenset] = {}   # …and the properties that entity did NOT index
        # THE COMPOSITE-INDEX REQUIREMENT (a third thing an obvious fake gets wrong): a query whose shape
        # has no declared composite is REFUSED here, as Datastore refuses it with a 400 — see
        # `index.datastore_indexes`. `indexes=None` checks nothing; the default reads deploy/index.yaml.
        self._indexes = datastore_indexes.load_declared() if indexes is InMemoryDatastore.DECLARED \
            else indexes
        self.used_indexes: set = set()                 # the declared indexes a query was served by

    def _require(self, kind, *, ancestor, equals, orders) -> None:
        idx = datastore_indexes.require(self._indexes, kind=kind, ancestor=ancestor is not None,
                                        equals=equals, orders=orders)
        if idx is not None:
            self.used_indexes.add(idx)

    def _indexed(self, key: tuple, field: str) -> bool:
        return field not in self._unindexed.get(key, frozenset())

    def _match(self, kind: str, equals: Mapping[str, str], ancestor):
        # `ancestor is None` → the WHOLE kind (a key prefix left unspecified matches every prefix), not
        # "the entities that happen to have no ancestor".
        return [(key, p) for key, p in self._e.items()
                if (ancestor is None or key[0] == ancestor) and key[1] == kind
                and all(self._indexed(key, f) and _eq(p.get(f), v) for f, v in equals.items())]

    def upsert(self, kind, name, props, *, ancestor=None, exclude_from_indexes=()) -> None:
        key = (ancestor, kind, name)
        self._e[key] = dict(props)
        # Datastore stores an `exclude_from_indexes` name ONLY for a property the entity actually carries and
        # drops the rest on put; model that here so the stored exclusion set is always a subset of the
        # entity's keys. Without this the fake CONVERGED where real Datastore does not (a row missing an
        # excluded property), which is why no test caught the reindex non-convergence bug.
        self._unindexed[key] = frozenset(exclude_from_indexes) & props.keys()

    def fetch(self, kind, name, *, ancestor=None) -> Optional[dict]:
        # A KEY lookup, and the ancestor is part of the key — so this is exact, and it reads the WHOLE
        # entity: indexing decides queryability, never what is stored.
        p = self._e.get((ancestor, kind, name))
        return dict(p) if p is not None else None

    def fetch_many(self, kind, names) -> dict[str, dict]:
        got = {n: self.fetch(kind, n) for n in names}
        return {n: p for n, p in got.items() if p is not None}

    def query(self, kind, *, equals, ancestor=None) -> list[dict]:
        return [dict(p) for _, p in self._match(kind, equals, ancestor)]

    def query_page(self, kind, *, equals, limit, after=None, order="path", descending=False,
                   ancestor=None):
        self._require(kind, ancestor=ancestor, equals=equals, orders=((order, descending),))
        matched = [(key, p) for key, p in self._match(kind, equals, ancestor)
                   if self._indexed(key, order) and order in p]   # no index entry → not in the result
        rows = sorted((dict(p) for _key, p in matched),
                      key=lambda r: r.get(order, ""), reverse=descending)
        if after is not None:
            rows = [r for r in rows
                    if (r.get(order, "") < after if descending else r.get(order, "") > after)]
        return rows[:limit], len(rows) > limit

    @staticmethod
    def _mint_cursor(pos: tuple) -> bytes:
        """The fake's native token: the resume position `(f1, f2)`, JSON bytes — opaque to the caller, as
        Datastore's own `next_page_token` is. `fetch(start_cursor=)` resumes strictly after it."""
        import json as _json
        return _json.dumps([pos[0], pos[1]], separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _read_cursor(token: "Optional[bytes]") -> Optional[tuple]:
        if not token:
            return None
        import json as _json
        try:
            v1, v2 = _json.loads(bytes(token).decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError):
            raise BadRecentQuery("unreadable cursor") from None
        return v1, v2

    def query_cursor(self, kind, *, equals, order, limit, before=None, since=None,
                     start_cursor=None, ancestor=None):
        # IX2b: a NATIVE-CURSOR page — no keyset OR. The composite-index requirement is UNCHANGED (same
        # `equals` + `order`), so `_require` still refuses an undeclared shape exactly as before.
        (f1, d1), (f2, d2) = order
        self._require(kind, ancestor=ancestor, equals=equals, orders=order)
        # An entity is in the sort's index only when it HAS each order property and indexes it.
        rows = [dict(p) for key, p in self._match(kind, equals, ancestor)
                if all(f in p and self._indexed(key, f) for f in (f1, f2))]
        if before is not None:                              # the range's upper bound, applied on EVERY page
            rows = [r for r in rows if (r[f1] <= before if d1 else r[f1] >= before)]
        if since is not None:                               # the range's lower bound — same property `f1`
            rows = [r for r in rows if (r[f1] >= since if d1 else r[f1] <= since)]
        rows.sort(key=lambda r: r[f2], reverse=d2)          # the tie-break first…
        rows.sort(key=lambda r: r[f1], reverse=d1)          # …under the leading order (a stable sort)
        pos = self._read_cursor(start_cursor)               # resume strictly AFTER the token's position
        if pos is not None:
            v1, v2 = pos
            rows = [r for r in rows
                    if (r[f1] < v1 if d1 else r[f1] > v1)
                    or (r[f1] == v1 and (r[f2] < v2 if d2 else r[f2] > v2))]
        page = rows[:limit]
        nxt = self._mint_cursor((page[-1][f1], page[-1][f2])) if (len(rows) > limit and page) else None
        return page, nxt

    def reindex_all(self, kind, *, ancestor=None, exclude_from_indexes=(), dry_run=False) -> int:
        # Same correctness as `GoogleDatastoreClient.reindex_all`: a row differs only over the properties it
        # HAS, and the stored exclusion set is `want` narrowed to those (Datastore drops the absent names).
        want, n = frozenset(exclude_from_indexes), 0
        for key, p in self._match(kind, {}, ancestor):
            eff = frozenset(want & p.keys())
            if self._unindexed.get(key, frozenset()) != eff:
                n += 1
                if not dry_run:
                    self._unindexed[key] = eff
        return n

    def delete(self, kind, name, *, ancestor=None) -> None:
        key = (ancestor, kind, name)
        self._e.pop(key, None)
        self._unindexed.pop(key, None)

    def delete_where(self, kind, *, equals, ancestor=None) -> None:
        for key, _ in self._match(kind, equals, ancestor):
            self._e.pop(key, None)
            self._unindexed.pop(key, None)

    def names(self, kind, *, ancestor=None) -> list[str]:
        return [key[2] for key, _ in self._match(kind, {}, ancestor)]

    def delete_many(self, kind, names, *, ancestor=None) -> None:
        for name in names:
            self.delete(kind, name, ancestor=ancestor)

    def update_if(self, kind, name, *, ancestor=None, expect, patch, exclude_from_indexes=()) -> bool:
        # ATOMIC here by construction (one process, no await between the check and the write) — the
        # property the real client gets from a transaction. It writes the dict in place and never calls
        # `upsert`, exactly as a transactional commit is one write of the entity as read INSIDE it.
        key = (ancestor, kind, name)
        e = self._e.get(key)
        if e is None or any(e.get(f) != v for f, v in expect.items()):
            return False
        for f, v in patch.items():
            if v is None:
                e.pop(f, None)
            else:
                e[f] = v
        # Union the new exclusions, then narrow to the entity's present keys — Datastore drops the rest on
        # put, keeping the stored exclusion set a subset of the entity's keys (matches `GoogleDatastoreClient`).
        self._unindexed[key] = frozenset(
            (self._unindexed.get(key, frozenset()) | set(exclude_from_indexes)) & e.keys())
        return True


class DatastoreRepository:
    """The lookup-path `Repository` over a `DatastoreClient`. `put_book` replaces a book's projection
    wholesale — idempotent, matching the other impls.

    **THE ROOT IS WRITTEN LAST, IN BOTH WRITERS, BECAUSE NOTHING HERE IS A TRANSACTION.** Every entity is
    its own write. (SQLite keeps the SAME order inside its transaction, because its one connection is
    shared by the handler threads and a transaction does not hide its uncommitted steps from them —
    `SqliteRepository.put_book`.) `put_book` used to delete
    every path, write the new root, then re-insert the paths one by one — so for the length of a WHOLE
    BOOK a reader was told "the index is at the new root" and "this record is not there", and a record
    that exists read as never written. The order now keeps one invariant: **the paths are
    never BEHIND the recorded root.** Every path of `root_kuri` is present by the time `root_kuri` names
    it; an answer can only be AHEAD of it — a path of the root being projected, already written."""

    def __init__(self, client: DatastoreClient) -> None:
        self.client = client

    def close(self) -> None:
        """Release the Datastore client's transport, best-effort (a re-dialing watcher builds one per
        connection; dropping them unclosed leaks sockets until GC)."""
        close = getattr(self.client, "close", None)
        if callable(close):
            close()

    def _anc(self, book_uuid: str):
        """The book's entity-group root: a book's path + participant entities live UNDER this ancestor, so
        every book-scoped op is one strongly-consistent group + every query is ancestor-scoped (never a
        cross-book scan). The book entity itself is this root (no ancestor)."""
        return (_BOOK_KIND, book_uuid)

    #: Takes the IX1b row facts (`ancestry`/`commit`) — see `Repository.put_book`.
    projects_row_facts = True

    def put_book(self, book_uuid: str, *, root_kuri: str, paths: Mapping[str, str],
                 ytypes: Optional[Mapping[str, str]] = None,
                 sizes: Optional[Mapping[str, int]] = None,
                 ancestry=None, commit=None) -> None:
        norm = {normalize_path(p): k for p, k in paths.items()}  # normalize-then-dedup (last write wins)
        types = {normalize_path(p): t for p, t in (ytypes or {}).items() if t is not None}
        byte_sizes = {normalize_path(p): s for p, s in (sizes or {}).items() if s is not None}
        chains = _norm_map(ancestry)
        folders = {parent_of(p) for p in norm}  # a path is a folder iff it parents some stored path
        anc = self._anc(book_uuid)
        # UPSERT, THEN PRUNE, THEN THE ROOT — see the class docstring. A path in both the old and the new
        # projection is never absent; a stale one goes before the root that no longer holds it is replaced.
        # The rows being replaced are read WHOLE (this was a keys-only read): a wholesale write keeps an
        # unchanged path's commits and ancestry (`row_facts`), so it must know them. One read per row on a
        # write that already rewrites every row — the wholesale path is O(book) either way.
        prev = {e["path"]: e for e in self.client.query(_PATH_KIND, equals={}, ancestor=anc)
                if "path" in e}
        stale = set(prev) - set(norm)   # this book only
        for p, k in norm.items():
            self.client.upsert(_PATH_KIND, p,
                               self._props(book_uuid, p, k, is_folder=p in folders,
                                           ytype=types.get(p), size=byte_sizes.get(p),
                                           facts=row_facts(p, k, ytype=types.get(p),
                                                           ancestry=chains.get(p), prev=prev.get(p),
                                                           commit=commit)),
                               ancestor=anc, exclude_from_indexes=_PATH_UNINDEXED)
        self.client.delete_many(_PATH_KIND, sorted(stale), ancestor=anc)
        if root_kuri is not None:   # None → the rows only (root-last: the caller set_root()s)
            self.client.upsert(_BOOK_KIND, book_uuid, {"book_uuid": book_uuid, "root_kuri": root_kuri})

    @staticmethod
    def _props(book_uuid: str, path: str, kuri: str, *, is_folder: bool,
               ytype: Optional[str], size: Optional[int], facts: Optional[dict] = None) -> dict:
        """One path entity's properties.

        `parent` (indexed) + `is_folder` power the O(page) ancestor `children` query; `ytype` powers the
        O(page) `entries_by_ytype` one; `size` rides along free (the parent folder stated it).

        `book_uuid` IS STORED, and it used to be deliberately absent — "the ancestor key carries it (use
        the ancestor, don't duplicate/filter it)". That rule was right for every BOOK-SCOPED query, which
        is what existed at the time, and it is still how those queries work: they pass the ancestor and do
        not filter this column. It is reversed for one reason. An ancestor is a key PREFIX: a query that
        supplies none spans the whole kind, so a CROSS-BOOK query was always expressible — but its rows
        could not say which book they came from, because the only record of that was the key prefix the
        query had just declined to constrain. Storing it is the entire cost of the public feed.

        Absent facts are OMITTED rather than stored as None: Datastore indexes a null like any other
        value, so `ytype: None` on every non-record row would buy index entries for nothing.

        THE ROW FACTS (IX1b, `facts` = `row_facts(...)`), by the same rule: a level the path does not have
        ("" — `/journal` has no `level2`) is omitted, since no prefix filter asks for an EMPTY segment
        ("journal, any actant" is `level1 == "journal"` alone); `ytypes` is a LIST property (one index
        entry per member), omitted when empty; the four stamps are omitted when unknown, so an unstamped
        row simply falls out of a query ordered by `changed_at` until the backfill restores it.
        `_facts_row` reads an omitted level back as None, the stores' shared "absent"."""
        props = {"book_uuid": book_uuid, "path": path, "kuri": kuri, "parent": parent_of(path),
                 "is_folder": is_folder}
        if ytype is not None:
            props["ytype"] = ytype
        if size is not None:
            props["size"] = size
        if facts is not None:
            for f in LEVEL_FIELDS:
                if facts[f]:
                    props[f] = facts[f]
            if facts["ytypes"]:
                props["ytypes"] = list(facts["ytypes"])
            for f in STAMP_FIELDS:
                if facts[f] is not None:
                    props[f] = facts[f]
        return props

    def _has_children(self, book_uuid: str, path: str) -> bool:
        rows, _ = self.client.query_page(_PATH_KIND, equals={"parent": path}, limit=1,
                                         order="path", ancestor=self._anc(book_uuid))
        return len(rows) > 0

    def _restamp_is_folder(self, book_uuid: str, path: str) -> None:
        """Re-derive a stored path's `is_folder` from whether it currently has children — called for the
        parents a delta touched (a child add/remove can flip a folder↔leaf). No-op for `/` (not an entity)
        or an implicit folder with no own leaf entity."""
        if path == "/":
            return
        anc = self._anc(book_uuid)
        e = self.client.fetch(_PATH_KIND, path, ancestor=anc)
        if e is None:
            return
        want = self._has_children(book_uuid, path)
        if bool(e.get("is_folder")) != want:
            e["is_folder"] = want
            self.client.upsert(_PATH_KIND, path, e, ancestor=anc,
                               exclude_from_indexes=_PATH_UNINDEXED)

    def refresh_paths(self, book_uuid: str, *, root_kuri: str, upserts: Mapping[str, str],
                      removals: Iterable[str],
                      ytypes: Optional[Mapping[str, str]] = None,
                      sizes: Optional[Mapping[str, int]] = None,
                      ancestry=None, commit=None, fill_absent: bool = True, added=None) -> None:
        # Incremental delta (no delete_where — only the changed paths are touched). Removals first so a
        # folder↔leaf swap path ends on its new kuri. Maintains `parent`/`is_folder` (bounded: O(delta),
        # + one restamp per touched parent) so the O(page) `children` query stays correct incrementally.
        anc = self._anc(book_uuid)
        types = {normalize_path(p): t for p, t in (ytypes or {}).items() if t is not None}
        byte_sizes = {normalize_path(p): s for p, s in (sizes or {}).items() if s is not None}
        chains = _norm_map(ancestry)
        added_set = {normalize_path(p) for p in (added or ())}
        touched_parents: set[str] = set()
        for p in removals:
            np = normalize_path(p)
            self.client.delete(_PATH_KIND, np, ancestor=anc)
            touched_parents.add(parent_of(np))          # its parent may have become a leaf
        for p, k in upserts.items():
            np = normalize_path(p)
            # the whole entity is rewritten, so an upsert with no ytype leaves none behind — never the
            # previous occupant's label on new bytes. The row being replaced is read first (one key
            # lookup, O(delta)) for `row_facts`: a re-filed path keeps its `created_*`.
            facts = row_facts(np, k, ytype=types.get(np), ancestry=chains.get(np),
                              prev=self.client.fetch(_PATH_KIND, np, ancestor=anc), commit=commit,
                              fill_absent=fill_absent, added=np in added_set)
            self.client.upsert(_PATH_KIND, np,
                               self._props(book_uuid, np, k,
                                           is_folder=self._has_children(book_uuid, np),
                                           ytype=types.get(np), size=byte_sizes.get(np), facts=facts),
                               ancestor=anc, exclude_from_indexes=_PATH_UNINDEXED)
            touched_parents.add(parent_of(np))           # its parent is now a folder
        for parent in touched_parents:
            self._restamp_is_folder(book_uuid, parent)
        # THE ROOT LAST — see the class docstring. It was written FIRST, so for the length of the delta
        # a reader at the new root could be told a path it holds is absent.
        if root_kuri is not None:   # None → apply paths only, leave root (root-last: caller set_root()s)
            self.client.upsert(_BOOK_KIND, book_uuid, {"book_uuid": book_uuid, "root_kuri": root_kuri})

    def path_facts(self, book_uuid: str, path: str) -> Optional[dict]:
        e = self.client.fetch(_PATH_KIND, normalize_path(path), ancestor=self._anc(book_uuid))
        return _facts_row(e["path"], e["kuri"], e) if e else None

    #: Stamps rows in place, fill-if-absent (`stamp_rows`) — see `Repository.stamp_rows`.
    stamps_rows = True

    def _write_facts(self, book_uuid: str, kuris: Mapping[str, str],
                     want_of: Callable[[str, Mapping], Mapping], *, read: Callable[[str], Any]) -> int:
        """THE conditional fact write — `put_row_facts` (state outright) and `stamp_rows` (fill if absent)
        both go through it. SAFE BESIDE A LIVE WRITER: `read(path)` picks the rows whose facts differ (a
        re-run writes nothing); each is then written by `update_if` — conditional on the row's CURRENT kuri
        still being `kuris[path]`, and patching ONLY the fact properties. The read is a filter, never a
        source: an adopt that moves a row after it (a) makes the conditional write a no-op, and (b) could
        never be reverted by it, because no stale copy of the entity is written back."""
        anc, n = self._anc(book_uuid), 0
        for p, kuri in kuris.items():
            np = normalize_path(p)
            e = read(np)
            if e is None or e.get("kuri") != kuri:
                continue                                    # moved since — the refresh owns it
            want = want_of(np, e)
            if _facts_row(np, e["kuri"], e) == _facts_row(np, e["kuri"], {"ytype": e.get("ytype"), **want}):
                continue
            stated = self._props(book_uuid, np, kuri, is_folder=False, ytype=None, size=None, facts=want)
            patch = {f: stated.get(f) for f in LEVEL_FIELDS + ("ytypes",) + STAMP_FIELDS}  # None → removed
            # EXPECT THE ROW AS READ — its kuri AND its four stamps (gate round 4). The read above is
            # non-transactional and `want` was computed from it; a concurrent stamp at the same kuri (the
            # adopt filling another commit between the read and this write) would otherwise be patched
            # over, and "never overwrites" would be false. An absent stamp reads as None on both sides.
            expect = {"kuri": kuri, **{f: e.get(f) for f in STAMP_FIELDS}}
            if self.client.update_if(_PATH_KIND, np, ancestor=anc, expect=expect,
                                     patch=patch, exclude_from_indexes=_PATH_UNINDEXED):
                n += 1
        return n

    def put_row_facts(self, book_uuid: str, rows: Mapping[str, Mapping]) -> int:
        # the backfill states a whole book: ONE query for the snapshot, not a lookup per row
        rows = _norm_map(rows)
        held = {e["path"]: e for e in self.client.query(_PATH_KIND, equals={}, ancestor=self._anc(book_uuid))
                if "path" in e}
        return self._write_facts(book_uuid, {p: r.get("kuri") for p, r in rows.items()},
                                 lambda np, _cur: stated_facts(np, rows[np]), read=held.get)

    def stamp_rows(self, book_uuid: str, rows: Mapping[str, str], *, commit: Mapping[str, Any],
                   added: Iterable[str]) -> int:
        # a commit stamps its own few rows: one keyed lookup each, O(rows), never a whole-book query
        anc, added_set = self._anc(book_uuid), {normalize_path(p) for p in added}
        return self._write_facts(book_uuid, rows,
                                 lambda np, cur: filled_facts(np, cur, commit, added=np in added_set),
                                 read=lambda np: self.client.fetch(_PATH_KIND, np, ancestor=anc))

    def book_facts(self, book_uuid: str) -> dict:
        rows = self.client.query(_PATH_KIND, equals={}, ancestor=self._anc(book_uuid))
        return {e["path"]: _facts_row(e["path"], e["kuri"], e) for e in sorted(rows, key=lambda e: e["path"])}

    def root_kuri(self, book_uuid: str) -> Optional[str]:
        e = self.client.fetch(_BOOK_KIND, book_uuid)   # the entity-group root itself
        return e["root_kuri"] if e else None

    def root_kuris(self, book_uuids):
        got = self.client.fetch_many(_BOOK_KIND, dict.fromkeys(str(b) for b in book_uuids))
        return {b: e["root_kuri"] for b, e in got.items() if e.get("root_kuri") is not None}

    def set_root(self, book_uuid: str, root_kuri: str) -> None:
        self.client.upsert(_BOOK_KIND, book_uuid, {"book_uuid": book_uuid, "root_kuri": root_kuri})

    def kuri_for(self, book_uuid: str, path: str) -> Optional[str]:
        e = self.client.fetch(_PATH_KIND, normalize_path(path), ancestor=self._anc(book_uuid))
        return e["kuri"] if e else None

    def paths(self, book_uuid: str) -> list[str]:
        return sorted(e["path"] for e in self.client.query(_PATH_KIND, equals={}, ancestor=self._anc(book_uuid)))

    def children(self, book_uuid, folder, *, limit=DEFAULT_CHILDREN_LIMIT, after=None):
        # O(page): an ANCESTOR query scoped to the book's group, filtered `parent == folder`, keyset-
        # paginated by path — NEVER the O(book) `paths()` scan, NEVER a cross-book filter. This is why the
        # index is safe on a shared, short-timeout App Engine tier.
        folder = normalize_path(folder)
        rows, more = self.client.query_page(
            _PATH_KIND, equals={"parent": folder}, limit=min(limit, MAX_CHILDREN_LIMIT),
            after=after, order="path", ancestor=self._anc(book_uuid))
        return self._entries(rows, more)

    @staticmethod
    def _entries(rows, more):
        entries = [{"path": r["path"], "kuri": r["kuri"], "is_folder": bool(r.get("is_folder")),
                    **{f: r.get(f) for f in ENTRY_FIELDS}} for r in rows]
        return entries, (entries[-1]["path"] if more else None)

    def entries_by_ytype(self, book_uuid, ytype, *, limit=DEFAULT_CHILDREN_LIMIT, after=None,
                         descending=True):
        # Same O(page) ancestor shape as `children`, filtering `ytype ==` instead of `parent ==` and
        # keyseting by path in either direction. Each direction is its own composite index
        # (ancestor, ytype, path [desc]) — both declared in deploy/index.yaml.
        rows, more = self.client.query_page(
            _PATH_KIND, equals={"ytype": ytype}, limit=min(limit, MAX_CHILDREN_LIMIT),
            after=after, order="path", descending=descending, ancestor=self._anc(book_uuid))
        return self._entries(rows, more)

    def recent(self, book_uuid, *, levels, ytype=None, before=None, since=None, cursor=None,
               limit=DEFAULT_RECENT_LIMIT):
        # IX2b — ONE ancestor query per page, on Datastore's NATIVE CURSORS: equality on `is_folder`
        # (leaves), the prefix's levels and — for a type — the LIST property `ytypes` (an entity matches
        # when any member equals it, so a parent type finds its descendants), ordered `changed_at DESC,
        # path ASC`, resumed from the previous page's native `next_page_token`. `before`/`since` are the
        # `<=`/`>=` bounds of a single-property range on `changed_at` binding on EVERY page — no keyset OR, no multi-property inequality, so
        # this needs only what every Datastore database has. One composite per filter shape, (is_folder,
        # level1[, level2[, level3]][, ytypes], changed_at desc, path), UNCHANGED from IX2 in
        # deploy/index.yaml. A row with no `changed_at` has no entry in that index, so it is simply
        # absent — IX1b's "unknown until the backfill". The cursor is this backend's OWN opaque token.
        limit = min(max(1, limit), MAX_RECENT_LIMIT)
        start = _decode_ds_cursor(cursor)                  # bytes, or BadRecentQuery for a foreign token
        equals: dict = {"is_folder": False, **{f: levels[f] for f in LEVEL_FIELDS if f in levels}}
        if ytype:
            equals["ytypes"] = ytype
        rows, next_token = self.client.query_cursor(
            _PATH_KIND, equals=equals, order=(("changed_at", True), ("path", False)), limit=limit,
            before=before, since=since, start_cursor=start, ancestor=self._anc(book_uuid))
        page = [recent_row(r["path"], r["kuri"], r, r.get("size")) for r in rows]
        return page, _encode_ds_cursor(next_token)

    def leaf_row(self, book_uuid, path):
        e = self.client.fetch(_PATH_KIND, normalize_path(path), ancestor=self._anc(book_uuid))
        if e is None or e.get("is_folder"):
            return None
        return recent_row(e["path"], e["kuri"], e, e.get("size"))

    def reindex_paths(self, book_uuid: str, *, dry_run: bool = False) -> int:
        """Give every path row of the book the CURRENT index set (`_PATH_UNINDEXED`) — the one-off after a
        change to it (IX2 indexed `is_folder`, so a row written before stays out of `recent` until this or
        its next write). Only the index set changes; no value is rewritten. Returns the rows that differ."""
        return self.client.reindex_all(_PATH_KIND, ancestor=self._anc(book_uuid),
                                       exclude_from_indexes=_PATH_UNINDEXED, dry_run=dry_run)

    def remove_book(self, book_uuid: str) -> None:
        anc = self._anc(book_uuid)
        self.client.delete(_BOOK_KIND, book_uuid)                          # the group root
        self.client.delete_where(_PATH_KIND, equals={}, ancestor=anc)      # the group's paths
        self.client.delete_where(_PARTICIPANT_KIND, equals={}, ancestor=anc)   # the group's participants
        # the feed facts live ON the path rows, so a de-projected book's listings went with them

    # ---- the public feed: feed facts stamped onto path rows, queried WITHOUT an ancestor ----------

    def _stamp_feed(self, book_uuid: str, path: str, facts: Optional[dict]) -> None:
        """Set (or clear) one path row's feed facts, leaving the rest of the row untouched. A NO-OP when
        the path is not projected — the feed is a facet of the path projection, so there is no listing
        without the row it lists."""
        anc = self._anc(book_uuid)
        e = self.client.fetch(_PATH_KIND, path, ancestor=anc)
        if e is None:
            return
        for f in FEED_FACTS:
            e.pop(f, None)                       # absent, never None — a null is an index entry too
        e.update(facts or {})
        self.client.upsert(_PATH_KIND, path, e, ancestor=anc, exclude_from_indexes=_PATH_UNINDEXED)

    def put_public_post(self, *, book_uuid: str, path: str, kuri: str, posted_at: str) -> None:
        path = normalize_path(path)
        cursor = feed_cursor(posted_at, book_uuid, path)
        if cursor is None:
            # Over Datastore's indexed-value ceiling — the one impl where this is a hard write failure,
            # and the one where that failure would be unretryable. Not listed, still readable by path.
            return
        self._stamp_feed(book_uuid, path, {
            "visibility": PUBLIC_VISIBILITY, "posted_at": posted_at, "feed_cursor": cursor})

    def remove_public_post(self, book_uuid: str, path: str) -> None:
        self._stamp_feed(book_uuid, normalize_path(path), None)

    def public_feed(self, *, limit=DEFAULT_FEED_LIMIT, after=None, book_uuid=None):
        # THE CROSS-BOOK QUERY, and the only thing that makes it one is `ancestor=None`. An ancestor is a
        # key PREFIX: leaving it unspecified matches every prefix, so this scans the whole kind — every
        # book's paths — and `visibility == public` selects the listed ones. Passing `book_uuid` adds an
        # equality filter and narrows the same query to one member (still ancestor-less, so `public_feed`
        # has ONE shape and matches what the other two impls do with a plain column).
        # Composites: (visibility, feed_cursor desc) and (book_uuid, visibility, feed_cursor desc), both
        # NON-ancestor — DIRECTION and ANCESTOR are both part of a Datastore index, so the existing
        # `ancestor: yes` ones do not serve these. Declared in deploy/index.yaml.
        equals = {"visibility": PUBLIC_VISIBILITY}
        if book_uuid is not None:
            equals["book_uuid"] = book_uuid
        rows, more = self.client.query_page(
            _PATH_KIND, equals=equals, limit=min(limit, MAX_FEED_LIMIT), after=after,
            order="feed_cursor", descending=True, ancestor=None)
        page = [{**{f: r.get(f) for f in FEED_FIELDS}, "cursor": r.get("feed_cursor")} for r in rows]
        return page, (page[-1]["cursor"] if more else None)

    def put_api_participant(self, book_uuid: str, key_id: str, record: Mapping[str, object]) -> None:
        # the post office's book-level deposit lane — the non-secret verification row (NEVER the secret),
        # a rebuildable projection of the sealed book leaf. Keyed by key_id UNDER the book ancestor.
        self.client.upsert(_PARTICIPANT_KIND, key_id, {
            "key_id": key_id,
            "key_hash": str(record.get("key_hash", "")),
            "participant_id": str(record.get("participant_id", "")),
            "status": str(record.get("status", "")),
            "scopes": list(record.get("scopes") or []),
        }, ancestor=self._anc(book_uuid))

    def get_api_participant(self, book_uuid: str, key_id: str) -> Optional[dict]:
        e = self.client.fetch(_PARTICIPANT_KIND, key_id, ancestor=self._anc(book_uuid))
        if not e:
            return None
        return {"key_hash": e.get("key_hash", ""), "participant_id": e.get("participant_id", ""),
                "status": e.get("status", ""), "scopes": list(e.get("scopes") or [])}

    def apply_acl_snapshot(self, *, channels: Mapping[int, Mapping[str, object]],
                           books: Mapping[str, int], cursor: Mapping[str, object]) -> None:
        # Datastore has no single multi-kind transaction of this shape — apply entities first and the
        # CURSOR LAST, so a crash mid-apply leaves the old (or absent) cursor and authorize stays/goes
        # fail-closed rather than trusting a half-written table; the next apply is set-idempotent.
        #
        # **WRITE THE NEW ROWS, THEN DELETE ONLY THE STALE ONES.** This used to delete the whole table
        # first and re-create it row by row, so for the length of the rewrite every book read as having
        # no actants and no listeners — and every ACL change anywhere on the chain re-ran it. On a live
        # deployment, seating one machine (two ACL events) made a client app's writes seconds later 403 at
        # `/authorize-write`, `-batch` and `-prefix`; the same writes a minute later were 200. Upserting first
        # means a channel present in both snapshots is readable at every moment, as
        # its old row or its new one; only a channel that LEFT the snapshot disappears.
        for cid, m in channels.items():
            self.client.upsert(_ACL_KIND, str(int(cid)), {
                "channel_id": int(cid),
                "actants": [str(a) for a in (m.get("actants") or [])],
                "listeners": [str(x) for x in (m.get("listeners") or [])],
            })
        keep = {str(int(cid)) for cid in channels}
        self.client.delete_many(_ACL_KIND, [n for n in self.client.names(_ACL_KIND) if n not in keep])
        for b, c in books.items():
            self.client.upsert(_ACL_BOOK_KIND, str(b), {"book_uuid": str(b), "channel_id": int(c)})
        keep_books = {str(b) for b in books}
        self.client.delete_many(_ACL_BOOK_KIND,
                                [n for n in self.client.names(_ACL_BOOK_KIND) if n not in keep_books])
        self.client.upsert(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME, {
            "block_number": int(cursor["block_number"]), "block_hash": str(cursor.get("block_hash", "")),
            "finalized_head": int(cursor["finalized_head"]), "chain_head": int(cursor["chain_head"]),
            "updated_at": float(cursor["updated_at"]),
        })

    def record_acl_heads(self, *, finalized_head: int, chain_head: int, updated_at: float) -> None:
        cur = self.client.fetch(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME) or {"block_number": -1, "block_hash": ""}
        cur.update(finalized_head=int(finalized_head), chain_head=int(chain_head),
                   updated_at=float(updated_at), paused=False)   # a heartbeat = alive → clear any pause
        self.client.upsert(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME, cur)

    def set_acl_paused(self, paused: bool = True) -> None:
        cur = self.client.fetch(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME) or {"block_number": -1, "block_hash": ""}
        cur["paused"] = bool(paused)
        self.client.upsert(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME, cur)

    def advance_acl_cursor(self, *, cursor: Mapping[str, object]) -> None:
        self.client.upsert(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME, {
            "block_number": int(cursor["block_number"]), "block_hash": str(cursor.get("block_hash", "")),
            "finalized_head": int(cursor["finalized_head"]), "chain_head": int(cursor["chain_head"]),
            "updated_at": float(cursor["updated_at"]),
        })

    def acl_channel_count(self) -> int:
        return len(self.client.query(_ACL_KIND, equals={}))

    def channel_acl(self, channel_id: int) -> Optional[dict]:
        e = self.client.fetch(_ACL_KIND, str(int(channel_id)))
        if not e:
            return None
        return {"actants": list(e.get("actants") or []), "listeners": list(e.get("listeners") or [])}

    def acl_channel_for_book(self, book_uuid: str) -> Optional[int]:
        e = self.client.fetch(_ACL_BOOK_KIND, str(book_uuid))
        return int(e["channel_id"]) if e else None

    def acl_cursor(self) -> Optional[dict]:
        e = self.client.fetch(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME)
        if not e:
            return None
        cur = {"block_number": int(e.get("block_number", -1)), "block_hash": e.get("block_hash", ""),
               "finalized_head": int(e.get("finalized_head", 0)),
               "chain_head": int(e.get("chain_head", 0)), "updated_at": float(e.get("updated_at", 0.0))}
        if e.get("paused"):
            cur["paused"] = True
        return cur

    def clear_acl(self) -> None:
        self.client.delete(_ACL_CURSOR_KIND, _ACL_CURSOR_NAME)   # cursor FIRST: deny before the table empties
        self.client.delete_where(_ACL_KIND, equals={})
        self.client.delete_where(_ACL_BOOK_KIND, equals={})

    def raise_integrity_alarm(self, *, book_uuid: str, channel_id: int, root_kuri: str,
                              missing_kuri: str, kind: str, at: float) -> None:
        name = f"{book_uuid}|{missing_kuri}|{kind}"      # same identity as sqlite's composite PK
        row = self.client.fetch(_INTEGRITY_KIND, name)
        if row is None:
            row = {"book_uuid": str(book_uuid), "channel_id": int(channel_id),
                   "root_kuri": str(root_kuri), "missing_kuri": str(missing_kuri), "kind": str(kind),
                   "first_seen": float(at), "last_retry": float(at), "retries": 0}
        else:
            row.update(channel_id=int(channel_id), root_kuri=str(root_kuri),
                       last_retry=float(at), retries=int(row.get("retries", 0)) + 1)
        self.client.upsert(_INTEGRITY_KIND, name, row)

    def clear_integrity_alarms(self, book_uuid: str, kind: Optional[str] = None) -> int:
        equals = {"book_uuid": str(book_uuid)}
        if kind is not None:
            equals["kind"] = str(kind)
        rows = self.client.query(_INTEGRITY_KIND, equals=equals)
        self.client.delete_where(_INTEGRITY_KIND, equals=equals)
        return len(rows)

    def integrity_alarms(self, book_uuid: Optional[str] = None) -> list[dict]:
        equals = {} if book_uuid is None else {"book_uuid": str(book_uuid)}
        rows = [dict(e) for e in self.client.query(_INTEGRITY_KIND, equals=equals)]
        return sorted(rows, key=lambda r: (r.get("first_seen", 0.0), r.get("book_uuid", ""),
                                           r.get("missing_kuri", "")))

    def record_serving_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                            at: float) -> None:
        row = self.client.fetch(_HEADS_KIND, str(book_uuid)) or dict(_EMPTY_HEADS)
        row.update(serving_commit_kuri=str(commit_kuri), serving_root_kuri=str(root_kuri),
                   updated_at=float(at))
        self.client.upsert(_HEADS_KIND, str(book_uuid), row)

    def record_anchored_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                             block_number: Optional[int] = None, at: float = 0.0) -> None:
        row = self.client.fetch(_HEADS_KIND, str(book_uuid)) or dict(_EMPTY_HEADS)
        row.update(anchored_commit_kuri=str(commit_kuri), anchored_root_kuri=str(root_kuri),
                   anchored_block=int(block_number) if block_number is not None else None,
                   updated_at=float(at))
        self.client.upsert(_HEADS_KIND, str(book_uuid), row)

    def book_heads(self, book_uuid: str) -> Optional[dict]:
        row = self.client.fetch(_HEADS_KIND, str(book_uuid))
        return {**_EMPTY_HEADS, **row} if row is not None else None

    def quarantine_pending_tail(self, book_uuid: str, rows: list, *, reason: str, at: float) -> int:
        new = 0
        for r in rows:
            name = f"{book_uuid}|{r['commit_kuri']}"     # same identity as sqlite's composite PK
            if self.client.fetch(_QUARANTINE_KIND, name) is not None:
                continue
            self.client.upsert(_QUARANTINE_KIND, name, {
                "book_uuid": str(book_uuid), "commit_kuri": str(r["commit_kuri"]),
                "root_kuri": str(r.get("root_kuri") or ""), "seq": int(r.get("seq") or 0),
                "reason": str(reason), "quarantined_at": float(at)})
            new += 1
        return new

    def quarantined_tail(self, book_uuid: str) -> list[dict]:
        rows = [{k: e.get(k) for k in ("commit_kuri", "root_kuri", "seq", "reason", "quarantined_at")}
                for e in self.client.query(_QUARANTINE_KIND, equals={"book_uuid": str(book_uuid)})]
        return sorted(rows, key=lambda r: (r.get("seq") or 0, r.get("commit_kuri") or ""))

    # Stage-3 metrics/watcher-stats: structural no-op stubs to keep the `Repository` Protocol
    # conformance. A serverless multi-instance Datastore index has PER-INSTANCE counters — a shared
    # read-modify-write per counter row is a poor Datastore fit and a different metrics story anyway
    # (out of scope, design risk #6). So on Datastore these counters are volatile: writes no-op, reads
    # empty, and the `/metrics` `persisted`/`watcher` sections are simply absent.
    def bump_request_metrics(self, rows: list[dict], *, at: float) -> None:
        pass

    def request_metrics(self) -> list[dict]:
        return []

    def record_refresh_stat(self, channel_id: int, book_uuid: str, *, at: float, duration_s: float,
                            paths_changed: Optional[int], outcome: str) -> None:
        pass

    def record_sweep_stat(self, *, at: float, duration_s: float, books_refreshed: int,
                          channels_scanned: int) -> None:
        pass

    def refresh_stats(self) -> list[dict]:
        return []

    def sweep_stat(self) -> Optional[dict]:
        return None


class GoogleDatastoreClient:
    """Ancestor-aware adapter over `google-cloud-datastore` (lazy import; live/attended only — unit tests
    use `InMemoryDatastore`). Ancestors map to Datastore's NATIVE parent keys: a book-scoped entity's key
    is `Key(_BOOK_KIND, book_uuid, <kind>, <name>)`, so it lives in the book's entity group; a book-scoped
    read is an ANCESTOR query (`query(ancestor=book_key)`) — strongly consistent + scoped to that one
    group, never a cross-book scan. (A note on `google-cloud-ndb`: ndb's
    Model-per-kind ORM fights this generic (kind, name, props) surface; datastore gives the SAME ancestor
    model cleanly, so this adapter uses it. An ndb adapter would be a Models-per-kind rewrite of THIS class
    only — the Protocol + repository + queries are already ancestor-correct.)"""

    def __init__(self, *, namespace: Optional[str] = None, client=None):
        from google.cloud import datastore  # lazy: keep the dep off the default import path

        self._ds = client or datastore.Client(namespace=namespace)

    def close(self) -> None:
        close = getattr(self._ds, "close", None)   # google-cloud Client.close (absent on old versions)
        if callable(close):
            close()

    def _key(self, kind: str, name: str, ancestor):
        return self._ds.key(ancestor[0], ancestor[1], kind, name) if ancestor else self._ds.key(kind, name)

    def _query(self, kind: str, equals: Mapping[str, str], ancestor):
        q = self._ds.query(kind=kind, ancestor=(self._ds.key(*ancestor) if ancestor else None))
        for f, v in equals.items():
            q.add_filter(f, "=", v)
        return q

    def upsert(self, kind, name, props, *, ancestor=None, exclude_from_indexes=()) -> None:
        e = self._ds.entity(key=self._key(kind, name, ancestor),
                            exclude_from_indexes=tuple(exclude_from_indexes))
        e.update(props)
        self._ds.put(e)

    def fetch(self, kind, name, *, ancestor=None) -> Optional[dict]:
        e = self._ds.get(self._key(kind, name, ancestor))
        return dict(e) if e is not None else None

    def fetch_many(self, kind, names) -> dict[str, dict]:
        keys, out = [self._key(kind, n, None) for n in names], {}
        for i in range(0, len(keys), _LOOKUP_CHUNK):
            # `get_multi` repeats what Datastore deferred, and leaves a missing key out
            out.update((e.key.name, dict(e)) for e in self._ds.get_multi(keys[i:i + _LOOKUP_CHUNK]))
        return out

    def query(self, kind, *, equals, ancestor=None) -> list[dict]:
        return [dict(e) for e in self._query(kind, equals, ancestor).fetch()]

    def query_page(self, kind, *, equals, limit, after=None, order="path", descending=False,
                   ancestor=None):
        q = self._query(kind, equals, ancestor)
        if after is not None:
            # keyset: the inequality field must be the first order (and paging DESC walks backward)
            q.add_filter(order, "<" if descending else ">", after)
        q.order = [("-" + order) if descending else order]
        rows = [dict(e) for e in q.fetch(limit=limit + 1)]   # +1 sentinel → detect a next page
        return rows[:limit], len(rows) > limit

    def query_cursor(self, kind, *, equals, order, limit, before=None, since=None,
                     start_cursor=None, ancestor=None):
        # IX2b — ONE query, on Datastore's NATIVE CURSORS. NO `Or`/`And` disjunction and NO multi-property
        # inequality: the page is the plain filtered+ordered scan `(…equals…, f1 desc, f2 asc)` resumed
        # from `start_cursor`, and `before`/`since` are single-property `<=`/`>=` range bounds on the SAME
        # f1 — a single-property range, a feature every Datastore database has, so this never depends on
        # Firestore-in-Datastore's OR engine (which may not be enabled on the target database, and which no
        # test here runs against real Datastore).
        from google.cloud.datastore.query import PropertyFilter

        (f1, d1), (f2, d2) = order
        q = self._query(kind, equals, ancestor)
        if before is not None:
            q.add_filter(filter=PropertyFilter(f1, "<=" if d1 else ">=", before))
        if since is not None:                               # matching bound in the other direction, same f1
            q.add_filter(filter=PropertyFilter(f1, ">=" if d1 else "<=", since))
        q.order = [("-" + f1) if d1 else f1, ("-" + f2) if d2 else f2]
        it = q.fetch(limit=limit, start_cursor=start_cursor)
        rows = [dict(e) for e in it]                          # consume the page…
        # …then read the native resume token. `next_page_token` is set to the end cursor only when
        # Datastore reports MORE_RESULTS_AFTER_LIMIT, and is falsy when the scan finished within `limit`,
        # so a truthy token means "a further row exists" — no extra probe, ONE query per page. SEAM: were
        # a client to hand back a token on an exactly-full LAST page, the next fetch from it returns an
        # empty page then None — contract-legal (an empty page is not an error, cursor is null next).
        return rows, (it.next_page_token or None)

    def reindex_all(self, kind, *, ancestor=None, exclude_from_indexes=(), dry_run=False) -> int:
        # Read the entities once (their exclusion sets come back with them), then rewrite only those that
        # differ — each in its own transaction that re-reads the entity, so a concurrent write lands first
        # and is kept: only `exclude_from_indexes` changes, never a value.
        #
        # A row "differs" ONLY over the properties it ACTUALLY HAS. Datastore stores an `exclude_from_indexes`
        # name only for a property the entity carries and DROPS the rest on put, so a folder row (no `size`)
        # or a public-feed-only row (no `posted_at`) can never carry that absent name — comparing the stored
        # set against the full `want` was NEVER equal for such a row, so the tool rewrote every one on every
        # run and never converged (on a live book: `rows_reindex_differing` stuck at the same count across
        # re-runs). Compare
        # against `want` narrowed to the properties the entity HAS; the write below still passes the full
        # `want` and Datastore drops the absent names itself (harmless).
        want, n = set(exclude_from_indexes), 0
        for e in self._query(kind, {}, ancestor).fetch():
            if set(e.exclude_from_indexes) == (want & set(e.keys())):
                continue
            n += 1
            if dry_run:
                continue
            with self._ds.transaction():
                cur = self._ds.get(e.key)
                if cur is not None and set(cur.exclude_from_indexes) != (want & set(cur.keys())):
                    cur.exclude_from_indexes = set(want)
                    self._ds.put(cur)
        return n

    def delete(self, kind, name, *, ancestor=None) -> None:
        self._ds.delete(self._key(kind, name, ancestor))

    def delete_where(self, kind, *, equals, ancestor=None) -> None:
        # CHUNKED. `put_book` clears a whole book's paths through here, and a 100k-path book was one
        # 100k-key `delete_multi` — over Datastore's cap of 500 entities per commit, which is a hard
        # failure rather than slowness. Batching keeps a re-projection of a large book survivable.
        # (`keys_only` because only the keys are needed; fetching whole entities in order to delete them
        # was paying for every property of every row.)
        #
        # `Query.keys_only()` MUTATES IN PLACE AND RETURNS None — chaining `.keys_only().fetch()` is an
        # AttributeError on every call. LIVE INCIDENT: a deployment's FIRST ACL snapshot
        # push died here inside `apply_acl_snapshot`, every node retry re-died, the ACL gate went stale,
        # and every operator write fail-closed — kilai pushes, console reads, capability mints, all 403.
        # The chained form broke EVERY delete_where caller
        # (put_book, remove_book, apply_acl_snapshot, clear_acl, clear_integrity_alarms) was dead
        # wherever that revision ran — remove_book worst of all: it deletes the group root FIRST,
        # so a de-projection on a broken deployment orphaned the book's path/participant rows.
        q = self._query(kind, equals, ancestor)
        q.keys_only()
        keys = [e.key for e in q.fetch()]
        for i in range(0, len(keys), _DELETE_CHUNK):
            self._ds.delete_multi(keys[i:i + _DELETE_CHUNK])

    def names(self, kind, *, ancestor=None) -> list[str]:
        q = self._query(kind, {}, ancestor)
        q.keys_only()                   # mutates in place and returns None — see `delete_where`
        return [e.key.name for e in q.fetch()]

    def update_if(self, kind, name, *, ancestor=None, expect, patch, exclude_from_indexes=()) -> bool:
        # A TRANSACTION per entity: the get and the put commit together or not at all. A concurrent write
        # to the book's entity group (an adopt moving this row) makes the commit fail with Aborted; the
        # retry re-reads, and then either sees the moved kuri (and writes nothing) or applies the patch to
        # the CURRENT entity. No stale copy of the entity is ever written back.
        import random
        import time as _time

        from google.api_core import exceptions as _gexc

        key = self._key(kind, name, ancestor)
        for attempt in range(5):
            try:
                with self._ds.transaction():
                    e = self._ds.get(key)
                    if e is None or any(e.get(f) != v for f, v in expect.items()):
                        return False
                    for f, v in patch.items():
                        if v is None:
                            e.pop(f, None)
                        else:
                            e[f] = v
                    e.exclude_from_indexes = set(e.exclude_from_indexes) | set(exclude_from_indexes)
                    self._ds.put(e)
                return True
            except _gexc.Conflict:
                # `Aborted` (gRPC) is a subclass of `Conflict`, and the REST transport reports contention
                # as a plain 409 `Conflict` — catch the parent. Bounded retries with a small jittered
                # backoff, so two writers colliding on one entity group do not retry in lock-step.
                if attempt == 4:
                    raise
                _time.sleep(random.uniform(0, 0.05 * (2 ** attempt)))
        return False

    def delete_many(self, kind, names, *, ancestor=None) -> None:
        keys = [self._key(kind, n, ancestor) for n in names]
        for i in range(0, len(keys), _DELETE_CHUNK):   # Datastore refuses > 500 entities per commit
            self._ds.delete_multi(keys[i:i + _DELETE_CHUNK])
