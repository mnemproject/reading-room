"""The agent wizard: an ordered list of conversations, each with a prompt the person accepts, edits or skips.

THE ROOM CALLS NO MODEL. It keeps the list and says which prompt is next; the person's own Claude session reads that
prompt, works on it and reports back. Accepting a prompt starts a conversation. It never approves a chain write, a push
or a request: those keep their own confirmation, and nothing in this module can reach one.

WHERE PROMPT TEXT COMES FROM. Two places only: a definition shipped with the room (`readingroom/data/wizards/<id>.v<n>.json`)
and the person's own edit. A run file never holds the shipped prompt. It names the definition by id, version and digest,
and the text is read from the package each time; an accepted text is held to the digest that was accepted. So a run stays on the version it began with, and a definition that is
missing or changed stops the run with a sentence. A chat's outcome text is kept apart and is never offered as a prompt.
Shipped versions are therefore never edited or deleted: a change is a new file with the next version.

STATES of a conversation:

    waiting   something it rests on (its `needs`, and theirs) is not done or skipped yet
    offered   the person may accept, edit or skip it
    accepted  the person said yes; a chat may claim it
    working   one chat holds it (the claim)
    done      the chat reported an outcome
    skipped   the person passed over it (this counts as settled for the ones that need it)

WHAT IS REALLY SO. A service may be given `seen`, which looks at the real state: `{conversation: True | False | None}`. True is
done, whoever did it. False is not done, whatever a chat reported: it is offered again, and a chat cannot report it done.
None (or no `seen`) means nobody can tell, and the stored decision stands.

`waiting` and `offered` are worked out from `needs`; only a decision is stored. A claim is a random token that only the
chat that made it was given. It goes stale after `STALE_SECONDS` without a sign of life; then any chat may release it.

WHAT THIS CANNOT DO: nothing on localhost tells a dishonest local program from the person's browser (the same limit as
the inbox processors, docs/agent-inbox-processors-design.md §5). The person's acts need a click from the room's own page
(`wizards_api`) and the digest of the text shown; the skill tells the chat never to make them.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlsplit

from .room_env import PromptRefused, assert_link_clean, assert_prompt_clean

DEFINITIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "wizards")

MAX_CONVERSATIONS = 30
MAX_TITLE = 120
MAX_LINE = 600            # why, done_when, blurb
MAX_PROMPT = 8000
MAX_OUTCOME = 1000
MAX_LINKS = 10
MAX_LINK_TITLE = 200
LOCK_WAIT = 10.0          # seconds to wait for another room process on this data folder
MAX_EARLIER = 20          # earlier outcomes kept when a conversation is reopened
STALE_SECONDS = 2 * 60 * 60

_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
_FILE = re.compile(r"([a-z0-9][a-z0-9-]{0,47})\.v([1-9][0-9]{0,3})\.json")
_RUN = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
#: an archive or identity folder: any letters, as `session._IDENT_RE` allows; no separator, and never a leading dot
_FOLDER = re.compile(r"\w[\w.-]*")
_GENESIS = re.compile(r"(?:metarium://|/metarium/)(0x[0-9a-f]{64})(?=/|$)")
#: a document's own id, only where Google puts it in the address
_GID = r"(?![0-9a-fA-F]+(?:[/?#&]|$))([A-Za-z0-9_-]{20,100})(?=[/?#&]|$)"
_GDOC = re.compile(r"https://(?:docs|drive)\.google\.com/(?:(?:a/[\w.-]+/)?[a-z]+/(?:u/[0-9]/)?(?:d|folders)/(?:e/)?|"
                   r"(?:open|uc)\?(?:[a-z]+=[\w-]+&)?id=)" + _GID)
_COMMIT = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:commit|tree|blob)/([0-9a-f]{40})(?=[/?#]|$)")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
#: characters that show nothing, or show as a blank. Kept: U+200C and U+200D (Tamil, emoji), U+FE0E and U+FE0F (emoji)
_HIDDEN = re.compile("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b\u200e\u200f\u2028\u2029\u202a-\u202e"
                     "\u2060-\u206f\u2800\u3164\ufe00-\ufe0d\ufeff\uffa0\ufff0-\ufffb\ud800-\udfff\U0001d173-\U0001d17a"
                     "\U000e0000-\U000e0fff]")
_STORED = ("accepted", "working", "done", "skipped")
SETTLED = ("done", "skipped")


class WizardError(ValueError):
    """Refused, with a sentence for the person or the chat."""


class WizardNotFound(WizardError):
    """No such wizard, run or conversation here."""


class WizardConflict(WizardError):
    """The conversation is not in a state that allows this, or it changed since it was shown."""


# ------------------------------------------------------------------------------------------------- text
def _text(v: Any, what: str, most: int, *, lines: bool = False) -> str:
    """A trimmed string of 1..most characters with no control characters (new lines and tabs only where `lines`)."""
    if not isinstance(v, str):
        raise WizardError(f"{what} must be text")
    s = v.replace("\r\n", "\n").strip()
    if not s:
        raise WizardError(f"{what} is empty")
    if len(s) > most:
        raise WizardError(f"{what} is longer than {most:,} characters")
    for c in s:
        # controls, and the marks that make text read in another order than it is written (what is accepted is what is seen)
        if (ord(c) < 32 and not (lines and c in "\n\t")) or 127 <= ord(c) < 160 or _HIDDEN.match(c):
            raise WizardError(f"{what} holds a hidden or control character")
    return s


def _clean(s: str, what: str, allow: tuple = ()) -> str:
    """`s`, refused when it carries something shaped like a key or a password."""
    try:
        return assert_prompt_clean(s, allow=allow)
    except PromptRefused as e:
        raise WizardError(f"{what} was not kept: {str(e).replace(', so it was not made', '')}") from None


def _sha(v: Any) -> str:
    return hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


# ------------------------------------------------------------------------------------------------- definitions
_WIZARD_KEYS = {"id", "title", "version", "about", "conversations"}
_CONV_KEYS = {"id", "title", "why", "prompt", "needs", "done_when"}


def check_definition(d: Any) -> dict:
    """The definition, checked; WizardError names the first problem. Unknown keys are refused at both levels. `needs` may
    name EARLIER conversations only, so the list order is always a possible order and there can be no loop."""
    if not isinstance(d, dict) or set(d) != _WIZARD_KEYS:
        raise WizardError(f"a wizard has exactly these fields: {', '.join(sorted(_WIZARD_KEYS))}")
    if not isinstance(d["id"], str) or not _ID.fullmatch(d["id"]):
        raise WizardError("the wizard id is lower case letters, digits and dashes")
    if type(d["version"]) is not int or not 1 <= d["version"] <= 9999:
        raise WizardError("the version is a whole number from 1")
    _text(d["title"], "the wizard title", MAX_TITLE)
    _text(d["about"], "the wizard's about line", MAX_LINE)
    convs = d["conversations"]
    if not isinstance(convs, list) or not 1 <= len(convs) <= MAX_CONVERSATIONS:
        raise WizardError(f"a wizard has 1 to {MAX_CONVERSATIONS} conversations")
    seen: list = []
    for c in convs:
        if not isinstance(c, dict) or set(c) != _CONV_KEYS:
            raise WizardError(f"a conversation has exactly these fields: {', '.join(sorted(_CONV_KEYS))}")
        cid = c["id"]
        if not isinstance(cid, str) or not _ID.fullmatch(cid):
            raise WizardError("a conversation id is lower case letters, digits and dashes")
        if cid in seen:
            raise WizardError(f"two conversations are called {cid}")
        _text(c["title"], f"{cid}: the title", MAX_TITLE)
        _text(c["why"], f"{cid}: why", MAX_LINE)
        _text(c["done_when"], f"{cid}: done_when", MAX_LINE)
        _clean(_text(c["prompt"], f"{cid}: the prompt", MAX_PROMPT, lines=True), f"{cid}: the prompt")
        for name in _PLACEHOLDER.findall(c["prompt"]):
            if name != "archive":
                raise WizardError(f"{cid}: the prompt names {{{name}}}; only {{archive}} is filled in")
        needs = c["needs"]
        if not isinstance(needs, list) or any(not isinstance(n, str) for n in needs) or len(set(needs)) != len(needs):
            raise WizardError(f"{cid}: needs is a list of conversation ids, each once")
        for n in needs:
            if n not in seen:
                raise WizardError(f"{cid}: needs {n}, which is not an earlier conversation")
        seen.append(cid)
    return d


def load_definitions(folder: str = DEFINITIONS) -> dict:
    """{(id, version): definition}. Every file must pass: these ship with the room, so a bad one is a bug to see at once."""
    out: dict = {}
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json"):
            continue
        m = _FILE.fullmatch(name)
        try:
            if not m:
                raise WizardError("the file name is <id>.v<version>.json")
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                d = check_definition(json.load(f))
            if (d["id"], d["version"]) != (m.group(1), int(m.group(2))):
                raise WizardError("the id and version inside do not match the file name")
        except ValueError as e:                        # WizardError and a JSON error are both ValueErrors
            raise WizardError(f"wizard definition {name}: {e}") from None
        out[(d["id"], d["version"])] = d
    return out


# ------------------------------------------------------------------------------------------------- links and names
def _public_ids(url: str) -> tuple:
    """The long strings a link holds for good reason: the chain's genesis where a metarium link names it, a git commit, a
    Google document's id. Only in those places; anywhere else a long encoded string is taken for a key."""
    return tuple(m.group(1) for m in (_GENESIS.match(url), _COMMIT.match(url), _GDOC.match(url)) if m)


