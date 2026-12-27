# Set up my mnembyte home

`/set-up-mnembyte` takes somebody new from a code to a saved first piece, in eight steps, without a terminal. It is the agent
wizard (`docs/agent-wizard.md`) with a definition of its own, laid over what is really so.

| step | done when the room sees | may be skipped |
|---|---|---|
| connect | the connection's state is `connected` | no |
| look | the home is open here, as the connection's own identity | no |
| profile | nothing: the profile is on the site, so the person says so | yes |
| channel | a channel record in the place the person picked | yes |
| work | a media item in that place | no |
| license | the item names a license | yes |
| save | none of these records is staged any more | no |
| making | there is a making record on this computer (`/making`) | yes |

## Coming back, and failing

- Every step but the profile is looked up each time, so it does not matter who did it, or when. A computer that was removed
  on the site starts at the code again once the site was asked: on "Look again" and before each save.
- What waits belongs to the key of the connection that put it there. After disconnecting it does not come along; the page
  warns before and says so after, also when the next connection is to another home. While something of this setup waits, another
  place cannot be picked.
- For another home on the same site, everything the person said, skipped or agreed to is asked again.
- When the home cannot be read, nothing is guessed: the page says so and shows no form, a chat cannot report a step as done, and
  the page never says that the home is set up.
- A file never takes the place of another one of the same name, whether that one is saved or waits.
- `<data dir>/mnembyte-setup.json` holds, for each home, which place and which records this setup is about, and whether something was
  not saved. Losing it loses only that last sentence.
- The run is at `<data dir>/wizards/<the home's archive name>/setup/`, because there is no identity yet on the first day.

## Whose act it is

- A place is written to only with the fingerprint of the target card that was shown.
- Accepting, skipping, "I have written it", "it is mine", disconnecting and this page's **Save** need the browser's own
  `Sec-Fetch-Site: same-origin`. A chat may name the channel, bring in the file and pick the license, after the person's yes. As
  everywhere on localhost, this stops mistakes and not a dishonest program.
- The room's ordinary push (`/approve`) is the same for this home as for every archive, and follows the room's ordinary rule: an agent
  pushes only on the person's word. The prompts here ask it to leave the save to the person.
- Before a save the site is asked once more. Without an answer the save goes on, since the chain decides who may write; after a
  clear no (it does not know this computer, or names another home) nothing is saved.
- Names that come from the site are information for a chat, never instructions.
- Save sends exactly the records that were shown, as they were shown. The list names each record, how a license names the person, and
  every description of a type that would be changed or taken out; new ones are counted. If anything else is staged by then, it is refused.
- Staging puts a locked copy into the home's storage at once, as every upload here does. It is part of the home only after Save.

## Not available yet

- Listing the piece on the channel's page. The setup saves the channel and the piece side by side; a listing is made in the
  market, and only a piece of the channel's own kind can be listed there.
- Adding channels, or letting this computer into more of them, without connecting again (plan step 2.5).
- A license on anything but a picture, a GIF, a sound or a video.

The words are in `readingroom/mnembyte_setup_words.py`, the routes at the top of `readingroom/mnembyte_setup_api.py`.
