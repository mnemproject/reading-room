"""`readingroom issue` — a prefilled GitHub issue for the public repo; filed only on the person's word.

By default it prints a short diagnostics block (versions and the operating system) and a link to the right issue
form on https://github.com/mnemproject/reading-room with that block filled in. The PERSON reviews it and submits it
on GitHub; the default sends nothing.

`--submit` files it through the PERSON's own `gh` (`gh issue create`), and only after: the scrub's word list loaded
(it fails closed), the target is one of the two public repos (`mnemproject/reading-room`, or, with `--repo`, the
archivist's public issue repo `mnemproject/archivist`), `gh` names the github.com account it is signed in as (none:
refused), BOTH targets checked public with `gh repo view`, the exact scrubbed title and body are shown in full with
that account ("Signed in to GitHub as: X") and a confirmation code (a hash of the repo, the account, the text and the
act: a new issue, a search, or a comment on #N), and they said yes (an interactive y/N, or, where there is no
terminal, `--yes --confirm <code>`, which sends nothing unless the account, the text and the act are the ones shown).
The code proves the text is what was SHOWN; it is not the person's yes, which comes from the person.
The duplicate search (`gh issue list --search <title words>`) sends the person's words to github.com, so it is its
own act with its own code: it runs only after the text and the words it would send are shown, on the person's yes to
it (a y/N in a terminal; `--search --confirm <search code>` without one, never with `--yes`), and a match offers a
comment instead of a duplicate (`--comment-on N` with the code printed beside #N). Before a new issue is created, an
open issue by the same account with the same title (read from a LIST of that account's open issues, never the
lagging search index; exact or equal but for case) refuses it, and before a comment, the same account's identical
comment already on #N refuses it (its URL shown), unless `--again`: a retry after a timeout never files or posts
twice. Every
`gh` call runs with the shared module's `gh_env()` (no GH_TOKEN, GITHUB_TOKEN, enterprise tokens or hosts, GH_HOST,
GH_REPO or XDG_CONFIG_HOME from the caller, and GH_CONFIG_DIR pinned to the account's own `~/.config/gh`) and names
`github.com/<owner>/<repo>`, so it is the person's own login on github.com.

THE SCRUB is the archivist's `content.issue_scrub`, vendored: the one scrub both public issue tools use. It is a
backstop, not a licence: never put keys, recovery words, grants or private content in an issue, scrub or no scrub.

HARD RULES, each pinned by tests/test_issue_cli.py:
- the default makes no network call of any kind (it builds a URL; `--open` hands it to the browser, which is the
  person's act); `--submit` reaches GitHub only through the person's own `gh`, never with a token of its own
- it never reads keys, the vault, grants, keyrings or seat files, and never names an identity or an email
- everything it shows or sends goes through the shared scrub (`scrub`), with the room's archive names and the
  release audit's words added; without the scrub's word list nothing is built or sent
- the URL stays under `URL_CAP` characters (the diagnostics are cut, never the form choice)
"""
from __future__ import annotations

import functools
import json
import os
import platform
import re
import subprocess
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
    """The text with everything private taken out (`scrub`), as a string. The home folder becomes `~`."""
    return scrub(text)[0]


# ---- the scrub ----------------------------------------------------------------------------------------------
#
# ONE scrub for both public issue tools: the archivist's `content.issue_scrub` (vendored here under
# vendor/mnem-archivist), the same module the archivist's `ops/report-issue.py` uses, with one hostile corpus and
# one set of tests. Two scrubbers drifted apart and each leaked what the other caught, so the room keeps none of
# its own. What it adds is only the room's NAMES: the archives this room holds and the release audit's word lists
# (ops/nightly.py DEFAULTS `deny_words` and `audit_words`), passed to it as `names`.
#
# It is a BACKSTOP. It never makes it fine to paste keys, recovery words, grants or private book content into an
# issue, and it does not catch everything (content/issue_scrub.py, "WHAT IS NOT CAUGHT"); the person reads the
# whole text before anything is sent. It FAILS CLOSED: without its 2048-word BIP39 list it produces no text.


class Refused(Exception):
    """Why nothing was filed (or built): said to the person as it is."""


def _shared():
    """The vendored archivist's `content.issue_scrub`. Missing, it refuses: there is no fallback scrub."""
    from . import archivist
    archivist.ensure_services_importable()
    try:
        from content import issue_scrub
    except ImportError as e:
        raise Refused(f"the shared issue scrub (content.issue_scrub) is not installed ({e}); nothing can be "
                      "scrubbed, so nothing is built or sent") from None
    return issue_scrub


def require_word_list() -> frozenset:
    """Fail closed: the 2048 BIP39 words, or Refused (the shared module's `bip39_words`)."""
    s = _shared()
    try:
        return s.bip39_words()
    except s.Refused as e:
        raise Refused(str(e)) from None


@functools.lru_cache(maxsize=4)
def _nightly_defaults(path: str, mtime_ns: int) -> tuple:
    """DEFAULTS' `deny_words` + `audit_words` from ops/nightly.py at `path`, parsed once per version of the file."""
    import ast
    out: list = []
    try:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
    except (OSError, SyntaxError, ValueError):
        return ()
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "DEFAULTS" for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and k.value in ("deny_words", "audit_words"):
                    try:
                        out += [w for w in ast.literal_eval(v) if isinstance(w, str) and w]
                    except ValueError:
                        pass
    return tuple(out)


