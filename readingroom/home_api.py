"""Home routes: archives → books with live anchor info, plus request-access filing."""
from __future__ import annotations

from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse

from . import your_folder
from .books import BookService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_home(app: FastAPI, svc: BookService, namespaces=None, room=None, offer=None) -> None:
    @app.get("/api/archives")
    def archives(brief: int = 0):
        return svc.archives_brief() if brief else svc.archives()

    @app.get("/api/archives/{archive}/holdings")
    def holdings(archive: str):
        try:
            h = svc.holdings(archive)
        except JoinError as e:
            return _err(e)
        # THE PAGE GROUPS BY NAMESPACE (organization plan O17: no projects as a grouping): the same tree `/n/` reads,
        # with archived books and namespaces left out (O11) and the person's seat on each. `holdings()` itself is
        # untouched, so a book addressed directly still opens. A tree that cannot be built leaves `by_namespace`
        # out and the page says so; it never hides a book on a guess.
        ns = namespaces() if callable(namespaces) else None
        if ns is not None:
            try:
                # the stars sort the home (a star may be on a namespace); a star set that cannot be read sorts nothing
                rs = room() if callable(room) else None
                stars = None
                if rs is not None:
                    try:
                        stars = rs.starred_channels(archive)
                    except Exception:  # noqa: BLE001 — unknown, said as such
                        stars = None
                h["by_namespace"] = ns.home_groups(archive, h, starred=stars)
            except Exception as e:  # noqa: BLE001 — the holdings still answer
                h["by_namespace_error"] = f"{type(e).__name__}: {e}"
        # "YOUR FOLDER" (Archivist setup plan §3A.6, N6): the person's one namespace under parann/<archive>/, read from the
        # seats just read; a seat not there yet is "being made", never an error (readingroom/your_folder.py)
        try:
            h["your_folder"] = your_folder.view(archive, h.get("by_namespace"), h.get("by_namespace_error"))
        except Exception:  # noqa: BLE001 — a note on the home never takes the home down
            pass
        # "TRY MNEMBYTE" (hosting design §1a): offered when the PERSON writes in no namespace of any archive the room
        # holds; this archive's seats come from the tree just read, the others' only if this one has none.
        # Seats the chain did not prove offer nothing (mnembyte_offer.view)
        if callable(offer):
            try:
                h["mnembyte_offer"] = offer(archive, h)
            except Exception:  # noqa: BLE001 — an offer never takes the home down
                pass
        return h

    @app.get("/api/archives/{archive}/books")
    def books(archive: str):
        try:
            return svc.books(archive)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/head")
    def head(archive: str, book: str):
        try:
            return svc.head(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/request-book")
    def get_request_book(archive: str):
        try:
            # the candidates ride along: `books()` withholds every request-labelled book, so this
            # panel is the only place their uuids surface — and `set_request_book` needs one
            return {**(svc.request_book(archive) or {}),
                    "candidates": svc.request_book_candidates(archive)}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/request-book")
    def set_request_book(archive: str, book: str = Form(...), channel: int = Form(...)):
        try:
            return svc.set_request_book(archive, book, channel)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/request-poll")
    def get_request_poll(archive: str):
        try:
            return svc.request_poll(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/request-poll")
    def set_request_poll(archive: str, seconds: int = Form(...)):
        try:
            return svc.set_request_poll(archive, seconds)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/settings")
    def get_settings(archive: str):
        try:
            return svc.chain_door(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/settings")
    def set_settings(archive: str, chain_door: str = Form(...)):
        try:
            return svc.set_chain_door(archive, chain_door)
        except JoinError as e:
            return _err(e)

    @app.get("/api/anchoring")
    def anchoring_status():
        """What the bottom bar reads. Cheap by construction — it counts files in the open window's
        directory and reports the in-flight commit; no chain read, no clone. A lane that has never been
        opened this session simply is not in `lanes`, and the bar reads idle."""
        try:
            return svc.anchoring.status()
        except Exception as e:  # noqa: BLE001 — the bar must never take a page down
            return {"state": "idle", "note": "", "waiting": 0, "committing": 0, "owed": 0,
                    "last": None, "lanes": [], "error": f"{type(e).__name__}: {e}"}

    @app.post("/api/anchoring/flush")
    def anchor_now(archive: str = Form("")):
        """Close the open window now instead of waiting out the cadence — the bar's “anchor now”.

        The window is there so a burst costs one anchor, not so a single ask waits eighteen seconds."""
        try:
            return {"flushed": svc.anchoring.flush(archive or None), "state": svc.anchoring.status()}
        except Exception as e:  # noqa: BLE001
            return _err(JoinError(f"{type(e).__name__}: {e}"))

    @app.get("/api/requests/vocabulary")
    def request_vocabulary(archive: str = ""):
        try:
            out = svc.request_vocabulary()
            if archive:
                # the namespace pickers' choices are per archive: the namespaces records have named here
                out["namespaces"] = svc.namespace_choices(archive)
            return out
        except Exception as e:  # noqa: BLE001 — an import problem is a refusal the page can show, not a traceback
            return _err(JoinError(f"{type(e).__name__}: {e}"))

    @app.post("/api/archives/{archive}/requests")
    def file_request(archive: str, kind: str = Form(...), target: str = Form(""),
                     params: str = Form(""), in_reply_to: str = Form(""),
                     label: str = Form(""), description: str = Form(""), identity: str = Form(""),
                     amount: str = Form("")):
        # `identity`, when sent, is the identity the form showed: an ask confirmed as one identity is never
        # filed in another's name (a switch in another tab lands between the two)
        expect = identity.strip()
        if expect:
            acting = svc.join.active_identity(archive)
            if expect != acting:
                now = acting or "no identity (several are here and none is chosen)"
                return _err(JoinError(f"you asked this as {expect}, and the room now acts as {now} — nothing "
                                      f"was filed. Switch back, or fill the form in again."))
        try:
            return svc.file_request(archive, kind, target, params or None, in_reply_to or None,
                                    label or None, description or None, amount=amount or None,
                                    identity=expect or None)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/requests")
    def my_requests(archive: str):
        try:
            return svc.my_requests(archive)
        except JoinError as e:
            return _err(e)
