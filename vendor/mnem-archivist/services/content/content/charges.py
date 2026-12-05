"""Charges — what a resident has earned, line by line.

One book-local type, `charge`, filed by the concierge in the SAME book as the compensation agreements (its directory
book for now; the tenant's finance book takes both over once the custodian has created it — the concierge
service names that
book in one place). ONE factory here builds it, and `from_record` re-runs that factory over a stored leaf (digest
equality — as `content.compensation`).

SOURCES (a WALLED vocabulary, x:enum):

    job        a job approved, charged to the author of the APPROVED submission when their ACTIVE agreement is
               model `job` and covers the job's kind; ref = the job id. Quantity by the agreement's `per`: job → 1;
               cue → the cues COUNTED BY THE CONCIERGE SERVICE in the approved submission's `.vtt` bytes in the work book
               (`vtt_cues`; never the counts the resident stated); minute → the subject video's duration as the
               assigner declared it, in minutes ROUNDED UP (61 s → 2). Quantity the concierge service cannot
               establish yet is
               not a charge dropped: the concierge service keeps a durable retry entry.
    milestone  a milestone of a `project` agreement, approved by the custodian or an accounts/admin resident who
               is NOT the payee; ref = the milestone's name.
    expense    a resident's own claim with a receipt (pdf, jpeg, png ≤ 10 MB), under any model whose agreement allows
               expenses, within its monthly_limit; ref = the receipt's content id (`blake3:<hex>` of its bytes). A
               receipt that already backs a non-void expense of the resident is refused.

`pays_by` is copied from the agreement's model when the charge is made (invoice: project, job; payslip: employee,
contractor_term — a payslip resident's expense is a reimbursement line on their next payslip, never an invoice).

MONEY is a decimal STRING, never a float. `quantity` and `rate` are decimal strings (rate as the agreement states it);
`amount` = quantity × rate is COMPUTED BY THE FACTORY, rounded ROUND_HALF_UP to the minor units of the agreement's
currency (SGD: cents), per line, and stored with exactly that many places. A body that states another amount is
refused. A charge is always more than nothing.

ONE charge per source: the charge id is a uuid5 of the source — (job, job id, resident), (milestone, agreement id,
milestone), (expense, resident, the portal's request id) — so a replayed approval or a retried claim finds the
charge already filed and files nothing new.

STATUS open → invoiced → paid | void, a WALLED machine; the state is the FOLDER the leaf is in (no counters, a
transition MOVES the leaf):

    /charges/<status>/<aa>/<bb>/<resident>/<YYYY-MM>/<charge_id>.yobj   the charge (aa, bb: the first two pairs of
                                                                        the resident id's hex; month of its `date`)
    /charges/receipts/<aa>/<bb>/<resident>/<YYYY-MM>/<hex>.<ext>        an expense's receipt bytes, named by their
                                                                        content id, OUTSIDE the state folders so a
                                                                        move never touches them

The resident is the read key: a resident's charges are their own subtree. invoiced and paid are R9's and R10's
moves; R8 makes only open → void — by an `accounts` or `admin` resident who is not the payee, or by the custodian —
with a reason. Totals are derived from the leaves, never stored.
"""
from __future__ import annotations

import copy
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional
from uuid import UUID, uuid5

from . import compensation as _comp
from . import project_folder as pf
from .custodian_memory import parse_instant
from .schema import validate_yobj_strict

CHARGE_YTYPE = "/ytypes/charge/"
FOLDER = "charges"
RECEIPTS = "receipts"

#: the WALLS (x:enum)
SOURCES: tuple = ("milestone", "job", "expense")
STATUSES: tuple = ("open", "invoiced", "paid", "void")
PAYS_BY: tuple = ("invoice", "payslip")
#: from → the states it may move to (closed: anything else is refused)
MACHINE: dict = {"open": ("invoiced", "void"), "invoiced": ("paid", "void"), "paid": (), "void": ()}
#: the receipt types an expense takes, and the bytes each begins with
RECEIPT_TYPES: dict = {"application/pdf": ("pdf", (b"%PDF-",)),
                       "image/jpeg": ("jpg", (b"\xff\xd8\xff",)),
                       "image/png": ("png", (b"\x89PNG\r\n\x1a\n",))}
