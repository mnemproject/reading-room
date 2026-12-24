"""`design_mark` — how far one namespace design has come, in the custodian's own ledger.

A design's job record is kept by whoever calls the toolbox, and the request it answers can be rewritten by its requester.
Neither can be trusted to say that a design is being undone, or was answered. This record can: only the custodian writes
the ledger. One leaf per request, which holds the mark of the job that works on it (or worked on it last), so two jobs
can never both be open. It only goes forward:

    (none) -> building -> answering -> done
              (none) | building | answering -> undoing -> undone

It also binds what the custodian approved: the job's id, the plan's digest, where the chain stood when the job started, and
whether a person allowed the writes in sealed namespaces. A job whose mark is over can be followed by another job, when the
custodian approves the request again; the leaf then keeps how the earlier ones ended (`past`), so they stay over."""
from __future__ import annotations

from typing import Optional
from uuid import UUID, uuid5

DESIGN_MARK_FOLDER = "design_marks"
DESIGN_MARK_YTYPE = "/ytypes/design_mark/"
STAGES = ("building", "answering", "done", "undoing", "undone")
OVER = ("done", "undone")
#: stage (None: no mark yet) -> the stages it may go to. `answering -> undoing` rests on the custodian's own word, and
#: `building -> done` is a design whose requester is the custodian: it sends no reply.
_NEXT: dict = {None: ("building", "undoing"), "building": ("answering", "done", "undoing"), "answering": ("done", "undoing"),
               "undoing": ("undone",), "done": (), "undone": ()}
_BOUND = ("request_book", "request_uuid", "request_at", "job", "plan_digest", "baseline", "sealed_ok")
_NS = UUID("6b1f4f0e-2c57-4c2b-9a0e-7d3a51c8e6f4")

DESIGN_MARK_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "design_mark", "label": "Design Mark",
    "description": "How far one approved namespace design has come. Written by the custodian only, and it only goes "
                   "forward: a design marked done or undone is over for good.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {},
    "schema": {"type": "object",
               "properties": {"request_book": {"type": "string"}, "request_uuid": {"type": "string"},
                              "request_at": {"type": "string"}, "job": {"type": "string"},
                              "plan_digest": {"type": "string"}, "baseline": {"type": "integer"},
                              "sealed_ok": {"type": "boolean"}, "stage": {"type": "string", "x:enum": list(STAGES)},
                              "began": {"type": "boolean"}, "at": {"type": "string"},
                              "past": {"type": "array", "items": {
                                  "type": "object", "required": ["job", "stage"], "additionalProperties": False,
                                  "properties": {"job": {"type": "string"}, "stage": {"type": "string"}}}}},
               "required": list(_BOUND) + ["stage", "began", "at", "past"]},
}


class MarkRefused(ValueError):
    """The ledger says this design is somewhere else than the caller believes. Nothing was written."""


def design_mark_uuid(request_book: str, request_uuid: str, request_at: str) -> str:
    # hashed with its lengths: the requester picks the request's uuid and date, so no two requests may read alike
    return str(uuid5(_NS, "|".join(f"{len(str(p))}:{p}" for p in (request_book, request_uuid, request_at))))


def build_design_mark(*, request_book: str, request_uuid: str, request_at: str, job: str, plan_digest: str, baseline: int,
                      sealed_ok: bool, stage: str, at: str) -> dict:
    """A schema-valid `design_mark`. `began`: false when an undo opened it, so nothing was ever made under it."""
    if stage not in STAGES or type(baseline) is not int or type(sealed_ok) is not bool:
        raise ValueError("a design_mark needs a stage, an integer baseline and a true or false sealed_ok")
    if not all(isinstance(v, str) and v for v in (request_book, request_uuid, request_at, job, plan_digest, at)):
        raise ValueError("a design_mark names its request, its job, its plan and a time")
    return {"ytype": DESIGN_MARK_YTYPE, "ytype_label": "Design Mark", "name": f"design {job}", "label": f"Design {stage}",
            "description": f"an approved namespace design [{stage}]",
            "uuid": design_mark_uuid(request_book, request_uuid, request_at), "graph": [],
            "request_book": request_book, "request_uuid": request_uuid, "request_at": request_at, "job": job,
            "plan_digest": plan_digest, "baseline": baseline, "sealed_ok": sealed_ok, "stage": stage,
            "began": stage != "undoing", "at": at, "past": []}


def stage_of(mark: Optional[dict], job: str) -> Optional[str]:
    """Where the ledger says `job` is, or None when it never heard of it."""
    if mark is None:
        return None
    if mark["job"] == job:
        return mark["stage"]
    return next((p["stage"] for p in mark["past"] if p["job"] == job), None)


def follow(new: dict, old: Optional[dict]) -> Optional[dict]:
    """The record to file for `new` over `old` (the request's mark as the ledger has it now), or None: it is there
    already. Raises `MarkRefused` for a move that may not be made."""
    was = stage_of(old, new["job"])
    if old is not None and old["job"] == new["job"] and any(old.get(k) != new.get(k) for k in _BOUND):
        raise MarkRefused("the ledger's mark of this design was made for another plan")
    if was == new["stage"]:
        return None
    if new["stage"] not in _NEXT[was]:
        raise MarkRefused(f"the ledger says this design is {was or 'not begun'}, so it cannot become {new['stage']}")
    if old is None:
        return new
    if old["job"] == new["job"]:
        return {**new, "began": old["began"], "past": old["past"]}
    if old["stage"] not in OVER:
        raise MarkRefused("another job of this request is not over yet: finish or undo that one first")
    return {**new, "past": [*old["past"], {"job": old["job"], "stage": old["stage"]}]}


__all__ = ["DESIGN_MARK_FOLDER", "DESIGN_MARK_LOCAL_TYPE", "DESIGN_MARK_YTYPE", "MarkRefused", "OVER", "STAGES",
           "build_design_mark", "design_mark_uuid", "follow", "stage_of"]
