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
    # ---- the restore lane (docs/intake-restore-lane-plan.md) — its own namespace beside the joins ----
    def put_restore(self, deployment: str, req: dict) -> None: ...
    def get_restore(self, deployment: str, uuid: str) -> Optional[dict]: ...
    def latest_restore(self, deployment: str, address: str) -> Optional[dict]: ...
    def list_pending_restores(self, deployment: str) -> list: ...
    def put_restore_response(self, deployment: str, resp: dict) -> None: ...
    def get_restore_response(self, deployment: str, request_uuid: str) -> Optional[dict]: ...
    def claim_nonce(self, deployment: str, address: str, nonce: str) -> bool: ...  # False = already used


# A restore's status mirrors the custodian's verdict on it (join_response status → restore status).
_RESTORE_VERDICT = {"accepted": "accepted", "rejected": "rejected"}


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

    def put_invite_ref(self, deployment: str, uuid: str, invite_id: str) -> None:
        self._invites[(deployment, uuid)] = invite_id

    def get_invite_ref(self, deployment: str, uuid: str) -> Optional[str]:
        return self._invites.get((deployment, uuid))

    def claim_invite_use(self, deployment: str, invite_id: str, uuid: str) -> str:
        return self._first_use.setdefault((deployment, invite_id), uuid)


class GcsStore:  # pragma: no cover — live backend (needs google-cloud-storage + a bucket)
    """Durable GCS-backed store — one JSON object per artifact, so any Cloud Run instance serves any
    packet and a scale-to-zero recycle loses nothing. Layout under `prefix`:
        <prefix>/<deployment>/requests/<uuid>.json
        <prefix>/<deployment>/responses/<request_uuid>.json
        <prefix>/tokens/<token>.json         -> {"deployment", "uuid"}
        <prefix>/<deployment>/invites/<uuid>.json -> {"invite_id"}  (which invite the join came through)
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