RECEIPT_MAX = 10 * 1024 * 1024
#: who acts besides a resident: the concierge (job charges) and the custodian (the settings bearer)
SYSTEM = "concierge"
CUSTODIAN = "custodian"

DESCRIPTION_CHARS = 200
REASON_CHARS = 500

_NS = UUID("6f1d2b8e-3c4a-4e5f-9a7b-1c2d3e4f5a6b")
_QTY = re.compile(r"(0|[1-9][0-9]{0,8})(?:\.([0-9]{1,6}))?")
_RATE = re.compile(r"(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,6}))?")
_DIGEST = re.compile(r"blake3:[0-9a-f]{64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")

_s, _obj = pf._s, pf._obj
_BY = _obj({"who": _s("the resident id who acted, `concierge` or `custodian`", 16), "at": _s("ISO 8601"),
            "email": _s("the resident's confirmed address the portal session was opened with", 254),
            "session": _s("sha256 hex of the portal session id (never the id itself)", 64)}, ["who", "at"])

CHARGE_LOCAL_TYPE: dict = pf._doc(
    "charge", "Charge",
    "One line a resident has earned under their compensation agreement: from an approved job, an approved "
    "milestone, or an expense with its receipt. quantity × rate = amount, computed and rounded per line to the "
    "currency's minor units. Its status (open, invoiced, paid, void) is also the folder it is in. Money is decimal "
    "strings. Never carries bank details. Book-local.",
    {"charge_id": _s("uuid — derived from the source, so one source makes one charge", 36),
     "resident": _s("the resident id (res-<12 hex>)", 16),
     "agreement": _obj({"agreement_id": _s("the agreement's id", 36),
                        "path": _s("the agreement leaf's path when the charge was made", 1024),
                        "digest": _s("that leaf's digest", 72)}, ["agreement_id", "path", "digest"]),
     "source": {"type": "string", "x:enum": list(SOURCES), "description": "what the charge is for"},
     "ref": _s("the job id, the milestone's name, or the receipt's content id", 128),
     "description": _s("what it is, in a line", DESCRIPTION_CHARS),
     "quantity": _s("a decimal string, e.g. 1 or 14", 24),
     "rate": _s("a decimal string in the currency, e.g. 1.50", 24),
     "amount": _s("quantity × rate, rounded ROUND_HALF_UP to the currency's minor units — computed", 24),
     "currency": _s("ISO 4217, the agreement's", 3),
     "date": _s("YYYY-MM-DD — when it was earned; its month is the folder", 10),
     "status": {"type": "string", "x:enum": list(STATUSES), "description": "also the folder the leaf is in"},
     "pays_by": {"type": "string", "x:enum": list(PAYS_BY), "description": "from the agreement's model"},
     "receipt": _obj({"cid": _s("blake3:<hex> of the receipt's bytes", 72),
                      "content_type": {"type": "string", "x:enum": list(RECEIPT_TYPES)},
                      "size": {"type": "integer", "minimum": 1, "maximum": RECEIPT_MAX},
                      "path": _s("where the bytes are filed", 1024)}, ["cid", "content_type", "size", "path"]),
     "by": _BY,
     "void": _obj({"by": _s("the accounts or admin resident, or `custodian`, who voided it", 16),
                   "at": _s("ISO 8601"),
                   "reason": _s("why", REASON_CHARS),
                   "email": _s("their confirmed address", 254), "session": _s("sha256 hex of the session id", 64)},
                  ["by", "at", "reason"]),
     "created_at": _s("ISO 8601"),
     "updated_at": _s("ISO 8601")},
    ["charge_id", "resident", "agreement", "source", "ref", "description", "quantity", "rate", "amount", "currency",
     "date", "status", "pays_by", "by", "created_at", "updated_at"])

LOCAL_TYPES: tuple = (CHARGE_LOCAL_TYPE,)


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name

    def load(name: str) -> dict:
        if ytype_name(name) == "charge":
            return CHARGE_LOCAL_TYPE
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


# ---- ids and money --------------------------------------------------------------------------------------------

