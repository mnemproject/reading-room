"""The room page (docs/lists-and-feeds-build-plan.md §2, §5, PR L2): the principal book shown as LISTS.

    /room/<archive>                         the page
    GET  /api/archives/<archive>/room       every list: stored (L1's markers) and derived
    GET  /api/archives/<archive>/room/starred
    POST /api/archives/<archive>/room/star  book=<uuid> on=1|0   (stages; pushing is /approve)

STORED lists are the `list.yobj` markers `ListService.find` discovers. DERIVED lists hold no records and are
computed from what the home page already reads, ONCE each per request, so the room page costs no chain read the
home page does not already make:

  * all books   ← `BookService.holdings` (home's `/holdings`)
  * projects    ← `holdings["projects"]` from THAT SAME holdings answer — what home's Projects section draws. Not
                  the namespace tree: since NS4 that is read from the chain, a read home does not make.
  * my broadcasts ← the stored my-feed markers (already read for the stored lists) × the books in holdings that
                  I write. No my-feed exists before L4, so today this is the empty list, said as "none yet".
  * inbox       ← `MailboxService.inbox` (the read home's `/mailbox/apply` makes), with its unread count

STARRED BOOKS are a keyed stored list (§3), FLAT (owner's decision, 7 Dec): one record per book at
`/lists/starred/<key>.yobj`, where `key` is 16 hex of sha256("<genesis>/<channel>") — a pure function of the book,
so starring the same book twice is the same path. A person stars tens to hundreds of books, so one folder holds
them; sharding can be added if someone passes ~1 000 stars (a move of the existing records). The record
is the book-local type `room_star` (readingroom/types/room_star.ytype), filed into `/.ytypes/` like `room_list`.
"""
from __future__ import annotations

import hashlib
import re
import uuid as _uuid
from typing import Callable, Optional
from urllib.parse import quote

from .books import BookService
from .browse import BrowseService
from .lists import ListService, _now
from .session import JoinError
from .staging import StagingService

STAR_TYPE_NAME = "room_star"
STAR_YTYPE = f"/ytypes/{STAR_TYPE_NAME}/"
STARRED_FOLDER = "/lists/starred/"
STARRED_MARKER = STARRED_FOLDER + "list.yobj"
_STAR_PATH_RE = re.compile(r"^/lists/starred/[0-9a-f]{16}\.yobj$")
_GENESIS_RE = re.compile(r"^0x[0-9a-f]{64}$")
WRITER_ROLES = ("operator", "actant", "writer")


def star_key(genesis: str, channel: int) -> str:
    return hashlib.sha256(f"{genesis}/{int(channel)}".encode()).hexdigest()[:16]


def star_path(genesis: str, channel: int) -> str:
    key = star_key(genesis, channel)
    return f"{STARRED_FOLDER}{key}.yobj"


def book_uri(genesis: str, channel: int) -> str:
    """The book's own metarium:// URI: its root on (genesis, channel)."""
    return f"metarium://{genesis}/{int(channel)}/"


def _uri_coords(uri: str) -> Optional[tuple]:
    """(genesis, channel) out of `metarium://<genesis>/<channel>/…`, or None."""
    if not isinstance(uri, str) or not uri.startswith("metarium://"):
        return None
    bits = uri[len("metarium://"):].split("#", 1)[0].split("?", 1)[0].split("/")
    if len(bits) < 2 or not bits[1].isdigit():
        return None
    return bits[0], int(bits[1])


def _q(s: str) -> str:
    return quote(str(s), safe="")


def browse_folder_href(archive: str, book: str, folder: str) -> str:
    return f"/browse/{_q(archive)}/{_q(book)}?folder={quote(folder, safe='/')}"


def _type_doc():
    from .bookmark import type_doc
    return type_doc(STAR_TYPE_NAME)


