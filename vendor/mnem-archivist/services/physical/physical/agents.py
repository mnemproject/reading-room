"""The `agent` yType — a generalized, BOOK-LOCAL schema for the autonomous agents an operator runs.

The chat_triage_agent / chat_triage_administrator (the self-improvement loop) are the first instances, but the
point is GENERAL: an operator can define any number of agents — each is a SKILL run on a LOOP against the
book's content. The schema captures exactly what the operator needs to (re)start them automatically on
invocation: which skill, whether it loops, and how often.

Why book-local (NOT a bundled/YIP'd global type): it varies PER OPERATOR — each deployment runs different
agents, on their own cadences — so it belongs in the operator's OWN book, not the shared global schema. The
book-local mechanism (`content.book_local_types`) is built for exactly this —
a type defined in the book's `/.ytypes/`, resolved local-first, never touching the global schema. So an agent
record validates against the resolved (base ⊕ agent) schema via the book-local resolver, with no YIP and no
bundle drift. `PrincipalBook.define_agent_type` files this into the book; `file_agent`/`list_agents` record +
read the agent yObjs (in the book's `agents/` area, alongside — not inside — the 7 infra folders, like
`conversations/`). The skill an agent runs is either an INSTALLED skill (by `skill` name) or one stored IN the
book (`skill_source` → a `/ytypes/skill/` bundle), per the operator's choice.
"""
from __future__ import annotations

from typing import Optional
from uuid import UUID, uuid5

AGENT_YTYPE = "/ytypes/agent/"
_AGENT_UUID_NAMESPACE = UUID("a6e7f8a9-0b1c-4d2e-9f30-1a2b3c4d5e6f")

STATUSES = ("active", "paused", "retired")
# HOW a looping agent is (re)started: a timer, or the chain watcher. "loop" = the /loop convention (wake
# every `loop_interval`, mostly to find nothing). "chain_watch" = event-driven: the ONE watcher daemon
# (bootstrap.watcher, ops/watch-channels.py) holds a storage subscription over the agent's
# `reads_channels` and fires the agent only when a watched channel's anchored root actually changes —
# block-latency instead of interval-latency, zero idle wake-ups. An absent field means "loop" (the
# pre-trigger records).
TRIGGERS = ("loop", "chain_watch")
SIGNS_WITH = "identity:signsWith"   # → the agent's own address (its on-chain identity)
RUNS_ON = "custody:runsOn"          # → the device the agent runs on
DEPENDS_ON = "rel:dependsOn"        # → a skill yObj stored IN the book (when skill_source is in-book)

# The book-local agent type. `define_agent_type` files this into the inventory book's /.ytypes/; an agent
# yObj then validates against (base ⊕ agent) through the book-local resolver. Inherits base only (so it does
# NOT inherit service's required `service_kind` — an agent is its own thing, not a node-role service).
AGENT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "agent",
    "label": "Agent",
    "description": (
        "An autonomous agent the operator runs — a skill executed (optionally on a loop) against the book's "
        "content; e.g. the chat_triage_agent. signs_with an address (identity:signsWith). The skill is named "
        "(an installed skill) or stored in the book (skill_source → a /ytypes/skill/ bundle, rel:dependsOn). "
        "Book-local + per-operator — generalizes an operator's agents without touching the global schema "
        "(permanent internal infrastructure inside the subnet boundary, kept per-deployment, not a global YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {"identity": [SIGNS_WITH], "custody": [RUNS_ON], "production": [DEPENDS_ON]}},
    "schema": {
        "type": "object",
        "properties": {
            "agent_role": {"type": "string",
                           "description": "What this agent does — a free label, e.g. chat-triage."},
            "skill": {"type": "string",
                      "description": "The skill the agent runs: an INSTALLED skill's name (e.g. "
                                     "'chat-triage'), or the logical name of the in-book skill in "
                                     "skill_source."},
            "skill_source": {"type": "object",
                             "description": "When the skill lives IN this mnembook: a pointer to its bundle. "
                                            "ypath = the in-book path; kuri pins the exact version.",
                             "properties": {"ypath": {"type": "string"}, "kuri": {"type": "string"}}},
            "run_as_loop": {"type": "boolean",
                            "description": "Whether the agent runs continuously on a loop (vs. invoked once)."},
            "loop_interval": {"type": "string",
                              "description": "The loop cadence when run_as_loop — an interval like '15m', "
                                             "'2h', '1d' (the /loop convention). Omit for dynamic/self-paced."},
            "trigger": {"type": "string", "x:enum": list(TRIGGERS),
                        "description": "How a run_as_loop agent is woken: 'loop' (a timer every "
                                       "loop_interval; the default when absent) or 'chain_watch' (the "
                                       "watcher daemon fires it when a reads_channels root changes — "
                                       "event-driven, no idle wake-ups)."},
            "reads_channels": {"type": "array", "items": {"type": "integer"},
                               "description": "Channels (books) the agent reads — transparency; the on-chain "
                                              "ACL is authoritative."},
            "status": {"type": "string", "x:enum": list(STATUSES),
                       "description": "The operator's intended state for the agent."},
        },
        "required": ["agent_role", "skill", "run_as_loop"],
    },
}


