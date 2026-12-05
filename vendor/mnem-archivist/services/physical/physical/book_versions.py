"""The two refusals behind reverting and forking a book, plus the one record a fork leaves.

**THE PROPERTY EVERYTHING HERE RESTS ON.** Content is hash-addressed and sealed bytes are immutable, so
writing never overwrites: *every root kuri a book has ever anchored is still, right now, a complete and
readable tree, and every one of them still has the commit yObj that was filed when it was anchored.* The
history was never destroyed and it was never even incomplete — it has simply never been read back.

That is why there is so little code here.

**A REVERT DOES NOT LIVE IN THIS MODULE.** It is one custodian tool over one existing chain call,
`MnembookClient.update_custodian_metadata(channel_id, from_kuri=, to_kuri=, commit_kuri=, signer=)`:
read the channel's current metadata for `from_kuri`, read the target root's EXISTING commit for
`commit_kuri`, call it. No folder is rewritten, no tree is manipulated, nothing is re-cascaded, and no
record is constructed — the chain event carries from→to plus the commit, so the event IS the record. The
CAS is the safety: a stale `from_kuri` hard-fails with nothing written.

What this module contributes to that is one function, `commit_for_root` — the READ in step 2, and the
refusal that comes with it.

**A REVERT IS NOT ITSELF REVERTIBLE, and the earlier draft of this design said it was.** The claim reads
true from the bytes — the root left behind is immutable and still complete — and it is false from the
CHAIN, which is what a revert actually moves. `update_custodian_metadata` re-points the custodian metadata
AND moves the commit-thread head to the commit it carries, so after reverting to `R_old` the head is
`C_old` and every commit forward of it has left the thread. `commit_for_root` walks that thread, so a
second revert back to `R_new` is REFUSED — correctly, since the thread no longer contains it. What the
refusal must not do is describe that as "a root this book was never at", which is what it said before and
which sends an operator hunting a typo mid-incident. It names the revert case explicitly instead.

**AND A REVERT MAKES THE NEXT COMMIT RE-USE AN ABANDONED SEQ.** The next ordinary commit computes
`seq = head.seq + 1` off the moved-back head, so it takes the seq the abandoned commit already used — and
a commit's uuid is `uuid5(f"{book}:commit:{seq}")` (`content.commit`). Two structurally different commit
yObjs then carry one uuid, both filed as arikuris. They remain distinguishable by kuri, which is what the
chain actually indexes, so this is a collision in the human-facing identifier rather than in the content
address. It is not fixed here — a monotonic seq is a change to the commit builder every writer shares —
and `revert_to_previous_root_kuri` states it in its result rather than leaving an operator to discover
two commits called `commit_4`.

**THE FORK'S LIVE PATH IS REFUSED** (`CrossBookContentUnreachable`). `fork_book` below is the mechanism
and it is correct as a mechanism; what does not exist is a way for the new book to READ the root it was
handed, because content stores are namespaced per book and leaves are sealed per book. See that class.

**THE READABILITY REFUSAL.** A root whose commit this deployment cannot read is refused, never pointed at
on faith. The CAS checks that the base did not move and *never* that the destination exists, so an
unreadable target is accepted by every wall between here and the chain, and what it produces is a book
that reads as unresolvable to everyone.

Note what that is and is not. It is not a data-loss event — nothing was destroyed, and pointing back at
the previous root restores service, which is the pointer-move model working. It is a hazard because it
happens SILENTLY and during a recovery, which is when a book that will not resolve is least likely to be
read as the tool's doing. One read up front removes the whole class.

`commit_for_root` also answers a question no folder fetch can: **was this root ever anchored BY THIS
BOOK?** A root belonging to a co-hosted book reads back as a perfectly good folder, so a check that only
fetched the folder node would happily point one book at another book's tree — a book that resolves,
serves content, and is not its own. Membership of the commit chain is what makes the target this book's
own past rather than merely something readable. (`check_root_readable`, the folder fetch, is FORK's gate:
a fork's source root belongs to another book by definition, so chain membership is the wrong question
there and readability is the right one.)

**WHAT THIS MODULE WRITES, AND WHY IT IS EXACTLY ONE THING.** `fork_book` files a `book_version` record,
and it is the only writer here. A fork's first anchor produces a commit like any other, so the new book's
root, moment and author are already recorded — but *which book that root came from* is not, and cannot be
derived from anything: the new book's commit says `from_root: none`, and nothing anywhere links the two
books. `source_book_uuid` is that link, it is the whole content of the record, and it is the only fact in
this design that does not already exist somewhere else. A revert writes no record precisely because it
has no such fact.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

BOOK_VERSION_YTYPE = "/ytypes/book_version/"
BOOK_VERSION_FOLDER = "book_versions"
_UUID_NAMESPACE = UUID("6f2a9c14-8d5e-4b73-9a06-1e4c7f8b2d35")

FORK = "fork"

# The kinds a record is ever written for — `fork`, and nothing else. A one-member vocabulary is the point
# of this design rather than an oversight in it: a commit, a delta and a revert are all already described
# by a commit yObj that exists and was signed when the root was real, so filing a record for any of them
# would be a second description of a state that already has one, and the two could disagree. Only the
# cross-book link a fork creates has no prior home. Re-checked at build AND at the write path
# (`Inventory.file_book_version`), because `x:enum` is an extension keyword jsonschema ignores.
RECORD_KINDS = (FORK,)


class BookVersionError(ValueError):
    """A version act was refused. A `ValueError` so callers that already catch the record layer's
    validation errors catch these too."""


class CrossBookContentUnreachable(BookVersionError):
    """A fork was asked for against a LIVE deployment, where the new book cannot read the root it was
    given. Its own type because it is not a mistake in the ask — the source root is real, the kuri is
    right, and there is nothing the operator can retype. It says the MECHANISM is not finished.

    Two independent halves are missing, and each one alone is fatal:

      * **The store is namespaced per book.** `bootstrap.stack.Stack.make_store` hands every book its own
        backend namespace (`LocalDirBackend(base/<book_uuid>)` / `CloudObjectStoreBackend(prefix=
        f"{prefix}{book_uuid}/")`), so the new book's store holds NONE of the source's objects. A kuri is a
        global address and the bytes behind it are not globally placed — the rule `content.cascade`'s
        `Mount` states outright, and the reason a mount records which book wrote the bytes it names.
      * **The leaves are sealed under the SOURCE book's key.** The keyring is per book and refuses to fall
        back to a default, so even with every byte copied across, the new book has no key that opens them.

    So a fork that "shares" content produces a book whose every read fails, and a fork that COPIES the
    closure produces a book whose every read decrypts to nothing. Both look green at the coordinates."""


class RootNotReadable(BookVersionError):
    """The target root could not be resolved from this deployment, so nothing was pointed at it.

    ITS OWN TYPE, and not a bare `BookVersionError`, because it is the only refusal here that is about the
    WORLD rather than about the ask. Every other refusal says the caller asked for something incoherent (no
    root named, a fork with no source, a revert to where the book already is) and is answered by asking
    differently. This one says the root may well be the right root and this deployment cannot see it —
    answered by syncing the store, or by naming a root this deployment holds. A console that renders the
    two the same way tells an operator to fix their typo when their replica is behind."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


