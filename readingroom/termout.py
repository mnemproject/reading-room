"""Terminal output on its way into a conversation record: what is removed, what is refused, how much is kept.

Plan of record: docs/terminal-output-build-plan.md §5 (T3). Pure functions, no I/O beyond reading the BIP39 word
list once. The room's output-upload endpoint (T4) calls `gate()` / `gate_cast()` ON THE SERVER for every output,
and `window_check()` over a record window's outputs.

Three outcomes, and they are not interchangeable:

* **refused**: the output is never kept, in any form. Key material anywhere (in the command, the title, the working
  folder or the output) refuses it: a command that names the vault or key files, a private key, a recovery phrase,
  a keyed seed or private-key value. Redacting key material and keeping the rest would be a caveat attached to an
  unchanged action.
* **redacted**: a credential-shaped span is replaced by a visible ``‹redacted:<kind>›`` marker and counted, so the
  batch preview can show that something was removed and what kind.
* **cut**: at most `HEAD_LINES` + `TAIL_LINES` lines are kept, and how many were cut is recorded.

Three views of the text, because one is not enough:

* `_joined`: escape sequences removed outright. A token split by a colour code (`ghp_\\x1b[1mabc…`) joins back up.
* `_spaced`: every escape sequence becomes a space, OSC/DCS payloads (window titles, hyperlink targets) are KEPT as
  text, and JSON/C escapes (`\\n`, `\\t`, `\\u0020`) become spaces. Words laid out in columns by cursor moves, a
  phrase in a window title and an escaped list all read as separate words.
* the kept text: the raw output with OSC/DCS/APC/PM/SOS strings removed ALWAYS (nothing hidden is ever kept). If
  anything is redacted, the kept text is `_joined` with the redactions, and its colour is lost. Colour is never
  worth a secret.

Known limit: a CSI whose final byte swallows the first letter of a token (`\x1b[ghp_…`) leaves a tail that no
token shape matches.

Known limit: the command rule matches LITERAL spellings. A glob (`~/.mnem*/…`), a quote-spliced path
(`~/.m''nem-vault`) or one built from a variable is not seen as key-touching by that rule; the content checks (a
private key, a recovery phrase, a keyed seed value) and the per-chain redaction still apply to what it prints.

Every pattern here is bounded, so redaction is linear in the output's length. It runs on the whole output before
the cut, and that output is unbounded.
"""
from __future__ import annotations

import json
import math
import os
import re
import struct
from dataclasses import dataclass, field
from typing import Iterable, Optional

HEAD_LINES = 200
TAIL_LINES = 200
RAW_CAP = 32 * 1024 * 1024       # chars of raw output the gate will read at all; above it, refused unread
CAST_CAP = 1024 * 1024           # bytes of one stored `.cast` (many tiny events store more than their text)
OUTPUT_CAP = 256 * 1024          # bytes of output text per `.cast`, after the line cut
WINDOW_CAP = 4 * 1024 * 1024     # bytes of output text across one record window
LINE_CAP = 4000                  # chars per line, so one minified blob cannot eat the whole cap
MNEMONIC_RUN = 12                # consecutive BIP39 words that count as a recovery phrase

MARK = "‹redacted:{}›"

# ---------------------------------------------------------------------------------------------- escape sequences

# OSC / DCS / SOS / PM / APC strings: ESC ] … (BEL | ST), ESC P|X|^|_ … ST, and their 8-bit C1 forms.
_STRING_SEQ = re.compile(r"(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])([^\x07\x1b\x9c\x90\x98\x9d\x9e\x9f]{0,8192})(?:\x07|\x1b\\|\x9c|(?=\x1b)|\Z)")
_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]{0,64}[ -/]{0,16}[@-~]")
_ESC2 = re.compile(r"\x1b[ -/]{0,8}[0-~]?")
_JSON_ESC = re.compile(r"\\+(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|[ntrbfv0\"'/])?")   # `\\\\n` (escaped twice) too
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def strip_ansi(text: str) -> str:
    """Escape sequences removed outright, string payloads included: what a terminal shows, joined up."""
    return _ESC2.sub("", _CSI.sub("", _drop_hidden(text)))


def _joined(text: str) -> str:
    return strip_ansi(text)


def _spaced(text: str) -> str:
    """Every sequence → a space, string payloads KEPT, escapes in quoted text → spaces, other controls → spaces."""
    t = _STRING_SEQ.sub(lambda m: " " + m.group(1) + " ", text)
    t = _ESC2.sub(" ", _CSI.sub(" ", t))
    t = _JSON_ESC.sub(" ", t)
    return _CTRL.sub(" ", t)


