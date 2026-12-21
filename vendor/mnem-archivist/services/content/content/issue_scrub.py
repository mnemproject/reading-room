r"""issue_scrub — the ONE scrub for text a person's agent sends to a PUBLIC issue tracker.

Both issue tools use it: the archivist's `ops/report-issue.py` (to `mnemproject/archivist`) and the Reading Room's
`readingroom issue` (to `mnemproject/reading-room`, through its vendored copy of this package). One module, one
hostile corpus, one set of tests: two scrubbers drifted apart and each leaked what the other caught (kilai build
plan, 2026-12-12; three review rounds on archivist #1427 and room #379).

Stdlib only, and no imports from the rest of `content`, so either tool can load it before anything else.

WHAT IS SCRUBBED, in this order (the order is load-bearing):

1. Recovery-phrase-shaped runs → `<words>`: at least 8 BIP39 words in a row, or 10 when 1–2 other words sit among
   them (a typo, a misremembered word), joined only by separators, mostly one separator. Separators are whitespace,
   `, ; : . - _`, quotes, `[ ] ( ) { }`, `| / \ # *`, `>` (a quoted reply), `+` and `%` (a URL query), digits (a
   numbered list), up to 24 of them between two words, and — found on a MASKED copy, same length — the escapes
   `\n \t \r \\ \uXXXX` (JSON, repr, a traceback), HTML entities and short tags (`&nbsp;`, `<br>`, `<li>`), and
   the labels of a written-out list (`word 1:`, `Word #2:`, `"word_3":`, `#4 is`). Non-ASCII punctuation, spaces and
   format characters (`，`, `、`, `·`, `•`, `–`, `—`, zero-width, a soft hyphen) separate too, in a run joined BY
   them or written in equal groups of 2+ words that they separate (`w w w w · w w w w · …`). A mask can eat a
   word's first letter (`%1cake`, `\net`), so the rule reads several same-length views (masked, the base mask
   without percent escapes, unmasked, `\\n` masked whole, `%a` masked, non-ASCII separators as gaps) and joins what
   they find. This rule runs FIRST: every later rule leaves a `<placeholder>`, and a placeholder inside a phrase
   would split it into runs too short to catch.
   FAILS CLOSED: without the 2048-word list no text is produced (`Refused`).
2. PEM private-key blocks → `<private key>`.
3. ss58 addresses (46–48 base58) → `<address>`.
4. base64 / URL-safe base64 runs (`+ / - _` and `=` padding) → `<token>`: a 32-byte value (42–44 characters with
   padding) always; otherwise 22+ characters with both cases
   … precisely: a digit or one of `+ / - _` and at least an eighth capitals; or letters only with at least a fifth
   of each case; or fewer than a fifth vowels among 12+ letters (what `secrets.token_urlsafe` and random keys look like; identifiers and paths are mostly lower case).
5. Known token shapes (`ghp_`, `github_pat_`, `sk-`, `AKIA`, `AIza`, `xox?-`, `ya29.`, JWTs) and `Bearer`/`Basic`.
6. Secret-named `key=value` / `key: value` / `"key": "value"` (password, passphrase, secret, token, api key,
   private key, mnemonic, seed, authorization) → `key=<redacted>`; a whole `<placeholder>` value is left.
7. Secrets in URL query values or fragments: `?k=`, `key=`, `token=`, `t=`, `invite=`, `code=`, `secret=`,
   `sig=`, `signature=`, `auth=`, `access_token=` → `…=<redacted>` (a share link's `?k=` opens a private book).
8. A substrate secret URI's `///password` (not `file:///`); credentials in URLs (`scheme://u:p@`).
9. Emails (also `%40`) → `<email>`.
10. The macOS per-user temp folder `(/private)/var/folders/<id>/<id>` → `<tmpdir>`; home folders (this machine's
    `$HOME` / `USERPROFILE` in every spelling, and any `/Users/<name>`, `/home/<name>`, `C:\Users\<name>`, a name
    with spaces included) → `~`.
11. The caller's `names` (deployment, archive, tenant, chain names), then this machine's host names and user names
    (login, the account's full name and its uncommon parts) → `<name>` / `<host>` / `<user>`. Matched case-
    insensitively wherever they stand between non-alphanumerics: as a word, and inside a host, a bucket or an
    identifier (`index-<name>-….run.app`, `gs://<name>-content`, `<name>_index`).
12. UUIDs → `<uuid>`; hex runs of 32+ (with or without `0x`) → `<hex>`; long mixed-case tokens → `<token>`.
13. GCP project numbers (`projects/<6+ digits>`, a bare 12-digit number) → `<number>`.
14. IPv4 / IPv6 (loopback and `0.0.0.0` kept) → `<ip>`.

WHAT IS NOT CAUGHT — the scrub is a backstop, never a licence to paste keys, recovery words, grants or private
book content: a phrase deliberately obfuscated (zero-width characters inside the words, emoji, arrows or other
symbols between them, look-alike letters), a phrase in groups of unequal size whose groups are separated by
non-ASCII characters, a run that mixes non-ASCII separators with other joiners (neither 75% of its gaps), a phrase
with more than 2 wrong words, a key in a format not listed, a name glued to letters on both sides (`acmevault` for
the name `acme`), a short (16-byte, 22-character) random token that happens to look like a word (about 1 in 1,200;
in a `?k=`-style query value it is always caught), grants and private book content. It errs the other way too: a
path or identifier mixing capitals and digits (`ARANN_HOME/_arann/tools`, `SOE-S2-V001`) may become `<token>`; the
person sees the text before anything is sent. The email rule and the phrase replace are linear on hostile text (a megabyte
of address characters with no `@`, or of `@` and dots, in well under the tests' bound): the email rule is tried once
per run of address characters (`_Email`), and recovery-phrase runs are replaced in one pass. `_SECRET_KV` and
`_URL_CREDS` are NOT yet linear: on a long run dense with `\b` boundaries (`a-a-a-…`, `a.a.a.…`) they are quadratic,
so a very large input can still be slow.

THE `gh` ENVIRONMENT: `gh_env()` is the environment every `gh` call must run with. It drops the variables that
would make `gh` act as someone other than the person signed in (`GH_TOKEN`, `GITHUB_TOKEN`, the enterprise
tokens, and what gh uses to FIND its config and its `hosts.yml` token: `GH_CONFIG_DIR`, `XDG_CONFIG_HOME`) or
somewhere else (`GH_HOST`, `GH_REPO`), then pins `GH_CONFIG_DIR` to the account's own `~/.config/gh`, the home read
from the passwd entry rather than `$HOME` (which the environment can point anywhere). An issue is always filed by
the person's own login on github.com. Where there is no passwd entry (Windows), gh falls back to its own `%AppData%`.
"""
from __future__ import annotations

