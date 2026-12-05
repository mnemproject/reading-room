"""Send a bookmark for review, accept the result back.

The room of an ACTANT who may assign talks to the archive's review service directly — never with another
service's bearer, never with the review service's own — and signs every call with the operator's OWN identity:

  - the signing seam is the one the room already pushes with (`signer_for`: the book's worktree signer), so the key
    stays in its keyring and is used only to sign a short-lived device-key delegation (`content.reqauth`);
  - the body is bound into the signature (`content.residents_copy.signed_envelope`: the token's kuri is the scope +
    sha256 of the canonical body; its book is the hands' audience, read from `GET /residents/audience`).

SEND FOR REVIEW. From the bookmark's own `content[]`, ONLY the files a subtitle review needs leave the room: the
`video` and its `subtitles` (never a thumbnail, metadata, a page snapshot, an NFT file, a document — nothing else in
the folder). `POST /residents/assign` DECLARES them (name, role, CID, size — the size checked against the caps before
a byte is read); each is then read LOCALLY (decrypted from the book here) and STREAMED to the hands one chunk at a
time — each chunk its own signed request — resuming from what the hands say they hold. The room fingerprints each
file as it streams and stops if it is not the CID the bookmark recorded. The source book's key never leaves here.

NEEDS the archivist's R4 modules (`content.residents_copy`, `content.ipfs_cid`, in a recent enough vendored copy): without them `available()` is false, the page hides Send and Accept, and the routes
answer 501.

ACCEPT. `GET /residents/jobs/<id>/approved` (signed) returns the approved submission's files and counts; accept
STAGES into the source book — nothing is pushed: the new `.vtt` files at the same paths, the video record's
`subtitles[]` entries (cues / unclear / cid / made_by / made_at), and the bookmark (its `content[]` sizes and CIDs,
`how.changes` += "reviewed by …", `how.needs` minus `review`) — and then tells the hands (`POST /residents/accept`).
The operator pushes the batch on their own word, as with every other staged change.

The hands URL is a per-archive setting (the workspace's settings.json, `residents_hands`). The jobs this room sent
are remembered in the workspace (`residents-jobs.json`): job id, book, bookmark, request id — never bytes.
"""
from __future__ import annotations

import base64
import json
import os
import posixpath
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .session import JoinError, _call

SETTINGS_KEY = "residents_hands"
JOBS_FILE = "residents-jobs.json"
UPLOADS_FILE = "residents-uploads.json"
#: the bookmark roles a review copy carries — and nothing else, ever
SEND_ROLES = ("video", "subtitles")
JOB_KINDS = ("subtitle_review",)
MAX_JOBS_KEPT = 500
MADE_BY_CHARS = 120
UNAVAILABLE = ("residents need the archivist's R4 modules (content.residents_copy) — this room's vendored archivist "
               "predates them; update the room")
_LOCAL = ("127.0.0.1", "localhost", "::1")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_hands_url(url: Any) -> str:
    """https://<host>[/…] — or http only to this machine (a hands run locally for a test). Never a query or fragment."""
    if not isinstance(url, str) or not url.strip() or len(url) > 500:
        raise JoinError("the hands URL is an https:// address")
    u = url.strip().rstrip("/")
    p = urlsplit(u)
    if p.scheme not in ("https", "http") or not p.hostname or p.query or p.fragment or p.username or p.password:
        raise JoinError("the hands URL is an https:// address (no query, fragment or credentials)")
    if p.scheme == "http" and p.hostname not in _LOCAL:
        raise JoinError("the hands URL is https:// (plain http only to this machine)")
    return u


