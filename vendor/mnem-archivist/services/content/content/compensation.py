"""Compensation agreements — what a resident is paid, and how.

One book-local type, `compensation_agreement`, filed by the concierge in its directory book (the tenant's finance
book takes these over once the custodian has created it, plan §5 prerequisites). ONE factory here builds it, and
`from_record` re-runs that factory over a stored leaf (digest equality — as `content.residents_settings`).

THE MODELS (a WALLED vocabulary, x:enum — a new model is a code change):

    employee         `rates {period_amount, period: monthly}`         paid by payslip (accounts); never invoices
    contractor_term  `rates {period_amount, period: monthly}`, a term with an end   paid by payslip; never invoices
    project          `rates {milestones: [{name, amount}]}`           invoices (a charge per approved milestone)
    job              `rates {per: job|minute|cue, amount, kinds}`     invoices (a charge per approved job)

`pays_by` (payslip | invoice) is DERIVED from the model and never stored, so it can never disagree with it.

MONEY is a decimal STRING in the agreement's one `currency` (ISO 4217, three upper-case letters), never a float:
a JSON number, an exponent, a sign, a leading zero or more places than the currency has (SGD: 2) is refused, and
a value is stored with exactly the currency's places ("12.5" → "12.50"), so the record's digest is canonical.

TAX (GST-style): `gst_registered`; when registered, the registration number AND the rate (a decimal
string, e.g. "9") are REQUIRED — the rate is never defaulted or hard-coded; when not registered, neither may be
present.

STATUS proposed → active → ended, and the state is the FOLDER the leaf is in (no counters, the leaf moves):

    /agreements/proposed/<YYYY-MM>/<agreement_id>.yobj      a proposal awaiting the custodian (month of proposal)
    /agreements/active/<aa>/<bb>/<resident>.yobj            THE one active agreement of a resident (aa, bb: the
                                                            first two pairs of the resident id's hex)
    /agreements/ended/<YYYY-MM>/<agreement_id>.yobj         ended agreements (month of PROPOSAL, so an agreement id
                                                            and its created_at locate it in every state)
    /agreements/contracts/<aa>/<bb>/<resident>/legal/contracts/<slug>.yobj   the signed contracts they rest on

One active agreement per resident follows from the layout: there is one active path per resident. Activating a
proposal moves the leaf from proposed/ to active/, and the previous active leaf (if any) to ended/, in ONE commit.
An agreement is active only on a `contract` that is `countersigned` or `active` (content.contract), filed under
THAT resident's contracts folder (`contract_folder`) and naming the resident (id or a confirmed email) among its
parties. The digest of the contract's CONTENT (all but status and updated_at, `contract_content_digest`) is pinned
in the agreement at activation (`contract_digest`); while an agreement rests on it, the contract may move along its
machine (countersigned → active) but its content may not change, and a move to expired | terminated ends the
agreement in the same commit (DirectoryBook.file_contract).

APPROVAL. `set_by` records the governance request, who approved it, the proposal's digest it approved and the
settings digest at the time. As with the residents settings, the approval is the WORD of the residents settings
bearer — the custodian's tooling fulfilling a request the custodian approved — and these fields are its attestation,
not a signature the concierge service can verify. A propose and an apply arrive on the same bearer; the
separation between
them is the custodian's approval step, until the custodian console shows approvals itself.

Bank details are NOT in this record, ever (they live in the resident's own book or private folder): free
text that looks like them (an IBAN, a run of 9+ digits, "account no", SWIFT/BIC) is refused (`no_bank_details`).
The filter is advisory, and one gap is inherent: a `+` number is taken for a phone when it is plausible E.164
(`_is_phone`), and the codes whose national numbers run to 11 or 12 digits (China 86, Indonesia 62, Italy 39) let
an 11–12-digit account number written behind them through — `+86 501 1234 5600`, `+6250112345600`,
`+39 501 123 456 01`. Refusing those would refuse real phones (China's mobiles are 11 digits).
"""
from __future__ import annotations

import copy
import json
import re
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from . import contract as _contract
from . import project_folder as pf
from .custodian_memory import parse_instant
from .residents_settings import JOB_KINDS, RESIDENT_ID_RE
from .schema import validate_yobj_strict

