"""The lookup-path Repository: a per-book projection of the content tree — the `root_kuri` plus a
path→kuri map — that the index resolves from, and that `TreeBook` writes through after each cascade.

It is a **cache, not the source of truth**: durable truth is the content store (sealed leaf bytes) +
the chain (the `root_kuri` anchor), and the whole map is rebuildable from a `root_kuri` via the content
layer's `navigate.walk_leaves`. So an implementation may be volatile (`InMemoryRepository`) or persistent
(`SqliteRepository` — the default on any node, a Datastore one as an explicit opt-in) without changing
correctness — only durability. The index backend is independent of where content lives: sqlite is the
default index on a local box OR a cloud VM (a file beside the node); Datastore is an optional opt-in for a
serverless / multi-instance cloud index, never implied by "cloud".

Protocol-first so "local" and "cloud" are two wirings of the same index, same surface.
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, runtime_checkable


def normalize_path(path: str) -> str:
    """Absolute, no trailing slash — the canonical key form (matches the content layer's
    `cascade.normalize_path`). Internal double slashes are NOT collapsed, kept identical to the content
    layer on purpose so a path keys the same on both sides; callers pass single-slash paths."""
    return "/" + path.strip("/")


def parent_of(path: str) -> str:
    """The folder containing `path`. ``/a/b`` → ``/a``; ``/x`` → ``/``; ``/`` → ``/``. A path is a
    FOLDER iff it is `parent_of` some other stored path (the cascade only stores folders with content)."""
    head = path.rsplit("/", 1)[0]
    return head or "/"


# `/list` pagination bounds — the index is a shared resource on a short request timeout (App Engine),
# so a folder listing returns a bounded PAGE + a keyset cursor (the last path returned); the next page
# asks for children with `after=<cursor>`. Never an O(book) scan.
DEFAULT_CHILDREN_LIMIT = 500
MAX_CHILDREN_LIMIT = 2000

# The per-path facts the projection carries beyond the kuri. Every one is FREE at projection time: a
# folder's yObj `items[]` entry already states its child's `ytype` and `size`, so the keyless walk reads
# them off the parent it had to read anyway — no child fetch, no key. `parent`/`is_folder` fall out of the
# path set itself. Nothing that would require opening a LEAF belongs here (caption, licence, member,
# posted_at): leaves are sealed per book and this walk must stay keyless.
ENTRY_FIELDS = ("ytype", "size")

# ---- the ROW FACTS: levels, type ancestry, and the commits that created and last changed a row --
#
# A path row is a row of an archive ("an on-chain archive of rows"), and the timeline is a query over
# rows: newest-changed first, under a prefix, optionally within a
# type or any ANCESTOR type. Three kinds of fact make that one query, and each comes from something the
# keyless projection already holds:
#
# * `level1`..`level3` — the first three path segments ("" when absent), derived from the path like
#   `parent`. A prefix filter is an equality on them, which Datastore can serve with a composite index
#   where a string-prefix range could not also order by time.
# * `ytypes` — the row's ytype and every ancestor (IX1a's folder-entry `ytypes`). An entry without the
#   field (written before IX1a, or a media/raw leaf) projects `[ytype]`: an exact-type query still finds
#   it, an ancestor-type query does not until an IX1a writer re-files it. That fallback is NOT flagged in
#   the row — the index cannot learn the missing ancestry (the record is sealed), so a flag would name a
#   gap nothing here can close; a reader that needs to tell compares `ytypes == [ytype]`.
# * `created_*` / `changed_*` — the landed COMMIT (its kuri and `committed_at`) that first added the path
#   and the one that last moved its kuri. NOT a wall-clock `updated_at` (which the schema comment below
#   forbids for good reason): these are facts of the chain, identical on every rebuild from it.
#
# `ytypes` and the stamps are facts of (path, kuri) rather than of one write, so they are PRESERVED on a
# row whose kuri did not change when the writer does not state them: same kuri → same record → same
# ancestry, and a path that did not change keeps the commits that made it. A kuri change with no commit
# given leaves `changed_*` UNKNOWN (absent) rather than stale — an absent `changed_at` drops the row out of
# a time-ordered query, which is the honest answer, and the backfill (`index.backfill.backfill_row_facts`,
# `ops/backfill-index-facts.py`) restores it from the chain.
LEVEL_FIELDS = ("level1", "level2", "level3")
STAMP_FIELDS = ("created_commit", "created_at", "changed_commit", "changed_at")
ROW_FACT_FIELDS = LEVEL_FIELDS + ("ytypes",) + STAMP_FIELDS


def path_levels(path: str) -> dict:
    """`{level1, level2, level3}` — the first three non-empty segments of `path`, "" where absent."""
    segs = [s for s in normalize_path(path).split("/") if s][:3]
    segs += [""] * (3 - len(segs))
    return dict(zip(LEVEL_FIELDS, segs))


#: A stamp field longer than this is refused (read as unknown). The writers validate `committed_at` as
#: ISO-8601 (`content.index_refresh.valid_committed_at`); this is the repository's own last line — a
#: writer-controlled string must never reach an indexed Datastore property (1500-byte cap) or a bind that
#: fails, because the same write would then fail on every retry of the same step.
MAX_STAMP_BYTES = 128


def _bounded(v) -> Optional[str]:
    return v if isinstance(v, str) and v and len(v.encode("utf-8")) <= MAX_STAMP_BYTES else None


def _stamp_of(commit: Optional[Mapping]) -> tuple:
    """`(commit_kuri, committed_at)` of a commit stamp `{kuri, committed_at}`, `(None, None)` when None; a
    value that is not a short string reads as unknown."""
    if not commit or not isinstance(commit, Mapping):
        return None, None
    return _bounded(commit.get("kuri")), _bounded(commit.get("committed_at"))


def row_facts(path: str, kuri: str, *, ytype: Optional[str], ancestry: Optional[Iterable[str]],
              prev: Optional[Mapping], commit: Optional[Mapping], fill_absent: bool = False,
              added: bool = False) -> dict:
    """The ROW FACTS for one path being written — THE one rule every backend applies, so a delta and a
    wholesale write give the same row (the parity the tests pin).

    `prev` is the row's current state (`{kuri, ytypes, created_*, changed_*}`) or None when the path is
    not projected. `commit` is the landed commit this write projects (`{kuri, committed_at}`), or None when
    the writer does not know it. (The backfill states rows outright instead — `put_row_facts`.)

    Stamps: an UNCHANGED path (same kuri) keeps both; a RE-FILED path (kuri moved) keeps `created_*` and
    takes `changed_*` from `commit`; a NEW path takes both from `commit`. Ancestry: the stated one, else a
    same-kuri row's own (unchanged record → unchanged ancestry), else `[ytype]`, else `[]`.

    `fill_absent` (a DELTA write — `refresh_paths` — where every upsert is by construction a path this
    commit changed): a same-kuri row whose `changed_*` is UNKNOWN takes the commit's. That is how a row
    written first by a writer that did not know the commit (a pre-anchor write-through) still gets its
    stamp. `created_*` is filled too ONLY when `added` — this commit's delta ADDED the path (it was absent
    from the base tree): a MODIFIED path whose creation is unknown (a pre-IX1b row re-filed) keeps
    `created_*` unknown for the backfill, because the re-filing commit is not when it was created. It FILLS,
    never overwrites: a present stamp is kept. Never on a wholesale write, whose upserts are the whole
    book — filling there would stamp every old, never-stamped row with today's commit."""
    same = prev is not None and prev.get("kuri") == kuri
    if ancestry is not None:
        chain = [str(t) for t in ancestry if t]
    elif same and prev.get("ytypes") and (ytype is None or prev["ytypes"][0] == ytype):
        chain = list(prev["ytypes"])
    else:
        chain = [ytype] if ytype else []
    ck, cat = _stamp_of(commit)
    if same:
        stamps = {f: prev.get(f) for f in STAMP_FIELDS}
        if fill_absent and ck is not None:
            if stamps["changed_commit"] is None:
                stamps["changed_commit"], stamps["changed_at"] = ck, cat
            if added and stamps["created_commit"] is None:
                stamps["created_commit"], stamps["created_at"] = ck, cat
    elif prev is not None:
        stamps = {"created_commit": prev.get("created_commit"), "created_at": prev.get("created_at"),
                  "changed_commit": ck, "changed_at": cat}
    else:
        stamps = {"created_commit": ck, "created_at": cat, "changed_commit": ck, "changed_at": cat}
    return {**path_levels(path), "ytypes": chain, **stamps}


def _norm_map(m: Optional[Mapping]) -> dict:
    return {normalize_path(p): v for p, v in (m or {}).items()}


def stated_facts(path: str, row: Mapping) -> dict:
    """The facts `put_row_facts` writes for one row: levels from the path, `ytypes` and the four stamps as
    stated (absent → empty / None)."""
    return {**path_levels(path), "ytypes": [str(t) for t in (row.get("ytypes") or ()) if t],
            **{f: row.get(f) or None for f in STAMP_FIELDS}}


def filled_facts(path: str, current: Mapping, commit: Mapping, *, added: bool) -> dict:
    """The facts `stamp_rows` writes for one row — `row_facts`' FILL-IF-ABSENT branch and nothing else: the
    row's own levels and ancestry, an unknown `changed_*` taken from `commit`, and an unknown `created_*`
    too when `added`. `current` is the row as stored (`{kuri, ytypes, created_*, changed_*}`); passing it as
    `row_facts`' `prev` at its own kuri makes every present fact carry over and only the absent stamps
    fill. ONE rule: a stamp written here is the stamp a delta carrying the same commit would have written."""
    return row_facts(path, current["kuri"], ytype=None, ancestry=None, prev=current, commit=commit,
                     fill_absent=True, added=added)


def _facts_row(path: str, kuri: str, facts: Mapping) -> dict:
    """The `path_facts` shape, from any backend's stored row: absent facts → None, `ytypes` → a list, and a
    level the path does not have → None whether a backend stored it as "" (sqlite, memory) or omitted it
    (Datastore, where an empty value would be an index entry for nothing)."""
    out = {"path": path, "kuri": kuri, "ytype": facts.get("ytype")}
    for f in ROW_FACT_FIELDS:
        v = facts.get(f)
        out[f] = (list(v) if v else []) if f == "ytypes" else (v or None)
    return out


# ---- IX2: the RECENT query — a book's leaves, newest CHANGED first -----------------------------------
#
# `GET /books/{b}/recent`: the timeline is one index query
# for the newest-changed LEAF rows under a prefix, optionally of a type or any descendant of it. Every
# backend answers the same page from the same rule:
#
# * ORDER `(changed_at DESC, path ASC)`. `changed_at` is canonical at SECONDS precision
#   (`content.index_refresh.valid_committed_at`), so every row one commit stamps — and rows of two commits
#   in the same second — TIE on it. The path breaks the tie, and it is part of the order, not a detail: a
#   keyset on `changed_at` alone would skip or repeat rows at a page boundary inside one second.
# * CURSOR: BACKEND-OWNED and OPAQUE. The keyset backends (memory, sqlite) resume from the last
#   row's `(changed_at, path)` — the next page is `changed_at < c OR (changed_at = c AND path > p)`,
#   the tie-break kept because `changed_at` alone would skip or repeat inside one second — and mint that
#   as their tagged opaque token (`encode_recent_cursor`). The Datastore backend resumes from its NATIVE
#   `next_page_token` instead (no keyset OR at all). The route never opens the token: each backend TAGS
#   its own, so one fed to another is a clean 400 (`decode_recent_cursor` / `_decode_ds_cursor`).
# * `before` keeps rows with `changed_at <= before`. On the keyset backends a cursor and the bound cannot
#   both bind (`recent_window` drops one — the same rows, one fewer predicate); on Datastore `before` is a
#   single-property range that binds on EVERY page beside the native cursor. Either way ONE query per page.
# * PREFIX one to three leading segments, as equalities on `level1..3` (`prefix_levels`). Required: the
#   feed lives under `/archive/<type>/<actant>/`, so All is `/archive/`.
# * `ytype` matches a row whose `ytypes` CONTAINS it — the row's type or any ancestor (list-property
#   equality on Datastore, the `path_ytypes` side table on sqlite).
# * LEAVES ONLY (`is_folder` false): a folder's kuri moves with every change beneath it, so folders would
#   crowd every page. A row with no `changed_at` never appears (IX1b leaves it unknown until the backfill).
DEFAULT_RECENT_LIMIT = 50
MAX_RECENT_LIMIT = 500
#: The most leading segments a prefix may name — the levels the projection carries (`LEVEL_FIELDS`).
MAX_PREFIX_LEVELS = len(LEVEL_FIELDS)
#: A recent row, as every backend returns it and the route serves it.
RECENT_FIELDS = ("path", "kuri", "ytype", "ytypes", "size") + LEVEL_FIELDS + STAMP_FIELDS


class BadRecentQuery(ValueError):
    """A `/recent` parameter this index cannot answer (a four-segment prefix, an unreadable cursor)."""


def prefix_levels(prefix: Optional[str]) -> dict:
    """`{level1: …[, level2: …[, level3: …]]}` for a prefix of ONE to three segments. A leading/trailing
    slash is optional. A prefix is REQUIRED: the feed lives under one parent (`/archive/<type>/<actant>/`),
    so "All" is `/archive/` — `level1 == "archive"` — and the book root holds what is not the
    feed (actants, events, `/.ytypes/`, the manifest). The composite indexes are sized to those shapes,
    so a whole-book page has no index and is refused here rather than 400ing at Datastore. More than three
    segments is refused too: the projection carries three levels, and a deeper prefix would be a scan."""
    segs = [s for s in str(prefix or "").split("/") if s]
    if not segs:
        raise BadRecentQuery("a prefix of one to three segments is required (All is /archive/)")
    if len(segs) > MAX_PREFIX_LEVELS:
        raise BadRecentQuery(f"prefix has {len(segs)} segments; at most {MAX_PREFIX_LEVELS} are indexed")
    return dict(zip(LEVEL_FIELDS, segs))


