"""The `deployment_config` — the custodian's GENERAL config: how to reach the chain + the core storage.

One SINGLETON record in the custodian's principal book: the deployment's
genesis hash, its RPC endpoints (primary + backups), and the CORE media + index endpoints (the shared
store-of-record every app binds to by default). This is the config an app OR an operator reads to drain +
push themselves — "give me the chain and the core media, and I can anchor + store on my own." Distinct from
the per-book `channel_config` (which pins ONE book's endpoints, overriding these defaults only when it must).

Why in the book (not just env): the chain coordinates + core endpoints are durable deployment facts the whole
fleet needs; holding them as a filed record makes them the single source of truth (an RPC rotation or a
backup add is a one-record supersede, read keylessly-ish by anyone the custodian granted the book), not a
scatter of env vars across every operator's machine."""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

from content.code_channels import validate_code_block

DEPLOYMENT_CONFIG_YTYPE = "/ytypes/deployment_config/"
DEPLOYMENT_CONFIG_FOLDER = "deployment_config"
_UUID_NAMESPACE = UUID("f5a3c1e7-9d2b-4a86-b0c4-7e1f3a5d9c20")
# a SINGLETON: one deployment_config per book, at a fixed uuid → re-filing always supersedes the one record.
_SINGLETON_UUID = str(uuid5(_UUID_NAMESPACE, "deployment_config:singleton"))

DEPLOYMENT_CONFIG_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.1.0",   # 1.1.0: + code
    "$role": "type-definition", "name": "deployment_config", "label": "Deployment Config",
    "description": ("The custodian's general config: chain genesis + RPC endpoints (primary + backups) and "
                    "the CORE media + index endpoints (the shared store-of-record). Read by apps/operators to "
                    "drain + push themselves. One singleton per deployment."),
    "kind": "concrete", "final": False, "singleton": True, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"genesis": {"type": "string"},
                              "rpcs": {"type": "array", "items": {"type": "string"}},   # primary first, then backups
                              "core_media_endpoint": {"type": "string"},
                              "core_index_endpoint": {"type": "string"},
                              "chain_name": {"type": "string"},
                              # where this chain's code channels are (content.code_channels; the
                              # code-distribution plan D1): {product: {project_uuid, codebook: {uuid, channel}}}
                              "code": {"type": "object"}},
               "required": ["genesis", "rpcs", "core_media_endpoint", "core_index_endpoint"]},
}


def build_deployment_config(genesis: str, rpcs: Any, *, core_media_endpoint: str, core_index_endpoint: str,
                            chain_name: Optional[str] = None, name: Optional[str] = None,
                            label: Optional[str] = None, description: Optional[str] = None,
                            code: Optional[dict] = None) -> dict:
    """A schema-valid `deployment_config` yObj (the singleton). `rpcs` is the endpoint list, PRIMARY FIRST,
    then backups (rpc 2/3/4) — a caller tries them in order. `uuid` is fixed, so re-filing supersedes the one
    record (an RPC rotation / backup add is one supersede). `code` (optional) records where this chain's
    code channels are; `content.code_channels.validate_code_block` checks it, and `ops/seed-whoami.py`
    `project_whoami` carries it into every operator's whoami."""
    if not genesis:
        raise ValueError("a deployment_config needs the chain genesis hash")
    rpc_list = [r for r in (rpcs or []) if r]
    if not rpc_list:
        raise ValueError("a deployment_config needs at least one rpc (primary)")
    if not core_media_endpoint or not core_index_endpoint:
        raise ValueError("a deployment_config needs both core_media_endpoint and core_index_endpoint")
    yobj: dict = {
        "ytype": DEPLOYMENT_CONFIG_YTYPE, "ytype_label": "Deployment Config",
        "name": name or "deployment", "label": label or (chain_name or "deployment config"),
        "description": description or f"chain {chain_name or genesis[:10]}: {len(rpc_list)} rpc(s), "
                                     f"core media {core_media_endpoint}",
        "uuid": _SINGLETON_UUID, "graph": [],
        "genesis": genesis, "rpcs": rpc_list,
        "core_media_endpoint": core_media_endpoint, "core_index_endpoint": core_index_endpoint,
    }
    if chain_name is not None:
        yobj["chain_name"] = chain_name
    if code is not None:
        yobj["code"] = validate_code_block(code)
    return yobj


def primary_rpc(config: Optional[dict]) -> Optional[str]:
    """The primary RPC (first in the list), or None."""
    rpcs = (config or {}).get("rpcs") or []
    return rpcs[0] if rpcs else None


def core_endpoints(config: Optional[dict]) -> dict:
    """The deployment's core `{index, media}` — the shared store-of-record every app binds to by default."""
    c = config or {}
    return {"index": c.get("core_index_endpoint"), "media": c.get("core_media_endpoint")}


def code_block(config: Optional[dict]) -> Optional[dict]:
    """The deployment's `code` block (where its code channels are), validated, or None when unrecorded."""
    code = (config or {}).get("code")
    return None if code is None else validate_code_block(code)
