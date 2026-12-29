"""Does something in this project look like a password, a key or a token? Asked before a version is sealed (keep.py).

A finding says the FILE, the LINE and the KIND. It never carries the value, not even a part of it: the answer goes to a screen, and
often to an AI tool. `id` is a salted hash, so a person can say "that one is not a secret" and it is not asked about again, while
the same words anywhere else, or another value at the same place, still are.

What it cannot see is written down in docs/keep-this.md ("What the look for secrets does not see"); a file it could only look at in
part says so itself (`Scan.partly`).

EVERY PATTERN HERE RUNS ON FILES NOBODY CHOSE, and Python's `re` stops the whole room while it runs. So each one starts at a word that
tells, or at the beginning of a word, and each repeat has a limit; a run of any one thing must take time in line with its length.
tests/test_keep_secrets.py times every pattern in this file, also a new one.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Iterator, Optional

from .termout import _PEM, _bip39

#: left out of every version by name, and named in the answer: they are never part of the work
KEY_NAMES = re.compile(r"(?i)(\.env(\..*)?|.*\.env|.*\.(pem|p12|pfx|jks|keystore|kdbx|ppk|asc|gpg|p8|mobileprovision)|id_(rsa|dsa|ecdsa|ed25519).*|"
                       r"credentials(\.json|\.csv)?|client_secret.*\.json|service[-_]?account.*\.json|join-keys\.json|.*keyring\.json|"
                       r"htpasswd|netrc|wp-config\.php)")
#: a copy of one is one: `.env.bak`, `server.pem.old`
_COPY = re.compile(r"(?i)(?:\.(?:bak|backup|old|orig|save|swp|tmp|copy)|~)$")
OVERLAP = 8192
TEXT_MAX = 32 * 1024 * 1024          # a larger file is read for the fixed shapes only

PIECE = 1 << 20

# (kind, what must be there at all, the shape): `in` is a hundred times faster than the shape, and most files have none
_SHAPES = [
    ("a private key", (b"PRIVATE KEY",), re.compile(_PEM.pattern.encode(), re.I)),
    ("an access token", (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_", b"glpat-"),
     re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255}|glpat-[A-Za-z0-9_-]{20,255})")),
    ("an API key", (b"sk-", b"sk_live_", b"rk_live_", b"xox", b"hf_", b"npm_", b"SG.", b"sk_test_", b"rk_test_", b"whsec_", b"GOCSPX-"),
     re.compile(rb"(?<![A-Za-z0-9_-])(?:sk-(?:ant-|proj-|svcacct-)?(?=[A-Za-z_-]*[0-9])[A-Za-z0-9_-]{20,255}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,255}|whsec_[A-Za-z0-9+/=]{24,255}|GOCSPX-[A-Za-z0-9_-]{20,255}|xox[abeprs]-[A-Za-z0-9-]{10,255}|"
                rb"hf_[A-Za-z0-9]{30,255}|npm_[A-Za-z0-9]{36}|SG\.[A-Za-z0-9_-]{16,64}\.[A-Za-z0-9_-]{16,64})")),
    ("a cloud key", (b"AKIA", b"ASIA", b"AIza", b"ya29.", b"1//0"),
     re.compile(rb"(?:\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[0-9A-Za-z_-]{35}|\bya29\.[0-9A-Za-z_-]{20,4096}|\b1//0[0-9A-Za-z_-]{30,1024})")),
    ("an access token", (b":AA",), re.compile(rb"(?<![A-Za-z0-9])[0-9]{8,10}:AA[A-Za-z0-9_-]{33}(?![A-Za-z0-9_-])")),       # a Telegram bot's
    ("a private key", (b"AGE-SECRET-KEY-",), re.compile(rb"AGE-SECRET-KEY-1[A-Z0-9]{40,80}")),
    ("a signed token", (b"eyJ",), re.compile(rb"\beyJ[A-Za-z0-9_-]{8,4096}\.eyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}")),
    ("a password in a web address", (b"://",),
     re.compile(rb"\b[a-z][a-z0-9+.-]{0,30}://[^\s/:@\"'`<>]{0,256}:([^\s/@\"'`<>]{3,512})@", re.I)),
]
_PASS = r"passw(?:or)?d|passwd|passphrase|passcode|pwd"
_KEYS = r"secret|token|api[_-]?key|private[_-]?key|access[_-]?key|auth[_-]?key|signing[_-]?key|session[_-]?key|encryption[_-]?key|client[_-]?secret|secret[_-]?key|credential"
_WORD = r"(?:(?P<pass>" + _PASS + r")|" + _KEYS + r")s?\d{0,2}"
_SETS = r"[\"'`\]]{0,2}\s{0,8}(?::\s{0,4}[A-Za-z]{1,20}\s{0,4})?(?:={1,3}|:|=>)\s{0,8}"
# it starts AT the telling word: with the rest of the name before it in the pattern, a megabyte on one line took seconds
_QUOTED = re.compile(r"(?i)" + _WORD + _SETS + r"[bru]?(?P<q>[\"'`])(?P<value>(?:(?!(?P=q))[^\r\n\\]|\\.){3,512})(?P=q)")
_CALLED = re.compile(r"(?i)\b(?:set(?:item|_?env)?|getenv|environ\.get|env|env\.get)\(\s{0,4}[\"'][\w.-]{0,64}?" + _WORD + r"[\"']\s{0,4},\s{0,4}"
                     r"(?P<q>[\"'])(?P<value>[^\"'\r\n]{3,512})(?P=q)")
#: `password = hunter2` with no quotes is a value only in a settings file, a script or notes; in a program it is a variable
_BARE = re.compile(r"(?im)^[ \t>*-]{0,8}(?:export\s{1,4}|set\s{1,4})?[\w.$-]{0,64}?" + _WORD + _SETS + r"(?P<value>[^\s\"'`#;,{}\[\]()<>$]{4,512})[ \t]*(?:[#;].*)?$")
_ENDS = r"(?P<value>[^\s\"'`#;,{}\[\]()<>$|&\\]{4,512})(?=[\s\"'`\\;|&]|$)"
#: `DB_PASSWORD=hunter2 npm start`, `ENV DB_PASSWORD=hunter2`: several on one line, and more behind them
_SHELL = re.compile(r"(?i)" + _WORD + r"[A-Z0-9_]{0,32}=" + _ENDS)
_DOCKER = re.compile(r"(?im)^[ \t]{0,8}(?:ENV|ARG)[ \t]{1,4}\w{0,64}?" + _WORD + r"[ \t]{1,4}" + _ENDS)
#: `--password=hunter2` anywhere; after a space only when it has a digit, because help texts say "--password the password to use"
_OPTION = re.compile(r"(?i)(?<![\w-])--[\w-]{0,40}?" + _WORD + r"(?:=|[ \t]{1,4}(?=[^\s\"'`\\]{0,64}\d))" + _ENDS)
#: what is used when the setting is not there: `process.env.API_KEY || "…"`, `${DB_PASSWORD:-…}`
_ELSE = re.compile(r"(?i)" + _WORD + r"\w{0,32}[\"'\]]{0,3}\)?\s{0,8}(?:\|\||\?\?|\bor\b)\s{0,8}(?P<q>[\"'`])(?P<value>[^\"'`\r\n]{3,512})(?P=q)")
_DEFAULT = re.compile(r"(?i)" + _WORD + r"\w{0,32}:?-(?P<value>[^\s\"'`{}$]{4,512})\}")
#: `Authorization: Bearer …`
_BEARER = re.compile(r"(?i)(?<![A-Za-z])Bearer(?P<pass>(?!))?\s{1,4}(?P<value>[A-Za-z0-9._~+/=-]{16,4096})")
#: a name and its value in two fields: Kubernetes, task definitions, `.config` files
_PAIR = re.compile(r"(?i)\b(?:name|key)[\"']?\s{0,4}[:=]\s{0,4}[\"']?[\w.-]{0,64}?" + _WORD + r"\w{0,32}[\"']?,?\s{1,80}[\"']?value[\"']?\s{0,4}[:=]\s{0,4}[\"']?"
                   r"(?P<value>[^\s\"'<>{}$,]{4,512})")
#: `<password>…</password>`, `<key>password</key><string>…</string>`
_TAG = re.compile(r"(?i)<(?:key>)?[\w:.-]{0,40}?" + _WORD + r"\w{0,32}(?:</key>\s{0,80}<string)?>\s{0,8}(?P<value>[^<>\r\n]{4,512})</")
_EVERYWHERE = [_QUOTED, _CALLED, _OPTION, _ELSE, _DEFAULT, _BEARER, _PAIR, _TAG]
_SETTINGS = [_BARE, _SHELL, _DOCKER]
BARE_ENDS = (".ini", ".cfg", ".conf", ".config", ".properties", ".toml", ".yaml", ".yml", ".txt", ".md", ".sh", ".bash", ".zsh", ".command", ".bat", ".ps1", "dockerfile",
             "makefile", ".dockerfile", ".mk", ".tfvars", "")
_SETTINGS_NAME = re.compile(r"(?:.{0,200}[._-])?env(?:[._-].{0,200})?|(?:docker|make)file[._-].{0,200}")          # env.local, app-env.production, Dockerfile.prod
#: words that only stand for a value. One of them in a password is not enough ("my-dog-2024!"): nothing else may be left
_STANDS = re.compile(r"(?i)\b(?:your|my|enter|change|choose|forgot|confirm|new|current|old|example|placeholder|dummy|sample|test|todo|required|invalid|must|redacted|"
                     r"string|text|number|boolean|null|none|undefined|true|false|insert|replace)\b")
_BESIDE = re.compile(r"(?i)\b(?:" + _PASS + r"|secret|token|api|key|auth|access|private|client|db|database|user|username|admin|app|value|here|this|me|it|the|a|an|is|be|to|with|in|of|"
                     r"please|goes|not|set|\d+)s?\b")
_PLACEHOLDER = re.compile(r"(?i)x{4,}|\*{3,}|\.{3}|\$\{|\{\{|<[a-z_ -]{1,80}>|%\(|process\.env|os\.environ|getenv|import\.meta|^[#.][\w-]+$|^https?://|^/[\w/.-]+$")
#: files with other files inside, which nobody opens here
_PACKED = (b"PK\3\4", b"\x1f\x8b", b"7z\xbc\xaf", b"BZh", b"\xfd7zXZ", b"\x28\xb5\x2f\xfd", b"Rar!", b"%PDF", b"SQLite format 3")


def key_name(name: str) -> bool:
    """Is this the name of a file that holds keys, or of a copy of one?"""
    return bool(KEY_NAMES.fullmatch(name) or KEY_NAMES.fullmatch(_COPY.sub("", name)))


def _settings(path: str) -> bool:
    base = _COPY.sub("", os.path.basename(path).lower())
    return os.path.splitext(base)[1] in BARE_ENDS or base in BARE_ENDS or bool(_SETTINGS_NAME.fullmatch(base))


def _stands_in(value: str) -> bool:
    if _PLACEHOLDER.search(value):
        return True
    v = re.sub(r"[_-]", " ", value)
    return bool(_STANDS.search(v)) and not re.search(r"\w", _BESIDE.sub("", _STANDS.sub("", v)))


def _looks_real(name: str, value: str, is_pass: bool) -> bool:
    v = value.strip()
    if not v or _stands_in(v):
        return False
    bare, label = re.sub(r"[\W_]", "", v).casefold(), re.sub(r"[\W_]", "", name).casefold()
    if bare in label or re.sub(r"\d+$", "", bare) in ("password", "passwort", "passcode", "pwd", "secret", "token", "apikey", "username"):
        return bool(re.search(r"\d", v)) and is_pass            # `password: "password"` is a label, `"password1"` is not
    letters, digits = re.search(r"[A-Za-z]", v), re.search(r"\d", v)
    if is_pass:
        if not v.isascii() and not digits:
            return False                                        # a label in somebody's language
        return " " not in v or (bool(digits) or len(v.split()) >= 4) and not _STANDS.search(v)      # "must be at least 8 characters" is a sentence
    return " " not in v and len(v) >= 12 and bool(letters and digits)


def _text(head: bytes) -> Optional[str]:
    """How to read a file as words, or None for one that is not text."""
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    if b"\0" not in head:
        return "utf-8"
    odd, even = head[1::2].count(0), head[::2].count(0)
    half = max(1, len(head) // 2)
    return "utf-16-le" if odd > half * .7 else "utf-16-be" if even > half * .7 else None


class Scan:
    """One file, fed as it is read. `found()` once at the end: `[(kind, line or 0, value)]`."""

    def __init__(self, path: str):
        self.path, self.tail, self.line, self.at = path, b"", 1, 0
        self.hits: list = []
        self.kept: Optional[list] = []
        self.size = 0
        self.partly = ""                     # why only some of it was looked at, for the person

    def feed(self, chunk: bytes) -> None:
        if not self.size and chunk.startswith(_PACKED):
            self.partly = "there are files or pages packed inside it, and those were not opened"
        self.size += len(chunk)
        if self.kept is not None:
            self.kept.append(chunk)
            if len(self.kept) == 1 and _text(chunk[:4096]) is None:
                self.kept = None
            elif self.size > TEXT_MAX:
                self.kept = None
                self.partly = self.partly or "it is very large, so only keys and tokens of a known shape were looked for"
        buf = self.tail + chunk
        for kind, needs, shape in _SHAPES:
            if any(n in buf for n in needs):
                for m in shape.finditer(buf):
                    value = m[m.lastindex or 0]
                    if kind == "a password in a web address" and _stands_in(value.decode("latin-1")):
                        continue
                    self.hits.append((kind, self.line + buf.count(b"\n", 0, m.start()), value.decode("latin-1")))
        cut = max(0, len(buf) - OVERLAP)
        self.line += buf.count(b"\n", 0, cut)
        self.tail = buf[cut:]

    def found(self) -> Iterator[tuple]:
        seen = set()
        for hit in [*self.hits, *(self._words() if self.kept else [])]:
            if (hit[1], hit[2]) not in seen:
                seen.add((hit[1], hit[2]))
                yield hit

    def _words(self) -> Iterator[tuple]:
        raw = b"".join(self.kept or [])
        text = raw.decode(_text(raw[:4096]) or "utf-8", errors="replace")
        if not raw.isascii() and "\0" in text[:4096]:
            return
        if _text(raw[:4096]) != "utf-8":                         # the fixed shapes were looked for in the bytes: look again in the words
            again = Scan(self.path)
            again.kept = None
            again.feed(text.encode("utf-8", errors="replace"))
            yield from again.hits
        start = line = 0
        while True:                                              # in pieces: `re` lets nobody else run until it is done with one
            end = len(text)
            if end - start > PIECE:
                end = text.rfind("\n", start + PIECE // 2, start + PIECE) + 1 or start + PIECE
            for kind, at, value in words(text[start:end], self.path):
                yield kind, line + at, value
            if end == len(text):
                return
            back = text.find("\n", end - 4096, end - 1) + 1 or end - 4096       # what lies over the cut is read twice, and told once
            line += text.count("\n", start, back)
            start = back


#: twelve words or more in a row. The words of a phrase are short, and a run starts where a word does: without both, a long run of letters
#: (zeros in base64 are "AAAA…") was tried again from each of its letters
_RUN = re.compile(r"(?<![A-Za-z])[A-Za-z]{1,20}(?![A-Za-z])(?:[\s,;\"'\[\]`0-9.):#*\\-]{1,12}[A-Za-z]{1,20}(?![A-Za-z])){11,}")


def phrase(text: str) -> Optional[int]:
    """Where a recovery phrase starts, or None. termout.py's own test skips short words, which is right for refusing a terminal's
    output and wrong here: "a", "to" and "of" between ordinary words made comments in real programs look like one."""
    listed = _bip39()
    for m in _RUN.finditer(text) if listed else ():
        run: list = []
        for w in [*re.finditer(r"[A-Za-z]+", m[0]), None]:
            if w and w[0].lower() in listed:
                run.append(w)
                continue
            if 12 <= len(run) <= 100:                           # ordinary words may stand beside it; a list of all the words is not one
                return m.start() + run[0].start()
            run = []
    return None


def words(text: str, path: str = "") -> Iterator[tuple]:
    texts = [text]
    if '\\"' in text or "\\'" in text:                        # a program inside a string (a notebook, JSON in JSON): read it as it was before
        texts.append(re.sub(r"\\{1,8}([\"'])", r"\1", text))
    rules = _EVERYWHERE + (_SETTINGS if _settings(path) else [])
    for t in texts:
        for rule in rules:
            line, at = 1, 0
            for m in rule.finditer(t):
                name = re.search(r"[\w.$-]{0,64}$", t[max(0, m.start() - 64):m.start()])[0] + t[m.start():m.start("value")]
                if _looks_real(name, m["value"], bool(m["pass"])):
                    line += t.count("\n", at, m.start("value"))    # from the last one on: a file can hold very many
                    at = m.start("value")
                    yield ("a password" if m["pass"] else "a key or token"), line, m["value"]
    at = phrase(text)
    if at is not None:
        yield "the words of a recovery phrase", text.count("\n", 0, at) + 1, text[at:at + 400]


def finding_id(salt: str, path: str, kind: str, value: str) -> str:
    return hashlib.sha256(f"{salt}\0{path}\0{kind}\0{value}".encode("utf-8", errors="replace")).hexdigest()[:16]
