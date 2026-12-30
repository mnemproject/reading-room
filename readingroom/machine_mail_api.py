"""Machine mail routes (readingroom/machine_mail.py), as the identity the request acts as (`X-Room-Identity`).

    GET  /api/archives/<a>/machine-mail                     this machine's mailbox, whether to ASK for one, its processor
    GET  /api/archives/<a>/mail-book                        the shared mail book: none, asked or ready (`fresh=1`: its request)
    POST /api/archives/<a>/mail-book/{plan,file,use,forget}      ask for one, or for a seat on one: plan shows, file signs
    POST /api/archives/<a>/books/<book>/machine-mail/setup  name, main, processing, every_hours, reuse: staged; needs the
                                                            target card's X-Mnem-Target. The person's.
    POST /api/archives/<a>/machine-mail/settings            main, allow_push. The person's.
    POST /api/archives/<a>/machine-mail/dismiss             "not on this machine" (undo=1 asks again). The person's.
    POST /api/archives/<a>/machine-mail/trust               name, address (or remove=1). The person's.
    GET  /api/archives/<a>/machine-mail/peers               the machines this one can find, with their directory labels
    GET  /api/archives/<a>/machine-mail/inbox               open and held messages
    POST /api/archives/<a>/machine-mail/send                to, body, subject
    POST /api/archives/<a>/machine-mail/reply               id, body: answers, and closes the message here
    POST /api/archives/<a>/machine-mail/done                id: closes it without an answer; clears a held one

A processor's own calls may send, reply and close (server.PROCESSOR_WRITES); whether a message is pushed is the
person's `allow_push`, never the caller's choice."""
from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse

from .chain_awake import ChainAsleep, asleep_response
from .inbox_automation_api import _err, _flag, _processor_of
from .session import JoinError


def mount_machine_mail(app: FastAPI, svc, automation, mail_book) -> None:
    def person(request: Request) -> None:
        if _processor_of(request) is not None:
            raise JoinError("a machine's mailbox, its settings and who it trusts are the person's, never a processor's")

    def status(archive: str, main: bool = False) -> dict:
        out = svc.status(archive, main=main)
        ident = svc.join.active_identity(archive)
        p = automation.processor(archive, ident)
        out["processing"] = {k: p[k] for k in ("enabled", "every_hours", "saved")}
        out["ask"] = not out["dismissed"] and "why" not in out and not (out["configured"] and p["enabled"])
        return out

    @app.get("/api/archives/{archive}/machine-mail")
    def machine_mail(archive: str, main: int = 0):
        try:
            return status(archive, bool(main))
        except JoinError as e:
            return _err(e)

    # plain `def` throughout: these read the chain, wait for locks or push, so they run on the thread pool, never the loop
    @app.post("/api/archives/{archive}/books/{book}/machine-mail/setup")
    def setup(archive: str, book: str, request: Request, name: str = Form(""), main: str = Form(""),
              processing: str = Form(""), every_hours: str = Form(""), reuse: str = Form(""), leave: str = Form("")):
        try:
            person(request)
            if not request.headers.get("x-mnem-target"):
                raise JoinError("show the person the target card for this book (GET …/books/<book>/target-card) and "
                                "send its fingerprint as X-Mnem-Target")
            out = svc.setup(archive, book, name.strip(), main=_flag(main), reuse=bool(_flag(reuse)),
                            leave=bool(_flag(leave)))
            review = [f"/review/{archive}/{book}"] if out["staged"] else []
            if _flag(processing):
                p = automation.person_set(archive, svc.join.active_identity(archive), enabled=True,
                                          every_hours=every_hours or None)
                review += [p["staged_now"]["review"]] if p["changed"] else []
            return {**status(archive), "staged": out["staged"], "reviews": list(dict.fromkeys(review))}
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine-mail/settings")
    def settings(archive: str, request: Request, main: str = Form(""), allow_push: str = Form("")):
        try:
            person(request)
            svc.configure(archive, main=_flag(main), allow_push=_flag(allow_push))
            return status(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine-mail/dismiss")
    def dismiss(archive: str, request: Request, undo: str = Form("")):
        try:
            person(request)
            svc.dismiss(archive, not _flag(undo))
            return status(archive)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine-mail/trust")
    def trust(archive: str, request: Request, name: str = Form(""), address: str = Form(""), remove: str = Form("")):
        try:
            person(request)
            if _flag(remove):
                return svc.untrust(archive, name.strip())
            return svc.trust(archive, name.strip(), address.strip())
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/machine-mail/peers")
    def peers(archive: str):
        try:
            return svc.peers(archive)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/machine-mail/inbox")
    def inbox(archive: str):
        try:
            return JSONResponse(content={"messages": svc.inbox(archive)}, headers={"Cache-Control": "no-store"})
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine-mail/send")
    def send(archive: str, to: str = Form(""), body: str = Form(""), subject: str = Form("")):
        try:
            return svc.send(archive, to.strip(), body, subject.strip() or None)
        except ChainAsleep as e:                    # nothing was staged: the same request may be sent again
            return asleep_response(e)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine-mail/reply")
    def reply(archive: str, id: str = Form(""), body: str = Form("")):      # noqa: A002 — the form's own field name
        try:
            return svc.reply(archive, id, body)
        except ChainAsleep as e:
            return asleep_response(e)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/machine-mail/done")
    def done(archive: str, id: str = Form("")):      # noqa: A002
        try:
            return svc.close(archive, id)
        except JoinError as e:
            return _err(e)

    # THE MAIL BOOK (mail_book.py): the person's, every one of them; `file` signs a request to the custodian
    def book_route(request: Request, fn):
        try:
            person(request)
            return fn()
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/mail-book")
    def mail_book_state(archive: str, request: Request, fresh: int = 0):
        return book_route(request, lambda: mail_book.state(archive, fresh=bool(fresh)))

    @app.post("/api/archives/{archive}/mail-book/plan")
    def mail_book_plan(archive: str, request: Request, book: str = Form(""), namespace: str = Form(""),
                       project_id: str = Form("")):
        return book_route(request, lambda: mail_book.plan(archive, book=book, namespace=namespace, project_id=project_id))

    @app.post("/api/archives/{archive}/mail-book/file")
    def mail_book_file(archive: str, request: Request, digest: str = Form(""), book: str = Form(""),
                       namespace: str = Form(""), project_id: str = Form("")):
        return book_route(request, lambda: mail_book.file(archive, digest, book=book, namespace=namespace,
                                                          project_id=project_id))

    @app.post("/api/archives/{archive}/mail-book/use")
    def mail_book_use(archive: str, request: Request, book: str = Form("")):
        return book_route(request, lambda: mail_book.use(archive, book))

    @app.post("/api/archives/{archive}/mail-book/forget")
    def mail_book_forget(archive: str, request: Request, uuid: str = Form("")):
        return book_route(request, lambda: mail_book.forget(archive, uuid))