def _link_shape(v: Any) -> dict:
    """{title, url}: https, http, metarium://, or a page of this room (`/n/acme`). Nothing a browser would run. This is what
    a stored link must be; `_link` also looks for keys, which is done once, when it is reported, and never on a read."""
    if isinstance(v, str):
        v = {"url": v}
    if not isinstance(v, dict) or not set(v) <= {"title", "url"} or "url" not in v:
        raise WizardError("a link is {title, url}")
    url = _text(v["url"], "a link's url", 2000)
    if any(c.isspace() for c in url) or "\\" in url:
        raise WizardError("a link's url has no spaces or backslashes")
    where = "a page of this room"
    if not (url.startswith("/") and not url.startswith("//")):
        try:
            p = urlsplit(url)
            ok = p.scheme in ("http", "https", "metarium") and bool(p.netloc) and "@" not in p.netloc
        except ValueError:
            ok = False
        if not ok:
            raise WizardError("a link is http(s)://, metarium:// or a page of this room starting with /")
        url = p.scheme + url[len(p.scheme):]                   # HTTPS:// is https://
        where = f"{p.scheme}://{p.netloc}"
    # a title is never cut: half of an allowed genesis reads as a key, and a cut can end in a space
    title = v.get("title") or (url if len(url) <= MAX_LINK_TITLE else where if len(where) <= MAX_LINK_TITLE else "link")
    return {"title": _text(title, "a link's title", MAX_LINK_TITLE), "url": url}


