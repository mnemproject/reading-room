"""Each identity's own DIRECTORY RECORD — the YIP-0034 identity document — read from its principal book.

YIP-0034 moved a person's name, email, addresses and projects out of the `actant` record and into ONE sealed
`identity` document in the deployment's directory databook. An ordinary seat holds no key for that book, so at
seat time the custodian also seals a COPY into the person's OWN principal book at `/identity.json`
(`content.directory_identity.PRINCIPAL_IDENTITY_PATH`), beside `/whoami.yobj`. Each identity reads its copy
with the principal-book key it already holds — exactly as `readingroom.actant` reads the 1.x `/actant.yobj`.

OLDER SEATS have no `/identity.json`: until the custodian backfills them, the `/actant.yobj` copy is what there
is, and `view()` falls back to it. When neither exists the room says so plainly.

KEPT LOCALLY, WITH ITS SOURCE, under the same rules as the actant cache: `directory-identity.json` in the
identity's folder holds the document plus where it came from and the principal book's root kuri it was read at;
a root that has not moved is not re-read; a failed read serves the last copy marked stale and writes nothing;
a missing leaf is recorded as missing. A good record is also copied into the operator vault beside the whoami,
best effort.

NOT A PERMISSION, and checked before it is shown: the document must be an identity (`/ytypes/identity/`), must
list THIS identity's address among its addresses, and must name this identity's chain (genesis) when both name
one. A document that disagrees is refused — a copy filed into the wrong book must not tell this identity it is
somebody else — and the refusal is news, so it is not papered over with the older actant copy.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from content.directory_identity import IDENTITY_YTYPE, PRINCIPAL_IDENTITY_PATH

from . import vault_copy
from .session import JoinError

CACHE_NAME = "directory-identity.json"
VAULT_NAME = vault_copy.DIRECTORY

NOTE_MISSING = "your custodian has not filed a directory record yet"
NOTE_NEITHER = NOTE_MISSING + " (no /identity.json and no /actant.yobj in your principal book)"
NOTE_FALLBACK = "an older seat — showing the actant copy; " + NOTE_MISSING


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _namespace_of(project: dict) -> dict:
    """`{"namespace": path}` when a project entry names the namespace it lives in (whoami 2.2.0, YIP-0037), else
    {} — absent is unknown, never the root, so nothing is filled in."""
    ns = project.get("namespace")
    return {"namespace": ns} if isinstance(ns, str) and ns.startswith("/") and ns != "/" else {}


def _name(doc: dict) -> Optional[str]:
    full = doc.get("full_name")
    if isinstance(full, str) and full.strip():
        return full.strip()
    parts = [doc.get(k) for k in ("first_name", "last_name")]
    joined = " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
    return joined or None


def summary(doc: Optional[dict], address: Optional[str] = None) -> Optional[dict]:
    """What the switcher, the join page and `mnem whoami` show of an identity document: the handle, the name,
    the email and whether it is confirmed, this address's own row (status, principal book) and the projects.
    `environments` mirrors `projects` in the actant summary's shape, so choosing by project works for either."""
    if not isinstance(doc, dict):
        return None
    rows = [a for a in doc.get("addresses") or [] if isinstance(a, dict)]
    mine = next((a for a in rows if address and a.get("address") == address), None) or {}
    pb = mine.get("principal_book") if isinstance(mine.get("principal_book"), dict) else {}
    emails = []
    if isinstance(doc.get("email"), str) and doc["email"].strip():
        emails.append({"email": doc["email"].strip(), "confirmed": bool(doc.get("email_confirmed"))})
    projects = []
    for p in doc.get("projects") or []:
        if isinstance(p, dict) and p.get("project_id"):
            projects.append({"project_id": str(p["project_id"]),
                             "roles": [str(r) for r in (p.get("roles") or []) if isinstance(r, str)],
                             **_namespace_of(p)})
    return {"kind": "identity", "handle": doc.get("handle"), "display_name": _name(doc),
            "first_name": doc.get("first_name"), "last_name": doc.get("last_name"),
            "address": address if mine else None, "address_status": mine.get("status"),
            "device": mine.get("device"), "addresses": len(rows),
            "genesis": doc.get("genesis"), "deployment": doc.get("deployment"),
            "principal_channel": pb.get("channel"), "principal_book": pb.get("uuid"),
            "emails": emails, "status": doc.get("status") or "active",
            "role": doc.get("role"), "title": doc.get("title"),
            "projects": projects,
            "environments": [dict(p, default=False) for p in projects],
            "updated_at": doc.get("updated_at")}


