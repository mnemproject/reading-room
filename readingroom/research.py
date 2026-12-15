"""FR3 (design-first-run-research-and-publish.md §2, decided 2026-12-13): where research is filed. Pure functions over strings.

THE BOOK. Inside the person's own namespace `parann/<archive>/<slug>/` there is a data book called `research`. These paths are
INSIDE that book (a book, not a folder named research inside another book). Three areas, all in that one book:

    /timeline/YYYY/MM/DD/<HHMM>-<topic>.yobj          a research session (the room's namespace timeline: `/timeline/list.yobj`
                                                      is its marker, so the timeline rules apply); UTC; a clash gets `-2`
    /topics/<c>/<topic>.yobj                          the topic's page, sharded by the slug's first character
    /archives/<suffix>/<2>/<label>/YYYY/MM/DD/<HHMM>-<slug>-<6hex>/    outside pages, reverse-domain sharded, no dots in any folder

Nothing here is FILED by this module, reads a clock, a file, the network or the room. A bad input raises `ResearchPathError`
with a sentence for the person; nothing is repaired silently (`../x` is refused, never turned into `x`). `topic_slug(words)` is
the separate, forgiving step that makes a slug to SHOW for confirmation. The paths are PROPOSED until the person says yes to
them (path-authority skill); `TEMPLATES` is the one text the prompts and docs print, so none carries a hand-copied third version.

Slug rules (design §2.3): lower case ASCII `[a-z0-9-]`, 3 to 60 characters, starts and ends with a letter or digit (never a
leading dot or hyphen), no run of hyphens, not all digits, not a reserved name, no bidi or other invisible control characters.

Not vendored (marked [U] in the design): the public-suffix list. INTERIM RULE: `_MULTI_SUFFIX` plus "a two-letter country code
under com/co/net/org/ac/edu/gov/k12" and `k12.xx.us` count as multi-label suffixes; any other host uses its last label. A
wrong guess only changes the shard (the leaf's hash keeps paths unique), but a path would later MOVE, so the person must
decide this (and vendor the list) before the ASK rows are approved. Until then nothing claims a path never moves.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import re
import unicodedata
from typing import Iterable, Optional
from urllib.parse import urlsplit

BOOK = "research"
MIN_SLUG = 3
MAX_SLUG = 60

#: the one place the three layouts are written as text (prompts, docs and the listing page print THESE)
TEMPLATES = {
    "timeline": "/timeline/YYYY/MM/DD/<HHMM>-<topic>.yobj",
    "topic": "/topics/<first character>/<topic>.yobj",
    "archives": "/archives/<reverse-domain shard>/YYYY/MM/DD/<HHMM>-<slug>-<6hex>/",
}

#: names that mean something to the room, a book or a file system; a topic may not be one of them
RESERVED = frozenset(
    {"list", "index", "readme", "research", "timeline", "timelines", "topics", "archives", "articles", "conversations",
     "ytypes", "null", "none", "undefined", "con", "prn", "aux", "nul", "clock"}
    | {f"com{i}" for i in range(0, 10)} | {f"lpt{i}" for i in range(0, 10)} | {f"aux{i}" for i in range(1, 10)})

_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_YEAR_MIN, _YEAR_MAX = 1970, 2999


class ResearchPathError(ValueError):
    """An input that cannot make a research path. The message is a sentence for the person."""


# ------------------------------------------------------------------------------------------------- slugs

def check_slug(topic) -> str:
    """The topic, unchanged, when it is already a good slug; otherwise `ResearchPathError`."""
    if not isinstance(topic, str):
        raise ResearchPathError("the topic must be text")
    if topic == "" or not topic.strip():
        raise ResearchPathError("the topic is empty")
    if any(unicodedata.category(c) in ("Cf", "Cc") for c in topic):
        raise ResearchPathError("the topic has an invisible or direction-changing character")
    if "/" in topic or "\\" in topic or ".." in topic:
        raise ResearchPathError("a topic is one name: no slashes and no '..'")
    if topic.startswith("."):
        raise ResearchPathError("a topic cannot start with a dot")
    if topic != topic.lower():
        raise ResearchPathError("a topic is lower case")
    if not topic.isascii():
        raise ResearchPathError("a topic is ASCII letters, digits and hyphens")
    if len(topic) > MAX_SLUG:
        raise ResearchPathError(f"a topic is at most {MAX_SLUG} characters")
    if len(topic) < MIN_SLUG:
        raise ResearchPathError(f"a topic is at least {MIN_SLUG} characters")
    if not _SLUG.fullmatch(topic):
        raise ResearchPathError("a topic is letters, digits and hyphens, starting and ending with a letter or digit")
    if "--" in topic:
        raise ResearchPathError("a topic has no run of hyphens")
    if topic.isdigit():
        raise ResearchPathError("a topic cannot be only digits")
    if topic in RESERVED:
        raise ResearchPathError(f"'{topic}' is a reserved name")
    return topic


def topic_slug(words: str) -> str:
    """A person's words as a slug to SHOW them (accents folded, punctuation to hyphens, cut at 60). Refuses invisible or
    direction-changing characters and what no slug can come from; the result always passes `check_slug`."""
    if not isinstance(words, str):
        raise ResearchPathError("the topic must be text")
    if any(unicodedata.category(c) in ("Cf", "Cc") for c in words):
        raise ResearchPathError("the topic has an invisible or direction-changing character")
    ascii_ = unicodedata.normalize("NFKD", words).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", ascii_)).strip("-")
    s = s[:MAX_SLUG].strip("-")
    return check_slug(s)


# ------------------------------------------------------------------------------------------------- time (UTC)

def utc(when) -> _dt.datetime:
    """A moment as UTC. An aware datetime is CONVERTED to UTC. A naive datetime, a bare date and a string are refused: a naive
    time could be anyone's clock, and a leaf needs the time."""
    if not isinstance(when, _dt.datetime):
        raise ResearchPathError("a time is a datetime with a time zone")
    if when.tzinfo is None or when.utcoffset() is None:
        raise ResearchPathError("a time needs a time zone (a naive time could be on any clock)")
    when = when.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    if not _YEAR_MIN <= when.year <= _YEAR_MAX:
        raise ResearchPathError(f"the year must be {_YEAR_MIN} to {_YEAR_MAX}")
    return when