def _nightly_words(root: Optional[Path] = None) -> list:
    """The release audit's `deny_words` and `audit_words` (ops/nightly.py DEFAULTS, plus the nightly's own
    config.json lists): the names that must never reach a public file must never reach a public issue either.
    Read as data (the module is never imported or run), and only where the source tree has it: the download
    does not carry ops/nightly.py, and then this is empty."""
    root = root or Path(__file__).resolve().parent.parent
    src = root / "ops" / "nightly.py"
    try:
        out = list(_nightly_defaults(str(src), src.stat().st_mtime_ns))
    except OSError:
        out = []
    cfg = Path(os.environ.get("MNEM_ROOM_NIGHTLY_HOME") or Path.home() / "mnem-work" / "room-nightly") / "config.json"
    try:
        mine = json.loads(cfg.read_text(encoding="utf-8"))
        for k in ("deny_words", "audit_words"):
            out += [w for w in mine.get(k) or [] if isinstance(w, str) and w]
    except (OSError, ValueError, AttributeError):
        pass
    return out


def _archive_names() -> list:
    """The names of the archives this room holds and of the identities it holds in each: the folder names under
    its data dir's `join/` and `join/<archive>/`. Names only; no file in them is opened (a `.`-folder is a lock or
    a mint's staging, never a name)."""
    from .wiring import Config
    base = Path(Config.from_env().resolved_data_dir) / "join"
    out: set = set()
    try:
        archives = [e for e in os.scandir(base) if e.is_dir() and not e.name.startswith(".")]
    except OSError:
        return []
    for a in archives:
        out.add(a.name)
        try:
            out.update(e.name for e in os.scandir(a.path) if e.is_dir() and not e.name.startswith("."))
        except OSError:
            pass
    return sorted(out)


def _is_prefix_word(w: str) -> bool:
    """A word list entry that names a PREFIX (`<tenant prefix>-`, `<network>.`): it ends in `-` or `.`."""
    return len(w) > 1 and w.endswith(("-", "."))


def _prefix_words() -> list:
    """The release audit's words that are prefixes. The shared scrub matches a name only when a non-alphanumeric
    follows it, so a prefix alone takes nothing out of `<prefix>abc`: the room feeds the full names that start with
    it (`_room_names`) and refuses any text that still holds one (`_prefix_left`)."""
    return [w for w in _nightly_words() if _is_prefix_word(w)]


def _room_names(names: Optional[list] = None) -> list:
    """Every name the scrub takes out: `names` (an archive, deployment or tenant name the caller passed), the
    release audit's words, the archives and identities this room holds, and, for each prefix word, every one of
    those names that starts with it."""
    nightly = _nightly_words()
    held = [*(names or []), *_archive_names()]
    prefixes = [w.lower() for w in nightly if _is_prefix_word(w)]
    expanded = [n for n in held if any(n.lower().startswith(p) for p in prefixes)]
    return list(dict.fromkeys([*held, *nightly, *expanded]))


def _prefix_left(text: str) -> bool:
    """Whether `text` still holds a string that begins with one of the release audit's prefix words (as a word or a
    part of an identifier: nothing alphanumeric right before it). The word is never said back."""
    return any(re.search(r"(?<![A-Za-z0-9])" + re.escape(p), text or "", re.I) for p in _prefix_words())


#: Printable on paper but blank on screen, so they hide what is between them: the Hangul fillers, the variation
#: selectors (and their supplement), the combining grapheme joiner and the braille blank.
_BLANK_FILLERS = frozenset([0x115F, 0x1160, 0x3164, 0xFFA0, 0x034F, 0x2800, *range(0xFE00, 0xFE10),
                            *range(0xE0100, 0xE01F0)])

#: The Unicode general categories refused, each named by its class in the refusal (never the text).
_REFUSED_CLASSES = {
    "Cc": "a terminal control character (Cc: C0/C1 controls, ESC, carriage return, DEL)",
    "Cf": "a bidi or invisible format character (Cf: bidi controls, zero-width characters, tag characters, soft "
          "hyphen)",
    "Co": "a private-use character (Co)",
    "Cn": "an unassigned code point (Cn)",
    "Cs": "a lone surrogate (Cs)",
    "Zl": "a line separator (Zl)",
    "Zp": "a paragraph separator (Zp)",
}


def _char_class(c: str) -> Optional[str]:
    """Why `c` may not be shown or sent, by class, or None. ANY character Python does not print is refused (an
    ordinary space of class Zs, a no-break space among them, is allowed), and so are the blank fillers."""
    import unicodedata
    if ord(c) in _BLANK_FILLERS:
        return "a blank filler or variation selector (it shows as nothing)"
    if c.isprintable():
        return None
    cat = unicodedata.category(c)
    if cat == "Zs":
        return None
    return _REFUSED_CLASSES.get(cat, f"an unprintable character ({cat})")


def _unsafe_chars(text: str, *, one_line: bool = False) -> Optional[str]:
    """The class of character that may not be shown or sent (it would hide or rewrite what the person reads, or
    carry text they cannot see), or None. A body keeps newline and tab; a title keeps neither. Named by class,
    never by the text."""
    for c in text or "":
        if c in "\n\t":
            if one_line:
                return "a terminal control character (a newline or tab, in a one-line title)"
            continue
        why = _char_class(c)
        if why:
            return why
    return None


