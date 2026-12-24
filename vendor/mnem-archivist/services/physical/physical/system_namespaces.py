"""Where the books the system makes for itself go (NS6; docs/entities-and-namespace-projects-impact.md §2, Q-A1/Q-A2).

Q-A1 (decided 2026-12-05): the custodian's own books (its ledger, request book, custody/inventory book) go in a
`/system` namespace that only the custodian administers; each person's principal and conversation books go under
`/directory`, beside the people directory book; forks, templates and promotions go in the namespace the request
names — and when it names none they are PENDING (`unnamed`), never inherited from the source book. Q-A2: the personal default project of `join_project` (`op-<addr>`) goes under
`/directory`, with that person's principal book.

A NAMESPACE A BOOK ASKS FOR MAY NOT EXIST YET. Every chain founded before NS6 has no `/system` and no `/directory`
until NS5's sweep makes them. Placement must then neither fail the act (a join, a founding) nor claim a placement it
did not make: the book is provisioned unparented exactly as before, and the placement is recorded as PENDING — on
the result, on the book's registration when one is filed (`book_registration.namespace_pending`, 1.5.0), and in a
log line — so the sweep can find it. A chain founded by NS6's founding has both namespaces from its first act.

NO SILENT DEFAULT. A caller that names no namespace (`UNNAMED`) gets a PENDING placement with no namespace named — never
a guessed one. Only the call sites that MEAN a namespace name it: a person's books `/directory`, the custodian's
`/system`, a sudo authority's `ROOT`.

Pure: nothing here writes. `resolve_namespace` reads the ledger and the chain and answers; the placement records
are plain dicts every caller can put in its result.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

SYSTEM_NAMESPACE = "/system"
DIRECTORY_NAMESPACE = "/directory"
#: The book deliberately sits at the root: a sudo authority's books, which are above every namespace the custodian
#: holds. Recorded as such, never as pending.
ROOT = "/"
PLACED, PENDING, AT_ROOT = "placed", "pending", "root"
#: Passed as a book's namespace: none was named, so the book is PENDING with no namespace (the sweep decides). Also
#: what a pending registration records in `namespace_pending` then. Not a path (no leading slash), so never resolved.
UNNAMED = "unnamed"

_LOG = logging.getLogger("mnem.system_namespaces")


def _int_channel(value: Any) -> Optional[int]:
    # the same rule as the toolbox's reads (`_ns_channel`): a non-whole float is unusable, never truncated
    if value is None or isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def resolve_namespace(client: Any, inv: Any, namespace: Any) -> tuple:
    """READS ONLY. `(namespace_channel, None)` when `namespace` is a well-formed path, held by exactly one ACTIVE
    `namespace_registration` in the ledger `inv`, on a chain that supports namespaces and MARKS that channel a
    namespace; else `(None, reason)`. A read that cannot be made is a reason, never "fine"."""
    from .app_registry import validate_namespace_path  # noqa: PLC0415 — pure

    try:
        path = validate_namespace_path(namespace)
    except ValueError as exc:
        return None, f"namespace {namespace!r} is malformed ({exc})"
    if inv is None or not hasattr(inv, "list_namespace_registrations"):
        return None, f"the ledger this hand opened holds no namespace registrations, so {path} cannot be found"
    try:
        held = [n for n in inv.list_namespace_registrations() if str(n.get("path")) == path
                and (n.get("status") or "active") == "active"]
    except Exception as exc:  # noqa: BLE001 — an unreadable ledger is a refusal, never "no such namespace"
        return None, f"could not read the ledger's namespaces ({exc!r})"
    if len(held) != 1:
        return None, (f"namespace {path} is not (uniquely) active in the ledger ({len(held)} registrations) — "
                      f"create it first (create_namespace)")
    ns_ch = _int_channel(held[0].get("channel_id"))
    if ns_ch is None or ns_ch <= 0:
        return None, f"namespace {path}'s registration names no usable channel"
    if client is None or not all(hasattr(client, m) for m in
                                 ("supports_namespaces", "is_namespace", "channel_parent", "set_channel_parent")):
        return None, "this hand has no namespace-capable chain client"
    try:
        if not client.supports_namespaces():
            return None, "the chain does not support namespaces (runtime 108)"
        if not client.is_namespace(ns_ch):
            return None, f"{path} (ch{ns_ch}) is not marked a namespace on chain"
    except Exception as exc:  # noqa: BLE001 — a read that cannot be made never passes for "fine"
        return None, f"could not ask the chain about {path} ({exc!r})"
    return ns_ch, None


def placed(namespace: Optional[str], channel: int) -> dict:
    return {"namespace": namespace, "namespace_channel": int(channel), "placement": PLACED}


def pending(namespace: Optional[str], why: str) -> dict:
    return {"namespace": namespace, "namespace_channel": None, "placement": PENDING, "why": why}


def at_root(why: str = "a sudo authority's book sits above every namespace") -> dict:
    return {"namespace": ROOT, "namespace_channel": None, "placement": AT_ROOT, "why": why}


def pending_marker(placement: Optional[dict]) -> Optional[str]:
    """The value a registration records in `namespace_pending` for a pending placement (the namespace it belongs
    in, or `unnamed`), else None."""
    if not placement or placement.get("placement") != PENDING:
        return None
    return placement.get("namespace") or UNNAMED


def log_pending(placement: dict, *, book_uuid: Any, channel_id: Any, what: str = "book") -> None:
    """The log line NS5's sweep (and an operator reading logs) finds a pending placement by."""
    _LOG.warning("NS6 namespace pending: %s %s (ch%s) belongs in %s — %s; provisioned unparented for NS5's sweep",
                 what, book_uuid, channel_id, placement.get("namespace") or UNNAMED, placement.get("why") or "")


