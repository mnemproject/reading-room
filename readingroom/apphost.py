"""COMMAND APPS: an installed app that runs a program (docs/desktop-app-plan.md §7.1, §8; R4).

A `kind: "command"` app is a Python program the room runs as a child process and reaches through a reverse proxy
on its own `https://<name>.local` (readingroom/services.py). This module is the supervisor:

    ~/.mnem-reading-room/apps/<id>/
        venvs/v-<hash>/           a virtualenv, named by the hash of what it is made of: the Python it runs on, the
                                  app's requirements.txt and its wheels. Versions that agree on all three share one,
                                  so an update that changes only the app's code installs nothing.
        data/                     the app's own working folder (MNEM_SERVICE_DATA), kept across versions
        logs/app.log              what the program printed (the last lines are shown when it fails)

- **One port each, loopback only.** The room picks a free port on 127.0.0.1 and gives it in `PORT`; the program
  must listen there. The proxy is the only advertised way in.
- **A scrubbed environment.** Only what a program needs to run (PATH, HOME, locale, temp, the system root on
  Windows) is passed; never `MNEM_*`, the vault's location, cloud credentials or anything else the room was started
  with. The program runs as the person, so this narrows what it is told, not what it could find: that is why a
  command app needs the custodian's signed adoption AND the person's yes (services.py, adoption.py).
- **A service key.** Each start gets a fresh random `MNEM_SERVICE_KEY`; the proxy sends it in `X-Mnem-Service-Key`
  on every request, so an app that checks it answers only the proxy, not another local process dialling its port.
- **The Python, and installing offline (R9).** From source, an app's virtualenv is made from the room's own Python.
  The packaged program carries a Python for apps (`app-python/`, a python-build-standalone the build puts beside
  it; see `base_python`), and installs an app's requirements ONLY from the wheels the app carries (its wheelhouse,
  each wheel's SHA-256 named in `mnem-service.json`): copied and checked first, then `pip install --isolated
  --no-index --find-links … --require-hashes --only-binary :all:`. It never reaches a package index; an app
  without wheels for this computer is refused. Nothing needs an administrator: everything is written under the
  room's own data dir, and every step runs without a shell, so spaces and non-ASCII letters in paths are words.
- **Health, restart, give up.** A start waits for the manifest's health path to answer 200; a program that exits
  is restarted with backoff (1, 2, 4 … 60 s), and after 5 exits in 5 minutes it is marked failed with the end of its
  log, until the person starts it again.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

log = logging.getLogger("readingroom.apphost")

#: what a child is told about the world; everything else the room was started with stays with the room
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "USERNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP",
            "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SSL_CERT_FILE",
            # Windows has no HOME: without these, expanduser and per-user folders break
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "SYSTEMDRIVE", "PROGRAMDATA")
#: what pip (only pip, while building a virtualenv from source WITHOUT wheels) also needs to reach a package index
#: from behind a proxy; an install from an app's wheels is given none of it
PIP_ENV_KEEP = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "PIP_INDEX_URL",
                "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_CERT", "REQUESTS_CA_BUNDLE", "SSL_CERT_DIR")
LOG_MAX = 5 * 1024 * 1024
START_TIMEOUT = 30.0
RESTART_BACKOFF = (1, 2, 4, 8, 16, 32, 60)
CRASH_WINDOW = 300.0
CRASH_LIMIT = 5
LOG_TAIL = 4000


class AppHostError(RuntimeError):
    """A program that could not be prepared or started. The message says why, with the end of its log."""


def scrubbed_env(extra: dict, also: tuple = ()) -> dict:
    env = {k: v for k, v in os.environ.items() if k in ENV_KEEP or k in also or k.startswith("LC_")}
    env.update(extra)
    return env


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _tail(path: str, n: int = LOG_TAIL) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


# ── the Python apps run on ─────────────────────────────────────────────────────────────────────────────────

#: Where the packaged program keeps the Python it runs apps on (packaging/build.py puts a python-build-standalone
#: there): beside the program on Windows and Linux, in `Contents/Resources` of the macOS app.
RUNTIME_DIR = "app-python"
#: What packaging/build.py writes beside it: which build it is (its archive's sha256 is part of every venv's key).
RUNTIME_RECORD = "RUNTIME.json"
#: The computers a wheelhouse names wheels for, and `any` for pure-Python wheels every computer installs.
WHEEL_PLATFORMS = ("any", "macos-arm64", "macos-x86_64", "windows-x86_64", "windows-arm64", "linux-x86_64",
                   "linux-aarch64")
#: How pip runs for an install from an app's wheels: no config file, no PIP_* environment, no index, binaries only
#: (no build backend ever runs), no cache outside the virtualenv.
OFFLINE_PIP = ("--isolated", "--no-index", "--only-binary", ":all:", "--no-cache-dir", "--disable-pip-version-check",
               "--no-input")
#: Every Python step runs isolated (-I: no PYTHON* variable, no user site, not the working folder on sys.path) and in
#: UTF-8 mode (-X utf8: -I ignores PYTHONUTF8; a Windows code page would otherwise fail on non-ASCII output).
PY_FLAGS = ("-I", "-X", "utf8")
#: ... and its environment (on top of the scrubbed one): `--isolated` skips the user's config, this the global and
#: site ones too (pip reads none when PIP_CONFIG_FILE is the null device).
OFFLINE_ENV = (("PIP_CONFIG_FILE", os.devnull),)
#: Run by the virtualenv's python on the requirements (one per line): each is met by what is installed. Uses pip's
#: own copy of `packaging`, so it needs nothing the wheels did not bring.
_SATISFIED = """
import sys
from importlib import metadata
from pip._vendor.packaging.requirements import Requirement
bad = []
for line in open(sys.argv[1], encoding="utf-8").read().splitlines():
    if not line.strip():
        continue
    r = Requirement(line)
    if r.marker is not None and not r.marker.evaluate({"extra": ""}):
        continue
    try:
        v = metadata.version(r.name)
    except metadata.PackageNotFoundError:
        bad.append(f"{line}: not among the app's wheels for this computer")
        continue
    if r.specifier and not r.specifier.contains(v, prereleases=True):
        bad.append(f"{line}: its wheels hold {r.name} {v}")
        continue
    todo = [(r.name, e) for e in r.extras]           # an extra asked for: what it needs must be there too
    seen = set()
    while todo:
        name, extra = todo.pop()
        if (name.lower(), extra) in seen:
            continue
        seen.add((name.lower(), extra))
        for dep in metadata.requires(name) or []:
            d = Requirement(dep)
            if d.marker is None or not d.marker.evaluate({"extra": extra}) or d.marker.evaluate({"extra": ""}):
                continue                                  # not this extra's (plain ones are pip check's)
            try:
                dv = metadata.version(d.name)
            except metadata.PackageNotFoundError:
                bad.append(f"{line}: its extra [{extra}] needs {d.name}, which is not among the app's wheels")
                continue
            if d.specifier and not d.specifier.contains(dv, prereleases=True):
                bad.append(f"{line}: its extra [{extra}] needs {d}, and the wheels hold {d.name} {dv}")
            todo += [(d.name, e) for e in d.extras]
