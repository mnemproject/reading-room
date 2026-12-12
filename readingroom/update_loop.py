"""Updates for an install from the ZIP (`./setup.sh`, then `.venv/bin/readingroom serve`): R3 of the auto-update
plan (mnem-archivist docs/auto-update-build-plan.md, track R).

The desktop program updates itself (readingroom/desktop.py `Updater`): it is the shell, the room its child. An
install from the zip has no shell around it, so `readingroom serve` does the same job for itself, with the same
signed feed, the same checks and the same sequence (`updates.apply_payload`):

    <data dir>/payload/{current,previous,next}      as the desktop's (readingroom/updates.py)
    <data dir>/payload/trial.json                   a payload swapped in and not yet seen healthy here
    <data dir>/payload/last-failed.json             the last update that failed here: which version, and why

**WHICH ROOM RUNS.** `serve` starts (`boot`) by asking `updates.current_payload` whether a signed, self-tested
payload newer than this install is in place. If one is, the process re-executes itself with that payload first on
`PYTHONPATH` (its `readingroom/` and its vendored archivist services; no bytecode is read or written for it), so
every import of the room comes from the verified files. Otherwise the install's own room serves.

**AN UPDATE**, on the person's press (the page's Update, `POST /api/updates/apply`): download, verify, unpack,
self-test in a child started on the payload, swap in, then re-execute (`os.execve`). The new process is on TRIAL
(`trial.json`): it must answer its own `/healthz` within `updates.HEALTH_DEADLINE`. If it does, the line's floor
rises and the trial ends. If it does not, or raises while starting, or the process dies before answering (the next
start finds the trial still open), the payload is marked bad, the previous room is switched back in, and the install
re-executes on it.

**WHAT AN INSTALL FOLLOWS.** The line its build names (`readingroom/_build.py`, written by the build): an install
from the nightly zip follows `nightly` until the person picks another line on the page. A checkout (no
`_build.py`, or a `source` one) is never updated by this: it updates with git.

**A PAYLOAD THAT NEEDS A NEWER INSTALL.** A release whose `shell_min` is newer than this program's `SHELL`, or a
payload whose self-test finds a module this `.venv` does not carry, is the `shell` state: "download the new zip and
run ./setup.sh". It is never marked bad.

**FOR TESTS AND DRY RUNS**, `MNEM_UPDATE_FEED` (a feed URL, `file://` allowed) and `MNEM_UPDATE_KEY` (its line's
public key) replace the built-in feed and key for every line. Whoever can set this program's environment already
owns the machine.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Callable, Optional

from . import BUILD, __version__, updates

FEED_ENV = "MNEM_UPDATE_FEED"
KEY_ENV = "MNEM_UPDATE_KEY"
#: Set on the re-executed process: the payload folder it was started on.
PAYLOAD_ENV = "MNEM_ROOM_PAYLOAD"
#: Set on the re-executed process: the environment variables `payload_env` changed, as they were before.
BASE_ENV = "MNEM_ROOM_BASE_ENV"
#: The variables `payload_env` sets.
#: (`MNEM_ARCHIVIST_ROOT` is dropped: a payload runs on the archivist it carries, never a named checkout.)
_ENV_KEYS = ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "MNEM_ARCHIVIST_ROOT", PAYLOAD_ENV)
TRIAL_FILE = "trial.json"
FAILED_FILE = "last-failed.json"
#: The services the vendored archivist carries (readingroom/archivist.py `_SERVICES`), each put on PYTHONPATH.
SERVICES = ("content", "mnembook", "bootstrap", "physical", "index", "intake")
SELFTEST_TIMEOUT = 120
#: Exit status of the self-test child when the payload needs a module this install does not carry.
NEEDS_SHELL = 3

#: How a re-executed process starts the room: never with the working directory first on sys.path (`-c` puts it
#: there as '' unless PYTHONSAFEPATH is set, when sys.path[0] is already the payload and must stay), so the room comes from PYTHONPATH (the payload) or the install, never from wherever `serve` was typed.
BOOT = "import sys; sys.path[:1] == [''] and sys.path.pop(0); sys.argv[0] = 'readingroom'; from readingroom.server import main; main()"

#: The self-test child (run on the payload's PYTHONPATH): `updates.selftest`, and a module missing from both the
#: payload and this install is told apart (exit NEEDS_SHELL) from a payload that is simply broken.
SELFTEST = r"""
import json, os, sys
if sys.path[:1] == [""]:
    sys.path.pop(0)
