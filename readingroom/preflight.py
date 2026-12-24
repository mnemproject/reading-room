"""`python -m readingroom.preflight` — the checks table `./setup.sh` ends with.

One row per thing the Reading Room needs on this machine, each one TRIED rather than looked for: a
service package is imported, Pillow opens, `ffmpeg -version` answers. Exit 1 when a REQUIRED row fails.
`ffmpeg`/`ffprobe` are not required to start the room, so their absence is a warning — but the room
refuses image and video uploads without them, and the row says so. Likewise kubo (`ipfs`): NFT
bookmarks (`ops/nft-archive.py`) compute and verify CIDs with it and refuse to run without it.
"""
from __future__ import annotations

import importlib
import json
import os
import platform
import shutil
import subprocess
import sys

YES, NO, WARN = "yes", "NO", "warn"


def _ffmpeg_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        return "brew install ffmpeg"
    if system == "Windows":
        return "winget install ffmpeg"
    return "sudo apt install ffmpeg (or your distribution's package)"


def _kubo_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        return "brew install ipfs"
    if system == "Windows":
        return "winget install IPFS.Kubo (or https://docs.ipfs.tech/install/command-line/)"
    return "the kubo binary from https://docs.ipfs.tech/install/command-line/"


def _kubo() -> tuple:
    """kubo (`ipfs`): present and answering `ipfs version`. Not installed by setup."""
    path = shutil.which("ipfs")
    if not path:
        return WARN, f"not on PATH — NFT bookmarks are refused without it; install with: {_kubo_hint()}"
    try:
        r = subprocess.run([path, "version"], capture_output=True, text=True, timeout=20)
    except Exception as e:  # noqa: BLE001
        return WARN, f"{path} did not answer ({type(e).__name__}: {e})"
    out = (r.stdout or r.stderr).strip().splitlines()
    return (YES, (out[0] if out else path)[:70]) if r.returncode == 0 else (WARN, f"{path} exited {r.returncode}")


def _import(name: str) -> tuple:
    try:
        mod = importlib.import_module(name)
    except Exception as e:  # noqa: BLE001 — the failure IS the reading
        return NO, f"{type(e).__name__}: {e}"
    return YES, os.path.dirname(getattr(mod, "__file__", "") or "") or "(namespace)"


def _mnem_core() -> tuple:
    """mnem-core, the wheel setup installs first (vendor/VENDORED.json `mnem_core`): its version and the yettagam
    schema snapshot it carries, which `content.schema` is an alias of."""
    try:
        from importlib.metadata import version
        from mnem_core import schema
        with open(os.path.join(schema._BUNDLE, "index.json"), encoding="utf-8") as fh:
            snap = json.load(fh)["version"]
        return YES, f"{version('mnem-core')} (yettagam schema {snap})"
    except Exception as e:  # noqa: BLE001 — the failure IS the reading
        return NO, f"{type(e).__name__}: {e}"


def _tool(name: str) -> tuple:
    path = shutil.which(name)
    if not path:
        return WARN, (f"not on PATH — image and video uploads are refused without it; "
                      f"install with: {_ffmpeg_hint()}")
    try:
        r = subprocess.run([path, "-version"], capture_output=True, text=True, timeout=20)
    except Exception as e:  # noqa: BLE001
        return WARN, f"{path} did not answer ({type(e).__name__}: {e})"
    first = (r.stdout or r.stderr).splitlines()[0] if (r.stdout or r.stderr) else ""
    return (YES, first[:70]) if r.returncode == 0 else (WARN, f"{path} exited {r.returncode}")


def _tls() -> tuple:
    """Whether this Python offers the hybrid key exchange (readingroom/tlsgroup.py). Never required: without it
    every connection works, with a classical key exchange. No network: the hello is made and not sent."""
    from . import tlsgroup
    try:
        ok, words = tlsgroup.here_line()
    except Exception as e:  # noqa: BLE001
        return WARN, f"could not read ({type(e).__name__}: {e})"
    return (YES, words) if ok else (WARN, words)


def _root() -> tuple:
    from . import archivist
    try:
        r = archivist.root()
    except SystemExit as e:
        return NO, str(e)
    if os.environ.get("MNEM_ARCHIVIST_ROOT"):
        # files read by path come from the named tree; the services were installed from wherever pip put
        # them — two different trees is two commits of one codebase in one process
        installed = archivist._installed_checkout()
        if installed and os.path.realpath(installed) != os.path.realpath(r):
            return NO, (f"MNEM_ARCHIVIST_ROOT is {r} but the services are installed from {installed} — "
                        f"install them editable from the named checkout, or unset it")
        return YES, f"{r} (MNEM_ARCHIVIST_ROOT)"
    if os.path.realpath(r) == os.path.realpath(archivist.VENDORED):
        return YES, f"{r} (vendored)"
    return NO, f"{r} — not the vendored copy at {archivist.VENDORED}"


def checks() -> list:
    """(name, state, detail, required) for every row."""
    from . import archivist

    rows = [("archivist root", *_root(), True), ("mnem-core", *_mnem_core(), True)]
    for s in archivist._SERVICES:
        rows.append((f"import {s}", *_import(s), True))
    rows.append(("import PIL (Pillow)", *_import("PIL"), True))
    rows.append(("import pillow_heif", *_import("pillow_heif"), True))
    rows.append(("import substrateinterface", *_import("substrateinterface"), True))
    for t in ("ffmpeg", "ffprobe"):
        rows.append((t, *_tool(t), False))
    rows.append(("ipfs (kubo)", *_kubo(), False))
    rows.append(("post-quantum TLS", *_tls(), False))
    return rows


def main() -> int:
    rows = checks()
    w = max(len(r[0]) for r in rows)
    print(f"{'check'.ljust(w)}  ok    detail")
    print(f"{'-' * w}  ----  {'-' * 40}")
    for name, state, detail, _req in rows:
        print(f"{name.ljust(w)}  {state.ljust(4)}  {detail}")
    failed = [r for r in rows if r[3] and r[1] != YES]
    warned = [r for r in rows if not r[3] and r[1] != YES]
    if any(r[0] in ("ffmpeg", "ffprobe") for r in warned):
        print(f"\nwarning: the room starts, but refuses image and video uploads until "
              f"ffmpeg and ffprobe are on PATH ({_ffmpeg_hint()}).")
    if any(r[0] == "ipfs (kubo)" for r in warned):
        print(f"\nwarning: NFT bookmarks (ops/nft-archive.py) are refused until kubo's `ipfs` is on "
              f"PATH ({_kubo_hint()}).")
    if failed:
        print(f"\n{len(failed)} required check(s) failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