print("\\n".join(bad))
sys.exit(1 if bad else 0)
"""
#: Bumped when what goes into a virtualenv's key changes: every app then gets a fresh one.
VENV_FORMAT = "mnem-venv/1"
#: A wheel's file name (PEP 427): distribution, version, optional build tag, python, abi, platform.
_WHEEL = re.compile(r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)-(?P<version>[A-Za-z0-9_.!+]+)"
                    r"(?:-(?P<build>\d[A-Za-z0-9_.]*))?-(?P<py>[A-Za-z0-9_.]+)-(?P<abi>[A-Za-z0-9_.]+)"
                    r"-(?P<plat>[A-Za-z0-9_.]+)\.whl$")
#: One line of a requirements file the room installs offline: a name, extras, version specifiers, a marker.
#: No options, no URLs, no paths: those would send pip somewhere other than the app's own checked wheels.
_REQ = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\s*\[[A-Za-z0-9._,\s-]*\])?"
                  r"(?:\s*(?:===|==|!=|~=|<=|>=|<|>)\s*[A-Za-z0-9_.*+!]+"
                  r"(?:\s*,\s*(?:===|==|!=|~=|<=|>=|<|>)\s*[A-Za-z0-9_.*+!]+)*)?(?:\s*;[^@]*)?$")


@dataclass
class VenvPlan:
    key: str                     # the venvs/ folder: a hash of runtime + requirements + wheels
    base: str                    # the Python the virtualenv is made from
    platform: str                # this computer, as a wheelhouse names it
    requirements: Optional[str]  # the requirements file, or None
    wheels: Optional[list]       # the wheels to install ({"file", "sha256"}), or None: no wheelhouse
    code_root: str
    pyver: str = ""              # the runtime's Python, as a wheel's tag names it ("313")


def wheel_name(filename: str) -> tuple:
    """`(normalised distribution, version)` of a wheel's file name; ValueError when it is not one."""
    m = _WHEEL.match(filename)
    if not m:
        raise ValueError(f"{filename!r} is not a wheel's file name")
    return re.sub(r"[-_.]+", "-", m["name"]).lower(), m["version"]


def wheel_tags(filename: str) -> tuple:
    m = _WHEEL.match(filename)
    if not m:
        raise ValueError(f"{filename!r} is not a wheel's file name")
    return m["py"], m["abi"], m["plat"]


def offline_requirements(path: str) -> list:
    """The requirement lines of `path`, for an install from the app's wheels only. pip-compile's hashes and line
    continuations are accepted (the hashes are dropped: the manifest's are the ones checked); anything that is
    not a plain requirement (an option such as --index-url or -r, a URL, a path, an editable) is refused."""
    with open(path, encoding="utf-8-sig") as f:
        text = re.sub(r"\\\r?\n", " ", f.read())
    out = []
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        line = re.sub(r"(^|\s)--hash[=\s]\s*sha256:[0-9a-fA-F]{64}(?=\s|$)", " ", line).strip()
        if not line:
            continue
        name = re.split(r"[\s\[<>=!~;]", line, maxsplit=1)[0].lower()
        if (line.startswith("-") or "://" in line or "@" in line or not _REQ.match(line)
                or name.endswith((".whl", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".egg"))):
            raise AppHostError(f"the app's requirements say {line[:120]!r}: with wheels, only plain requirements "
                               "(a name, a version, a marker) are allowed; options, URLs and paths would reach "
                               "beyond the app's own wheels")
        out.append(line)
    return out