payload, data = sys.argv[1], sys.argv[2]
try:
    from readingroom import updates
    print(json.dumps(updates.selftest(payload, data)))
except ModuleNotFoundError as e:
    top = (e.name or "").split(".")[0]
    services = os.path.join(payload, "vendor", "mnem-archivist", "services")
    places = [payload] + [os.path.join(services, s) for s in (os.listdir(services) if os.path.isdir(services) else [])]
    if top and not any(os.path.exists(os.path.join(p, top)) or os.path.exists(os.path.join(p, top + ".py"))
                       for p in places):
        print(f"missing {top}")
        sys.exit(3)
    raise
"""


# ── which install this is ─────────────────────────────────────────────────────────────────────────────────

def updatable(build: Optional[dict] = None) -> bool:
    """An install from a build (the nightly zip, a payload) updates itself; a checkout and the packaged desktop
    program (which updates as the shell, readingroom/desktop.py) do not."""
    build = BUILD if build is None else build
    # Windows: os.execve neither replaces the process nor quotes its arguments, so the restart cannot work there
    # (a spawn-based restart would); a Windows install updates by downloading the new zip
    return build.get("line") in updates.LINES and not getattr(sys, "frozen", False) and os.name != "nt"


def feeds_and_keys(env=None) -> tuple:
    """`(feeds, keys)` per line: the built-in ones, or `MNEM_UPDATE_FEED` + `MNEM_UPDATE_KEY` for every line."""
    env = os.environ if env is None else env
    feed, key = env.get(FEED_ENV, ""), env.get(KEY_ENV, "")
    if feed or key:
        if not (feed and key):
            raise updates.UpdateError(f"{FEED_ENV} and {KEY_ENV} go together")
        return {line: feed for line in updates.LINES}, {line: key for line in updates.LINES}
    return dict(updates.FEEDS), dict(updates.PUBLIC_KEYS)


def ensure_line(data_dir: str, build: Optional[dict] = None) -> None:
    """An install with no update settings yet follows the line its build names (the nightly zip: `nightly`)."""
    build = BUILD if build is None else build
    if build.get("line") in updates.LINES and not os.path.exists(os.path.join(data_dir, updates.SETTINGS_FILE)):
        updates.write_settings(data_dir, line=build["line"])


# ── starting on the payload ───────────────────────────────────────────────────────────────────────────────

def payload_env(folder: str, env=None) -> dict:
    """The environment a process started on `folder` gets: the payload's room and archivist services first on
    PYTHONPATH, no bytecode read or written for them, and the variables it changed kept to undo it (`base_env`)."""
    env = dict(os.environ if env is None else env)
    base = base_env(env)
    folder = os.path.realpath(folder)
    services = os.path.join(folder, "vendor", "mnem-archivist", "services")
    paths = [folder] + [os.path.join(services, s) for s in SERVICES]
    if base.get("PYTHONPATH"):
        paths.append(base["PYTHONPATH"])
    out = dict(base)
    out.pop("MNEM_ARCHIVIST_ROOT", None)
    out.update(PYTHONPATH=os.pathsep.join(paths), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPYCACHEPREFIX=os.path.join(folder, ".no-bytecode"))
    out[PAYLOAD_ENV] = folder
    out[BASE_ENV] = json.dumps({k: base.get(k) for k in _ENV_KEYS})
    return out


def base_env(env=None) -> dict:
    """`env` as it was before `payload_env` (itself, when it was not made by `payload_env`)."""
    env = dict(os.environ if env is None else env)
    raw = env.pop(BASE_ENV, None)
    if raw is None:
        return env
    try:
        was = json.loads(raw)
    except ValueError:
        was = {}
    for k in _ENV_KEYS:
        if isinstance(was, dict) and isinstance(was.get(k), str):
            env[k] = was[k]
        else:
            env.pop(k, None)
    return env


def _exec(argv: list, env: dict, execve: Callable = os.execve) -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    execve(sys.executable, [sys.executable, "-c", BOOT, *argv], env)


def read_trial(data_dir: str) -> Optional[dict]:
    try:
        with open(os.path.join(updates.payload_root(data_dir), TRIAL_FILE), encoding="utf-8") as f:
            t = json.load(f)
    except (OSError, ValueError):
        return None
    if not (isinstance(t, dict) and updates.parse_version(t.get("version")) and t.get("line") in updates.LINES
            and type(t.get("attempts")) is int):
        return None
    return t


def write_trial(data_dir: str, version: str, line: str, attempts: int = 0) -> None:
    updates._write_private(os.path.join(updates.payload_root(data_dir), TRIAL_FILE),
                           json.dumps({"version": version, "line": line, "attempts": attempts}).encode())


def clear_trial(data_dir: str, version: Optional[str] = None) -> None:
    """End the trial (only `version`'s, when given: a newer trial written meanwhile is not this one to end)."""
    if version is not None and (read_trial(data_dir) or {}).get("version") != version:
        return
    try:
        os.remove(os.path.join(updates.payload_root(data_dir), TRIAL_FILE))
    except OSError:
        pass


def read_failed(data_dir: str) -> dict:
    """`{version, line, why, at}` of the last update that failed here, or {}."""
    try:
        with open(os.path.join(updates.payload_root(data_dir), FAILED_FILE), encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def record_failed(data_dir: str, version: str, line, why: str) -> None:
    updates._write_private(os.path.join(updates.payload_root(data_dir), FAILED_FILE), json.dumps(
        {"version": version, "line": line, "why": str(why)[:300], "at": int(time.time())}, sort_keys=True).encode())


def fail_trial(data_dir: str, trial: dict, why: str) -> None:
    """The payload on trial did not come up: mark it bad, switch the previous room back in (only when the trial's
    payload is still the current one), end the trial and say so."""
    print(f"reading-room: the update to {trial['version']} did not come up ({why}): switching back", flush=True)
    updates.mark_bad(data_dir, trial["version"], trial["line"])
    cur = os.path.join(updates.payload_root(data_dir), "current")
    if updates.read_record(cur).get("version") == trial["version"]:
        updates.swap_back(data_dir)
    clear_trial(data_dir, trial["version"])
    record_failed(data_dir, trial["version"], trial["line"], why)


def confirm_trial(data_dir: str, trial: dict) -> None:
    """The payload on trial answered: the line's floor rises (nothing older is offered again), the trial ends."""
    try:
        updates.raise_floor(data_dir, trial["line"], trial["version"])
    except Exception as e:  # noqa: BLE001 — the swap stands; a floor that cannot be written stops checks
        print(f"reading-room: recording the update floor: {e}", flush=True)
    clear_trial(data_dir, trial["version"])
    print(f"reading-room: now running {trial['version']}", flush=True)


def boot(data_dir: str, argv: list, *, env=None, execve: Callable = os.execve, keys: Optional[dict] = None,
         build: Optional[dict] = None) -> Optional[str]:
    """Called first by `serve`. Settles an open trial, then, when a verified payload newer than this install is in
    place, re-executes on it (never returns). Returns the payload this process already runs on, or None for the
    install's own room. Does nothing for a checkout or the desktop program."""
    env = os.environ if env is None else env
    build = BUILD if build is None else build
    if not updatable(build):
        return None
    if env.get(PAYLOAD_ENV):
        return env[PAYLOAD_ENV]                                # started on it by the boot below
    if keys is None:
        try:
            keys = feeds_and_keys(env)[1]
        except updates.UpdateError as e:
            print(f"reading-room: updates: {e}", flush=True)
            return None
    updates.tidy(data_dir)
    trial = read_trial(data_dir)
    if trial is not None:
        if trial["attempts"] >= 1:
            fail_trial(data_dir, trial, "the room stopped before it answered")
            trial = None
        else:
            write_trial(data_dir, trial["version"], trial["line"], trial["attempts"] + 1)
    cur = updates.current_payload(data_dir, builtin=build["version"], keys=keys)
    if trial is not None and (cur is None or updates.read_record(cur).get("version") != trial["version"]):
        fail_trial(data_dir, trial, "it is not a payload this install can run")
        cur = updates.current_payload(data_dir, builtin=build["version"], keys=keys)
    if cur is None:
        return None
    print(f"reading-room: starting on payload {updates.read_record(cur).get('version')}", flush=True)
    _exec(argv, payload_env(cur, env), execve)
    return cur                                                 # only a test's execve returns


def shutting_down(data_dir: str, argv: list, *, came_up: bool, env=None, execve: Callable = os.execve) -> None:
    """`serve` is ending while its payload is on trial. `came_up`: every server started and the room is stopping on
    purpose (Ctrl-C, a signal), which says nothing about the payload: the attempt is not counted and the next start
    tries it again. Otherwise the room never came up (the app's lifespan raised after `create_app`, and uvicorn
    exits): that is the payload's failure, the same as `startup_failed`: marked bad, switched back, and the install
    re-executes on what is current now (never returns)."""
    env = os.environ if env is None else env
    trial = read_trial(data_dir)
    if not env.get(PAYLOAD_ENV) or trial is None:
        return
    if came_up:
        if trial["attempts"] >= 1:
            write_trial(data_dir, trial["version"], trial["line"], 0)
        return
    fail_trial(data_dir, trial, "it did not come up (its startup failed)")
    _exec(argv, base_env(env), execve)


def startup_failed(data_dir: str, argv: list, error: BaseException, *, env=None,
                   execve: Callable = os.execve) -> None:
    """The room raised while starting. On a payload under trial: fail the trial and re-execute on the install
    (which picks the previous payload, if any). Otherwise nothing: the caller re-raises."""
    env = os.environ if env is None else env
    trial = read_trial(data_dir)
    if not env.get(PAYLOAD_ENV) or trial is None:
        return
    fail_trial(data_dir, trial, f"it raised while starting ({type(error).__name__}: {error})")
    _exec(argv, base_env(env), execve)


# ── the loop: check, offer, apply ─────────────────────────────────────────────────────────────────────────

class _ExecFailed(Exception):
    """os.execve raised: the swap was undone and this process goes on serving the old room."""


class UpdateLoop:
    """`serve`'s updater: checks the line's feed now and every `updates.CHECK_EVERY`, writes what it found where
    the page reads it (`update-status.json`, `program: serve`), and applies an update on the person's press."""

    def __init__(self, data_dir: str, *, argv: list, port: int, host: str = "127.0.0.1", feeds=None, keys=None,
                 env=None, run: Callable = subprocess.run, execve: Callable = os.execve,
                 before_exec: Callable = lambda: None, running: str = __version__,
                 health_deadline: Optional[float] = None):
        env = os.environ if env is None else env
        self.data_dir, self.argv, self.port, self.host = data_dir, list(argv), port, host
        try:
            f, k = feeds_and_keys(env)
            self.error = ""
        except updates.UpdateError as e:
            f, k, self.error = {}, {}, str(e)
        self.feeds = dict(f if feeds is None else feeds)
        self.keys = dict(k if keys is None else keys)
        self.env, self._run, self._execve, self.before_exec = dict(env), run, execve, before_exec
        self.running = running
        self.health_deadline = updates.HEALTH_DEADLINE if health_deadline is None else health_deadline
        self.offer: Optional[updates.Offer] = None
        self.note, self.busy, self.checked_at = "", False, 0.0
        self.needs_setup = ""                     # a version whose self-test found a module this install lacks
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopped = threading.Event()

    @property
    def line(self) -> str:
        return updates.read_settings(self.data_dir)["line"]

    @property
    def enabled(self) -> bool:
        line = self.line
        return bool(self.feeds.get(line) and self.keys.get(line))

    # what the page reads
    def status(self) -> dict:
        o = self.offer
        return {"pid": os.getpid(), "program": "serve", "enabled": self.enabled, "busy": self.busy,
                "note": self.note, "line": self.line, "checked": bool(self.checked_at), "running": self.running,
                "at": int(time.time()), "build": dict(BUILD), "needs_setup": self.needs_setup,
                "failed": read_failed(self.data_dir),
                "offer": {"version": o.version, "notes": o.notes, "kind": o.kind} if o is not None else None}

    def publish(self) -> None:
        try:
            updates.write_status(self.data_dir, self.status())
        except Exception as e:  # noqa: BLE001 — the page not knowing is one line in the log, never a stop
            print(f"reading-room: writing the update status: {e}", flush=True)

    def check(self) -> None:
        """Read the feed and judge it; never raises."""
        self.checked_at = time.monotonic()
        line = self.line
        if self.error or not self.enabled:
            self.offer, self.note = None, self.error or f"Updates are off in this build ({line} line)"
            self.publish()
            return
        if self.busy:
            return
        try:
            offer = updates.check(line=line, running=self.running, feeds=self.feeds, keys=self.keys,
                                  bad=updates.bad_versions(self.data_dir),
                                  floor=updates.read_floor(self.data_dir).get(line, ""))
        except Exception as e:  # noqa: BLE001 — a failed check is one line in the log
            print(f"reading-room: checking for updates: {e}", flush=True)
            self.note = f"Could not check for updates ({str(e)[:120]})"
            self.publish()
            return
        with self.lock:
            if self.busy:
                return
            if offer is not None and offer.line != self.line:
                offer = None                                # the line changed while the feed was read
            self.offer = offer
            if offer is not None and offer.kind == "shell":
                self.note = f"Reading Room {offer.version} needs a new install: download it and run ./setup.sh"
            elif offer is not None and offer.version == self.needs_setup:
                self.note = f"Reading Room {offer.version} needs a module this install lacks: run ./setup.sh"
            else:
                self.note = "" if offer else f"Up to date ({self.running}, {line} line)"
        self.publish()

    def check_now(self) -> None:
        self.wake.set()

    def settings_changed(self) -> None:
        """The person changed the settings on the page: an offer from another line is dropped at once, and the
        (possibly new) line is checked now."""
        # never waits for the lock: an update in flight holds it through download and self-test, and this runs on
        # the page's request (apply refuses an offer from another line itself)
        if self.lock.acquire(blocking=False):
            try:
                if self.offer is not None and self.offer.line != self.line:
                    self.offer, self.note = None, ""
            finally:
                self.lock.release()
            self.publish()
        self.check_now()

    def run_forever(self) -> None:
        while not self.stopped.is_set():
            self.check()
            self.wake.wait(updates.CHECK_EVERY)
            self.wake.clear()

    # the swap
    def selftest(self, folder: str) -> None:
        out = self._run([sys.executable, "-c", SELFTEST, folder, self.data_dir], env=payload_env(folder, self.env),
                        capture_output=True, text=True, timeout=SELFTEST_TIMEOUT)
        if out.returncode == NEEDS_SHELL:
            raise updates.ShellNeeded(f"it needs {(out.stdout or '').strip().split()[-1]}, which this install "
                                      "does not carry: download the new zip and run ./setup.sh")
        if out.returncode != 0:
            raise RuntimeError(f"it did not pass its self-test: {(out.stderr or out.stdout).strip()[-500:]}")

    def restart(self) -> None:
        """Re-execute on whatever is current now: the install's own boot, which starts the payload."""
        try:
            self.before_exec()
        except Exception as e:  # noqa: BLE001 — a cleanup that fails must not leave the swap half done
            print(f"reading-room: before restarting: {e}", flush=True)
        _exec(self.argv, base_env(self.env), self._execve)

    def apply(self, version: str) -> bool:
        """Update to `version`, which must be what is offered now (what the person was shown)."""
        if not self.lock.acquire(blocking=False):
            return False
        offer = self.offer
        try:
            if offer is None or offer.kind != "payload" or offer.version != version \
                    or offer.version == self.needs_setup:
                return False
            self.busy = True

            def note(text: str) -> None:
                self.note = text
                self.publish()

            def start(swapped: bool) -> None:
                if swapped:
                    write_trial(self.data_dir, offer.version, offer.line)
                    self.note = f"Restarting on {offer.version}…"
                    self.publish()
                    try:
                        self.restart()                      # never returns
                    except OSError as e:
                        # the exec itself failed: this process still serves the old room, so undo the swap
                        clear_trial(self.data_dir, offer.version)
                        updates.swap_back(self.data_dir)
                        raise _ExecFailed(str(e)) from None

            if offer.line != self.line:
                self.offer = None                           # the person moved to another line meanwhile
                return False
            try:
                done = updates.apply_payload(offer, self.data_dir, feed=self.feeds.get(offer.line) or "",
                                             keys=self.keys, selftest=self.selftest, stop=lambda: None,
                                             start=start, healthy=lambda: True, note=note)
            except _ExecFailed as e:
                self.note = f"Could not restart on {offer.version} ({str(e)[:80]}); kept {self.running}"
                return False
            if done.ok:
                self.offer, self.note = None, f"Updated to {offer.version}"
                return True
            if done.shell:
                self.needs_setup = offer.version
                self.note = f"Reading Room {offer.version} needs a module this install lacks: run ./setup.sh"
            elif done.broken:
                self.offer = None
                record_failed(self.data_dir, offer.version, offer.line, done.why)
                self.note = f"Update to {offer.version} failed; kept {self.running}"
            else:
                self.note = f"Could not update to {offer.version} just now ({done.why[:80]}); kept {self.running}"
            return False
        finally:
            self.busy = False
            self.lock.release()
            self.publish()

    def apply_later(self, version: str) -> None:
        threading.Thread(target=self.apply, args=(version,), name="reading-room-update", daemon=True).start()

    # the trial of the payload this process started on
    def healthz(self) -> Optional[dict]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"http://{self.host}:{self.port}/healthz", timeout=2) as r:
                return json.loads(r.read()) if r.status == 200 else None
        except Exception:  # noqa: BLE001 — not yet
            return None

    def watch_trial(self) -> None:
        """When this process runs a payload under trial: confirm it once it answers as that version, or fail it
        (and re-execute on the install) when it has not within the deadline."""
        trial = read_trial(self.data_dir)
        if trial is None or not self.env.get(PAYLOAD_ENV):
            return
        end = time.monotonic() + self.health_deadline
        while time.monotonic() < end and not self.stopped.is_set():
            got = self.healthz()
            if got and got.get("version") == trial["version"]:
                confirm_trial(self.data_dir, trial)
                self.note = f"Updated to {trial['version']}"
                self.publish()
                return
            time.sleep(0.5)
        if self.stopped.is_set():
            return
        fail_trial(self.data_dir, trial, "it did not answer in time")
        self.restart()

    def start(self) -> "UpdateLoop":
        self.publish()
        threading.Thread(target=self.watch_trial, name="reading-room-trial", daemon=True).start()
        threading.Thread(target=self.run_forever, name="reading-room-updates", daemon=True).start()
        return self


def start(app, data_dir: str, *, argv: list, port: int, host: str, before_exec: Callable) -> Optional[UpdateLoop]:
    """Start `serve`'s updater for an install that updates itself, and hang it on the app for the page."""
    if not updatable():
        return None
    ensure_line(data_dir)
    loop = UpdateLoop(data_dir, argv=argv, port=port, host=host if host not in ("0.0.0.0", "::") else "127.0.0.1",
                      before_exec=before_exec).start()
    app.state.update_loop = loop
    return loop
