"""The directory's PEOPLE: one sealed identity per person, stored once, pointed to by everything else.

Types: YIP-0034 —
`identity` 1.0.0 (new), `actant` 2.0.0 (a pointer), `address` 2.1.0 (an address entry linking to an actant).
YIP-0034 is live (yettagam 6.8.0); the three types resolve from the bundled snapshot (`schemas/yettagam/`,
re-mirrored by `ops/mirror-schema.py`; `tests/test_directory_identity.py` pins the versions this module writes).
`identity_email_index` stays book-local (no YIP), like the 1.x `actant_index`.

Layout in the directory databook (paths are CLEARTEXT folder records; contents are sealed by the transport):

    <content store, by kuri>                     identity document — the ONLY place a name, an email or a
                                                 person's address list exists. Never at a tree path.
    /actants/k/7/q/2/m/x/k7q2mx9f.yobj           actant 2.0.0: the opaque handle + the identity's kuri
    /5/C/q/4/<address>.yobj                      address 2.1.0: `actant` = the actant's path
    /actants/emails.yobj                         identity_email_index: HMAC(email) → handle

RULES THIS MODULE KEEPS
- **No name or email in any yObj or path.** yObj fields are what an index projects; folder names are readable
  by anyone who can read the book's storage. Names and emails live only in the identity document, written as
  a blob through `put_blob` (sealed by content address) and read back with `read_kuri`.
- **Update anywhere, change everywhere.** An update writes ONE new identity document and re-points ONE actant.
  Address entries link to the actant, never to the content, so every address resolves to the new document.
- **Links are stored, never re-derived on read.** `resolve(address)` follows the address entry's `actant`
  path, then the actant's `identity.kuri`. The handle derivation runs only when a person is created.
- **The handle is a keyed hash of the first address**: `crockford32(HMAC(handle_key, "actant:"+address))[:8]`,
  so a guessed name cannot be tested against handles and the two listable folder trees (addresses, handles)
  cannot be paired from their names alone. (An address entry's `actant` field does pair them, inside the
  sealed record; neither side is personal data.) A clash with another person's handle derives again with ":1", ":2" appended.
- **Every identity blob is attested.** The actant that points at it is written with it as a
  `derivative_kuris` entry (the preservation model: a blob put and never pointed at is unreferenced store
  content, and a DATA book must attest every held blob).
- **Tenanted.** A directory is bound to ONE genesis and deployment; a record from another is refused on
  write and ignored on read.
- **Attribution, never permission.** Nothing here grants anything. Revoking an address here MARKS it; taking it
  off a channel's ACL is the custodian's `revoke_access`, which then calls `set_address_status`.

TRANSPORT. Four callables (`Transport`). The adapters over a kilai worktree and a Databook come with A2
(seating), because a transport must read its own STAGED writes back (a shallow read sees only the anchored
root) and must validate with this module's types:

    read(path) -> bytes | None                    plaintext of the leaf at `path`, None when absent
    write(path, data, ytype, derivative_kuris)    stage/file one leaf; `derivative_kuris` rides the add
    put_blob(data) -> kuri                        seal + store bytes by content address (kilai.put_blob)
    read_kuri(kuri) -> bytes                      unsealed bytes of a stored blob (kilai.read_kuri)

ONE WRITER AT A TIME, as for the rest of the directory: the email index and each actant are
read-modify-write leaves with no CAS of their own.

NOT YET LIVE. A directory book's `/.ytypes/actant.ytype` is the 1.x type that `content.directory_actant`
writes. A2/A6 (seating and the migration) flip the book to actant 2.0.0 and re-file every record in one move;
until then this module is not pointed at a live book.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid5

from .addresses import is_ss58, normalize_email
from .schema import YObjValidationError, _load as _load_global, validate_yobj_strict, ytype_name

IDENTITY_YTYPE = "/ytypes/identity/"
ACTANT_YTYPE = "/ytypes/actant/"
ADDRESS_YTYPE = "/ytypes/address/"
EMAIL_INDEX_YTYPE = "/ytypes/identity_email_index/"

EMAIL_INDEX_PATH = "/actants/emails.yobj"
HANDLE_LEN = 8
HANDLE_SHARD = 6          # the handle's first six characters, one folder each
ADDRESS_SHARD = 4         # the address's first four characters, one folder each
MAX_HANDLE_ATTEMPTS = 16  # sixteen clashes in a row is not luck; it is a bug or an attack

CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"     # Crockford base32, lowercase: no i, l, o, u

_NS = UUID("6b1c3f0e-2d4a-4f7b-9e81-5a3c0d9b7e24")
_GENESIS_LEN = 66

ADDRESS_STATUSES = ("pending", "active", "revoked", "rotated")
PERSON_STATUSES = ("active", "suspended", "revoked")
VIA = ("join", "request", "custodian", "backfill")
NAME_FIELDS = ("first_name", "last_name", "full_name")
PROFILE_FIELDS = ("role", "title", "bio", "statement", "practice", "photo", "links", "location", "timezone",
                  "preferred_contact")
#: What `update` may change. The address list changes only through `add_address` / `set_address_status`, so a
#: caller can never drop an address (a revoked address is marked, never deleted); handle and provenance are
#: this module's.
UPDATABLE = NAME_FIELDS + ("email", "email_confirmed", "status", "projects") + PROFILE_FIELDS

#: The YIP-0034 type versions this module writes. They resolve from the bundled yettagam snapshot. A bundle
#: whose major differs (actant still 1.x, the personal-data record these pointers replace) is refused at
#: import, so a pointer record is never validated against the wrong actant.
YIP_0034_VERSIONS: dict = {"identity": "1.0.0", "actant": "2.0.0", "address": "2.1.0"}


def _check_bundle() -> None:
    for name, want in YIP_0034_VERSIONS.items():
        have = _load_global(name).get("$version", "")
        if have.split(".")[0] != want.split(".")[0]:
            raise RuntimeError(f"bundled /ytypes/{name}/ is {have or 'unversioned'}; the identity directory "
                               f"needs {want} (YIP-0034, yettagam 6.8.0) — run ops/mirror-schema.py")


_check_bundle()

#: The email index is book-local working state (no YIP), like `actant_index`.
EMAIL_INDEX_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "identity_email_index",
    "label": "Identity email index",
    "description": "The directory's email lookup: HMAC(directory key, normalized email) → the person's handle. "
                   "Keyed digests, so an index read never shows an email. A DERIVED cache of the identity "
                   "documents; rebuildable from them.",
    "kind": "concrete", "final": False, "singleton": True,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object", "properties": {
        "emails": {"type": "object", "description": "email digest (hex) → handle",
                   "additionalProperties": {"type": "string"}},
        "updated_at": {"type": "string", "format": "date-time"}},
        "required": ["emails"]},
}


def _resolver(name: str) -> dict:
    n = ytype_name(name)
    if n == "identity_email_index":
        return EMAIL_INDEX_LOCAL_TYPE
    return _load_global(n)


class InvalidRecord(ValueError):
    """A record failed strict validation. Carries the record's type, never its values (they may be personal)."""