AGREEMENT_YTYPE = "/ytypes/compensation_agreement/"
FOLDER = "agreements"
ABSENT = "absent"

#: the WALLS (x:enum)
MODELS: tuple = ("employee", "contractor_term", "project", "job")
STATUSES: tuple = ("proposed", "active", "ended")
PERIODS: tuple = ("monthly",)
JOB_UNITS: tuple = ("job", "minute", "cue")
PAYS_BY: dict = {"employee": "payslip", "contractor_term": "payslip", "project": "invoice", "job": "invoice"}
#: the models whose rate is an amount per period
PERIODIC: tuple = ("employee", "contractor_term")
#: a contract the agreement may rest on, to be (or stay) active
CONTRACT_OK: tuple = ("countersigned", "active")
#: a contract in these states never changes what it says (DirectoryBook.file_contract)
SIGNED_STATES: tuple = ("signed", "countersigned", "active")

#: ISO 4217 minor units that are not 2 (every other currency has 2 — SGD among them)
MINOR_UNITS: dict = {"BIF": 0, "CLP": 0, "DJF": 0, "GNF": 0, "ISK": 0, "JPY": 0, "KMF": 0, "KRW": 0, "PYG": 0,
                     "RWF": 0, "UGX": 0, "VND": 0, "VUV": 0, "XAF": 0, "XOF": 0, "XPF": 0,
                     "BHD": 3, "IQD": 3, "JOD": 3, "KWD": 3, "LYD": 3, "OMR": 3, "TND": 3}

MAX_MILESTONES = 50
MAX_NOTICE_DAYS = 3650
NAME_CHARS = 120
NOTE_CHARS = 500

_CURRENCY = re.compile(r"[A-Z]{3}")
# matched with fullmatch: digits, optional fraction — no sign, no exponent, no leading zero, no spaces
_DECIMAL = re.compile(r"(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,6}))?")
_PERCENT = re.compile(r"(0|[1-9][0-9]{0,2})(?:\.([0-9]{1,2}))?")
_GST_NO = re.compile(r"[A-Z0-9][A-Z0-9-]{4,19}")
_DIGEST = re.compile(r"blake3:[0-9a-f]{64}")
_REQUEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

_s, _obj = pf._s, pf._obj
_AMOUNT = _s("a decimal string in the agreement's currency, e.g. 1200.00 — never a number", 24)

AGREEMENT_LOCAL_TYPE: dict = pf._doc(
    "compensation_agreement", "Compensation agreement",
    "What one resident is paid and how: the model (employee, contractor_term, project, job), the currency, the "
    "rates, the term, the expenses allowed, the tax treatment, the signed contract it rests on, and its status "
    "(proposed, active, ended — also the folder it is in). One active agreement per resident; set only with the "
    "custodian's approval. Money is decimal strings. Never carries bank details. Book-local.",
    {"agreement_id": _s("uuid — stable for the agreement's life", 36),
     "resident": _s("the resident id (res-<12 hex>)", 16),
     "model": {"type": "string", "x:enum": list(MODELS), "description": "how the resident is engaged"},
     "currency": _s("ISO 4217, three upper-case letters", 3),
     "rates": {"type": "object", "additionalProperties": False, "description": "by model", "properties": {
         "period_amount": _AMOUNT,
         "period": {"type": "string", "x:enum": list(PERIODS)},
         "milestones": {"type": "array", "maxItems": MAX_MILESTONES, "items": _obj(
             {"name": _s("the milestone", NAME_CHARS), "amount": _AMOUNT}, ["name", "amount"])},
         "per": {"type": "string", "x:enum": list(JOB_UNITS)},
         "amount": _AMOUNT,
         "kinds": {"type": "array", "items": {"type": "string", "x:enum": list(JOB_KINDS)}}}},
     "term": _obj({"start": _s("YYYY-MM-DD", 10),
                   "end": {"type": ["string", "null"], "description": "YYYY-MM-DD, or null (open-ended)"},
                   "notice_days": {"type": "integer", "minimum": 0, "maximum": MAX_NOTICE_DAYS}},
                  ["start", "end", "notice_days"]),
     "expenses": _obj({"allowed": {"type": "boolean"}, "monthly_limit": _AMOUNT}, ["allowed"]),
     "tax": _obj({"gst_registered": {"type": "boolean"},
                  "gst_registration_no": _s("the supplier's GST registration number", 20),
                  "gst_rate_percent": _s("a decimal string, e.g. 9 — never defaulted", 6),
                  "notes": _s("tax notes", NOTE_CHARS)}, ["gst_registered"]),
     "contract": _s("the lookup path of the signed `contract` record it rests on", 1024),
     "status": {"type": "string", "x:enum": list(STATUSES), "description": "also the folder the leaf is in"},
     "contract_digest": _s("the digest of the contract's content (all but status and updated_at) it was activated "
                           "on", 72),
     "set_by": _obj({"request": _s("the governance request the custodian approved", 128),
                     "approved_by": _s("who approved it", 120),
                     "proposal_digest": _s("the digest of the proposal that was approved", 72),
                     "settings_digest": _s("the residents settings digest when it was applied", 72)},
                    ["request", "approved_by", "proposal_digest", "settings_digest"]),
     "proposed_by": _s("who proposed it", 120),
     "reason": _s("why, in the proposer's words", NOTE_CHARS),
     "end_reason": _s("why it ended", NOTE_CHARS),
     "created_at": _s("ISO 8601 — when it was proposed"),
     "activated_at": _s("ISO 8601"),
     "ended_at": _s("ISO 8601"),
     "updated_at": _s("ISO 8601")},
    ["agreement_id", "resident", "model", "currency", "rates", "term", "expenses", "tax", "contract", "status",
     "created_at", "updated_at"])

