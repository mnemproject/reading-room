"""The intake's durable store — a keyless mailbox for onboarding packets.

Cloud Run is STATELESS: an instance scales to zero and recycles, so instance-local sqlite would LOSE
deposited packets between cold starts. The store is therefore external-durable by construction. Two
backends behind one Protocol:

  - `InMemoryStore` — tests + a single-instance dev run (volatile).
  - `GcsStore` — production: one small JSON object per artifact in a bucket
    (`<prefix>/<deployment>/requests|responses/<uuid>.json`, `<prefix>/tokens/<token>.json`), so any
    instance serves any packet and nothing is lost on recycle. (`.[live]` extra — google-cloud-storage.)

The store holds NO keys and makes NO decisions — it validates shape, stores, and serves. The one
privileged credential (the custodian capability token) is checked in the app layer, never here.
"""
from __future__ import annotations

import json
from typing import Optional, Protocol


class Store(Protocol):
    """Keyless persistence for join_request / join_response yObjs + poll tokens. All values are plain
    dicts (the yObjs); the store never interprets them beyond `uuid` / `status` / `deployment`."""

    def put_request(self, deployment: str, req: dict) -> None: ...
    def get_request(self, deployment: str, uuid: str) -> Optional[dict]: ...
    def list_pending(self, deployment: str) -> list: ...
    def put_response(self, deployment: str, resp: dict) -> None: ...
    def get_response(self, deployment: str, request_uuid: str) -> Optional[dict]: ...
    def put_token(self, token: str, deployment: str, uuid: str) -> None: ...
    def resolve_token(self, token: str) -> Optional[tuple]: ...   # -> (deployment, uuid)
    def put_invite_ref(self, deployment: str, uuid: str, invite_id: str) -> None: ...
    def get_invite_ref(self, deployment: str, uuid: str) -> Optional[str]: ...
    def claim_invite_use(self, deployment: str, invite_id: str, uuid: str) -> str: ...   # -> the FIRST uuid
    # ---- PR C2: the machine fingerprint (per join request) and the deposit count (per invite id) ----
    def put_machine(self, deployment: str, uuid: str, fingerprint: str) -> None: ...
    def get_machine(self, deployment: str, uuid: str) -> Optional[str]: ...
    def note_invite_deposit(self, deployment: str, invite_id: str, uuid: str) -> None: ...
    def count_invite_deposits(self, deployment: str, invite_id: str) -> int: ...
    # ---- the joiner's preview of a pre-approved invite (A1): published by the custodian, never personal ----
    def put_invite_preview(self, deployment: str, invite_id: str, preview: dict) -> None: ...
    def get_invite_preview(self, deployment: str, invite_id: str) -> Optional[dict]: ...
    def drop_invite_preview(self, deployment: str, invite_id: str) -> None: ...
    def invite_first_use(self, deployment: str, invite_id: str) -> Optional[str]: ...   # read-only; None = unused
    # ---- the restore lane (docs/intake-restore-lane-plan.md) — its own namespace beside the joins ----
    def put_restore(self, deployment: str, req: dict) -> None: ...
    def get_restore(self, deployment: str, uuid: str) -> Optional[dict]: ...
    def latest_restore(self, deployment: str, address: str) -> Optional[dict]: ...
    def list_pending_restores(self, deployment: str) -> list: ...
    def put_restore_response(self, deployment: str, resp: dict) -> None: ...
    def get_restore_response(self, deployment: str, request_uuid: str) -> Optional[dict]: ...
    def claim_nonce(self, deployment: str, address: str, nonce: str) -> bool: ...  # False = already used
    def put_ask(self, deployment: str, req: dict) -> None: ...
    def get_ask(self, deployment: str, uuid: str) -> Optional[dict]: ...
    def list_pending_asks(self, deployment: str) -> list: ...
    def put_ask_answer(self, deployment: str, answer: dict) -> None: ...
    def get_ask_answer(self, deployment: str, uuid: str) -> Optional[dict]: ...


# A restore's status mirrors the custodian's verdict on it (join_response status → restore status).
_RESTORE_VERDICT = {"accepted": "accepted", "rejected": "rejected"}