import functools
import getpass
import os
import platform
import re
import socket
import subprocess
import unicodedata
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

#: The word list ships beside this module (`content/wordlists/`), in the archivist and in the room's vendored copy.
BIP39_FILE = Path(__file__).resolve().parent / "wordlists" / "bip39_english.txt"

#: At least this many BIP39 words, joined only by separators, are treated as a (partial) recovery phrase...
BIP39_RUN = 8
#: ...with up to this many other words among them (a typo or a misremembered word must not split it)...
BIP39_SLACK = 2
#: ...and a run that has any such other word needs this many BIP39 words (prose gets to 8 with help).
BIP39_RUN_SLACK = 10
#: ...written with one separator: at least this share of the gaps between its words are the same.
PHRASE_UNIFORM = 0.75
#: the longest window looked at: a 24-word phrase and its slack fit (longer text is cut into several phrases)
PHRASE_MAX_TOKENS = 30

#: Local names shorter than this, or that are ordinary words, are not scrubbed as names (they would eat prose).
MIN_NAME = 4
GENERIC_NAMES = frozenset({"local", "localhost", "development", "dev", "test", "testnet", "mainnet",
                           "local testnet", "custodian", "default", "draft", "archive", "mnem", "arann",
                           "home", "user", "users", "admin", "root", "main", "content", "index", "media"})

#: What `gh` must never inherit: another identity (a token, or another config dir holding a `hosts.yml` token: gh
#: reads `$GH_CONFIG_DIR`, else `$XDG_CONFIG_HOME/gh`, else `~/.config/gh` from `$HOME`), another host, another repo.
#: `GH_CONFIG_DIR` is then pinned by `gh_env()` to the passwd home's `~/.config/gh`.
GH_ENV_DROP = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_REPO",
               "GH_ENTERPRISE_HOST", "GH_CONFIG_DIR", "XDG_CONFIG_HOME")


