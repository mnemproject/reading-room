"""AGENT ENVIRONMENTS (docs/agent-environments.md): an agent is an identity with its own environment, and that
environment is THIS SAME Reading Room code pointed at another wallet and another config folder.

    $MNEM_AGENTS_DIR (default ~/.mnem-agents)/<slug>/
        environment.json   what the agent is and where it runs (`ENV_SCHEMA`)
        vault/             MNEM_OPERATOR_VAULT: the agent's seed lives ONLY here (0700 dirs, 0600 files)
        custody/           MNEM_VAULT: the agent's key-custody copy, never the person's ~/mnem
        room/              MNEM_ROOM_DATA_DIR
        runs/              one run summary per scheduled run (AGENT.md says how)
        AGENT.md           the self-contained run prompt a scheduled task reads
        bin/env            sourceable: the four folders above, and nothing of the person's
        bin/room           `<room_install>/.venv/bin/readingroom serve --port N --no-mdns`, with bin/env

The slug is a first name from `data/agent-names.txt` (or one the person types) plus the LAST 4 characters of the
agent's ss58 address, lowercased: `mike-3ui2`. The agent's home is the PATH `/kilai/<department>/<slug>`: a
DIRECTORY RECORD in the department that points at the agent's principal book (mnem-archivist,
docs/kilai-agents-build-plan.md, #1408 §6). The principal channel is NOT a namespace, and nothing here assumes it is.

AGENT SEEDS ARE DISPOSABLE. They are generated here and written to the agent's own vault with no backup
ceremony; losing one is fine (a new agent is minted). That exception is for agents only, never a person's
identity. Name candidates are minted IN MEMORY: their words stay in this process under a one-time token, are
never returned by any route, and only the one picked is ever written to disk.

Not here yet: chain registration (join → deposit → seat → register-join), the timeline run log
(ops/agent-run-log.py), and creating the scheduled task (Claude does that; this only reads whether it exists).
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import shlex
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

ENV_SCHEMA = "mnem.agent-environment/1"
#: the first port an agent's room is given; each new environment takes the next one free
FIRST_PORT = 8390
#: the departments agents are made in today (the plan's amendments); any slug-shaped department is accepted
DEPARTMENTS = ("security", "triage", "releasor")
#: how long a candidate set waits for its pick before its words are dropped
CANDIDATE_TTL = 15 * 60
MAX_CANDIDATES = 8
#: how many unpicked candidate sets may wait at once; the oldest is dropped (with its words) past this
MAX_SETS = 16

_SLUG_RE = re.compile(r"^[a-z][a-z0-9]{1,15}-[a-z0-9]{4}\Z")
_NAME_RE = re.compile(r"^[a-z][a-z]{1,15}\Z")
_DEPT_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}\Z")
_NAMES_FILE = os.path.join(os.path.dirname(__file__), "data", "agent-names.txt")

#: the person's own variables a launched agent room must NOT inherit: anything naming a vault, a data dir, a chain,
#: arann, TLS material or a token. The launcher starts from a scrubbed environment (`launch_env`) anyway; bin/env
#: also unsets these, so sourcing it in the person's shell cannot leave one of theirs behind.
PERSON_VARS = ("MNEM_OPERATOR_VAULT", "MNEM_VAULT", "MNEM_ROOM_DATA_DIR", "MNEM_CHAIN_ID", "MNEM_ARANN",
               "ARANN_HOME", "MNEM_ROOM_TLS_CERT", "MNEM_ROOM_TLS_KEY", "MNEM_ROOM_LOCAL_TLS", "MNEM_MNEMBYTE_URL")
#: besides every MNEM_* variable, what bin/env unsets: a Python path or a Claude config of the person's
EXTRA_UNSET = ("PYTHONPATH", "PYTHONHOME", "ARANN_HOME", "CLAUDE_CONFIG_DIR")
#: what a launched room keeps from the launching process (as the app host does for apps)
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "SSL_CERT_FILE")


class EnvironmentError_(ValueError):
    """An environment that cannot be made, read or started. The message names what is wrong."""


# ── names ────────────────────────────────────────────────────────────────────────────────────────────────────

def agent_names(path: str = _NAMES_FILE) -> list[str]:
    with open(path, encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#") and _NAME_RE.match(ln.strip())]


def slug_for(name: str, address: str) -> str:
    """`<name>-<last 4 of the address, lowercased>`. Raises for a name that is not 2-16 lowercase letters."""
    name = (name or "").strip().lower()
    if not _NAME_RE.match(name):
        raise EnvironmentError_(f"{name!r} cannot name an agent: 2 to 16 lowercase letters a-z")
    tail = str(address or "")[-4:].lower()
    if len(tail) != 4 or not tail.isalnum():
        raise EnvironmentError_("an agent's slug needs the last 4 characters of its address")
    return f"{name}-{tail}"


def check_department(dept: str) -> str:
    dept = (dept or "").strip().lower()
    if not _DEPT_RE.match(dept):
        raise EnvironmentError_(f"{dept!r} is not a department name (lowercase letters, digits and -)")
    return dept


def check_slug(slug: str) -> str:
    if not isinstance(slug, str) or not _SLUG_RE.match(slug):
        raise EnvironmentError_(f"{slug!r} is not an agent slug (<name>-<4 characters>)")
    return slug


# ── keys (in memory) ─────────────────────────────────────────────────────────────────────────────────────────

def mint_keys() -> dict:
    """A fresh identity IN MEMORY: `{sr25519_mnemonic, sr25519_address, enc_public_hex, enc_private_hex,
    enc_derivation}`, made exactly as `mnem_core.ops.join_request` makes a join's keys (the words, the sr25519
    keypair, the enc key derived from the words). Nothing is written."""
    from mnem_core.seed_words import new_mnemonic       # the one door to a new phrase (join_request uses it too)
    from mnem_core.keywrap import ENC_DERIVATION, derive_recipient_keypair
    from substrateinterface import Keypair
    mnemonic = new_mnemonic()
    kp = Keypair.create_from_mnemonic(mnemonic)
    enc_priv, enc_pub = derive_recipient_keypair(bytes(kp.seed_hex))
    return {"sr25519_mnemonic": mnemonic, "sr25519_address": kp.ss58_address,
            "enc_public_hex": enc_pub.hex(), "enc_private_hex": enc_priv.hex(), "enc_derivation": ENC_DERIVATION}


@dataclass
class _CandidateSet:
    department: str
    made: float
    keys: list = field(repr=False)   # the minted keys, words included: NEVER returned, never in a repr
    names: list = field(default_factory=list)


class CandidateStore:
    """Name candidates under one-time tokens. `offer` mints N identities in memory and returns only names, slugs
    and addresses; `take` hands the set back ONCE (the token is gone after) and drops every other set's words when
    they expire. Nothing here touches the disk."""

    def __init__(self, mint: Callable[[], dict] = mint_keys, names: Optional[list] = None,
                 ttl: float = CANDIDATE_TTL, clock: Callable[[], float] = time.monotonic) -> None:
        self._mint = mint
        self._names = names
        self._ttl = ttl
        self._clock = clock
        self._sets: dict[str, _CandidateSet] = {}
        self._lock = threading.Lock()

    def _expire(self) -> None:
        now = self._clock()
        for tok in [t for t, s in self._sets.items() if now - s.made > self._ttl]:
            self._sets.pop(tok).keys.clear()

    def offer(self, department: str, count: int = 5) -> dict:
        department = check_department(department)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_CANDIDATES:
            raise EnvironmentError_(f"count must be 1 to {MAX_CANDIDATES}")
        pool = list(self._names if self._names is not None else agent_names())
        if not pool:
            raise EnvironmentError_("the agent names corpus is empty")
        picks = [pool[_secrets.randbelow(len(pool))] for _ in range(count)]
        keys = [self._mint() for _ in range(count)]
        cands = [{"index": i, "name": n, "slug": slug_for(n, k["sr25519_address"]),
                  "address": k["sr25519_address"]} for i, (n, k) in enumerate(zip(picks, keys))]
        token = _secrets.token_urlsafe(24)
        with self._lock:
            self._expire()
            while len(self._sets) >= MAX_SETS:
                self._sets.pop(next(iter(self._sets))).keys.clear()
            self._sets[token] = _CandidateSet(department, self._clock(), keys, picks)
        return {"token": token, "department": department, "candidates": cands,
                "expires_in": int(self._ttl)}

    def take(self, token: str, pick: int) -> tuple[str, str, dict]:
        """(department, corpus name, the picked keys). The token is consumed whether or not the pick is good, so
        a set's words are released after one attempt; the unpicked words are dropped here."""
        with self._lock:
            self._expire()
            s = self._sets.pop(token, None) if isinstance(token, str) else None
        if s is None:
            raise EnvironmentError_("that candidate set is gone (already used, or expired): ask for new names")
        try:
            if isinstance(pick, bool) or not isinstance(pick, int) or not 0 <= pick < len(s.keys):
                raise EnvironmentError_(f"pick must be one of 0..{len(s.keys) - 1}")
            return s.department, s.names[pick], s.keys[pick]
        finally:
            s.keys = []


