"""The `request` yType — a governance request, stored exactly like an `agent`/conversation record.

Governance actions that need a HIGHER authority are requested ON-CHAIN, not messaged out-of-band.
A request is a small yObj in the owner's REQUEST book (a
channel whose actants are the tier below): `{kind, target, amount?, requester, status}` with `status ∈
{pending, in_progress, routed, answered, done, rejected, closed}`. The governing node runs a loop that lists
`pending` requests, acts (the extrinsic is always an explicit operator decision — never auto-signed), and
advances the status — so the request AND its fulfillment are both auditable on-chain. `routed`/`answered` are
the RELAY-HUB states: when the custodian does not hold the role a request needs, it RELAYS the request to a
role-holding operator (`routed`, carrying `routed_to`/`routed_at`); that operator's answer is recorded
(`answered`), and the custodian closes the exchange after delivering the answer.

Book-local, like `agent` (`content.book_local_types`): defined in the request book's `/.ytypes/`, resolved
local-first, never touching the global schema. This is PERMANENT governance infrastructure inside the subnet
boundary — NOT the beta/discontinuable framing the `agent` type carries. `PrincipalBook.define_request_type`
files this in; `file_request` / `list_requests` / `update_request_status` record + read + advance the requests
in the book's `requests/` area — **date-sharded** at `requests/<YYYY-MM>/<DD>/<uuid>.yobj` (keyed on the
request's stable `created_at`, like `conversations/`), so a governor's book scales to thousands of requests
over time without an unbounded flat folder. It lives alongside — not inside — the 7 infra folders.

THE SPLIT (B11 wave b, `docs/b11-split-plan.md`): the RECORD lives in mnem-core as `mnem_core.request_record`: the
type, the kinds and statuses, every params wall, `build_request`, `respond_to_request` and the path helpers.
`physical.request_record` is an alias of it. This module keeps the GOVERNANCE half (the pull-request review guard,
`pull_request_filer`, `ingest_filer`, `register_ingest_filer`) and re-exports every record name, private ones
included, so no importer changes. It injects the two archivist edges the record cannot import:
`physical.decision_proof` (through `respond_to_request`) and `physical.shelf_filing` (the `file_shelf_records`
params wall). A test that PATCHES a record name (`REQUEST_KINDS`, `KIND_ALIASES`) patches `physical.request_record`,
the module `build_request` reads.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from . import request_record as _record
from .request_record import REQUEST_YTYPE, build_request, derive_request_path, pr_number_from_path  # the governance half's own uses

# Every record name, private ones too: importers reach `_validate_link_domain_params`, `_AE_ONLY_PARAM_KEYS`,
# `_refuse_ae_only_knobs` and others through this module. The values are the record module's own objects.
globals().update({_n: _v for _n, _v in vars(_record).items() if not _n.startswith("__")})


def _check_decision(decision: dict, *, request_uuid: str, status: str) -> dict:
    """`physical.decision_proof.check_decision`, imported when a decision is checked (lazy, as it always was)."""
    from .decision_proof import check_decision  # noqa: PLC0415
    return check_decision(decision, request_uuid=request_uuid, status=status)


def respond_to_request(request_yobj: dict, response: str, *, at: str, status: str = "closed",
                       decision: Optional[dict] = None,
                       decision_checker: Optional[Callable[..., dict]] = None) -> dict:
    """`mnem_core.request_record.respond_to_request`, with the archivist's decision-proof check
    (`physical.decision_proof.check_decision`) unless a caller passes its own. It raises `BadDecisionProof` when the
    proof does not show that this phone made this decision on this request; see the record's docstring."""
    return _record.respond_to_request(request_yobj, response, at=at, status=status, decision=decision,
                                      decision_checker=decision_checker or _check_decision)


def _validate_shelf_params(params: Optional[dict], target: Optional[str]) -> None:
    """The `file_shelf_records` params wall the record calls (`register_params_validator`)."""
    from physical import shelf_filing   # the shared shape: the filer and the toolbox read it too
    shelf_filing.validate_params(params, target)


_record.register_params_validator("file_shelf_records", _validate_shelf_params)


# --- the `pull_request` REVIEW vocabulary + the stale-review guard --------------------

#: A review's verdict. Closed, and re-checked at the write path (`append_pr_review`) because `x:enum` is
#: an unenforced hint — `params` is free-form, so nothing else would stop a typo becoming a verdict.
PR_REVIEW_VERDICTS = ("approve", "request_changes", "comment")