LOCAL_TYPES: tuple = (AGREEMENT_LOCAL_TYPE,)


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name

    def load(name: str) -> dict:
        if ytype_name(name) == "compensation_agreement":
            return AGREEMENT_LOCAL_TYPE
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


# ---- the walls ----------------------------------------------------------------------------------------------

def check_resident(v: Any) -> str:
    if not isinstance(v, str) or not RESIDENT_ID_RE.fullmatch(v):
        raise ValueError(f"resident is a resident id (res-<12 hex>), got {v!r}")
    return v


def check_currency(v: Any) -> str:
    if not isinstance(v, str) or not _CURRENCY.fullmatch(v):
        raise ValueError(f"currency is ISO 4217: three upper-case letters (e.g. SGD), got {v!r}")
    return v


def places(currency: str) -> int:
    return MINOR_UNITS.get(check_currency(currency), 2)


def amount(v: Any, currency: str, what: str) -> str:
    """A non-negative decimal STRING with at most the currency's places, stored with exactly that many. A JSON
    number (int or float), an exponent, a sign, a leading zero, spaces — all refused, never coerced."""
    if isinstance(v, bool) or not isinstance(v, str):
        raise ValueError(f"{what} is a decimal string like '1200.00' (never a number), got {type(v).__name__}")
    m = _DECIMAL.fullmatch(v)
    if not m:
        raise ValueError(f"{what} is a non-negative decimal string like '1200.00', got {v!r}")
    n = places(currency)
    if len(m.group(2) or "") > n:
        raise ValueError(f"{what}: {currency} has {n} decimal places, got {v!r}")
    return f"{Decimal(v):.{n}f}"


def rate_percent(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, str) or not _PERCENT.fullmatch(v) or Decimal(v) > 100:
        raise ValueError(f"gst_rate_percent is a decimal string 0–100 with at most 2 places (e.g. '9'), got {v!r}")
    return v


def _keys(d: Any, allowed: tuple, what: str) -> dict:
    if not isinstance(d, dict):
        raise ValueError(f"{what} is an object")
    extra = sorted(set(d) - set(allowed))
    if extra:
        raise ValueError(f"{what} takes {list(allowed)} only (not {extra})")
    return d


def _walled(v: Any, vocab: tuple, what: str) -> str:
    if not isinstance(v, str) or v not in vocab:
        raise ValueError(f"{what}: {v!r} not in {list(vocab)}; a new one is a code change, not a record edit")
    return v


