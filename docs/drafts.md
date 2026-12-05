# Drafts: load, arrange, push, close

A **draft** is a local arrangement of things that already exist somewhere else. It is never pushed as
itself and never signed. You load a source, arrange what it holds, pick, push the pick to a channel, and
close the draft. Everything you did is kept in its history.

## Sources (origins)

| source | what a pull reads | an item's identity (key) |
|---|---|---|
| a **folder** on this machine (an external disk too: `/Volumes/…`) | every file; hidden/system entries skipped, links not followed | `<n>:<file path>` |
| a **channel**, or channel + sub-path: `metarium://<genesis>/<ch>/<sub-path>` | every record under the sub-path, from the index | `<n>:<metarium URI pinned to the leaf kuri>` |
| **Apple Photos** on this Mac | every item's id, time, place, filename (≈6 s for tens of thousands) | `<n>:<Photos id>` |

The draft holds **pointers, not copies**. Bytes are read only when you push. An Apple Photos picture
stays in iCloud Photos and on the phone.

A folder that is, or holds, the operator vault or the room's own data folder is refused.

## Arranging

Each source is mirrored under a mount folder (`/hdd/…`, `/photos/YYYY-MM/DD/…`). You can then:
- make folders, move, rename and drop;
- tick items (shift-click for a range, a folder for everything under it);
- filter to the ticked items, in rounds;
- save the ticked items as a **collection**. Collections can hold other collections.

**Pull** reads every source again. Items it already knows stay where you put them, dropped items stay
dropped, and new items arrive at their mirrored place carried through your folder moves. Nothing is
replayed, so an old operation never lands on a different file that now has an old name. Collections and
ticks are stored by item key, so moving an item keeps it in its collection.

## Pushing

A **connection** is a push target, `metarium://<genesis>/<ch>/<sub-path>`, and the draft keeps it.
Pushing **a draft, the selection, a folder or a collection** takes three steps:

1. **Plan.** You see every row (draft path → record path in the book), what is **held** and why, the
   collection records, and which principal book each chain's conversation record goes to.
2. **Stage.** Bytes are read from each pointer and sealed under the **target book's key**. The book
   must hold nothing else staged, so the batch you confirm is exactly this push.
   - Folder files must still be plain files inside their source, unchanged since the pull.
   - Photos are exported as a copy to a temp folder, staged, then deleted.
   - A record from a channel is re-sealed and carries `identity:replicates` → its source URI. This is
     how a record crosses to **another book** (re-seal) or **another chain** (the passport).
3. **Confirm**, on the person's word. This makes one commit per book (`expect_paths`), reads back the
   head, and records the commit in the draft's history and on the connection. **Cancel** unstages.

**Collections.** A collection is filed as a book-local type `collection` that inherits yettagam's
`/ytypes/list/`. Its record lists the members' records, with `taken_at`, `place` and `kind`, and lists
sub-collections as items. Members are filed by date (photos at `photos/YYYY-MM/DD/<file>`), so one
record can sit in many collections without moving.

**Screenshots** follow the person's own rule when one is set (`MNEM_ROOM_SCREENSHOT_ARCHIVES`, a list of archive names): to any archive not listed they are held, and the plan says so. Unset, they go with the rest of the push.

## The conversation record

Each confirmed push journals its actions in the conversation record's shape (`kind`, `metarium://`
target, outcome with the commit). They come from `GET /api/draft-actions?since=` or
`ops/converse.py actions`. The agent folds them into the exchange that did them. The record is then
saved the usual way (`converse.py stage` / `push`) and split by chain: a read from one chain and a push
to another become one record in each chain's principal book, and neither names the other.

## API

`/api/drafts`:
- `GET`, `POST` (name, kind, path | uri, mount)
- `/{id}`, `/{id}/children?folder=`, `/{id}/under?paths=`, `/{id}/history`
- `/{id}/origins`, `/{id}/origins/remove`, `/{id}/pull`, `/{id}/reapply`
- `/{id}/mkdir | move | rename | drop | select`
- `/{id}/collections`, `/{id}/collections/{name}`
- `/{id}/connections`, `/{id}/connections/remove`
- `/{id}/close | reopen`
- `/{id}/push/plan`, `/{id}/push/{plan}` + `/stage`, `/confirm`, `/cancel`
- `/{id}/pushes`
- `/api/draft-actions`

Background pulls go to `GET /api/drafts/jobs`.