def _day(when) -> str:
    w = utc(when)
    return f"{w.year:04d}/{w.month:02d}/{w.day:02d}"


def _hhmm(when) -> str:
    w = utc(when)
    return f"{w.hour:02d}{w.minute:02d}"


# ------------------------------------------------------------------------------------------------- the three areas

def timeline_path(when, topic: str, existing: Iterable[str] = ()) -> str:
    """`/timeline/YYYY/MM/DD/<HHMM>-<topic>.yobj` (UTC). When that path is already taken (`existing`: the paths the caller
    has read from the folder), the next free `-2`, `-3`, … leaf: a second session never overwrites the first."""
    slug = check_slug(topic)
    taken = set(existing)
    base = f"/timeline/{_day(when)}/{_hhmm(when)}-{slug}"
    path, n = f"{base}.yobj", 1
    while path in taken:
        n += 1
        path = f"{base}-{n}.yobj"
    return path


def topic_page_path(topic: str) -> str:
    """`/topics/<first character>/<topic>.yobj`: the topic's page, superseded in place by later sessions."""
    slug = check_slug(topic)
    return f"/topics/{slug[0]}/{slug}.yobj"


#: two-label public suffixes the shard knows (the full list is not vendored: design [U]); anything else uses its last label
_MULTI_SUFFIX = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "co.nz", "org.nz", "ac.nz", "govt.nz",
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp", "co.in", "net.in", "org.in", "ac.in", "gov.in",
    "com.sg", "edu.sg", "gov.sg", "org.sg", "com.br", "org.br", "gov.br", "co.za", "org.za",
    "com.cn", "org.cn", "gov.cn", "edu.cn", "com.hk", "com.tw", "co.kr", "co.il", "com.mx", "com.tr", "com.my"})
_LOCAL_TAILS = (".local", ".localhost", ".localdomain", ".internal", ".lan", ".home", ".corp", ".intranet", ".test", ".invalid", ".arpa")
#: interim rule until a public-suffix list is vendored (design [U]): a two-letter country code under one of these is a two-label suffix
_SLD = frozenset({"com", "co", "net", "org", "ac", "edu", "gov", "k12"})
_IDNA_DEVIATION = "\u00df\u03c2\u200c\u200d"          # characters IDNA 2003 silently rewrites or drops: refused, not rewritten