#: asks (and their answers) are kept this long, a little past the signing window, then dropped
ASK_KEEP_SECONDS = 3600


class InMemoryStore:
    """Volatile store for tests + single-instance dev. Not for a scale-to-zero Cloud Run deploy."""

    def __init__(self) -> None:
        self._req: dict = {}       # (deployment, uuid) -> join_request
        self._resp: dict = {}      # (deployment, request_uuid) -> join_response
        self._tokens: dict = {}    # token -> (deployment, uuid)
        self._restores: dict = {}  # (deployment, uuid) -> restore request
        self._restore_resp: dict = {}
        self._latest: dict = {}    # (deployment, address) -> uuid of the newest restore
        self._nonces: set = set()  # (deployment, address, nonce)
        self._invites: dict = {}   # (deployment, uuid) -> invite id the join came through
        self._first_use: dict = {}  # (deployment, invite id) -> the first join's uuid
        self._machines: dict = {}   # (deployment, uuid) -> the deposit's X-Mnem-Machine fingerprint
        self._deposits: dict = {}   # (deployment, invite id) -> {uuid, ...}: the join requests made through it
        self._previews: dict = {}   # (deployment, invite id) -> the joiner's preview of what it brings
        self._asks: dict = {}       # (deployment, uuid) -> address-kind ask
        self._ask_answers: dict = {}

    def put_request(self, deployment: str, req: dict) -> None:
        self._req[(deployment, req["uuid"])] = dict(req)

    def get_request(self, deployment: str, uuid: str) -> Optional[dict]:
        r = self._req.get((deployment, uuid))
        return dict(r) if r else None

    def list_pending(self, deployment: str) -> list:
        return [dict(r) for (dep, _u), r in sorted(self._req.items())
                if dep == deployment and r.get("status") == "pending"]

    def put_response(self, deployment: str, resp: dict) -> None:
        self._resp[(deployment, resp["request_uuid"])] = dict(resp)
        # advance the paired request's status to mirror the verdict (accepted/rejected → its own status;
        # needs_info leaves it pending so the joiner can re-deposit an updated packet).
        req = self._req.get((deployment, resp["request_uuid"]))
        if req is not None:
            verdict = resp.get("status")
            req["status"] = {"accepted": "accepted", "rejected": "rejected"}.get(verdict, "pending")

    def get_response(self, deployment: str, request_uuid: str) -> Optional[dict]:
        r = self._resp.get((deployment, request_uuid))
        return dict(r) if r else None

    def put_token(self, token: str, deployment: str, uuid: str) -> None:
        self._tokens[token] = (deployment, uuid)

    def resolve_token(self, token: str) -> Optional[tuple]:
        return self._tokens.get(token)

    def put_restore(self, deployment: str, req: dict) -> None:
        self._restores[(deployment, req["uuid"])] = dict(req)
        self._latest[(deployment, req["address"])] = req["uuid"]

    def get_restore(self, deployment: str, uuid: str) -> Optional[dict]:
        r = self._restores.get((deployment, uuid))
        return dict(r) if r else None

    def latest_restore(self, deployment: str, address: str) -> Optional[dict]:
        u = self._latest.get((deployment, address))
        return self.get_restore(deployment, u) if u else None

    def list_pending_restores(self, deployment: str) -> list:
        return sorted((dict(r) for (dep, _u), r in self._restores.items()
                       if dep == deployment and r.get("status") == "pending"),
                      key=lambda r: (r.get("received_at", ""), r.get("uuid", "")))

    def put_restore_response(self, deployment: str, resp: dict) -> None:
        self._restore_resp[(deployment, resp["request_uuid"])] = dict(resp)
        req = self._restores.get((deployment, resp["request_uuid"]))
        if req is not None:
            req["status"] = _RESTORE_VERDICT.get(resp.get("status"), "pending")

    def get_restore_response(self, deployment: str, request_uuid: str) -> Optional[dict]:
        r = self._restore_resp.get((deployment, request_uuid))
        return dict(r) if r else None

    def claim_nonce(self, deployment: str, address: str, nonce: str) -> bool:
        key = (deployment, address, nonce)
        if key in self._nonces:
            return False
        self._nonces.add(key)
        return True

    def put_ask(self, deployment: str, req: dict) -> None:
        self._asks[(deployment, req["uuid"])] = dict(req)

    def get_ask(self, deployment: str, uuid: str) -> Optional[dict]:
        r = self._asks.get((deployment, uuid))
        return dict(r) if r else None

    def list_pending_asks(self, deployment: str) -> list:
        return sorted((dict(r) for (dep, _u), r in self._asks.items()
                       if dep == deployment and r.get("status") == "pending"),
                      key=lambda r: (r.get("received_at", ""), r.get("uuid", "")))

    def put_ask_answer(self, deployment: str, answer: dict) -> None:
        self._ask_answers[(deployment, answer["uuid"])] = dict(answer)
        req = self._asks.get((deployment, answer["uuid"]))
        if req is not None:
            req["status"] = answer.get("status", "answered")

    def get_ask_answer(self, deployment: str, uuid: str) -> Optional[dict]:
        r = self._ask_answers.get((deployment, uuid))
        return dict(r) if r else None

    def put_invite_ref(self, deployment: str, uuid: str, invite_id: str) -> None:
        self._invites[(deployment, uuid)] = invite_id

    def get_invite_ref(self, deployment: str, uuid: str) -> Optional[str]:
        return self._invites.get((deployment, uuid))

    def claim_invite_use(self, deployment: str, invite_id: str, uuid: str) -> str:
        return self._first_use.setdefault((deployment, invite_id), uuid)

    def put_machine(self, deployment: str, uuid: str, fingerprint: str) -> None:
        self._machines[(deployment, uuid)] = fingerprint

    def get_machine(self, deployment: str, uuid: str) -> Optional[str]:
        return self._machines.get((deployment, uuid))

    def note_invite_deposit(self, deployment: str, invite_id: str, uuid: str) -> None:
        self._deposits.setdefault((deployment, invite_id), set()).add(uuid)

    def count_invite_deposits(self, deployment: str, invite_id: str) -> int:
        return len(self._deposits.get((deployment, invite_id), ()))

    def put_invite_preview(self, deployment: str, invite_id: str, preview: dict) -> None:
        self._previews[(deployment, invite_id)] = dict(preview)

    def get_invite_preview(self, deployment: str, invite_id: str) -> Optional[dict]:
        p = self._previews.get((deployment, invite_id))
        return dict(p) if p else None

    def drop_invite_preview(self, deployment: str, invite_id: str) -> None:
        self._previews.pop((deployment, invite_id), None)

    def invite_first_use(self, deployment: str, invite_id: str) -> Optional[str]:
        return self._first_use.get((deployment, invite_id))


