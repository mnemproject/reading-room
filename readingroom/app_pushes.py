"""THE APP BRIDGE'S WRITE SIDE (docs/app-bridge.md, R2): an app stages, the PERSON pushes.

An app given `stage` access to a book puts changes into the room's staging for that book through the bridge, then
asks for a push. Asking signs nothing: it files a PUSH REQUEST and answers a `confirm_url` on the room's own origin,
where the person sees the target card, the app, the message and every change (kind, path, and the pinned content
itself) and confirms (the room signs with THEIR key) or cancels.

What holds, and where:

- **The click is about content, not paths.** Filing pins every staged action of the request (`StagingService.
  action_key`: kind, path, the exact leaf, the bytes, when it was staged). Confirm passes the pins to
  `approve(expect_actions=…)`, which compares them with the live batch UNDER THE STAGE LOCK. While a request is open,
  any write the app makes at one of its paths SUPERSEDES it, so what the person reads on the page (the pinned bytes)
  is what is pushed, and the app cannot flip it back and forth under them.
- **An app touches only what it staged.** Every action an app stages is recorded as ITS (`Owned`, per identity,
  archive, book and path, by exact action). The bridge refuses an app's write or delete at a path where something it
  did not stage is staged, and its unstage removes only its own actions; `staged` lists only its own rows; a push
  request may name only paths whose every staged action is the app's. Ownership of an action no longer staged is
  dropped whenever it is read. Each of these runs under the book's stage lock, in one pass.
- **Cancel unstages exactly the pinned actions** that are still staged (`unstage_exact`), never a path wholesale,
  and is refused when the room now acts as another identity.
- **Confirm re-checks the app**: still installed, and its installed version still gives the book `stage`.
- **One step at a time**: a request moves pending → confirming → landed (or back to pending with the error), or
  pending → cancelled / superseded / expired / withdrawn, each by a check-and-set under the store lock; a request
  left `confirming` by a room that stopped mid-push goes back to pending, saying so.
- **Bounded**: a request names at most 2000 paths; a finished request drops its paths, pins and message; a pending
  request expires after 7 days; a store file that will not parse is set aside, never silently emptied.

A local program can still forge the room's same-origin headers and call `/approve` itself (docs/app-bridge.md, the
`/api` guard). That is the room's own guard; an app is a program running as the person already.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
import unicodedata
from typing import Callable, Optional

from .session import JoinError

KEEP_DONE = 7 * 24 * 3600          # how long a finished request stays readable
PENDING_FOR = 7 * 24 * 3600        # how long a request waits for the person
MAX_PATHS = 2000
MAX_MESSAGE = 2000
#: this room process; a request left `confirming` by ANOTHER process (the room stopped mid-push) goes back to
#: pending, one this process is still pushing never does, however long a big push or a busy lock takes
BOOT = f"{os.getpid()}-{int(time.time())}"


#: characters that render as nothing or as a blank yet are not Cf/Cc: fillers, the grapheme joiner, variation
#: selectors, the braille blank. Refused in PATHS (where a look-alike sibling would hide behind them); a message may
#: carry an emoji's variation selector.
_BLANKISH = frozenset([0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0]
                      + list(range(0x180B, 0x1810)) + list(range(0xFE00, 0xFE10)) + list(range(0xE0100, 0xE01F0)))


def _bad_char(ch: str, *, newlines: bool) -> bool:
    if newlines and ch in "\n\r\t":
        return False
    if newlines:
        # a MESSAGE keeps the joiners and the soft hyphen that ordinary text (emoji sequences, Persian, Arabic) needs;
        # bidi controls, zero-width spaces and the rest of the invisible formatting stay refused
        if ch in "\u200c\u200d\u00ad":
            return False
    else:
        if ord(ch) in _BLANKISH or (unicodedata.category(ch) == "Zs" and ch != " "):
            return True
        if unicodedata.category(ch) in ("Cn", "Co"):          # unassigned and private-use code points render as nothing
            return True
    return unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp")


def check_path(path) -> str:
    """A path the person can read as it will be filed: no control, invisible formatting, surrogate or line
    separator characters (bidi overrides would make the review sheet show another path than the one pushed)."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise JoinError("a path is absolute")
    for ch in path:
        if _bad_char(ch, newlines=False):
            raise JoinError(f"{path!r}: a path with an invisible or control character cannot be shown as it is")
    if any(seg != seg.strip(" ") for seg in path.split("/")):
        raise JoinError(f"{path!r}: a path segment may not begin or end with a space (it would look like another path)")
    if unicodedata.normalize("NFC", path) != path:
        raise JoinError(f"{path!r}: a path must be in Unicode NFC form (a look-alike spelling would be another path)")
    return path


