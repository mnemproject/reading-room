"""This machine's ID, and the per-chain fingerprint the room sends with what it answers through the intake (organization
plan, "The room answers the intake with a machine ID", decided 2026-12-07; O16).

THE ID. A random 256-bit value, made ONCE per machine the first time the room starts (`secrets`, never derived from
hardware: O3), kept in the room's own data dir as `machine-id.json` (0600, written atomically). It is not a key, so it
does not live in the operator vault, and it never leaves this machine: only a salted hash of it does.

THE FINGERPRINT, one per chain: `sha256("mnem-machine:v1:" + genesis + ":" + machine_id)`, 64 lowercase hex. It is
what the archivist's `machine` record holds as `fingerprint` ("the room's salted hash",
`content.directory_machine.FINGERPRINT_RE`). Salting with the genesis keeps one machine's fingerprints on two chains
unrelated to each other.

SENT on every POST the room's join deposit makes to an intake, as the header `X-Mnem-Machine` (`install` wraps the
`mnem_core.ops.join_request._http_json` once; `sending(fp)` scopes the value to the one deposit). The
intake rebuilds the packet from fixed fields, so a body field would be dropped; a header is additive and harmless to
an intake that does not read it.

THE CHECK (`check`) compares this room's fingerprint with the `fingerprint` of the directory's machine record that
lists the address the room acts as: match, mismatch (the address arrived here through the seed, or was restored on this
machine), unlisted (no machine record lists it: the root is never on one) or unknown (the directory cannot be read
here, and why). It is a WARNING and never reassigns anything. Registering the address on this machine (filing
`add_machine_address`), and minting a machine identity and filing `register_machine` (B2), are `machine_register.py`:
nothing HERE files a request.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

FILE_NAME = "machine-id.json"
HEADER = "X-Mnem-Machine"
SALT = "mnem-machine:v1:"
_ID_RE = re.compile(r"^[0-9a-f]{64}\Z")
_LOCK = threading.Lock()
STATES = ("match", "mismatch", "unlisted", "unknown")

#: the fingerprint the CURRENT deposit sends; set only inside `sending`, so no other POST carries it
CURRENT: contextvars.ContextVar = contextvars.ContextVar("mnem_machine_fingerprint", default=None)


class MachineIdError(Exception):
    """The machine ID file is there but is not one (never silently replaced: a new ID is a new machine)."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fingerprint(genesis: str, machine_id: str) -> str:
    """The per-chain salted hash of the machine ID: 64 lowercase hex."""
    if not isinstance(genesis, str) or not genesis:
        raise ValueError("a fingerprint is per chain: the genesis is needed")
    return hashlib.sha256(f"{SALT}{genesis}:{machine_id}".encode()).hexdigest()


class MachineId:
    """`machine-id.json` in the room's data dir."""

    def __init__(self, data_dir: str) -> None:
        self.dir = os.path.expanduser(data_dir)
        self.path = os.path.join(self.dir, FILE_NAME)

    def _read(self) -> Optional[dict]:
        try:
            with open(self.path, encoding="utf-8") as f:
                doc = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise MachineIdError(f"{self.path} is not readable ({type(e).__name__}); it is left as it is") from e
        if not isinstance(doc, dict) or not _ID_RE.match(str(doc.get("machine_id") or "")):
            raise MachineIdError(f"{self.path} holds no machine ID; it is left as it is")
        return doc

    def load(self) -> dict:
        """`{machine_id, created_at, version}`, made the first time and the same every time after. Two processes
        starting together (the server and the `mnem` CLI) make ONE: the file is linked into place, which fails when it
        is already there, and the loser reads the winner's."""
        with _LOCK:
            doc = self._read()
            if doc is not None:
                return doc
            os.makedirs(self.dir, exist_ok=True)
            doc = {"machine_id": secrets.token_hex(32), "created_at": _now(), "version": 1}
            tmp = f"{self.path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(doc, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                try:
                    os.link(tmp, self.path)
                except FileExistsError:
                    return self._read() or doc
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return doc

    def fingerprint(self, genesis: str) -> str:
        return fingerprint(genesis, self.load()["machine_id"])