def job_charge_id(job_id: str, resident: str) -> str:
    return str(uuid5(_NS, f"job:{pf.canonical_uuid(job_id, 'job_id')}:{_comp.check_resident(resident)}"))


def milestone_charge_id(agreement_id: str, milestone: str) -> str:
    return str(uuid5(_NS, f"milestone:{_comp._canonical_uuid(agreement_id)}:{milestone}"))


def expense_charge_id(resident: str, request_id: str) -> str:
    return str(uuid5(_NS, f"expense:{_comp.check_resident(resident)}:{pf.canonical_uuid(request_id, 'request_id')}"))


def _decimal(v: Any, rx: re.Pattern, what: str) -> str:
    if isinstance(v, bool) or not isinstance(v, str) or not rx.fullmatch(v):
        raise ValueError(f"{what} is a non-negative decimal string like '1.50' (never a number), got {v!r}")
    return v


def line_amount(quantity: str, rate: str, currency: str) -> str:
    """quantity × rate, rounded ROUND_HALF_UP to the currency's minor units, as a string with exactly that many
    places. Decimal throughout — a float never touches money."""
    n = _comp.places(currency)
    q = Decimal(_decimal(quantity, _QTY, "quantity")) * Decimal(_decimal(rate, _RATE, "rate"))
    return f"{q.quantize(Decimal(1).scaleb(-n), rounding=ROUND_HALF_UP):.{n}f}"


def minutes(duration_seconds: Any) -> int:
    """A video's duration in whole minutes, ROUNDED UP (60 s → 1, 61 s → 2). Refused: not a positive number."""
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float, Decimal)):
        raise ValueError("the duration is a number of seconds")
    d = Decimal(str(duration_seconds))
    if not d.is_finite() or d <= 0:
        raise ValueError("the duration is a positive number of seconds")
    return int((d / 60).to_integral_value(rounding="ROUND_CEILING"))


def receipt_cid(data: bytes) -> str:
    import blake3
    return "blake3:" + blake3.blake3(data).hexdigest()


_IPFS_CID = re.compile(r"baf[ky][a-z2-7]{20,200}")


def cid_shape(cid: Any) -> Optional[str]:
    """`blake3` for `blake3:<64 hex>`, `ipfs` for an IPFS CIDv1 in base32 (`bafk…` raw, `bafy…` dag-pb — the reading
    room's bookmark profile, `content.ipfs_cid`), else None: a shape no verifier here knows."""
    if isinstance(cid, str) and _DIGEST.fullmatch(cid):
        return "blake3"
    if isinstance(cid, str) and _IPFS_CID.fullmatch(cid):
        return "ipfs"
    return None


def verify_cid(cid: Any, raw: Any) -> bool:
    """Whether `raw` hashes to `cid`, by the CID's own shape: `blake3:<hex>` (`receipt_cid`) or an IPFS CIDv1 under the
    bookmark profile (`ipfs_cid.cid_of_bytes`). A shape neither knows never verifies — the bytes are never counted on
    a CID nobody checked."""
    if not isinstance(raw, (bytes, bytearray)):
        return False
    shape = cid_shape(cid)
    if shape == "blake3":
        return receipt_cid(bytes(raw)) == cid
    if shape == "ipfs":
        from .ipfs_cid import cid_of_bytes
        return cid_of_bytes(bytes(raw)) == cid
    return False


def check_receipt(data: Any, content_type: Any) -> tuple:
    """(cid, extension) for receipt bytes that are a pdf, jpeg or png of at most 10 MB, and are what they say."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("the receipt is the uploaded file's bytes")
    if len(data) > RECEIPT_MAX:
        raise ValueError(f"the receipt is at most {RECEIPT_MAX // (1024 * 1024)} MB")
    if content_type not in RECEIPT_TYPES:
        raise ValueError(f"the receipt is one of {list(RECEIPT_TYPES)}")
    ext, magic = RECEIPT_TYPES[content_type]
    if not any(bytes(data).startswith(m) for m in magic):
        raise ValueError(f"the receipt's bytes are not a {ext}")
    return receipt_cid(bytes(data)), ext


# ---- paths ----------------------------------------------------------------------------------------------------

def check_month(v: Any) -> str:
    if not isinstance(v, str) or not _MONTH.fullmatch(v):
        raise ValueError(f"month is YYYY-MM, got {v!r}")
    return v


def _shard(resident: str) -> str:
    rid = _comp.check_resident(resident)
    return f"{rid[4:6]}/{rid[6:8]}/{rid}"


def resident_folder(status: str, resident: str) -> str:
    """A resident's charges in one state: their own subtree, one `<YYYY-MM>/` bucket per month."""
    return f"/{FOLDER}/{pf.choice(status, STATUSES, 'status')}/{_shard(resident)}"


