"""A project's contracts — `legal/contracts/<slug>.yobj`, the signed copies beside it.

The status machine is closed: draft → sent; sent → signed | draft; signed → countersigned; countersigned →
active; active → expired | terminated; and any non-terminal state → terminated. expired and terminated are
terminal. Each obligation and each missing signature is a `concierge_request` (kind contract) that the review
loop chases; the contract itself only records. The concierge never signs and never forwards a contract to
anyone not on it.
"""
from __future__ import annotations

import copy
from typing import Optional
from uuid import UUID, uuid5

from . import project_folder as pf
from .custodian_memory import parse_instant
from .schema import validate_yobj_strict

CONTRACT_YTYPE = "/ytypes/contract/"

STATUSES = ("draft", "sent", "signed", "countersigned", "active", "expired", "terminated")
TERMINAL = ("expired", "terminated")
TRANSITIONS: dict = {
    "draft": ("sent", "terminated"),
    "sent": ("signed", "draft", "terminated"),
    "signed": ("countersigned", "terminated"),
    "countersigned": ("active", "terminated"),
    "active": ("expired", "terminated"),
    "expired": (),
    "terminated": (),
}

PARTIES = 20
PARTY_CHARS = 200
SUBJECT_CHARS = 200
KEY_DATES = 30
OBLIGATIONS = 50
WHAT_WORDS = 60

_UUID_NS = UUID("e3a8d5f2-71c4-4b06-a9e2-58c1d7b4f630")
_s, _obj = pf._s, pf._obj

CONTRACT_LOCAL_TYPE: dict = pf._doc(
    "contract", "Contract",
    "One contract of a project: who is party to it, what it is about, where it stands on a closed machine, "
    "where the signed copy is, its key dates and who owes what by when. Superseded in place. Book-local.",
    {"project_id": _s("the project", 512),
     "parties": {"type": "array", "maxItems": PARTIES, "items": {"type": "string", "maxLength": PARTY_CHARS}},
     "subject": _s("what it is about", SUBJECT_CHARS),
     "status": {"type": "string", "enum": list(STATUSES)},
     "signed_copy": _s("the path of the signed copy, or empty", 1024),
     "key_dates": {"type": "array", "maxItems": KEY_DATES, "items": _obj(
         {"what": _s("what happens", PARTY_CHARS), "at": _s("YYYY-MM-DD", 10)}, ["what", "at"])},
     "obligations": {"type": "array", "maxItems": OBLIGATIONS, "items": _obj(
         {"who": _s("who owes it", PARTY_CHARS),
          "what": _s(f"what, at most {WHAT_WORDS} words", WHAT_WORDS * pf.CHARS_PER_WORD),
          "due": _s("YYYY-MM-DD or empty", 10)}, ["who", "what", "due"])},
     "created_at": _s("ISO 8601"), "updated_at": _s("ISO 8601")},
    ["project_id", "parties", "subject", "status", "signed_copy", "key_dates", "obligations", "created_at",
     "updated_at"])

LOCAL_TYPES: tuple = (CONTRACT_LOCAL_TYPE,)


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


def contract_path(folder: str, slug: str) -> str:
    return f"{pf.folder_path(folder)}/legal/contracts/{pf.slug(slug, 'the contract slug')}.yobj"


def _rows(values, what: str, keys: tuple, limit: int) -> list:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{what} is a list")
    if len(values) > limit:
        raise ValueError(f"{what} holds at most {limit}")
    return [pf.known_keys(v, keys, f"an item of {what}") for v in values]


def build_contract(*, project_id: str, slug: str, folder: str, parties, subject: str, created_at: str,
                   status: str = "draft", signed_copy: str = "", key_dates=None, obligations=None,
                   updated_at: Optional[str] = None) -> dict:
    """A `contract`. `folder` is the project folder; `signed_copy` must lie inside it."""
    folder = pf.folder_path(folder)
    pid = pf.valid_project_id(project_id)
    s = pf.slug(slug, "the contract slug")
    if not isinstance(parties, (list, tuple)) or not parties:
        raise ValueError("a contract has parties")
    ps = pf.string_list(parties, "parties", max_items=PARTIES, max_chars=PARTY_CHARS)
    copy_path = ""
    if signed_copy not in ("", None):
        copy_path = pf.inside(signed_copy, folder, "the signed copy")
    subj = pf.chars(subject, SUBJECT_CHARS, "subject")
    rec = {**pf._envelope(CONTRACT_YTYPE, "Contract", s, subj, f"a contract of {pid}",
                          str(uuid5(_UUID_NS, f"contract|{pid}|{s}"))),
           "project_id": pid, "parties": ps, "subject": subj, "status": pf.choice(status, STATUSES, "status"),
           "signed_copy": copy_path,
           "key_dates": [{"what": pf.chars(d.get("what"), PARTY_CHARS, "a key date's what"),
                          "at": pf.day(d.get("at"), "a key date's at")}
                         for d in _rows(key_dates, "key_dates", ("what", "at"), KEY_DATES)],
           "obligations": [{"who": pf.chars(o.get("who"), PARTY_CHARS, "an obligation's who"),
                            "what": pf.bounded(o.get("what"), WHAT_WORDS, "an obligation's what"),
                            "due": pf.day(o.get("due", ""), "an obligation's due", required=False)}
                           for o in _rows(obligations, "obligations", ("who", "what", "due"), OBLIGATIONS)],
           "created_at": pf.instant(created_at, "created_at"),
           "updated_at": pf.instant(updated_at or created_at, "updated_at")}
    validate_yobj_strict(rec, load=resolver())
    return rec


def transition(contract: dict, to: str, *, now: str, signed_copy: Optional[str] = None,
               folder: Optional[str] = None) -> dict:
    """`contract` moved to `to`, as a NEW record; an illegal move is refused, naming both states, and so is a
    `now` before its `updated_at`. A signed copy may be recorded on the move (signed / countersigned); it
    names the project `folder` it must lie inside."""
    if not isinstance(contract, dict) or contract.get("ytype") != CONTRACT_YTYPE:
        raise ValueError("transition takes a contract (build_contract)")
    frm = contract.get("status")
    if frm not in TRANSITIONS:
        raise ValueError(f"the contract's status {frm!r} is not a status")
    pf.choice(to, STATUSES, "the new status")
    if to not in TRANSITIONS[frm]:
        raise ValueError(f"a contract does not move from {frm} to {to}"
                         + (f" ({frm} is terminal)" if frm in TERMINAL else ""))
    now = pf.instant(now, "now")
    if contract.get("updated_at") and parse_instant(now) < parse_instant(contract["updated_at"]):
        raise ValueError(f"now ({now}) is before the contract was last updated ({contract['updated_at']})")
    out = copy.deepcopy(contract)
    out["status"], out["updated_at"] = to, now
    if signed_copy is not None:
        if to not in ("signed", "countersigned"):
            raise ValueError(f"a signed copy is recorded on signed | countersigned, not on {to}")
        if folder is None:
            raise ValueError("a signed copy names the project folder it lies inside (folder)")
        out["signed_copy"] = pf.inside(signed_copy, folder, "the signed copy")
    validate_yobj_strict(out, load=resolver())
    return out
