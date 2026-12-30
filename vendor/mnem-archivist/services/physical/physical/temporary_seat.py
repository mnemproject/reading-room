"""`temporary_seat` — the custodian's own note, in its ledger, that it is about to take a seat on a namespace for the
length of one write.

The custodian may enter a sealed namespace only for the one write that lists a new book a person approved, and one that
is not sealed for a write into its own book (`custodian_toolbox.tools.governance._seated_on_namespace`); an actant of a namespace governs all that
is beneath it. So the note is filed OPEN before the seat is asked for and CLOSED once the seat is seen to be gone. A
run that died in between leaves an open note, and that is the ONLY thing that tells a seat left behind (ours to remove)
from one somebody gave the custodian on purpose (never ours): the chain keeps no reason for a seat.

One record per namespace channel, custodian address and request: a run closes its own note and those it found
open when it began (so of two runs at once, the first can close the note of one that has not taken its seat yet), and a
custodian whose key changed keeps the trace of a seat its old key left. `PrincipalBook.file_temporary_seats` writes them
on the ledger as it is NOW, pinned, so a note never drops a record another session wrote."""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

TEMPORARY_SEAT_FOLDER = "temporary_seats"
TEMPORARY_SEAT_YTYPE = "/ytypes/temporary_seat/"
STATUSES = ("open", "closed")
_NS = UUID("3d0a6c52-8f1e-4b7a-9c43-5e2b7f60d918")

TEMPORARY_SEAT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "temporary_seat", "label": "Temporary Seat",
    "description": "The custodian is about to take (open), or has given back (closed), a seat on a sealed namespace "
                   "for the one write that lists a new book a person approved. An open record beside a seat on chain "
                   "is a seat a run could not give back.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"channel_id": {"type": "integer"}, "address": {"type": "string"},
                              "status": {"type": "string", "x:enum": list(STATUSES)},
                              "request_uuid": {"type": "string"}, "at": {"type": "string"}},
               "required": ["channel_id", "address", "status", "at"]},
}


def temporary_seat_uuid(channel_id: int, address: str, request_uuid: Optional[str] = None) -> str:
    return str(uuid5(_NS, f"temporary_seat:{int(channel_id)}:{address}:{request_uuid or ''}"))


def closed(rec: dict, *, at: str) -> dict:
    """The CLOSED form of an open note, at the same uuid."""
    return build_temporary_seat(rec["channel_id"], rec["address"], "closed", at=at, request_uuid=rec.get("request_uuid"))


def build_temporary_seat(channel_id: int, address: str, status: str, *, at: str,
                         request_uuid: Optional[str] = None) -> dict:
    """A schema-valid `temporary_seat` for namespace channel `channel_id` and the custodian's `address`."""
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError(f"a temporary_seat needs a positive integer channel_id (got {channel_id!r})")
    if not isinstance(address, str) or not address or status not in STATUSES or not at:
        raise ValueError("a temporary_seat needs an address, a time and a status that is open or closed")
    rec: dict[str, Any] = {
        "ytype": TEMPORARY_SEAT_YTYPE, "ytype_label": "Temporary Seat", "name": f"ch{channel_id}",
        "label": f"Temporary seat on ch{channel_id}",
        "description": f"the custodian's seat on namespace ch{channel_id} [{status}]",
        "uuid": temporary_seat_uuid(channel_id, address, request_uuid), "graph": [],
        "channel_id": channel_id, "address": address, "status": status, "at": at}
    if request_uuid:
        rec["request_uuid"] = request_uuid
    return rec