def _drop_hidden(text: str) -> str:
    """The raw text with OSC/DCS/APC/PM/SOS strings removed: nothing a terminal hides is ever kept.

    Removing one string can make another (`\x1b` + a removed string + `]0;…`), so this runs to a fixed point. The
    scanned view and the kept text both come from here, so what is kept is always what was checked. A chain deeper
    than a few passes is hostile, and then every ESC and C1 starter is removed, so no sequence of any kind remains."""
    for _ in range(8):
        nxt = _STRING_SEQ.sub("", text)
        if nxt == text:
            return text
        text = nxt
    return re.sub(r"[\x1b\x90\x98\x9d\x9e\x9f]", "", _STRING_SEQ.sub("", text))

# ------------------------------------------------------------------------------------------------------ refusal

# A command (or title, or working folder) naming any of these touched key material. Case-insensitive.
_KEY_COMMAND = re.compile(
    r"(\.mnem[\"'$/]{0,4}-?vault|mnem-vault|join-keys\.json|keyring|mnemonic|seed[ _-]?phrase|recovery[ _-]?words|"
    r"mnem-key-backups|relay[._-]token|security\s{1,8}(?:find|dump)-[\w-]{0,40}(?:password|keychain)|"
    r"gpg\s{1,8}--export-secret|ssh-keygen|\.ssh/id_|\bsecrets?\s{1,8}versions?\s{1,8}access\b|"
    r"print-?(?:key|secret|seed)|export-?(?:key|seed)|subkey\s{1,8}inspect|enc_private_hex)",
    re.I)

_PEM = re.compile(r"-{3,8}\s{0,4}BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?\s{0,4}-{3,8}", re.I)

# A keyed raw secret value: the archivist's own value keys (operator_vault._VALUE_KEYS) and `subkey inspect`'s lines.
_KEY_VALUE = re.compile(
    r"(?i)(?:\b|_)(?:enc_private_hex|private[_ ]?key(?:[_ ]?hex)?|seed(?:[_ ]?(?:hex|value|secret))?|secret[_ ]?seed|"
    r"mini[_ ]?secret|sr25519_mnemonic|secret[_ ]?key|signing[_ ]?key)[\"']{0,2}\s{0,16}[:=]\s{0,16}[\"']?(?:0x)?"
    r"[0-9a-f]{32,128}\b")

_words: Optional[frozenset] = None


def _bip39() -> frozenset:
    """The English BIP39 list, from the vendored `content` package. A missing list gives an empty set, and then
    `_mnemonic_run` falls back to the shape alone (a run of short lowercase words), which over-refuses rather than
    under-refuses."""
    global _words
    if _words is None:
        try:
            import content
            p = os.path.join(os.path.dirname(content.__file__), "wordlists", "bip39_english.txt")
            with open(p, encoding="utf-8") as f:
                _words = frozenset(w.strip() for w in f if w.strip())
        except (ImportError, OSError):
            _words = frozenset()
    return _words


def _mnemonic_run(text: str) -> bool:
    """True when `MNEMONIC_RUN`+ consecutive words are all on the BIP39 list, case-insensitively. Numbering, commas,
    quotes and line breaks between them do not break the run, so `1. abandon 2. ability …` is still a phrase."""
    words = _bip39()
    run = 0
    for tok in re.findall(r"[A-Za-z]+", text):
        t = tok.lower()
        if len(t) <= 2:
            continue              # no BIP39 word is that short: `a) word b) word`, `zq\b\b` do not break a run
        hit = (t in words) if words else (3 <= len(t) <= 8)
        run = run + 1 if hit else 0
        if run >= MNEMONIC_RUN:
            return True
    return False


def _material(text: str) -> Optional[str]:
    """Key material in a text: checked in both the joined view and the spaced view."""
    for view in (_joined(text), _spaced(text)):
        if _PEM.search(view):
            return "a private key"
        if _KEY_VALUE.search(view):
            return "a seed or private-key value"
        if _mnemonic_run(view):
            return f"a run of {MNEMONIC_RUN}+ recovery-phrase words"
    return None


def refusal(command: str, text: str, *, header: str = "") -> Optional[str]:
    """Why this output may not be kept at all, or None. `header` is any other text that would be kept (a title, the
    working folder). Checked BEFORE anything is written: a refusal after the `.cast` exists would only annotate it."""
    for where, s in (("command", command or ""), ("header", header or "")):
        m = _KEY_COMMAND.search(_spaced(s)) or _KEY_COMMAND.search(_joined(s))
        if m:
            return f"the {where} touched key material ({m.group(0)!r}); its output is never kept"
        what = _material(s)
        if what:
            return f"the {where} holds {what}; it is never kept"
    what = _material(text or "")
    if what:
        return f"the output holds {what}; it is never kept"
    return None

