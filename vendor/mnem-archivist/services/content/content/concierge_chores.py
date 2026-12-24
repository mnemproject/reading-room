"""The concierge's chores as a record — one `concierge_chores` yObj per tenant, in the directory databook.

The hourly run reads it first (through the concierge service's `GET /tenant`). The custodian changes it
from the console, through the concierge service's `POST /chores`. It says WHETHER each chore runs,
with which narrowing settings, and the tenant's timing. It never says HOW: that is the concierge
skill's.

Walls, all enforced HERE at build time, so nothing invalid is ever staged:
- the chore ids are a closed list the skill owns (`CHORE_IDS`), each at most once;
- settings only narrow: only `ALLOWED_SETTINGS[id]` keys, and each is checked by its own rule;
- the schedule is a real IANA zone and an hour from 0 to 23, the same checks the concierge service makes at boot.

The compare-and-set token is `digest()`, a pure function of the record. It is not the leaf kuri: sealing draws a
fresh nonce, so a kuri changes on every seal and can't be read back from plaintext.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .schema import validate_yobj_strict

CHORES_YTYPE = "/ytypes/concierge_chores/"
CHORES_PATH = "/.memory/custodian/chores.yobj"
ABSENT = "absent"                                   # the `if_digest` that means "no record yet"

#: The chores a record may switch, in run order. The mail dispatcher is NOT here: it is the concierge itself.
CHORE_IDS: tuple = ("morning", "imports", "survey_refresh", "video_subtitles", "press_alerts")

#: Off until a record turns them on: they need settings only the custodian can give. Every other chore is on unless a
#: record turns it off.
DEFAULT_OFF = frozenset({"press_alerts"})

#: The settings each chore accepts. Anything else is refused: settings only narrow.
ALLOWED_SETTINGS: dict = {"video_subtitles": ("languages",), "press_alerts": ("subjects",)}

REQUIRED_LANGUAGES = ("spoken", "en")               # the custodian's standard (SKILL.md, "Video subtitles")
# matched with fullmatch, never `$` (which also matches before a trailing newline — the gate's finding 4)
_LANG = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")
MAX_LANGUAGES = 20
MAX_SUBJECTS, MAX_SUBJECT_WORDS, SUBJECT_TEXT_MAX = 20, 20, 100
_UUID_NS = UUID("0c5a6a51-7d3e-4f0b-9a7e-2f8c1d6b3e90")
_TEXT_MAX = 500


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


CHORES_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.1.0", "$role": "type-definition",
    "name": "concierge_chores", "label": "Concierge chores",
    "description": "Which of the concierge's chores run, with which narrowing settings, and the tenant's timing. "
                   "One per tenant; read by every run; changed only by a governance request the custodian "
                   "approves. It says whether, never how. Book-local.",
    "kind": "concrete", "final": False, "singleton": True, "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object", "required": ["template", "schedule", "chores", "updated_at"], "properties": {
        "template": _s("the routine prompt template the runs are expected to carry (e.g. v1)"),
        "schedule": {"type": "object", "additionalProperties": False, "required": ["timezone", "morning_hour"],
                     "properties": {"timezone": _s("IANA time zone of the tenant's day"),
                                    "morning_hour": {"type": "integer", "minimum": 0, "maximum": 23,
                                                     "description": "local hour from which the morning chapter is due"}}},
        "chores": {"type": "array", "description": "one row per chore id, at most once each",
                   "items": {"type": "object", "additionalProperties": False, "required": ["id", "enabled"],
                             "properties": {"id": {"type": "string", "x:enum": list(CHORE_IDS)},
                                            "enabled": {"type": "boolean"},
                                            "settings": {"type": "object"}}}},
        "updated_by": _s("who proposed this version"),
        "approved_by": _s("who approved it (the governance request's approver)"),
        "request": _s("the governance request that carried it"),
        "updated_at": _s("ISO 8601"),
        "reason": _s("why it changed, in the proposer's words")}}}

LOCAL_TYPES: tuple = (CHORES_LOCAL_TYPE,)


def resolver(fallback=None):
    from .schema import _load as _load_global, ytype_name

    def load(name: str) -> dict:
        if ytype_name(name) == "concierge_chores":
            return CHORES_LOCAL_TYPE
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


def check_schedule(tz: Any, hour: Any) -> tuple:
    """(zone name, hour) or ValueError. The same checks the concierge service makes at boot."""
    if not isinstance(tz, str) or not tz:
        raise ValueError("the schedule's timezone is an IANA zone name")
    if tz != "UTC":
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"the schedule's timezone is not one: {tz!r}") from e
    if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ValueError("the schedule's morning hour is an integer 0–23")
    return tz, hour


def zone_of(tz: str):
    return timezone.utc if tz == "UTC" else ZoneInfo(tz)


def _check_settings(cid: str, settings: Any) -> dict:
    if settings is None:
        return {}
    if not isinstance(settings, dict):
        raise ValueError(f"{cid}: settings is an object")
    allowed = ALLOWED_SETTINGS.get(cid, ())
    extra = sorted(set(settings) - set(allowed))
    if extra:
        raise ValueError(f"{cid}: setting(s) {extra} are not ones this chore takes "
                         f"(it takes {list(allowed) or 'none'}); settings only narrow, and widening them is a skill change")
    out = {}
    if "languages" in settings:
        langs = settings["languages"]
        if not isinstance(langs, list) or not all(isinstance(x, str) for x in langs):
            raise ValueError(f"{cid}: languages is a list of BCP-47 tags (and 'spoken')")
        if len(langs) > MAX_LANGUAGES:
            raise ValueError(f"{cid}: at most {MAX_LANGUAGES} languages")
        if len(set(langs)) != len(langs):
            raise ValueError(f"{cid}: languages repeats a tag")
        for x in langs:
            if x != "spoken" and not _LANG.fullmatch(x):
                raise ValueError(f"{cid}: {x!r} is not a BCP-47 tag")
        missing = [x for x in REQUIRED_LANGUAGES if x not in langs]
        if missing:
            raise ValueError(f"{cid}: languages must keep {list(REQUIRED_LANGUAGES)} (missing {missing}) — "
                             "every kept recording has its spoken language and English")
        out["languages"] = list(langs)
    if "subjects" in settings:
        out["subjects"] = _check_subjects(cid, settings["subjects"])
    return out


def _check_subjects(cid: str, subjects: Any) -> list:
    """What the press alerts are about: `[{name, spellings?, signs?, common?}]`. A `common` name is one other people
    share, so it needs `signs` (words that tell it by). Each text is as it will be matched: nothing is trimmed here."""
    def words(row: dict, key: str) -> list:
        got = row[key]
        if not isinstance(got, list) or not 1 <= len(got) <= MAX_SUBJECT_WORDS or not all(map(word, got)) \
                or len(set(got)) != len(got):
            raise ValueError(f"{cid}: a subject's {key} is a list of 1 to {MAX_SUBJECT_WORDS} different words or names")
        return list(got)

    def word(x: Any) -> bool:
        return isinstance(x, str) and 2 <= len(x) <= SUBJECT_TEXT_MAX and x == x.strip() and x.isprintable()
    if not isinstance(subjects, list) or not 1 <= len(subjects) <= MAX_SUBJECTS:
        raise ValueError(f"{cid}: subjects is a list of 1 to {MAX_SUBJECTS} {{name, spellings?, signs?, common?}}")
    out = []
    for row in subjects:
        if not isinstance(row, dict) or set(row) - {"name", "spellings", "signs", "common"} or not word(row.get("name")):
            raise ValueError(f"{cid}: a subject is {{name, spellings?, signs?, common?}}, its name 2 to "
                             f"{SUBJECT_TEXT_MAX} characters")
        if not isinstance(row.get("common", False), bool):
            raise ValueError(f"{cid}: common is true or false")
        if row.get("common") and "signs" not in row:
            raise ValueError(f"{cid}: {row['name']!r} is a common name, so it needs signs to tell it by")
        out.append({"name": row["name"], **{k: words(row, k) for k in ("spellings", "signs") if k in row},
                    **({"common": row["common"]} if "common" in row else {})})
    if len({r["name"].casefold() for r in out}) != len(out):
        raise ValueError(f"{cid}: a subject appears twice")
    return out


def _text(v: Any, what: str, required: bool = False) -> Optional[str]:
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ValueError(f"{what} is required")
        return None
    if not isinstance(v, str):
        raise ValueError(f"{what} is text")
    return v.strip()[:_TEXT_MAX]


def build_chores(*, template: str, timezone: str, morning_hour: int, chores: list, updated_at: str,
                 updated_by: Optional[str] = None, approved_by: Optional[str] = None,
                 request: Optional[str] = None, reason: Optional[str] = None) -> dict:
    """The ONE factory: a validated `concierge_chores` record, or ValueError before anything is staged."""
    tz, hour = check_schedule(timezone, morning_hour)
    if not isinstance(template, str) or not re.fullmatch(r"v\d+", template):
        raise ValueError("template is a version like v1")
    if not isinstance(updated_at, str) or not _ISO.fullmatch(updated_at):
        raise ValueError("updated_at is an ISO 8601 instant ending in Z")
    try:                                                # a real instant, not 2026-99-99T99:99:99Z
        datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError("updated_at is not a real instant") from e
    if not isinstance(chores, list):
        raise ValueError("chores is a list of {id, enabled, settings?}")
    rows, seen = [], set()
    for row in chores:
        if not isinstance(row, dict):
            raise ValueError("each chore is an object {id, enabled, settings?}")
        extra = sorted(set(row) - {"id", "enabled", "settings"})
        if extra:
            raise ValueError(f"a chore row takes id, enabled and settings only (not {extra})")
        cid = row.get("id")
        if cid not in CHORE_IDS:
            raise ValueError(f"{cid!r} is not a chore the concierge has ({list(CHORE_IDS)}); "
                             "a new chore is a skill change, not a record edit")
        if cid in seen:
            raise ValueError(f"{cid} appears twice")
        seen.add(cid)
        if not isinstance(row.get("enabled"), bool):
            raise ValueError(f"{cid}: enabled is true or false")
        out = {"id": cid, "enabled": row["enabled"]}
        settings = _check_settings(cid, row.get("settings"))
        if settings:
            out["settings"] = settings
        if cid == "press_alerts" and row["enabled"] and not settings.get("subjects"):
            raise ValueError("press_alerts: it needs its subjects (what the alerts are about) before it can be on")
        rows.append(out)
    rows.sort(key=lambda r: CHORE_IDS.index(r["id"]))
    rec = {"ytype": CHORES_YTYPE, "ytype_label": "Concierge chores",
           # 1.1.0 only when it uses what 1.1.0 added: a record filed before keeps its digest, so it stays valid
           "ytype_version": "1.1.0" if any(r["id"] in DEFAULT_OFF for r in rows) else "1.0.0", "name": "chores",
           "label": "the concierge's chores", "description": "which chores run, with which settings, and when",
           "uuid": str(uuid5(_UUID_NS, "chores")), "graph": [],
           "template": template, "schedule": {"timezone": tz, "morning_hour": hour}, "chores": rows,
           "updated_at": updated_at}
    for key, v in (("updated_by", updated_by), ("approved_by", approved_by), ("request", request),
                   ("reason", reason)):
        t = _text(v, key)
        if t:
            rec[key] = t
    validate_yobj_strict(rec, load=resolver(), stamp=False)
    return rec


def from_record(rec: dict) -> dict:
    """Re-run the factory over a stored record: the same walls on read as on write, and NOTHING the factory would
    not have produced. ValueError if it fails — never any other exception (a bad leaf must not 500 the reader)."""
    if not isinstance(rec, dict) or rec.get("ytype") != CHORES_YTYPE:
        raise ValueError("not a concierge_chores record")
    sch = rec.get("schedule")
    if not isinstance(sch, dict):
        raise ValueError("schedule is an object {timezone, morning_hour}")
    try:
        rebuilt = build_chores(template=rec.get("template"), timezone=sch.get("timezone"),
                               morning_hour=sch.get("morning_hour"), chores=rec.get("chores"),
                               updated_at=rec.get("updated_at"), updated_by=rec.get("updated_by"),
                               approved_by=rec.get("approved_by"), request=rec.get("request"),
                               reason=rec.get("reason"))
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001 — any other shape problem is still "not a valid record"
        raise ValueError(f"the record has a malformed field ({type(e).__name__})") from e
    if digest(rebuilt) != digest(rec):                  # extra keys, or values the factory would have normalized
        raise ValueError("the record carries fields or values the factory would not have written")
    return rebuilt


def leaf_state(raw: Optional[bytes]) -> tuple:
    """(record or None, compare-and-set digest, problem or None) for the stored leaf's bytes.
    - no leaf: (None, "absent", None);
    - a leaf that is not a JSON object: (None, "blake3:<hex of the bytes>", why). The defaults apply, and the
      digest still lets an approved write replace it;
    - a JSON object: (it, digest(it), None). Whether it passes the walls is `from_record`'s question."""
    if raw is None:
        return None, ABSENT, None
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):                # RecursionError: a leaf nested deeper than the parser goes
        obj = None
    if not isinstance(obj, dict):
        import blake3
        return None, "blake3:" + blake3.blake3(raw).hexdigest(), "the stored chores leaf is not a JSON object"
    return obj, digest(obj), None


def digest(rec: Optional[dict]) -> str:
    """The compare-and-set token: `blake3:<hex>` of the record's canonical JSON, or `absent`."""
    if rec is None:
        return ABSENT
    import blake3
    canon = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "blake3:" + blake3.blake3(canon).hexdigest()


def effective(rec: Optional[dict], *, default_timezone: str, default_morning_hour: int) -> dict:
    """What a run obeys. With no record: every chore enabled but `DEFAULT_OFF`, and the env's timing."""
    if rec is None:
        return {"source": "defaults", "digest": ABSENT,
                "schedule": {"timezone": default_timezone, "morning_hour": default_morning_hour},
                "chores": {cid: {"enabled": cid not in DEFAULT_OFF, "settings": {}} for cid in CHORE_IDS}}
    rows = {r["id"]: r for r in rec["chores"]}
    return {"source": "record", "digest": digest(rec), "schedule": dict(rec["schedule"]),
            "chores": {cid: {"enabled": rows[cid]["enabled"] if cid in rows else cid not in DEFAULT_OFF,
                             "settings": dict(rows[cid].get("settings") or {}) if cid in rows else {}}
                       for cid in CHORE_IDS}}