# ---- sending it ------------------------------------------------------------------------------------------------------

class sending:
    """`with sending(fp): ...` — every POST the join-request module makes inside carries `X-Mnem-Machine: fp`."""

    def __init__(self, fp: Optional[str]) -> None:
        self.fp, self._token = fp, None

    def __enter__(self):
        self._token = CURRENT.set(self.fp)
        return self

    def __exit__(self, *exc):
        CURRENT.reset(self._token)
        return False


#: the full name the CURRENT deposit declares (a NAMED invite: `attach_handle`, the custodian made the person first);
#: set only inside `declaring`. `profile` is advisory and unsigned (`mnem_core.joinpackets`), so adding it here
#: changes nothing the packet's two signatures cover.
DECLARED_NAME: contextvars.ContextVar = contextvars.ContextVar("mnem_declared_full_name", default=None)

#: True while the CURRENT deposit is made by an identity nobody sits at (a headless join, an agent's, a machine's). It says so in
#: `profile.machine`, likewise unsigned: the custodian's side only ever uses it to ask a human, never to skip one.
NOBODY_HERE: contextvars.ContextVar = contextvars.ContextVar("mnem_nobody_here", default=False)

MAX_NAME = 120


def clean_name(value: Optional[str]) -> Optional[str]:
    """The name as it will be declared: NFKC, spaces collapsed, 1 to 120 characters, no control, bidi or invisible
    character (the same hygiene the machine nickname gets). Empty means none; anything else wrong raises ValueError."""
    import unicodedata
    name = " ".join(unicodedata.normalize("NFKC", value or "").split())
    if not name:
        return None
    if len(name) > MAX_NAME:
        raise ValueError(f"the name can be at most {MAX_NAME} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs") for c in name):
        raise ValueError("the name carries a control or invisible character")
    return name


class declaring:
    """`with declaring(name): ...` — the join request the deposit POSTs inside carries `profile.full_name = name`, and
    `profile.machine = "headless"` when `headless`."""

    def __init__(self, name: Optional[str], *, headless: bool = False) -> None:
        self.name, self.headless, self._tokens = name, headless, None

    def __enter__(self):
        self._tokens = DECLARED_NAME.set(self.name), NOBODY_HERE.set(self.headless)
        return self

    def __exit__(self, *exc):
        DECLARED_NAME.reset(self._tokens[0])
        NOBODY_HERE.reset(self._tokens[1])
        return False


def _post_with_header(url: str, body: Optional[dict], fp: str) -> dict:
    """`mnem_core.ops.join_request._http_json` for a POST, with the machine header beside its Content-Type."""
    import urllib.request
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", HEADER: fp})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 — the operator-provided intake URL
        return json.loads(resp.read())


def install(mod: Any) -> Any:
    """Wrap `mod._http_json` (`mnem_core.ops.join_request`) once: a POST made while `CURRENT` is set carries the
    header; everything else goes through the module's own function untouched."""
    orig = getattr(mod, "_http_json", None)
    if orig is None or getattr(orig, "_mnem_machine", False):
        return mod

    def _http_json(method: str, url: str, body: Optional[dict] = None) -> dict:
        fp, name = CURRENT.get(), DECLARED_NAME.get()
        said = {**({"full_name": name} if name else {}), **({"machine": "headless"} if NOBODY_HERE.get() else {})}
        if said and str(method).upper() == "POST" and isinstance(body, dict):
            body = {**body, "profile": {**(body.get("profile") or {}), **said}}
        if fp and str(method).upper() == "POST":
            return _post_with_header(url, body, fp)
        return orig(method, url, body)

    _http_json._mnem_machine = True  # type: ignore[attr-defined]
    mod._http_json = _http_json
    return mod