# ---------------------------------------------------------------------------------------------------- redaction

_K = r"[\w.-]{0,64}"   # bounded name runs: an unbounded one makes `a.a.a.…` quadratic
# (kind, pattern, group to replace, where 0 is the whole match). The specific shapes come first, so a GitHub token
# is counted as `token` and not swallowed by the generic `key=value` rule.
_RULES: list = [
    ("auth_header", re.compile(
        r"(?i)((?:proxy-)?authorization(?:\\?[\"']){0,2}\s{0,8}[:=]\s{0,8}(?:\\?[\"'])?"
        r"(?:(?:basic|bearer|token|digest|negotiate)\s{1,8})?)([^\s\"',;\\]{4,4096})"), 2),
    ("auth_header", re.compile(r"(?i)(\bbearer\s{1,8})([A-Za-z0-9._~+/=-]{8,4096})"), 2),
    ("token", re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})"), 0),
    ("token", re.compile(r"(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,255}|xox[abprs]-[A-Za-z0-9-]{10,255})"), 0),
    ("token", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), 0),
    ("token", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), 0),
    ("token", re.compile(r"\bya29\.[0-9A-Za-z_-]{20,4096}"), 0),
    ("token", re.compile(r"\b1//0[0-9A-Za-z_-]{20,1024}"), 0),                              # a Google refresh token
    ("token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}"), 0),   # a JWT
    ("token", re.compile(r"(?i)(x-goog-signature=|[?&]sig(?:nature)?=)([0-9a-zA-Z%_-]{16,4096})"), 2),
    ("url_credential", re.compile(r"(\b[a-z][a-z0-9+.-]{0,30}://[^\s/:@]{0,256}:)([^\s/@]{1,512})(@)"), 2),
    ("url_credential", re.compile(r"(\b[a-z][a-z0-9+.-]{0,30}://)([A-Za-z0-9_-]{20,512})(@)"), 2),
    ("secret", re.compile(
        r"(?i)(\b" + _K + r"(?:token|secret|passw(?:or)?d|passphrase|api[_-]?key|private[_-]?key|access[_-]?key|"
        r"client[_-]?secret|signing[_-]?key|session[_-]?key)" + _K +
        r"(?:\\?[\"']){0,2}\s{0,8}[:=](?![:=])\s{0,8}(?:\\?[\"'])?)([^\s\"',;\\]{6,4096})"), 2),
    ("secret", re.compile(r"(?i)(\bkey(?:\\?[\"']){0,2}\s{0,8}[:=]\s{0,8}(?:\\?[\"'])?)([A-Za-z0-9+/_=-]{24,4096})"), 2),
    ("key_path", re.compile(r"[^\s\"']{0,256}\.mnem-vault[^\s\"']{0,512}"), 0),
    ("key_path", re.compile(r"[^\s\"']{0,256}join-keys\.json"), 0),
    ("key_path", re.compile(r"[^\s\"']{0,256}mnem-key-backups[^\s\"']{0,512}"), 0),
    ("key_path", re.compile(r"[^\s\"']{0,256}\.keyring\b[^\s\"']{0,256}"), 0),
]


def _apply(text: str, counts: dict) -> str:
    for kind, rx, grp in _RULES:
        def sub(m, kind=kind, grp=grp):
            if "‹redacted:" in m.group(0):
                return m.group(0)
            counts[kind] = counts.get(kind, 0) + 1
            if grp == 0:
                return MARK.format(kind)
            s, e = m.span(grp)
            o = m.start(0)
            g = m.group(0)
            return g[:s - o] + MARK.format(kind) + g[e - o:]
        text = rx.sub(sub, text)
    return text


def home_paths(text: str, home: Optional[str] = None) -> str:
    """This machine's home folder becomes `~`, and any other `/Users/<name>`, `/home/<name>` or `/root` becomes
    `~other`: another person's home is still a name."""
    home = (home or os.path.expanduser("~")).rstrip("/")
    if home and home != "~":
        text = text.replace(home + "/", "~/")
        text = re.sub(re.escape(home) + r"(?![\w.-])", "~", text)
    return re.sub(r"/(?:(?:Users|home)/[A-Za-z0-9._-]{1,64}|root)(?=/|\b)", "~other", text)