def view(directory: Optional[dict], actant: Optional[dict]) -> dict:
    """WHICH RECORD TO SHOW, given this identity's directory read and its actant read: the identity document
    when there is a good one; a REFUSED identity document as the refusal (never hidden behind the older copy);
    else the actant copy for an older seat; else the plain note that neither has been filed."""
    d, a = directory or {}, actant or {}
    if d.get("summary"):
        return {"kind": "identity", "summary": d["summary"], "stale": bool(d.get("stale")),
                **({"note": d["note"]} if d.get("stale") and d.get("note") else {})}
    if d.get("error"):
        return {"kind": None, "summary": None, "error": d["error"]}
    if a.get("summary"):
        s = dict(a["summary"], kind="actant")
        return {"kind": "actant", "summary": s, "stale": bool(a.get("stale")),
                "note": (a.get("note") if a.get("stale") else None) or NOTE_FALLBACK}
    if a.get("error"):
        return {"kind": None, "summary": None, "error": a["error"], "note": NOTE_MISSING}
    if d.get("stale") or a.get("stale"):
        return {"kind": None, "summary": None, "stale": True,
                "note": d.get("note") or a.get("note") or NOTE_MISSING}
    return {"kind": None, "summary": None, "note": NOTE_NEITHER}


class IdentityRecordCache:
    """The acting identity's `/identity.json`, read from its principal book and cached in its folder."""

    def __init__(self, books: Any):
        self.books = books

    def _path(self, archive: str) -> str:
        return os.path.join(self.books.join.workspace(archive), CACHE_NAME)

    def cached(self, archive: str) -> Optional[dict]:
        """The cache as last written, or None — a disk read only, for the switcher's rows."""
        try:
            with open(self._path(archive), encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError, JoinError):
            return None
        return c if isinstance(c, dict) else None

    def _write(self, archive: str, cache: dict, live: Any, prior: dict) -> dict:
        """Keep what was read at `live`, here and in the operator vault, beside the whoami of this seat; a record that is gone or was
        refused takes the vault's copy with it. vault_copy.py says when that is allowed; when it is not, the last copy stands."""
        record = cache.get("identity") if cache.get("available") else None
        if vault_copy.keep(self.books, archive, live, self._path(archive), cache, vault_copy.DIRECTORY, record):
            return cache
        return self._unsure(prior, cache["source"])

    @staticmethod
    def _unsure(prior: dict, source: dict) -> dict:
        return dict(prior, source=prior.get("source") or source, available=bool(prior.get("identity")), stale=True,
                    note="your principal book says something else now, and that could not be confirmed as the latest — "
                         "showing the last copy")

    def current(self, archive: str, *, now: bool = False, waits: bool = False, look: Any = None) -> dict:
        """The identity document, refreshed when the principal book's root has moved since the last read.
        Always a dict: `{available, identity?, summary?, source, root_kuri, fetched_at, stale?, note?, error?}`.
        `available` is False with no `error` when the leaf is simply not there (an older seat).

        `now`: the person waits for a change, so the index is asked now. `waits`: they do, and it was just asked. `look`: one
        live answer shared by several copies (`vault_copy.asked_once`). What the room remembers never writes: a version other than the copy's is asked about first."""
        books = self.books
        prior = self.cached(archive) or {}
        pb = books.principal_book(archive)
        if not pb:
            return dict(prior, available=bool(prior.get("identity")), stale=bool(prior),
                        note="no principal book known for this identity yet — the directory record lives there")
        source = {"book": pb["book"], "channel": pb.get("channel"), "path": PRINCIPAL_IDENTITY_PATH}
        try:
            seen = books.seen_root(archive, pb["book"], now=now)    # what the room remembers says only whether to look
        except Exception:  # noqa: BLE001 — an unreachable index leaves the copy as it was, marked stale
            seen = None
        if not seen:
            return dict(prior, source=prior.get("source") or source, available=bool(prior.get("identity")),
                        stale=True, note="the principal book's root could not be read — showing the last copy")

        def same(root: str) -> bool:
            return prior.get("root_kuri") == root and prior.get("source") == source

        def lost() -> bool:
            return bool(prior.get("available")) and vault_copy.lost(books, archive, vault_copy.DIRECTORY)

        def shown(unsure: bool) -> dict:
            return self._unsure(prior, source) if unsure else dict(prior, stale=False)
        if same(seen) and not lost():
            return shown(False)
        held = None if now or waits else vault_copy.held(books, self._path(archive), seen)
        if held is not None:
            return shown(not same(held))
        live = look() if look else vault_copy.read_live(books, archive, pb["book"])
        if live is None or live.book != pb["book"]:             # no answer, or the active identity changed meanwhile
            vault_copy.hold(books, self._path(archive), (seen,))
            return shown(not same(seen))
        live_root = live.root
        # whatever comes of it: this version is not asked about on every page (after a push of this room `seen` is ahead of the index)
        vault_copy.hold(books, self._path(archive), (seen, live_root))
        if getattr(books, "asker", None):
            books.asker.note_read(archive, pb["book"], live_root)
        if same(live_root):
            if lost():
                self._write(archive, prior, live, prior)            # the vault lost its copy: it gets it back
            return shown(False)

        cache: dict[str, Any] = {"source": source, "root_kuri": live_root, "fetched_at": _now()}
        try:
            kl, _ = books.worktree(archive, pb["book"])
            raw = kl.read_shallow(PRINCIPAL_IDENTITY_PATH, root=live_root)     # pinned to the recorded root
        except Exception as e:  # noqa: BLE001 — sorted below
            from content.navigate import NotInTree
            if not isinstance(e, NotInTree):
                # a failed read is not an absent record: serve the last copy, stale, and write nothing
                return dict(prior, source=prior.get("source") or source,
                            available=bool(prior.get("identity")), stale=True,
                            note=f"the directory record could not be read just now ({type(e).__name__}) — "
                                 "showing the last copy")
            raw = None
        if raw is None:
            cache.update(available=False, identity=None, summary=None, note=NOTE_MISSING)
            return self._write(archive, cache, live, prior)
        try:
            doc = json.loads(raw)
        except (ValueError, TypeError):
            doc = None
        problem = self._mismatch(archive, doc)
        if problem:
            cache.update(available=False, identity=None, summary=None, error=problem)
            return self._write(archive, cache, live, prior)
        cache.update(available=True, identity=doc, summary=summary(doc, self.books.join.address(archive)))
        return self._write(archive, cache, live, prior)

    def _mismatch(self, archive: str, doc: Any) -> Optional[str]:
        """Why this document cannot be this identity's, or None."""
        join = self.books.join
        if not isinstance(doc, dict) or doc.get("ytype") != IDENTITY_YTYPE:
            return f"{PRINCIPAL_IDENTITY_PATH} in the principal book is not an identity record"
        mine = join.address(archive)
        listed = [a.get("address") for a in doc.get("addresses") or [] if isinstance(a, dict)]
        if not mine or mine not in listed:
            return (f"the directory record in the principal book (handle {doc.get('handle')!r}) does not list "
                    "this identity's address — refused")
        genesis = join.join_response(archive).get("genesis")
        if genesis and doc.get("genesis") and doc["genesis"] != genesis:
            return "the directory record names another chain (genesis) than this identity's — refused"
        return None


