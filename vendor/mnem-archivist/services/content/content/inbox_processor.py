"""An agent's inbox processor, as its own record (docs/agent-inbox-processors-design.md in mnem-reading-room, §3 and
§4, row P-A).

Each agent identity gets ONE processor: a Claude scheduled task plus the room's mechanical run. Its NAME is the
scheduled task's name, chosen by the agent itself, so the person finds the same name in their scheduled tasks and
in the room. The record lives in the agent's OWN principal book, signed by the agent's own address:

    /agent/inbox-processor.yobj          (a sibling of the planned /agent/config.yobj)

**The record, `inbox_processor` (book-local 1.0.0, no YIP).**

* `agent`: the address whose processor this is (the principal book's own address);
* `processor_name`: the self-chosen name (the design's `name`; the yObj envelope's own `name` is the base type's
  path-safe identifier, so the processor's name has a field of its own), through the ONE nickname validator (`content.nickname.check_nickname`: charset,
  NFKC, no control, bidirectional, zero-width or combining-first character). Absent while the processor is unnamed
  (a room migrating its old settings, a commissioning ceremony's seed). Unique among one person's processors,
  case- and look-alike-folded (`check_unique_name`). A rename keeps the old name in `history`;
* `enabled` and `every_hours` (1 to 24, the room's own cadence bounds);
* `scans`: the OTHER agents' addresses this processor reads; `scanned_by`: the processors (named by their agents'
  addresses) this agent CONSENTS to be scanned by. A scan of B by A needs both A's `scans` and B's `scanned_by`,
  each written by its own address, so neither agent can enrol the other;
* `may_act_for`: the processors (agents' addresses) that may ACT on this agent's items, not only route them. Empty
  by default: read and route only (P5);
* `push`: the standing instruction that lets the processor push relayed work, with `set_by` naming who set it
  (the person, in the room). `push`, `may_act_for` and `scanned_by` are the person's; a processor never changes its
  own;
* `updated_at`, and `last_run`: when, and counts only (`{at, counts: {<name>: <n>}}`), never content.

Pure: no I/O. The room (row P-B) files and reads it."""
from __future__ import annotations

import re
from itertools import islice
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from uuid import UUID, uuid5

from .directory_machine import address_key, is_key_address
from .nickname import NicknameError, check_nickname, nickname_key

INBOX_PROCESSOR_YTYPE = "/ytypes/inbox_processor/"
INBOX_PROCESSOR_PATH = "/agent/inbox-processor.yobj"
EVERY_HOURS_MIN, EVERY_HOURS_MAX = 1, 24
DEFAULT_EVERY_HOURS = 2
#: The most addresses one of `scans`, `scanned_by` or `may_act_for` names: the agents one room holds.
MAX_WALLETS = 64
#: `last_run.counts`: at most this many counters, each a short lowercase name and a count.
MAX_COUNTS = 16
SET_BY_MAX = 200
#: A former name in `history`: bounded text only (see `_history_name`).
HISTORY_NAME_MAX = 128

_ISO = "%Y-%m-%dT%H:%M:%SZ"
_COUNT_NAME_RE = re.compile(r"^[a-z][a-z_]{0,31}\Z")
_NS = UUID("b3c9e1d4-6a2f-4f80-8e15-9d7c2a4b6e31")

INBOX_PROCESSOR_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "inbox_processor",
    "label": "Inbox processor",
    "description": ("Book-local to an agent's own principal book, at /agent/inbox-processor.yobj, signed by the "
                    "agent: its one inbox processor, the name it chose (the nickname rules), its cadence, the "
                    "other agents' wallets it scans and those that consent to it (`scanned_by`), who may act for "
                    "it (`may_act_for`, empty: read and route only), its push setting and who set it, and its last "
                    "run as counts only."),
    "kind": "concrete",
    "final": False,
    "singleton": True,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "agent": {"type": "string"},
            "processor_name": {"type": "string"},
            "enabled": {"type": "boolean"},
            "every_hours": {"type": "integer"},
            "scans": {"type": "array", "items": {"type": "string"}},
            "scanned_by": {"type": "array", "items": {"type": "string"}},
            "may_act_for": {"type": "array", "items": {"type": "string"}},
            "push": {"type": "boolean"},
            "set_by": {"type": "string"},
            "updated_at": {"type": "string"},
            "last_run": {"type": "object", "properties": {
                "at": {"type": "string"},
                "counts": {"type": "object", "additionalProperties": {"type": "integer"}}},
                "required": ["at"]},
            "history": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "renamed_at": {"type": "string"}},
                "required": ["name", "renamed_at"]}},
        },
        "required": ["agent", "enabled", "every_hours", "scans", "scanned_by", "may_act_for", "push", "set_by",
                     "updated_at"],
    },
}