def redact(text: str, *, home: Optional[str] = None) -> tuple:
    """`(text, counts)`. Detection runs on the joined view AND, for what hides there, on OSC payloads. If nothing is
    found, the raw text minus its hidden strings is returned with only home paths rewritten. Otherwise the joined,
    redacted text is returned."""
    raw = _drop_hidden(text or "")
    counts: dict = {}
    out = _apply(_ESC2.sub("", _CSI.sub("", raw)), counts)   # the SAME `raw` that is kept, never re-dropped
    if not counts:
        return home_paths(raw, home), {}
    return home_paths(out, home), counts

# --------------------------------------------------------------------------------------------------------- size


def cut(text: str, head: int = HEAD_LINES, tail: int = TAIL_LINES, line_cap: int = LINE_CAP) -> tuple:
    """`(text, truncated|None)`: the first `head` and last `tail` lines, each at most `line_cap` chars.
    `truncated` is the header's `mnem.truncated`, `{lines, kept_head, kept_tail}`, where `lines` is the total before
    the cut; it is None when nothing was cut. The cut point is not marked in the text: the viewer draws it from
    `kept_head`, so the output itself stays what the command printed."""
    lines = (text or "").split("\n")
    long = False
    capped = []
    for ln in lines:
        if len(ln) > line_cap:
            long = True
            ln = ln[:line_cap] + f"… [{len(ln) - line_cap} chars cut]"
        capped.append(ln)
    n = len(capped)
    if n <= head + tail:
        return "\n".join(capped), ({"lines": n, "kept_head": n, "kept_tail": 0, "long_lines": True} if long else None)
    kept = capped[:head] + capped[n - tail:]
    t = {"lines": n, "kept_head": head, "kept_tail": tail}
    if long:
        t["long_lines"] = True
    return "\n".join(kept), t

# --------------------------------------------------------------------------------------------------------- gate


@dataclass
class Gated:
    """One output after the gate. If `refused` is set, every text field is empty and nothing may be written.
    `command`, `title` and `cwd` are the GATED header fields, and `to_cast` writes only these."""
    text: str = ""
    command: str = ""
    title: str = ""
    cwd: str = ""
    counts: dict = field(default_factory=dict)
    truncated: Optional[dict] = None
    refused: Optional[str] = None
    over_cap: bool = False
    size: int = 0

    @property
    def ok(self) -> bool:
        return self.refused is None and not self.over_cap


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, 0) + v
    return out


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def scrub(s):
    """A lone UTF-16 surrogate (JSON can carry one as `\\ud83d`) is not text: it cannot be encoded to UTF-8, so
    anything that later wrote it (the cast, the draft, a staged leaf) would fail. Each becomes U+FFFD, the same
    treatment `decode` gives invalid bytes. A Python str never holds a valid pair as two surrogates, so any code
    point in this range IS lone."""
    return _LONE_SURROGATE.sub("\ufffd", s) if isinstance(s, str) else s


def scrub_deep(obj):
    """`scrub` applied to every string value AND key of a JSON-shaped value (dicts, lists, tuples; anything else is
    returned as it is). Returns a new structure and leaves the input alone; tuples come back as lists, as JSON has no
    tuple. A conversation record is the person's words, kept verbatim: valid text is never touched, and a lone
    surrogate (which no UTF-8 file can hold) is the one thing replaced. Iterative, because JSON can nest far
    deeper than Python's recursion limit. Two keys of one object that become the SAME key once scrubbed (they differ
    only in a lone surrogate) raise ValueError: merging them would silently drop one value."""
    root: list = [None]
    stack: list = [(obj, root, 0)]
    while stack:
        v, holder, idx = stack.pop()
        if isinstance(v, str):
            holder[idx] = scrub(v)
        elif isinstance(v, dict):
            new: dict = {}
            holder[idx] = new
            for k, x in v.items():
                k2 = scrub(k)
                if k2 in new:
                    raise ValueError("two keys of one object are the same once lone surrogates are replaced: "
                                     + ascii(k2)[:80])
                new[k2] = None                    # fixes the key's place, so the order is the input's
                stack.append((x, new, k2))
        elif isinstance(v, (list, tuple)):
            new_l = [None] * len(v)
            holder[idx] = new_l
            for i, x in enumerate(v):
                stack.append((x, new_l, i))
        else:
            holder[idx] = v
    return root[0]


