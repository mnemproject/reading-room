"""COMMAND APPS: an installed app that runs a program (docs/desktop-app-plan.md §7.1, §8; R4).

A `kind: "command"` app is a Python program the room runs as a child process and reaches through a reverse proxy
on its own `https://<name>.local` (readingroom/services.py). This module is the supervisor:

    ~/.mnem-reading-room/apps/<id>/
        venvs/<version folder>/   a virtualenv made for that version from its requirements.txt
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
- **Health, restart, give up.** A start waits for the manifest's health path to answer 200; a program that exits
  is restarted with backoff (1, 2, 4 … 60 s), and after 5 exits in 5 minutes it is marked failed with the end of its
  log, until the person starts it again.
"""
from __future__ import annotations

import logging
import os
import secrets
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
#: what pip (only pip, while building a virtualenv) also needs to reach a package index from behind a proxy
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


class AppHost:
    """Starts, watches and stops command apps. `paths(aid)` gives `(app dir, version dir, code root)` for the
    installed version; `spawn` is the process factory (a test passes its own)."""

    def __init__(self, *, spawn: Callable = subprocess.Popen, start_timeout: float = START_TIMEOUT,
                 watch_every: float = 2.0):
        self._spawn = spawn
        self._venv_locks: dict = {}
        self.start_timeout = start_timeout
        self._lock = threading.Lock()
        self._starting: dict = {}          # aid -> Lock (one start at a time per app)
        self._running: dict = {}           # aid -> Running
        self._refused: dict = {}           # aid -> why its last start (or run) was refused, for the panel
        self._stop = threading.Event()
        self._watch_every = watch_every
        self._watcher: Optional[threading.Thread] = None

    # ── the virtualenv ─────────────────────────────────────────────────────────────────────────────────────

    def ensure_venv(self, app_dir: str, vdir: str, code_root: str, manifest: dict) -> str:
        """The python of this version's virtualenv, made now if missing (with pip only when the app has
        requirements). Raises AppHostError with pip's output when the requirements cannot be installed."""
        with self._lock:
            vlock = self._venv_locks.setdefault(os.path.join(app_dir, vdir), threading.Lock())
        with vlock:                                    # one build of one virtualenv at a time
            return self._ensure_venv(app_dir, vdir, code_root, manifest)

    def _ensure_venv(self, app_dir: str, vdir: str, code_root: str, manifest: dict) -> str:
        import venv
        if getattr(sys, "frozen", False):
            # the packaged program has no Python to give an app: a venv made here would run the Reading Room itself
            raise AppHostError("this Reading Room program cannot run app programs yet; the version run from source "
                               "(./setup.sh) can")
        reqs = (manifest["command"].get("python") or {}).get("requirements")
        home = os.path.join(app_dir, "venvs", vdir)
        py = os.path.join(home, "Scripts", "python.exe") if os.name == "nt" else os.path.join(home, "bin", "python")
        marker = os.path.join(home, ".mnem-ready")
        if os.path.isfile(marker) and os.path.isfile(py):
            return py
        tmp = f"{home}.partial-{secrets.token_hex(4)}"
        try:
            venv.EnvBuilder(with_pip=bool(reqs), symlinks=os.name != "nt", clear=True).create(tmp)
            tpy = os.path.join(tmp, "Scripts", "python.exe") if os.name == "nt" else os.path.join(tmp, "bin", "python")
            if reqs:
                req_path = os.path.join(code_root, *reqs.split("/"))
                if not os.path.isfile(req_path):
                    raise AppHostError(f"the app names {reqs} but it is not among its files")
                r = subprocess.run([tpy, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                                    "-r", req_path], capture_output=True, timeout=900, cwd=code_root,
                                   env=scrubbed_env({}, also=PIP_ENV_KEEP))
                if r.returncode != 0:
                    raise AppHostError("installing the app's requirements failed:\n"
                                       + (r.stdout + r.stderr).decode("utf-8", "replace")[-LOG_TAIL:])
            open(os.path.join(tmp, ".mnem-ready"), "w").close()
            import shutil
            if os.path.isdir(home):
                shutil.rmtree(home, ignore_errors=True)
            try:
                os.replace(tmp, home)
            except OSError as e:
                raise AppHostError(f"could not put the app's virtualenv in place: {e}") from None
            return py
        except BaseException:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    # ── start / stop ───────────────────────────────────────────────────────────────────────────────────────

    def _start_lock(self, aid: str) -> threading.Lock:
        with self._lock:
            return self._starting.setdefault(aid, threading.Lock())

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
            py = self.ensure_venv(app_dir, vdir, code_root, manifest)
            cmd = manifest["command"]
            argv = [py if i == 0 else a for i, a in enumerate(cmd["argv"])]
            port, key = free_port(), secrets.token_urlsafe(32)
            data = os.path.join(app_dir, "data")
            logs = os.path.join(app_dir, "logs")
            os.makedirs(data, exist_ok=True)
            os.makedirs(logs, exist_ok=True)
            log_path = os.path.join(logs, "app.log")
            env = scrubbed_env({"PORT": str(port), "HOST": "127.0.0.1", "MNEM_SERVICE_KEY": key,
                                "MNEM_SERVICE_DATA": data, "MNEM_SERVICE_NAME": f"{name}.local",
                                "PYTHONUNBUFFERED": "1"})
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
            run = Running(aid, version, port, key, popen, time.time(), state="starting", exits=exits)
            run._args = (aid, version, name, app_dir, vdir, code_root, manifest)          # for restarts
            run._still_current = still_current
            run._allowed = allowed
            self._running[aid] = run
            if not self._healthy(run, cmd.get("health") or "/", log_path):
                self._terminate(popen, app_dir)
                run.state, run.error = "failed", _tail(log_path) or "it did not answer its health check"
                raise AppHostError(f"{name}.local did not start: {run.error[-1500:]}")
            run.state = "running"
            self._ensure_watcher()
            return run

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