# IX2b: THE CURSOR IS BACKEND-OWNED AND OPAQUE. Each backend MINTS the token it hands back and CONSUMES
# the one it is given; the route never decodes it. The keyset backends (memory, sqlite) encode their
# `(changed_at, path)` position here; the Datastore backend encodes its NATIVE `next_page_token` (see
# `datastore_repository._encode_ds_cursor`). Every token is stamped with the MINTING backend's `tag`, so a
# cursor fed to a different backend is a clean `BadRecentQuery` (→ 400) rather than a silent wrong answer —
# a stale IX2 app-minted cursor, or a sqlite cursor reaching a Datastore deployment, can only be refused.
MEMORY_CURSOR_TAG = "mem"
SQLITE_CURSOR_TAG = "sql"


def _cursor_b64(raw: bytes) -> str:
    """base64url, unpadded — the url-safe opaque wire form."""
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _cursor_unb64(token: str) -> bytes:
    """The bytes of a `_cursor_b64` token; `BadRecentQuery` for anything not base64url."""
    import base64
    import binascii
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError, binascii.Error):
        raise BadRecentQuery("unreadable cursor") from None


def encode_recent_cursor(after: Optional[tuple], *, tag: str) -> Optional[str]:
    """The opaque wire form of a `(changed_at, path)` keyset position, stamped with the MINTING backend's
    `tag`: base64url of `tag\\0` + the JSON pair, unpadded. None passes through (exhaustion)."""
    if after is None:
        return None
    import json as _json
    body = tag.encode("ascii") + b"\x00" + _json.dumps(
        [after[0], after[1]], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _cursor_b64(body)


def decode_recent_cursor(token: Optional[str], *, tag: str) -> Optional[tuple]:
    """`(changed_at, path)` from a `tag`-minted `encode_recent_cursor` token; None for no token;
    `BadRecentQuery` for a token another backend minted (wrong `tag`) or one this index did not write."""
    if not token:
        return None
    import json as _json
    body = _cursor_unb64(token)
    prefix = tag.encode("ascii") + b"\x00"
    if not body.startswith(prefix):
        raise BadRecentQuery("cursor was minted by another index backend")
    try:
        at, path = _json.loads(body[len(prefix):].decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        raise BadRecentQuery("unreadable cursor") from None
    if not (isinstance(at, str) and at and isinstance(path, str) and path):
        raise BadRecentQuery("unreadable cursor")
    return at, path


def canonical_instant(value: Optional[str]) -> Optional[str]:
    """`value` when it is EXACTLY a stamp's spelling — UTC, seconds, `YYYY-MM-DDTHH:MM:SSZ`, a real
    instant — else None. `/recent`'s `before` is compared as a string against `changed_at`, which
    `valid_committed_at` writes in this one form; an offset, a fraction, a date alone or a space would
    compare as text, not as time, so they are refused rather than converted."""
    import re
    from datetime import datetime
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        return None
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None                                     # 2026-02-30T…, 25:00:00 — not an instant
    return value


def recent_window(before: Optional[str], after: Optional[tuple]) -> tuple:
    """`(before, after)` with the one that cannot bind dropped — the SAME rows, one fewer predicate.
    A cursor at `c <= before` already excludes everything past `before`; a cursor past `before` excludes
    nothing `before` keeps. So a page carries the keyset predicate OR the bound, never both."""
    if before and after:
        return (None, after) if after[0] <= before else (before, None)
    return before or None, after


def after_recent(changed_at: str, path: str, after: tuple) -> bool:
    """Whether a row comes strictly after the cursor in `(changed_at DESC, path ASC)`."""
    return changed_at < after[0] or (changed_at == after[0] and path > after[1])


def recent_row(path: str, kuri: str, facts: Mapping, size: Optional[int]) -> dict:
    """One `/recent` row from any backend's stored facts (the `path_facts` shape plus the size)."""
    row = _facts_row(path, kuri, facts)
    row["size"] = size
    return {f: row.get(f) for f in RECENT_FIELDS}

# `/public/feed` pagination bounds — same discipline as `/list`: a bounded page + a keyset cursor, never
# an O(all-public-posts) scan, on an index that shares a short request timeout with every other read.
DEFAULT_FEED_LIMIT = 100
MAX_FEED_LIMIT = 500

# The public-feed row fields returned to a reader (`cursor` is appended by the impls).
FEED_FIELDS = ("book_uuid", "path", "kuri", "posted_at")

# The one visibility a LISTING serves. `unlisted` is byte-public but explicitly not listed, so the feed is
# narrower than the public-mirror's byte gate. Written by `put_public_post`, never by a caller.
PUBLIC_VISIBILITY = "public"

# The per-path feed facts, stamped onto a path row the anchored bytes proved is a public post.
FEED_FACTS = ("visibility", "posted_at", "feed_cursor")

# Datastore refuses an INDEXED property value over 1500 bytes, and `feed_cursor` is indexed. The refusal
# lands at write time, on the one backend a fake cannot model, and — because the stamp happens after the
# root advanced — it is not retryable: it takes the book's whole projection down. So the cursor is bounded
# where it is built, and a row that cannot fit simply is not listed.
MAX_FEED_CURSOR_BYTES = 1500

# The sort key's component separator. It is a plain printable character because the key doubles as the
# client-visible cursor and travels back as a query parameter; `feed_cursor` enforces the one rule that
# makes that safe (it may not appear in the two leading components).
FEED_SEPARATOR = "|"


def feed_cursor(posted_at: str, book_uuid: str, path: str) -> Optional[str]:
    """The public feed's single sort/keyset key: `posted_at` first, then the row's identity as a tiebreak.
    ONE indexed string instead of a three-property sort — Datastore charges per indexed property, and a
    multi-property ORDER would need its own composite for every prefix.

    Its leading component is `posted_at`, so descending order on this key IS descending `posted_at`; the
    tail only decides between rows asserting the SAME instant, where some total order is required for a
    keyset cursor not to drop or repeat a row at a page boundary. It doubles as the client-visible cursor,
    so the separator is a plain printable character rather than a control byte: this value travels back as
    a query parameter.

    IT IS UNIQUE PER ROW, and this function is what makes it so. Uniqueness needs the first two
    separators to be unambiguous, which needs `posted_at` and `book_uuid` to contain no `|` — so both are
    CHECKED HERE and a violation returns None. The path may then contain anything at all, being the
    remainder.

    That check is not paranoia about an upstream that already validates. An earlier version of this
    docstring claimed uniqueness was BORROWED from `content.public_feed.valid_posted_at` on the grounds
    that an ISO-8601 timestamp cannot contain `|` — and that is false: `datetime.fromisoformat` accepts
    ANY character as the date/time separator, so `"2026-01-01|00:00:00"` validates (CPython 3.13). A
    borrowed invariant is only worth what the lender actually guarantees, and this one was never checked
    against the lender. The rule lives with the separator now, where it can be verified in one place.

    RETURNS None when the components would not produce a usable key — a `|` where uniqueness needs none,
    or a result over `MAX_FEED_CURSOR_BYTES` and so too large for a Datastore indexed property. That is a real ceiling and this string sits under it: `posted_at` is bounded by
    validation and a book uuid by its shape, but a PATH is neither, and a path long enough to be a legal
    entity key name can still push this over. A caller that gets None must not stamp the row — the post
    stays fully readable through `/list`, it just cannot be ordered into a feed. Silence beats a write
    that fails at the backend AFTER the root advanced (which is not retryable and takes the whole book's
    projection down with it)."""
    if FEED_SEPARATOR in posted_at or FEED_SEPARATOR in book_uuid:
        return None                    # the two components uniqueness needs to be unambiguous
    cursor = f"{posted_at}{FEED_SEPARATOR}{book_uuid}{FEED_SEPARATOR}{path}"
    return cursor if len(cursor.encode("utf-8")) <= MAX_FEED_CURSOR_BYTES else None


def page_children(items: Mapping[str, str], folder: str, *, limit: int, after: Optional[str],
                  meta: Optional[Mapping[str, Mapping]] = None):
    """Direct children of `folder` from a `{path: kuri}` map, PATH-KEYSET paginated (portable across the
    in-memory/sqlite backends; Datastore does the same server-side). Returns `(entries, next_after)`:
    `entries = [{path, kuri, is_folder, ytype, size}]` sorted by path, at most `limit`; `next_after` is
    the last path when more remain, else None. `is_folder(p)` = `p` is `parent_of` some stored path.

    `meta` is the optional `{path: {ytype, size}}` side map; a path missing from it yields None for both
    — a row projected by a caller that had neither, or one predating the columns. An absent label is a
    missing label, never a reason to fail a listing."""
    folder = normalize_path(folder)
    folders = {parent_of(p) for p in items}
    meta = meta or {}
    kids = sorted(p for p in items
                  if p != "/" and parent_of(p) == folder and (after is None or p > after))
    page = kids[:limit]
    entries = [{"path": p, "kuri": items[p], "is_folder": p in folders,
                **{f: (meta.get(p) or {}).get(f) for f in ENTRY_FIELDS}}
               for p in page]
    return entries, (page[-1] if len(kids) > limit else None)


@runtime_checkable
class Repository(Protocol):
    """Per-book lookup-path store: the book's `root_kuri` + every logical path → its kuri.

    `@runtime_checkable` makes `isinstance` a structural smoke check (method *presence* only, not
    signatures) — use a static checker for real conformance; the impls below are the source of truth."""

    def put_book(self, book_uuid: str, *, root_kuri: str, paths: Mapping[str, str],
                 ytypes: Optional[Mapping[str, str]] = None,
                 sizes: Optional[Mapping[str, int]] = None,
                 ancestry: Optional[Mapping[str, Iterable[str]]] = None,
                 commit: Optional[Mapping[str, str]] = None) -> None:
        """Replace a book's projection wholesale (idempotent — re-filing overwrites).

        `ytypes` ({path: ytype}) and `sizes` ({path: bytes}) are OPTIONAL because most callers have
        neither to give — `paths` keeps its shape and every existing call site keeps working. A caller
        that walked the tree (TreeBook's write-through, `content.index_refresh`) passes both, and only
        then can `entries_by_ytype` answer for that book. A path present in `paths` but absent from them
        projects NULLs. `parent` and `is_folder` are derived from `paths` itself — no caller supplies
        them.

        THE ROW FACTS (IX1b, `row_facts`): `ancestry` ({path: [ytype, ancestor, …]}, the folder entries'
        `ytypes`) and `commit` (the landed commit this projects, `{kuri, committed_at}`) are optional like
        the others. A wholesale
        write is NOT a restamp: a path already projected at the same kuri keeps its commits, so a
        wholesale rebuild and a delta to the same end state give the same rows. A repository that takes
        these declares `projects_row_facts = True` (`content.index_refresh` passes them only then).

        `root_kuri=None` (a repository declaring `projects_row_facts`) writes the rows and leaves the book's
        root where it is — the ROOT-LAST form: a caller writing several steps advances the root once, with
        `set_root`, after its last write, so a failure part-way leaves the root at the base."""
        ...

    def refresh_paths(self, book_uuid: str, *, root_kuri: str, upserts: Mapping[str, str],
                      removals: Iterable[str],
                      ytypes: Optional[Mapping[str, str]] = None,
                      sizes: Optional[Mapping[str, int]] = None,
                      ancestry: Optional[Mapping[str, Iterable[str]]] = None,
                      commit: Optional[Mapping[str, str]] = None,
                      fill_absent: bool = True,
                      added: Optional[Iterable[str]] = None) -> None:
        """Apply an INCREMENTAL projection delta (`content.index_refresh.project_delta`): set the book's
        `root_kuri`, delete `removals`, then upsert `upserts` (path→kuri). Removals are applied BEFORE
        upserts so a path that flipped folder↔leaf ends on its new kuri. Idempotent — re-applying the same
        delta yields the same state. O(delta), the incremental twin of the wholesale `put_book`.
        `ytypes`/`sizes` carry the upserted paths' facts when the caller knows them (same optionality as
        `put_book`), and `ancestry`/`commit` the row facts, by the same `row_facts` rule — with `fill_absent`
        (and `added`: the upserted paths this delta ADDED, the only ones whose unknown `created_*` it fills)
        (default True: a delta's upserts are paths this commit changed) filling an unknown stamp on a
        same-kuri row. A caller upserting a FULL set through here (a rebuild) passes False."""
        ...

    def put_row_facts(self, book_uuid: str, rows: Mapping[str, Mapping]) -> int:
        """State rows' IX1b facts OUTRIGHT — the backfill's write. `rows` is `{path: {kuri, ytypes,
        created_*, changed_*}}`; a row is updated only while it is still projected AT THAT KURI (a refresh
        that moved it since the backfill read the chain owns it now), and only when a fact differs, so a
        re-run writes nothing. Levels are re-derived from the path. Touches nothing else on the row — kuri,
        ytype, size, the feed facts and the book root stay as they are. Returns the rows written."""
        ...

    def stamp_rows(self, book_uuid: str, rows: Mapping[str, str], *, commit: Mapping[str, Any],
                   added: Iterable[str]) -> int:
        """STAMP rows with the commit that landed them, FILL-IF-ABSENT — the write `TreeBook.record_commit`
        makes for the rows its pre-anchor write-through projected without a commit (IX1b gate round 3).
        `rows` is `{path: kuri}`; for each, only while the row is still projected AT THAT KURI, an unknown
        `changed_*` takes `commit` (`{kuri, committed_at}`), and an unknown `created_*` takes it too when
        the path is in `added` (this commit added it). A present stamp is NEVER overwritten; the kuri,
        ytype, size, ancestry, the feed facts, the book root and rows not named are untouched. The same
        conditional write as `put_row_facts` (`filled_facts` in place of `stated_facts`), so a repository
        has ONE way to touch a row's facts in place. Declared by `stamps_rows = True`
        (`content.index_refresh.supports_stamp`). Returns the rows written."""
        ...

    def path_facts(self, book_uuid: str, path: str) -> Optional[dict]:
        """One projected row's ROW FACTS — `{path, kuri, ytype, level1..3, ytypes, created_*, changed_*}`
        (absent facts as None) — or None when the path is not projected. The read the backfill's dry run
        and the parity tests compare; IX2's query is the O(page) read over the same columns."""
        ...

    def book_facts(self, book_uuid: str) -> dict:
        """`{path: path_facts(...)}` for every row of the book — O(book); the backfill's before/after."""
        ...

    def root_kuri(self, book_uuid: str) -> Optional[str]: ...
    def root_kuris(self, book_uuids: Iterable[str]) -> dict[str, str]:
        """`root_kuri` for MANY books in one read: `{book_uuid: root_kuri}`, a book with none left out."""
        ...
    def kuri_for(self, book_uuid: str, path: str) -> Optional[str]: ...
    def paths(self, book_uuid: str) -> list[str]: ...

    def children(self, book_uuid: str, folder: str, *, limit: int = DEFAULT_CHILDREN_LIMIT,
                 after: Optional[str] = None) -> tuple[list[dict], Optional[str]]:
        """A BOUNDED page of `folder`'s direct children (path-keyset paginated): `(entries, next_after)`,
        `entries = [{path, kuri, is_folder, ytype, size}]` sorted by path, at most `limit`; `next_after`
        is the keyset cursor for the next page or None when exhausted. The `/list` read surface —
        O(page), never O(book), so it is safe on a shared, short-timeout (App Engine) index."""
        ...

    def entries_by_ytype(self, book_uuid: str, ytype: str, *, limit: int = DEFAULT_CHILDREN_LIMIT,
                         after: Optional[str] = None,
                         descending: bool = True) -> tuple[list[dict], Optional[str]]:
        """ONE BOOK's entries of a given `ytype`, path-keyset paginated: `(entries, next_after)`,
        `entries = [{path, kuri, is_folder, ytype, size}]`, at most `limit`. Folder-independent — spans the
        whole book, which is the point: a timeline's posts are sharded across
        `/<YYYY>/W<week>/<day>/<minute>/` folders, so "this book's posts, newest first" is not a folder
        listing.

        BOOK-SCOPED BY CONSTRUCTION. There is deliberately no cross-book variant: the projection holds
        private books beside public ones and the read gate is per-book, so a query spanning books would
        hand back rows nobody proved a right to. That needs an ACL join designed first.

        Ordering is the PATH and nothing else. `descending=True` (the default) is "newest first" because
        those shard folders sort in time order, and `after` is then the keyset cursor to page BACKWARD
        from (`path < after`). (A time-ordered read is IX2's, over the COMMIT stamps `row_facts` keeps —
        chain facts, not write times.) Do NOT add an `updated_at` column to make this a wall-clock sort: the
        projection is a pure function of the tree (hence `TreeBook._write_through`'s unchanged-root skip
        and `put_book`'s whole-book DELETE+re-INSERT), and since `put_book` rewrites every row of a book,
        a write-time timestamp would restamp a member's entire back catalogue with `now` on any re-file —
        destroying the very ordering it was added to provide."""
        ...

    def recent(self, book_uuid: str, *, levels: Mapping[str, str], ytype: Optional[str] = None,
               before: Optional[str] = None, since: Optional[str] = None, cursor: Optional[str] = None,
               limit: int = DEFAULT_RECENT_LIMIT) -> tuple[list[dict], Optional[str]]:
        """IX2: ONE page of the book's LEAF rows under `levels` (`prefix_levels`), newest `changed_at`
        first, `path` ascending within a second — `(rows, next_cursor)`, `rows = [RECENT_FIELDS…]`, at most
        `limit` (capped at `MAX_RECENT_LIMIT`). `ytype` keeps rows whose `ytypes` contains it; `before`
        keeps `changed_at <= before` and `since` keeps `changed_at >= since` (both canonical
        `YYYY-MM-DDTHH:MM:SSZ`) — a SINGLE-PROPERTY range `since <= changed_at <= before` that binds on
        every page, with no OR and no multi-property inequality. `since` empty/None = no lower bound.

        IX2b: the CURSOR is BACKEND-OWNED and OPAQUE — `cursor` is the previous page's `next_cursor`, a
        token THIS backend minted (the keyset backends encode `(changed_at, path)`; Datastore encodes its
        native `next_page_token`). A token another backend minted is a `BadRecentQuery`. `next_cursor` is
        None at exhaustion. ONE query per page on every backend; a prefix or type the book lacks is an
        empty page. See the IX2 block above `DEFAULT_RECENT_LIMIT` for the whole rule."""
        ...

    def leaf_row(self, book_uuid: str, path: str) -> Optional[dict]:
        """The `recent` row (`RECENT_FIELDS`) of the LEAF at `path`, or None when the book holds no leaf
        there (absent, or a folder). One keyed read; unknown stamps are None."""
        ...

    def remove_book(self, book_uuid: str) -> None: ...

    def set_root(self, book_uuid: str, root_kuri: str) -> None: ...

    # ---- the PUBLIC FEED: a FACET of the path row, not a projection of its own --------------------
    #
    # The public timeline is a CROSS-BOOK query, which is the one thing every other read here refuses to
    # be — `entries_by_ytype` says so out loud, and explains what a general cross-book read would owe
    # ("rows nobody proved a right to"). The feed owes none of it: a row is listed only because the
    # ANCHORED record published it in the clear.
    #
    # It adds NO second projection. A public post's feed facts (`visibility`, the record's `posted_at`,
    # and a derived sort key) hang off THE PATH ROW THAT ALREADY EXISTS for it, and the feed is a plain
    # query over the same store — no extra row, no extra key, and nothing that can drift out of step with
    # the paths it lists, because it IS those rows. On Datastore that query simply omits the ancestor (a
    # key prefix left unspecified matches every prefix); sqlite and the in-memory store have no ancestors
    # at all, so all three are the same query with the same answer.
    #
    # The facts are stamped by `put_public_post` AFTER the path write rather than carried through
    # `put_book`/`refresh_paths`, because a path write REPLACES a row wholesale: the stamp is what says
    # "this projected path is, right now, a public post", and a path write clearing it is the correct
    # default — re-filed bytes are not public until they are read again and prove it.

    def put_public_post(self, *, book_uuid: str, path: str, kuri: str, posted_at: str) -> None:
        """Stamp an ALREADY-PROJECTED path as a public post: mark it public, record the record's own
        `posted_at`, and derive its feed sort key. A NO-OP when the path is not in the book's projection —
        the feed is a facet of the path projection, so there is no listing without the row it lists.

        Visibility is NOT a parameter on purpose: the caller (`content.public_feed.apply_public_posts`)
        may only reach this having PROVED the post public from the ANCHORED bytes, the same authority the
        public-mirror gate uses. Calling this method IS that claim, so there is nothing left for a request
        field to assert — and no argument a caller could pass to assert it.

        `posted_at` is the RECORD's own asserted time — never the projection's, never the anchor's. Anchor
        order is an artifact of which book's watcher got there first; the reader asked for a timeline."""
        ...

    def remove_public_post(self, book_uuid: str, path: str) -> None:
        """Clear the feed stamp on a path, leaving the path row itself alone; a no-op when there is none.
        Called for EVERY upserted path the derivation did not prove public, so a post that narrows its
        visibility, or a path that stops being a record, loses its listing on the same delta that changed
        it."""
        ...

    def public_feed(self, *, limit: int = DEFAULT_FEED_LIMIT, after: Optional[str] = None,
                    book_uuid: Optional[str] = None) -> tuple[list[dict], Optional[str]]:
        """A BOUNDED page of public posts, NEWEST FIRST by the records' own `posted_at` —
        `(rows, next_cursor)`, `rows = [{book_uuid, path, kuri, posted_at, cursor}]`, at most `limit`
        (capped at `MAX_FEED_LIMIT`); `next_cursor` is the keyset token for the next page, None at
        exhaustion. `book_uuid` scopes the same page to one book (that member's public posts); OMITTING it
        is the cross-book feed.

        THE KEYSET IS `feed_cursor(posted_at, book_uuid, path)`, not `posted_at` alone, and that is a
        correctness point rather than a detail: two members posting in the same second would share a
        `posted_at`, and a keyset on a non-unique key either drops or repeats rows at the page boundary.
        The composite string's leading component IS `posted_at`, so ordering by it is ordering by
        `posted_at` with a deterministic tiebreak, never a different order.

        This is NOT the personalized/follow feed. That one reuses these rows with a membership filter and
        is deliberately absent: no fan-out, no follower table, no per-user timeline lives here.

        ⚠️ THERE IS NO TENANT SCOPE, AND THAT IS AN OPERATIONAL PRECONDITION, NOT FUTURE WORK. The query
        spans every book this index holds, which is correct while an index holds one tenant's books and
        wrong the moment it holds two: the second tenant's public posts would appear in the first
        tenant's timeline, silently, with no error anywhere. The trigger is not a date — it is the event
        of a SECOND TENANT'S BOOK LANDING ON A SHARED INDEX. Settle the scope before that happens. The
        fix stays additive (a tenant column beside `book_uuid` and a third composite), so nothing here
        forecloses it; what it does not do is announce itself."""
        ...

    # API-participant projection (book-level deposit keys): the keyless index edge
    # can't unseal a book's `/participants/` leaf, so the operator (who holds the content key) projects
    # each participant's NON-SECRET verification row here at mint time — like path→kuri, a rebuildable
    # cache whose source of truth is the sealed book leaf. `record` is the api_participant yObj (or the
    # subset {key_hash, participant_id, status, scopes}). NEVER the secret.
    def put_api_participant(self, book_uuid: str, key_id: str, record: Mapping[str, object]) -> None: ...
    def get_api_participant(self, book_uuid: str, key_id: str) -> Optional[dict]: ...

    # The channel-ACL projection: `channel_id → {actants, listeners}`
    # (+ the book→channel bindings), maintained by the chain watcher from FINALIZED state so `authorize`
    # touches only local state — the per-request chain query was the measured bottleneck. Like path→kuri
    # it is a rebuildable cache (truth is chain state; `force_resync` re-derives it), but with a stricter
    # write discipline: a snapshot + its cursor land in ONE transaction, and the cursor row's observed
    # heads/heartbeat are what let `authorize` FAIL CLOSED when the projection is behind, stalled, or
    # abandoned (an absent/stale cursor is a denial, never a fallback chain read).
    def apply_acl_snapshot(self, *, channels: Mapping[int, Mapping[str, object]],
                           books: Mapping[str, int], cursor: Mapping[str, object]) -> None:
        """Replace the ACL projection wholesale — channels (`{cid: {actants, listeners}}`), the
        book→channel map, and the cursor (`{block_number, block_hash, finalized_head, chain_head,
        updated_at}`) — atomically, in one transaction. Set-idempotent: re-applying the same snapshot
        yields the same state (crash replay is safe)."""
        ...

    def record_acl_heads(self, *, finalized_head: int, chain_head: int, updated_at: float) -> None:
        """Update ONLY the cursor row's observed heads + heartbeat — the fail-stop path: a projector that
        HALTED on an undecodable block keeps the lag gauges honest (finalized_head keeps advancing while
        block_number freezes, so `finalized_head − cursor` grows and authorize fails closed) without ever
        advancing the cursor past a block it did not fully apply. On a fresh/cleared table this creates
        the row with `block_number = -1` (no applied snapshot — deny)."""
        ...

    def set_acl_paused(self, paused: bool = True) -> None:
        """Mark the chain PAUSED (dynamic-chain idle) so the fail-closed gate serves the last-good ACL
        despite a stale heartbeat (a frozen chain's ACL is valid). Cleared by the next heartbeat/apply."""
        ...

    def advance_acl_cursor(self, *, cursor: Mapping[str, object]) -> None:
        """Advance the WHOLE cursor row (block + heads + heartbeat) WITHOUT rewriting the tables — the
        unchanged-snapshot fast path: the projector verified the fetched membership equals what is
        already applied, so only the cursor moves (else `finalized_head − cursor` would false-trip)."""
        ...

    def acl_channel_count(self) -> int:
        """How many channels the applied projection holds — the projector's implausibly-empty guard
        (a fetched snapshot of ZERO channels over a previously-populated table halts, never applies)."""
        ...

    def channel_acl(self, channel_id: int) -> Optional[dict]:
        """`{"actants": [...], "listeners": [...]}` for the channel, or None if unprojected."""
        ...

    def acl_channel_for_book(self, book_uuid: str) -> Optional[int]: ...

    def acl_cursor(self) -> Optional[dict]:
        """The cursor row (`{block_number, block_hash, finalized_head, chain_head, updated_at}`), or
        None before the first projection — callers treat None and `block_number < 0` as fail-closed."""
        ...

    def clear_acl(self) -> None:
        """Drop the whole ACL projection + cursor — the start of `force_resync`: during re-derivation
        the table is authoritative-empty and authorize fails closed."""
        ...

    # Integrity alarms (the path→kuri refresh's data-loss surface): the chain watcher RAISES one when a
    # refresh fails DETERMINISTICALLY — an anchored tree referencing content absent from the store
    # (`content.index_refresh.RefreshIntegrityError`) — and CLEARS the book's alarms when a later refresh
    # of that book succeeds. Unlike the projections above this is not a rebuildable cache of anything:
    # it is the durable record that anchored content is UNSERVABLE, surfaced at `GET /integrity/status`
    # for the custodian's infra loop (transient refresh failures never land here — the sweep heals those).
    def raise_integrity_alarm(self, *, book_uuid: str, channel_id: int, root_kuri: str,
                              missing_kuri: str, kind: str, at: float) -> None:
        """Upsert one alarm, keyed (book_uuid, missing_kuri, kind): a NEW key records `first_seen=at`
        with `retries=0`; an existing one keeps `first_seen`, bumps `retries`, and moves
        `last_retry`/`root_kuri` to the newest failing attempt. `missing_kuri` is '' when the tree
        itself was unreadable (kind='unreadable_tree' — no kuri to name)."""
        ...

    def clear_integrity_alarms(self, book_uuid: str, kind: Optional[str] = None) -> int:
        """Drop a book's alarms — ALL of them (a refresh of that book succeeded — the bytes are back or
        a good root anchored), or only one `kind` (the checkpoint lane clears its own `anchor_lag` /
        `divergence` alarms without touching a still-true missing-leaf one). Returns how many were
        cleared (0 = nothing was alarmed; callers log only on >0)."""
        ...

    def integrity_alarms(self, book_uuid: Optional[str] = None) -> list[dict]:
        """The unresolved alarms (every book, or one) as dicts with the full row: book_uuid, channel_id,
        root_kuri, missing_kuri, kind, first_seen, last_retry, retries. Ordered oldest-first."""
        ...

    # The TWO-HEAD model: under checkpoint anchoring the projection
    # legitimately runs AHEAD of the chain, so the index tracks two heads per book —
    #   serving_head   — the latest book commit ingested (may be pending, i.e. unanchored)
    #   anchored_head  — the latest FINALIZED chain anchor
    # with the invariant that anchored_head is an ancestor of serving_head (else: divergence — the
    # committer exercised the revocable zone; the chain wins and the orphaned pending tail is
    # QUARANTINED below for audit). Both are commit kuris + the root they carry; like every other
    # projection this is a rebuildable cache (chain + pending-head record are the sources).

    def record_serving_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                            at: float) -> None:
        """Lane 1 (the write path): advance the serving head as a commit is ingested — never waits
        for an anchor. Leaves the anchored side untouched."""
        ...

    def record_anchored_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                             block_number: Optional[int] = None, at: float = 0.0) -> None:
        """Lane 2 (the watcher's reconcile): flip the finality markers when an anchor lands on the
        serving history. `block_number` (the anchor's finalized block) is what the anchor-lag alarm
        measures from. Leaves the serving side untouched."""
        ...

    def book_heads(self, book_uuid: str) -> Optional[dict]:
        """Both heads (`{serving_commit_kuri, serving_root_kuri, anchored_commit_kuri,
        anchored_root_kuri, anchored_block, updated_at}`), or None when the book predates the
        two-head model (a legacy writer — reconcile treats it as serving == anchored)."""
        ...

    def quarantine_pending_tail(self, book_uuid: str, rows: list, *, reason: str, at: float) -> int:
        """Divergence (chain-wins): file the orphaned pending commits for AUDIT — served-then-revoked
        reads may matter to someone. Each row: `{commit_kuri, root_kuri, seq}`.
        Idempotent per (book, commit_kuri). Returns how many rows were newly quarantined."""
        ...

    def quarantined_tail(self, book_uuid: str) -> list[dict]:
        """The book's quarantined commits (oldest-first): commit_kuri, root_kuri, seq, reason,
        quarantined_at."""
        ...

    # Request metrics: the DURABLE half of `metrics.MetricsRecorder`. The
    # in-process counters are since-start; a background flusher periodically DRAINS them and calls
    # `bump_request_metrics` so a restart doesn't zero the custodian's traffic history. Like every
    # projection here it is a cache of nothing durable-elsewhere — it IS the durable record, but a lossy
    # one by design (a crash between two flushes drops one interval's deltas; that is acceptable for a
    # load gauge, unlike the ACL/integrity tables which must be crash-exact).
    def bump_request_metrics(self, rows: list[dict], *, at: float) -> None:
        """Upsert-ACCUMULATE `count = count + row['count']` per (channel_id, book_uuid, endpoint_class,
        outcome), the WHOLE batch in one transaction (the flusher's single write). `channel_id` may be
        None (unresolved book→channel — the fail-closed window). A no-op on an empty batch."""
        ...

    def request_metrics(self) -> list[dict]:
        """Every persisted counter row: {channel_id, book_uuid, endpoint_class, outcome, count,
        updated_at}. The `/metrics` `persisted` section is rolled up from these."""
        ...

    # Watcher refresh stats (Stage 3 observability, written by ops/watch-channels.py, read by the
    # index's /metrics): per-channel refresh cost + last outcome, and the one sweep-pass row. A plain
    # gauge — the watcher records best-effort (an instrumentation failure never touches the refresh
    # discipline), the index reads it through the SAME repo it already holds (no new surface, no
    # /acl/status contract risk).
    def record_refresh_stat(self, channel_id: int, book_uuid: str, *, at: float, duration_s: float,
                            paths_changed: Optional[int], outcome: str) -> None:
        """Upsert one channel's refresh stat: set the `last_*` fields, `refresh_count += 1`,
        `total_duration_s += duration_s`. `outcome` ∈ ok | alarmed | transient | diverged."""
        ...

    def record_sweep_stat(self, *, at: float, duration_s: float, books_refreshed: int,
                          channels_scanned: int) -> None:
        """Replace the single sweep-pass row (the latest catch-up pass's wall-time + counts)."""
        ...

    def refresh_stats(self) -> list[dict]:
        """Every channel's refresh stat row (ordered by channel_id)."""
        ...

    def sweep_stat(self) -> Optional[dict]:
        """The last sweep-pass row, or None before the first sweep."""
        ...