BOOK_VERSION_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "book_version",
    "label": "Book Version",
    "description": (
        "The cross-book link a FORK creates: this book's first root was taken from that book. It is the "
        "only fact in the version design that is not already recorded — a root's own commit yObj carries "
        "its moment, its author and the root it came from, so commits, deltas and reverts file nothing "
        "and are READ from the commit chain instead. A fork's first commit says 'from: none' and nothing "
        "anywhere else names the source book, which is what this record is for. Identity is a "
        "deterministic uuid5 over (book_uuid, root_kuri, anchored_at), so re-deriving files the same "
        "record rather than a second copy. Book-local + per-custodian — no global schema, no YIP."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "book_uuid": {"type": "string",
                          "description": "The NEW book the fork created — the book this record is about."},
            "channel_id": {"type": "integer",
                           "description": "The channel the new book's root is anchored on."},
            "root_kuri": {"type": "string",
                          "description": "The root the fork started at — shared with the source book, "
                                         "which is why the fork copied nothing."},
            "anchored_at": {"type": "string",
                            "description": "ISO datetime the fork anchored it. Part of the identity."},
            "anchored_by": {"type": "string",
                            "description": "The address that forked. A fork is an act with an author."},
            "kind": {"type": "string", "x:enum": list(RECORD_KINDS),
                     "description": "fork — the only kind a record is written for. Every other kind of "
                                    "version is a commit yObj that already exists and is read, never "
                                    "filed."},
            "label": {"type": "string",
                      "description": "Optional — a human name or reason for the fork."},
            "source_book_uuid": {"type": "string",
                                 "description": "The book this root was taken from. The two books address "
                                                "the same immutable objects from here, so the fork copied "
                                                "nothing — and this is the only place that link exists."},
        },
        "required": ["book_uuid", "channel_id", "root_kuri", "anchored_at", "anchored_by", "kind",
                     "source_book_uuid"],
    },
}


