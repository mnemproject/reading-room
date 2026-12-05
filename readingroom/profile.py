"""The operator's profile: WHO the custodian says they are, and WHO they say they are.

Two records, two authorities, one page — and the page must never blur them:

- the **whoami** (`/whoami.yobj` in the principal book) is the CUSTODIAN's statement: this address, on this
  deployment, holds these roles on these projects. Read-only here; it changes only when the custodian
  re-files it (a join, a role change).
- the **principal** (`/principals/<uuid>.yobj`, the same book) is the OPERATOR's own self-description. Its
  co-signature (`proof[]`) binds ONLY `principal_id` (`content.principal._claim_msg`), so `display_name`, the
  `profile` fields (`content.principal.PROFILE_FIELDS`) and `mailbox` are self-declared and editable without
  re-signing. `principal_id`, `proof`, `enc_key`, `uuid`, `ytype*` are not — changing `enc_key` is a key
  rotation, not a profile edit.

A save is an EDIT of the principal record staged through the book's own pipeline (stage → review → the
operator's key stores it), so the server admits only the editable set and refuses the rest by name.
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from .books import BookService
from .browse import BrowseService
from .session import JoinError
from .staging import StagingService

PRINCIPAL_YTYPE = "/ytypes/principal/"
# what the OPERATOR may change — the fields the proof does not bind (see content.principal)
EDITABLE_TOP = ("display_name", "label", "description")
MAILBOX_FIELDS = ("deposit_endpoint", "inbox_book_uuid", "accepts")
# keys the seed wrote that nothing reads: canonicalised on save so the record speaks the field set
_PROFILE_ALIASES = {"full-name": "full_name", "fullname": "full_name", "org": "organization"}


def _profile_fields() -> tuple:
    from content.principal import PROFILE_FIELDS
    return tuple(PROFILE_FIELDS)


class ProfileService:
    def __init__(self, books: BookService, browse: BrowseService, staging: StagingService):
        self.books, self.browse, self.staging = books, browse, staging

    # ------------------------------------------------------------------ read

    def _principal_leaf(self, archive: str, pb: dict) -> Optional[tuple]:
        """`(path, record)` of the operator's principal in their principal book, or None. The folder holds
        one principal per operator; the first record of the principal ytype is it."""
        try:
            listing = self.browse.list_folder(archive, pb["book"], "/principals", None)
        except JoinError:
            return None
        for e in listing.get("entries") or []:
            path = e.get("path")
            if e.get("is_folder") or not path or not path.endswith(".yobj"):
                continue
            try:
                rec = self.browse.read_record(archive, pb["book"], path)
            except JoinError:
                continue
            if isinstance(rec, dict) and rec.get("ytype") == PRINCIPAL_YTYPE:
                return path, rec
        return None

    def read(self, archive: str) -> dict:
        pb = self.books.principal_book(archive)
        if not pb:
            raise JoinError(f"{archive}: no principal book known — register first")
        keys = self.books.join.public(archive) or {}
        live = self.books.live_whoami(archive)
        whoami, source, root = None, None, None
        if live is not None:
            whoami, root = live
            source = "live"
        else:
            root_dir, ident = self.books._vault_identity(archive)
            if ident:
                try:
                    from content import operator_vault as ov
                    whoami, stamp = ov.read_whoami(root_dir, archive, ident)
                    source, root = "vault", (stamp or {}).get("principal_root")
                except Exception:  # noqa: BLE001
                    whoami = None
        leaf = self._principal_leaf(archive, pb)
        fields = _profile_fields()
        out: dict = {
            "address": keys.get("sr25519_address"),
            "enc_public": keys.get("enc_public_hex"),
            "principal_book": pb,
            "whoami": whoami, "whoami_source": source, "whoami_root": root,
            "principal": None, "principal_path": None,
            "editable": {"top": list(EDITABLE_TOP), "profile": list(fields), "mailbox": list(MAILBOX_FIELDS)},
            "note": ("the whoami is your custodian's statement of what you may do — read-only here. The "
                     "principal is yours: its proof binds only the id, so the name, profile and mailbox "
                     "fields are self-declared and change without re-signing"),
        }
        if leaf:
            path, rec = leaf
            out["principal_path"], out["principal"] = path, rec
            # what the seed wrote under a key nothing reads — shown so the operator sees what a save fixes
            stray = [k for k in (rec.get("profile") or {}) if k not in fields]
            if stray:
                out["stray_profile_keys"] = stray
        return out

    # ------------------------------------------------------------------ save

    def save(self, archive: str, edits: dict) -> dict:
        """Apply `edits` — `{display_name?, label?, description?, profile?: {...}, mailbox?: {...}}` — to
        the live principal and STAGE the result at the same path. Anything outside the editable set is
        refused by name, never dropped silently: a field the operator typed that vanished would read as
        saved."""
        if not isinstance(edits, dict):
            raise JoinError("edits must be an object")
        pb = self.books.principal_book(archive)
        if not pb:
            raise JoinError(f"{archive}: no principal book known — register first")
        leaf = self._principal_leaf(archive, pb)
        if not leaf:
            raise JoinError(f"{archive}: no principal record in the principal book — nothing to edit yet")
        path, rec = leaf
        fields = _profile_fields()
        unknown = [k for k in edits if k not in (*EDITABLE_TOP, "profile", "mailbox")]
        if unknown:
            raise JoinError(f"not editable here: {sorted(unknown)} — the proof binds the id, and enc_key/"
                            f"proof/uuid change through a key rotation, not a profile edit")
        new = copy.deepcopy(rec)
        for k in EDITABLE_TOP:
            if k in edits:
                v = edits[k]
                if v is None or v == "":
                    new.pop(k, None)
                elif not isinstance(v, str):
                    raise JoinError(f"{k} must be a string")
                else:
                    new[k] = v
        if "profile" in edits:
            p = edits["profile"]
            if not isinstance(p, dict):
                raise JoinError("profile must be an object")
            bad = [k for k in p if _PROFILE_ALIASES.get(k, k) not in fields]
            if bad:
                raise JoinError(f"profile fields not in the set: {sorted(bad)} — allowed: {list(fields)}")
            prof = {}
            # the CANONICAL field set — a stray `full-name` the seed wrote is folded into `full_name`
            for k, v in (rec.get("profile") or {}).items():
                ck = _PROFILE_ALIASES.get(k, k)
                if ck in fields and v not in (None, ""):
                    prof[ck] = v
            for k, v in p.items():
                ck = _PROFILE_ALIASES.get(k, k)
                if v in (None, ""):
                    prof.pop(ck, None)
                elif not isinstance(v, str):
                    raise JoinError(f"profile.{k} must be a string")
                else:
                    prof[ck] = v
            if prof:
                new["profile"] = prof
            else:
                new.pop("profile", None)
        if "mailbox" in edits:
            m = edits["mailbox"]
            if not isinstance(m, dict):
                raise JoinError("mailbox must be an object")
            bad = [k for k in m if k not in MAILBOX_FIELDS]
            if bad:
                raise JoinError(f"mailbox fields not in the set: {sorted(bad)} — allowed: {list(MAILBOX_FIELDS)}")
            mb = dict(rec.get("mailbox") or {})
            for k, v in m.items():
                if v in (None, "", []):
                    mb.pop(k, None)
                elif k == "accepts":
                    vals = [x.strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
                    if any(x not in ("substrate", "api") for x in vals):
                        raise JoinError("mailbox.accepts ⊆ {substrate, api}")
                    mb[k] = vals
                elif not isinstance(v, str):
                    raise JoinError(f"mailbox.{k} must be a string")
                else:
                    mb[k] = v
            if mb:
                new["mailbox"] = mb
            else:
                new.pop("mailbox", None)
        # `label`/`name` follow the display name the way build_principal derives them
        if new.get("display_name") and "label" not in edits:
            new["label"] = new["display_name"]
        if new == rec:
            return {"path": path, "staged": False, "note": "nothing changed"}
        self.staging.edit_record(archive, pb["book"], path, new)
        return {"path": path, "staged": True, "book": pb["book"],
                "review": f"/review/{archive}/{pb['book']}"}
