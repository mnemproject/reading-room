---
name: path-authority
description: The folder-path authority for mnem books — answers "will this folder layout scale?" and approves (or changes) a path before anything is filed there. Use this WHENEVER a path is chosen for something in a book — an agent proposing where to archive a file or a conversation, code or a plan that makes folders by itself (QR cards, uploads, captures, records per person, per item, per ID), a review of a feature that writes into books, or the person asking "is this path scalable?", "where should these go?", "how should this folder be organised?". It reasons with the person and gives a short approval; it is a skill, not a script, and it never stages or pushes anything itself.
---

# The path authority

A book is read through its folders. A folder that keeps growing gets slow to list, to browse, to page and to back
up, and a path can never be moved once records point at it. So every path that will hold more than a handful of
things gets a look from this skill BEFORE the first thing is filed there. It is judgement, not a gate: you ask the
questions below, pick a layout, and give an approval the person can read in ten seconds.

It applies everywhere: paths you propose in chat, paths a room feature makes by itself, paths in a plan or a PR,
in the Reading Room and in the archivist alike.

## The questions

Answer each one in a few words. These answers ARE the review.

1. **What goes here, and how many in a year? In ten?** A guess with a reason is fine ("one per conversation, a
   few a day → ~1,000 a year").
2. **What tells two of them apart?** A date (a recording, a conversation, a capture), an ID or hash (a QR card, a
   blob, an actant), a person's or a project's name, or a fixed set (types, settings).
3. **How will people look for them?** By date ("what did we do in November"), by ID (a scan, a link), by name, or
   not at all (only through links).
4. **Who writes here?** One writer, several machines, a scheduled run? Two writers making the same name is a
   clash; the layout should make that impossible (an ID, a time to the minute, a slug).
5. **Can the folder grow without limit?** If yes, it needs a shard. If it is bounded forever (the 12 months of a
   year, a project's handful of settings), flat is fine — say what bounds it.

## The layouts

| when | layout | example | widest folder |
|---|---|---|---|
| dated material | **date shard**: `/<area>/YYYY/MM/DD/<HHMM>-<slug>` | `/conversations/2026/11/30/1200-show-book-items-in-the-panel.yobj` | one day's items |
| an ID or a hash names it | **ID shard**: `/<area>/<2>/<2>/<2>/`, the ID in lower case cut in pairs | `/qrcards/k7/q3/xf/` | 30 × 30 = 900 per level (the card alphabet) |
| content addressed (blake3) | **hash shard**: `/<area>/<2>/<2>/<hash>` | the store's own `/files/blake3/ab/cd/<hash>` | 256 per level |
| a person, project or place by name | **name folder**, then date or ID inside it | `/sam-lee/research/2026-11/29/music-notes/` | the number of names (bounded) |
| a fixed, small set | **flat** | `/.ytypes/`, `/plans/` | say the bound |

Rules of thumb:

- **No folder should be expected to pass ~1,000 direct entries.** Listings page at 500, and the browse page is a
  grid a person scrolls.
- **Date shard to the day** for anything that can arrive many times a day; to the month (`YYYY/MM`) when it is a
  few a month. The leaf starts with the time (`HHMM-`) so a day reads in order.
- **ID shard in pairs, three levels, for six-character IDs.** For longer IDs use the first three pairs and keep the
  whole ID as the leaf.
- **A name folder is not a shard.** Under `/people/<name>/`, still date-shard or ID-shard what accumulates.
- **Never a folder per item at the top of an area** (`/qrcards/<id>/` was exactly this; fixed 2026-11-30).
- **Paths are lower case, hyphens, no spaces** (the room's upload makes names URL-friendly anyway).
- **Same thing, same place.** Check the table of areas below first; do not invent a second home for something
  that already has one.

## The approval

Give it in chat, before anything is staged, in this shape:

```
path:     /qrcards/<2>/<2>/<2>/card.yobj        (k7/q3/xf for K7Q-3XF)
holds:    one folder per QR card, its record and the files uploaded through it
growth:   sheets of 8–200; thousands over years
scheme:   ID shard, 3 × 2 characters of the card ID (alphabet of 30 → ≤ 900 per level)
widest:   900 entries per folder, at 810,000 cards
verdict:  APPROVED
```

- **APPROVED** — go ahead (the person still says yes to the path, as the reading-room skill requires).
- **CHANGED** — show the layout you recommend instead, and why, and approve that one.
- **ASK** — a question only the person can answer (how many will there really be? by what will they look?).

When the approval is for a feature (code that makes paths by itself), put the same block in the plan or the PR
description, and add a test that the feature's paths follow it. When it is for something kept in a conversation
record, add it to that record's `decisions[]`.

## Checking a book that already exists

To see whether a folder is growing too wide, list it through the running room and count:

```bash
curl -s "$R/api/archives/<a>/books/<book>/list?folder=/qrcards/&limit=500" | python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d.get('entries', d)), 'entries', '(more pages)' if d.get('next_cursor') else '')"
```

A wide folder that already has records in it is not moved (links point at it). New items go to the sharded layout
from now on, and readers keep reading both, as QR cards do (`readingroom/qrcard.py`: `card_dir` and `legacy_dir`).

## Areas the room already uses

| area | layout | who makes it |
|---|---|---|
| `/conversations/YYYY/MM/DD/HHMM-<slug>.yobj` | date | `ops/converse.py path` (sub-sessions nest under the parent's date) |
| `/cards/YYYY-MM/DD/<name>.yobj` | date | archive cards (`readingroom/card.py`) |
| `/qrcards/<2>/<2>/<2>/` | ID | QR cards (`readingroom/qrcard.py`); older cards keep `/qrcards/<id>/` |
| `<chosen folder>/YYYY/MM/DD/` | date | uploads into a folder (the room's date shard under the folder) |
| `/web/YYYY/MM/DD/<slug>` | date | archived copies of outside links (planned) |
| `<sub path>/collections/<name>.yobj` | flat, bounded by the draft's collections | draft push |
| `/.ytypes/<name>.ytype` | flat, bounded | book-local types |

Add a row here when you approve a new area.
