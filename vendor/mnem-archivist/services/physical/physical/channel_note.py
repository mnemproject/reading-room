"""`channel_note` — the custodian's own note, in its ledger, that it is about to make a channel for one request, and then
which channel it was.

A new channel says nothing about the request it was made for, and its registration comes several writes later. So the note
is filed BEFORE the channel is made and names it straight after: a try that stopped is finished on that channel instead
of a second one being made. A note that names no channel means "one may have been made", never "none was".

One record per thing to make (`key`: a request's uuid, a project's code or data book, a namespace path).
`PrincipalBook.file_channel_note` writes it, pinned to the note the writer read: of two tries at once, one is refused.
`bootstrap.making` decides what a note allows."""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID, uuid5

CHANNEL_NOTE_FOLDER = "channel_notes"
CHANNEL_NOTE_YTYPE = "/ytypes/channel_note/"
_NS = UUID("a4c7d1f2-5b0e-4d6f-8e21-90b3c6f7a815")

CHANNEL_NOTE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "channel_note", "label": "Channel Note",
    "description": "The custodian is about to make a channel for one request, or has made it. Written before the channel "
                   "exists, so that a repeated request finishes that channel instead of making a second one.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"key": {"type": "string"}, "requester": {"type": "string"},
                              "since": {"type": "integer"}, "parent": {"type": "integer"},
                              "channel_id": {"type": "integer"}, "busy": {"type": "boolean"},
                              "attempt": {"type": "string"}, "at": {"type": "string"}},
               "required": ["key", "requester", "since", "busy", "attempt", "at"]},
}


class NoteChanged(RuntimeError):
    """Another try wrote the note since it was read. Nothing was written."""


def channel_note_uuid(key: str) -> str:
    return str(uuid5(_NS, f"channel_note:{key}"))


def build_channel_note(key: str, *, requester: str, since: int, attempt: str, at: str, busy: bool,
                       parent: Optional[int] = None, channel_id: Optional[int] = None) -> dict:
    """A schema-valid `channel_note`. `since`: how many channels the chain had before the first try, so the channel is a
    later one. `parent`: the namespace it is made under. `busy`: a try is at work and has not said how it ended."""
    if not all(isinstance(v, str) and v for v in (key, requester, attempt, at)):
        raise ValueError("a channel_note names what is made, for whom, by which try and when")
    if type(since) is not int or since < 0 or type(busy) is not bool:
        raise ValueError("a channel_note needs the number of channels before it and a true or false busy")
    rec: dict[str, Any] = {
        "ytype": CHANNEL_NOTE_YTYPE, "ytype_label": "Channel Note", "name": key, "label": f"Channel for {key}",
        "description": f"channel {channel_id}, made for {key}" if channel_id else f"a channel is being made for {key}",
        "uuid": channel_note_uuid(key), "graph": [], "key": key, "requester": requester, "since": since, "busy": busy,
        "attempt": attempt, "at": at}
    for name, ch in (("parent", parent), ("channel_id", channel_id)):
        if ch is not None:
            if type(ch) is not int or ch <= 0:
                raise ValueError(f"a channel_note's {name} is a positive integer")
            rec[name] = ch
    return rec


def says(note: Optional[dict]) -> Optional[tuple]:
    """Which try wrote the note, and what it said: two notes that agree on this are the same one."""
    return None if note is None else (note["attempt"], note["busy"], note.get("channel_id"))


__all__ = ["CHANNEL_NOTE_FOLDER", "CHANNEL_NOTE_LOCAL_TYPE", "CHANNEL_NOTE_YTYPE", "NoteChanged", "build_channel_note",
           "channel_note_uuid", "says"]