def _now() -> float:
    return time.time()


def check_message(message) -> str:
    """A commit message the person can read as it will be signed: no control or invisible formatting characters
    (bidi overrides and zero-width marks would make the page show something other than what is signed)."""
    if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE:
        raise JoinError(f"a push needs a commit message of 1 to {MAX_MESSAGE} characters")
    for ch in message:
        if _bad_char(ch, newlines=True):
            raise JoinError(f"the commit message holds an invisible or control character (U+{ord(ch):04X})")
    if not any(unicodedata.category(c)[0] in "LNPS" for c in message):
        raise JoinError("a commit message needs at least one visible character")
    return message.strip()


class _JsonFile:
    """One small JSON object on disk, read and rewritten whole under a lock. A file that will not parse is moved
    aside (`.damaged-<time>`) and said in the log, never silently replaced by an empty one."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()

    def load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            return {}
        except OSError:
            raise                          # a passing error (too many files open, a permission) is not damage
        except ValueError:                 # it will not parse (UnicodeDecodeError included): set it aside
            import logging
            aside = f"{self.path}.damaged-{int(_now())}"
            try:
                os.replace(self.path, aside)
            except OSError:
                pass
            logging.getLogger("readingroom.app_pushes").warning("%s would not read; set aside as %s", self.path,
                                                                aside)
            return {}
        if not isinstance(d, dict) or not all(isinstance(v, dict) for v in d.values()):
            import logging
            aside = f"{self.path}.damaged-{int(_now())}"
            try:
                os.replace(self.path, aside)
            except OSError:
                pass
            logging.getLogger("readingroom.app_pushes").warning("%s has the wrong shape; set aside as %s",
                                                                self.path, aside)
            return {}
        return d

    def save(self, d: dict) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.{secrets.token_hex(4)}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


class Owned:
    """Which staged actions each app put there: `{aid: {"<identity>\\n<archive>\\n<book>\\n<path>": [action_key…]}}`."""

    def __init__(self, data_dir: str):
        self.f = _JsonFile(os.path.join(data_dir, "app-staged.json"))

    @staticmethod
    def _k(identity, archive, book, path) -> str:
        return f"{identity or ''}\n{archive}\n{book}\n{path}"

    def everyone(self, identity, archive, book) -> dict:
        """`{path: [action_key…]}` every app owns in this book (all apps together), read once."""
        prefix = self._k(identity, archive, book, "")
        out: dict = {}
        with self.f.lock:
            for mine in self.f.load().values():
                for k, v in mine.items():
                    if k.startswith(prefix):
                        out.setdefault(k[len(prefix):], []).extend(v)
        return out

    def all_for(self, aid, identity, archive, book) -> dict:
        """`{path: [action_key…]}` this app owns in this book, read once."""
        prefix = self._k(identity, archive, book, "")
        with self.f.lock:
            return {k[len(prefix):]: list(v) for k, v in (self.f.load().get(aid) or {}).items()
                    if k.startswith(prefix)}

    def replace_all(self, aid, identity, archive, book, owned: dict) -> None:
        """Set this app's ownership in this book to `owned` (`{path: [keys]}`; empty lists dropped), in one write."""
        prefix = self._k(identity, archive, book, "")
        with self.f.lock:
            d = self.f.load()
            mine = {k: v for k, v in (d.get(aid) or {}).items() if not k.startswith(prefix)}
            mine.update({prefix + p: ks for p, ks in owned.items() if ks})
            if mine:
                d[aid] = mine
            else:
                d.pop(aid, None)
            self.f.save(d)


