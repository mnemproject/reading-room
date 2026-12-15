"""The non-secret sidecar `environment.json` beside a sealed package (archivist plan §6B.2, row E1).

The package's manifest is sealed, so browsing needs something public: this file. It holds an environment's address, archive,
folder and last-seen time and the package fingerprint, and NEVER a key, seed, phrase, token or grant. Browsing is sidecars plus
`sealed_package.peek_header`: no passphrase, no key.

THREE schemas share the file name, told apart by the `schema` STRING (one module holds all three so they stay aligned):
  * `mnem.environment/1`          this module's: kinds person and custodian-env.
  * `mnem.tenant-environment/1`   the archivist's tenant file (mnem-archivist `arann/tenantenv.py`, SA4): the same fields as
                                  the archivist writes, with `tenant_url`. Kind tenant.
  * `mnem.agent-environment/1`    the agent environment file `environments.py` writes. It is RECOGNISED here (a read-only
                                  summary) and never rewritten: `Environments.read` depends on it.
`package_fingerprint` is what `peek_header(package)["package_fingerprint"]` returns; null while no package is sealed yet (a
warning, not a refusal: the sidecar is written before any package exists).

Every field is a scalar; an unknown field is refused; every name and value is scanned for key shapes. An error message never
repeats a value, and a field name that is odd, key-shaped or secret-named is shown as `<redacted>`. Reading never raises: an
unreadable, oversized, special or symlinked file comes back as a `problem`."""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

from readingroom import sealed_package as sp

SCHEMA = "mnem.environment/1"
TENANT_SCHEMA = "mnem.tenant-environment/1"
AGENT_SCHEMA = "mnem.agent-environment/1"
FILENAME = "environment.json"
PACKAGE_SUFFIX = ".sealed"
MAX_SIDECAR_BYTES = 16 * 1024
KINDS = {SCHEMA: ("person", "custodian-env"), TENANT_SCHEMA: ("tenant",)}

_COMMON = ("schema", "kind", "address", "archive", "folder", "last_seen", "package_fingerprint")
REQUIRED = {SCHEMA: _COMMON, TENANT_SCHEMA: _COMMON + ("tenant_url",)}
FIELDS = {SCHEMA: frozenset(_COMMON + ("port", "package", "principal_book", "genesis")),
          TENANT_SCHEMA: frozenset(_COMMON + ("port", "tenant_url", "package", "principal_book", "genesis"))}
#: the agent file's fields shown in a summary (public by construction)
AGENT_SUMMARY = ("slug", "name", "department", "address", "deployment", "port", "created_at", "kind", "last_seen",
                 "package", "package_fingerprint")

_ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{46,48}")                   # an SS58 address: public
_ARCHIVE = re.compile(r"[a-z][a-z0-9-]{1,38}[a-z0-9]")
_FP = re.compile(r"[0-9a-f]{64}")
_GENESIS = re.compile(r"0x[0-9a-f]{64}")
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_PKG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")                  # no "/", no leading dot (".." is also refused)
_BOOK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_FIELDNAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
#: a field NAME that says "secret" is refused outright, even if the value looks harmless
_SECRET_NAME = re.compile(r"key|seed|mnemonic|secret|private|token|passw|passwd|phrase|words|grant|credential", re.I)
_MAXSTR = 512
#: top-level fields whose value is a public 64-hex id (a hash looks like a hex seed by design): exempt from the value scan
#: only when they match their exact format, which `_check_values` enforces
_EXEMPT = {"package_fingerprint": _FP, "genesis": _GENESIS}


class SidecarError(ValueError):
    """The sidecar is not acceptable; the message never repeats a value or an odd field name."""


class _FileProblem(SidecarError):
    """The file itself is wrong (a symlink, a FIFO, too large): the message starts with 'is'."""


def key_shaped(text: str) -> bool:
    """True when `text` could be key material under any reading the sealed package's own guard knows (hex or base64 seeds,
    recovery phrases joined by hyphens, commas, Title Case, numbered, behind a path), or is 12+ short lowercase words."""
    t = text.strip()
    if sp._dangerous(t):
        return True
    words = t.split()
    return len(words) >= 12 and all(re.fullmatch(r"[a-z]{3,8}", w) for w in words)


def _name(k: Any) -> str:
    """A field name fit to show: a plain lowercase identifier that is neither secret-named nor key-shaped."""
    if isinstance(k, str) and _FIELDNAME.fullmatch(k) and not _SECRET_NAME.search(k) and not key_shaped(k):
        return k
    return "<redacted>"


