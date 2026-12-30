"""An archive's identities: the ones this room holds, the ones the operator vault could add, and adopting
one. Thin JSON over `session.JoinService` — the switcher in the status bar reads this."""
from __future__ import annotations


import contextlib

from fastapi import FastAPI, Form, Query
from fastapi.responses import JSONResponse

from .actant import ActantCache
from .books import BookService
from .identity_record import IdentityRecordCache, records, view
from .session import JoinError, JoinService
from .vault_copy import asked_once


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def identity_rows(join: JoinService, books: BookService, archive: str) -> list[dict]:
    """One row per identity the room holds: what the switcher shows. Each is read AS that identity, so
    its step, address and book count are its own whichever one is active."""
    active = join.active_identity(archive)
    rows = []
    for ident in join.identities(archive):
        # ONE CORRUPT IDENTITY IS ITS OWN ROW: a broken books.json or key file in any of them must not
        # take the switcher down for the others — it is how the reader gets to a working one
        try:
            with join.acting(archive, ident):
                st = join.state(archive)
                count = len(books.books(archive))
                # the CACHED actant only — a disk read; the active identity's is refreshed by /actant. A cache whose
                # record names another address (a swapped or stale file) is not this identity's: never shown, and
                # never what makes this identity a project's holder (C11)
                cached = ActantCache(books).cached(archive) or {}
                actant = cached.get("summary")
                if not isinstance(actant, dict) or not st.get("address") or actant.get("address") != st.get("address"):
                    actant = None
                # the YIP-0034 directory record, cached likewise — shown only when it lists this address
                dcached = IdentityRecordCache(books).cached(archive) or {}
                directory = dcached.get("summary")
                if not isinstance(directory, dict) or not st.get("address") or directory.get("address") != st.get("address"):
                    directory = None
        except Exception as e:  # noqa: BLE001
            rows.append({"identity": ident, "label": ident.split("--")[0], "address": None,
                         "step": "misconfigured", "books": 0, "active": ident == active,
                         # the TYPE only: the exception came from reading key files, and its text is
                         # not something this response may carry
                         "backup_pending": False,
                         "error": f"{type(e).__name__} — this identity's workspace does not read"})
            continue
        try:
            signer = join.signer_of(archive, ident)
        except Exception:  # noqa: BLE001 — who signs is shown when known; the row stands without it
            signer = {"kind": "unknown"}
        rows.append({"identity": ident, "label": ident.split("--")[0], "address": st.get("address"),
                     "step": st.get("step"), "books": count, "active": ident == active, "signer": signer,
                     "backup_pending": bool(st.get("backup_pending")), "actant": actant,
                     "actant_fetched_at": cached.get("fetched_at") if actant else None,
                     "directory": directory,
                     "directory_fetched_at": dcached.get("fetched_at") if directory else None,
                     "record": view({"summary": directory}, {"summary": actant})})
    return rows


def holders(rows: list[dict], project: str) -> list[dict]:
    """The rows whose cached directory record (or, for an older seat, actant record) lists `project` (by
    project_id) — what choosing by project offers."""
    def envs(r: dict) -> list:
        return [*((r.get("directory") or {}).get("environments") or []),
                *((r.get("actant") or {}).get("environments") or [])]
    return [r for r in rows if any(isinstance(e, dict) and e.get("project_id") == project for e in envs(r))]


