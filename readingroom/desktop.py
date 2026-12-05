"""The Reading Room as a desktop program (docs/desktop-app-plan.md §9, R5): a menu-bar / tray icon, a log file,
and one room per person. What a double-click on `Reading Room.app` starts.

Ported from an earlier dashboard's desktop program, written by Rodrigo Marques; its
shape is kept: the server runs as a supervised child of the program, the icon's menu is how it is opened and
how it stops, everything it would print goes to a log, and a second start opens the browser on the first.
What differs: no Tk window (the menu carries everything, and Quit from it is the one way out), the room's own
https listener and `.local` hosts, and a Services menu listing the apps installed in the room.

**THE SERVER IS A CHILD PROCESS** (`<program> serve …`, the same executable): a crash in the room cannot take
the icon with it, and Quit stops the room the way Ctrl-C does (SIGTERM on macOS and Linux; Windows is R7).

**EVERYTHING IT WOULD HAVE PRINTED GOES TO A LOG FILE**, one per run under `<data dir>/logs/` (the newest
`KEEP_LOGS` are kept), readable by this user only. "Show logs" reveals the newest one.

**ONE ROOM.** A running program records its pid, ports and address in `<data dir>/desktop.json`. Starting the
program again while that process is alive and its port answers opens the browser on it instead. Another
process asks it to Quit through `<data dir>/desktop-quit` (`reading-room quit`, what an installer runs first).

The data dir is the room's own (`Config.data_dir`, `~/.mnem-reading-room`); the vault is never touched.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from typing import Callable, Optional

from . import __version__

TITLE = "Reading Room"
HOST = "127.0.0.1"
PORT = 8377
TLS_PORT = 8443
KEEP_LOGS = 10
#: Where the menu-bar / tray icon exists (GNOME shows none: Linux runs the room in a terminal for now).
TRAY_PLATFORMS = ("darwin", "win32")
#: How long Quit waits for the room to stop before it is killed.
SHUTDOWN_GRACE = 10.0
ICONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", "static", "desktop")


# ── where ──────────────────────────────────────────────────────────────────────────────────────────────────

def state_dir() -> str:
    from .wiring import Config
    return Config.from_env().resolved_data_dir


def run_file(base: Optional[str] = None) -> str:
    return os.path.join(base or state_dir(), "desktop.json")


def quit_file(base: Optional[str] = None) -> str:
    return os.path.join(base or state_dir(), "desktop-quit")


def log_dir(base: Optional[str] = None) -> str:
    return os.path.join(base or state_dir(), "logs")


def new_log(base: Optional[str] = None, now: Optional[float] = None) -> str:
    """A fresh log file's path for this run, after removing all but the newest `KEEP_LOGS - 1` old ones."""
    d = log_dir(base)
    os.makedirs(d, mode=0o700, exist_ok=True)
    old = sorted(f for f in os.listdir(d) if f.startswith("reading-room-") and f.endswith(".log"))
    for f in old[:max(0, len(old) - (KEEP_LOGS - 1))]:
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    path = os.path.join(d, f"reading-room-{stamp}.log")
    n = 1
    while os.path.exists(path):                       # two starts in one second keep both logs
        n += 1
        path = os.path.join(d, f"reading-room-{stamp}-{n}.log")
    return path


# ── one room ───────────────────────────────────────────────────────────────────────────────────────────────

