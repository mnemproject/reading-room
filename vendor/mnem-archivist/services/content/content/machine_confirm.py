"""The confirmation that lets a `machine_of` invite seat anyone (docs/actants-and-invites-design.md §7.3, PR B).

A `machine_of` invite (a self-invite, or the custodian's "Add a machine") is a door for ONE MORE MACHINE of an
existing person. The link alone seats nobody: the seat (`join_accept`, and `apply_invite_grants` again before any
grant) refuses unless a VALID CONFIRMATION names the joining address. That is the second factor against a leaked or
forwarded link, and it lives in the seat code, so the hand-approved path and any later rule share it, and a leaked
link cannot be hand-approved into a seat. (It is not a second factor against someone holding one of the person's
machines: they can sign. §7.5.)

A confirmation is `{invite_id, address, confirmer, signature}`:

* `address` is the joining address (the card shows its first 8 and last 4; the creator checks them against what the
  new machine displays);
* `confirmer` is another address of the same person: ACTIVE in their identity, on a machine whose record READS AS AN
  INTERACTIVE WORKSTATION (`content.machine_seat.is_interactive_address`: an unticked, headless, retired or unknown
  machine never confirms), and never the joining address itself;
* `signature` is the confirmer's sr25519 signature over `confirm_machine_message(...)`: the domain, the archive
  (genesis and deployment), the invite id, the person (`machine_of`) and the joining address. A confirmation for
  another invite, another archive, another person or another address does not verify.

PR B reads the confirmation from the seat's params (`params.machine_confirmation`, which the approval card carries).
PR C adds the `confirm_machine` request the creator's room files; it carries this same object, signed this same way.

PURE: the directory records, the identity document and the verifier are handed in."""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable, Optional

from mnem_core import directory_machine as dm

from . import machine_seat

CONFIRM_DOMAIN = b"mnem/confirm_machine/v1\n"
CONFIRMATION_KEYS = ("invite_id", "address", "confirmer", "signature")
_SIGNATURE_RE = re.compile(r"^(?:0x)?[0-9a-f]{128}\Z")

#: `(ss58_address, message, signature_hex) -> bool`.
Verifier = Callable[[str, bytes, str], bool]


def confirm_machine_message(*, genesis: str, deployment: str, invite_id: str, machine_of: str, address: str) -> bytes:
    """The exact bytes a confirmer signs: the domain line, then canonical JSON of the five fields."""
    body = {"genesis": genesis, "deployment": deployment, "invite_id": invite_id, "machine_of": machine_of,
            "address": address}
    return CONFIRM_DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def check_confirmation(obj: Any) -> dict:
    """A confirmation REBUILT from `obj` with exactly its four fields, each checked; ValueError naming the field."""
    if not isinstance(obj, dict) or set(obj) != set(CONFIRMATION_KEYS):
        raise ValueError(f"a machine confirmation is exactly {list(CONFIRMATION_KEYS)}")
    for k in ("invite_id", "address", "confirmer"):
        if not isinstance(obj.get(k), str) or not obj[k]:
            raise ValueError(f"the confirmation's {k} is missing")
    for k in ("address", "confirmer"):
        if not dm.is_canonical_address(obj[k]):
            raise ValueError(f"the confirmation's {k} is not a prefix-42 address")
    if not isinstance(obj.get("signature"), str) or not _SIGNATURE_RE.match(obj["signature"]):
        raise ValueError("the confirmation's signature is not a 64-byte hex signature")
    return {k: obj[k] for k in CONFIRMATION_KEYS}


def confirmation_view(conf: Optional[dict]) -> Optional[dict]:
    """What the approval card and the preview digest carry: who confirmed which address for which invite (the
    signature is checked, never shown)."""
    if not isinstance(conf, dict):
        return None
    return {k: conf.get(k) for k in ("invite_id", "address", "confirmer")}


def confirmation_refusal(conf: Any, *, invite: dict, joiner: str, identity: Optional[dict],
                         records: Iterable[dict], verify: Optional[Verifier]) -> Optional[str]:
    """None when `conf` is a valid confirmation of `joiner` for the `machine_of` invite `invite`, else why not.
    `identity` is the identity document of the person `invite.machine_of` names (None: the directory does not know
    them); `records` the directory's machine records (`directory_records`, both path families, merged). FAILS
    CLOSED: no verifier, an unreadable field, or anything not proven refuses."""
    handle = invite.get("machine_of")
    if not handle:
        return None                                   # not a machine_of invite: this check is not its
    if conf is None:
        return ("this invite is for one more machine of an existing person, and nobody has confirmed this address: "
                "it seats nobody until one of the person's other interactive machines confirms exactly this "
                "address (confirm_machine); nothing was written")
    try:
        c = check_confirmation(conf)
    except ValueError as exc:
        return f"the machine confirmation is not well formed ({exc}); nothing was written"
    if c["invite_id"] != invite.get("invite_id"):
        return (f"the confirmation is for invite {c['invite_id']}, not {invite.get('invite_id')}; nothing was "
                f"written")
    if not dm.same_address(c["address"], joiner):
        return (f"the confirmation names {c['address']}, not the joining address {joiner}: a different address "
                f"than the one confirmed is refused; nothing was written")
    if dm.same_address(c["confirmer"], joiner):
        return "a machine cannot confirm itself: the confirmer is the joining address; nothing was written"
    if identity is None:
        return f"the invite's person {handle} is not in the directory; nothing was written"
    if identity.get("status", "active") != "active":
        return f"the invite's person {handle} is {identity.get('status')}; nothing was written"
    rows = [a for a in identity.get("addresses") or () if isinstance(a, dict)]
    if not any(dm.same_address(a.get("address"), c["confirmer"]) and a.get("status") == "active" for a in rows):
        return (f"the confirmer {c['confirmer']} is not an active address of {handle}; only the person's own "
                f"machines confirm; nothing was written")
    if not machine_seat.is_interactive_address(list(records or ()), c["confirmer"]):
        return (f"the confirmer {c['confirmer']} is not on an interactive workstation of {handle} (an unticked, "
                f"headless, retired or unrecorded machine never confirms); nothing was written")
    if verify is None:
        return "no signature verifier: the confirmation cannot be checked; nothing was written"
    msg = confirm_machine_message(genesis=invite.get("genesis"), deployment=invite.get("deployment"),
                                  invite_id=c["invite_id"], machine_of=handle, address=c["address"])
    try:
        ok = bool(verify(c["confirmer"], msg, c["signature"]))
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return "the confirmation's signature does not verify for its confirmer; nothing was written"
    return None


__all__ = ["CONFIRM_DOMAIN", "CONFIRMATION_KEYS", "confirm_machine_message", "check_confirmation",
           "confirmation_view", "confirmation_refusal"]
