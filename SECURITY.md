# Security policy

## Reporting a problem

Please report security problems **privately**. Never open a public issue, comment or pull request about
one.

- If this repository offers **Report a vulnerability** under its Security tab, use that: it is GitHub's
  private vulnerability reporting, and only the maintainers can see it.
- Otherwise, email <info@mnem.com> with "Security" in the subject.

Tell us what you found, how to reproduce it, and which version you ran (`readingroom issue --info` prints
it and sends nothing). Do not send real keys, recovery words, grants or private archive content; describe
them instead. We will acknowledge your report, keep you told of progress, and credit you when the fix
ships, if you would like that.

## In scope

- the Reading Room (this repository: the web app, the `readingroom` and `mnem` commands, and the scripts
  it ships)
- the archivist code it carries under `vendor/mnem-archivist`
- the release feed: how updates are signed, offered, checked and applied

## Out of scope

Problems in third-party services or dependencies that are not specific to how the Reading Room uses
them, and reports that need physical access to an unlocked machine.

## Rewards

This is not a bug bounty programme, and we cannot promise a reward. We are grateful for every report all
the same.
