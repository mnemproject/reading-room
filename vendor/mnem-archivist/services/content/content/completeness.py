"""Is a copy of a book COMPLETE — does it hold every byte of every file?

The one keyed check every copy runs: replication, the preservation copy, migration, restore, and the end of
every chain tap. It starts from what the chain vouches for and follows only DECLARATIONS:

1. the tree from a root the chain anchored, down to every record (the caller walks it and hands in the
   `(path, leaf_kuri)` pairs, as `navigate.walk_leaves` yields them);
2. each record, opened with the book key; its `source` and `thumbnail` addresses (`kilai.record_media`);
3. a source whose record DECLARES a chunked layout (`chunked.declared_layout`): its manifest, opened as one
   and checked against the declaration (`chunked.agrees`), and every chunk the manifest lists;
4. every address the chain lists for the book, when the caller passes them (`attested`): that is what
   covers files written before declarations, whose chunks are each on chain.

Nothing is opened to find out what it is: an UNDECLARED source is one object. Each expected address is then
asked of the copy (`has`), and the report names every file and chunk the copy lacks.

`read` is where records and manifests are READ from (the copy itself, or the source when checking before a
release); `has` is the copy being checked. The two are separate so a tap can be checked against its series
index without the disks mounted, reading records from the bucket.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger(__name__)


@dataclass
class Missing:
    """One address the copy lacks: which record it belongs to (None for a bare attested address), what it is
    (`source`, `thumbnail`, `manifest`, `chunk`, `attested`), and its address."""

    record: Optional[str]
    what: str
    kuri: str


@dataclass
class CompletenessReport:
    records: int = 0                       # records followed
    files: int = 0                         # sources checked (single objects + declared manifests)
    chunked: int = 0                       # of which declared chunked
    objects: int = 0                       # addresses asked of the copy
    missing: list = field(default_factory=list)      # [Missing]
    problems: list = field(default_factory=list)     # ["<record>: <why>"] — a declaration that did not hold
    skipped: list = field(default_factory=list)      # record_media's "<path> (<kuri>): <why>" lines

    @property
    def complete(self) -> bool:
        return not self.missing and not self.problems

    def summary(self) -> str:
        if self.complete:
            return (f"complete: {self.records} records, {self.files} files ({self.chunked} chunked), "
                    f"{self.objects} objects present")
        return (f"INCOMPLETE: {len(self.missing)} missing, {len(self.problems)} problems "
                f"({self.records} records, {self.objects} objects checked)")


def check_complete(read: Any, has: Callable[[str], bool], leaves: Iterable, *, key: bytes, channel_id: int,
                   book_uuid: str, attested: Optional[Iterable[str]] = None,
                   is_this_book: Optional[Callable[[str], bool]] = None) -> CompletenessReport:
    """Check that `has` holds every object the records among `leaves` name, every chunk of every DECLARED
    chunked source, and every `attested` address. Raises only for a store failure while reading records or
    manifests (a copy cannot be called complete on a read that failed); everything else is reported."""
    from . import chunked
    from .crypto import DecryptionError
    from .kilai import record_media
    from .replicate import _valid_attested
    from .store import ContentMissing

    report = CompletenessReport()
    if attested is None:
        _log.warning("completeness: book %s: no attested list given — files written before declarations "
                     "are checked as one object each, without their chunks", book_uuid)
    asked: set = set()

    def _ask(record: Optional[str], what: str, kuri: str) -> None:
        if kuri in asked:
            return
        asked.add(kuri)
        report.objects += 1
        if not has(kuri):
            report.missing.append(Missing(record, what, kuri))

    for path, leaf_kuri in leaves:
        if not str(path).endswith(".yobj") or not leaf_kuri:
            continue
        declared: dict = {}
        media, skipped = record_media(read, [(path, leaf_kuri)], key=key, channel_id=channel_id,
                                      book_uuid=book_uuid, is_this_book=is_this_book, declared=declared)
        report.skipped.extend(skipped)
        # A RECORD NOT FOLLOWED IS NOT COMPLETE. Only a cross-book edge (a shortcut, skipped by design) is
        # benign; anything else — an unknown layout from a newer writer, a malformed source — means bytes
        # this check could not account for, so the copy cannot be called complete.
        for line in skipped:
            if "(cross-book edge)" not in line:
                report.problems.append(f"record not followed: {line}")
        if not media and not declared:
            continue
        report.records += 1
        for kuri in media:
            layout = declared.get(kuri)
            if layout is None:
                report.files += 1
                _ask(path, "source", kuri)         # one object — a thumbnail is too, and is counted here
                continue
            report.files += 1
            report.chunked += 1
            try:
                manifest = chunked.unseal_manifest(read.get(kuri), key, channel_id=channel_id)
            except ContentMissing:
                if not has(kuri):                  # the commonest gap when `read` is the copy itself
                    asked.add(kuri)
                    report.objects += 1
                    report.missing.append(Missing(path, "manifest", kuri))
                    report.problems.append(f"{path}: its manifest {kuri} is missing, so its chunks could "
                                           f"not be listed")
                    continue
                raise
            except DecryptionError:
                report.problems.append(f"{path}: {kuri} is declared a chunked manifest and does not open as one")
                continue
            except chunked.ChunkedError as e:
                report.problems.append(f"{path}: {kuri}: {e}")
                continue
            why = chunked.agrees(layout, manifest)
            if why:
                report.problems.append(f"{path}: {why}")
                continue
            for c in manifest.chunks:
                if not _valid_attested(c):
                    report.problems.append(f"{path}: the manifest lists {c!r}, which is not a content address")
                    continue
                _ask(path, "chunk", c)
            _ask(path, "manifest", kuri)
    for kuri in attested or ():
        if _valid_attested(kuri):
            _ask(None, "attested", kuri)
    if not report.complete:
        _log.warning("completeness: book %s: %s", book_uuid, report.summary())
    return report


def declared_closure(read: Any, leaves: Iterable, *, key: bytes, channel_id: int, book_uuid: str,
                     is_this_book: Optional[Callable[[str], bool]] = None) -> tuple:
    """`(addresses, problems)`: every chunk, then the manifest, of every file whose record DECLARES a chunked
    layout and whose manifest opens and agrees with it — in the order a copier must land them; and every
    reason a declared file could NOT be expanded (its manifest missing, not opening, disagreeing) or a record
    could not be read at all (a wrong key reads as no records, so it is a problem, not an absence). A copier
    that may release the source REFUSES on any problem."""
    from . import chunked
    from .crypto import DecryptionError
    from .kilai import record_media
    from .replicate import _valid_attested
    from .store import ContentMissing

    out: list = []
    problems: list = []
    seen: set = set()
    for path, leaf_kuri in leaves:
        if not str(path).endswith(".yobj") or not leaf_kuri:
            continue
        declared: dict = {}
        _media, skipped = record_media(read, [(path, leaf_kuri)], key=key, channel_id=channel_id,
                                       book_uuid=book_uuid, is_this_book=is_this_book, declared=declared)
        problems.extend(f"record not followed: {line}" for line in skipped if "(cross-book edge)" not in line)
        for kuri, layout in declared.items():
            if kuri in seen:
                continue
            try:
                manifest = chunked.unseal_manifest(read.get(kuri), key, channel_id=channel_id)
            except (ContentMissing, DecryptionError, chunked.ChunkedError) as e:
                problems.append(f"{path}: declared manifest {kuri} cannot be expanded ({type(e).__name__})")
                continue
            why = chunked.agrees(layout, manifest)
            if why:
                problems.append(f"{path}: {why}")
                continue
            seen.add(kuri)
            out.extend(c for c in manifest.chunks if _valid_attested(c) and c not in seen)
            seen.update(manifest.chunks)
            out.append(kuri)
    return out, problems


def with_declared(read: Any, root: str, attested: Optional[list], *, key: Optional[bytes],
                  channel_id: Optional[int], book_uuid: str) -> tuple:
    """`(addresses, blocker)`: the chain's `attested` list for a book PLUS every chunk and manifest its records
    declare (`declared_closure`, walking the tree at `root` in `read`). This is what a copier copies and
    verifies. `blocker` is non-empty when the declarations could not ALL be honoured — no key, no channel to
    open them under, a record the key does not open, a declared manifest missing or contradicting its record.
    A copy is then never called verified, and a migration refuses: a manifest must never be released while
    its chunks stay behind."""
    if attested is None:
        return None, ""
    if key is None:
        return list(attested), ("no book key: files whose records declare a chunked layout could not be "
                                "expanded, so only the chain's list was copied and checked")
    if channel_id is None:
        return list(attested), ("no channel_id: the records' chunked declarations cannot be opened, so only "
                                "the chain's list was copied and checked")
    from .navigate import walk_leaves
    extra, problems = declared_closure(read, walk_leaves(read, root), key=key, channel_id=channel_id,
                                       book_uuid=book_uuid)
    have = set(attested)
    blocker = ""
    if problems:
        blocker = (f"{len(problems)} declared file(s) or record(s) could not be honoured "
                   f"(first: {problems[0]})")
    return [*[k for k in extra if k not in have], *attested], blocker