class Refused(RuntimeError):
    """The scrub cannot run safely (its word list is missing): refuse to produce any text."""


# ── the rules ─────────────────────────────────────────────────────────────────────────────────────────────────

_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*-----.*?(?:-----END [A-Z0-9 ]*-----|\Z)", re.S)
_KNOWN_TOKENS = re.compile(
    r"(?<![A-Za-z0-9_\-])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_\-]{16,}"
    r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{30,}|xox[abposr]-[A-Za-z0-9\-]{10,}|ya29\.[A-Za-z0-9_\-.]{10,}"
    r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+(?=[A-Za-z0-9_\-.=+/]*\d)[A-Za-z0-9_\-.=+/]{12,}")
_SECRET_KV = re.compile(
    r"(?i)\b((?:[A-Za-z0-9]+[_\-])*(?:password|passwd|passphrase|secret|token|api[_\-]?key|private[_\-]?key|"
    r"mnemonic|seed|authorization)(?:[_\-](?:hex|b64|base64|value|phrase))?)([\"']?\s*[:=]\s*)"
    r"(?!<[^<>\n]{0,40}>)(\"[^\"]*\"|'[^']*'|\S+)")
#: a secret carried in a URL query value or fragment (a share link's `?k=` is the key to a private book)
_QUERY_SECRET = re.compile(
    r"(?i)([?&#;](?:k|key|token|t|invite|code|secret|sig|signature|auth|access_token|apikey|api_key)=)"
    r"(?!<[^<>\n]{0,40}>)[^&#\s\"'<>]+")
_SURI_PASSWORD = re.compile(r"(?<![:/])///[^\s\"'`<>]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+(?:@|%40)[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
#: a run of the characters an address's local part is made of (`_EMAIL_RE` starts with one)
_EMAIL_LOCAL_RUN = re.compile(r"[A-Za-z0-9._%+\-]+")


class _Email:
    """`_EMAIL_RE`, found in linear time with exactly the matches `_EMAIL_RE.finditer` / `.sub` give.

    Searched with `re`, the pattern is tried at EVERY offset of a run of local-part characters, and each try walks the
    rest of the run looking for `@` before it fails: quadratic (80 kB without an `@` took over a minute). Every start
    inside one run reaches the same ends of the local part (an `@` after the run, a `%40` inside it), and what follows
    the end does not depend on the start, so a start fails only if the run's FIRST start (or where the scan resumed,
    inside a run, after the previous match) fails too, and wherever a later start matches, that first start matches
    with the same end. So: try the pattern once at the start of each run, and when it fails skip the whole run."""

    pattern = _EMAIL_RE.pattern

    def finditer(self, s: str) -> Iterable[re.Match]:
        pos, n = 0, len(s)
        while pos < n:
            run = _EMAIL_LOCAL_RUN.search(s, pos)
            if run is None:
                return
            m = _EMAIL_RE.match(s, run.start())
            if m is None:
                pos = run.end()
                continue
            yield m
            pos = m.end()                   # never empty: the pattern takes at least 5 characters

    def sub(self, repl, s: str) -> str:
        out, last = [], 0
        for m in self.finditer(s):
            out.append(s[last:m.start()])
            out.append(repl(m) if callable(repl) else m.expand(repl))
            last = m.end()
        if not out:
            return s
        out.append(s[last:])
        return "".join(out)


_EMAIL = _Email()
_URL_CREDS = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]+@")
_TMPDIR = re.compile(r"(?:/private)?/var/folders/[^/\s\"'`]+/[^/\s\"'`]+")
#: someone's home folder: the name may hold spaces when a separator follows it (`C:\Users\John Smith\…`), or
#: runs to the end of the line
_HOME_GENERIC = re.compile(
    r"(?:/Users|/home|/var/home)/(?:[^/\s:\"'`<>](?:[^/\n:\"'`<>]{0,62}[^/\s:\"'`<>])?(?=/|$)|[^/\s:\"'`<>]+)"
    r"|[A-Za-z]:\\{1,2}Users\\{1,2}(?:[^\\\s:\"'`<>](?:[^\\\n:\"'`<>]{0,62}[^\\\s:\"'`<>])?(?=\\|$)"
    r"|[^\\\s:\"'`<>]+)", re.M)
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_HEX = re.compile(r"(?:0x)?[0-9a-fA-F]{32,}")
_SS58 = re.compile(r"(?<![A-Za-z0-9])[1-9A-HJ-NP-Za-km-z]{46,48}(?![A-Za-z0-9])")
_LONG_TOKEN = re.compile(r"(?<![A-Za-z0-9_\-+=/])(?=[A-Za-z0-9_\-+=]*[0-9])(?=[A-Za-z0-9_\-+=]*[a-z])"
                         r"(?=[A-Za-z0-9_\-+=]*[A-Z])[A-Za-z0-9_\-+=]{32,}")
#: base64 and URL-safe base64 (`+ / - _`), padding allowed; told from paths and identifiers by `_b64`. A run may
#: start right after `=` (a query value) but not inside another such run.
_B64 = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{22,}={0,2}(?![A-Za-z0-9+/=_\-])")
_PROJECT_NUMBER = re.compile(r"(?i)\b(projects/)\d{6,}\b|(?<![\d.])\d{12}(?![\d.])")
_IPV4 = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")
_IPV6 = re.compile(r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?:%\w+)?(?![0-9a-f:])")
_SAFE_IPS = frozenset({"127.0.0.1", "0.0.0.0"})

_WORD = re.compile(r"[A-Za-z]+")
#: exactly what may sit between the words of one phrase (up to 24 of them), on the masked copy (see `_mask`)
_PHRASE_GAP = re.compile(r"[\s,;:.\-_\"'`\[\](){}|/\\#*>+%0-9\ue000]{1,24}\Z")
#: escapes and HTML that stand for a separator between words; masked to spaces of the SAME length before the
#: phrase rule looks, so the spans it finds still line up with the original text. The BASE mask (main's mask before
#: #1438, read as its own view, see `_views`) never takes a letter after a `%` or an `\x`...
_BASE_SEPARATOR = (
    r"\\u[0-9a-fA-F]{4}|\\[ntrfv\\]|&(?:nbsp|ensp|emsp|thinsp|#\d{1,5}|#x[0-9a-fA-F]{1,4});"
    # a LABELLED list (`word 1: keep`, `Word #2:`, `word_3`, `#4 is …`): the label is a separator, not a word
    r"|\bword[\s_#-]{0,2}\d{1,2}\b|#\d{1,2}\s+is\b"
    r"|</?(?:br|li|ul|ol|p|div|span|td|tr|th|code|pre|b|i|em|strong)\b[^<>\n]{0,40}>")
_BASE_ESCAPE_SEPARATOR = re.compile(_BASE_SEPARATOR, re.I)
#: ...and the main mask adds `\xHH`, percent escapes and more entities (each alternative starts differently from
#: the base ones, so their order changes nothing)
_ESCAPE_SEPARATOR = re.compile(
    r"\\x[0-9a-fA-F]{2}"
    # percent escapes, double-encoded too (`%252C`), and `%uXXXX`. Never two LETTERS after the `%`: a word joined by
    # a bare `%` (`call%bachelor`) must keep its first letters, and no BIP39 word starts with u + 2 hex digits
    r"|%(?:25)*(?:[0-9][0-9a-fA-F]|[a-fA-F][0-9]|u[0-9a-fA-F]{4})"
    r"|&(?:comma|period|colon|semi|plus|sol|bsol|lowbar|vert|hyphen|dash|ndash|mdash|tab|newline);"
    r"|" + _BASE_SEPARATOR, re.I)


def _ipv6(m: re.Match) -> str:
    a = m.group(0)
    groups = [g for g in a.split("%")[0].split(":") if g]
    if (a in ("::", "::1") or len(groups) < 3 or max(len(g) for g in groups) < 3
            or not ("::" in a or a.count(":") >= 5)):
        return a
    return "<ip>"


def _b64(m: re.Match) -> str:
    """A 32-byte value with padding (42–44 characters) always; otherwise both cases, a fifth or more capitals and
    a digit or one of `+ / - _` (random base64 is ~40% capitals; paths and identifiers are mostly lower case)."""
    s = m.group(0)
    body = s.rstrip("=")
    if s.endswith("=") and 42 <= len(body) <= 44:
        return "<token>"
    n = len(body)
    upper = sum(c.isupper() for c in body)
    lower = sum(c.islower() for c in body)
    if not upper or not lower:
        return s
    if any(c.isdigit() or c in "+/-_" for c in body) and upper * 8 >= n:
        return "<token>"
    # letters only: random text is about half capitals; an identifier (CamelCase) is mostly lower case
    if upper * 5 >= n and lower * 5 >= n:
        return "<token>"
    # words, paths and identifiers are made of syllables; random characters have few vowels
    letters = upper + lower
    vowels = sum(c in "aeiouAEIOU" for c in body)
    if letters >= 12 and vowels * 5 < letters:
        return "<token>"
    return s


#: a backslash written as `\\` (JSON inside JSON, a log line quoted twice) before the escape letter: `_mask` takes
#: `\\` as one pair, which leaves the `n` of `\\n` glued to the next word. It starts only at the FIRST backslash of
#: a run (`(?<!\\)`) and takes an odd last one too: a pattern free to start at every backslash walks the rest of the
#: run again from each, which is quadratic on a long run of `\`
_DOUBLE_ESCAPE = re.compile(r"(?<!\\)(?:\\\\)+\\?[ntrfv]")
#: `%` and one letter as the joiner (`cake%alittle`): the main mask never takes a letter after a bare `%`
_PERCENT_LETTER = re.compile(r"%[A-Za-z]")


def _spaces(m: re.Match) -> str:
    return " " * len(m.group(0))


#: what `_unicode_gaps` writes for a non-ASCII separator: a private-use character, so a gap made of them stays
#: distinct from a plain space when the phrase rule asks whether the words are joined BY them
_UNICODE_GAP = "\ue000"
_NON_ASCII = re.compile(r"[^\x00-\x7f]")


def _unicode_gaps(text: str) -> str:
    """`text` with every non-ASCII punctuation, space or format character (Unicode categories P*, Z*, Cf: `，`, `、`,
    `·`, `•`, `–`, `—`, zero-width characters, a soft hyphen, a BOM) as `_UNICODE_GAP`: one character for one, so
    offsets hold. Letters of any script are kept, and they are not `[A-Za-z]`, so they still split a phrase."""
    if text.isascii():
        return text
    return _NON_ASCII.sub(_unicode_gap, text)


def _unicode_gap(m: re.Match) -> str:
    c = m.group(0)
    cat = unicodedata.category(c)
    return _UNICODE_GAP if cat[0] in "PZ" or cat == "Cf" else c


def _mask(text: str) -> str:
    """`text` with escapes and HTML separators turned into spaces of the same length (the phrase rule's main view)."""
    return _ESCAPE_SEPARATOR.sub(_spaces, text)


def _views(text: str) -> List[Tuple[str, Optional[str]]]:
    """The views of `text` the phrase rule reads, each exactly as long as `text` so a span found in any of them is
    a span of `text`, with what the words of a run must be joined by in that view (None: anything). A mask can eat
    a letter that belongs to a word (`%1cake` read as `%1c` + `ake`, `\\net` as `\\n` + `et`) and leave one stuck to
    the next word (`\\\\nlittle`), so no single view is safe: the spans of all of them are joined.
    (a) the masked view; (a0) the BASE mask only (no `%`, `\\x` or named-entity masking, which can eat a word's first
    letter: `depth%1consider`); (b) the unmasked text, where `\\`, `%` and digits are separators already; (c) the
    masked view with double-escaped `\\\\n` masked whole first; (d) the masked view with `%` and one letter masked
    first (`%a` as the joiner); (e) the masked view with non-ASCII separators (`，`, `、`, `•`, `—`, zero-width) as
    gaps, where a run counts only when it is joined BY them (or written in equal groups that they separate, see
    `_phrase_spans`), so prose with one dash among common words is not joined into a run across it.
    A view identical to an earlier one is read once."""
    views: List[Tuple[str, Optional[str]]] = [(_mask(text), None), (_BASE_ESCAPE_SEPARATOR.sub(_spaces, text), None),
                                              (text, None), (_mask(_DOUBLE_ESCAPE.sub(_spaces, text)), None)]
    if "%" in text:
        views.append((_mask(_PERCENT_LETTER.sub(_spaces, text)), None))
    wide = _unicode_gaps(text)
    if wide != text:
        views.append((_mask(wide), _UNICODE_GAP))
    out: List[Tuple[str, Optional[str]]] = []
    for v in views:
        if v not in out:
            out.append(v)
    return out


_SPACES = re.compile(r"\s+")
_DIGITS = re.compile(r"[0-9]+")


def _gap_key(gap: str) -> str:
    """A gap as `_uniform` compares it: any run of whitespace is one space, any run of digits one `0`."""
    return _DIGITS.sub("0", _SPACES.sub(" ", gap))


def _uniform(view: str, toks: list, joiner: Optional[str] = None) -> bool:
    """The run is written with one separator (PHRASE_UNIFORM of its gaps the same), and, given `joiner`, that
    separator holds it."""
    gaps = [_gap_key(view[a[1]:b[0]]) for a, b in zip(toks, toks[1:])]
    if not gaps:
        return False
    need = PHRASE_UNIFORM * len(gaps)
    return any(gaps.count(g) >= need for g in set(gaps) if joiner is None or joiner in g)


@functools.lru_cache(maxsize=4)
def _load_words(path: str) -> frozenset:
    try:
        words = frozenset(w.strip().lower() for w in Path(path).read_text().split() if w.strip())  # ship-closure: optional (the shipped BIP-39 list, or a path the caller names)
    except OSError:
        words = frozenset()
    if len(words) != 2048:
        raise Refused(f"the BIP39 word list ({path}) is missing or incomplete, so recovery words cannot be "
                      "scrubbed: refusing to produce any issue text")
    return words


def bip39_words(path: Optional[os.PathLike] = None) -> frozenset:
    """The 2048 BIP39 words. FAILS CLOSED: anything else raises Refused."""
    return _load_words(str(path or BIP39_FILE))


def phrases(text: str, words: frozenset, need: int = BIP39_RUN, slack: int = BIP39_SLACK,
            need_slack: int = BIP39_RUN_SLACK) -> Tuple[str, int]:
    """Replace each recovery-phrase-shaped run with <words> (rule 1). The runs are found on every view of `_views`
    (same length as `text`), their spans joined where they overlap or touch, and replaced in `text` at the same
    offsets. The count is of the joined spans."""
    spans: List[Tuple[int, int]] = []
    for view, joiner in _views(text):
        spans.extend(_phrase_spans(view, words, need, slack, need_slack, joiner))
    merged: List[List[int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    if not merged:
        return text, 0
    out, last = [], 0                                       # one pass: linear in the text, however many runs
    for a, b in merged:
        out.append(text[last:a])
        out.append("<words>")
        last = b
    out.append(text[last:])
    return "".join(out), len(merged)


def _phrase_spans(view: str, words: frozenset, need: int, slack: int, need_slack: int,
                  joiner: Optional[str] = None) -> List[Tuple[int, int]]:
    """The (start, end) of each recovery-phrase-shaped run in one view (joined by `joiner`, when given).

    A window passes when `_uniform` would pass it, computed incrementally: a gap is normalised only once a window
    holding it has enough words, at most once, and the window's best eligible gap count is kept as it grows, so a
    long segment costs at most PHRASE_MAX_TOKENS steps per word rather than as many `_uniform` calls.
    Given `joiner`, a window also passes when it is written in GROUPS of the same size (2 or more words each, at
    least two groups, whole groups only), the words of a group joined by one gap without `joiner` and the groups by
    one gap with it (`w w w w · w w w w`, `w w w、w w w`)."""
    toks = [(m.start(), m.end(), m.group(0).lower() in words) for m in _WORD.finditer(view)]
    segs, cur = [], []
    for i, t in enumerate(toks):
        if cur and not _PHRASE_GAP.match(view[toks[i - 1][1]:t[0]]):
            segs.append(cur)
            cur = []
        cur.append(t)
    if cur:
        segs.append(cur)
    spans = []
    for seg in segs:
        if sum(t[2] for t in seg) < need:                  # too few words for any window to pass: skip it cheaply
            continue
        keys: List[Optional[str]] = [None] * (len(seg) - 1)
        marked = [False] * len(seg)
        for i in range(len(seg)):
            if not seg[i][2]:
                continue
            hits, others, best = 0, 0, None
            counts: Dict[str, int] = {}
            top = 0                                        # the most times one eligible gap occurs in the window
            grouped = joiner is not None                   # still a candidate for the groups shape
            period, inner, outer = 0, None, None
            fed = i                                        # the window's gaps are counted up to here, lazily
            for j in range(i, min(len(seg), i + PHRASE_MAX_TOKENS)):
                if not seg[j][2]:
                    others += 1
                    if others > slack:
                        break
                    continue
                hits += 1
                if hits < (need_slack if others else need) or j == i:
                    continue
                for x in range(fed, j):                    # gap x lies between seg[x] and seg[x + 1]
                    g = keys[x]
                    if g is None:
                        g = keys[x] = _gap_key(view[seg[x][1]:seg[x + 1][0]])
                    counts[g] = counts.get(g, 0) + 1
                    eligible = joiner is None or joiner in g
                    if eligible and counts[g] > top:
                        top = counts[g]
                    if grouped:
                        t = x - i
                        if eligible:                       # a group boundary
                            if not period:
                                period, outer = t + 1, g
                                grouped = t > 0
                            elif (t + 1) % period or g != outer:
                                grouped = False
                        elif (period and (t + 1) % period == 0) or (inner is not None and g != inner):
                            grouped = False
                        else:
                            inner = g
                fed = j
                if top >= PHRASE_UNIFORM * (j - i) or (grouped and period and (j - i + 1) % period == 0):
                    best = j
            if best is not None:
                for k in range(i, best + 1):
                    marked[k] = True
        k = 0
        while k < len(seg):
            if marked[k]:
                e = k
                while e + 1 < len(seg) and marked[e + 1]:
                    e += 1
                spans.append((seg[k][0], seg[e][1]))
                k = e + 1
            else:
                k += 1
    return spans


# ── this machine's own names ──────────────────────────────────────────────────────────────────────────────────

def homes() -> List[str]:
    out = set()
    for h in (str(Path.home()), os.environ.get("HOME") or "", os.environ.get("USERPROFILE") or ""):
        h = h.rstrip("/\\")
        if len(h) > 1:
            out.add(h)
            try:
                out.add(os.path.realpath(h))
            except OSError:
                pass
    return sorted(out, key=len, reverse=True)


def _full_name() -> str:
    try:
        import pwd
        return (pwd.getpwuid(os.getuid()).pw_gecos or "").split(",")[0].strip()
    except Exception:  # noqa: BLE001 — no pwd (Windows), no entry
        return ""


def who(words: Optional[frozenset] = None) -> Tuple[List[str], List[str]]:
    """This machine's user names (login, the account's full name and its uncommon parts) and host names."""
    users, hosts = set(), set()
    for get in (getpass.getuser, lambda: os.environ.get("USER") or "", lambda: os.environ.get("USERNAME") or ""):
        try:
            u = (get() or "").strip()
        except Exception:  # noqa: BLE001
            u = ""
        if len(u) >= 2:
            users.add(u)
    full = _full_name()
    if len(full) >= 3:
        users.add(full)
        common = (words if words is not None else bip39_words()) | GENERIC_NAMES
        users.update(p for p in full.split() if len(p) >= 3 and p.lower() not in common)
    for get in (socket.gethostname, platform.node, lambda: os.environ.get("HOSTNAME") or ""):
        try:
            h = (get() or "").strip()
        except Exception:  # noqa: BLE001
            h = ""
        if h:
            hosts.add(h)
            short = h.split(".")[0]
            if short:
                hosts.add(short)
    return sorted(users, key=len, reverse=True), sorted(hosts, key=len, reverse=True)


def usable_names(names: Iterable[str], words: Optional[frozenset] = None) -> List[str]:
    """The caller's names worth scrubbing: at least MIN_NAME long, not an ordinary or BIP39 word (prose)."""
    common = (words if words is not None else bip39_words()) | GENERIC_NAMES
    out = {n.strip() for n in names if n and n.strip()}
    return sorted((n for n in out if len(n) >= MIN_NAME and n.lower() not in common), key=len, reverse=True)


def _name_re(word: str) -> re.Pattern:
    """`word` between non-alphanumerics: a word in prose, and a part of a host, a bucket or an identifier
    (`-`, `_`, `.`, `/` and `:` are boundaries). A word ending in `-` or `.` is a PREFIX (`zz-t-`, `10.0.0.`):
    it matches with the rest of its token (`zz-t-shop-co`, `10.0.0.7`), which is scrubbed whole; a trailing
    `.`/`-` after the token (the end of a sentence) is left."""
    if word.endswith(("-", ".")):
        return re.compile(r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?:[A-Za-z0-9._-]*[A-Za-z0-9_])?", re.I)
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?![A-Za-z0-9])", re.I)


# ── the scrub ────────────────────────────────────────────────────────────────────────────────────────────────

def scrub(text: str, names: Iterable[str] = (), *, words: Optional[frozenset] = None,
          machine: bool = True) -> Tuple[str, Dict[str, int]]:
    """`text` with everything that could identify the person, their machine, their archives or a secret replaced
    by a placeholder, and how many of each. `names`: the caller's deployment/archive/tenant/chain names (filtered by
    `usable_names`). `machine=False` skips this machine's home, user and host names (tests). Raises Refused when the
    BIP39 list cannot be loaded."""
    words = words if words is not None else bip39_words()
    counts: Dict[str, int] = {}

    def sub(label: str, pattern: re.Pattern, repl, s: str) -> str:
        n = 0

        def one(m: re.Match) -> str:
            nonlocal n
            r = repl(m) if callable(repl) else m.expand(repl)
            if r != m.group(0):
                n += 1
            return r
        out = pattern.sub(one, s)
        if n:
            counts[label] = counts.get(label, 0) + n
        return out

    t, n = phrases(text, words)                              # FIRST: see the module docstring
    if n:
        counts["word run (recovery-phrase-shaped)"] = n
    t = sub("private key block", _PEM, "<private key>", t)
    t = sub("ss58 address", _SS58, "<address>", t)
    t = sub("secret value", _QUERY_SECRET, lambda m: f"{m.group(1)}<redacted>", t)
    t = sub("token", _B64, _b64, t)
    t = sub("token", _KNOWN_TOKENS, "<token>", t)
    t = sub("token", _BEARER, lambda m: f"{m.group(1)} <token>", t)
    t = sub("secret value", _SECRET_KV, lambda m: f"{m.group(1)}{m.group(2)}<redacted>", t)
    t = sub("secret value", _SURI_PASSWORD, "///<redacted>", t)
    t = sub("url credentials", _URL_CREDS, lambda m: f"{m.group(1)}<redacted>@", t)
    t = sub("email", _EMAIL, "<email>", t)
    t = sub("temp folder", _TMPDIR, "<tmpdir>", t)
    if machine:
        for h in homes():
            t = sub("home path", re.compile(re.escape(h) + r"(?![A-Za-z0-9_])"), "~", t)
    t = sub("home path", _HOME_GENERIC, "~", t)
    for nm in usable_names(names, words):
        t = sub("name", _name_re(nm), "<name>", t)
    if machine:
        users, hosts = who(words)
        for h in hosts:
            t = sub("hostname", _name_re(h), "<host>", t)
        for u in users:
            t = sub("username", _name_re(u), "<user>", t)
    t = sub("uuid", _UUID, "<uuid>", t)
    t = sub("hex (key-shaped)", _HEX, "<hex>", t)
    t = sub("token", _LONG_TOKEN, "<token>", t)
    t = sub("project number", _PROJECT_NUMBER, lambda m: f"{m.group(1)}<number>" if m.group(1) else "<number>", t)
    t = sub("ip address", _IPV4, lambda m: m.group(0) if m.group(0) in _SAFE_IPS else "<ip>", t)
    t = sub("ip address", _IPV6, _ipv6, t)
    return t, counts


# ── gh, as the person ────────────────────────────────────────────────────────────────────────────────────────

def gh_config_dir() -> Optional[str]:
    """The account's own gh config dir: `~/.config/gh` under the home in the passwd entry (not `$HOME`), or None
    where there is no passwd entry (Windows)."""
    try:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # noqa: BLE001 — no pwd (Windows), no entry
        return None
    return os.path.join(home, ".config", "gh") if home and os.path.isabs(home) else None


def gh_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The environment every `gh` call runs with: the caller's, minus anything that would make gh act as another
    account (a token, another config dir), on another host, or on another repo, with `GH_CONFIG_DIR` pinned to the
    account's own (`gh_config_dir`). gh then uses the person's own login."""
    env = dict(os.environ if environ is None else environ)
    for k in GH_ENV_DROP:
        env.pop(k, None)
    pinned = gh_config_dir()
    if pinned:
        env["GH_CONFIG_DIR"] = pinned
    return env


def gh_login(run: Callable, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The login gh is signed in as on github.com (shown in the confirmation), or None."""
    try:
        r = run(["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"], capture_output=True,
                text=True, timeout=30, env=gh_env(environ))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    login = (getattr(r, "stdout", "") or "").strip()
    return login if getattr(r, "returncode", 1) == 0 and re.fullmatch(r"[A-Za-z0-9\-]{1,39}", login) else None