def _validate(yobj: dict) -> dict:
    try:
        validate_yobj_strict(yobj, load=_resolver)
    except YObjValidationError:
        raise InvalidRecord(f"a {ytype_name(yobj.get('ytype', '?'))} record failed strict validation") from None
    return yobj


def _dump(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# ---- keys, handles and paths ------------------------------------------------------------------------------

def _subkey(key: bytes, purpose: str) -> bytes:
    """One purpose-bound key per use, so the handle key and the email key never collide with each other or
    with the book key's own use as a sealing key."""
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise ValueError("the directory key must be at least 16 bytes")
    return hmac.new(bytes(key), f"mnem/directory/v1/{purpose}".encode(), hashlib.sha256).digest()


def _crockford(data: bytes) -> str:
    n, bits, out = int.from_bytes(data, "big"), len(data) * 8, []
    for shift in range(bits - 5, -1, -5):
        out.append(CROCKFORD[(n >> shift) & 31])
    return "".join(out)


def derive_handle(key: bytes, address: str, attempt: int = 0) -> str:
    """The opaque handle for a person whose first address is `address`. Deterministic: a retried
    creation derives the same handle. `attempt` > 0 only after a clash with ANOTHER person's handle."""
    if not is_ss58(address):
        raise ValueError(f"not an ss58 address: {address!r}")
    msg = f"actant:{address}" + (f":{attempt}" if attempt else "")
    digest = hmac.new(_subkey(key, "handle"), msg.encode(), hashlib.sha256).digest()
    return _crockford(digest)[:HANDLE_LEN]


#: The actant pointer's non-personal fields a caller may set at creation (the A6 migration carries them over).
ACTANT_EXTRA_FIELDS = ("processing_environments", "status", "registered_at", "registered_by", "rpc", "source")


def _indexed_email(doc: Optional[dict]) -> Optional[str]:
    """The email that is a LOOKUP KEY for this person — their email when it is confirmed, else None."""
    if not doc or not doc.get("email") or not doc.get("email_confirmed"):
        return None
    return doc["email"]


def email_digest(key: bytes, email: str) -> str:
    try:
        norm = normalize_email(email)
    except Exception:
        raise ValueError("not a single email address") from None      # never echo the value: it is personal
    return hmac.new(_subkey(key, "email"), norm.encode(), hashlib.sha256).hexdigest()


def usable_email(email: Optional[str]) -> Optional[str]:
    """`email` when it normalizes to one address, else None — for a caller that would rather leave a bad
    declared email off than fail the whole write."""
    try:
        return email if email and normalize_email(email) else None
    except Exception:
        return None


def actant_path(handle: str) -> str:
    if len(handle) != HANDLE_LEN or any(c not in CROCKFORD for c in handle):
        raise ValueError(f"not a directory handle: {handle!r}")
    return "/actants/" + "/".join(handle[:HANDLE_SHARD]) + f"/{handle}.yobj"


def address_path(address: str) -> str:
    if not is_ss58(address):
        raise ValueError(f"not an ss58 address: {address!r}")
    return "/" + "/".join(address[:ADDRESS_SHARD]) + f"/{address}.yobj"


# ---- the transport ------------------------------------------------------------------------------------------

@dataclass
class Transport:
    read: Callable[[str], Optional[bytes]]
    write: Callable[..., Any]                  # (path, data, ytype, derivative_kuris) -> Any
    put_blob: Callable[[bytes], str]
    read_kuri: Callable[[str], bytes]


class NotInDirectory(LookupError):
    """The handle or address names no one in this directory."""


class AlreadyInDirectory(ValueError):
    """The address already belongs to someone in this directory."""


class EmailInUse(ValueError):
    """The email already belongs to another person in this directory."""


# ---- the directory ------------------------------------------------------------------------------------------

class IdentityDirectory:
    """People in ONE tenant's directory databook. `key` is the directory book's key (from the keyring); the
    module derives purpose-bound subkeys from it and never uses it to seal anything itself — sealing is the
    transport's."""

    def __init__(self, transport: Transport, *, key: bytes, genesis: str, deployment: str):
        if not (isinstance(genesis, str) and len(genesis) == _GENESIS_LEN and genesis.startswith("0x")
                and all(c in "0123456789abcdef" for c in genesis[2:])):
            raise ValueError(f"genesis must be 0x + 64 lowercase hex, got {genesis!r}")
        if not deployment:
            raise ValueError("a directory names its deployment")
        _subkey(key, "check")                  # refuse a short key at construction, not at first use
        self._t, self._key, self.genesis, self.deployment = transport, bytes(key), genesis, deployment

    # -- reads --------------------------------------------------------------------------------------------
    def _yobj(self, path: str) -> Optional[dict]:
        raw = self._t.read(path)
        return json.loads(raw) if raw is not None else None

    def actant(self, handle: str) -> Optional[dict]:
        rec = self._yobj(actant_path(handle))
        if rec is None or rec.get("genesis") != self.genesis or ytype_name(rec.get("ytype", "")) != "actant":
            return None
        return rec

    def identity(self, handle: str) -> Optional[dict]:
        """The person's current identity document, or None when the handle names no one here."""
        rec = self.actant(handle)
        kuri = ((rec or {}).get("identity") or {}).get("kuri")
        if not kuri:
            return None            # absent, or a 1.x actant (no identity pointer): not a person in this model
        doc = json.loads(self._t.read_kuri(kuri))
        if doc.get("genesis") != self.genesis or doc.get("handle") != handle:
            return None            # another tenant's, or a pointer that does not name this person's document
        return doc

    def address_entry(self, address: str) -> Optional[dict]:
        rec = self._yobj(address_path(address))
        if rec is None or rec.get("address") != address or not rec.get("actant"):
            return None
        return rec

    def resolve(self, address: str) -> Optional[dict]:
        """Who `address` belongs to: follows the stored links address → actant → identity.

        Returns `{address, handle, status, device, via, identity}` (the address's own row from the identity's
        list, and the whole document), or None when the address is not in this directory."""
        entry = self.address_entry(address)
        if entry is None:
            return None
        handle = self._handle_of(entry)
        if handle is None:
            return None
        doc = self.identity(handle)
        if doc is None:
            return None
        row = next((a for a in doc["addresses"] if a["address"] == address), None)
        if row is None:
            return None            # the entry outlived its row: never treat it as this person's address
        return {"address": address, "handle": handle, "status": row["status"],
                "device": row.get("device"), "via": row.get("via"), "identity": doc}

    @staticmethod
    def _handle_of(entry: dict) -> Optional[str]:
        """The handle an address entry's stored link names, or None when the link is malformed."""
        link = entry.get("actant") or ""
        handle = link.rsplit("/", 1)[-1].removesuffix(".yobj")
        try:
            return handle if actant_path(handle) == link else None
        except ValueError:
            return None

    def lookup_email(self, email: str) -> Optional[str]:
        """The handle of the person whose identity carries `email`, or None. Confirmed against the document:
        the index is a cache, and a stale row must not attribute a mail to the wrong person."""
        try:
            digest = email_digest(self._key, email)
        except Exception:
            return None
        index = self._yobj(EMAIL_INDEX_PATH) or {}
        handle = (index.get("emails") or {}).get(digest)
        if not handle:
            return None
        doc = self.identity(handle)
        if _indexed_email(doc) is None or normalize_email(doc["email"]) != normalize_email(email):
            return None
        return handle

    def planned_handle(self, address: str) -> str:
        """The handle `create` would give a person whose first address is `address` (or the handle it already
        has) — for a dry run. Reads only."""
        known = self.resolve(address)
        if known is not None:
            return known["handle"]
        for attempt in range(MAX_HANDLE_ATTEMPTS):
            candidate = derive_handle(self._key, address, attempt)
            if self._t.read(actant_path(candidate)) is None:
                return candidate
        raise RuntimeError(f"no free handle for {address}")

    # -- writes -------------------------------------------------------------------------------------------
    def create(self, *, address: str, actor: str, now: str, first_name: Optional[str] = None,
               last_name: Optional[str] = None, full_name: Optional[str] = None, email: Optional[str] = None,
               email_confirmed: bool = False, device: Optional[str] = None,
               principal_book: Optional[dict] = None, via: str = "join", source: str = "join",
               request: Optional[str] = None, more_addresses: Iterable[dict] = (),
               profile: Optional[dict] = None, actant_fields: Optional[dict] = None) -> str:
        """Add a person whose first address is `address`. Writes the identity blob, the actant, the address
        entry and (with an email) the email index. Returns the handle.

        Idempotent for a retried creation of the SAME person: the derived handle's actant already pointing at
        an identity that lists `address` is returned as-is. Refused when `address` already belongs to someone
        else here.

        `more_addresses` (rows `{address, status, via, device?, principal_book?}`), `profile` (PROFILE_FIELDS and
        `status`) and `actant_fields` (the pointer's non-personal fields) let a caller that knows everything at
        once — the A6 migration — write the person in ONE identity document instead of one per change.

        EMAILS: only a CONFIRMED email is a lookup key or stands in anyone's way. An unconfirmed one is the
        person's word: it is kept on their document, never indexed, never refused for being someone else's —
        the same rule the 1.x directory keeps for `emails_pending`."""
        if via not in VIA:
            raise ValueError(f"via must be one of {VIA}, got {via!r}")
        entry = self.address_entry(address)
        claimed_by = self._handle_of(entry) if entry else None
        handle = None
        for attempt in range(MAX_HANDLE_ATTEMPTS):
            candidate = derive_handle(self._key, address, attempt)
            doc = self.identity(candidate)
            row = next((a for a in doc["addresses"] if a["address"] == address), None) if doc else None
            if row is not None:
                # A RETRY of this person's creation: finish whatever the first attempt did not write.
                if row["status"] not in ("pending", "active"):
                    raise AlreadyInDirectory(f"{address} is {row['status']} on {candidate}; it cannot start a person")
                if claimed_by not in (None, candidate):
                    raise AlreadyInDirectory(f"{address} already belongs to {claimed_by}")
                if claimed_by is None:                       # only what the first attempt did not write:
                    self._file_address(address, candidate)    # a sealed leaf re-filed is a new kuri and a write
                for extra in more_addresses:
                    if self.address_entry(extra["address"]) is None:
                        self._file_address(extra["address"], candidate)
                if _indexed_email(doc) and self.lookup_email(doc["email"]) != candidate:
                    self._index_email(doc["email"], candidate, now=now)
                return candidate
            if doc is None and self._t.read(actant_path(candidate)) is None:
                handle = candidate
                break
        if handle is None:
            raise RuntimeError(f"no free handle for {address} after {MAX_HANDLE_ATTEMPTS} attempts")
        if claimed_by not in (None, handle):
            raise AlreadyInDirectory(f"{address} already belongs to {claimed_by}")
        extras = [dict(r) for r in more_addresses]
        for extra in extras:
            if extra.get("status") not in ADDRESS_STATUSES or extra.get("via") not in VIA:
                raise ValueError("each further address needs a known status and via")
            e = self.address_entry(extra["address"])
            other = self._handle_of(e) if e else None
            if other not in (None, handle):
                raise AlreadyInDirectory(f"{extra['address']} already belongs to {other}")
        if email and email_confirmed:
            self._refuse_taken_email(email, handle)

        row = {"address": address, "status": "active", "added_at": now, "via": via}
        if device:
            row["device"] = device
        if principal_book:
            row["principal_book"] = {"uuid": principal_book["uuid"], "channel": int(principal_book["channel"])}
        if request:
            row["request"] = request
        doc = self._identity_doc(handle, addresses=[row] + extras, actor=actor, now=now, request=request,
                                 first_name=first_name, last_name=last_name, full_name=full_name,
                                 email=email, email_confirmed=email_confirmed, status="active")
        for k, v in (profile or {}).items():
            if k not in PROFILE_FIELDS + ("status",):
                raise ValueError(f"profile cannot set {k}")
            if v not in (None, "", []):
                doc[k] = v
        _validate(doc)                       # before anything is written
        # ORDER: the address entry FIRST — it is the claim that stops anyone else starting a person on this
        # address — then the identity blob and the actant that points at it, then the email index. Every
        # partial state is finished by a retry (the branch above).
        self._file_address(address, handle)
        for extra in extras:
            self._file_address(extra["address"], handle)
        kuri = self._put_identity(doc)
        self._file_actant(handle, kuri, now=now, registered_by=actor, source=source, extra=actant_fields)
        if _indexed_email(doc):
            self._index_email(email, handle, now=now)
        return handle

    def update(self, handle: str, /, *, actor: str, now: str, request: Optional[str] = None, **changes) -> str:
        """Change the person's details (names, email, confirmation, status, projects, profile). Writes ONE new
        identity document and re-points the actant; returns the new kuri. A key set to None removes it."""
        bad = set(changes) - set(UPDATABLE)
        if bad:
            raise ValueError(f"update cannot change {sorted(bad)}; addresses change through add_address and "
                             f"set_address_status")
        doc = self._require(handle)
        before = _indexed_email(doc)
        for k, v in changes.items():
            if v is None:
                doc.pop(k, None)
            else:
                doc[k] = v
        if doc.get("status") not in PERSON_STATUSES:
            raise ValueError(f"status must be one of {PERSON_STATUSES}, got {doc.get('status')!r}")
        after = _indexed_email(doc)
        if after and (before is None or normalize_email(after) != normalize_email(before)):
            self._refuse_taken_email(after, handle)          # before anything is written
        kuri = self._rewrite(handle, doc, actor=actor, now=now, request=request)
        if before and (after is None or normalize_email(after) != normalize_email(before)):
            self._unindex_email(before, handle, now=now)
        if after and (before is None or normalize_email(after) != normalize_email(before)):
            self._index_email(after, handle, now=now)
        return kuri

    def add_address(self, handle: str, address: str, *, actor: str, now: str, via: str,
                    device: Optional[str] = None, principal_book: Optional[dict] = None,
                    request: Optional[str] = None, status: str = "active") -> str:
        """Add another address (a new device) to this person: a new row in their identity and an address
        entry linking to their actant. Refused when the address is anyone's already."""
        if via not in VIA:
            raise ValueError(f"via must be one of {VIA}, got {via!r}")
        if status not in ("pending", "active"):
            raise ValueError("a new address starts pending or active")
        entry = self.address_entry(address)
        claimed_by = self._handle_of(entry) if entry else None
        if claimed_by not in (None, handle):
            raise AlreadyInDirectory(f"{address} already belongs to {claimed_by}")
        doc = self._require(handle)
        if any(a["address"] == address for a in doc["addresses"]):
            if claimed_by is None:
                self._file_address(address, handle)     # a retry: the row landed, the entry did not
            return self.actant(handle)["identity"]["kuri"]
        row = {"address": address, "status": status, "added_at": now, "via": via}
        for k, v in (("device", device), ("request", request)):
            if v:
                row[k] = v
        if principal_book:
            row["principal_book"] = {"uuid": principal_book["uuid"], "channel": int(principal_book["channel"])}
        doc["addresses"].append(row)
        _validate({**doc, "updated_at": now, "updated_by": actor})
        self._file_address(address, handle)              # the claim first, as in create
        return self._rewrite(handle, doc, actor=actor, now=now, request=request)

    def set_address_status(self, handle: str, address: str, status: str, *, actor: str, now: str,
                           reason: Optional[str] = None, request: Optional[str] = None) -> str:
        """Mark one of the person's addresses (revoked, rotated, active again). The row is never deleted and
        the address entry stays: it still resolves, to a person showing that address as revoked. This marks;
        it does not touch any chain ACL."""
        if status not in ADDRESS_STATUSES:
            raise ValueError(f"status must be one of {ADDRESS_STATUSES}, got {status!r}")
        doc = self._require(handle)
        row = next((a for a in doc["addresses"] if a["address"] == address), None)
        if row is None:
            raise NotInDirectory(f"{address} is not one of {handle}'s addresses")
        row.update({"status": status, "changed_at": now})
        for k, v in (("reason", reason), ("request", request)):
            if v:
                row[k] = v
            else:
                row.pop(k, None)
        return self._rewrite(handle, doc, actor=actor, now=now, request=request)

    def set_address_fields(self, handle: str, address: str, *, actor: str, now: str,
                           device: Optional[str] = None, principal_book: Optional[dict] = None) -> Optional[str]:
        """Set one address row's LABEL (`device`: what the address is for, e.g. `laptop`, `releaser`) and/or the
        principal book it was seated on. `device=""` removes the label; None leaves either as it is. Returns
        the new kuri, or None when nothing changed (no write)."""
        doc = self._require(handle)
        row = next((a for a in doc["addresses"] if a["address"] == address), None)
        if row is None:
            raise NotInDirectory(f"{address} is not one of {handle}'s addresses")
        before = copy.deepcopy(row)
        if device is not None:
            label = device.strip()
            if label:
                row["device"] = label
            else:
                row.pop("device", None)
        if principal_book is not None:
            row["principal_book"] = {"uuid": str(principal_book["uuid"]), "channel": int(principal_book["channel"])}
        if row == before:
            return None
        return self._rewrite(handle, doc, actor=actor, now=now, request=None)

    def merge(self, source: str, target: str, *, actor: str, now: str,
              labels: Optional[dict] = None) -> dict:
        """Fold person `source` into person `target`: one person, every address. The custodian's act, when one
        person was seated twice (each new address used to start a new handle).

        * every row of `source` is appended to `target` (`via: "custodian"`, keeping its status, principal book,
          `added_at` and label; `labels` = {address: label} sets or replaces a label), and each address entry is
          re-filed to point at `target` — so address → actant and actant → addresses agree;
        * `source` is RETIRED, never deleted (handles never change and never come back): its rows are marked
          `rotated` with `reason: "merged into <target>"`, its identity `suspended`, its actant `retired`, and
          its confirmed email leaves the index. `target`'s names and email are kept.

        ORDER: target first (its rows land while the entries still name `source`, whose rows still list them),
        then the entries, then `source`. Every partial state still resolves each address to a person listing
        it. Returns `{target_kuri, moved: [address…]}`. The caller anchors."""
        if source == target:
            raise ValueError("a person cannot be merged into themselves")
        src, tgt = self._require(source), self._require(target)
        if (self.actant(source) or {}).get("status") == "retired":
            raise ValueError(f"{source} is already retired")
        if src.get("status") == "revoked":
            raise ValueError(f"{source} is revoked; a revoked person is not merged")
        if tgt.get("status", "active") != "active":
            raise ValueError(f"{target} is {tgt.get('status')}; merge only into an active person")
        labels = labels or {}
        have = {a["address"] for a in tgt["addresses"]}
        moved = []
        for row in src["addresses"]:
            addr = row["address"]
            e = self.address_entry(addr)
            other = self._handle_of(e) if e else None
            if other not in (None, source, target):
                raise AlreadyInDirectory(f"{addr} belongs to {other}, not {source}")
            moved.append(addr)
            if addr in have:
                continue
            new = {k: copy.deepcopy(v) for k, v in row.items() if k not in ("request", "reason")}
            new.update({"via": "custodian", "changed_at": now})
            new.setdefault("added_at", now)
            tgt["addresses"].append(new)
        for row in tgt["addresses"]:
            if labels.get(row["address"]) is not None:
                label = str(labels[row["address"]]).strip()
                if label:
                    row["device"] = label
                else:
                    row.pop("device", None)
        # THE SAME EMAIL, CONFIRMED ON THE SOURCE ONLY (the usual duplicate: confirmed on the older person,
        # declared again by the newer one): the confirmation moves with it, so the person's mail still routes.
        before_email = _indexed_email(src)
        carry = bool(before_email and tgt.get("email") and not tgt.get("email_confirmed")
                     and normalize_email(tgt["email"]) == normalize_email(before_email))
        if carry:
            tgt["email_confirmed"] = True
        _validate({**tgt, "updated_at": now, "updated_by": actor})       # before anything is written
        kuri = self._rewrite(target, tgt, actor=actor, now=now, request=None)
        for addr in moved:
            self._file_address(addr, target)
        for row in src["addresses"]:
            row.update({"status": "rotated", "changed_at": now, "reason": f"merged into {target}"})
        src["status"] = "suspended"
        src.pop("email_confirmed", None)
        self._rewrite(source, src, actor=actor, now=now, request=None)
        self.set_actant_fields(source, status="retired", now=now)
        if before_email:
            self._unindex_email(before_email, source, now=now)
        if carry:
            self._index_email(tgt["email"], target, now=now)
        # AN INTERRUPTED MERGE is finished by running it again: rows already on the target are skipped and the
        # source is retired. Its preview differs (the source's rows are already marked), so preview it again.
        return {"target_kuri": kuri, "moved": moved, "email_confirmed_carried": carry}

    def set_actant_fields(self, handle: str, *, processing_environments: Optional[list] = None,
                          status: Optional[str] = None, now: str) -> None:
        """Set the actant's non-personal fields (its processing environments, its directory status) — the
        pointer record, never the identity. A no-op when nothing changes."""
        rec = self.actant(handle)
        if rec is None:
            raise NotInDirectory(f"no one with handle {handle!r} in this directory")
        new = copy.deepcopy(rec)
        if processing_environments is not None:
            if processing_environments or "processing_environments" in new:     # absent and empty are the same
                new["processing_environments"] = list(processing_environments)
        if status is not None:
            new["status"] = status
        if new == rec:
            return
        _validate(new)
        self._t.write(actant_path(handle), _dump(new), ACTANT_YTYPE, [new["identity"]["kuri"]])

    # -- internals ----------------------------------------------------------------------------------------
    def _require(self, handle: str) -> dict:
        doc = self.identity(handle)
        if doc is None:
            raise NotInDirectory(f"no one with handle {handle!r} in this directory")
        return copy.deepcopy(doc)

    def _identity_doc(self, handle: str, *, addresses: list, actor: str, now: str, request: Optional[str],
                      **fields) -> dict:
        doc = {"ytype": IDENTITY_YTYPE, "ytype_label": "Identity", "name": handle,
               "label": f"identity {handle}", "description": "identity document.",
               "uuid": str(uuid5(_NS, f"identity:{self.genesis}:{handle}")),
               "handle": handle, "addresses": addresses, "genesis": self.genesis,
               "deployment": self.deployment, "updated_at": now, "updated_by": actor}
        if request:
            doc["request"] = request
        for k, v in fields.items():
            if v is not None and v != "":
                doc[k] = v
        return doc

    def _rewrite(self, handle: str, doc: dict, *, actor: str, now: str, request: Optional[str]) -> str:
        doc.update({"updated_at": now, "updated_by": actor})
        if request:
            doc["request"] = request
        else:
            doc.pop("request", None)
        kuri = self._put_identity(doc)
        rec = self.actant(handle)
        self._file_actant(handle, kuri, now=now, previous=rec)
        return kuri

    def _put_identity(self, doc: dict) -> str:
        _validate(doc)                       # strict: a stray field never reaches the sealed blob
        return self._t.put_blob(_dump(doc))

    def _file_actant(self, handle: str, kuri: str, *, now: str, previous: Optional[dict] = None,
                     registered_by: Optional[str] = None, source: Optional[str] = None,
                     extra: Optional[dict] = None) -> None:
        if previous is not None:
            rec = copy.deepcopy(previous)
        else:
            rec = {"ytype": ACTANT_YTYPE, "ytype_label": "Actant", "name": handle, "label": f"actant {handle}",
                   "description": "directory actant.", "uuid": str(uuid5(_NS, f"actant:{self.genesis}:{handle}")),
                   "handle": handle, "status": "active", "genesis": self.genesis,
                   "deployment": self.deployment, "registered_at": now}
            if registered_by:
                rec["registered_by"] = registered_by
            if source:
                rec["source"] = source
            for k, v in (extra or {}).items():
                if k not in ACTANT_EXTRA_FIELDS:
                    raise ValueError(f"the actant pointer has no field {k}")
                if v not in (None, "", []):
                    rec[k] = v
        rec["identity"] = {"kuri": kuri, "ytype": IDENTITY_YTYPE,
                           "ytype_version": _load_global("identity")["$version"], "sealed": True,
                           "updated_at": now}
        _validate(rec)
        self._t.write(actant_path(handle), _dump(rec), ACTANT_YTYPE, [kuri])

    def _file_address(self, address: str, handle: str) -> None:
        rec = {"ytype": ADDRESS_YTYPE, "ytype_label": "Address", "name": address, "label": address,
               "description": "directory address entry.",
               "uuid": str(uuid5(_NS, f"address:{self.genesis}:{address}")),
               "address": address, "address_format": "ss58", "actant": actant_path(handle)}
        _validate(rec)
        self._t.write(address_path(address), _dump(rec), ADDRESS_YTYPE, [])

    def _email_index(self) -> dict:
        rec = self._yobj(EMAIL_INDEX_PATH)
        if rec is None:
            rec = {"ytype": EMAIL_INDEX_YTYPE, "ytype_label": "Identity email index", "name": "emails",
                   "label": "email index", "description": "email digest → handle.",
                   "uuid": str(uuid5(_NS, f"emails:{self.genesis}")), "emails": {}}
        return rec

    def _refuse_taken_email(self, email: str, handle: str) -> None:
        """One email, one person: refused when the index names someone else whose document still carries it."""
        other = (self._email_index().get("emails") or {}).get(email_digest(self._key, email))
        if other and other != handle:
            doc = self.identity(other)
            held = _indexed_email(doc)
            if held and normalize_email(held) == normalize_email(email):
                raise EmailInUse(f"that email already belongs to {other}")

    def _index_email(self, email: str, handle: str, *, now: str) -> None:
        rec = self._email_index()
        rec["emails"][email_digest(self._key, email)] = handle
        rec["updated_at"] = now
        _validate(rec)
        self._t.write(EMAIL_INDEX_PATH, _dump(rec), EMAIL_INDEX_YTYPE, [])

    def _unindex_email(self, email: str, handle: str, *, now: str) -> None:
        rec = self._email_index()
        digest = email_digest(self._key, email)
        if rec["emails"].get(digest) == handle:
            del rec["emails"][digest]
            rec["updated_at"] = now
            _validate(rec)
            self._t.write(EMAIL_INDEX_PATH, _dump(rec), EMAIL_INDEX_YTYPE, [])


_HANDLE_LEAF_RE = re.compile(r"^/actants/(?:[0-9a-hjkmnp-tv-z]/){6}([0-9a-hjkmnp-tv-z]{8})\.yobj\Z")


def handles_in(paths: Iterable[str]) -> list:
    """Every handle with an actant pointer among `paths` (a directory book's leaf paths), sorted."""
    return sorted({m.group(1) for p in paths for m in [_HANDLE_LEAF_RE.match(p)] if m})


def same_name(a: Optional[str], b: Optional[str]) -> bool:
    """Two names are the same name: equal once spaces are collapsed and case is folded. Both must be given."""
    if not a or not b:
        return False
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def person_name(doc: Optional[dict]) -> Optional[str]:
    """A person's name as one string: `full_name`, else first + last, else None."""
    if not doc:
        return None
    if doc.get("full_name"):
        return doc["full_name"]
    name = " ".join(p for p in (doc.get("first_name"), doc.get("last_name")) if p)
    return name or None


def databook_transport(db: Any, *, signer: Any) -> Transport:
    """A `Transport` over a `content.Databook` (the custodian's seat). The caller LOADS the book first
    (`resume()` then `refresh()`): a fresh Databook answers reads from memory, which is empty until loaded,
    and a write the module makes is read back in-process before any anchor (filed leaves cascade at once).

    Identity blobs go through the book's archiver as ARIKURIS (`Archiver.upload`), so every held blob is
    attested on the channel directly; the leaf write therefore has nothing to add for `derivative_kuris`.
    Leaves are filed with `file_leaf` (opaque bytes) because this module has already validated them strictly
    against the YIP-0034 types; the book's own `/.ytypes/actant.ytype` is not consulted (see the module note
    on A6). The caller anchors."""
    def read(path: str) -> Optional[bytes]:
        return db.retrieve(path) if db.has_path(path) else None

    def write(path: str, data: bytes, ytype: str, derivative_kuris=()) -> Any:
        return db.file_leaf(path, data, signer=signer, ytype=ytype)

    def put_blob(data: bytes) -> str:
        return db.archiver.upload(data, db.channel_id, key=db.key, signer=signer)

    def read_kuri(kuri: str) -> bytes:
        return db.archiver.retrieve(kuri, db.channel_id, key=db.key)

    return Transport(read=read, write=write, put_blob=put_blob, read_kuri=read_kuri)


#: Where the person's own copy of their identity sits in THEIR principal book, sealed with that book's key —
#: what the Reading Room shows them when they unwrap their keys. A fixed name: nothing personal in the path.
PRINCIPAL_IDENTITY_PATH = "/identity.json"


def identity_bytes(doc: dict) -> bytes:
    """The canonical bytes of an identity document (for the principal-book copy)."""
    return _dump(doc)


# ---- a person's own change: the proposal (update_whoami) ----------------------------------------

#: Where a person seals their proposed change, in THEIR OWN principal book. The request in the (public) request
#: book carries only the handle and this document's sha256; the custodian reads the proposal from here.
PROPOSAL_PATH = "/identity.proposed.json"
#: What a person may change about themselves. Status, projects and addresses are the custodian's; an address
#: is removed through `remove_address` (with its chain revocation), never by editing the document.
PROPOSABLE = NAME_FIELDS + ("email",) + PROFILE_FIELDS
_PROPOSAL_KEYS = {"handle", "based_on", "changes", "nonce"}
_NONCE_RE = __import__("re").compile(r"^[0-9a-f]{32,64}\Z")


def build_proposal(*, handle: str, based_on: str, changes: dict, nonce: Optional[str] = None) -> dict:
    """A proposed change to the person's identity. `based_on` is the content address of the identity document
    the change was made against, so the custodian can refuse a proposal that another change has overtaken.
    `changes` maps PROPOSABLE fields to a new value, or to None to remove it. Errors name fields, never
    values.

    `nonce` (128 random bits, minted when absent) is what keeps the PUBLIC digest from being a guessing
    oracle: the request leaf carries this document's sha256, and its handle and `based_on` are public, so
    without a secret part anyone could hash a guessed name or email and compare."""
    import secrets  # noqa: PLC0415
    nonce = secrets.token_hex(16) if nonce is None else nonce
    if not isinstance(nonce, str) or not _NONCE_RE.match(nonce):
        raise ValueError("nonce must be at least 128 random bits, as lowercase hex")
    actant_path(handle)                                   # a real handle, or ValueError
    if not isinstance(based_on, str) or not based_on:
        raise ValueError("based_on names the identity document the change was made against")
    if not isinstance(changes, dict) or not changes:
        raise ValueError("a proposal changes at least one field")
    bad = set(changes) - set(PROPOSABLE)
    if bad:
        raise ValueError(f"a person may not change {sorted(bad)} in their own identity")
    for k, v in changes.items():
        if v is not None and not isinstance(v, (str, list)):
            raise ValueError(f"{k} must be text")
    if changes.get("email"):
        usable = usable_email(changes["email"])
        if not usable:
            raise ValueError("email is not a single address")
    return {"handle": handle, "based_on": based_on, "changes": dict(changes), "nonce": nonce}


def proposal_bytes(doc: dict) -> bytes:
    return _dump(doc)


def proposal_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read_proposal(raw: bytes, *, handle: str) -> Optional[dict]:
    """The proposal in `raw` when it is a well-formed proposal for `handle`, else None (never trusted as-is)."""
    try:
        doc = json.loads(raw)
    except Exception:
        return None
    if not isinstance(doc, dict) or set(doc) != _PROPOSAL_KEYS or doc.get("handle") != handle:
        return None
    try:
        return build_proposal(handle=doc["handle"], based_on=doc["based_on"], changes=doc["changes"],
                              nonce=doc["nonce"])
    except (TypeError, ValueError):
        return None