# ── the folder ───────────────────────────────────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _private_dir(path: str) -> str:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write(path: str, text: str, mode: int) -> None:
    tmp = f"{path}.tmp-{_secrets.token_hex(3)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def default_room_install() -> str:
    """The checkout this room runs from: the folder holding `.venv` when the room runs in one, else the repo."""
    prefix = os.path.abspath(sys.prefix)
    if os.path.basename(prefix) == ".venv":
        return os.path.dirname(prefix)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def port_listening(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@contextmanager
def _file_lock(path: str):
    """An exclusive lock on `path` across PROCESSES: the person's room and every agent's room serve the same
    agents root, each with its own in-process lock."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            import fcntl
        except ImportError:          # Windows: in-process locking only (agent environments are POSIX-shell based)
            fcntl = None
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                 # closing releases the flock


def room_answers_as(port: int, timeout: float = 1.0) -> Optional[str]:
    """The agent slug the room on `port` says it serves ("" for a person's room), or None when what answers there
    is not a Reading Room."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/api/environments", timeout=timeout) as r:
            body = json.loads(r.read(1 << 20).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or "this_agent" not in body:
        return None
    return ((body.get("this_agent") or {}).get("slug") or "") if isinstance(body.get("this_agent"), (dict, type(None))) else None


def env_lines(env_dir: str, *, home_url: str, port: int) -> str:
    """bin/env: sourceable, quoting every path. It unsets the person's variables before setting the agent's."""
    q = shlex.quote
    out = ["# sourced by bin/room and by a scheduled run: this agent's environment, and nothing of the person's.",
           "# Every MNEM_* variable is unset first (the person's vault, keyring, relay token, mnemonic...), not a list.",
           "for _v in $(env | sed -n 's/^\\(MNEM_[A-Za-z0-9_]*\\)=.*/\\1/p'); do unset \"$_v\"; done; unset _v",
           f"unset {' '.join(EXTRA_UNSET)}",
           f"export MNEM_AGENTS_DIR={q(os.path.dirname(env_dir))}",
           f"export MNEM_AGENT_ENV={q(env_dir)}",
           f"export MNEM_OPERATOR_VAULT={q(os.path.join(env_dir, 'vault'))}",
           f"export MNEM_VAULT={q(os.path.join(env_dir, 'custody'))}",
           f"export MNEM_ROOM_DATA_DIR={q(os.path.join(env_dir, 'room'))}",
           f"export MNEM_HOME_ROOM_URL={q(home_url)}",
           f"export MNEM_AGENT_ROOM_URL={q(f'http://127.0.0.1:{port}')}",
           ""]
    return "\n".join(out)


def room_script(env_dir: str, room_install: str, port: int) -> str:
    q = shlex.quote
    exe = os.path.join(room_install, ".venv", "bin", "readingroom")
    keep = " ".join(f'"{k}=${{{k}:-}}"' for k in ENV_KEEP)
    return "\n".join([
        "#!/bin/sh",
        "# this agent's Reading Room: the same code as the person's, pointed at this folder (bin/env). It restarts",
        "# itself under an EMPTY environment (env -i) keeping only PATH, HOME, locale and the like, so nothing of the",
        "# shell that ran it reaches the room, then sources bin/env.",
        f'[ -z "$MNEM_AGENT_ROOM_CLEAN" ] && exec env -i MNEM_AGENT_ROOM_CLEAN=1 {keep} /bin/sh "$0" "$@"',
        "unset MNEM_AGENT_ROOM_CLEAN",
        f". {q(os.path.join(env_dir, 'bin', 'env'))}",
        f'exec {q(exe)} serve --port {int(port)} --no-mdns "$@"',
        ""])


DEPARTMENT_WORK = {
    "security": [
        "Fetch the latest posts and publications from the reputed security sources you follow.",
        "File each one in the archive book `/kilai/security/archives` as an `archived_article` at its reverse-domain "
        "path (`/com/example/blog/<YYYY>/<MM>/<DD>/<slug>`), and add it to the book's date-path timeline index.",
        "Keep learning current practice from them.",
        "Scan every kilai codebook on each chain this room holds, and file an issue (`/git/issues/<n>.json`) for "
        "each finding worth solving.",
    ],
    "triage": [
        "Read the open issues in the kilai codebooks this room holds.",
        "Triage each one (label, severity, who should look) and push fixes to the codebook through codebook PRs.",
    ],
    "releasor": [
        "Check the codebooks this room holds for merged work that has not been released.",
        "Cut and record the release through the codebook release flow, and note what shipped.",
    ],
}


def agent_md(env: dict, env_dir: str) -> str:
    """The self-contained run prompt a scheduled task reads: where to go, what to source, the department's work,
    and the run log to end with."""
    dept = env["department"]
    work = DEPARTMENT_WORK.get(dept) or [f"Do the {dept} department's work in this room, as this identity."]
    steps = "\n".join(f"{i}. {w}" for i, w in enumerate(work, start=3))
    n = len(work) + 3
    return f"""# {env['slug']} · {dept} · agent environment

You are **{env['slug']}**, an agent in the `{dept}` department. Your directory path is `{env['path']}` (a record pointing at your principal book); your
archive book is `{env['archive_book']}`. You act ONLY as this identity, from this folder. Never use the person's
vault, room or keys.

## Each run

1. `cd {shlex.quote(env_dir)}`
2. `. bin/env` (sets MNEM_OPERATOR_VAULT, MNEM_VAULT and MNEM_ROOM_DATA_DIR to this folder), then make sure
   your room is up: `curl -sf http://127.0.0.1:{env['port']}/healthz || (bin/room > room/room.log 2>&1 &)`.
   Drive it through its API at http://127.0.0.1:{env['port']} (send `Origin: http://127.0.0.1:{env['port']}`
   on writes).
{steps}
{n}. End with the run log: write `runs/<YYYY-MM-DD>T<HHMM>.md` here with what you did, what you archived or filed,
   and anything that failed. (When `ops/agent-run-log.py` exists it posts this summary to `{env['archive_book']}`'s
   timeline as you; until then the file is the log.)

Chain writes sign with this agent's key. Stage, then push; never sign as anyone else.
"""


class Environments:
    """The agents' folders under one root. Listing reads `environment.json` files and nothing else; creating writes
    one folder; starting runs its `bin/room`."""

    def __init__(self, root: str, *, scheduled_tasks_dir: str, room_install: Optional[str] = None,
                 home_url: str = "http://127.0.0.1:8377", first_port: int = FIRST_PORT,
                 port_is_free: Callable[[int], bool] = port_free,
                 answers_as: Callable[[int], Optional[str]] = room_answers_as) -> None:
        self.root = os.path.abspath(os.path.expanduser(root))
        self.scheduled_tasks_dir = os.path.abspath(os.path.expanduser(scheduled_tasks_dir))
        self.room_install = room_install or default_room_install()
        self.home_url = home_url
        self.first_port = first_port
        self._port_is_free = port_is_free
        self._answers_as = answers_as
        self._lock = threading.Lock()
        self._start_locks: dict[str, threading.Lock] = {}

    # reading
    def env_dir(self, slug: str) -> str:
        return os.path.join(self.root, check_slug(slug))

    def read(self, slug: str) -> dict:
        path = os.path.join(self.env_dir(slug), "environment.json")
        try:
            with open(path, encoding="utf-8") as f:
                env = json.load(f)
        except FileNotFoundError:
            raise EnvironmentError_(f"no agent environment {slug!r}") from None
        except (OSError, ValueError) as e:
            raise EnvironmentError_(f"{path} cannot be read: {e}") from None
        if not isinstance(env, dict) or env.get("slug") != slug:
            raise EnvironmentError_(f"{path} does not describe {slug!r}")
        port = env.get("port")
        if not (type(port) is int and 1 <= port <= 65535):
            raise EnvironmentError_(f"{path}: port {port!r} is not a port (1..65535)")
        return env

    def scheduled(self, slug: str) -> dict:
        """Whether Claude's scheduled task `agent-<slug>` exists. Read only: the room never creates one."""
        path = os.path.join(self.scheduled_tasks_dir, f"agent-{slug}")
        return {"task": f"agent-{slug}", "exists": os.path.isdir(path), "path": path}

    def list(self, skipped: Optional[list] = None) -> list[dict]:
        """Every readable environment. A broken one is left out and, when `skipped` is given, named there."""
        if not os.path.isdir(self.root):
            return []
        out = []
        for e in sorted(os.scandir(self.root), key=lambda e: e.name):
            if not (e.is_dir() and _SLUG_RE.match(e.name)):
                continue
            try:
                out.append(self.view(self.read(e.name)))
            except (EnvironmentError_, KeyError, TypeError, ValueError) as err:
                # one broken environment.json (no port, a port that is not a number) must not blank the switcher:
                # it is left out and named in `skipped`
                if skipped is not None:
                    skipped.append({"slug": e.name, "error": str(err) or type(err).__name__})
        return out

    def view(self, env: dict) -> dict:
        """What a page may see of an environment: environment.json (public by construction: no key is in it),
        whether its room answers, and its schedule state."""
        return {**env, "url": f"http://127.0.0.1:{env['port']}", "running": port_listening(int(env["port"])),
                "schedule": self.scheduled(env["slug"])}

    # creating
    def next_port(self) -> int:
        taken = set()
        if os.path.isdir(self.root):
            for e in os.scandir(self.root):
                try:
                    with open(os.path.join(e.path, "environment.json"), encoding="utf-8") as f:
                        taken.add(int(json.load(f)["port"]))
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        port = self.first_port
        while port in taken or not self._port_is_free(port):
            port += 1
            if port > 65535:
                raise EnvironmentError_("no free port for an agent room")
        return port

    def create(self, *, department: str, name: str, keys: dict, deployment: str,
               principal_channel: Optional[int] = None) -> dict:
        """Make `<root>/<slug>/` for the identity `keys` (the ONE picked candidate). Writes its keys into the
        agent's own `vault/` through the operator vault's writers, and nothing anywhere else. Refuses an existing
        slug. Returns the environment's view (never a key)."""
        from mnem_core import operator_vault as ov
        department = check_department(department)
        address = keys["sr25519_address"]
        slug = slug_for(name, address)
        deployment = ov.check_name(deployment, what="deployment name")
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        # ONE CREATE AT A TIME across every room on this root: the port is chosen and environment.json written under
        # the same lock, so two rooms cannot hand out one port
        with self._lock, _file_lock(os.path.join(self.root, ".create.lock")):
            d = self.env_dir(slug)
            try:
                os.mkdir(d, 0o700)
            except FileExistsError:
                raise EnvironmentError_(f"an agent environment {slug!r} already exists") from None
            try:
                for sub in ("vault", "custody", "room", "runs", "bin"):
                    _private_dir(os.path.join(d, sub))
                port = self.next_port()
                env = {"schema": ENV_SCHEMA, "slug": slug, "name": name, "department": department,
                       "address": address, "deployment": deployment,
                       # a directory record at this path points at the principal book; not a namespace
                       "path": f"/kilai/{department}/{slug}",
                       "principal_channel": principal_channel,
                       "archive_book": f"/kilai/{department}/archives",
                       "room_install": self.room_install, "port": port,
                       "scheduled_task_id": f"agent-{slug}", "created_at": _now()}
                write_agent_identity(os.path.join(d, "vault"), deployment, slug, keys)
                _write(os.path.join(d, "bin", "env"), env_lines(d, home_url=self.home_url, port=port), 0o600)
                _write(os.path.join(d, "bin", "room"), room_script(d, self.room_install, port), 0o700)
                _write(os.path.join(d, "AGENT.md"), agent_md(env, d), 0o600)
                # environment.json LAST: a folder without it is not listed, so a failed create is never offered
                _write(os.path.join(d, "environment.json"), json.dumps(env, indent=2) + "\n", 0o600)
            except BaseException:
                import shutil
                shutil.rmtree(d, ignore_errors=True)
                raise
        return self.view(env)

    # starting
    def launch_env(self) -> dict:
        """The environment `bin/room` starts in: the launching process's basics only (PATH, HOME, locale…). Every
        agent folder comes from bin/env, which the script sources."""
        return {k: v for k, v in os.environ.items() if k in ENV_KEEP or k.startswith("LC_")}

    def _ours(self, slug: str, port: int) -> dict:
        """The view, once the room listening on `port` says it is `slug`'s; a refusal when something else holds it."""
        who = self._answers_as(port)
        if who != slug:
            what = "something that is not a Reading Room" if who is None else \
                ("the person's own room" if who == "" else f"the agent {who!r}")
            raise EnvironmentError_(f"port {port} is held by {what}, not {slug}: stop it, or give {slug} another port")
        return self.view(self.read(slug))

    def start(self, slug: str, *, wait: float = 30.0, popen=subprocess.Popen) -> dict:
        """Start the agent's room when its port does not answer, and wait for it. Returns the view. One start per
        agent at a time (a double click, a second tab, another room), and the room that answers must say it is
        this agent's."""
        with self._lock:
            lock = self._start_locks.setdefault(check_slug(slug), threading.Lock())
        d = self.env_dir(slug)
        self.read(slug)                 # a missing or broken environment.json is refused before any lock or folder
        with lock, _file_lock(os.path.join(d, "room", ".start.lock")):
            return self._start(slug, d, wait, popen)

    def _start(self, slug: str, d: str, wait: float, popen) -> dict:
        env = self.read(slug)
        port = int(env["port"])
        if port_listening(port):
            return self._ours(slug, port)
        script = os.path.join(d, "bin", "room")
        if not os.access(script, os.X_OK):
            raise EnvironmentError_(f"{script} is missing or not executable")
        exe = os.path.join(str(env.get("room_install") or ""), ".venv", "bin", "readingroom")
        if not os.access(exe, os.X_OK):
            raise EnvironmentError_(f"{exe} does not exist: an agent's room runs from a Reading Room checkout with a "
                                    ".venv (./setup.sh), not from the desktop program")
        log = open(os.path.join(d, "room", "room.log"), "ab")
        try:
            proc = popen([script], cwd=d, env=self.launch_env(), stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
        finally:
            log.close()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if port_listening(port):
                return self._ours(slug, port)
            if proc.poll() is not None:
                raise EnvironmentError_(f"{slug}'s room exited ({proc.returncode}); see {d}/room/room.log")
            time.sleep(0.25)
        raise EnvironmentError_(f"{slug}'s room did not answer on port {port} within {int(wait)}s; "
                                f"see {d}/room/room.log")


AGENT_SET_BY = "reading-room agent create"      # who decided the seed is disposable: the flow, never a person's name


def agent_kind(ov) -> Optional[str]:
    """The vault kind an agent identity is recorded as through `init_identity`, for a mnem-core that has a
    disposable kind but no `init_agent_identity` (mnem-core 0.20.0 has the function and refuses kind="agent"
    through `init_identity`; `write_agent_identity` uses the function whenever it exists)."""
    for name in ("DISPOSABLE",):
        k = getattr(ov, name, None)
        if isinstance(k, str) and k in getattr(ov, "KINDS", ()):
            return k
    return None


def write_agent_identity(vault_root: str, deployment: str, slug: str, keys: dict) -> str:
    """Record the agent in ITS OWN operator vault at `vault_root` and write its keys there, through the operator
    vault's writers, then make it that vault's active identity on `deployment`. Returns the identity's dir name."""
    from mnem_core import operator_vault as ov
    root = ov.init_vault(vault_root)
    profile = {"device": slug, "agent": {"slug": slug, "disposable": True}}
    if callable(getattr(ov, "init_agent_identity", None)):
        # mnem-core >= 0.20.0: the disposable agent kind, with the decision recorded for the backup gate
        ident = ov.init_agent_identity(root, deployment, label=slug, ss58=keys["sr25519_address"],
                                       enc_public_hex=keys["enc_public_hex"], profile=profile, set_by=AGENT_SET_BY)
    else:
        # TODO(agent-identity-kind): older mnem-core has no agent kind; the default kind plus
        # `profile.agent.disposable = true` until the vendored mnem-core reaches 0.20.0
        ident = ov.init_identity(root, deployment, label=slug, ss58=keys["sr25519_address"],
                                 enc_public_hex=keys["enc_public_hex"], profile=profile, kind=agent_kind(ov))
    secrets = {"name": deployment, "profile": profile, **{k: keys[k] for k in (
        "sr25519_mnemonic", "sr25519_address", "enc_public_hex", "enc_private_hex", "enc_derivation") if k in keys}}
    ov.write_join_keys(root, deployment, ident, secrets)
    ov.write_active_identity(root, deployment, ident, set_by="readingroom agent environments")
    for dirpath, dirnames, filenames in os.walk(root):       # the vault tree owner-only, whatever the umask was
        os.chmod(dirpath, 0o700)
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if stat.S_ISREG(os.lstat(p).st_mode):
                os.chmod(p, 0o600)
    return ident
