# Configuration — local-first, cloud-ready

The Reading Room speaks the same environment contract as every mnem tool (kilai's), so
the app that runs on your laptop is deployable later via `deploy_service` unchanged.

## Where state lives

| what | where |
|---|---|
| join workspaces (keys, receipts, keyring, books.json) | `~/.mnem-reading-room/join/<archive>/` |
| per-book worktrees + staged intent (`pending-log.json`) | `…/join/<archive>/worktrees/<book>/` |
| the operator vault (identity plane; CLI-shared) | `$MNEM_OPERATOR_VAULT` (default `~/.mnem-vault`) |
| the key vault (custody copies) | `$MNEM_VAULT` (default `~/mnem`) |
| derived caches (graph backlinks, feed) — disposable | `~/.mnem-reading-room/*.db` (0600) |

## Connection

Per archive, the join response (Packet 2) carries the endpoints; the app builds every
stack inside a neutralised env window (`bootstrap.kilai.build_stacks`' seven keys set
from the archive's OWN response; every other `MNEM_*` popped — an ambient shell env can
never leak into an archive's connection, including another deployment's relay bearer):

- `content_index` → index reads (`/list`, `/root_kuri`, `/head`, `/authorize-*`)
- `media` → the content gateway (sealed blob transport)
- `relay_url` (+ `relay_token`) → the node-less chain anchor: prepare, SIGN LOCALLY, submit
- `rpc` → a direct node, when one is reachable
- **which door is the operator's per-archive setting** — `chain_door: rpc | relay`
  (`GET`/`POST /api/archives/{archive}/settings`; Settings on the front page, "How this room reaches the chain"). It
  defaults to **rpc** whenever Packet 2 names one (a public chain: the seated actant
  reads and anchors straight on the node, no bearer needed) and to **relay** otherwise (a
  VPC-internal node). The relay is bearer-gated, so a Packet 2 carrying no `relay_token` 401s every
  read through it — which surfaces as a yObj that never renders; choosing the RPC door is the fix.
  Changing the door drops the archive's cached worktrees so the next read is built through it.

The status bar reads the bound operator's identity from the same source: `GET /api/chain`
carries `identity` — the minted address and its free balance
(`System.Account.data.free`, formatted in MAI, 10¹² plancks/unit) read through the archivist's
own `MnembookClient.free_balance`. The balance needs a node (`rpc`); a relay-only deployment
exposes no `System.Account`, so it degrades to "balance —" while the address still shows.

## Server flags & env

- `readingroom serve [--host 127.0.0.1] [--port 8377]` — binding beyond localhost
  requires `--i-understand-remote-exposure` (the API signs with your key).
- `MNEM_ARCHIVIST_ROOT` — the archivist checkout (default: the sibling directory).
- `MNEM_CHAIN_ID` — the deployment genesis hash; picks this deployment's operator when several
  archives are joined (`IdentityService.bound_archive()`).
- `MNEM_ROOM_DATA_DIR` — the operator's workspace: join packets, worktrees, caches
  (default `~/.mnem-reading-room`). Read by `readingroom serve` and by `mnem` alike —
  they must address the SAME vault, or the terminal reads an empty one on a machine
  whose archives are all there.
- `MNEM_ROOM_SCREENSHOT_ARCHIVES` — optional, comma-separated archive names: a draft push holds any
  screenshot bound for an archive not listed (`readingroom/draft_push.py`). Unset, screenshots go with
  the rest of the push.

- `MNEM_ARANN` — the arann CLI (`<mnem-archivist>/arann/arann`) the Services page calls for an archive that runs
  on this machine (`arann status --json`, `arann up`, `arann down`); default: `arann` on `PATH`. Only this
  setting names the program: an archive's join response never does.
- `ARANN_HOME` — arann's own deployments folder, passed through to that CLI when set.
- `MNEM_MNEMBYTE_URL` — where "Try mnembyte" sends the person (`readingroom/mnembyte_offer.py`); default
  `https://mnembyte.net`. Only scheme, host and path are kept: the room adds `/` (the waiting list) or `/signup`,
  and never a query string, a tracking parameter or anything about the person. The "not now" is kept in
  `<data dir>/mnembyte-offer.json`, never in a book.
- `MNEM_AGENTS_DIR` — where agent environments live (`docs/agent-environments.md`); default `~/.mnem-agents`.
- `MNEM_ARCHIVES_HOME` — where archive environments live, one folder each (`docs/environment-check.md`); default `~/mnem-archives`. The same variable `ops/run-archive.py` uses for that root.
- `MNEM_SCHEDULED_TASKS_DIR` — Claude's scheduled-tasks folder, read (never written) for an agent's schedule state;
  default `~/.claude/scheduled-tasks`.
- `MNEM_AGENT_ENV`, `MNEM_HOME_ROOM_URL` — set by an agent environment's `bin/env`: the folder this room serves as
  an agent, and the person's own room its banner links back to. Unset in the person's room.

`MNEM_CHAIN_ID`, `MNEM_ROOM_DATA_DIR`, `MNEM_ARANN`, `ARANN_HOME`, `MNEM_MNEMBYTE_URL` and the agent variables above are read in exactly one place —
`Config.from_env()` in `readingroom/wiring.py`, which both the server and the `mnem` CLI
call — so the two surfaces cannot honour them differently. That is what the terminal's
`whoami` got wrong once by reading a name of its own.

`MNEM_ARCHIVIST_ROOT` is the exception, and deliberately: `archivist.py` resolves the
checkout and puts `services/*` on `sys.path` before any config object exists, because
importing `wiring` at all depends on it having happened. It is read at
`readingroom/archivist.py`, once, and nowhere else.

## The cloud story (deliberately not built yet)

The same app under `deploy_service` would need exactly one design decision made first:
key custody (the local server signs with the OPERATOR's key from the local vault — a
hosted instance must never hold it). Everything else — endpoints, the index/gateway
lanes, the relay anchor — already speaks the deployed contract.

## Live verification runbook

1. Join (or bind an existing identity): the wizard, or drop your CLI workspace into
   `~/.mnem-reading-room/join/<archive>/`.
2. Home → the granted books should list with anchored roots from the App Engine index.
3. Browse a book; preview media (bytes unseal locally).
4. Upload one small file → review (simple + advanced) → Approve & push → the receipt's
   signer is YOUR address, and the commit kuri shows in the book's history.
5. Feed → poll → the commit appears; `path_history` on the leaf names you.

Note for App Engine indexes: no ingest spool exists there — all writes ride the kilai
gateway lane (exactly what this app does); a `require_list_auth` posture will 403 the
unsigned listing lane (the signed lane is a follow-up).