def _untrusted(value, limit: int = 120) -> str:
    """Text from github.com written by anyone (an issue's title, its URL, gh's own error): every character
    `_unsafe_chars` would refuse (and newline and tab) escaped, and cut to `limit` characters (never inside an
    escape), so it can neither rewrite the terminal, hide anything, nor flood it."""
    out, n = [], 0
    for c in str(value if value is not None else ""):
        if c in "\n\t" or _char_class(c) or not (c.isprintable() or c == " "):
            piece = f"\\x{ord(c):02x}" if ord(c) < 0x100 else (f"\\u{ord(c):04x}" if ord(c) < 0x10000
                                                                else f"\\U{ord(c):08x}")
        else:
            piece = c
        if n + len(piece) > limit - 1:
            out.append("…")
            return "".join(out)
        out.append(piece)
        n += len(piece)
    return "".join(out)


def scrub(text: str, *, names: Optional[list] = None) -> tuple:
    """`(text, counts)`: `text` through the shared scrub (`content.issue_scrub.scrub`), with `names` (an archive
    or deployment name the person mentioned), the archives and identities this room holds and the release audit's
    words added to the names it takes out. Raises Refused when the scrub cannot run (no word list, no module)."""
    if not text:
        return text or "", {}
    s = _shared()
    words = require_word_list()
    try:
        return s.scrub(text, _room_names(names), words=words)
    except s.Refused as e:
        raise Refused(str(e)) from None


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

    title = redact(title) if title else title

    def build(body: str) -> str:
        q = [("template", TEMPLATES[kind])]
        if title:
            q.append(("title", title))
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


# ---- --submit: filing through the person's own `gh` ------------------------------------------------------------

#: The repo an issue goes to. The archivist's PUBLIC issue repo is the one other target (a problem in the vendored
#: archivist); its development repo is private and never a target.
REPO = "mnemproject/reading-room"
ARCHIVIST_REPO = "mnemproject/archivist"
ALLOWED_REPOS = (REPO, ARCHIVIST_REPO)

#: Exit codes of `--submit`: 0 filed (or commented), 1 gh failed, 2 refused or not confirmed, 3 open issues look
#: like this one and nobody has said which way to go.
FILED, GH_FAILED, NOT_FILED, DUPLICATES = 0, 1, 2, 3

BODY_BEGIN = "----- body -----"
BODY_END = "----- end of body -----"

FOOTER = "Filed with `readingroom issue --submit` from the reporter's own GitHub account."


def _phrase_crosses_parts(parts: list) -> bool:
    """Whether the shared phrase rule (`content.issue_scrub.phrases`, the scrub's first rule) finds a run that
    crosses from one part into another when the parts are read together, in ANY order (the title then the body,
    and the body then the title), or covers a part further than the part alone.

    The parts are joined by a separator the phrase rule reads as an ordinary gap between words but that occurs in
    none of them: a newline, digits, a newline. A run that crosses a part boundary swallows its separator whole
    (a run starts and ends on a word, the separator holds no letter), so the separators left say where the runs
    were, with no guessing about offsets."""
    import itertools
    import secrets
    s = _shared()
    words = require_word_list()
    while True:
        mark = "".join(secrets.choice("123456789") for _ in range(8))
        if not any(mark in p for p in parts):
            break
    sep = "\n" + mark + "\n"
    alone = [s.phrases(p, words)[0] for p in parts]
    for order in itertools.permutations(range(len(parts))):
        out, n = s.phrases(sep.join(parts[i] for i in order), words)
        if not n:
            continue
        segs = out.split(sep)
        if len(segs) != len(parts):
            return True                    # a run swallowed a boundary: it crosses from one part into the next
        if any(segs[k] != alone[i] for k, i in enumerate(order)):
            return True                    # a run inside one part reaches further with its neighbours than alone
    return False


def compose(kind: str, title: str, body: str, diag: str, *, names: Optional[list] = None) -> tuple:
    """`(title, body, counts)`: the issue exactly as it would be filed, every part scrubbed. The title carries
    the form's prefix (`bug: `), as an issue filed through the form would."""
    if kind not in TEMPLATES:
        raise ValueError(f"kind must be one of {sorted(TEMPLATES)}")
    t, c1 = scrub((title or "").strip(), names=names)
    if not t.lower().startswith(kind + ":"):
        t = f"{kind}: {t}"
    b, c2 = scrub((body or "").strip(), names=names)
    d, c3 = scrub(diag or "", names=names)
    text = (b + "\n\n" if b else "") + "### Version\n\n```\n" + d + "\n```\n\n" + FOOTER + "\n"
    counts: dict = {}
    for c in (c1, c2, c3):
        for k, v in c.items():
            counts[k] = counts.get(k, 0) + v
    # Each part alone can be clean while the parts together are not (a recovery phrase split 6 + 6, or 7 + 17,
    # between the title and the body, in either order): a phrase run that crosses from one part into another, or
    # that the joined text covers further than the part alone, refuses. A run inside one part is scrubbed as ever.
    # The diagnostics are the room's own text (versions, the OS), never the person's words, and their
    # `Reading Room:` label holds a BIP39 word that a run at the end of the body would reach: they are not a part
    # here (the counted check below still reads them).
    if _phrase_crosses_parts([(title or "").strip(), (body or "").strip()]):
        raise Refused("a recovery-phrase-shaped run of words runs ACROSS the title and the body (each alone would "
                      "let part of it through); take it out of the title and the body and try again")
    # Anything else the scrub finds only in the parts TOGETHER (counted) refuses as well.
    _, joined = scrub("\n".join(((title or "").strip(), (body or "").strip(), diag or "")), names=names)
    more = sorted(k for k, v in joined.items() if v > counts.get(k, 0))
    if more:
        raise Refused(f"the title, body and diagnostics TOGETHER hold something the scrub takes out "
                      f"({', '.join(more)}) that none of them holds alone; take it out of the title or the body "
                      "and try again")
    return t, text, counts


