# Contributing

Thank you for using the Reading Room and for taking the time to tell us what you found. Issues are how
problems get fixed and ideas get built, so every report helps.

## Raising an issue

Pick whichever is easiest:

- **On GitHub.** Open <https://github.com/mnemproject/reading-room/issues/new/choose> and choose one of
  the three forms: **Bug report**, **Feature request** or **Question**.
- **From the terminal.** Run `readingroom issue` (add `--kind feature` or `--kind question`, and
  `--title "..."` if you like). It prints your version details and a link that opens the right form with
  them filled in. `--open` opens the link in your browser. It sends nothing by itself.
- **From the room.** Every page has a **Report an issue** link at the bottom right.
- **Through your AI agent.** Paste this to Claude Code (or another agent) in your Reading Room folder:

  > I want to report a problem with the Reading Room. Run `readingroom issue --kind bug`, help me write a
  > clear title and description, show me the full text, remove anything private, and give me the link to
  > submit it myself. Do not create the issue for me.

## What to include

- What happened, and the exact error sentence if there was one.
- What you expected to happen.
- The smallest set of steps that shows the problem.
- The output of `readingroom issue --info` (version, Python, operating system).
- For a feature: the problem you want solved, before any solution.

## What never to include

Issues are public. Never put any of these in an issue, a comment or a screenshot:

- identity keys, or anything from `~/.mnem-vault`
- recovery words (the 12 or 24 words you wrote down)
- grants, keyrings, seat files, tokens, passwords or API keys
- the content of a private book, or names and addresses from it

If a log or a screenshot holds any of these, cut that part out or describe it in words instead. If you
think you found a security problem, do not open an issue: follow [SECURITY.md](SECURITY.md).

## How follow-ups work

Everything continues on the issue. Maintainers reply there, and GitHub notifies you when they do. Please
answer questions on the same issue rather than opening a new one.

Labels tell you where an issue stands:

| Label | Meaning |
| --- | --- |
| `bug` | Something does not work as it should. |
| `enhancement` | A new feature or a change to how something works. |
| `question` | A question; it closes once answered. |
| `needs-info` | We need something from you before we can go on. It may close if nobody answers. |

## Pull requests

Pull requests are welcome **after an issue has agreed the change**. Open or comment on an issue first and
wait for a maintainer to say yes, so that nobody spends time on a change that cannot be taken. The source
is published under a noncommercial, source-available licence, and changes are taken in under the same
terms.

## Licence

The Reading Room is source-available under the
[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0/): you may
use, change and share it for noncommercial purposes. For commercial use, or any licensing question, write
to <info@mnem.com>.
