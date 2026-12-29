# Reading Room — notes for Claude

A local-first web app over a mnem archive. The person runs it on their own machine; their identity,
keys and signing never leave it. It has two faces over the same services (`readingroom/wiring.py`):

- **the web UI**: `.venv/bin/readingroom serve` → http://127.0.0.1:8377
- **the terminal**: `.venv/bin/mnem doctor | whoami | archives | migrate-identities`

You drive it the way the browser does: through the running server's HTTP API on localhost. The server is
the **one writer** for staged work, so never stage into a book from a second process. Upload through
`POST /api/archives/<archive>/books/<book>/upload`, or through `ops/save-folder.py`, which is a client of
that same API.

One exception: a kilai code book is developed in its own local clone with the archivist's `ops/codebook-dev.py`,
which pushes once, on the person's yes. It never touches the room's staged work, and the room must have nothing
pending for that book. The tool reads the key; Claude never does.

## Skills in this repo

- `.claude/skills/reading-room/` covers running the room, joining an archive, browsing, uploading,
  pushing, and filing requests to the custodian.
- `.claude/skills/path-authority/` answers "will this folder layout scale?" and approves a path (date shard or ID
  shard) before anything is filed there, for paths agents propose and paths features make by themselves.
- `.claude/skills/keep-this/` keeps versions of what the person makes in their mnembyte home's private library
  (`ops/keep.py`, docs/keep-this.md) and gets one back. Keeping stages; the push is a separate yes.
- A checkout may also hold skills for one project of one deployment; the download carries only the three above.

## Setup

`./setup.sh` (macOS/Linux) or `setup.ps1` (Windows) creates `.venv` from the vendored archivist
(`vendor/mnem-archivist`, pinned in `vendor/VENDORED.json`) and prints a checks table. Re-running it is safe.

## Rules

- **Keys are the person's.** Never read, print or copy `~/.mnem-vault`, `join-keys.json`, a keyring, a
  mnemonic or a grant. Minting an identity shows 24 words (an identity minted before 2026-12-05 keeps its 12) that the person must write down: send them to
  the browser for `/join` and do not mint through the API on their behalf.
- **One identity tree.** The operator vault holds every identity's keys and keyring; a room identity
  folder holds `seat.json` and working state only, and reads keys through `JoinService.keys()` /
  `keyring_path()`. Never read `join-keys.json` through `_read` (it refuses), and never copy a key into
  the room's data dir. The active identity is the vault's `active-identity.json`, shared with mnem operator.
  `mnem migrate-identities` (a dry run unless `--apply`) moves folders that still keep `join-keys.json`
  into the vault; its first `--apply` on a person's machine is THEIR step, after they read the dry run.
- **Chain writes need the person's word.** Pushing a batch (`/approve`), filing a request, registering
  keys and binding a principal channel all sign with their key. Stage freely, show the batch, and push
  only when they say so. With `ops/save-folder.py`, that means `--stage-only`, then show them the
  batch, then `--push` on their word. `--push` sends exactly the batch they saw.
- **Show the target first.** Before any action on a book, show the target card
  (`ops/target-card.py`, or `GET …/books/<book>/target-card`) in chat and act only on the person's yes. Then send
  its fingerprint as `X-Mnem-Target` (`save-folder.py --target`). See the skill, "Show the target, wait for yes".
- **Writes need a same-origin signal.** From curl, send `-H 'Origin: http://127.0.0.1:8377'` (or the
  port you started on). A 403 that says "same-origin signal" means the header is missing.
- **Read back.** A push is done when the review sheet or `GET …/head` shows the new commit. A request is
  done when `GET /api/archives/<archive>/requests` shows its status; the custodian's reply arrives in the
  mailbox.

## Show plans as plans

Any plan that needs the person's approval is shown in the app's plan view. Where there is no plan view, show it as a
web page formatted as a plan. Never show it only as chat text or a file link. Make it easy to read: what changes, the
steps in a table, the decisions with the recommended choice, what is not included, how it is checked, and the
approvals still to come. Target cards and push batches keep their own formats. This holds for everyone who uses the
room. See the skill, "Show plans as plans"; work on a code book follows its "Work on a code book".

## Show book items in the panel

When you mention a file or record in a book, open it through the running room in the browser pane rather than
quoting a path: `$R/browse/<archive>/<book>?folder=<dir>/&select=<path>&open=1` (or `/metarium/<genesis>/<channel>/<path>`)
with `mcp__Claude_Browser__preview_start {url}` / `navigate`. It renders by type: markdown (Rendered | Raw), media in
its player, a `conversation` or other content-less record as a reading. See the skill, "Show it in the panel".

## Open the custodian console for decisions

A standing rule: when a decision waits in the custodian console and the person is that archive's custodian, open that page in
the browser panel and bring it to the front. They decide there; you never choose Approve or Reject, and never type a code.
See the skill, "What can be done, and who decides".

## The conversation record

The room works with any chain and any channel. A session that worked on a chain through the room (any room
action on a book there) is kept in the PRINCIPAL book of that chain's operator (the archive's active identity),
as `conversation` yObjs (yettagam YIP-0033); one that worked on several chains is split, one record per chain,
none naming another (the save refuses text that does); one that worked on no chain the room holds is not saved. Every room action's `target` is a metarium:// URI,
which is how the room routes it. You compose each record with its decisions, artifacts and graph edges; the
person never does. Keep one draft of the whole conversation through `ops/converse.py draft` after every
exchange. On "save", show the path and where it goes, stage once (`converse.py stage`), show every batch, and
push on their word (`converse.py push`). See the reading-room skill, "Keep the conversation". Before archiving
anything, propose its folder path and get a yes.

## Filing an issue

To report a problem or ask for a feature, run `readingroom issue --kind bug|feature|question`. Draft the title and body WITH the
person, never putting keys, recovery words, grants, tokens or private content in it, and show them the full scrubbed text (their
names, hosts and archives taken out too). The scrub (the archivist's shared `content.issue_scrub`, vendored) is a backstop: it
does not catch everything, so never paste keys, recovery words, grants or private content and count on it. By default THEY open
the link and submit it. File it yourself with `readingroom issue --submit` only on their
explicit word; it goes through their own `gh`, signed in as them, and never through a token of yours. The duplicate search
sends the title's words to github.com, so it is a step of its own: show them the text and the search words first, and run
`--search --confirm <search code>` only on their yes to that: search and file are two acts with two codes, and
`--search` never goes with `--yes`. `--yes --confirm <code>` proves the text matches what was shown,
NOT that a person said yes: the yes comes from the person in chat, and an agent that files without it breaks the rule.
When one matches, ask them whether to comment on it (`--comment-on N`,
with the comment code printed beside #N) instead of filing a duplicate (`--new`). If `gh` hangs or fails
after sending, it may or may not have filed: look at the link it prints before running it again (a rerun refuses while an open
issue of theirs has that title, or their identical comment is already on #N, unless `--again`). A problem
in the vendored archivist goes to `mnemproject/archivist` (`--repo mnemproject/archivist`), never to its private development
repo. See the skill, "Filing an issue".