class PushStore:
    """Push requests, by id."""

    def __init__(self, data_dir: str):
        self.f = _JsonFile(os.path.join(data_dir, "app-pushes.json"))

    def _tidy(self, d: dict) -> dict:
        now, out = _now(), {}
        for k, v in d.items():
            if v.get("status") == "pending" and now - v.get("created", 0) > PENDING_FOR:
                v = _finished(v, "expired")
            if v.get("status") == "confirming" and v.get("boot") != BOOT:
                v = dict(v, status="pending", updated=now,
                         error="the room stopped while this was being pushed; check the book before confirming again")
            if v.get("status") in ("pending", "confirming") or now - v.get("updated", 0) < KEEP_DONE:
                out[k] = v
        return out

    def create(self, **rec) -> dict:
        with self.f.lock:
            d = self._tidy(self.f.load())
            for k, v in list(d.items()):
                if (v["aid"], v["archive"], v["book"]) == (rec["aid"], rec["archive"], rec["book"]) \
                        and v["status"] == "pending":
                    d[k] = _finished(v, "superseded")
            pid = secrets.token_urlsafe(16)
            full = {"id": pid, "status": "pending", "created": _now(), "updated": _now(), "error": None,
                    "commit_kuri": None, **rec}
            d[pid] = full
            self.f.save(d)
            return dict(full)

    def get(self, pid: str) -> Optional[dict]:
        with self.f.lock:
            d = self.f.load()
            if pid not in d:
                return None
            tidy = self._tidy({pid: d[pid]})
            if pid in tidy and tidy[pid] != d[pid]:
                d[pid] = tidy[pid]
                self.f.save(d)
            return dict(d[pid])

    def open_for(self, aid: str, archive: str, book: str) -> list:
        with self.f.lock:
            return [dict(v) for v in self.f.load().values()
                    if (v["aid"], v["archive"], v["book"]) == (aid, archive, book) and v["status"] == "pending"]

    def pending(self) -> list:
        with self.f.lock:
            d = self._tidy(self.f.load())
            return sorted((dict(v) for v in d.values() if v["status"] == "pending"), key=lambda v: v["created"])

    def transition(self, pid: str, from_: str, to: str, **fields) -> Optional[dict]:
        """Check-and-set: move `pid` from `from_` to `to` (with `fields`), or None when it is not in `from_`."""
        with self.f.lock:
            d = self.f.load()
            v = d.get(pid)
            if v is None or v.get("status") != from_:
                return None
            v = dict(v, status=to, updated=_now(), **fields)
            if to == "confirming":
                v["boot"] = BOOT
            if to in ("cancelled", "superseded", "expired", "withdrawn", "landed"):
                v = dict(_finished(v, to), **fields)
            d[pid] = v
            self.f.save(d)
            return dict(v)


def _finished(v: dict, status: str) -> dict:
    """A request that will not be pushed: its paths, pins and message are dropped (they were the bulk)."""
    return dict(v, status=status, updated=_now(), paths=[], actions=[], message="")


def public(rec: dict) -> dict:
    """What an app (or the confirm page) is told about a request."""
    return {k: rec.get(k) for k in ("id", "app", "archive", "book", "paths", "message", "status", "error",
                                     "commit_kuri", "created", "updated")}


