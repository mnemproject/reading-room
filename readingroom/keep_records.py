"""The records of "Keep this" (docs/keep-this.md): where a private version is, and what it says. Pure: no book, no disk.

    a version           /versions/YYYY/MM/DD/<HHMM>-<6hex>/<hundred>/<number>.yobj          `project_version`
    its fingerprint     /version-prints/YYYY/MM/DD/<HHMM>-<6hex>/<hundred>/<number>.yobj    `version_print`
    the making record   /making/YYYY/MM/DD/<HHMM>-<6hex>.yobj                               `making`, one for the project

The first and the third are mnembyte's (its docs/stage3-records.md); tests/fixtures/keep/records.json holds records its own
code made, and tests/test_keep_records.py compares. FOLDER AND FILE NAMES ARE NOT SEALED in a book, so none of these paths
holds a title. The id of a project is the id of its making.
"""
from __future__ import annotations

import json
import re
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

VERSION, PRINT, MAKING = "project_version", "version_print", "making"
MOST_FILES = 2_000                    # in one version, all its parts together
MOST_VERSIONS = 99_999
ID = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})-([0-9]{4})-([0-9a-f]{6})")
HASH = re.compile(r"blake3:[0-9a-f]{64}")
KURI = re.compile(r"blake3://[0-9a-f]{64}")
_AT = r"/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]{4}-[0-9a-f]{6}"
PATHS = {f"/ytypes/{VERSION}/": re.compile(rf"/versions{_AT}/[0-9]{{5}}/[0-9]{{5}}\.yobj"),
         f"/ytypes/{PRINT}/": re.compile(rf"/version-prints{_AT}/[0-9]{{5}}/[0-9]{{5}}\.yobj"),
         f"/ytypes/{MAKING}/": re.compile(rf"/making{_AT}\.yobj")}


def _dated(top: str, ident: Any) -> str:
    m = ID.fullmatch(ident) if isinstance(ident, str) else None
    if m is None:
        raise ValueError("an id is YYYYMMDD-HHMM-<6 hex>")
    datetime.strptime("".join(m.groups()[:4]), "%Y%m%d%H%M")            # a day that exists
    y, mo, d, hm, tail = m.groups()
    return f"/{top}/{y}/{mo}/{d}/{hm}-{tail}"


def _numbered(n: Any) -> str:
    if type(n) is not int or not 1 <= n <= MOST_VERSIONS:
        raise ValueError(f"a version is a number from 1 to {MOST_VERSIONS}")
    return f"{n // 100 * 100:05d}/{n:05d}"


def version_path(project: str, n: int) -> str:
    return f"{_dated('versions', project)}/{_numbered(n)}.yobj"


def print_path(project: str, n: int) -> str:
    return f"{_dated('version-prints', project)}/{_numbered(n)}.yobj"


def making_path(project: str) -> str:
    return _dated("making", project) + ".yobj"