class ResidentsService:
    def __init__(self, books, browse, staging, *, http: Any = None, clock: Callable[[], float] = time.time):
        self.books, self.browse, self.staging = books, browse, staging
        self._http, self.clock = http, clock
        self._lock = threading.Lock()
        self._audiences: dict = {}
        self._progress: dict = {}

    # ------------------------------------------------------------------ the setting
    def hands(self, archive: str) -> dict:
        settings = self.books.join._read(archive, "settings.json") or {}
        return {"url": settings.get(SETTINGS_KEY) or None}

    def set_hands(self, archive: str, url: Optional[str]) -> dict:
        from content.keyring import atomic_write_text
        ws = self.books.join.workspace(archive)
        if not os.path.isdir(ws):
            raise JoinError(f"{archive}: no such archive in this room")
        settings = self.books.join._read(archive, "settings.json") or {}
        if url:
            settings[SETTINGS_KEY] = check_hands_url(url)
        else:
            settings.pop(SETTINGS_KEY, None)
        atomic_write_text(os.path.join(ws, "settings.json"), json.dumps(settings, indent=2), mode=0o600)
        return self.hands(archive)

    def _url(self, archive: str) -> str:
        url = self.hands(archive)["url"]
        if not url:
            raise JoinError(f"{archive}: no concierge hands URL is set for residents (set it on the bookmark page)")
        return check_hands_url(url)

    # ------------------------------------------------------------------ transport + signing (the seams)
    @staticmethod
    def available() -> bool:
        """Whether the archivist this room runs on carries R4 (`content.residents_copy`, `content.ipfs_cid`)."""
        try:
            import content.ipfs_cid  # noqa: F401
            import content.residents_copy  # noqa: F401
            return True
        except ImportError:
            return False

    @property
    def http(self):
        if self._http is None:
            import httpx
            self._http = httpx.Client(timeout=120)
        return self._http

    def signer_for(self, archive: str, book: str):
        """THE SIGNING SEAM: the signer this room pushes `book` with (its worktree's). Only `.ss58_address` and
        `.sign(message)` are used — the key stays where it is."""
        return self.books.worktree(archive, book)[1]

    def _audience(self, archive: str) -> str:
        """The hands' audience, asked once per hands URL for the life of this room (it is the tenant's book)."""
        url = self._url(archive)
        with self._lock:
            if url in self._audiences:
                return self._audiences[url]
        r = self.http.get(url + "/residents/audience")
        if r.status_code != 200:
            raise JoinError(f"the concierge hands did not say who they are ({r.status_code})")
        aud = (r.json() or {}).get("audience")
        if not isinstance(aud, str) or not aud:
            raise JoinError("the concierge hands named no audience")
        with self._lock:
            self._audiences[url] = aud
        return aud

    def _envelope(self, archive: str, book: str, scope: str, body: dict) -> dict:
        from content.residents_copy import signed_envelope
        signer = self.signer_for(archive, book)
        address = getattr(signer, "ss58_address", None)
        if not address:
            raise JoinError(f"{archive}: no identity to sign with — join first")

        def chain_sign(message: bytes) -> str:
            sig = signer.sign(message)
            return sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig).removeprefix("0x")
        return signed_envelope(address, chain_sign, self._audience(archive), scope, body,
                               now=int(self.clock()), nonce=secrets.token_urlsafe(18))

    @staticmethod
    def _header(env: dict) -> dict:
        return {"X-Mnem-Signed": base64.urlsafe_b64encode(json.dumps(env).encode("utf-8")).decode("ascii").rstrip("=")}

    @staticmethod
    def _answer(r, what: str) -> dict:
        try:
            got = r.json()
        except ValueError:
            got = {}
        if r.status_code >= 400:
            detail = got.get("detail") if isinstance(got, dict) else None
            raise JoinError(f"the concierge refused {what} ({r.status_code}): {detail or r.text[:300]}")
        return got if isinstance(got, dict) else {}

    # ------------------------------------------------------------------ the local list of sent jobs
    def _jobs_path(self, archive: str) -> str:
        return os.path.join(self.books.join.workspace(archive), JOBS_FILE)

    def _read_jobs(self, archive: str) -> list:
        try:
            with open(self._jobs_path(archive), encoding="utf-8") as f:
                got = json.load(f)
        except (OSError, ValueError):
            return []
        return [j for j in got.get("jobs") or [] if isinstance(j, dict)] if isinstance(got, dict) else []

    def _write_jobs(self, archive: str, jobs: list) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(self._jobs_path(archive), json.dumps({"jobs": jobs[-MAX_JOBS_KEPT:]}, indent=2),
                          mode=0o600)

    def _remember(self, archive: str, entry: dict) -> None:
        with self._lock:
            jobs = [j for j in self._read_jobs(archive) if j.get("request_id") != entry["request_id"]]
            self._write_jobs(archive, jobs + [entry])

    # ------------------------------------------------------------------ send for review
    def _bookmark(self, archive: str, book: str, path: str) -> dict:
        from .bookmark import BOOKMARK_YTYPE, RECORD_NAME
        if posixpath.basename(path) != RECORD_NAME:
            raise JoinError(f"a bookmark is its folder's {RECORD_NAME}")
        bm = self.staging.current_record(archive, book, path)
        if not isinstance(bm, dict) or bm.get("ytype") != BOOKMARK_YTYPE:
            raise JoinError(f"{path} is not a bookmark record")
        return bm

    def _open_file(self, archive: str, book: str, folder: str, c: dict):
        """The file's bytes as a SOURCE: a small blob comes back whole (it is under the store's chunk threshold), a
        large one as `ChunkedMedia`, read later one span at a time — never assembled."""
        rel = c.get("record") or c.get("path")
        data, _ctype = self.browse.read_bytes(archive, book, posixpath.join(folder, rel))
        size = len(data) if isinstance(data, (bytes, bytearray)) else int(data.size)
        if size != c.get("size"):
            raise JoinError(f"{c.get('path')}: {size} bytes in the book, {c.get('size')} in the bookmark")
        return data

    @staticmethod
    def _span(src, start: int, end: int) -> bytes:
        if isinstance(src, (bytes, bytearray)):
            return bytes(src[start:end])
        return b"".join(src.iter_span(start, end))

    def declared(self, archive: str, book: str, bm_path: str, bm: Optional[dict] = None) -> tuple:
        """`(subject, picked)`: the assign body's subject — ONLY the bookmark's `video` and `subtitles`, each named by
        the CID and size the bookmark recorded, the size checked against the caps BEFORE anything is read — and the
        `content[]` rows they came from."""
        from content import residents_copy as rc
        bm = bm or self._bookmark(archive, book, bm_path)
        folder = posixpath.dirname(bm_path)
        picked = [c for c in bm.get("content") or [] if isinstance(c, dict) and c.get("role") in SEND_ROLES]
        if not any(c.get("role") == "video" for c in picked):
            raise JoinError("the bookmark names no video to review")
        if len(picked) > rc.MAX_FILES:
            raise JoinError(f"a review copy holds at most {rc.MAX_FILES} files")
        total, files = 0, []
        for c in picked:
            size = c.get("size")
            if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= rc.MAX_FILE_BYTES:
                raise JoinError(f"{c.get('path')}: a review copy carries files of at most {rc.MAX_FILE_BYTES} bytes")
            total += size
            if total > rc.MAX_TOTAL_BYTES:
                raise JoinError(f"the review copy is larger than {rc.MAX_TOTAL_BYTES} bytes in all")
            row = {"name": posixpath.basename(c["path"]), "role": c["role"], "cid": c.get("cid"), "size": size}
            if c.get("lang"):
                row["lang"] = c["lang"]
            files.append(row)
        what = bm.get("what") or {}
        subject = {"source_book": book, "source_path": bm_path,
                   "title": (str(what.get("title") or bm.get("label") or posixpath.basename(folder)))[:200],
                   "files": files}
        return subject, picked

    def _send_file(self, archive: str, book: str, folder: str, jid: str, c: dict, received: int,
                   progress: Optional[dict] = None) -> dict:
        """Stream one file to the hands from `received` on, one signed chunk at a time; fingerprint it as it goes
        when it is sent whole (a resume is checked by the hands, who hold the start)."""
        from content import residents_copy as rc
        from content.ipfs_cid import CidHasher
        name, size = posixpath.basename(c["path"]), int(c["size"])
        src = self._open_file(archive, book, folder, c)
        h = CidHasher() if received == 0 else None
        url = f"{self._url(archive)}/residents/jobs/{jid}/subject/{name}"
        step = int(getattr(rc, "CHUNK_BYTES"))
        got = {"received": received}
        for off in range(received, size, step):
            data = self._span(src, off, min(size, off + step))
            if h is not None:
                h.update(data)
                if off + len(data) == size and h.hexdigest() != c.get("cid"):
                    raise JoinError(f"{c.get('path')}: the bytes in the book do not match the bookmark's CID")
            env = self._envelope(archive, book, "residents-upload:", rc.chunk_body(jid, name, off, data))
            got = self._answer(self.http.put(url, content=data, headers=self._header(env)), f"a chunk of {name}")
            if progress is not None:
                progress["files"][name]["sent"] = int(got.get("received") or off + len(data))
                try:
                    self._save_progress(archive, progress)
                except Exception:  # noqa: BLE001 — the view is a convenience; the hands hold the truth
                    pass
        return got

    def send(self, archive: str, book: str, bm_path: str, *, assignees: list, reviewers: list,
             instructions: str = "", due: Optional[str] = None, kind: str = "subtitle_review") -> dict:
        if not self.available():
            raise JoinError(UNAVAILABLE)
        if kind not in JOB_KINDS:
            raise JoinError(f"kind is one of {list(JOB_KINDS)}")
        assignees, reviewers = _ids(assignees, "residents"), _ids(reviewers, "reviewers")
        bm = self._bookmark(archive, book, bm_path)
        if "review" not in ((bm.get("how") or {}).get("needs") or []):
            raise JoinError("this bookmark does not need review (how.needs has no `review`)")
        subject, picked = self.declared(archive, book, bm_path, bm)
        job = {"kind": kind, "title": subject["title"], "instructions": (instructions or "").strip()[:4000],
               "due": due or None, "assignees": assignees, "reviewers": reviewers}
        # a resend of the SAME ask reuses its request id: one job, never two. The hands answer with what each file
        # already holds (the upload resumes there) — and REOPEN a fresh upload for a job still waiting for its copy
        # whose last one expired. A job the concierge withdrew (its copy never came) is not reopened: that ask
        # starts again under a NEW request id.
        fp = {"book": book, "bookmark": bm_path, "job": job, "cids": [f["cid"] for f in subject["files"]]}
        prior = next((j for j in reversed(self._read_jobs(archive)) if j.get("fingerprint") == fp
                      and j.get("status") not in ("withdrawn", "accepted") and j.get("copy") != "landed"), None)
        request_id = prior["request_id"] if prior else str(uuid.uuid4())
        got = None
        for _attempt in range(2):
            entry = {"request_id": request_id, "fingerprint": fp, "book": book, "bookmark": bm_path,
                     "title": subject["title"], "sent_at": _now_iso(), "job_id": (prior or {}).get("job_id"),
                     "status": "sending"}
            self._remember(archive, entry)
            env = self._envelope(archive, book, "residents-assign:",
                                 {"request_id": request_id, "job": job, "subject": subject})
            got = self._answer(self.http.post(self._url(archive) + "/residents/assign", json=env), "the job")
            out = got.get("job") or {}
            state = (got.get("upload") or {}).get("state")
            entry.update(job_id=out.get("job_id"), status=out.get("status"), copy=state)
            self._remember(archive, entry)
            if out.get("status") != "withdrawn" and state in ("open", "complete", "sealing", "landed"):
                break
            prior, request_id = None, str(uuid.uuid4())   # withdrawn (or not reopenable): a new ask, a new job
        else:
            raise JoinError(f"the concierge would not open an upload for this job ({state}); try again later")
        jid = entry["job_id"]
        have = (got.get("upload") or {}).get("files") or {}
        todo = [(c, int((have.get(posixpath.basename(c["path"])) or {}).get("received") or 0)) for c in picked
                if not (have.get(posixpath.basename(c["path"])) or {}).get("complete")]
        progress = {"job_id": jid, "state": "uploading" if todo else (entry["copy"] or "complete"), "error": None,
                    "files": {f["name"]: {"size": f["size"],
                                          "sent": (have.get(f["name"]) or {}).get("received") or 0}
                              for f in subject["files"]},
                    "resume": {"book": book, "path": bm_path, "assignees": assignees, "reviewers": reviewers,
                               "instructions": instructions, "due": due, "kind": kind}}
        with self._lock:
            running = self._progress.get(jid)
            if running and running.get("thread") and running["thread"].is_alive():
                return self._public(running)            # already streaming: the page just watches it
            self._progress[jid] = progress
            if todo:
                # the thread is made AND attached under the lock: a second send for the same job, racing this one,
                # sees it and watches instead of starting a second stream
                progress["thread"] = threading.Thread(target=self._upload_all, daemon=True,
                                                      args=(archive, book, posixpath.dirname(bm_path), jid, todo,
                                                            progress))
                progress["thread"].start()
        try:
            self._save_progress(archive, progress)
        except Exception:  # noqa: BLE001
            pass
        return self._public(progress) | {"status": entry["status"], "replay": bool(got.get("replay")),
                                         "sent": [{"name": f["name"], "role": f["role"], "cid": f["cid"],
                                                   "size": f["size"]} for f in subject["files"]]}

    # ------------------------------------------------------------------ the upload, in the background
    @staticmethod
    def _public(p: dict) -> dict:
        return {k: p.get(k) for k in ("job_id", "state", "error", "files")}

    def _save_progress(self, archive: str, p: dict) -> None:
        """Keep the progress view across a room restart (the workspace's residents-uploads.json; no bytes, no key)."""
        from content.keyring import atomic_write_text
        path = os.path.join(self.books.join.workspace(archive), UPLOADS_FILE)
        with self._lock:
            try:
                with open(path, encoding="utf-8") as f:
                    have = json.load(f)
            except (OSError, ValueError):
                have = {}
            have = have if isinstance(have, dict) else {}
            have[p["job_id"]] = {**self._public(p), "resume": p.get("resume")}
            keep = dict(list(have.items())[-MAX_JOBS_KEPT:])
            atomic_write_text(path, json.dumps(keep, indent=2), mode=0o600)

    def _load_progress(self, archive: str, job_id: str) -> Optional[dict]:
        try:
            with open(os.path.join(self.books.join.workspace(archive), UPLOADS_FILE), encoding="utf-8") as f:
                got = json.load(f).get(job_id)
        except (OSError, ValueError, AttributeError):
            return None
        if not isinstance(got, dict):
            return None
        if got.get("state") == "uploading":            # the room stopped while it ran: it is resumable, not running
            got = {**got, "state": "error", "error": "the room restarted during the upload; resume it"}
        return got

    def _upload_all(self, archive: str, book: str, folder: str, jid: str, todo: list, progress: dict) -> None:
        """Stream every owed file to the hands, one signed chunk per request, recording progress as it goes. The
        page polls `progress`; a failure stops here and is resumed by sending again (the hands say where)."""
        try:
            copy = None
            for c, received in todo:
                got = self._send_file(archive, book, folder, jid, c, received, progress)
                copy = got.get("copy", copy)
            progress["state"] = copy or "complete"
        except Exception as e:  # noqa: BLE001 — shown on the page; "Resume" sends again from where the hands stand
            progress["state"], progress["error"] = "error", str(e)[:500]
        try:
            self._save_progress(archive, progress)
        except Exception:  # noqa: BLE001
            pass
        try:
            for j in self._read_jobs(archive):
                if j.get("job_id") == jid:
                    self._remember(archive, {**j, "copy": progress["state"]})
        except Exception:  # noqa: BLE001
            pass

    def progress(self, archive: str, job_id: str) -> dict:
        with self._lock:
            p = self._progress.get(job_id)
        if p is None:
            p = self._load_progress(archive, job_id)
            if p is None:
                raise JoinError("no upload of that job is known to this room")
            with self._lock:
                self._progress.setdefault(job_id, p)
        return self._public(p)

    def resume(self, archive: str, job_id: str) -> dict:
        """Send the job again (the same request): the hands answer where each file stands and the upload goes on."""
        with self._lock:
            p = self._progress.get(job_id)
        p = p or self._load_progress(archive, job_id)
        r = (p or {}).get("resume")
        if r is None:
            raise JoinError("no upload of that job to resume in this room")
        return self.send(archive, r["book"], r["path"], assignees=r["assignees"], reviewers=r["reviewers"],
                         instructions=r["instructions"], due=r["due"], kind=r["kind"])

    def wait(self, job_id: str, timeout: float = 30.0) -> dict:
        """Block until the background upload of `job_id` ends (for the CLI and the tests)."""
        with self._lock:
            p = self._progress.get(job_id) or {}
        th = p.get("thread")
        if th is not None:
            th.join(timeout)
        return self._public(p)

    # ------------------------------------------------------------------ the assigner's jobs
    def _read_approved(self, archive: str, entry: dict) -> dict:
        jid = entry["job_id"]
        env = self._envelope(archive, entry["book"], "residents-accept:", {"job_id": jid, "read": "approved"})
        r = self.http.get(f"{self._url(archive)}/residents/jobs/{jid}/approved", headers=self._header(env))
        return self._answer(r, "the read")

    def jobs(self, archive: str) -> dict:
        """The jobs this operator assigned, in ONE signed read of the hands (`GET /residents/assigned`), with the
        bookmark each came from as this room remembers it."""
        if not self.available():
            raise JoinError(UNAVAILABLE)
        local = {j.get("job_id"): j for j in self._read_jobs(archive) if j.get("job_id")}
        books = sorted({j["book"] for j in local.values() if j.get("book")})
        if not books:
            return {"jobs": [], "hands": self.hands(archive)["url"]}
        env = self._envelope(archive, books[0], "residents-accept:", {"list": "assigned"})
        got = self._answer(self.http.get(self._url(archive) + "/residents/assigned", headers=self._header(env)),
                           "the list")
        out = []
        for j in got.get("jobs") or []:
            mine = local.get(j.get("job_id")) or {}
            out.append({"job_id": j.get("job_id"), "status": j.get("status"), "approved": bool(j.get("approved")),
                        "copy": j.get("copy"), "title": j.get("title"), "book": mine.get("book") or j.get("source_book"),
                        "bookmark": mine.get("bookmark") or j.get("source_path"), "sent_at": mine.get("sent_at")})
        return {"jobs": out, "hands": self.hands(archive)["url"]}

    # ------------------------------------------------------------------ accept back
    def accept(self, archive: str, job_id: str) -> dict:
        if not self.available():
            raise JoinError(UNAVAILABLE)
        from content.ipfs_cid import cid_of_bytes
        entry = next((j for j in self._read_jobs(archive) if j.get("job_id") == job_id), None)
        if entry is None:
            raise JoinError("this room did not send that job")
        got = self._read_approved(archive, entry)
        status = (got.get("job") or {}).get("status")
        if not got.get("approved"):
            raise JoinError(f"the job is {status}, not approved: nothing to accept")
        sub = got.get("submission") or {}
        reviews = [r for r in got.get("reviews") or [] if isinstance(r, dict)]
        files = []
        for f in sub.get("files") or []:
            data = base64.b64decode(f.get("bytes_b64") or "")
            if cid_of_bytes(data) != f.get("cid"):
                raise JoinError(f"{f.get('name')}: the bytes do not match the submission's CID")
            files.append({**{k: v for k, v in f.items() if k != "bytes_b64"}, "data": data})
        if not files:
            raise JoinError("the approved submission has no files")
        staged = self._stage_accept(archive, entry["book"], entry["bookmark"], files, sub, reviews)
        env = self._envelope(archive, entry["book"], "residents-accept:",
                             {"job_id": job_id, "staged": True,
                              "note": f"staged into {entry['bookmark']} ({len(staged)} rows); not pushed"})
        done = self._answer(self.http.post(self._url(archive) + "/residents/accept", json=env), "the accept")
        entry.update(status=(done.get("job") or {}).get("status"))
        self._remember(archive, entry)
        return {"job_id": job_id, "status": entry["status"], "staged": staged, "pushed": False}

    def _stage_accept(self, archive: str, book: str, bm_path: str, files: list, sub: dict,
                      reviews: list) -> list:
        """Stage (never push) the approved work into the source book; returns the staged paths."""
        folder = posixpath.dirname(bm_path)
        staged: list = []
        with self.staging.stage_lock(archive, book):
            bm = self._bookmark(archive, book, bm_path)
            content = [dict(c) for c in bm.get("content") or []]
            subs_by_name = {posixpath.basename(c["path"]): c for c in content if c.get("role") == "subtitles"}
            by = (sub.get("by") or {})
            made_by, made_at = _made_by(by.get("resident")), _instant(by.get("at"))
            for f in files:
                for k in ("cues", "unclear"):
                    if f.get(k) is not None and (isinstance(f[k], bool) or not isinstance(f[k], int)
                                                  or not 0 <= f[k] <= 10_000_000):
                        raise JoinError(f"{f.get('name')}: {k} is a whole number ≥ 0; nothing was staged")
            # 1 · the new .vtt files, at the SAME paths (the bookmark names them; no new file is invented)
            for f in files:
                c = subs_by_name.get(f["name"])
                if c is None:
                    raise JoinError(f"{f['name']} is not one of the bookmark's subtitle files; nothing was staged")
            for f in files:
                c = subs_by_name[f["name"]]
                rel_dir = posixpath.dirname(c["path"])
                up = self.staging.upload(archive, book, posixpath.join(folder, rel_dir), f["name"], f["data"],
                                         keep_case=True)
                staged.extend(up["paths"])
                c["size"], c["cid"] = len(f["data"]), f["cid"]
            # 2 · the video record's subtitles[] entries
            video = next((c for c in content if c.get("role") == "video"), None)
            if video is not None:
                vpath = posixpath.join(folder, video.get("record") or video["path"] + ".yobj")
                vrec = self.staging.current_record(archive, book, vpath)
                if vrec.get("ytype") in ("/ytypes/video/", "/ytypes/audio/"):
                    vdir = posixpath.dirname(posixpath.join(folder, video["path"]))
                    have = [dict(s) for s in vrec.get("subtitles") or [] if isinstance(s, dict)]
                    for f in files:
                        lang = f.get("lang") if f.get("lang") not in (None, "spoken") else None
                        lang = lang or subs_by_name[f["name"]].get("lang")
                        if not lang:
                            continue
                        logical = posixpath.join(folder, subs_by_name[f["name"]]["path"])
                        rel = posixpath.relpath(logical, vdir)
                        row = next((s for s in have if s.get("lang") == lang), None)
                        if row is None:
                            row = {"path": rel, "lang": lang}
                            have.append(row)
                        row.update({k: v for k, v in (("cues", f.get("cues")), ("unclear", f.get("unclear")),
                                                      ("cid", f["cid"]), ("made_by", made_by),
                                                      ("made_at", made_at)) if v is not None})
                    vrec = dict(vrec, subtitles=have)
                    self.staging.edit_record(archive, book, vpath, vrec)
                    staged.append(vpath)
            # 3 · the bookmark: content sizes/CIDs, how.changes, how.needs
            how = dict(bm.get("how") or {})
            approvers = sorted({str((r.get("by") or {}).get("resident")) for r in reviews
                                if r.get("verdict") == "approve" and (r.get("by") or {}).get("resident")})
            who = ", ".join(approvers) or "the reviewers"
            line = f"reviewed by {who} on {datetime.now(timezone.utc):%Y-%m-%d}"
            changes = list(how.get("changes") or [])
            if line not in changes:
                changes.append(line)
            how["changes"] = changes
            unclear = sum(int(f.get("unclear") or 0) for f in files)
            if unclear == 0 or approvers:
                how["needs"] = [n for n in how.get("needs") or [] if n != "review"]
            bm = dict(bm, how=how, content=content)
            self.staging.edit_record(archive, book, bm_path, bm)
            staged.append(bm_path)
        return staged


def _made_by(v: Any) -> Optional[str]:
    """Who made the reviewed file, as the submission says — a short, one-line id, or nothing."""
    if v is None:
        return None
    if not isinstance(v, str) or not v.strip() or len(v) > MADE_BY_CHARS or any(ord(ch) < 32 for ch in v):
        raise JoinError("the submission's author is not a short id; nothing was staged")
    return v.strip()


def _instant(v: Any) -> Optional[str]:
    if v is None:
        return None
    try:
        datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise JoinError("the submission's time is not an ISO instant; nothing was staged") from None
    return str(v)


def _ids(v: Any, what: str) -> list:
    if isinstance(v, str):
        v = [x.strip() for x in v.replace("\n", ",").split(",")]
    if not isinstance(v, list):
        raise JoinError(f"{what} is a list of resident ids")
    out = []
    for x in v:
        x = str(x or "").strip()
        if x and x not in out:
            out.append(x)
    if not out or len(out) > 10:
        raise JoinError(f"{what}: 1–10 resident ids (res-…)")
    return out
