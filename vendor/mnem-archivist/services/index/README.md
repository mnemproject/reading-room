# services/index — the lookup-path index (control plane)

The brain behind the media server: path→kuri **resolution**, the **`root_kuri`**, content
**authorization** (the chain listener set), and short-TTL **capability** minting. Runs on its own port;
not the public byte surface (`:8066` is the media server).

The index is a **rebuildable cache**, not the source of truth — durable truth is the content store +
the on-chain `root_kuri`; the whole projection is reconstructable from a `root_kuri` via the content
layer's `navigate.walk_leaves`.

## Built

- **I-1 — `index/repository.py`**: the lookup-path `Repository` — per-book `root_kuri` + path→kuri map.
  `InMemoryRepository` (volatile) + `SqliteRepository` (persistent, survives a restart — the default
  index on **any** node, local or cloud, as a file beside the node); a Datastore impl is an optional,
  explicit opt-in for a serverless / multi-instance index. `Protocol`-first so each backend is just
  another wiring of the same surface.

## Next

- `TreeBook` writes through the `Repository` after each cascade; `TreeIndex` reads resolution from it.
- The resolve/authz + capability-mint API; then the optional Datastore `Repository` (opt-in, for a
  serverless / multi-instance index).

## Test

```bash
.venv/bin/python -m pytest -q
```