def charge_path(status: str, date: str, resident: str, charge_id: str) -> str:
    return (f"{resident_folder(status, resident)}/{pf.day(date, 'date')[:7]}/"
            f"{pf.canonical_uuid(charge_id, 'charge_id')}.yobj")


def path_of(rec: dict) -> str:
    """The folder-state path of a record: its status IS the folder it is in."""
    return charge_path(rec["status"], rec["date"], rec["resident"], rec["charge_id"])


def receipt_path(date: str, resident: str, cid: str, ext: str) -> str:
    if not isinstance(cid, str) or not _DIGEST.fullmatch(cid):
        raise ValueError("the receipt's content id is blake3:<hex>")
    return f"/{FOLDER}/{RECEIPTS}/{_shard(resident)}/{pf.day(date, 'date')[:7]}/{cid[len('blake3:'):]}.{ext}"


# ---- the factory ----------------------------------------------------------------------------------------------

def _who(v: Any, what: str) -> str:
    if v in (SYSTEM, CUSTODIAN):
        return v
    return _comp.check_resident(v)


def _by(v: Any) -> dict:
    pf.known_keys(v, ("who", "at", "email", "session"), "by")
    out = {"who": _who(v.get("who"), "by.who"), "at": pf.instant(v.get("at"), "by.at")}
    out.update(_attest(v, out["who"], "by"))
    return out


def _attest(v: dict, who: str, what: str) -> dict:
    out = {}
    if v.get("email") is not None or v.get("session") is not None:
        if not _comp.RESIDENT_ID_RE.fullmatch(who):
            raise ValueError(f"only a resident's act carries the portal's attestation ({what})")
        from .residents_settings import check_email
        out["email"] = check_email(v.get("email"), f"{what}.email")
        s = v.get("session")
        if not isinstance(s, str) or not _HEX64.fullmatch(s):
            raise ValueError(f"{what}.session is sha256 hex of the portal session id")
        out["session"] = s
    return out


def _agreement_ref(v: Any) -> dict:
    pf.known_keys(v, ("agreement_id", "path", "digest"), "agreement")
    path = pf.folder_path(v.get("path"))
    if not path.startswith(f"/{_comp.FOLDER}/") or not path.endswith(".yobj"):
        raise ValueError("agreement.path is the agreement leaf's path")
    dig = v.get("digest")
    if not isinstance(dig, str) or not _DIGEST.fullmatch(dig):
        raise ValueError("agreement.digest is the agreement leaf's digest (blake3:<hex>)")
    return {"agreement_id": _comp._canonical_uuid(v.get("agreement_id")), "path": path, "digest": dig}


def _ref(source: str, v: Any) -> str:
    if source == "job":
        return pf.canonical_uuid(v, "ref (the job id)")
    if source == "expense":
        if not isinstance(v, str) or not _DIGEST.fullmatch(v):
            raise ValueError("ref is the receipt's content id (blake3:<hex>)")
        return v
    return _comp.no_bank_details(pf.chars(v, _comp.NAME_CHARS, "ref (the milestone's name)"), "the milestone")


def _receipt(v: Any, rec: dict) -> dict:
    pf.known_keys(v, ("cid", "content_type", "size", "path"), "receipt")
    ct = pf.choice(v.get("content_type"), tuple(RECEIPT_TYPES), "receipt.content_type")
    out = {"cid": v.get("cid"), "content_type": ct,
           "size": pf.integer(v.get("size"), "receipt.size", lo=1, hi=RECEIPT_MAX),
           "path": receipt_path(rec["date"], rec["resident"], rec["ref"], RECEIPT_TYPES[ct][0])}
    if out["cid"] != rec["ref"]:
        raise ValueError("receipt.cid is the charge's ref")
    if v.get("path") is not None and v.get("path") != out["path"]:
        raise ValueError("receipt.path is where the receipt is filed, beside the charge")
    return out