def gate(command: str, text: str, *, title: str = "", cwd: str = "", home: Optional[str] = None) -> Gated:
    """The whole gate for one output, in order: refuse, redact, home paths, cut, size. Refusal is checked on the FULL
    output and on every header field before anything else, so key material in the cut middle still refuses it.
    Lone surrogates are scrubbed first (`scrub`), so nothing downstream can fail to encode what the gate kept."""
    command, text, title, cwd = scrub(command), scrub(text), scrub(title), scrub(cwd)
    if len(text or "") > RAW_CAP or len(command or "") + len(title or "") + len(cwd or "") > 64 * 1024:
        return Gated(refused=f"the output is larger than {RAW_CAP // (1024 * 1024)} MB; it is not read, so not kept")
    why = refusal(command, text, header="\n".join(x for x in (title, cwd) if x))
    if why:
        return Gated(refused=why)
    red, counts = redact(text, home=home)
    cmd, c1 = redact(_joined(command or ""), home=home)
    ttl, c2 = redact(_joined(title or ""), home=home)
    wd, c3 = redact(_joined(cwd or ""), home=home)
    kept, trunc = cut(red)
    size = len(kept.encode("utf-8"))
    return Gated(text=kept, command=cmd, title=ttl, cwd=wd, counts=_merge(_merge(_merge(counts, c1), c2), c3),
                 truncated=trunc, over_cap=size > OUTPUT_CAP, size=size)


def window_check(sizes: Iterable[int], cap: int = WINDOW_CAP) -> Optional[str]:
    """None when a record window's outputs fit. Otherwise a sentence for the person: the save refuses and asks which
    outputs to drop, and it never chooses for them."""
    total = sum(sizes)
    if total <= cap:
        return None
    return (f"the outputs in this window come to {total // 1024} KB, above the {cap // 1024} KB limit; "
            "say which to drop")

# ------------------------------------------------------------------------------------- what the viewer draws

# These mirror terminal.js (`screen()`), constant for constant: a name the viewer draws whole must be seen here.
VIEW_MAX_WIDTH = 1000          # MAX_WIDTH
VIEW_TAB = 8                   # TAB
VIEW_MAX_CHARS = 40_000_000    # a cap on the characters of rows built here, so a hostile cast cannot cost memory;
#                                the viewer stops at its own cell budget, this stops further out (it errs on seeing more)
_DIGITS_1_9 = re.compile(r"[0-9]{1,9}")
_LEADING_DIGITS = re.compile(r"[0-9]+")


def _js_int(x: str):
    """terminal.js `int()`: a plain non-negative integer of 1-9 ASCII digits, else None."""
    return int(x) if _DIGITS_1_9.fullmatch(x) else None