def _platform_key(sys_platform: str, machine: str, build_platform: str = "") -> str:
    """This computer as a wheelhouse names it, from the RUNTIME's own view: the platform it was BUILT for
    (`sysconfig.get_platform()`: an x64 Python emulated on a Windows ARM64 PC is `win-amd64`, an Intel one under
    Rosetta `macosx-…-x86_64`), and `platform.machine()` only when that names no single architecture (universal2).
    On Windows `platform.machine()` reports the CPU, not the Python, so it is never trusted there alone."""
    osname = {"darwin": "macos", "win32": "windows"}.get(sys_platform, "linux" if sys_platform.startswith("linux")
                                                          else sys_platform)
    built = (build_platform or "").lower()
    if built == "win32":
        return "windows-x86"                       # 32-bit: no wheelhouse names it
    tail = built.rsplit("-", 1)[-1] if "-" in built else ""
    if tail and tail not in ("universal2", "universal", "fat", "fat3", "fat64", "intel"):
        machine = tail
    m = machine.lower()
    arch = {"amd64": "x86_64", "x64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(m, m)
    if osname == "linux" and arch == "arm64":
        arch = "aarch64"
    return f"{osname}-{arch}"


def _runtime_python(home: str) -> Optional[str]:
    py = os.path.join(home, "python.exe") if os.name == "nt" else os.path.join(home, "bin", "python3")
    return py if os.path.isfile(py) else None


def bundled_runtime() -> Optional[str]:
    """The Python the packaged program carries for apps (see RUNTIME_DIR), or None."""
    exe_dir = os.path.dirname(os.path.realpath(sys.executable))
    for home in (os.path.join(exe_dir, RUNTIME_DIR),
                 os.path.normpath(os.path.join(exe_dir, os.pardir, "Resources", RUNTIME_DIR))):
        py = _runtime_python(home)
        if py:
            return py
    return None


def base_python() -> str:
    """The Python an app's virtualenv is made from: the packaged program's own runtime for apps; from source, the
    room's own Python. The packaged program never makes one from itself (that would run the Reading Room)."""
    if getattr(sys, "frozen", False):
        py = bundled_runtime()
        if py is None:
            raise AppHostError("this Reading Room program carries no Python for apps, so it cannot run their "
                               "programs; a newer Reading Room program can, as can the room run from source")
        return py
    return sys.executable


_PROBE = ("import json, platform, sys; print(json.dumps({'version': sys.version, 'impl': sys.implementation.name, "
          "'platform': sys.platform, 'machine': platform.machine(), 'bits': sys.maxsize.bit_length() + 1, "
          "'build': __import__('sysconfig').get_platform(), 'pyver': '%d%d' % sys.version_info[:2]}))")


def runtime_info(py: str) -> dict:
    """What the Python at `py` is: `{"python", "platform", "bundled", "id"}`, `id` being what makes a virtualenv
    made from it different from one made from any other (its path, its build, and the packaged runtime's record)."""
    r = _run([py, *PY_FLAGS, "-c", _PROBE], "the Python for apps did not start", timeout=60)
    try:
        probe = json.loads(r.stdout.decode("utf-8").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise AppHostError(f"the Python for apps ({py}) did not say what it is") from None
    bundled = getattr(sys, "frozen", False)
    record = None
    if bundled:
        try:
            with open(os.path.join(os.path.dirname(os.path.dirname(py)) if os.name != "nt" else os.path.dirname(py),
                                   RUNTIME_RECORD), "rb") as f:
                record = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            pass
    plat = _platform_key(probe["platform"], probe["machine"], probe.get("build", ""))
    if probe.get("bits") == 32:
        plat += "-32"                       # no wheelhouse names it: a 32-bit Python gets no wheels
    return {"python": py, "platform": plat, "bundled": bool(bundled), "pyver": probe["pyver"],
            "id": {"python": os.path.realpath(py), "version": probe["version"], "impl": probe["impl"],
                   "platform": plat, "record": record}}


def _ready(home: str) -> bool:
    return os.path.isfile(os.path.join(home, ".mnem-ready")) and os.path.isfile(_venv_python(home))


def remove_venv(home: str) -> None:
    """Remove a virtualenv: its `.mnem-ready` first, so one half removed (a file held on Windows) is made again,
    never used."""
    try:
        os.unlink(os.path.join(home, ".mnem-ready"))
    except OSError:
        pass
    shutil.rmtree(home, ignore_errors=True)


def _for_this_python(filename: str, pyver: str) -> bool:
    """Whether a wheel can run on this Python. Only a compiled wheel for one CPython (`cp312`) is ever another's:
    `abi3` wheels run on their Python and every later one, `py3` on any. A wheelhouse may carry `cp313` AND `cp314`
    builds of a package, so that it survives a new runtime: the others are skipped, not refused."""
    if not pyver:
        return True
    py, abi, _plat = wheel_tags(filename)
    tags = py.split(".")
    if abi.startswith("abi3") or not all(re.fullmatch(r"cp\d+", t) for t in tags):
        return True
    return f"cp{pyver}" in tags


def _venv_python(home: str) -> str:
    return os.path.join(home, "Scripts", "python.exe") if os.name == "nt" else os.path.join(home, "bin", "python")


def _run(argv: list, failure: str, *, timeout: float, cwd: str = None, env: dict = None):
    """Run a step of making a virtualenv: no shell (the words go as they are, spaces and all), no console window on
    Windows, a scrubbed environment. Raises AppHostError with `failure` and the end of its output."""
    kw = {"capture_output": True, "timeout": timeout, "cwd": cwd,
          "env": env if env is not None else scrubbed_env({}), "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(argv, **kw)
    except (OSError, subprocess.SubprocessError) as e:
        raise AppHostError(f"{failure}: {e}") from None
    if r.returncode != 0:
        raise AppHostError(f"{failure}:\n" + (r.stdout + r.stderr).decode("utf-8", "replace")[-LOG_TAIL:])
    return r


def _inside(base: str, path: str) -> bool:
    b, p = os.path.realpath(base), os.path.realpath(path)
    return p == b or p.startswith(b.rstrip(os.sep) + os.sep)


@dataclass
class Running:
    aid: str
    version: str
    port: int
    key: str
    popen: object
    started: float
    state: str = "running"                 # starting | running | restarting | failed | stopped
    error: Optional[str] = None
    exits: list = field(default_factory=list)
    room_token: Optional[str] = None       # the app bridge's bearer token for THIS run (docs/app-bridge.md)


class AppHost:
    """Starts, watches and stops command apps. `paths(aid)` gives `(app dir, version dir, code root)` for the
    installed version; `spawn` is the process factory (a test passes its own)."""

    def __init__(self, *, spawn: Callable = subprocess.Popen, start_timeout: float = START_TIMEOUT,
                 watch_every: float = 2.0):
        self._spawn = spawn
        self._venv_locks: dict = {}
        self._runtimes: dict = {}          # (python, mtime, size) -> runtime_info
        self.start_timeout = start_timeout
        self._lock = threading.Lock()
        self._starting: dict = {}          # aid -> Lock (one start at a time per app)
        self._running: dict = {}           # aid -> Running
        self._refused: dict = {}           # aid -> why its last start (or run) was refused, for the panel
        self._stop = threading.Event()
        self._watch_every = watch_every
        self._watcher: Optional[threading.Thread] = None
        #: where an app that asked for the room (`manifest["room"]`) reaches the app bridge; the server sets it
        #: once it knows its own port. None: no app is handed a room address or token.
        self.room_url: Optional[str] = None

    # ── the virtualenv ─────────────────────────────────────────────────────────────────────────────────────

    def runtime(self) -> dict:
        """The Python apps run on, and what it is (`runtime_info`). Raises AppHostError when there is none."""
        py = base_python()
        try:
            st = os.stat(py)
        except OSError as e:
            raise AppHostError(f"the Python for apps ({py}) cannot be read: {e}") from None
        key = (py, st.st_mtime_ns, st.st_size)
        with self._lock:
            info = self._runtimes.get(key)
        if info is None:
            info = runtime_info(py)
            with self._lock:
                self._runtimes[key] = info
        return info

    def plan(self, code_root: str, manifest: dict) -> "VenvPlan":
        """What this version's virtualenv is made of, and the folder it is kept in: the hash of its runtime, its
        requirements and its wheels. Two versions with the same of each share one virtualenv. Raises AppHostError
        when this room cannot make it (no Python for apps; no wheels for this computer; the packaged room asked
        to reach a package index)."""
        py = manifest["command"].get("python") or {}
        rt = self.runtime()
        reqs = py.get("requirements")
        req_path = req_sha = None
        if reqs:
            req_path = os.path.join(code_root, *reqs.split("/"))
            if not os.path.isfile(req_path) or not _inside(code_root, req_path):
                raise AppHostError(f"the app names {reqs} but it is not among its files")
            with open(req_path, "rb") as f:
                req_sha = hashlib.sha256(f.read()).hexdigest()
        house = py.get("wheelhouse")
        wheels = None
        if house is not None:
            plat = rt["platform"]
            if house and plat not in house and "any" not in house:
                raise AppHostError(f"this app carries no wheels for this computer ({plat}); it has wheels for "
                                   + ", ".join(sorted(house)))
            seen, wheels = set(), []
            for w in house.get("any", []) + house.get(plat, []):
                if w["sha256"] not in seen:
                    seen.add(w["sha256"])
                    wheels.append(w)
        elif reqs and rt["bundled"]:
            raise AppHostError("this Reading Room program installs an app's requirements only from the wheels the "
                               "app carries (command.python.wheelhouse in mnem-service.json), never from a package "
                               "index; this version of the app carries none")
        material = json.dumps({"format": VENV_FORMAT, "runtime": rt["id"], "requirements": req_sha,
                               "wheels": sorted(w["sha256"] for w in wheels) if wheels is not None else None},
                              sort_keys=True)
        key = "v-" + hashlib.sha256(material.encode()).hexdigest()[:24]
        return VenvPlan(key=key, base=rt["python"], platform=rt["platform"], requirements=req_path,
                        wheels=wheels, code_root=code_root, pyver=rt.get("pyver", ""))

    def venv_key(self, code_root: str, manifest: dict) -> str:
        return self.plan(code_root, manifest).key

    def ensure_venv(self, app_dir: str, code_root: str, manifest: dict) -> str:
        """The python of this version's virtualenv, made now if missing (with pip only when the app has
        requirements or wheels), or the one an earlier version with the same runtime, requirements and wheels
        made. Raises AppHostError with pip's output when they cannot be installed."""
        plan = self.plan(code_root, manifest)
        home = os.path.join(app_dir, "venvs", plan.key)
        with self._lock:
            vlock = self._venv_locks.setdefault(home, threading.Lock())
        with vlock:                                    # one build of one virtualenv at a time
            return self._ensure_venv(home, plan)

    def _ensure_venv(self, home: str, plan: "VenvPlan") -> str:
        py = _venv_python(home)
        if _ready(home):
            return py                                  # made before, for this or an earlier version: nothing to do
        tmp = f"{home}.partial-{secrets.token_hex(4)}"
        os.makedirs(os.path.dirname(home), exist_ok=True)
        try:
            need_pip = bool(plan.requirements or plan.wheels)
            # every step runs in the virtualenv's own new folder, never the app's: nothing there is read as a path
            _run([plan.base, *PY_FLAGS, "-m", "venv", *([] if need_pip else ["--without-pip"]), tmp],
                 "making the app's virtualenv failed", timeout=300, cwd=os.path.dirname(home))
            tpy = _venv_python(tmp)
            if plan.wheels is not None:
                self._install_wheels(tmp, tpy, plan)
            elif plan.requirements:
                # the room run from source, an app without wheels: pip reaches the package index it is configured with
                _run([tpy, *PY_FLAGS, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                      "-r", plan.requirements], "installing the app's requirements failed", timeout=900,
                     cwd=plan.code_root, env=scrubbed_env({}, also=PIP_ENV_KEEP))
            open(os.path.join(tmp, ".mnem-ready"), "w").close()
            # Never remove a folder in place: another room on this data dir may finish the same one at any moment.
            # Put ours in; if a folder is there, keep a ready one (theirs), or move an unfinished one aside first.
            for attempt in range(5):
                try:
                    os.replace(tmp, home)
                    break
                except OSError as e:
                    if _ready(home):
                        shutil.rmtree(tmp, ignore_errors=True)
                        break
                    if os.path.isdir(home):
                        aside = f"{home}.partial-old-{secrets.token_hex(4)}"
                        try:
                            os.replace(home, aside)
                            shutil.rmtree(aside, ignore_errors=True)
                            continue
                        except OSError:
                            pass
                    if attempt == 4:                   # Windows: a scanner may hold a new file for a moment
                        raise AppHostError(f"could not put the app's virtualenv in place: {e}") from None
                    time.sleep(0.5 * (attempt + 1))
            return py
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    def _install_wheels(self, venv_home: str, tpy: str, plan: "VenvPlan") -> None:
        """Install exactly the app's wheels for this computer, offline. Each is copied into a folder of the
        virtualenv's own while its SHA-256 is checked against the manifest (pip then sees only checked bytes),
        and pip is run isolated (no config files, no PIP_* environment), with no index, binaries only, and every
        distribution pinned to its hash (`--require-hashes`), from a folder that holds nothing else. The app's
        requirements are then CHECKED against what was installed (never handed to pip: a line in them can never
        install anything), and `pip check` confirms every installed wheel's own dependencies are there."""
        house = os.path.join(venv_home, ".mnem-wheels")
        os.makedirs(house)
        pins: dict = {}
        other_python: dict = {}                      # distribution -> a wheel of it for another Python
        for w in plan.wheels:
            src = os.path.join(plan.code_root, *w["file"].split("/"))
            name = w["file"].rsplit("/", 1)[-1]
            if not _for_this_python(name, plan.pyver):
                other_python.setdefault(wheel_name(name)[0], name)
                continue
            if not os.path.isfile(src) or not _inside(plan.code_root, src):
                raise AppHostError(f"the app names the wheel {w['file']} but it is not among its files")
            dest = os.path.join(house, name)
            h = hashlib.sha256()
            with open(src, "rb") as f, open(dest, "wb") as out:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
                    out.write(chunk)
            if h.hexdigest() != w["sha256"]:
                raise AppHostError(f"the wheel {w['file']} does not match its SHA-256 in mnem-service.json "
                                   f"(it is {h.hexdigest()}); it was changed, and is not installed")
            dist, version = wheel_name(name)
            pins.setdefault((dist, version), []).append(w["sha256"])
        missing = sorted(set(other_python) - {d for d, _v in pins})
        if missing:
            py = wheel_tags(other_python[missing[0]])[0]
            raise AppHostError(f"the app's wheels for {', '.join(missing)} are for Python "
                               f"{', '.join(t[2] + '.' + t[3:] for t in py.split('.'))}; this room runs apps on Python "
                               f"{plan.pyver[0]}.{plan.pyver[1:]}: the app needs wheels for it")
        pinned = os.path.join(venv_home, ".mnem-wheels.txt")
        with open(pinned, "w", encoding="utf-8") as f:
            for (dist, version), hashes in sorted(pins.items()):
                f.write(f"{dist}=={version} " + " ".join(f"--hash=sha256:{h}" for h in hashes) + "\n")
        env = scrubbed_env(dict(OFFLINE_ENV))          # no proxies: there is nothing to reach
        if pins:
            _run([tpy, *PY_FLAGS, "-m", "pip", "install", *OFFLINE_PIP, "--find-links", house, "--require-hashes",
                  "-r", pinned], "installing the app's wheels failed", timeout=900, cwd=venv_home, env=env)
        shutil.rmtree(house, ignore_errors=True)
        if plan.requirements:
            specs = os.path.join(venv_home, ".mnem-requirements.txt")
            with open(specs, "w", encoding="utf-8") as f:
                f.write("\n".join(offline_requirements(plan.requirements)) + "\n")
            _run([tpy, *PY_FLAGS, "-c", _SATISFIED, specs], "the app's wheels do not satisfy its requirements",
                 timeout=120, cwd=venv_home, env=env)
        if pins:
            _run([tpy, *PY_FLAGS, "-m", "pip", "check", "--disable-pip-version-check"],
                 "the app's wheels do not hold every dependency they need", timeout=120, cwd=venv_home, env=env)

    # ── start / stop ───────────────────────────────────────────────────────────────────────────────────────

    def _start_lock(self, aid: str) -> threading.Lock:
        with self._lock:
            return self._starting.setdefault(aid, threading.Lock())

    def venv_in_use(self, aid: str) -> Optional[str]:
        """The venvs/ folder the app's program runs from now (or is restarting from), or None."""
        r = self._running.get(aid)
        return getattr(r, "_venv", None) if r is not None and r.state != "stopped" else None

    def running(self, aid: str, version: str) -> Optional[Running]:
        r = self._running.get(aid)
        if r is not None and r.version == version and r.state == "running" and r.popen.poll() is None:
            return r
        return None

    def start(self, aid: str, version: str, name: str, app_dir: str, vdir: str, code_root: str,
              manifest: dict, *, retry_failed: bool = False, still_current: Callable = None,
              allowed: Callable = None, _restart_of=None) -> Running:
        """The running program for this version, started now if it is not (any other version is stopped first).
        A program marked failed is NOT started again unless `retry_failed` (the person pressed Restart): a visit
        to a broken app gets its failure, not another 30-second attempt. `still_current()` is asked under the
        start lock: False (the app was uninstalled, updated or renamed meanwhile) refuses the start. `allowed(running)`
        returns None or why this version may not run: asked with False under the start lock before every start and
        restart, and with True on the watch while it runs (a reason stops it). Raises
        AppHostError (with the end of its log) when it does not come up healthy in time."""
        with self._start_lock(aid):
            if _restart_of is not None and self._running.get(aid) is not _restart_of:
                raise AppHostError("stopped meanwhile")      # a Stop landed while the restart waited
            r = self.running(aid, version)
            if r is not None:
                return r
            prior_run = self._running.get(aid)
            if (prior_run is not None and prior_run.state == "failed" and prior_run.version == version
                    and not retry_failed):
                raise AppHostError(prior_run.error or "it failed to start")
            if still_current is not None and not still_current():
                raise AppHostError("the app changed while it was starting; visit it again")
            refusal = allowed(False) if allowed is not None else None
            if refusal:
                prior = self._running.get(aid)
                if prior is not None and prior.popen.poll() is not None:   # a dead run waiting to restart
                    self._running.pop(aid, None)
                    _clear_pid(prior._args[3])
                self._refused[aid] = refusal                 # the panel says why it is not running
                raise AppHostError(refusal)
            self._refused.pop(aid, None)
            prior = self._running.get(aid)
            exits = list(prior.exits) if prior is not None else []          # restarts keep counting
            self._stop_one(aid)
            py = self.ensure_venv(app_dir, code_root, manifest)
            cmd = manifest["command"]
            argv = [py if i == 0 else a for i, a in enumerate(cmd["argv"])]
            port, key = free_port(), secrets.token_urlsafe(32)
            # THE APP BRIDGE (docs/app-bridge.md): a token for this run only, for an app whose manifest asked for
            # the room and that the person consented to with it. It dies with the run: a restart makes a new one.
            room_token = secrets.token_urlsafe(32) if (manifest.get("room") and self.room_url) else None
            data = os.path.join(app_dir, "data")
            logs = os.path.join(app_dir, "logs")
            os.makedirs(data, exist_ok=True)
            os.makedirs(logs, exist_ok=True)
            log_path = os.path.join(logs, "app.log")
            env = scrubbed_env({"PORT": str(port), "HOST": "127.0.0.1", "MNEM_SERVICE_KEY": key,
                                "MNEM_SERVICE_DATA": data, "MNEM_SERVICE_NAME": f"{name}.local",
                                "PYTHONUNBUFFERED": "1",
                                **({"MNEM_ROOM_URL": self.room_url, "MNEM_ROOM_TOKEN": room_token}
                                   if room_token else {})})
            _rotate(log_path)
            with open(log_path, "ab") as out:
                out.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} starting {version[:24]} on {port}\n".encode())
                out.flush()
                kw = {"cwd": code_root, "env": env, "stdin": subprocess.DEVNULL, "stdout": out,
                      "stderr": subprocess.STDOUT}
                if os.name == "nt":
                    kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                else:
                    kw["start_new_session"] = True
                popen = self._spawn(argv, **kw)
            _write_pid(app_dir, popen.pid)
            run = Running(aid, version, port, key, popen, time.time(), state="starting", exits=exits,
                          room_token=room_token)
            run._args = (aid, version, name, app_dir, vdir, code_root, manifest)          # for restarts
            run._still_current = still_current
            run._allowed = allowed
            run._venv = os.path.basename(os.path.dirname(os.path.dirname(py)))   # pruning keeps it
            self._running[aid] = run
            if not self._healthy(run, cmd.get("health") or "/", log_path):
                self._terminate(popen, app_dir)
                run.state, run.error = "failed", _tail(log_path) or "it did not answer its health check"
                raise AppHostError(f"{name}.local did not start: {run.error[-1500:]}")
            run.state = "running"
            self._ensure_watcher()
            return run

    def by_room_token(self, token: str) -> Optional[Running]:
        """The LIVE run this app-bridge token was issued to, or None. Compared in constant time against every run
        (there are a handful); a run that is stopped, failed or whose process has exited answers nothing, so a
        token never outlives the program it was handed to."""
        if not token or not isinstance(token, str):
            return None
        want = token.encode("utf-8", "replace")
        found = None
        for r in list(self._running.values()):
            t = r.room_token
            if t and secrets.compare_digest(t.encode(), want) and found is None:
                found = r
        if found is None or found.state not in ("starting", "running") or found.popen.poll() is not None:
            return None
        return found

    def _healthy(self, run: Running, health: str, log_path: str) -> bool:
        deadline = time.monotonic() + self.start_timeout
        url = f"http://127.0.0.1:{run.port}{health}"
        # NO PROXY: a room started with HTTP_PROXY set would otherwise send the key to that proxy
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() < deadline:
            if run.popen.poll() is not None:
                return False
            try:
                req = urllib.request.Request(url, headers={"X-Mnem-Service-Key": run.key})
                with opener.open(req, timeout=2) as resp:
                    if resp.status == 200:
                        return True
            except urllib.error.HTTPError:
                pass
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.1)
        return False

    @staticmethod
    def _terminate(popen, app_dir: Optional[str] = None) -> None:
        """End the program AND everything it started (workers it forked): its whole process group on POSIX (it
        was started in a session of its own), its process tree on Windows.

        A group is signalled only while it is provably ours: the leader is alive (its pid, and so the group id,
        cannot have been reused), or, once the leader has exited, every process still in that group runs from this
        app's folder. A group id whose processes are all gone can belong to someone else by now."""
        if os.name == "nt":
            if popen.poll() is None:
                _kill_tree(popen.pid, hard=False)
                try:
                    popen.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _kill_tree(popen.pid, hard=True)
            return
        if popen.poll() is None:
            _kill_tree(popen.pid, hard=False)
            try:
                popen.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_tree(popen.pid, hard=True)
                try:
                    popen.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    log.warning("apphost: process %s would not end", popen.pid)
        if app_dir is not None and _group_is_ours(popen.pid, app_dir):
            _kill_tree(popen.pid, hard=True)          # workers left in the group (one that ignored TERM)

    def _stop_one(self, aid: str) -> None:
        r = self._running.pop(aid, None)
        if r is not None:
            r.state = "stopped"
            self._terminate(r.popen, r._args[3])
            _clear_pid(r._args[3])

    def stop(self, aid: str, *, version: str = None, why: str = None) -> None:
        """Stop the app's program (with `version`: only if that version is the one it runs; `why`: the reason the
        panel shows)."""
        with self._start_lock(aid):
            r = self._running.get(aid)
            if version is None or (r is not None and r.version == version):
                self._stop_one(aid)
                if why:
                    self._refused[aid] = why
                else:
                    self._refused.pop(aid, None)

    def stop_all(self) -> None:
        self._stop.set()
        for aid in list(self._running):
            try:
                self.stop(aid)
            except Exception as e:  # noqa: BLE001
                log.warning("apphost: stopping %s: %s", aid, e)

    def status(self, aid: str) -> dict:
        r = self._running.get(aid)
        if r is None:
            why = self._refused.get(aid)
            return {"state": "stopped", **({"error": why} if why else {})}
        alive = r.popen.poll() is None
        return {"state": r.state if (alive or r.state in ("failed", "restarting")) else "exited",
                "port": r.port if alive else None, "error": r.error}

    # ── watching ───────────────────────────────────────────────────────────────────────────────────────────

    def _ensure_watcher(self) -> None:
        with self._lock:
            if self._watcher is None or not self._watcher.is_alive():
                self._watcher = threading.Thread(target=self._watch, name="apphost-watch", daemon=True)
                self._watcher.start()

    def _watch(self) -> None:
        while not self._stop.wait(self._watch_every):
            for aid, r in list(self._running.items()):
                if r.state == "running" and r.popen.poll() is None:
                    self._check_allowed(r)
                    continue
                if r.state != "running":
                    continue
                now = time.time()
                if os.name != "nt" and _group_is_ours(r.popen.pid, r._args[3]):
                    _kill_tree(r.popen.pid, hard=True)        # its workers go with it, while the group is still ours
                r.exits = [t for t in r.exits if now - t < CRASH_WINDOW] + [now]
                log_path = os.path.join(r._args[3], "logs", "app.log")
                if len(r.exits) >= CRASH_LIMIT:
                    r.state = "failed"
                    r.error = f"it exited {len(r.exits)} times in {int(CRASH_WINDOW / 60)} minutes:\n" + _tail(log_path)
                    log.warning("apphost: %s gave up after %d exits", aid, len(r.exits))
                    continue
                r.state = "restarting"
                delay = RESTART_BACKOFF[min(len(r.exits) - 1, len(RESTART_BACKOFF) - 1)]
                threading.Thread(target=self._restart_later, args=(r, delay), daemon=True).start()

    def _check_allowed(self, r: Running) -> None:
        """While it runs: a program that may no longer run (its adoption expired or was withdrawn) is stopped, even
        with no one visiting it. The check itself never waits on the network (see services._adoption_refusal)."""
        gate = getattr(r, "_allowed", None)
        if gate is None:
            return
        try:
            why = gate(True)
        except Exception as e:  # noqa: BLE001 — a gate that cannot answer stops nothing
            log.warning("apphost: checking %s: %s", r.aid, e)
            return
        if why:
            log.warning("apphost: stopping %s: %s", r.aid, why)
            r.state, r.error = "stopping", why               # the watch asks once; the next pass skips it

            def stop():
                with self._start_lock(r.aid):
                    if self._running.get(r.aid) is r:
                        self._stop_one(r.aid)
                        self._refused[r.aid] = why
            threading.Thread(target=stop, daemon=True).start()

    def _restart_later(self, r: Running, delay: float) -> None:
        if self._stop.wait(delay):
            return
        try:
            self.start(*r._args, still_current=r._still_current, allowed=getattr(r, "_allowed", None),
                       _restart_of=r)
        except AppHostError as e:
            log.warning("apphost: restarting %s did not happen: %s", r.aid, e)

    @staticmethod
    def reap(apps_root: str) -> list:
        """At start: end programs a previous room left running (it crashed, or was killed): each app folder's
        run.pid names the process group it started. Only a process whose command line still names that app's
        folder is ended, so a reused pid is never touched. Returns the pids ended."""
        ended = []
        if not os.path.isdir(apps_root):
            return ended
        for aid in os.listdir(apps_root):
            app_dir = os.path.join(apps_root, aid)
            pid, room = _read_pid(app_dir)
            if room and room != os.getpid() and _alive(room):
                continue                                # another room on this data dir still runs it: not ours
            if pid and _is_ours(pid, app_dir):
                _kill_tree(pid, hard=False)
                time.sleep(0.2)
                _kill_tree(pid, hard=True)
                ended.append(pid)
            _clear_pid(app_dir)
        return ended


# ── process trees, pid files, logs ─────────────────────────────────────────────────────────────────────────


def _kill_tree(pid: int, *, hard: bool) -> None:
    import signal
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T"] + (["/F"] if hard else []),
                           capture_output=True, timeout=10)
        else:
            os.killpg(pid, signal.SIGKILL if hard else signal.SIGTERM)    # pid == pgid: its own session
    except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
        pass