_IDS = re.compile(r"res-[0-9a-f]{12}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|blake3:[0-9a-f]{64}")
# what is NOT bank details, taken out before the checks: ISO dates and instants, Singapore UENs (8–9 digits + a
# letter, or the T/S/R + 2 digits + 2 letters + 4 digits + letter form), and phone numbers written with `+` — a phone
# only when it has 8–15 digits in all (E.164), so `+65 012345678901234` is not waved through as one
_NOT_BANK = re.compile(r"\b\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?|"
                       r"\b(?:\d{8,9}[A-Z]|[TSR]\d{2}[A-Z]{2}\d{4}[A-Z])\b")
_PHONE = re.compile(r"\+\d{1,3}(?:[ -]?\(?\d{1,5}\)?){1,5}")
_IBAN = re.compile(r"\b[A-Z]{2}[0-9]{2}(?:[ ]?[A-Z0-9]){11,30}\b")
# 9+ digits (spaces, dots or dashes between them) left once the above are out: an account number — Singapore's run
# 9 (POSB) to 12 (OCBC) digits
_DIGIT_RUN = re.compile(r"[0-9](?:[ .-]?[0-9]){8,}")


#: country calling codes a phone is accepted under, with the longest national number each takes (E.164). A `+`
#: number under another code is a phone only when written with separators, its code does not start with 0 and its
#: national number is at most 11 digits.
_CC_NATIONAL: dict = {"1": 10, "7": 10, "20": 10, "27": 9, "30": 10, "31": 9, "32": 9, "33": 9, "34": 9, "39": 11,
                      "41": 9, "44": 10, "46": 9, "47": 8, "49": 11, "52": 10, "55": 11, "60": 10, "61": 9, "62": 12,
                      "63": 10, "64": 10, "65": 8, "66": 9, "81": 10, "82": 10, "84": 10, "86": 11, "90": 10,
                      "91": 10, "92": 10, "94": 9, "852": 8, "853": 8, "880": 10, "886": 9, "966": 9, "971": 9,
                      "974": 8}
NATIONAL_MAX = 11
#: digit groupings account numbers are written in (DBS 3-6-1, OCBC 3-6-3, UOB 3-3-3-1, POSB 3-5-1) — never a phone,
#: even behind a `+cc`
_BANK_GROUPS: frozenset = frozenset({(3, 6, 3), (3, 6, 1), (3, 3, 3, 1), (3, 5, 1)})


def _is_phone(s: str) -> bool:
    """Whether `+…` is a plausible E.164 phone number: 8–15 digits in all; a country code that does not start with 0
    (a known one for a number written without separators); a national number no longer than that code takes; no
    unbroken run of 9+ digits after the code once separators are used; and not grouped the way an account number is."""
    digits = "".join(c for c in s if c.isdigit())
    if not 8 <= len(digits) <= 15 or digits[0] == "0":
        return False
    groups = re.findall(r"\d+", s)
    if len(groups) == 1:                                   # compact: the code must be a known one
        cc = next((digits[:k] for k in (3, 2, 1) if digits[:k] in _CC_NATIONAL), None)
        return cc is not None and len(digits) - len(cc) <= _CC_NATIONAL[cc]
    cc, national = groups[0], groups[1:]
    n = sum(len(g) for g in national)
    if len(cc) > 3 or n > _CC_NATIONAL.get(cc, NATIONAL_MAX):
        return False
    if any(len(g) >= 9 for g in national):
        return False
    return tuple(len(g) for g in national) not in _BANK_GROUPS


def _not_a_phone(m: "re.Match") -> str:
    """A phone (`_is_phone`) is taken out before the checks; anything else written behind a `+` stays and is checked
    like any other digits."""
    return " " if _is_phone(m.group(0)) else m.group(0)


_BANK_WORDS = re.compile(r"\b(?:(?:iban|swift|bic|sort[ -]?code|routing[ -]?(?:no|number))\b|"
                         r"(?:a/c|acct|account)[ .:]*(?:(?:no|num|number)\b|#|\d))", re.IGNORECASE)


