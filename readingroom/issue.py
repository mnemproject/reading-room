"""`readingroom issue` — a prefilled GitHub issue for the public repo, and nothing sent.

It prints a short diagnostics block (versions and the operating system) and a link to the right issue form
on https://github.com/mnemproject/reading-room with that block filled in. The PERSON reviews it and submits
it on GitHub; this command never submits anything.

HARD RULES, each pinned by tests/test_issue_cli.py:
- no network call of any kind (it builds a URL; `--open` hands it to the browser, which is the person's act)
- it never reads keys, the vault, grants, keyrings or seat files, and never names an identity or an email
- no absolute home path: the person's home folder is written as `~`
- the URL stays under `URL_CAP` characters (the diagnostics are cut, never the form choice)
"""
from __future__ import annotations

import json
import os
import platform
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Optional

from . import __version__

REPO_URL = "https://github.com/mnemproject/reading-room"
NEW_ISSUE_URL = REPO_URL + "/issues/new"
CHOOSE_URL = NEW_ISSUE_URL + "/choose"

#: `--kind` → the issue form's file name under .github/ISSUE_TEMPLATE/
TEMPLATES = {"bug": "bug_report.yml", "feature": "feature_request.yml", "question": "question.yml"}

#: The form field the diagnostics fill: the `id:` of the Version textarea in every form above.
VERSION_FIELD = "version"

#: GitHub and browsers cope with longer, but some links get cut near 2000 characters on the way.
URL_CAP = 2000

TRUNCATED = "\n…(truncated)"

REMINDER = "Nothing was sent. Review it, remove anything private, then submit it yourself on GitHub."


def redact(text: str) -> str:
    """The person's home folder as `~`, in every spelling this machine gives it."""
    homes = set()
    for h in (str(Path.home()), os.environ.get("HOME") or "", os.environ.get("USERPROFILE") or ""):
        h = h.rstrip("/\\")
        if len(h) > 1:
            homes.add(h)
            try:
                homes.add(os.path.realpath(h))
            except OSError:
                pass
    for h in sorted(homes, key=len, reverse=True):     # the longest first, so a nested spelling wins
        text = text.replace(h, "~")
    return text


def _archivist_pin() -> Optional[str]:
    """The vendored archivist's commit, from vendor/VENDORED.json beside the package (a release carries it).
    That file holds only the pin and file lists — no key, no identity."""
    path = Path(__file__).resolve().parent.parent / "vendor" / "VENDORED.json"
    try:
        with open(path, encoding="utf-8") as fh:
            commit = json.load(fh).get("archivist_commit")
    except (OSError, ValueError):
        return None
    return str(commit)[:12] if commit else None


def diagnostics() -> str:
    """Versions and the operating system, one fact per line. Nothing about the person, their archives or
    their machine's name."""
    pin = _archivist_pin()
    lines = [
        f"Reading Room: {__version__}",
        f"Archivist (vendored): {pin or 'unknown'}",
        f"Python: {platform.python_version()} ({platform.python_implementation()})",
        f"OS: {platform.system()} {platform.release()} {platform.machine()}".rstrip(),
        f"Install: {'desktop app' if getattr(sys, 'frozen', False) else 'source checkout'}",
    ]
    return redact("\n".join(lines))


def issue_url(kind: str, title: Optional[str], diag: str, *, cap: int = URL_CAP) -> str:
    """The new-issue link for `kind`'s form, with `title` and the diagnostics in the Version field. The
    diagnostics are cut (and say so) until the link fits under `cap`."""
    if kind not in TEMPLATES:
        raise ValueError(f"kind must be one of {sorted(TEMPLATES)}")

    def build(body: str) -> str:
        q = [("template", TEMPLATES[kind])]
        if title:
            q.append(("title", redact(title)))
        q.append((VERSION_FIELD, body))
        return NEW_ISSUE_URL + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)

    diag = redact(diag)
    url = build(diag)
    if len(url) < cap:
        return url
    keep = len(diag)
    while keep > 0:
        keep = keep // 2 if len(url) > 2 * cap else keep - 32
        url = build(diag[:max(keep, 0)] + TRUNCATED)
        if len(url) < cap:
            return url
    return build("")      # a title alone too long for the cap: the form still opens, with nothing filled in


def run(kind: str = "bug", title: Optional[str] = None, *, info: bool = False, open_: bool = False,
        out=None) -> int:
    out = out or sys.stdout
    diag = diagnostics()
    if info:
        print(diag, file=out)
        return 0
    url = issue_url(kind, title, diag)
    print("Diagnostics (goes in the Version field):\n", file=out)
    print(diag, file=out)
    print(f"\nOpen this link to file a {kind} report on GitHub:\n\n{url}\n", file=out)
    if open_:
        webbrowser.open(url)
    print(REMINDER, file=out)
    return 0


def add_parser(sub) -> None:
    """`readingroom issue` on the server's command line (readingroom/server.py `main`)."""
    p = sub.add_parser("issue", help="print version details and a prefilled GitHub issue link (sends nothing)")
    p.add_argument("--kind", choices=sorted(TEMPLATES), default="bug", help="which form (default: bug)")
    p.add_argument("--title", default=None, help="the issue's title")
    p.add_argument("--info", action="store_true", help="print only the diagnostics block")
    p.add_argument("--open", dest="open_", action="store_true", help="open the link in your browser")


def main(argv: Optional[list] = None) -> int:
    """`python -m readingroom.issue …` — the same command without the server's parser."""
    import argparse
    ap = argparse.ArgumentParser(prog="readingroom")
    add_parser(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args(["issue", *(argv if argv is not None else sys.argv[1:])])
    return run(a.kind, a.title, info=a.info, open_=a.open_)


if __name__ == "__main__":       # pragma: no cover
    sys.exit(main())
