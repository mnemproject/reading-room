""""Set up my mnembyte home" (readingroom/mnembyte_setup.py; docs/mnembyte-setup.md).

    GET  /set-up-mnembyte                              the page
    POST /set-up-mnembyte/connect/<act>                the connect form's acts, on this page (mnembyte_connect_api.py)

  FORMS. They answer with the page, or with JSON to `Accept: application/json` (a chat). They stage; nothing is saved to the home.
    POST /set-up-mnembyte/place    {book}                      which place the channel goes into
    POST /set-up-mnembyte/channel  {target, title, medium}     name the first channel
    POST /set-up-mnembyte/work     {target, title, file}       bring in one piece
    POST /set-up-mnembyte/license  {target, preset, name}      its license, and how to name the person
  `target` is the fingerprint of the target card the person was shown.

  THE PERSON'S, only with a browser's own `Sec-Fetch-Site: same-origin`. A chat never calls these.
    POST /set-up-mnembyte/start
    POST /set-up-mnembyte/connect/open, …/forget               also on /connect-mnembyte
    POST /set-up-mnembyte/step/<step>/<act>                    accept {digest}, skip, reopen, take-back, did
    POST /set-up-mnembyte/save     {target, message, path…, identity, seen, confirm…}      sign and save

  THE CHAT'S
    GET  /api/mnembyte-setup                           every step as it really is, the accepted task, the place and its card
    POST /api/mnembyte-setup/<step>/<act>              claim, alive, release, done: as in wizards_api.py

It is not in an agent's room and not for an inbox processor: a home is a person's."""
from __future__ import annotations

from typing import Any, Callable, List, Optional

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .mnembyte_connect import ConnectError
from .mnembyte_connect_api import mount_mnembyte_connect, persons_only
from .mnembyte_connect_words import PROBLEMS as CONNECT_PROBLEMS
from .mnembyte_setup import PERSON_SAYS, SKIPPABLE, MnembyteSetup, SetupError, Unlinked
from .mnembyte_setup_words import LICENSES, MEDIUMS, PROBLEMS, STEPS, WORDS
from .staging_api import _remove_spool, _spool_to_disk
from .wizards import WizardError, WizardNotFound
from .wizards_api import CHAT, body_of, chat_act

HERE = "/set-up-mnembyte"
API = "/api/mnembyte-setup"
PERSON = ("accept", "skip", "reopen", "take-back", "did")