def reverse_domain_shard(url: str) -> str:
    """`<suffix labels reversed>/<first 2 chars of the registrable label>/<registrable label>` for a public web URL: the shard
    under `/archives/`. No folder holds a dot. The subdomain is not in it. Refuses a URL that is not http(s), has credentials,
    names an IP address, `localhost` or an intranet name."""
    if not isinstance(url, str) or not url.strip():
        raise ResearchPathError("the address is empty")
    try:
        u = urlsplit(url.strip())
        host, user, pw = u.hostname, u.username, u.password
        u.port  # noqa: B018 - raises on a bad port
    except ValueError as e:
        raise ResearchPathError("that is not a web address") from e
    if u.scheme not in ("http", "https") or not host:
        raise ResearchPathError("only http and https web addresses are archived")
    if user is not None or pw is not None:
        raise ResearchPathError("an address with a user name or password is never archived")
    try:
        ipaddress.ip_address(host.strip("[]"))
        raise ResearchPathError("an address that is an IP number is never archived")
    except ValueError as e:
        if isinstance(e, ResearchPathError):
            raise
    host = host.lower().rstrip(".")
    if host.endswith(_LOCAL_TAILS) or "." not in host:     # `localhost` has no dot
        raise ResearchPathError("a local or intranet name is never archived")
    last = host.rsplit(".", 1)[1]
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", last):          # 127.1, 0177.0.0.1, 0x7f.0.0.1: an IP number in a short or odd form
        raise ResearchPathError("an address that is an IP number is never archived")
    if any(unicodedata.category(c) == "Cf" or c in _IDNA_DEVIATION for c in host):
        raise ResearchPathError("that host name has an invisible character or one that is written two ways; it is not archived")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise ResearchPathError("that host name cannot be written as ASCII") from e
    labels = host.split(".")
    if len(labels) >= 3 and labels[-1] == "us" and labels[-3] == "k12" and len(labels[-2]) == 2:
        take = 3                                            # x.k12.ca.us (a bare k12.ca.us is refused below)
    elif labels[-1] == "us" and len(labels[-2]) == 2:
        take = 2                                            # a state under .us: foo.ca.us (a bare ca.us is refused below)
    elif ".".join(labels[-2:]) in _MULTI_SUFFIX or (len(labels[-1]) == 2 and labels[-2] in _SLD):
        take = 2                                            # (a bare `ac.za` is refused below: it is a suffix, not a site)
    else:
        take = 1
    if len(labels) <= take:
        raise ResearchPathError("that is a suffix, not a site")
    suffix, reg = labels[-take:], labels[-take - 1]
    if not re.fullmatch(r"[a-z0-9-]+", reg) or not all(re.fullmatch(r"[a-z0-9-]+", s) for s in suffix):
        raise ResearchPathError("that host name has a character that cannot be a folder")
    return "/".join(list(reversed(suffix)) + [reg[:2], reg])


def archive_dir(url: str, when, title: str = "") -> str:
    """`/archives/<shard>/YYYY/MM/DD/<HHMM>-<slug>-<6hex>/`: one folder per capture. The 6 hex are the SHA-256 of the final URL
    as given, so the same URL on the same minute is the same folder (a re-capture supersedes in place)."""
    shard = reverse_domain_shard(url)
    try:
        slug = topic_slug(title) if title and title.strip() else "page"
    except ResearchPathError:
        slug = "page"
    h = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:6]
    return f"/archives/{shard}/{_day(when)}/{_hhmm(when)}-{slug}-{h}/"


def date_of(path: str) -> Optional[tuple]:
    """`(YYYY, MM, DD)` as strings when `path` sits under a real UTC date shard `…/YYYY/MM/DD/…`; None otherwise (the listing
    page shows such an item as unsorted)."""
    m = re.search(r"/([0-9]{4})/([0-9]{2})/([0-9]{2})(?:/|$)", path if path.startswith("/") else "/" + path)
    if not m:
        return None
    try:
        _dt.date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None
    return m[1], m[2], m[3]
