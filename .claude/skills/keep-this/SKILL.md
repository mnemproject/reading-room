---
name: keep-this
description: Keep a version of what the person is making (a web piece, a three.js scene, a film, an app, any project folder) in the private library of their mnembyte home, through the running Reading Room, and get any earlier version back exactly. Use this WHENEVER the person says "keep this", "keep this version", "save this version", "remember how it looks now", "go back to version 3", "show me the versions", "what changed since", or finishes a step of a project they already keep versions of and asks to save it. Not for filing documents into an archive (that is the reading-room skill), and never for publishing.
---

# Keep this

One command keeps the project's folder as its next version. It waits on this computer. Nothing reaches the chain until the
person says yes to a push. Details: `docs/keep-this.md`.

The room must be running (reading-room skill). On another port, give `--room http://127.0.0.1:<port>`.

## Keep a version

```bash
.venv/bin/python ops/keep.py save <folder> --title "<what they are making>" --note "<what this version is>" --tool "Claude" --render <picture, film or sound>
```

- **The first time in a project it answers 3** and prints the target card. Show the card. On their yes, run it again with
  `--target <fingerprint>`. It is remembered, so later versions need no card.
- `--title` counts the first time only. `--note` is one line in the person's words, or yours about what changed.
- `--render`: how it looks or sounds now. Make a screenshot when it is something to look at. A small preview is kept;
  `--full-render` keeps all of it, when they ask. Put renders outside the project folder, or `--leave-out renders`, or each
  one is kept whole as one of the files too.
- Then say in one line what was kept, and open the page it prints in the browser pane.

**When it stops, nothing was kept.** Say why, in its words:

| It says | Do |
|---|---|
| it looks like a password, a key or a token | Show the file and line, never the value. Offer to move it out of the project. `--not-secret <id>` only when the PERSON says that it is not one; never decide that yourself |
| a file was taken down | Tell them which. There is no way around it |
| not enough to pay | Tell them what it takes and what the key has |
| push what waits first | Show what waits (below) |
| take something off what waits | Open the library's review page (`waiting --json` gives it) and ask what to take off |
| an app staged changes in this book | Show them its request under Services. Do not take the app's changes off by yourself |
| more than 2,000 files | Find what a tool makes (`dist`, `build`, caches) and ask to `--leave-out` it |

Read what it **left out** and tell them once: `.env`, key files, hidden files, links and `node_modules` are never in a version.
If it says **NOT LEFT OUT**, what they wanted left out is in the version: say so at once, find the right name, take that version off what
waits (the library's review page), and keep it again. Tell them which files were **only partly checked** for secrets, and why.
If the making record has open questions, ask them (reading-room skill, "Making something from other people's works").

## Send what waits: only on their yes

```bash
.venv/bin/python ops/keep.py waiting
```

Show them all of it: the versions, anything else that waits, the fee and the target card. On their yes to exactly that:

```bash
.venv/bin/python ops/keep.py push --batch <name> --target <fingerprint>
```

If something was added since, it is refused: show it again. "Keep this" is never a yes to a push. The commit's note is fixed,
because notes are not sealed: never put a title in one. `waiting` also names every other change that would go along; if they do not know
one of those, do not push.

## Look, and go back

```bash
.venv/bin/python ops/keep.py list <folder>
.venv/bin/python ops/keep.py back <folder> <number>
```

`back` puts the version in a **new** folder beside the project, byte for byte, and never touches the project. If they want to
go on from it, ask before you copy anything over their files, and keep the present state first.

A project is its folder. If they rename or move it, the next save starts a **new** project at version 1; the old one stays in the list.
Say so before they move it, or put it back under its old name first.
