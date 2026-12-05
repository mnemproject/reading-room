# mnembook — channel + arikuri client

A **mnembook is a metarium channel**; content lives on it as **arikuris** (an arikuri is a kuri —
the blake3 digest the `content` store produces). `MnembookClient` wraps the verified `Metarium`
pallet surface:

- `create_channel(configurator, signer)` → new channel id (from `ChannelCreated`)
- `add_actant(channel_id, actant, signer)` / `add_listener(channel_id, listener, signer)`
- `add_arikuri(kuri, channel_id, signer)` — attach content (actant signs)
- `set_metadata(channel_id, kuri, signer)`
- `list_arikuris(channel_id)` / `total_channels()` / `total_arikuris(channel_id)`

Duck-typed over substrate-interface → unit-tested with a fake; `connect()` builds a live client
(`.[live]` extra). The exact `kuri` SCALE encoding + event-attribute shapes are confirmed by the
**live VM check** (run attended, never against the live chain VMs).

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```