def _leaf_label(path: str) -> str:
    seg = path.rstrip("/").split("/")[-1]
    return seg[:-5] if seg.endswith(".yobj") else seg or path


def _edge(predicate: str, ytype: str, ytype_label: str, yobj: str) -> dict:
    return {"predicate": predicate, "ytype": ytype, "ytype_label": ytype_label,
            "yobj": yobj, "yobj_label": _leaf_label(yobj)}


def build_agent(agent_role: str, skill: str, *, run_as_loop: bool = False,
                loop_interval: Optional[str] = None, trigger: Optional[str] = None,
                skill_source: Optional[dict] = None,
                signs_with: Optional[str] = None, runs_on: Optional[str] = None,
                reads_channels: Optional[list] = None, status: str = "active",
                name: Optional[str] = None, label: Optional[str] = None,
                description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build an `/ytypes/agent/` yObj (book-local). `agent_role`/`skill`/`run_as_loop` are the required
    fields. `signs_with` → an `identity:signsWith` edge to the agent's address; `skill_source` (in-book skill)
    → a `rel:dependsOn` edge to the skill bundle; `runs_on` → a `custody:runsOn` edge to the device.
    `trigger="chain_watch"` opts the agent out of timer polling and into the watcher daemon (fired when a
    `reads_channels` root changes; omit for the timer default). Validate it against the book-local resolver
    (`PrincipalBook.file_agent` does)."""
    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    if trigger is not None and trigger not in TRIGGERS:
        raise ValueError(f"trigger={trigger!r} not in {TRIGGERS}")
    if run_as_loop and not loop_interval:
        # a looping agent with no cadence is self-paced/dynamic — allowed, but flag the common mistake of
        # meaning a fixed cadence and forgetting it. (We don't raise — dynamic loops are legitimate.)
        pass

    graph = []
    if signs_with:
        graph.append(_edge(SIGNS_WITH, "/ytypes/address/", "Address", signs_with))
    if runs_on:
        graph.append(_edge(RUNS_ON, "/ytypes/device/", "Device", runs_on))
    if skill_source and skill_source.get("ypath"):
        graph.append(_edge(DEPENDS_ON, "/ytypes/skill/", "Skill", skill_source["ypath"]))

    yobj: dict = {
        "ytype": AGENT_YTYPE,
        "ytype_label": "Agent",
        "name": name or agent_role,
        "label": label or agent_role,
        "description": description or f"{agent_role} agent running skill {skill!r}"
                       + (f" on a {loop_interval} loop" if run_as_loop and loop_interval else ""),
        "uuid": uuid or str(uuid5(_AGENT_UUID_NAMESPACE, f"agent:{agent_role}:{skill}")),
        "agent_role": agent_role,
        "skill": skill,
        "run_as_loop": bool(run_as_loop),
        "status": status,
        "graph": graph,
    }
    for k, v in (("loop_interval", loop_interval), ("trigger", trigger), ("skill_source", skill_source),
                 ("reads_channels", reads_channels)):
        if v is not None:
            yobj[k] = v
    return yobj


def watchlist_from_agents(agents: list) -> list[dict]:
    """Materialize the watcher daemon's watchlist from the book's agent records (`list_agents()`) — the
    inventory book stays the SOURCE OF TRUTH; the watchlist file is just this projection, regenerated
    whenever agents change. One row per (agent, watched channel):
    `{"channel_id", "agent_role", "skill", "label"}` — the ops layer turns each row into the hook command
    that invokes the agent's skill.

    Included: `status="active"` agents whose `trigger` is EXACTLY "chain_watch". `x:enum` is unenforced at
    validation, so the closed vocabulary is re-checked HERE (match time): an unknown or absent trigger is
    a timer agent, never a watch — a mistyped record degrades to polling, it can't smuggle a hook in."""
    rows: list[dict] = []
    for a in agents:
        if a.get("status") != "active" or a.get("trigger") != "chain_watch":
            continue
        for cid in a.get("reads_channels") or []:
            rows.append({"channel_id": int(cid), "agent_role": a.get("agent_role", ""),
                         "skill": a.get("skill", ""),
                         "label": f"{a.get('agent_role', '')}:{int(cid)}"})
    return rows
