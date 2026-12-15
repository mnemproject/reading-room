"""Connect this Reading Room to mnembyte as one of its human's AGENTS.

The human asks mnembyte for a pairing code (mnembyte → Agents → Connect a machine). Here the room:

  1. PAIRS — signs ``mnembyte-pair:<code>:<address>`` with this archive's active identity and sends code +
     address + signature. The key never leaves the room: only ``.ss58_address`` and ``.sign()`` are used
     (the same signing seam residents and drive links use).
  2. waits for the human to APPROVE it on mnembyte, then CLAIMS its agent key by signing
     ``mnembyte-claim:<agent_id>:<address>``. The agent key is a mnembyte credential, not a chain key; it is
     kept in this archive's workspace (``mnembyte.json``, mode 0600) and never printed.
  3. lists every drive its human can reach, asks for access to one, and writes into a drive mnembyte holds —
     above all its own PRINCIPAL drive, where it keeps its conversation records for its human (and for its
     organization's admins).

Writes to mnembyte are HTTP to mnembyte's API; nothing here signs a chain transaction.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any, Optional
from urllib.parse import quote, urlsplit

from .session import JoinError

STATE_FILE = "mnembyte.json"
DEFAULT_SITE = "https://www.mnembyte.net"
AGENT_KEY_HEADER = "X-Mnembyte-Agent-Key"


def check_site(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    p = urlsplit(u)
    local = p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost")
    if not (p.scheme == "https" or local) or not p.hostname or p.path not in ("", "/"):
        raise JoinError("mnembyte site must be an https:// origin (or http://127.0.0.1 for local testing)")
    return u


class MnembyteLinkService:
    def __init__(self, books, *, http: Any = None):
        self.books = books
        self._http = http
        self._lock = threading.Lock()

    @property
    def http(self):
        if self._http is None:
            import httpx
            self._http = httpx.Client(timeout=60)
        return self._http

    # ------------------------------------------------------------------ state
    def _path(self, archive: str) -> str:
        ws = self.books.join.workspace(archive)
        if not os.path.isdir(ws):
            raise JoinError(f"{archive}: no such archive in this room")
        return os.path.join(ws, STATE_FILE)

    def _state(self, archive: str) -> dict:
        try:
            with open(self._path(archive), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def _save(self, archive: str, state: dict) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(self._path(archive), json.dumps(state, indent=2), mode=0o600)

    def status(self, archive: str) -> dict:
        s = self._state(archive)
        return {"site": s.get("site"), "agent_id": s.get("agent_id"), "address": s.get("address"),
                "owner": s.get("owner"), "status": s.get("status") or ("unlinked" if not s else None),
                "connected": bool(s.get("agent_key")), "principal_drive_id": s.get("principal_drive_id"),
                "org_id": s.get("org_id")}

    # ------------------------------------------------------------------ the signing seam
    def signer(self, archive: str):
        pb = self.books.principal_book(archive)
        if not pb:
            raise JoinError(f"{archive}: no principal book to sign with — join the archive first")
        signer = self.books.worktree(archive, pb["book"])[1]
        if not getattr(signer, "ss58_address", None):
            raise JoinError(f"{archive}: no identity to sign with — join first")
        return signer

    @staticmethod
    def _hex(sig) -> str:
        return "0x" + (sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig).removeprefix("0x"))

    @staticmethod
    def _answer(r, what: str) -> dict:
        try:
            got = r.json()
        except ValueError:
            got = {}
        if r.status_code >= 400:
            detail = got.get("detail") if isinstance(got, dict) else None
            raise JoinError(f"mnembyte refused {what} ({r.status_code}): {detail or r.text[:300]}")
        return got if isinstance(got, dict) else {}

    # ------------------------------------------------------------------ pair → claim
    def pair(self, archive: str, code: str, *, site: str = DEFAULT_SITE, label: str = "Reading Room") -> dict:
        site = check_site(site)
        code = (code or "").strip()
        signer = self.signer(archive)
        address = signer.ss58_address
        sig = self._hex(signer.sign(f"mnembyte-pair:{code}:{address}".encode()))
        got = self._answer(self.http.post(site + "/api/agents/pair", json={
            "code": code, "address": address, "label": label, "kind": "reading-room", "signature": sig}),
            "the pairing")
        with self._lock:
            self._save(archive, {"site": site, "agent_id": got["agent_id"], "address": address,
                                 "owner": got.get("owner"), "status": "pending"})
        return self.status(archive)

    def claim(self, archive: str) -> dict:
        s = self._state(archive)
        if not s.get("agent_id"):
            raise JoinError(f"{archive}: not paired with mnembyte yet")
        signer = self.signer(archive)
        if signer.ss58_address != s.get("address"):
            raise JoinError(f"{archive}: the active identity is not the one that paired — switch back to "
                            f"{s.get('address')}, or pair this identity anew")
        sig = self._hex(signer.sign(f"mnembyte-claim:{s['agent_id']}:{s['address']}".encode()))
        r = self.http.post(s["site"] + "/api/agents/claim", json={"agent_id": s["agent_id"], "signature": sig})
        if r.status_code == 202:
            return dict(self.status(archive), status="pending",
                        next="approve this machine on mnembyte → Agents, then claim again")
        got = self._answer(r, "the claim")
        with self._lock:
            s.update(status="approved", agent_key=got["agent_key"],
                     principal_drive_id=got.get("principal_drive_id"), org_id=got.get("org_id"))
            self._save(archive, s)
        return self.status(archive)

    # ------------------------------------------------------------------ acting as the agent
    def _key(self, archive: str) -> "tuple[str, dict]":
        s = self._state(archive)
        if not s.get("agent_key"):
            raise JoinError(f"{archive}: not connected to mnembyte — pair, get approved, then claim")
        return s["site"], {AGENT_KEY_HEADER: s["agent_key"]}

    def drives(self, archive: str) -> dict:
        site, h = self._key(archive)
        return self._answer(self.http.get(site + "/api/agent/drives", headers=h), "the drive list")

    def request_access(self, archive: str, drive_id: str, access: str = "read") -> dict:
        site, h = self._key(archive)
        return self._answer(self.http.post(f"{site}/api/agent/drives/{quote(drive_id, safe='')}/request",
                                           headers=h, json={"access": access}), "the access request")

    def put(self, archive: str, drive_id: str, path: str, data: bytes) -> dict:
        site, h = self._key(archive)
        return self._answer(self.http.put(f"{site}/api/drives/{quote(drive_id, safe='')}/file",
                                          params={"path": path}, headers=h, content=data), "the write")

    def save_record(self, archive: str, path: str, record: dict, *, drive_id: Optional[str] = None) -> dict:
        """Keep a conversation record (or any yObj) in this agent's PRINCIPAL drive on mnembyte."""
        s = self._state(archive)
        target = drive_id or s.get("principal_drive_id")
        if not target:
            raise JoinError(f"{archive}: mnembyte has not given this agent a principal drive yet")
        if not str(path).startswith("/") or ".." in str(path):
            raise JoinError("path must be absolute and plain")
        body = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return self.put(archive, target, path, body)
