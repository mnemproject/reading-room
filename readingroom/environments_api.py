"""Agent environments over HTTP (readingroom/environments.py, docs/agent-environments.md).

    GET  /agents/new                       department → candidates → pick → create
    GET  /api/environments                 "you" + every agent environment (environment.json, running, schedule)
    POST /api/environments/<slug>/start    start that agent's room when it is down; answers its url
    POST /api/environments/<slug>/package  {path, replace?} record the agent's sealed agent-move package (public header only)
    GET  /api/environments/<slug>/registration/<step>?intake_url=   AG2: the target card for deposit | bind | register
    POST /api/environments/<slug>/registration/<step>   {confirm:{word:"yes",fingerprint}, intake_url?} the person's word, then the write
    POST /api/environments/<slug>/registration/poll     read the intake for the custodian's answer (no write)
    POST /api/agents/candidates            {department, count} → {token, candidates:[{index,name,slug,address}]}
    POST /api/agents/create                {token, pick, name?, deployment?} → the new environment

NO RESPONSE CARRIES A SEED. Candidates are minted in memory and held under a one-time token; `create` writes only
the picked one into the new environment's own vault. Nothing here registers on chain by itself (AG2's routes need the person's word) or creates a scheduled task.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import environments as _environments
from .chain_awake import ChainAsleep, asleep_response
from .environments import DEPARTMENTS, CandidateStore, Environments, EnvironmentError_, PackageExists, slug_for


def _err(e: Exception, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": str(e)})


def mount_environments(app: FastAPI, envs: Environments, candidates: CandidateStore, *,
                       deployments, this_agent: Optional[dict], home_url: str) -> None:
    """`deployments()` lists the archives this room holds (the default deployment for a new agent);
    `this_agent` is the environment this room serves, or None in the person's own room."""

    @app.get("/agents/new", response_class=HTMLResponse)
    def agents_new_page() -> HTMLResponse:
        return app.state.render("agents_new.html", departments=list(DEPARTMENTS),
                                agent_capability=_environments.agents_capability())

    @app.get("/api/environments")
    def environments():
        you = {"slug": None, "label": "you", "url": home_url, "current": this_agent is None}
        rows, skipped = [], []
        for env in envs.list(skipped):
            env["current"] = bool(this_agent and this_agent.get("slug") == env["slug"])
            rows.append(env)
        return {"you": you, "agents": rows, "this_agent": this_agent, "departments": list(DEPARTMENTS),
                "deployments": deployments(), "skipped": skipped,
                "agent_environments": _environments.agents_capability()}

    @app.post("/api/environments/{slug}/start")
    def start(slug: str):
        if (r := _refuse_unsupported()) is not None:      # a copied agent folder on Windows: say why, not "run setup"
            return r
        try:
            return envs.start(slug)
        except EnvironmentError_ as e:
            return _err(e, 409)

    def _refuse_in_agent_room():
        if this_agent is not None:
            return _err(EnvironmentError_("agents are made from the person's own room, not from an agent's"), 409)
        return None

    def _refuse_unsupported():
        if not _environments.agents_supported():
            return _err(EnvironmentError_(_environments.AGENTS_UNSUPPORTED), 409)
        return None

    @app.post("/api/environments/{slug}/package")
    def package(slug: str, body: dict = Body(default_factory=dict)):
        """{path}: record a sealed agent-move package the person made (the passphrase stays with them)."""
        if (r := _refuse_in_agent_room()) is not None:
            return r
        try:
            return envs.attach_package(slug, body.get("path"), replace=body.get("replace") is True)
        except PackageExists as e:
            return _err(e, 409)
        except EnvironmentError_ as e:
            return _err(e)

    # ONE object for the room's life, made here at mount, before any request can race to make two: its cards (nonces)
    # and per-agent locks live in it, so a click must reach the same object the card came from. A test may set
    # `app.state.agent_registration` afterwards: the routes read it from there on every call.
    from .agent_registration import AgentRegistration
    if getattr(app.state, "agent_registration", None) is None:
        app.state.agent_registration = AgentRegistration(envs)

    def _reg():
        return app.state.agent_registration

    @app.get("/api/environments/{slug}/registration/{step}")
    def registration_card(slug: str, step: str, intake_url: str = ""):
        if (r := _refuse_in_agent_room()) is not None:
            return r
        try:
            return _reg().preview(slug, step, intake_url)
        except EnvironmentError_ as e:
            return _err(e)

    @app.post("/api/environments/{slug}/registration/poll")
    def registration_poll(slug: str):
        if (r := _refuse_in_agent_room()) is not None:
            return r
        try:
            return _reg().poll(slug)
        except EnvironmentError_ as e:
            return _err(e)

    @app.post("/api/environments/{slug}/registration/{step}")
    def registration_act(slug: str, step: str, body: dict = Body(default_factory=dict)):
        if (r := _refuse_in_agent_room()) is not None:
            return r
        try:
            return _reg().act(slug, step, body)
        except ChainAsleep as e:
            return asleep_response(e)
        except EnvironmentError_ as e:
            return _err(e)

    @app.post("/api/agents/candidates")
    def offer(body: dict = Body(default_factory=dict)):
        if (r := _refuse_in_agent_room() or _refuse_unsupported()) is not None:
            return r
        try:
            return candidates.offer(body.get("department") or "", body.get("count", 5))
        except EnvironmentError_ as e:
            return _err(e)

    @app.post("/api/agents/create")
    def create(body: dict = Body(default_factory=dict)):
        if (r := _refuse_in_agent_room() or _refuse_unsupported()) is not None:
            return r
        from mnem_core.operator_vault import VaultError
        try:
            # the deployment is checked BEFORE the token is spent: a typo must not cost the person their names
            if body.get("name"):
                slug_for(str(body["name"]).strip().lower(), "xxxx")     # a bad typed name: refused, token kept
            held = deployments()
            deployment = body.get("deployment") or (held[0] if len(held) == 1 else None)
            if not deployment or deployment not in held:
                raise EnvironmentError_("the agent belongs to an archive this room holds: "
                                        + (", ".join(held) if held else "join one first"))
            department, corpus_name, keys = candidates.take(body.get("token"), body.get("pick"))
            name = (body.get("name") or "").strip().lower() or corpus_name
            try:
                return envs.create(department=department, name=name, keys=keys, deployment=deployment)
            finally:
                keys.clear()
        except EnvironmentError_ as e:
            return _err(e)
        except (ValueError, VaultError) as e:      # the vault's own refusals name paths and names, never a key
            return _err(e)