# ---- revert's gate: the commit that already describes the target root --------------------------------


def commit_for_root(store: Any, chain: Any, channel_id: Any, root_kuri: str) -> tuple:
    """Find the commit yObj that anchored `root_kuri` on this channel. Returns `(commit_kuri, commit)`;
    raises `RootNotReadable` when the chain cannot be read or the root is not in this book's history.

    THIS IS STEP 1 OF A REVERT, and it is a READ of a record that already exists — the commit that was
    filed and signed when that root was genuinely the book's state. A revert re-points the metadata at
    this exact commit, so no second description of that root is ever constructed and there is nothing for
    two descriptions to disagree about.

    It is also the stronger half of the readability gate, and it answers a question `check_root_readable`
    structurally cannot: **was this root ever anchored by THIS book?** A root from a co-hosted book reads
    back as a perfectly good folder, so a fetch-the-folder check would let one book be pointed at
    another's tree — a book that resolves, serves content, and is not its own. Membership of the commit
    chain is what makes the target this book's own past rather than merely something readable."""
    from content.commit import walk_commit_chain  # noqa: PLC0415

    root_kuri = str(root_kuri or "").strip()
    if not root_kuri:
        raise BookVersionError("no root kuri was named — there is nothing to look up and nothing to "
                               "point at")
    head = chain.channel_commit_head(int(channel_id))
    if not head:
        raise RootNotReadable(
            f"channel {channel_id} has no commit head, so this book has no readable history to find "
            f"{root_kuri} in — there is nothing to revert to yet")
    try:
        for kuri, commit in walk_commit_chain(store, head):
            if commit.get("root_kuri") == root_kuri:
                return kuri, commit
    except Exception as exc:  # noqa: BLE001
        raise RootNotReadable(
            f"the commit chain for channel {channel_id} could not be read while looking for {root_kuri}: "
            f"{exc}. This deployment cannot produce part of its own history, which is a store that has "
            f"not synced — refusing to point the book at a root reached through a history it cannot "
            f"read.") from exc
    raise RootNotReadable(
        f"root {root_kuri} is not on the commit thread of channel {channel_id} as it stands NOW, so it "
        f"will NOT be pointed at. The thread runs backwards from the channel's current commit head, and "
        f"there are three ways a root can be off it:\n"
        f"  * it belongs to ANOTHER book — which would read back as a perfectly good folder, and leave "
        f"this book serving somebody else's tree;\n"
        f"  * it is a leaf kuri rather than a root;\n"
        f"  * it was LEFT BEHIND BY AN EARLIER REVERT of this same book. A revert moves the commit head "
        f"BACK to the target root's own commit, so every commit that was forward of it leaves the thread. "
        f"The tree at {root_kuri} is still complete and still readable — nothing was destroyed — but this "
        f"tool walks the thread and cannot reach it, so it cannot take you forward again. Going forward "
        f"from a reverted book means writing the content as a NEW commit, not re-pointing at the old one.")


