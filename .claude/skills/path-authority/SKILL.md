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
| `docs/plans/YYYY/MM/DD/<slug>/` inside a code book's code | date to the day; a few files per plan (`plan-vN.md`, `build.json`) | approved plans and build records of code book work (reading-room skill, "Work on a code book"). Approved 2026-12-22: widest = one day's plans (a few). Plans about anything else stay in the principal book |
| `/cards/YYYY-MM/DD/<name>.yobj` | date | archive cards (`readingroom/card.py`) |
| `/qrcards/<2>/<2>/<2>/` | ID | QR cards (`readingroom/qrcard.py`); older cards keep `/qrcards/<id>/` |
| `<chosen folder>/YYYY/MM/DD/` | date | uploads into a folder (the room's date shard under the folder) |
| `/web/YYYY/MM/DD/<slug>` | date | archived copies of outside links (planned) |
| `<sub path>/collections/<name>.yobj` | flat, bounded by the draft's collections | draft push |
| `/.ytypes/<name>.ytype` | flat, bounded | book-local types |
| `/media/items/<medium>/YYYY/MM/DD/<HHMM>-<slug>.yobj` | date | media items over uploaded files (`readingroom/media_lists.py`); medium = audio, video, gif, image |
| `/media/lists/<medium>/<slug>.yobj` | flat per medium, bounded by hand-made lists (a person's playlists of one kind, hundreds over years) | typed media lists (`readingroom/media_lists.py`); medium = audio, video, gif, image, custom. Lists here are re-checked at /approve when a batch deletes or changes an item they reference; a list kept OUTSIDE this area is re-checked only when the list itself is in the batch |
| `/lists/starred/<key>.yobj` | flat, keyed (key = sha256 of `<genesis>/<channel>`, first 16 hex; one person's stars) | starred books (`readingroom/room.py`); awaiting the owner's yes |
| `/licenses/presets/<preset>.yobj` | flat, bounded by the 7 presets | a seller's ready-made licenses (`readingroom/licenses.py`) |
| `/licenses/custom/YYYY/MM/<slug>.yobj` | date (month) | custom licenses (`readingroom/licenses.py`) |
| `/licenses/grants/YYYY/MM/DD/HHMM-<slug>-<6hex>.yobj` | date | license grants, one per purchase, in the holder's book (`readingroom/licenses.py`) |
| `/share/links/<2>/<2>/<2>/<link_id>.yobj` | ID (16-hex link id in pairs, 256 per level) | share links: a magic URL for one media list or item, in the owner's book (`readingroom/share_links.py`) |
| `/media/saved/<medium>/YYYY/MM/DD/<HHMM>-<slug>.yobj` | date | copies saved from someone's share link, with their file records (`<HHMM>-<slug>-<file>.yobj`) beside them (`readingroom/share_links.py`) |
| `/licenses/store-prices/<store>/YYYY-MM-DD-HHMM-<6hex>.yobj` | flat per store (5 stores; a few price changes a year) | a creator's store prices, one record per change so a later price never hides the current one (`readingroom/store_prices.py`) |
| `/market/channels/<slug>.yobj` | flat, bounded (at most 200 channels per book: a seller's channels, tens over years) | marketplace channels (`readingroom/market.py`); the medium is fixed per channel |
| `/market/listings/<channel-slug>/YYYY/MM/DD/<HHMM>-<slug>.yobj` | name folder (the channel), then date to the day | marketplace listings, one per published item (`readingroom/market.py`) |
| `/market/deps/<2>/<2>/<h16>.yobj` (pages `<h16>-<n>.yobj`) | hash (sha256 of the target path, 256 per level); ≤ 1000 listings a record | the market's dependents index: which listings depend on a channel, item, license or file record (`readingroom/market.py`) |
| `/articles/YYYY/MM/DD/<HHMM>-<slug>/article.yobj` | date (UTC; a same-minute clash gets `-2`) | archived web articles for internal research, beside their capture (page.html/png/pdf, source.json), in the kilai/security/archives book (`readingroom/web_archive.py`, `ops/archive-article.py`) |
| `/timeline/list.yobj`, `/timelines/<name>/list.yobj` and their entries `…/YYYY/MM/DD/<HHMM>-<slug>.yobj` (a busy day: direct entries up to WIDEST-24 = 976, then `…/DD/HH/<MMSS>-<slug>.yobj`) | date to the day, to the hour for a busy day; the marker per timeline, `<name>` bounded by hand-made timelines (a few per book) | namespace timelines: a dated list of ONE yType (`readingroom/timelines.py`, design E7 / T1). Approved 2026-12-12: widest = the day folder: direct entries (at most 976) plus its at most 24 hour folders stay within 1000, and each hour folder within 1000, held by the room at /approve (`timelines.WIDEST`, `DIRECT_MAX`); a timeline is only made over an empty folder or one that holds only its own type (checked at create and at /approve, bounded); a timeline is at exactly `/timeline/` or `/timelines/<name>/`, so discovery and the one-type check are string tests, and `lists.find` stops at the marker and never walks a shard |
| `/timeline/YYYY/MM/DD/<HHMM>-<topic>.yobj` in the data book `research` (inside the person's namespace `parann/<archive>/<slug>/`) | date to the day, UTC; the namespace timeline (marker `/timeline/list.yobj`, so the timeline rules above apply); a same-minute clash gets `-2` | research sessions an AI files for the person (`readingroom/research.py`, FR3 of docs/design-first-run-research-and-publish.md). **ASK: the person's yes is still required before anything is filed here.** Widest = one day's sessions (a few a day, ~10,000 in ten years), held at 1000 by the room |
| `/topics/<first character>/<topic>.yobj` in the same book | name folder sharded by the slug's first character; the room refuses past 900 in one letter and proposes two | one page per topic, superseded in place (`readingroom/research.py`). **ASK: awaiting the person's yes.** Tens to hundreds of topics |
| `/archives/<suffix>/<2>/<label>/YYYY/MM/DD/<HHMM>-<slug>-<6hex>/` in the same book (e.g. `/archives/com/ex/example/…`, `/archives/uk/co/bb/bbc/…`) | reverse-domain shard (suffix labels reversed, 2 characters of the registrable label, the label; no dots in any folder), then date to the day | outside pages kept as reference, one folder per capture (`readingroom/research.py`). **ASK: awaiting the person's yes.** ~10,000 a year; one domain's day held at 1000; IPs, localhost, intranet names and URLs with credentials are never archived |
| `/making/YYYY/MM/DD/<HHMM>-<slug>-<6hex>.yobj` | date | making records: what one project used, one record per project, in the maker's private book (`readingroom/making.py`) |

Add a row here when you approve a new area.
