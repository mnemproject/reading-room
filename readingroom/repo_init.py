"""Make an existing book a kilai repo (a code book), the way the seats work: a PLAN, then a RUN on the person's yes.

A book is shown as a code book only when it carries `/repo/meta/repo.yobj` (readingroom/code.py). The archivist makes
one with two acts, `Stack.vcs_init` and then `Stack.vcs_commit` on `main`, and `vcs_commit` snapshots
`/worktrees/main/`, NOT the book's root. A book whose files were pushed as ordinary files (`/src/a.py`, not
`/worktrees/main/src/a.py`) would therefore commit an EMPTY tree. So the plan has a third, first step when it finds that:

  import  GRAFT the book's existing content leaves under `/worktrees/main/<path>` with `TreeBook.apply_leaves`: the
          same leaf yObjs (same content kuris, same ytypes and entry facts), recorded at a second path. Nothing is
          unsealed, re-sealed or re-uploaded, and NO new leaf arikuri is filed (the content is already anchored: this
          is how the archivist materialises a branch worktree, and docs/kilai-git-protocol.md section 14 step 2).
          ONE signed commit extrinsic anchors the new root (`anchor_book`, no `leaf_kuris`). A failed anchor that never
          reached the chain leaves nothing there (only an unanchored in-memory tree, which the next read of the chain
          drops); but an anchor that RAISED may have been submitted first (a relay timeout), so its outcome is reported
          as UNKNOWN and a fresh plan reads the chain. The originals are NOT removed (nothing is deleted from the
          book; the old paths stay readable), so the book carries each file at two paths until the person tidies the
          old ones. The worktree mirrors the tree 1:1, so no folder gets more entries than its original has.

Signed chain extrinsics, so the sheet can say it: import = 1 (the anchor); vcs_init = the lock, the book-local types and
the repo singleton as arikuris, and the op commit (about ten); vcs_commit = the commit and ref arikuris and the op commit
(a few). Each is a separate act, checked against the chain before it runs. Every act is signed with the acting identity's key and nothing else: the signer comes from `BookService._stacks_for`
(`JoinService.keys()` inside it), never read here. `plan` signs nothing. `run` takes the sheet's digest, finds the book
as it is NOW, and signs nothing if it moved. Each act is checked against the chain before it is run, so a run that died
between two acts is finished by the next one and a run on a finished repo anchors nothing.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import threading
import time
from typing import Any, Optional

from .session import JoinError, _call
from .target import fingerprint as target_fp

REPO_LAYOUT_DIRS = "/repo/ or /worktrees/"
REPO_META = "/repo/meta/repo.yobj"
MAIN_REF = "/repo/refs/heads/main.yobj"
WORKTREE = "/worktrees/main"
VCS_REPO_YTYPE = "/ytypes/vcs_repo/"
TYPES_DIR = "/.ytypes/"
DEFAULT_MESSAGE = "Initial commit"
PLAN_TTL = 30 * 60
DIGEST_FIELDS = ("archive", "genesis", "channel", "book", "address", "root", "acts", "message", "import_paths", "refused_paths", "foreign_meta")


def _after_checks(count: int) -> list:
    """What the person runs after a landed run (also in docs/repo-init.md)."""
    return [
        f"import_count on the run's sheet = {count}: the commit's tree must hold the same number of leaves",
        "GET …/books/<book>/head shows a NEW root",
        f"{REPO_META} has ytype {VCS_REPO_YTYPE} and default_branch main",
        f"{MAIN_REF} has a commit_kuri whose commit has parents=[] and generation 1",
        "GET …/code/meta says is_codebook true; GET …/code/tree?refish=main matches the book's top-level entries",
        "check out main and compare a sha256 manifest of (path, bytes) against the original files, on a CASE-SENSITIVE "
        "filesystem (macOS collapses Case.txt / case.txt and NFC / NFD names, so a manifest taken there can hide a loss)",
    ]


def _is_relay(mb: Any) -> bool:
    """True when this chain client is the node-less relay one, which cannot list a channel's seats."""
    from mnembook.relay_client import RelayMnembook
    return isinstance(mb, RelayMnembook)