class GcsStore:  # pragma: no cover — live backend (needs google-cloud-storage + a bucket)
    """Durable GCS-backed store — one JSON object per artifact, so any Cloud Run instance serves any
    packet and a scale-to-zero recycle loses nothing. Layout under `prefix`:
        <prefix>/<deployment>/requests/<uuid>.json
        <prefix>/<deployment>/responses/<request_uuid>.json
        <prefix>/tokens/<token>.json         -> {"deployment", "uuid"}
        <prefix>/<deployment>/invites/<uuid>.json -> {"invite_id"}  (which invite the join came through)
        <prefix>/<deployment>/invite-uses/<invite_id>.json -> {"uuid"}  (the invite's first join)
        <prefix>/<deployment>/invite-previews/<invite_id>.json -> the joiner's preview of what it brings
    """

    def __init__(self, bucket: str, *, prefix: str = "intake", client=None) -> None:
        from google.cloud import storage  # noqa: PLC0415 — live-only
        self._bucket = (client or storage.Client()).bucket(bucket)
        self._prefix = prefix.strip("/")

    def _blob(self, *parts: str):
        return self._bucket.blob("/".join([self._prefix, *parts]))

    def _read(self, blob) -> Optional[dict]:
        if not blob.exists():
            return None
        return json.loads(blob.download_as_bytes())

    def put_request(self, deployment: str, req: dict) -> None:
        self._blob(deployment, "requests", f"{req['uuid']}.json").upload_from_string(
            json.dumps(req), content_type="application/json")

    def get_request(self, deployment: str, uuid: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "requests", f"{uuid}.json"))

    def list_pending(self, deployment: str) -> list:
        out = []
        for blob in self._bucket.list_blobs(prefix=f"{self._prefix}/{deployment}/requests/"):
            r = json.loads(blob.download_as_bytes())
            if r.get("status") == "pending":
                out.append(r)
        return sorted(out, key=lambda r: (r.get("created_at", ""), r.get("uuid", "")))

    def put_response(self, deployment: str, resp: dict) -> None:
        self._blob(deployment, "responses", f"{resp['request_uuid']}.json").upload_from_string(
            json.dumps(resp), content_type="application/json")
        req = self.get_request(deployment, resp["request_uuid"])
        if req is not None:
            req["status"] = {"accepted": "accepted", "rejected": "rejected"}.get(resp.get("status"), "pending")
            self.put_request(deployment, req)

    def get_response(self, deployment: str, request_uuid: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "responses", f"{request_uuid}.json"))

    def put_token(self, token: str, deployment: str, uuid: str) -> None:
        self._blob("tokens", f"{token}.json").upload_from_string(
            json.dumps({"deployment": deployment, "uuid": uuid}), content_type="application/json")

    def resolve_token(self, token: str) -> Optional[tuple]:
        d = self._read(self._blob("tokens", f"{token}.json"))
        return (d["deployment"], d["uuid"]) if d else None

    # ---- restores: <prefix>/<deployment>/restores|restore-responses/<uuid>.json,
    #      restore-latest/<address>.json -> {"uuid"}, restore-nonces/<address>/<nonce> (create-if-absent) ----
    def put_restore(self, deployment: str, req: dict) -> None:
        self._blob(deployment, "restores", f"{req['uuid']}.json").upload_from_string(
            json.dumps(req), content_type="application/json")
        self._blob(deployment, "restore-latest", f"{req['address']}.json").upload_from_string(
            json.dumps({"uuid": req["uuid"]}), content_type="application/json")

    def get_restore(self, deployment: str, uuid: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "restores", f"{uuid}.json"))

    def latest_restore(self, deployment: str, address: str) -> Optional[dict]:
        d = self._read(self._blob(deployment, "restore-latest", f"{address}.json"))
        return self.get_restore(deployment, d["uuid"]) if d else None

    def list_pending_restores(self, deployment: str) -> list:
        out = []
        for blob in self._bucket.list_blobs(prefix=f"{self._prefix}/{deployment}/restores/"):
            r = json.loads(blob.download_as_bytes())
            if r.get("status") == "pending":
                out.append(r)
        return sorted(out, key=lambda r: (r.get("received_at", ""), r.get("uuid", "")))

    def put_restore_response(self, deployment: str, resp: dict) -> None:
        self._blob(deployment, "restore-responses", f"{resp['request_uuid']}.json").upload_from_string(
            json.dumps(resp), content_type="application/json")
        req = self.get_restore(deployment, resp["request_uuid"])
        if req is not None:
            req["status"] = _RESTORE_VERDICT.get(resp.get("status"), "pending")
            self._blob(deployment, "restores", f"{req['uuid']}.json").upload_from_string(
                json.dumps(req), content_type="application/json")

    def get_restore_response(self, deployment: str, request_uuid: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "restore-responses", f"{request_uuid}.json"))

    def claim_nonce(self, deployment: str, address: str, nonce: str) -> bool:
        """Create-if-absent (`if_generation_match=0`), so two instances racing on one nonce cannot both win."""
        from google.api_core.exceptions import PreconditionFailed  # noqa: PLC0415 — live-only
        try:
            self._blob(deployment, "restore-nonces", address, nonce).upload_from_string(
                b"{}", content_type="application/json", if_generation_match=0)
        except PreconditionFailed:
            return False
        return True

    def put_ask(self, deployment: str, req: dict) -> None:
        self._blob(deployment, "asks", f"{req['uuid']}.json").upload_from_string(
            json.dumps(req), content_type="application/json")

    def get_ask(self, deployment: str, uuid: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "asks", f"{uuid}.json"))

    def list_pending_asks(self, deployment: str) -> list:
        """Pending asks. An ask older than `ASK_KEEP_SECONDS` (answered or not) is deleted here, so the listing
        never grows with every ask ever made."""
        import time as _t  # noqa: PLC0415
        from content.restorepackets import parse_ts  # noqa: PLC0415
        out = []
        for blob in self._bucket.list_blobs(prefix=f"{self._prefix}/{deployment}/asks/"):
            r = json.loads(blob.download_as_bytes())
            if _t.time() - (parse_ts(r.get("received_at", "")) or 0) > ASK_KEEP_SECONDS:
                try:
                    blob.delete()
                except Exception:  # noqa: BLE001 — a failed cleanup is retried on the next listing
                    pass
                continue
            if r.get("status") == "pending":
                out.append(r)
        return sorted(out, key=lambda r: (r.get("received_at", ""), r.get("uuid", "")))

    def put_ask_answer(self, deployment: str, answer: dict) -> None:
        self._blob(deployment, "ask-answers", f"{answer['uuid']}.json").upload_from_string(
            json.dumps(answer), content_type="application/json")
        req = self.get_ask(deployment, answer["uuid"])
        if req is not None:
            req["status"] = answer.get("status", "answered")
            self._blob(deployment, "asks", f"{req['uuid']}.json").upload_from_string(
                json.dumps(req), content_type="application/json")

    def get_ask_answer(self, deployment: str, uuid: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "ask-answers", f"{uuid}.json"))

    def put_invite_ref(self, deployment: str, uuid: str, invite_id: str) -> None:
        self._blob(deployment, "invites", f"{uuid}.json").upload_from_string(
            json.dumps({"invite_id": invite_id}), content_type="application/json")

    def get_invite_ref(self, deployment: str, uuid: str) -> Optional[str]:
        d = self._read(self._blob(deployment, "invites", f"{uuid}.json"))
        return (d or {}).get("invite_id")

    def claim_invite_use(self, deployment: str, invite_id: str, uuid: str) -> str:
        """First writer wins: create-if-absent (`if_generation_match=0`), so two racing deposits through one
        invite cannot both be its first use. FAILS CLOSED: only a created object is a first use; any other error,
        or a claim that cannot be read back, answers "" (no one's first use). A first use carries a pre-approved
        invite's grants (docs/preapproved-invites-plan.md), so a transient storage error must never turn a
        forwarded link's deposit into one. The next /pending poll claims again."""
        blob = self._blob(deployment, "invite-uses", f"{invite_id}.json")
        try:
            blob.upload_from_string(json.dumps({"uuid": uuid}), content_type="application/json",
                                    if_generation_match=0)
            return uuid
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ != "PreconditionFailed":     # not "someone used it first": unknown → no claim
                return ""
        try:
            d = self._read(blob)
        except Exception:  # noqa: BLE001
            return ""
        return str((d or {}).get("uuid") or "")

    def put_machine(self, deployment: str, uuid: str, fingerprint: str) -> None:
        self._blob(deployment, "machines", f"{uuid}.json").upload_from_string(
            json.dumps({"fingerprint": fingerprint}), content_type="application/json")

    def get_machine(self, deployment: str, uuid: str) -> Optional[str]:
        d = self._read(self._blob(deployment, "machines", f"{uuid}.json"))
        return (d or {}).get("fingerprint")

    def note_invite_deposit(self, deployment: str, invite_id: str, uuid: str) -> None:
        """One small object per (invite, join request): the count is a listing, so two racing deposits cannot lose
        an increment the way a read-modify-write counter would, and the same request noted twice counts once."""
        self._blob(deployment, "invite-deposits", invite_id, f"{uuid}.json").upload_from_string(
            "{}", content_type="application/json")

    def count_invite_deposits(self, deployment: str, invite_id: str) -> int:
        return sum(1 for _ in self._bucket.list_blobs(
            prefix=f"{self._prefix}/{deployment}/invite-deposits/{invite_id}/"))

    def put_invite_preview(self, deployment: str, invite_id: str, preview: dict) -> None:
        self._blob(deployment, "invite-previews", f"{invite_id}.json").upload_from_string(
            json.dumps(preview), content_type="application/json")

    def get_invite_preview(self, deployment: str, invite_id: str) -> Optional[dict]:
        return self._read(self._blob(deployment, "invite-previews", f"{invite_id}.json"))

    def drop_invite_preview(self, deployment: str, invite_id: str) -> None:
        blob = self._blob(deployment, "invite-previews", f"{invite_id}.json")
        try:
            if blob.exists():
                blob.delete()
        except Exception as exc:  # noqa: BLE001 — a concurrent withdraw got there first: it is gone either way
            if type(exc).__name__ not in ("NotFound", "FileNotFoundError"):
                raise

    def invite_first_use(self, deployment: str, invite_id: str) -> Optional[str]:
        """The invite's first join (read, never claimed), or None when no deposit came through it yet."""
        d = self._read(self._blob(deployment, "invite-uses", f"{invite_id}.json"))
        return str(d["uuid"]) if d and d.get("uuid") else None