def _void(v: Any, status: str, updated_at: str, resident: str) -> Optional[dict]:
    if status != "void":
        if v is not None:
            raise ValueError("only a void charge carries `void`")
        return None
    pf.known_keys(v, ("by", "at", "reason", "email", "session"), "void")
    by = CUSTODIAN if v.get("by") == CUSTODIAN else _comp.check_resident(v.get("by"))
    if by == resident:
        raise ValueError("a charge is voided by someone other than the person it pays")
    reason = _comp.no_bank_details(pf.chars(v.get("reason"), REASON_CHARS, "void.reason"), "void.reason")
    at = pf.instant(v.get("at"), "void.at")
    if at != updated_at:
        raise ValueError("a charge is voided at its updated_at")
    return {"by": by, "at": at, "reason": reason, **_attest(v, by, "void")}


def build_charge(*, charge_id: str, resident: str, agreement: Any, source: str, ref: Any, description: Any,
                 quantity: Any, rate: Any, currency: str, date: str, pays_by: str, by: Any, created_at: str,
                 status: str = "open", updated_at: Optional[str] = None, amount: Any = None, receipt: Any = None,
                 void: Any = None) -> dict:
    """The ONE factory: a validated `charge`, or ValueError before anything is staged. `amount`, when given, must
    be the one the factory computes."""
    cid = pf.canonical_uuid(charge_id, "charge_id")
    rid = _comp.check_resident(resident)
    src = _comp._walled(source, SOURCES, "source")
    st = _comp._walled(status, STATUSES, "status")
    cur = _comp.check_currency(currency)
    q = _decimal(quantity, _QTY, "quantity")
    r = _decimal(rate, _RATE, "rate")
    computed = line_amount(q, r, cur)
    if Decimal(computed) <= 0:
        raise ValueError("a charge is more than nothing (quantity × rate rounds to zero)")
    if amount is not None and amount != computed:
        raise ValueError(f"amount is quantity × rate rounded per line ({computed}), not {amount!r}")
    created = pf.instant(created_at, "created_at")
    updated = pf.instant(updated_at or created, "updated_at")
    if parse_instant(updated) < parse_instant(created):
        raise ValueError("updated_at is before created_at")
    rec = {**pf._envelope(CHARGE_YTYPE, "Charge", f"charge-{cid}", f"a {src} charge of {rid}",
                          f"what {rid} earned ({src})", cid),
           "ytype_version": CHARGE_LOCAL_TYPE["$version"],
           "charge_id": cid, "resident": rid, "agreement": _agreement_ref(agreement), "source": src,
           "ref": _ref(src, ref),
           "description": _comp.no_bank_details(pf.chars(description, DESCRIPTION_CHARS, "description"),
                                                "description"),
           "quantity": q, "rate": r, "amount": computed, "currency": cur, "date": pf.day(date, "date"),
           "status": st, "pays_by": _comp._walled(pays_by, PAYS_BY, "pays_by"), "by": _by(by),
           "created_at": created, "updated_at": updated}
    if rec["by"]["at"] != created:
        raise ValueError("by.at is the charge's created_at")
    if src == "milestone" and rec["by"]["who"] == rid:
        raise ValueError("a milestone is approved by someone other than the person it pays")
    if src == "expense":
        if receipt is None:
            raise ValueError("an expense carries its receipt")
        rec["receipt"] = _receipt(receipt, rec)
    elif receipt is not None:
        raise ValueError("only an expense carries a receipt")
    v = _void(void, st, updated, rid)
    if v is not None:
        rec["void"] = v
    validate_yobj_strict(rec, load=resolver(), stamp=False)
    return rec


_BUILD_KEYS = ("charge_id", "resident", "agreement", "source", "ref", "description", "quantity", "rate", "currency",
               "date", "pays_by", "by", "created_at", "status", "updated_at", "amount", "receipt", "void")


