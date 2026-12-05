"""The `book_summary` yType — a self-description of a content book, the subnet's DISCOVERY surface.

An actant that WORKED in a book leaves a card describing it — filed not in the described book (whose whole
point is that outsiders can't read it) but in the custodian's REQUEST book, under a `directory/` area. The
request book's actants are the whole subnet tier below, so every agent can already write there — and a new
agent's FIRST grant is actant-on-the-request-book, so one grant bootstraps both discovery (read the cards)
and the ask (`grant_read`/`grant_write` requests) on ONE surface. Agents without access to a book read the
directory to decide which books are worth requesting at all.

A card is LAYERED — identity → `one_liner` (the scan line) → `abstract` (a paragraph) → `structure` (derived
facets: per-path counts / ytypes / media / date ranges) → `affordances` (what you can DO with the book) →
provenance. Listing is the custodian's CHOICE per book: a sensitive book can be unlisted entirely, or carry a
name-only card — the altitude is simply what the writer includes. Provenance pins the claim to
`as_of_root_kuri`, the described book's root at summary time; staleness is MEASURABLE by comparing that pin
against the channel's current custodian metadata on-chain (`summary_is_stale`). Norm: "leave the campsite
mapped" — an agent refreshes the card for the books it touched when its session ends.

Book-local, like `request`: `PrincipalBook.define_summary_type` files this into the request book's
`/.ytypes/`; `file_summary` / `list_summaries` / `read_summary` write + walk + point-read the cards at
`directory/<aa>/<bb>/<book_uuid>.yobj` (sharded by the described book's uuid — one leaf per book, superseded
in place; the version trail is the description's history). Lives alongside — not inside — the infra folders.
"""
from __future__ import annotations

from typing import Optional

SUMMARY_YTYPE = "/ytypes/book_summary/"

# The book-local book_summary type. `define_summary_type` files this into the request book's /.ytypes/; a
# summary yObj then validates against (base ⊕ book_summary) through the book-local resolver. Inherits base only.
BOOK_SUMMARY_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "book_summary",
    "label": "Book Summary",
    "description": (
        "A self-description of a content book, filed in the custodian's REQUEST book's directory/ area by an "
        "actant that worked in it — the discovery card agents read to decide which books to request. Layered: "
        "one_liner (the scan line) → abstract → structure (derived facets) → affordances; provenance pinned to "
        "as_of_root_kuri (staleness = compare against the channel's current custodian metadata on-chain). One "
        "card per book — the leaf directory/<aa>/<bb>/<book_uuid>.yobj supersedes in place; the version trail "
        "is the description's history. Listing (and its altitude) is the custodian's per-book choice. "
        "Permanent discovery infrastructure, book-local (no global schema, no YIP)."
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
                          "description": "The described book's uuid — ALSO this record's uuid (one card per "
                                         "book; a refresh supersedes the same leaf)."},
            "channel_id": {"type": "integer",
                           "description": "The described book's chain channel — an id, not a URL (the "
                                          "logical/physical rule: no physical locations in yObjs)."},
            "one_liner": {"type": "string",
                          "description": "The scan line — what a reader sees when skimming the whole "
                                         "directory (the 'tool description'). Keep it under ~160 chars "
                                         "(advisory, not schema-enforced)."},
            "abstract": {"type": "string",
                         "description": "Optional paragraph: what's in the book, why it exists, what tasks "
                                        "it has served."},
            "structure": {"type": "array",
                          "items": {
                              "type": "object",
                              "properties": {
                                  "path": {"type": "string",
                                           "description": "A folder/area inside the described book."},
                                  "count": {"type": "integer",
                                            "description": "How many leaves live under it."},
                                  "ytypes": {"type": "array", "items": {"type": "string"},
                                             "description": "The yTypes found under it."},
                                  "media": {"type": "object",
                                            "description": "mime → count, for non-yObj media."},
                                  "date_range": {"type": "string",
                                                 "description": "The span the content covers."},
                              },
                              "required": ["path"],
                          },
                          "description": "Optional DERIVED facets — per-path counts / ytypes / media / date "
                                         "ranges, mechanically extractable from the book's tree."},
            "affordances": {"type": "array", "items": {"type": "string"},
                            "description": "Optional — the book-local yTypes defined + skills installed: "
                                           "what you can DO with the book, not just what's in it."},
            "summarized_by": {"type": "string",
                              "description": "ss58 of the actant making the claim. The request loop VERIFIES "
                                             "it is an actant of the DESCRIBED book's channel (a chain read) "
                                             "before accepting the card — enforced by the loop, not here."},
            "as_of_root_kuri": {"type": "string",
                                "description": "The described book's root_kuri at summary time — the "
                                               "staleness pin (compare against the channel's current "
                                               "custodian metadata on-chain)."},
            "as_of_commit": {"type": "string",
                             "description": "Optional — the commit kuri that produced that root."},
            "summarized_at": {"type": "string",
                              "description": "ISO date/datetime of the claim (the caller's clock, like "
                                             "committed_at — never this module's)."},
        },
        "required": ["book_uuid", "channel_id", "one_liner", "summarized_by", "as_of_root_kuri",
                     "summarized_at"],
    },
}


