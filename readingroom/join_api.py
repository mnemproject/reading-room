"""The join wizard's routes — thin JSON over session.JoinService + the wizard page.

Every route takes an optional `identity=<label>--<addr8>` — in the query, or in the form body of a POST:
the identity the step acts on. Absent, it is the archive's active identity. Both present and different is a
refusal, never a guess. The wizard always names it, so a switch made in another tab cannot move a
half-finished join onto a different identity between two of its steps."""
from __future__ import annotations

import contextlib
from typing import Optional

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .session import OWN, OWN_SLOT, JoinError, JoinService, NotSeated, TooManyAttempts
from .wrong_copies import SecondPhraseNeeded, UncheckedPair


def _err(e: JoinError) -> JSONResponse:
    # the person's own slot has no name a person knows (own_identity.py)
    return JSONResponse(status_code=409, content={"error": str(e).replace(f"{OWN_SLOT}: ", "")})


def _at(svc: JoinService, dep: str) -> tuple:
    """The service and slot a step acts on. `@own` is the person's own identities, with no archive: the steps that make,
    back up and bring back an identity take it. Every other route refuses it, since it is no archive's name."""
    return (svc.own, OWN_SLOT) if dep == OWN else (svc, dep)


def _as(svc: JoinService, dep: str, identity: Optional[str], form_identity: Optional[str] = None):
    """Act as the named identity for this call; the active one when none is named. An identity this
    room does not hold is a refusal, raised when the block is entered.

    A POST may name it in the query OR in its form body. A body field that was silently ignored made the
    step act on the ACTIVE identity instead — a deposit signed by the wrong key, a principal channel
    bound on chain for the wrong address — so both are read, and a disagreement is refused."""
    q, f = (identity or "").strip(), (form_identity or "").strip()
    if q and f and q != f:
        raise JoinError(f"the query names {q} and the form names {f} — name one identity")
    who = q or f
    return svc.acting(dep, who) if who else contextlib.nullcontext()


