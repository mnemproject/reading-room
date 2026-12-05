"""The MERGER's side of the pull-request queue — read, review, merge.

WHY THIS IS A MODULE AND NOT CLI CODE, which is the whole lesson of the round that produced it. The
first version of this surface lived in `ops/kilai.py` behind `# pragma: no cover — live wiring`, and
three real bugs hid in exactly that uncovered space:

  * the guard read the head of the MERGER'S LOCAL FORK while the merge resolved the branch on the
    TARGET at the live chain root — so an approval of a stale local head let an UNREVIEWED commit
    fast-forward onto `main`, the precise failure the guard's own docstring claimed to close;
  * `show`/`checkout` read the LOCAL store, while a bundle-lane tip lives unreferenced in the
    TARGET's store — so the review half was unusable on the only lane that produces PRs;
  * `list` crashed on first use on a hardcoded scratch path nothing created.

The flow had only been tested through the library, never driven through the CLI. So the decisions now live
HERE, taking the stack as a seam, and the tests
drive these functions over `MetariumFake` — the CLI is argument parsing and printing, nothing more.

THE ONE INVARIANT EVERY FUNCTION HERE HOLDS: the merger operates on the TARGET book, never on a local
fork. A fork's refs and store answer questions about the contributor's copy; a merge acts on the
book. Those diverge exactly when it matters most.
"""
from __future__ import annotations

from typing import Any, Optional

#: The prefix for the throwaway ref a bundle-lane merge needs. Deterministic per PR so a re-run can
#: recognise its own leftover vessel rather than colliding with it.
VESSEL_PREFIX = "pr-"


def vessel_name(number: int) -> str:
    return f"{VESSEL_PREFIX}{int(number)}"


def target_git(stack: Any, target_book: str, channel_id: int, *, key: bytes):
    """A `GitBook` over the TARGET book at its LIVE chain root.

    `Stack._book` is the get-or-create that also FRESHENS: it loads the latest root from the lookup-path
    projection, falling back to the channel's on-chain custodian metadata. That freshening is the point —
    every question a merger asks ("what is main's head", "does this tip resolve") must be asked of the
    book as it stands on chain, not of whatever tree a local object happens to hold."""
    return stack._gitbook(stack._book(target_book, channel_id), key=key)


def live_head(stack: Any, target_book: str, channel_id: int, branch: Optional[str], *,
              key: bytes) -> Optional[str]:
    """The commit `branch` points at ON THE TARGET, or None (no branch given, or no such ref).

    THIS IS THE FIX FOR THE WORST BUG THIS SURFACE HAD. The first version called `kl.head(branch)` on
    the merger's local worktree — and a worktree's refs move only through its own commit/merge/push
    (`fetch` syncs the store and deliberately moves no local ref). So the guard compared an approval
    against a head the target had long since moved past, returned "mergeable", and then
    `vcs_merge` — which resolves the branch on the target at the live root — fast-forwarded a commit
    nobody had reviewed. The two objects agree right up until a second writer lands."""
    if not branch:
        return None
    head = target_git(stack, target_book, channel_id, key=key).head(branch)
    return (head or {}).get("commit_kuri")


