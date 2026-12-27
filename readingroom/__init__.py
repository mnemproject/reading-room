"""Reading Room — a local-first web app over an operator's mnem archive.

**WHICH BUILD THIS IS.** A build (the nightly's download zip, `ops/release.py`'s updater payload) writes
`readingroom/_build.py` beside this file: one literal, `BUILD = {"version", "commit", "line", "built_at"}`, made by
`build_source` / `write_build` below. It is generated and never committed (.gitignore). A checkout without it is a
run from source: `__version__` is `SOURCE_VERSION` and the line is `source`.

The file is READ, never imported or run: `read_build` parses it and takes the one literal (`ast.literal_eval`), so
nothing in it executes, and a damaged or hand-edited file reads as a run from source rather than a crash at import.
"""
from __future__ import annotations

import ast
import os
import re
from typing import Optional

#: What a run from source (a checkout with no `_build.py`) reports as its version.
SOURCE_VERSION = "0.1.0+source"
#: The generated file's name, beside this one.
BUILD_FILE = "_build.py"
#: A build record is a few hundred bytes; anything larger is not one, and is not parsed.
MAX_BUILD_BYTES = 4096
#: The lines a build can name: the release lines (readingroom/updates.py LINES) and `source`.
BUILD_LINES = ("stable", "nightly", "source")

_VERSION_RE = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")       # M.N.P, as updates.py
_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")
_WHEN_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _source() -> dict:
    return {"version": SOURCE_VERSION, "commit": "", "line": "source", "built_at": ""}


def build_problem(info) -> Optional[str]:
    """Why `info` is not a build record a build may write (None when it is one): `version` M.N.P, `commit` a hex
    git sha (7 to 40), `line` stable/nightly, `built_at` `YYYY-MM-DDTHH:MM:SSZ`, and nothing else."""
    if not isinstance(info, dict) or set(info) != {"version", "commit", "line", "built_at"}:
        return "a build record is exactly {version, commit, line, built_at}"
    if not (isinstance(info["version"], str) and _VERSION_RE.fullmatch(info["version"])):
        return f"version {info['version']!r} is not M.N.P"
    if not (isinstance(info["commit"], str) and _COMMIT_RE.fullmatch(info["commit"])):
        return f"commit {info['commit']!r} is not a git sha"
    if info["line"] not in BUILD_LINES or info["line"] == "source":
        return f"line {info['line']!r} is not a release line"
    if not (isinstance(info["built_at"], str) and _WHEN_RE.fullmatch(info["built_at"])):
        return f"built_at {info['built_at']!r} is not YYYY-MM-DDTHH:MM:SSZ"
    return None


def build_source(*, version: str, commit: str, line: str, built_at: str) -> str:
    """The text of `readingroom/_build.py` for one build. ValueError for anything `build_problem` refuses, so a
    build can never write a record this program would not read back. The text is the same for the same inputs."""
    info = {"version": version, "commit": commit, "line": line, "built_at": built_at}
    why = build_problem(info)
    if why:
        raise ValueError(f"refusing to write {BUILD_FILE}: {why}")
    body = ",\n".join(f"    {k!r}: {info[k]!r}" for k in ("version", "commit", "line", "built_at"))
    return ('"""Written by the build (readingroom.build_source); never committed. Read, never imported."""\n'
            f"BUILD = {{\n{body},\n}}\n")


def write_build(package_dir: str, *, version: str, commit: str, line: str, built_at: str) -> str:
    """Write `<package_dir>/_build.py` (`package_dir` is a `readingroom/` folder of the tree being built) and return
    its path. The writer `ops/nightly.py` and `ops/release.py` call."""
    text = build_source(version=version, commit=commit, line=line, built_at=built_at)
    path = os.path.join(package_dir, BUILD_FILE)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return path


def read_build(path: Optional[str] = None) -> dict:
    """The build record in `path` (default: this package's `_build.py`), or the run-from-source record when there is
    none or it is not exactly one valid `BUILD = {…}` literal. Never raises, never executes the file."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), BUILD_FILE)
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_BUILD_BYTES + 1)
        if len(raw) > MAX_BUILD_BYTES:
            return _source()
        tree = ast.parse(raw.decode("utf-8"), filename=path)
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError, MemoryError, RecursionError):
        return _source()
    found = [n for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
             and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "BUILD"]
    if len(found) != 1:
        return _source()
    try:
        info = ast.literal_eval(found[0].value)
    except (ValueError, SyntaxError, TypeError, RecursionError):
        return _source()
    return dict(info) if build_problem(info) is None else _source()


# when pytest runs this process (8.2 and later say so) or a test started it, and only then: the person's own vaults are out of
# reach (readingroom/vault_guard.py)
if "PYTEST_VERSION" in os.environ or "MNEM_TEST_GUARDED_VAULTS" in os.environ:
    from . import vault_guard
    vault_guard.arm()

BUILD = read_build()
__version__ = BUILD["version"]