SEAT_UNREAD = ("the seat was not read: this archive's chain door is the relay, which serves no seat list. The chain refuses "
               "the first act if this identity holds no actant seat on the channel")


class RepoInitError(JoinError):
    """Refused before anything was signed (nothing moved)."""


class RepoInitPartial(RepoInitError):
    """An act failed. `done` names the acts that LANDED before it (they stay on the chain)."""

    def __init__(self, done: list, why: str, *, unknown: Optional[str] = None) -> None:
        self.done = list(done)
        self.unknown = unknown
        if unknown:
            # the act that raised may have reached the chain (a relay timeout AFTER the submit): its outcome is not known
            msg = (f"{why}. Landed before it failed: {', '.join(self.done) or 'nothing'}. The outcome of {unknown} is "
                   "UNKNOWN (it may have reached the chain before the error). A fresh plan reads the chain and shows "
                   "what is still to do; only that is signed.")
        else:
            msg = (f"{why}. Landed before it failed: {', '.join(self.done) or 'nothing'}. Plan and run again: "
                   "only the acts still to do are signed.")
        super().__init__(msg)


class RepoInitStale(RepoInitError):
    """The sheet is not what the book is now, or the confirmed target is not its target (HTTP 409)."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def digest_of(sheet: dict) -> str:
    body = {k: sheet.get(k) for k in DIGEST_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _importable(path: str) -> bool:
    """A content leaf the import carries: everything except the book's own type folder (`/.ytypes/`, EXACTLY: a user file
    such as `/.yarnrc.yml` or `/.yamllint` is content and is carried). The caller sorts out `/repo/` and `/worktrees/`
    first (kilai's own layout, or a collision with it)."""
    return not path.startswith(TYPES_DIR)


def _in_layout(path: str) -> bool:
    return path.startswith("/repo/") or path.startswith("/worktrees/")


def _collides_exactly(path: str) -> bool:
    """A root FILE named exactly `/repo`, `/worktrees` or `/.ytypes` would sit beside the folder of that name `vcs_init` writes
    (and hide your file in the folder view)."""
    return path in ("/repo", "/worktrees", "/.ytypes")


class RepoInitService:
    def __init__(self, books: Any, staging: Any = None, *, clock=_now) -> None:
        self.books = books
        self.staging = staging
        self._clock = clock
        self._plans: dict = {}
        self._guard = threading.Lock()
        self._book_locks: dict = {}

    # ------------------------------------------------------------------ the book as it is now

    def _lock(self, archive: str, book: str) -> threading.Lock:
        with self._guard:
            return self._book_locks.setdefault((archive, book), threading.Lock())

    @contextlib.contextmanager
    def _open(self, archive: str, book: str):
        """`_state` over a THROWAWAY dep_dir (the shape history and the feed use): the staging clone of this book shares
        `worktrees/<book>` and its origin-index.db with any Stack built without one, so a graft loaded or anchored here
        would be visible in the staging copy if the import halted. Removed afterwards, also on error."""
        dep_dir = self.books._fresh_dep_dir(archive, "repoinit-")  # noqa: SLF001
        try:
            yield self._state(archive, book, dep_dir)
        finally:
            shutil.rmtree(dep_dir, ignore_errors=True)

    def _state(self, archive: str, book: str, dep_dir: Optional[str] = None) -> dict:
        """Everything a plan or a run decides from, read off the chain and the book's own tree (never the index, which
        lags). Signs nothing."""
        join = self.books.join
        ident = join.active_identity(archive)
        address = join.address(archive) if ident else None
        if not ident or not address:
            raise RepoInitError(f"{archive}: no identity acts here yet: join first. Nothing was done.")
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        if row is None:
            raise RepoInitError(f"{archive}: no book {book!r} is offered here. Nothing was done.")
        channel = row.get("channel")
        if not isinstance(channel, int):
            raise RepoInitError(f"{archive}: the room has no channel for book {book}: register keys first. "
                                "Nothing was done.")
        if not row.get("has_key"):
            raise RepoInitError(f"{archive}: this room holds no key for book {book}: it can be named, not "
                                "written. Nothing was done.")
        origin, _local, key, signer = _call(self.books._stacks_for, archive, book, channel, dep_dir)  # noqa: SLF001
        signer_addr = str(getattr(signer, "ss58_address", None) or signer)
        if signer_addr != address:
            raise RepoInitError(f"{archive}: the signing key ({signer_addr}) is not the acting identity's address "
                                f"({address}). Nothing was done.")
        if not key:
            raise RepoInitError(f"{archive}: the book key for {book} is not in the keyring. Nothing was done.")
        mb = origin.mnembook
        # THE RELAY SERVES NO SEAT LIST (mnem_core `_NoNode`): an own-chain archive whose node is private is reached
        # only through it. There the seat is UNREAD (None), never "not seated": the sheet says so, and the chain itself
        # refuses the first act of an identity with no seat. Every other door still reads it, and a failed read refuses.
        try:
            actants = None if _is_relay(mb) else set(mb.channel_actants(channel))
            root = mb.channel_custodian_metadata(channel) or ""
        except Exception as e:  # noqa: BLE001
            raise RepoInitError(f"{archive}: the chain could not be read for channel {channel} "
                                f"({type(e).__name__}: {e}). Nothing was done.") from e
        if actants is not None and address not in actants:
            raise RepoInitError(f"{archive}: {address} holds no actant seat on channel {channel}, so it cannot "
                                "write to this book. Ask the custodian for write access. Nothing was done.")
        from content import navigate
        tb = origin._book(book, channel)  # noqa: SLF001 — the cached TreeBook, as the archivist's own fork reads it
        has_meta = has_ref = False
        foreign_meta = None
        refused: list = []
        worktree_files = 0
        worktree_paths: set = set()
        flat: list = []
        sizes: dict = {}
        if root:
            tb.load(root)
            has_ref = navigate.classify(tb.store, root, MAIN_REF)[0] == "leaf"
            meta_leaf = navigate.classify(tb.store, root, REPO_META)[0] == "leaf"
            entries = list(navigate.walk_leaf_entries(tb.store, root))
            meta_ytype = next((yt for path, _l, yt, _sz in entries if path == REPO_META), None)
            if meta_leaf:
                body_ok = meta_ytype == VCS_REPO_YTYPE and self._meta_body_ok(tb.store, root)
                if body_ok:
                    has_meta = True
                else:
                    foreign_meta = (meta_ytype or "(none)") if meta_ytype != VCS_REPO_YTYPE else \
                        f"{VCS_REPO_YTYPE} but the record's body is not a vcs_repo record"
            for path, _leaf, _yt, size in entries:
                if path.startswith(WORKTREE + "/"):
                    worktree_files += 1
                    worktree_paths.add(path[len(WORKTREE):])
                elif _collides_exactly(path):
                    refused.append(path)
                elif _in_layout(path):
                    # kilai's own layout once the repo exists; before that a user path that would collide with it
                    if not has_meta:
                        refused.append(path)
                elif _importable(path):
                    flat.append(path)
                    sizes[path] = int(size or 0)
        return {"identity": ident, "address": address, "row": row, "channel": channel, "origin": origin, "key": key,
                "signer": signer, "seat_checked": actants is not None, "root": root, "book_tree": tb, "has_meta": has_meta, "has_ref": has_ref,
                "foreign_meta": foreign_meta, "refused": sorted(refused), "worktree_files": worktree_files, "flat": sorted(flat), "sizes": sizes,
                "unmirrored": sorted(p for p in flat if p not in worktree_paths)}

    @staticmethod
    def _meta_body_ok(store: Any, root: str) -> bool:
        """The leaf at /repo/meta/repo.yobj is cleartext JSON naming ytype /ytypes/vcs_repo/ and a default branch."""
        try:
            from content import navigate
            _k, kuri, _h = navigate.classify(store, root, REPO_META)
            rec = json.loads(bytes(store.get(kuri)).decode("utf-8"))
        except Exception:  # noqa: BLE001 — unreadable, not UTF-8, not JSON: not a record
            return False
        return (isinstance(rec, dict) and rec.get("ytype") == VCS_REPO_YTYPE
                and isinstance(rec.get("default_branch"), str) and bool(rec["default_branch"]))

    def _acts(self, st: dict, message: str) -> tuple:
        """The acts still to do, in order, and what the import would carry."""
        acts: list = []
        import_paths: list = []
        if not st["has_ref"] and st["worktree_files"] == 0 and st["flat"]:
            import_paths = st["flat"]
            acts.append(f"import: graft {len(import_paths)} existing file(s) under {WORKTREE}/ (ONE signed anchor, "
                        "no re-sealing, no new arikuris; the originals stay where they are)")
        if not st["has_meta"]:
            acts.append("vcs_init: make the book a kilai repo (default branch main)")
        if not st["has_ref"]:
            acts.append(f"vcs_commit on main: snapshot {WORKTREE}/ with the message {message!r}")
        return acts, import_paths

    def _no_staged(self, archive: str, book: str) -> None:
        if self.staging is None:
            return
        try:
            staged = sorted(self.staging.staged_paths(archive, book))
        except Exception:  # noqa: BLE001 — unreadable staging is no reason to refuse
            return
        if staged:
            raise RepoInitError(f"this book has staged changes ({', '.join(staged[:5])}"
                                f"{' …' if len(staged) > 5 else ''}): push or unstage them first. Nothing was done.")

    # ------------------------------------------------------------------ the plan (signs nothing)

    def plan(self, archive: str, book: str, message: Any = None) -> dict:
        msg = " ".join(str(message).split())[:200] if message not in (None, "") else DEFAULT_MESSAGE
        msg = msg or DEFAULT_MESSAGE
        with self._open(archive, book) as st:
            return self._plan_from(archive, book, msg, st)

    def _plan_from(self, archive: str, book: str, msg: str, st: dict) -> dict:
        if st["foreign_meta"]:
            raise RepoInitError(f"{REPO_META} already exists in this book but is not a kilai repo record (its type is "
                                f"{st['foreign_meta']}, not {VCS_REPO_YTYPE}). It is a file of yours that collides with "
                                "the repo layout: move or rename it first. Nothing was done.")
        if st["has_meta"] and st["has_ref"]:
            return {"archive": archive, "book": book, "channel": st["channel"], "already_a_repo": True,
                    "note": f"already a repo: {REPO_META} and {MAIN_REF} are present. Nothing was done."}
        self._no_staged(archive, book)
        acts, import_paths = self._acts(st, msg)
        if st["refused"]:
            shown = st["refused"][:20]
            return {"archive": archive, "book": book, "channel": st["channel"], "blocked": True,
                    "refused_paths": st["refused"],
                    "note": (f"{len(st['refused'])} path(s) in this book collide with the repo's own layout (a file named "
                             f"/repo, /worktrees or /.ytypes, or anything under {REPO_LAYOUT_DIRS} outside "
                             f"{WORKTREE}/), which a repo reserves: {', '.join(shown)}"
                             f"{' …' if len(st['refused']) > len(shown) else ''}. Move or rename them first. This sheet "
                             "cannot be run; nothing was done.")}
        if not st["has_ref"] and st["worktree_files"] == 0 and not import_paths:
            raise RepoInitError(f"book {book} has no files to commit (nothing under {WORKTREE}/ and no content to "
                                "import): the first commit would be empty. Nothing was done.")
        warnings: list = []
        if st["worktree_files"] and st["unmirrored"] and not st["has_ref"]:
            warnings.append(f"{WORKTREE}/ already holds {st['worktree_files']} file(s) and {len(st['unmirrored'])} "
                            "file(s) elsewhere in the book have no copy there: the first commit snapshots only "
                            f"what is under {WORKTREE}/ (the others are not imported)")
        if not st["seat_checked"]:
            warnings.append(SEAT_UNREAD)
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        import_bytes = sum(st["sizes"].get(p, 0) for p in import_paths)
        sheet = {
            "archive": archive, "genesis": genesis, "channel": st["channel"], "book": book,
            "label": st["row"].get("label"), "identity": st["identity"], "address": st["address"],
            "root": st["root"], "acts": acts, "message": msg, "default_branch": "main",
            "import_paths": import_paths, "import_count": len(import_paths), "refused_paths": [],
            "foreign_meta": None, "import_bytes": import_bytes,
            "size_note": ((f"The import KEEPS the originals and records each file a second time under {WORKTREE}/, so "
                          f"this book holds {len(import_paths)} file(s) twice: its recorded size will roughly double "
                          f"(about {import_bytes} bytes of content now, about {2 * import_bytes} after). The same "
                          "sealed content is reused, nothing is re-uploaded. Moving instead of copying is not done "
                          "here: it would delete the original paths.") if import_paths else None),
            "signed_extrinsics": ("about 1 (import) + ~10 (vcs_init) + a few (vcs_commit)" if import_paths else
                                  "~10 (vcs_init, if still to do) + a few (vcs_commit)"),
            "warnings": warnings, "seat_checked": st["seat_checked"],
            "import_sample": import_paths[:5], "worktree_files": st["worktree_files"],
            "resumes": st["has_meta"] or st["has_ref"],
            "after_checks": _after_checks(len(import_paths) or st["worktree_files"]),
            "target_fingerprint": target_fp(genesis, st["channel"], book, st["identity"]),
            "signs": f"each act is signed by {st['identity']} ({st['address']}), from this machine",
            "note": ("a chain write: show the target card and the sheet, and run only on the person's yes "
                     "(POST …/repo/run {digest} with X-Mnem-Target). The run signs up to three chain acts directly "
                     "(the import anchor, the vcs_init op, the vcs_commit op), so the yes must be on THIS sheet."),
        }
        sheet["digest"] = digest_of(sheet)
        with self._guard:
            now = time.time()
            self._plans = {k: v for k, v in self._plans.items() if v[1] > now}
            self._plans[(archive, book, sheet["digest"])] = (sheet, now + PLAN_TTL)
        return sheet

    # ------------------------------------------------------------------ the run (the person's yes)

    def run(self, archive: str, book: str, digest: Optional[str], *, target: Optional[str]) -> dict:
        with self._lock(archive, book):
            return self._run_locked(archive, book, digest, target)

    def _run_locked(self, archive: str, book: str, digest: Optional[str], target: Optional[str]) -> dict:
        with self._guard:
            v = self._plans.get((archive, book, str(digest or "")))
        if not v or v[1] < time.time():
            raise RepoInitStale("that sheet is not the one this room is holding (it expired, or was never shown): "
                                "nothing was signed; plan it again")
        sheet = v[0]
        if not target or str(target).strip().lower() != sheet["target_fingerprint"]:
            raise RepoInitStale(f"the confirmed target (X-Mnem-Target) is not this sheet's target "
                                f"({sheet['target_fingerprint']}): nothing was signed; show the person the target "
                                "card and ask again")
        with self._open(archive, book) as st:
            return self._run_with(archive, book, sheet, digest, st)

    def _run_with(self, archive: str, book: str, sheet: dict, digest: Optional[str], st: dict) -> dict:
        if st["foreign_meta"]:
            raise RepoInitError(f"{REPO_META} is not a kilai repo record (its type is {st['foreign_meta']}): nothing "
                                "was signed; move that file first")
        if st["has_meta"] and st["has_ref"]:
            with self._guard:
                self._plans.pop((archive, book, sheet["digest"]), None)
            return {"status": "already", "anchored": False, "already_a_repo": True, "book": book, "channel": st["channel"],
                    "note": "already a repo: nothing was anchored", "readback": self._readback(st)}
        acts, import_paths = self._acts(st, sheet["message"])
        fresh = dict(sheet, root=st["root"], acts=acts, import_paths=import_paths, refused_paths=st["refused"],
                     address=st["address"], channel=st["channel"])
        if st["identity"] != sheet["identity"] or digest_of(fresh) != sheet["digest"]:
            raise RepoInitStale("the book or the chain moved since the sheet was made: nothing was signed; plan it "
                                "again")
        self._no_staged(archive, book)
        origin, key, signer = st["origin"], st["key"], st["signer"]
        channel, address, msg = st["channel"], st["address"], sheet["message"]
        done: list = []
        out = None
        current = "the first act"
        try:
            if import_paths:
                current = "the import anchor"
                self._import(st, import_paths)
                done.append("import")
            if not st["has_meta"]:
                current = "vcs_init"
                origin.vcs_init(book, channel, key=key, signer=signer, committed_at=self._clock(),
                                default_branch="main")
                done.append("vcs_init")
            if not st["has_ref"]:
                current = "vcs_commit"
                stamp = self._clock()
                out = origin.vcs_commit(book, channel, "main", msg, key=key, signer=signer,
                                        author={"address": address, "authored_at": stamp}, committed_at=stamp,
                                        allow_empty=False)
                done.append("vcs_commit")
        except RepoInitError:
            raise
        except Exception as e:  # noqa: BLE001 — say what landed; never a bare 500 over a half-done chain write
            raise RepoInitPartial(done, f"{type(e).__name__}: {e}", unknown=current) from e
        with self._guard:
            self._plans.pop((archive, book, sheet["digest"]), None)
        with self._open(archive, book) as after:
            rb = self._readback(after)
        ok = rb["repo_meta"] and rb["main_ref"]
        return {"status": "landed" if ok else "readback_failed", "anchored": bool(done), "done": done,
                "book": book, "channel": channel, "readback_ok": ok,
                "commit": getattr(out, "result", None) if out is not None else rb.get("head"),
                "readback": rb,
                "note": ("landed: the book is a code book" if ok else
                         "signed, but the read-back did not show the repo: plan and run again to finish")}

    def _import(self, st: dict, paths: list) -> None:
        """GRAFT the book's flat content leaves under /worktrees/main/ (`apply_leaves`: the same leaf yObjs, nothing
        unsealed or re-sealed, no new arikuris) and anchor the new root once."""
        from content import navigate
        origin, signer = st["origin"], st["signer"]
        tb, channel, book = st["book_tree"], st["channel"], st["row"]["uuid"]
        want = set(paths)
        add: list = []
        for entry in navigate.walk_leaf_entries(tb.store, st["root"], facts=True):
            if entry[0] in want:
                add.append((WORKTREE + entry[0], *entry[1:]))
        if len(add) != len(want):
            raise RepoInitStale("the book's files changed while they were read: nothing was anchored; plan it again")
        tb.apply_leaves(add=add)
        documents = [{"path": a[0], "kuri": tb._content_kuri(a[1]), "change": "added"} for a in add]  # noqa: SLF001
        res = origin.anchor_book(book, channel, signer=signer, committed_at=self._clock(), documents=documents)
        if not getattr(res, "landed", False):
            raise RepoInitError("the import did not anchor (another writer moved the book first): nothing was "
                                "signed or left behind; plan it again")

    def _readback(self, st: dict) -> dict:
        out = {"repo_meta": st["has_meta"], "main_ref": st["has_ref"], "worktree_files": st["worktree_files"],
               "root": st["root"], "head": None}
        if st["has_ref"]:
            try:
                from content import navigate
                tb = st["book_tree"]
                _k, kuri, _h = navigate.classify(tb.store, st["root"], MAIN_REF)
                out["head"] = json.loads(bytes(tb.store.get(kuri)).decode("utf-8")).get("commit_kuri")
            except Exception:  # noqa: BLE001 — the head is a courtesy; the two flags above are the proof
                out["head"] = None
        return out