class RoomService:
    def __init__(self, books: BookService, browse: BrowseService, staging: StagingService, lists: ListService,
                 inbox: Callable[[str], dict], namespaces: Optional[Callable[[], object]] = None):
        self.books = books
        self.browse = browse
        self.staging = staging
        self.lists = lists
        self._inbox = inbox            # MailboxService.inbox: the read home's /mailbox/apply makes
        self._namespaces = namespaces or (lambda: None)   # the NamespaceService, for a star on a namespace

    # ------------------------------------------------------------------ coordinates
    def _genesis(self, archive: str) -> str:
        g = (self.books.join.join_response(archive) or {}).get("genesis")
        if not isinstance(g, str) or not _GENESIS_RE.fullmatch(g):
            raise JoinError(f"{archive}: the chain's genesis is not known here, so a book cannot be named by "
                            "its metarium:// URI")
        return g

    def _book_row(self, archive: str, book: str) -> dict:
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        if row is None:
            raise JoinError(f"{book} is not a book this identity holds in {archive}")
        if row.get("channel") is None:
            raise JoinError(f"{book} has no channel recorded here, so it has no metarium:// URI to star")
        return row

    # ------------------------------------------------------------------ star / un-star (stage only)
    def star(self, archive: str, book: str, on: bool = True) -> dict:
        """Star (or un-star) one book: STAGES one record in the principal book (or its delete). The first star
        also stages the `/lists/starred/` marker (role starred, view cards) and the type docs it needs, in the
        same batch and before the record. Nothing is pushed: that is /approve, on the person's word."""
        row = self._book_row(archive, book)
        return self._star_channel(archive, int(row["channel"]), on, label=(row.get("label") or book)[:80],
                                  book_uuid=book)

    def star_namespace(self, archive: str, path: str, on: bool = True) -> dict:
        """Star (or un-star) a NAMESPACE: the same one record at `/lists/starred/<key>.yobj`, keyed by the namespace's
        channel (a namespace is a channel, so the key is the book's rule unchanged; no new path). Stages only.
        Refuses a path whose channel the room does not know: it has no key to file a star under."""
        svc = self._namespaces()
        if svc is None:
            raise JoinError("this room has no namespace reader, so a namespace cannot be starred")
        from .namespaces import NamespaceError, normalize
        try:
            path = normalize(path)
            ns = svc.get(archive, path) if path != "/" else None
        except NamespaceError as e:
            raise JoinError(str(e)) from e
        ch = (ns or {}).get("channel")
        if not isinstance(ch, int) or isinstance(ch, bool) or ch < 1:
            raise JoinError(f"{path} has no channel known here, so it cannot be starred")
        return self._star_channel(archive, ch, on, label=path[:80], book_uuid=None, namespace=path)

    def _star_channel(self, archive: str, channel: int, on: bool, *, label: str, book_uuid: Optional[str],
                      namespace: Optional[str] = None) -> dict:
        pb = self.lists.resolve_book(archive)
        genesis = self._genesis(archive)
        path = star_path(genesis, channel)
        uri = book_uri(genesis, channel)
        book = book_uuid
        noun = "namespace" if namespace else "book"
        with self.staging.stage_lock(archive, pb):
            kl, _ = self.staging._kl(archive, pb)
            took_back: list = []
            if on and any(a.path == path and a.kind != "add" for a in kl.pending_log.actions):
                # un-starred in THIS batch: star again = take the staged delete back (the pushed star stays)
                self.staging.unstage(archive, pb, path)
                took_back = [path]
            try:
                existing = self.lists._read_marker(archive, pb, path)  # a failed read refuses, never "absent"
            except JoinError:
                if took_back:
                    # the refusal says nothing was staged — so the batch must be as it was: the delete goes back
                    self.staging.delete(archive, pb, path)
                raise
            if on:
                if existing is not None:
                    out = {"starred": True, "path": path, "book": book, "uri": uri, "staged": []}
                    return {**out, "unstaged": took_back} if took_back else {**out, "already": True}
                rec = {"ytype": STAR_YTYPE, "ytype_label": "Starred book", "ytype_version": "1.0.0",
                       "name": star_key(genesis, channel), "label": label,
                       "description": f"starred {noun} {label!r} ({uri})",
                       "uuid": str(_uuid.uuid4()), "graph": [],
                       "book": uri, "starred_at": _now()}
                if namespace:
                    rec.update(kind="namespace", namespace=namespace)
                else:
                    rec["book_uuid"] = book
                staged: list = []
                try:
                    if self.lists._read_marker(archive, pb, STARRED_MARKER) is None:
                        made = self.lists.create(archive, pb, STARRED_FOLDER, "starred", role="starred",
                                                 view="cards")
                        staged += [p for p in (made.get("type_doc_staged"), made.get("path")) if p]
                    from .card import ensure_local_type
                    typed = ensure_local_type(self.staging, archive, pb, STAR_TYPE_NAME, _type_doc())
                    if typed:
                        staged.append(typed)
                    self.staging.edit_record(archive, pb, path, rec)
                    staged.append(path)
                except Exception:
                    for p in reversed(staged):           # a refusal leaves nothing of this star in the batch
                        self.staging.unstage(archive, pb, p)
                    raise
                return {"starred": True, "path": path, "book": book, "uri": uri, "staged": staged}
            # un-star
            if existing is None:
                return {"starred": False, "path": path, "book": book, "uri": uri, "staged": [], "already": True}
            if any(a.path == path and a.kind == "add" for a in kl.pending_log.actions):
                # starred in THIS batch: take the staged add back; a delete is staged only for a pushed star
                self.staging.unstage(archive, pb, path)
                try:
                    pushed = self.lists._read_marker(archive, pb, path)
                except JoinError:
                    # the refusal says nothing was staged — so the batch must be as it was: the add goes back
                    self.staging.edit_record(archive, pb, path, existing)
                    raise
                if pushed is None:
                    return {"starred": False, "path": path, "book": book, "uri": uri, "staged": [],
                            "unstaged": [path]}
            self.staging.delete(archive, pb, path)
            return {"starred": False, "path": path, "book": book, "uri": uri, "staged": [path], "deleted": path}

    # ------------------------------------------------------------------ the starred set (read)
    def _star_summary(self, archive: str, path: str, rec: dict, held: dict, staged: bool = False) -> dict:
        uri = rec.get("book") or ""
        coords = _uri_coords(uri)
        uuid = rec.get("book_uuid")
        if rec.get("kind") == "namespace":
            nsp = rec.get("namespace") if isinstance(rec.get("namespace"), str) else None
            out = {"path": path, "label": rec.get("label") or uri, "uri": uri, "book_uuid": None, "kind": "namespace",
                   "namespace": nsp, "channel": coords[1] if coords else None, "starred_at": rec.get("starred_at"),
                   "href": f"/n/{_q(archive)}" + "".join("/" + _q(x) for x in nsp.split("/") if x)
                   + ("/" if nsp == "/design" else "") if nsp else None}
            if staged:
                out["staged"] = True
            return out
        if uuid not in held and coords:
            uuid = next((u for u, b in held.items() if str(b.get("channel")) == str(coords[1])), None)
        out = {"path": path, "label": rec.get("label") or uri, "uri": uri, "book_uuid": uuid,
               "starred_at": rec.get("starred_at"), "channel": coords[1] if coords else None,
               "href": f"/browse/{_q(archive)}/{_q(uuid)}" if uuid in held else None}
        if staged:
            out["staged"] = True
        return out

    def starred(self, archive: str, book: Optional[str] = None, listings: Optional[dict] = None) -> dict:
        """The starred set as the next push would land it: ONE listing of `/lists/starred/` (shared with find()
        through `listings`; a listing that fails REFUSES — unknown is not "no stars"), the star records in it read
        in one batch (one that cannot be read is an `error` row, not dropped), then the pending log overlaid (a
        staged star is there, `staged: true`; a staged delete is gone). Folders and files under `/lists/starred/`
        that are not `<16 hex>.yobj` are never read as stars.

        COST: 1 listing (pages of 500) + one batched record read, whatever the number of stars."""
        pb = self.lists.resolve_book(archive, book)
        held = {b["uuid"]: b for b in self.books.books(archive)}
        items: dict = {}
        leaves: list = []
        top = self.lists._listing(archive, pb, STARRED_FOLDER, listings)
        marker = any(not e.get("is_folder") and e.get("path") == STARRED_MARKER for e in top)
        for e in top:
            p = e.get("path") or ""
            if not e.get("is_folder") and _STAR_PATH_RE.fullmatch(p):
                leaves.append((p, e.get("kuri")))
        # the records in ONE batch read (BrowseService.read_records); a leaf the batch did not serve, or one the
        # listing gave no kuri for, is read singly. A record that cannot be read is an `error` row, never dropped.
        kuris = [k for _, k in leaves if k]
        batch = self.browse.read_records(archive, pb, kuris) if kuris else {"records": {}, "errors": {}}
        for lp, k in leaves:
            rec = (batch.get("records") or {}).get(k) if k else None
            if rec is None:
                try:
                    rec = self.browse.read_record(archive, pb, lp, k)
                except JoinError as err:
                    items[lp] = {"path": lp, "error": str(err)}
                    continue
            if isinstance(rec, dict) and rec.get("ytype") == STAR_YTYPE:
                items[lp] = self._star_summary(archive, lp, rec, held)
        kl, _ = self.staging._kl(archive, pb)
        last: dict = {}
        for a in kl.pending_log.actions:
            if _STAR_PATH_RE.fullmatch(a.path) or a.path == STARRED_MARKER:
                last[a.path] = a.kind
        for path, kind in last.items():
            if path == STARRED_MARKER:
                marker = kind == "add"
                continue
            if kind != "add":
                items.pop(path, None)
                continue
            try:
                rec = self.staging.current_record(archive, pb, path)
            except JoinError as err:
                items[path] = {"path": path, "error": str(err), "staged": True}
                continue
            if rec.get("ytype") == STAR_YTYPE:
                items[path] = self._star_summary(archive, path, rec, held, staged=True)
            else:
                items.pop(path, None)
        return {"book": pb, "folder": STARRED_FOLDER, "marker": marker,
                "items": sorted(items.values(), key=lambda x: (str(x.get("label") or "").lower(), x["path"]))}

    def starred_channels(self, archive: str) -> Optional[frozenset]:
        """The channels the person starred (books and namespaces alike), as the next push would land them, or None
        when the set cannot be read or a star record in it could not be: unknown is not "no stars", so the home
        sorts on nothing rather than on a guess."""
        try:
            items = self.starred(archive)["items"]
        except (JoinError, ValueError):
            return None
        if any(i.get("error") for i in items):
            return None
        return frozenset(i["channel"] for i in items if isinstance(i.get("channel"), int))

    def is_starred(self, archive: str, book: str) -> dict:
        """ONE book's star, as the next push would land it: one read of its star path (the pending log first).
        A failed read refuses (JoinError) — the caller shows "unknown", never "not starred"."""
        pb = self.lists.resolve_book(archive)
        row = self._book_row(archive, book)
        path = star_path(self._genesis(archive), int(row["channel"]))
        rec = self.lists._read_marker(archive, pb, path)
        return {"book": book, "path": path, "starred": rec is not None and rec.get("ytype") == STAR_YTYPE}

    # ------------------------------------------------------------------ derived lists
    def derived(self, archive: str, stored: list, starred_uuids: Optional[frozenset] = frozenset(),
                stored_error: Optional[str] = None) -> list:
        """The four derived lists, from ONE holdings read and ONE inbox read (what home already makes) plus the
        stored markers the caller already read. Nothing here lists a folder or reads a record."""
        a = _q(archive)
        out: list = []
        holdings, h_err = None, None
        try:
            holdings = self.books.holdings(archive)
        except JoinError as e:
            h_err = str(e)

        # 1. all books
        books: dict = {}
        if holdings is not None:
            for p in holdings.get("projects") or []:
                for b in p.get("books") or []:
                    books.setdefault(b.get("uuid"), b)
            for g in holdings.get("ungrouped") or []:
                for b in g.get("books") or []:
                    books.setdefault(b.get("uuid"), b)
        rows = [{"label": b.get("label") or u, "uuid": u, "channel": b.get("channel"),
                 "has_key": bool(b.get("has_key")), "role": b.get("role"), "starred": (u in starred_uuids) if starred_uuids is not None else None,
                 "href": f"/browse/{a}/{_q(u)}"}
                for u, b in books.items() if u]
        rows.sort(key=lambda r: str(r["label"]).lower())
        out.append(self._derived("books", "All books", "table", f"/?archive={a}", rows, h_err,
                                 empty="no books held here yet"))

        # 2. projects: the projects holdings names — the SAME answer, the same groups home's Projects section draws.
        # A slot a curated share made (`from_share`) is the room knowing a book's project, not a seat: shown, marked.
        ns_rows = []
        if holdings is not None:
            for p in holdings.get("projects") or []:
                pid = p.get("project_id")
                if not isinstance(pid, str) or not pid:
                    continue
                ns_rows.append({"label": pid, "project_id": pid, "roles": list(p.get("roles") or []),
                                "books": len(p.get("books") or []), "member": not p.get("from_share"),
                                "href": f"/?archive={a}"})
        out.append(self._derived("projects", "Projects", "cards", f"/n/{a}", ns_rows, h_err,
                                 empty="you are on no projects yet"))

        # 3. my broadcasts: books I write that a stored my-feed marker names as its source
        bc_rows, bc_err = [], h_err
        # my broadcasts come from the stored my-feed markers: when those could not ALL be read, the answer is
        # unknown — an error card, never "none yet"
        unread_markers = [x.get("folder") for x in stored if x.get("error")]
        if stored_error:
            bc_err = bc_err or f"your lists could not be read: {stored_error}"
        elif unread_markers:
            bc_err = bc_err or ("a list marker could not be read, so whether it is a my-feed is unknown: "
                                + ", ".join(str(f) for f in unread_markers[:3]))
        feeds = [x for x in stored if x.get("role") == "my-feed" and x.get("source") and not x.get("error")]
        if holdings is not None and feeds and not bc_err:
            try:
                genesis = self._genesis(archive)
            except JoinError as e:
                genesis, bc_err = None, str(e)
            for f in feeds:
                coords = _uri_coords(f["source"])
                if not coords or coords[0] != genesis:
                    continue
                for u, b in books.items():
                    if str(b.get("channel")) == str(coords[1]) and b.get("role") in WRITER_ROLES:
                        bc_rows.append({"label": f.get("label") or b.get("label") or u, "uuid": u,
                                        "source": f["source"], "href": f"/browse/{a}/{_q(u)}"})
        out.append(self._derived("broadcasts", "My broadcasts", "feed", f"/feed/{a}", bc_rows, bc_err,
                                 empty="none yet: a feed of your own arrives with my-feed"))

        # 4. inbox, with the mailbox's own unread count
        try:
            box = self._inbox(archive)
            count, unread = box.get("count") or 0, box.get("unread") or 0
            card = {"key": "inbox", "kind": "derived", "label": "Inbox", "view": "inbox", "href": f"/mailbox/{a}",
                    "count": count, "unread": unread, "incomplete": bool(box.get("incomplete")), "items": []}
            if box.get("incomplete"):
                # a lane could not be listed: the counts are a LOWER BOUND, and zero is not "empty"
                why = "; ".join(str(x) for x in (box.get("listing_errors") or [])[:2]) or "a lane could not be listed"
                if count:
                    card.update(state="partial", at_least=True,
                                note=f"at least {count} (at least {unread} unread) — the read was incomplete: {why}")
                else:
                    card.update(state="error", count=None, unread=None,
                                error=f"the mailbox could not be read completely: {why}")
            else:
                card.update(state="ok" if count else "none-yet", empty="nothing in your mailbox yet")
            out.append(card)
        except JoinError as e:
            out.append({"key": "inbox", "kind": "derived", "label": "Inbox", "view": "inbox",
                        "href": f"/mailbox/{a}", "count": None, "unread": None, "items": [],
                        "state": "error", "error": str(e)})
        return out

    @staticmethod
    def _derived(key: str, label: str, view: str, href: str, rows: list, err: Optional[str], *, empty: str) -> dict:
        if err:
            return {"key": key, "kind": "derived", "label": label, "view": view, "href": href, "count": None,
                    "items": [], "state": "error", "error": err}
        return {"key": key, "kind": "derived", "label": label, "view": view, "href": href, "count": len(rows),
                "items": rows, "state": "ok" if rows else "none-yet", "empty": empty}

    # ------------------------------------------------------------------ the page
    def page(self, archive: str) -> dict:
        a = _q(archive)
        try:
            pb = self.lists.resolve_book(archive)
        except JoinError as e:
            pb, pb_err = None, str(e)
        else:
            pb_err = None
        listings: dict = {}            # one listing per folder for the whole page (find + starred share it)
        stored: list = []
        stored_err = pb_err
        if pb:
            try:
                stored = self.lists.find(archive, pb, listings=listings)
            except JoinError as e:
                stored_err = str(e)
        starred, starred_err = None, pb_err
        if pb:
            try:
                starred = self.starred(archive, pb, listings=listings)
            except JoinError as e:
                starred_err = str(e)

        lists: list = []
        for x in stored:
            if x.get("folder") == STARRED_FOLDER:
                continue                      # drawn below, with its members
            entry = {"key": "list:" + x["folder"], "kind": "stored", "folder": x["folder"],
                     "label": x.get("label") or x["folder"], "role": x.get("role"), "view": x.get("view"),
                     "href": browse_folder_href(archive, pb, x["folder"]), "staged": bool(x.get("staged"))}
            if x.get("item_ytype"):               # a timeline opens in its own view (readingroom/timelines.py)
                from .timelines import view_href
                entry.update(item_ytype=x["item_ytype"], href=view_href(archive, pb, x["folder"]))
            if x.get("error"):
                entry.update(state="error", error=x["error"], label=x["folder"])
            lists.append(entry)
        star_entry = {"key": "starred", "kind": "stored", "folder": STARRED_FOLDER, "label": "Starred",
                      "role": "starred", "view": "cards", "items": [],
                      "href": browse_folder_href(archive, pb, STARRED_FOLDER) if pb else f"/?archive={a}"}
        if starred_err:
            star_entry.update(state="error", error=starred_err, count=None)
        else:
            star_entry.update(items=starred["items"], count=len(starred["items"]), marker=starred["marker"],
                              state="ok" if starred["items"] else "none-yet",
                              empty="none yet: star a book with ☆ on its row at home")
        # None = unknown (the starred read failed, or a star record could not be read): no book is marked either way
        starred_uuids = None if (starred is None or any(i.get("error") for i in starred["items"])) else \
            frozenset(i.get("book_uuid") for i in starred["items"] if i.get("book_uuid"))
        derived = self.derived(archive, stored, starred_uuids, stored_error=stored_err)
        return {"archive": archive, "book": pb, "stored_error": stored_err,
                "lists": [star_entry] + lists, "derived": derived, "timeline_start": bool(pb),
                "review": f"/review/{a}/{_q(pb)}" if pb else None}