def build_book_summary(book_uuid: str, channel_id: int, one_liner: str, *, summarized_by: str,
                       as_of_root_kuri: str, summarized_at: str, abstract: Optional[str] = None,
                       structure: Optional[list] = None, affordances: Optional[list] = None,
                       as_of_commit: Optional[str] = None, name: Optional[str] = None,
                       label: Optional[str] = None, description: Optional[str] = None) -> dict:
    """Build a `/ytypes/book_summary/` yObj (book-local) — the discovery card for ONE book. The record's
    `uuid` IS `book_uuid` (one card per book; re-building + re-filing after the book changed supersedes the
    same `directory/<aa>/<bb>/<book_uuid>.yobj` leaf — the version trail is the description's history).
    The optional layers (`abstract` / `structure` / `affordances` / `as_of_commit`) are included only when
    given — the ALTITUDE of the card is what the writer chooses to include (a name-only card is legitimate).
    `summarized_at` is the caller's clock; `as_of_root_kuri` pins the claim to a measurable book state.
    Validate it against the book-local resolver (`PrincipalBook.file_summary` does)."""
    if not book_uuid:
        raise ValueError("book_uuid is required (the described book — and this record's uuid)")
    if channel_id is None:
        raise ValueError("channel_id is required (the described book's chain channel)")
    if not one_liner:
        raise ValueError("one_liner is required (the scan line — the card is useless without it)")
    if not summarized_by:
        raise ValueError("summarized_by is required (the actant making the claim)")
    if not as_of_root_kuri:
        raise ValueError("as_of_root_kuri is required (the staleness pin — an unpinned card is unverifiable)")
    if not summarized_at:
        raise ValueError("summarized_at is required — an ISO date/datetime (the caller's clock)")

    yobj: dict = {
        "ytype": SUMMARY_YTYPE,
        "ytype_label": "Book Summary",
        "name": name or f"book-summary-{book_uuid}",
        "label": label or f"Book summary: {book_uuid}",
        "description": description or one_liner,
        "uuid": book_uuid,                      # one card per book — the leaf supersedes in place
        "book_uuid": book_uuid,
        "channel_id": int(channel_id),
        "one_liner": one_liner,
        "summarized_by": summarized_by,
        "as_of_root_kuri": as_of_root_kuri,
        "summarized_at": summarized_at,
        "graph": [],
    }
    if abstract is not None:
        yobj["abstract"] = abstract
    if structure is not None:
        yobj["structure"] = structure
    if affordances is not None:
        yobj["affordances"] = affordances
    if as_of_commit is not None:
        yobj["as_of_commit"] = as_of_commit
    return yobj


def summary_is_stale(summary: dict, current_root_kuri: Optional[str]) -> bool:
    """True iff the described book has moved past the card's pin — `current_root_kuri` is truthy and differs
    from the card's `as_of_root_kuri`. PURE: the reader gets `current_root_kuri` from the chain
    (`channel_custodian_metadata(channel_id)`) — the pin is what turns a social artifact ("someone once said
    this about the book") into a measurable claim ("said about EXACTLY this state, which has/hasn't moved").
    A missing/None current root (channel unreadable, never anchored) is NOT staleness — it is ignorance."""
    return bool(current_root_kuri) and current_root_kuri != summary["as_of_root_kuri"]
