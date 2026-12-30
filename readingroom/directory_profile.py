"""The person's DIRECTORY profile, self-published (organization plan, "Profiles, self-published"; YIP-0034).

`readingroom/profile.py` edits the PRINCIPAL record (who the operator says they are in their own book). This page edits
the person's IDENTITY document in the deployment's directory, which only the custodian's toolbox writes: the person
seals a PROPOSAL in their own principal book (`content.directory_identity.build_proposal`, at `PROPOSAL_PATH`) and files
`update_whoami` (target their directory HANDLE, params exactly `{proposal_sha256}`). The custodian's standing rule
applies a proposal that changes only `PROFILE_FIELDS` with no custodian in the loop; anything else waits for them.

WHAT THE PAGE OFFERS. Only `PROFILE_FIELDS`. The names and the email are shown READ-ONLY: a name or email change goes to
the custodian, and this page never puts one into a proposal (a request naming one is refused before anything is
staged). A photo is uploaded as an image yObj into the principal book through the room's own staging pipeline and the
proposal's `photo` names it (`metarium://<genesis>/<channel>/<path>`).

THE FLOW, nothing signed without the person's yes:
1. `plan(archive, edits, photo)` reads the current identity (`IdentityRecordCache`), the handle and `based_on` (the
   identity's content address, from the actant pointer), builds the proposal (a fresh random nonce), STAGES it with the
   photo in the principal book, and returns a sheet: each field old -> new, what is staged, that it is pushed to the
   principal book and then filed as `update_whoami` from this address, and a digest of exactly that. A plan is refused
   while the principal book holds other staged work (one push must carry exactly what the sheet shows).
2. `confirm(archive, digest)` is the person's ONE yes to that sheet: it pushes exactly the staged actions the sheet
   pinned (the push the review page makes, `StagingService.approve` with `expect_actions`), then files ONE
   `update_whoami`. The sheet names both acts, so one yes covers both; when the push lands and the filing fails, the
   same digest files it (never a second push), and a second yes after the filing files nothing.
3. `read(archive)` shows the status of the latest `update_whoami` of this handle: applied, pending (with
   `result.self_publish.reason` verbatim when the standing rule sent it to the custodian), or rejected.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from content import directory_identity as di

from .session import JoinError

KIND = "update_whoami"
PHOTO_FOLDER = "/profile/photos"
PHOTO_MAX = 10 * 1024 * 1024
STATE_NAME = "directory-profile.json"
READ_ONLY = di.NAME_FIELDS + ("email",)
CUSTODIAN_NOTE = "an email change goes to your custodian, and so does a name change"
DIGEST_FIELDS = ("archive", "identity", "address", "handle", "based_on", "principal_book", "changes", "staged",
                 "actions", "kind", "target", "params")
_OPEN = {None, "", "pending", "in_progress", "routed", "answered"}
_REFUSED = {"rejected", "closed", "failed"}
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


class DirectoryProfileError(JoinError):
    """Refused (an API 400); nothing was staged, pushed or filed by this call."""


class DirectoryProfileStale(DirectoryProfileError):
    """The sheet confirmed is not the one that would be acted on now (an API 409)."""


def digest_of(sheet: dict) -> str:
    body = {k: sheet.get(k) for k in DIGEST_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _norm(field: str, v: Any) -> Any:
    """An edit's value as the proposal carries it: text, a list of text for `links`, or None (remove)."""
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        return v or None
    if isinstance(v, list) and field == "links":
        out = [str(x).strip() for x in v if isinstance(x, str) and str(x).strip()]
        return out or None
    raise DirectoryProfileError(f"{field} must be text" + (" or a list of links" if field == "links" else ""))


def status_of(entry: Optional[dict]) -> Optional[dict]:
    """One filed `update_whoami` as the page shows it: `applied`, `pending` (with the standing rule's sentence,
    verbatim, when it sent the proposal to the custodian) or `rejected` (with the custodian's words)."""
    if not entry:
        return None
    status = entry.get("status")
    res = entry.get("result") if isinstance(entry.get("result"), dict) else {}
    sp = res.get("self_publish") if isinstance(res.get("self_publish"), dict) else {}
    row = {"uuid": entry.get("uuid"), "filed_at": entry.get("filed_at"), "status": status,
           "status_source": entry.get("status_source")}
    if entry.get("status_source") == "pending-anchor":
        return {**row, "state": "pending", "why": "filed; anchoring on the chain"}
    if status == "done":
        return {**row, "state": "applied", "self_published": bool(res.get("self_published")),
                "why": ("published by the standing rule" if res.get("self_published")
                        else "applied by your custodian")}
    if status == "failed":
        return {**row, "state": "failed", "why": "attempted and failed"
                + (f": {entry.get('response') or res.get('reason')}" if entry.get("response") or res.get("reason")
                   else "")}
    if status in _REFUSED:
        return {**row, "state": "rejected", "why": entry.get("response") or res.get("reason")
                or f"your custodian answered {status}"}
    if sp.get("reason") and sp.get("outcome") != "decided_by_custodian":
        return {**row, "state": "pending", "self_publish_reason": sp["reason"], "why": sp["reason"]}
    return {**row, "state": "pending", "why": "with your custodian" if status in _OPEN else f"status {status}"}