def no_bank_details(text: Any, what: str) -> Any:
    """Refuse free text that looks like bank details — they never live in these records. Ids the
    records themselves carry (resident ids, uuids, digests) are not digit runs."""
    if not isinstance(text, str):
        return text
    t = _PHONE.sub(_not_a_phone, _NOT_BANK.sub(" ", _IDS.sub(" ", text)))
    if _IBAN.search(t) or _DIGIT_RUN.search(t) or _BANK_WORDS.search(t):
        raise ValueError(f"{what} looks like it carries bank details (an IBAN, an account number, SWIFT/BIC); "
                         "bank details never live in these records")
    return text


def _rates(model: str, v: Any, currency: str) -> dict:
    if model in PERIODIC:
        r = _keys(v, ("period_amount", "period"), f"rates of a {model}")
        return {"period_amount": amount(r.get("period_amount"), currency, "rates.period_amount"),
                "period": _walled(r.get("period"), PERIODS, "rates.period")}
    if model == "project":
        r = _keys(v, ("milestones",), "rates of a project")
        ms = r.get("milestones")
        if not isinstance(ms, list) or not ms or len(ms) > MAX_MILESTONES:
            raise ValueError(f"rates.milestones is a list of 1–{MAX_MILESTONES} {{name, amount}}")
        out = []
        for m in ms:
            m = _keys(m, ("name", "amount"), "a milestone")
            out.append({"name": no_bank_details(pf.chars(m.get("name"), NAME_CHARS, "a milestone's name"),
                                                "a milestone's name"),
                        "amount": amount(m.get("amount"), currency, "a milestone's amount")})
        if len({m["name"] for m in out}) != len(out):
            raise ValueError("rates.milestones repeats a name")
        return {"milestones": out}
    r = _keys(v, ("per", "amount", "kinds"), "rates of a job")
    kinds = r.get("kinds")
    if not isinstance(kinds, list) or not kinds:
        raise ValueError(f"rates.kinds is a non-empty list of {list(JOB_KINDS)}")
    got = [_walled(k, JOB_KINDS, "rates.kinds") for k in kinds]
    if len(set(got)) != len(got):
        raise ValueError("rates.kinds repeats a kind")
    return {"per": _walled(r.get("per"), JOB_UNITS, "rates.per"),
            "amount": amount(r.get("amount"), currency, "rates.amount"),
            "kinds": sorted(got, key=JOB_KINDS.index)}


def _term(model: str, v: Any) -> dict:
    t = _keys(v, ("start", "end", "notice_days"), "term")
    start = pf.day(t.get("start"), "term.start")
    end = t.get("end")
    if end is not None:
        end = pf.day(end, "term.end")
        if end < start:
            raise ValueError("term.end is before term.start")
    elif model == "contractor_term":
        raise ValueError("a contractor_term agreement has a term.end")
    return {"start": start, "end": end,
            "notice_days": pf.integer(t.get("notice_days"), "term.notice_days", lo=0, hi=MAX_NOTICE_DAYS)}


def _expenses(v: Any, currency: str) -> dict:
    e = _keys(v, ("allowed", "monthly_limit"), "expenses")
    allowed = e.get("allowed")
    if not isinstance(allowed, bool):
        raise ValueError("expenses.allowed is true or false")
    out = {"allowed": allowed}
    if e.get("monthly_limit") is not None:
        if not allowed:
            raise ValueError("expenses.monthly_limit only when expenses are allowed")
        out["monthly_limit"] = amount(e["monthly_limit"], currency, "expenses.monthly_limit")
    return out


def _tax(v: Any) -> dict:
    t = _keys(v, ("gst_registered", "gst_registration_no", "gst_rate_percent", "notes"), "tax")
    reg = t.get("gst_registered")
    if not isinstance(reg, bool):
        raise ValueError("tax.gst_registered is true or false")
    out: dict = {"gst_registered": reg}
    no, rate = t.get("gst_registration_no"), t.get("gst_rate_percent")
    if reg:
        if no is None or rate is None:
            raise ValueError("a GST-registered supplier's agreement carries gst_registration_no AND "
                             "gst_rate_percent (the rate is never defaulted)")
        if not isinstance(no, str) or not _GST_NO.fullmatch(no):
            raise ValueError(f"tax.gst_registration_no is 5–20 upper-case letters, digits or '-', got {no!r}")
        out["gst_registration_no"], out["gst_rate_percent"] = no, rate_percent(rate)
    elif no is not None or rate is not None:
        raise ValueError("an agreement that is not GST-registered carries no GST registration number or rate")
    if t.get("notes") not in (None, ""):
        out["notes"] = no_bank_details(pf.chars(t["notes"], NOTE_CHARS, "tax.notes"), "tax.notes")
    return out


