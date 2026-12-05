"""The `watch_subscription` yType — a channel→delivery row in the custodian's book, the watcher's control plane.

The chain watcher (`bootstrap.watcher`, `ops/watch-channels.py`) fires a hook when a watched channel's
anchored root moves. WHICH channels, and WHAT to fire, used to live only in the watchlist file (agent
records project the channels; the hooks were hand-written). A `watch_subscription` generalizes that into a
BOOK RECORD: any custodian-run service registers "wake me on channel N" by filing one — either a `webhook`
(the daemon POSTs a signed payload to a URL) or a `command` (the daemon spawns an argv). The watchlist file
becomes a pure PROJECTION of the book (agent records ∪ subscriptions — `ops/regen-watchlist.py`), so one
listener daemon scales to hundreds of services: **adding a service = filing a record, never a new daemon.**

Why book-local (like `agent`, `decision_policy`): the subscription set varies PER OPERATOR — each custodian
wires different services — so it belongs in the operator's OWN principal book, not the global schema.
`PrincipalBook.define_subscription_type` files this into the book's `/.ytypes/`; `file_subscription` /
`list_subscriptions` write + walk the rows at `subscriptions/<aa>/<bb>/<uuid>.yobj` (sharded by the
subscription's own uuid — stable, not date-keyed: a subscription is a standing object, not an event).
Re-filing the same (hook_kind, channel, destination) SUPERSEDES in place; revocation is a `status` flip at
the same leaf, so the version trail is the wiring's audit log.

**`hmac_key_env` is a POINTER, never key bytes.** It NAMES the daemon-side env var holding the webhook
signing key — custody-pointer style (the credential convention): the book carries where the secret lives,
the secret itself never rides a yObj. And a wake is only a wake — the woken service re-reads the book/chain
for truth — so a forged webhook is a no-op cycle at worst; the signature spares receivers from cycling for
strangers, it is not the security boundary.
"""
from __future__ import annotations

import json
from typing import Optional
from uuid import UUID, uuid5

SUBSCRIPTION_YTYPE = "/ytypes/watch_subscription/"
_SUBSCRIPTION_UUID_NAMESPACE = UUID("e3f4a5b6-7c8d-4e9f-8a0b-1c2d3e4f5a67")

HOOK_KINDS = ("webhook", "command")
SUBSCRIPTION_STATUSES = ("active", "revoked")
# watcher_kind FACET — WHO/what is watching: `agent` (the existing
# service/daemon channel-watch — a root-change wake) or `principal` (a human FOLLOW, the audience edge —
# "you follow me"). A closed vocab, default `agent`; legacy rows lacking it read as agent (see
# `watcher_kind_of`). Follows arrive through the `follow` ingress filer and settle as principal rows here.
WATCHER_KINDS = ("agent", "principal")
DEFAULT_WATCHER_KIND = "agent"