def mount_mnembyte_setup(app: FastAPI, svc: MnembyteSetup) -> None:
    def view(site: str) -> dict:
        """The steps as the page and a chat see them. `now` is the one to do next."""
        f, run = svc.facts(), svc.run()
        rows = []
        for c in (run or {}).get("conversations", []):
            row = {**c, "words": STEPS[c["id"]], "skippable": c["id"] in SKIPPABLE}
            if c["id"] == "making" and f["making"] is None and c["state"] != "skipped":
                row["state"] = "unread" if f["making_unread"] else "unavailable"
            rows.append(row)
        now = next((r["id"] for r in rows if r["state"] in ("offered", "accepted", "working")), None)
        finished = bool(rows) and not f["problem"] and now is None and all(r["state"] in ("done", "skipped", "unavailable") for r in rows)
        return {"steps": rows, "now": now, "finished": finished, "facts": f, "run": run and run["id"], "site": site}

    def cards(v: dict) -> dict:
        """What the open step needs to be done: its target card, and for the last one what waits."""
        f, out = v["facts"], {}
        if f["place"] is None or f["problem"] or v["now"] not in ("channel", "work", "license", "save"):
            return out
        where = {"channel": "/market/channels", "work": svc.files_folder(), "license": "/licenses/presets", "save": None}[v["now"]]
        out["card"] = svc.card(where, STEPS[v["now"]]["title"])
        if v["now"] == "save":
            try:
                out["waiting"] = svc.waiting()
            except Exception:  # noqa: BLE001 — the store or the chain does not answer
                raise SetupError("unreadable") from None
        return out

    def behind(f: dict) -> list:
        """`[(the word, what is said, the place to look into)]` about work that was left somewhere unsaved."""
        out = [("left", WORDS["left"], None)] if f["left"] else [("left_maybe", WORDS["left_maybe"], None)] if f["left_maybe"] else []
        out += [("left_place", WORDS["left_place"].format(place=p["name"]), p["book"]) for p in f["left_places"]]
        if f["left_home"]:
            word = "left_home" if f["left_home_sure"] else "left_home_maybe"
            out.append((word, WORDS[word].format(home=f["left_home"]), None))
        return out

    def said(word: str, why: str = "") -> str:
        try:
            site = svc.connect.site
        except ConnectError:
            site = ""
        return PROBLEMS[word].format(site=site, why=why).strip()

    def draw(*, setup_problem: str = "", confirm: Optional[list] = None, typed: Optional[dict] = None, notice: str = "", **c: Any) -> Any:
        """The whole page. `c` is the connect form's own part (mnembyte_connect_api.page)."""
        ctx: dict = {"steps": [], "now": None, "finished": False, "facts": svc.facts(), "run": None, "site": c["site"]}
        try:
            if c["site"]:
                ctx = view(c["site"])
                ctx.update(cards(ctx))
        except WizardError as e:
            setup_problem = setup_problem or said("run", str(e))
        except SetupError as e:
            setup_problem = setup_problem or said(e.word, e.why)
        if not setup_problem and ctx["facts"]["problem"]:
            setup_problem = said(ctx["facts"]["problem"])
        ctx["open_step"] = ctx.pop("now")                    # `now` is the connection, in the connect form
        return app.state.render("mnembyte_setup.html", **{**ctx, **c}, w=lambda word, **v: WORDS[word].format(
            site=c["site"], **v), setup_problem=setup_problem, notice=notice, behind=behind(ctx["facts"]), confirm=confirm or [], typed=typed or {}, mediums=MEDIUMS, licenses=LICENSES)

    page = mount_mnembyte_connect(app, svc.connect, here=HERE + "/connect", home=HERE, show=draw, after=svc.fresh)

    def did(request: Request, act: Callable[[], Any], step: str = "", **typed: Any) -> Any:
        """Do it, and answer with the page or with JSON."""
        as_json = "application/json" in (request.headers.get("accept") or "")
        try:
            got = act()
        except Unlinked as e:
            return page(confirm=e.paths, typed=typed)
        except (SetupError, WizardError, ConnectError) as e:
            text = said(e.word, e.why) if isinstance(e, SetupError) else said("run", str(e)) if isinstance(e, WizardError) \
                else said("site_says", CONNECT_PROBLEMS.get(e.word, ""))
            if as_json:
                return JSONResponse(status_code=409, content={"error": text})
            return page(setup_problem=text, typed=typed)
        if as_json:
            return got or {"ok": True}
        if isinstance(got, dict) and got.get("notice"):
            return page(notice=got["notice"])
        return RedirectResponse(HERE + (f"#step-{step}" if step else ""), status_code=303)

    def persons(request: Request, act: Callable[[], Any], step: str = "", **typed: Any) -> Any:
        return persons_only(request, HERE) or did(request, act, step, **typed)

    @app.post(HERE + "/start")
    def start(request: Request):
        return persons(request, lambda: svc.start() and None)

    @app.post(HERE + "/step/{step}/{act}")
    def step_act(step: str, act: str, request: Request, digest: str = Form("")):
        if act not in PERSON:
            return JSONResponse(status_code=404, content={"error": "no such action"})
        return persons(request, lambda: svc.step(act, step, digest), step if step in STEPS else "")

    @app.post(HERE + "/place")
    def place(request: Request, book: str = Form("")):
        return did(request, lambda: svc.pick(book), "channel")

    @app.post(HERE + "/channel")
    def channel(request: Request, target: str = Form(""), title: str = Form(""), medium: str = Form("")):
        return did(request, lambda: svc.name_channel(target, title, medium), "channel", title=title, medium=medium)

    @app.post(HERE + "/work")
    async def work(request: Request, target: str = Form(""), title: str = Form(""), file: Optional[UploadFile] = File(None)):
        if file is None or not file.filename:
            def nothing() -> None:
                raise SetupError("no_file")
            return await run_in_threadpool(did, request, nothing, "work", title=title)
        name, path = file.filename, await _spool_to_disk(file)
        try:
            return await run_in_threadpool(lambda: did(request, lambda: svc.bring_in(target, title, name, path), "work", title=title))
        finally:
            _remove_spool(path)

    @app.post(HERE + "/license")
    def license_(request: Request, target: str = Form(""), preset: str = Form(""), name: str = Form("")):
        return did(request, lambda: svc.license(target, preset, name), "license", preset=preset, name=name)

    @app.post(HERE + "/save")
    def save(request: Request, target: str = Form(""), message: str = Form(""), path: List[str] = Form([]), identity: str = Form(""),
             seen: str = Form(""), confirm: List[str] = Form([])):
        return persons(request, lambda: svc.save(target, message, path, identity, seen, confirm), "save", message=message)

    # a reload after a form that answered with a problem
    @app.get(HERE + "/{act:path}")
    def reloaded(act: str):
        return RedirectResponse(HERE, status_code=303)

    # ---- for a chat -------------------------------------------------------------------------------------------------

    @app.get(API)
    def for_a_chat():
        try:
            v = view(svc.connect.site)
            f = v["facts"]
            out = {"page": HERE, "started": v["run"] is not None, "finished": v["finished"], "now": v["now"],
                   "steps": [{k: r.get(k) for k in ("id", "title", "state", "done_when", "result", "claim")} for r in v["steps"]],
                   "archive": f["archive"], "opened": f["opened"], "places": f["places"], "place": f["place"],
                   **{k: f[k] and f[k].get("path", f[k].get("label")) for k in ("channel", "work", "license")}, "saved": f["saved"],
                   "can_open": f["can_open"], "left": f["left"], "left_home": f["left_home"], "left_places": f["left_places"],
                   "not_saved": [text for _, text, _ in behind(f)],
                   "problem": said(f["problem"]) if f["problem"] else "", "task": None}
            if v["run"]:
                out["task"] = svc.wizards.next(svc.archive, v["run"])["next"]
            return {**out, **cards(v)}
        except SetupError as e:
            return JSONResponse(status_code=409, content={"error": said(e.word, e.why), "page": HERE})
        except (WizardError, ConnectError) as e:
            return JSONResponse(status_code=409, content={"error": str(e), "page": HERE})

    @app.post(API + "/{step}/{act}")
    async def chat(step: str, act: str, request: Request):
        b = await body_of(request)
        if act not in CHAT or b is None:
            return JSONResponse(status_code=404 if act not in CHAT else 400, content={"error": "claim, alive, release or done, as JSON"})

        def go() -> Any:
            svc.fresh()
            if act == "done" and step in PERSON_SAYS:
                return JSONResponse(status_code=409, content={"error": f"only the person says this is done, on {HERE}. Release it"})
            if act == "done" and svc.facts()["problem"]:
                return JSONResponse(status_code=409, content={"error": said(svc.facts()["problem"])})
            try:
                return chat_act(svc.wizards, act, svc.at(step), b)
            except (WizardError, ConnectError) as e:
                return JSONResponse(status_code=404 if isinstance(e, WizardNotFound) else 409, content={"error": str(e)})
        return await run_in_threadpool(go)