def _link(v: Any) -> dict:
    """A link as reported: its shape, and nothing in it that looks like a key."""
    li = _link_shape(v)
    ids = _public_ids(li["url"])
    try:
        assert_link_clean(li["url"], allow=ids)
    except PromptRefused as e:
        raise WizardError(f"a link's url was not kept: {str(e).replace(', so it was not made', '')}") from None
    if not li["url"].startswith(li["title"]):                 # a title taken from the url has just been checked
        _clean(li["title"], "a link's title", ids)
    return li


def _good_links(links: list) -> list:
    """The stored links that are still links. One bad one is left out; it never costs the run."""
    out = []
    for li in links:
        try:
            if isinstance(li, dict) and _link_shape(li) == li:
                out.append(li)
        except WizardError:
            pass
    return out


def real_archive_name(join: Any, archive: str) -> str:
    """The name of the archive's own folder. A disk that ignores case (macOS, Windows) opens `acme` for `Acme`; both must
    lead to one list of runs."""
    mine = join.archive_dir(archive)
    try:
        names = os.listdir(os.path.dirname(mine))
        if archive in names:
            return archive
    except OSError:
        return archive
    for n in names:
        try:
            if os.path.samefile(os.path.join(os.path.dirname(mine), n), mine):
                return n
        except OSError:                                       # a dangling link beside it, or no such archive
            continue
    return archive


def _patient(fn: Callable[[], Any]) -> Any:
    """Windows refuses to replace a file while it is being read, and to open one while it is replaced: try again for a
    moment. Elsewhere a refusal is a refusal."""
    for _ in range(50 if os.name == "nt" else 0):
        try:
            return fn()
        except PermissionError:
            time.sleep(0.02)
    return fn()


_BUSY = "nothing changed: another room on this machine is busy with these runs. Try again"


@contextmanager
def _file_lock(path: str, wait: float) -> Iterator[None]:
    """One room process at a time on this folder. The system frees it when its holder ends, however it ends."""
    f = open(path, "a+b")
    try:
        try:
            import fcntl
        except ImportError:                                   # Windows: lock the first byte (it need not exist)
            import msvcrt

            def take() -> None:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

            def free() -> None:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            def take() -> None:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def free() -> None:
                fcntl.flock(f, fcntl.LOCK_UN)
        until = time.monotonic() + wait
        while True:
            try:
                take()
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                    raise
                if time.monotonic() >= until:
                    raise WizardConflict(_BUSY) from None
                time.sleep(0.01)
        try:
            yield
        finally:
            free()
    finally:
        f.close()