def is_listening(port: int, host: str = HOST) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259                    # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write_private(path: str, data: bytes) -> None:
    """Write `path` atomically, readable by this user only."""
    import tempfile
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def running(base: Optional[str] = None) -> Optional[dict]:
    """The record of a room this person's program already runs, or None. Both must hold: its process is
    alive AND its port answers; a stale file, or another program on the port, is not it."""
    try:
        with open(run_file(base), encoding="utf-8") as f:
            rec = json.load(f)
        pid, port, url = int(rec["pid"]), int(rec["port"]), str(rec["url"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if pid == os.getpid() or not pid_alive(pid) or not is_listening(port):
        return None
    return {**rec, "pid": pid, "port": port, "url": url}


def write_run_file(port: int, tls_port: int, url: str, base: Optional[str] = None) -> None:
    _write_private(run_file(base), json.dumps({"pid": os.getpid(), "port": port, "tls_port": tls_port,
                                               "url": url, "version": __version__}).encode())


def clear_run_file(base: Optional[str] = None) -> None:
    """Remove the run file, only if it is still OURS (a later program may have written its own)."""
    path = run_file(base)
    try:
        with open(path, encoding="utf-8") as f:
            if int(json.load(f).get("pid", 0)) != os.getpid():
                return
        os.remove(path)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def quit_requested(base: Optional[str] = None) -> bool:
    """Whether a Quit has been asked of THIS process (the request names its pid); consumes the request."""
    path = quit_file(base)
    try:
        with open(path, encoding="utf-8") as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return False
    if pid != os.getpid():
        return False
    try:
        os.remove(path)
    except OSError:
        pass
    return True


def request_quit(timeout: float = 60.0, base: Optional[str] = None) -> int:
    """`reading-room quit`: ask the running program to Quit (exactly its own Quit, so the room shuts down
    cleanly) and wait until it is gone. What an installer runs before it replaces the program. 0 once nothing
    runs; 1 if it still runs after `timeout`."""
    try:
        with open(run_file(base), encoding="utf-8") as f:
            pid = int(json.load(f)["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        pid = 0
    if not pid_alive(pid):
        print("No Reading Room is running.")
        return 0
    _write_private(quit_file(base), str(pid).encode())
    print("Asked the Reading Room to quit…", flush=True)
    deadline = time.monotonic() + timeout
    while pid_alive(pid):
        if time.monotonic() > deadline:
            try:
                os.remove(quit_file(base))             # not left for a later program that reuses the pid
            except OSError:
                pass
            print("The Reading Room is still running: quit it from its menu.", file=sys.stderr)
            return 1
        time.sleep(0.25)
    print("The Reading Room has quit.")
    return 0


def reveal(path: str) -> None:
    """Show `path` in the system's file browser."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        elif os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
    except OSError:
        pass


# ── the room, as a child ───────────────────────────────────────────────────────────────────────────────────

def frozen() -> bool:
    """Whether this is the packaged program (PyInstaller) rather than a run from source."""
    return bool(getattr(sys, "frozen", False))


def program(payload: Optional[str] = None) -> list:
    """This program, as a command: the packaged program itself (running `payload` when one is given; see
    packaging/reading-room.py), or from source, the module."""
    if frozen():
        return [sys.executable] + (["--payload", payload] if payload else [])
    return [sys.executable, "-m", "readingroom.desktop"]


def server_command(port: int, tls_port: int, payload: Optional[str] = None) -> list:
    """How to start the room. The room is told this program's pid and stops when it is gone, however this
    program ends (Quit, an Apple-event quit, Force Quit, a crash): a room never outlives its icon."""
    return program(payload) + ["serve", "--port", str(port), "--tls-port", str(tls_port), "--local-tls",
                               PARENT_FLAG, str(os.getpid())]


PARENT_FLAG = "--desktop-parent"
#: How often the room checks that the desktop program that started it is still there.
PARENT_EVERY = 1.0


def exit_with_parent(parent: int, every: float = PARENT_EVERY, *, alive: Callable = None,
                     stop: Callable = None) -> threading.Thread:
    """In the room: a daemon thread that stops the room (as Ctrl-C does, then hard after 15 s) once the desktop
    program `parent` is gone, or this process has been handed to another parent."""
    alive = alive or (lambda: pid_alive(parent) and (os.name == "nt" or os.getppid() == parent))

    def default_stop():
        print("reading-room: the desktop program is gone; stopping the room", flush=True)
        try:
            os.kill(os.getpid(), signal.SIGINT)
        except OSError:
            pass
        time.sleep(15)
        os._exit(0)

    def run():
        while alive():
            time.sleep(every)
        (stop or default_stop)()

    t = threading.Thread(target=run, name="reading-room-parent", daemon=True)
    t.start()
    return t


class Room:
    """The room's process: started, watched, stopped. `spawn` is the process factory (a test passes its own)."""

    def __init__(self, cmd: list, log, *, spawn: Callable = subprocess.Popen, env: Optional[dict] = None):
        self.cmd, self.log, self._spawn, self.env = cmd, log, spawn, env
        self.proc = None
        self.started_at = 0.0
        self.stopping = False
        self.became_healthy = False

    def start(self) -> None:
        kw = {"stdin": subprocess.DEVNULL, "stdout": self.log, "stderr": subprocess.STDOUT}
        if self.env is not None:
            kw["env"] = self.env
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kw["start_new_session"] = True            # its own group: a hard stop takes what it started with it
        self.stopping = False
        self.proc = self._spawn(self.cmd, **kw)
        self.started_at = time.monotonic()
        self.became_healthy = False                    # set by the watch once the room answered after this start

    @property
    def exit_status(self) -> Optional[int]:
        return None if self.proc is None else self.proc.poll()

    @property
    def done(self) -> bool:
        return self.proc is not None and self.proc.poll() is not None

    def stop(self, grace: float = SHUTDOWN_GRACE) -> None:
        """Ask the room to stop as Ctrl-C would, then kill it if it has not stopped within `grace`."""
        self.stopping = True
        p = self.proc
        if p is None or p.poll() is not None:
            return
        try:
            if os.name == "nt":
                p.terminate()
            else:
                p.send_signal(signal.SIGTERM)
            p.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            return
        try:
            if os.name == "nt":
                p.kill()
            else:
                os.killpg(p.pid, signal.SIGKILL)       # the room and anything it started (dns-sd, app programs)
            p.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"reading-room: the room did not stop ({type(e).__name__})", flush=True)


# ── what the menu shows ────────────────────────────────────────────────────────────────────────────────────

PF_SCRIPT = "/Library/Application Support/mnem/mnem-room-pf.sh"
_LABEL = __import__("re").compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def forwarded_port(script: str = PF_SCRIPT) -> Optional[int]:
    """The port the installer's 443 forward goes to (its root-owned script says), or None without one."""
    import re
    try:
        text = open(script, encoding="utf-8").read()
    except OSError:
        return None
    m = re.search(r"^PORT=(\d{1,5})$", text, re.M) or re.search(r"-> 127\.0\.0\.1 port (\d{1,5})", text)
    return int(m.group(1)) if m else None


def https_base(name: str, tls_port: int, *, forwarded: Callable = forwarded_port) -> str:
    """`https://<name>.local`, without a port only when the 443 forward goes to THIS room's https port (another
    room on this computer may hold the forward)."""
    return f"https://{name}.local" if forwarded() == tls_port and is_listening(443) \
        else f"https://{name}.local:{tls_port}"


def installed_apps(port: int, timeout: float = 2.0) -> list:
    """`[(title, name), …]` of the apps installed in the room, asked of the room itself; [] when it cannot say."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # loopback: never a proxy
        with opener.open(f"http://{HOST}:{port}/api/services", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — a room that is starting, or busy, shows no apps for now
        return []
    rows = data.get("services") if isinstance(data, dict) else data
    out = []
    for row in rows or []:
        if isinstance(row, dict) and isinstance(row.get("name"), str) and _LABEL.match(row["name"]):
            out.append((str(row.get("title") or row["name"]), row["name"]))
    return sorted(out)


def builtin_version() -> str:
    """The payload version the program was built with (`PAYLOAD.json` beside the program's own files)."""
    from . import updates
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return str(updates.read_record(here).get("version") or "")


#: A room that stops this soon after starting on a payload did not start on it: the shell switches back.
LAUNCH_GRACE = 30.0


class Updater:
    """The desktop program's side of readingroom/updates.py: check the feed, offer, and on the person's word swap
    the payload in, self-test it, start the room on it, and switch back on its own if it does not come up."""

    def __init__(self, desktop: "Desktop", *, data_dir: str, builtin: str, feeds: Optional[dict] = None,
                 keys: Optional[dict] = None, line: Optional[str] = None, run=subprocess.run):
        from . import updates
        self.desktop, self.data_dir, self.builtin = desktop, data_dir, builtin
        self.feeds = dict(updates.FEEDS if feeds is None else feeds)
        self.keys = dict(updates.PUBLIC_KEYS if keys is None else keys)
        self.forced_line = line              # a dry run's own line; otherwise the person's setting decides
        self._run = run
        self.offer = None
        self.note = ""                       # what the menu says about updates
        self.busy = False
        self.checked_at = 0.0
        self.lock = threading.Lock()
        self.auto = False                    # press Update as soon as there is a payload offer (a dry run; or the
                                             # person's "update automatically", for the first check after start)
        self.first_check = True              # the check made at the program's start: where "automatically" applies
        self.settings_seen = None            # the settings file's mtime the updater last acted on
        self.trial: Optional[str] = None     # a payload that stopped at start, while the built-in room is tried
        self.trial_line: Optional[str] = None

    @property
    def line(self) -> str:
        from . import updates
        return self.forced_line or updates.read_settings(self.data_dir)["line"]

    @property
    def feed(self) -> str:
        return self.feeds.get(self.line) or ""

    @property
    def enabled(self) -> bool:
        line = self.line
        return bool(self.feeds.get(line) and self.keys.get(line))

    def running_version(self) -> str:
        from . import updates
        return updates.running_version(self.data_dir, self.builtin, self.keys)

    def current(self) -> Optional[str]:
        from . import updates
        return updates.current_payload(self.data_dir, builtin=self.builtin, keys=self.keys)

    def settings_changed(self) -> bool:
        """The person changed the settings since the updater last looked (the room's page writes them): an offer
        from another line is dropped and the new line is checked at once."""
        from . import updates
        try:
            seen = os.stat(os.path.join(self.data_dir, updates.SETTINGS_FILE)).st_mtime_ns
        except OSError:
            seen = None
        if seen == self.settings_seen:
            return False
        if self.busy or not self.lock.acquire(blocking=False):
            return False                               # an update runs: look again at the next tick
        try:
            self.settings_seen = seen
            if self.offer is not None and self.offer.line != self.line:
                self.offer, self.note = None, ""
        finally:
            self.lock.release()
        self.checked_at = 0.0
        return True

    def toggle_auto(self) -> None:
        from . import updates
        updates.write_settings(self.data_dir, auto=not updates.read_settings(self.data_dir)["auto"])
        self.desktop.refresh_menu()

    def check(self) -> None:
        """Ask the feed (on the watch thread or a menu press); never raises. Not while an update runs, and the
        answer is judged against what runs AFTER the fetch (an update may have finished meanwhile)."""
        from . import updates
        self.checked_at = time.monotonic()
        first, self.first_check = self.first_check, False
        line = self.line
        if not self.enabled:
            self.note = f"Updates are off in this build ({line} line)"
            return
        if self.busy:
            return                                     # an update is running; it decides what is offered
        with self.lock:
            running = self.running_version()
        try:
            # the fetch runs without the lock (it can take seconds); what it found is judged under it
            offer = updates.check(line=line, running=running, feeds=self.feeds, keys=self.keys,
                                  bad=updates.bad_versions(self.data_dir),
                                  floor=updates.read_floor(self.data_dir).get(line, ""))
        except Exception as e:  # noqa: BLE001 — a failed check is one line in the log
            print(f"reading-room: checking for updates: {e}", flush=True)
            self.note = "Could not check for updates (Show logs)"
            self.desktop.refresh_menu()
            return
        with self.lock:
            if self.busy:
                return
            now = self.running_version()
            if offer is not None and (not updates.newer(offer.version, now)
                                      or updates.is_bad(updates.bad_versions(self.data_dir), offer.line,
                                                        offer.version)
                                      or offer.line != self.line):
                offer = None
            self.offer = offer
            self.note = "" if offer else f"Up to date ({now or 'built in'}, {line} line)"
            if first and offer is not None and offer.kind == "payload" \
                    and updates.read_settings(self.data_dir)["auto"]:
                print(f"reading-room: updating to {offer.version} by itself at start (the person's setting)",
                      flush=True)
                self.auto = True                       # the watch presses Update once the room answers
        self.desktop.refresh_menu()

    def check_later(self) -> None:
        threading.Thread(target=self.check, name="reading-room-check", daemon=True).start()

    def due(self) -> bool:
        from . import updates
        if not self.enabled or self.busy:
            return False
        return not self.checked_at or time.monotonic() - self.checked_at >= updates.CHECK_EVERY

    def menu(self) -> list:
        if not frozen():
            return [("Updates: this is a run from source (update with git)", None, False)]
        o = self.offer
        rows = []
        if self.busy:
            rows.append((self.note or "Updating…", None, False))
        elif o is not None and o.kind == "payload":
            rows.append((f"Update to {o.version}", self.apply_later, True))
        elif o is not None:
            rows.append((f"Reading Room {o.version} needs a new installer…", self.install_shell_later, True))
        if not self.busy:
            if self.note:
                rows.append((self.note, None, False))
            rows.append(("Check for updates", self.check_later, self.enabled))
            from . import updates
            auto = updates.read_settings(self.data_dir)["auto"]
            rows.append((f"Update by itself at start: {'on' if auto else 'off'}", self.toggle_auto, True))
        return rows

    # the swap, on its own thread
    def apply_later(self) -> None:
        threading.Thread(target=self.apply, name="reading-room-update", daemon=True).start()

    def apply(self) -> bool:
        from . import updates
        if not self.lock.acquire(blocking=False):
            return False
        d, offer = self.desktop, self.offer
        try:
            if offer is None or offer.kind != "payload" or d.quitting:
                return False
            self.busy, self.note = True, f"Downloading {offer.version}…"
            d.refresh_menu()
            print(f"reading-room: updating {offer.running or 'built in'} -> {offer.version}", flush=True)
            try:
                nxt = updates.stage(offer, self.data_dir, feed=self.feeds.get(offer.line) or "",
                                    keys=self.keys)
            except updates.PayloadBroken as e:
                return self._failed(offer, str(e), broken=True, swapped=False)
            except Exception as e:  # noqa: BLE001 — the network, the disk: try again later, nothing is marked
                return self._failed(offer, str(e), broken=False, swapped=False)
            self.note = f"Checking {offer.version}…"
            d.refresh_menu()
            try:
                self.selftest(nxt)
            except subprocess.TimeoutExpired:
                return self._failed(offer, "its self-test took too long", broken=False, swapped=False)
            except Exception as e:  # noqa: BLE001
                return self._failed(offer, str(e), broken=True, swapped=False)
            updates.mark_checked(nxt)
            if d.quitting:
                return self._failed(offer, "quitting", broken=False, swapped=False)
            self.note = f"Starting {offer.version}…"
            d.refresh_menu()
            d.room.stop()
            try:
                updates.swap_in(self.data_dir)
            except Exception as e:  # noqa: BLE001 — the room must not be left stopped
                d.room.cmd = server_command(d.port, d.tls_port, self.current())
                d.room.start()
                return self._failed(offer, f"the swap failed ({e})", broken=False, swapped=False)
            d.room.cmd = server_command(d.port, d.tls_port, self.current())
            d.room.start()
            healthy = self.wait_healthy()
            if d.quitting:
                return False                           # Quit stopped it: that says nothing about the payload
            if not healthy:
                return self._failed(offer, "the room did not come up on it", broken=True, swapped=True)
            print(f"reading-room: now running {offer.version}", flush=True)
            try:
                updates.raise_floor(self.data_dir, offer.line, offer.version)   # nothing older is offered again
            except Exception as e:  # noqa: BLE001 — the swap stands; a floor that cannot be written stops checks
                print(f"reading-room: recording the update floor: {e}", flush=True)
            self.offer, self.note = None, f"Updated to {offer.version}"
            return True
        finally:
            self.busy = False
            self.lock.release()
            d.refresh_menu()

    def selftest(self, payload: str) -> None:
        cmd = program(payload) + ["selftest", payload]
        out = self._run(cmd, capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            raise RuntimeError(f"it did not pass its self-test: {(out.stderr or out.stdout).strip()[-500:]}")

    def wait_healthy(self, deadline: float = None) -> bool:
        from . import updates
        end = time.monotonic() + (updates.HEALTH_DEADLINE if deadline is None else deadline)
        while time.monotonic() < end and not self.desktop.quitting:
            if self.desktop.room.done:
                return False
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"http://{HOST}:{self.desktop.port}/healthz", timeout=2) as r:
                    if r.status == 200:
                        return True
            except Exception:  # noqa: BLE001 — not yet
                pass
            time.sleep(0.5)
        return False

    def _failed(self, offer, why: str, *, broken: bool, swapped: bool) -> bool:
        """An update that did not happen. Only a payload PROVEN broken (it failed its self-test, or the room did
        not come up on it) is marked bad; a download, disk or timing failure keeps the offer for another try."""
        from . import updates
        d = self.desktop
        print(f"reading-room: the update to {offer.version} failed: {why}", flush=True)
        if broken:
            updates.mark_bad(self.data_dir, offer.version, offer.line)
        if swapped and not d.quitting:
            d.room.stop()
            updates.swap_back(self.data_dir)
            d.room.cmd = server_command(d.port, d.tls_port, self.current())
            d.room.start()
        shutil.rmtree(os.path.join(updates.payload_root(self.data_dir), "next"), ignore_errors=True)
        kept = self.running_version() or "the built-in room"
        if broken:
            self.offer = None
            self.note = f"Update to {offer.version} failed; kept {kept}"
        else:
            self.note = f"Could not update to {offer.version} just now ({why[:80]}); kept {kept}"
        return False

    def launch_failed(self) -> None:
        """The room exited with an error soon after starting on a payload, before it ever answered (not during an
        update). That alone does not say the payload is at fault (a port in use fails the same way), so: run the
        BUILT-IN room once on the same ports, leaving the payload in place. If the built-in room comes up, the
        payload was at fault: it is marked bad and switched back (`trial_passed`). If the built-in room fails too,
        the machine is at fault: nothing is marked (`trial_failed`)."""
        from . import updates
        d = self.desktop
        if not self.lock.acquire(timeout=5):
            return                                     # the next tick tries again
        try:
            cur = self.current()
            version = updates.read_record(cur).get("version") if cur else None
            if not version:
                return
            print(f"reading-room: the room stopped at start on payload {version}; trying the built-in room once",
                  flush=True)
            self.trial, self.trial_line = version, updates.payload_line(cur)
            d.room.cmd = server_command(d.port, d.tls_port, None)
            d.room.start()
            self.note = f"Payload {version} did not start; trying the built-in room"
        finally:
            self.lock.release()
        d.refresh_menu()

    def trial_passed(self) -> None:
        from . import updates
        version, self.trial = self.trial, None
        with self.lock:
            print(f"reading-room: the built-in room started where payload {version} did not: marking it bad",
                  flush=True)
            updates.mark_bad(self.data_dir, version, getattr(self, "trial_line", None))
            updates.swap_back(self.data_dir)           # previous (if any) is current for the next start
            self.note = f"Payload {version} did not start; running the built-in room"
        self.desktop.refresh_menu()

    def trial_failed(self) -> None:
        version, self.trial = self.trial, None
        print(f"reading-room: the built-in room did not start either: not blaming payload {version}", flush=True)
        self.note = "The room could not start (Show logs)"
        self.desktop.refresh_menu()

    # a new shell
    def install_shell_later(self) -> None:
        threading.Thread(target=self.install_shell, name="reading-room-installer", daemon=True).start()

    def install_shell(self) -> bool:
        from . import updates
        o = self.offer
        if o is None or o.kind != "shell" or not self.lock.acquire(blocking=False):
            return False
        try:
            return self._install_shell(o)
        finally:
            self.lock.release()

    def _install_shell(self, o) -> bool:
        from . import updates
        if o.asset is None or not updates.TEAM_ID:
            _alert(f"Reading Room {o.version} needs a new version of this program. Download it from the "
                   f"Reading Room's release page.")
            return False
        try:
            dest = os.path.join(updates.payload_root(self.data_dir), f"Reading-Room-{o.version}.pkg")
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            updates.download(o.asset, dest, feed=self.feeds.get(o.line) or "", limit=updates.MAX_INSTALLER_BYTES)
            updates.check_installer_signature(dest)
        except Exception as e:  # noqa: BLE001
            try:
                os.remove(dest)
            except OSError:
                pass
            print(f"reading-room: the new installer was refused: {e}", flush=True)
            self.note = "The new installer was refused (Show logs)"
            self.desktop.refresh_menu()
            return False
        subprocess.Popen(["open", dest])
        return True


def status_text(room: Room, port: int, listening: bool) -> str:
    if room.stopping:
        return "Stopping…"
    if room.done:
        return "Stopped (Show logs says why)"
    return f"Running on {HOST}:{port}" if listening else "Starting…"


class Desktop:
    """The program's state and the menu's actions, apart from the icon (so they are tested without a screen)."""

    POLL = 0.5

    def __init__(self, room: Room, port: int, tls_port: int, url: str, log_path: str,
                 base: Optional[str] = None, open_browser: bool = True):
        self.room, self.port, self.tls_port, self.url = room, port, tls_port, url
        self.log_path, self.base, self.open_browser = log_path, base, open_browser
        self.listening = False
        self.quitting = False
        self.quit_asked = False                       # set by a signal; acted on by the watch
        self.opened = False
        self.icon = None
        self.on_quit: Optional[Callable] = None       # what ends the program once the room has stopped
        self.apps: list = []                           # the Services menu, refreshed by the watch, never the menu
        self.apps_at = 0.0
        self.shown = None                              # the state the menu last showed
        self.published = None                          # the state last written for the room's page
        self.finished = threading.Event()
        self.updater: Optional[Updater] = None

    # actions
    def open(self) -> None:
        webbrowser.open(self.url)

    def open_app(self, name: str) -> None:
        if _LABEL.match(name or ""):
            webbrowser.open(https_base(name, self.tls_port) + "/")

    def logs(self) -> None:
        reveal(self.log_path)

    def restart(self) -> None:
        if self.room.done and not self.quitting and not (self.updater is not None and self.updater.busy):
            print("reading-room: starting the room again", flush=True)
            self.room.start()

    def quit(self) -> None:
        if self.quitting:
            return
        self.quitting = True
        print("reading-room: quitting", flush=True)
        self.room.stop()
        if self.icon is not None:
            on_main(self.icon.stop)
        if self.on_quit is not None:
            # macOS: stopping the icon from outside a menu action leaves AppKit's run loop asleep until the next
            # event, so the program ends here, once the room has stopped, rather than waiting for one
            self.on_quit()
        self.finished.set()

    # the watch, on its own thread
    def tick(self) -> None:
        if not self.quitting and (self.quit_asked or quit_requested(self.base)):
            print("reading-room: quitting, as asked", flush=True)
            self.quit()
            return
        self.listening = (not self.room.done) and is_listening(self.port)
        if self.listening and not self.opened:
            self.opened = True
            if self.open_browser:
                self.open()
        now = time.monotonic()
        if self.listening and now - self.apps_at >= self.APPS_EVERY:
            self.apps_at = now
            self.apps = installed_apps(self.port)
        elif not self.listening:
            self.apps = []
        u = self.updater
        if u is not None and frozen():
            u.settings_changed()                       # a new line: drop the old line's offer, check now
        if u is not None and frozen() and u.due():
            u.check_later()
        if self.listening:
            self.room.became_healthy = True
            if u is not None and u.trial is not None:
                u.trial_passed()                       # the built-in room came up where the payload did not
        if (u is not None and frozen() and self.room.done and not self.room.stopping and not self.quitting
                and not u.busy and not self.room.became_healthy and self.room.exit_status not in (0, None)
                and time.monotonic() - self.room.started_at < LAUNCH_GRACE):
            if "--payload" in self.room.cmd:
                u.launch_failed()
            elif u.trial is not None:
                u.trial_failed()
        if u is not None and u.auto and u.offer is not None and u.offer.kind == "payload" and not u.busy \
                and self.listening:
            u.auto = False
            u.apply_later()
        if u is not None and frozen() and self.base:
            from . import updates
            # Update pressed on the room's page (or by Claude through it): exactly the menu's own Update, and
            # only for the version the person was shown
            asked = updates.apply_requested(self.base, os.getpid())
            if asked:
                o = u.offer
                if o is not None and o.kind == "payload" and o.version == asked and not u.busy and self.listening:
                    print(f"reading-room: updating to {asked}, as asked from the room's page", flush=True)
                    u.apply_later()
                else:
                    print(f"reading-room: not updating to {asked} as asked from the page: the offer is "
                          f"{o.version if o else 'gone'}, busy={u.busy}, listening={self.listening}", flush=True)
        state = (self.room.done, self.room.stopping, self.listening, tuple(self.apps),
                 (u.busy, u.note, u.offer.version if u.offer else None) if u else None)
        if state != self.shown:
            self.shown = state
            self.refresh_menu()
        if u is not None and state != self.published and self.publish_updates():
            self.published = state                     # a failed write is tried again at the next tick
        if self.icon is not None:
            main_thread_nudge()                        # (without an icon no run loop drains the queue)

    APPS_EVERY = 30.0

    def publish_updates(self) -> bool:
        """Say what the updater knows where the room's page and `mnem doctor` read it (only the packaged
        program: a run from source writes nothing, and its page says to update with git). True once written."""
        u = self.updater
        if u is None or not frozen() or not self.base:
            return True
        from . import updates
        o = u.offer
        try:
            updates.write_status(self.base, {
                "pid": os.getpid(), "enabled": u.enabled, "busy": u.busy, "note": u.note, "line": u.line,
                "checked": bool(u.checked_at), "running": u.running_version(), "at": int(time.time()),
                "offer": {"version": o.version, "notes": o.notes, "kind": o.kind} if o is not None else None})
            return True
        except Exception as e:  # noqa: BLE001 — the page not knowing is one line in the log, never a stop
            print(f"reading-room: writing the update status: {e}", flush=True)
            return False

    def refresh_menu(self) -> None:
        """Rebuild the icon's menu, on the main thread (AppKit's objects belong to it)."""
        if self.icon is None:
            return
        on_main(self.icon.update_menu)

    def watch(self) -> None:
        while not self.quitting:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 — the watch is how Quit and the quit file are heard: it never dies
                print(f"reading-room: the watch: {type(e).__name__}: {e}", flush=True)
            time.sleep(self.POLL)

    # the menu
    def menu_items(self) -> list:
        """`[(label, action | None | [submenu…], enabled)]`: what the icon shows. Built from what the watch already
        knows (no network here: building runs on the main thread)."""
        services = [(title, (lambda n=name: self.open_app(n)), True) for title, name in self.apps] \
            if self.listening else []
        return [
            (status_text(self.room, self.port, self.listening), None, False),
            ("Open Reading Room", self.open, self.listening),
            ("Services", services or [("No apps installed", None, False)], self.listening),
            ("Start the room again", self.restart,
             self.room.done and not self.quitting and not (self.updater is not None and self.updater.busy)),
            *(self.updater.menu() if self.updater is not None else []),
            ("Show logs", self.logs, True),
            ("Quit", self.quit, True),
        ]


def on_main(fn: Callable) -> None:
    """Run `fn` on the main thread: AppKit's on macOS (PyObjCTools.AppHelper.callAfter); directly elsewhere."""
    if sys.platform == "darwin":
        try:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(fn)
            return
        except Exception:  # noqa: BLE001 — no AppKit: there is no icon to update either
            return
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


def main_thread_nudge() -> None:
    """macOS: give the main thread a moment of Python, so a SIGTERM / SIGHUP handler runs while AppKit's loop
    waits for events (Python runs signal handlers on the main thread only)."""
    if sys.platform == "darwin" and threading.current_thread() is not threading.main_thread():
        on_main(lambda: None)


def _pystray_menu(desktop: Desktop):
    import pystray

    def build(items):
        out = []
        for label, action, enabled in items:
            if isinstance(action, list):
                out.append(pystray.MenuItem(label, pystray.Menu(*build(action)), enabled=enabled))
            elif action is None:
                out.append(pystray.MenuItem(label, None, enabled=False))
            else:
                out.append(pystray.MenuItem(label, (lambda a=action: lambda *_: a())(),
                                            enabled=enabled, default=(label == "Open Reading Room")))
        return out

    # built from what the watch already knows, so building (twice per update, as pystray does) costs nothing
    return pystray.Menu(lambda: build(desktop.menu_items()))


def make_icon(desktop: Desktop):
    """The menu-bar (macOS) / tray (Windows) icon, or None where there is none."""
    if sys.platform not in TRAY_PLATFORMS:
        return None
    try:
        import pystray
        from PIL import Image
        image = Image.open(os.path.join(ICONS, "tray.png"))
        return pystray.Icon("reading-room", image, TITLE, _pystray_menu(desktop))
    except Exception as e:  # noqa: BLE001 — no icon: the room still runs, and Ctrl-C / `quit` still stop it
        print(f"reading-room: no menu-bar icon ({type(e).__name__}: {e})", flush=True)
        return None


# ── the program ────────────────────────────────────────────────────────────────────────────────────────────

def _desktop_args(argv: list) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="reading-room", description="The Reading Room, with its menu-bar icon.")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--tls-port", type=int, default=TLS_PORT)
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser when the room is up")
    # a dry run of the updater against a feed and key of its own (readingroom/updates.py says why this is safe)
    ap.add_argument("--update-feed", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--update-key", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--update-line", default=None, help=argparse.SUPPRESS)      # the dry run's line (stable)
    ap.add_argument("--update-now", action="store_true", help=argparse.SUPPRESS)   # the dry run presses Update
    args, _unknown = ap.parse_known_args(argv)        # macOS may pass -psn_… to an app it launches
    return args


def run_desktop(argv: list) -> int:
    args = _desktop_args(argv)
    base = state_dir()
    url = f"http://{HOST}:{args.port}/"
    existing = running(base)
    if existing:
        webbrowser.open(existing["url"])
        return 0
    lock = hold_lock(base)
    if lock is None:                                   # another start is just ahead of this one
        time.sleep(3)
        existing = running(base)
        if existing:
            webbrowser.open(existing["url"])
        return 0

    log_path = new_log(base)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    log = open(fd, "a", buffering=1, encoding="utf-8", errors="replace")
    if sys.stdout is not None and sys.stdout.isatty():
        print(f"Reading Room: logging to {log_path}", flush=True)
    sys.stdout = sys.stderr = log
    print(f"Reading Room {__version__}, started {time.strftime('%Y-%m-%d %H:%M:%S')} ({sys.platform})", flush=True)

    for p in (args.port, args.tls_port):
        if is_listening(p):
            msg = f"Something already uses port {p} on this computer: another Reading Room? Quit it, then try again."
            print(msg, flush=True)
            _alert(msg)
            return 1

    env = None
    if frozen() and sys.platform == "darwin":
        # launched from Finder, PATH is the system's alone: add where Homebrew and friends put tools (ipfs, ffmpeg)
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([env.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin",
                                       "/opt/homebrew/bin", "/usr/local/bin"])
    from . import updates
    feeds, keys, line = None, None, None
    if args.update_feed is not None or args.update_key is not None or args.update_line is not None:
        # a dry run: ITS feed and key, for one line, and none of the pinned ones
        line = args.update_line or updates.DEFAULT_LINE
        if line not in updates.LINES:
            print(f"reading-room: --update-line {line!r} is not a release line", flush=True)
            return 2
        feeds, keys = {line: args.update_feed or ""}, {line: args.update_key or ""}
    builtin = builtin_version()
    if frozen():
        updates.tidy(base)
    payload = updates.current_payload(base, builtin=builtin, keys=keys if keys is not None else updates.PUBLIC_KEYS) \
        if frozen() else None
    if payload:
        print(f"reading-room: running payload {updates.read_record(payload).get('version')}", flush=True)
    room = Room(server_command(args.port, args.tls_port, payload), log, env=env)
    room.start()
    write_run_file(args.port, args.tls_port, url, base)
    desktop = Desktop(room, args.port, args.tls_port, url, log_path, base, open_browser=not args.no_browser)
    desktop.updater = Updater(desktop, feeds=feeds, keys=keys, line=line, data_dir=base, builtin=builtin)
    desktop.updater.auto = args.update_now
    def finish() -> None:
        clear_run_file(base)
        updates.clear_status(base)
        print(f"reading-room: stopped (room status {room.exit_status})", flush=True)
        try:
            log.flush()
        finally:
            os._exit(0)

    desktop.on_quit = finish
    # a signal only asks: the watch quits (a handler must not block AppKit's main thread for the room's stop)
    for name in ("SIGINT", "SIGTERM") + (() if os.name == "nt" else ("SIGHUP",)):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_a: setattr(desktop, "quit_asked", True))
    watcher = threading.Thread(target=desktop.watch, name="reading-room-watch", daemon=True)
    watcher.start()
    try:
        desktop.icon = make_icon(desktop)
        if desktop.icon is not None:
            desktop.icon.run()                         # the main thread: AppKit's run loop on macOS
        else:
            while not desktop.quitting:
                time.sleep(0.5)
    finally:
        if desktop.quitting:
            desktop.finished.wait(SHUTDOWN_GRACE + 10)  # the watch is stopping the room; finish ends the program
        desktop.quit()                                 # ends the program (finish)
    return 0


def hold_lock(base: str):
    """An exclusive lock on `<data dir>/desktop.lock` for this program's life, or None when another program holds
    it (two starts at once: the second gives way)."""
    os.makedirs(base, mode=0o700, exist_ok=True)
    f = open(os.path.join(base, "desktop.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _alert(message: str) -> None:
    """One message the person sees, before there is an icon to show anything (macOS: a dialog)."""
    if sys.platform == "darwin":
        try:
            subprocess.run(["osascript", "-e", f"display alert {json.dumps(TITLE)} message {json.dumps(message)}"],
                           timeout=60, check=False)
        except Exception:  # noqa: BLE001
            pass


def entry(argv: Optional[list] = None) -> int:
    """The packaged program's one entry point:

        reading-room                     the desktop program (the double-click)
        reading-room serve …             the room itself (what the desktop program runs as its child)
        reading-room tls …               the room's local certificate authority
        reading-room quit                ask a running desktop program to quit (installers run this)
        reading-room --version
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if frozen():
        # the archivist packages ship as source beside the program (packaging/reading-room.spec)
        from .archivist import ensure_services_importable
        ensure_services_importable()
    if argv[:1] in (["--version"], ["-V"]):
        print(f"Reading Room {__version__}")
        return 0
    if argv[:1] == ["quit"]:
        return request_quit()
    if argv[:1] == ["selftest"]:
        # the shell's check of a staged payload: this process was started on it (packaging/reading-room.py) and
        # is told its path, which every module must have loaded from
        from . import updates
        if len(argv) != 2:
            print("selftest takes the payload's path", file=sys.stderr)
            return 2
        try:
            print(json.dumps(updates.selftest(argv[1], state_dir())))
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"selftest failed: {type(e).__name__}: {e}", file=sys.stderr)
            return 1
    if argv[:1] in (["serve"], ["tls"]):
        if PARENT_FLAG in argv:
            i = argv.index(PARENT_FLAG)
            try:
                parent = int(argv[i + 1])
            except (IndexError, ValueError):
                print(f"{PARENT_FLAG} takes the desktop program's pid", file=sys.stderr)
                return 2
            argv = argv[:i] + argv[i + 2:]
            exit_with_parent(parent)
        from . import server
        sys.argv = ["readingroom", *argv]
        server.main()
        return 0
    if argv and not argv[0].startswith("-"):
        # never the desktop program by accident: this executable is also what a venv made inside the packaged
        # program would run as `python` (readingroom/apphost.py refuses that: there is no Python to give an app)
        print(f"reading-room: unknown command {argv[0]!r} (serve, tls, quit, --version)", file=sys.stderr)
        return 2
    if argv[:1] and argv[0] in ("-m", "-c"):
        print("reading-room: this is the Reading Room program, not a Python", file=sys.stderr)
        return 2
    return run_desktop(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(entry())