def approving_review_for(pr: dict, tip_kuri: str, *, reviewers: Any = None,
                         allow_self_approval: bool = False) -> Optional[dict]:
    """The review that approves EXACTLY `tip_kuri`, or None. PURE.

    THE GUARD, and the reason it is a function rather than an `if` at one call site: **an approval
    authorizes one tip, not a branch.** A contributor can push again after a reviewer approves, which
    moves the branch head and leaves the approval describing bytes nobody is proposing any more. Git's
    equivalent is `--force-with-lease`; kilai already applies that discipline to ref advances, and a
    merge decision needs it for the same reason — otherwise "approved" is a claim about a moving target,
    and a two-key auto-merge would be one key and a stale note.

    Matching is by EXACT kuri, never by branch name or recency: a commit kuri is a pure function of the
    commit's content, so equality here is the whole check. The newest matching approval wins (a
    re-approval after `request_changes` is the normal path), and a `request_changes` or `comment` never
    authorizes anything no matter which tip it names.

    `reviewers`: whose approval counts. **`None` means any approver; an EMPTY collection means none** —
    a caller passing an empty allowlist has said "nobody is authorised", and reading that as "everybody"
    is the failure direction: it turns a misconfiguration into an open door. Callers should pass a set.

    `allow_self_approval` defaults False: the requester's own approval never authorizes their own PR. A
    PR leaf is re-filable by anyone holding a request-book seat — including the contributor, who needs
    one to file at all — so the `reviews` array is only as trustworthy as that book's write ACL.
    Refusing self-approval removes the one-actor attack without pretending the array is tamper-proof;
    the verifiable answer is who ANCHORED each review version, which `content.commit.path_history`
    reads off the leaf's own history. ⚠️ AND A CONSTRAINT ON WHOEVER WIRES THAT: attribution must be to
    the version that FIRST introduced each entry. `_advance_request` re-files the whole record on every
    later flip, so the newest version's signer has signed the entire `reviews` array — including entries
    they did not write. Reading the latest signer would attribute every review to whoever last touched
    the PR, which is a worse answer than none."""
    if not tip_kuri:
        return None
    requester = pr.get("requester")
    allowed = None if reviewers is None else {str(r) for r in reviewers}
    for review in reversed(list((pr.get("params") or {}).get("reviews") or [])):
        if not isinstance(review, dict) or review.get("verdict") != "approve":
            continue
        who = review.get("reviewer")
        if not allow_self_approval and who and requester and who == requester:
            continue
        if allowed is not None and who not in allowed:
            continue
        if review.get("reviewed_commit_kuri") == tip_kuri:
            return review
    return None


def stale_approvals(pr: dict, tip_kuri: str, *, reviewers: Any = None,
                    allow_self_approval: bool = False) -> list:
    """Approvals that name a DIFFERENT tip than `tip_kuri` — what to tell a merger when the answer to
    `approving_review_for` is None but the PR looks approved. PURE.

    Worth reporting separately because the two situations need different words: a PR with no approval at
    all is "nobody has reviewed this", while a PR with three approvals of a superseded tip is "this was
    reviewed, and then the proposal changed" — which is the case a merger is most likely to wave
    through if the refusal just says "not approved".

    Takes the SAME identity filters as `approving_review_for`, so the two cannot disagree about which
    approvals count: an approval that would not have authorized anything is not "stale", it is
    unrecognised, and reporting it as staleness sends a merger to re-review when the real answer is
    that nobody authorised."""
    requester = pr.get("requester")
    allowed = None if reviewers is None else {str(r) for r in reviewers}
    out = []
    for r in ((pr.get("params") or {}).get("reviews") or []):
        if not isinstance(r, dict) or r.get("verdict") != "approve":
            continue
        who = r.get("reviewer")
        if not allow_self_approval and who and requester and who == requester:
            continue
        if allowed is not None and who not in allowed:
            continue
        if r.get("reviewed_commit_kuri") != tip_kuri:
            out.append(r)
    return out


# --- the `pull_request` FILER (the kilai push handoff) ---------

def pull_request_filer(request_book: Any, *, requester: str, signer: Any) -> Callable[..., tuple]:
    """A `pr_filer` for `content.kilai.KilaiLocal.push` — the request-book half of the PR handoff.

    Returns the callable `push` expects, closing over the request book, the requester and the signer:

        filer(target_book=str, params=dict, created_at=str) -> (pr_number: int, pr_path: str)

    WHY A FACTORY HERE AND A SEAM THERE. `push` knows the VCS facts (which branch, which tip, which
    base, where a deferred merge state sits) and nothing about governance; this knows the request book
    and nothing about vtrees. `content` is the LOWER layer, so it cannot import this — the seam is what
    lets each side keep its own knowledge without inverting the dependency. Everything about the
    numbered queue is already handled downstream: `file_request` -> `derive_request_path` routes a
    `pull_request` to `pr_shard_path(target, N)` and allocates N off the LIVE root under a pinned-base
    CAS retry, so two contributors filing at once cannot collide on `pull-requests/<N>`.

    `requester` is the CONTRIBUTOR, and it is bound at construction rather than passed per call for the
    same reason `stage_contribution` refuses `contributor != by`: the signer is a capability, and a
    filer that took the requester as a per-call argument would let one caller attribute a proposal to
    another principal. The push path has no business naming anyone but itself.

    `status` is NOT settable — `build_request` forces `pending`. A proposal never arrives pre-approved;
    only the merger's loop advances it (and `pull_request` is non-delegable, so no standing rule can).
    """
    def filer(*, target_book: str, params: dict, created_at: str) -> tuple:
        pr = build_request("pull_request", target_book, requester, created_at=created_at,
                           params=dict(params or {}))
        _kuri, path = request_book.file_request(pr, signer=signer, committed_at=created_at)
        # The number comes from the PATH `file_request` returned, not from `next_pr_number` called
        # again. `derive_request_path` allocated it — possibly after rebasing against a racing filer,
        # in which case a fresh derivation would answer with a DIFFERENT free number than the leaf
        # actually got. The returned path is the authoritative record of which slot was taken.
        return pr_number_from_path(path), path
    return filer