class _FileBlob:  # one file, the way GcsStore uses a blob
    def __init__(self, root: str, name: str) -> None:
        import os
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError("not a store name")
        self.path = os.path.join(root, *name.split("/"))
        self.name = name

    def exists(self) -> bool:
        import os
        return os.path.isfile(self.path)

    def _folders(self) -> None:
        """Every folder down to this file, owner-only (0700 whatever the umask)."""
        import os
        root = self.path[: len(self.path) - len(self.name) - 1]
        d = root
        for part in self.name.split("/")[:-1]:
            d = os.path.join(d, part)
            if not os.path.isdir(d):
                os.mkdir(d, 0o700)
                os.chmod(d, 0o700)

    def download_as_bytes(self) -> bytes:
        with open(self.path, "rb") as f:
            return f.read()

    def delete(self) -> None:
        import os
        os.unlink(self.path)

    def upload_from_string(self, data, content_type: str = "", if_generation_match=None) -> None:
        import os
        import secrets as _s
        raw = data.encode() if isinstance(data, str) else bytes(data)
        self._folders()
        if if_generation_match == 0:                     # create-if-absent: the first writer wins
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                raise _precondition_failed() from None
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            return
        tmp = f"{self.path}.{os.getpid()}.{_s.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _precondition_failed():
    try:
        from google.api_core.exceptions import PreconditionFailed  # noqa: PLC0415
        return PreconditionFailed("exists")
    except ImportError:                                  # GcsStore's callers match the name only
        return type("PreconditionFailed", (Exception,), {})("exists")


class _FileBucket:
    def __init__(self, root: str) -> None:
        import os
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        self.root = root

    def blob(self, name: str) -> _FileBlob:
        return _FileBlob(self.root, name)

    def list_blobs(self, prefix: str = ""):
        import os
        base = os.path.join(self.root, *[p for p in prefix.split("/") if p])
        out = []
        for d, _dirs, files in os.walk(base):
            for fn in sorted(files):
                if fn.endswith(".tmp"):
                    continue
                rel = os.path.relpath(os.path.join(d, fn), self.root).replace(os.sep, "/")
                out.append(_FileBlob(self.root, rel))
        return out


class FileStore(GcsStore):
    """The same layout as `GcsStore`, in a folder on this machine (an archive's own intake under arann, L1 of
    docs/local-custodian-plan.md): owner-only (0700 folders, 0600 files), every write atomic, create-if-absent
    claims exclusive. Kept OUT of the archive's content bucket: joiners' packets are plain JSON and the local
    object store answers anyone on this machine."""

    def __init__(self, root: str, *, prefix: str = "intake") -> None:  # noqa: D107 — no GCS client
        self._bucket = _FileBucket(root)
        self._prefix = prefix.strip("/")
