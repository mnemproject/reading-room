# Reading Room

A **local-first web app** over a mnem archive. Run it on your machine; your identity,
keys, and signing never leave it.

- **Join**: make an identity first (backup-gated, vault-recorded; no archive needed), send its
  address to the archive, paste the invite link you get back, wait for the custodian's seat,
  unwrap your keys. The same address joins every archive.
- **Browse**: your books dropbox-style off the deployment's index; yObj metadata panes;
  inline image/video/audio/pdf preview; downloads. Kuris, addresses and channels show as
  text with the whole value on hover; the room links to no outside explorer.
- **Write**: uploads stage a content leaf + a schema-complete companion yObj (probed
  metadata, thumbnails) into date-shard buckets; edit metadata; link records with typed
  graph edges from the closed predicate vocabulary. Everything is **staged locally,
  reviewed as a commit summary (simple/advanced), and pushed only on your approval —
  signed by YOUR key**.
- **Watch**: a feed of commits across every channel you can read (cleartext commit yObjs;
  no leaf unsealed), and per-book anchored roots.
- **Play**: archive cards — a 5×5 grid view you author, stored in the archive itself.

Zero integration code lives here: every mnem interaction is a verbatim call into the
mnem-archivist, vendored under `vendor/mnem-archivist` (`archivist.py`
is the single seam). The server binds to `127.0.0.1` and refuses more without an explicit
flag; writers require a same-origin signal; book content is never served as an executable
type.

## Run it

Python 3.11+ and this repository — nothing else to clone. The archivist packages the room runs on
are vendored at `vendor/mnem-archivist/`, at the commit `vendor/VENDORED.json` names, so access to
the mnem-archivist repo is not needed.

```bash
./setup.sh
.venv/bin/readingroom serve          # → http://127.0.0.1:8377
```

