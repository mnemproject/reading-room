"""The "Connect to mnembyte" page (readingroom/mnembyte_connect.py; docs/connect-protocol.md).

    GET  /connect-mnembyte                       the page
    POST /connect-mnembyte/review {code, name}   shows the site and what would be sent; sends nothing
    POST /connect-mnembyte/send   {token}        the person's yes: makes the key and sends it
    POST /connect-mnembyte/ask                   asks the site how it stands
    POST /connect-mnembyte/open   {home}         "it is mine": opens the home
    POST /connect-mnembyte/forget                stops using the key here

"Set up my mnembyte home" (mnembyte_setup_api.py) has the same acts on its own page: `here` is where they are posted, `home` the page
they lead back to, and `show` draws it.

No form names a site: it is the room's own setting. Every write needs the same-origin signal, like every write here;
`open` and `forget` need the person's own click (`persons_only`)."""
from __future__ import annotations

import platform
from typing import Any, Callable, Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import mnembyte_connect as mc
from .mnembyte_connect_words import PROBLEMS, STATES, WORDS
from .mnembyte_setup_words import PROBLEMS as SETUP_PROBLEMS
from .mnembyte_setup_words import WORDS as SETUP

HERE = "/connect-mnembyte"


def _suggested_name() -> str:
    """This computer's own name if it will do as one. It is only put in the box; the person sees it and sends it or not."""
    try:
        return mc.clean_name(platform.node().split(".")[0][:32])
    except mc.ConnectError:
        return ""


def persons_only(request: Request, where: str) -> Optional[JSONResponse]:
    """The refusal, unless this is a click on this room's own page (`Sec-Fetch-Site`, which a page's script cannot set and curl does not)."""
    if request.headers.get("sec-fetch-site") == "same-origin" and getattr(request.state, "room_processor", None) is None:
        return None
    return JSONResponse(status_code=403, content={"error": f"{SETUP_PROBLEMS['click']} ({where})"})


def mount_mnembyte_connect(app: FastAPI, svc: mc.MnembyteConnect, *, here: str = HERE, home: str = "",
                           show: Optional[Callable[..., Any]] = None, after: Callable[[], None] = lambda: None) -> Callable[..., Any]:
    """Without `home` this is the page of its own; with it, opening the home leads back there and not into the home. `after` is
    called when an act is over. Returns the page's own function; what it is given beside its own goes to `show`."""
    back_to = home or here
    show = show or (lambda **ctx: app.state.render("mnembyte_connect.html", setup_link=SETUP["to_connect"] if hasattr(app.state, "mnembyte_setup") else "", **ctx))

    def page(problem: str = "", *, review: Optional[dict] = None, name: Optional[str] = None, **more: Any) -> Any:
        try:
            site = svc.site
            now = svc.current()
        except mc.ConnectError as e:
            site, now, problem = "", None, e.word
        resp = show(t=lambda word, **v: WORDS[word].format(site=site, **v), states=STATES, here=here, back_to=back_to,
                    can_open=svc.opener is not None, no_open=SETUP["no_open_yet"],
                    site=site, now=now, live=bool(now and now["state"] in mc.OPEN), review=review,
                    problem=PROBLEMS.get(problem, ""), given=_suggested_name() if name is None else name, **more)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def done(act: Callable[[], Any], **back: Any) -> Any:
        try:
            where = act()
        except mc.ConnectError as e:
            after()
            return page(e.word, **back)
        after()
        inside = not home and isinstance(where, str) and where.startswith("/") and where[1:2] not in ("/", "\\")
        return RedirectResponse(where if inside else back_to, status_code=303)

    @app.get(back_to)
    def connect_page():
        return page()

    @app.get(here + "/{act}")
    def reloaded(act: str):
        return RedirectResponse(back_to, status_code=303)

    @app.post(here + "/review")
    def review(code: str = Form(""), name: str = Form("")):
        try:
            return page(review=svc.review(code, name))
        except mc.ConnectError as e:
            return page(e.word, name=name)

    @app.post(here + "/send")
    def send(token: str = Form("")):
        return done(lambda: svc.send(token))

    @app.post(here + "/ask")
    def ask():
        return done(svc.ask)

    # only the person: whether the home is theirs is their answer, and forgetting the key loses what was not saved
    @app.post(here + "/open")
    def open_home(request: Request, home: str = Form("")):
        return persons_only(request, back_to) or done(lambda: svc.open(home))

    @app.post(here + "/forget")
    def forget(request: Request):
        return persons_only(request, back_to) or done(svc.forget)

    return page