def whoami_summary(whoami: Optional[dict]) -> Optional[dict]:
    """What is shown of a `/whoami.yobj`: whose it is, its principal book, and the projects + roles it seats."""
    if not isinstance(whoami, dict):
        return None
    pb = whoami.get("principal_book") if isinstance(whoami.get("principal_book"), dict) else {}
    projects = []
    for p in whoami.get("projects") or []:
        if isinstance(p, dict) and p.get("project_id"):
            projects.append({"project_id": str(p["project_id"]),
                             "roles": [str(r) for r in (p.get("roles") or []) if isinstance(r, str)],
                             **_namespace_of(p)})
    return {"address": whoami.get("operator_address"),
            "principal_book": pb.get("uuid") or pb.get("book"), "principal_channel": pb.get("channel"),
            "projects": projects, "seated_at": whoami.get("seated_at"), "updated_at": whoami.get("updated_at")}


def records(books: Any, archive: str) -> dict:
    """Everything the principal book says about who this identity is, read as the acting identity: the
    `/whoami.yobj` (read live), the YIP-0034 `/identity.json`, the 1.x `/actant.yobj`, and which record to show.
    What the join page's "Registered" step and `mnem whoami` print."""
    from .actant import ActantCache
    look = vault_copy.asked_once(books, archive)
    actant = ActantCache(books).current(archive, now=True, look=look)         # the page waits for the custodian to file it
    directory = IdentityRecordCache(books).current(archive, waits=True, look=look)        # read by the same question
    try:
        live = books.live_whoami(archive)
    except Exception:  # noqa: BLE001 — an unreadable whoami is reported as absent, never a 500
        live = None
    whoami = whoami_summary(live[0]) if live else None
    return {"archive": archive,
            "whoami": {"present": whoami is not None, "summary": whoami},
            "directory": directory, "actant": actant, "record": view(directory, actant)}