def check_root_readable(store: Any, root_kuri: str) -> dict:
    """PROVE this deployment can actually serve the tree at `root_kuri` — fetch its folder node. Returns
    the folder yObj; raises `RootNotReadable` when the store cannot produce one.

    The second half of the gate. `commit_for_root` establishes that the root is this book's own past; this
    establishes that the bytes are here NOW. They are genuinely different failures: a replica can hold a
    book's whole commit chain and not its trees, and pointing the metadata at a root whose folder node is
    missing gives every reader an unresolvable book while the history says everything is in order.

    The three ways it can fail — the store does not hold the blob (`ContentError`), the bytes are not a
    folder yObj (`NotInTree`), the bytes do not parse — are folded into ONE refusal, because the remedy
    for all three is the same (name a root this deployment holds, or sync the store) and the distinction
    is not one the caller can act on.

    It deliberately does not walk the whole tree. A full descent is O(tree) on the one path an operator
    runs when something is already wrong, and a partially-replicated store is
    `physical.preservation`'s question, which has its own report."""
    from content.navigate import NotInTree, read_folder  # noqa: PLC0415
    from content.store import ContentError  # noqa: PLC0415

    root_kuri = str(root_kuri or "").strip()
    if not root_kuri:
        raise BookVersionError("no root kuri was named — there is nothing to check the readability of")
    try:
        return read_folder(store, root_kuri)
    except (NotInTree, ContentError, ValueError, KeyError) as exc:
        raise RootNotReadable(
            f"root {root_kuri} cannot be resolved from this store, so it will NOT be pointed at: {exc}. "
            f"The chain's CAS checks that the base did not move and never that the destination exists, so "
            f"pointing the book at a root this deployment cannot produce would leave it unresolvable to "
            f"every reader. Either this store has not synced that tree (sync it, or run this against a "
            f"deployment that holds it) or the kuri names something that is not a folder node.") from exc


# ---- fork: the one act that records something ---------------------------------------------------------


def build_book_version(book_uuid: str, channel_id: Any, root_kuri: str, *, anchored_by: str,
                       source_book_uuid: str, kind: str = FORK, anchored_at: Optional[str] = None,
                       label: Optional[str] = None, name: Optional[str] = None,
                       description: Optional[str] = None) -> dict:
    """A schema-valid `book_version` yObj — the cross-book link a fork creates.

    `kind` is a parameter with one legal value, which looks odd until you read it as the wall it is: the
    field exists on the record, `x:enum` does not enforce anything, and this is the one place a caller
    could put `"commit"` or `"revert"` on a filed record. Those states are described by commit yObjs that
    already exist; a record claiming to be one would be a second description of a state that already has
    one, which is the whole thing this design avoids. Refused here and again at the write path.

    `source_book_uuid` is REQUIRED, because it is the only reason the record exists. A fork record without
    it carries nothing that the new book's own commit does not already say."""
    kind = str(kind or "").strip()
    if kind not in RECORD_KINDS:
        raise BookVersionError(
            f"kind={kind!r} is not one of {RECORD_KINDS} — a record is written for a FORK and nothing "
            f"else. Commits, deltas and reverts are already described by commit yObjs that exist and "
            f"were signed when the root was real; filing a record for one would be a second description "
            f"of the same state, and the two could disagree")
    book_uuid = str(book_uuid or "").strip()
    root_kuri = str(root_kuri or "").strip()
    anchored_by = str(anchored_by or "").strip()
    source_book_uuid = str(source_book_uuid or "").strip()
    if not book_uuid:
        raise BookVersionError("a book_version needs its `book_uuid` — the NEW book the fork created")
    if not root_kuri:
        raise BookVersionError("a book_version needs its `root_kuri` — the shared root the fork started at")
    if not anchored_by:
        raise BookVersionError("a book_version needs `anchored_by` — a fork is an act with an author")
    if not source_book_uuid:
        raise BookVersionError(
            "a fork must state its `source_book_uuid` — it is the ONLY fact this record carries that is "
            "not already on the new book's own commit, and the only place the link between the two books "
            "exists at all")
    try:
        channel = int(channel_id)
    except (TypeError, ValueError) as exc:
        raise BookVersionError(f"channel_id={channel_id!r} is not an integer") from exc
    anchored_at = str(anchored_at or _now_iso()).strip()
    yobj: dict = {
        "ytype": BOOK_VERSION_YTYPE,
        "ytype_label": "Book Version",
        "name": name or f"{book_uuid} fork {anchored_at}",
        "label": label or f"fork of {source_book_uuid} at {anchored_at}",
        "description": description or (f"book {book_uuid} was forked from {source_book_uuid} at root "
                                       f"{root_kuri} ({anchored_at}); the content is shared"),
        "uuid": str(uuid5(_UUID_NAMESPACE, f"book_version:{book_uuid}:{root_kuri}:{anchored_at}")),
        "graph": [],
        "book_uuid": book_uuid,
        "channel_id": channel,
        "root_kuri": root_kuri,
        "anchored_at": anchored_at,
        "anchored_by": anchored_by,
        "kind": kind,
        "source_book_uuid": source_book_uuid,
    }
    return yobj