#: a book change the watcher reported and the index has not filed yet: the kind of its row is this and the reported root, so
#: that one change is cleared without touching another. Kept with the alarms (`first_seen` = since when), but it is ordinary for a few seconds, so it is no alarm of `/integrity/status`: `projection_status` says it.
ADOPT_WAITING = "adopt_waiting "
ADOPT_LATE_SECONDS = 600


def projection_status(repo: "Repository", now: float) -> dict:
    """The `GET /projection/status` payload: does what the watcher reports reach the paths people look up? The reports answer
    200 as soon as they are queued, so a queue that leads nowhere looked well from every side (2026-12-28)."""
    rows = [r for r in repo.integrity_alarms() if r["kind"].startswith(ADOPT_WAITING)]
    oldest = int(max((now - r["first_seen"] for r in rows), default=0))
    ok = oldest <= ADOPT_LATE_SECONDS
    books = len({r["book_uuid"] for r in rows})
    return {"ok": ok, "waiting": books, "oldest_seconds": max(0, oldest),
            "reason": "ok" if ok else f"{books} book(s) changed and are not filed, the oldest for {oldest // 60} minutes"}


def integrity_status(repo: "Repository") -> dict:
    """The `GET /integrity/status` payload over a repository — the infra-loop probe beside `/acl/status`
    (same contract: always 200; `ok: false` IS the alert signal). `ok` is false while ANY unresolved
    alarm exists; each alarm names the book, channel, root, and missing kuri so the custodian can act
    (restore the bytes, or re-anchor a good root) without grepping the watcher's journal."""
    alarms = [r for r in repo.integrity_alarms() if not r["kind"].startswith(ADOPT_WAITING)]
    return {"ok": not alarms,
            "reason": "ok" if not alarms else
            f"{len(alarms)} unresolved integrity alarm(s): anchored content missing from the store "
            f"(data-loss risk — restore the bytes or anchor a good root; clears on the next healthy refresh)",
            "alarm_count": len(alarms),
            "alarms": alarms}