# The book-local watch_subscription type. `define_subscription_type` files this into the principal book's
# /.ytypes/; a subscription yObj then validates against (base ⊕ watch_subscription) through the book-local
# resolver. Note the schema can't express "exactly one of endpoint/command, matching hook_kind" — that wall
# is `build_subscription`'s (author time) and `watchlist_from_subscriptions`'s (match time).
WATCH_SUBSCRIPTION_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "watch_subscription",
    "label": "Watch Subscription",
    "description": (
        "A standing channel→delivery row in the custodian's OWN principal book (subscriptions/ area) — the "
        "chain watcher's control plane. hook_kind webhook (endpoint = the URL the daemon POSTs a signed "
        "payload to) or command (command = the argv the daemon spawns); exactly one destination, matching "
        "the kind. hmac_key_env NAMES the env var holding the signing key (custody pointer — key bytes "
        "never ride the book). Revocation is a status flip re-filed at the same uuid-sharded leaf (the "
        "version trail is the wiring's audit log). Book-local + per-operator — no global schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer",
                           "description": "The channel whose anchored root (`custodian_metadata`) is "
                                          "watched — a root change fires this subscription's delivery."},
            "hook_kind": {"type": "string", "x:enum": list(HOOK_KINDS),
                          "description": "HOW the wake is delivered: 'webhook' (HTTP POST to endpoint, "
                                         "HMAC-signed when hmac_key_env is wired) or 'command' (spawn the "
                                         "command argv, the pre-subscription hook style)."},
            "watcher_kind": {"type": "string", "x:enum": list(WATCHER_KINDS),
                             "description": "WHO watches: 'agent' (a "
                                            "service/daemon channel-watch — the default) or 'principal' (a "
                                            "human FOLLOW, the audience edge). Absent → agent."},
            "endpoint": {"type": "string",
                         "description": "The webhook URL — present iff hook_kind='webhook'."},
            "command": {"type": "array", "items": {"type": "string"},
                        "description": "The hook argv — present iff hook_kind='command'; `{channel_id}` / "
                                       "`{root}` / `{label}` in any element are substituted at fire time "
                                       "(bootstrap.watcher.render_hook)."},
            "owner": {"type": "string",
                      "description": "Optional — the subscribing service/agent (a label or uuid), for the "
                                     "projection's row label and the operator's 'who wired this?'."},
            "hmac_key_env": {"type": "string",
                             "description": "Optional — the NAME of the daemon-side env var holding the "
                                            "webhook signing key (custody pointer style — never key "
                                            "bytes). Absent → the POST is unsigned, header omitted."},
            "status": {"type": "string", "x:enum": list(SUBSCRIPTION_STATUSES),
                       "description": "active / revoked. A revoked subscription never projects into the "
                                      "watchlist; revocation re-files the same leaf (the trail shows when "
                                      "the wiring was withdrawn)."},
            "created_at": {"type": "string",
                           "description": "ISO date/datetime the subscription was authored — STABLE across "
                                          "revocation re-files (subscriptions/ shards by uuid, not date, "
                                          "so the leaf never moves)."},
        },
        "required": ["channel_id", "hook_kind", "status", "created_at"],
    },
}


