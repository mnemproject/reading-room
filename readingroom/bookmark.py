"""Bookmarks: a full record of one thing found on the internet (docs/bookmark-build-plan.md).

A bookmark lives in one folder:

    <…>/<platform>/<id>/bookmark.yobj      the record (ytype /ytypes/bookmark/): what, why, who, how, when, where
    <…>/<platform>/<id>/content/…          every file kept for it, each with its own record once uploaded

The record IS the covering letter. Its `content[]` links each kept file by RELATIVE path (`content/<name>`), its
record (`content/<name>.yobj`), media type, size and IPFS CIDv1, so the folder moves as a unit.

The two types (`bookmark`, and the abstract `located` it inherits) ship in `readingroom/types/` and are filed into a
book's `/.ytypes/` the way the archive card's type is (card.py): staged when absent or older, never downgraded.

This module is the ONE factory and the ONE gate for bookmark records: `build` makes the
dict, `check` validates it strictly against the book-local types AND walls every `x:enum`, which no JSON-Schema
validator enforces on its own.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

TYPES_DIR = Path(__file__).resolve().parent / "types"
TYPE_NAMES = ("located", "bookmark")          # filing order: the parent first
BOOKMARK_YTYPE = "/ytypes/bookmark/"
RECORD_NAME = "bookmark.yobj"
CONTENT_DIR = "content"

# the project's CID profile (the same one every bookmark so far was fingerprinted with)
CID_ARGS = ["--cid-version=1", "--raw-leaves", "--chunker=size-262144"]
CID_PROFILE = {"cid_version": 1, "hash": "sha2-256", "chunker": "size-262144", "raw_leaves": True,
               "tool": "kubo ipfs add --only-hash"}

_LANG_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_VTT_RE = re.compile(r"^(?P<stem>.+)\.(?P<lang>[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.vtt$")
_REL_RE = re.compile(r"content(/[A-Za-z0-9_][A-Za-z0-9._-]*)+")
_SEG_PATH_RE = re.compile(r"(/[A-Za-z0-9_][A-Za-z0-9._-]*)+\.yobj")
_PLACEHOLDER_RE = re.compile(r"<[^<>]*>")
_SEG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")   # no leading dot (.., hidden) and no leading dash (an option)


class BookmarkError(ValueError):
    """A bookmark that cannot be built or does not validate. The message names what is wrong."""


# ------------------------------------------------------------------ the types
def type_doc(name: str) -> dict:
    return json.loads((TYPES_DIR / f"{name}.ytype").read_text(encoding="utf-8"))


def _version(d: Optional[dict]) -> tuple:
    """A type doc's $version as a tuple. Unparseable REFUSES (never read as 0.0.0: that would let `ensure` stage an
    older shipped type over a newer one it cannot read, a silent downgrade)."""
    raw = str((d or {}).get("$version") or "0.0.0")
    if not re.fullmatch(r"\d+\.\d+\.\d+", raw):
        raise BookmarkError(f"type version {raw!r} is not MAJOR.MINOR.PATCH; refusing to compare it")
    return tuple(int(x) for x in raw.split("."))


def local_loader(extra: Optional[dict] = None) -> Callable[[str], Optional[dict]]:
    """A schema loader that knows the shipped book-local types and falls back to the yettagam bundle."""
    from content import schema as S
    docs = {n: type_doc(n) for n in TYPE_NAMES}
    docs.update(extra or {})

    def load(name: str):
        short = str(name).strip("/").split("/")[-1]
        return docs.get(short) or S._load(name)
    return load


# ------------------------------------------------------------------ the gate
def _wall_enums(value, schema: dict, where: str, errs: list) -> None:
    """Every `x:enum` is a closed vocabulary that jsonschema ignores: check it here, recursively."""
    if not isinstance(schema, dict):
        return
    allowed = schema.get("x:enum")
    if allowed is not None and isinstance(value, (str, int, float, bool)) and value not in allowed:
        errs.append(f"{where}: {value!r} is not one of {allowed}")
    if isinstance(value, dict):
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                _wall_enums(value[k], sub, f"{where}.{k}" if where else k, errs)
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            _wall_enums(v, schema["items"], f"{where}[{i}]", errs)


def check(record: dict, *, folder: Optional[Path] = None) -> dict:
    """Validate a bookmark record strictly (book-local types, closed top level) and wall every x:enum. With
    `folder` (the bookmark's local folder), also check every `content[]` entry against the file it names: present,
    same size, same CID. Returns the record; raises BookmarkError naming every problem."""
    from content import schema as S
    load = local_loader()
    errs: list[str] = []
    if record.get("ytype") != BOOKMARK_YTYPE:
        raise BookmarkError(f"ytype must be {BOOKMARK_YTYPE}, not {record.get('ytype')!r}")
    try:
        S.validate_yobj_strict(record, load=load)
    except Exception as e:  # noqa: BLE001 — the archivist's own error, passed on verbatim
        raise BookmarkError(str(e)) from None   # the checks below assume the shape, so stop here
    _wall_enums(record, S.resolve_schema(BOOKMARK_YTYPE, load=load), "", errs)
    left = sorted(_placeholders({k: record[k] for k in ("what", "why", "who", "how", "when", "where", "licence")}))
    if left:
        errs.append(f"still a template placeholder at {left[:8]}")
    # JSON-Schema patterns end in `$`, which Python also matches before a trailing newline: check paths exactly
    for c in record["content"]:
        for k in ("path", "record"):
            if k in c and not _REL_RE.fullmatch(c[k]):
                errs.append(f"content {c[k]!r}: not a clean relative path under {CONTENT_DIR}/")
    loc = record["primary_location"]
    want = f"/{loc['channel']['name']}{loc['path']}"
    if not _SEG_PATH_RE.fullmatch(loc["path"]) or not loc["schema_url"].startswith("https://") \
            or not loc["schema_url"].endswith(want) or "/" in loc["schema_url"][8:-len(want)]:
        errs.append(f"primary_location.schema_url must be https://<domain>{want}")
    paths = [c.get("path") for c in record.get("content") or []]
    dup = sorted({p for p in paths if paths.count(p) > 1})
    if dup:
        errs.append(f"content: the same path listed twice: {dup}")
    for c in record.get("content") or []:
        rec = c.get("record")
        if rec and rec != f"{c.get('path')}.yobj":
            errs.append(f"content {c.get('path')}: record must be {c.get('path')}.yobj, not {rec}")
    nft = (record.get("where") or {}).get("nft")
    if nft and (record.get("what") or {}).get("kind") != "nft" and not any(
            c.get("role") in ("nft_metadata", "nft_media") for c in record.get("content") or []):
        errs.append("where.nft is set but nothing in content[] is NFT metadata or media")
    if folder is not None and not errs:          # never stat or hash a path the record should not name
        folder = Path(folder)
        with _Repo(None) as ipfs_path:
            _check_files(record, folder, ipfs_path, errs)
    if errs:
        raise BookmarkError("; ".join(errs))
    return record


def _check_files(record: dict, folder: Path, ipfs_path: str, errs: list) -> None:
        root = folder.resolve()
        for c in record.get("content") or []:
            f = folder / c["path"]
            if f.is_symlink() or root not in f.resolve().parents:
                errs.append(f"content {c['path']}: not a plain file inside {folder}")
                continue
            if not f.is_file():
                errs.append(f"content {c['path']}: no such file in {folder}")
                continue
            if f.stat().st_size != c.get("size"):
                errs.append(f"content {c['path']}: size {f.stat().st_size} on disk, {c.get('size')} in the record")
            elif cid_of(f, ipfs_path) != c.get("cid"):
                errs.append(f"content {c['path']}: the CID does not match the file")


# ------------------------------------------------------------------ CIDs
def cid_of(path: Path, ipfs_path: Optional[str] = None) -> str:
    """CIDv1 of a file's bytes under the project profile, computed by kubo without adding it anywhere. The default
    IPFS repo may need a migration, so a throwaway repo is used unless one is given."""
    exe = shutil.which("ipfs")
    if not exe:
        raise BookmarkError("kubo `ipfs` is not on PATH; it is needed to fingerprint the files")
    if not ipfs_path:
        with _Repo(None) as repo:
            return cid_of(path, repo)
    out = subprocess.run([exe, "add", "--only-hash", "-Q", *CID_ARGS, "--", str(Path(path).resolve())],
                         env={**os.environ, "IPFS_PATH": ipfs_path}, capture_output=True, text=True)
    if out.returncode or not out.stdout.strip():
        raise BookmarkError(f"ipfs could not fingerprint {path}: {(out.stderr or '').strip()[:200]}")
    return out.stdout.strip()


# ------------------------------------------------------------------ the factory
_AUDIO = {".mp3", ".m4a", ".opus", ".ogg", ".wav", ".flac", ".aac"}
_VIDEO = {".mp4", ".webm", ".mkv", ".mov", ".m4v"}
_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".avif"}
_DOC = {".pdf", ".epub", ".md", ".txt", ".html", ".htm", ".docx"}


def guess_role(rel: str, item_id: str) -> tuple[str, Optional[str]]:
    """(role, lang) for a file under content/, by its name. The answers can override any of it."""
    name = rel.rsplit("/", 1)[-1]
    low = name.lower()
    ext = os.path.splitext(low)[1]
    if rel.startswith(f"{CONTENT_DIR}/nft/"):
        return ("nft_metadata" if low == "metadata.json" else
                "source_metadata" if low == "archive.json" else "nft_media"), None
    m = _VTT_RE.match(name)
    if m:
        return "subtitles", m.group("lang")
    if low.endswith(".info.json") or low == "oembed.json" or ext == ".json":
        return "source_metadata", None
    if ext in _VIDEO:
        return "video", None
    if ext in _AUDIO:
        return "audio", None
    if ext in _IMAGE:
        return ("thumbnail" if name.rsplit(".", 1)[0] == item_id else "image"), None
    if ext in _DOC:
        return "document", None
    return "attachment", None


def media_type(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".vtt"):
        return "text/vtt"
    if name.endswith(".md"):
        return "text/markdown"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


class _Repo:
    """One throwaway IPFS repo for a whole scan (init costs about a second)."""
    def __init__(self, given: Optional[str]):
        self.path, self.own = given, None
    def __enter__(self):
        if not self.path:
            exe = shutil.which("ipfs")
            if not exe:
                raise BookmarkError("kubo `ipfs` is not on PATH; it is needed to fingerprint the files")
            self.own = self.path = tempfile.mkdtemp(prefix="bookmark-ipfs-")
            r = subprocess.run([exe, "init", "--profile=test", "-e"], env={**os.environ, "IPFS_PATH": self.path},
                               capture_output=True, text=True)
            if r.returncode:
                shutil.rmtree(self.own, ignore_errors=True)
                raise BookmarkError(f"ipfs init failed: {(r.stderr or r.stdout).strip()[:200]}")
        return self.path
    def __exit__(self, *exc):
        if self.own:
            shutil.rmtree(self.own, ignore_errors=True)


def scan(folder: Path, item_id: str, ipfs_path: Optional[str] = None) -> list[dict]:
    """Every file under <folder>/content/, as `content[]` entries (sorted by path, records excluded)."""
    with _Repo(ipfs_path) as repo:
        return _scan(Path(folder), item_id, repo)


def _scan(folder: Path, item_id: str, ipfs_path: str) -> list[dict]:
    root = Path(folder) / CONTENT_DIR
    if not root.is_dir():
        raise BookmarkError(f"{folder}: no {CONTENT_DIR}/ folder; put every kept file under it")
    out = []
    for f in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
        rel = f.relative_to(folder).as_posix()
        if f.is_symlink():
            raise BookmarkError(f"{rel}: a symlink; put the file itself under {CONTENT_DIR}/")
        parts = rel.split("/")
        if any(not _SEG_RE.match(s) for s in parts):
            if any(s.startswith(".") for s in parts):
                continue                              # hidden files (.DS_Store, a ledger) are never content
            raise BookmarkError(f"{rel}: a name may use only letters, digits, '.', '_' and '-'")
        if rel.endswith(".yobj"):
            continue                                  # records are made by the room on upload, not listed
        role, lang = guess_role(rel, item_id)
        entry = {"role": role, "path": rel, "record": rel + ".yobj", "media_type": media_type(f),
                 "size": f.stat().st_size, "cid": cid_of(f, ipfs_path)}
        if lang:
            entry["lang"] = lang
        out.append(entry)
    if not out:
        raise BookmarkError(f"{folder}/{CONTENT_DIR}/ is empty")
    return out


def _merge_content(scanned: list[dict], overrides: Iterable[dict]) -> list[dict]:
    """The answers may set role / label / lang for any path (never its size or CID: those come from the file)."""
    by_path = {c["path"]: c for c in scanned}
    for o in overrides or ():
        p = o.get("path")
        if p not in by_path:
            raise BookmarkError(f"answers.content: {p!r} is not a file under {CONTENT_DIR}/")
        for k in ("role", "label", "lang"):
            if k in o:
                by_path[p][k] = o[k]
        if o.get("record") is False:
            by_path[p].pop("record", None)
    return scanned


def _placeholders(v, where: str = "") -> Iterable[str]:
    """Every answers value still in the template's `<…>` form."""
    if isinstance(v, str) and _PLACEHOLDER_RE.fullmatch(v.strip()):
        yield where or "(top)"
    elif isinstance(v, dict):
        for k, x in v.items():
            yield from _placeholders(x, f"{where}.{k}" if where else k)
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from _placeholders(x, f"{where}[{i}]")


def build(folder: Path, answers: dict, *, ipfs_path: Optional[str] = None) -> dict:
    """The bookmark record for a local folder: the 5W1H answers + every file under content/, fingerprinted, validated.

    `answers` holds: id, label, description?, what, why, who, how, when, where, licence, location {chain{name,
    genesis}, channel{name,id}, domain? (else <chain name>.local), folder} and encounter {block_number, block_hash, observed_at}; optional
    `content` overrides ([{path, role?, label?, lang?}]) and `uuid` (else derived from the schema URL)."""
    folder = Path(folder)
    a = dict(answers)
    left = sorted(_placeholders(a))
    if left:
        raise BookmarkError(f"answers: still the template's placeholder at {left[:8]}; fill them in or remove them")
    item_id = a.get("id") or folder.name
    loc = a.get("location") or {}
    missing = [k for k in ("what", "why", "who", "how", "when", "where", "licence", "location", "encounter")
               if not a.get(k)]
    if missing:
        raise BookmarkError(f"answers: missing {missing}")
    lookup_folder = "/" + str(loc.get("folder") or "").strip("/")
    path = f"{lookup_folder}/{RECORD_NAME}"
    # every chain permalink is on <chain>.local (readingroom/permalink.py); an explicit domain is kept as given
    from .session import permalink_host
    domain = loc.get("domain") or permalink_host(loc["chain"]["name"])
    if not domain:
        raise BookmarkError(f"location.chain.name {loc['chain']['name']!r} cannot be a host name: give "
                            "location.domain, or use the archive's name (lowercase letters, digits, hyphens)")
    schema_url = f"https://{domain}/{loc['channel']['name']}{path}"
    content = _merge_content(scan(folder, item_id, ipfs_path), a.get("content") or [])
    record = {
        "ytype": BOOKMARK_YTYPE, "ytype_label": "Bookmark", "ytype_version": type_doc("bookmark")["$version"],
        "name": item_id,
        "label": a.get("label") or a["what"].get("title") or item_id,
        "description": a.get("description") or a["what"].get("summary", "")[:280],
        "uuid": a.get("uuid") or str(_uuid.uuid5(_uuid.NAMESPACE_URL, schema_url)),
        "graph": a.get("graph") or [],
        "what": a["what"], "why": a["why"], "who": a["who"], "how": a["how"], "when": a["when"],
        "where": a["where"], "licence": a["licence"],
        "content": content,
        "cid_profile": dict(CID_PROFILE),
        "primary_location": {"schema_url": schema_url, "chain": loc["chain"], "channel": loc["channel"], "path": path},
        "encounter": a["encounter"],
    }
    return check(record)


def write(folder: Path, record: dict) -> Path:
    out = Path(folder) / RECORD_NAME
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def finalized_encounter(rpc_url: str) -> dict:
    """The latest finalized block on a Substrate chain, over HTTP JSON-RPC, as an `encounter`."""
    import httpx
    def call(method, params):
        r = httpx.post(rpc_url, json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params}, timeout=20)
        r.raise_for_status()
        return r.json()["result"]
    h = call("chain_getFinalizedHead", [])
    n = int(call("chain_getHeader", [h])["number"], 16)
    return {"block_number": n, "block_hash": h,
            "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


ANSWERS_TEMPLATE = {
    "id": "<the platform's id, case kept; also this folder's name>",
    "what": {"kind": "video", "title": "<as published>", "summary": "<what it is, what is in it>",
             "languages": [], "subjects": []},
    "why": {"reason": "<why it is kept; if not given, say so>", "cited_by": []},
    "who": {"bookmarked_by": {"identity": "<identity>", "address": "<ss58>", "display_name": "<name>"},
            "prepared_with": [], "creators": [], "featured": []},
    "how": {"obtained": "<how the files were fetched>", "changes": [], "caveats": [], "needs": []},
    "when": {"bookmarked_at": "<YYYY-MM-DDThh:mm:ssZ>", "published": "<YYYY-MM-DD>"},
    "where": {"url": "<public URL>", "platform": "youtube", "platform_content_id": "<id>"},
    "licence": {"source_licence": "<e.g. Standard YouTube License>", "tier": "personal-reference",
                "non_distributable": True, "notes": ""},
    "location": {"chain": {"name": "example-chain", "genesis": "<0x… genesis hash>"},
                 "channel": {"name": "<channel name>", "id": 0},
                 "folder": "<lookup path of this bookmark's folder in the book>"},
    "encounter": {"block_number": 0, "block_hash": "<0x…>", "observed_at": "<YYYY-MM-DDThh:mm:ssZ>"},
    "content": [],
}


# ------------------------------------------------------------------ filing the types into a book
class BookmarkTypes:
    """Stage the bookmark + located types into a book's /.ytypes/ when absent or older (card.py's rule)."""

    def __init__(self, staging, names: tuple = TYPE_NAMES):
        self.staging = staging
        self.names = names            # the shipped types this filer stages, parents first (presentations: ("deck",))

    def ensure(self, archive: str, book: str) -> list[str]:
        from content.book_local_types import local_type_path
        from content.tree import canonical_json

        from .session import JoinError, _call
        with self.staging.stage_lock(archive, book):
            return self._ensure(archive, book, local_type_path, canonical_json, JoinError, _call)

    def _ensure(self, archive, book, local_type_path, canonical_json, JoinError, _call) -> list[str]:
        kl, _ = self.staging._kl(archive, book)
        staged = []
        for name in self.names:
            doc = type_doc(name)
            path = local_type_path(name)
            if any(a.path == path and a.kind == "add" for a in kl.pending_log.actions):
                continue
            existing = None
            try:
                existing = json.loads(_call(kl.read_shallow, path))
            except JoinError as e:
                if "NotInTree" not in str(e):
                    raise
            if existing is not None and _version(existing) >= _version(doc):
                continue
            _call(kl.stage, path, canonical_json(doc).encode(),
                  recorded_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), ytype="/ytypes/ytype/")
            staged.append(path)
        if staged:
            self.staging._save(archive, book, kl)
        return staged
