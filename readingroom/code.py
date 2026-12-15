"""The CODE view — a codebook read as a repository rather than as a folder of files.

A CODEBOOK is a book kilai's vcs layer has initialised: it carries `/repo/meta/repo.yobj` (a
`vcs_repo` record) beside `/repo/refs/heads/<branch>.yobj` refs, `/repo/commits/**` commit yObjs,
and the materialized `/worktrees/<branch>/` trees. Every one of those is a CLEARTEXT structural
leaf (`content.gitbook`: commit identity must be a pure function of content), so resolving a ref,
walking a commit's parents, and diffing two trees are all KEYLESS reads; only the file BYTES at a
branch tip are sealed, and those go through the same unsealing helper the folder view uses.

THE READ PATH IS THE ROOM'S DOCTRINE, UNCHANGED: index → kuri → store.

- the book's anchored root comes from `BookService.head()`, which asks the deployment's INDEX
  (`GET /books/{b}/root_kuri`). The CHAIN is never dialled on a page load — a half-open chain
  websocket once wedged every record open in the folder view, and the code view must not
  reintroduce that on a surface that reads far more leaves per page.
- `is_codebook` is ONE index listing of `/repo/meta/` — no key, no coordinates, no worktree. That
  matters: the page route asks it for every book, including books this operator holds no key for,
  and a book kind must never be decided by a read that can refuse.
- everything below the root resolves by content address through the book's store
  (`content.navigate` / `content.gitbook.resolve_tree` / `content.treediff.diff_trees`), and a
  leaf's bytes come back through `BrowseService._bytes_at_kuri` — the ONE place in this app that
  decides, by parse rather than by inspection, whether a leaf is a cleartext wrapper or sealed.

Nothing here writes. A commit, a branch, a merge are all governed acts that belong to the staging
surface and the commit sheet; this module is the reading half.
"""
from __future__ import annotations

import difflib
import json
from typing import Optional

from .books import BookService
from .browse import BrowseService
from .session import JoinError, _call

REPO_META_PATH = "/repo/meta/repo.yobj"
HEADS_FOLDER = "/repo/refs/heads/"

MAX_TEXT_BYTES = 1024 * 1024     # a file rendered with line numbers in the browser; beyond this, download
MAX_LOG = 200                    # one page of the log, bounded like every other listing in the room
MAX_BRANCHES = 500


def _short(kuri: str) -> str:
    digest = (kuri or "").split("://", 1)[-1]
    return digest[:12]


def _decode(data: bytes) -> Optional[str]:
    """The text of a leaf, or None when it is not text we will render: too big to put line numbers
    on, or not utf-8. Binary is an ANSWER (size + a download link), never a failure."""
    if len(data) > MAX_TEXT_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


