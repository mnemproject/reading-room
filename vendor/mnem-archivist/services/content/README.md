# content — content layer

The archiver's content byte layer: a **content-addressed store** where a blob's address (its
**kuri**) is the blake3-256 hex digest of its bytes — the same hash the metarium pallet records
as an **arikuri** on a channel (a mnembook).

- `store.ContentStore` — `put(bytes) -> kuri` / `get(kuri) -> bytes` (re-hashes on read to verify
  integrity) / `has` / `put_file`. Idempotent (dedup by kuri).
- `store.Backend` — a `Protocol`; `LocalDirBackend` shards blobs `<ab>/<cd>/<kuri>` write-once.
  A `cloud_object_store`-backed backend comes next (same Protocol → cloud-agnostic).
- The hash is injectable; production default is blake3.

This is the byte layer of the two evals' *"file it"* / *"retrieve it"*. Attaching a kuri to a
channel and retrieving by listing a channel's arikuris are later slices (C3–C5).

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```