def mergeable_tip(pr: dict, head_kuri: Optional[str], *, reviewers: Any,
                  allow_self_approval: bool = False) -> tuple:
    """`(tip, reason)` — WHICH commit a merge of this PR would land, and why it is refusable. `reason`
    is None when the merge may proceed. PURE.

    The tip is **what would actually be merged**, not what the record remembers. For a PR with a branch
    on the target that is the branch's LIVE head: if the contributor pushed again after the review, the
    head has moved past `params.to_commit_kuri` and merging the branch lands bytes nobody read. Checking
    the recorded tip would make the guard agree with itself and authorize exactly that delta. A
    bundle-lane PR has no branch on the target, so there the recorded tip IS what merges.

    `reviewers` is REQUIRED — no default — because this is a security wall and every plausible default
    is wrong for someone. `None` means any approver (an explicit choice a caller has to type); an EMPTY
    collection means NOBODY, and the wall refuses. It briefly had a default of `()` plus an adapter that
    turned any falsy value into `None`, so passing an empty allowlist opened the wall: the exact reading
    the helper's own docstring calls the failure direction, reintroduced one layer up. Forcing the
    argument is what stops that happening again — there is no value to accidentally inherit.

    `allow_self_approval` defaults False and closes the obvious forgery: **the requester's own approval
    never authorizes their own PR.** This matters because a PR leaf is re-filable by anyone holding a
    request-book seat — including the contributor, who needs one to file at all — so the `reviews` array
    is only as trustworthy as that book's write ACL. Refusing self-approval removes the one-actor attack
    without pretending the array is tamper-proof.

    RESIDUAL, STATED BECAUSE IT IS NOT CLOSED HERE: a contributor with a request-book seat can re-file
    their PR leaf with a rewritten `reviews` array naming someone else. The verifiable answer is not in
    the array at all — it is WHO ANCHORED the version that added each review, which the chain attests
    per commit and `content.commit.path_history` can read back off the PR leaf's own history. Wiring
    that check is the remaining half of the two-key gate; until then a merger who cares must read
    the history, and `reviewers` + this refusal are the cheap walls that hold meanwhile.
    """
    from physical.requests import approving_review_for, stale_approvals

    params = pr.get("params") or {}
    proposed = params.get("to_commit_kuri")
    tip = head_kuri or proposed
    if not tip:
        return None, "the PR names no commit and its branch has no head — nothing to merge"
    status = pr.get("status")
    if status in ("done", "rejected", "closed"):
        return tip, f"PR is already {status}"

    # DELEGATED, not re-implemented. The first version had its own copy of the identity + kuri matching
    # while `physical.requests.approving_review_for` / `stale_approvals` sat unused by production — two
    # implementations of one wall, and a test asserting in prose that this one read those. Whichever
    # drifted first would have been the one that mattered.
    # PASSED THROUGH FAITHFULLY. `reviewers if reviewers else None` was here, and it re-opened the wall
    # it delegates to: an empty allowlist became `None`, which `approving_review_for` reads as "any
    # approver". A fix in the helper is not a fix if the adapter undoes it.
    kw = {"reviewers": reviewers, "allow_self_approval": allow_self_approval}
    if approving_review_for(pr, tip, **kw) is not None:
        return tip, None
    stale = stale_approvals(pr, tip, **kw)
    if stale:
        kuris = ", ".join(sorted({str(r.get("reviewed_commit_kuri"))[:24] + "…" for r in stale}))
        return tip, (f"{len(stale)} approval(s) name a DIFFERENT commit than the one this merge would "
                     f"land ({kuris} vs {tip[:24]}…). This was reviewed, and then the proposal changed "
                     f"— re-review the current tip.")
    # Nothing counted. Say WHICH cause, since the two need different actions — and name self-approval
    # only when it actually happened, rather than blaming it for every identity rejection.
    requester = pr.get("requester")
    raw = [r for r in (params.get("reviews") or ())
           if isinstance(r, dict) and r.get("verdict") == "approve"]
    if raw:
        self_approved = any(r.get("reviewer") == requester for r in raw) and requester
        why = (" (a requester cannot approve their own pull request)" if self_approved
               else " (an approval must name a reviewer this merger recognises)")
        return tip, (f"{len(raw)} approval(s) exist but none from a recognised reviewer{why}. An "
                     f"approval authorizes a merge only when someone other than the proposer made it.")
    return tip, ("no approving review names this commit — an approval authorizes ONE tip, so a merge "
                 "needs a review recorded against exactly what will land")


def review_tip(stack: Any, target_book: str, channel_id: int, pr: dict, *, key: bytes) -> str:
    """The tip a reviewer should PIN their verdict to — the same one a merge would land.

    Extracted from the CLI, where it was `pinned = live or tip`: one of three decisions living in a
    `pragma: no cover` region while the module claimed to hold them all. It is the same expression
    `resolve_proposal` uses, and having it in two places is how `pr show` and `pr review` came to
    disagree about which tip they were talking about."""
    tip, _tree = resolve_proposal(stack, target_book, channel_id, pr, key=key)
    return tip