def contract_folder(resident: str) -> str:
    """Where the concierge files the signed contracts of a resident's agreements (content.contract adds
    `legal/contracts/<slug>.yobj`): sharded by the resident id like the active path, bounded per resident."""
    rid = check_resident(resident)
    return f"/{FOLDER}/contracts/{rid[4:6]}/{rid[6:8]}/{rid}"


def resident_of_contract(path: str) -> Optional[str]:
    """The resident whose contracts folder holds `path`, or None."""
    m = re.fullmatch(r"/agreements/contracts/[0-9a-f]{2}/[0-9a-f]{2}/(res-[0-9a-f]{12})/legal/contracts/[^/]+\.yobj",
                     path or "")
    return m.group(1) if m and contract_folder(m.group(1)) + "/" in path else None


def check_contract_path(v: Any) -> str:
    """The lookup path of a `contract` leaf: `<folder>/legal/contracts/<slug>.yobj` (content.contract)."""
    p = pf.folder_path(v)
    m = re.fullmatch(r"(/.+)?/legal/contracts/([^/]+)\.yobj", p)
    if not m:
        raise ValueError(f"contract is the path of a contract leaf (…/legal/contracts/<slug>.yobj), got {v!r}")
    pf.slug(m.group(2), "the contract slug")
    return p


def contract_content_digest(rec: dict) -> str:
    """The digest of a contract's CONTENT — everything but its `status` and `updated_at` — which an agreement pins
    at activation: the contract may move along its machine, but never change what it says under the agreement."""
    return digest({k: v for k, v in rec.items() if k not in ("status", "updated_at", "ytype_version")})


def contract_names(rec: Any, resident: str, emails: Any = ()) -> Optional[str]:
    """None when `rec` is a valid `contract` naming `resident` (its id, or one of its confirmed `emails`) among its
    parties; otherwise why not."""
    if not isinstance(rec, dict) or rec.get("ytype") != _contract.CONTRACT_YTYPE:
        return "the contract path does not hold a contract record"
    try:
        validate_yobj_strict(copy.deepcopy(rec), load=_contract.resolver(), stamp=False)
    except Exception as e:  # noqa: BLE001 — any malformation is "not a contract"
        return f"the contract record is malformed ({type(e).__name__})"
    names = {resident} | {str(e).strip().lower() for e in emails or ()}
    if not any(isinstance(p, str) and (p in names or p.strip().lower() in names) for p in rec.get("parties") or []):
        return "the contract does not name the resident (their id or a confirmed email) among its parties"
    return None


def contract_allows(rec: Any, resident: str, emails: Any = ()) -> Optional[str]:
    """None when `rec` is a contract naming the resident that an agreement may be active on (countersigned or
    active); otherwise why not."""
    why = contract_names(rec, resident, emails)
    if why:
        return why
    if rec.get("status") not in CONTRACT_OK:
        return f"the contract is {rec.get('status')!r}; an agreement rests on a countersigned or active contract"
    return None


def _set_by(v: Any) -> dict:
    s = _keys(v, ("request", "approved_by", "proposal_digest", "settings_digest"), "set_by")
    req = s.get("request")
    if not isinstance(req, str) or not _REQUEST.fullmatch(req):
        raise ValueError("set_by.request is the approved governance request's id")
    dig = s.get("settings_digest")
    if not isinstance(dig, str) or not (dig == ABSENT or _DIGEST.fullmatch(dig)):
        raise ValueError("set_by.settings_digest is the residents settings digest (blake3:<hex>) or 'absent'")
    pd = s.get("proposal_digest")
    if not isinstance(pd, str) or not _DIGEST.fullmatch(pd):
        raise ValueError("set_by.proposal_digest is the approved proposal's digest (blake3:<hex>)")
    return {"request": req, "approved_by": no_bank_details(pf.chars(s.get("approved_by"), 120, "set_by.approved_by"),
                                                           "set_by.approved_by"),
            "proposal_digest": pd, "settings_digest": dig}


