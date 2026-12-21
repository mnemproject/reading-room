"""The environment check and the reminder (archivist plan §6B.5, row E4, room half).

An ENVIRONMENT is an address and its keys on this machine: a folder holding `environment.json` (the sidecar, no key), a
`vault/` with the live key, and a sealed package beside it as the backup. This module answers "is it in order?" WITHOUT opening
anything secret:

  * the key files are only `lstat`-ed: present, a regular file, mode 0600 in a 0700 folder, owned by this user. They are never
    opened, read, listed by name or counted into a message beyond a number.
  * the sidecar and the package header are read through `environment_sidecar.inspect` (public by construction).
  * whether the Claude app's grant covers the folder is NOT visible from files: that check is `asked`, never guessed.

The reminder is one plain line per environment that has no scheduled task yet (and one line when the machine holds no
environment at all). It is shown at every session start (`mnem env-line`) and as a banner (`/api/environments/status`),
and it NEVER blocks anything: it is information, nothing waits on it.

Nothing here writes, signs, starts or creates anything; the room does not create scheduled tasks.
"""
from __future__ import annotations

import os
import re
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from readingroom import environment_sidecar as es

OK, WARN, FAIL, ASKED = "ok", "warn", "fail", "asked"
#: a check this platform cannot make (Windows has no POSIX owner/mode bits): neither safe nor unsafe, just not checked
UNCHECKED = "unchecked"
NOT_CHECKED_HERE = "owner-only permissions are not checked on this platform"
#: a sidecar not touched for longer than this is "not seen recently" (a warning, never a refusal)
LAST_SEEN_MAX = timedelta(days=3)
#: a backup package older than this is "not recent"
BACKUP_MAX = timedelta(days=90)
_SAFE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


@dataclass
class Check:
    name: str
    status: str
    detail: str

    def view(self) -> dict:
        return {"name": self.name, "status": self.status, "detail": self.detail}


def task_id(kind: Optional[str], archive: Optional[str], slug: Optional[str]) -> Optional[str]:
    """The scheduled task's id for an environment (plan §5B and agent-environments.md): `agent-<slug>` for an agent,
    `custodian-<archive>-archives` for an archive environment. None when the name needed is not a plain name."""
    if kind == "agent":
        return f"agent-{slug}" if isinstance(slug, str) and _SAFE.fullmatch(slug) else None
    if isinstance(archive, str) and _SAFE.fullmatch(archive):
        return f"custodian-{archive}-archives"
    return None


def _posix_modes() -> bool:
    """Whether owner/mode bits mean anything here. On Windows Python reports 0o777 folders and 0o666 files whatever the
    ACL says, and there is no os.getuid(): the owner-only checks are not made there, and not claimed."""
    return os.name != "nt" and hasattr(os, "getuid")


def _mode_ok(st: os.stat_result, want_dir: bool) -> Optional[str]:
    """Why this lstat result is not owner-only, or None. Looks at the stat only. Where `_posix_modes()` is False only the
    kind of entry is checked (the caller reports the permissions as not checked)."""
    if stat.S_ISLNK(st.st_mode):
        return "is a symlink"
    if want_dir and not stat.S_ISDIR(st.st_mode):
        return "is not a folder"
    if not want_dir and not stat.S_ISREG(st.st_mode):
        return "is not a plain file"
    if not _posix_modes():
        return None
    if st.st_mode & 0o077:
        return "can be read by others"
    if st.st_uid != os.getuid():
        return "belongs to another user"
    return None


def _folder_check(directory: str) -> Check:
    try:
        why = _mode_ok(os.lstat(directory), True)
    except OSError:
        return Check("folder", FAIL, "the environment folder cannot be examined")
    if not why and not _posix_modes():
        return Check("folder", UNCHECKED, f"the environment folder is here; {NOT_CHECKED_HERE}")
    return Check("folder", FAIL, f"the environment folder {why} (it must be 0700 and yours)") if why else \
        Check("folder", OK, "the environment folder is owner-only")


def _vault_check(directory: str) -> Check:
    """The key files: present, owner-only. `lstat` only: no name is shown, nothing is opened or read."""
    vault = os.path.join(directory, "vault")
    try:
        why = _mode_ok(os.lstat(vault), True)
    except FileNotFoundError:
        return Check("key", FAIL, "no vault folder: the environment has no key on this machine")
    except OSError:
        return Check("key", FAIL, "the vault folder cannot be examined")
    if why:
        return Check("key", FAIL, f"the vault folder {why} (it must be 0700 and yours)")
    files, bad = 0, []
    stack = [vault]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for ent in it:
                    st = ent.stat(follow_symlinks=False)
                    if stat.S_ISDIR(st.st_mode):
                        if _mode_ok(st, True):
                            bad.append("a folder in the vault")
                        stack.append(ent.path)
                    else:
                        files += 1
                        if _mode_ok(st, False):
                            bad.append("a file in the vault")
        except OSError:
            return Check("key", FAIL, "the vault cannot be examined")
    if bad:
        return Check("key", FAIL, f"{len(bad)} item(s) in the vault are not owner-only (0700 folders, 0600 files, yours)")
    if not files:
        return Check("key", FAIL, "the vault holds no key file")
    if not _posix_modes():
        return Check("key", UNCHECKED, f"{files} file(s) in the vault (not opened); {NOT_CHECKED_HERE}")
    return Check("key", OK, f"{files} file(s) in the vault, all owner-only (not opened)")