On Windows, in PowerShell (or double-click `setup.cmd` for the first line):

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
.venv\Scripts\readingroom.exe serve
```

On Windows, unzip the download into a short path such as `C:\rr`. Windows limits a path to 260 characters by
default, and the longest path inside the zip is about 107, so a long parent folder (a deep Downloads or OneDrive
folder) makes `Expand-Archive` fail part way. Keep the short path after unzipping too: setup builds `.venv` inside
the same folder, and its installed packages nest deeper than anything in the zip. Environments, an agent's or an
archive's, are macOS and Linux only (they run through POSIX tools); the room says so on Windows instead of offering
one.

Setup creates `.venv`, installs mnem-core from the vendored wheel (by its sha256, with no package index),
then the six vendored service packages editable plus the room itself, and ends with a checks table
(`python -m readingroom.preflight`): mnem-core and the yettagam schema it carries, every service imports, Pillow and
pillow-heif import, `ffmpeg`/`ffprobe` answer, kubo's `ipfs version` answers, and the archivist root
is the vendored copy. Safe to run again.

The `[media]` extra (Pillow, pillow-heif) is what turns an uploaded photo into a rich record — camera,
lens, capture time, GPS, HEIC dimensions and thumbnails; `ffmpeg`/`ffprobe` on PATH does the same for
video and audio. Setup does not install ffmpeg; it warns when it is missing (`brew install ffmpeg`,
`winget install ffmpeg`, `apt install ffmpeg`). Without them an image or video upload is refused
rather than filed thin.

kubo (`ipfs` on PATH) is what an NFT bookmark (`ops/nft-archive.py`) computes and verifies CIDs with;
without it that script refuses to run. Setup does not install it either; the checks table warns when it
is missing (`brew install ipfs`, `winget install IPFS.Kubo`, or the binary from
https://docs.ipfs.tech/install/command-line/).

`MNEM_CHAIN_ID` (the deployment genesis) picks this deployment's operator when several archives
are joined. Connection endpoints come from your join response —
see [docs/config.md](docs/config.md) for the full contract and the cloud story.

## With Claude Code

Open this folder in Claude Code and it picks up [CLAUDE.md](CLAUDE.md) and three skills:
[`reading-room`](.claude/skills/reading-room/SKILL.md), which covers starting the room, browsing,
uploading, pushing and filing requests through its local API,
[`path-authority`](.claude/skills/path-authority/SKILL.md), which approves a folder layout before
anything is filed there, and [`keep-this`](.claude/skills/keep-this/SKILL.md), which keeps versions of
what you make. Ask in plain words, for example "start the reading room" or "save ~/my-inbox
to the archive". Claude stages the
files and shows you the batch. It pushes, signed by your key, only when you say so. Your keys stay in
the browser and the vault; Claude never handles them.

To save a folder of files into a book without the browser:

```bash
.venv/bin/python ops/save-folder.py ~/my-inbox --archive <archive> --book <uuid> --to /uploads/me
```

It uploads new and changed files through the running room, shows the batch, and pushes on your `y`.
Without a terminal (Claude driving it) it is two steps: `--stage-only` shows the batch, and `--push -m
"…"` pushes exactly that batch. If anything was staged in the book in between, the push is refused.

## One archive per folder and port

To run several archives side by side, each in isolation (its own folders, its own port, one identity at a time
per IP), use `ops/run-archive.py`:

```bash
.venv/bin/python ops/run-archive.py start mnembyte --port 8401
.venv/bin/python ops/run-archive.py list
.venv/bin/python ops/run-archive.py stop mnembyte
```

`start` creates `~/mnem-archives/<archive>/{data,vault,operator-vault,agents}` (mode 0700) and an `archive.json` marker, then starts
the room detached with `MNEM_ROOM_DATA_DIR`, `MNEM_VAULT` and `MNEM_OPERATOR_VAULT` pointing there and `--no-mdns`,
logging to `~/mnem-archives/<archive>/run.log`. It refuses a port that is already listening or a folder whose marker names
another archive; `stop` stops only the pid it recorded. Names are 2 to 32 characters of `a-z`, `0-9`, `-`. It never
reads anything inside the vault folders. The room also gets `MNEM_AGENTS_DIR=<archive>/agents`. `run.lock` is held (flock) only while a start runs. A room that never answered, or whose listener cannot be confirmed, is never signalled by `stop`: it prints the pid to `kill` by hand, and `start` still refuses while that pid is alive. `MNEM_ARCHIVES_HOME` replaces `~/mnem-archives` (a root that is, or is inside, `$MNEM_VAULT`, `~/mnem` or `~/.mnem-vault` is refused: those hold keys). Ports 8377 and 8380-8382 are refused.

## The desktop program (macOS)

`Reading Room.app` runs the room with a menu-bar icon (Open Reading Room, the installed Services, Show logs,
Quit) and logs to `~/.mnem-reading-room/logs/`. Its installer, a `.pkg`, also forwards port 443 to the room's
https listener on this machine only, so `https://<name>.local` needs no port. To remove it later:
`sudo "/Library/Application Support/mnem/uninstall-reading-room.sh"` (your vault and the room's data stay).

The packaging is ported from an earlier dashboard written by Rodrigo Marques.

**Updates.** The program is a stable shell; the room inside it updates as a signed *payload* (pure Python) that
the menu offers ("Update to …"), checks and swaps in, switching back on its own if the room does not come up on
it. It follows one release line, `stable` unless you pick `nightly`, and each payload is checked against the key
pinned for its line in `readingroom/updates.py` before it is used. Updating by itself at start is a setting, off by
default.

## Licence

The Reading Room is source-available. It is not open source. Copyright 2026 Portkey Technologies Pte Ltd. You may
use it under the **[PolyForm Noncommercial License 1.0.0](LICENSE)**, for noncommercial purposes. These include
personal use for research, experiment and testing for the benefit of public knowledge, personal study, private
entertainment and hobby projects, without any anticipated commercial application; and use by charitable,
educational, public research, public safety or health, environmental protection and government organizations.
You may change it and share copies, as long as every copy carries the licence terms and the Required Notice in
[`NOTICE`](NOTICE).

Any use that the licence does not permit, such as commercial use, needs a separate commercial licence from Portkey
Technologies Pte Ltd. To ask for one, write to info@mnem.com.

This section is a summary; the licence text governs. [`NOTICE`](NOTICE) says what it covers: the files of
`vendor/mnem-archivist/` that the Reading Room ships are offered under the same licence, and the rest of
mnem-archivist stays private. Third-party material keeps its own licence.