def _utc(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required (ISO 8601)")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} is not an ISO 8601 instant") from None
    if dt.tzinfo is None:
        raise ValueError(f"{field} must carry a timezone (Z or an offset)")
    return dt.astimezone(timezone.utc).strftime(_ISO)


def check_name(name: Any) -> str:
    """The processor's self-chosen name, normalised, through the machine-nickname validator; `NicknameError`
    (a ValueError) naming the rule, never the value."""
    return check_nickname(name)


def check_unique_name(name: Any, others: Iterable[Optional[str]]) -> str:
    """`name` (normalised) when none of `others` (the names of the same person's OTHER processors) folds to the
    same key, else `NicknameError`."""
    nick = check_name(name)
    key = nickname_key(nick)
    for other in others:
        if not isinstance(other, str) or not other.strip():
            continue
        try:
            other_key = nickname_key(other)
        except NicknameError:
            other_key = " ".join(other.split()).casefold()
        if other_key == key:
            raise NicknameError("another processor of this person already has that name")
    return nick


def _history_name(name: Any) -> str:
    """A name the processor HAD. Checked leniently (text of bounded length, no line break), not against today's
    nickname rules: if the rules tighten, an old name must not make the whole record unreadable."""
    if not isinstance(name, str) or not 1 <= len(name) <= HISTORY_NAME_MAX or any(c in name for c in "\r\n"):
        raise ValueError(f"a history name is text of 1 to {HISTORY_NAME_MAX} characters")
    return name


def _agent(address: Any, field: str) -> str:
    if not is_key_address(address):
        raise ValueError(f"{field} is not a chain address")
    return address


def check_wallets(addresses: Iterable[Any], *, field: str, agent: str) -> list:
    """`scans`, `scanned_by` or `may_act_for`: distinct chain addresses (one key spelled two ways is one), never
    the agent's own, at most MAX_WALLETS, in the order given."""
    addresses = list(islice(addresses or (), MAX_WALLETS + 1))        # never walk past the cap
    if len(addresses) > MAX_WALLETS:
        raise ValueError(f"{field} names at most {MAX_WALLETS} addresses")
    out, seen, own = [], set(), address_key(agent)
    for a in addresses:
        _agent(a, field)
        k = address_key(a)
        if k == own:
            raise ValueError(f"{field} never names the agent's own address")
        if k in seen:
            raise ValueError(f"{field} names one address twice")
        seen.add(k)
        out.append(a)
    return out


def check_every_hours(every_hours: Any) -> int:
    if isinstance(every_hours, bool) or not isinstance(every_hours, int) or not (
            EVERY_HOURS_MIN <= every_hours <= EVERY_HOURS_MAX):
        raise ValueError(f"every_hours is a whole number from {EVERY_HOURS_MIN} to {EVERY_HOURS_MAX}")
    return every_hours


def check_last_run(last_run: Any) -> dict:
    """`{at, counts?}`: when, and counters only (short lowercase names, non-negative integers). No content."""
    if not isinstance(last_run, dict) or set(last_run) - {"at", "counts"}:
        raise ValueError("last_run is exactly {at, counts}")
    out: dict = {"at": _utc(last_run.get("at"), "last_run.at")}
    counts = last_run.get("counts")
    if counts is not None:
        if not isinstance(counts, dict) or len(counts) > MAX_COUNTS:
            raise ValueError(f"last_run.counts holds at most {MAX_COUNTS} counters")
        for k, v in counts.items():
            if not isinstance(k, str) or not _COUNT_NAME_RE.match(k):
                raise ValueError("a last_run counter is named in lowercase letters and _")
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError("a last_run counter is a count")
        out["counts"] = {k: counts[k] for k in sorted(counts)}
    return out