def _age(stamp: Optional[str], now: datetime) -> Optional[timedelta]:
    try:
        return now - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _port_check(kind: Optional[str], doc: dict, port: int, answers_as: Callable[[int], Optional[str]]) -> Check:
    """`answers_as(port)` is what the room really returns: an agent's SLUG, "" for a person's room, None for anything that is
    not a Reading Room. Anything the probe raises is a warning: a check never fails the caller."""
    try:
        got = answers_as(port)
    except Exception:  # noqa: BLE001  something that is not HTTP can hold a port; it is reported, never raised
        return Check("port", WARN, "something answers on its port that is not a Reading Room")
    if got is None:
        return Check("port", WARN, "nothing answers on its port (not running)")
    if kind == "agent":
        if got == doc.get("slug"):
            return Check("port", OK, "its port answers as this agent")
        return Check("port", FAIL, "its port answers as another room")
    if got == "":
        return Check("port", OK, "a person's Reading Room answers on its port")
    return Check("port", FAIL, "its port is held by an agent's room, not a person's")


def check(directory: str, *, scheduled_tasks_dir: str, now: Optional[datetime] = None,
          answers_as: Optional[Callable[[int], Optional[str]]] = None) -> dict:
    """Every check for the environment at `directory`. Never raises, never opens a key. Returns
    {path, kind, archive, address, task, checks:[{name,status,detail}]}."""
    now = now or datetime.now(timezone.utc)
    entry = es.inspect(directory)
    doc = entry.sidecar or {}
    kind = entry.kind
    out = {"path": directory, "kind": kind, "archive": doc.get("archive"), "address": doc.get("address"),
           "slug": doc.get("slug"), "task": task_id(kind, doc.get("archive"), doc.get("slug")), "checks": []}
    checks: list[Check] = []
    if entry.status == "problem":
        checks.append(Check("sidecar", FAIL, entry.problem or "environment.json is not readable"))
        out["checks"] = [c.view() for c in checks]
        return out
    checks.append(Check("sidecar", OK, "environment.json is readable and holds no key"))
    checks.append(_folder_check(directory))
    checks.append(_vault_check(directory))
    if entry.status == "mismatch":
        checks.append(Check("backup", FAIL, entry.problem or "the sidecar does not belong to the package beside it"))
    elif entry.header is None:
        checks.append(Check("backup", WARN, "no backup package beside the environment yet"))
    else:
        old = _age(entry.header.get("created_at"), now)
        if old is None or old > BACKUP_MAX:
            checks.append(Check("backup", WARN, "the backup package is not recent"))
        elif entry.status == "unverified":
            checks.append(Check("backup", WARN, "a package is here but the sidecar does not name it yet"))
        else:
            checks.append(Check("backup", OK, "a recent backup package matches the sidecar"))
    if out["task"] is None:
        checks.append(Check("schedule", WARN, "no scheduled task name can be made for this environment"))
    elif os.path.isdir(os.path.join(scheduled_tasks_dir, out["task"])):
        checks.append(Check("schedule", OK, f"the scheduled task {out['task']} exists"))
    else:
        checks.append(Check("schedule", WARN, f"no scheduled task {out['task']} yet"))
    age = _age(doc.get("last_seen"), now)
    if age is None:
        checks.append(Check("last_seen", WARN, "last_seen is not recorded"))
    elif age > LAST_SEEN_MAX:
        checks.append(Check("last_seen", WARN, "this environment has not been seen recently"))
    else:
        checks.append(Check("last_seen", OK, "seen recently"))
    port = doc.get("port")
    if type(port) is int and answers_as is not None:
        checks.append(_port_check(kind, doc, port, answers_as))
    checks.append(Check("grant", ASKED, "the Claude app's folder grant is not visible from files: ask the person"))
    out["checks"] = [c.view() for c in checks]
    return out


def scan(roots: list[str]) -> list[str]:
    """Environment folders (a real folder with an environment.json) one level under each root. Symlinks are not followed."""
    found = []
    for root in roots:
        try:
            entries = sorted(os.scandir(os.path.expanduser(root)), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False) and os.path.lexists(os.path.join(e.path, es.FILENAME)):
                    found.append(e.path)
            except OSError:
                continue
    return found


def status(roots: list[str], *, scheduled_tasks_dir: str, now: Optional[datetime] = None,
           answers_as: Optional[Callable[[int], Optional[str]]] = None, unsupported: Optional[str] = None) -> dict:
    """{environments: [...checks...], reminders: [{id, line}]}. One reminder per environment with no scheduled task, or one
    when there is no environment at all. Reminders are information only. `unsupported` is the server's one-line reason
    this platform cannot make an environment (Windows): then the empty machine is told that, never offered one."""
    dirs = scan(roots)
    # the port probes wait up to a second each: run them side by side so the whole answer takes about one probe, not N
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(dirs)))) as pool:
        envs = list(pool.map(lambda d: check(d, scheduled_tasks_dir=scheduled_tasks_dir, now=now, answers_as=answers_as), dirs))
    reminders = []
    for e in envs:
        sched = next((c for c in e["checks"] if c["name"] == "schedule"), None)
        if sched is not None and sched["status"] == WARN and e["task"]:
            who = e["slug"] if e["kind"] == "agent" else e["archive"]
            if isinstance(who, str) and _SAFE.fullmatch(who):
                ask = f"schedule {who}" if e["kind"] == "agent" else "set up the schedule"
                reminders.append({"id": e["task"], "line":
                                  f"{who} has no scheduled task yet. Say '{ask}' and I will make it and ask you for one "
                                  f"folder grant."})
    if not envs and unsupported:
        reminders.append({"id": "unsupported", "line": unsupported})
    elif not envs:
        reminders.append({"id": "none", "line": "This machine has no environment yet. Say 'create the environment' and I "
                                                "will make one (a plain key in its own folder, and a sealed backup)."})
    return {"environments": envs, "reminders": reminders}
