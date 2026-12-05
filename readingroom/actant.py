"""Each identity's own actant record — who this seat is on this chain — kept locally and kept current.

The `actant` yType (YIP-0031, which folded the old `metarium_actant` into it) is the directory record for a
person or agent: their name, their ADDRESS, the chain they act on (`genesis`, `deployment`), their own
principal book (`{uuid, channel}`) and the projects they work in (`processing_environments`). The deployment's
directory databook holds one per actant, but that book is the directory agent's: an ordinary seat holds no key
for it. So the custodian's hand files a COPY into each actant's OWN principal book at `/actant.yobj` — beside
`/whoami.yobj` — and each identity reads its own copy with the principal-book key it already holds.

KEPT LOCALLY, WITH ITS SOURCE. `actant.json` in the identity's folder holds the record plus where it came from
(book, channel, path) and the principal book's root kuri it was read at. A read first asks the index for the
book's live root; only a root that MOVED is re-read, so the switcher can ask often and the chain is asked
little. When the leaf disappears the cache says so; when the book cannot be reached the cache is served and
marked stale — never silently dropped, never silently trusted as fresh.

NOT A PERMISSION. Like the directory itself, an actant record is attribution: what the custodian recorded
about this seat. It is checked against the identity it is filed for (same address; same chain, when both
name one) and a record that disagrees is refused rather than shown — a copy filed into the wrong book must
not tell this identity it is somebody else.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from .session import JoinError

ACTANT_YTYPE = "/ytypes/actant/"
ACTANT_PATH = "/actant.yobj"
CACHE_NAME = "actant.json"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def summary(record: Optional[dict]) -> Optional[dict]:
    """What the switcher shows of an actant: the name, the chain, the principal channel, and the projects it
    works in. Contact fields (emails, links) are left out — the switcher is a context strip, not a profile."""
    if not isinstance(record, dict):
        return None
    pb = record.get("principal_book") if isinstance(record.get("principal_book"), dict) else {}
    envs = []
    for e in record.get("processing_environments") or []:
        if not isinstance(e, dict) or not e.get("project_id"):
            continue
        row: dict[str, Any] = {"project_id": str(e["project_id"]),
                               "roles": [str(r) for r in (e.get("roles") or []) if isinstance(r, str)],
                               "default": bool(e.get("default"))}
        if isinstance(e.get("label"), str) and e["label"].strip():     # C11: the name the concierge uses
            row["label"] = e["label"]
        if isinstance(e.get("aliases"), list):
            row["aliases"] = [str(a) for a in e["aliases"] if isinstance(a, str)]
        for k in ("codebook", "databook"):
            if isinstance(e.get(k), dict) and e[k].get("channel") is not None:
                row[k] = {"uuid": e[k].get("uuid"), "channel": e[k].get("channel")}
        if e.get("book") and e.get("folder"):          # the folder form: a project as a folder in a team book
            row["book"], row["folder"] = e.get("book"), e.get("folder")
        envs.append(row)
    return {"display_name": record.get("display_name"), "address": record.get("address"),
            "genesis": record.get("genesis"), "deployment": record.get("deployment"),
            "principal_channel": pb.get("channel"), "principal_book": pb.get("uuid"),
            "role": record.get("role"), "status": record.get("status") or "active",
            "environments": envs}


class ActantCache:
    """The acting identity's actant record, read from its principal book and cached in its folder."""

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

    def _write(self, archive: str, cache: dict) -> dict:
        from content.keyring import atomic_write_text
        atomic_write_text(self._path(archive), json.dumps(cache, indent=2), mode=0o600)
        self._mirror(archive, cache)
        return cache

    def _mirror(self, archive: str, cache: dict) -> None:
        """Give mnem operator the same record (C11): a GOOD record is copied into the operator vault, beside the
        whoami of the vault identity with this address, and the vault's LOCAL.md is regenerated. Best effort and
        never a reason the room's read fails; nothing happens when the vault has no folder for this deployment
        (the room never creates the vault's folders) or does not hold this seat."""
        try:
            from content import operator_vault as ov
            if not hasattr(ov, "write_local_md"):
                return                                     # an archivist from before C11: nothing to mirror into
            join = self.books.join
            root = join._vault_root()
            if not os.path.isdir(ov.deployment_dir(root, archive)):
                return
            mine = join.address(archive)
            try:
                name = ov.identity_for_address(root, archive, mine) if mine else None
            except ov.VaultError:
                name = None
            rec = cache.get("actant")
            if name and isinstance(rec, dict) and rec.get("address") == mine:
                ov.write_actant(root, archive, name, rec, source=cache.get("source"),
                                root_kuri=cache.get("root_kuri"), fetched_at=cache.get("fetched_at"))
            elif name and not cache.get("available"):
                # the record is gone or was refused: the vault's copy goes too, so LOCAL.md stops naming it
                stale = os.path.join(ov.identity_dir(root, archive, name), ov.ACTANT_NAME)
                if os.path.exists(stale):
                    os.remove(stale)
            ov.refresh_local_md(root)
        except Exception:  # noqa: BLE001 — the vault's map is a convenience; the room's own cache is written
            pass

    def current(self, archive: str) -> dict:
        """The actant, refreshed when the principal book's root has moved since the last read. Always a dict
        the switcher can render: `{available, actant?, summary?, source, root_kuri, fetched_at, stale?,
        note?, error?}`."""
        books, join = self.books, self.books.join
        prior = self.cached(archive) or {}
        pb = books.principal_book(archive)
        if not pb:
            return dict(prior, available=bool(prior.get("actant")), stale=bool(prior),
                        note="no principal book known for this identity yet — the actant copy lives there")
        source = {"book": pb["book"], "channel": pb.get("channel"), "path": ACTANT_PATH}
        try:
            live_root = (books.head(archive, pb["book"]) or {}).get("root_kuri")
        except Exception:  # noqa: BLE001 — an unreachable index leaves the cache as it was, marked stale
            live_root = None
        if not live_root:
            return dict(prior, source=prior.get("source") or source, available=bool(prior.get("actant")),
                        stale=True, note="the principal book's root could not be read — showing the last copy")
        if prior.get("root_kuri") == live_root and prior.get("source") == source:
            return dict(prior, stale=False)

        cache: dict[str, Any] = {"source": source, "root_kuri": live_root, "fetched_at": _now()}
        try:
            kl, _ = books.worktree(archive, pb["book"])
            # PINNED to the root the cache will be recorded against, so a record is never paired with a
            # root it was not read at
            raw = kl.read_shallow(ACTANT_PATH, root=live_root)
        except Exception as e:  # noqa: BLE001 — sorted below
            from content.navigate import NotInTree
            if not isinstance(e, NotInTree):
                # A FAILED READ IS NOT AN ABSENT RECORD. Writing "not filed" against this root would serve
                # that as fresh until the book next moved; the last good copy is served, marked stale, and
                # nothing is written, so the next ask reads again.
                return dict(prior, source=prior.get("source") or source,
                            available=bool(prior.get("actant")), stale=True,
                            note=f"the actant could not be read just now ({type(e).__name__}) — "
                                 "showing the last copy")
            raw = None
        if raw is None:
            cache.update(available=False, actant=None, summary=None,
                         note="your custodian has not filed an actant record in your principal book yet")
            return self._write(archive, cache)
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            record = None
        problem = self._mismatch(archive, record)
        if problem:
            # refused, and the previous good record is NOT kept as if current: a wrong copy is news too
            cache.update(available=False, actant=None, summary=None, error=problem)
            return self._write(archive, cache)
        cache.update(available=True, actant=record, summary=summary(record))
        return self._write(archive, cache)

    def _mismatch(self, archive: str, record: Any) -> Optional[str]:
        """Why this record cannot be this identity's, or None."""
        join = self.books.join
        if not isinstance(record, dict) or record.get("ytype") != ACTANT_YTYPE:
            return f"{ACTANT_PATH} in the principal book is not an actant record"
        mine = join.address(archive)
        if not mine or record.get("address") != mine:
            return (f"the actant record in the principal book is for {record.get('address')!r}, not this "
                    f"identity's address — refused")
        genesis = join.join_response(archive).get("genesis")
        if genesis and record.get("genesis") and record["genesis"] != genesis:
            return "the actant record names another chain (genesis) than this identity's — refused"
        return None
