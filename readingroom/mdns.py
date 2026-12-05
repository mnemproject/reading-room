"""Publish each archive's permalink host, `<name>.local`, over mDNS while the room runs (decision D1, N3).

One child process per name, using the system's own responder:

    macOS   dns-sd -P <name> _http._tcp local <port> <name>.local 127.0.0.1      (Bonjour)
    Linux   avahi-publish -a -R <name>.local 127.0.0.1                           (Avahi)
    Windows python-zeroconf, in this process (ZeroconfPublisher; Windows 10 1809+ resolves .local itself)

The address published is 127.0.0.1 (localhost only, D1's default): on this machine the name reaches the room; on
another device on the network it names that device's own loopback, so nothing here is served beyond this computer.
No admin rights are needed, and the names go away when the room stops. Joining an archive adds a name on the next
sync; leaving one removes it. Where neither tool exists the room still serves the names; a browser just cannot
find them, and `status()` says so.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from typing import Callable, Iterable, Optional

ADDRESS = "127.0.0.1"


def command(name: str, port: int) -> Optional[list]:
    """The command that publishes `<name>.local` → 127.0.0.1 on this system, or None when there is no responder."""
    if sys.platform == "darwin" and shutil.which("dns-sd"):
        return ["dns-sd", "-P", name, "_http._tcp", "local", str(port), f"{name}.local", ADDRESS]
    if shutil.which("avahi-publish"):
        return ["avahi-publish", "-a", "-R", f"{name}.local", ADDRESS]
    return None


class Publisher:
    """Keeps one responder process per name. `sync(names)` starts the missing and stops the gone; `stop()` ends
    all. `spawn` is the process factory (a test passes a fake)."""

    def __init__(self, port: int, *, spawn: Callable = None, command_for: Callable = command):
        self.port = port
        self._spawn = spawn or (lambda argv: subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                                              stdout=subprocess.DEVNULL,
                                                              stderr=subprocess.DEVNULL))
        self._command_for = command_for
        self._procs: dict = {}
        self._lock = threading.Lock()
        self.unavailable = False
        self._stopped = False

    def sync(self, names: Iterable[str]) -> dict:
        want = set(names)
        with self._lock:
            if self._stopped:
                return self.status()                       # the room is stopping: start nothing new
            for n in sorted(set(self._procs) - want):
                self._end(n)
            for n in sorted(want):
                p = self._procs.get(n)
                if p is not None and p.poll() is None:
                    continue                                   # still publishing
                argv = self._command_for(n, self.port)
                if argv is None:
                    self.unavailable = True
                    continue
                self._procs[n] = self._spawn(argv)
            return self.status()

    def status(self) -> dict:
        return {"published": sorted(n for n, p in self._procs.items() if p.poll() is None),
                "responder": not self.unavailable}

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            for n in list(self._procs):
                self._end(n)

    def _end(self, name: str) -> None:
        p = self._procs.pop(name, None)
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()


def run_in_background(publisher: Publisher, names: Callable[[], Iterable[str]], every: float = 30.0):
    """Sync now and every `every` seconds on a daemon thread. Returns the stop event (set it, then
    `publisher.stop()`)."""
    stop = threading.Event()

    def loop():
        while True:
            try:
                publisher.sync(names())
            except Exception as e:  # noqa: BLE001 — a failed read of the archives must not end publishing
                print(f"mdns: {e}", file=sys.stderr)
            if stop.wait(every):
                return

    threading.Thread(target=loop, name="mdns-publisher", daemon=True).start()
    return stop


class ZeroconfPublisher:
    """The Windows responder (docs/desktop-app-plan.md §6): Windows has no `dns-sd` or `avahi-publish`, but since
    Windows 10 1809 its resolver asks mDNS for `.local` names itself, so an in-process python-zeroconf answering
    `<name>.local → 127.0.0.1` is enough: no Bonjour install. Same interface as `Publisher` (`sync`, `status`,
    `stop`). `zeroconf_module` is injectable for tests."""

    def __init__(self, port: int, *, zeroconf_module=None):
        self.port = port
        self._zc_mod = zeroconf_module
        self._zc = None
        self._infos: dict = {}
        self._failed: dict = {}
        self._lock = threading.Lock()
        self.unavailable = False
        self._stopped = False

    def _mod(self):
        if self._zc_mod is None:
            import zeroconf  # noqa: PLC0415 — only on Windows, only when publishing
            self._zc_mod = zeroconf
        return self._zc_mod

    def _info(self, name: str):
        import socket
        z = self._mod()
        return z.ServiceInfo("_http._tcp.local.", f"{name}._http._tcp.local.", port=self.port,
                             addresses=[socket.inet_aton(ADDRESS)], server=f"{name}.local.")

    def sync(self, names: Iterable[str]) -> dict:
        want = set(names)
        with self._lock:
            if self._stopped:
                return self.status()
            try:
                if self._zc is None:
                    self._zc = self._mod().Zeroconf()
                self.unavailable = False
                self._failed.pop("*", None)
            except Exception as e:  # noqa: BLE001 — no responder: still serve, say so in status(); retried next sync
                self.unavailable = True
                self._failed = {"*": str(e)}
                return self.status()
            for n in list(self._failed):
                if n != "*" and n not in want:
                    del self._failed[n]                    # a name that left is no longer a failure
            for n in sorted(set(self._infos) - want):
                info = self._infos.pop(n)
                try:
                    self._zc.unregister_service(info)
                except Exception as e:  # noqa: BLE001 — one failure must not stop the rest of the sync
                    self._failed[n] = f"unregister: {e}"
            for n in sorted(want - set(self._infos)):
                info = self._info(n)
                try:
                    self._zc.register_service(info, allow_name_change=False)
                    self._infos[n] = info
                    self._failed.pop(n, None)
                except Exception as e:  # noqa: BLE001 — e.g. another responder already has this service name
                    self._failed[n] = str(e)
            return self.status()

    def status(self) -> dict:
        out = {"published": sorted(self._infos), "responder": not self.unavailable}
        if self._failed:
            out["failed"] = dict(self._failed)
        return out

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            if self._zc is not None:
                for info in self._infos.values():
                    try:
                        self._zc.unregister_service(info)
                    except Exception:  # noqa: BLE001
                        pass
                self._zc.close()
            self._infos.clear()
            self._zc = None


def make_publisher(port: int):
    """The responder for this system: the system's own tool where there is one (macOS, Linux), python-zeroconf on
    Windows (or anywhere without a tool, when zeroconf is installed), else a Publisher that reports
    `responder: false`."""
    if command("probe", port) is not None:
        return Publisher(port)
    try:
        import zeroconf  # noqa: F401
    except ImportError:
        return Publisher(port)
    return ZeroconfPublisher(port)
