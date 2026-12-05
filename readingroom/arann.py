"""YOUR ARCHIVE'S SERVICES: the arann stack behind an archive that runs on this machine (mnem-archivist
docs/arann-local-plan.md §3, A6).

A person who ran `arann begin` has their own chain, object store, Datastore, index, media server, request
processor and chain watcher on this computer. The room shows them and can start or stop them, by calling the
arann CLI: `arann status <deployment> --json`, `arann up <deployment>`, `arann down <deployment>`. **The room
never starts a process or a container itself**; arann's controller does, and the room only reads what it says.

WHICH ARANN RUNS is the room's own setting, never something an archive says. Packet 2 is text from a custodian,
so a path in it could name any program; the room runs only:

    $MNEM_ARANN            the arann CLI (`<mnem-archivist>/arann/arann`), when set
    `arann` on PATH        otherwise

and passes `ARANN_HOME` through from its own environment when that is set. An archive is shown here only when its
join response says it runs on this machine (`target: local`, what `arann room` writes) AND arann's record of the
deployment of the same name names the same chain (genesis). A different chain under the same name is refused,
not shown as this archive's services.

`up` and `down` can take a minute (the controller waits for each health probe), so they run as one background
job per archive; the page polls the job and the status.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Optional

from .session import JoinError

log = logging.getLogger("readingroom.arann")

#: the room's setting for the arann CLI (read by wiring.Config.from_env, the room's one env reader)
ENV_ARANN = "MNEM_ARANN"
#: arann's own name rule for a deployment (services/arann/arann/manifest.py valid_deployment)
_DEPLOYMENT = re.compile(r"[a-z][a-z0-9-]*\Z")
STATUS_TIMEOUT = 30.0
ACTION_TIMEOUT = 900.0
#: what a job keeps of arann's output: enough to see why it stopped, never a whole log
TAIL_LINES = 40
ACTIONS = ("up", "down")
#: arann's two ways to run the services, as the flag `arann up` takes. The room always passes one, never a
#: bare `up`: an arann from before A5 forgot the mode at `down`, and a bare `up` then made RESIDENT units.
MODES = {"session": "--session", "resident": "--resident"}
#: `arann status --json` reports the BACKEND (session, launchd or systemd); the mode is session or resident.
_MODE_OF = {"session": "session", "launchd": "resident", "systemd": "resident", "resident": "resident"}


def mode_of(backend) -> Optional[str]:
    return _MODE_OF.get(backend) if isinstance(backend, str) else None


class ArannService:
    def __init__(self, join, *, cli: Optional[str] = None, home: Optional[str] = None,
                 runner: Optional[Callable] = None):
        self.join = join
        self._cli, self._home = cli, home
        self._run = runner or subprocess.run
        self._jobs: dict = {}
        #: the mode (session | resident) each archive's services last ran in, as arann status reported it
        self._modes: dict = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ which arann

    def cli(self) -> Optional[str]:
        """The arann CLI this room is set up with, or None. Never taken from an archive's join response."""
        named = (self._cli or "").strip()
        if named:
            path = os.path.expanduser(named)
            return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
        return shutil.which("arann")

    def _child_env(self) -> dict:
        env = dict(os.environ)
        if self._home:
            env["ARANN_HOME"] = self._home
        return env

    # ------------------------------------------------------------------ which archive

    def _local(self, archive: str) -> dict:
        """The archive's join response, when it says the archive runs on this machine; refuses otherwise."""
        if not _DEPLOYMENT.match(archive or ""):
            raise JoinError(f"{archive!r} is not an arann deployment name (lower-case letters, digits and '-')")
        resp = self.join.join_response(archive)
        if resp.get("target") != "local":
            raise JoinError(f"{archive} does not run on this machine — its services are its custodian's")
        return resp

    def _status(self, cli: str, archive: str) -> dict:
        try:
            done = self._run([cli, "status", archive, "--json"], capture_output=True, text=True,
                             timeout=STATUS_TIMEOUT, env=self._child_env())
        except subprocess.TimeoutExpired:
            raise JoinError(f"arann status {archive} did not answer within {int(STATUS_TIMEOUT)} s") from None
        except OSError as e:
            raise JoinError(f"arann could not be run ({type(e).__name__}: {e})") from None
        # 0 = everything up, 3 = something is not; anything else is arann refusing (no such deployment, …)
        if done.returncode not in (0, 3):
            why = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [f"exit {done.returncode}"]
            raise JoinError(f"arann status {archive}: {why[0]}")
        try:
            rec = json.loads(done.stdout)
        except ValueError:
            raise JoinError("arann status did not print its JSON record — this arann predates A6; "
                            "update mnem-archivist") from None
        if not isinstance(rec, dict) or not isinstance(rec.get("services"), list):
            raise JoinError("arann status printed something that is not its status record")
        return rec

    # ------------------------------------------------------------------ the view

    def view(self, archive: str) -> dict:
        """What the Services page shows for one archive: whether arann answers for it, its services, and the
        job running now (or the last one)."""
        resp = self._local(archive)
        out: dict = {"archive": archive, "local": True, "job": self.job(archive)}
        cli = self.cli()
        if cli is None:
            out.update(available=False,
                       note=f"no arann CLI here: set {ENV_ARANN} to <mnem-archivist>/arann/arann, or put arann on "
                            "PATH, and restart the room")
            return out
        out["cli"] = cli
        try:
            rec = self._status(cli, archive)
        except JoinError as e:
            out.update(available=False, note=str(e))
            return out
        want, got = resp.get("genesis"), rec.get("genesis")
        if want and got and str(want) != str(got):
            out.update(available=False,
                       note=f"the arann deployment {archive!r} runs chain {str(got)[:12]}…, not this archive's "
                            f"{str(want)[:12]}… — refusing to show or control it as this archive's services")
            return out
        mode = mode_of(rec.get("backend"))
        if mode:
            with self._lock:
                self._modes[archive] = mode
        out.update(available=True, status=rec, mode=mode or self._mode(archive))
        return out

    def _mode(self, archive: str) -> Optional[str]:
        with self._lock:
            return self._modes.get(archive)

    def archives(self) -> list:
        """The archives this room holds that run on this machine."""
        out = []
        for dep in self.join.deployments():
            try:
                if self.join.join_response(dep).get("target") == "local":
                    out.append(dep)
            except JoinError:
                continue
        return out

    # ------------------------------------------------------------------ up / down

    def job(self, archive: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(archive)
            return dict(j) if j else None

    def start(self, archive: str, action: str) -> dict:
        """Run `arann up|down <archive>` in the background; one job per archive at a time."""
        if action not in ACTIONS:
            raise JoinError(f"the services can be brought {' or '.join(ACTIONS)}, not {action!r}")
        self._local(archive)
        cli = self.cli()
        if cli is None:
            raise JoinError(f"no arann CLI here — set {ENV_ARANN} and restart the room")
        view = self.view(archive)
        if not view.get("available"):
            raise JoinError(view.get("note") or f"arann does not answer for {archive}")
        argv = [cli, action, archive]
        if action == "up":
            mode = view.get("mode")
            if mode not in MODES:
                raise JoinError(f"the room has not seen how {archive}'s services run (session or resident) — "
                                f"start them once in a terminal with `arann up {archive}` (add --session for no "
                                "login units); after that the room can stop and start them")
            argv.append(MODES[mode])
        with self._lock:
            cur = self._jobs.get(archive)
            if cur and cur.get("finished_at") is None:
                raise JoinError(f"arann {cur['action']} {archive} is still running")
            job = {"archive": archive, "action": action, "started_at": time.time(), "finished_at": None,
                   "code": None, "output": ""}
            self._jobs[archive] = job
        threading.Thread(target=self._work, args=(argv, archive, action), daemon=True,
                         name=f"arann-{action}-{archive}").start()
        return dict(job)

    def _work(self, argv: list, archive: str, action: str) -> None:
        try:
            done = self._run(argv, capture_output=True, text=True, timeout=ACTION_TIMEOUT,
                             env=self._child_env())
            code, text = done.returncode, (done.stdout or "") + (done.stderr or "")
        except subprocess.TimeoutExpired:
            code, text = None, f"arann {action} {archive} did not finish within {int(ACTION_TIMEOUT)} s"
        except Exception as e:  # noqa: BLE001 — a job always ends, and says how
            code, text = None, f"{type(e).__name__}: {e}"
        tail = "\n".join(text.strip().splitlines()[-TAIL_LINES:])
        with self._lock:
            self._jobs[archive].update(finished_at=time.time(), code=code, output=tail)
        log.info("arann %s %s finished: %s", action, archive, code)
