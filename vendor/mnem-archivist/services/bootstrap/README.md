# bootstrap — clean-slate stack setup

Stand the archiving stack up from a clean checkout, **local OR cloud** — the Eval-1 entry point.

**Inventory-first** (the operator skill's inventory-and-health step): never provision blindly — `preflight`
checks what's already up (chain / storage / serving / inventory mnembook) against the chosen
`StackConfig`, and `missing()` is the to-do, in dependency order.

- `plan.default_config("local"|"cloud", **overrides)` → a `StackConfig`.
- `plan.preflight(config, probes)` → `[StepStatus]`; `missing(...)`, `is_ready(...)`.

Actual provisioning (start a local devnet / connect the cloud chain, ensure storage, run the serving
layer, create the inventory mnembook) is the **chain-touching follow-up** — run attended, on a
machine set aside for it, never against nodes that are serving.

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```