class InMemoryRepository:
    """Volatile projection — the simplest cache; rebuilt from `root_kuri` on process start."""

    def __init__(self) -> None:
        self._books: dict[str, dict] = {}
        self._participants: dict[tuple, dict] = {}
        self._acl_channels: dict[int, dict] = {}
        self._acl_books: dict[str, int] = {}
        self._acl_cursor: Optional[dict] = None
        self._integrity_alarms: dict[tuple, dict] = {}   # (book_uuid, missing_kuri, kind) -> row
        self._heads: dict[str, dict] = {}                # book_uuid -> the two-head row
        self._quarantine: dict[tuple, dict] = {}         # (book_uuid, commit_kuri) -> row
        self._request_metrics: dict[tuple, dict] = {}    # (cid, book, class, outcome) -> row
        self._refresh_stats: dict[int, dict] = {}        # channel_id -> refresh stat row
        self._sweep_stat: Optional[dict] = None          # the single last-sweep row

    #: Takes the IX1b row facts (`ancestry`/`commit`) — see `Repository.put_book`.
    projects_row_facts = True

    @staticmethod
    def _meta(paths, ytypes, sizes, *, ancestry=None, commit=None, prev=None, fill_absent=False,
              added=()) -> dict:
        """`{path: {ytype, size, <row facts>}}` for the paths being written — the carried facts, normalized,
        and the row facts by `row_facts` against `prev` ({path: {kuri, **meta}}, the rows being replaced)."""
        ytypes, sizes = _norm_map(ytypes), _norm_map(sizes)
        ancestry, prev = _norm_map(ancestry), prev or {}
        out = {}
        for p, k in paths.items():
            np = normalize_path(p)
            out[np] = {"ytype": ytypes.get(np), "size": sizes.get(np),
                       **row_facts(np, k, ytype=ytypes.get(np), ancestry=ancestry.get(np),
                                   prev=prev.get(np), commit=commit, fill_absent=fill_absent,
                                   added=np in added)}
        return out

    @staticmethod
    def _prev(book: Optional[dict], paths) -> dict:
        if not book:
            return {}
        meta = book.get("meta") or {}
        return {np: {"kuri": book["paths"][np], **(meta.get(np) or {})}
                for np in (normalize_path(p) for p in paths) if np in book["paths"]}

    def put_book(self, book_uuid: str, *, root_kuri: str, paths: Mapping[str, str],
                 ytypes: Optional[Mapping[str, str]] = None,
                 sizes: Optional[Mapping[str, int]] = None,
                 ancestry=None, commit=None) -> None:
        prev = self._prev(self._books.get(book_uuid), paths)
        held_root = (self._books.get(book_uuid) or {}).get("root")
        self._books[book_uuid] = {
            # root_kuri=None: the rows only, the book's root left where it is (a root-last caller
            # `set_root`s it after its last write — `content.index_refresh.refresh_tree`)
            "root": root_kuri if root_kuri is not None else held_root,
            "paths": {normalize_path(p): k for p, k in paths.items()},
            "meta": self._meta(paths, ytypes, sizes, ancestry=ancestry, commit=commit, prev=prev),
        }

    def refresh_paths(self, book_uuid: str, *, root_kuri: str, upserts: Mapping[str, str],
                      removals: Iterable[str],
                      ytypes: Optional[Mapping[str, str]] = None,
                      sizes: Optional[Mapping[str, int]] = None,
                      ancestry=None, commit=None, fill_absent: bool = True, added=None) -> None:
        book = self._books.setdefault(book_uuid, {"root": None, "paths": {}, "meta": {}})
        book.setdefault("meta", {})          # a book put before the carried facts existed has no map yet
        for p in removals:                                  # removals first (swap path lands on new kuri)
            book["paths"].pop(normalize_path(p), None)
            book["meta"].pop(normalize_path(p), None)
        # An upsert REPLACES the path's facts rather than merging: a caller with no ytype to give leaves
        # none behind, never the previous occupant's label on new bytes. (The row facts follow `row_facts`,
        # which reads the row being replaced — AFTER the removals, so a swapped path is a new row.)
        book["meta"].update(self._meta(upserts, ytypes, sizes, ancestry=ancestry, commit=commit,
                                       prev=self._prev(book, upserts), fill_absent=fill_absent,
                                       added={normalize_path(p) for p in (added or ())}))
        for p, k in upserts.items():
            book["paths"][normalize_path(p)] = k
        # THE ROOT LAST — this dict is mutated in place, so a reader on another thread sees each step.
        if root_kuri is not None:      # None → apply paths only, leave root (root-last: caller set_root()s)
            book["root"] = root_kuri

    def path_facts(self, book_uuid: str, path: str) -> Optional[dict]:
        book, np = self._books.get(book_uuid), normalize_path(path)
        if not book or np not in book["paths"]:
            return None
        return _facts_row(np, book["paths"][np], (book.get("meta") or {}).get(np) or {})

    #: Stamps rows in place, fill-if-absent (`stamp_rows`) — see `Repository.stamp_rows`.
    stamps_rows = True

    def _write_facts(self, book_uuid: str, kuris: Mapping[str, str],
                     want_of: Callable[[str, Mapping], Mapping]) -> int:
        """THE conditional fact write — `put_row_facts` (state outright) and `stamp_rows` (fill if absent)
        both go through it: each named row only while it is still projected at `kuris[path]`, only its
        fact fields, and only when one differs. `want_of(path, current)` states the facts to hold."""
        book, n = self._books.get(book_uuid), 0
        if not book:
            return 0
        meta = book.setdefault("meta", {})
        for p, kuri in kuris.items():
            np = normalize_path(p)
            if book["paths"].get(np) != kuri:
                continue                                    # moved since — the refresh owns it
            have = meta.setdefault(np, {})
            want = want_of(np, {"kuri": kuri, **have})
            if any(have.get(f) != want[f] for f in ROW_FACT_FIELDS):
                have.update({f: want[f] for f in ROW_FACT_FIELDS})
                n += 1
        return n

    def put_row_facts(self, book_uuid: str, rows: Mapping[str, Mapping]) -> int:
        rows = _norm_map(rows)
        return self._write_facts(book_uuid, {p: r.get("kuri") for p, r in rows.items()},
                                 lambda np, _cur: stated_facts(np, rows[np]))

    def stamp_rows(self, book_uuid: str, rows: Mapping[str, str], *, commit: Mapping[str, Any],
                   added: Iterable[str]) -> int:
        added_set = {normalize_path(p) for p in added}
        return self._write_facts(book_uuid, rows,
                                 lambda np, cur: filled_facts(np, cur, commit, added=np in added_set))

    def book_facts(self, book_uuid: str) -> dict:
        book = self._books.get(book_uuid) or {"paths": {}}
        return {p: _facts_row(p, k, (book.get("meta") or {}).get(p) or {})
                for p, k in sorted(book["paths"].items())}

    def put_api_participant(self, book_uuid: str, key_id: str, record: Mapping[str, object]) -> None:
        self._participants[(book_uuid, key_id)] = dict(record)

    def get_api_participant(self, book_uuid: str, key_id: str) -> Optional[dict]:
        rec = self._participants.get((book_uuid, key_id))
        return dict(rec) if rec else None

    def root_kuri(self, book_uuid: str) -> Optional[str]:
        book = self._books.get(book_uuid)
        return book["root"] if book else None

    def root_kuris(self, book_uuids):
        roots = {str(b): self.root_kuri(str(b)) for b in book_uuids}
        return {b: r for b, r in roots.items() if r is not None}

    def kuri_for(self, book_uuid: str, path: str) -> Optional[str]:
        book = self._books.get(book_uuid)
        return book["paths"].get(normalize_path(path)) if book else None

    def paths(self, book_uuid: str) -> list[str]:
        book = self._books.get(book_uuid)
        return sorted(book["paths"]) if book else []

    def children(self, book_uuid, folder, *, limit=DEFAULT_CHILDREN_LIMIT, after=None):
        book = self._books.get(book_uuid)
        if not book:
            return [], None
        return page_children(book["paths"], folder, limit=min(limit, MAX_CHILDREN_LIMIT), after=after,
                             meta=book.get("meta"))

    def entries_by_ytype(self, book_uuid, ytype, *, limit=DEFAULT_CHILDREN_LIMIT, after=None,
                         descending=True):
        book = self._books.get(book_uuid)
        if not book:
            return [], None
        limit = min(limit, MAX_CHILDREN_LIMIT)
        meta = book.get("meta") or {}
        folders = {parent_of(p) for p in book["paths"]}   # same derivation `page_children` uses
        hits = [p for p in book["paths"]
                if (meta.get(p) or {}).get("ytype") == ytype
                and (after is None or (p < after if descending else p > after))]
        hits.sort(reverse=descending)
        page = hits[:limit]
        entries = [{"path": p, "kuri": book["paths"][p], "is_folder": p in folders,
                    **{f: (meta.get(p) or {}).get(f) for f in ENTRY_FIELDS}} for p in page]
        return entries, (page[-1] if len(hits) > limit else None)

    def recent(self, book_uuid, *, levels, ytype=None, before=None, since=None, cursor=None,
               limit=DEFAULT_RECENT_LIMIT):
        after = decode_recent_cursor(cursor, tag=MEMORY_CURSOR_TAG)   # IX2b: this backend owns its token
        book = self._books.get(book_uuid)
        if not book:
            return [], None
        limit = min(max(1, limit), MAX_RECENT_LIMIT)
        before, after = recent_window(before, after)
        # `since` is the LOWER bound on the SAME property (`changed_at`): it always binds, independent of the
        # keyset cursor (the cursor walks DOWN toward older rows; `since` is a floor), so it is not part of
        # `recent_window`'s before-vs-cursor dedupe.
        meta = book.get("meta") or {}
        folders = {parent_of(p) for p in book["paths"]}   # same derivation `page_children` uses
        hits = []
        for p, k in book["paths"].items():
            m = meta.get(p) or {}
            at = m.get("changed_at")
            if p in folders or not at or any(m.get(f) != v for f, v in levels.items()):
                continue
            if ytype and ytype not in (m.get("ytypes") or ()):
                continue
            if (before and at > before) or (since and at < since) or (after and not after_recent(at, p, after)):
                continue
            hits.append((at, p, k, m))
        hits.sort(key=lambda h: h[1])                       # path ASC within a second…
        hits.sort(key=lambda h: h[0], reverse=True)         # …under changed_at DESC (a stable sort)
        page = hits[:limit]
        rows = [recent_row(p, k, m, m.get("size")) for _at, p, k, m in page]
        nxt = (page[-1][0], page[-1][1]) if len(hits) > limit else None
        return rows, encode_recent_cursor(nxt, tag=MEMORY_CURSOR_TAG)

    def leaf_row(self, book_uuid, path):
        book, np = self._books.get(book_uuid), normalize_path(path)
        if not book or np not in book["paths"] or any(parent_of(p) == np for p in book["paths"] if p != np):
            return None
        m = (book.get("meta") or {}).get(np) or {}
        return recent_row(np, book["paths"][np], m, m.get("size"))

    def remove_book(self, book_uuid: str) -> None:
        self._books.pop(book_uuid, None)   # the feed facts live on the paths, so they go with them

    def set_root(self, book_uuid: str, root_kuri: str) -> None:
        self._books.setdefault(book_uuid, {"root": None, "paths": {}})["root"] = root_kuri

    # ---- the public feed: feed facts stamped onto path rows --------------------------------------

    def put_public_post(self, *, book_uuid: str, path: str, kuri: str, posted_at: str) -> None:
        book, path = self._books.get(book_uuid), normalize_path(path)
        if not book or path not in book["paths"]:
            return                       # no listing without the projected path it lists
        cursor = feed_cursor(posted_at, book_uuid, path)
        if cursor is None:
            return                       # unlistable (see MAX_FEED_CURSOR_BYTES); still readable by path
        book.setdefault("meta", {}).setdefault(path, {}).update(
            visibility=PUBLIC_VISIBILITY, posted_at=posted_at, feed_cursor=cursor)

    def remove_public_post(self, book_uuid: str, path: str) -> None:
        facts = (self._books.get(book_uuid) or {}).get("meta", {}).get(normalize_path(path))
        for f in (FEED_FACTS if facts else ()):
            facts.pop(f, None)

    def public_feed(self, *, limit: int = DEFAULT_FEED_LIMIT, after: Optional[str] = None,
                    book_uuid: Optional[str] = None):
        limit = min(limit, MAX_FEED_LIMIT)
        rows = []
        for bk, book in self._books.items():
            if book_uuid is not None and bk != book_uuid:
                continue
            for path, facts in (book.get("meta") or {}).items():
                cursor = facts.get("feed_cursor")
                if facts.get("visibility") != PUBLIC_VISIBILITY or cursor is None:
                    continue
                if after is not None and not cursor < after:
                    continue
                rows.append({"book_uuid": bk, "path": path, "kuri": book["paths"].get(path),
                             "posted_at": facts.get("posted_at"), "cursor": cursor})
        rows.sort(key=lambda r: r["cursor"], reverse=True)      # newest posted_at first
        page = rows[:limit]
        return page, (page[-1]["cursor"] if len(rows) > limit else None)

    def apply_acl_snapshot(self, *, channels: Mapping[int, Mapping[str, object]],
                           books: Mapping[str, int], cursor: Mapping[str, object]) -> None:
        self._acl_channels = {int(cid): {"actants": [str(a) for a in (m.get("actants") or [])],
                                         "listeners": [str(x) for x in (m.get("listeners") or [])]}
                              for cid, m in channels.items()}
        self._acl_books = {str(b): int(c) for b, c in books.items()}
        self._acl_cursor = dict(cursor)

    def record_acl_heads(self, *, finalized_head: int, chain_head: int, updated_at: float) -> None:
        cur = self._acl_cursor or {"block_number": -1, "block_hash": ""}
        cur.update(finalized_head=int(finalized_head), chain_head=int(chain_head),
                   updated_at=float(updated_at), paused=False)   # heartbeat = alive → clear pause
        self._acl_cursor = cur

    def set_acl_paused(self, paused: bool = True) -> None:
        cur = self._acl_cursor or {"block_number": -1, "block_hash": ""}
        cur["paused"] = bool(paused)
        self._acl_cursor = cur

    def advance_acl_cursor(self, *, cursor: Mapping[str, object]) -> None:
        self._acl_cursor = dict(cursor)

    def acl_channel_count(self) -> int:
        return len(self._acl_channels)

    def channel_acl(self, channel_id: int) -> Optional[dict]:
        m = self._acl_channels.get(int(channel_id))
        return {"actants": list(m["actants"]), "listeners": list(m["listeners"])} if m else None

    def acl_channel_for_book(self, book_uuid: str) -> Optional[int]:
        return self._acl_books.get(str(book_uuid))

    def acl_cursor(self) -> Optional[dict]:
        return dict(self._acl_cursor) if self._acl_cursor else None

    def clear_acl(self) -> None:
        self._acl_channels, self._acl_books, self._acl_cursor = {}, {}, None

    def raise_integrity_alarm(self, *, book_uuid: str, channel_id: int, root_kuri: str,
                              missing_kuri: str, kind: str, at: float) -> None:
        key = (str(book_uuid), str(missing_kuri), str(kind))
        row = self._integrity_alarms.get(key)
        if row is None:
            self._integrity_alarms[key] = {
                "book_uuid": str(book_uuid), "channel_id": int(channel_id),
                "root_kuri": str(root_kuri), "missing_kuri": str(missing_kuri), "kind": str(kind),
                "first_seen": float(at), "last_retry": float(at), "retries": 0}
        else:
            row.update(channel_id=int(channel_id), root_kuri=str(root_kuri),
                       last_retry=float(at), retries=row["retries"] + 1)

    def clear_integrity_alarms(self, book_uuid: str, kind: Optional[str] = None) -> int:
        keys = [k for k in self._integrity_alarms
                if k[0] == str(book_uuid) and (kind is None or k[2] == str(kind))]
        for k in keys:
            del self._integrity_alarms[k]
        return len(keys)

    def integrity_alarms(self, book_uuid: Optional[str] = None) -> list[dict]:
        rows = [dict(r) for r in self._integrity_alarms.values()
                if book_uuid is None or r["book_uuid"] == str(book_uuid)]
        return sorted(rows, key=lambda r: (r["first_seen"], r["book_uuid"], r["missing_kuri"]))

    def _heads_row(self, book_uuid: str) -> dict:
        return self._heads.setdefault(str(book_uuid), {
            "serving_commit_kuri": None, "serving_root_kuri": None,
            "anchored_commit_kuri": None, "anchored_root_kuri": None,
            "anchored_block": None, "updated_at": 0.0})

    def record_serving_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                            at: float) -> None:
        self._heads_row(book_uuid).update(serving_commit_kuri=str(commit_kuri),
                                          serving_root_kuri=str(root_kuri), updated_at=float(at))

    def record_anchored_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                             block_number: Optional[int] = None, at: float = 0.0) -> None:
        self._heads_row(book_uuid).update(
            anchored_commit_kuri=str(commit_kuri), anchored_root_kuri=str(root_kuri),
            anchored_block=int(block_number) if block_number is not None else None,
            updated_at=float(at))

    def book_heads(self, book_uuid: str) -> Optional[dict]:
        row = self._heads.get(str(book_uuid))
        return dict(row) if row else None

    def quarantine_pending_tail(self, book_uuid: str, rows: list, *, reason: str, at: float) -> int:
        new = 0
        for r in rows:
            key = (str(book_uuid), str(r["commit_kuri"]))
            if key in self._quarantine:
                continue
            self._quarantine[key] = {"commit_kuri": str(r["commit_kuri"]),
                                     "root_kuri": str(r.get("root_kuri") or ""),
                                     "seq": int(r.get("seq") or 0),
                                     "reason": str(reason), "quarantined_at": float(at)}
            new += 1
        return new

    def quarantined_tail(self, book_uuid: str) -> list[dict]:
        rows = [dict(v) for (b, _k), v in self._quarantine.items() if b == str(book_uuid)]
        return sorted(rows, key=lambda r: (r["seq"], r["commit_kuri"]))

    def bump_request_metrics(self, rows: list[dict], *, at: float) -> None:
        for r in rows:
            cid = r["channel_id"]
            key = (None if cid is None else int(cid), str(r["book_uuid"]),
                   str(r["endpoint_class"]), str(r["outcome"]))
            row = self._request_metrics.get(key)
            if row is None:
                self._request_metrics[key] = {
                    "channel_id": key[0], "book_uuid": key[1], "endpoint_class": key[2],
                    "outcome": key[3], "count": int(r["count"]), "updated_at": float(at)}
            else:
                row["count"] += int(r["count"])
                row["updated_at"] = float(at)

    def request_metrics(self) -> list[dict]:
        return [dict(r) for r in sorted(
            self._request_metrics.values(),
            key=lambda r: (-1 if r["channel_id"] is None else r["channel_id"],
                           r["book_uuid"], r["endpoint_class"], r["outcome"]))]

    def record_refresh_stat(self, channel_id: int, book_uuid: str, *, at: float, duration_s: float,
                            paths_changed: Optional[int], outcome: str) -> None:
        row = self._refresh_stats.get(int(channel_id))
        prev_count = row["refresh_count"] if row else 0
        prev_total = row["total_duration_s"] if row else 0.0
        self._refresh_stats[int(channel_id)] = {
            "channel_id": int(channel_id), "book_uuid": str(book_uuid),
            "last_refresh_at": float(at), "last_refresh_duration_s": float(duration_s),
            "last_paths_changed": None if paths_changed is None else int(paths_changed),
            "last_outcome": str(outcome), "refresh_count": prev_count + 1,
            "total_duration_s": prev_total + float(duration_s)}

    def record_sweep_stat(self, *, at: float, duration_s: float, books_refreshed: int,
                          channels_scanned: int) -> None:
        self._sweep_stat = {"last_sweep_at": float(at), "last_sweep_duration_s": float(duration_s),
                            "books_refreshed": int(books_refreshed),
                            "channels_scanned": int(channels_scanned)}

    def refresh_stats(self) -> list[dict]:
        return [dict(r) for r in sorted(self._refresh_stats.values(), key=lambda r: r["channel_id"])]

    def sweep_stat(self) -> Optional[dict]:
        return dict(self._sweep_stat) if self._sweep_stat else None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (book_uuid TEXT PRIMARY KEY, root_kuri TEXT NOT NULL);