def search_words(title: str) -> str:
    """The title's words to search open issues with: the form prefix, markers and punctuation dropped."""
    t = re.sub(r"<[a-z][a-z0-9 ()-]{0,40}>", " ", title)      # the scrub's placeholders: `<email>`, `<words>`
    t = re.sub(r"^\s*(?:bug|feature|question)\s*:\s*", "", t, flags=re.I)
    words = [w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*", t) if len(w) >= 3]
    return " ".join(words[:8])


class Gh:
    """The person's own `gh`, run as they would run it, always with the shared scrub's `gh_env()` (no token, host
    or repo from the agent's environment). Every call is the argv a test can read back."""

    def __init__(self, exe: Optional[str] = None, runner=None):
        import shutil
        import subprocess
        self.exe = exe or shutil.which("gh")
        self._run = runner or subprocess.run

    def run(self, argv: list, **kw):
        """`subprocess.run`'s shape, for the shared module's `gh_login(run)`: `gh` is this person's gh, and the
        environment is `gh_env()` whatever the caller passed."""
        if not self.exe:
            raise Refused("the GitHub command line (`gh`) is not installed here; open the link instead")
        argv = [self.exe, *argv[1:]] if argv and argv[0] == "gh" else list(argv)
        kw["env"] = _shared().gh_env()
        kw.setdefault("capture_output", True)
        kw.setdefault("text", True)
        kw.setdefault("timeout", 120)
        return self._run(argv, **kw)

    def __call__(self, *args: str):
        return self.run(["gh", *args])


GH_HOST = "github.com"


def _host_repo(repo: str) -> str:
    """`--repo` as `github.com/<owner>/<name>`: the host is named, so nothing else can choose it."""
    return f"{GH_HOST}/{repo}"


def confirmation_code(repo: str, title: str, text: str, *, login: str, comment_on: Optional[int] = None,
                      search: bool = False) -> str:
    """A short hash of exactly what would be sent, AS WHOM and where: the repo, the signed-in github.com login,
    the title, the text, and the act: a new issue, the duplicate search, or a comment on issue #N (the number
    included). The run that shows the text prints the new-issue code and the search code, and the search prints
    one per match; each later run must pass the code for the act it does (`--confirm`), so a code shown for a new
    issue never authorises a comment or a search, a search code never files, one for #N never comments on #M, and
    a `gh auth switch` to another account between the showing and the `--yes` refuses.

    The code proves only that the text, account and act are the ones SHOWN. It is not the person's yes: that
    comes from the person, and an agent that files without it breaks the rule however good its code."""
    import hashlib
    if search and comment_on is not None:
        raise ValueError("one act: a search or a comment, not both")
    mode = (["search", None] if search else ["new", None]) if comment_on is None else ["comment", int(comment_on)]
    blob = json.dumps([repo, login, title, text, *mode], ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _say(p) -> str:
    """What gh said (its stderr, then its stdout), the last 600 characters, escaped as untrusted text: an error can
    quote a title or a body someone else wrote."""
    return _untrusted(((p.stderr or "") + (p.stdout or "")).strip()[-600:], 600)


def normalize_repo(repo: str) -> str:
    """`owner/name` as written in many ways (`https://github.com/owner/name.git/`, `Owner/Name.`, spaces),
    reduced to one spelling BEFORE it is compared with the allowlist: a `.git`, a trailing `.` or `/`
    must not slip a repo past it, nor a refusal past a repo that is allowed."""
    r = (repo or "").strip()
    r = re.sub(r"^(?:https?://)?(?:www\.)?github\.com[/:]", "", r, flags=re.I)
    prev = None
    while prev != r:
        prev = r
        r = r.strip().rstrip("/.").strip()
        if r.lower().endswith(".git"):
            r = r[:-4]
    return r.lower()


def _gh_or_refuse(gh: Gh, what: str, *args: str):
    """A `gh` call that only READS (`repo view`, `issue list`): one that hangs past its timeout or cannot start is
    said plainly, never a traceback; nothing was sent, so nothing can have been filed."""
    try:
        return gh(*args)
    except subprocess.TimeoutExpired:
        raise Refused(f"could not {what}: gh did not answer in time; nothing was filed") from None
    except OSError as e:
        raise Refused(f"could not {what}: gh could not run ({e.strerror or type(e).__name__}); nothing was filed"
                      ) from None


def _check_allowed(repo: str) -> None:
    if repo not in ALLOWED_REPOS:
        raise Refused(f"{repo!r} is not a repo this files to: only {REPO} (the default) and {ARCHIVIST_REPO} "
                      "(a problem in the vendored archivist)")


def _check_target(gh: Gh, repo: str) -> None:
    """`repo` is one of the two allowed repos AND public, read from github.com as it is now: either one turned
    private (or internal) is refused, the room's own repo included."""
    _check_allowed(repo)
    p = _gh_or_refuse(gh, f"read {repo}'s visibility", "repo", "view", _host_repo(repo), "--json", "visibility")
    if p.returncode != 0:
        raise Refused(f"could not read {repo}'s visibility: {_say(p)}")
    try:
        vis = json.loads(p.stdout or "{}").get("visibility")
    except (ValueError, AttributeError):
        vis = None
    if vis != "PUBLIC":
        raise Refused(f"{repo} is not public ({_untrusted(vis, 20) if vis else 'unknown'}); an issue only ever goes "
                      "to a public repo")


def title_search_url(repo: str, login: str, title: str) -> str:
    """The github.com search for open AND closed issues by `login` with `title` in their title: where to look when
    gh stopped before saying whether it filed."""
    q = f'author:{login} in:title "{title.replace(chr(34), " ")}"'
    return f"https://github.com/{repo}/issues?q=" + urllib.parse.quote_plus(q)


def _maybe_sent(out, repo: str, login: str, title: str, target: Optional[int], why: str) -> None:
    """gh stopped (timed out, could not run, or failed) after it may have reached github.com: say plainly that it
    may or may not have been filed, and where to look BEFORE anyone runs it again."""
    if target:
        print(f"gh did not finish ({why}): the comment may or may not have been posted on #{target}. Look at "
              f"https://github.com/{repo}/issues/{target} before running this again.", file=out)
    else:
        print(f"gh did not finish ({why}): the issue may or may not have been filed. Look before running this "
              f"again: {title_search_url(repo, login, title)}\n(While an open issue of yours has exactly this "
              "title, a second run refuses unless --again.)", file=out)


#: How many of the account's own open issues are read to look for the same title.
OWN_OPEN_LIMIT = 100


def _own_open_with_title(gh: Gh, repo: str, login: str, title: str) -> list:
    """The URLs of the open issues on `repo` that `login` (the validated signed-in login) opened with this title,
    exactly or equal when case-folded. Read as a LIST (`gh issue list --author <login>`, no `--search`): GitHub's
    search index lags behind a create by seconds to minutes, so a search would miss the issue a timed-out create
    has just filed; the list does not. The titles are compared here, never in a query."""
    p = _gh_or_refuse(gh, f"check {repo} for an open issue of yours with this title", "issue", "list", "--repo",
                      _host_repo(repo), "--author", login, "--state", "open", "--json", "number,title,url",
                      "--limit", str(OWN_OPEN_LIMIT))
    if p.returncode != 0:
        raise Refused(f"could not check {repo} for an open issue of yours with this title: {_say(p)}")
    try:
        found = json.loads(p.stdout or "[]")
    except ValueError:
        raise Refused(f"gh gave an issue list this cannot read: {_untrusted(p.stdout, 200)!r}") from None
    want = title.casefold()
    return [m.get("url") or f"#{m.get('number')}" for m in found if isinstance(m, dict)
            and isinstance(m.get("title"), str) and (m["title"] == title or m["title"].casefold() == want)]


def _own_same_comment(gh: Gh, repo: str, login: str, number: int, payload: str) -> list:
    """The URLs of the comments on #`number` by `login` whose text is `payload` (ends of lines and the ends of the
    text ignored): a comment a timed-out run has already posted."""
    p = _gh_or_refuse(gh, f"read the comments on #{number}", "issue", "view", str(number), "--repo",
                      _host_repo(repo), "--json", "comments")
    if p.returncode != 0:
        raise Refused(f"could not read the comments on #{number}: {_say(p)}")
    try:
        comments = (json.loads(p.stdout or "{}") or {}).get("comments") or []
    except (ValueError, AttributeError):
        raise Refused(f"gh gave comments this cannot read: {_untrusted(p.stdout, 200)!r}") from None

    def norm(x: str) -> str:
        return "\n".join(ln.rstrip() for ln in x.replace("\r\n", "\n").strip().split("\n"))
    want = norm(payload)
    out = []
    for c in comments:
        if not isinstance(c, dict) or not isinstance(c.get("body"), str):
            continue
        who = c.get("author") if isinstance(c.get("author"), dict) else {}
        if who.get("login") == login and norm(c["body"]) == want:
            out.append(c.get("url") or f"https://github.com/{repo}/issues/{number}")
    return out


def _ask(prompt: str, stdin, out) -> str:
    print(prompt, end="", file=out, flush=True)
    line = stdin.readline()
    return (line or "").strip()


def submit(kind: str, title: Optional[str], body: str = "", *, repo: str = REPO, yes: bool = False,
           confirm: Optional[str] = None, comment_on: Optional[int] = None, new: bool = False, search: bool = False,
           again: bool = False, names: Optional[list] = None,
           gh: Optional[Gh] = None, stdin=None, out=None, isatty: Optional[bool] = None) -> int:
    """File the issue on `repo` through the person's own `gh`, or comment on an open one that matches.

    Order, each step stopping the run if it fails: the scrub's word list loads, the target is allowed, `gh` is
    signed in, the target is public, the title and body hold no terminal control or bidi character, the scrubbed
    title and body (alone and joined) are shown in full with the words a duplicate search would send, and only
    then, on the person's yes to THAT (an interactive y/N, or `--search --confirm <search code>` /
    `--comment-on N --confirm <its code>` in a non-TTY), open issues with those words are listed; the person says
    which way (y/N, or `--yes --confirm` with the code for that act), an open issue of theirs with exactly this
    title stops a new one (unless `again`), and only then `gh issue create` (or `gh issue comment`).
    With no terminal and no `--search`, nothing but the sign-in and visibility checks reaches GitHub until `--yes`.
    A code proves what was shown; the person's yes is still the person's."""
    out = out or sys.stdout
    stdin = stdin or sys.stdin
    tty = stdin.isatty() if isatty is None else isatty
    gh = gh or Gh()
    try:
        if not (title or "").strip():
            raise Refused("--submit needs a --title")
        if search and yes:
            raise Refused("the search and the filing are two acts with two codes: search first (--search --confirm "
                          "<search code>, no --yes), then file (--yes --confirm <code>)")
        # Text from Windows or a pipe ends its lines with CR LF: read as LF (and a CR at the very end dropped). A CR
        # anywhere else would overwrite the line on a terminal, so it is still refused below.
        body = (body or "").replace("\r\n", "\n")
        if body.endswith("\r"):
            body = body[:-1]
        for what, s, one_line in (("title", (title or "").strip(), True), ("body", body, False)):
            bad = _unsafe_chars(s, one_line=one_line)
            if bad:
                raise Refused(f"the {what} holds {bad}, which could hide or rewrite what the person reads; take it "
                              "out and try again")
        require_word_list()                # fail closed before anything reaches gh
        repo = normalize_repo(repo)
        _check_allowed(repo)
        if not gh.exe:
            raise Refused("the GitHub command line (`gh`) is not installed here; open the link instead")
        stuck: list = []

        def watched(argv, **kw):            # gh_login says None for both "signed out" and "gh hung": tell them apart
            try:
                return gh.run(argv, **kw)
            except (subprocess.TimeoutExpired, OSError) as e:
                stuck.append(e)
                raise
        login = _shared().gh_login(watched)
        if not login and stuck:
            raise Refused("could not read the login gh is signed in as: gh "
                          + ("did not answer in time" if isinstance(stuck[0], subprocess.TimeoutExpired)
                             else "could not run")
                          + "; nothing was filed. Try again, or open the link instead (`readingroom issue` without "
                          "--submit)")
        if not login:
            raise Refused("gh is not signed in to github.com (or its account could not be read). This reads the "
                          "account's OWN gh config, ~/.config/gh, and ignores GH_CONFIG_DIR, XDG_CONFIG_HOME and any "
                          "token in the environment. The person signs in themselves (`gh auth login`), or opens the "
                          "link instead (`readingroom issue` without --submit)")
        _check_target(gh, repo)
        t, text, counts = compose(kind, title, body, diagnostics(), names=names)
        from . import termout
        left = termout.refusal("", t + "\n" + text)
        if left:
            raise Refused(f"the text still holds key material ({left}); take it out and try again")
        if _prefix_left(t + "\n" + text):
            raise Refused("the text still holds a name that begins with one of the release audit's prefix words "
                          "(not repeated here); take it out and try again")

        code = confirmation_code(repo, t, text, login=login)        # a NEW issue; a comment's code is per match
        scode = confirmation_code(repo, t, text, login=login, search=True)
        print(f"Signed in to GitHub as: {login}", file=out)
        print(f"This is exactly what would be filed on https://github.com/{repo}, as GitHub user {login}:\n",
              file=out)
        print(f"Title: {t}\n", file=out)
        print(BODY_BEGIN, file=out)
        out.write(text)                    # byte for byte what goes to gh (it ends with a newline)
        print(BODY_END, file=out)
        if counts:
            print("Removed: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) + "\n", file=out)
        print(f"Confirmation code: {code} (with no terminal, `--yes --confirm {code}` files exactly this text as a "
              "new issue)\n", file=out)

        # The duplicate search sends the title's words to github.com, so it is an act of its own with a code of its
        # own, after the text above is shown and only on the person's yes: in a terminal they are asked; with no
        # terminal it takes `--search` with the SEARCH code (or `--comment-on N` with #N's code, from a search they
        # agreed to).
        words = search_words(t)
        if words:
            print(f"A search for open issues like this one would send these words to github.com ({repo}): "
                  f"{words}\nSearch code: {scode} (with no terminal, `--search --confirm {scode}` runs that search "
                  "and files nothing)\n", file=out)
        want = code if comment_on is None else confirmation_code(repo, t, text, login=login, comment_on=comment_on)
        searched = False
        if not words:
            if comment_on is not None:
                raise Refused(f"#{comment_on} is not among the open issues that match: the title has no words "
                              "to search with")
        elif tty:
            searched = _ask("Search open issues on github.com for these words first? [y/N] ", stdin, out
                            ).lower() in ("y", "yes")
            if not searched and comment_on is not None:
                raise Refused(f"a comment on #{comment_on} needs the search, and the person did not say yes to it")
        elif comment_on is not None or search:
            if comment_on is not None and not yes:
                print(f"Not filed: a comment on #{comment_on} as GitHub user {login} needs the person's word "
                      "(--yes --confirm <the code beside #N in the search's list>, here with no terminal). "
                      "Nothing was searched.", file=out)
                return NOT_FILED
            act = want if comment_on is not None else scode
            if confirm != act:
                raise Refused(f"--confirm {confirm or '(none)'} does not match "
                              + (f"a comment on #{comment_on} with this text" if comment_on is not None
                                 else f"the search for this text ({scode})")
                              + f" as GitHub user {login}: nothing was searched or sent. Show the person the text "
                              "above (and the search words), and search or file only on their word")
            searched = True

        matches: list = []
        if searched:
            p = _gh_or_refuse(gh, f"search {repo}'s open issues", "issue", "list", "--repo", _host_repo(repo),
                              "--search", words, "--state", "open", "--json", "number,title,url", "--limit", "5")
            if p.returncode != 0:
                raise Refused(f"could not search {repo}'s open issues: {_say(p)}")
            try:
                matches = [m for m in json.loads(p.stdout or "[]") if isinstance(m, dict)
                           and isinstance(m.get("number"), int) and not isinstance(m.get("number"), bool)]
            except ValueError:
                raise Refused(f"gh gave an issue list this cannot read: {_untrusted(p.stdout, 200)!r}") from None

        target: Optional[int] = None       # an issue number to comment on, or None to file a new one
        if comment_on is not None:
            if comment_on not in {m["number"] for m in matches}:
                raise Refused(f"#{comment_on} is not among the open issues that match: "
                              + (", ".join(f"#{m['number']}" for m in matches) or "none"))
            target = comment_on
        if searched and not matches:
            print("No open issues match.\n", file=out)
        if matches:
            print("Open issues that may be the same (each with the code for a comment on it). Their titles and links "
                  "are untrusted text from github.com, written by anyone, shown escaped and cut:", file=out)
            for m in matches:
                c = confirmation_code(repo, t, text, login=login, comment_on=m["number"])
                print(f"  #{m['number']}  {_untrusted(m.get('title', ''))}  {_untrusted(m.get('url', ''), 200)}  "
                      f"(comment code: {c})", file=out)
            print("", file=out)
            if target is None and not new:
                if not tty:
                    print("Not filed. Ask the person: add this as a comment on one of them (--comment-on N --yes "
                          "--confirm <its comment code>), or file a new issue (--new --yes --confirm "
                          f"{code})?", file=out)
                    return DUPLICATES
                ans = _ask("Comment on one of these instead? Its number, 'new' for a new issue, or Enter to stop: ",
                           stdin, out).lstrip("#")
                if ans.lower() == "new":
                    pass
                elif ans.isdigit() and int(ans) in {m["number"] for m in matches}:
                    target = int(ans)
                else:
                    print("Not filed.", file=out)
                    return NOT_FILED

        payload = (f"**{t}**\n\n" if target else "") + text
        if target:
            print(f"The comment on #{target}, exactly:", file=out)
            print(BODY_BEGIN, file=out)
            out.write(payload)
            print(BODY_END, file=out)
        what = f"Add this as a comment on #{target}" if target else f"File this issue on {repo}"
        if tty:
            if _ask(f"{what}, as GitHub user {login}? [y/N] ", stdin, out).lower() not in ("y", "yes"):
                print("Not filed.", file=out)
                return NOT_FILED
        elif not yes:
            hint = "" if searched or not words else f" To look for duplicates first: --search --confirm {scode}."
            print(f"Not filed: {what.lower()} as GitHub user {login} needs the person's word "
                  f"(--yes --confirm {code}, here with no terminal).{hint}", file=out)
            return NOT_FILED
        elif confirm != want:
            raise Refused(f"--confirm {confirm or '(none)'} does not match this text as GitHub user {login} "
                          f"({code}): what would be sent is not what was shown. Show the person the text above, "
                          "and file it only on their word")

        # A retry after gh timed out (or failed) must not file the same issue twice: an open issue this account
        # opened with exactly this title stops a new one, unless the person asked for another (`--again`).
        if not target and not again:
            mine = _own_open_with_title(gh, repo, login, t)
            if mine:
                raise Refused("an open issue of yours already has this title: "
                              + ", ".join(_untrusted(u, 200) for u in mine)
                              + ". Look at it (a comment there may be what is wanted); to file another anyway, add "
                              "--again")
        if target and not again:
            posted = _own_same_comment(gh, repo, login, target, payload)
            if posted:
                raise Refused(f"you already posted this exact comment on #{target}: "
                              + ", ".join(_untrusted(u, 200) for u in posted)
                              + ". To post it again anyway, add --again")

        import tempfile
        fd, path = tempfile.mkstemp(prefix="readingroom-issue-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            try:
                if target:
                    p = gh("issue", "comment", str(target), "--repo", _host_repo(repo), "--body-file", path)
                else:
                    p = gh("issue", "create", "--repo", _host_repo(repo), "--title", t, "--body-file", path)
            except subprocess.TimeoutExpired:
                _maybe_sent(out, repo, login, t, target, "it timed out")
                return GH_FAILED
            except OSError as e:
                _maybe_sent(out, repo, login, t, target, f"it could not run: {e.strerror or type(e).__name__}")
                return GH_FAILED
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        if p.returncode != 0:
            print(f"gh failed: {_say(p)}", file=out)
            _maybe_sent(out, repo, login, t, target, f"exit {p.returncode}")
            return GH_FAILED
        url = next((ln.strip() for ln in reversed((p.stdout or "").splitlines()) if ln.strip().startswith("https://")),
                   (p.stdout or "").strip())
        print(("Commented: " if target else "Filed: ") + _untrusted(url, 200), file=out)
        return FILED
    except Refused as e:
        print(f"Not filed: {e}", file=out)
        return NOT_FILED


def run(kind: str = "bug", title: Optional[str] = None, *, info: bool = False, open_: bool = False,
        out=None) -> int:
    """The default: print the diagnostics and the prefilled link. Nothing is sent."""
    out = out or sys.stdout
    try:
        diag = diagnostics()
        url = issue_url(kind, title, diag)
    except Refused as e:
        print(f"Not built: {e}", file=out)
        return NOT_FILED
    if info:
        print(diag, file=out)
        return 0
    print("Diagnostics (goes in the Version field):\n", file=out)
    print(diag, file=out)
    print(f"\nOpen this link to file a {kind} report on GitHub:\n\n{url}\n", file=out)
    if open_:
        webbrowser.open(url)
    print(REMINDER, file=out)
    return 0


def add_parser(sub) -> None:
    """`readingroom issue` on the server's command line (readingroom/server.py `main`)."""
    p = sub.add_parser("issue", help="print version details and a prefilled GitHub issue link (sends nothing); "
                                     "--submit files it through your own gh, on your word")
    p.add_argument("--kind", choices=sorted(TEMPLATES), default="bug", help="which form (default: bug)")
    p.add_argument("--title", default=None, help="the issue's title")
    p.add_argument("--info", action="store_true", help="print only the diagnostics block")
    p.add_argument("--open", dest="open_", action="store_true", help="open the link in your browser")
    p.add_argument("--submit", action="store_true",
                   help="file it through your own gh (after showing the exact text and asking you)")
    p.add_argument("--body", default=None, help="the issue's text (with --submit)")
    p.add_argument("--body-file", default=None,
                   help="read the issue's text from this file, or `-` for stdin (with --submit; stdin then needs --yes)")
    p.add_argument("--yes", action="store_true", help="the person said yes (needed with --submit and no terminal)")
    p.add_argument("--confirm", default=None, metavar="CODE",
                   help="with --yes: the confirmation code the run that showed the text printed")
    p.add_argument("--search", action="store_true",
                   help="with --submit and --confirm <search code>: search open issues for the title's words (they "
                        "go to github.com) and file nothing; never with --yes; in a terminal you are asked instead")
    p.add_argument("--comment-on", type=int, default=None, metavar="N",
                   help="with --submit: add it as a comment on open issue #N (one the search found; --confirm "
                        "then takes the comment code printed beside it) instead")
    p.add_argument("--new", action="store_true", help="with --submit: file a new issue even though some match")
    p.add_argument("--again", action="store_true",
                   help="with --submit: file even though an open issue of yours has this title (or post a "
                        "comment you already posted on that issue)")
    p.add_argument("--repo", default=REPO, type=normalize_repo, choices=list(ALLOWED_REPOS),
                   help=f"with --submit: {ARCHIVIST_REPO} for a problem in the vendored archivist (default {REPO})")


def dispatch(a) -> int:
    """Run the parsed `readingroom issue` arguments (server.main and main below)."""
    if a.submit:
        if a.body is not None and a.body_file is not None:
            print("Not filed: --body and --body-file both give the text; pass one of them", file=sys.stderr)
            return NOT_FILED
        body = a.body or ""
        piped = a.body_file == "-"
        if piped:
            body = sys.stdin.read()        # stdin is spent: there is nobody left on it to answer y/N
        elif a.body_file:
            try:
                with open(a.body_file, encoding="utf-8") as fh:
                    body = fh.read()
            except (OSError, UnicodeDecodeError) as e:
                why = getattr(e, "strerror", None) or ("not UTF-8 text" if isinstance(e, UnicodeDecodeError)
                                                       else type(e).__name__)
                print(f"Not filed: could not read --body-file ({why}); nothing was sent", file=sys.stdout)
                return NOT_FILED
        return submit(a.kind, a.title, body, repo=a.repo, yes=a.yes, confirm=a.confirm, comment_on=a.comment_on,
                      new=a.new, search=a.search, again=a.again,
                      isatty=False if piped else None)
    if (a.repo != REPO or a.yes or a.confirm or a.comment_on is not None or a.new or a.search or a.again or a.body
            or a.body_file):
        print("--body, --body-file, --yes, --confirm, --search, --comment-on, --new, --again and --repo go with "
              "--submit", file=sys.stderr)
        return NOT_FILED
    return run(a.kind, a.title, info=a.info, open_=a.open_)


def main(argv: Optional[list] = None) -> int:
    """`python -m readingroom.issue …` — the same command without the server's parser."""
    import argparse
    ap = argparse.ArgumentParser(prog="readingroom")
    add_parser(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args(["issue", *(argv if argv is not None else sys.argv[1:])])
    return dispatch(a)


if __name__ == "__main__":       # pragma: no cover
    sys.exit(main())