def mount_identities(app: FastAPI, join: JoinService, books: BookService) -> None:
    @app.get("/api/vault/archives")
    def vault_archives():
        """Archives this machine's operator vault holds that the room does not hold yet ("On this machine"),
        each with the identities "Add from vault" can bring in. Public facts only."""
        try:
            return {"archives": join.vault_archives()}
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/identities")
    def identities(archive: str):
        try:
            rows = identity_rows(join, books, archive)
            try:
                vault = join.vault_identities(archive)
                vault_error = None
            except Exception as e:  # noqa: BLE001 — an unreadable vault must not hide the room's own rows
                vault, vault_error = [], f"{type(e).__name__}: {e}"
            # WHICH IDENTITY THE MACHINE ACTS AS — the one pointer, and whether this room holds it (an operator
            # switched, by its CLI or by hand, to a seat the room has not added yet, or to the custodian)
            shared = join.shared_active(archive)
            operator = None
            if shared and shared.get("address"):
                held = next((r["identity"] for r in rows if r.get("address") == shared["address"]), None)
                operator = {"address": shared["address"], "identity": shared.get("identity"),
                            "set_by": shared.get("set_by"), "set_at": shared.get("set_at"),
                            "room_identity": held, "held": held is not None}
            shareable = join.shareable(archive)
            return {"archive": archive, "active": join.active_identity(archive), "identities": rows,
                    "operator_active": operator, "operator_shareable": shareable,
                    # CUSTODIAN MODE: the machine acts as the deployment's custodian; the room binds nothing
                    # until it is switched back (any row here, or `ops/identity.py use`)
                    "custodian_mode": join.custodian_mode(archive),
                    "vault": vault, **({"vault_error": vault_error} if vault_error else {})}
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/actant")
    def actant(archive: str):
        """The acting identity's actant record (who this seat is on this chain), refreshed from its principal
        book when that book's root has moved, else served from the identity's own cache — and beside it the
        YIP-0034 directory record (`/identity.json`, as `directory`) and which of the two to show (`record`:
        the identity document, else the actant copy of an older seat, else a note that neither is filed)."""
        try:
            look = asked_once(books, archive)
            out = ActantCache(books).current(archive, look=look)
            directory = IdentityRecordCache(books).current(archive, look=look)
            return dict(out, directory=directory, record=view(directory, out))
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/records")
    def identity_records(archive: str, identity: str = Query("")):
        """Who this identity is, as its principal book says: `/whoami.yobj` (present? principal book,
        projects), the YIP-0034 directory record `/identity.json`, the 1.x `/actant.yobj`, and which to show.
        `identity` reads as that identity (the join page pins the seat it is working on); else the active one."""
        try:
            with (join.acting(archive, identity) if identity.strip() else contextlib.nullcontext()):
                return records(books, archive)
        except JoinError as e:
            return _err(e)

    # AN IDENTITY HELD IN A BROWSER EXTENSION (docs/extension-identity-plan.md, E1): the page asks for a challenge,
    # has the extension sign it, and sends the signature back; the chain key never reaches the room
    @app.post("/api/archives/{archive}/identities/extension/challenge")
    def extension_challenge(archive: str, address: str = Form(...)):
        try:
            return {"challenge": join.extension_challenge(archive, address)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/identities/extension")
    def add_extension(archive: str, address: str = Form(...), label: str = Form(...), source: str = Form(""),
                      challenge: str = Form(...), signature: str = Form(...)):
        try:
            return join.add_extension_identity(archive, address=address, label=label, source=source,
                                               challenge=challenge, signature=signature)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/identities/active")
    def switch(archive: str, identity: str = Form(...)):
        """Act as `identity` on this archive from the next request on. No restart: every cache is keyed
        by identity, so the next page simply reads the other folder."""
        try:
            active = join.set_active(archive, identity)
            shared = join.shared_active(archive) or {}
            # whether mnem operator now acts as the same seat: it reads the same pointer, so this is the
            # pointer read back
            return {"archive": archive, "active": active,
                    "operator_follows": bool(shared.get("address"))
                    and shared.get("address") == join._address_of(archive, active)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/identities/by-project")
    def by_project(archive: str, project: str = Form(...), identity: str = Form("")):
        """Switch to the identity that holds `project` (C11 point 5), from each identity's cached actant record.
        When two or more hold it, the room ASKS (409 with `ask`: the holders) and never guesses; the reader's
        answer comes back as `identity`, which must be one of the holders. The switch is `set_active`'s, so the
        machine's active-identity.json follows as it does for any switch."""
        try:
            rows = identity_rows(join, books, archive)
            held = holders(rows, project)
            if not held:
                return JSONResponse(status_code=404, content={"error": f"no identity in this room holds {project}"})
            if identity:
                if identity not in {r["identity"] for r in held}:
                    return JSONResponse(status_code=409, content={"error": f"{identity} does not hold {project}"})
                chosen = identity
            elif len(held) > 1:
                return JSONResponse(status_code=409, content={
                    "error": f"{len(held)} identities hold {project} — which one should act?",
                    "ask": [{"identity": r["identity"], "label": r["label"], "address": r["address"],
                             "display_name": ((r.get("directory") or {}).get("display_name")
                                              or (r.get("actant") or {}).get("display_name")),
                             # each holder's record is as of its last read: an identity not acted as lately may
                             # be showing a project it has since left
                             "fetched_at": r.get("actant_fetched_at")} for r in held]})
            else:
                chosen = held[0]["identity"]
            active = join.set_active(archive, chosen)
            shared = join.shared_active(archive) or {}
            return {"archive": archive, "project": project, "active": active,
                    "operator_follows": bool(shared.get("address"))
                    and shared.get("address") == join._address_of(archive, active)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/identities/adopt")
    def adopt(archive: str, identity: str = Form(...), allow_retired: str = Form("")):
        try:
            return join.adopt(archive, identity,
                              allow_retired=allow_retired.strip().lower() in ("1", "true", "yes"))
        except JoinError as e:
            return _err(e)