def scan(obj: Any, *, exempt: tuple = tuple(_EXEMPT), _path: str = "") -> list[str]:
    """Where key material may be: the PATHS (names redacted; never the values) of every field name or string value that looks
    like a key. `exempt` names top-level fields holding a public 64-hex id."""
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            here = f"{_path}.{_name(k)}" if _path else _name(k)
            if not isinstance(k, str) or _SECRET_NAME.search(k) or key_shaped(k):
                found.append(here + " (name)")
            if not (_path == "" and k in exempt):
                found.extend(scan(v, exempt=exempt, _path=here))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            found.extend(scan(v, exempt=exempt, _path=f"{_path}[{i}]"))
    elif isinstance(obj, str):
        if key_shaped(obj):
            found.append(_path or "(value)")
    elif isinstance(obj, bytes):
        found.append(_path or "(bytes)")
    return found


def _url_ok(v: str) -> bool:
    try:
        u = urlsplit(v)
    except ValueError:
        return False
    return u.scheme == "https" and bool(u.hostname) and "@" not in u.netloc and not u.query and not u.fragment


def _folder_ok(v: str) -> bool:
    return 0 < len(v) <= _MAXSTR and "\x00" not in v and os.path.isabs(v) and ".." not in v.split(os.sep)


_SPECS = {
    "address": lambda v: bool(_ADDRESS.fullmatch(v)), "archive": lambda v: bool(_ARCHIVE.fullmatch(v)),
    "folder": _folder_ok, "last_seen": lambda v: bool(_ISO.fullmatch(v)),
    "package_fingerprint": lambda v: bool(_FP.fullmatch(v)), "genesis": lambda v: bool(_GENESIS.fullmatch(v)),
    "package": lambda v: bool(_PKG.fullmatch(v)) and ".." not in v, "principal_book": lambda v: bool(_BOOK.fullmatch(v)),
    "tenant_url": lambda v: len(v) <= _MAXSTR and _url_ok(v),
}
_NULLABLE = {"last_seen", "package_fingerprint", "principal_book", "genesis", "package"}


def validate(doc: Any) -> dict:
    """Check a sidecar of this module's schemas (not the agent file); return it, or raise `SidecarError`."""
    if not isinstance(doc, dict):
        raise SidecarError("the sidecar is not an object")
    schema = doc.get("schema")
    if schema not in KINDS:
        raise SidecarError("the sidecar's schema is not one this room writes")
    unknown = [k for k in doc if k not in FIELDS[schema]]
    if unknown:
        raise SidecarError("the sidecar has a field this version does not know: " + ", ".join(_name(k) for k in unknown))
    nested = [k for k, v in doc.items() if not (v is None or isinstance(v, (str, int)) and not isinstance(v, bytes))]
    if nested:                                           # every field is a scalar: nothing nests a value under a key name
        raise SidecarError("these fields must be plain values: " + ", ".join(_name(k) for k in nested))
    missing = [f for f in REQUIRED[schema] if f not in doc]
    if missing:
        raise SidecarError(f"the sidecar lacks: {', '.join(missing)}")
    bad = scan(doc)
    if bad:
        raise SidecarError(f"key-shaped content at: {', '.join(bad)}")
    if doc["kind"] not in KINDS[schema]:
        raise SidecarError("kind is not one this schema allows")
    for name, ok in _SPECS.items():
        if name not in doc:
            continue
        v = doc[name]
        if v is None and name in _NULLABLE:
            continue
        if not (isinstance(v, str) and ok(v)):
            raise SidecarError(f"{name} is not acceptable")
    if "port" in doc and not (type(doc["port"]) is int and 1 <= doc["port"] <= 65535):   # absent is fine; null is not
        raise SidecarError("port is not a port (1..65535)")
    return doc


def make(*, kind: str, address: str, archive: str, folder: str, last_seen: Optional[str] = None,
         package_file: Optional[str] = None, port: Optional[int] = None, tenant_url: Optional[str] = None,
         principal_book: Optional[str] = None, genesis: Optional[str] = None) -> dict:
    """A sidecar. Its fingerprint is read from the package at `package_file`, or null while none is sealed yet."""
    fp = sp.peek_header(sp.read_container(package_file))["package_fingerprint"] if package_file else None
    tenant = kind == "tenant"
    doc = {"schema": TENANT_SCHEMA if tenant else SCHEMA, "kind": kind, "address": address, "archive": archive,
           "folder": folder, "last_seen": last_seen, "package_fingerprint": fp}
    if tenant:
        doc["tenant_url"] = tenant_url
    if package_file:
        doc["package"] = os.path.basename(package_file)
    if port is not None:                  # never written as null: the archivist's validator refuses `port: null`
        doc["port"] = port
    for k, v in (("principal_book", principal_book), ("genesis", genesis)):
        if v is not None:
            doc[k] = v
    return validate(doc)