def build_from_body(body: dict) -> dict:
    return build_charge(**{k: copy.deepcopy(body.get(k)) for k in _BUILD_KEYS if body.get(k) is not None})


def from_record(rec: Any) -> dict:
    """Re-run the factory over a stored record; ValueError (only) if the factory would not have written it."""
    if not isinstance(rec, dict) or rec.get("ytype") != CHARGE_YTYPE:
        raise ValueError("not a charge record")
    try:
        rebuilt = build_from_body(rec)
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001 — any other shape problem is still "not a valid record"
        raise ValueError(f"the record has a malformed field ({type(e).__name__})") from e
    if _comp.digest(rebuilt) != _comp.digest(rec):
        raise ValueError("the record carries fields or values the factory would not have written")
    return rebuilt


digest = _comp.digest


def transition(rec: dict, to: str, *, at: str, void: Optional[dict] = None) -> dict:
    """`rec` moved along the machine to `to`, as a NEW record — or ValueError. A void carries who and why."""
    c = from_record(rec)
    frm = c["status"]
    _comp._walled(to, STATUSES, "the new status")
    if to not in MACHINE[frm]:
        raise ValueError(f"a charge does not move from {frm} to {to}")
    if parse_instant(pf.instant(at, "at")) < parse_instant(c["updated_at"]):
        raise ValueError("a move is not before the charge's last change")
    body = {**c, "status": to, "updated_at": at}
    body.pop("void", None)
    if to == "void":
        if not isinstance(void, dict):
            raise ValueError("a void says who and why")
        body["void"] = {**void, "at": at}
    return build_from_body(body)


# ---- what a charge is made from -------------------------------------------------------------------------------

def agreement_ref(agreement: dict) -> dict:
    """The agreement a charge rests on: its id, its ACTIVE leaf's path and that record's digest."""
    return {"agreement_id": agreement["agreement_id"], "path": _comp.active_path(agreement["resident"]),
            "digest": _comp.digest(agreement)}


_TIMING = re.compile(r"^\s*(?:\d+:)?\d{2}:\d{2}\.\d{3}\s+-->\s+(?:\d+:)?\d{2}:\d{2}\.\d{3}")


def vtt_cues(data: Any) -> int:
    """The cues in WebVTT bytes, counted the way a player reads them: blocks separated by blank lines; the header
    block, NOTE, STYLE and REGION blocks are not cues; a block with a timing line (`start --> end`, as its first line
    or after a cue identifier) is one cue. ValueError for bytes that are not WebVTT."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("a subtitle file is bytes")
    try:
        text = bytes(data).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("a subtitle file is UTF-8 WebVTT")
    blocks = re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n"))
    if not blocks or not re.match(r"WEBVTT(?:[ \t]|$)", blocks[0]):
        raise ValueError("a subtitle file starts with WEBVTT")
    n = 0
    for block in blocks[1:]:
        lines = [x for x in block.split("\n") if x.strip()]
        if not lines or re.match(r"(?:NOTE|STYLE|REGION)(?:[ \t]|$)", lines[0]):
            continue
        if any(_TIMING.match(x) for x in lines[:2]):
            n += 1
    return n


def job_quantity(agreement: dict, *, cues: Optional[int], duration_seconds: Any) -> tuple:
    """(quantity, None) for a job charge under a `job` agreement, or (None, why not). per job → "1"; per cue → the
    cues the concierge service counted in the approved submission's subtitle bytes (`vtt_cues`), never a count the resident
    stated; per minute → the subject video's duration in minutes, rounded up."""
    per = agreement["rates"]["per"]
    if per == "job":
        return "1", None
    if per == "cue":
        if cues is None:
            return None, "the approved submission's subtitle files could not be read"
        if isinstance(cues, bool) or not isinstance(cues, int) or cues < 1:
            return None, "the approved submission's subtitle files hold no cues"
        return str(cues), None
    if duration_seconds is None:
        return None, "the subject video's duration is not known"
    try:
        return str(minutes(duration_seconds)), None
    except ValueError as e:
        return None, str(e)