def _pid_path(app_dir: str) -> str:
    return os.path.join(app_dir, "run.pid")


def _write_pid(app_dir: str, pid: int) -> None:
    try:
        with open(_pid_path(app_dir), "w") as f:
            f.write(f"{pid} {os.getpid()}")              # the program, and the room that started it
    except OSError as e:
        log.warning("apphost: could not write %s: %s", _pid_path(app_dir), e)


def _read_pid(app_dir: str) -> tuple:
    """(program pid, room pid) from run.pid; (None, None) when there is none or it is unreadable."""
    try:
        with open(_pid_path(app_dir)) as f:
            parts = f.read().split()
        return int(parts[0]), (int(parts[1]) if len(parts) > 1 else None)
    except (OSError, ValueError, IndexError):
        return None, None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


# On macOS a framework Python (Homebrew's, python.org's) re-execs a virtualenv's bin/python into the framework's
# Python.app, so `ps` shows that binary, not the app's venvs/ path; the venv path survives only in the process's
# environment (__PYVENV_LAUNCHER__). There `ps -E` appends the environment to the command, and -ww keeps it whole.
_PS_ENV = ("-ww", "-E") if sys.platform == "darwin" else ()


def _group_is_ours(pgid: int, app_dir: str) -> bool:
    """Whether process group `pgid` still has members and every one runs from this app's folder (POSIX)."""
    if os.name == "nt":
        return False
    try:
        out = subprocess.run(["ps", "-A", *_PS_ENV, "-o", "pgid=,command="], capture_output=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    mark = os.path.join(app_dir, "venvs").encode()
    members = [line.strip().split(None, 1) for line in out.splitlines() if line.strip()]
    mine = [m for m in members if m and m[0] == str(pgid).encode()]
    return bool(mine) and all(len(m) > 1 and mark in m[1] for m in mine)


def _clear_pid(app_dir: str) -> None:
    try:
        os.unlink(_pid_path(app_dir))
    except OSError:
        pass


def _is_ours(pid: int, app_dir: str) -> bool:
    """Whether process `pid` is still a program started from `app_dir` (its virtualenv's python), not a reused
    pid. POSIX asks `ps` (with the environment on macOS, see _PS_ENV); elsewhere the room cannot tell and leaves it."""
    if os.name == "nt":
        return False
    try:
        out = subprocess.run(["ps", *_PS_ENV, "-o", "command=", "-p", str(pid)], capture_output=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return os.path.join(app_dir, "venvs").encode() in out


def _rotate(path: str) -> None:
    """Keep one previous log: the app's own output is capped at LOG_MAX per file."""
    try:
        if os.path.getsize(path) > LOG_MAX:
            os.replace(path, path + ".1")
    except OSError:
        pass
