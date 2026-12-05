"""verify_book — THE policy-aware book↔chain verifier.

(3 granularities + legacy) × (2 write models) × (checkpoint on/off) = the invariant set varies per
channel shape, and a verifier that checks per-update invariants against a checkpointing book (or
Minimal invariants against a Content book) reports clean while missing everything — the
false-all-clear class. This module is the ONE entrypoint that reads the chain's
`ChannelCommitPolicy` + the in-book `/policy/commit` residue and checks the RIGHT invariants for
the shape it finds. The integrity watcher and accession fixity both call THIS, so "verified" means
the same thing everywhere.

Per-shape invariants:

- **every tier**: the anchored root + the chain's head commit are on-chain arikuris, and the head
  commit yObj (read from the store) declares exactly the anchored root (`root_kuri` linkage).
- **`Content`/`Detailed`**: every manifest kuri the anchored commit chain PROMISES — non-removed
  `documents[].kuri` (plus the changed FOLDER list-yObjs, `changed[].kuri`, on `Detailed`) — has an
  on-chain arikuri. A per-commit `policy` stamp (commit yType v2.2.0, the open YIP) exempts a commit
  built under a lesser tier; until stamps land, a channel flipped to `Content` mid-history holds its
  WHOLE walked history to the promise (pass `max_commits` to bound the walk to the recent window).
  `path_overrides` in the book policy exempt their `minimal` prefixes — so a watcher WITHOUT the
  book key (which cannot read the sealed residue) over-reports on an overrides-using book; pass
  `book_policy` wherever the key is available.
- **`Minimal`**: root + commit anchored, NOTHING else expected — leaves live off-chain, reachable
  from the root (the thin trust model). A manifest check here would be the inverse false-alarm.
- **`AdHoc`**: legacy, no completeness promise — root + commit + linkage only.
- **checkpointing** (`checkpoint.every_n_commits > 1` / `every_seconds` in the book policy):
  `chain head == book head` is only required at a flush — a pending tail is HEALTHY, bounded by the
  chain's `max_anchor_lag` (compared against `anchor_lag_blocks` when the caller can measure it —
  the watcher counts blocks; a fixity pass can't and skips). Without a checkpoint window a pending
  tail is an UNANCHORED TAIL: real content the chain cannot yet attest (drain it).
- **pending tail**: each pending commit is a committer-signed claim — on a single-committer channel
  every pending commit must be signed BY the authorized committer and the signature must verify
  (`signature_verifier` injected — sr25519 lives in the substrate client, not here); on an
  every-actant channel an unsigned pending commit is only a warning (v2.1.0 signatures optional).

Everything is dependency-injected (chain reader + content store), so the same function runs inside
a Stack, the chain-watcher daemon, and an offline fixity pass over an accessioned medium.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .commit import verify_commit_signature

# above this many expected kuris, ONE list_arikuris query_map beats per-kuri point reads
_POINT_QUERY_CUTOFF = 32


@dataclass
class VerifyBookReport:
    """The outcome of one policy-aware verification. `ok` is True iff NO violation was found;
    `checked` maps each invariant to how it resolved ("ok" / "violated" / "skipped: <why>") so a
    caller can tell a clean pass from an unevaluable one; `violations`/`warnings` are
    `{"kind", "detail", "kuris"}` rows (kuris optional). `pending` lists the unanchored tail's
    commit kuris (book head first), empty when book head == chain head or no book head is known."""

    channel_id: int
    book_uuid: str
    granularity: str
    ok: bool = True
    checked: dict = field(default_factory=dict)
    violations: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    anchored_root: Optional[str] = None
    chain_head: Optional[str] = None
    book_head: Optional[str] = None
    pending: list = field(default_factory=list)

    def violate(self, kind: str, detail: str, kuris: Any = ()) -> None:
        self.ok = False
        self.checked[kind] = "violated"
        self.violations.append({"kind": kind, "detail": detail, "kuris": list(kuris)})

    def warn(self, kind: str, detail: str, kuris: Any = ()) -> None:
        self.warnings.append({"kind": kind, "detail": detail, "kuris": list(kuris)})


def _chain_policy(chain: Any, channel_id: int) -> dict:
    """The channel's `ChannelCommitPolicy` via the client reader, derived from the v5 bool on an
    older client, defaulted AdHoc/every-actant on a fake without either (mirrors
    `Stack._channel_commit_policy` so both read one shape)."""
    reader = getattr(chain, "channel_commit_policy", None)
    if reader is not None:
        return reader(channel_id)
    allowed = getattr(chain, "channel_adhoc_arikuri_allowed", lambda _c: True)(channel_id)
    return {"granularity": "AdHoc" if allowed else "Minimal",
            "authorized_committer": None, "max_anchor_lag": None}


def _read_commit(store: Any, kuri: str) -> Optional[dict]:
    try:
        return json.loads(bytes(store.get(kuri)).decode("utf-8"))
    except Exception:  # noqa: BLE001 — absent/unreadable/not-JSON: the caller decides what that means
        return None


def _is_anchored(chain: Any, channel_id: int, expected: set) -> Optional[Callable[[str], bool]]:
    """A `kuri -> anchored?` membership test, or None when the chain exposes no arikuri read.
    Few kuris → per-kuri point queries (`has_arikuri`, O(1) each — audit §4.5); many → ONE
    `list_arikuris` enumeration (one round trip beats hundreds)."""
    has = getattr(chain, "has_arikuri", None)
    listing = getattr(chain, "list_arikuris", None)
    if len(expected) > _POINT_QUERY_CUTOFF and listing is not None:
        on_chain = set(listing(channel_id))
        return on_chain.__contains__
    if has is not None:
        return lambda k: has(k, channel_id)
    if listing is not None:
        on_chain = set(listing(channel_id))
        return on_chain.__contains__
    return None


def _is_ancestor(store: Any, head: str, candidate: str) -> bool:
    """Whether `candidate` appears on `head`'s `previous_commit_kuri` chain (cycle-guarded, stops at
    an unreadable commit)."""
    kuri, seen = head, set()
    while kuri and kuri not in seen:
        if kuri == candidate:
            return True
        seen.add(kuri)
        commit = _read_commit(store, kuri)
        if commit is None:
            return False
        kuri = commit.get("previous_commit_kuri")
    return False


def _checkpoint_windowed(book_policy: Optional[dict]) -> bool:
    """Whether the book policy opens a checkpoint window wider than one commit (the shape under
    which a pending tail is healthy). No/None policy = the bootstrap default: per-update anchoring."""
    cp = (book_policy or {}).get("checkpoint") or {}
    return (int(cp.get("every_n_commits") or 1) > 1) or bool(cp.get("every_seconds"))


def _promised_kuris(commit: dict, granularity: str, book_policy: Optional[dict]) -> set:
    """The kuris ONE commit promises are individually attested, per the tier that governed it:
    non-removed `documents[].kuri` on `Content`+, plus `changed[].kuri` folder list-yObjs on
    `Detailed`. A per-commit `policy` stamp (v2.2.0) overrides the channel tier — a commit built
    under `minimal` made no promise even if the channel is `Content` today. `path_overrides`
    exempt their `minimal`-declared prefixes (client-side batch filtering — those leaves
    legitimately never rode)."""
    from .commit_policy import effective_granularity

    stamped = ((commit.get("policy") or {}).get("granularity") or granularity).lower()
    if stamped not in ("content", "detailed"):
        return set()
    out: set = set()
    for d in commit.get("documents") or ():
        if d.get("change") == "removed" or not d.get("kuri"):
            continue
        if effective_granularity(d.get("path") or "", stamped, book_policy) in ("content", "detailed"):
            out.add(d["kuri"])
    if stamped == "detailed":
        for c in commit.get("changed") or ():
            if c.get("kuri") and effective_granularity(c.get("path") or "", stamped,
                                                       book_policy) == "detailed":
                out.add(c["kuri"])
    return out


def verify_book(chain: Any, store: Any, channel_id: int, *, book_uuid: str = "",
                book_policy: Optional[dict] = None, book_head: Optional[str] = None,
                at_head: Optional[str] = None, anchor_lag_blocks: Optional[int] = None,
                signature_verifier: Optional[Callable] = None,
                max_commits: Optional[int] = None) -> VerifyBookReport:
    """Verify ONE book against its channel, checking exactly the invariants its policy shape
    declares (module docstring). Returns a `VerifyBookReport`; `report.ok` is the single verdict
    the integrity watcher alarms on and accession fixity folds into `intact`.

    `chain` is any client exposing the read surface (`channel_commit_policy`,
    `channel_custodian_metadata`, `channel_commit_head`, `has_arikuri`/`list_arikuris`); `store`
    is the book's content store (the working store, the master bucket, or an accessioned medium).

    - `book_policy`: the decrypted `/policy/commit` residue (`read_commit_policy`) — pass it
      wherever the book key is available; without it checkpoint windows and `path_overrides`
      are invisible (documented over-reporting).
    - `book_head`: the book-side latest commit kuri (a Stack passes `book.last_commit_kuri`; the
      step-4 pending-head record when it lands). None = the pending-tail checks are skipped.
    - `at_head`: verify a SNAPSHOT — walk from this commit instead of the chain's live head and
      skip the live root/linkage equality (an accessioned medium predating the live root is not
      thereby rotten). The snapshot's own kuris must still be chain-attested.
    - `anchor_lag_blocks`: how many blocks the newest anchor lags, measured by a caller that can
      count blocks (the watcher); compared against the chain policy's `max_anchor_lag`.
    - `max_commits`: bound the manifest walk to the newest N commits (the watcher's per-anchor
      incremental check); None = the full chain (fixity's exhaustive pass).
    """
    policy = _chain_policy(chain, channel_id)
    granularity = str(policy.get("granularity") or "AdHoc")
    committer = policy.get("authorized_committer")
    report = VerifyBookReport(channel_id=int(channel_id), book_uuid=book_uuid,
                              granularity=granularity)
    report.anchored_root = chain.channel_custodian_metadata(channel_id)
    chain_head = getattr(chain, "channel_commit_head", lambda _c: None)(channel_id)
    report.chain_head = chain_head
    report.book_head = book_head

    if report.anchored_root is None and chain_head is None and book_head is None:
        report.checked["anchored"] = "skipped: nothing anchored and no book head — an empty channel"
        return report

    # -- every tier: root + head commit are on-chain arikuris ------------------------------------
    walk_head = at_head or chain_head or book_head
    anchored_kuris = {k for k in (report.anchored_root, chain_head) if k}
    if at_head:
        head_commit = _read_commit(store, at_head)
        anchored_kuris = {at_head} | ({head_commit["root_kuri"]}
                                      if head_commit and head_commit.get("root_kuri") else set())
    if anchored_kuris:
        member = _is_anchored(chain, channel_id, anchored_kuris)
        if member is None:
            report.checked["root_and_commit_attested"] = "skipped: chain exposes no arikuri read"
        else:
            missing = sorted(k for k in anchored_kuris if not member(k))
            if missing:
                report.violate("root_and_commit_attested",
                               f"{len(missing)} of the anchor's own kuri(s) missing from the "
                               f"channel's arikuri set", missing)
            else:
                report.checked["root_and_commit_attested"] = "ok"

    # -- every tier: the head commit resolves in the store and declares the anchored root --------
    if walk_head is None:
        report.checked["head_linkage"] = "skipped: chain exposes no commit head"
    else:
        head_commit = _read_commit(store, walk_head)
        if head_commit is None:
            report.violate("head_linkage",
                           f"head commit {walk_head} is unreadable in the store — the book cannot "
                           f"prove its own history", [walk_head])
        elif at_head is None and report.anchored_root and \
                head_commit.get("root_kuri") != report.anchored_root:
            report.violate("head_linkage",
                           f"head commit declares root {head_commit.get('root_kuri')} but the "
                           f"channel anchors {report.anchored_root}",
                           [walk_head])
        else:
            report.checked["head_linkage"] = "ok"

    # -- Content/Detailed: the manifest promise ---------------------------------------------------
    if granularity in ("Content", "Detailed"):
        expected: set = set()
        walked = 0
        kuri, seen = walk_head, set()
        broken = None
        while kuri and kuri not in seen and (max_commits is None or walked < max_commits):
            seen.add(kuri)
            commit = _read_commit(store, kuri)
            if commit is None:
                broken = kuri
                break
            expected |= _promised_kuris(commit, granularity, book_policy)
            walked += 1
            kuri = commit.get("previous_commit_kuri")
        if broken and walked == 0:
            pass  # already violated as head_linkage above
        elif broken:
            report.violate("manifest_walk",
                           f"commit chain unreadable at {broken} after {walked} commit(s) — the "
                           f"promise cannot be proven past it", [broken])
        if expected:
            member = _is_anchored(chain, channel_id, expected)
            if member is None:
                report.checked["manifest_attested"] = "skipped: chain exposes no arikuri read"
            else:
                missing = sorted(k for k in expected if not member(k))
                if missing:
                    report.violate(
                        "manifest_attested",
                        f"{granularity} promise broken: {len(missing)} of {len(expected)} manifest "
                        f"kuri(s) have no on-chain arikuri (walked {walked} commit(s))", missing)
                else:
                    report.checked["manifest_attested"] = f"ok ({len(expected)} kuris, {walked} commits)"
        elif "manifest_attested" not in report.checked:
            report.checked["manifest_attested"] = f"ok (nothing promised in {walked} commit(s))"
    else:
        report.checked["manifest_attested"] = (
            f"skipped: {granularity} makes no per-item promise"
            + (" — leaves live off-chain, reachable from the root" if granularity == "Minimal" else ""))

    # -- checkpointing / the pending tail ---------------------------------------------------------
    windowed = _checkpoint_windowed(book_policy)
    if book_head is None or at_head is not None:
        report.checked["pending_tail"] = "skipped: no book head to compare (pass book_head)"
    elif chain_head == book_head:
        report.checked["pending_tail"] = "ok: chain head == book head (flushed)"
    elif chain_head is None:
        # the chain exposes no commit thread (a pre-thread runtime / simple fake): the anchor
        # BOUNDARY is unlocatable, so a tail walk would misread the whole history as pending.
        # The root linkage stands in: a book head declaring the anchored root IS flushed.
        head_commit = _read_commit(store, book_head)
        if report.anchored_root and head_commit and \
                head_commit.get("root_kuri") == report.anchored_root:
            report.checked["pending_tail"] = ("ok: book head declares the anchored root "
                                              "(chain exposes no commit thread)")
        else:
            report.checked["pending_tail"] = ("skipped: chain exposes no commit head — the "
                                              "anchor boundary cannot be located")
    else:
        # walk the book-side chain from its head down to the chain head — the pending tail
        kuri, seen = book_head, set()
        reached = False
        while kuri and kuri not in seen:
            if kuri == chain_head:
                reached = True
                break
            seen.add(kuri)
            commit = _read_commit(store, kuri)
            if commit is None:
                break
            report.pending.append(kuri)
            kuri = commit.get("previous_commit_kuri")
        if not reached and chain_head is not None and _is_ancestor(store, chain_head, book_head):
            # the book-side record is BEHIND the anchor (a stale local head / lane-2 catch-up),
            # not ahead of it — nothing is unanchored, nothing diverged.
            report.pending = []
            report.checked["pending_tail"] = ("ok: book head is an ancestor of the chain head "
                                              "(record behind the anchor — catch-up, not a tail)")
        elif not reached and chain_head is not None:
            report.violate("pending_tail",
                           f"book head {book_head} does not descend from the chain head "
                           f"{chain_head} — divergence (the chain wins; rebuild from the anchored "
                           f"root and quarantine the tail)", [book_head])
        elif windowed:
            report.checked["pending_tail"] = (f"ok: {len(report.pending)} pending commit(s) inside "
                                              f"an open checkpoint window")
        else:
            report.violate("pending_tail",
                           f"{len(report.pending)} commit(s) ahead of the chain anchor with NO "
                           f"checkpoint window — an unanchored tail the chain cannot attest "
                           f"(drain/anchor it)", report.pending)

        # committer signatures over the pending tail — the claims the window rests on
        sig_failures: list = []
        unsigned: list = []
        for pk in report.pending:
            commit = _read_commit(store, pk) or {}
            signer = commit.get("signer")
            if "signature" not in commit or not signer:
                unsigned.append(pk)
                continue
            if committer and signer != committer:
                sig_failures.append(pk)
                continue
            if signature_verifier is not None and \
                    verify_commit_signature(commit, signature_verifier) is False:
                sig_failures.append(pk)
        if sig_failures:
            report.violate("pending_signatures",
                           f"{len(sig_failures)} pending commit(s) not verifiably signed by "
                           f"{'the authorized committer ' + str(committer) if committer else 'their declared signer'}",
                           sig_failures)
        elif committer and unsigned:
            report.violate("pending_signatures",
                           f"{len(unsigned)} UNSIGNED pending commit(s) on a single-committer "
                           f"channel — the revocable window rests on attributable claims",
                           unsigned)
        elif report.pending:
            if unsigned:
                report.warn("pending_signatures",
                            f"{len(unsigned)} unsigned pending commit(s) (optional on an "
                            f"every-actant channel, v2.1.0)", unsigned)
            if signature_verifier is None and len(unsigned) < len(report.pending):
                report.checked.setdefault("pending_signatures",
                                          "skipped: no signature_verifier injected")
            else:
                report.checked.setdefault("pending_signatures", "ok")

    # -- anchor staleness vs the custodian's bound -------------------------------------------------
    lag_bound = policy.get("max_anchor_lag")
    if lag_bound is None:
        report.checked["anchor_lag"] = "skipped: no max_anchor_lag bound on-chain"
    elif anchor_lag_blocks is None:
        report.checked["anchor_lag"] = "skipped: caller measured no lag (pass anchor_lag_blocks)"
    elif int(anchor_lag_blocks) > int(lag_bound):
        report.violate("anchor_lag",
                       f"anchor is {anchor_lag_blocks} block(s) stale — past the custodian's "
                       f"max_anchor_lag bound of {lag_bound}")
    else:
        report.checked["anchor_lag"] = f"ok ({anchor_lag_blocks} <= {lag_bound} blocks)"

    return report