class CodeService:
    """Read-only repository views over a codebook. Holds one small per-book cache of the book-kind
    verdict + repo meta, keyed on the book's ANCHORED ROOT — so it is free for the life of a page
    and self-invalidating the moment the book advances (a cache keyed on the book alone would have
    kept saying "not a codebook" forever after the vcs_init that made it one)."""

    def __init__(self, books: BookService, browse: BrowseService):
        self.books, self.browse = books, browse
        # keyed by IDENTITY too: what one identity read out of a book is not another identity's to see
        self._kind: dict = {}        # (archive, identity, book) -> (root_kuri, bool)
        self._meta: dict = {}        # (archive, identity, book) -> (root_kuri, dict)

    # ------------------------------------------------------------------ plumbing

    def _key(self, archive: str, book: str) -> tuple:
        return (archive, self.books.join.active_identity(archive), book)

    def _root(self, archive: str, book: str) -> str:
        head = self.books.head(archive, book) or {}
        root = head.get("root_kuri")
        if not root:
            raise JoinError(head.get("error") or head.get("note")
                            or f"{book}: the index knows no anchored root for this book")
        return root

    def _store(self, archive: str, book: str):
        """`(kilai_worktree, store)` — the book's content store. Needs the book's coordinates and
        key (the worktree's clone), which is right for every read below the root: a codebook's
        STRUCTURE is cleartext, but its file bytes are sealed with the book key."""
        kl, _ = self.books.worktree(archive, book)
        return kl, kl._proxy_store()

    def _bytes(self, kl, kuri: str) -> bytes:
        return _call(BrowseService._bytes_at_kuri, kl, kuri)

    def _clear(self, store, kuri: str) -> dict:
        """A cleartext structural yObj (ref / commit / repo meta) by its own address — keyless."""
        try:
            return json.loads(bytes(store.get(kuri)).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise JoinError(f"{_short(kuri)} is not a readable vcs record ({type(e).__name__})") from e

    # ------------------------------------------------------------------ the book's kind

    def is_codebook(self, archive: str, book: str) -> bool:
        """Does this book carry a `vcs_repo` record at `/repo/meta/repo.yobj`? ONE index listing,
        cached per (archive, book) against the anchored root. Never raises: a book whose index is
        unreachable, or which has nothing anchored, is simply not shown as a repository."""
        try:
            root = self._root(archive, book)
        except JoinError:
            return False
        hit = self._kind.get(self._key(archive, book))
        if hit and hit[0] == root:
            return True if hit[1] else False
        verdict = False
        try:
            listing = self.browse.list_folder(archive, book, "/repo/meta/", None, limit=20)
            verdict = any((e.get("path") == REPO_META_PATH and not e.get("is_folder"))
                          for e in (listing.get("entries") or []))
        except JoinError:
            verdict = False
        self._kind[self._key(archive, book)] = (root, verdict)
        return verdict

    def incomplete_repo(self, archive: str, book: str) -> bool:
        """A repo record without any branch: `vcs_init` landed, the first `vcs_commit` did not (tree and log would 409)."""
        if not self.is_codebook(archive, book):
            return False
        try:
            # ONE index listing, one entry: is there any branch ref at all. No repo_meta, no worktree clone, no ref reads.
            listing = self.browse.list_folder(archive, book, HEADS_FOLDER, None, limit=1)
            return not any((not e.get("is_folder")) and str(e.get("path") or "").endswith(".yobj")
                           for e in (listing.get("entries") or []))
        except Exception:  # noqa: BLE001 — a verdict that cannot be read is "not known to be incomplete": a badge never takes the page down
            return False

    def _require_repo(self, archive: str, book: str) -> None:
        if not self.is_codebook(archive, book):
            raise JoinError(f"{book} is not a code book — it carries no {REPO_META_PATH} "
                            f"(a kilai `vcs_repo` record). Open it in the folder view.")

    def repo_meta(self, archive: str, book: str) -> dict:
        """The repo singleton: protocol version, default branch, protected branches, materialize."""
        self._require_repo(archive, book)
        root = self._root(archive, book)
        hit = self._meta.get(self._key(archive, book))
        if hit and hit[0] == root:
            return hit[1]
        kl, store = self._store(archive, book)
        from content.navigate import resolve as tree_resolve
        kuri = _call(tree_resolve, store, root, REPO_META_PATH)
        meta = self._clear(store, kuri)
        out = {"root_kuri": root, "kuri": kuri,
               "protocol_version": meta.get("protocol_version"),
               "default_branch": meta.get("default_branch") or "main",
               "protected_branches": list(meta.get("protected_branches") or []),
               "materialize": meta.get("materialize"),
               "record": meta}
        self._meta[self._key(archive, book)] = (root, out)
        return out

    # ------------------------------------------------------------------ branches

    def branches(self, archive: str, book: str) -> dict:
        """Every `/repo/refs/heads/<branch>` ref, read from the INDEX listing and then by kuri —
        the ref leaves are cleartext, so this is keyless below the worktree's store handle. The
        default branch is the repo meta's, and it sorts first."""
        meta = self.repo_meta(archive, book)
        kl, store = self._store(archive, book)
        rows, cursor = [], None
        while True:
            listing = self.browse.list_folder(archive, book, HEADS_FOLDER, cursor, limit=200)
            for e in listing.get("entries") or []:
                path = e.get("path") or ""
                if e.get("is_folder") or not path.endswith(".yobj") or not e.get("kuri"):
                    continue
                ref = self._clear(store, e["kuri"])
                rows.append({"name": path[len(HEADS_FOLDER):-len(".yobj")],
                             "ref": ref.get("ref"),
                             "commit_kuri": ref.get("commit_kuri"),
                             "tree_kuri": ref.get("tree_kuri"),
                             "updated_at": ref.get("updated_at"),
                             "path": path, "kuri": e["kuri"]})
            cursor = listing.get("next_cursor")
            if not cursor or len(rows) >= MAX_BRANCHES:
                break
        default = meta["default_branch"]
        rows.sort(key=lambda r: (r["name"] != default, r["name"]))
        return {"branches": rows, "default_branch": default,
                "protected_branches": meta["protected_branches"],
                "protocol_version": meta["protocol_version"], "root_kuri": meta["root_kuri"]}

    # ------------------------------------------------------------------ the worktree at a ref

    def _tree_root(self, archive: str, book: str, refish: str) -> tuple:
        """`(store, kl, vtree_root)` for a branch name, `tags/<name>`, or a commit kuri (bare hex
        tolerated) — `content.gitbook.resolve_tree`, which reads only cleartext leaves."""
        from content.gitbook import resolve_tree
        root = self._root(archive, book)
        kl, store = self._store(archive, book)
        return store, kl, _call(resolve_tree, store, root, refish or "main")

    def tree(self, archive: str, book: str, refish: str = "", path: str = "/") -> dict:
        """A folder inside the ref's vtree, branch-relative: folders first, then files with their
        sizes. One `store.get` per level (`content.navigate`), never a whole-tree walk."""
        self._require_repo(archive, book)
        refish = refish or self.repo_meta(archive, book)["default_branch"]
        path = "/" + (path or "/").strip("/")
        store, _kl, tree_root = self._tree_root(archive, book, refish)
        from content.navigate import children
        from content.navigate import resolve as tree_resolve
        folder_kuri = _call(tree_resolve, store, tree_root, path)
        rows = []
        for c in _call(children, store, folder_kuri):
            rows.append({"name": c.label.rstrip("/").rsplit("/", 1)[-1],
                         "path": c.label, "is_folder": c.is_folder, "ytype": c.ytype,
                         "kuri": c.kuri, "size": None if c.is_folder else c.size,
                         "leaf_count": c.leaf_count})
        rows.sort(key=lambda r: (not r["is_folder"], r["name"].lower()))
        return {"refish": refish, "path": path, "tree_kuri": tree_root,
                "folder_kuri": folder_kuri, "entries": rows,
                "breadcrumbs": _crumbs(path)}

    def file(self, archive: str, book: str, refish: str, path: str) -> dict:
        """One file at a ref: its text when it is utf-8 and small enough to render with line
        numbers, otherwise its size and its content address so the page can offer the media
        route's download. The bytes go through the folder view's unsealing read — a worktree leaf
        is sealed with the book key like any other."""
        self._require_repo(archive, book)
        refish = refish or self.repo_meta(archive, book)["default_branch"]
        path = "/" + (path or "").strip("/")
        if path == "/":
            raise JoinError("a file path is required")
        store, kl, tree_root = self._tree_root(archive, book, refish)
        from content.navigate import resolve as tree_resolve
        kuri = _call(tree_resolve, store, tree_root, path)
        data = self._bytes(kl, kuri)
        text = _decode(data)
        return {"refish": refish, "path": path, "kuri": kuri, "size": len(data),
                "is_text": text is not None, "text": text,
                "lines": text.count("\n") + 1 if text else None,
                "too_large": len(data) > MAX_TEXT_BYTES}

    # ------------------------------------------------------------------ the log

    def log(self, archive: str, book: str, branch: str = "", limit: int = 30,
            cursor: str = "") -> dict:
        """The branch's history, newest first, walked along the FIRST parent. `cursor` is the next
        commit kuri to read — a commit's own address is its identity, so the cursor is the natural
        continuation token and needs no server-side state.

        A commit yObj is read BY KURI: the kuri IS the address of the cleartext record (its lookup
        path `content.kilai_types.commit_path` is the same object, reachable in O(depth) from the
        root — the by-address read is the same doctrine the folder view follows for a leaf the
        index already named)."""
        self._require_repo(archive, book)
        meta = self.repo_meta(archive, book)
        branch = branch or meta["default_branch"]
        limit = max(1, min(int(limit or 30), MAX_LOG))
        _kl, store = self._store(archive, book)
        if cursor:
            from content.gitbook import normalize_refish
            head = normalize_refish(cursor)
        else:
            head = next((b["commit_kuri"] for b in self.branches(archive, book)["branches"]
                         if b["name"] == branch), None)
            if not head:
                raise JoinError(f"unknown branch {branch!r} in {book}")
        rows, kuri, seen = [], head, set()
        while kuri and len(rows) < limit and kuri not in seen:
            seen.add(kuri)
            commit = self._clear(store, kuri)
            rows.append(_commit_row(kuri, commit))
            parents = commit.get("parents") or []
            kuri = parents[0] if parents else None
        return {"branch": branch, "commits": rows, "cursor": kuri,
                "root_kuri": meta["root_kuri"]}

    def commit(self, archive: str, book: str, kuri: str) -> dict:
        """One commit and WHAT IT CHANGED: the change set between its first parent's tree and its
        own (`content.treediff.diff_trees` — O(changed), pruning on equal subtree kuris). A ROOT
        commit has no parent, so every leaf in its tree is an addition."""
        self._require_repo(archive, book)
        from content.gitbook import normalize_refish
        kuri = normalize_refish((kuri or "").strip())
        if not kuri.startswith("blake3://"):
            raise JoinError("a commit address is required, of the form blake3://<64 hex characters>")
        _kl, store = self._store(archive, book)
        commit = self._clear(store, kuri)
        parents = commit.get("parents") or []
        parent = parents[0] if parents else None
        parent_tree = self._clear(store, parent)["tree_kuri"] if parent else None
        changes = _changes(store, parent_tree, commit["tree_kuri"])
        from content.kilai_types import commit_path
        return {"commit": _commit_row(kuri, commit), "record": commit,
                "lookup_path": commit_path(kuri),
                "parent_kuri": parent, "parent_tree_kuri": parent_tree,
                "tree_kuri": commit["tree_kuri"], "changes": changes,
                "counts": _counts(changes)}

    # ------------------------------------------------------------------ comparing

    def diff(self, archive: str, book: str, from_refish: str, to_refish: str) -> dict:
        """Any two refishes — branch names, `tags/<name>`, commit kuris — as one change set."""
        self._require_repo(archive, book)
        if not from_refish or not to_refish:
            raise JoinError("comparing needs two references (a branch, a tag, or a commit address)")
        store, _kl, from_tree = self._tree_root(archive, book, from_refish)
        _s, _k, to_tree = self._tree_root(archive, book, to_refish)
        changes = _changes(store, from_tree, to_tree)
        return {"from": from_refish, "to": to_refish, "from_tree_kuri": from_tree,
                "to_tree_kuri": to_tree, "changes": changes, "counts": _counts(changes)}

    def file_diff(self, archive: str, book: str, from_refish: str, to_refish: str,
                  path: str) -> dict:
        """A unified diff of ONE file between two refishes. Text on both sides (utf-8, within the
        render bound) gives `difflib.unified_diff`; anything else is reported as what it is — a
        binary change of N → M bytes — rather than rendered as mojibake."""
        self._require_repo(archive, book)
        path = "/" + (path or "").strip("/")
        if path == "/":
            raise JoinError("a file path is required")
        if not to_refish:
            raise JoinError("a file comparison needs the side to compare TO")
        # an EMPTY from-side is legitimate, not a missing argument: a root commit's every file is
        # an addition, and the page asks for that diff with no parent to name
        store, kl, to_tree = self._tree_root(archive, book, to_refish)
        from_tree = self._tree_root(archive, book, from_refish)[2] if from_refish else None
        from content.navigate import NotInTree
        from content.navigate import resolve as tree_resolve

        def side(tree_root):
            if tree_root is None:
                return None, None
            try:
                kuri = tree_resolve(store, tree_root, path)
            except NotInTree:
                return None, None
            return kuri, self._bytes(kl, kuri)

        from_kuri, from_data = side(from_tree)
        to_kuri, to_data = side(to_tree)
        if from_kuri is None and to_kuri is None:
            raise JoinError(f"{path} exists in neither side of this comparison")
        from_text = _decode(from_data) if from_data is not None else ""
        to_text = _decode(to_data) if to_data is not None else ""
        if from_text is None or to_text is None:
            return {"path": path, "binary": True, "from_kuri": from_kuri, "to_kuri": to_kuri,
                    "from_size": len(from_data or b""), "to_size": len(to_data or b""),
                    "diff": None}
        return {"path": path, "binary": False, "from_kuri": from_kuri, "to_kuri": to_kuri,
                "from_size": len(from_data or b""), "to_size": len(to_data or b""),
                "diff": _unified(from_text, to_text, path)}


# ---------------------------------------------------------------------- pure shaping


def _crumbs(path: str) -> list:
    out, acc = [{"name": "/", "path": "/"}], ""
    for seg in [s for s in path.strip("/").split("/") if s]:
        acc += "/" + seg
        out.append({"name": seg, "path": acc})
    return out


NO_NEWLINE = "\\ No newline at end of file"


def _unified(from_text: str, to_text: str, path: str) -> str:
    """A unified diff, with git's `\\ No newline at end of file` marker.

    `difflib.unified_diff` emits a final line WITHOUT its newline when the source had none, so the
    next line runs straight into it: a file holding `alpha` diffed against `alpha\\nbeta\\n` rendered
    as one line reading `-alpha+alpha` in the browser. Found by driving the live page — the JSON
    was correct in the sense that it was difflib's output, and unreadable on screen."""
    out = []
    for line in difflib.unified_diff(from_text.splitlines(keepends=True),
                                     to_text.splitlines(keepends=True),
                                     fromfile=f"a{path}", tofile=f"b{path}", n=3):
        out.append(line if line.endswith("\n") else line + "\n" + NO_NEWLINE + "\n")
    return "".join(out)


def _commit_row(kuri: str, commit: dict) -> dict:
    message = commit.get("message") or ""
    author = commit.get("author") or {}
    stats = commit.get("stats") or {}
    return {"kuri": kuri, "short": _short(kuri),
            "title": message.splitlines()[0] if message else "",
            "message": message,
            "author": author.get("address"), "author_name": author.get("name"),
            "authored_at": author.get("authored_at"),
            "committed_at": commit.get("committed_at"),
            "parents": list(commit.get("parents") or []),
            "generation": commit.get("generation"),
            "tree_kuri": commit.get("tree_kuri"),
            # the change count only when the commit already carries it — a count computed by
            # diffing every row of a log page would turn one listing into N tree walks
            "files_changed": stats.get("files_changed"),
            "size_delta_bytes": stats.get("size_delta_bytes"),
            "merge": bool(len(commit.get("parents") or []) > 1)}


def _changes(store, from_tree: Optional[str], to_tree: str) -> list:
    """`TreeChange` rows as JSON. No parent tree (a root commit, or a comparison against nothing)
    means every leaf on the to-side is an addition — `diff_trees` needs two roots, and walking the
    one tree we have says the same thing without inventing an empty root kuri."""
    from content.navigate import walk_leaf_entries
    from content.treediff import diff_trees
    if from_tree is None:
        return [{"path": path, "change": "added", "from_kuri": None, "to_kuri": kuri,
                 "ytype": ytype, "size": size, "size_delta": size, "from_path": None}
                for path, kuri, ytype, size in _call(walk_leaf_entries, store, to_tree)]
    return [{"path": c.path, "change": c.change, "from_kuri": c.from_kuri, "to_kuri": c.to_kuri,
             "ytype": c.ytype, "size": c.size, "size_delta": c.size_delta,
             "from_path": c.from_path}
            for c in _call(diff_trees, store, from_tree, to_tree)]


def _counts(changes: list) -> dict:
    out = {"added": 0, "modified": 0, "removed": 0, "renamed": 0,
           "files": len(changes), "size_delta": 0}
    for c in changes:
        out[c["change"]] = out.get(c["change"], 0) + 1
        out["size_delta"] += c.get("size_delta") or 0
    return out