def mount_join(app: FastAPI, svc: JoinService, collect=None, forget=None, published=None) -> None:
    """`collect(archive)` is the key-collection seam (`BrowseService.collect_keys`) a restore rebuilds its
    keyring with; `forget(archive, identity)` drops the book caches of a restore that was undone; `published(archive)`
    reads the acting identity's PUBLISHED principal (`BrowseService.published_principal`), which a born-native
    restore checks its PQ words against (N5)."""
    @app.get("/join", response_class=HTMLResponse)
    def join_page() -> HTMLResponse:
        return app.state.render("join.html", deployments=svc.held_summary(), joined=svc.has_joined())

    @app.get("/api/build-freshness")
    def build_freshness():
        """This room's build and whether it is old, for the join page's line and warning (read-only: it reads the
        public release feed once and writes nothing). A warning, never a lock."""
        from . import freshness
        return freshness.check()

    @app.get("/api/join/unfinished")
    def unfinished():
        """The joins this room sent and has not finished. Read-only: nobody is asked."""
        return {"joins": svc.unfinished()}

    @app.get("/api/join/{dep}/who")
    def who(dep: str):
        """The join screen's one read for a chosen archive: does this room hold it, the identities it holds there
        (with the active one marked), and the identities on OTHER archives that could join it with the same keys.
        Read-only. An archive the room does not hold has no identities here — never another archive's."""
        try:
            out = svc.who(dep)
        except JoinError as e:
            return _err(e)
        try:
            out["portable"] = svc.portable_identities(dep)
        except Exception as e:  # noqa: BLE001 — an unreadable vault must not hide the choice to mint
            out["portable"], out["portable_error"] = [], type(e).__name__
        try:                                    # what "Add from vault" would offer here: public facts only
            out["in_vault"] = [{k: v[k] for k in ("identity", "address", "status", "has_keys")} for v in svc.vault_identities(dep)]
        except Exception:  # noqa: BLE001 — as above
            out["in_vault"] = []
        return out

    @app.post("/api/join/lookup")
    def lookup(link: str = Form(...)):
        """What an intake or invite link names — the archive's name, its chain, and whether this machine already
        holds that name for another chain (then an alias is asked for). Read-only: asks the intake, writes
        nothing. A POST so an invite token never lands in a URL or a log line."""
        try:
            return svc.lookup_link(link)
        except JoinError as e:
            return _err(e)

    @app.get("/api/join/{dep}/record")
    def record(dep: str):
        """The archive's one local record: its name, the intake's name for it, its chain, its permalink host."""
        try:
            return svc.archive_record(dep)
        except JoinError as e:
            return _err(e)

    @app.get("/api/join/{dep}/state")
    def state(dep: str, identity: str = Query("")):
        try:
            s, d = _at(svc, dep)
            with _as(s, d, identity):
                return dict(s.state(d), deployment=dep)
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/mint")
    def mint(dep: str, name: str = Form(...), new: str = Form(""), expect: str = Form("")):
        """The join's ONE field (actants design §6, Q11): `name` is this machine's nickname, which becomes the vault
        label and the packet's `profile.device`. No full name and no email are sent at the join (the custodian entered
        the person's details when creating them); a form that still sends them has them ignored.
        `new=1` + `expect=<identities you saw>` mints a FURTHER identity and makes it active."""
        try:
            want = new.strip().lower() in ("1", "true", "yes")
            try:
                seen = int(expect) if expect.strip() else None
            except ValueError:
                raise JoinError("expect is the number of identities you saw") from None
            s, d = _at(svc, dep)
            out = s.mint(d, name, new=want, expect=seen)
        except JoinError as e:
            return _err(e)
        # the answer carries the recovery words: never cached
        return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.get("/api/join/{dep}/portable")
    def portable(dep: str):
        """Identities you already hold on OTHER archives that can join this one with the same keys."""
        try:
            return {"archive": dep, "identities": svc.portable_identities(dep)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/set-aside")
    def set_aside(dep: str, identity: str = Form(...), confirm: str = Form("")):
        """Set aside an identity that was never sent a join request: retired in the vault (keys kept), its room
        folder moved to `.set-aside/`, the active pointer cleared when it named it. `confirm=set-aside` is the
        person's own click; nothing is deleted, and “Add from vault” takes it back."""
        try:
            if confirm.strip() != "set-aside":
                raise JoinError("setting an identity aside needs confirm=set-aside")
            out = svc.set_aside(dep, identity.strip())
        except JoinError as e:
            return _err(e)
        if forget is not None:
            try:
                forget(dep, out["identity"])
            except Exception:  # noqa: BLE001 — a cache that does not drop is not a reason the set-aside failed
                pass
        return out

    @app.post("/api/join/{dep}/reuse")
    def reuse(dep: str, from_archive: str = Form(...), identity: str = Form(...), confirm: str = Form(""),
              label: str = Form("")):
        """Join this archive with the keys of an identity held on `from_archive` — the same address on both.
        `confirm=same-address` is required: it is the person's acknowledgement that the two seats become
        visibly one person, which no later step can undo."""
        try:
            if confirm.strip() != "same-address":
                raise JoinError("joining with an identity you already have puts the SAME address on both "
                                "archives, so anyone can see they are one person — confirm with "
                                "confirm=same-address")
            return svc.reuse(dep, from_archive.strip(), identity.strip(), label.strip() or None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/backup-material")
    def backup_material(dep: str, identity: str = Query(""), form_identity: str = Form("", alias="identity")):
        """The keys, for the page to encrypt into a backup file — the one response besides the mint's that
        carries them. A same-origin POST (never a GET a link or a cache could replay), answered `no-store`."""
        try:
            s, d = _at(svc, dep)
            with _as(s, d, identity, form_identity):
                out = s.backup_material(d)
        except JoinError as e:
            return _err(e)
        return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.post("/api/join/{dep}/confirm-file")
    def confirm_file(dep: str, filename: str = Form(...), address: str = Form(...),
                     enc_public_hex: str = Form(""), pq: str = Form(""), identity: str = Query(""),
                     form_identity: str = Form("", alias="identity")):
        """The encrypted backup file is saved: its public fingerprint and file name, nothing secret. `pq=1` says the
        file carries the PQ words (a born-native identity's file must, N5)."""
        try:
            s, d = _at(svc, dep)
            with _as(s, d, identity, form_identity):
                ack = s.confirm_file(d, filename, address.strip(), enc_public_hex.strip(),
                                     pq_words=pq.strip().lower() in ("1", "true", "yes"))
            return {k: ack.get(k) for k in ("name", "kinds", "fingerprint", "backed_up_at")}
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/confirm-words")
    async def confirm_words(dep: str, request: Request, identity: str = Query("")):
        """The backup is the recovery words (12 or 24) on paper: `w<N>=<word>` for the positions the mint asked about. Nothing
        typed here is echoed back, and a mismatch names neither a word nor which position is wrong; too many wrong checks
        for one identity are answered 429 for a while."""
        form = await request.form()
        checks = {k[1:]: v for k, v in form.items() if k.startswith("w") and k[1:].isdigit()}
        # a born-native identity's PQ words, `p<N>=<word>` (N5): the other half of its backup
        pq_checks = {k[1:]: v for k, v in form.items() if k.startswith("p") and k[1:].isdigit()}
        who = str(form.get("identity") or "")

        def run():
            # vault reads, key derivation and the identity lock: off the event loop
            s, d = _at(svc, dep)
            with _as(s, d, identity, who):
                return s.confirm_words(d, checks, pq_checks=pq_checks)
        try:
            ack = await run_in_threadpool(run)
            return {k: ack.get(k) for k in ("name", "kinds", "fingerprint", "backed_up_at")}
        except TooManyAttempts as e:
            return JSONResponse(status_code=429, content={"error": str(e)})
        except JoinError as e:
            return _err(e)

    # HO4: a handover package opens BEFORE any identity exists. The passphrase reaches this local server for the call only
    # (design §6.2); no route here logs with captured locals, and every refusal is a fixed sentence (handover_open.py).
    from . import handover_open as ho
    ledger = ho.Ledger(svc.root)

    def _refused(e: "ho.OpenRefused") -> JSONResponse:
        return JSONResponse(status_code=e.status, content={"error": str(e)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/handover/peek")
    async def handover_peek(package: str = Form(...)):
        """The package's public header and whether this room opened it before. No passphrase."""
        try:
            return JSONResponse(await run_in_threadpool(ho.peek, package, ledger), headers={"Cache-Control": "no-store"})
        except ho.OpenRefused as e:
            return _refused(e)

    @app.post("/api/handover/open")
    async def handover_open(package: str = Form(...), passphrase: str = Form(...)):
        """Open a person's handover package with its passphrase: the manifest (public data), the still-encrypted inner backup
        the page opens with the same passphrase, a prefill for the join and, on a second open, a finding. `no-store`."""
        try:
            out = await run_in_threadpool(ho.open_for_join, package, passphrase, ledger)
        except ho.OpenRefused as e:
            return _refused(e)
        return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.post("/api/join/{dep}/restore")
    def restore(dep: str, words: str = Form(...), enc_private_hex: str = Form(""), intake_url: str = Form(""),
                label: str = Form(""), join: str = Form(""), deployment: str = Form(""), package: str = Form(""),
                pq_words: str = Form(""), never_second: str = Form(""), one_phrase: str = Form(""),
                pair_ok: str = Form("")):
        """“I have my recovery words” (or my backup file, which the PAGE opens with its password and sends as the words
        plus `enc_private_hex`): bring a seated identity back on `dep` — or, with `join=1`, file
        an ordinary join request with them when the chain does not seat the address. The words travel from the
        page to this server on 127.0.0.1 and into the vault; no response carries them.

        `pq_words` (N5): a born-native identity's 24 PQ words, checked against the key its principal publishes before
        they are accepted. Without them such an identity gets its signing back and nothing sealed to its PQ-seed key,
        and the answer says so (`pq_words_missing`).

        `@own` names no archive: the identity comes back with none (own_identity.py `bring_back`). Only there may the
        person say that they never had a second phrase (`never_second`); a refusal that lets them say it carries
        `second_phrase_needed`. A refusal with `unchecked_pair` asks before two phrases nothing can check replace such an
        identity; `pair_ok=yes` is the answer. `one_phrase=1` goes with a backup file that says it for them."""
        marked_file, pair = one_phrase.strip() == "1", pair_ok.strip() == "yes"
        try:
            if never_second.strip() and dep != OWN:
                raise JoinError("say that there never was a second phrase with no archive named. Nothing was changed")
            if dep == OWN:
                out = svc.own.bring_back(words, enc_private_hex=enc_private_hex or None, pq_words=pq_words or None,
                                         label=label or None, never_second=never_second, one_phrase=marked_file,
                                         pair_ok=pair)
            else:
                out = svc.restore(dep, words, enc_private_hex=enc_private_hex or None, pq_words=pq_words or None,
                                  published=published,
                                  intake_url=intake_url or None, label=label or None,
                                  join=join.strip().lower() in ("1", "true", "yes"), collect=collect, forget=forget,
                                  intake_name=deployment or None, one_phrase="file" if marked_file else None,
                                  pair_ok=pair)
            if package.strip():      # a restore that came from an opened handover package: it is used now (public fingerprint only)
                marked = False
                try:
                    marked = ledger.mark_restored(package.strip().lower(), out.get("address") if isinstance(out, dict) else None)
                except (OSError, ValueError, TypeError):      # the identity IS restored: a note that cannot be written must not turn that into an error
                    marked = False
                if not marked and isinstance(out, dict):
                    out = dict(out, package_note=ho.MSG_NOT_MARKED)
            return out
        except NotSeated as e:
            return JSONResponse(status_code=409, content={"error": str(e), "unseated": True, "address": e.address,
                                                          "second_phrase_needed": e.words_alone})
        except UncheckedPair as e:
            return JSONResponse(status_code=409, content={"error": str(e), "unchecked_pair": True})
        except SecondPhraseNeeded as e:
            return JSONResponse(status_code=409, content={"error": str(e), "second_phrase_needed": True})
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/deposit")
    def deposit(dep: str, intake_url: str = Form(...), deployment: str = Form(""),
                invite: str = Form(""), identity: str = Query(""),
                form_identity: str = Form("", alias="identity"), full_name: str = Form("")):
        try:
            with _as(svc, dep, identity, form_identity):
                return svc.deposit(dep, intake_url, deployment or None, invite or None,
                                   full_name=full_name or None)
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/poll")
    def poll(dep: str, identity: str = Query(""), form_identity: str = Form("", alias="identity")):
        try:
            with _as(svc, dep, identity, form_identity):
                return svc.poll(dep)
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/bind-principal")
    def bind_principal(dep: str, identity: str = Query(""), form_identity: str = Form("", alias="identity")):
        try:
            with _as(svc, dep, identity, form_identity):
                return svc.bind_principal_channel(dep)
        except JoinError as e:
            return _err(e)

    @app.get("/api/join/{dep}/principal-channel")
    def principal_channel(dep: str, identity: str = Query("")):
        try:
            with _as(svc, dep, identity):
                return svc.principal_channel_state(dep)
        except JoinError as e:
            return _err(e)

    @app.post("/api/join/{dep}/register")
    def register(dep: str, identity: str = Query(""), form_identity: str = Form("", alias="identity")):
        try:
            with _as(svc, dep, identity, form_identity):
                return svc.register_keys(dep)
        except JoinError as e:
            return _err(e)
