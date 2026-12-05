# mnem onboarding intake

The **public, keyless Packet-1 front door.** It solves the onboarding chicken-and-egg: a brand-new joiner
has no ch4 seat, so their first contact can't ride the seated-member ingest path and can't reach the
custodian's local machine. This is the one deliberately-public surface a stranger can reach — it accepts a
`join_request`, stores it, hands back a poll token, and later serves the custodian's `join_response`.

## What it does (and nothing more)

```
POST /join/{deployment}          deposit Packet 1  -> {uuid, poll_token, status:"pending"}
GET  /join/{deployment}/{uuid}?token=…   poll status + the join_response once answered
GET  /pending/{deployment}       custodian pulls pending deposits      (capability-gated)
POST /respond/{deployment}       custodian posts the join_response     (capability-gated)
GET  /healthz
```

## Why it is safe to be public

- **Keyless.** No signing keys, no authority, signs nothing, decides nothing. A compromise leaks pending
  join requests (self-announced identities — low value), never keys or grants.
- **Rebuild-don't-trust.** A deposit is rebuilt server-side via `build_join_request` — `status` forced to
  `pending`, `uuid` derived server-side (not client-chosen), closed vocab enforced. A client-shaped yObj is
  never stored verbatim.
- **Schema-gated at the door** against the resolved `(base ⊕ join_request)` schema via
  `joinpackets.standalone_resolver()` (no book needed) — malformed junk bounces immediately.
- **Signature is the loop's job.** The intake MAY verify the self-signature if wired with `verify` (a cheap
  spam gate), but the custodian's loop ALWAYS re-verifies on the trusted side — the intake's word is never
  load-bearing.
- **Poll-token scoping.** A deposit returns a random poll token; polling requires it, so a joiner sees only
  their own packet, not an enumeration of who else is joining.
- **The one privileged credential** is the custodian capability token (bearer) gating `/pending` +
  `/respond`. It authorizes reading deposits and writing answers — never any on-chain act.

## State is external-durable (not instance-local)

Cloud Run is stateless — instances scale to zero and recycle. The store is therefore a **GCS bucket**
(one small JSON object per packet/response/token), so any instance serves any packet and a recycle loses
nothing. `InMemoryStore` exists for tests + single-instance dev only.

## Where it sits

```
prospect ──POST /join──> intake (public, keyless) <──GET /pending / POST /respond── custodian loop (local, keys)
   └──────────────────── GET /join/…?token (poll) ──────────────────────────────────────────┘
```

The custodian's **intelligence loop** (local, every ~30 min) pulls `/pending`, verifies each packet's
self-signature, runs the local join-accept (seats the joiner on-chain, provisions their principal book,
seals the bootstrap key to their `enc_key`), and POSTs the `join_response` back. The joiner polls it down
and is now seated — every subsequent ask goes via ch4 (the seated-member path). Onboarding is the *only*
place a key is sealed to a not-yet-on-chain identity; after it, `keygrants` delivery to the verified
principal is self-service.

## Deploy

`ops/deploy-intake.sh` (documented; deploys `--ingress all`, wires the GCS bucket + the capability token
from Secret Manager, records the service via `commission_cloudrun(service_kind="gateway", ingress="public")`).
Tests run fully offline: `python -m pytest` (in-memory store + fakes).

### Environment

| var | required | what |
|---|---|---|
| `INTAKE_BUCKET` | yes | the GCS bucket holding deposits, responses and poll tokens |
| `INTAKE_PREFIX` | no (`intake`) | object prefix inside the bucket |
| `INTAKE_CUSTODIAN_TOKEN` | yes (secret) | the bearer gating `/invites`, `/pending`, `/respond` |
| `INTAKE_INVITE_SECRET` | no (secret) | a separate invite-signing key; derived from the token when unset |
| `INTAKE_DEPLOYMENT` | no | the deployment name served at `GET /` and `GET /info/{deployment}` |
| `INTAKE_GENESIS` | no | the chain genesis hash in that info |
| `INTAKE_SS58_FORMAT` | no (`42`) | the chain's ss58 prefix in that info |
| `INTAKE_RPC` | no | the chain RPC url, served as `rpc` in that info |
| `INTAKE_CODE` | no | a JSON `code` block, where this chain's code channels are (`{"mnem-archivist": {"project_uuid": "<project-uuid>", "codebook": {"uuid": "<codebook-uuid>", "channel": <n>}}, "mnem-reading-room": {…}}`; also `mnem-cloud` / `mnem-chain` on a provisioned tenant — keys are `content.code_channels.PRODUCTS`), served as `code`; checked by `content.code_channels.validate_code_block` at boot, so a malformed value stops the service from starting |

Everything in `/info` is public. The two secrets never appear there. `INTAKE_CODE` comes from the
custodian's `deployment_config` `code`; changing it is a redeploy (a deploy gate). `ops/deploy-intake.sh`
takes them as `RPC=` and `CODE='<json>'` and passes its env list with gcloud's `^|^` delimiter, because the
JSON contains commas.