def job_charge(job: dict, resident: str, agreement: Optional[dict], *, cues: Optional[int],
               duration_seconds: Any, approved_at: str) -> tuple:
    """(the charge an approved job earns `resident`, None) — or (None, why there is none): no active agreement,
    an agreement of another model, a kind it does not cover, or no quantity."""
    if agreement is None:
        return None, "no active agreement"
    if agreement["model"] != "job":
        return None, f"the agreement is {agreement['model']}, not job"
    if job["kind"] not in agreement["rates"]["kinds"]:
        return None, f"the agreement does not cover {job['kind']}"
    qty, why = job_quantity(agreement, cues=cues, duration_seconds=duration_seconds)
    if qty is None:
        return None, why
    rate = agreement["rates"]["amount"]
    if Decimal(line_amount(qty, rate, agreement["currency"])) <= 0:
        return None, "the rate earns nothing"
    unit = {"job": "job", "cue": "cues", "minute": "minutes"}[agreement["rates"]["per"]]
    return build_charge(charge_id=job_charge_id(job["job_id"], resident), resident=resident,
                        agreement=agreement_ref(agreement), source="job", ref=job["job_id"],
                        description=f"{job['kind'].replace('_', ' ')}, job {job['job_id']} ({qty} {unit})",
                        quantity=qty, rate=rate, currency=agreement["currency"], date=approved_at[:10],
                        pays_by=_comp.pays_by(agreement), by={"who": SYSTEM, "at": approved_at},
                        created_at=approved_at), None


def milestone_charge(agreement: dict, milestone: Any, *, by: dict, now: str) -> dict:
    """The charge an approved milestone of a `project` agreement earns — or ValueError."""
    if agreement["model"] != "project":
        raise ValueError(f"milestone charges are for project agreements, not {agreement['model']}")
    if by.get("who") == agreement["resident"]:
        raise ValueError("a milestone is approved by someone other than the person it pays")
    hit = next((m for m in agreement["rates"]["milestones"] if m["name"] == milestone), None)
    if hit is None:
        raise ValueError("the agreement names no such milestone")
    return build_charge(charge_id=milestone_charge_id(agreement["agreement_id"], hit["name"]),
                        resident=agreement["resident"], agreement=agreement_ref(agreement), source="milestone",
                        ref=hit["name"], description=f"milestone: {hit['name']}", quantity="1", rate=hit["amount"],
                        currency=agreement["currency"], date=now[:10], pays_by=_comp.pays_by(agreement),
                        by={**by, "at": now}, created_at=now)


def expense_charge(agreement: dict, *, request_id: str, amount: Any, description: Any, cid: str,
                   content_type: str, size: int, by: dict, now: str) -> dict:
    """The charge an expense claim makes (its allowance and monthly limit are the filer's check, against the
    month's leaves) — or ValueError."""
    if not agreement["expenses"]["allowed"]:
        raise ValueError("the agreement does not allow expenses")
    value = _comp.amount(amount, agreement["currency"], "amount")
    rid = agreement["resident"]
    cid_ = expense_charge_id(rid, request_id)
    return build_charge(charge_id=cid_, resident=rid, agreement=agreement_ref(agreement), source="expense", ref=cid,
                        description=description, quantity="1", rate=value, currency=agreement["currency"],
                        date=now[:10], pays_by=_comp.pays_by(agreement), by={**by, "at": now}, created_at=now,
                        receipt={"cid": cid, "content_type": content_type, "size": size})


def totals(charges: list) -> dict:
    """{currency: {status: amount}} — derived from the leaves, Decimal, rendered with the currency's places."""
    out: dict = {}
    for c in charges:
        cur = out.setdefault(c["currency"], {})
        cur[c["status"]] = cur.get(c["status"], Decimal(0)) + Decimal(c["amount"])
    return {k: {s: f"{v:.{_comp.places(k)}f}" for s, v in by.items()} for k, by in out.items()}


def view(rec: dict) -> dict:
    """What a reader is given (the portal attestation stays in the stored record for the custodian's audit)."""
    out = copy.deepcopy(rec)
    for k in ("by", "void"):
        if isinstance(out.get(k), dict):
            out[k] = {f: v for f, v in out[k].items() if f not in ("email", "session")}
    return out
