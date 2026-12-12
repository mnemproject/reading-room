"""Agent environments over HTTP (readingroom/environments.py, docs/agent-environments.md).

    GET  /agents/new                       department → candidates → pick → create
    GET  /api/environments                 "you" + every agent environment (environment.json, running, schedule)
    POST /api/environments/<slug>/start    start that agent's room when it is down; answers its url
    POST /api/agents/candidates            {department, count} → {token, candidates:[{index,name,slug,address}]}
    POST /api/agents/create                {token, pick, name?, deployment?} → the new environment

NO RESPONSE CARRIES A SEED. Candidates are minted in memory and held under a one-time token; `create` writes only
the picked one into the new environment's own vault. Nothing here registers on chain or creates a scheduled task.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .environments import DEPARTMENTS, CandidateStore, Environments, EnvironmentError_, slug_for


def _err(e: Exception, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": str(e)})


def mount_environments(app: FastAPI, envs: Environments, candidates: CandidateStore, *,
                       deployments, this_agent: Optional[dict], home_url: str) -> None:
    """`deployments()` lists the archives this room holds (the default deployment for a new agent);
    `this_agent` is the environment this room serves, or None in the person's own room."""

    @app.get("/agents/new", response_class=HTMLResponse)
    def agents_new_page() -> HTMLResponse:
        return app.state.render("agents_new.html", departments=list(DEPARTMENTS))

    @app.get("/api/environments")
    def environments():
        you = {"slug": None, "label": "you", "url": home_url, "current": this_agent is None}
        rows, skipped = [], []
        for env in envs.list(skipped):
            env["current"] = bool(this_agent and this_agent.get("slug") == env["slug"])
            rows.append(env)
        return {"you": you, "agents": rows, "this_agent": this_agent, "departments": list(DEPARTMENTS),
                "deployments": deployments(), "skipped": skipped}

    @app.post("/api/environments/{slug}/start")
    def start(slug: str):
        try:
            return envs.start(slug)
        except EnvironmentError_ as e:
            return _err(e, 409)

    def _refuse_in_agent_room():
        if this_agent is not None:
            return _err(EnvironmentError_("agents are made from the person's own room, not from an agent's"), 409)
        return None

    @app.post("/api/agents/candidates")
    def offer(body: dict = Body(default_factory=dict)):
        if (r := _refuse_in_agent_room()) is not None:
            return r
        try:
            return candidates.offer(body.get("department") or "", body.get("count", 5))
        except EnvironmentError_ as e:
            return _err(e)

    @app.post("/api/agents/create")
    def create(body: dict = Body(default_factory=dict)):
        if (r := _refuse_in_agent_room()) is not None:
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