def _folder(name: Any, what: str) -> str:
    if not isinstance(name, str) or not _FOLDER.fullmatch(name) or ".." in name:
        raise WizardNotFound(f"not {what}")
    return name


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------------------------------------- the service
class WizardService:
    """Runs of the shipped wizards, one JSON file each at `<root>/<archive>/<identity>/<run>.json`.

    `identity(archive)` is the acting identity (it raises for an archive this room does not hold). Every
    read-change-write holds one lock in this process and one on a file in `root`, so a claim is given once even when two
    room processes share the data folder. A read needs neither: a run file is replaced whole."""

    def __init__(self, root: str, identity: Callable[[str], Optional[str]], *, definitions: Optional[dict] = None,
                 now: Callable[[], float] = time.time, stale_seconds: int = STALE_SECONDS,
                 real_name: Callable[[str], str] = lambda archive: archive,
                 seen: Callable[[str], dict] = lambda archive: {}, must_see: bool = False) -> None:
        self.root = os.path.abspath(root)
        self.definitions = load_definitions() if definitions is None else definitions
        self._identity = identity
        self._real_name = real_name
        self._seen = seen
        self._must_see = must_see                           # a chat's `done` needs True from `seen`, not only no False
        self._now = now
        self._stale = stale_seconds
        self._lock = threading.Lock()

    # ---- definitions
    def _latest(self, wizard: str) -> dict:
        versions = [v for (i, v) in self.definitions if i == wizard]
        if not versions:
            raise WizardNotFound("this room has no wizard by that name")
        return self.definitions[(wizard, max(versions))]

    def _definition(self, run: dict) -> dict:
        d = self.definitions.get((run["wizard"], run["version"]))
        if d is None:
            raise WizardConflict(f"this run began on version {run['version']} of {run['wizard']}, which this room does not "
                                 "have. Update the room to go on with it.")
        if _sha(d) != run["definition"]:
            raise WizardConflict(f"version {run['version']} of {run['wizard']} is not the text this run began with, "
                                 "so nothing from it is offered.")
        return d

    # ---- files
    @contextmanager
    def _writing(self) -> Iterator[None]:
        until = time.monotonic() + LOCK_WAIT                      # one wait for both locks, so writers in a queue do not add up
        if not self._lock.acquire(timeout=LOCK_WAIT):
            raise WizardConflict(_BUSY)
        try:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            with _file_lock(os.path.join(self.root, ".lock"), until - time.monotonic()):
                yield
        except OSError as e:
            raise WizardConflict(f"nothing changed: the runs on this machine could not be opened ({e.strerror})") from None
        finally:
            self._lock.release()

    def _dir(self, archive: str) -> str:
        """The folder of this archive's runs for the acting identity. The identity is asked for by the name the request
        used (a request may name one for just that archive); the folder is always the archive's own name."""
        ident = self._identity(archive)
        if not ident:
            raise WizardConflict("this room does not hold that archive, or no identity is chosen in it")
        return os.path.join(self.root, _folder(self._real_name(archive), "an archive name"), _folder(ident, "an identity name"))

    def _read(self, folder: str, run_id: str) -> dict:
        if not isinstance(run_id, str) or not _RUN.fullmatch(run_id):
            raise WizardNotFound("no such run")
        path = os.path.join(folder, run_id + ".json")
        if os.path.islink(path) or not os.path.isfile(path):
            raise WizardNotFound("no such run for this archive and identity")
        try:
            with _patient(lambda: open(path, encoding="utf-8")) as f:
                run = json.load(f)
            self._check_run(run, run_id, os.path.basename(os.path.dirname(folder)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise WizardConflict(f"the file of run {run_id} cannot be read, so nothing from it is offered") from None
        return run

    @staticmethod
    def _check_run(run: Any, run_id: str, archive: str) -> None:
        """A run file is read back strictly. A bad one offers nothing: a guess here would be a guess at what was accepted.
        Only a bad LINK is left out instead, since it is never part of a prompt. No key check runs here: what was saved
        stays readable when that check grows stricter."""
        ok = (isinstance(run, dict) and run["id"] == run_id and _ID.fullmatch(run["wizard"])
              and type(run["version"]) is int and isinstance(run["definition"], str)
              and run["archive"] == archive                     # it is written into the prompts, so never taken on trust
              and _TIME.fullmatch(run["started_at"]) and isinstance(run["conversations"], dict))
        if not ok:
            raise WizardError("bad run")
        for c in run["conversations"].values():
            st = c.get("state")
            if st not in (None, *_STORED):
                raise WizardError("bad state")
            if "edited" in c:
                _text(c["edited"], "the edited prompt", MAX_PROMPT, lines=True)
            if st in ("accepted", "working") and not isinstance(c["accepted"], str):
                raise WizardError("bad acceptance")
            if st == "working":
                k = c["claim"]
                _text(k["session"], "the session name", 80)
                if not isinstance(k["token"], str) or not all(
                        type(k[f]) in (int, float) and math.isfinite(k[f]) and 0 <= k[f] < 2 ** 33 for f in ("since", "seen")):
                    raise WizardError("bad claim")
            if not isinstance(c.get("earlier", []), list):
                raise WizardError("bad result")
            for o in ([c["result"]] if st == "done" else []) + c.get("earlier", []):
                _text(o["outcome"], "an outcome", MAX_OUTCOME, lines=True)
                _text(o["session"], "the session name", 80)
                if not _TIME.fullmatch(o["at"]) or not isinstance(o["links"], list):
                    raise WizardError("bad result")
                o["links"] = _good_links(o["links"])

    def _write(self, folder: str, run: dict, seen: Optional[dict] = None) -> None:
        # what is about to be saved is read back first, exactly as a later read would: an unreadable file is never made
        text = json.dumps(run, sort_keys=True, indent=1)
        try:
            back = json.loads(text)
            self._check_run(back, run["id"], os.path.basename(os.path.dirname(folder)))
            self._view(back, seen)
            if back != run:
                raise WizardError("it would not read back the same")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise WizardConflict(f"nothing changed: the run could not be read back after this ({e})") from None
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                _patient(lambda: os.replace(tmp, os.path.join(folder, run["id"] + ".json")))
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as e:
            raise WizardConflict(f"nothing changed: the run could not be saved on this machine ({e.strerror})") from None

    def _run_ids(self, folder: str) -> list:
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            return []
        except OSError as e:
            raise WizardConflict(f"the runs on this machine could not be read ({e.strerror})") from None
        return sorted((n[:-5] for n in names if n.endswith(".json") and _RUN.fullmatch(n[:-5])), reverse=True)

    # ---- the view
    @staticmethod
    def _kept_state(cid: str, run: dict, seen: dict) -> Optional[str]:
        """The stored decision, put right by what is really so. A chat that holds a claim keeps it until it reports."""
        got = run["conversations"].get(cid, {}).get("state")
        if got == "working" or seen.get(cid) is None:
            return got
        return "done" if seen[cid] else None if got == "done" else got

    def _open_ids(self, d: dict, run: dict, seen: dict) -> set:
        """The conversations nothing may rest on yet: not settled, or resting on one that is not."""
        out: set = set()
        for c in d["conversations"]:                          # needs name earlier ones only, so one pass is enough
            if self._kept_state(c["id"], run, seen) not in SETTLED or out & set(c["needs"]):
                out.add(c["id"])
        return out

    def _state(self, conv: dict, run: dict, d: dict, seen: dict) -> str:
        got = self._kept_state(conv["id"], run, seen)
        return got or ("waiting" if self._open_ids(d, run, seen) & set(conv["needs"]) else "offered")

    @staticmethod
    def _shelve(kept: dict) -> None:
        """An outcome that no longer holds is kept, as an earlier one."""
        if "result" in kept:
            kept["earlier"] = (kept.get("earlier", []) + [kept.pop("result")])[-MAX_EARLIER:]

    @staticmethod
    def _shipped_prompt(conv: dict, run: dict) -> str:
        return conv["prompt"].replace("{archive}", run["archive"]).strip()

    def _prompt(self, conv: dict, run: dict) -> str:
        return run["conversations"].get(conv["id"], {}).get("edited") or self._shipped_prompt(conv, run)

    @staticmethod
    def prompt_digest(run_id: str, conv_id: str, prompt: str) -> str:
        """Names one exact prompt text of one conversation of one run: what an acceptance is given for."""
        return _sha([run_id, conv_id, prompt])

    def _view(self, run: dict, seen: Optional[dict] = None) -> dict:
        d = self._definition(run)
        seen = self._seen(run["archive"]) if seen is None else seen
        rows = []
        for conv in d["conversations"]:
            kept = run["conversations"].get(conv["id"], {})
            state = self._state(conv, run, d, seen)
            result = kept.get("result")                       # none when it is done and no chat reported it
            prompt = self._prompt(conv, run)
            digest = self.prompt_digest(run["id"], conv["id"], prompt)
            if state in ("accepted", "working") and kept["accepted"] != digest:
                raise WizardConflict(f"the prompt of “{conv['title']}” is not the text that was accepted, so nothing from "
                                     "this run is offered")
            row = {"id": conv["id"], "title": conv["title"], "why": conv["why"], "done_when": conv["done_when"],
                   "needs": list(conv["needs"]), "state": state, "prompt": prompt,
                   "original_prompt": self._shipped_prompt(conv, run), "edited": "edited" in kept,
                   "digest": digest, "result": self._shown_result(result) if result and state == "done" else None,
                   "earlier": [self._shown_result(o) for o in kept.get("earlier", [])
                               + ([result] if result and state != "done" else [])]}
            if state == "working":
                k = kept["claim"]                                     # never the token: only the chat that claimed holds it
                row["claim"] = {"session": k["session"], "since": _iso(k["since"]), "seen": _iso(k["seen"]),
                                "stale": self._is_stale(k)}
            rows.append(row)
        latest = self._latest(d["id"])["version"]
        return {"id": run["id"], "archive": run["archive"], "wizard": d["id"], "title": d["title"], "about": d["about"],
                "version": d["version"], "newer_version": latest if latest > d["version"] else None,
                "started_at": run["started_at"], "finished": all(r["state"] in SETTLED for r in rows),
                "conversations": rows}

    @staticmethod
    def _shown_result(o: dict) -> dict:
        return {k: o[k] for k in ("outcome", "links", "session", "at")}

    def _is_stale(self, claim: dict) -> bool:
        return self._now() - claim["seen"] > self._stale

    # ---- reads
    def wizards(self, archive: str) -> dict:
        """The wizards this room has (latest version of each) with this identity's runs of them, newest first, and
        `problems`: the runs that cannot be read, with the reason."""
        runs = self.runs(archive)
        out = []
        for wid in sorted({i for i, _ in self.definitions}):
            d = self._latest(wid)
            out.append({"id": wid, "title": d["title"], "about": d["about"], "version": d["version"],
                        "conversations": [{"id": c["id"], "title": c["title"], "why": c["why"]} for c in d["conversations"]],
                        "runs": [r for r in runs if r["wizard"] == wid and "problem" not in r]})
        return {"wizards": out, "problems": [r for r in runs if "problem" in r]}

    def runs(self, archive: str) -> list:
        """One line per run, newest first. A run that cannot be read is listed with the reason, never hidden."""
        out = []
        folder = self._dir(archive)
        for rid in self._run_ids(folder):
            wizard = None
            try:
                run = self._read(folder, rid)
                wizard = run["wizard"]
                v = self._view(run)
            except WizardError as e:
                out.append({"id": rid, "wizard": wizard, "problem": str(e)})
                continue
            settled = sum(c["state"] in SETTLED for c in v["conversations"])
            out.append({"id": rid, "wizard": wizard, "title": v["title"], "version": v["version"],
                        "started_at": v["started_at"], "finished": v["finished"], "settled": settled,
                        "total": len(v["conversations"])})
        return out

    def run(self, archive: str, run_id: str) -> dict:
        return self._view(self._read(self._dir(archive), run_id))

    def next(self, archive: str, run_id: Optional[str] = None) -> dict:
        """What a chat should work on: the first ACCEPTED conversation, newest run first, or None. `accepted` names the
        other accepted ones (one that waits for a reply must not hide them), `offered` and `working` say what the person
        and other chats have. The outcomes of the ones before it travel apart, as `notes`: never a prompt."""
        out: dict = {"next": None, "accepted": [], "offered": [], "working": [], "problems": []}
        folder = self._dir(archive)
        for rid in [run_id] if run_id else self._run_ids(folder):
            try:
                v = self._view(self._read(folder, rid))
            except WizardError as e:
                if run_id:
                    raise
                out["problems"].append({"run": rid, "problem": str(e)})
                continue
            for c in v["conversations"]:
                if c["state"] == "accepted" and out["next"] is None:
                    out["next"] = self._task(v, c)
                elif c["state"] in ("accepted", "offered", "working"):
                    out[c["state"]].append({"run": rid, "wizard": v["wizard"], "conversation": c["id"], "title": c["title"],
                                            **({"claim": c["claim"]} if c["state"] == "working" else {})})
        return out

    @staticmethod
    def _task(v: dict, c: dict) -> dict:
        return {"run": v["id"], "wizard": v["wizard"], "wizard_title": v["title"], "conversation": c["id"],
                "title": c["title"], "prompt": c["prompt"], "edited": c["edited"], "digest": c["digest"],
                "done_when": c["done_when"],
                "notes": [{"conversation": o["id"], "title": o["title"], **o["result"]}
                          for o in v["conversations"] if o["result"]]}

    # ---- a change
    def _change(self, archive: str, run_id: str, conv_id: str, fn: Callable) -> Any:
        """Read, change one conversation, write, all under the lock. `fn(conv, kept, state, run, definition)`."""
        seen = self._seen(os.path.basename(os.path.dirname(self._dir(archive))))     # looked at before the lock: it may be slow
        with self._writing():
            folder = self._dir(archive)
            run = self._read(folder, run_id)
            d = self._definition(run)
            self._view(run, seen)                             # a run that cannot be shown is not changed either
            conv = next((c for c in d["conversations"] if c["id"] == conv_id), None)
            if conv is None:
                raise WizardNotFound("this wizard has no such conversation")
            kept = run["conversations"].setdefault(conv_id, {})
            state = self._state(conv, run, d, seen)
            if kept.get("state") == "done" and state != "done":
                kept.pop("state")
                self._shelve(kept)
            extra = fn(conv, kept, state, run, d)
            self._write(folder, run, seen)
            return {**(extra or {}), "run": self._view(run, seen)}

    def _shown(self, conv: dict, run: dict, digest: Any) -> None:
        if digest != self.prompt_digest(run["id"], conv["id"], self._prompt(conv, run)):
            raise WizardConflict("the prompt changed since it was shown: read it again first")

    def start(self, archive: str, wizard: str) -> dict:
        """A run of the latest version, or the unfinished one there already is (`existing`). It accepts nothing."""
        with self._writing():
            folder = self._dir(archive)
            d = self._latest(wizard)
            for rid in self._run_ids(folder):
                try:
                    v = self._view(self._read(folder, rid))
                except WizardError:
                    continue
                if v["wizard"] == wizard and not v["finished"]:
                    return {"existing": True, "run": v}
            t = self._now()
            rid = datetime.fromtimestamp(t, timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
            run = {"id": rid, "wizard": d["id"], "version": d["version"], "definition": _sha(d),
                   "archive": os.path.basename(os.path.dirname(folder)),
                   "started_at": _iso(t), "conversations": {}}
            self._write(folder, run)
            return {"existing": False, "run": self._view(run)}

    # ---- the person's acts (the routes ask for their click)
    def accept(self, archive: str, run_id: str, conv_id: str, digest: Any) -> dict:
        def go(conv, kept, state, run, d):
            if state != "offered":
                raise WizardConflict(f"“{conv['title']}” is {state}, so it cannot be accepted now")
            self._shown(conv, run, digest)
            kept.update(state="accepted", accepted=digest)
        return self._change(archive, run_id, conv_id, go)

    def edit(self, archive: str, run_id: str, conv_id: str, prompt: Any, digest: Any) -> dict:
        """The person's own text for this conversation, kept beside the original; None goes back to the original. It is
        not an acceptance: an accepted one is offered again, with the new text."""
        text = None if prompt is None else _clean(_text(prompt, "the prompt", MAX_PROMPT, lines=True), "your prompt")

        def go(conv, kept, state, run, d):
            if state not in ("waiting", "offered", "accepted"):
                raise WizardConflict(f"“{conv['title']}” is {state}: "
                                     + ("take it back" if state == "working" else "reopen it") + " to change its prompt")
            self._shown(conv, run, digest)                    # never over an edit made in another tab
            if text is None or text == self._shipped_prompt(conv, run):
                kept.pop("edited", None)
            else:
                kept["edited"] = text
            kept.pop("state", None)
            kept.pop("accepted", None)
        return self._change(archive, run_id, conv_id, go)

    def skip(self, archive: str, run_id: str, conv_id: str) -> dict:
        def go(conv, kept, state, run, d):
            if state not in ("waiting", "offered", "accepted"):
                raise WizardConflict(f"“{conv['title']}” is {state}, so it cannot be skipped")
            kept["state"] = "skipped"
            kept.pop("accepted", None)
        return self._change(archive, run_id, conv_id, go)

    def reopen(self, archive: str, run_id: str, conv_id: str) -> dict:
        """Offer it again. A chat that held it loses its claim. A later conversation that needs this one and was accepted
        but not begun is offered again too, since its acceptance was given on what this one had settled; one being
        worked on must end first. Outcomes already reported are kept."""
        def go(conv, kept, state, run, d):
            if state not in _STORED:
                raise WizardConflict(f"“{conv['title']}” is already open")
            if state == "done" and kept.get("state") != "done":
                raise WizardConflict(f"“{conv['title']}” is really done, so there is nothing to reopen")
            after = {conv_id}
            for c in d["conversations"]:                     # needs name earlier ones only, so one pass finds them all
                if after & set(c["needs"]):
                    after.add(c["id"])
            for c in d["conversations"]:
                if c["id"] != conv_id and c["id"] in after:
                    k = run["conversations"].get(c["id"], {})
                    if k.get("state") == "working":
                        raise WizardConflict(f"“{c['title']}” is being worked on and needs this one: finish it or take it back first")
                    if k.get("state") == "accepted":
                        k.pop("state")
                        k.pop("accepted")
            self._shelve(kept)
            kept.pop("claim", None)
            kept.pop("accepted", None)
            kept.pop("state")
        return self._change(archive, run_id, conv_id, go)

    def take_back(self, archive: str, run_id: str, conv_id: str) -> dict:
        """The person frees a claim, stale or not. The acceptance stands: another chat may claim it."""
        def go(conv, kept, state, run, d):
            if state != "working":
                raise WizardConflict(f"no chat is working on “{conv['title']}”")
            kept.pop("claim")
            kept["state"] = "accepted"
        return self._change(archive, run_id, conv_id, go)

    def start_over(self, archive: str, run_id: str) -> dict:
        """Every decision of the run is put back at once: yeses, skips, claims and what was called done. Outcomes are kept as earlier ones."""
        with self._writing():
            folder = self._dir(archive)
            run = self._read(folder, run_id)
            for kept in run["conversations"].values():
                self._shelve(kept)
                for k in ("state", "accepted", "claim"):
                    kept.pop(k, None)
            self._write(folder, run)
            return {"run": self._view(run)}

    def person_did(self, archive: str, run_id: str, conv_id: str, words: str) -> dict:
        """The person says they did it, where the room cannot look for itself. `words` is the room's own sentence."""
        def go(conv, kept, state, run, d):
            if state not in ("offered", "accepted", "working"):
                raise WizardConflict(f"“{conv['title']}” is {state}")
            kept.pop("accepted", None)
            kept.pop("claim", None)                          # a chat that helped has nothing left to report
            kept.update(state="done", result={"outcome": words, "links": [], "session": "you", "at": _iso(self._now())})
        return self._change(archive, run_id, conv_id, go)

    # ---- the chat's acts
    def claim(self, archive: str, run_id: str, conv_id: str, session: Any) -> dict:
        """Take an accepted conversation. The answer holds the prompt to work from and the token that proves the claim."""
        who = _clean(_text(session, "the session name", 80), "the session name")
        token = secrets.token_hex(12)

        def go(conv, kept, state, run, d):
            if state == "working":
                k = kept["claim"]
                raise WizardConflict(f"“{conv['title']}” is already being worked on by {k['session']}"
                                     + (", but its claim is stale: release it first" if self._is_stale(k) else ""))
            if state != "accepted":
                raise WizardConflict(f"“{conv['title']}” is {state}: only a prompt the person has accepted can be claimed")
            t = self._now()
            kept["state"] = "working"
            kept["claim"] = {"token": token, "session": who, "since": t, "seen": t}
        out = self._change(archive, run_id, conv_id, go)
        c = next(x for x in out["run"]["conversations"] if x["id"] == conv_id)
        return {"claim": token, "stale_after_seconds": self._stale, "task": self._task(out["run"], c)}

    def _held(self, conv: dict, kept: dict, state: str, token: Any) -> dict:
        if state != "working" or not isinstance(token, str) \
                or not secrets.compare_digest(kept["claim"]["token"].encode(), token.encode("utf-8", "replace")):
            raise WizardConflict(f"you do not hold “{conv['title']}”: it was released, reopened or finished. "
                                 "Stop work on it and read the run again")
        return kept["claim"]

    def alive(self, archive: str, run_id: str, conv_id: str, token: Any) -> dict:
        """The chat is still on it: the claim's clock starts again."""
        def go(conv, kept, state, run, d):
            self._held(conv, kept, state, token)["seen"] = self._now()
        return self._change(archive, run_id, conv_id, go)

    def release(self, archive: str, run_id: str, conv_id: str, token: Any = None) -> dict:
        """The holder gives it back, or any chat frees a STALE claim. It is accepted again, not offered."""
        def go(conv, kept, state, run, d):
            if state == "working" and token is None:
                if not self._is_stale(kept["claim"]):
                    raise WizardConflict(f"{kept['claim']['session']} is still working on “{conv['title']}”: only they or "
                                         "the person can release it")
            else:
                self._held(conv, kept, state, token)
            kept.pop("claim")
            kept["state"] = "accepted"
        return self._change(archive, run_id, conv_id, go)

    def done(self, archive: str, run_id: str, conv_id: str, token: Any, outcome: Any, links: Any = None) -> dict:
        """The chat's report: a short outcome and links. It is shown as the chat's words and is never a prompt."""
        text = _clean(_text(outcome, "the outcome", MAX_OUTCOME, lines=True), "the outcome")
        if links is not None and not isinstance(links, list):
            raise WizardError("links is a list")
        if len(links or []) > MAX_LINKS:
            raise WizardError(f"at most {MAX_LINKS} links")
        kept_links = [_link(x) for x in links or []]

        really = self._seen(os.path.basename(os.path.dirname(self._dir(archive)))).get(conv_id)

        def go(conv, kept, state, run, d):
            k = self._held(conv, kept, state, token)
            if really is False:
                raise WizardConflict(f"the room looked, and “{conv['title']}” is not done yet. Go on with it, or release it")
            if self._must_see and really is not True:
                raise WizardConflict(f"the room could not look whether “{conv['title']}” is done. Try again later, or release it")
            kept["result"] = {"outcome": text, "links": kept_links, "session": k["session"], "at": _iso(self._now())}
            kept.pop("claim")
            kept.pop("accepted")
            kept["state"] = "done"
        return self._change(archive, run_id, conv_id, go)