def is_placement_refusal(exc: BaseException) -> bool:
    """A chain refusal of `channel_added_under` that means "this signer may not place there" — answered before any
    channel exists, so falling back to an unparented channel makes exactly one channel. Anything else (a dropped
    socket, a timeout) is not this and must raise: it may have landed."""
    return "CallForbidden" in str(exc)


__all__ = ["SYSTEM_NAMESPACE", "DIRECTORY_NAMESPACE", "ROOT", "PLACED", "PENDING", "AT_ROOT",
           "UNNAMED", "resolve_namespace", "placed", "pending", "at_root", "pending_marker", "log_pending",
           "is_placement_refusal"]


def governs_protected(client: Any, channel: int, protected: Any) -> Optional[int]:
    """The first of the `protected` channels that `channel` stands above in the chain's namespace tree, else None. An
    actant of a namespace governs the seats of every channel below it, so a seat on `/system` is a way to the custodian's
    ledger and request book. A chain without namespaces has no such tree. Any read that fails RAISES: the caller must
    not take it for "nothing below"."""
    supports = getattr(client, "supports_namespaces", None)
    if not callable(supports) or not supports():
        return None
    for below in sorted({int(c) for c in protected if c}):
        if int(channel) in {int(a) for a in client.namespace_ancestors(below)}:
            return below
    return None


def founding_namespace(client: Any, channel: int, open_ledger: Any) -> Optional[str]:
    """The path of the founding namespace (`/system`, `/directory`) that `channel` is, or is a namespace below, else
    None. By NAME, from the custodian's ledger: which books already sit below one is no guide, since a migrated chain
    keeps people's books at the root, and any account may point its principal at any channel. `open_ledger()` is called
    only for a channel the chain marks a namespace. A read that fails RAISES, and so does a namespace the ledger does
    not name: what it is cannot be told."""
    supports = getattr(client, "supports_namespaces", None)
    if not callable(supports) or not supports() or not client.is_namespace(int(channel)):
        return None
    paths = {n.get("path") for n in open_ledger().list_namespace_registrations(include_retired=True)
             if _int_channel(n.get("channel_id")) == int(channel) and str(n.get("path") or "").startswith("/")}
    if not paths:
        raise LookupError(f"channel {channel} is a namespace the ledger does not name")
    return next((path for path in sorted(paths) for root in (SYSTEM_NAMESPACE, DIRECTORY_NAMESPACE)
                 if path == root or path.startswith(root + "/")), None)