-- Every column here is a FUNCTION OF THE TREE and nothing else. That is not a style preference: it is
-- what licenses `TreeBook._write_through`'s skip on an unchanged root and `put_book`'s whole-book
-- DELETE+re-INSERT. Anything mutable, aggregated or scored — engagement counts, view tallies, ranking
-- weights, or a wall-clock `updated_at` — would be silently clobbered by the next re-file of the book,
-- restamped or zeroed for every one of a member's old posts. When ranking gets built it goes in a
-- SEPARATE table keyed (book_uuid, path) that `put_book` does not touch. Add the table, not the column.
-- The four carried columns are the ones the keyless walk gets for free: `ytype`/`size` are stated by the
-- PARENT folder's yObj items, `parent`/`is_folder` fall out of the path set. Reading a LEAF (caption,
-- licence, member, posted_at) needs the book's key, and this walk must stay keyless.
-- The ROW FACTS (IX1b, `row_facts`) are NOT an exception to the first rule: levels derive from the path,
-- `ytypes` is stated by the parent folder's entry, and the created/changed stamps are the landed COMMITS
-- (chain facts), which a re-file of an unchanged path PRESERVES rather than restamps.
CREATE TABLE IF NOT EXISTS paths (
    book_uuid TEXT NOT NULL, path TEXT NOT NULL, kuri TEXT NOT NULL,
    ytype TEXT,                                         -- the child's yType, per the parent folder
    size INTEGER,                                       -- the leaf's plaintext bytes (NULL on folders)
    parent TEXT,                                        -- parent_of(path) — prefix queries without a scan
    is_folder INTEGER,                                  -- 1 iff this path parents another stored path
    --                                                     all four NULL until a carrying caller re-projects
    -- The PUBLIC-FEED facet — stamped by put_public_post onto a path the ANCHORED bytes proved is a public
    -- post, and NULL on every other row (which is nearly all of them). A facet rather than a table of its
    -- own: the feed lists paths, so it cannot fall out of step with the paths it lists.
    visibility TEXT,                                    -- 'public', or NULL = not listed
    posted_at TEXT,                                     -- the RECORD's asserted time, never the anchor's
    feed_cursor TEXT,                                   -- feed_cursor(posted_at, book_uuid, path)
    -- The ROW FACTS. NULL on a row projected before them until a carrying write or the backfill.
    level1 TEXT, level2 TEXT, level3 TEXT,              -- the first three path segments, '' when absent
    ytypes TEXT,                                        -- JSON list: ytype then ancestors (see path_ytypes)
    created_commit TEXT, created_at TEXT,               -- the landed commit that first added the path
    changed_commit TEXT, changed_at TEXT,               -- …and the one that last moved its kuri
    PRIMARY KEY (book_uuid, path)
);
-- `paths.ytypes` as rows, one per (path, type) — the equality side of "rows whose ytypes contains X"
-- (sqlite has no list column to index). Written in the same statements as the path row it mirrors.
CREATE TABLE IF NOT EXISTS path_ytypes (
    book_uuid TEXT NOT NULL, path TEXT NOT NULL, ytype TEXT NOT NULL,
    PRIMARY KEY (book_uuid, ytype, path)
);
CREATE TABLE IF NOT EXISTS api_participants (
    book_uuid TEXT NOT NULL, key_id TEXT NOT NULL,
    key_hash TEXT NOT NULL, participant_id TEXT NOT NULL,
    status TEXT NOT NULL, scopes TEXT NOT NULL,   -- scopes = JSON array
    PRIMARY KEY (book_uuid, key_id)
);
CREATE TABLE IF NOT EXISTS acl_channels (
    channel_id INTEGER PRIMARY KEY,
    actants TEXT NOT NULL, listeners TEXT NOT NULL      -- JSON arrays of ss58 addresses
);
CREATE TABLE IF NOT EXISTS acl_books (book_uuid TEXT PRIMARY KEY, channel_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS acl_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),              -- a single row
    block_number INTEGER NOT NULL,                      -- -1 = no applied snapshot (fail closed)
    block_hash TEXT NOT NULL,
    finalized_head INTEGER NOT NULL, chain_head INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS integrity_alarms (
    book_uuid TEXT NOT NULL, channel_id INTEGER NOT NULL,
    root_kuri TEXT NOT NULL,                            -- the newest anchored root that failed to refresh
    missing_kuri TEXT NOT NULL,                         -- '' when kind='unreadable_tree' (no kuri to name)
    kind TEXT NOT NULL,                                 -- 'missing_leaf' | 'unreadable_tree' |
    --                                                     'anchor_lag' | 'divergence' (checkpoint lane)
    first_seen REAL NOT NULL, last_retry REAL NOT NULL, retries INTEGER NOT NULL,
    PRIMARY KEY (book_uuid, missing_kuri, kind)
);
CREATE TABLE IF NOT EXISTS book_heads (
    book_uuid TEXT PRIMARY KEY,
    serving_commit_kuri TEXT, serving_root_kuri TEXT,   -- lane 1: latest ingested (may be pending)
    anchored_commit_kuri TEXT, anchored_root_kuri TEXT, -- lane 2: latest finalized chain anchor
    anchored_block INTEGER,                             -- the anchor's finalized block (lag gauge base)
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS quarantined_commits (
    book_uuid TEXT NOT NULL, commit_kuri TEXT NOT NULL, -- a served-then-revoked pending commit (audit)
    root_kuri TEXT NOT NULL, seq INTEGER NOT NULL,
    reason TEXT NOT NULL, quarantined_at REAL NOT NULL,
    PRIMARY KEY (book_uuid, commit_kuri)
);
CREATE TABLE IF NOT EXISTS request_metrics (
    channel_id INTEGER,                       -- NULL = unresolved book→channel (fail-closed window)
    book_uuid TEXT NOT NULL,
    endpoint_class TEXT NOT NULL,             -- read | write | list
    outcome TEXT NOT NULL,                    -- ok | deny
    count INTEGER NOT NULL,                   -- cumulative across flushes
    updated_at REAL NOT NULL,
    PRIMARY KEY (channel_id, book_uuid, endpoint_class, outcome)
);
CREATE TABLE IF NOT EXISTS watcher_refresh_stats (
    channel_id INTEGER PRIMARY KEY,
    book_uuid TEXT NOT NULL,
    last_refresh_at REAL NOT NULL,
    last_refresh_duration_s REAL NOT NULL,
    last_paths_changed INTEGER,               -- reconcile out['paths'] when present, else NULL
    last_outcome TEXT NOT NULL,               -- ok | alarmed | transient | diverged
    refresh_count INTEGER NOT NULL,           -- cumulative
    total_duration_s REAL NOT NULL            -- cumulative walk time per channel (hotspot input)
);
CREATE TABLE IF NOT EXISTS watcher_sweep_stats (
    id INTEGER PRIMARY KEY CHECK (id = 1),    -- a single row (the last sweep pass)
    last_sweep_at REAL NOT NULL, last_sweep_duration_s REAL NOT NULL,
    books_refreshed INTEGER NOT NULL, channels_scanned INTEGER NOT NULL
);
"""

# Indexes live apart from _SCHEMA because they name columns a pre-existing database does not have yet:
# the order is CREATE TABLEs → _migrate_paths (the guarded ALTERs) → these.
_INDEXES = """
CREATE INDEX IF NOT EXISTS paths_ytype ON paths(book_uuid, ytype, path);
CREATE INDEX IF NOT EXISTS paths_parent ON paths(book_uuid, parent, path);
-- The feed's two shipped queries over the SAME table — the cross-book page and the one-book page. The
-- sqlite counterparts of the Datastore composites in deploy/index.yaml; sqlite serves either direction
-- from one index, which is exactly the difference deploy/index.yaml has to spell out.
CREATE INDEX IF NOT EXISTS paths_feed ON paths(visibility, feed_cursor);
CREATE INDEX IF NOT EXISTS paths_book_feed ON paths(book_uuid, visibility, feed_cursor);
CREATE INDEX IF NOT EXISTS path_ytypes_path ON path_ytypes(book_uuid, path);
-- IX2's `recent`: ORDER BY changed_at DESC, path ASC over one book, walked in index order and stopped at
-- limit+1. The MIXED directions are in the index, or sqlite sorts the tie-break in a temp b-tree. The
-- level / is_folder filters are checked on the rows it walks (sqlite is the legacy/test backend;
-- Datastore serves each filter shape from its own composite, deploy/index.yaml).
CREATE INDEX IF NOT EXISTS paths_recent ON paths(book_uuid, changed_at DESC, path ASC);
"""

# The columns added after `paths` first shipped, and the type each takes. `_migrate_paths` adds any that a
# pre-existing database lacks; `_SCHEMA` above declares them for a fresh one. Both lists must agree.
_PATHS_ADDED_COLUMNS = (("ytype", "TEXT"), ("size", "INTEGER"), ("parent", "TEXT"),
                        ("is_folder", "INTEGER"),
                        # the public-feed facet: stamped only on paths the ANCHORED bytes proved public,
                        # NULL on every other row (which is most of them)
                        ("visibility", "TEXT"), ("posted_at", "TEXT"), ("feed_cursor", "TEXT"),
                        # the IX1b row facts: NULL on existing rows until a carrying write or the
                        # backfill (`ops/backfill-index-facts.py`) — every read tolerates the absence
                        ("level1", "TEXT"), ("level2", "TEXT"), ("level3", "TEXT"), ("ytypes", "TEXT"),
                        ("created_commit", "TEXT"), ("created_at", "TEXT"),
                        ("changed_commit", "TEXT"), ("changed_at", "TEXT"))


class SqliteRepository:
    """Persistent projection — survives a restart; the default index backend on any node (local box or
    cloud VM), a file beside the node. Same `Repository` surface as the in-memory and (opt-in) Datastore
    impls."""

    def __init__(self, db_path: str = ":memory:") -> None:
        # check_same_thread=False so a future multi-threaded index server can share the connection;
        # writes go through the single put_book transaction (serialize with a lock when the server lands).
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        # Two threads running the SAME statement text on one connection share its cached statement: one rebinds it
        # while the other reads its rows, which then come back missing or as another caller's. Held for a whole read.
        self._roots_lock = threading.Lock()
        # TWO PROCESSES now share this file: the index server (reads per authorize) and the chain-watcher
        # daemon (writes the ACL projection per finalized block). WAL lets the reader proceed during a
        # write; the busy timeout absorbs the brief writer lock instead of raising SQLITE_BUSY.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        self._migrate_paths()
        self._conn.executescript(_INDEXES)

    def _migrate_paths(self) -> None:
        """Widen an existing `paths` table with the carried columns. `_SCHEMA` is a single idempotent
        `CREATE TABLE IF NOT EXISTS` script — it cannot widen a table that already exists — so a column
        addition needs this guarded ALTER (read `PRAGMA table_info`, add only what is absent; sqlite has
        no `ADD COLUMN IF NOT EXISTS`). Existing rows keep NULLs and that is safe: the projection is a
        pure function of the tree, so the next `put_book`/`refresh_paths` from a carrying caller fills
        them in — the migration self-heals rather than needing a backfill pass. Until then the book keeps
        serving, because `kuri_for`/`children` read the kuri and derive folderhood from the path set;
        only the new ytype query is empty for it, which is the honest answer for an unfilled column."""
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(paths)")}
        missing = [(c, t) for c, t in _PATHS_ADDED_COLUMNS if c not in cols]
        if missing:
            with self._conn:
                for col, coltype in missing:
                    self._conn.execute(f"ALTER TABLE paths ADD COLUMN {col} {coltype}")

    #: Takes the IX1b row facts (`ancestry`/`commit`) — see `Repository.put_book`.
    projects_row_facts = True

    _INSERT_PATH = ("INSERT OR REPLACE INTO paths (book_uuid, path, kuri, ytype, size, parent,"
                    " is_folder, level1, level2, level3, ytypes, created_commit, created_at,"
                    " changed_commit, changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
    _PREV_COLS = "path, kuri, ytype, ytypes, created_commit, created_at, changed_commit, changed_at"

    @staticmethod
    def _prev_row(r) -> dict:
        import json as _json
        return {"kuri": r[1], "ytype": r[2], "ytypes": _json.loads(r[3]) if r[3] else [],
                "created_commit": r[4], "created_at": r[5], "changed_commit": r[6], "changed_at": r[7]}

    def _row(self, book_uuid: str, p: str, k: str, *, ytype, size, is_folder: int, facts: dict) -> tuple:
        import json as _json
        return (book_uuid, p, k, ytype, size, parent_of(p), is_folder,
                facts["level1"], facts["level2"], facts["level3"],
                _json.dumps(facts["ytypes"]) if facts["ytypes"] else None,
                facts["created_commit"], facts["created_at"], facts["changed_commit"], facts["changed_at"])

    def _write_ytypes(self, book_uuid: str, p: str, chain) -> None:
        """Mirror one row's `ytypes` into `path_ytypes` — replaced, like the row it belongs to."""
        self._conn.execute("DELETE FROM path_ytypes WHERE book_uuid = ? AND path = ?", (book_uuid, p))
        self._conn.executemany("INSERT OR IGNORE INTO path_ytypes (book_uuid, path, ytype) VALUES (?, ?, ?)",
                               [(book_uuid, p, t) for t in (chain or ())])

    def put_book(self, book_uuid: str, *, root_kuri: str, paths: Mapping[str, str],
                 ytypes: Optional[Mapping[str, str]] = None,
                 sizes: Optional[Mapping[str, int]] = None,
                 ancestry=None, commit=None) -> None:
        # Normalize-then-dedup FIRST (last write wins) so colliding inputs (e.g. "/a" and "a/") behave
        # identically to InMemoryRepository — substitutable — instead of a PRIMARY KEY violation.
        norm = {normalize_path(p): k for p, k in paths.items()}
        types = _norm_map(ytypes)
        byte_sizes = _norm_map(sizes)
        chains = _norm_map(ancestry)
        folders = {parent_of(p) for p in norm}   # the same derivation the other two impls use
        # ONE TRANSACTION, AND IN ROOT-LAST ORDER INSIDE IT. The transaction makes the swap atomic to
        # OTHER connections (the watcher process, under WAL). It does NOT to this one: the connection is
        # shared by every handler thread (`check_same_thread=False`), and a transaction belongs to the
        # connection, so a same-process `/resolve` running mid-swap reads its uncommitted steps. The old
        # order — delete every path, write the new root, re-insert — let that reader see "at the new root,
        # this record is absent" (measured by a test gate: a concurrent reader was behind the recorded
        # root on 16,837 of 16,846 reads during `put_book`, and on 0 after this change). So the order is
        # Datastore's: upsert, prune the stale, then the root — the paths are never BEHIND the recorded
        # root, whoever is looking.
        with self._conn:
            # The rows being replaced, read first: a wholesale write keeps an unchanged path's commits.
            prev = {r[0]: self._prev_row(r) for r in self._conn.execute(
                f"SELECT {self._PREV_COLS} FROM paths WHERE book_uuid = ?", (book_uuid,))}
            rows = []
            for p, k in norm.items():
                facts = row_facts(p, k, ytype=types.get(p), ancestry=chains.get(p), prev=prev.get(p),
                                  commit=commit)
                rows.append(self._row(book_uuid, p, k, ytype=types.get(p), size=byte_sizes.get(p),
                                      is_folder=int(p in folders), facts=facts))
                self._write_ytypes(book_uuid, p, facts["ytypes"])
            self._conn.executemany(self._INSERT_PATH, rows)
            stale = [(book_uuid, p) for p in prev if p not in norm]
            self._conn.executemany("DELETE FROM paths WHERE book_uuid = ? AND path = ?", stale)
            self._conn.executemany("DELETE FROM path_ytypes WHERE book_uuid = ? AND path = ?", stale)
            if root_kuri is not None:   # None → the rows only (root-last: the caller set_root()s)
                self._conn.execute(
                    "INSERT OR REPLACE INTO books (book_uuid, root_kuri) VALUES (?, ?)",
                    (book_uuid, root_kuri),
                )

    def _has_children(self, book_uuid: str, path: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM paths WHERE book_uuid = ? AND parent = ? LIMIT 1",
            (book_uuid, path)).fetchone() is not None

    def refresh_paths(self, book_uuid: str, *, root_kuri: str, upserts: Mapping[str, str],
                      removals: Iterable[str],
                      ytypes: Optional[Mapping[str, str]] = None,
                      sizes: Optional[Mapping[str, int]] = None,
                      ancestry=None, commit=None, fill_absent: bool = True, added=None) -> None:
        types = _norm_map(ytypes)
        byte_sizes = _norm_map(sizes)
        chains = _norm_map(ancestry)
        added_set = {normalize_path(p) for p in (added or ())}
        with self._conn:  # one transaction: removals + upserts + (optional) root advance, ROOT LAST
            touched_parents: set = set()
            for p in removals:                              # removals first (swap path lands on new kuri)
                np = normalize_path(p)
                self._conn.execute("DELETE FROM paths WHERE book_uuid = ? AND path = ?",
                                   (book_uuid, np))
                self._conn.execute("DELETE FROM path_ytypes WHERE book_uuid = ? AND path = ?",
                                   (book_uuid, np))
                touched_parents.add(parent_of(np))          # its parent may have become a leaf
            for p, k in upserts.items():
                np = normalize_path(p)
                r = self._conn.execute(f"SELECT {self._PREV_COLS} FROM paths WHERE book_uuid = ? AND path = ?",
                                       (book_uuid, np)).fetchone()
                facts = row_facts(np, k, ytype=types.get(np), ancestry=chains.get(np),
                                  prev=self._prev_row(r) if r else None, commit=commit,
                                  fill_absent=fill_absent, added=np in added_set)
                # INSERT OR REPLACE writes the WHOLE row, so an upsert with no ytype leaves NULL rather
                # than the previous occupant's label on new bytes.
                self._conn.execute(self._INSERT_PATH,
                                   self._row(book_uuid, np, k, ytype=types.get(np),
                                             size=byte_sizes.get(np),
                                             is_folder=int(self._has_children(book_uuid, np)), facts=facts))
                self._write_ytypes(book_uuid, np, facts["ytypes"])
                touched_parents.add(parent_of(np))          # its parent is now a folder
            # A child added or dropped can flip a stored path folder↔leaf, so re-derive `is_folder` for
            # the parents this delta touched — bounded by the delta, and it keeps the stored column equal
            # to what put_book (and the derive-from-path-set impls) would say. Mirrors the Datastore impl.
            for parent in touched_parents:
                if parent == "/":
                    continue                                # not a stored row of its own
                self._conn.execute(
                    "UPDATE paths SET is_folder = ? WHERE book_uuid = ? AND path = ?",
                    (int(self._has_children(book_uuid, parent)), book_uuid, parent))
            # THE ROOT LAST, for `put_book`'s reason: this connection's own threads see every step.
            if root_kuri is not None:   # None → apply paths only, leave root (root-last: caller set_root()s)
                self._conn.execute(
                    "INSERT OR REPLACE INTO books (book_uuid, root_kuri) VALUES (?, ?)",
                    (book_uuid, root_kuri),
                )

    _FACT_COLS = "path, kuri, ytype, level1, level2, level3, ytypes, " \
                 "created_commit, created_at, changed_commit, changed_at"

    @staticmethod
    def _facts_of(r) -> dict:
        import json as _json
        facts = dict(zip(("ytype",) + ROW_FACT_FIELDS, r[2:]))
        facts["ytypes"] = _json.loads(facts["ytypes"]) if facts["ytypes"] else []
        return _facts_row(r[0], r[1], facts)

    #: Stamps rows in place, fill-if-absent (`stamp_rows`) — see `Repository.stamp_rows`.
    stamps_rows = True

    def _write_facts(self, book_uuid: str, kuris: Mapping[str, str],
                     want_of: Callable[[str, Mapping], Mapping]) -> int:
        """THE conditional fact write — `put_row_facts` (state outright) and `stamp_rows` (fill if absent)
        both go through it, in one transaction: each named row only while it is still projected at
        `kuris[path]`, only its fact columns, and only when one differs. `want_of(path, current)` states
        the facts to hold, given the row as stored (`path_facts` shape)."""
        import json as _json
        n = 0
        with self._conn:
            for p, kuri in kuris.items():
                np = normalize_path(p)
                r = self._conn.execute(f"SELECT {self._FACT_COLS} FROM paths WHERE book_uuid = ? AND path = ?",
                                       (book_uuid, np)).fetchone()
                if r is None or r[1] != kuri:
                    continue                                # moved since — the refresh owns it
                current = self._facts_of(r)
                want = want_of(np, current)
                if current == _facts_row(np, r[1], {"ytype": r[2], **want}):
                    continue                                # already stated — a re-run writes nothing
                self._conn.execute(
                    "UPDATE paths SET level1 = ?, level2 = ?, level3 = ?, ytypes = ?, created_commit = ?,"
                    " created_at = ?, changed_commit = ?, changed_at = ? WHERE book_uuid = ? AND path = ?",
                    (want["level1"], want["level2"], want["level3"],
                     _json.dumps(want["ytypes"]) if want["ytypes"] else None,
                     want["created_commit"], want["created_at"], want["changed_commit"], want["changed_at"],
                     book_uuid, np))
                self._write_ytypes(book_uuid, np, want["ytypes"])
                n += 1
        return n

    def put_row_facts(self, book_uuid: str, rows: Mapping[str, Mapping]) -> int:
        rows = _norm_map(rows)
        return self._write_facts(book_uuid, {p: r.get("kuri") for p, r in rows.items()},
                                 lambda np, _cur: stated_facts(np, rows[np]))

    def stamp_rows(self, book_uuid: str, rows: Mapping[str, str], *, commit: Mapping[str, Any],
                   added: Iterable[str]) -> int:
        added_set = {normalize_path(p) for p in added}
        return self._write_facts(book_uuid, rows,
                                 lambda np, cur: filled_facts(np, cur, commit, added=np in added_set))

    def path_facts(self, book_uuid: str, path: str) -> Optional[dict]:
        r = self._conn.execute(f"SELECT {self._FACT_COLS} FROM paths WHERE book_uuid = ? AND path = ?",
                               (book_uuid, normalize_path(path))).fetchone()
        return self._facts_of(r) if r else None

    def book_facts(self, book_uuid: str) -> dict:
        return {r[0]: self._facts_of(r) for r in self._conn.execute(
            f"SELECT {self._FACT_COLS} FROM paths WHERE book_uuid = ? ORDER BY path", (book_uuid,))}

    def root_kuri(self, book_uuid: str) -> Optional[str]:
        with self._roots_lock:
            row = self._conn.execute(
                "SELECT root_kuri FROM books WHERE book_uuid = ?", (book_uuid,)
            ).fetchone()
        return row[0] if row else None

    def root_kuris(self, book_uuids):
        asked, out = list(dict.fromkeys(str(b) for b in book_uuids)), {}
        for i in range(0, len(asked), 500):             # SQLite allows 999 variables in an older build
            some = asked[i:i + 500]
            with self._roots_lock:
                rows = self._conn.execute(
                    f"SELECT book_uuid, root_kuri FROM books WHERE book_uuid IN ({','.join('?' * len(some))})",
                    some).fetchall()
            out.update((b, r) for b, r in rows if r is not None)
        return out

    def set_root(self, book_uuid: str, root_kuri: str) -> None:
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO books (book_uuid, root_kuri) VALUES (?, ?)",
                               (book_uuid, root_kuri))

    def kuri_for(self, book_uuid: str, path: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT kuri FROM paths WHERE book_uuid = ? AND path = ?",
            (book_uuid, normalize_path(path)),
        ).fetchone()
        return row[0] if row else None

    def paths(self, book_uuid: str) -> list[str]:
        cur = self._conn.execute(
            "SELECT path FROM paths WHERE book_uuid = ? ORDER BY path", (book_uuid,)
        )
        return [r[0] for r in cur]

    def children(self, book_uuid, folder, *, limit=DEFAULT_CHILDREN_LIMIT, after=None):
        # Local/dev backend: reads the book's (path→kuri) map, then pages in-process. O(book) internally
        # (acceptable for a local sqlite of a small book); the Datastore backend is the O(page) cloud path.
        # `is_folder` is DERIVED here from the fetched path set rather than read from its column, and
        # `parent` likewise: a database migrated in place has both NULL until the book is re-projected,
        # and a listing must keep working across that window. The columns exist for the indexed queries
        # below, which are honestly empty until the fill-in lands.
        cur = self._conn.execute(
            "SELECT path, kuri, ytype, size FROM paths WHERE book_uuid = ?", (book_uuid,))
        rows = cur.fetchall()
        items = {r[0]: r[1] for r in rows}
        if not items:
            return [], None
        return page_children(items, folder, limit=min(limit, MAX_CHILDREN_LIMIT), after=after,
                             meta={r[0]: {"ytype": r[2], "size": r[3]} for r in rows})

    def entries_by_ytype(self, book_uuid, ytype, *, limit=DEFAULT_CHILDREN_LIMIT, after=None,
                         descending=True):
        # O(page), unlike `children`: (book_uuid, ytype, path) is indexed, so the keyset walks the index
        # in the requested direction and stops at limit+1 — the whole reason a timeline read can be served
        # from the projection at all. Only rows a carrying caller projected have a ytype, and those rows
        # carry `is_folder` too (written in the same statement), so it is read rather than re-derived.
        limit = min(limit, MAX_CHILDREN_LIMIT)
        sql = ("SELECT path, kuri, ytype, size, is_folder FROM paths"
               " WHERE book_uuid = ? AND ytype = ?")
        args: list = [book_uuid, ytype]
        if after is not None:
            sql += " AND path < ?" if descending else " AND path > ?"
            args.append(after)
        sql += (" ORDER BY path DESC" if descending else " ORDER BY path") + " LIMIT ?"
        args.append(limit + 1)                              # +1 sentinel → is there a next page?
        rows = self._conn.execute(sql, args).fetchall()
        page = rows[:limit]
        entries = [{"path": r[0], "kuri": r[1], "is_folder": bool(r[4]), "ytype": r[2], "size": r[3]}
                   for r in page]
        return entries, (page[-1][0] if len(rows) > limit else None)

    def recent(self, book_uuid, *, levels, ytype=None, before=None, since=None, cursor=None,
               limit=DEFAULT_RECENT_LIMIT):
        # ONE statement per page. The type filter is a join on `path_ytypes` (its primary key is
        # (book_uuid, ytype, path)); `is_folder = 0` excludes folders AND a row whose `is_folder` is still
        # NULL (a database migrated in place, until the book is re-projected) — the same answer Datastore
        # gives for a row whose `is_folder` is not yet indexed.
        import json as _json
        after = decode_recent_cursor(cursor, tag=SQLITE_CURSOR_TAG)   # IX2b: this backend owns its token
        limit = min(max(1, limit), MAX_RECENT_LIMIT)
        before, after = recent_window(before, after)
        sql = ("SELECT p.path, p.kuri, p.ytype, p.size, p.level1, p.level2, p.level3, p.ytypes,"
               " p.created_commit, p.created_at, p.changed_commit, p.changed_at FROM paths p")
        args: list = []
        if ytype:
            sql += (" JOIN path_ytypes t ON t.book_uuid = p.book_uuid AND t.path = p.path"
                    " AND t.ytype = ?")
            args.append(ytype)
        sql += " WHERE p.book_uuid = ? AND p.is_folder = 0 AND p.changed_at IS NOT NULL"
        args.append(book_uuid)
        for f in LEVEL_FIELDS:
            if f in levels:
                sql += f" AND p.{f} = ?"
                args.append(levels[f])
        if before:
            sql += " AND p.changed_at <= ?"
            args.append(before)
        if since:                                           # the LOWER bound — same property, always binds
            sql += " AND p.changed_at >= ?"
            args.append(since)
        if after:
            sql += " AND (p.changed_at < ? OR (p.changed_at = ? AND p.path > ?))"
            args += [after[0], after[0], after[1]]
        sql += " ORDER BY p.changed_at DESC, p.path ASC LIMIT ?"
        args.append(limit + 1)                              # +1 sentinel → is there a next page?
        found = self._conn.execute(sql, args).fetchall()
        rows = []
        for r in found[:limit]:
            facts = dict(zip(("ytype",) + ROW_FACT_FIELDS, (r[2],) + tuple(r[4:])))
            facts["ytypes"] = _json.loads(facts["ytypes"]) if facts["ytypes"] else []
            rows.append(recent_row(r[0], r[1], facts, r[3]))
        more = len(found) > limit
        nxt = (rows[-1]["changed_at"], rows[-1]["path"]) if more else None
        return rows, encode_recent_cursor(nxt, tag=SQLITE_CURSOR_TAG)

    def leaf_row(self, book_uuid, path):
        np = normalize_path(path)
        r = self._conn.execute(f"SELECT {self._FACT_COLS}, size FROM paths WHERE book_uuid = ? AND path = ?"
                               " AND is_folder = 0", (book_uuid, np)).fetchone()
        return recent_row(r[0], r[1], self._facts_of(r[:-1]), r[-1]) if r else None

    def remove_book(self, book_uuid: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM paths WHERE book_uuid = ?", (book_uuid,))
            self._conn.execute("DELETE FROM path_ytypes WHERE book_uuid = ?", (book_uuid,))
            self._conn.execute("DELETE FROM books WHERE book_uuid = ?", (book_uuid,))
            self._conn.execute("DELETE FROM api_participants WHERE book_uuid = ?", (book_uuid,))
            # the feed facts are columns on `paths`, so they went with the paths above

    # ---- the public feed: feed facts stamped onto path rows --------------------------------------

    def put_public_post(self, *, book_uuid: str, path: str, kuri: str, posted_at: str) -> None:
        path = normalize_path(path)
        cursor = feed_cursor(posted_at, book_uuid, path)
        if cursor is None:
            return                       # unlistable (see MAX_FEED_CURSOR_BYTES); still readable by path
        with self._conn:   # an UPDATE, never an INSERT: no listing without the projected path it lists
            self._conn.execute(
                "UPDATE paths SET visibility = ?, posted_at = ?, feed_cursor = ? "
                "WHERE book_uuid = ? AND path = ?",
                (PUBLIC_VISIBILITY, posted_at, cursor, book_uuid, path))

    def remove_public_post(self, book_uuid: str, path: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE paths SET visibility = NULL, posted_at = NULL, feed_cursor = NULL "
                "WHERE book_uuid = ? AND path = ?", (book_uuid, normalize_path(path)))

    def public_feed(self, *, limit: int = DEFAULT_FEED_LIMIT, after: Optional[str] = None,
                    book_uuid: Optional[str] = None):
        limit = min(limit, MAX_FEED_LIMIT)
        where = ["visibility = ?", "feed_cursor IS NOT NULL"]
        args: list = [PUBLIC_VISIBILITY]
        if book_uuid is not None:
            where.append("book_uuid = ?")
            args.append(book_uuid)
        if after is not None:
            where.append("feed_cursor < ?")     # keyset, walking backward through a DESCENDING order
            args.append(after)
        rows = self._conn.execute(
            "SELECT book_uuid, path, kuri, posted_at, feed_cursor FROM paths WHERE "
            + " AND ".join(where) + " ORDER BY feed_cursor DESC LIMIT ?",
            (*args, limit + 1)).fetchall()      # +1 sentinel → detect a next page
        page = [dict(zip((*FEED_FIELDS, "cursor"), r)) for r in rows[:limit]]
        return page, (page[-1]["cursor"] if len(rows) > limit else None)

    def put_api_participant(self, book_uuid: str, key_id: str, record: Mapping[str, object]) -> None:
        import json as _json
        with self._conn:  # upsert — minting a new key or re-projecting a revoked one overwrites in place
            self._conn.execute(
                "INSERT OR REPLACE INTO api_participants "
                "(book_uuid, key_id, key_hash, participant_id, status, scopes) VALUES (?, ?, ?, ?, ?, ?)",
                (book_uuid, key_id, str(record.get("key_hash", "")), str(record.get("participant_id", "")),
                 str(record.get("status", "")), _json.dumps(list(record.get("scopes") or []))),
            )

    def get_api_participant(self, book_uuid: str, key_id: str) -> Optional[dict]:
        import json as _json
        row = self._conn.execute(
            "SELECT key_hash, participant_id, status, scopes FROM api_participants "
            "WHERE book_uuid = ? AND key_id = ?", (book_uuid, key_id),
        ).fetchone()
        if not row:
            return None
        return {"key_hash": row[0], "participant_id": row[1], "status": row[2], "scopes": _json.loads(row[3])}

    def apply_acl_snapshot(self, *, channels: Mapping[int, Mapping[str, object]],
                           books: Mapping[str, int], cursor: Mapping[str, object]) -> None:
        import json as _json
        self._acl_paused = False   # a fresh apply = the watcher is alive + current → clear any pause
        with self._conn:  # ONE transaction: table + book map + cursor advance atomically (crash-safe)
            self._conn.execute("DELETE FROM acl_channels")
            self._conn.executemany(
                "INSERT INTO acl_channels (channel_id, actants, listeners) VALUES (?, ?, ?)",
                [(int(cid), _json.dumps([str(a) for a in (m.get("actants") or [])]),
                  _json.dumps([str(x) for x in (m.get("listeners") or [])]))
                 for cid, m in channels.items()])
            self._conn.execute("DELETE FROM acl_books")
            self._conn.executemany(
                "INSERT INTO acl_books (book_uuid, channel_id) VALUES (?, ?)",
                [(str(b), int(c)) for b, c in books.items()])
            self._conn.execute(
                "INSERT OR REPLACE INTO acl_cursor (id, block_number, block_hash, finalized_head,"
                " chain_head, updated_at) VALUES (1, ?, ?, ?, ?, ?)",
                (int(cursor["block_number"]), str(cursor.get("block_hash", "")),
                 int(cursor["finalized_head"]), int(cursor["chain_head"]),
                 float(cursor["updated_at"])))

    def record_acl_heads(self, *, finalized_head: int, chain_head: int, updated_at: float) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO acl_cursor (id, block_number, block_hash, finalized_head, chain_head,"
                " updated_at) VALUES (1, -1, '', ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET finalized_head=excluded.finalized_head,"
                " chain_head=excluded.chain_head, updated_at=excluded.updated_at",
                (int(finalized_head), int(chain_head), float(updated_at)))
        self._acl_paused = False   # heartbeat = alive → clear pause

    def set_acl_paused(self, paused: bool = True) -> None:
        self._acl_paused = bool(paused)

    def advance_acl_cursor(self, *, cursor: Mapping[str, object]) -> None:
        self._acl_paused = False   # an advance = the watcher confirmed current membership → clear any pause
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO acl_cursor (id, block_number, block_hash, finalized_head,"
                " chain_head, updated_at) VALUES (1, ?, ?, ?, ?, ?)",
                (int(cursor["block_number"]), str(cursor.get("block_hash", "")),
                 int(cursor["finalized_head"]), int(cursor["chain_head"]),
                 float(cursor["updated_at"])))

    def acl_channel_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM acl_channels").fetchone()[0])

    def channel_acl(self, channel_id: int) -> Optional[dict]:
        import json as _json
        row = self._conn.execute(
            "SELECT actants, listeners FROM acl_channels WHERE channel_id = ?",
            (int(channel_id),)).fetchone()
        if not row:
            return None
        return {"actants": _json.loads(row[0]), "listeners": _json.loads(row[1])}

    def acl_channel_for_book(self, book_uuid: str) -> Optional[int]:
        row = self._conn.execute(
            "SELECT channel_id FROM acl_books WHERE book_uuid = ?", (str(book_uuid),)).fetchone()
        return int(row[0]) if row else None

    def acl_cursor(self) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT block_number, block_hash, finalized_head, chain_head, updated_at "
            "FROM acl_cursor WHERE id = 1").fetchone()
        if not row:
            return None
        cur = {"block_number": row[0], "block_hash": row[1], "finalized_head": row[2],
               "chain_head": row[3], "updated_at": row[4]}
        if getattr(self, "_acl_paused", False):
            cur["paused"] = True
        return cur

    def clear_acl(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM acl_channels")
            self._conn.execute("DELETE FROM acl_books")
            self._conn.execute("DELETE FROM acl_cursor")

    def raise_integrity_alarm(self, *, book_uuid: str, channel_id: int, root_kuri: str,
                              missing_kuri: str, kind: str, at: float) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO integrity_alarms (book_uuid, channel_id, root_kuri, missing_kuri, kind,"
                " first_seen, last_retry, retries) VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(book_uuid, missing_kuri, kind) DO UPDATE SET"
                " channel_id=excluded.channel_id, root_kuri=excluded.root_kuri,"
                " last_retry=excluded.last_retry, retries=retries + 1",
                (str(book_uuid), int(channel_id), str(root_kuri), str(missing_kuri), str(kind),
                 float(at), float(at)))

    def clear_integrity_alarms(self, book_uuid: str, kind: Optional[str] = None) -> int:
        with self._conn:
            if kind is None:
                cur = self._conn.execute("DELETE FROM integrity_alarms WHERE book_uuid = ?",
                                         (str(book_uuid),))
            else:
                cur = self._conn.execute(
                    "DELETE FROM integrity_alarms WHERE book_uuid = ? AND kind = ?",
                    (str(book_uuid), str(kind)))
            return cur.rowcount

    def integrity_alarms(self, book_uuid: Optional[str] = None) -> list[dict]:
        sql = ("SELECT book_uuid, channel_id, root_kuri, missing_kuri, kind, first_seen, last_retry,"
               " retries FROM integrity_alarms")
        args: tuple = ()
        if book_uuid is not None:
            sql += " WHERE book_uuid = ?"
            args = (str(book_uuid),)
        sql += " ORDER BY first_seen, book_uuid, missing_kuri"
        return [{"book_uuid": r[0], "channel_id": r[1], "root_kuri": r[2], "missing_kuri": r[3],
                 "kind": r[4], "first_seen": r[5], "last_retry": r[6], "retries": r[7]}
                for r in self._conn.execute(sql, args)]

    def record_serving_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                            at: float) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO book_heads (book_uuid, serving_commit_kuri, serving_root_kuri,"
                " updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(book_uuid) DO UPDATE SET serving_commit_kuri=excluded.serving_commit_kuri,"
                " serving_root_kuri=excluded.serving_root_kuri, updated_at=excluded.updated_at",
                (str(book_uuid), str(commit_kuri), str(root_kuri), float(at)))

    def record_anchored_head(self, book_uuid: str, *, commit_kuri: str, root_kuri: str,
                             block_number: Optional[int] = None, at: float = 0.0) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO book_heads (book_uuid, anchored_commit_kuri, anchored_root_kuri,"
                " anchored_block, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(book_uuid) DO UPDATE SET anchored_commit_kuri=excluded.anchored_commit_kuri,"
                " anchored_root_kuri=excluded.anchored_root_kuri,"
                " anchored_block=excluded.anchored_block, updated_at=excluded.updated_at",
                (str(book_uuid), str(commit_kuri), str(root_kuri),
                 int(block_number) if block_number is not None else None, float(at)))

    def book_heads(self, book_uuid: str) -> Optional[dict]:
        r = self._conn.execute(
            "SELECT serving_commit_kuri, serving_root_kuri, anchored_commit_kuri,"
            " anchored_root_kuri, anchored_block, updated_at FROM book_heads WHERE book_uuid = ?",
            (str(book_uuid),)).fetchone()
        if not r:
            return None
        return {"serving_commit_kuri": r[0], "serving_root_kuri": r[1],
                "anchored_commit_kuri": r[2], "anchored_root_kuri": r[3],
                "anchored_block": r[4], "updated_at": r[5]}

    def quarantine_pending_tail(self, book_uuid: str, rows: list, *, reason: str, at: float) -> int:
        new = 0
        with self._conn:
            for r in rows:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO quarantined_commits (book_uuid, commit_kuri, root_kuri,"
                    " seq, reason, quarantined_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (str(book_uuid), str(r["commit_kuri"]), str(r.get("root_kuri") or ""),
                     int(r.get("seq") or 0), str(reason), float(at)))
                new += cur.rowcount
        return new

    def quarantined_tail(self, book_uuid: str) -> list[dict]:
        cur = self._conn.execute(
            "SELECT commit_kuri, root_kuri, seq, reason, quarantined_at FROM quarantined_commits"
            " WHERE book_uuid = ? ORDER BY seq, commit_kuri", (str(book_uuid),))
        return [{"commit_kuri": r[0], "root_kuri": r[1], "seq": r[2], "reason": r[3],
                 "quarantined_at": r[4]} for r in cur]

    def bump_request_metrics(self, rows: list[dict], *, at: float) -> None:
        if not rows:
            return
        with self._conn:  # ONE transaction — the whole batched flush (design: not per request)
            for r in rows:
                cid = r["channel_id"]
                # NULL channel_id is a valid key (the fail-closed bucket). SQLite treats NULL as
                # DISTINCT in a UNIQUE index, so the composite PK does NOT collapse null-channel rows —
                # but a book only ever resolves to ONE channel (or None), so (book, class, outcome)
                # never simultaneously appears under both a real cid and NULL; the accumulate is exact.
                self._conn.execute(
                    "INSERT INTO request_metrics (channel_id, book_uuid, endpoint_class, outcome,"
                    " count, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(channel_id, book_uuid, endpoint_class, outcome) DO UPDATE SET"
                    " count = count + excluded.count, updated_at = excluded.updated_at",
                    (None if cid is None else int(cid), str(r["book_uuid"]),
                     str(r["endpoint_class"]), str(r["outcome"]), int(r["count"]), float(at)))

    def request_metrics(self) -> list[dict]:
        cur = self._conn.execute(
            "SELECT channel_id, book_uuid, endpoint_class, outcome, count, updated_at"
            " FROM request_metrics ORDER BY channel_id, book_uuid, endpoint_class, outcome")
        return [{"channel_id": r[0], "book_uuid": r[1], "endpoint_class": r[2], "outcome": r[3],
                 "count": r[4], "updated_at": r[5]} for r in cur]

    def record_refresh_stat(self, channel_id: int, book_uuid: str, *, at: float, duration_s: float,
                            paths_changed: Optional[int], outcome: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO watcher_refresh_stats (channel_id, book_uuid, last_refresh_at,"
                " last_refresh_duration_s, last_paths_changed, last_outcome, refresh_count,"
                " total_duration_s) VALUES (?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET book_uuid=excluded.book_uuid,"
                " last_refresh_at=excluded.last_refresh_at,"
                " last_refresh_duration_s=excluded.last_refresh_duration_s,"
                " last_paths_changed=excluded.last_paths_changed, last_outcome=excluded.last_outcome,"
                " refresh_count=refresh_count + 1, total_duration_s=total_duration_s + excluded.total_duration_s",
                (int(channel_id), str(book_uuid), float(at), float(duration_s),
                 None if paths_changed is None else int(paths_changed), str(outcome), float(duration_s)))

    def record_sweep_stat(self, *, at: float, duration_s: float, books_refreshed: int,
                          channels_scanned: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO watcher_sweep_stats (id, last_sweep_at, last_sweep_duration_s,"
                " books_refreshed, channels_scanned) VALUES (1, ?, ?, ?, ?)",
                (float(at), float(duration_s), int(books_refreshed), int(channels_scanned)))

    def refresh_stats(self) -> list[dict]:
        cur = self._conn.execute(
            "SELECT channel_id, book_uuid, last_refresh_at, last_refresh_duration_s, last_paths_changed,"
            " last_outcome, refresh_count, total_duration_s FROM watcher_refresh_stats ORDER BY channel_id")
        return [{"channel_id": r[0], "book_uuid": r[1], "last_refresh_at": r[2],
                 "last_refresh_duration_s": r[3], "last_paths_changed": r[4], "last_outcome": r[5],
                 "refresh_count": r[6], "total_duration_s": r[7]} for r in cur]

    def sweep_stat(self) -> Optional[dict]:
        r = self._conn.execute(
            "SELECT last_sweep_at, last_sweep_duration_s, books_refreshed, channels_scanned"
            " FROM watcher_sweep_stats WHERE id = 1").fetchone()
        if not r:
            return None
        return {"last_sweep_at": r[0], "last_sweep_duration_s": r[1], "books_refreshed": r[2],
                "channels_scanned": r[3]}

    def close(self) -> None:
        self._conn.close()