class DirectoryProfileService:
    """`books` is BookService, `staging` StagingService. `identity(archive)` returns `IdentityRecordCache.current`;
    `pointer(archive, handle)` returns `(identity_kuri | None, why)`; `genesis(archive)` the chain's genesis."""

    def __init__(self, books: Any, staging: Any, *, identity: Optional[Callable[[str], dict]] = None,
                 pointer: Optional[Callable[[str, str], tuple]] = None,
                 genesis: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self.books, self.staging = books, staging
        if identity is None:
            from .identity_record import IdentityRecordCache
            records = IdentityRecordCache(books)

            def identity(archive: str) -> dict:
                return records.current(archive, now=True)           # an edit is made on the version of now, never on a remembered one
        self._identity = identity
        self._pointer = pointer or (lambda archive, handle: (None, "no reader for the actant pointer"))
        self._genesis = genesis or (lambda archive: (books.join.join_response(archive) or {}).get("genesis"))

    # -- the context ---------------------------------------------------------------------------------------------
    def _context(self, archive: str) -> dict:
        """`{doc, handle, based_on, pb, identity, address, why}`; `why` is set (and nothing is offered) when the
        handle or the identity's content address cannot be read."""
        join = self.books.join
        identity = join.active_identity(archive)
        address = join.address(archive, identity) if identity else None
        pb = self.books.principal_book(archive)
        out: dict = {"identity": identity, "address": address, "pb": pb, "doc": None, "handle": None,
                     "based_on": None, "why": None}
        if not address:
            out["why"] = "no identity acts here"
            return out
        if not pb:
            out["why"] = "no principal book is known for this identity yet: the proposal is sealed there"
            return out
        cur = self._identity(archive) or {}
        doc = cur.get("identity") if cur.get("available") else None
        if not isinstance(doc, dict):
            out["why"] = (cur.get("error") or cur.get("note")
                          or "your directory record (/identity.json) cannot be read from your principal book")
            return out
        out["doc"] = doc
        handle = doc.get("handle")
        try:
            di.actant_path(handle)
        except (ValueError, TypeError):
            out["why"] = "your directory record names no handle, so a change cannot be proposed"
            return out
        out["handle"] = handle
        kuri, why = self._pointer(archive, handle)
        if not kuri:
            out["why"] = ("the content address of your current directory record cannot be read here "
                          f"({why or 'no actant pointer'}), so a change cannot be proposed against it")
            return out
        out["based_on"] = kuri
        return out

    # -- local state ------------------------------------------------------------------------------------------------
    def _state_path(self, archive: str) -> str:
        return os.path.join(self.books.join.workspace(archive), STATE_NAME)

    def _state(self, archive: str) -> dict:
        try:
            with open(self._state_path(archive), encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            return {}
        return s if isinstance(s, dict) else {}

    def _save(self, archive: str, state: dict) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(self._state_path(archive), json.dumps(state, indent=2), mode=0o600)

    def _lock(self, archive: str) -> threading.Lock:
        with _LOCKS_GUARD:
            return _LOCKS.setdefault((archive, self.books.join.active_identity(archive)), threading.Lock())

    # -- reads ------------------------------------------------------------------------------------------------------
    def _entries(self, archive: str, handle: str) -> list:
        try:
            log = self.books.my_requests(archive)
        except Exception as exc:  # noqa: BLE001 — unreadable is unknown, never "nothing filed"
            raise DirectoryProfileError(f"the room could not read its filed requests ({type(exc).__name__}: {exc})") \
                from exc
        return [e for e in log if e.get("kind") == KIND and e.get("target") == handle]

    def read(self, archive: str) -> dict:
        ctx = self._context(archive)
        doc = ctx["doc"] or {}
        out = {"archive": archive, "identity": ctx["identity"], "address": ctx["address"], "handle": ctx["handle"],
               "available": ctx["why"] is None, "why": ctx["why"],
               "editable": list(di.PROFILE_FIELDS), "read_only": list(READ_ONLY),
               "profile": {k: doc.get(k) for k in di.PROFILE_FIELDS},
               "names": {k: doc.get(k) for k in di.NAME_FIELDS}, "email": doc.get("email"),
               "custodian_note": CUSTODIAN_NOTE, "plan": None, "request": None}
        state = self._state(archive)
        plan = state.get("plan")
        if plan and plan.get("identity") == ctx["identity"] and plan.get("archive") == archive:
            def mine(k):
                return state.get(k) if (state.get(k) or {}).get("digest") == plan.get("digest") else None
            out["plan"] = {**plan, "pushed": mine("pushed"), "filed": mine("filed")}
        if ctx["handle"]:
            try:
                entries = self._entries(archive, ctx["handle"])
                out["request"] = status_of(entries[0] if entries else None)
            except DirectoryProfileError as exc:
                out["request"] = {"state": "unknown", "why": str(exc)}
        return out

    # -- the plan ---------------------------------------------------------------------------------------------------
    def plan(self, archive: str, edits: Optional[dict], photo: Optional[tuple] = None) -> dict:
        """Stage the proposal (and the photo) and return the sheet. `edits` maps PROFILE_FIELDS to new values ("" or
        None removes one); `photo` is `(filename, bytes)`."""
        edits = edits or {}
        if not isinstance(edits, dict):
            raise DirectoryProfileError("edits must be an object")
        touched = sorted(k for k in edits if k in READ_ONLY)
        if touched:
            raise DirectoryProfileError(f"{', '.join(touched)}: not changed here — {CUSTODIAN_NOTE}. Nothing was "
                                        "staged.")
        unknown = sorted(k for k in edits if k not in di.PROFILE_FIELDS)
        if unknown:
            raise DirectoryProfileError(f"not profile fields: {unknown} — the fields are {list(di.PROFILE_FIELDS)}")
        if photo is not None and "photo" in edits:
            raise DirectoryProfileError("upload a photo or edit the photo field, not both")
        ctx = self._context(archive)
        if ctx["why"]:
            raise DirectoryProfileError(ctx["why"])
        doc, pb = ctx["doc"], ctx["pb"]
        changes: dict = {}
        old: dict = {}
        for k, v in edits.items():
            new = _norm(k, v)
            cur = doc.get(k)
            if new == cur or (new is None and cur in (None, "", [])):
                continue
            changes[k], old[k] = new, cur
        if photo is not None:
            name, data = photo
            mime = mimetypes.guess_type(name or "")[0] or ""
            if not mime.startswith("image/") or mime == "image/svg+xml":
                raise DirectoryProfileError("a photo is a picture (JPEG, PNG, WebP, GIF or HEIC)")
            if not data or len(data) > PHOTO_MAX:
                raise DirectoryProfileError(f"a photo is at most {PHOTO_MAX // (1024 * 1024)} MB")
            if not self._genesis(archive) or pb.get("channel") is None:
                raise DirectoryProfileError("this archive's chain or your principal book's channel is not known, so "
                                            "a photo cannot be named")
        if not changes and photo is None:
            raise DirectoryProfileError("nothing changed")
        with self._lock(archive):
            return self._plan_locked(archive, ctx, changes, old, photo)

    def _plan_locked(self, archive: str, ctx: dict, changes: dict, old: dict, photo: Optional[tuple]) -> dict:
        from .nft_mint import metarium_uri
        pb = ctx["pb"]
        book = pb["book"]
        state = self._state(archive)
        prior = state.get("plan") or {}
        prior_pushed = bool(prior) and (state.get("pushed") or {}).get("digest") == prior.get("digest")
        if prior_pushed and (state.get("filed") or {}).get("digest") != prior.get("digest"):
            if (ctx["handle"], ctx["based_on"]) != (prior.get("handle"), prior.get("based_on")):
                # STALE: made against a directory record that has since changed, so it can never be filed honestly;
                # dropped (the pushed proposal stays in the book until this one replaces it; nothing was filed)
                state, prior, prior_pushed = {}, {}, False
                self._save(archive, {})
        if prior_pushed and (state.get("filed") or {}).get("digest") != prior.get("digest"):
            raise DirectoryProfileError("your last proposal was pushed but its request is not filed yet: confirm it "
                                        "first (nothing is pushed twice). Nothing was staged.")
        if prior.get("actions") and not prior_pushed:
            # a plan not pushed yet is replaced: its own staged actions (exactly those) come out first
            self.staging.unstage_exact(archive, book, prior["actions"])
        # A REQUEST STILL WITH THE CUSTODIAN reads the proposal from the book by its digest: a new proposal pushed over it
        # would make that check fail, so nothing new is staged until it is answered
        entries = self._entries(archive, ctx["handle"])
        latest = status_of(entries[0] if entries else None)
        if latest and latest["state"] == "pending":
            raise DirectoryProfileError(f"your last proposal (request {latest.get('uuid')}) is still with your "
                                        "custodian; a new one would replace the proposal it reads. Wait for the "
                                        "answer, then propose again. Nothing was staged.")
        others = sorted(self.staging.staged_paths(archive, book))
        if others:
            raise DirectoryProfileError(
                f"your principal book has other staged changes ({', '.join(others[:5])}"
                f"{' …' if len(others) > 5 else ''}): push or unstage them in review first, so the push this sheet "
                "asks for carries only the proposal. Nothing was staged.")
        staged: list = []
        try:
            if photo is not None:
                # a NEW name every upload (time + content hash): an earlier photo's record is never overwritten
                ext = os.path.splitext(photo[0] or "")[1].lower() or ".jpg"
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                fname = f"photo-{stamp}-{hashlib.sha256(photo[1]).hexdigest()[:12]}{ext}"
                res = self.staging.upload(archive, book, PHOTO_FOLDER, fname, photo[1])
                path = res["paths"][0]
                staged.append(path)
                old["photo"] = ctx["doc"].get("photo")
                changes["photo"] = metarium_uri(self._genesis(archive), int(pb["channel"]), path)
                if changes["photo"] == old["photo"]:
                    raise DirectoryProfileError("that photo path is already your photo: nothing was staged")
            proposal = di.build_proposal(handle=ctx["handle"], based_on=ctx["based_on"], changes=changes)
            raw = di.proposal_bytes(proposal)
            self.staging.stage_identity_proposal(archive, book, raw)
            staged.append(di.PROPOSAL_PATH)
        except Exception as exc:
            if staged:
                try:
                    self.staging.unstage_exact(archive, book, self.staging.actions_at(archive, book, staged))
                except Exception:  # noqa: BLE001 — what is left shows in review
                    pass
            if isinstance(exc, JoinError):
                raise
            raise DirectoryProfileError(f"the proposal could not be staged ({type(exc).__name__}: {exc})") from exc
        sha = di.proposal_digest(raw)
        sheet = {"archive": archive, "identity": ctx["identity"], "address": ctx["address"],
                 "handle": ctx["handle"], "based_on": ctx["based_on"],
                 "principal_book": {"book": book, "channel": pb.get("channel")},
                 "changes": [{"field": k, "old": old.get(k), "new": changes[k]} for k in sorted(changes)],
                 "staged": staged, "actions": self.staging.actions_at(archive, book, staged),
                 "kind": KIND, "target": ctx["handle"], "params": {"proposal_sha256": sha},
                 "message": "Propose a change to my directory profile",
                 "acts": [f"push {len(staged)} staged item(s) to your principal book",
                          f"file {KIND} (target {ctx['handle']}, params proposal_sha256) from {ctx['address']}"]}
        sheet["digest"] = digest_of(sheet)
        self._save(archive, {"plan": sheet})
        return sheet

    def discard(self, archive: str) -> dict:
        """Unstage the plan's own actions. A plan already PUSHED and not filed is dropped (it cannot be unpushed; the
        proposal stays in the book until a new one replaces it, and nothing is filed for it)."""
        with self._lock(archive):
            state = self._state(archive)
            plan = state.get("plan") or {}
            if not plan:
                return {"discarded": False, "note": "nothing to discard"}
            if (state.get("pushed") or {}).get("digest") == plan.get("digest"):
                if (state.get("filed") or {}).get("digest") == plan.get("digest"):
                    return {"discarded": False, "note": "already filed: nothing to discard"}
                self._save(archive, {})
                return {"discarded": True, "unstaged": 0,
                        "note": "dropped; it was pushed, so the proposal stays in your principal book until a new "
                                "one replaces it, and no request was filed for it"}
            removed = self.staging.unstage_exact(archive, plan["principal_book"]["book"], plan.get("actions") or [])
            self._save(archive, {})
            return {"discarded": True, "unstaged": len(removed)}

    # -- the person's yes -------------------------------------------------------------------------------------------
    def confirm(self, archive: str, digest: Optional[str]) -> dict:
        with self._lock(archive):
            return self._confirm_locked(archive, digest)

    def _confirm_locked(self, archive: str, digest: Optional[str]) -> dict:
        state = self._state(archive)
        plan = state.get("plan")
        if not plan:
            raise DirectoryProfileError("nothing is planned: make the change and read the sheet first")
        if not digest or digest != plan.get("digest") or digest_of(plan) != plan.get("digest"):
            raise DirectoryProfileStale("what would be pushed and filed is not what the sheet showed: nothing was "
                                        "pushed or filed; read the sheet again")
        if (state.get("filed") or {}).get("digest") == digest:
            raise DirectoryProfileError(f"this proposal was already filed (request {state['filed'].get('uuid')}): "
                                        "nothing was filed again")
        ctx = self._context(archive)
        if (ctx["identity"], ctx["handle"], ctx["based_on"]) != (plan["identity"], plan["handle"], plan["based_on"]):
            raise DirectoryProfileStale("your identity or directory record changed since the sheet was made: nothing "
                                        "was pushed or filed; make the change again")
        book = plan["principal_book"]["book"]
        pushed = state.get("pushed") if (state.get("pushed") or {}).get("digest") == digest else None
        if pushed is None:
            res = self.staging.approve(archive, book, message=plan["message"], expect_identity=plan["identity"],
                                       expect_actions=plan["actions"],
                                       graph_exempt="a directory profile proposal (update_whoami)",
                                       graph_exempt_paths=plan["staged"])
            if res.get("kind") != "fast_forward":
                raise DirectoryProfileError(f"the push did not land ({res.get('kind')}): nothing was filed; the "
                                            "proposal is still staged")
            pushed = {"digest": digest, "commit_kuri": res.get("commit_kuri")}
            state["pushed"] = pushed
            self._save(archive, state)
        try:
            entry = self.books.file_request(archive, KIND, plan["handle"], json.dumps(plan["params"]),
                                            description="a person proposes a change to their own directory profile")
        except JoinError as exc:
            raise DirectoryProfileError(f"pushed (commit {pushed.get('commit_kuri')}), but the request was not filed: "
                                        f"{exc}. Confirm again to file it; nothing is pushed twice.") from exc
        state["filed"] = {"digest": digest, "uuid": entry.get("uuid")}
        self._save(archive, state)
        return {"filed": True, "pushed": pushed, "request": {k: entry.get(k) for k in ("uuid", "path", "filed_at")},
                "handle": plan["handle"], "state": "pending",
                "note": "pushed to your principal book and filed; your custodian's standing rule answers"}


# ---- production seams ---------------------------------------------------------------------------------------------

def actant_pointer(books: Any, namespaces: Any, browse: Any) -> Callable[[str, str], tuple]:
    """`(archive, handle) -> (kuri | None, why)`: the identity's content address from the actant POINTER — the copy
    in the person's principal book (`/actant.yobj`) when it is one, else the directory book's
    `/actants/<shard>/<handle>.yobj` when this identity holds that book's key."""
    from content.navigate import NotInTree

    def _kuri(raw: Any, handle: str) -> Optional[str]:
        try:
            rec = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not isinstance(rec, dict) or rec.get("handle") != handle:
            return None
        k = (rec.get("identity") or {}).get("kuri") if isinstance(rec.get("identity"), dict) else None
        return k if isinstance(k, str) and k else None

    def read(archive: str, handle: str) -> tuple:
        whys = []
        pb = books.principal_book(archive)
        if pb:
            try:
                kl, _ = books.worktree(archive, pb["book"])
                root = (books.head(archive, pb["book"]) or {}).get("root_kuri")
                raw = kl.read_shallow("/actant.yobj", root=root) if root else None
                k = _kuri(raw, handle) if raw is not None else None
                if k:
                    return k, None
                whys.append("the principal book holds no actant pointer for this handle")
            except NotInTree:
                whys.append("the principal book holds no actant pointer")
            except Exception as exc:  # noqa: BLE001
                whys.append(f"the principal book could not be read ({type(exc).__name__})")
        try:
            snap = namespaces.get(archive, "/directory")
            for b in (snap.get("repos") or []) + (snap.get("volumes") or []):
                if not b.get("has_key"):
                    continue
                try:
                    raw = browse.read_bytes(archive, b["uuid"], di.actant_path(handle))[0]
                except Exception:  # noqa: BLE001
                    continue
                k = _kuri(raw, handle)
                if k:
                    return k, None
            whys.append("this identity holds no directory book with that pointer")
        except Exception as exc:  # noqa: BLE001
            whys.append(f"the directory is not readable here ({exc})")
        return None, "; ".join(whys)

    return read