class PushService:
    """Ownership of app-staged actions, and push requests against the room's staging."""

    def __init__(self, store: PushStore, owned: Owned, staging, books,
                 still_allowed: Optional[Callable[[str, str, str], Optional[str]]] = None):
        self.store = store
        self.owned = owned
        self.staging = staging
        self.books = books
        #: `(aid, archive, book) -> None | why not`: is the app still installed with `stage` on this book?
        self.still_allowed = still_allowed

    def _identity(self, archive: str):
        return self.books.join.active_identity(archive)

    # ── ownership, read in one pass ────────────────────────────────────────────────────────────────────────

    def _state(self, aid: str, archive: str, book: str, paths=None) -> tuple:
        """`(owned, live, foreign)` for this app in this book — call under the book's stage lock. `live` is
        `{path: [action_key…]}` of the staged log (at `paths`, or everywhere); `owned` is the app's ownership, pruned
        of actions no longer staged; `foreign` the paths where something the app did not stage is staged."""
        ident = self._identity(archive)
        owned = self.owned.all_for(aid, ident, archive, book)
        # everything staged, and everything owned (so ownership of a path no longer staged is dropped on any read)
        want = set(paths) if paths is not None else set(self.staging.staged_paths(archive, book)) | set(owned)
        live: dict = {}
        for k in self.staging.actions_at(archive, book, want):
            live.setdefault(k[1], []).append(k)
        pruned = {p: ks for p, ks in owned.items() if p not in want}
        foreign = set()
        for p, ks in live.items():
            pool = [tuple(k) for k in owned.get(p, [])]
            mine = []
            for k in ks:
                if tuple(k) in pool:
                    pool.remove(tuple(k))
                    mine.append(k)
                else:
                    foreign.add(p)
            if mine:
                pruned[p] = mine
        if pruned != owned:
            self.owned.replace_all(aid, ident, archive, book, pruned)
        return pruned, live, foreign

    def app_staged_paths(self, archive: str, book: str) -> list:
        """Paths in this book's batch (this identity) where an installed app's staged change sits, by exact action."""
        with self.staging.stage_lock(archive, book):
            owned = self.owned.everyone(self._identity(archive), archive, book)
            if not owned:
                return []
            live = {tuple(k) for k in self.staging.actions_at(archive, book, set(owned))}
            return sorted(p for p, ks in owned.items() if any(tuple(k) in live for k in ks))

    def _supersede_open(self, aid: str, archive: str, book: str, path: str) -> None:
        """The app wrote at a path of its own open request: that request is no longer what the person would read."""
        for rec in self.store.open_for(aid, archive, book):
            if path in rec.get("paths", []):
                self.store.transition(rec["id"], "pending", "superseded",
                                      error="the app changed a staged path after asking")

    # ── staging on an app's behalf ─────────────────────────────────────────────────────────────────────────

    def stage(self, aid: str, archive: str, book: str, path: str, fn: Callable[[], dict]) -> dict:
        """Run one staging write for the app at `path`, under the book's stage lock: refused when someone else's
        change is staged there; the new action at `path` is recorded as the app's; an open request of the app's
        naming `path` is superseded."""
        from content.cascade import normalize_path
        path = normalize_path(check_path(path))
        with self.staging.stage_lock(archive, book):
            owned, _live, foreign = self._state(aid, archive, book, [path])
            if path in foreign:
                raise JoinError(f"{path}: something you did not stage is staged there (the person's own change); "
                                "an app may not overwrite, delete or discard it")
            ident = self._identity(archive)
            before = [tuple(k) for k in self.staging.actions_at(archive, book, [path])]
            try:
                out = fn() or {}
            except Exception:
                # the write may have changed the in-memory batch before it failed (a disk error saving it): take back
                # what is new at the path, so it never sits there unowned and looking like the person's
                new_now = [k for k in self.staging.actions_at(archive, book, [path]) if tuple(k) not in before]
                if new_now:
                    self.staging.unstage_exact(archive, book, new_now)
                raise
            p = normalize_path(out.get("path") or (out.get("paths") or [path])[0])
            new = self.staging.actions_at(archive, book, [p])
            try:
                if self._identity(archive) != ident:
                    raise JoinError("the room switched identity while this was staged; nothing was kept")
                owned[p] = new
                self.owned.replace_all(aid, ident, archive, book, owned)
            except Exception:
                # no owner recorded: take the change back out, or it would sit in the batch looking like the person's
                self.staging.unstage_exact(archive, book, new)
                raise
            self._supersede_open(aid, archive, book, p)      # only after a write that took
        return out

    def unstage(self, aid: str, archive: str, book: str, path: str) -> dict:
        from content.cascade import normalize_path
        path = normalize_path(check_path(path))
        with self.staging.stage_lock(archive, book):
            owned, _live, _foreign = self._state(aid, archive, book, [path])
            removed = self.staging.unstage_exact(archive, book, owned.get(path, []))
            owned.pop(path, None)
            self.owned.replace_all(aid, self._identity(archive), archive, book, owned)
            if removed:
                self._supersede_open(aid, archive, book, path)
        return {"path": path, "removed": len(removed)}

    def staged_rows(self, aid: str, archive: str, book: str) -> list:
        """The app's OWN staged rows in the book (paths whose every staged action is the app's), in one pass."""
        with self.staging.stage_lock(archive, book):
            owned, live, foreign = self._state(aid, archive, book)
        return [{"path": p, "kind": live[p][-1][0]} for p in sorted(owned) if p in live and p not in foreign]

    # ── push requests ──────────────────────────────────────────────────────────────────────────────────────

    def file(self, *, aid: str, app_name: str, archive: str, book: str, paths, message) -> dict:
        message = check_message(message)
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS:
            raise JoinError(f"a push names 1 to {MAX_PATHS} staged paths, each absolute")
        from content.cascade import normalize_path
        paths = sorted({normalize_path(check_path(p)) for p in paths})
        with self.staging.stage_lock(archive, book):
            _owned, live, foreign = self._state(aid, archive, book, paths)
            missing = [p for p in paths if p not in live]
            if missing:
                raise JoinError(f"not staged in this book: {', '.join(missing[:10])}")
            bad = [p for p in paths if p in foreign]
            if bad:
                raise JoinError(f"this app did not stage what is staged at: {', '.join(bad[:10])}")
            actions = self.staging.actions_at(archive, book, paths)
            return self.store.create(aid=aid, app=app_name, archive=archive, book=book, paths=paths,
                                     actions=actions, message=message, identity=self._identity(archive))

    def view(self, pid: str) -> dict:
        """The request with what the confirm page needs: each pinned change, and whether the batch is still exactly
        those changes."""
        rec = self._require(pid)
        out = public(rec)
        out["changes"] = [{"kind": k[0], "path": k[1]} for k in rec.get("actions") or []]
        if rec["status"] == "pending":
            problems = []
            try:
                live = self.staging.actions_at(rec["archive"], rec["book"], rec["paths"])
                everything = self.staging_paths(rec)
            except JoinError as e:
                problems.append(str(e))
                live, everything = [], set()
            out["also_staged"] = sorted(everything - set(rec["paths"]))
            # THE GRAPH COVERAGE LINE ("N items, E edges, M items with none"), shown and nothing more: an app's push
            # stays exempt from the room's SECOND confirmation (the person confirms this page, which pins exactly what
            # was read), but the person sees how well linked it is. Edges to nothing are still refused at confirm.
            try:
                out["coverage"] = self.staging.batch_coverage(rec["archive"], rec["book"])
            except Exception as e:  # noqa: BLE001 — the line is information; a failed read never blocks the page
                out["coverage"] = None
                out["coverage_error"] = str(e)
            out["content_changed"] = [list(k) for k in live] != [list(k) for k in rec.get("actions") or []]
            out["identity_changed"] = bool(rec.get("identity") and self._identity(rec["archive"]) != rec["identity"])
            why = self.still_allowed(rec["aid"], rec["archive"], rec["book"]) if self.still_allowed else None
            out["app_problem"] = why
            if problems:
                out["problem"] = " ".join(problems)
            out["ready"] = not (out["also_staged"] or out["content_changed"] or out["identity_changed"] or why
                                or problems)
        return out

    def staging_paths(self, rec: dict) -> set:
        return set(self.staging.staged_paths(rec["archive"], rec["book"]))

    def confirm(self, pid: str) -> dict:
        rec = self._require(pid)
        why = self.still_allowed(rec["aid"], rec["archive"], rec["book"]) if self.still_allowed else None
        if why:
            self.store.transition(pid, "pending", "withdrawn", error=why)
            raise JoinError(f"this request can no longer be pushed: {why}")
        if self.store.transition(pid, "pending", "confirming") is None:
            now = self.store.get(pid) or {}
            raise JoinError(f"this push request is {now.get('status', 'gone')}, not waiting for you")
        try:
            res = self.staging.approve(rec["archive"], rec["book"], rec["message"], expect_paths=list(rec["paths"]),
                                       expect_identity=rec.get("identity") or None,
                                       expect_actions=rec.get("actions") or [],
                                       graph_exempt="app push: the app's pinned batch, approved in Services")
        except Exception as e:  # noqa: BLE001 — any refusal puts the request back, with the reason
            self.store.transition(pid, "confirming", "pending", error=str(e))
            raise
        if res.get("kind") != "fast_forward":
            why = f"the push did not land ({res.get('kind')})"
            self.store.transition(pid, "confirming", "pending", error=why)
            raise JoinError(why)
        # LANDED: recorded first; tidying ownership after it is best effort (the next read prunes it anyway)
        done = self.store.transition(pid, "confirming", "landed", error=None, commit_kuri=res.get("commit_kuri"))
        try:
            with self.staging.stage_lock(rec["archive"], rec["book"]):
                self._state(rec["aid"], rec["archive"], rec["book"], rec["paths"])
        except Exception:  # noqa: BLE001
            pass
        return public(done or dict(rec, status="landed", commit_kuri=res.get("commit_kuri")))

    def cancel(self, pid: str) -> dict:
        rec = self._require(pid)
        if rec.get("identity") and self._identity(rec["archive"]) != rec["identity"]:
            raise JoinError("the room now acts as another identity than the one this was staged under; switch back "
                            "to cancel it (nothing of the other identity's is touched)")
        if self.store.transition(pid, "pending", "confirming") is None:
            raise JoinError(f"this push request is {(self.store.get(pid) or {}).get('status', 'gone')}")
        try:
            with self.staging.stage_lock(rec["archive"], rec["book"]):
                removed = self.staging.unstage_exact(rec["archive"], rec["book"], rec.get("actions") or [])
                self._state(rec["aid"], rec["archive"], rec["book"], rec["paths"])   # drops only what is gone
        except Exception as e:  # noqa: BLE001
            self.store.transition(pid, "confirming", "pending", error=f"the cancel failed: {e}")
            raise
        out = public(self.store.transition(pid, "confirming", "cancelled") or dict(rec, status="cancelled"))
        out["removed"] = len(removed)
        return out

    def pinned_content(self, pid: str, index: int, browse) -> tuple:
        """`(change, text or None, size)` for the request's change `index`: the PINNED bytes (by content kuri), as
        text when they are UTF-8 and at most 256 KiB, so the person reads exactly what would be pushed."""
        rec = self._require(pid)
        actions = rec.get("actions") or []
        if not 0 <= index < len(actions):
            raise KeyError(index)
        kind, path, _leaf, content = (list(actions[index]) + [""] * 4)[:4]
        change = {"kind": kind, "path": path}
        if kind != "add" or not content:
            return change, None, 0
        data, _unsealed = browse.stored_object(rec["archive"], rec["book"], content)
        if len(data) > 256 * 1024:
            return change, None, len(data)
        try:
            return change, data.decode("utf-8"), len(data)
        except UnicodeDecodeError:
            return change, None, len(data)

    def _require(self, pid: str) -> dict:
        rec = self.store.get(pid)
        if rec is None:
            raise KeyError(pid)
        return rec