def windows_can_hold(path: str) -> bool:
    """Can Windows make this file, and inside the folder? It reads `:` as a drive or as a hidden part of a file, and drops a last dot or space."""
    return not any(re.search(r'[<>:"|?*]', s) or s[-1] in ". " or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", s) for s in path.split("/"))


def at_version_path(path: str, top: str = "versions") -> Optional[tuple]:
    """`(project, number)` of a version's path, or None. The path says it, never what is written in the file. `top="version-prints"`: of a
    fingerprint's."""
    m = re.fullmatch(rf"/{top}/(\d{{4}})/(\d{{2}})/(\d{{2}})/(\d{{4}}-[0-9a-f]{{6}})/\d{{5}}/(\d{{5}})\.yobj", path)
    if m:
        path = "/versions" + path[len(top) + 1:]
    if not m:
        return None
    project, n = f"{m[1]}{m[2]}{m[3]}-{m[4]}", int(m[5])
    try:
        return (project, n) if version_path(project, n) == path else None
    except ValueError:
        return None


def canonical(x: Any) -> bytes:
    return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(data: bytes) -> str:
    import blake3
    return "blake3:" + blake3.blake3(data).hexdigest()


def layer_hash(files: list, entry: str = "") -> str:
    """What the files ARE, whatever they were sealed as (mnembyte's rule, "The hash of a version")."""
    rows = sorted(([f["path"], f["hash"], f["size"], f.get("mime_type", "")] for f in files), key=lambda x: x[0].encode("utf-8"))
    if any(type(x[2]) is not int for x in rows):
        raise ValueError("a size is a whole number")
    if len({x[0] for x in rows}) != len(rows):
        raise ValueError("two files with one path")
    return digest(canonical([entry, rows]))


def fingerprint(rec: dict) -> str:
    """What a version WAS when it was kept. No sealed address, `uuid`, `published` or `new_bytes`: those may change when it
    moves, is copied or is published, and it is still the same version."""
    r = rec.get("render")
    return digest(canonical({
        "format": "mnembyte-private-version-1", "project_id": rec["project_id"], "number": rec["number"], "saved_at": rec["saved_at"],
        "files": layer_hash(rec["files"]), "render": [r["hash"], r["size"], r["mime_type"]] if r else None,
        "making": rec.get("making", ""), "tool": rec.get("tool", ""), "notes": rec.get("notes", "")}))


def type_doc(name: str) -> dict:
    return json.loads((Path(__file__).parent / "types" / f"{name}.ytype").read_text(encoding="utf-8"))


def _record(name: str, **fields: Any) -> dict:
    doc = type_doc(name)
    return {"ytype": f"/ytypes/{name}/", "ytype_label": doc["label"], "ytype_version": doc["$version"], "name": name,
            "label": doc["label"], "description": "", "uuid": str(uuid.uuid4()), **fields}


def version_record(project: str, n: int, at: str, files: list, *, render: Optional[dict], tool: str, notes: str, new_bytes: int) -> dict:
    more = {k: v for k, v in (("render", render), ("tool", tool), ("notes", notes)) if v}
    return _record(VERSION, version=str(n), kuri=layer_hash(files), project_id=project, number=n, saved_at=at, files=files,
                   making=making_path(project), new_bytes=new_bytes, **more)


def print_record(rec: dict) -> dict:
    return _record(PRINT, project_id=rec["project_id"], number=rec["number"], fingerprint=fingerprint(rec), at=rec["saved_at"])


def safe_path(p: Any) -> bool:
    """A file's place inside a version: relative, no step out of the folder, nothing a disk would read another way. Every kind of space is
    fine: macOS puts a narrow one before "PM" in a screenshot's name, and Japanese has a wide one."""
    return (isinstance(p, str) and 0 < len(p) <= 1024 and "\\" not in p
            and all(c.isprintable() or c in "\u200c\u200d" or unicodedata.category(c) == "Zs" for c in p)
            and all(s not in ("", ".", "..") for s in p.split("/")))


def checked(rec: Any, project: str, n: int) -> dict:
    """The record at `version_path(project, n)`, whole and about that very version, or ValueError."""
    if not isinstance(rec, dict) or rec.get("ytype") != f"/ytypes/{VERSION}/" or (rec.get("project_id"), rec.get("number")) != (project, n):
        raise ValueError("this record is not that version's")
    parts = list(rec.get("files") or []) + ([rec["render"]] if rec.get("render") else [])
    for f in parts:
        if not HASH.fullmatch(str(f.get("hash"))) or not KURI.fullmatch(str(f.get("kuri"))) or type(f.get("size")) is not int:
            raise ValueError("a file in this version has no hash, address or size")
    if not all(safe_path(f.get("path")) for f in rec["files"]) or len(parts) > MOST_FILES:
        raise ValueError("this version's files cannot be put back safely")
    if rec.get("kuri") != layer_hash(rec["files"]):
        raise ValueError("this version's files are not the ones it names")
    return rec
