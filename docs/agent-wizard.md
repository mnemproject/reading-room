# The agent wizard

A wizard is an ordered list of conversations. Each has a prompt. The person accepts, edits or skips each prompt on
`/wizards/<archive>`, and their own Claude session works on the accepted one. The room calls no model.

Accepting a prompt starts a conversation. It never approves a chain write, a push or a request: those keep their own
confirmation, and the wizard's code has no way to make one.

## Definitions

One JSON file per version, shipped in `readingroom/data/wizards/<id>.v<version>.json` and checked when the room starts.

```json
{"id": "setup-namespaces", "version": 1, "title": "Set up my namespaces", "about": "One line about the whole task.",
 "conversations": [
   {"id": "purpose", "title": "What is this for?", "why": "Why this step is here.", "needs": [],
    "done_when": "What must be true at the end.", "prompt": "The text the chat works from. {archive} is filled in."}]}
```

- All fields are required and no others are allowed. `needs` names earlier conversations only.
- `{archive}` is the only placeholder.
- **Never edit or delete a shipped version.** A run keeps the version it began with and checks its digest. To change a
  wizard, add the next version's file. `tests/test_wizards.py` pins the digest of each shipped version.

## Runs

A run is one file: `<data dir>/wizards/<archive>/<identity>/<run>.json`. It holds the decisions, the person's edited
prompts, the claim and the outcomes. It does not hold the shipped prompts, so changing the file cannot change one. An accepted prompt is held
to the digest that was accepted. A run file that is damaged or does not match offers nothing, and the page says so.

| state | meaning |
|---|---|
| waiting | something it rests on (what it needs, and what that needs) is not done or skipped |
| offered | the person may accept, edit or skip it |
| accepted | a chat may claim it |
| working | one chat holds the claim |
| done | the chat reported an outcome |
| skipped | passed over; counts as settled for what needs it |

- Editing is not accepting. An accepted prompt that is edited is offered again.
- Reopening a conversation also offers again the later ones that need it and were accepted but not begun. One that is
  being worked on must end first. Old outcomes are kept.
- A claim is stale after 2 hours with no sign of life. Any chat may then release it. The person can take it back any time.
- Starting a wizard with an unfinished run returns that run.

## A wizard over what is really so

`WizardService(seen=…)` may be given a function that looks at the real state: `{conversation: True | False | None}`. True
is done, whoever did it. False is not done: it is offered again, a chat cannot report it done, and an old outcome is kept as
an earlier one. None means nobody can tell, and the stored decision stands. `person_did` ends a conversation on the
person's own word. The home's setup uses both, with its own definitions in `readingroom/data/wizards/mnembyte/`:
`docs/mnembyte-setup.md`.

The other wizards use it with `readingroom/first_steps.py`: a namespace that was made and a first file that was pushed count as done
in **First steps** (`first-steps`), whoever did them. The local Archivist's page ticks its own last steps from the same record,
with `GET /api/first-steps?genesis=<0x…>`. A namespace counts when the person's own request for one was answered with one, or when the
chain seats them as an actant of one. A book of theirs in somebody else's namespace does not count. That call also has the room read
its mail, at most once in 30 seconds, and waits 2 seconds for it: what a slower read finds shows the next time.
Two limits: over the relay the room cannot read seats, so there only an answered request counts; and the mail of an identity whose key
is in a browser extension is not read by that call (it would ask the person to sign), only when they open the room. A step's id there is the conversation's id, so do not rename one.

## API

The routes are listed at the top of `readingroom/wizards_api.py`. The person's acts are `accept`, `edit`, `skip`, `reopen`
and `take-back`. They need `click: true` and the browser's own `Sec-Fetch-Site: same-origin`, and `accept` and `edit` also
need the digest of the prompt that was shown. The chat's acts are `claim`, `alive`, `release` and `done`.

## Limits

- Nothing on localhost can tell a dishonest local program from the person's browser. The click check stops a chat from
  accepting by mistake, and the skill forbids it. It is not a lock. This is why accepting carries no authority.
- Only two sources of prompt text exist: the shipped file and the person's edit. A chat's outcome is shown as the chat's
  words and given to later conversations as `notes`, never as a prompt.
- Edits, outcomes and link titles that look like they hold a key, a token or recovery words are refused. So is any long
  hex or encoded string, such as a sha256. In a link's address, long names made of plain words and
  numbers are fine, and so are a chain genesis in a `metarium://` link, a commit in a GitHub link and the id in a Google
  Docs or Drive link. Another long code in an address is refused, because it cannot be told from a key: link a page
  above it instead.
- The key check runs when something is saved, not when it is read, so a stricter check later never loses a run.
- Two rooms on one data folder take turns through a lock file, `<data dir>/wizards/.lock`.