def merge_reviewers(explicit: Any, merger_address: Any) -> set:
    """Whose approval counts for a merge: the operator's explicit list, else the merger's own address.

    Extracted from the CLI for the same reason. The default is deliberately the merger THEMSELF rather
    than "anyone": a custodian running `pr merge` is asserting "I reviewed this", and an empty-or-open
    default would let any approval in the array satisfy the wall — including one the contributor wrote."""
    chosen = {str(r) for r in (explicit or ())}
    return chosen or ({str(merger_address)} if merger_address else set())


def resolve_proposal(stack: Any, target_book: str, channel_id: int, pr: dict, *,
                     key: bytes) -> tuple:
    """`(tip, tree_kuri)` for the PR's proposal, resolved FROM THE TARGET'S STORE, or a raised
    `KeyError`/`ValueError` naming what is missing.

    THE SECOND FIX. `show`/`checkout` used to read the merger's LOCAL store, where a bundle-lane tip is
    absent: the contributor's push shipped the closure to ORIGIN, and it is unreferenced there, so a
    root-scoped `fetch`/`replicate_book` will never bring it down. Reading the target's store is both
    correct and simpler — that is where file-after-push guarantees the closure is.

    A missing closure is named as such, because it means one specific thing: the record exists and the
    bytes never arrived, which is a contributor-side or transport failure, not a bad PR."""
    params = pr.get("params") or {}
    # THE TIP THAT WOULD LAND, not the one the record remembers — the same resolution the review and
    # merge paths use. `pr show` used to diff `to_commit_kuri` while `pr review` pinned the LIVE head,
    # so a reviewer could read tip1's diff and have their approval recorded against tip2: the merge then
    # landed content nobody had looked at, with a green approval attached. Two code paths answering
    # "which tip" differently is the whole bug, so there is now one answer.
    tip = live_head(stack, target_book, channel_id, params.get("branch"), key=key) \
        or params.get("to_commit_kuri")
    if not tip:
        raise ValueError(f"PR #{params.get('pr_number')} names no commit")
    git = target_git(stack, target_book, channel_id, key=key)
    try:
        tree = git.resolve_tree(tip)
    except Exception as e:  # noqa: BLE001 — absent closure, unreadable commit
        raise KeyError(
            f"the proposal's tip {tip} does not resolve in book {target_book}'s store: {e}. The PR "
            f"record exists and the bytes did not arrive — file-after-push failed for this proposal, "
            f"so there is nothing to review yet.") from e
    return tip, tree


def proposal_diff(stack: Any, target_book: str, channel_id: int, pr: dict, *, key: bytes,
                  into: str = "main") -> list:
    """The change set a merge of this PR would land: `diff_trees(base, tip)` over the TARGET's store.

    The base is the merge target's own tree, NOT the PR's recorded `base_commit_kuri`. The recorded base
    is re-read when the PR is filed, so a writer who landed in between moves it — and diffing against it
    shows THAT writer's work as reversions. Diffing against the branch a merge would land into answers
    the question the merger is actually asking: what changes if I take this."""
    tip, tip_tree = resolve_proposal(stack, target_book, channel_id, pr, key=key)
    git = target_git(stack, target_book, channel_id, key=key)
    base_head = (git.head(into) or {}).get("commit_kuri")
    base_tree = git.resolve_tree(base_head) if base_head else None
    if base_tree is None:
        return [{"path": "/", "change": "added", "note": f"{into} has no head — everything is new"}]
    return list(git.diff(base_head, tip))


