# physical

The physical layer: catalogue physical reality as yObjs linked to chain addresses.
Cloud-agnostic shape — every yObj is a **neutral core + `provider` + `provider_ref`**.

JSON-Schema drafts in `physical/schemas/` for the to-be-added yettagam yTypes:
- **`network_policy`** — Gate 1 of the two-gate model: provider-tagged firewall (rules
  `{direction, action, protocol, ports, source_ranges, purpose}`, `rpc_exposure`, `status`). RESTRICTED.
- **`machine`** — a fleet server (roles, location, runs-on-node custody edge).
- **`hardware_wallet`** — keys sealed off-cloud (sudo/admin shares, control/operational), custody edge.
- **`storage_location`** — abstract storage (status, `within` place, `stores` content refs).
- **`cloud_object_store`** — gcs/s3/azure_blob as one provider-tagged type (cloud-agnostic).
- **`network_observation`** — observed live topology (peers/direction/reserved), RESTRICTED; the
  capability side that pairs with `network_policy` and feeds the §5 reconciler's `reachable` input.

`physical/validate.py` loads + self-checks the schemas and validates instances (jsonschema).

> These are **drafts**. Graduating them to formal meta-schema-1.0.1 yTypes and submitting a YIP to
> the open yettagam schema is a deliberate, irreversible publication — the **operator's** step
> (see the YIP submission process); the loop does not open PRs / publish.

## Build status (TDD slices)
- ✅ **Ph1** — `network_policy` / `machine` / `hardware_wallet` schema drafts + `validate.py`
  (load, self-check valid JSON Schema, validate instances). `pytest`: 13 passing.
- ✅ **Ph2** — custody graph / universal locator (`locator.CustodyGraph`): assets + `sealed_on` /
  `runs_on` / `stored_on` / `within` edges; `locate(x)` walks to the terminal, `where_is(x)` returns
  it, `is_located_at_place(x)` flags complete vs incomplete custody. Cycle/double-edge/unknown-asset
  guarded. Stdlib. `pytest`: 23 passing.
- ✅ **Ph3** — two-gate reconciler (`reconcile.py`): `reconcile(granted, reachable)` →
  ok / mode_a (granted-not-reachable = silent denial) / over_exposed; `reconcile_principals(...)` →
  Mode C (a principal that appears granted but has no granted+reachable key = invisible zero access).
  Pure set logic.
- ✅ **Ph5** — storage schema drafts: `storage_location` + cloud-agnostic `cloud_object_store`
  (gcs/s3/azure_blob via a provider tag).
- ✅ **Ph6** — `network_observation` schema (observed live topology, RESTRICTED) — the capability
  side of the §5 two-gate model, pairing with `network_policy`. `pytest`: 40 passing.
- ⏭ Ph4 — wire `granted` ← live `ScribeSetMap` and `reachable` ← `gcloud firewall-rules` + node IPs,
  then run the reconciler against a deployment's machines. Reads live infra → **operator-reviewed** (the
  unattended loop doesn't touch a live firewall).

## Develop
```bash
python3 -m venv .venv && ./.venv/bin/pip install pytest jsonschema
./.venv/bin/python -m pytest -q
```