def _canonical_uuid(v: Any) -> str:
    if not isinstance(v, str):
        raise ValueError("agreement_id is a uuid")
    try:
        u = UUID(v)
    except ValueError:
        raise ValueError(f"agreement_id is a uuid, got {v!r}")
    if str(u) != v:
        raise ValueError("agreement_id is a canonical (lower-case, hyphenated) uuid")
    return v


def build_agreement(*, agreement_id: str, resident: str, model: str, currency: str, rates: Any, term: Any,
                    expenses: Any, tax: Any, contract: str, created_at: str, status: str = "proposed",
                    updated_at: Optional[str] = None, set_by: Any = None, proposed_by: Optional[str] = None,
                    reason: Optional[str] = None, activated_at: Optional[str] = None,
                    ended_at: Optional[str] = None, contract_digest: Optional[str] = None,
                    end_reason: Optional[str] = None) -> dict:
    """The ONE factory: a validated `compensation_agreement`, or ValueError before anything is staged."""
    aid = _canonical_uuid(agreement_id)
    rid = check_resident(resident)
    m = _walled(model, MODELS, "model")
    cur = check_currency(currency)
    st = _walled(status, STATUSES, "status")
    created = pf.instant(created_at, "created_at")
    updated = pf.instant(updated_at or created, "updated_at")
    if parse_instant(updated) < parse_instant(created):
        raise ValueError("updated_at is before created_at")
    rec = {**pf._envelope(AGREEMENT_YTYPE, "Compensation agreement", f"agreement-{aid}",
                          f"the compensation agreement of {rid}", f"how {rid} is paid ({m})", aid),
           "ytype_version": "1.0.0",
           "agreement_id": aid, "resident": rid, "model": m, "currency": cur, "rates": _rates(m, rates, cur),
           "term": _term(m, term), "expenses": _expenses(expenses, cur), "tax": _tax(tax),
           "contract": check_contract_path(contract), "status": st, "created_at": created, "updated_at": updated}
    if not rec["contract"].startswith(contract_folder(rid) + "/legal/contracts/"):
        raise ValueError(f"contract lies in the resident's own contracts folder "
                         f"({contract_folder(rid)}/legal/contracts/)")
    if st == "proposed":
        if set_by is not None or activated_at or ended_at or contract_digest:
            raise ValueError("a proposal carries no approval (set_by), contract_digest, activated_at or ended_at")
    else:
        if not isinstance(contract_digest, str) or not _DIGEST.fullmatch(contract_digest):
            raise ValueError("an approved agreement pins the contract it rests on (contract_digest)")
        rec["contract_digest"] = contract_digest
        rec["set_by"] = _set_by(set_by)
        rec["activated_at"] = pf.instant(activated_at, "activated_at")
        if parse_instant(rec["activated_at"]) < parse_instant(created):
            raise ValueError("activated_at is before created_at")
        if st == "ended":
            rec["ended_at"] = pf.instant(ended_at, "ended_at")
            if parse_instant(rec["ended_at"]) < parse_instant(rec["activated_at"]):
                raise ValueError("ended_at is before activated_at")
        elif ended_at:
            raise ValueError("only an ended agreement carries ended_at")
    if end_reason not in (None, "") and st != "ended":
        raise ValueError("only an ended agreement carries end_reason")
    for key, v in (("proposed_by", proposed_by), ("reason", reason), ("end_reason", end_reason)):
        if v not in (None, ""):
            rec[key] = no_bank_details(pf.chars(v, 120 if key == "proposed_by" else NOTE_CHARS, key), key)
    validate_yobj_strict(rec, load=resolver(), stamp=False)
    return rec


_BUILD_KEYS = ("agreement_id", "resident", "model", "currency", "rates", "term", "expenses", "tax", "contract",
               "created_at", "status", "updated_at", "set_by", "proposed_by", "reason", "activated_at", "ended_at",
               "contract_digest", "end_reason")
#: what a proposer supplies (the concierge service's POST body): never a status, an approval or the lifecycle
#: instants
PROPOSAL_KEYS = ("resident", "model", "currency", "rates", "term", "expenses", "tax", "contract", "proposed_by",
                 "reason")