def checkout_pull_request(stack: Any, target_book: str, channel_id: int, pr: dict, dest: str, *,
                          key: bytes):
    """Materialize the proposal's tree at `dest` so a reviewer can RUN it. Returns a `CheckoutReport`.

    THE REVIEW IS KEYLESS; THIS IS NOT. Diffing and walking a proposal needs no book key — structural
    yObjs are cleartext — so a reviewer that only reads the diff can be a low-trust agent holding
    nothing. Unsealing the bytes to EXECUTE them needs the book key. That line decides which reviewer
    can be which, and it is the reason this is a separate call rather than part of `proposal_diff`.

    Reads from the TARGET's store, like everything else here: a bundle-lane tip is unreferenced at origin
    and absent from any local worktree, which is why `KilaiLocal.checkout` could not serve this step and
    why the agent gate's recipe had no runnable checkout command until now."""
    from content.kilai import checkout_tree

    tip, _tree = resolve_proposal(stack, target_book, channel_id, pr, key=key)
    book = stack._book(target_book, channel_id)
    return checkout_tree(target_git(stack, target_book, channel_id, key=key), tip, dest,
                         store=stack.book_store(target_book), archiver=book.archiver,
                         book_uuid=target_book, channel_id=channel_id, key=key)


def merge_pull_request(stack: Any, request_book: Any, target_book: str, channel_id: int, number: int,
                       *, key: bytes, signer: Any, author: dict, committed_at: str,
                       reviewers: Any, into: str = "main",
                       allow_self_approval: bool = False) -> dict:
    """Merge PR `number` into `into` — the guarded act. Returns a report dict; never raises for a
    refusal (a refusal is an answer), only for a broken environment.

    `{"merged": bool, "reason": str|None, "tip": str|None, "merge_kind": str|None,
      "merge_commit_kuri": str|None, "vessel": str|None, "status_advanced": bool}`

    THE SEQUENCE, and why each step is where it is:
      1. read the PR, resolve the LIVE head on the TARGET (never a fork), and run the guard;
      2. a bundle-lane PR has no ref to merge, so give its tip a throwaway VESSEL — `vcs_rescue_branch`
         files a ref at an already-built commit, grafting the unfiled ancestor commit leaves in the SAME
         flip so the coherence invariant holds. This is the spec's own answer and the same three steps
         `KilaiLocal._merge_origin` takes against a moved origin;
      3. merge ordinarily — report-first on conflict, so nothing is written or anchored;
      4. prune the vessel, then advance the PR. **In that order, and the status LAST**: the merge is the
         chain truth, so a status advance that fails leaves a merged book and a stale record, while
         advancing first would leave a `done` PR that never merged. That state IS recoverable by
         re-running — but only because of the `up_to_date` branch below, which finishes the bookkeeping
         instead of refusing. Without it "recoverable by re-running" was simply false: every re-run
         refused on `up_to_date` and the PR stayed `pending` over merged content forever.

    A LEFTOVER VESSEL FROM A CONFLICTED RUN IS REUSED, NOT COLLIDED WITH. `rescue_branch` refuses an
    existing branch, so a second `merge` after a report-first conflict used to die on
    `GitBookError: branch 'pr-1' already exists`. If the existing vessel already points at the tip we
    mean to land, it IS the vessel — adopt it. If it points somewhere else, refuse and say so rather
    than merging a ref whose provenance is unclear."""
    # ALWAYS RE-READ, AND THERE IS NO WAY TO SUPPLY A SNAPSHOT. A `pr=` parameter used to accept the
    # caller's copy, and the CLI passed one it had read before printing — so a PR rejected in between
    # merged anyway and had its status overwritten to `done`. A guard evaluated against the past is not
    # a guard. The first fix kept `pr=` as a fallback behind `except Exception`, which swallowed the
    # `KeyError` for a PR that does not exist: a fabricated snapshot then merged onto main and raised
    # out of the status advance afterwards. So the parameter is gone. One read is cheap; the only caller
    # it was retained for is the one that could abuse it.
    rec = request_book.read_pull_request(target_book, number)
    params = rec.get("params") or {}
    branch = params.get("branch")          # only an ANCHORED feature branch has one; a handoff does not
    head = live_head(stack, target_book, channel_id, branch, key=key)
    tip, reason = mergeable_tip(rec, head, reviewers=reviewers,
                               allow_self_approval=allow_self_approval)
    out: dict = {"merged": False, "reason": reason, "tip": tip, "merge_kind": None,
                 "merge_commit_kuri": None, "vessel": None, "status_advanced": False}
    if reason:
        return out

    git = target_git(stack, target_book, channel_id, key=key)
    from_ref = branch
    if not from_ref:
        name = vessel_name(number)
        existing = (git.head(name) or {}).get("commit_kuri")
        if existing == tip:
            out["vessel"] = name                     # our own leftover, pointing where we mean to go
        elif existing:
            out["reason"] = (f"branch {name!r} already exists and points at {existing[:24]}…, not at "
                             f"this PR's tip {tip[:24]}… — refusing to merge a ref whose provenance is "
                             f"unclear; delete or rename it first")
            return out
        else:
            stack.vcs_rescue_branch(target_book, channel_id, name, tip, key=key, signer=signer,
                                    committed_at=committed_at)
            out["vessel"] = name
        from_ref = name

    anchored = stack.vcs_merge(target_book, channel_id, from_ref, into, key=key, signer=signer,
                               author=author, committed_at=committed_at)
    result = getattr(anchored, "result", None)
    kind = getattr(result, "kind", None)
    out["merge_kind"] = kind
    if kind == "up_to_date":
        # ALREADY LANDED — which is the recovery path, not a failure. A status advance that failed after
        # a successful merge used to be unrecoverable: every re-run hit this branch, refused, and left a
        # `pending` PR pointing at content that was already on main, forever. The merge is the chain
        # truth, so if `into` already contains the tip the honest act is to finish the bookkeeping.
        out["merged"] = True
        # The TIP, not `into`'s current head: other merges may have landed since, so that head is not
        # necessarily this PR's merge. What is certainly true on this branch is that the tip is already
        # contained — which is the fact worth recording.
        out["merge_commit_kuri"] = tip
        out["already_landed"] = True
        if out["vessel"]:
            try:
                stack.vcs_delete_branch(target_book, channel_id, out["vessel"], key=key, signer=signer,
                                        committed_at=committed_at)
            except Exception as e:  # noqa: BLE001
                out["vessel_prune_error"] = f"{type(e).__name__}: {e}"
        request_book.update_pull_request_status(
            target_book, number, "done", signer=signer, committed_at=committed_at,
            result={"merged_into": into, "merge_kind": "up_to_date", "merged_tip": tip,
                    "merge_commit_kuri": out["merge_commit_kuri"],
                    "note": "the merge had already landed; this run completed the status advance"})
        out["status_advanced"] = True
        return out
    if kind not in ("fast_forward", "merged"):
        # Report-first: nothing written, presented or anchored. The vessel STAYS — it is now the only
        # ref at the proposal, and whoever resolves the conflict needs it.
        out["reason"] = f"the merge did not land ({kind}) — the PR stays open"
        return out
    out["merged"] = True
    # `result.commit_kuri` is the MERGE commit. `anchored.commit_kuri` is the chain op-commit that
    # recorded the flip — a different object, and recording it here would put a chain bookkeeping kuri
    # in a field every reader takes for the merge.
    out["merge_commit_kuri"] = getattr(result, "commit_kuri", None)
    if out["vessel"]:
        try:
            stack.vcs_delete_branch(target_book, channel_id, out["vessel"], key=key, signer=signer,
                                    committed_at=committed_at)
        except Exception as e:  # noqa: BLE001 — the MERGE landed; a leftover ref must not undo it
            out["vessel_prune_error"] = f"{type(e).__name__}: {e}"
    request_book.update_pull_request_status(
        target_book, number, "done", signer=signer, committed_at=committed_at,
        result={"merged_into": into, "merge_kind": kind, "merged_tip": tip,
                "merge_commit_kuri": out["merge_commit_kuri"]})
    out["status_advanced"] = True
    return out