def fork_book(*, inventory: Any, store: Any, create_book: Callable[..., Any], anchor: Callable[..., Any],
              source_book_uuid: str, at_root_kuri: str, forked_by: str, signer: Any = None,
              configurator: Optional[str] = None, anchored_at: Optional[str] = None,
              committed_at: Optional[str] = None, label: Optional[str] = None,
              purpose: str = "") -> dict:
    """Anchor `at_root_kuri` as the FIRST root of a NEW book. Returns the new book's coords plus the
    `book_version` record filed for it.

    **THE FORK COPIES NOTHING, and that is not an optimization — it is what the act IS.** The two books
    address the same immutable objects, so forking is one book creation and one anchor however large the
    tree is. No leaf is re-read, re-sealed or re-put; the store's contents are byte-identical before and
    after. That is what makes an isolated working timeline cheap enough to be the default: fork, work,
    then either merge back or throw the book away, with the discarded case costing a channel and nothing
    else. A change that "materializes" the fork by copying the tree would keep every test of the RESULT
    passing while turning a constant-time act into one that scales with the book — so the suite pins the
    store's object count across the call, not just the coordinates that come back.

    **THE READABILITY CHECK RUNS BEFORE `create_book`**, and the ordering is worth its own sentence
    because the tempting order is the other one. `create_book` is an ON-CHAIN act: a channel, a bound
    uuid, a triage grant, none of it reversible from here. Checking afterwards would leave a permanently
    empty book and an orphan channel for every mistyped kuri, accumulating under exactly the
    fork-freely-discard-freely workflow this is meant to make cheap. Refusing first costs one store read.

    The check here is `check_root_readable` ALONE, deliberately — not `commit_for_root`. A fork's source
    root belongs to ANOTHER book by definition, so demanding it be in this channel's commit chain would
    refuse every legitimate fork. That asymmetry with `revert_book` is the whole difference between the
    two acts: a revert must stay inside one book's own past, a fork exists to cross between books.

    `create_book`'s contract is `create_book(configurator=..., signer=..., purpose=...) ->
    (channel_id, book_uuid)`; `anchor` is called with `from_root=None` and `commit_kuri=None` because the
    new book has no base and no prior commit to carry.

    **NOTHING CALLS THIS AGAINST A LIVE DEPLOYMENT TODAY.** The custodian's `fork_book` tool refuses first
    with `CrossBookContentUnreachable`: the seams this function takes are satisfiable offline, and the
    LIVE `anchor` seam cannot be, because the new book's store holds none of the source's objects and its
    keyring holds none of the source's keys. The mechanism is kept, whole and tested, so that whichever
    cross-book read story lands next has something to wire; it is not kept because it works end to end."""
    source_book_uuid = str(source_book_uuid or "").strip()
    at_root_kuri = str(at_root_kuri or "").strip()
    if not source_book_uuid:
        raise BookVersionError("fork_book needs the `source_book_uuid` it forks from — it is the record's "
                               "whole content and the only place the link between the books exists")
    if not at_root_kuri:
        raise BookVersionError("fork_book needs `at_root_kuri` — the root the new book starts at. There "
                               "is no 'current root' default: a fork is usually taken at a chosen point "
                               "in the source's history, and silently forking the head is the one answer "
                               "that is wrong without looking wrong")
    # BEFORE `create_book` — an on-chain act that cannot be undone from here. See the docstring.
    check_root_readable(store, at_root_kuri)
    committed_at = committed_at or _now_iso()
    anchored_at = anchored_at or committed_at
    channel_id, new_book_uuid = create_book(configurator=configurator, signer=signer, purpose=purpose)
    anchor(book_uuid=new_book_uuid, channel_id=int(channel_id), to_root=at_root_kuri,
           from_root=None, commit_kuri=None, signer=signer, committed_at=committed_at)
    version = build_book_version(new_book_uuid, channel_id, at_root_kuri, anchored_by=forked_by,
                                 source_book_uuid=source_book_uuid, anchored_at=anchored_at, label=label)
    kuri, path = inventory.file_book_version(version, signer=signer, committed_at=committed_at)
    return {"book_uuid": new_book_uuid, "channel_id": int(channel_id), "version": version,
            "uuid": version["uuid"], "root_kuri": at_root_kuri, "kind": FORK,
            "source_book_uuid": source_book_uuid, "kuri": kuri, "path": path}