def build_processor(*, agent: str, set_by: str, updated_at: str, name: Optional[str] = None, enabled: bool = False,
                    every_hours: int = DEFAULT_EVERY_HOURS, scans: Iterable[str] = (),
                    scanned_by: Iterable[str] = (), may_act_for: Iterable[str] = (), push: bool = False,
                    last_run: Optional[dict] = None, history: Iterable[dict] = ()) -> dict:
    """An `inbox_processor` yObj (1.0.0). `name` may be absent (unnamed until the agent names it). `enabled` and
    `push` default to FALSE: `push` is the person's standing instruction (§5), so it is on only when a caller says
    so, and a seeded record (P-E) is disabled. Errors name the field or the rule, never a value."""
    _agent(agent, "agent")
    if not isinstance(set_by, str) or not set_by.strip() or len(set_by) > SET_BY_MAX or any(
            c in set_by for c in "\r\n\t"):
        raise ValueError(f"set_by is required (one line of at most {SET_BY_MAX} characters)")
    if not isinstance(enabled, bool) or not isinstance(push, bool):
        raise ValueError("enabled and push are true or false")
    nick = check_name(name) if name is not None else None
    hist = []
    for h in history or ():
        if not isinstance(h, dict) or set(h) != {"name", "renamed_at"}:
            raise ValueError("a history entry is exactly {name, renamed_at}")
        hist.append({"name": _history_name(h["name"]), "renamed_at": _utc(h["renamed_at"], "renamed_at")})
    doc = {
        "ytype": INBOX_PROCESSOR_YTYPE, "ytype_label": "Inbox processor", "name": "inbox-processor",
        "label": f"inbox processor {nick}" if nick else "inbox processor (unnamed)",
        "description": "this agent's inbox processor", "uuid": processor_uuid(agent), "graph": [],
        "agent": agent, "enabled": enabled, "every_hours": check_every_hours(every_hours),
        "scans": check_wallets(scans, field="scans", agent=agent),
        "scanned_by": check_wallets(scanned_by, field="scanned_by", agent=agent),
        "may_act_for": check_wallets(may_act_for, field="may_act_for", agent=agent),
        "push": push, "set_by": set_by.strip(), "updated_at": _utc(updated_at, "updated_at"),
    }
    if nick is not None:
        doc["processor_name"] = nick
    if last_run is not None:
        doc["last_run"] = check_last_run(last_run)
    if hist:
        doc["history"] = hist
    return doc


def processor_uuid(agent: str) -> str:
    """One processor per agent: uuid5 of the agent's KEY (one key spelled two ways is one processor)."""
    return str(uuid5(_NS, f"inbox_processor:{address_key(_agent(agent, 'agent'))}"))


def renamed(doc: dict, new_name: Any, *, at: str, others: Iterable[Optional[str]] = ()) -> dict:
    """The record under its new name (unique among `others`, the person's other processors' names); the old name,
    if it had one, is kept in `history`. Renaming to the same name changes nothing."""
    nick = check_unique_name(new_name, others)
    old = doc.get("processor_name")
    if old == nick:
        return doc
    when = _utc(at, "at")
    out = {**doc, "processor_name": nick, "label": f"inbox processor {nick}", "updated_at": when}
    if old:
        out["history"] = list(doc.get("history") or ()) + [{"name": old, "renamed_at": when}]
    return out


def read_processor(doc: Any, *, agent: Optional[str] = None) -> Optional[dict]:
    """The record REBUILT through `build_processor` (every field checked), or None when it is not a well-formed
    processor record, or (with `agent`) is another address's. A malformed or foreign record is ignored, never
    trusted."""
    if not isinstance(doc, dict) or doc.get("ytype") != INBOX_PROCESSOR_YTYPE:
        return None
    try:
        out = build_processor(
            agent=doc.get("agent"), set_by=doc.get("set_by"), updated_at=doc.get("updated_at"),
            name=doc.get("processor_name"), enabled=doc.get("enabled"), every_hours=doc.get("every_hours"),
            scans=doc.get("scans") or (), scanned_by=doc.get("scanned_by") or (),
            may_act_for=doc.get("may_act_for") or (), push=doc.get("push"), last_run=doc.get("last_run"),
            history=doc.get("history") or ())
    except (ValueError, TypeError):
        return None
    if agent is not None and (not is_key_address(agent) or address_key(agent) != address_key(out["agent"])):
        return None
    return out


__all__ = ["INBOX_PROCESSOR_YTYPE", "INBOX_PROCESSOR_PATH", "INBOX_PROCESSOR_LOCAL_TYPE", "EVERY_HOURS_MIN",
           "EVERY_HOURS_MAX", "DEFAULT_EVERY_HOURS", "MAX_WALLETS", "MAX_COUNTS", "NicknameError", "check_name",
           "check_unique_name", "check_wallets", "check_every_hours", "check_last_run", "build_processor",
           "processor_uuid", "renamed", "read_processor"]