def build_from_body(body: dict) -> dict:
    return build_agreement(**{k: body.get(k) for k in _BUILD_KEYS if body.get(k) is not None})


def from_record(rec: Any) -> dict:
    """Re-run the factory over a stored record; ValueError (only) if the factory would not have written it."""
    if not isinstance(rec, dict) or rec.get("ytype") != AGREEMENT_YTYPE:
        raise ValueError("not a compensation_agreement record")
    try:
        rebuilt = build_from_body(rec)
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001 — any other shape problem is still "not a valid record"
        raise ValueError(f"the record has a malformed field ({type(e).__name__})") from e
    if digest(rebuilt) != digest(rec):
        raise ValueError("the record carries fields or values the factory would not have written")
    return rebuilt


def digest(rec: Optional[dict]) -> str:
    """The compare-and-set token: `blake3:<hex>` of the record's canonical JSON, or `absent`."""
    if rec is None:
        return ABSENT
    import blake3
    canon = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "blake3:" + blake3.blake3(canon).hexdigest()


def raw_digest(raw: Optional[bytes]) -> str:
    """The CAS token of a stored leaf's bytes: its record's digest, or of the bytes when they are not a JSON object
    (so an approved write can still replace a malformed leaf)."""
    if raw is None:
        return ABSENT
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        obj = None
    if isinstance(obj, dict):
        return digest(obj)
    import blake3
    return "blake3:" + blake3.blake3(raw).hexdigest()


def pays_by(rec: dict) -> str:
    """payslip (employee, contractor_term) or invoice (project, job) — derived, never stored."""
    return PAYS_BY[rec["model"]]


def view(rec: dict) -> dict:
    """What a reader is given: the record and the derived `pays_by`."""
    return {**rec, "pays_by": pays_by(rec)}


# ---- the lifecycle ------------------------------------------------------------------------------------------

def proposal_of(rec: dict) -> dict:
    """The proposal an agreement in any state was made from (its terms, id and created_at) — what makes a retried
    propose recognisable after the leaf has moved on."""
    r = from_record(rec)
    return build_from_body({k: r.get(k) for k in PROPOSAL_KEYS + ("agreement_id", "created_at")})


def activate(proposal: dict, *, set_by: dict, contract_digest: str, now: str) -> dict:
    """proposed → active, as a NEW record carrying the custodian's approval. Whether the contract allows it, and
    the compare-and-set on the resident's active leaf, are the filer's (DirectoryBook.activate_agreement)."""
    p = from_record(proposal)
    if p["status"] != "proposed":
        raise ValueError(f"only a proposal is activated, not a {p['status']} agreement")
    return build_from_body({**p, "status": "active", "set_by": set_by, "contract_digest": contract_digest,
                            "activated_at": now, "updated_at": now})


def end(active: dict, *, now: str, reason: Optional[str] = None) -> dict:
    """active → ended, as a NEW record."""
    a = from_record(active)
    if a["status"] != "active":
        raise ValueError(f"only an active agreement ends, not a {a['status']} one")
    body = {**a, "status": "ended", "ended_at": now, "updated_at": now}
    if reason:
        body["end_reason"] = reason
    return build_from_body(body)


# ---- paths --------------------------------------------------------------------------------------------------

def proposed_path(rec: dict) -> str:
    return f"/{FOLDER}/proposed/{rec['created_at'][:7]}/{_canonical_uuid(rec['agreement_id'])}.yobj"


def active_path(resident: str) -> str:
    rid = check_resident(resident)
    return f"/{FOLDER}/active/{rid[4:6]}/{rid[6:8]}/{rid}.yobj"


def ended_path(rec: dict) -> str:
    """By the month it was PROPOSED (as proposed_path): an id and its created_at find it in every state."""
    return f"/{FOLDER}/ended/{rec['created_at'][:7]}/{_canonical_uuid(rec['agreement_id'])}.yobj"


def path_of(rec: dict) -> str:
    """The folder-state path of a record: its status IS the folder it is in."""
    return {"proposed": proposed_path, "ended": ended_path}.get(
        rec["status"], lambda r: active_path(r["resident"]))(rec)