def build_subscription(channel_id: int, *, hook_kind: str, endpoint: Optional[str] = None,
                       command: Optional[list] = None, owner: Optional[str] = None,
                       hmac_key_env: Optional[str] = None, status: str = "active", created_at: str,
                       watcher_kind: str = DEFAULT_WATCHER_KIND,
                       name: Optional[str] = None, label: Optional[str] = None,
                       description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a `/ytypes/watch_subscription/` yObj (book-local) — ONE channel→delivery row. Enforces the
    closed `hook_kind`/`status` vocabularies (jsonschema cannot — x:enum hints) and the exactly-one-
    destination rule: a webhook row carries `endpoint` and no `command`, a command row the reverse —
    ValueError on missing, mismatched, or both. `created_at` is the caller's clock and stays stable across
    the row's whole life (revocation re-files the same uuid-sharded leaf). Validate it against the
    book-local resolver (`PrincipalBook.file_subscription` does)."""
    if hook_kind not in HOOK_KINDS:
        raise ValueError(f"hook_kind={hook_kind!r} not in {HOOK_KINDS}")
    if watcher_kind not in WATCHER_KINDS:
        raise ValueError(f"watcher_kind={watcher_kind!r} not in {WATCHER_KINDS}")
    if status not in SUBSCRIPTION_STATUSES:
        raise ValueError(f"status={status!r} not in {SUBSCRIPTION_STATUSES}")
    if not created_at or len(created_at) < 10:
        raise ValueError("created_at is required — an ISO date (YYYY-MM-DD…), the caller's clock")
    if hook_kind == "webhook":
        if not endpoint:
            raise ValueError("hook_kind='webhook' requires endpoint (the URL to POST to)")
        if command is not None:
            raise ValueError("hook_kind='webhook' takes endpoint only — command belongs to hook_kind='command'")
    else:                                                # "command" — the vocab check above closed the set
        if not command:
            raise ValueError("hook_kind='command' requires command (the argv to spawn)")
        if endpoint is not None:
            raise ValueError("hook_kind='command' takes command only — endpoint belongs to hook_kind='webhook'")

    # The uuid is deterministic in (hook_kind, channel, destination): ONE row per wiring — re-filing the
    # same service's subscription (a key rotation, an owner rename) SUPERSEDES the same leaf rather than
    # accumulating duplicates the daemon would fire twice. Two services on the same channel (different
    # endpoints/commands) coexist naturally: the destination is part of the identity.
    dest = endpoint if hook_kind == "webhook" else json.dumps(list(command), separators=(",", ":"))
    who = owner or hook_kind
    yobj: dict = {
        "ytype": SUBSCRIPTION_YTYPE,
        "ytype_label": "Watch Subscription",
        "name": name or f"{who}-watch-{channel_id}",
        "label": label or f"{who} watches channel {channel_id} ({status})",
        "description": description or (f"{hook_kind} wake for channel {channel_id} → "
                                       f"{endpoint or ' '.join(command)} [{status}]"),
        "uuid": uuid or str(uuid5(_SUBSCRIPTION_UUID_NAMESPACE,
                                  f"subscription:{hook_kind}:{int(channel_id)}:{dest}")),
        "channel_id": int(channel_id),
        "hook_kind": hook_kind,
        "watcher_kind": watcher_kind,
        "status": status,
        "created_at": created_at,
        "graph": [],
    }
    if endpoint is not None:
        yobj["endpoint"] = endpoint
    if command is not None:
        yobj["command"] = list(command)
    if owner is not None:
        yobj["owner"] = owner
    if hmac_key_env is not None:
        yobj["hmac_key_env"] = hmac_key_env
    return yobj


def watcher_kind_of(sub: dict) -> str:
    """The subscription's watcher_kind. Compat: a legacy row filed
    before the facet lacks it and reads as `agent` (a service/daemon channel-watch), never a human follow."""
    return sub.get("watcher_kind") or DEFAULT_WATCHER_KIND


def watchlist_from_subscriptions(subs: list) -> list[dict]:
    """Materialize the watcher daemon's watchlist rows from the book's subscription records
    (`list_subscriptions()`) — the principal book stays the SOURCE OF TRUTH; the watchlist file is just
    this projection (∪ `watchlist_from_agents`), regenerated whenever subscriptions change. One row per
    ACTIVE subscription: webhook rows `{"channel_id", "label", "webhook"[, "hmac_key_env"]}`, command rows
    `{"channel_id", "label", "hook": [argv...]}` — exactly the shapes `bootstrap.watcher.load_watchlist`
    reads. The label defaults to `{owner or hook_kind}:{channel_id}` (mirrors `watchlist_from_agents`).

    `x:enum` is unenforced at validation, so the closed vocabulary is re-checked HERE (match time): an
    unknown `hook_kind` — or a row whose destination doesn't match its kind (a hand-tampered yObj can pass
    the schema) — projects NOTHING; a mistyped record degrades to silence, it can't smuggle a hook in."""
    rows: list[dict] = []
    for s in subs:
        if s.get("status") != "active":
            continue
        cid = int(s.get("channel_id", 0))
        label = f"{s.get('owner') or s.get('hook_kind', '')}:{cid}"
        if s.get("hook_kind") == "webhook" and s.get("endpoint"):
            row = {"channel_id": cid, "label": label, "webhook": s["endpoint"]}
            if s.get("hmac_key_env"):
                row["hmac_key_env"] = s["hmac_key_env"]
            rows.append(row)
        elif s.get("hook_kind") == "command" and s.get("command"):
            rows.append({"channel_id": cid, "label": label, "hook": list(s["command"])})
    return rows