# ---- the check -------------------------------------------------------------------------------------------------------

def check(directory: Optional[dict], address: Optional[str], fp: Optional[str], *,
          unavailable: Optional[str] = None) -> dict:
    """Pure. `directory` is `departments.read_directory`'s result (or None, with `unavailable` saying why)."""
    from content import directory_machine as dm
    if not address:
        return {"state": "unknown", "why": "no identity acts here"}
    if not fp:
        return {"state": "unknown", "why": "this archive's chain (genesis) is not known here, so there is no "
                                           "fingerprint to compare"}
    if directory is None:
        return {"state": "unknown", "why": f"the directory cannot be read here: {unavailable or 'not held'}"}
    listing = []
    for r in directory.get("machines") or []:
        entries = [a for a in dm.machine_address_entries(r) if dm.same_address(a.get("address"), address)]
        if entries:
            listing.append((r, entries[0]))
    if not listing:
        return {"state": "unlisted", "address": address,
                "why": (f"no machine record lists {address}. The root (made from your recovery words) is never on a "
                        "machine record; a machine address is listed once its machine is registered.")}
    for r, _ in listing:
        if r.get("fingerprint") == fp:
            return {"state": "match", "address": address, "machine": r.get("machine"),
                    "person": (dm.owner_of(r) or (None, None))[1]}
    names = [r.get("machine") for r, _ in listing]
    unprinted = [r.get("machine") for r, _ in listing if not r.get("fingerprint")]
    if len(unprinted) == len(listing):
        return {"state": "unknown", "address": address, "machines": names,
                "why": (f"the machine record that lists {address} ({', '.join(map(str, names))}) carries no "
                        "fingerprint, so the room cannot tell whether it is this machine")}
    return {"state": "mismatch", "address": address, "machines": names,
            "why": (f"the directory lists {address} on another machine ({', '.join(map(str, names))}), not this one. "
                    "It arrived here through your recovery words, or was restored on this machine. Nothing is "
                    "changed: the archive's records stay as they are."),
            "offer": ("Register this address on this machine: mint this machine's own identity and file a request "
                      "to your custodian, signed by your root, that adds it to this machine's address list "
                      "(add_machine_address) or registers the machine. The room shows the sheet first and files only "
                      "on your yes (GET …/machine/register)."),
            "action": {"endpoint": "machine/register"}}


class MachineService:
    """`directory(archive)` is `departments.directory_from_books` bound to the room's services (raises
    DirectoryUnavailable with the reason)."""

    def __init__(self, machine: MachineId, join: Any, directory: Callable[[str], dict]) -> None:
        self.machine, self.join, self._dir = machine, join, directory

    def genesis(self, archive: str) -> Optional[str]:
        try:
            g = (self.join.join_response(archive) or {}).get("genesis")
        except Exception:  # noqa: BLE001 — no join answer yet: no chain known
            g = None
        if not g:
            try:
                g = self.join._held_genesis(archive)
            except Exception:  # noqa: BLE001
                g = None
        return g or None

    def view(self, archive: str) -> dict:
        doc = self.machine.load()
        g = self.genesis(archive)
        fp = fingerprint(g, doc["machine_id"]) if g else None
        try:
            address = self.join.address(archive)
        except Exception:  # noqa: BLE001
            address = None
        directory, why = None, None
        if address and fp:
            try:
                directory = self._dir(archive)
            except Exception as exc:  # noqa: BLE001 — DirectoryUnavailable carries its reason; anything else too
                why = str(exc) or type(exc).__name__
        # a prefix of the FINGERPRINT (what the archive's record holds), never of the raw ID
        return {"archive": archive, "fingerprint_short": fp[:8] if fp else None, "created_at": doc.get("created_at"),
                "fingerprint": fp, "address": address, "check": check(directory, address, fp, unavailable=why)}