# --- the `request` FILER (the generic-ingress write strategy for governance requests) ------------

def ingest_filer(book, items: list, params: dict, *, key: bytes, signer, file_arikuri: bool = True,
                 by: Optional[str] = None) -> dict:
    """File ONE governance request from a spooled ingest envelope —
    how a remote member (who runs no infra) files its `create_book`/`grant_balance` ask into its
    custodian's request book over HTTP: one item, `application/json`, the request FIELDS.

    The walls, all at drain time:
    - the yObj is REBUILT server-side via `build_request` (closed `kind` vocab, deterministic uuid) —
      a client-shaped yObj is never trusted;
    - `status` is FORCED to `pending` — a filed ask never arrives pre-fulfilled (only the owning
      authority's loop advances it);
    - `requester` MUST equal `by` (the R3-authenticated delegation address the index edge stamped) —
      an actant can't file asks in someone else's name;
    - validated against the book-local resolver (the book must carry the request yType), then filed
      at the same `shard_path` the authority's `list_requests` walks."""
    if len(items) != 1:
        raise ValueError("request filer: exactly one item (the request fields as JSON)")
    if items[0].get("mime_type") != "application/json":
        raise ValueError("request filer: the item must be application/json")
    import json as _json
    fields = _json.loads(items[0]["data"])
    if by is not None and fields.get("requester") != by:
        raise ValueError(f"requester {fields.get('requester')!r} is not the authenticated "
                         f"address {by!r} — a request is filed in one's own name")
    # The uuid is NEVER taken from the wire — it is the deterministic function of the AUTHENTICATED fields
    # (build_request). A client-chosen uuid would let a requester target ANOTHER request's leaf and overwrite
    # it: the shard path is a pure function of (created_at, uuid), so a forged uuid = a chosen path, which
    # could clobber a different request — including an authority's answered/closed leaf. Only internal callers
    # (the authority's own status advances) may set uuid; the remote ingress never does.
    yobj = build_request(fields["kind"], fields["target"], fields["requester"],
                         created_at=fields["created_at"], amount=fields.get("amount"),
                         params=fields.get("params"),   # orchestration asks carry {subdomain,service_kind,…}
                         in_reply_to=fields.get("in_reply_to"),   # a threaded `message` follow-up
                         name=fields.get("name"), label=fields.get("label"),
                         description=fields.get("description"),
                         status="pending")   # forced — the wire's status (if any) is ignored
    from content.book_local_types import book_local_resolver  # lazy: physical↔content stays loose
    from content.schema import validate_yobj
    yobj, path = derive_request_path(book, yobj)   # kind-aware: pull_request → the numbered queue,
    #                                                everything else → the date shard (shared with file_request)
    # A requester re-files ONLY over the ingress, and ONLY its own deterministic leaf (above). Once the
    # AUTHORITY has advanced that request past `pending` (in_progress / done / rejected / closed), the
    # requester may NOT overwrite it — that would revert the authority's progress or WIPE an answer. A
    # `closed`/`rejected` exchange is never reopened; to continue, file a NEW request (a `message` with
    # `in_reply_to`). The authority advances status via the internal `update_request_status` path, never this
    # filer, so this guard restrains only the remote requester. (An identical re-file of a still-`pending`
    # request is idempotent — same leaf, same content — and allowed.)
    if book.has_path(path):
        current = _json.loads(book.retrieve(path, key=key))
        if current.get("status") != "pending":
            raise ValueError(
                f"request at {path} is {current.get('status')!r} — a requester cannot overwrite a request the "
                f"authority has acted on (file a new request; use in_reply_to to continue a closed exchange)")
    # O18: a request FILED BY a department machine's address carries the acting person's handle, or is refused
    # (`content.acting`; the signer here is the ingress, so the requester is who is judged). The request type
    # has no `acting` field, so such a request is refused until it does.
    from content.acting import attributing
    with attributing(yobj, fields["requester"]):
        validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
        kuri = book.file(path, _json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                         key=key, signer=signer, ytype=REQUEST_YTYPE, file_arikuri=file_arikuri)
        return {"path": path, "kuri": kuri, "uuid": yobj["uuid"], "root_kuri": book.root_kuri}


def register_ingest_filer() -> None:
    """Register `request` in the generic ingest FILERS registry (idempotent). Called by the ingress
    wire-ups that can reach `physical` (the index runtime, `ops/ingest.py`) — membership in the
    registry is the drain's closed-vocab wall."""
    from content import inbox
    inbox.FILERS["request"] = ingest_filer
