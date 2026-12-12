"""The custodian's PREFILL for an intake link: the name and email the custodian enters when issuing the link,
kept SEALED in the custodian's own ch1 principal book, keyed by the invite's id.

Plan of record docs/directory-and-team-roles-plan.md §2.4 (A3). The intake is public and keyless, so the
prefill never goes there and never into the link: the custodian files it here, the intake only remembers
which invite a join came through (its `jti`), and the seat (`join_accept`, identity model) reads the prefill
back by that id and writes it into the person's identity in place of the joiner's declared values.

Layout in ch1 (paths are cleartext; contents sealed by the book):

    /invites/<first 2 chars of the id>/<invite id>.json

The path carries only the invite's random id — nothing personal. A prefill is CONSUMED by the seat that applies
it (the leaf is unfiled), so it never outlives its use and never names a second person: a forwarded link gets
the next joiner their own declared values, not the custodian's. Expiry is the invite's own (the intake refuses
an expired one at the door). The document is plain JSON (not a yObj),
like the identity document, so no index ever projects its fields.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from .addresses import normalize_email

PREFILL_FOLDER = "/invites"
MAX_NAME = 200
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_FIELDS = ("invite_id", "first_name", "last_name", "email", "issued_by", "issued_at")


def check_invite_id(invite_id: str) -> str:
    if not isinstance(invite_id, str) or not _ID_RE.match(invite_id):
        raise ValueError("not an invite id")
    return invite_id


def prefill_path(invite_id: str) -> str:
    check_invite_id(invite_id)
    return f"{PREFILL_FOLDER}/{invite_id[:2]}/{invite_id}.json"


def _name(value, field: str, *, required: bool) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(value, str) or len(value) > MAX_NAME or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError(f"{field} must be one line of at most {MAX_NAME} characters")   # never echo the value
    return value.strip()


def build_prefill(*, invite_id: str, first_name: str, last_name: Optional[str] = None,
                  email: Optional[str] = None, issued_by: str, issued_at: str) -> dict:
    """The prefill document. `first_name` is required; `last_name` and `email` are optional. Errors name the
    field, never its value (the values are personal)."""
    if not isinstance(issued_by, str) or not issued_by.strip():
        raise ValueError("issued_by is required")
    doc = {"invite_id": check_invite_id(invite_id),
           "first_name": _name(first_name, "first_name", required=True),
           "issued_by": issued_by, "issued_at": issued_at}
    last = _name(last_name, "last_name", required=False)
    if last:
        doc["last_name"] = last
    if email is not None and str(email).strip():
        try:
            normalize_email(email)
        except Exception:
            raise ValueError("email is not a single address") from None
        doc["email"] = str(email).strip()
    return doc


def prefill_bytes(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def read_prefill(raw: bytes, *, invite_id: str) -> Optional[dict]:
    """The prefill for `invite_id` from its stored bytes, or None when they are not a well-formed prefill for
    THAT invite (a misfiled or tampered leaf is ignored, never trusted)."""
    try:
        doc = json.loads(raw)
    except Exception:
        return None
    if not isinstance(doc, dict) or doc.get("invite_id") != invite_id or set(doc) - set(_FIELDS):
        return None
    try:
        return build_prefill(**{k: doc.get(k) for k in _FIELDS if k in doc})
    except (TypeError, ValueError):
        return None