def utf16_len(s: str) -> int:
    """The length of a string in UTF-16 code units, as JavaScript counts it."""
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _units_to_text(s: str) -> str:
    return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def drawn_rows(text: str, width=None, boundaries=None, frames=None) -> list:
    """The rows `terminal.js` `screen()` DRAWS for this output, as strings: the same tokeniser, step for step.

    `\r` returns to column 0, `\b` steps left, a tab pads with spaces to the next multiple of 8, CSI `C`/`D`/`G`
    move the cursor and CSI `K` erases (counts are 1-9 digits, else 1, clamped to the width; private `<=>?`
    sequences do nothing; `K` modes other than 0, 1, 2 do nothing), a character past the last column wraps onto a
    new row, other control characters are dropped, and a malformed CSI aborts at the byte that broke it. ESC +
    one of `()*+-./#% ` skips 3 characters, ESC + OSC/DCS/SOS/PM/APC runs to BEL or ST (or the end), and any other
    ESC skips 2. SGR (`m`) changes style only, which is not drawn here.

    A row is a sparse map (cursor jumps cost nothing) plus the length the viewer's cell array would have, so what
    comes out equals the viewer's row text exactly: padding spaces included. Text laid over earlier text replaces
    it, which is how a name is composed out of pieces that never sit side by side in the bytes.

    REPLAY. A recorded cast is replayed frame by frame (`frameAt` draws the events up to a time, with a sequence cut
    by that time dropped), so a name can be on screen at one moment and overwritten by the next. The cursor never
    moves up, so only the CURRENT row can differ between frames. `boundaries` is the cumulative end of each event in
    UTF-16 units of `text`; with `frames` (a list) the current row is appended to it for every boundary, as the
    frame ending there would draw it: the state before any token that straddles the boundary, because the viewer
    drops a partial sequence."""
    width = width if isinstance(width, int) and not isinstance(width, bool) and 1 <= width <= VIEW_MAX_WIDTH \
        else VIEW_MAX_WIDTH
    last = width - 1
    bounds = sorted(set(b for b in (boundaries or []) if isinstance(b, int) and b >= 0)) if frames is not None else []
    nb = 0
    text = "" if text is None else str(text)
    # JavaScript strings are UTF-16: work on code UNITS, as `screen()` does, so a skip of "3 characters" or a pair
    # taken together means the same thing here (a character above U+FFFF is two units)
    raw16 = text.encode("utf-16-le", "surrogatepass")
    text = "".join(map(chr, struct.unpack("<%dH" % (len(raw16) // 2), raw16)))
    n, i = len(text), 0
    rows: list = []
    row: dict = {}
    length = col = emitted = 0

    def newline() -> None:
        nonlocal row, length, col, emitted
        s = "".join(row.get(c, " ") for c in range(length))
        s = s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")     # units back to text
        emitted += len(s)
        rows.append(s)
        row, length, col = {}, 0, 0

    def take(end: int) -> None:
        """Snapshot the current row for every replay boundary that falls before `end` (the end of the token about to
        be applied): that frame is the state before this token."""
        nonlocal nb
        while nb < len(bounds) and bounds[nb] < end:
            frames.append(_units_to_text("".join(row.get(c, " ") for c in range(length))))
            nb += 1

    def put(ch: str) -> None:
        nonlocal length, col
        if col > last:
            newline()
        row[col] = ch
        col += 1
        if col > length:
            length = col

    while i < n and emitted <= VIEW_MAX_CHARS:
        ch = text[i]
        code = ord(ch)
        if code == 0x1B or code == 0x9B:
            j = i + 1 if code == 0x9B else i + 2
            kind = "[" if code == 0x9B else (text[i + 1] if i + 1 < n else "")
            if code == 0x1B and i + 1 >= n:
                i = n
                break
            if kind == "[":
                k = j
                while k < n and 0x30 <= ord(text[k]) <= 0x3F:
                    k += 1
                params = text[j:k]
                while k < n and 0x20 <= ord(text[k]) <= 0x2F:
                    k += 1
                if k >= n:
                    i = n
                    break
                fc = ord(text[k])
                if fc < 0x40 or fc > 0x7E:
                    i = k                        # not a final byte: the sequence aborts; this byte is processed alone
                    continue
                fin = text[k]
                take(k + 1)
                priv = params[:1] in ("<", "=", ">", "?")
                num = _js_int(params.split(";")[0])
                num = 1 if num is None or num < 1 else min(num, width)
                if not priv:
                    if fin == "K":
                        m = _LEADING_DIGITS.match(params)
                        mode = 0 if params == "" else (int(m.group()) if m else None)
                        if mode == 0:
                            length = min(length, col)
                            row = {c: v for c, v in row.items() if c < length}
                        elif mode == 1:
                            for e in range(min(col + 1, length)):
                                row[e] = " "
                        elif mode == 2:
                            row, length = {}, 0
                    elif fin == "D":
                        col = max(0, col - num)
                    elif fin == "C":
                        col = min(last, col + num)
                    elif fin == "G":
                        col = min(last, num - 1)
                i = k + 1
            elif kind in ("]", "P", "X", "^", "_"):
                m = j
                while m < n and text[m] != "\x07" and not (text[m] == "\x1b" and text[m + 1:m + 2] == "\\"):
                    m += 1
                i = n if m >= n else (m + 1 if text[m] == "\x07" else m + 2)
            elif kind != "" and kind in "()*+-./#% ":
                i += 3
            else:
                i += 2
            continue
        if ch == "\n":
            newline()                            # (no snapshot: the row it completes is in `rows` already)
            i += 1
            continue
        if ch == "\r":
            col = 0
            i += 1
            continue
        if ch == "\b":
            col = max(0, col - 1)
            i += 1
            continue
        if ch == "\t":
            take(i + 1)
            to = min(last, (col // VIEW_TAB + 1) * VIEW_TAB)
            while col < to:
                put(" ")
            i += 1
            continue
        if code < 0x20 or code == 0x7F or 0x80 <= code < 0xA0:
            i += 1
            continue
        if 0xD800 <= code <= 0xDBFF and i + 1 < n:
            take(i + 2)
            put(text[i:i + 2])                   # a high surrogate takes the next unit with it, as in JS
            i += 2
            continue
        take(i + 1)
        put(ch)
        i += 1
    if frames is not None:
        take(1 << 60)                            # every boundary left: the frame is the state now
    if length or col:
        newline()
    return rows


# --------------------------------------------------------------------------------------------------------- cast


def decode(data: bytes) -> str:
    """Bytes from a command become text: UTF-8, with anything else replaced by U+FFFD and never passed through."""
    return data.decode("utf-8", errors="replace")


def relative_cwd(cwd: str, repo: str) -> str:
    """The working folder relative to the repo, `.` at its root. Outside the repo, only its last part, never a home
    path."""
    if not cwd:
        return ""
    try:
        rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(repo)) if repo else None
    except ValueError:
        rel = None
    if rel is not None and not rel.startswith(".."):
        return rel
    return os.path.basename(cwd.rstrip("/")) or ""


def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, n))


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) and f >= 0 else None


def _header(g: Gated, *, exit_code=None, duration_s=None, timestamp=None, width=120, height=40,
            timing: str = "none") -> dict:
    mnem: dict = {"timing": timing}
    if exit_code is not None:
        mnem["exit"] = _int(exit_code, 0, -(2 ** 31), 2 ** 31 - 1)
    d = _num(duration_s)
    if d is not None:
        mnem["duration_s"] = round(d, 3)
    if g.cwd:
        mnem["cwd"] = g.cwd
    if g.truncated:
        mnem["truncated"] = g.truncated
    if g.counts:
        mnem["redacted"] = dict(g.counts)
    h = {"version": 2, "width": _int(width, 120, 1, 1000), "height": _int(height, 40, 1, 1000),
         "command": g.command, "env": {"TERM": "xterm-256color"}, "mnem": mnem}
    if g.title:
        h["title"] = g.title
    ts = _num(timestamp)
    if ts is not None:
        h["timestamp"] = int(ts)
    return h


def to_cast(g: Gated, *, exit_code: Optional[int] = None, duration_s: Optional[float] = None,
            timestamp: Optional[int] = None, width: int = 120, height: int = 40) -> str:
    """An asciicast v2 file for a gated output with no real timing (`mnem.timing: "none"`): one header line and one
    `[0, "o", text]` event. It writes only what the gate produced, the command included: there is no way to pass an
    ungated command. It raises ValueError for a refused or over-cap output, so the caller cannot write first and
    check after."""
    if not g.ok:
        raise ValueError(g.refused or "the output is over the size limit")
    header = _header(g, exit_code=exit_code, duration_s=duration_s, timestamp=timestamp, width=width, height=height)
    body = g.text.replace("\r\n", "\n").replace("\n", "\r\n")
    lines = [json.dumps(header, ensure_ascii=False)]
    if body:
        lines.append(json.dumps([0, "o", body], ensure_ascii=False))
    return "\n".join(lines) + "\n"


_BAD = "not a valid asciicast v2 file"


def gate_cast(cast: str, *, home: Optional[str] = None) -> tuple:
    """Gate a RECORDED asciicast v2 (from `ops/rec.py`, or one the person attaches): returns `(cast_text|None,
    Gated)`.

    The header is REBUILT from an allow-list: version, width, height, timestamp, plus command, title and mnem
    exit/duration/cwd, each gated. Every other key is dropped. The output events are joined and gated as one text,
    because a secret can straddle two events. When the gate changes nothing, the events keep their timing, with any
    hidden strings removed. Otherwise the timing is dropped and a `timing: "none"` cast of the gated text is returned:
    replay is never worth a secret. Input (`"i"`) events, and events with a time that is not a number, are dropped.
    A malformed file is refused, never raised."""
    lines = (cast or "").split("\n")        # a cast is newline-delimited: NEL / U+2028 sit INSIDE event lines
    try:
        header = json.loads(lines[0]) if lines else None
    except ValueError:
        header = None
    if not isinstance(header, dict) or header.get("version") != 2:
        return None, Gated(refused=_BAD)
    mnem_in = header.get("mnem") if isinstance(header.get("mnem"), dict) else {}
    command = scrub(header.get("command")) if isinstance(header.get("command"), str) else ""
    title = scrub(header.get("title")) if isinstance(header.get("title"), str) else ""
    cwd = scrub(mnem_in.get("cwd")) if isinstance(mnem_in.get("cwd"), str) else ""
    events = []
    for ln in lines[1:]:
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if isinstance(ev, list) and len(ev) >= 3 and ev[1] == "o" and isinstance(ev[2], str) and _num(ev[0]) is not None:
            events.append((_num(ev[0]), scrub(ev[2])))
    joined = "".join(d for _, d in events)
    g = gate(command, joined, title=title, cwd=cwd, home=home)
    if not g.ok:
        return None, g
    kw = dict(exit_code=mnem_in.get("exit"), duration_s=mnem_in.get("duration_s"), timestamp=header.get("timestamp"),
              width=header.get("width"), height=header.get("height"))
    unchanged = (not g.counts and not g.truncated and g.command == command and g.title == title and g.cwd == cwd
                 and home_paths(_drop_hidden(joined), home) == _drop_hidden(joined)
                 # a hidden string split across two events: cleaning each event alone would keep its second half
                 and "".join(_drop_hidden(d) for _, d in events) == _drop_hidden(joined))
    if unchanged:
        h = _header(g, timing="recorded", **kw)
        out = [json.dumps(h, ensure_ascii=False)]
        for t, d in events:
            d = _drop_hidden(d)
            if d:
                out.append(json.dumps([t, "o", d], ensure_ascii=False))
        return "\n".join(out) + "\n", g
    return to_cast(g, **kw), g


# ----------------------------------------------------------------------------------------------- terminal panel

#: A shell prompt and what was typed after it. The lead covers `(venv) `, `user@host dir`, `me@box:~/room`,
#: `[me@box ~]`, `bash-5.2`; the mark may sit right after the lead (`me@box:~$ `) or after a space (`room % `).
#: Also bare `$ `, `% `, `# `, `❯ `, `➜ `, `» `, a REPL `>>> ` and a two-line theme's `╰─❯ `.
_PROMPT_LEAD = r"(?:\([^)\n]{1,40}\)\s{0,2})?(?:\[[^\]\n]{1,80}\]|[\w.@:~/+-]{1,80})?(?:\s{1,4}[\w.@:~/()+-]{1,80}){0,3}\s{0,4}"
_PROMPT_MARK = r"(?:[$#❯➜»]|(?<![0-9])%|>>>|╰─❯)"      # `50%` / `100%` in a progress line is not a prompt
PANEL_PROMPT = r"^" + _PROMPT_LEAD + _PROMPT_MARK + r"\s+(?P<cmd>\S.*)$"
_BARE_PROMPT = re.compile(r"^" + _PROMPT_LEAD + _PROMPT_MARK + r"\s*$")


def split_panel(text: str, prompt: str = PANEL_PROMPT) -> list:
    """[(command, output)] for every prompt line in a terminal tab's text, in order. Text before the first prompt
    is dropped (a command the tab no longer shows), and a prompt with nothing typed after it ends the output before
    it without starting a command."""
    rx = re.compile(prompt)
    out, cmd, buf = [], None, []

    def flush():
        if cmd is not None:
            out.append((cmd, "\n".join(buf).rstrip("\n") + "\n"))
    for line in (text or "").splitlines():
        m = rx.match(line)
        if m:
            flush()
            cmd, buf = m.group("cmd").strip(), []
        elif _BARE_PROMPT.match(line):
            flush()
            cmd, buf = None, []
        elif cmd is not None:
            buf.append(line)
    flush()
    return out


_FLAT = re.compile(r"[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")   # everything `str.splitlines` breaks on


def panel_refusal(text: str) -> Optional[str]:
    """Why a Terminal-panel tab may not be kept AT ALL, or None. The whole tab is one refusal unit: every line is
    checked as a command line too, so a prompt the split does not recognise (or an output line that looks like a
    prompt) can never move a key-touching command into another command's output, where only content checks run."""
    joined, spaced = _joined(text or ""), _spaced(text or "")
    for view in (joined, spaced):
        for line in view.splitlines():
            m = _KEY_COMMAND.search(line)
            if m:
                return f"the tab shows a command that touched key material ({m.group(0)!r}); nothing from it is kept"
    # `read_terminal` may return the screen's ROWS: a long command or key header hard-wrapped at the panel width can
    # split a keyword across two lines. So every view is also scanned with its line breaks removed (cr/lf only: a
    # real command line never ends mid-word, so nothing is lost by joining), for the command rule and the content
    # checks. Over-refusing a clean tab is the safe side.
    flat_j, flat_s = _FLAT.sub("", joined), _FLAT.sub("", _spaced_keep_lines(text or ""))
    for view in (flat_j, flat_s):
        m = _KEY_COMMAND.search(view)
        if m:
            return f"the tab shows a command that touched key material ({m.group(0)!r}); nothing from it is kept"
    for t in (text or "", flat_j):
        what = _material(t)
        if what:
            return f"the tab holds {what}; nothing from it is kept"
    return None


def _spaced_keep_lines(text: str) -> str:
    """`_spaced` without turning a line break into a space (it is the row joiner `panel_refusal` removes)."""
    t = _STRING_SEQ.sub(lambda m: " " + m.group(1) + " ", text)
    t = _ESC2.sub(" ", _CSI.sub(" ", t))
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", _JSON_ESC.sub(" ", t))