def _read_regular(path: str, limit: int) -> bytes:
    """At most `limit` bytes of a REGULAR file, never following a symlink and never blocking on a FIFO or device."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise
    except OSError:
        raise _FileProblem("is a symlink or cannot be opened") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _FileProblem("is not a plain file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise _FileProblem("is too large")
    return data


def _packages(directory: str, doc: dict) -> tuple[list[dict], list[str]]:
    """(headers of the package(s) beside the sidecar, problems). The named `package`, else every `*.sealed` there."""
    names = [doc["package"]] if doc.get("package") else sorted(
        n for n in _listdir(directory) if n.endswith(PACKAGE_SUFFIX) and not n.startswith("."))
    headers, problems = [], []
    for n in names:
        try:
            headers.append(sp.peek_header(sp.read_container(os.path.join(directory, n))))
        except FileNotFoundError:
            problems.append(f"the package {n} is not beside the sidecar")
        except Exception as err:  # noqa: BLE001  a damaged package is reported, never fatal
            problems.append(f"{n} is not a readable package ({type(err).__name__})")
    return headers, problems


def _listdir(d: str) -> list[str]:
    try:
        return os.listdir(d)
    except OSError:
        return []


def write(directory: str, doc: dict) -> str:
    """Validate and write `<directory>/environment.json` atomically (mode 0600). Refuses to replace an agent environment
    file, and refuses a fingerprint that no package beside it carries (a seed cannot ride in that field)."""
    validate(doc)
    path = os.path.join(directory, FILENAME)
    if os.path.lexists(path):             # only ever replace a file that is clearly one of ours
        try:
            existing = json.loads(_read_regular(path, MAX_SIDECAR_BYTES))
        except (OSError, ValueError, SidecarError):
            raise SidecarError("an environment.json is here that is not readable as one of ours; it is not replaced") from None
        if isinstance(existing, dict) and existing.get("schema") == AGENT_SCHEMA:
            raise SidecarError("an agent environment file is here; it is not rewritten")
        if not (isinstance(existing, dict) and existing.get("schema") in KINDS):
            raise SidecarError("an environment.json is here that is not readable as one of ours; it is not replaced")
    if doc["package_fingerprint"] is not None:
        headers, _ = _packages(directory, doc)
        if doc["package_fingerprint"] not in [h["package_fingerprint"] for h in headers]:
            raise SidecarError("package_fingerprint is not the header of a package beside the sidecar")
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".environment.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


@dataclass
class Entry:
    path: str                       # the environment folder
    sidecar: Optional[dict] = None
    header: Optional[dict] = None   # peek_header of the package beside it
    status: str = "ok"              # ok | unverified (nothing to compare) | mismatch | problem
    problem: Optional[str] = None
    warnings: list = field(default_factory=list)
    present: bool = False           # the sidecar's folder exists on this machine
    kind: Optional[str] = None

    def view(self) -> dict:
        """What a page may see. The fingerprint is shown whole only when it checked out against a package."""
        def cut(d):
            if d is None or self.status == "ok":
                return d
            return {k: (v[:12] + "…" if k == "package_fingerprint" and isinstance(v, str) else v) for k, v in d.items()}
        return {"path": self.path, "kind": self.kind, "status": self.status, "problem": self.problem,
                "warnings": list(self.warnings), "present": self.present, "sidecar": cut(self.sidecar),
                "package": cut(self.header)}


def _agent_entry(e: Entry, doc: dict) -> Entry:
    """The merged agent environment file: a read-only summary, never a problem unless it is not what it says."""
    summary = {k: doc[k] for k in AGENT_SUMMARY if k in doc}
    if (not isinstance(doc.get("slug"), str) or not isinstance(doc.get("address"), str)
            or any(not (v is None or isinstance(v, (str, int))) for v in summary.values())
            or scan({k: v for k, v in summary.items()})):
        e.status, e.problem = "problem", f"{FILENAME}: not an agent environment file this room can read"
        return e
    e.kind, e.present = "agent", True
    shown = {**summary, "schema": AGENT_SCHEMA, "kind": "agent"}
    fp = doc.get("package_fingerprint")
    if fp is None:                                    # agent seeds are disposable: a package is optional
        e.sidecar, e.status = shown, "unverified"
        e.warnings.append("an agent environment: there is no sealed package to check it against")
        return e
    pkg = doc.get("package")
    if not (isinstance(fp, str) and _FP.fullmatch(fp) and isinstance(pkg, str) and _PKG.fullmatch(pkg) and ".." not in pkg
            and (doc.get("last_seen") is None or (isinstance(doc["last_seen"], str) and _ISO.fullmatch(doc["last_seen"])))):
        # checked BEFORE anything is shown: a bad value never reaches a page, not even cut short
        e.status, e.problem = "problem", f"{FILENAME}: the agent's package or last_seen field is not acceptable"
        return e
    e.sidecar = shown
    headers, problems = _packages(e.path, doc)
    e.status = "unverified"
    if problems:
        e.warnings.append(problems[0])
        return e
    matching = [h for h in headers if h["package_fingerprint"] == fp]
    e.header = (matching or headers or [None])[0]
    if matching:
        e.status = "ok"
    else:
        e.status, e.problem = "mismatch", f"{FILENAME} does not belong to the package beside it (fingerprint differs)"
    return e


def inspect(directory: str) -> Entry:
    """One environment folder: its sidecar and the package beside it. Never raises."""
    e = Entry(path=directory)
    try:
        doc = json.loads(_read_regular(os.path.join(directory, FILENAME), MAX_SIDECAR_BYTES).decode("utf-8-sig"))
        if isinstance(doc, dict) and doc.get("schema") == AGENT_SCHEMA:
            return _agent_entry(e, doc)
        validate(doc)
    except SidecarError as err:
        e.status, e.problem = "problem", f"{FILENAME} {err}" if isinstance(err, _FileProblem) else f"{FILENAME}: {err}"
        return e
    except (OSError, ValueError, RecursionError) as err:
        e.status, e.problem = "problem", f"{FILENAME} cannot be read ({type(err).__name__})"
        return e
    e.sidecar, e.kind = doc, doc["kind"]
    folder = os.path.expanduser(doc["folder"])
    e.present = os.path.isdir(folder)
    fp = doc["package_fingerprint"]
    headers, problems = _packages(directory, doc)
    for p in problems:
        if "not beside" in p:
            e.warnings.append(p)
        else:
            e.status, e.problem = "problem", p
    if os.path.realpath(folder) != os.path.realpath(directory):
        e.status, e.problem = "mismatch", f"{FILENAME} names a different folder (a copied sidecar?)"
        return e
    if e.status == "problem":
        return e
    matching = [h for h in headers if h["package_fingerprint"] == fp]
    e.header = (matching or headers or [None])[0]
    if fp is None:
        e.status = "unverified"
        e.warnings.append("no package has been sealed for this environment yet")
    elif not headers:
        e.status = "unverified"
    elif not matching:
        e.status, e.problem = "mismatch", f"{FILENAME} does not belong to the package beside it (fingerprint differs)"
    return e


def browse(root: str) -> dict:
    """Environments under `root` (one folder each, with a sidecar) and loose packages (backups with no sidecar), no passphrase.
    A symlinked folder or package is reported, never followed."""
    out = {"environments": [], "backups": [], "problems": []}
    try:
        entries = sorted(os.scandir(root), key=lambda x: x.name)
    except OSError:
        return out
    for ent in entries:
        try:
            if ent.is_symlink():
                if os.path.exists(os.path.join(ent.path, FILENAME)) or ent.name.endswith(PACKAGE_SUFFIX):
                    out["problems"].append({"path": ent.path, "status": "problem", "problem": "is a symlink; it is not followed"})
            elif ent.is_dir(follow_symlinks=False) and os.path.lexists(os.path.join(ent.path, FILENAME)):
                e = inspect(ent.path)
                (out["problems"] if e.status == "problem" else out["environments"]).append(e.view())
            elif ent.name.endswith(PACKAGE_SUFFIX) and not ent.is_dir(follow_symlinks=False):
                out["backups"].append({"file": ent.name, "package": sp.peek_header(sp.read_container(ent.path))})
        except Exception as err:  # noqa: BLE001
            out["problems"].append({"path": ent.path, "status": "problem",
                                    "problem": f"cannot be read ({type(err).__name__})"})
    return out
