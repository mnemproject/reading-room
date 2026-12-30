"""The global inventory mnembook — ONE channel, persisted as a content tree.

ONE inventory book holds every infrastructure yObj (principals / addresses / devices / services /
locations / storage / credentials) as SEALED content (the read boundary — sensitive state isn't
world-readable), addressed by a stable per-asset id. Mutable state is handled the content-addressed
way: each update files a NEW version (a new kuri = immutable history) and advances a per-asset
"current" pointer. A QR encodes the stable UUID permalink; the media server resolves it to the LATEST
yObj — print once, the state it shows is always live.

**Persistence.** The current pointer is no longer in-memory: every asset is a LEAF in a
`content.TreeBook` (path→kuri → cascade → `root_kuri`), and the path→kuri projection is written through
to an injected `index.Repository`. So the book SURVIVES RESTART — a fresh book over the same content
store + index db `resume()`s to the same `root_kuri`, and a node with no local index `load()`s from the
chain-anchored `root_kuri` alone. The leaf set is rebuildable from `root_kuri`, so the durable truth is
the content store + the on-chain root anchor, never this process's memory. The immutable per-asset
version trail lives as arikuris on the channel; `history()` is the in-process convenience over it.

The TreeBook is built from an injected Archiver (duck-typed upload/retrieve/store), so this module keeps
no hard dependency on the content service at import time. Resolution is auth-gated by the book's listener
ACL (enforced at the serving layer, S1). It also exposes `read_principal(channel_id)`, the reader
`content.principal.find_principal` injects to resolve an operator's principal through the inventory book.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Optional, Protocol, runtime_checkable

MEDIA_ORIGIN = "http://localhost:8066"
PRINCIPAL_YTYPE = "/ytypes/principal/"

# The inventory book is "a TreeBook with the inventoryBook taxonomy." Its folder convention — the seven
# folders, the ytype->folder routing, and the per-folder shard strategy (UUID-keyed vs blake3(address)-keyed)
# — is no longer hardcoded here; it is LOADED from the bundled, versioned taxonomy snapshot
# (services/content/content/taxonomies/, refreshed by ops/mirror-taxonomy.py from the upstream taxonomy
# source, with a drift test). The module-level names below stay as a stable, taxonomy-derived facade so
# consumers (census, tiers, ops/book.py) and the closed `shard_path` contract are unchanged.
from content.acting import attributed, restamp
from content.databook import Databook
from content.taxonomy import load_taxonomy

_TAXONOMY = load_taxonomy("inventoryBook")

FOLDERS = _TAXONOMY.folders                                   # the seven, in order
ADDRESS_FOLDERS = _TAXONOMY.address_keyed_folders()           # addresses/credentials — sharded by blake3(address)
UUID_FOLDERS = tuple(f for f in FOLDERS if f not in ADDRESS_FOLDERS)
YTYPE_FOLDER = _TAXONOMY.ytype_folder                         # an object's ytype decides where it is catalogued
PRINCIPALS_FOLDER = _TAXONOMY.principal_folder()

# Sanctioned NON-infra residents of the inventory book — kept OUT of the infra asset index (`_paths`) so the
# census/reconcile (`assets_by_folder`) never see them (see `_reseed`): the operator's own conversation
# transcripts (`conversations/`, via `file_conversation`), the operator's agent definitions (`agents/`, via
# `file_agent`), and the book-local yType definitions (`.ytypes/`, via `define_agent_type`). None is one of
# the 7 infra folders, but they legitimately live in the same book.
CONVERSATIONS_FOLDER = "conversations"
AGENTS_FOLDER = "agents"
REQUESTS_FOLDER = "requests"          # governance requests (book-local `request` type), status-tracked
DIRECTORY_FOLDER = "directory"        # book_summary cards — the request book's knowledge surface
POLICY_FOLDER = "policy"              # decision_policy rules — the principal book's consent surface
SUBSCRIPTIONS_FOLDER = "subscriptions"  # watch_subscription rows — the chain watcher's control plane
DEPLOYMENT_FOLDER = "deployments"     # deployed services placed BY (project, codebook) — `_deployment_path`
SERVICE_CONFIG_FOLDER = "service_config"  # config-bearing service records (config-in-inventory, slice B)
CHANNEL_CONFIG_FOLDER = "channel_config"  # per-mnembook operating policy (published to functional_metadata)
EXTERNALLY_MANAGED_FOLDER = "externally_managed"  # marks: a discovered resource somebody ELSE runs
AUDIT_RUN_FOLDER = "audit_runs"       # one record per audit EXECUTION — open → closed, then immutable
NON_INFRA_TOP = frozenset({"temporary_seats",          # the custodian's notes about its own seats, never an asset
                           "design_marks",             # how far each approved namespace design has come
                           "channel_notes",            # which channel was made for which request
                           CONVERSATIONS_FOLDER, AGENTS_FOLDER, REQUESTS_FOLDER,
                           DIRECTORY_FOLDER, POLICY_FOLDER, SUBSCRIPTIONS_FOLDER, "cloudrun",
                           # `deployments/` — the (project, codebook)-placed service records. It belongs
                           # here for the reason the block below sets out, and for one MORE that is
                           # specific to its layout: every leaf under it is named `service.yobj`, so
                           # `_stem_of` is the constant `"service"` for all of them — a `_reseed` that
                           # folded them into `_paths` would not merely add phantom infra assets, it would
                           # collapse the WHOLE folder onto one key and let a later `_retire_leaf` pop a
                           # real entry. Same treatment as `book_registrations`, its grouped-layout twin.
                           DEPLOYMENT_FOLDER,
                           # `externally_managed/` — the audit's marks (a discovered resource somebody ELSE
                           # runs). A record area, never infra: its leaves describe things the custodian
                           # explicitly does NOT own, so folding them into the infra index would have the
                           # census counting other people's resources as this deployment's assets — the
                           # phantom-infra-asset hole in its most inverted form.
                           EXTERNALLY_MANAGED_FOLDER,
                           # `audit_runs/` — one record per audit EXECUTION (`physical.audit_run`).
                           # Registered DELIBERATELY, like `deployments` and `externally_managed` before
                           # it, and for the plainest form of the reason: a run record is a statement
                           # ABOUT the infra, never a piece of it. Omitting it would have `_reseed` fold
                           # every historical audit into `_paths`, so the census would count each past
                           # audit as an asset of this deployment and every re-audit would inflate the
                           # count again — a folder that grows on purpose is the worst possible resident
                           # of an index that must only hold real infra.
                           AUDIT_RUN_FOLDER,
                           # `book_versions/` — one record per FORK (`physical.book_versions`), which is
                           # the only act in that module that writes anything: a revert is a chain event
                           # carrying from→to, and an ordinary commit already has its own yObj.
                           # Registered for `audit_runs`' reason — a fork record is a statement ABOUT a
                           # book (which book its content came from), never a piece of infrastructure —
                           # and it grows with the estate, one leaf per book ever forked. Omitting it
                           # would have `_reseed` fold every fork record into `_paths` as a phantom infra
                           # asset, so the census would count each forked book as an asset of this
                           # deployment.
                           #
                           # ADDED IN FULL KNOWLEDGE OF THE "do not hand-extend this list" note below,
                           # and it is not an exception being taken quietly. The note is right that the
                           # declared-folder mechanism should be replaced by a MEASURED invariant,
                           # and this literal is exactly the kind of entry that keeps proving it: the
                           # alternative is not "leave it out and wait", it is a new record area whose
                           # leaves are silently miscounted as infra from its first write and whose
                           # twin-retirement path can pop real entries out of `_paths`. A folder that is
                           # wrong until the refactor lands is worse than one more literal that the
                           # refactor will delete along with the rest.
                           "book_versions",
                           SERVICE_CONFIG_FOLDER, CHANNEL_CONFIG_FOLDER, "domain_mappings",
                           "products", "bootstrap_templates", "app_runtime", "applications",
                           "book_registrations", "deployment_config", "service_health", ".ytypes",
                           # the policy plane (app_role/operator_seat) + the relay lane + the operator
                           # whoami leaf — sanctioned non-infra residents, kept OUT of the census so
                           # `_reseed` doesn't see them as phantom infra assets.
                           "app_roles", "members", "relay", "whoami.yobj",
                           # the correspondence/response + capability-delivery lanes (ResponseDeliverer /
                           # capdelivery file here) — the adjacent existing gap, closed here.
                           "correspondence", "capabilities",
                           # D6 (superseding the prior omission, not just patching around it): `projects`,
                           # `held_domains`, and `email_routes` are SHARDED_RECORD_FOLDERS but were absent
                           # from this set, so after a reload `_reseed` folded their leaves into `_paths` as
                           # phantom infra assets (skewing `assets_by_folder()`/census counts), and a later
                           # twin retirement (`_retire_leaf`'s `self._paths.pop(...)`) could drop a real
                           # entry out of `_paths` entirely — `assets_by_folder()` losing the folder and
                           # `get_asset` raising `KeyError` for a record that still exists on the book. This
                           # is a MINIMAL, transitional fix (adding the three missing literals) — it is NOT
                           # the fix: the declared-folder-list mechanism itself is slated for replacement by
                           # a MEASURED invariant (per-treepath leaf counts + a sharding write gate). Do not
                           # hand-extend this list further; fold any new sanctioned non-infra
                           # folder into the measured-invariant work instead.
                           "projects", "held_domains", "email_routes",
                           # `namespaces/` — the custodian's namespace registrations (plan §12). Added as a
                           # literal for `book_versions`' reason above, knowing the note: a registration is
                           # a statement ABOUT a channel, never infra, and without this every one would be
                           # folded into `_paths` as a phantom asset on the first reload. The upstream
                           # inventoryBook taxonomy gains the folder separately (it is mirrored, not edited
                           # here); until then it is an undeclared record area like `book_registrations`.
                           "namespaces"})


# `list_namespace_registrations(parent_channel=…)`'s "every namespace" default. A sentinel, because `None`
# is a real answer there: the top level (no parent).
ALL_PARENTS = object()


#: Which copy of a book's registration wins when the ledger holds two GROUPED copies (a pooled channel reused
#: under a new project leaves its old copy retired): active, then pooled, then retired; unknown last.
_BOOK_STATUS_RANK = {"active": 0, "pooled": 1, "retired": 2}


@runtime_checkable
class ContentArchiver(Protocol):
    """The content-pipeline surface the inventory needs (satisfied by content.Archiver)."""

    def upload(self, data: bytes, channel_id: int, *, key: bytes, signer: Any) -> str: ...
    def retrieve(self, kuri: str, channel_id: int, *, key: bytes) -> bytes: ...


def _canon(yobj: dict) -> bytes:
    return json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode()


def _blake3_hex(s: str) -> str:
    import blake3  # lazy: keep the dep off non-sharding import paths
    return blake3.blake3(s.encode("utf-8")).hexdigest()


def _uuid_shard(folder: str, stem: str) -> str:
    """The taxonomy's UUID-keyed shard shape for the NON-taxonomy record areas (`directory/`, `policy/`,
    `subscriptions/`, `projects/`, `service_health/`, … — see `SHARDED_RECORD_FOLDERS` for the record
    folders and the `_uuid_shard` call sites for the rest) — `/{folder}/<aa>/<bb>/{stem}.yobj`. Sharded by
    the id ITSELF, not blake3(id): uuids are already uniform hex, so the fan-out is balanced and the path
    stays a deterministic point lookup (read the leaf without walking). Sharded UP FRONT per the design
    rule — a growing folder is never laid out linear (no path holds more than ~1000 entries).

    Delegates to `content.taxonomy.shard_path` so the geometry (levels × width) comes from the taxonomy
    DATA and can never drift from the taxonomy folders' shape. None of these areas is a DECLARED folder of
    the inventoryBook taxonomy (they are the non-infra residents that live alongside the seven), so the
    taxonomy cannot look up their shard strategy — `addr_keyed=False` states it explicitly: the `id`
    strategy, the key verbatim, so the leaf stem stays the readable uuid."""
    return _TAXONOMY.shard_path(folder, stem, addr_keyed=False)


def _flat_path(folder: str, stem: str) -> str:
    """The OLD, pre-shard leaf path — `/{folder}/{stem}.yobj`. Not written any more; still READ (the point
    lookups that back the permanence gates) and RETIRED (`_file_sharded_record`, `sweep_flat_record_leaves`),
    because leaves filed before the shard landed are sitting at exactly this path on live books."""
    return f"/{folder}/{stem}.yobj"


def _is_record_leaf(path: str) -> bool:
    """Is this leaf path one of THIS book's records? Passed to `read_subtree` as its `match`, so it decides
    what gets FETCHED, not what survives after the fetch — a leaf a lister never named must not cost a
    fetch, a decrypt, or an exception on the way to being discarded.

    What this actually excludes is NON-`.yobj` leaves: a note, a README, anything dropped in a record
    folder that was never a record. That is worth excluding on its own — such a leaf is not sealed with
    this book's key, so fetching it fails the whole listing rather than being skipped.

    What it does NOT exclude, despite an earlier version of this comment claiming otherwise, is a
    `public=True` leaf: those ARE `.yobj` records (`content/envelope.py`, the correspondence deliverers),
    they are simply stored in plaintext. One filed under a `SHARDED_RECORD_FOLDER` would still break the
    listing. None is today — public leaves live under `/keyring/`, `/correspondence/`, `/relay/`,
    `/discovery/` — so this is a latent hazard, not a live one, and the honest statement is that the
    predicate narrows the exposure rather than closing it."""
    return path.endswith(".yobj")


# The record folders whose leaves are uuid-SHARDED (`/<folder>/<aa>/<bb>/<uuid>.yobj`). Every one of them
# holds one leaf per record and grows without bound, so none may be laid out linear. This is the list the
# flat-leaf SWEEP walks and the readers dedup over — keep it in step with the `_file_sharded_record` call
# sites. Literal strings (not the per-module FOLDER constants) because those live in submodules imported
# lazily inside the methods to keep the import graph acyclic — same reason `NON_INFRA_TOP` uses literals.
SHARDED_RECORD_FOLDERS = ("agents", "cloudrun", "service_config", "channel_config", "app_runtime",
                          "service_health", "projects", "applications", "products",
                          "bootstrap_templates", "domain_mappings", "held_domains", "email_routes")
# `audit_runs` is deliberately NOT in that tuple, for the same reason `externally_managed` is not (below):
# it was BORN uuid-sharded and has no `<folder>/<uuid>.yobj` flat era, so listing it would make both
# `sweep_flat_record_leaves` and `migrate_flat_record_leaves` pay a full decrypting
# `read_subtree("/audit_runs/")` on every run to find work that cannot exist — and this is the folder where
# that cost grows without bound, since every audit ever run leaves a leaf in it. Its filer still goes
# through `_file_sharded_record`, so the placement is the same as every other record folder's.
# `book_versions` is deliberately NOT in that tuple, for `audit_runs`' reason: it was BORN uuid-sharded and
# has no `<folder>/<uuid>.yobj` flat era, so listing it would make both `sweep_flat_record_leaves` and
# `migrate_flat_record_leaves` pay a full decrypting `read_subtree("/book_versions/")` on every run to find
# work that cannot exist. Its filer still goes through `_file_sharded_record`, so the placement is the same
# as every other record folder's.
# `externally_managed` is deliberately NOT in that tuple either, and for the second of the two reasons
# `deployments` is not (below): it was BORN uuid-sharded, so it has no `<folder>/<uuid>.yobj` flat era to
# sweep or migrate. Listing it would make `sweep_flat_record_leaves` and `migrate_flat_record_leaves` pay a
# full decrypting `read_subtree("/externally_managed/")` on every run to find work that cannot exist, and
# would state something false about the folder's history. Its filer still goes through
# `_file_sharded_record` (one `has_path` check against a path nothing ever wrote) so the placement and the
# supersede-in-place semantics are the same as every other record folder's, with no bespoke write path.
# `deployments` is deliberately NOT in that tuple, for the same reason `book_registrations` is not: it is a
# GROUPED folder (`_deployment_path`), not a uuid-sharded one. It has no `<folder>/<uuid>.yobj` flat era to
# sweep or migrate — it was born at its current placement — so listing it here would state something false
# about its layout AND make both `sweep_flat_record_leaves` and `migrate_flat_record_leaves` pay a full
# decrypting `read_subtree("/deployments/")` on every run to find work that cannot exist. It IS registered
# in `NON_INFRA_TOP` above, which is the membership that actually load-bears (the phantom-infra-asset hole).


def _deployment_path(project_uuid: str, code_book: str, service: Optional[str] = None) -> str:
    """`/deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj` — the shard prefix comes from the
    PROJECT, so every service a project owns sits in one bounded directory (`_deployment_dir`, an O(project)
    read) while the project id stays hash-spread so that parent folder never grows linear.

    The point of the placement is that the CODEBOOK is a path segment. A `cloudrun_service` record carried
    `project_uuid` but no edge to the code it was deployed from, so "which codebook is running in
    production?" — the question the audit exists to answer — was not computable from the ledger, and the
    field was droppable by any builder signature that forgot to thread it. Here it is structural: the record
    cannot be filed at this path without it. It also gives the uniqueness constraint for free — one service
    per (project, codebook), because re-filing the same pair writes the SAME path and supersedes in place.

    Built on `_TAXONOMY.grouped_dir` (the `book_registrations` placement), so the `<aa>/<bb>` geometry comes
    from the taxonomy data and cannot drift from every other sharded folder in the book. `code_book` is the
    per-group leaf directory rather than the leaf stem so the leaf can stay the readable `service.yobj` and
    so a future per-deployment sibling (a deploy log, a config snapshot) has somewhere to go.

    ONE CODEBOOK, SEVERAL SERVICES (cloudrun_service 1.8.0): one codebook can build several
    services, so a record carrying a `service` short name lands one level deeper, at
    `…/<code_book>/<service>/service.yobj` — one service per (project, codebook, service). A record WITHOUT
    `service` keeps the unnamed placement above and never moves (keying on `provider_ref` instead would move
    every existing record on its next redeploy)."""
    if not project_uuid or not code_book:
        raise ValueError("a deployment placement needs both project_uuid and code_book (got "
                         f"project_uuid={project_uuid!r}, code_book={code_book!r})")
    # Both ids become PATH SEGMENTS, so a value carrying separators would silently restructure the
    # placement rather than fail: "a/b" nests an extra level (and `services_for_project` then reports a
    # service at a path no lookup will reconstruct), and ".." writes literal `..` segments that no reader
    # resolves. There is no traversal escape — `normalize_path` does not resolve `..` — so this is a
    # well-formedness gate, not a security boundary. Refusing here beats filing a record nobody can find.
    for name, value in (("project_uuid", project_uuid), ("code_book", code_book)):
        if "/" in value or value in (".", "..") or value.strip() != value:
            raise ValueError(f"{name}={value!r} cannot be a placement path segment — a service record's "
                             f"path is built from it, so a separator or a relative segment would file the "
                             f"record somewhere no lookup reconstructs")
    if service is None:
        return f"{_deployment_dir(project_uuid)}/{code_book}/service.yobj"
    from .cloudrun import service_segment_refusal
    refusal = service_segment_refusal(service)
    if refusal is not None:
        raise ValueError(refusal)
    return f"{_deployment_dir(project_uuid)}/{code_book}/{service}/service.yobj"


def service_record_path(service_record: dict) -> Optional[str]:
    """The internal path a `cloudrun_service` record is filed at, or None when it has no deployment
    placement (a legacy record with no `code_book` still lives under `cloudrun/`, keyed on a uuid the
    caller already has). PUBLIC because it is what a `domain_mapping` stores in `service_yobj` — the
    producer of that hint (`publish.fulfil_publish_application`) must compute the SAME path the reader
    (`service_for_mapping`) point-looks-up, and two hand-built copies of a placement drift."""
    project_uuid, code_book = service_record.get("project_uuid"), service_record.get("code_book")
    if not (project_uuid and code_book):
        return None
    return _deployment_path(project_uuid, code_book, service_record.get("service"))


def _deployment_dir(project_uuid: str) -> str:
    """One project's deployment directory — `/deployments/<aa>/<bb>/<project_uuid>` (no trailing slash).
    List this to enumerate every service the project runs: the O(project) read the placement buys, versus
    scanning the whole `cloudrun/` folder and filtering."""
    return _TAXONOMY.grouped_dir(DEPLOYMENT_FOLDER, group_key=project_uuid)


def _with_feedback(text: str, rating: Optional[int], notes: Optional[str]) -> str:
    """Prepend the operator's optional session feedback as a small YAML frontmatter (`rating` 1-5 + `notes`),
    so a saved transcript carries its own score in a parseable form. No feedback → the transcript verbatim."""
    if rating is None and not notes:
        return text
    lines = ["---"]
    if rating is not None:
        if not (isinstance(rating, int) and 1 <= rating <= 5):
            raise ValueError(f"rating must be an int 1-5, got {rating!r}")
        lines.append(f"rating: {rating}")
    if notes:
        lines.append("notes: |")
        lines.extend(f"  {ln}" for ln in str(notes).splitlines() or [""])
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + "\n" + text


def _stem_of(path: str) -> str:
    """The leaf id from a sharded path — the filename minus `.yobj` (a uuid, or a blake3(address) hex)."""
    seg = path.rstrip("/").rsplit("/", 1)[-1]
    return seg[:-5] if seg.endswith(".yobj") else seg


def folder_for(yobj: dict) -> str:
    """The inventory folder an asset belongs in, decided by its function (ytype) — delegated to the
    inventoryBook taxonomy. Raises ValueError for a ytype that isn't infrastructure (a subject-object
    belongs in a content/collection book, never the inventory) — so a mis-catalogued object is rejected,
    not silently misfiled (the taxonomy's `reject_unmapped_ytype` rule; `TaxonomyError` is a `ValueError`)."""
    return _TAXONOMY.folder_for(yobj)


def shard_path(folder: str, key: str, *, addr_keyed: bool) -> str:
    """The sharded lookup path `/<folder>/<aa>/<bb>/<id>.yobj` — delegated to the taxonomy. UUID-keyed
    folders shard by the id itself; address-keyed folders shard by `blake3(address)[:2]/[2:4]` (and the id
    IS that hash). `addr_keyed` keeps the closed legacy contract (callers pass `folder in ADDRESS_FOLDERS`),
    which matches the folder's taxonomy shard strategy."""
    return _TAXONOMY.shard_path(folder, key, addr_keyed=addr_keyed)


class RequestChangedConcurrently(RuntimeError):
    """A status advance found the request leaf CHANGED by another writer between reading it and anchoring (a
    custodian's decision landed in the window). Nothing of the advance was written: the other writer's version
    stands, and the caller decides again from the live leaf. Distinct so a caller can tell "someone decided this
    first" from a chain fault."""


class AlreadyCataloguedError(ValueError):
    """The asset is already catalogued in a DIFFERENT folder — a medium is catalogued once, in the one
    folder its function (custody predicate) decides; it must not be duplicated across folders."""


def _kept_console_user_id(prior: dict):
    """The `console_user_id` worth carrying from an existing seat — a non-empty string, or None.

    ONE PREDICATE, READ BY BOTH WRITERS, because the first version had it in only one.
    `file_operator_seat` sanitized and `rotate_operator_seat` passed `cur.get(...)` straight through, so a
    value the current schema refuses (`""`, whitespace-only, or a non-string from a pre-1.1.0 leaf) was
    dropped by a re-seat and CARRIED by a rotation — and the rotation is the write that cannot be retried,
    because a rotated address is never reinstated. Two copies of one decision drift; this was the copy.

    No reachable path writes such a leaf today — `minLength: 1`, `"type": "string"` and
    `additionalProperties: False` between them mean it exists only via a write past the validator — so
    this is a guard, not a fix.
    """
    value = prior.get("console_user_id")
    return value if isinstance(value, str) and value.strip() else None


class PrincipalBook(Databook):
    """The single global inventory mnembook — a `content.Databook` (the generic typed-record
    discipline: define/file/list, the pending changelog, `anchor`) plus the inventoryBook
    taxonomy (the seven infra folders, the per-asset index + session history, the census).
    This class is the taxonomy; the record
    machinery lives in the base class."""

    def __init__(self, archiver: ContentArchiver, *, channel_id: int, book_uuid: str,
                 key: bytes, repository: Any = None, media_origin: str = MEDIA_ORIGIN,
                 chain_name: Optional[str] = None, deployment: Optional[str] = None,
                 genesis: Optional[str] = None):
        super().__init__(archiver, channel_id=channel_id, book_uuid=book_uuid, key=key,
                         repository=repository)
        self.media_origin = media_origin.rstrip("/")
        # names the `<chain>.local` permalink host. Not passed: content.permalink.chain_name_for over the
        # archive this book belongs to — `deployment` (or `genesis`) names it, so the operator vault's
        # deployments/<name>/ is read, the archive's provisioned name; with neither, MNEM_DEPLOYMENT stands
        # in. Then the MNEM_CHAIN_NAME override / the cloud tenant's MNEM_TENANT_ID (None: unknown → mnem://)
        if chain_name is None:
            from content.permalink import chain_name_for
            if deployment is None and genesis is None:
                deployment = os.environ.get("MNEM_DEPLOYMENT") or None
            chain_name = chain_name_for(deployment, genesis=genesis)
        self.chain_name = chain_name
        self._history: dict[str, list[str]] = {}   # assetUUID -> [kuris] oldest→newest (session trail)
        self._paths: dict[str, str] = {}            # leaf stem (uuid | blake3(address)) -> logical path

    def _on_reload(self) -> None:
        """After every tree reload (resume/refresh/load/the session freshen): rebuild the asset
        index — the base class fires this hook so the inventory census stays true across restarts."""
        self._reseed()

    def _existing_path(self, asset_uuid: str) -> Optional[str]:
        """The path this asset is already filed at (by id or blake3(address) stem), or None."""
        return self._paths.get(asset_uuid) or self._paths.get(_blake3_hex(asset_uuid))

    def _guard_one_folder(self, asset_uuid: str, folder: str) -> None:
        """Enforce catalogued-once: re-filing an asset in its existing folder is an update, but filing it
        under a DIFFERENT folder is rejected — one medium, one folder, one kuri."""
        existing = self._existing_path(asset_uuid)
        if existing is not None:
            prior_folder = existing.strip("/").split("/")[0]
            if prior_folder != folder:
                raise AlreadyCataloguedError(
                    f"{asset_uuid!r} is already catalogued in {prior_folder!r}; a medium is catalogued "
                    f"once, by its function — it cannot also be filed under {folder!r}")

    def put_asset(self, asset_uuid: str, yobj: dict, *, signer: Any) -> str:
        """File (or update) an asset's yObj as sealed content under its sharded folder path. Returns the
        new kuri (an arikuri). Each call is a new immutable version; the current pointer (the tree leaf)
        advances and the new root_kuri is projected to the index. The folder is decided by the yObj's
        function (`folder_for`) — a non-infrastructure ytype is rejected.

        CLOSED VOCABULARIES ARE CHECKED HERE TOO, through the per-ytype hook (`content.record_vocab`) —
        one type-agnostic question this generic writer asks of every record, never a per-type `if` inline.
        The strict validation below closes a record's SHAPE and is BLIND to `x:enum`, which jsonschema
        ignores, so without the hook a vocabulary is enforced only where the BUILDER is used and not at all
        when a record reaches the book another way. That gap, driven: `tier='Mainnet'` filed past
        the permanence gate and released a held apex. A ytype that registers no checker is unaffected, and
        this gates WRITES only — an already-filed record with an out-of-vocabulary value stays readable."""
        if not asset_uuid:
            raise ValueError("asset_uuid required")
        self._ensure_current()   # freshen to the anchored root FIRST — never file onto an empty fresh tree
        from content.record_vocab import check_record_vocabulary
        from content.schema import validate_yobj
        # STRICT here: the inventory is infrastructure truth, a CLOSED vocabulary of known types.
        # `strict` closes the top-level shape (a typo'd field like `serila_number` is rejected, not silently
        # losing a hardware/location ref); `require_schema` rejects a yObj whose ytype isn't a bundled type
        # at all — i.e. a RETIRED name (`/ytypes/harddisk/`, now a `storage_kind`) or a typo'd ytype — rather
        # than waving it through unchecked. A subject-object still belongs in a content book, never here.
        validate_yobj(yobj, strict=True, require_schema=True)
        # The vocabularies, from the type's OWN checker — the half `validate_yobj` structurally cannot do.
        # Before any write, like every other refusal on this path.
        check_record_vocabulary(yobj)
        folder = folder_for(yobj)
        self._guard_one_folder(asset_uuid, folder)   # catalogued once, in one folder
        path = shard_path(folder, asset_uuid, addr_keyed=folder in ADDRESS_FOLDERS)
        change = "modified" if self._tree.has_path(path) else "added"
        kuri = self._tree.file(path, _canon(yobj), key=self.key, signer=signer,
                               ytype=yobj.get("ytype", "/ytypes/document/"))
        self._paths[_stem_of(path)] = path
        self._history.setdefault(asset_uuid, []).append(kuri)
        # record the leaf delta for the NEXT anchor (batch: file many, anchor once). put_asset files the
        # leaf arikuri + cascades a new root LOCALLY; `anchor()` is what commits + sets custodian_metadata.
        from content.cascade import normalize_path
        self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
        return kuri

    def file_conversation(self, conversation_uuid: str, transcript_md: Any, *, signer: Any,
                          committed_at: str, date: str, rating: Optional[int] = None,
                          notes: Optional[str] = None) -> tuple[str, str]:
        """Save a conversation transcript as SEALED CONTENT in this book — a `/ytypes/document/` leaf with a
        `source.ypath`, **exactly how media is stored** (the content-ingest path, NOT the infra `put_asset`
        gate — a document isn't an infrastructure record). Filed under the convention
        `conversations/<YYYY-MM>/<DD>/<conversationUUID>.md`, then **anchored**. `date` is the conversation's
        ISO `YYYY-MM-DD` (the caller owns the clock). Returns `(content_kuri, path)`. The transcript bytes are
        sealed at rest; it replicates + fixity-checks like any content. (Lives alongside the 7 infra folders
        in the operator's OWN book; the infra census/reconcile ignore `conversations/` — it's content.)

        Optional `rating` (1-5) + `notes` are the operator's feedback on the SESSION (both optional — skip
        when they decline). They're prepended as a small YAML frontmatter so the transcript stays one
        self-describing markdown doc AND the triage loop can parse the score consistently."""
        from content.cascade import normalize_path

        self._ensure_current()   # file onto the FULL anchored book, never an empty fresh-process tree
        path = f"/conversations/{date[:7]}/{date[8:10]}/{conversation_uuid}.md"
        text = transcript_md if isinstance(transcript_md, str) else transcript_md.decode("utf-8")
        data = _with_feedback(text, rating, notes).encode("utf-8")
        change = "modified" if self._tree.has_path(path) else "added"
        content_kuri = self._tree.ingest(path, data, key=self.key, signer=signer, mime_type="text/markdown")
        self._pending.append({"path": normalize_path(path), "kuri": content_kuri, "change": change})
        self.anchor(signer=signer, committed_at=committed_at)   # commit + set custodian_metadata to the new root
        return content_kuri, normalize_path(path)

    def read_conversation(self, path: str) -> str:
        """Read a saved transcript back (decrypted) by its `conversations/…` path. Freshens first, so a
        fresh reader instance (e.g. a reviewer opening the agent's conversation book) resolves
        the path against the anchored book without having to list it first."""
        self._ensure_current()
        return self._tree.retrieve(path, key=self.key).decode("utf-8")

    def list_conversations(self, *, after: Optional[str] = None,
                           after_date: Optional[str] = None) -> list[dict]:
        """The conversation transcripts in this book, OLDEST→NEWEST, for a triage/analysis loop to walk in
        order and RESUME where it left off. Each entry is `{"uuid", "date", "path"}` (`date` = `YYYY-MM-DD`
        from the path) — path-derived metadata only; it never decrypts the transcript bodies (the agent
        fetches the specific ones it wants by path). Ordering is by path
        (`conversations/<YYYY-MM>/<DD>/<uuid>` → chronological by day, then deterministic by uuid within a day).

        **Resumable, SHARD-PRUNED cursor (mirrors `list_requests`).** Pass BOTH `after=<conversationUUID>` and
        `after_date=<that conversation's date>` — the triage agent carries them per book. Because the leaf path
        already encodes (date, uuid), a lexical `path > cursor_path` **skips every earlier date shard** so a
        resume is O(new transcripts), not O(total) — a book with thousands of old conversations stays cheap to
        poll. Passing `after` alone falls back to a value-based path cursor (walks all, then slices — correct
        but O(total)); the agent should pass both. Reads the `conversations/` subtree directly (not the infra
        asset index, which excludes it); call after `_ensure_current()` / a `load`."""
        self._ensure_current()
        prefix = f"/{CONVERSATIONS_FOLDER}/"
        # The leaf path IS (shard-date, uuid), so the cursor + shard pruning are PATH-level — skip earlier
        # shards (+ the anchor) without even parsing them.
        cursor_path = None
        if after is not None and after_date is not None and len(after_date) >= 10:
            cursor_path = f"{prefix}{after_date[:7]}/{after_date[8:10]}/{after}.md"
        entries: list[dict] = []
        for path, _kuri in self._tree.subtree_leaves(prefix):   # SCOPED + level-parallel
            if not path.endswith(".md"):
                continue
            if cursor_path is not None and path <= cursor_path:
                continue                                  # PRUNE earlier shards + the anchor — pure path compare
            rel = path[len(prefix):]                      # "<YYYY-MM>/<DD>/<uuid>.md"
            ym, _, dd_uuid = rel.partition("/")
            dd, _, fname = dd_uuid.partition("/")
            entries.append({"uuid": fname[:-3], "date": f"{ym}-{dd}", "path": path})
        entries.sort(key=lambda e: e["path"])
        # legacy fallback: `after` WITHOUT `after_date` — value-based on the path (equivalent to the old
        # positional slice, since entries are path-sorted + unique; a missing anchor ⇒ return all, never skip).
        if after is not None and cursor_path is None:
            anchor = next((e for e in entries if e["uuid"] == after), None)
            if anchor is not None:
                entries = [e for e in entries if e["path"] > anchor["path"]]
        return entries

    # ---- generic book-local record helpers (the define/file/list trio, shared by every record type) ---
    # Every book-local record type (channel_config, app_runtime, application, cloudrun_service, product, …)
    # was its OWN define_X_type / file_X / list_X trio of identical boilerplate. These three helpers hold
    # that boilerplate ONCE; each concrete method is a thin delegator naming its type's LOCAL_TYPE / FOLDER /
    # YTYPE. Special cases keep their own bodies: date-sharded (request, conversation) and gated (domain_mapping
    # permanence, summary uuid-coupling) methods do their extra work, then delegate the common file to
    # `_file_record` with a computed path.

    def _define_record_type(self, local_type: dict, *, signer: Any, committed_at: str) -> str:
        """Define a book-local yType (supersede-in-place), record the pending leaf, anchor — the
        typed define_X_type methods' shared body, now a thin delegator to `Databook.define_type`.
        Returns the type leaf kuri."""
        record = self.define_type(local_type, signer=signer, if_absent=False)
        self.anchor(signer=signer, committed_at=committed_at)
        return record["kuri"]

    def _ensure_record_type(self, local_type: dict, *, signer: Any, committed_at: str,
                            anchor: bool = True) -> Optional[str]:
        """REGISTER-OR-UPGRADE a book-local yType on a write path: file it when this book holds no copy OR
        holds an OLDER `$version`, and do NOTHING (no leaf, no anchor) when the book is already current —
        or is AHEAD of this build, which is never downgraded (`book_local_types.local_type_state`). Returns
        the type leaf kuri when it wrote one, else None.

        This is the version-aware replacement for the `try: resolve(...) except NotInTree: define(...)`
        if-absent-only idiom the write paths used to inline. That idiom is why a book provisioned by an
        older build never learned a new property, and `file_record`'s strict validation
        (`additionalProperties: False`, resolved against THIS book's own copy) then rejected the first
        record carrying it — the `book_registration.origin_request` break, on every pre-existing
        ledger. Cheap on the common path: one extra read of the type leaf, no write.

        BUMP THE TYPE DOC'S `$version` when you add a property, or this does nothing for you.

        `anchor=False` STAGES the type leaf into the caller's pending batch instead of anchoring on its own —
        for a write path that is itself batching (`file_service_config(anchor=False)` under the bootstrap's
        `record_growth`), so the upgrade and the record land in the caller's ONE anchor."""
        record = self.define_type(local_type, signer=signer, if_absent=True)
        if record is None:
            return None
        if anchor:
            self.anchor(signer=signer, committed_at=committed_at)
        return record["kuri"]

    def _file_record(self, yobj: dict, path: str, ytype: str, *, signer: Any, committed_at: str,
                     anchor: bool = True) -> tuple:
        """The typed file_X methods' shared body — a thin delegator to `Databook.file_record`
        (strict validation, change detection, pending tracking, anchor-by-default)."""
        return self.file_record(yobj, path, ytype=ytype, signer=signer,
                                anchor=anchor, committed_at=committed_at)

    def _list_records(self, folder: str, *, where: Any = None) -> list:
        """The typed list_X methods' shared body — `Databook.list_records`."""
        return self.list_records(folder, where=where)

    # ---- the uuid-sharded record folders: filing, the flat-twin problem, and the readers --------------
    # The record folders are uuid-SHARDED (`/<folder>/<aa>/<bb>/<uuid>.yobj`, `_uuid_shard`). Leaves filed
    # BEFORE the shard landed sit at the old flat path (`_flat_path`), and `list_records` is a prefix walk,
    # so BOTH depths come back. That is what keeps the old leaves readable — and, left alone, is also a
    # correctness hole: a re-file would land at the sharded path and STOP superseding the flat leaf, so a
    # stale twin would linger and outvote the fresh record. It is not merely a duplicate row:
    #   * `list_records` is PATH-sorted and '/' < '1', so the sharded leaf sorts FIRST and the stale flat
    #     one sorts LAST — and `{h["provider_ref"]: h["status"] for h in health}` (app_fleet) gives the
    #     LAST writer the win, so `app_footprint(...)["health"]` would report the STALE status. Worse, it
    #     self-latches: `ops/infra-probe.py` only files when `changed_checks` sees a change, and it reads
    #     the same shadowed value — a service that went down would stay "up" forever.
    #   * a filter-then-return loop (e.g. a caller's own project-ownership check)
    #     skips the fresh RETIRED record and returns the stale ACTIVE twin — a retired project would stay
    #     owned + registrable.
    # Both halves are closed here, at both ends:
    #   WRITE — `_file_sharded_record` retires the flat twin in the SAME commit as the sharded write, so
    #           supersede-in-place keeps its meaning from the first re-file onward.
    #   READ  — `_list_sharded_records` splits by layout and dedups by uuid with the SHARDED leaf winning,
    #           so a book that has not been re-filed or swept yet is still read correctly TODAY. This is
    #           the `_dedup_book_registrations` shape (that transition's hard-won lesson), keyed on `uuid`.
    # `sweep_flat_record_leaves` then removes the twins in bulk for a book nobody is re-filing.

    def _retire_leaf(self, src_path: str) -> None:
        """Retire the leaf at `src_path` from the tree and stage its "removed" delta for the next anchor —
        `TreeBook.unfile` (tree-membership retirement ONLY: the sealed bytes and every prior anchored root
        still reach the leaf; deleting content is deaccession, a separate deliberate act). Resolves the
        leaf's OWN kuri first, because the "removed" delta must point at what disappeared, not at whatever
        was filed alongside it (the action_log / delta_anchor convention — a changelog auditor reads the
        removed doc's kuri as "what went away"). Does NOT anchor: the caller pairs this with a file and
        anchors ONCE, so the two acts land in one commit."""
        from content.cascade import normalize_path
        try:
            src_kuri = self._tree.resolve(src_path)
        except Exception:  # noqa: BLE001 — a source that no longer resolves still gets an honest delta
            src_kuri = None
        self._tree.unfile(src_path)
        self._paths.pop(_stem_of(src_path), None)
        removed = {"path": normalize_path(src_path), "change": "removed"}
        if src_kuri:
            removed["kuri"] = src_kuri
        self._pending.append(removed)

    def _file_sharded_record(self, yobj: dict, folder: str, ytype: str, *, signer: Any,
                             committed_at: str, anchor: bool = True) -> tuple:
        """File a record at its uuid-SHARDED path — and if a leaf for the SAME uuid is still sitting at the
        old FLAT path, retire it in the same commit. That is what keeps "re-filing supersedes" true across
        the layout change: without it the sharded write would leave a stale twin behind that outvotes the
        fresh record on the read side (see the block comment above). The sharded leaf is filed FIRST and the
        flat one retired after, so an interruption between them leaves BOTH present (readable, and the
        reader prefers the sharded one) rather than neither. Returns `(kuri, sharded_path)`."""
        return self._file_superseding(yobj, _uuid_shard(folder, yobj["uuid"]), ytype,
                                      supersedes=(_flat_path(folder, yobj["uuid"]),),
                                      signer=signer, committed_at=committed_at, anchor=anchor)

    def _file_superseding(self, yobj: dict, path: str, ytype: str, *, supersedes: Any, signer: Any,
                          committed_at: str, anchor: bool = True) -> tuple:
        """File a record at `path` and retire, in the SAME commit, any leaf for the same record still
        sitting at one of `supersedes` (its placement under an OLDER layout). That is what keeps "re-filing
        supersedes" true across a layout change: without it the new write leaves a stale twin behind that
        outvotes the fresh record on the read side (see the block comment above).

        ORDERING IS THE POINT: the new leaf is filed FIRST and the old ones retired after, so an
        interruption between them leaves BOTH present — readable, with the readers preferring the new
        placement — rather than neither. The whole act anchors ONCE.

        Extracted from `_file_sharded_record` when the deployment placement
        (`cloudrun/<aa>/<bb>/<uuid>.yobj` → `deployments/…/<project>/<code_book>/service.yobj`) became a
        SECOND layout move needing the identical ordering guarantee. Returns `(kuri, path)`."""
        self._ensure_current()
        twins = [p for p in supersedes if p != path and self._tree.has_path(p)]
        kuri, norm = self._file_record(yobj, path, ytype, signer=signer, committed_at=committed_at,
                                       anchor=anchor and not twins)
        for twin in twins:
            self._retire_leaf(twin)
        if twins and anchor:
            self.anchor(signer=signer, committed_at=committed_at)
        return kuri, norm

    def _read_sharded_record(self, folder: str, uuid: str) -> tuple:
        """`(existing, sharded_path)` for one record — the POINT LOOKUP the permanence gates run before
        they decide. Reads the SHARDED leaf and falls back to the old FLAT one, because a gate that reads
        only the new path goes BLIND to an already-filed record and waves through the very change it exists
        to reject: `check_mapping_change` refuses a mainnet re-map only if it can SEE the mainnet record, and
        `check_route_change` refuses a live-address redirect only if it can SEE the live route. (The
        held_domain release wall is the one that does NOT decide on this value — it keys off
        `list_domain_mappings(tier="mainnet", status="active")`, so ITS exposure is the reader.) The returned
        path is always the sharded one, so a gated re-file MOVES the record onto the new layout under the
        gate's own decision."""
        path = _uuid_shard(folder, uuid)
        for candidate in (path, _flat_path(folder, uuid)):
            if self._tree.has_path(candidate):
                return json.loads(self._tree.retrieve(candidate, key=self.key)), path
        return None, path

    def _split_leaves_by_layout(self, folder: str, *, deep_segments: int = 4) -> tuple:
        """Read `/<folder>/**` and split its `.yobj` leaves by LAYOUT → `(deep, flat)`, both path-sorted.

        THE one read every sharded record folder in this book performs, and the only place that knows the
        shape. Layout is decided by PATH DEPTH — a leaf with at least `deep_segments` segments sits in a
        sharded/grouped home, a 2-segment `<uuid>.yobj` is a pre-shard survivor. Never by sort order:
        `'/' < '1'` happens to put a sharded leaf ahead of its flat twin today, and leaning on that would
        be a silent trap the day a uuid starts with something else.

        The read itself is `TreeBook.read_subtree` — scoped to this folder and level-parallel — because a
        sharded layout's round-trips are mostly directories that exist only to spread uuids. Walking the
        whole book and filtering by prefix (what an earlier version did, which made `list_books` slow) visits
        every OTHER
        folder to find leaves whose parent it already knew.
        """
        self._ensure_current()
        deep, flat = [], []
        for path, blob in self._tree.read_subtree(f"/{folder}/", key=self.key, match=_is_record_leaf):
            rec = json.loads(blob)
            bucket = deep if len(path.strip("/").split("/")) >= deep_segments else flat
            bucket.append(rec)
        return deep, flat

    def _split_record_leaves(self, folder: str) -> tuple:
        """A uuid-sharded record folder's leaves as `(sharded, flat)` — sharded = `<aa>/<bb>/<uuid>.yobj`,
        flat = the pre-shard `<uuid>.yobj` twin. `_split_book_registrations` is the same read one level
        deeper."""
        return self._split_leaves_by_layout(folder)

    @staticmethod
    def _dedup_records(sharded: list, flat: list) -> list:
        """Union `sharded` + `flat`, deduped by `uuid` (a record's identity), the SHARDED leaf winning.
        Sharded records go in first, so a flat record is added only for a uuid the sharded side does not
        already cover. A record missing a uuid (malformed) is kept, keyed by its own object identity, so it
        never silently collapses another. The `_dedup_book_registrations` shape, keyed on `uuid`."""
        by_uuid: dict = {}
        order: list = []
        for rec in (*sharded, *flat):
            u = rec.get("uuid")
            key = u if u else (id(rec),)     # malformed (no uuid) → unique, never deduped away
            if key in by_uuid:
                continue                     # sharded listed first, so it wins the uuid
            by_uuid[key] = rec
            order.append(key)
        return [by_uuid[k] for k in order]

    def _list_sharded_records(self, folder: str, *, where: Any = None) -> list:
        """The uuid-sharded record folders' list body: the sharded leaves UNIONed with any surviving flat
        leaves, deduped by uuid with the SHARDED leaf winning, then filtered by `where`. Filtering runs
        AFTER the dedup on purpose — a `where` that drops the fresh record (say `status == "active"` against
        a freshly-RETIRED one) must not thereby promote its stale twin into the answer."""
        sharded, flat = self._split_record_leaves(folder)
        out = self._dedup_records(sharded, flat)
        return [r for r in out if where is None or where(r)]

    def _dry_validate(self, rec: dict) -> None:
        """The schema gate `file_record` will apply, run against a COPY so the dry run stamps nothing.

        Mirrors `Databook.file_record`'s call exactly — same `strict`, same `require_schema`, same
        book-local type resolver. If the two ever drift, the dry run stops predicting the real run, which
        is the only thing it is for."""
        from content.book_local_types import book_local_resolver
        from content.schema import validate_yobj
        validate_yobj(dict(rec), strict=True, require_schema=True,
                      load=book_local_resolver(self._tree, key=self.key))

    def migrate_flat_record_leaves(self, *, signer: Any, committed_at: str, folders: Any = None,
                                   dry_run: bool = False) -> dict:
        """MOVE every surviving pre-shard FLAT leaf into its uuid-sharded home — the migration
        `sweep_flat_record_leaves` deliberately is not.

        THE DIRECT (node-attached) PATH, and not the one a live cloud tenant should take. `ops/
        migrate-flat-records.py` is the CLI, and it goes via kilai for the three reasons its sibling
        `migrate-book-registrations.py` sets out: `TreeBook.file` defaults `file_arikuri=True` so this
        submits ONE extrinsic per record, each `file()` re-cascades the whole tree (O(N²) hashing), and on
        a `Minimal` commit+root-only channel a standalone `add_arikuri` is REJECTED at dispatch — so this
        path cannot run there at all. Retained for local/offline books, and exercised by the tests.

        The sweep retires a flat leaf only when a sharded twin already shadows it, and KEEPS one that has no
        twin, because retiring that would drop the record. Correct, but it leaves the reader carrying a flat
        fallback forever — and that fallback is why a ledger read walked the whole book: to find leaves whose
        parent it already knew. A single such leaf (`projects/<uuid>.yobj`) was enough to cost a
        walk of every folder on every `list_books`.

        So: re-FILE the record through `_file_sharded_record`, which writes the sharded leaf and retires the
        flat twin in one commit — the same path a normal write takes. One anchor for the whole migration.

        Re-filing is a WRITE, not a byte-for-byte move, and the difference is worth naming: `file_record`
        strict-validates against the record's schema and stamps `ytype_version` in place. So a leaf filed
        before a schema tightened may be REFUSED by the migration that was supposed to relocate it, and a
        leaf that passes comes out carrying a version stamp it did not have. Both are deliberate — a record
        this book cannot validate is one it should not be silently re-committing — but neither is a "move".

        FAILURE IS PER-RECORD. A pre-shard leaf is exactly the one most likely to fail today's schema, and
        an exception escaping mid-loop would leave the book half-migrated in memory, unanchored, with dirty
        pending deltas that the next unrelated `anchor()` would sweep up and commit. Each record is
        contained: it moves, or it is reported in `failed` with its reason and everything else proceeds.

        `dry_run=True` reports without writing, and reports the SAME verdicts a real run would reach — it
        runs every gate, including a validation pass, and only the file is withheld. A dry run that
        predicted a clean sweep the real run would refuse is worse than no dry run at all.

        Idempotent: a second run finds no flat leaves."""
        out: dict = {}
        targets = folders if folders is not None else SHARDED_RECORD_FOLDERS
        for folder in targets:
            moved, retired, skipped, failed = [], [], [], {}
            try:
                # OUTSIDE the per-record try is not good enough: a store blip reading folder 7 of 13 would
                # abort after folders 1..6 had already staged writes, leaving exactly the half-migrated,
                # unanchored, dirty-`_pending` book the per-record containment exists to prevent.
                flat = self._split_record_leaves(folder)[1]
            except Exception as exc:                      # noqa: BLE001 — one bad folder, not the whole run
                out[folder] = {"moved": [], "retired": [], "skipped": [],
                               "failed": {f"/{folder}/": f"unreadable: {type(exc).__name__}: {exc}"}}
                continue
            for rec in flat:
                uuid = rec.get("uuid")
                if not uuid:
                    skipped.append("<no uuid>")          # not addressable — leave it exactly where it is
                    continue
                where = _flat_path(folder, uuid)
                ytype = rec.get("ytype")
                if not ytype:
                    # Every record yObj carries its own ytype; one that does not is not a record this
                    # understands, and guessing from the folder would re-file it under a type it may not
                    # validate against. Left exactly where it is, and reported.
                    skipped.append(where)
                    continue
                try:
                    if self._tree.has_path(_uuid_shard(folder, uuid)):
                        # A SHARDED TWIN ALREADY EXISTS, and it is the one every reader already prefers
                        # (`_dedup_records`: sharded wins). Re-filing the flat copy over it would promote a
                        # STALE record over the live one and then retire the evidence — a retired project
                        # coming back active, reported as a clean move. The flat leaf is redundant, so
                        # retire it (what `sweep_flat_record_leaves` does with this same state) and take no
                        # position on which version is right. That decision is the readers', and they made
                        # it already.
                        if not dry_run:
                            self._retire_leaf(where)
                        retired.append(where)
                        continue
                    if dry_run:
                        self._dry_validate(rec)
                    else:
                        self._file_sharded_record(rec, folder, ytype, signer=signer,
                                                  committed_at=committed_at, anchor=False)
                except Exception as exc:                  # noqa: BLE001 — reported per record, never fatal
                    failed[where] = f"{type(exc).__name__}: {exc}"
                    continue
                moved.append(where)
            if moved or retired or skipped or failed:
                out[folder] = {"moved": moved, "retired": retired,
                               "skipped": skipped, "failed": failed}
        # Anchor on PENDING WORK, not on a success counter. `_file_sharded_record` files the sharded leaf
        # and retires the flat twin as two acts, so a failure between them stages an `added` delta while no
        # record counts as moved — and a run gated on the counter would return leaving that delta dirty for
        # the next unrelated `anchor()` to commit. Whatever landed gets committed; whatever failed is in
        # `failed`.
        if self._pending and not dry_run:
            self.anchor(signer=signer, committed_at=committed_at)
        return out

    def sweep_flat_record_leaves(self, *, signer: Any, committed_at: str, folders: Any = None,
                                 dry_run: bool = False) -> dict:
        """Retire the pre-shard FLAT leaves that a sharded leaf for the same uuid now shadows — the one-time
        per-book cleanup of the layout change, ONE anchor for the whole sweep. Returns
        `{folder: {"retired": [path, …], "kept": [path, …]}}`; `dry_run=True` reports without writing.

        A flat leaf whose uuid has NO sharded twin is KEPT, never retired — that record exists ONLY at the
        flat path, so retiring it would drop the record (a lone flat `projects/<uuid>.yobj` is exactly this
        case). It is harmless where it is: with nothing to shadow it, the reader
        returns it normally, and the next re-file MOVES it (`_file_sharded_record` retires the twin it
        creates). Deliberately NOT a migration: it re-files nothing and re-seals nothing, so it cannot
        rewrite a record it does not fully understand.

        Idempotent — a second run retires nothing (the twins are gone), so it is safe to re-run per book."""
        out: dict = {}
        retired_any = False
        for folder in (folders if folders is not None else SHARDED_RECORD_FOLDERS):
            sharded, flat = self._split_record_leaves(folder)
            covered = {r.get("uuid") for r in sharded if r.get("uuid")}
            retired, kept = [], []
            for rec in flat:
                uuid = rec.get("uuid")
                path = _flat_path(folder, uuid) if uuid else None
                if uuid and uuid in covered and path and self._tree.has_path(path):
                    retired.append(path)
                    if not dry_run:
                        self._retire_leaf(path)
                        retired_any = True
                else:
                    kept.append(path or "(malformed: no uuid)")
            if retired or kept:
                out[folder] = {"retired": retired, "kept": kept}
        if retired_any:
            self.anchor(signer=signer, committed_at=committed_at)
        return out

    # ---- agents (the operator's autonomous-agent registry — book-local `agent` type) -----------------

    def define_agent_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `agent` yType (once). Anchors. Returns the type leaf kuri."""
        from .agents import AGENT_LOCAL_TYPE
        return self._define_record_type(AGENT_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_agent_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `agent` yType — the call every agent write makes first, so an
        `AGENT_LOCAL_TYPE` `$version` bump actually reaches a book an older build provisioned. See
        `_ensure_record_type`; `define_agent_type` is the version-blind founding-time twin."""
        from .agents import AGENT_LOCAL_TYPE
        return self._ensure_record_type(AGENT_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_agent(self, agent_yobj: dict, *, signer: Any, committed_at: str) -> tuple[str, str]:
        """Record an `agent` yObj (from `physical.agents.build_agent`) at `agents/<aa>/<bb>/<uuid>.yobj` (uuid-sharded); re-filing the
        same uuid supersedes. Returns `(kuri, path)`."""
        self.ensure_agent_type(signer=signer, committed_at=committed_at)
        return self._file_sharded_record(agent_yobj, AGENTS_FOLDER, "/ytypes/agent/",
                                         signer=signer, committed_at=committed_at)

    def list_agents(self) -> list[dict]:
        """The operator's agent definitions (decrypted yObjs) — check which `run_as_loop` agents are running."""
        return self._list_sharded_records(AGENTS_FOLDER)

    # ---- cloud-run services (the orchestration records) -------

    def define_cloudrun_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `cloudrun_service` yType (once, at custodian setup) — the agent-pattern
        record for the Cloud Run services/applications this custodian runs. Anchors. Returns the leaf kuri."""
        from .cloudrun import CLOUDRUN_LOCAL_TYPE
        return self._define_record_type(CLOUDRUN_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_cloudrun_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `cloudrun_service` yType — the call every service-record write
        makes first, so a `CLOUDRUN_LOCAL_TYPE` `$version` bump reaches an existing custodian inventory.
        Replaces `commission.commission_cloudrun`'s if-absent-only `try resolve / except NotInTree` (which is
        exactly why the bump was inert). See `_ensure_record_type`."""
        from .cloudrun import CLOUDRUN_LOCAL_TYPE
        return self._ensure_record_type(CLOUDRUN_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_cloudrun_service(self, service_yobj: dict, *, signer: Any, committed_at: str,
                              anchor: bool = True) -> tuple:
        """Record a `cloudrun_service` yObj — at `deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj`
        when it names BOTH its owning project and the codebook it was deployed from, else at the legacy
        `cloudrun/<aa>/<bb>/<uuid>.yobj`. Either way re-filing supersedes (status flips, tier promotions,
        re-deploys); the FOOTPRINT reconcile covers both.

        The deployment placement is what makes the codebook edge STRUCTURAL — see `_deployment_path`. A
        record that gains a `code_book` on a later re-file MOVES: the new leaf is filed and its legacy twins
        (both the sharded `cloudrun/<aa>/<bb>/<uuid>.yobj` and any surviving pre-shard flat one) are retired
        in the same commit, so the record is never present twice and `list_cloudrun_services` never returns a
        stale copy alongside the fresh one.

        A record with no `code_book` keeps its old path, unchanged and unmigrated — the missing edge is a
        FINDING for the audit (`physical.app_fleet.fleet`'s `unlinked_services`), never something to invent a
        value for. Returns (kuri, path)."""
        from .cloudrun import CLOUDRUN_YTYPE, check_cloudrun_record
        # THE VOCABULARIES, BEFORE ANY WRITE — including before the type upgrade, which writes a type leaf
        # and an anchor (an earlier lesson: a refused write that has already bumped the book's type falsified
        # the promise that a rejected change never touches the tree). This is the type's OWN checker, the
        # same one `build_cloudrun_service` runs, because this filer knows exactly what it is filing; the
        # registry indirection is for the GENERIC writer (`put_asset`), which cannot name a type.
        #
        # It matters here more than on `/ytypes/service/`: `footprint` maps these records into the
        # `services` folder, so most of what the audit calls a service is this type.
        check_cloudrun_record(service_yobj)
        self.ensure_cloudrun_type(signer=signer, committed_at=committed_at)
        # THE SUPERSEDE SET IS SYMMETRIC, AND IT IS KEYED ON THE RECORD'S IDENTITY, NOT ON A PLACEMENT.
        # A service's uuid is `uuid5(provider_ref)`, but its deployment placement keys on
        # (project_uuid, code_book) — so one identity can address MANY leaves, one per codebook it was
        # ever deployed from, and a redeploy from a different codebook would otherwise leave the old leaf
        # standing. That is not a tidiness problem: the reader would then have two records for one service
        # and could answer "which codebook is running?" with the one that is no longer running, through
        # the very mechanism added to answer it. The same applies in reverse — a re-file that DROPS the
        # edge lands at the legacy path and must retire the deployment leaf it moved off, or the stale
        # deployment leaf shadows the fresh legacy one and a retirement becomes invisible.
        #
        # So both branches retire every OTHER leaf carrying this uuid. Finding them costs a read of the
        # deployment records; that is deliberate. A cheaper scan scoped to the record's own project would
        # miss a service that moved BETWEEN projects, and a stray that the write path cannot see is a
        # wrong answer the audit reports with confidence. This runs on a deploy, which already spends
        # seconds in gcloud — completeness is worth more here than the read.
        path, supersedes = self._cloudrun_placement(service_yobj)
        return self._file_superseding(service_yobj, path, CLOUDRUN_YTYPE, supersedes=supersedes,
                                      signer=signer, committed_at=committed_at, anchor=anchor)

    def _cloudrun_placement(self, service_yobj: dict) -> tuple:
        """`(path, supersedes)`: where `file_cloudrun_service` files this record, and every other leaf path it may
        retire in the same commit (its legacy twins and any deployment-placed stray carrying its uuid)."""
        from .cloudrun import CLOUDRUN_FOLDER
        project_uuid, code_book = service_yobj.get("project_uuid"), service_yobj.get("code_book")
        service, uuid = service_yobj.get("service"), service_yobj["uuid"]
        strays = self._deployment_leaves_for(uuid)
        if not (project_uuid and code_book):
            return (_uuid_shard(CLOUDRUN_FOLDER, uuid),
                    (_flat_path(CLOUDRUN_FOLDER, uuid), *strays))
        return (_deployment_path(project_uuid, code_book, service),
                (_uuid_shard(CLOUDRUN_FOLDER, uuid), _flat_path(CLOUDRUN_FOLDER, uuid), *strays))

    def plan_cloudrun_filing(self, service_yobj: dict) -> dict:
        """What `file_cloudrun_service` WOULD do, written nowhere: `{path, retires, occupied_by}`. `retires` are the
        other leaves of this record that would go in the same commit; `occupied_by` is the uuid of a DIFFERENT record
        already at `path` (filing would overwrite it), else None."""
        self._ensure_current()
        path, supersedes = self._cloudrun_placement(service_yobj)
        occupied = None
        if self._tree.has_path(path):
            other = json.loads(self._tree.retrieve(path, key=self.key)).get("uuid")
            occupied = other if other != service_yobj["uuid"] else None
        return {"path": path, "retires": sorted(p for p in supersedes if p != path and self._tree.has_path(p)),
                "occupied_by": occupied}

    def _deployment_leaves_for(self, uuid: str) -> tuple:
        """Every deployment-placed leaf PATH whose record carries `uuid`. The placement path holds the
        project and the codebook but not the record's identity, so this cannot be answered by matching
        paths — the records have to be read. An absent folder is an empty result, never an error.

        THIS READ IS DELIBERATELY UNGUARDED. An absent folder already reads as an empty list — `read_subtree`
        catches `NotInTree` — so there is no "nothing deployed yet" case to swallow, and a `try/except` here
        would be dead for its stated purpose while live for every real fault. That matters more than usual
        because of what this result is USED for: a stray this call fails to see is a stale leaf nobody
        retires, and `list_cloudrun_services` has no tiebreak between two deployment leaves of one uuid, so
        the reader cannot recover from it — it would return the STALE record and nothing would look wrong.
        `read_subtree` refuses to quietly drop a leaf it cannot open, on purpose; a writer that overrode that
        decision would turn a loud read failure into a silently wrong ledger."""
        self._ensure_current()
        leaves = self._tree.read_subtree(f"/{DEPLOYMENT_FOLDER}/", key=self.key, match=_is_record_leaf)
        return tuple(path for path, blob in leaves if json.loads(blob).get("uuid") == uuid)

    def list_cloudrun_services(self, *, status: Any = None) -> list:
        """The custodian's service records — the "what am I running?" surface the footprint matches.

        The UNION of the two placements: the deployment-placed records (`deployments/`) and the legacy
        `cloudrun/`-placed ones (themselves already the sharded ∪ pre-shard-flat union), deduped by record
        `uuid` with the DEPLOYMENT-placed leaf winning. A service must never disappear from this list
        because it moved, and must never appear twice while it is mid-move. Filtering runs AFTER the dedup
        for the `_list_sharded_records` reason: a `where` that drops the fresh record must not thereby
        promote its stale twin into the answer."""
        from .cloudrun import CLOUDRUN_FOLDER
        sharded, flat = self._split_record_leaves(CLOUDRUN_FOLDER)
        out = self._dedup_records(self._read_deployment_services(), [*sharded, *flat])
        return [r for r in out if status is None or r.get("status") == status]

    def _read_deployment_services(self, project_uuid: Optional[str] = None) -> list:
        """The deployment-placed service records — one project's (`_deployment_dir`, the O(project) read) or
        every project's. An absent directory (nothing deployed yet) is an empty list, never an error."""
        self._ensure_current()
        root = _deployment_dir(project_uuid) if project_uuid is not None else f"/{DEPLOYMENT_FOLDER}/"
        return [json.loads(blob) for _path, blob in
                self._tree.read_subtree(root, key=self.key, match=_is_record_leaf)]

    def services_for_project(self, project_uuid: str) -> list:
        """Every service deployed FOR one project — read straight out of that project's own directory, so
        it costs O(that project's services) rather than a scan of every service the custodian runs. Only
        deployment-placed records can answer here; a legacy record with no `code_book` has no home under a
        project and is reported by the audit instead of being silently folded in."""
        return self._read_deployment_services(project_uuid)

    def service_for_codebook(self, project_uuid: str, code_book: str) -> Optional[dict]:
        """THE service running `code_book` for `project_uuid`, or None — a direct path read, no listing and
        no filtering, because the placement puts the answer at a computable path. This is the ledger
        answering "which service is running this codebook?"."""
        self._ensure_current()
        path = _deployment_path(project_uuid, code_book)
        if not self._tree.has_path(path):
            return None
        return json.loads(self._tree.retrieve(path, key=self.key))

    def service_for(self, project_uuid: str, code_book: str, service: str) -> Optional[dict]:
        """The NAMED service `service` built from `code_book` for `project_uuid`, or None — the
        `service_for_codebook` point read for the `…/<code_book>/<service>/service.yobj` placement
        (cloudrun_service 1.8.0), where one codebook builds several services. `service_for_codebook`
        keeps answering for records filed without a `service`."""
        self._ensure_current()
        path = _deployment_path(project_uuid, code_book, service)
        if not self._tree.has_path(path):
            return None
        return json.loads(self._tree.retrieve(path, key=self.key))

    # ---- configured services (config-in-inventory) ----------

    def define_service_config_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `service_config` yType (once, at deployment setup) — the
        config-bearing service record that makes the inventory book the single source of truth.
        Anchors. Returns the leaf kuri. Mirrors `define_cloudrun_type`."""
        from .service_config import SERVICE_CONFIG_LOCAL_TYPE
        return self._define_record_type(SERVICE_CONFIG_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_service_config_type(self, *, signer: Any, committed_at: str,
                                   anchor: bool = True) -> Optional[str]:
        """Register-or-UPGRADE the book-local `service_config` yType — called by `file_service_config`
        before every write, so a `SERVICE_CONFIG_LOCAL_TYPE` `$version` bump (1.1.0, the deploy spec) reaches
        an existing inventory, and a book that never registered the type at all (nothing on the write path
        did before 1.1.0) learns it. `anchor=False` stages the type leaf into the caller's batch. Mirrors
        `ensure_cloudrun_type`; see `_ensure_record_type`."""
        from .service_config import SERVICE_CONFIG_LOCAL_TYPE
        return self._ensure_record_type(SERVICE_CONFIG_LOCAL_TYPE, signer=signer, committed_at=committed_at,
                                        anchor=anchor)

    def file_service_config(self, service_yobj: dict, *, signer: Any, committed_at: str,
                            anchor: bool = True) -> tuple:
        """Record a `service_config` yObj at `service_config/<aa>/<bb>/<uuid>.yobj` (uuid on canonical id → re-provision
        SUPERSEDES). `anchor=False` defers to the caller's batch (`record_growth`). Returns (kuri, path).

        The vocabularies are checked first, before any write. This type `inherits_from: ["/ytypes/service/"]`,
        so the checker it runs is `/ytypes/service/`'s own — the inherited vocabulary enforced by the
        inherited checker, rather than a third copy of the same two tuples.

        Then the deploy-spec walls (`service_config.service_config_refusal` — no secret-shaped env value,
        secrets by NAME, one digest-pinned code source), the SAME checker `build_service_config` runs, so a
        hand-built record cannot route around the builder. Both run BEFORE the type upgrade, which writes a
        type leaf (an earlier lesson in `file_cloudrun_service`: a refused write must not have touched the book).
        The upgrade then joins this write's batch: under `anchor=False` it stages, never anchors alone."""
        from content.service import check_service_record
        from .service_config import SERVICE_CONFIG_FOLDER, SERVICE_CONFIG_YTYPE, check_service_config
        check_service_record(service_yobj)
        # The public-hex exemption (the chain genesis is not a key) comes from THIS inventory's own
        # deployment_config — never from the caller, who therefore cannot widen it.
        check_service_config(service_yobj, public_hex=self.public_hex())
        self.ensure_service_config_type(signer=signer, committed_at=committed_at, anchor=anchor)
        return self._file_sharded_record(service_yobj, SERVICE_CONFIG_FOLDER, SERVICE_CONFIG_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def service_config_kuri(self, uuid: str) -> Optional[str]:
        """The LEAF kuri of the `service_config` record `uuid` (its sharded leaf, else a surviving flat one),
        or None when it is not in the tree. A deploy that applies a spec stamps `spec: {uuid, kuri}` on the
        observed `cloudrun_service`, so the record names the exact VERSION of the spec it
        applied — the uuid alone names the spec, not which of its versions."""
        from content import navigate
        from .service_config import SERVICE_CONFIG_FOLDER
        self._ensure_current()
        root = self._tree.root_kuri
        if not root:
            return None
        for path in (_uuid_shard(SERVICE_CONFIG_FOLDER, uuid), _flat_path(SERVICE_CONFIG_FOLDER, uuid)):
            if self._tree.has_path(path):
                try:
                    return navigate.resolve(self._tree.store, root, path)
                except navigate.NotInTree:
                    return None
        return None

    def list_service_configs(self, *, status: Any = None, service_kind: Any = None) -> list:
        """The deployment's config-bearing service records — the control plane services resolve startup config
        from (`config_from_book`) and the custodian's service runner renders runners from (`render_runner`)."""
        from .service_config import SERVICE_CONFIG_FOLDER
        return self._list_sharded_records(SERVICE_CONFIG_FOLDER,
                                  where=lambda r: (status is None or r.get("status") == status)
                                  and (service_kind is None or r.get("service_kind") == service_kind))

    # ---- channel configs (per-mnembook operating policy) --------

    def define_channel_config_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `channel_config` yType (once) — the custodian's per-mnembook operating
        policy, the source of truth that `publish_channel_config` mirrors to each channel's
        functional_metadata. Anchors. Mirrors `define_service_config_type`."""
        from .channel_config import CHANNEL_CONFIG_LOCAL_TYPE
        return self._define_record_type(CHANNEL_CONFIG_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_channel_config(self, config_yobj: dict, *, signer: Any, committed_at: str,
                            anchor: bool = True) -> tuple:
        """Record a `channel_config` yObj at `channel_config/<aa>/<bb>/<uuid>.yobj` (uuid on target_book → re-config
        SUPERSEDES). The PUBLISH to functional_metadata is a separate step (`publish_channel_config`)."""
        from .channel_config import CHANNEL_CONFIG_FOLDER, CHANNEL_CONFIG_YTYPE
        return self._file_sharded_record(config_yobj, CHANNEL_CONFIG_FOLDER, CHANNEL_CONFIG_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def list_channel_configs(self, *, status: Any = None) -> list:
        """The custodian's per-mnembook policy records — the source of truth `publish_channel_config` mirrors."""
        from .channel_config import CHANNEL_CONFIG_FOLDER
        return self._list_sharded_records(CHANNEL_CONFIG_FOLDER,
                                  where=lambda r: status is None or r.get("status") == status)

    # ---- app_runtime (the runtime binding for a mnem application) ----

    def define_app_runtime_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `app_runtime` yType (once) — the custodian's binding of a mnem application
        runtime to its code + data books + environments. The custodian holds this; the rebuilder + install
        flow read it. Anchors. Mirrors `define_channel_config_type`."""
        from .app_runtime import APP_RUNTIME_LOCAL_TYPE
        return self._define_record_type(APP_RUNTIME_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_app_runtime(self, runtime_yobj: dict, *, signer: Any, committed_at: str,
                         anchor: bool = True) -> tuple:
        """Record an `app_runtime` yObj at `app_runtime/<aa>/<bb>/<uuid>.yobj` (uuid on app_id → re-authoring SUPERSEDES,
        e.g. a promotion re-files with the mainnet env). The custodian's source of truth for a runtime binding."""
        from .app_runtime import APP_RUNTIME_FOLDER, APP_RUNTIME_YTYPE
        return self._file_sharded_record(runtime_yobj, APP_RUNTIME_FOLDER, APP_RUNTIME_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def list_app_runtimes(self) -> list:
        """The custodian's app_runtime records — the rebuilder + install/promote flows read these."""
        from .app_runtime import APP_RUNTIME_FOLDER
        return self._list_sharded_records(APP_RUNTIME_FOLDER)

    # ---- deployment config (the general config: chain genesis + RPCs + core endpoints — SINGLETON) ------

    def define_deployment_config_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `deployment_config` yType (once). Anchors. Returns the type leaf kuri."""
        from .deployment_config import DEPLOYMENT_CONFIG_LOCAL_TYPE
        return self._define_record_type(DEPLOYMENT_CONFIG_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_deployment_config_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `deployment_config` yType, so the 1.1.0 `code` property reaches
        a custodian book that holds the 1.0.0 doc (strict validation against the book's own copy refuses a
        property it does not declare). `file_deployment_config` calls it first. See `_ensure_record_type`."""
        from .deployment_config import DEPLOYMENT_CONFIG_LOCAL_TYPE
        return self._ensure_record_type(DEPLOYMENT_CONFIG_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_deployment_config(self, config_yobj: dict, *, signer: Any, committed_at: str,
                               anchor: bool = True) -> tuple:
        """Record the SINGLETON `deployment_config` (from `deployment_config.build_deployment_config`) at
        `deployment_config/<singleton-uuid>.yobj` — re-filing supersedes the one record (an RPC rotation /
        backup add). Returns (kuri, path).

        DELIBERATELY NOT uuid-sharded — the ONE record folder that isn't, on two counts that no other
        folder shares. (1) It holds exactly ONE leaf forever (`_SINGLETON_UUID`), so there is nothing to fan
        out: sharding buys literally nothing here. (2) Its reader is a SEPARATE method with its OWN literal
        path (`read_deployment_config`), so the write and the read are coupled only by both spelling the
        path out — moving one silently breaks the other. Contrast the gated folders (`domain_mappings`,
        `held_domains`, `email_routes`), which ARE sharded: their point lookup lives in the same method as
        the write and now goes through `_read_sharded_record`, so the two cannot drift apart."""
        from .deployment_config import DEPLOYMENT_CONFIG_FOLDER, DEPLOYMENT_CONFIG_YTYPE, code_block
        # the vocabulary before any write (the `file_cloudrun_service` order): a malformed `code` must not
        # leave a type upgrade behind it
        code_block(config_yobj)
        # register-or-upgrade first, so a book holding the 1.0.0 doc (no `code`) accepts a 1.1.0 record
        self.ensure_deployment_config_type(signer=signer, committed_at=committed_at)
        return self._file_record(config_yobj, f"/{DEPLOYMENT_CONFIG_FOLDER}/{config_yobj['uuid']}.yobj",
                                 DEPLOYMENT_CONFIG_YTYPE, signer=signer, committed_at=committed_at, anchor=anchor)

    def public_hex(self) -> tuple:
        """The public hex values this deployment records — its chain genesis (64-hex, from `deployment_config`)
        and its held apexes' Cloudflare zone ids (32-hex, from active `held_domain` records) — normalised: what
        the deploy-spec wall accepts as NOT a secret. Empty when none is recorded."""
        from .service_config import public_hex_from_deployment_config, public_hex_from_held_domains
        return (public_hex_from_deployment_config(self.read_deployment_config())
                + public_hex_from_held_domains(self.list_held_domains()))

    def read_deployment_config(self) -> Optional[dict]:
        """The deployment's general config (chain genesis + RPCs + core endpoints), or None if unset — a
        point lookup at the singleton path (no walk)."""
        from content.navigate import NotInTree
        from .deployment_config import DEPLOYMENT_CONFIG_FOLDER, _SINGLETON_UUID
        self._ensure_current()
        path = f"/{DEPLOYMENT_CONFIG_FOLDER}/{_SINGLETON_UUID}.yobj"
        try:
            if not self._tree.has_path(path):
                return None
        except NotInTree:
            return None
        return json.loads(self._tree.retrieve(path, key=self.key))

    # ---- service health (the custodian loop's per-service liveness — rolled up per app by app_fleet) ----

    def define_service_health_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `service_health` yType (once). Anchors. Returns the type leaf kuri."""
        from .service_health import SERVICE_HEALTH_LOCAL_TYPE
        return self._define_record_type(SERVICE_HEALTH_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_service_health(self, health_yobj: dict, *, signer: Any, committed_at: str,
                            anchor: bool = True) -> tuple:
        """Record a `service_health` (from `service_health.build_service_health`) at
        `service_health/<aa>/<bb>/<uuid>.yobj` (uuid on provider_ref → each cycle's write supersedes). Returns (kuri, path)."""
        from .service_health import SERVICE_HEALTH_FOLDER, SERVICE_HEALTH_YTYPE
        return self._file_sharded_record(health_yobj, SERVICE_HEALTH_FOLDER, SERVICE_HEALTH_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def list_service_health(self) -> list:
        """The custodian's last-observed health per service — the loop's supervision surface, rolled up per
        app by `app_fleet.fleet(health=…)`."""
        from .service_health import SERVICE_HEALTH_FOLDER
        return self._list_sharded_records(SERVICE_HEALTH_FOLDER)

    # ---- service install (auto-update S3: what build each service runs, as the running service confirmed it) --

    def ensure_service_install_type(self, *, signer: Any, committed_at: str, anchor: bool = True) -> Optional[str]:
        """Register-or-upgrade the book-local `service_install` yType (see `_ensure_record_type`)."""
        from .service_install import SERVICE_INSTALL_LOCAL_TYPE
        return self._ensure_record_type(SERVICE_INSTALL_LOCAL_TYPE, signer=signer, committed_at=committed_at,
                                        anchor=anchor)

    def file_service_install(self, yobj: dict, *, signer: Any, committed_at: str, anchor: bool = True) -> tuple:
        """Record a `service_install` (from `service_install.build_service_install`) at
        `service_install/<aa>/<bb>/<uuid>.yobj` (uuid on deployment + service: a re-install supersedes). Returns
        (kuri, path)."""
        from .service_install import SERVICE_INSTALL_FOLDER, SERVICE_INSTALL_YTYPE
        return self._file_sharded_record(yobj, SERVICE_INSTALL_FOLDER, SERVICE_INSTALL_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def list_service_install(self) -> list:
        """Every `service_install` in the book, one per (deployment, service)."""
        from .service_install import SERVICE_INSTALL_FOLDER
        return self._list_sharded_records(SERVICE_INSTALL_FOLDER)

    # ---- project registry + book ownership (every book has a project) --

    def define_project_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `project` yType (once) — the bootstrap registration record (renamed from
        `application`)."""
        from .app_registry import PROJECT_LOCAL_TYPE
        return self._define_record_type(PROJECT_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_project_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `project` yType — the `ensure_book_registration_type` twin.
        A ledger provisioned before 1.1.0 holds the 1.0.0 doc and rejects a `namespace_channel` (strict
        validation against the book's own copy) until this upgrades it in place. Call it before re-filing an
        EXISTING project with a new field (N2's re-parenting). Returns the type leaf kuri when it wrote one,
        else None. See `_ensure_record_type`."""
        from .app_registry import PROJECT_LOCAL_TYPE
        return self._ensure_record_type(PROJECT_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_project(self, project_yobj: dict, *, signer: Any, committed_at: str, anchor: bool = True) -> tuple:
        """Register a project (from `app_registry.build_project`) at `projects/<aa>/<bb>/<uuid>.yobj` (uuid on
        project_id → supersede). Returns (kuri, path)."""
        from .app_registry import PROJECT_FOLDER, PROJECT_YTYPE
        return self._file_sharded_record(project_yobj, PROJECT_FOLDER, PROJECT_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def list_projects(self, *, include_legacy: bool = True) -> list:
        """The registered projects (the owning entities for books + infra). Compat: also reads
        legacy `application` records and normalizes them (project_id/project_uuid surfaced), so pre-rename
        registries still resolve. A native `project` wins over a legacy record for the same project_id."""
        from .app_registry import PROJECT_FOLDER, APPLICATION_FOLDER, normalize_project
        out = list(self._list_sharded_records(PROJECT_FOLDER))
        if include_legacy:
            seen = {r.get("project_id") for r in out}
            for legacy in self._list_sharded_records(APPLICATION_FOLDER):
                n = normalize_project(legacy)
                if n.get("project_id") not in seen:
                    out.append(n)
        return out

    # ---- legacy `application` registry (DEPRECATED — Phase 4; kept so pre-rename records resolve) -------

    def define_application_type(self, *, signer: Any, committed_at: str) -> str:
        """DEPRECATED — define the legacy book-local `application` yType. Use `define_project_type`."""
        from .app_registry import APPLICATION_LOCAL_TYPE
        return self._define_record_type(APPLICATION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_application(self, app_yobj: dict, *, signer: Any, committed_at: str, anchor: bool = True) -> tuple:
        """DEPRECATED — file a legacy `application` record at `applications/<aa>/<bb>/<uuid>.yobj`. Use `file_project`."""
        from .app_registry import APPLICATION_FOLDER, APPLICATION_YTYPE
        return self._file_sharded_record(app_yobj, APPLICATION_FOLDER, APPLICATION_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def list_applications(self) -> list:
        """DEPRECATED — the legacy `application` records only. Use `list_projects` (reads both). Kept for
        callers that specifically want the un-normalized legacy folder."""
        from .app_registry import APPLICATION_FOLDER
        return self._list_sharded_records(APPLICATION_FOLDER)

    def define_book_registration_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `book_registration` yType (supersede in place, version-blind) — a book's
        ownership by a project. Prefer `ensure_book_registration_type` on a write path."""
        from .app_registry import BOOK_REGISTRATION_LOCAL_TYPE
        return self._define_record_type(BOOK_REGISTRATION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_book_registration_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `book_registration` yType — the call every registration write
        makes first. Returns the type leaf kuri when it wrote one (a fresh ledger, or one carrying a doc
        older than `BOOK_REGISTRATION_LOCAL_TYPE["$version"]`), else None. See `_ensure_record_type`."""
        from .app_registry import BOOK_REGISTRATION_LOCAL_TYPE
        return self._ensure_record_type(BOOK_REGISTRATION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_book_registration(self, reg_yobj: dict, *, signer: Any, committed_at: str,
                               anchor: bool = True) -> tuple:
        """Record a book's ownership (from `app_registry.build_book_registration`) in the GROUPED layout
        `book_registrations/<aa>/<bb>/<project_uuid>/<book_uuid>.yobj` — the record's owning `project_uuid`
        shards + names a per-project subfolder, `book_uuid` names the leaf inside it. So one project's books
        list from a single folder (`list_book_registrations(project_uuid=…)`), an O(project) read instead of
        an O(all-books) scan. Both keys must be present (a registration names both its book and its owning
        project); fail loud otherwise rather than misfile. Returns (kuri, path)."""
        from .app_registry import BOOK_REGISTRATION_YTYPE
        return self._file_record(reg_yobj, self._book_registration_path(reg_yobj), BOOK_REGISTRATION_YTYPE,
                                 signer=signer, committed_at=committed_at, anchor=anchor)

    @staticmethod
    def _book_registration_path(reg_yobj: dict) -> str:
        """Where `file_book_registration` files this record."""
        from .app_registry import BOOK_REGISTRATION_FOLDER, namespace_books_group
        project_uuid = reg_yobj.get("project_uuid")
        book_uuid = reg_yobj.get("book_uuid")
        # A book IN a namespace with NO project (D7, NS2b) is grouped under its namespace instead
        # (`namespace_books_group`): one folder per namespace's projectless books, as one per project.
        group = project_uuid
        if not group and reg_yobj.get("namespace_channel") is not None and not reg_yobj.get("project_id"):
            group = namespace_books_group(reg_yobj["namespace_channel"])
        if not group or not book_uuid:
            raise ValueError(
                "a book_registration must name its book_uuid and either its project_uuid or (with no project) "
                f"its namespace_channel to be grouped (got project_uuid={project_uuid!r}, "
                f"namespace_channel={reg_yobj.get('namespace_channel')!r}, book_uuid={book_uuid!r})")
        return _TAXONOMY.grouped_path(BOOK_REGISTRATION_FOLDER, group_key=group, leaf_key=book_uuid)

    def list_book_registrations(self, project_uuid: Optional[str] = None) -> list:
        """Book ownership records — the `books_by_app` ledger source. Deduped by `book_uuid` (a reg's
        identity — one owning project per book), the GROUPED copy preferred over any flat fallback.

        `project_uuid` given → that ONE project's registrations: its GROUPED dir (O(project)) UNIONed with
        the dual-read flat fallback (old flat leaves that name this project, until the migration lands).
        This is the key API the consumers will use. `project_uuid is None` → ALL registrations: the grouped
        tree UNIONed with the old flat folder."""
        if project_uuid is not None:
            grouped = self._read_grouped_registrations(project_uuid)
            # dual-read: drop the flat fallback once all tenants migrated. Match legacy leaves too:
            # an older registration has NO `project_uuid` field (only app_id/app_uuid), so a strict
            # `== project_uuid` would silently DROP it — and the old list-all-then-filter (project_id_of →
            # app_id fallback) included it. `_flat_reg_owner_matches` resolves each flat record's owner to
            # the canonical new-seed key, so a legacy book is still returned (else decommission could skip
            # archiving it — data loss; review finding F1).
            from .app_registry import project_id_of, project_uuid as _project_uuid_of_id

            def _flat_reg_owner_matches(rec: dict, pk: str) -> bool:
                if rec.get("project_uuid") == pk:
                    return True
                pid = project_id_of(rec)
                return pid is not None and _project_uuid_of_id(pid) == pk

            flat = [r for r in self._split_book_registrations()[1]
                    if _flat_reg_owner_matches(r, project_uuid)]
            return self._dedup_book_registrations(grouped, flat)
        grouped_all, flat_all = self._split_book_registrations()
        # dual-read: drop the flat fallback once all tenants migrated
        return self._dedup_book_registrations(grouped_all, flat_all)

    def walk_all_book_registrations(self) -> list:
        """Every book_registration in the GROUPED tree (all projects) — the O(all) counterpart to the
        per-project grouped read. The grouped leaves only (the flat leaves are the dual-read fallback,
        unioned in by `list_book_registrations`)."""
        return self._split_book_registrations()[0]

    def _read_grouped_registrations(self, project_uuid: str) -> list:
        """One project's registrations, read directly from its GROUPED dir
        (`/book_registrations/<aa>/<bb>/<project_uuid>`) — the O(project) read grouped placement buys.
        An absent group dir (no books yet) is an empty list, never an error."""
        from .app_registry import BOOK_REGISTRATION_FOLDER
        self._ensure_current()
        group_dir = _TAXONOMY.grouped_dir(BOOK_REGISTRATION_FOLDER, group_key=project_uuid)
        return [json.loads(blob) for _path, blob in
                self._tree.read_subtree(group_dir, key=self.key, match=_is_record_leaf)]

    def _split_book_registrations(self) -> tuple:
        """Walk `/book_registrations/` once and split its leaves by LAYOUT → `(grouped, flat)`. grouped =
        the new `<aa>/<bb>/<project_uuid>/<book_uuid>.yobj` leaves (≥4 path segments); flat = the old
        `<reg_uuid>.yobj` leaves (2 segments). The flat side is the dual-read fallback — a later change drops it
        (and this split collapses to a plain grouped read) once all tenants have migrated."""
        from .app_registry import BOOK_REGISTRATION_FOLDER
        return self._split_leaves_by_layout(BOOK_REGISTRATION_FOLDER)

    @staticmethod
    def _dedup_book_registrations(grouped: list, flat: list) -> list:  # noqa: C901
        """Union `grouped` + `flat`, deduped by `book_uuid` (a reg's identity — one owning project per
        book), the GROUPED copy winning. Grouped records go in first; a flat record is added only for a
        book_uuid the grouped side doesn't already cover. A record missing a book_uuid (malformed) is
        kept, keyed by its own object identity so it never silently collapses another."""
        by_book: dict = {}
        order: list = []
        grouped_keys: set = set()
        for i, rec in enumerate((*grouped, *flat)):
            bk = rec.get("book_uuid")
            key = bk if bk else (id(rec),)   # malformed (no book_uuid) → unique, never deduped away
            if key in by_book:
                # TWO GROUPED copies of one book: a channel taken from the POOL is re-filed ACTIVE under its new
                # project and its old copy RETIRED under the old one (plan §7). The ACTIVE copy wins — then
                # pooled, then retired — whatever order the tree walk met them in. A flat copy never displaces
                # a grouped one (grouped listed first, so it still wins the book_uuid).
                if i < len(grouped) and key in grouped_keys and \
                        _BOOK_STATUS_RANK.get(rec.get("status"), 9) < \
                        _BOOK_STATUS_RANK.get(by_book[key].get("status"), 9):
                    by_book[key] = rec
                continue
            by_book[key] = rec
            order.append(key)
            if i < len(grouped):
                grouped_keys.add(key)
        return [by_book[k] for k in order]

    # ---- namespace registrations (docs/namespaces-and-channel-pool-plan.md §12) ----------------------

    def define_namespace_registration_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `namespace_registration` yType (supersede in place, version-blind). Prefer
        `ensure_namespace_registration_type` on a write path."""
        from .app_registry import NAMESPACE_REGISTRATION_LOCAL_TYPE
        return self._define_record_type(NAMESPACE_REGISTRATION_LOCAL_TYPE, signer=signer,
                                        committed_at=committed_at)

    def ensure_namespace_registration_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `namespace_registration` yType — the call every namespace
        registration write makes first. Returns the type leaf kuri when it wrote one, else None. See
        `_ensure_record_type`."""
        from .app_registry import NAMESPACE_REGISTRATION_LOCAL_TYPE
        return self._ensure_record_type(NAMESPACE_REGISTRATION_LOCAL_TYPE, signer=signer,
                                        committed_at=committed_at)

    def file_namespace_registration(self, reg_yobj: dict, *, signer: Any, committed_at: str,
                                    anchor: bool = True) -> tuple:
        """Record a namespace (from `app_registry.build_namespace_registration`) at
        `namespaces/<aa>/<bb>/<uuid>.yobj` — the uuid-sharded record placement (`_file_sharded_record`,
        the taxonomy's `shard_path` with the id strategy), keyed by the registration uuid, which is
        deterministic on the channel, so re-filing a channel supersedes in place. `namespaces/` was born
        sharded (no flat era), so it is not in `SHARDED_RECORD_FOLDERS`. Returns (kuri, path)."""
        from .app_registry import NAMESPACE_REGISTRATION_FOLDER, NAMESPACE_REGISTRATION_YTYPE
        self._check_namespace_tree(reg_yobj)
        return self._file_sharded_record(reg_yobj, NAMESPACE_REGISTRATION_FOLDER,
                                         NAMESPACE_REGISTRATION_YTYPE,
                                         signer=signer, committed_at=committed_at, anchor=anchor)

    def _check_namespace_tree(self, reg: dict) -> None:
        """The TREE-CONSISTENCY gate `file_namespace_registration` runs before it writes: the ledger alone
        must be able to rebuild the namespace tree (plan §12), so it never accepts a record that contradicts
        the registrations already filed. Raises ValueError naming the contradiction.

        Always: the record is well formed (a positive int `channel_id`, the uuid derived from it, a valid
        path). For an ACTIVE record, against the other ACTIVE registrations:
          * no parent → the path has exactly ONE segment (it sits directly under the root);
          * a parent → that parent has an ACTIVE registration, and the path is the parent's path plus one
            segment;
          * no other channel holds the same path (one channel per record, by the uuid, so a channel can
            never be held twice);
          * re-pathing a channel that still has active children is refused (their paths would stop
            agreeing with it).
        Re-filing the SAME channel is a supersede in place and stays allowed; a RETIRED record is checked
        for form, and refused only while ACTIVE child namespaces still name it as their parent (retiring a
        namespace is never blocked by its OWN parent having gone first)."""
        from .app_registry import namespace_registration_uuid, validate_namespace_path
        channel = reg.get("channel_id")
        if isinstance(channel, bool) or not isinstance(channel, int) or channel <= 0:
            raise ValueError(f"a namespace_registration needs a positive integer channel_id (got {channel!r}) "
                             f"— build it with build_namespace_registration")
        if reg.get("uuid") != namespace_registration_uuid(channel):
            raise ValueError(f"a namespace_registration's uuid must be derived from its channel "
                             f"(ch{channel}) — build it with build_namespace_registration")
        path = validate_namespace_path(reg.get("path"))
        if reg.get("status", "active") != "active":
            # Retiring is checked for form, and for one thing more: a namespace that still has ACTIVE child
            # namespaces cannot be retired — they would be stranded under a parent the tree no longer has
            # (the runtime-108 pallet likewise refuses to unmark a namespace with children). Retire or move
            # the children first. A MISSING parent never blocks retiring.
            kids = [r for r in self.list_namespace_registrations(parent_channel=channel)
                    if r.get("channel_id") != channel]
            if kids:
                raise ValueError(f"ch{channel} ({path!r}) still has {len(kids)} active child namespace(s) "
                                 f"({', '.join(k.get('path') or '?' for k in kids)}) — retire or move them first")
            return
        active = [r for r in self.list_namespace_registrations() if r.get("channel_id") != channel]
        segments = path[1:].split("/")
        parent = reg.get("parent_channel")
        if parent is None:
            if len(segments) != 1:
                raise ValueError(f"namespace {path!r} (ch{channel}) names no parent_channel, so it sits directly "
                                 f"under the root and its path must have exactly one segment")
        else:
            holder = next((r for r in active if r.get("channel_id") == parent), None)
            if holder is None:
                raise ValueError(f"namespace {path!r} (ch{channel}) names parent_channel {parent}, which has no "
                                 f"ACTIVE namespace registration in this ledger — register the parent first")
            if path != f"{holder.get('path')}/{segments[-1]}":
                raise ValueError(f"namespace {path!r} (ch{channel}) is under ch{parent} ({holder.get('path')!r}), "
                                 f"so its path must be {holder.get('path')}/{segments[-1]}")
        clash = next((r for r in active if r.get("path") == path), None)
        if clash is not None:
            raise ValueError(f"namespace path {path!r} is already held by an ACTIVE registration on "
                             f"ch{clash.get('channel_id')} — two active namespaces cannot share a path")
        mine = [r for r in self.list_namespace_registrations(include_retired=True)
                if r.get("channel_id") == channel]
        if mine and mine[0].get("path") != path and any(r.get("parent_channel") == channel for r in active):
            raise ValueError(f"ch{channel} still has active child namespaces under {mine[0].get('path')!r}; "
                             f"moving it to {path!r} would leave their paths disagreeing with it")

    def list_namespace_registrations(self, parent_channel: Any = ALL_PARENTS, *,
                                     include_retired: bool = False) -> list:
        """The namespaces this custodian has registered, sorted by path.

        `parent_channel` left at its default (`ALL_PARENTS`) → every namespace; `None` → the top level
        (directly under the root, i.e. no `parent_channel`); an int → that namespace's direct children.
        Retired registrations are left out unless `include_retired`."""
        from .app_registry import NAMESPACE_REGISTRATION_FOLDER

        def keep(r: dict) -> bool:
            if not include_retired and r.get("status", "active") != "active":
                return False
            if parent_channel is ALL_PARENTS:
                return True
            return r.get("parent_channel") == parent_channel

        rows = self._list_sharded_records(NAMESPACE_REGISTRATION_FOLDER, where=keep)
        return sorted(rows, key=lambda r: (str(r.get("path", "")), r.get("channel_id") or 0))

    # ---- one ledger record, one anchor (docs/design/design-namespaces-toolbox.md) -----------------------

    def _once(self, stage: Callable[[], None], *, signer: Any, committed_at: str) -> str:
        """Run `stage` (which files with `anchor=False`) from the root the chain anchored and anchor ONCE, pinned to
        that root: a writer that landed in between makes the chain refuse it instead of being dropped. On any
        failure the staged change is dropped here too, so a retry never builds on it. Returns the anchor."""
        base = self.base_on_anchored()["anchored"] or ""
        try:
            stage()
            return self.anchor(signer=signer, committed_at=committed_at, from_root=base)
        except BaseException:
            try:
                self.roll_back_to_anchored()
            except Exception:  # noqa: BLE001 — the first failure is the one to report
                pass
            raise

    def file_book_registration_once(self, reg_yobj: dict, *, replaces: Optional[dict] = None, signer: Any,
                                    committed_at: str) -> str:
        """File a `book_registration`, with a needed type upgrade and the retirement of the copy it `replaces`, in ONE
        anchor. A book that belongs to no project is filed in its namespace's folder, so moving it changes its path:
        without `replaces` the old copy would stay ACTIVE beside the new one."""
        from .app_registry import BOOK_REGISTRATION_LOCAL_TYPE

        def stage() -> None:
            self._ensure_record_type(BOOK_REGISTRATION_LOCAL_TYPE, signer=signer, committed_at=committed_at,
                                     anchor=False)
            _kuri, path = self.file_book_registration(reg_yobj, signer=signer, committed_at=committed_at,
                                                      anchor=False)
            old = self._book_registration_path(replaces) if replaces else None
            if old and old != path and self._tree.has_path(old):
                self._retire_leaf(old)
        return self._once(stage, signer=signer, committed_at=committed_at)

    def file_namespace_registration_once(self, reg_yobj: dict, *, signer: Any, committed_at: str) -> str:
        """File a `namespace_registration` and a needed type upgrade in ONE anchor."""
        from .app_registry import NAMESPACE_REGISTRATION_LOCAL_TYPE

        def stage() -> None:
            self._ensure_record_type(NAMESPACE_REGISTRATION_LOCAL_TYPE, signer=signer, committed_at=committed_at,
                                     anchor=False)
            self.file_namespace_registration(reg_yobj, signer=signer, committed_at=committed_at, anchor=False)
        return self._once(stage, signer=signer, committed_at=committed_at)

    def file_project_once(self, project_yobj: dict, *, signer: Any, committed_at: str) -> str:
        """File a `project` and a needed type upgrade in ONE anchor."""
        from .app_registry import PROJECT_LOCAL_TYPE

        def stage() -> None:
            self._ensure_record_type(PROJECT_LOCAL_TYPE, signer=signer, committed_at=committed_at, anchor=False)
            self.file_project(project_yobj, signer=signer, committed_at=committed_at, anchor=False)
        return self._once(stage, signer=signer, committed_at=committed_at)

    # ---- the custodian's own temporary seats on sealed namespaces (`physical.temporary_seat`) -------------

    def file_temporary_seats(self, recs: list, *, signer: Any, committed_at: str) -> None:
        """File `temporary_seat` records in ONE commit, on the ledger as the chain holds it now. This session may have
        been opened long ago (and, on a self-hosted archive, beside another session on this same book), and
        whether a seat is noted is decided from the ledger as it stands. So: load the live
        root, build on it, PIN the anchor to it, and start over when another writer moved it meanwhile."""
        from .temporary_seat import TEMPORARY_SEAT_FOLDER, TEMPORARY_SEAT_LOCAL_TYPE, TEMPORARY_SEAT_YTYPE

        def stage() -> None:
            self._ensure_record_type(TEMPORARY_SEAT_LOCAL_TYPE, signer=signer, committed_at=committed_at,
                                     anchor=False)
            for rec in recs:
                self._file_sharded_record(dict(rec), TEMPORARY_SEAT_FOLDER, TEMPORARY_SEAT_YTYPE, signer=signer,
                                          committed_at=committed_at, anchor=False)
        self._on_live_root(stage, "temporary seat", signer=signer, committed_at=committed_at)

    def _on_live_root(self, stage: Callable[[], Any], what: str, *, signer: Any, committed_at: str) -> None:
        """Run `stage` (which files with `anchor=False`; `False` from it: this is there already) on the root the chain
        holds now, anchor once pinned to it, and start over when another writer moved it meanwhile."""
        if self._pending:
            raise RuntimeError(f"the ledger holds unanchored changes: a {what} is not noted on top of them")
        read, last = self.archiver.mnembook.channel_custodian_metadata, None
        for _attempt in range(6):
            base = read(self.channel_id) or ""
            if base and base != self.root_kuri:
                self.load(base)
            self._ensured = True
            try:
                if stage() is False:
                    return
            except BaseException:
                self.roll_back_to_anchored()
                raise
            try:
                self.anchor(signer=signer, committed_at=committed_at, from_root=base, summary=f"{what} note")
                return
            except Exception as exc:  # noqa: BLE001 — told apart by what the chain holds now
                live = read(self.channel_id) or ""
                if live == self.root_kuri:
                    self._pending = []
                    return                                       # it landed, then the call raised
                self.roll_back_to_anchored()
                if live == base:
                    raise                                        # nobody else wrote: a real refusal
                last = exc
        raise RuntimeError(f"the ledger kept changing: the {what} could not be noted") from last

    # ---- which channel was made for which request (`physical.channel_note`, `bootstrap.making`) -----------

    def file_channel_note(self, rec: dict, *, was: Optional[dict], signer: Any, committed_at: str) -> None:
        """File one `channel_note` over `was`, the note as the caller read it (None: there was none). Raises `NoteChanged`,
        with nothing written, when another try wrote it since."""
        from .channel_note import CHANNEL_NOTE_FOLDER, CHANNEL_NOTE_LOCAL_TYPE, CHANNEL_NOTE_YTYPE, NoteChanged, says

        def stage() -> Any:
            now = self._read_sharded_record(CHANNEL_NOTE_FOLDER, rec["uuid"])[0]
            if says(now) == says(rec):
                return False                                     # it landed before, and another writer came after
            if says(now) != says(was):
                raise NoteChanged("another try wrote the note meanwhile")
            self._ensure_record_type(CHANNEL_NOTE_LOCAL_TYPE, signer=signer, committed_at=committed_at, anchor=False)
            self._file_sharded_record(dict(rec), CHANNEL_NOTE_FOLDER, CHANNEL_NOTE_YTYPE, signer=signer,
                                      committed_at=committed_at, anchor=False)
        self._on_live_root(stage, "channel", signer=signer, committed_at=committed_at)

    def get_channel_note(self, key: str) -> Optional[dict]:
        """The note for `key`, from the ledger as this book has it loaded (`base_on_anchored` first)."""
        from .channel_note import CHANNEL_NOTE_FOLDER, channel_note_uuid
        self._ensure_current()                                   # a book not read yet holds no answer
        return self._read_sharded_record(CHANNEL_NOTE_FOLDER, channel_note_uuid(key))[0]

    def list_channel_notes(self) -> list:
        """Every `channel_note`, from the ledger as this book has it loaded (`base_on_anchored` first)."""
        from .channel_note import CHANNEL_NOTE_FOLDER
        self._ensure_current()
        return self._list_sharded_records(CHANNEL_NOTE_FOLDER)

    def list_design_marks(self) -> list:
        """The mark of every design, from the ledger as this book has it loaded (`base_on_anchored` first)."""
        from .design_mark import DESIGN_MARK_FOLDER
        self._ensure_current()
        return self._list_sharded_records(DESIGN_MARK_FOLDER)

    def list_temporary_seats(self, channel_id: Optional[int], *, open_only: bool = True) -> list:
        """The `temporary_seat` records of one namespace channel (None: of all), read from the ledger as the chain holds it now; by
        default only those no run has closed."""
        from .temporary_seat import TEMPORARY_SEAT_FOLDER
        if not self._pending:
            self.refresh()
        return self._list_sharded_records(
            TEMPORARY_SEAT_FOLDER, where=lambda r: (channel_id is None or r.get("channel_id") == int(channel_id))
            and (not open_only or r.get("status") == "open"))

    # ---- how far a namespace design has come (`physical.design_mark`) ---------------------------------------

    def file_design_mark(self, rec: dict, *, signer: Any, committed_at: str) -> bool:
        """Move one design's mark forward, in ONE anchor. False: the ledger says this already, and nothing is written.
        Raises `MarkRefused` for a move that goes back, or for a second job on a request whose first is not over: checked
        on the ledger the write is built on, and a writer that lands on the same mark in between makes the anchor refuse."""
        from .design_mark import DESIGN_MARK_FOLDER, DESIGN_MARK_LOCAL_TYPE, DESIGN_MARK_YTYPE, MarkRefused, follow
        self.base_on_anchored()
        if follow(rec, self._design_mark(rec["uuid"])) is None:
            return False

        def stage() -> None:
            new = follow(rec, self._design_mark(rec["uuid"]))
            if new is None:                            # another call filed it between the two reads
                raise MarkRefused("the ledger's mark of this design changed while it was written; read it again")
            self._ensure_record_type(DESIGN_MARK_LOCAL_TYPE, signer=signer, committed_at=committed_at, anchor=False)
            self._file_sharded_record(new, DESIGN_MARK_FOLDER, DESIGN_MARK_YTYPE, signer=signer,
                                      committed_at=committed_at, anchor=False)
        self._once(stage, signer=signer, committed_at=committed_at)
        return True

    def _design_mark(self, uuid: str) -> Optional[dict]:
        from .design_mark import DESIGN_MARK_FOLDER
        return self._read_sharded_record(DESIGN_MARK_FOLDER, uuid)[0]

    def get_design_mark(self, request_book: str, request_uuid: str, request_at: str) -> Optional[dict]:
        """The mark of one request's design, from the ledger as this book has it loaded (`base_on_anchored` first)."""
        from .design_mark import design_mark_uuid
        return self._design_mark(design_mark_uuid(request_book, request_uuid, request_at))

    # ---- domain mappings (the host→resource records) --------

    def define_domain_mapping_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `domain_mapping` yType (once, at custodian setup) — the agent-pattern
        record for every host→resource mapping the custodian runs under its OWN root domain(s). The
        custodian controls the root domain, so its inventory book is the AUTHORITY over what URL points
        where. Anchors. Returns the leaf kuri. Mirrors `define_cloudrun_type`."""
        from .domain_mapping import DOMAIN_MAPPING_LOCAL_TYPE
        return self._define_record_type(DOMAIN_MAPPING_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_domain_mapping_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `domain_mapping` yType — the call every mapping write makes
        first, so a `DOMAIN_MAPPING_LOCAL_TYPE` `$version` bump reaches an existing custodian inventory.
        Mirrors `ensure_cloudrun_type`; see `_ensure_record_type` for why the if-absent-only idiom it
        replaces made a bump inert AND made the first record carrying a new property unfileable."""
        from .domain_mapping import DOMAIN_MAPPING_LOCAL_TYPE
        return self._ensure_record_type(DOMAIN_MAPPING_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_domain_mapping(self, mapping_yobj: dict, *, signer: Any, committed_at: str,
                            held_domains: Any = None, custodian_override: bool = False) -> tuple:
        """Record a `domain_mapping` yObj (from `physical.domain_mapping.build_domain_mapping`) in the
        book's `domain_mappings/` area, then anchor — AFTER `domain_mapping.resolve_mapping_write` allows
        it. That ONE function holds the carries, the gates and their order; this method reads the EXISTING
        record for the same host (the deterministic uuid path), hands both to it, and raises
        `DomainMappingError` on any refusal it returns. `held_domains` (a set of the custodian's
        DNS-controlled apexes) scopes the write to a root the custodian actually holds — the caller SHOULD
        pass it (from the inventory `credentials/` DNS records, or explicitly).

        What that derivation enforces, all of it re-checked HERE at file time (defense in depth, the
        x:enum discipline — never trusted from the build, because this method accepts ANY dict): the two
        carry-forwards; the disposition-restatement refusal; the record's own rules (the closed
        vocabularies, the host-under-root_domain half of the scoping conjunction, the `uuid`↔`host`
        derivation, and the `managed_externally`-with-`service_yobj` contradiction); and the PERMANENCE
        gate — a `tier="mainnet"` host is permanently bound to its resource (no re-map, no retire, no
        demote), testnet is freely mutable, promotion testnet→mainnet is one-way.

        EVERY refusal is computed BEFORE any write, including before the type upgrade. A contradictory
        record that got in was a permanent wedge (`fulfil_retire_domain` rebuilds through the builder and
        so could never retire the host again); `domain_mapping.retire_carry` is the escape that keeps
        retiring available for a record that predates a rule.

        Strict-validated via the book-local resolver (`define_domain_mapping_type` must have run). Filed
        at `domain_mappings/<uuid>.yobj` — the uuid is deterministic on the normalized host, so a re-file
        of the same host SUPERSEDES (append-only history in the version trail). Returns `(kuri, path)`.
        Lives alongside — not inside — the 7 infra folders; the census/reconcile ignore it. Mirrors
        `file_cloudrun_service`.

        uuid-SHARDED like the other record folders — but note the COUPLING that makes that safe: the gate
        and the write must see the SAME record. The existing record is read by `_read_sharded_record`, which
        point-looks-up the sharded leaf AND falls back to the old flat one; a gate that read only the new
        path would go blind to an already-filed mapping and wave through the very re-map it exists to
        reject. The write then retires that flat twin, so the record MOVES onto the new layout under the
        gate's own decision. `test_record_folder_sharding.py` pins the coupling; do not decouple them."""
        from content.book_local_types import book_local_resolver
        from content.cascade import normalize_path
        from content.schema import validate_yobj
        from .domain_mapping import (DOMAIN_MAPPING_FOLDER, DOMAIN_MAPPING_LOCAL_TYPE,
                                     DOMAIN_MAPPING_YTYPE, resolve_mapping_write)

        self._ensure_current()
        # The record's identity is read before anything else can use it, so a malformed dict is REFUSED by
        # name here instead of surfacing as a bare `KeyError: 'uuid'` from the middle of a placement helper.
        if not mapping_yobj.get("uuid"):
            raise ValueError("a domain_mapping needs its uuid (the deterministic uuid5 of the normalized "
                             "host — build it with `domain_mapping.build_domain_mapping`)")
        # The gate's record + the path the write lands on, from ONE helper — the sharded leaf,
        # falling back to a surviving pre-shard flat leaf so the gate is never blind (the twin is
        # retired by the write below, so the record moves onto the new layout).
        existing, path = self._read_sharded_record(DOMAIN_MAPPING_FOLDER, mapping_yobj['uuid'])
        # THE ONE DERIVATION. The two carries, the three gates, and their ORDER live in
        # `domain_mapping.resolve_mapping_write` — one place, expressed as the sequence it enforces, so
        # this method consumes a decision rather than re-staging one. It is pure: nothing below has run,
        # and nothing here writes. Read that function (and `_MAPPING_WRITE_SEQUENCE`) for why each step
        # sits where it does; the short version is that three consecutive review rounds on this surface
        # produced three PLACEMENT defects and zero logic defects, which is what a rule set whose ordering
        # lives only in prose eventually costs.
        # `custodian_override` skips ONE step of that derivation — the occupancy gate — and it is an
        # ARGUMENT OF THIS CALL, never a field on `mapping_yobj`. It is how the custodian retires a host on
        # its owner's behalf, and how they state the owner of a legacy mapping that has none (the remedy the
        # occupancy refusal itself prescribes, which is an owner change and so would otherwise be refused by
        # the gate that prescribed it). The permanence freeze, the record rules and the disposition
        # restatement are NOT skipped: a mainnet host stays frozen against the custodian too.
        resolved = resolve_mapping_write(
            existing, mapping_yobj,
            held_domains=set(held_domains) if held_domains is not None else None,
            custodian_override=custodian_override)
        resolved.raise_if_refused()
        mapping_yobj = resolved.record
        # STRICT-VALIDATE ONCE AGAINST THE BUILD'S OWN TYPE DOC, still before any write. The authoritative
        # validation is the one below, against THIS BOOK's copy — but that one cannot run until the type is
        # upgraded, and the upgrade is a write. So a record that passed both gates and then failed schema
        # validation left a type leaf and an anchor behind on a rejected file.
        #
        # This pass closes that COMPLETELY, not partially, and the three cases are worth stating because an
        # earlier version of this comment got the remaining one backwards. (1) The book is BEHIND: the
        # upgrade installs this build's doc, so the second pass validates against the same doc as the first
        # and cannot reject what this one accepted. (2) The book is CURRENT: the upgrade writes nothing.
        # (3) The book is AHEAD: THIS pass is the wall — it is the stricter, older schema, so a record
        # relying on a newer property is rejected right here, before any write; and `_ensure_record_type`
        # never downgrades, so the upgrade would have written nothing in that case either. No rejected file
        # reaches the tree. The second pass stays because the book's own copy is the authority on what the
        # book accepts, and that authority should not be relocated into this build's constant.
        validate_yobj(mapping_yobj, strict=True, require_schema=True,
                      load=lambda n, _o=book_local_resolver(self._tree, key=self.key):
                      DOMAIN_MAPPING_LOCAL_TYPE if n == DOMAIN_MAPPING_LOCAL_TYPE["name"] else _o(n))
        # ONLY NOW may the tree be touched. REGISTER-OR-UPGRADE comes before the strict validation below,
        # because that validation resolves the type from THIS book's own copy: on a book provisioned by an
        # older build the first record carrying `managed_externally`/`resource_kind`/`service_yobj` would be
        # rejected by its own ledger (`additionalProperties: False`) — the register-or-upgrade lesson, applied
        # to the
        # write path rather than to `commission_domain_mapping`'s if-absent-only `try resolve / except
        # NotInTree`, which never upgraded anything.
        #
        # It sits AFTER the gates and after the shape check rather than first, because it WRITES: a type
        # leaf plus an anchor. Filing those on a REJECTED change falsified the promise both this method and
        # `fulfil_retire_domain` make — that a rejected change never touches the tree — and it did: a
        # refused mainnet retire bumped the book's type from 1.0.0 to 1.1.0 on its way to raising.
        self.ensure_domain_mapping_type(signer=signer, committed_at=committed_at)
        self._ensure_current()
        validate_yobj(mapping_yobj, strict=True, require_schema=True,
                      load=book_local_resolver(self._tree, key=self.key))
        change = "modified" if existing is not None else "added"
        kuri = self._tree.file(path, _canon(mapping_yobj), key=self.key, signer=signer,
                               ytype=mapping_yobj.get("ytype", DOMAIN_MAPPING_YTYPE))
        self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
        flat = _flat_path(DOMAIN_MAPPING_FOLDER, mapping_yobj['uuid'])
        if flat != path and self._tree.has_path(flat):
            self._retire_leaf(flat)   # the superseded pre-shard twin, retired in THIS commit
        self.anchor(signer=signer, committed_at=committed_at)
        return kuri, normalize_path(path)

    def list_domain_mappings(self, *, tier: Any = None, status: Any = None,
                             include_retired: bool = False) -> list:
        """The custodian's domain-mapping records (decrypted) — the CURRENT version of each host's
        mapping (a superseded testnet re-map is the leaf that survives; the version trail is the
        append-only history). Filters: `tier` ("testnet"/"mainnet"), `status`. By default only `active`
        mappings are returned; pass `include_retired=True` to also see retired testnet mappings (the
        append-only history — a mapping is never hard-deleted). Reads the `domain_mappings/` subtree
        directly, not the infra asset index (which excludes it). Mirrors `list_cloudrun_services`."""
        from .domain_mapping import DOMAIN_MAPPING_FOLDER
        return self._list_sharded_records(DOMAIN_MAPPING_FOLDER, where=lambda r:
                                  (include_retired or r.get("status") != "retired")
                                  and (tier is None or r.get("tier") == tier)
                                  and (status is None or r.get("status") == status))

    def domain_mapping_for(self, host: str) -> Optional[dict]:
        """THE mapping for one host, or None — a point read at the deterministic uuid path, no listing.
        The `host` is normalized first, so `App.Example.ORG.` and `app.example.org` are one record.

        Returns the record AS FILED, which is what makes it the honest answer for a caller that has just
        written one: the write path resolves fields the caller left unstated (both carry-forwards), so the
        yObj handed to `file_domain_mapping` is not always the yObj the book now holds. Reporting the
        pre-write dict is reporting something the ledger does not contain."""
        from uuid import uuid5

        from .domain_mapping import DOMAIN_MAPPING_FOLDER, _UUID_NAMESPACE, normalize_host

        norm = normalize_host(host)
        if not norm:
            return None
        record, _path = self._read_sharded_record(
            DOMAIN_MAPPING_FOLDER, str(uuid5(_UUID_NAMESPACE, f"domain_mapping:{norm}")))
        return record

    def service_for_mapping(self, mapping: dict) -> tuple:
        """THE `cname → service` walk. Returns `(service_record | None, via)` where `via` is one of
        `domain_mapping.RESOLVED_BY_HINT` / `RESOLVED_BY_SCAN` / `RESOLVED_MISSING`.

        The HINT FIRST, THE SCAN ALWAYS. `service_yobj` (the mapping's stored internal path) is a point
        read — one hop, no listing, which is the whole reason the field exists: since the `deployments/`
        placement the path contains the `project_uuid` and `code_book` a domain lookup is trying to
        discover, so it is not computable from `resource_id`.

        **A dead hint is NOT an absent service, and this method must never report it as one.** A service
        that redeploys from a different codebook MOVES — `file_cloudrun_service` files the new leaf and
        retires the old one — so the stored path stops resolving while the service is up and serving that
        very host. So a hint that misses falls through to the `resource_id` scan, and only a miss on BOTH
        is `RESOLVED_MISSING`. The caller can tell the two apart by `via`: `RESOLVED_BY_SCAN` on a mapping
        that HAS a hint is the stale-pointer finding (`domain_mapping.audit_cnames`), and it is a warning
        rather than a failure precisely because this fallback recovered the answer.

        The scan matches with `footprint`'s OWN matcher, deliberately imported rather than reimplemented:
        the footprint reconcile decides whether a discovered resource is filed by exactly this comparison,
        and a second, subtly different one here would let the two audits disagree about whether a service
        exists — which is the kind of disagreement an operator resolves by trusting neither."""
        from .domain_mapping import RESOLVED_BY_HINT, RESOLVED_BY_SCAN, RESOLVED_MISSING, service_hint_of
        from .footprint import _norm, _record_ids

        hint = service_hint_of(mapping)
        if hint:
            self._ensure_current()
            if self._tree.has_path(hint):
                return json.loads(self._tree.retrieve(hint, key=self.key)), RESOLVED_BY_HINT
        rid = mapping.get("resource_id")
        if not rid:
            return None, RESOLVED_MISSING
        norm = _norm(rid)
        for record in self.list_cloudrun_services():
            if norm in _record_ids(record):
                return record, RESOLVED_BY_SCAN
        return None, RESOLVED_MISSING

    def audit_cnames(self, *, include_retired: bool = False) -> Any:
        """The cname-completeness audit over this book's ACTIVE mappings — `domain_mapping.audit_cnames`
        wired to `service_for_mapping`. Retired mappings are excluded by default: their service is
        legitimately gone, so resolving them would manufacture findings out of correctly-finished work."""
        from .domain_mapping import audit_cnames
        return audit_cnames(self.list_domain_mappings(include_retired=include_retired),
                            self.service_for_mapping)

    # ---- held domains (the first-class apex registry) ----------

    def define_held_domain_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `held_domain` yType (once, at custodian setup) — the first-class record for
        every apex the custodian actually HOLDS (DNS-controlled), replacing the derive-from-mappings
        workaround. The custodian controls its root domains, so its inventory book is the AUTHORITY over which
        apexes it holds. Anchors. Returns the leaf kuri. Mirrors `define_domain_mapping_type`."""
        from .held_domain import HELD_DOMAIN_LOCAL_TYPE
        return self._define_record_type(HELD_DOMAIN_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_held_domain_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `held_domain` yType — the call every held-apex write makes
        first, so a `HELD_DOMAIN_LOCAL_TYPE` `$version` bump reaches an EXISTING custodian inventory.
        Mirrors `ensure_domain_mapping_type`.

        Without it the 1.1.0 bump adding `offered_to_operators` would be INERT on every book already
        provisioned: `commission_held_domain`'s `try resolve / except NotInTree` defines the type only when
        it is ABSENT, so a book holding the 1.0.0 copy would keep it forever and `file_held_domain`'s strict
        validation — resolved against THAT copy, `additionalProperties: False` — would reject the first
        record that states an offer. That is the register-or-upgrade lesson, and the type this book uses to decide
        who may bind a host under an apex is not a good place to relearn it."""
        from .held_domain import HELD_DOMAIN_LOCAL_TYPE
        return self._ensure_record_type(HELD_DOMAIN_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_held_domain(self, held_yobj: dict, *, signer: Any, committed_at: str) -> tuple:
        """Record a `held_domain` yObj (from `physical.held_domain.build_held_domain`) in the book's
        `held_domains/` area, then anchor — AFTER the RELEASE WALL passes. The gate
        (`held_domain.check_held_domain_change`) is re-checked HERE at file time (defense in depth, the
        x:enum discipline — never trusted from the build): it reads the EXISTING record for the same apex
        (the deterministic uuid path) and RAISES `HeldDomainError` if releasing an apex that has ACTIVE
        MAINNET mappings under it (mainnet URL permanence extends upward to the apex). The active-mainnet
        root set is computed here from `list_domain_mappings(tier="mainnet", status="active")`.

        Strict-validated via the book-local resolver (`define_held_domain_type` must have run). Filed at
        `held_domains/<uuid>.yobj` — the uuid is deterministic on the normalized apex, so a re-file of the
        same apex SUPERSEDES (append-only history in the version trail). Returns `(kuri, path)`. Lives
        alongside — not inside — the 7 infra folders; the census/reconcile ignore it. Mirrors
        `file_domain_mapping`.

        uuid-SHARDED. Its existing-record lookup goes through `_read_sharded_record` (sharded leaf, falling
        back to the old flat one) and the write retires the flat twin it supersedes — but be precise about
        what that lookup decides HERE: the release wall does NOT read it (it keys off the active-mainnet root
        set), so for this filer the point lookup only labels the delta added/modified. This wall's real
        exposure is the READER — `list_domain_mappings(tier="mainnet", status="active")`, where a stale flat
        twin would fabricate or hide an active mainnet mapping and so wrongly block or wrongly permit a
        release. `_list_sharded_records` (sharded wins, filter AFTER dedup) is what closes that."""
        from content.book_local_types import book_local_resolver
        from content.cascade import normalize_path
        from content.schema import validate_yobj
        from .held_domain import (HELD_DOMAIN_FOLDER, HELD_DOMAIN_LOCAL_TYPE, HELD_DOMAIN_YTYPE,
                                  carry_forward_offer, check_held_domain_change)

        self._ensure_current()
        # The gate's record + the path the write lands on, from ONE helper — the sharded leaf,
        # falling back to a surviving pre-shard flat leaf so the gate is never blind (the twin is
        # retired by the write below, so the record moves onto the new layout).
        existing, path = self._read_sharded_record(HELD_DOMAIN_FOLDER, held_yobj['uuid'])
        # THE OFFER CARRY, before anything judges or validates the record. A re-file that says nothing about
        # `offered_to_operators` inherits its predecessor's rather than silently withdrawing the offer (see
        # `carry_forward_offer`); a brand-new record with nothing to inherit is stamped False, so every
        # record on the book states its own offer. Pure — nothing has been written yet.
        held_yobj = carry_forward_offer(existing, held_yobj)
        # THE release wall — re-checked at the decision. Raises HeldDomainError before ANY write, so a
        # rejected release never touches the tree (an apex with active mainnet mappings is un-releasable).
        # It also re-types `offered_to_operators`, which strict validation alone cannot be relied on for:
        # this method accepts any dict, and the book's own copy of the type may predate the property.
        active_mainnet_roots = {m["root_domain"] for m in
                                self.list_domain_mappings(tier="mainnet", status="active")
                                if m.get("root_domain")}
        check_held_domain_change(existing, held_yobj, active_mainnet_roots=active_mainnet_roots)
        # STRICT-VALIDATE AGAINST THIS BUILD'S OWN TYPE DOC FIRST, still before any write — the
        # `file_domain_mapping` ordering, for the reason spelled out there: the authoritative validation is
        # against THIS BOOK's copy, that one cannot run until the type is upgraded, and the upgrade is a
        # write. Without this pass a record that passed the release wall and then failed schema validation
        # would leave a type leaf and an anchor behind on a rejected file.
        validate_yobj(held_yobj, strict=True, require_schema=True,
                      load=lambda n, _o=book_local_resolver(self._tree, key=self.key):
                      HELD_DOMAIN_LOCAL_TYPE if n == HELD_DOMAIN_LOCAL_TYPE["name"] else _o(n))
        # ONLY NOW may the tree be touched. REGISTER-OR-UPGRADE before the book-copy validation below, so a
        # book provisioned by an older build does not reject the first record stating an offer against its
        # own frozen 1.0.0 copy (`additionalProperties: False` — the register-or-upgrade lesson).
        self.ensure_held_domain_type(signer=signer, committed_at=committed_at)
        self._ensure_current()
        validate_yobj(held_yobj, strict=True, require_schema=True,
                      load=book_local_resolver(self._tree, key=self.key))
        change = "modified" if existing is not None else "added"
        kuri = self._tree.file(path, _canon(held_yobj), key=self.key, signer=signer,
                               ytype=held_yobj.get("ytype", HELD_DOMAIN_YTYPE))
        self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
        flat = _flat_path(HELD_DOMAIN_FOLDER, held_yobj['uuid'])
        if flat != path and self._tree.has_path(flat):
            self._retire_leaf(flat)   # the superseded pre-shard twin, retired in THIS commit
        self.anchor(signer=signer, committed_at=committed_at)
        return kuri, normalize_path(path)

    def list_held_domains(self, *, status: Any = None, include_released: bool = False) -> list:
        """The custodian's held-apex records (decrypted) — the CURRENT version of each apex's record (a
        superseded re-file is the leaf that survives; the version trail is the append-only history). By
        default only `active` records are returned; pass `include_released=True` to also see released apexes
        (the append-only history — a record is never hard-deleted). Reads the `held_domains/` subtree
        directly. Mirrors `list_domain_mappings`."""
        from .held_domain import HELD_DOMAIN_FOLDER
        return self._list_sharded_records(HELD_DOMAIN_FOLDER, where=lambda r:
                                  (include_released or r.get("status") != "released")
                                  and (status is None or r.get("status") == status))

    def held_domains(self, default_domain: Optional[str] = None) -> set:
        """The full set of apexes this custodian controls — the `held_domains` set the permanence gate checks
        a mapping's `root_domain` against. Unions the first-class `held_domain` registry (active records) with
        the custodian's `default_domain` and the `root_domain` of every active `domain_mapping` (the back-compat
        derivation). `default_domain` falls back to THIS book's own custodian principal's `default_domain`
        when omitted. A thin wrapper over `domain_mapping.held_domains`."""
        from . import domain_mapping
        from content.principal import principal_default_domain
        if default_domain is None:
            default_domain = principal_default_domain(self.read_principal(self.channel_id) or {})
        return domain_mapping.held_domains(default_domain, mappings=self.list_domain_mappings(),
                                           held_records=self.list_held_domains())

    def offered_apexes(self) -> set:
        """The apexes this custodian has put ON OFFER to operators — the set a `link_domain` is granted
        against, and the set `discover(scope="domains")` curates from. A thin wrapper over
        `held_domain.offered_apexes`, and like it, the FIRST-CLASS REGISTRY ONLY.

        This is deliberately NOT `held_domains()` filtered. That method unions the registry with the
        custodian's `default_domain` and the `root_domain` of every active mapping — apexes with no record
        for an offer to have been authored on. Offering is an act with an author, so an apex with nowhere to
        record the act is not offered; see `held_domain.offered_apexes` for the full reasoning and for why
        this is the only enumeration on this surface."""
        from .held_domain import offered_apexes
        return offered_apexes(self.list_held_domains())

    # ---- email routes (the address→principal registry) ---------

    def define_email_route_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `email_route` yType (once, at custodian setup) — the first-class record
        mapping each issued email address to an operator principal. Anchors. Returns the leaf kuri. Mirrors
        `define_held_domain_type`."""
        from .email_route import EMAIL_ROUTE_LOCAL_TYPE
        return self._define_record_type(EMAIL_ROUTE_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_email_route_type(self, *, signer: Any, committed_at: str, anchor: bool = True) -> Optional[str]:
        """Register-or-UPGRADE the book-local `email_route` yType (D2 bumped it to 1.1.0 for namespace routes),
        so a route carrying `target_kind`/`namespace` files on a book provisioned at 1.0.0. Mirrors
        `ensure_domain_mapping_type`; a book already current (or ahead) is untouched."""
        from .email_route import EMAIL_ROUTE_LOCAL_TYPE
        return self._ensure_record_type(EMAIL_ROUTE_LOCAL_TYPE, signer=signer, committed_at=committed_at,
                                        anchor=anchor)

    def file_email_route(self, route_yobj: dict, *, signer: Any, committed_at: str,
                         held_domains: Any = None) -> tuple:
        """Record an `email_route` yObj (from `physical.email_route.build_email_route`) in the book's
        `email_routes/` area, then anchor — AFTER the REDIRECTION WALL passes. The gate
        (`email_route.check_route_change`) is re-checked HERE at file time (defense in depth, the x:enum
        discipline — never trusted from the build): it reads the EXISTING record for the same address (the
        deterministic uuid path) and RAISES `EmailRouteError` if re-mapping a LIVE (active) address to a
        DIFFERENT target — another principal, another namespace, or a person↔namespace switch (D2) — (mail
        redirection is a visible two-step: retire, then re-issue). `held_domains`
        (the custodian's held apexes) scopes the write to a root the custodian actually holds; when omitted
        it DEFAULTS to `self.held_domains()` (the first-class registry) BEFORE the gate runs.

        The wall runs FIRST, before anything is staged: only a change it allows then registers-or-upgrades the
        book-local type (`ensure_email_route_type`, staged into this write's one anchor — so a 1.0.0 book takes a
        namespace route) and is strict-validated via the book-local resolver. Filed at
        `email_routes/<uuid>.yobj` — the uuid is deterministic on the normalized address, so a re-file of the
        same address SUPERSEDES (append-only history in the version trail). Returns `(kuri, path)`. Lives
        alongside — not inside — the 7 infra folders; the census/reconcile ignore it. Mirrors
        `file_held_domain`.

        uuid-SHARDED, with the same write/gate COUPLING as `file_domain_mapping`: the existing record comes
        from `_read_sharded_record` (sharded leaf, falling back to the old flat one), so the wall cannot go
        blind to an already-filed record, and the write retires the flat twin it supersedes."""
        from content.book_local_types import book_local_resolver
        from content.cascade import normalize_path
        from content.schema import validate_yobj
        from .email_route import (EMAIL_ROUTE_FOLDER, EMAIL_ROUTE_YTYPE,
                                  check_route_change)

        self._ensure_current()
        # The gate's record + the path the write lands on, from ONE helper — the sharded leaf,
        # falling back to a surviving pre-shard flat leaf so the gate is never blind (the twin is
        # retired by the write below, so the record moves onto the new layout).
        existing, path = self._read_sharded_record(EMAIL_ROUTE_FOLDER, route_yobj['uuid'])
        # Default the held-apex set from the first-class registry BEFORE the gate — so a route is
        # always scoped to a root the custodian actually holds unless a caller overrides it explicitly.
        if held_domains is None:
            held_domains = self.held_domains()
        # THE redirection wall — re-checked at the decision. Raises EmailRouteError before ANY write, so a
        # rejected re-map never touches the tree (a live address is re-mapped only after being retired).
        check_route_change(existing, route_yobj,
                           held_domains=set(held_domains) if held_domains is not None else None)
        # Only now (the wall allowed it) register-or-upgrade the type — staged, it rides this write's one anchor;
        # a 1.0.0 book would otherwise reject a namespace route's new fields under strict validation.
        self.ensure_email_route_type(signer=signer, committed_at=committed_at, anchor=False)
        validate_yobj(route_yobj, strict=True, require_schema=True,
                      load=book_local_resolver(self._tree, key=self.key))
        change = "modified" if existing is not None else "added"
        kuri = self._tree.file(path, _canon(route_yobj), key=self.key, signer=signer,
                               ytype=route_yobj.get("ytype", EMAIL_ROUTE_YTYPE))
        self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
        flat = _flat_path(EMAIL_ROUTE_FOLDER, route_yobj['uuid'])
        if flat != path and self._tree.has_path(flat):
            self._retire_leaf(flat)   # the superseded pre-shard twin, retired in THIS commit
        self.anchor(signer=signer, committed_at=committed_at)
        return kuri, normalize_path(path)

    def list_email_routes(self, *, status: Any = None, include_retired: bool = False) -> list:
        """The custodian's email-route records (decrypted) — the CURRENT version of each address's route (a
        superseded re-file is the leaf that survives; the version trail is the append-only history). By
        default only `active` routes are returned; pass `include_retired=True` to also see retired addresses
        (the append-only history — a record is never hard-deleted). Reads the `email_routes/` subtree
        directly. Mirrors `list_domain_mappings`."""
        from .email_route import EMAIL_ROUTE_FOLDER
        return self._list_sharded_records(EMAIL_ROUTE_FOLDER, where=lambda r:
                                  (include_retired or r.get("status") != "retired")
                                  and (status is None or r.get("status") == status))

    def route_for_address(self, address: str) -> Optional[dict]:
        """The CURRENT ACTIVE email_route for a normalized address, or None — the routing lookup the inbound
        drain resolves an incoming message against. Normalizes the address the same way the record's
        identity is keyed (`email_route.normalize_address`), so lookup and identity agree; a malformed
        address returns None (never raises — an unroutable address is simply not routed)."""
        from .email_route import EmailRouteError, normalize_address
        try:
            norm = normalize_address(address)
        except EmailRouteError:
            return None
        return next((r for r in self.list_email_routes() if r.get("address") == norm), None)

    # ---- products (the naming/branding manifest) -------------

    def define_product_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `product` yType (once, at custodian setup) — the naming-manifest record
        that DECOUPLES a product's STABLE `product_id` from its FREELY-changeable `display_name` + `host`,
        so a rebrand is a one-record supersede, not a code sweep. Anchors. Returns the leaf kuri. Mirrors
        `define_domain_mapping_type`."""
        from .product import PRODUCT_LOCAL_TYPE
        return self._define_record_type(PRODUCT_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_product(self, product_yobj: dict, *, signer: Any, committed_at: str) -> tuple:
        """Record a `product` yObj at `products/<aa>/<bb>/<uuid>.yobj` (uuid on the STABLE product_id → re-file
        SUPERSEDES). THAT is the cheap rename: a display_name/host/tagline change is one supersede keyed on
        the unchanged id — no code sweep. NO permanence gate (the mainnet-host freeze lives on `domain_mapping`)."""
        from .product import PRODUCT_FOLDER, PRODUCT_YTYPE
        return self._file_sharded_record(product_yobj, PRODUCT_FOLDER, PRODUCT_YTYPE,
                                         signer=signer, committed_at=committed_at)

    def list_product(self, *, status: Any = None, include_retired: bool = False) -> list:
        """The custodian's product records — the CURRENT version of each product_id (a rename supersedes the
        leaf). Active-only by default; `include_retired=True` also shows retired (never hard-deleted)."""
        from .product import PRODUCT_FOLDER
        return self._list_sharded_records(PRODUCT_FOLDER, where=lambda r:
                                  (include_retired or r.get("status") != "retired")
                                  and (status is None or r.get("status") == status))

    # ---- bootstrap templates (the custodian's forkable app templates — default fork source) ----------

    def define_bootstrap_template_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `bootstrap_template` yType (once, at custodian setup). Anchors. Returns the
        leaf kuri. Mirrors `define_product_type`."""
        from .bootstrap_template import BOOTSTRAP_TEMPLATE_LOCAL_TYPE
        return self._define_record_type(BOOTSTRAP_TEMPLATE_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_bootstrap_template(self, template_yobj: dict, *, signer: Any, committed_at: str) -> tuple:
        """Record a `bootstrap_template` yObj at `bootstrap_templates/<aa>/<bb>/<uuid>.yobj` (uuid on the STABLE
        template_id → re-file supersedes: repoint the template at a re-seeded book). No permanence gate."""
        from .bootstrap_template import BOOTSTRAP_TEMPLATE_FOLDER, BOOTSTRAP_TEMPLATE_YTYPE
        return self._file_sharded_record(template_yobj, BOOTSTRAP_TEMPLATE_FOLDER, BOOTSTRAP_TEMPLATE_YTYPE,
                                         signer=signer, committed_at=committed_at)

    def list_bootstrap_templates(self, *, status: Any = None, include_retired: bool = False) -> list:
        """The custodian's bootstrap-template records — the CURRENT version of each template_id. Active-only
        by default; `include_retired=True` also shows retired."""
        from .bootstrap_template import BOOTSTRAP_TEMPLATE_FOLDER
        return self._list_sharded_records(BOOTSTRAP_TEMPLATE_FOLDER, where=lambda r:
                                  (include_retired or r.get("status") != "retired")
                                  and (status is None or r.get("status") == status))

    # ---- externally-managed marks (the audit's third disposition) --

    def define_externally_managed_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `externally_managed` yType (once, at custodian setup) — the record that a
        DISCOVERED cloud resource is somebody else's to run, which is what lets the footprint reconcile
        state COMPLETENESS instead of only flagging anomalies. Anchors. Returns the leaf kuri. Mirrors
        `define_product_type`."""
        from .externally_managed import EXTERNALLY_MANAGED_LOCAL_TYPE
        return self._define_record_type(EXTERNALLY_MANAGED_LOCAL_TYPE, signer=signer,
                                        committed_at=committed_at)

    def ensure_externally_managed_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `externally_managed` yType — called by `file_externally_managed`
        before every write, so a custodian book provisioned before this type existed can accept its first
        mark without a separate provisioning step (the register-or-upgrade lesson: a bump reached only by the
        founding-time definer is inert). See `_ensure_record_type`."""
        from .externally_managed import EXTERNALLY_MANAGED_LOCAL_TYPE
        return self._ensure_record_type(EXTERNALLY_MANAGED_LOCAL_TYPE, signer=signer,
                                        committed_at=committed_at)

    def file_externally_managed(self, mark_yobj: dict, *, signer: Any, committed_at: str) -> tuple:
        """Record an `externally_managed` yObj (from `physical.externally_managed.build_externally_managed`)
        at `externally_managed/<aa>/<bb>/<uuid>.yobj`. The uuid is deterministic on
        (provider, project, kind, resource_id), so RE-MARKING the same resource supersedes its record rather
        than accreting a second, competing claim.

        The REFUSALS are re-checked here, defense in depth, because this record's whole job is to silence a
        finding and a malformed one silences it for nothing: a mark needs a `reason` (an unexplained
        explanation is not one), and it needs the `project` it is scoped to (a mark is scoped to ONE project
        — a global one would let a disposition in one tenant silence a finding in another). Registers-or-
        upgrades the book-local type first, so an existing custodian book can take its first mark."""
        from .externally_managed import EXTERNALLY_MANAGED_FOLDER, EXTERNALLY_MANAGED_YTYPE
        for f, complaint in (("kind", "the discovered kind it explains"),
                             ("resource_id", "the resource it explains"),
                             ("provider", "its provider"),
                             ("project", "the project it is scoped to (a mark is never global — one "
                                         "tenant's disposition must not silence another's finding)"),
                             ("reason", "a reason (an unexplained explanation is not one)"),
                             ("marked_by", "marked_by (the disposition is auditable in its own right)")):
            if not str(mark_yobj.get(f) or "").strip():
                raise ValueError(f"an externally_managed mark needs {complaint} — refusing to file a mark "
                                 f"with no {f!r}")
        self.ensure_externally_managed_type(signer=signer, committed_at=committed_at)
        return self._file_sharded_record(mark_yobj, EXTERNALLY_MANAGED_FOLDER, EXTERNALLY_MANAGED_YTYPE,
                                         signer=signer, committed_at=committed_at)

    def list_externally_managed(self, *, project: Optional[str] = None,
                                kind: Optional[str] = None) -> list:
        """The custodian's externally-managed marks — the CURRENT version of each (provider, project, kind,
        resource) claim. Filters are conveniences for a caller that already knows its audit scope; the
        reconcile applies the real scope + expiry rules itself (`externally_managed.mark_verdict`), because
        an EXPIRED or out-of-scope mark must still be REPORTED rather than filtered out of existence."""
        from .externally_managed import EXTERNALLY_MANAGED_FOLDER
        return self._list_sharded_records(EXTERNALLY_MANAGED_FOLDER, where=lambda r:
                                  (project is None or r.get("project") == project)
                                  and (kind is None or r.get("kind") == kind))

    # ---- audit runs (the audit's LIFECYCLE) ------------

    def define_audit_run_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `audit_run` yType (once, at custodian setup) — one record per audit
        EXECUTION, which is what turns a report nobody answers for into a claim somebody signed.
        Anchors. Returns the leaf kuri. Mirrors `define_externally_managed_type`."""
        from .audit_run import AUDIT_RUN_LOCAL_TYPE
        return self._define_record_type(AUDIT_RUN_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_audit_run_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `audit_run` yType — called by `file_audit_run` before every
        write, so a custodian book provisioned before this type existed can record its first audit without
        a separate provisioning step (the register-or-upgrade lesson: a bump reached only by the founding-time
        definer is inert). See `_ensure_record_type`."""
        from .audit_run import AUDIT_RUN_LOCAL_TYPE
        return self._ensure_record_type(AUDIT_RUN_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_audit_run(self, run_yobj: dict, *, signer: Any, committed_at: str) -> tuple:
        """Record an `audit_run` yObj (from `physical.audit_run.build_audit_run` / `close_audit_run`) at
        `audit_runs/<aa>/<bb>/<uuid>.yobj`. Returns `(kuri, path)`.

        **THE PERMANENCE GATE: a CLOSED run is immutable.** The existing leaf for the same uuid is read
        first, and if it is already closed the write is REFUSED — the only legitimate second write for a
        run is the open→closed transition. Without this gate "a closed run is immutable" would be a
        convention rather than a property: the close is a signed claim about a moment, and anything that
        can rewrite it after the fact (a re-run that reuses the uuid, a console that re-posts the form,
        an operator softening yesterday's findings) turns the audit trail into a mutable opinion. The
        remedy for a superseded audit is a NEW run, which is the trail working as intended.

        The CLOSE REFUSAL is re-checked here too, defense in depth: `close_audit_run` can only judge the
        dict it was handed, and this method accepts ANY dict — a closed record whose own findings still
        carry undispositioned entries is exactly the false all-clear the type exists to prevent, so it is
        refused at the write path as well (`audit_run.close_blockers`, the report's one derivation), over
        THIS BOOK's `externally_managed` marks and at the moment this write COMMITS — which the record's
        own `closed_at` must equal, because the close moment decides which dispositions were still live.

        Reads the existing leaf through `_read_sharded_record`, so the gate sees the same record the write
        supersedes (the coupling `test_record_folder_sharding.py` pins). Registers-or-upgrades the
        book-local type first, so an existing custodian book can take its first run."""
        from .audit_run import (AUDIT_RUN_FOLDER, AUDIT_RUN_YTYPE, CLOSED, RECORDED_DISCOVERY, STATUSES,
                                SURFACE_SERVICE, SURFACES, AuditRunNotClosable, blockers_for,
                                check_close_moment, check_scope_agrees, discovered_count, surface_of)
        for f in ("uuid", "started_at", "provider", "project"):
            if not str(run_yobj.get(f) or "").strip():
                raise ValueError(f"an audit_run needs {f!r} — refusing to file a run that cannot say "
                                 f"what it audited, when")
        status = run_yobj.get("status")
        if status not in STATUSES:
            raise ValueError(f"an audit_run's status must be one of {STATUSES}; got {status!r}")
        # THE SURFACE VOCABULARY IS RE-CHECKED HERE, with the other header checks, and the argument is
        # `build_audit_run`'s: `x:enum` is an extension keyword jsonschema IGNORES, so the schema declares
        # this vocabulary and enforces nothing — and this is the write path, which accepts ANY dict.
        # What makes it a WEDGE rather than a mislabelling is the pair of rules either side of it: the
        # close gate refuses a surface it cannot judge (`blockers_for`), and `RECORDED_DISCOVERY` refuses
        # a re-file that CORRECTS the surface. A run filed with `surface="dnss"` is therefore accepted,
        # can never be closed, can never be fixed, and is invisible under BOTH surface filters — a
        # permanent open row, which is the exact class of dead record `domain_mapping.retire_carry`
        # exists to escape. Read through `surface_of`, so an ABSENT field is accepted and means
        # `SURFACE_SERVICE` (a legacy run), while a PRESENT unknown is refused before anything is stored.
        if surface_of(run_yobj) not in SURFACES:
            raise ValueError(
                f"audit run {run_yobj['uuid']} states surface={run_yobj.get('surface')!r}, which is not "
                f"one of {SURFACES} — refusing to file it. The surface decides which close gate judges "
                f"the run, and it is part of the recorded discovery: a run filed with a surface nothing "
                f"can judge could never be closed and could never be corrected, because correcting it is "
                f"a change to the recorded discovery. (Absent is accepted and means {SURFACE_SERVICE!r} "
                f"— every run filed before the field existed was a cloud-footprint run.)")
        if not isinstance(run_yobj.get("findings"), dict):
            raise ValueError("an audit_run carries its reconcile report in `findings` — a run with no "
                             "findings records nothing and can be closed over nothing")
        # The header states the scope TWICE (here and inside the findings' completeness) and the header is
        # what the mark frame is taken from, so a disagreement is refused before anything is judged.
        check_scope_agrees(run_yobj.get("provider"), run_yobj.get("project"), run_yobj.get("findings"))
        # The IMMUTABILITY gates come first, so a write against a record that may not be rewritten is told
        # THAT — the well-formedness complaint below would be a true but useless answer to it.
        existing, _path = self._read_sharded_record(AUDIT_RUN_FOLDER, run_yobj["uuid"])
        if existing is not None and existing.get("status") == CLOSED:
            raise ValueError(
                f"audit run {run_yobj['uuid']} is CLOSED (by {existing.get('closed_by')} at "
                f"{existing.get('closed_at')}) and a closed run is IMMUTABLE — the close is a signed "
                f"claim about a moment, and rewriting it would make the audit trail a mutable opinion. "
                f"Re-audit: open a NEW run.")
        # The count is DERIVED from the findings, so a record whose header disagrees with its own report is
        # refused — at the write path, not only at `build_audit_run`, because this method accepts any dict.
        n = discovered_count(run_yobj["findings"])
        if run_yobj.get("discovered_count") != n:
            raise ValueError(
                f"audit run {run_yobj['uuid']} says it discovered {run_yobj.get('discovered_count')!r} "
                f"resource(s) while its own findings classify {n} — the header and the report describe "
                f"different discoveries, so the record is malformed and cannot be an audit trail")
        # THE RECORDED DISCOVERY IS IMMUTABLE FROM THE FIRST WRITE, not from the close. Refusing only a
        # mutation of a CLOSED record left a two-step laundering path made entirely of legal writes: re-file
        # the still-OPEN run with clean findings, then close it normally — and the result is an immutable
        # record carrying the original run's uuid and moment while its findings have had the finding erased.
        # The close gate cannot catch that, because by the time it looks there is nothing left to object to.
        # What a re-file may change is the LIFECYCLE (open → closed); what it may never change is what the
        # run saw. An audit trail whose evidence can be edited before it is signed records nothing.
        if existing is not None:
            rewritten = [f for f in RECORDED_DISCOVERY if run_yobj.get(f) != existing.get(f)]
            if rewritten:
                raise ValueError(
                    f"audit run {run_yobj['uuid']} already records a discovery and this write changes "
                    f"{', '.join(rewritten)} — the recorded discovery is IMMUTABLE from the moment it is "
                    f"filed (a re-file may only advance the lifecycle, open → closed). Re-auditing opens a "
                    f"NEW run; that sequence is the audit trail.")
        if status == CLOSED:
            if not str(run_yobj.get("closed_by") or "").strip():
                raise ValueError("a closed audit_run needs `closed_by` — a close is a CLAIM that the "
                                 "surface was accounted for, and an unattributed claim is not auditable")
            # THE CLOSE MOMENT IS THE COMMIT MOMENT, and a record that says otherwise is refused rather
            # than quietly re-stamped — a caller who set `closed_at` believes they set it. `closed_at` is
            # the moment every mark's expiry is judged against, so leaving it in unbounded caller control
            # made backdating a silent un-expiry: `closed_at = started_at` re-applies every disposition
            # that has lapsed since the audit ran, and both gates would have agreed on the forged moment
            # because the write path read it back off the record. Tying it to `committed_at` gives the
            # write path its OWN moment, keeps `close_audit_run`'s parameter as the test seam, and leaves
            # the two gates computing the same thing at the same instant. (`check_close_moment` also
            # refuses a close that precedes its own discovery, at both gates.)
            check_close_moment(run_yobj, run_yobj.get("closed_at"))
            if str(run_yobj.get("closed_at")).strip() != str(committed_at).strip():
                raise ValueError(
                    f"audit run {run_yobj['uuid']} is stamped closed at {run_yobj.get('closed_at')!r} "
                    f"while this write commits at {committed_at!r} — a close is stamped at the moment it "
                    f"is committed. The close moment is what every externally_managed expiry is judged "
                    f"against, so accepting a different one would let the record choose which "
                    f"dispositions were still live when it was signed.")
            # Judged against the marks THIS BOOK holds, at that moment — the run's frozen findings, the
            # dispositions as they stand. The marks are read here rather than taken from the caller
            # for the same reason this gate exists at all: `close_audit_run` can only judge what it was
            # handed, and a caller who supplied a generous mark set would otherwise be trusted by the write
            # path. The book's own records are what a later reader can check — and passing the WHOLE list
            # is not a scoping decision this method has to make, because `footprint.redisposition` filters
            # to the run's own (provider, project) and discovery before judging anything.
            # `blockers_for`, so the gate is the one belonging to the run's own SURFACE (service /
            # dns). Calling `close_blockers` directly here would judge a DNS run by the service
            # derivation, which asks its completeness statement a question that statement never
            # answers — and this is the LAST gate before an immutable close, so a wrong answer here
            # is the one that gets signed.
            blockers = blockers_for(run_yobj, marks=self.list_externally_managed(),
                                    now=run_yobj.get("closed_at"))
            if blockers:
                raise AuditRunNotClosable(
                    f"refusing to file audit run {run_yobj['uuid']} as CLOSED — {len(blockers)} "
                    f"finding(s) are undispositioned:\n  - " + "\n  - ".join(blockers), blockers)
        # (Re-filing an OPEN run over an OPEN one is deliberately allowed — nothing has been claimed yet,
        # so a console re-post or a resumed write supersedes in place like every other record folder.)
        self.ensure_audit_run_type(signer=signer, committed_at=committed_at)
        return self._file_sharded_record(run_yobj, AUDIT_RUN_FOLDER, AUDIT_RUN_YTYPE,
                                         signer=signer, committed_at=committed_at)

    def get_audit_run(self, run_uuid: str) -> Optional[dict]:
        """One audit run by uuid, or None — the point lookup, no folder walk."""
        from .audit_run import AUDIT_RUN_FOLDER
        return self._read_sharded_record(AUDIT_RUN_FOLDER, run_uuid)[0]

    def list_audit_runs(self, *, project: Optional[str] = None, status: Optional[str] = None,
                        surface: Optional[str] = None) -> list:
        """The custodian's audit runs, newest LAST by `started_at` — the audit trail. Filters are
        conveniences (`status="open"` is "what is still outstanding"); nothing here judges a run.

        `surface` filters to one audit surface (`audit_run.SURFACES`), and it reads through `surface_of`
        so a run filed before the field existed answers to `"service"` — which is what those records are.
        A raw `r.get("surface") == surface` comparison would hide every legacy run from the filter that
        describes it, and "the service audit trail" with the older half missing is a trail whose gaps
        look like periods when nobody audited."""
        from .audit_run import AUDIT_RUN_FOLDER, surface_of
        rows = self._list_sharded_records(AUDIT_RUN_FOLDER, where=lambda r:
                                  (project is None or r.get("project") == project)
                                  and (status is None or r.get("status") == status)
                                  and (surface is None or surface_of(r) == surface))
        return sorted(rows, key=lambda r: (str(r.get("started_at") or ""), str(r.get("uuid") or "")))

    # ---- book versions (the anchored roots, made addressable) -------------------------------------------

    def define_book_version_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `book_version` yType (once, at custodian setup) — one record per FORK,
        carrying the one fact a fork creates that lives nowhere else: which book the new book's first root
        came from. Not one record per anchored root; every other version of a book is a commit yObj that
        already exists and is READ. Anchors. Returns the leaf kuri. Mirrors `define_audit_run_type`."""
        from .book_versions import BOOK_VERSION_LOCAL_TYPE
        return self._define_record_type(BOOK_VERSION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_book_version_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `book_version` yType — called by `file_book_version` before
        every write, so a custodian book provisioned before this type existed can record its first version
        without a separate provisioning step (the register-or-upgrade lesson). See `_ensure_record_type`."""
        from .book_versions import BOOK_VERSION_LOCAL_TYPE
        return self._ensure_record_type(BOOK_VERSION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_book_version(self, version_yobj: dict, *, signer: Any, committed_at: str) -> tuple:
        """Record a `book_version` yObj (from `physical.book_versions.build_book_version`) at
        `book_versions/<aa>/<bb>/<uuid>.yobj`. Returns `(kuri, path)`.

        **THE ONLY WRITER IS `fork_book`.** A revert files nothing (its chain event carries from→to plus
        the commit, so the event is the record) and an ordinary commit already has its own yObj. What this
        stores is the one fact none of those carry: which book a forked book took its content from.

        **THE GATE: A FILED RECORD IS IMMUTABLE, AND AN IDENTICAL RE-FILE IS A NO-OP.** A write that
        CHANGES a stored record — a different `source_book_uuid`, a different author, a different moment —
        is refused. This is the estate's only account of where a book's content came from, and an account
        that can be edited afterwards to name a different source is not one anybody can rely on.
        `audit_run`'s `RECORDED_DISCOVERY` freeze is the same discipline; here it covers the WHOLE record,
        because unlike a run a fork has no lifecycle to advance. The one field that may move is `label` —
        a name a human attaches after the fact, which describes the fork rather than asserting anything
        about what happened.

        An IDENTICAL re-file is allowed, and it is what keeps the act idempotent. The uuid is
        deterministic over `(book_uuid, root_kuri, anchored_at)` (see `physical.book_versions`), so a
        retried fulfilment or a resumed write produces the byte-identical record. Refusing that would turn
        an interrupted fork into a failure a human has to reason about, on a book that already exists.

        Reads the existing leaf through `_read_sharded_record`, so the gate sees the same record the write
        supersedes (the coupling `test_record_folder_sharding.py` pins). Registers-or-upgrades the
        book-local type first, so an existing custodian book can take its first version."""
        from .book_versions import (BOOK_VERSION_FOLDER, BOOK_VERSION_YTYPE, RECORD_KINDS,
                                    BookVersionError)
        for f in ("uuid", "book_uuid", "root_kuri", "anchored_at", "anchored_by"):
            if not str(version_yobj.get(f) or "").strip():
                raise BookVersionError(
                    f"a book_version needs {f!r} — refusing to file a version that cannot say which "
                    f"book was at which root, when, by whom")
        # RE-CHECKED HERE, not merely declared in `x:enum` — that keyword is an extension jsonschema
        # ignores, and this is the write path, which accepts ANY dict. `kind` is how a reader tells the
        # book moving forward from somebody moving it back; a filed version carrying an unknown one is
        # permanently unreadable in that sense and, because the record is immutable, uncorrectable.
        if version_yobj.get("kind") not in RECORD_KINDS:
            raise BookVersionError(f"a book_version's kind must be one of {RECORD_KINDS}; got "
                                   f"{version_yobj.get('kind')!r}")
        existing, _path = self._read_sharded_record(BOOK_VERSION_FOLDER, version_yobj["uuid"])
        if existing is not None:
            # `label` is exempt (see the docstring): it describes the version, it does not assert
            # anything about what happened. `description` follows it, because the builder derives the
            # description from the label and refusing the pair separately would make relabelling
            # impossible through the only builder there is.
            #
            # `ytype_version` / `ytype_uri` are exempt because THIS BOOK STAMPS THEM, at file time
            # (`content.schema.validate_yobj`), onto a record that arrives without them. Comparing them
            # would make the gate fire on the difference between an in-flight record and a stored one —
            # so every identical re-file would be refused as a rewrite, and the idempotent retry the
            # other half of this rule exists to permit would fail on its second run. They say which
            # version of the TYPE validated the leaf, never anything about the fork it describes.
            #
            # The comparison is a DIFF over every remaining key rather than a check of the schema's
            # declared properties, so a field added to this type later is frozen by default. A gate that
            # had to be taught about each new field would silently stop covering the newest one, which is
            # the field most likely to be got wrong.
            mutable = ("label", "description", "ytype_version", "ytype_uri")
            rewritten = sorted(k for k in set(existing) | set(version_yobj)
                               if k not in mutable and existing.get(k) != version_yobj.get(k))
            if rewritten:
                raise BookVersionError(
                    f"book_version {version_yobj['uuid']} already records that book "
                    f"{existing.get('book_uuid')} was forked from "
                    f"{existing.get('source_book_uuid')} at root {existing.get('root_kuri')} "
                    f"({existing.get('anchored_at')}), and this write changes {', '.join(rewritten)} — "
                    f"the record is a fact about the PAST and is immutable. It is the estate's only "
                    f"account of where that book's content came from, and an account that can be edited "
                    f"afterwards to name a different source is not one anybody can rely on. (An "
                    f"IDENTICAL re-file is allowed, so a retried fork is safe; only `label` may be "
                    f"restated.)")
        self.ensure_book_version_type(signer=signer, committed_at=committed_at)
        return self._file_sharded_record(version_yobj, BOOK_VERSION_FOLDER, BOOK_VERSION_YTYPE,
                                         signer=signer, committed_at=committed_at)

    def get_book_version(self, version_uuid: str) -> Optional[dict]:
        """One book version by uuid, or None — the point lookup, no folder walk."""
        from .book_versions import BOOK_VERSION_FOLDER
        return self._read_sharded_record(BOOK_VERSION_FOLDER, version_uuid)[0]

    def list_book_versions(self, *, book_uuid: Optional[str] = None,
                           kind: Optional[str] = None) -> list:
        """The version records this custodian holds, filtered to one book and/or one `kind` (there is one
        kind, `fork`). UNORDERED, like every other `_list_sharded_records` reader on this class: a fork
        record is looked up by its book, not scanned as a timeline, and there is no `list_versions` to
        own an ordering — that function was cut, along with the projection it would have ordered. A caller
        that wants a book's history walks the commit thread, which is where the history actually is."""
        from .book_versions import BOOK_VERSION_FOLDER
        return self._list_sharded_records(BOOK_VERSION_FOLDER, where=lambda r:
                                  (book_uuid is None or r.get("book_uuid") == book_uuid)
                                  and (kind is None or r.get("kind") == kind))

    # ---- governance requests (the request-book `request` type — status-tracked, on-chain) ------------

    def define_request_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `request` yType in this book's `/.ytypes/` (once, when the request book is
        founded), so request records validate against the resolved (base ⊕ request) schema via the book-local
        resolver — no YIP, no global bundle. Idempotent. Anchors. Returns the type leaf kuri. Mirrors
        `define_agent_type`."""
        from .requests import REQUEST_LOCAL_TYPE
        # (file_request / list_requests stay bespoke below — date-sharded path + a resumable cursor)
        return self._define_record_type(REQUEST_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_request_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `request` yType — the call every request WRITE makes first.
        Returns the type leaf kuri when it wrote one (a fresh book, or one carrying a doc older than
        `REQUEST_LOCAL_TYPE["$version"]`), else None. The `ensure_book_registration_type` twin; see
        `_ensure_record_type`.

        WHY THIS EXISTS: `define_request_type` is version-BLIND
        (`if_absent=False`) and runs ONLY at book founding (`bootstrap.stack`) plus two `ops/` scripts, so
        bumping `REQUEST_LOCAL_TYPE`'s `$version` did NOTHING at runtime — no shipped path ever re-consulted
        it on an existing book. A request book founded before the doc drifted therefore still holds the
        pre-drift copy, and `file_request`'s strict validation against THAT copy rejects far more than the
        `response`/`responded_at` the correspondence-reply path writes: `created_at` and `params` are
        rejected too, so a current `message` / `create_book` request cannot even be FILED. Calling this from
        `file_request` is what makes the bump do work — every write path (the ingress filer, the status
        advance in `_advance_request`, the `respond_to_request` re-file) funnels through that one method."""
        from .requests import REQUEST_LOCAL_TYPE
        return self._ensure_record_type(REQUEST_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    @attributed
    def file_request(self, request_yobj: dict, *, signer: Any, committed_at: str,
                     base_root: Optional[str] = None,
                     rebase: Optional[Callable[[], dict]] = None) -> tuple[str, str]:
        """Record a `request` yObj (from `physical.requests.build_request`) in the book's `requests/` area,
        then anchor. Validates against the book-local resolver (so `define_request_type` must have run first).
        **Date-sharded** at `requests/<YYYY-MM>/<DD>/<uuid>.yobj` (keyed on the request's stable `created_at`,
        like `conversations/`), so a book scales to thousands of requests without an unbounded flat folder —
        each file_request rewrites only the small day/month folders, not one O(N) list yObj. **Re-filing the
        same (created_at, uuid) supersedes** — exactly how the authority advances a request's status (a new
        immutable version at the same leaf; the version trail is the audit log). Returns `(kuri, path)`. Lives
        alongside — not inside — the 7 infra folders, so the census/reconcile ignore it. Mirrors `file_agent`."""
        from content.book_local_types import book_local_resolver
        from content.cascade import normalize_path
        from content.schema import validate_yobj

        self._ensure_current()
        # REGISTER-OR-UPGRADE the `request` type BEFORE validating against the book's own copy — the one
        # place that makes a `REQUEST_LOCAL_TYPE` `$version` bump reach an existing book.
        # Every request write funnels here EXCEPT the seatless ingress lane (`update_request_status`/
        # `_advance_request` and the `respond_to_request` re-file do; `requests.ingest_filer` does NOT —
        # it writes through `book.file` and the drain anchors separately in `ops/ingest.py`). This
        # docstring said "the ingress filer" for long enough that the claim was inherited downstream and
        # reported as fact about the commit subject; `derive_request_path` calls them "both filing paths"
        # and that is the accurate framing. A no-op read on the common path
        # (the book is current); it anchors only when it actually wrote the type leaf, and it never
        # downgrades a book that is AHEAD nor auto-reconciles a MAJOR gap (`local_type_state`). Done before
        # the CAS-pinned loop below so the pinned base is read AFTER any type-leaf anchor.
        self.ensure_request_type(signer=signer, committed_at=committed_at)
        # Kind-aware placement lives in ONE routine (physical.requests.derive_request_path), shared
        # with the ingest filer so the two filing paths can't diverge: pull_request → its target
        # book's numbered queue (max existing + 1, written into params), every other kind → the date
        # shard keyed on stable created_at. It may rebuild the yObj (the assigned pr_number).
        from .requests import derive_request_path

        # A FRESH pull_request number (max existing + 1) is allocated from the tree, so two concurrent
        # filers that saw the same max would COLLIDE on `pull-requests/<N>` (the second silently
        # overwriting the first). Making allocation collision-safe rides the SAME rule the audit's
        # rule 1 gives every anchor: PIN the CAS base. Each attempt (1) refreshes to the LIVE chain root
        # so N is derived off current state, then (2) anchors PINNED to that root — so a racer that
        # landed between our derive and our CAS turns into a CAS `Mismatch` (not a clobber). We detect
        # the halt chain-agnostically (physical stays loose from mnembook: catch the anchor failure, and
        # treat it as a stale-base halt IFF the live root MOVED off our pinned base — the unique
        # signature of an interloper), rebase (refresh + re-derive the next free N), and retry; on
        # exhaustion we RAISE (never a silent wrong-success). A status-advance re-file (pr_number already
        # set) is idempotent on a fixed leaf, so it rides the same loop harmlessly.
        fresh_pr = (request_yobj.get("kind") == "pull_request"
                    and not (request_yobj.get("params") or {}).get("pr_number"))
        read_root = getattr(self.archiver.mnembook, "channel_custodian_metadata", None)
        if fresh_pr:
            self.refresh()
        last_exc: Optional[BaseException] = None
        # A STATUS ADVANCE (`_advance_request`) passes `base_root` — the anchored root it READ the leaf at — so its
        # first attempt is pinned to what it decided from, not to whatever the chain holds by now; and `rebase`,
        # which on a stale base re-reads the leaf from the refreshed tree and rebuilds the advance from IT (or raises
        # `RequestChangedConcurrently` when another writer changed the leaf's status meanwhile). Without these a
        # retry re-filed the yObj built from the STALE leaf onto the new root, overwriting a custodian's decision
        # that landed in the window instead of refusing.
        for _attempt in range(6):
            if _attempt == 0 and base_root is not None:
                base = base_root
            else:
                base = (read_root(self.channel_id) or "") if read_root else None   # the CAS base we PIN to
            if _attempt > 0 and rebase is not None:
                request_yobj = restamp(rebase(), signer)  # from the refreshed leaf, or RequestChangedConcurrently
            yobj, path = derive_request_path(self._tree, request_yobj)
            validate_yobj(yobj, strict=True, require_schema=True,
                          load=book_local_resolver(self._tree, key=self.key))
            change = "modified" if self._tree.has_path(path) else "added"
            kuri = self._tree.file(path, _canon(yobj), key=self.key, signer=signer,
                                   ytype=yobj.get("ytype", "/ytypes/request/"))
            self._pending.append({"path": normalize_path(path), "kuri": kuri, "change": change})
            try:
                # A DETERMINISTIC TITLE, and deterministic is the point: `summary` rides inside the
                # signed commit, and it is the SIGNATURE that makes a rebuild differ, never the body.
                #
                # THE REASON IS NARROWER THAN "the request's own fields", which is what this said first and
                # is false — `change` is tree-derived and a fresh PR's number is assigned from the queue.
                # The property that actually holds: every value here is one the commit BODY already
                # carries, since `change` and `path` are the same locals written into the `documents[]` row
                # two lines above. So the title can never be the sole source of variance — if it moves, the
                # body moved with it, and a title that moves with the body is not a stability cost. That
                # framing is what protects this against a later edit reasoning "these are just request
                # fields, so adding one more is fine".
                #
                # Covers the status advances and the `respond_to_request` re-file. NOT the seatless ingress
                # lane, which never reaches here — `ops/ingest.py` writes its own summary for that.
                self.anchor(signer=signer, committed_at=committed_at, from_root=base,
                            summary=f"requests: {change} {request_yobj.get('kind') or 'request'} "
                                    f"at {normalize_path(path)}")
            except Exception as exc:  # noqa: BLE001 — a duck-typed chain error; classify by state below
                live = (read_root(self.channel_id) or "") if read_root else None
                if base is None or live == base:
                    raise                            # base unmoved ⇒ NOT a stale-base halt: a real error
                last_exc = exc                       # a racer advanced the root under our pinned base:
                self.refresh()                       # rebase to the live root, drop our orphaned staged
                self._pending = []                   # leaf, and re-derive the next free N on retry
                continue
            return kuri, normalize_path(path)         # anchored on the pinned base ⇒ we clobbered no one
        raise RuntimeError(f"file_request: exhausted rebase attempts anchoring "
                           f"{request_yobj.get('kind')!r} onto a moving root") from last_exc

    def list_requests(self, *, after: Optional[str] = None, after_date: Optional[str] = None,
                       status: Optional[str] = None, since: Optional[str] = None,
                       exclude_uuids: Optional[Any] = None) -> list[dict]:
        """The governance requests in this book (decrypted yObjs), for the owning authority's loop to walk —
        the CURRENT version of each (a superseded status update is the leaf that survives). Ordered
        chronologically by (shard-date, uuid) — oldest-first, stable across runs. `status=` filters (e.g. only
        `pending` to fulfil). Reads the `requests/` subtree, not the infra asset index (which excludes it).

        **Resumable, SHARD-PRUNED cursor.** Pass BOTH `after=<uuid>` and `after_date=<that request's
        created_at>` — the loop carries them from the previous page. Because a leaf path
        (`requests/<YYYY-MM>/<DD>/<uuid>.yobj`) already encodes (date, uuid), the cursor is a PATH and a single
        lexical `path > cursor_path` compare **prunes every earlier date shard without decrypting it** — so a
        resume decrypts only the requests AFTER the cursor (O(new), not O(total)); the loop just walks forward
        to the next record. Passing `after` alone (no `after_date`) falls back to a value-based cursor that
        decrypts all then filters (correct but O(total)). Unknown cursor ⇒ nothing is pruned wrongly.

        **A path cursor is NOT arrival order.** A request filed later on the cursor's day with a LOWER uuid, or
        created before midnight and anchored after the cursor moved into the next day, lands BEHIND
        `cursor_path` and `after=` never lists it. A reader that must see every request (the custodian loop)
        uses the window form instead: `since=<YYYY-MM-DD>` keeps every shard from that day on (inclusive,
        still a path compare, no decrypt), and `exclude_uuids=` names requests the caller already handled so
        their leaves are not decrypted at all. `after`/`after_date` remain for readers that page a snapshot."""
        self._ensure_current()
        prefix = f"/{REQUESTS_FOLDER}/"
        # The leaf path IS (shard-date, uuid), so cursor + shard pruning + ordering are all PATH-level (no
        # decrypt). Build the cursor as a path; keep only strictly-greater paths, then decrypt just those.
        # The per-book PR queues (requests/<book>/pull-requests/<N>, slice C) are EXCLUDED — their paths
        # don't carry the (date, uuid) key this cursor prunes on (they'd reappear on every page); the
        # merger reads them via `list_pull_requests`, the dedicated, number-ordered lane.
        cursor_path = None
        if after is not None and after_date is not None and len(after_date) >= 10:
            cursor_path = f"{prefix}{after_date[:7]}/{after_date[8:10]}/{after}.yobj"
        paths = sorted(p for p, _kuri in self._tree.subtree_leaves(prefix)
                       if p.startswith(prefix) and p.endswith(".yobj")
                       and "/pull-requests/" not in p)
        if cursor_path is not None:
            paths = [p for p in paths if p > cursor_path]        # PRUNE earlier shards — pure path compare, no decrypt
        if since is not None and len(since) >= 10:
            floor = f"{prefix}{since[:7]}/{since[8:10]}/"
            paths = [p for p in paths if p >= floor]             # the window: every shard from `since` on
        if exclude_uuids:
            skip = {f"{u}.yobj" for u in exclude_uuids}
            paths = [p for p in paths if p.rsplit("/", 1)[-1] not in skip]   # handled: never decrypted
        # decrypt ONLY the survivors; they are already in path order = (shard-date, uuid) = chronological.
        entries = [json.loads(b) for b in self._tree.retrieve_many(paths, key=self.key)]
        # legacy fallback: `after` WITHOUT `after_date` (no date to prune) — value-based on the same
        # (shard-date, uuid) key, robust even if the anchor was advanced off a `status` filter (found pre-filter).
        if after is not None and cursor_path is None:
            def _key(e: dict) -> tuple:
                ca = e.get("created_at", "")
                return (f"{ca[:7]}/{ca[8:10]}" if len(ca) >= 10 else "", str(e.get("uuid")))
            anchor = next((e for e in entries if str(e.get("uuid")) == str(after)), None)
            if anchor is not None:
                akey = _key(anchor)
                entries = [e for e in entries if _key(e) > akey]
        if status is not None:
            entries = [e for e in entries if e.get("status") == status]
        return entries

    def _request_leaf_path(self, request_uuid: str, created_at: str) -> str:
        """The date-sharded leaf path for one request — `requests/<YYYY-MM>/<DD>/<uuid>.yobj`.

        ONE expression, because `get_request` READS this path and `update_request_status` WRITES it, and a
        fulfiller that gates on the live status is only as sound as those two agreeing. Duplicated, the two
        literals drifted silently past every test in this repo: a one-character change to either slice makes
        the read miss a leaf that is sitting right there (so every fulfilment refuses "not there"), or — with
        the wrong pair of timestamps — reads one leaf and advances another."""
        return f"/{REQUESTS_FOLDER}/{created_at[:7]}/{created_at[8:10]}/{request_uuid}.yobj"

    def get_request(self, request_uuid: str, *, created_at: str) -> Optional[dict]:
        """The CURRENT version of one request leaf, by (uuid, created_at) — or None when there is none.

        The single-leaf twin of `list_requests`, addressing the same date-sharded path
        (`requests/<YYYY-MM>/<DD>/<uuid>.yobj`) that `update_request_status` advances. It exists so a
        fulfiller can gate on the LIVE status rather than on a status it was handed: a governance decision
        travels as a yObj through a queue, and by the time it is acted on the leaf may have been rejected,
        already fulfilled, or advanced by another hand. Gating on the copy is gating on a snapshot — the
        decision looks guarded and is not.

        A read, not a walk: one path retrieve, so the check costs nothing worth trading away."""
        self._ensure_current()
        if not request_uuid or not created_at or len(created_at) < 10:
            return None
        path = self._request_leaf_path(request_uuid, created_at)
        if not self._tree.has_path(path):
            return None
        return json.loads(self._tree.retrieve(path, key=self.key))

    def update_request_status(self, request_uuid: str, new_status: str, *, created_at: str, signer: Any,
                              committed_at: str, result: Any = None,
                              routed_to: Optional[str] = None,
                              routed_at: Optional[str] = None,
                              expect_status: Optional[str] = None) -> tuple[str, str]:
        """Advance a request's `status` (pending → in_progress → done / rejected) by re-filing it — the same
        (created_at, uuid), a new immutable version at the SAME date-sharded leaf (the version trail is the
        fulfillment audit log; the leaf never moves because the shard key is the immutable `created_at`, not the
        advance time). Reads the current request, changes only its status (everything else preserved),
        re-validates + files + anchors. `created_at` is the request's OWN creation date (the loop has it from
        `list_requests`), needed to address its shard. Returns `(kuri, path)`. The authority's loop calls this
        as it fulfils/declines — never auto-signing the fulfillment extrinsic itself (an explicit operator
        decision).

        `routed_to`/`routed_at` annotate a RELAY advance (status → `routed`): the authority records which
        role-holding operator it relayed the request to. They are carried into the rebuilt leaf (and preserved
        across every LATER advance) — the relay audit survives the status machine, like `response`.

        `expect_status` is the status the CALLER decided on (from its own read of the request). When given, the
        advance refuses with `RequestChangedConcurrently` — writing nothing — if the LIVE leaf holds a different
        status: a decision that landed between the caller's read and this call stands, instead of being built over.
        Omitted, the advance builds from the live leaf whatever its status (the legacy behaviour)."""
        from .requests import REQUEST_STATUSES

        if new_status not in REQUEST_STATUSES:
            raise ValueError(f"new_status={new_status!r} not in {REQUEST_STATUSES}")
        if not created_at or len(created_at) < 10:
            raise ValueError("created_at (the request's creation date) is required to address its shard")
        self._ensure_current()
        base_root = self._live_base()
        path = self._request_leaf_path(request_uuid, created_at)
        if not self._tree.has_path(path):
            raise KeyError(f"no request {request_uuid!r} at {path} (check created_at={created_at!r})")
        cur = json.loads(self._tree.retrieve(path, key=self.key))
        self._check_expected_status(cur, expect_status, new_status)
        return self._advance_request(cur, new_status, result=result, signer=signer,
                                     committed_at=committed_at, routed_to=routed_to, routed_at=routed_at,
                                     base_root=base_root)

    @staticmethod
    def _check_expected_status(cur: dict, expect_status: Optional[str], new_status: str) -> None:
        """Refuse a status advance whose caller decided on a status the live leaf no longer holds."""
        if expect_status is not None and cur.get("status") != expect_status:
            raise RequestChangedConcurrently(
                f"request {cur.get('uuid')!r} is {cur.get('status')!r}, not the {expect_status!r} this advance to "
                f"{new_status!r} was decided from — not written; the other writer's decision stands")

    def file_answer(self, request: dict, answer: Callable[[dict], dict], *, signer: Any, committed_at: str,
                    expect_status: Optional[str] = None) -> tuple[str, str]:
        """File the AUTHORITY'S ANSWER to a request (`physical.requests.respond_to_request`, passed as the
        `answer(base_yobj) -> answered_yobj` builder) with the same protection a status advance has: the answer is
        built from the leaf as it is at the LIVE anchored root, its first attempt is pinned to that root, a stale-base
        retry rebuilds from the refreshed leaf, and a leaf whose status CHANGED meanwhile is never overwritten —
        `RequestChangedConcurrently`, nothing written. Filing the answer straight with `file_request` built it from
        the caller's copy of the request, so a decision that landed after the caller read it was replaced by it.

        `expect_status` is the status the caller decided from (usually `request["status"]`); the live leaf must
        still hold it. A leaf not in this book yet is filed as given (nothing to protect). Returns `(kuri, path)`."""
        from .requests import derive_request_path

        self._ensure_current()
        base_root = self._live_base()

        def live() -> Optional[dict]:
            _, path = derive_request_path(self._tree, request)
            return json.loads(self._tree.retrieve(path, key=self.key)) if self._tree.has_path(path) else None

        cur = live()
        answered = answer(cur if cur is not None else request)
        if cur is not None:
            self._check_expected_status(cur, expect_status, answered.get("status"))

        def rebase() -> dict:
            now = live()
            if cur is None and now is not None:         # filed by another writer meanwhile: gate on it too
                self._check_expected_status(now, expect_status, answered.get("status"))
            if cur is not None and (now is None or now.get("status") != cur.get("status")):
                raise RequestChangedConcurrently(
                    f"request {cur.get('uuid')!r} went from {cur.get('status')!r} to "
                    f"{(now or {}).get('status')!r} while its answer ({answered.get('status')!r}) was anchoring — "
                    f"not written; the other writer's decision stands")
            return answer(now if now is not None else request)

        return self.file_request(answered, signer=signer, committed_at=committed_at, base_root=base_root,
                                 rebase=rebase)

    def _live_base(self) -> Optional[str]:
        """Bring the tree to the LIVE anchored root and return it, so a status advance reads the leaf it decides
        from at exactly the root its anchor will be pinned to. None (no pinning: the legacy live-root read) when the
        book holds filed-but-unanchored work (a refresh would drop it) or the chain exposes no root."""
        if self._pending or getattr(self.archiver.mnembook, "channel_custodian_metadata", None) is None:
            return None
        self.refresh()
        root = self.archiver.mnembook.channel_custodian_metadata(self.channel_id) or ""
        return root if root == (self._tree.root_kuri or "") else None

    def _advance_request(self, cur: dict, new_status: str, *, result: Any, signer: Any,
                         committed_at: str, routed_to: Optional[str] = None,
                         routed_at: Optional[str] = None, base_root: Optional[str] = None) -> tuple[str, str]:
        """The shared status-advance core: rebuild the request at the NEW status (params preserved,
        auto-derived label/description regenerated, result merged) and re-file it — `file_request`
        routes it back to its own leaf (the date shard, or a PR's numbered queue slot via
        params.pr_number). The version trail at that one path is the fulfilment audit log.

        THE PRESERVATION FIX: `build_request` only knows the fields it takes, so a naive rebuild
        SILENTLY DROPS everything the answer/thread/relay lanes added to the leaf (`in_reply_to`,
        `routed_to`/`routed_at`, `response`/`responded_at`) — every status advance would wipe a
        recorded answer and the relay audit. We therefore (a) thread `in_reply_to` + `routed_*`
        THROUGH build_request (carrying the current values forward, letting a caller's new `routed_*`
        override on a relay advance), and (b) re-apply the answer fields (`response`/`responded_at`,
        which build_request does not take) onto the rebuilt leaf. So an advance preserves the whole
        record, mutating only `status` (+ any merged `result` / new relay annotation)."""
        from .requests import build_request, derive_request_path

        def build(cur: dict) -> dict:
            # Regenerate an AUTO-derived label/description for the NEW status (else the version trail would still
            # read "(pending)" after advancing); preserve any operator-CUSTOM text. `build_request`'s auto defaults
            # embed the status, so a value match means it was auto-derived → pass None to let it re-derive.
            old_label_auto = f"{cur['kind']} ({cur.get('status')})"
            old_desc_auto = (f"{cur['kind']} request by {cur['requester']} targeting {cur['target']} "
                             f"[{cur.get('status')}]")
            label = None if cur.get("label") == old_label_auto else cur.get("label")
            description = None if cur.get("description") == old_desc_auto else cur.get("description")
            updated = build_request(
                cur["kind"], cur["target"], cur["requester"],
                created_at=cur["created_at"], amount=cur.get("amount"),
                params=cur.get("params"),   # preserve orchestration params across a status advance (else a
                status=new_status,          # publish_application loses {subdomain,service_kind,…} at in_progress)
                in_reply_to=cur.get("in_reply_to"),         # preserve the thread link across advances
                routed_to=routed_to or cur.get("routed_to"),   # carry the relay audit forward; a new relay
                routed_at=routed_at or cur.get("routed_at"),   # advance may set/override it
                name=cur.get("name"), label=label, description=description,
                uuid=cur["uuid"])
            # Re-apply the answer fields build_request does not take (else an advance past `answered`/`closed`
            # would wipe a recorded answer) — the load-bearing preservation the correspondence/relay lanes need.
            for f in ("response", "responded_at"):
                if cur.get(f) is not None:
                    updated[f] = cur[f]
            merged_result = {**(cur.get("result") or {}), **(result or {})}
            if merged_result:
                updated["result"] = merged_result           # the requester's window: endpoints, ids — never secrets
            return updated

        def rebase() -> dict:
            # THE CAS RETRY (file_request refreshed to the live root after a stale-base halt): rebuild from the leaf AS
            # IT IS NOW. If another writer changed its status in the window — a custodian's decision — refuse: their
            # version stands, nothing of this advance is written.
            _, path = derive_request_path(self._tree, cur)
            now = json.loads(self._tree.retrieve(path, key=self.key)) if self._tree.has_path(path) else None
            if now is None or now.get("status") != cur.get("status"):
                raise RequestChangedConcurrently(
                    f"request {cur.get('uuid')!r} went from {cur.get('status')!r} to "
                    f"{(now or {}).get('status')!r} while this advance to {new_status!r} was anchoring — not "
                    f"written; the other writer's decision stands")
            return build(now)

        return self.file_request(build(cur), signer=signer, committed_at=committed_at, base_root=base_root,
                                 rebase=rebase)

    # ---- the per-book pull-request queue -------------------

    def list_pull_requests(self, *, target_book: Optional[str] = None,
                           status: Optional[str] = None) -> list[dict]:
        """The numbered PR queue(s) — `requests/<book>/pull-requests/<N>.yobj` — the merger's lane,
        SEPARATE from `list_requests`' date-sharded feed (a PR path carries no (date, uuid) cursor
        key). Number-ordered per target book; `target_book=None` walks every book's queue. Each
        record's `params.pr_number` is its queue identity."""
        from .requests import pr_prefix

        self._ensure_current()
        prefixes = ([pr_prefix(target_book)] if target_book else None)
        paths = [path for path, _kuri in self._tree.subtree_leaves(f"/{REQUESTS_FOLDER}/")   # SCOPED
                 if "/pull-requests/" in path and path.endswith(".yobj")
                 and path.startswith(f"/{REQUESTS_FOLDER}/")
                 and (prefixes is None or any(path.startswith(p) for p in prefixes))]
        out = [rec for rec in (json.loads(b) for b in self._tree.retrieve_many(paths, key=self.key))
               if status is None or rec.get("status") == status]
        out.sort(key=lambda r: (r.get("target", ""), int((r.get("params") or {}).get("pr_number", 0))))
        return out

    def update_pull_request_status(self, target_book: str, number: int, new_status: str, *,
                                   signer: Any, committed_at: str,
                                   result: Any = None,
                                   expect_status: Optional[str] = None) -> tuple[str, str]:
        """Advance a PR's status by re-filing its numbered leaf (`pending → in_progress →
        done/rejected`; `done` = merged, with the merge outcome in `result`). Same advance core as
        `update_request_status`; the leaf never moves — the review trail lives at one path. Like it, the advance reads
        the leaf at the LIVE anchored root and pins its first attempt there (`base_root`), and `expect_status` makes it
        refuse with `RequestChangedConcurrently` when the live leaf is not at the status the caller decided from."""
        from .requests import REQUEST_STATUSES, pr_shard_path

        if new_status not in REQUEST_STATUSES:
            raise ValueError(f"new_status={new_status!r} not in {REQUEST_STATUSES}")
        self._ensure_current()
        base_root = self._live_base()
        path = pr_shard_path(target_book, number)
        if not self._tree.has_path(path):
            raise KeyError(f"no pull request #{number} for book {target_book!r} at {path}")
        cur = json.loads(self._tree.retrieve(path, key=self.key))
        self._check_expected_status(cur, expect_status, new_status)
        return self._advance_request(cur, new_status, result=result, signer=signer,
                                     committed_at=committed_at, base_root=base_root)

    def read_pull_request(self, target_book: str, number: int) -> dict:
        """ONE PR by number — the merger's read before reviewing or merging. Raises `KeyError` rather
        than returning None: every caller here is about to act on the record, and a None that flows
        into a merge decision is worse than a stop."""
        from .requests import pr_shard_path

        self._ensure_current()
        path = pr_shard_path(target_book, number)
        if not self._tree.has_path(path):
            raise KeyError(f"no pull request #{number} for book {target_book!r} at {path}")
        return json.loads(self._tree.retrieve(path, key=self.key))

    def append_pr_review(self, target_book: str, number: int, *, reviewer: str, verdict: str,
                         reviewed_commit_kuri: str, signer: Any, committed_at: str,
                         body: Optional[str] = None, checks: Any = None,
                         new_status: Optional[str] = None) -> tuple[str, str]:
        """Record a review on PR #`number` — the review THREAD, as a re-file of the same numbered leaf.

        WHY NOT A NEW RECORD TYPE. A `pr_review` type would need its own sharded folder, its own
        uniqueness rule and its own numbering, while the PR leaf already gives an append-only trail at
        one stable path — and every re-file is an anchored flip, so the thread is totally ordered by the
        chain with each version's author attested by the extrinsic that landed it. That is a stronger
        audit record than an unsigned comment table, for zero new types.

        `reviewed_commit_kuri` IS REQUIRED, and it is the security-bearing field: **an approval
        authorizes one tip, not a branch.** If the contributor pushes again the branch head moves and
        every prior approval is stale by construction, so a merger (or any auto-merge rule) must refuse
        to land a tip no review names — the direct analogue of the non-FF lease guard the protocol
        already applies to ref advances. A review that could not say WHICH tip it read would make
        "approved" mean nothing on a moving branch. See `physical.requests.approving_review_for`.

        `new_status` is optional and separate on purpose: recording a comment must not have to move the
        governance status, and moving the status must not have to invent a review. Pass it when the two
        genuinely coincide (an approval that also claims the PR: `in_progress`)."""
        from .requests import PR_REVIEW_VERDICTS

        if verdict not in PR_REVIEW_VERDICTS:
            raise ValueError(f"verdict={verdict!r} not in {PR_REVIEW_VERDICTS}")
        if not str(reviewed_commit_kuri or "").strip():
            raise ValueError(
                "a review must name the commit it reviewed (reviewed_commit_kuri) — an approval "
                "authorizes ONE tip, and one that cannot say which tip cannot be checked for staleness")
        cur = self.read_pull_request(target_book, number)
        params = dict(cur.get("params") or {})
        entry = {"reviewer": reviewer, "at": committed_at, "verdict": verdict,
                 "reviewed_commit_kuri": reviewed_commit_kuri}
        if body:
            entry["body"] = body
        if checks:
            entry["checks"] = list(checks)
        params["reviews"] = list(params.get("reviews") or []) + [entry]
        # `review_state` mirrors the verdict for the surfaces that read it, but the governance `status`
        # stays authoritative where the two overlap — so this never writes a terminal review_state.
        params["review_state"] = {"approve": "approved", "request_changes": "changes_requested",
                                  "comment": params.get("review_state") or "open"}[verdict]
        cur = {**cur, "params": params}
        return self._advance_request(cur, new_status or cur.get("status") or "pending",
                                     result=None, signer=signer, committed_at=committed_at)

    # ---- the directory (the request book's `book_summary` discovery cards) ---------------------------

    def define_summary_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `book_summary` yType in this book's `/.ytypes/` (once, when the request
        book is founded), so summary cards validate against the resolved (base ⊕ book_summary) schema via
        the book-local resolver — no YIP, no global bundle. Idempotent. Anchors. Returns the type leaf kuri.
        Mirrors `define_request_type`."""
        from .directory import BOOK_SUMMARY_LOCAL_TYPE
        return self._define_record_type(BOOK_SUMMARY_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_summary(self, summary_yobj: dict, *, signer: Any, committed_at: str) -> tuple[str, str]:
        """Record a `book_summary` card (from `physical.directory.build_book_summary`) in the book's
        `directory/` area, then anchor. FOR the request book — the shared discovery surface whose actants are
        the whole subnet tier below, so any agent that worked in a book can leave/refresh its card. Validates
        against the book-local resolver (so `define_summary_type` must have run first). **UUID-sharded** at
        `directory/<aa>/<bb>/<book_uuid>.yobj` — sharded UP FRONT per the design rule (a growing folder is
        never laid out linear), and ONE leaf per described book: re-filing the same book's card **supersedes
        in place** (the version trail is the description's history), so a refresh rewrites only its small
        shard bucket. Returns `(kuri, path)`. Lives alongside — not inside — the 7 infra folders, so the
        census/reconcile ignore it. Mirrors `file_request`."""
        # The directory's identity contract: the card's `uuid` IS the described book's uuid — what makes the
        # leaf one-per-book, `read_summary` a point lookup, and supersede-in-place honest. A hand-built card
        # with a mismatched pair would orphan its own book's leaf — or shadow ANOTHER book's (poisoning).
        # Enforce the coupling at the door (the schema validates them as independent strings).
        if summary_yobj.get("uuid") != summary_yobj.get("book_uuid"):
            raise ValueError(f"book_summary uuid ({summary_yobj.get('uuid')!r}) must equal book_uuid "
                             f"({summary_yobj.get('book_uuid')!r}) — the directory leaf is keyed by the "
                             f"described book")
        return self._file_record(summary_yobj, _uuid_shard(DIRECTORY_FOLDER, summary_yobj["uuid"]),
                                 "/ytypes/book_summary/", signer=signer, committed_at=committed_at)

    def list_summaries(self) -> list[dict]:
        """Every book's discovery card (decrypted yObjs) — the CURRENT version of each — for an agent to scan.
        No cursor: the directory is one card per book (a full enumeration or a point lookup, `read_summary`)."""
        return self._list_records(DIRECTORY_FOLDER)

    def read_summary(self, book_uuid: str) -> Optional[dict]:
        """ONE book's discovery card, or None if it was never listed (an unlisted book is a custodian's
        legitimate choice — absence is not an error). The uuid-sharded path is deterministic in `book_uuid`,
        so this is a point lookup — no walk, no enumeration."""
        self._ensure_current()
        path = _uuid_shard(DIRECTORY_FOLDER, book_uuid)
        if not self._tree.has_path(path):
            return None
        return json.loads(self._tree.retrieve(path, key=self.key))

    # ---- consent (the operator's `decision_policy` standing rules) -----------------------------------

    def define_policy_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `decision_policy` yType in this book's `/.ytypes/` (once, in the OPERATOR'S
        OWN principal book), so policy rules validate against the resolved (base ⊕ decision_policy) schema
        via the book-local resolver — no YIP, no global bundle. Idempotent. Anchors. Returns the type leaf
        kuri. Mirrors `define_request_type`."""
        from .policy import DECISION_POLICY_LOCAL_TYPE
        return self._define_record_type(DECISION_POLICY_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_policy_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `decision_policy` yType — the call every rule write makes
        first, so a `DECISION_POLICY_LOCAL_TYPE` `$version` bump reaches an EXISTING operator principal book.
        Mirrors `ensure_domain_mapping_type`.

        THIS DID NOT EXIST UNTIL THE DOC NEEDED A REAL SCHEMA CHANGE, which is exactly the order the type
        doc's own comment prescribes. `connect_book` and `discover` both added themselves to `REQUEST_KINDS`
        AND `NON_DELEGABLE_KINDS`, so the derived `kind` x:enum came out byte-identical and no bump was owed;
        `link_domain` is the first DELEGABLE addition, so the enum genuinely changes and the bump is real. A
        bump with no version-aware write path is the INERT bump this codebase already paid for once (an earlier
        frozen-1.1.0 `request` doc) — it looks fixed and reaches no book — so the write path comes first and
        the bump second."""
        from .policy import DECISION_POLICY_LOCAL_TYPE
        return self._ensure_record_type(DECISION_POLICY_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_policy(self, policy_yobj: dict, *, signer: Any, committed_at: str) -> tuple[str, str]:
        """Record a `decision_policy` rule (from `physical.policy.build_policy`) UUID-sharded at
        `policy/<aa>/<bb>/<uuid>.yobj` — re-filing the same uuid supersedes in place (the version trail is the
        leash-consumption / consent audit log). FOR the operator's OWN principal book (consent is local LAW).

        REGISTER-OR-UPGRADE first: `_file_record` strict-validates against THIS BOOK's stored copy of the
        type, so on a book provisioned by an older build the first rule naming a newly-delegable kind would
        be rejected by its own ledger (`additionalProperties: False` / the resolved schema). The rule's own
        vocabulary was already re-checked at build (`build_policy`), which is the wall; this is what lets the
        book agree with it."""
        self.ensure_policy_type(signer=signer, committed_at=committed_at)
        return self._file_record(policy_yobj, _uuid_shard(POLICY_FOLDER, policy_yobj["uuid"]),
                                 "/ytypes/decision_policy/", signer=signer, committed_at=committed_at)

    def list_policies(self, *, status: Optional[str] = None) -> list[dict]:
        """The operator's standing rules — the CURRENT version of each — for the request loop's judge step
        (it wants `status="active"`; `match_policy` decides from there)."""
        return self._list_records(POLICY_FOLDER, where=lambda r: status is None or r.get("status") == status)

    def revoke_policy(self, policy_uuid: str, *, signer: Any, committed_at: str) -> tuple[str, str]:
        """Withdraw a standing rule — set `status=\"revoked\"` and re-file the SAME uuid-sharded leaf
        (everything else preserved verbatim: the counters, the leash, the created_at — the version trail
        shows exactly what consent looked like when it was withdrawn). A revoked rule never matches
        (`match_policy` checks status first). Mirrors `update_request_status`'s read→re-file shape — no
        build round-trip needed, just flip the one field and let `file_policy` re-validate. KeyError (with
        the computed path) if there is no such rule. Returns `(kuri, path)`."""
        self._ensure_current()
        path = _uuid_shard(POLICY_FOLDER, policy_uuid)
        if not self._tree.has_path(path):
            raise KeyError(f"no policy {policy_uuid!r} at {path}")
        cur = json.loads(self._tree.retrieve(path, key=self.key))
        cur["status"] = "revoked"
        return self.file_policy(cur, signer=signer, committed_at=committed_at)

    # ---- app roles + operator seats (the policy plane — FOLDER-STATE, no counters — YIP-0021) --------
    # State lives in the PATH, never a `status` field: an app_role is under app_roles/{active|revoked}/, an
    # operator_seat under members/{active|rotated}/. A revoke/rotate MOVES the leaf between subtrees (file the
    # destination + unfile the source, ONE anchor) so "who holds roles / how many active members" is a
    # subtree listing — no stored count can drift from the data.

    def _move_leaf(self, dest_yobj: dict, dest_path: str, src_path: str, ytype: str, *, signer: Any,
                   committed_at: str) -> tuple[str, str]:
        """Move a leaf between folder-state subtrees in ONE commit: file `dest_yobj` at `dest_path`
        (deferred anchor), then `unfile` the `src_path` leaf (tree surgery — `TreeBook.unfile`, the commit
        schema's "removed" producer; the sealed bytes + prior anchored roots are untouched), record the
        removal in `_pending` as a "removed" delta (the anchor attests only live blobs), and anchor ONCE.
        Returns the destination `(kuri, path)`."""
        # 1) file the destination record, DEFERRING the anchor so both acts land in one commit.
        kuri, dest_norm = self._file_record(dest_yobj, dest_path, ytype, signer=signer,
                                            committed_at=committed_at, anchor=False)
        # 2) retire the source leaf from the tree (re-cascades locally) + stage the "removed" delta.
        self._retire_leaf(src_path)
        # 3) ONE anchor for the whole move.
        self.anchor(signer=signer, committed_at=committed_at)
        return kuri, dest_norm

    def define_app_role_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `app_role` yType (once, in the custodian's book). Anchors. Returns the type
        leaf kuri. Mirrors `define_policy_type`."""
        from .app_role import APP_ROLE_LOCAL_TYPE
        return self._define_record_type(APP_ROLE_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_app_role(self, role_yobj: dict, *, signer: Any, committed_at: str) -> tuple[str, str]:
        """Record an `app_role` (from `physical.app_role.build_app_role`) in the ACTIVE subtree at
        `app_roles/active/<aa>/<bb>/<uuid>.yobj` — re-filing the same uuid supersedes (a role edit). NO status
        field: an active record IS a live grant. Returns `(kuri, path)`. Mirrors `file_policy`."""
        from .app_role import APP_ROLE_YTYPE, APP_ROLES_FOLDER
        return self._file_record(role_yobj, _uuid_shard(f"{APP_ROLES_FOLDER}/active", role_yobj["uuid"]),
                                 APP_ROLE_YTYPE, signer=signer, committed_at=committed_at)

    def list_app_roles(self, *, app_id: Optional[str] = None, operator: Optional[str] = None,
                       subtree: str = "active") -> list[dict]:
        """The app_role records in a subtree (`active` — the live grants, the default — or `revoked`), the
        CURRENT version of each, optionally filtered by `app_id`/`operator`. Counting them IS the count
        (no counters). Mirrors `list_policies`, walking `app_roles/<subtree>/`."""
        from .app_role import APP_ROLES_FOLDER
        return self._list_records(f"{APP_ROLES_FOLDER}/{subtree}", where=lambda r:
                                  (app_id is None or r.get("app_id") == app_id)
                                  and (operator is None or r.get("operator") == operator))

    def revoke_app_role(self, app_id: str, operator: str, *, signer: Any,
                        committed_at: str) -> tuple[str, str]:
        """Revoke an operator's roles on an app by MOVING the leaf active→revoked (folder-state, no status
        flip): read the active record, bump `updated_at`, file it under `app_roles/revoked/<aa>/<bb>/<uuid>`,
        and unfile the active leaf — ONE anchor. KeyError if there is no active record. Returns the revoked
        `(kuri, path)`."""
        from .app_role import APP_ROLE_YTYPE, APP_ROLES_FOLDER, app_role_uuid
        self._ensure_current()
        uuid = app_role_uuid(app_id, operator)
        active_path = _uuid_shard(f"{APP_ROLES_FOLDER}/active", uuid)
        if not self._tree.has_path(active_path):
            raise KeyError(f"no active app_role for ({app_id!r}, {operator!r}) at {active_path}")
        cur = json.loads(self._tree.retrieve(active_path, key=self.key))
        cur["updated_at"] = committed_at
        revoked_path = _uuid_shard(f"{APP_ROLES_FOLDER}/revoked", uuid)
        return self._move_leaf(cur, revoked_path, active_path, APP_ROLE_YTYPE,
                               signer=signer, committed_at=committed_at)

    def define_operator_seat_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `operator_seat` yType (once). Anchors. Returns the type leaf kuri."""
        from .app_role import OPERATOR_SEAT_LOCAL_TYPE
        return self._define_record_type(OPERATOR_SEAT_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_operator_seat_pinned(self, seat_yobj: dict, *, signer: Any, committed_at: str,
                                  only: Optional[tuple] = None) -> tuple[str, str]:
        """`file_operator_seat`, decided from the ANCHORED ch1 and pinned to it: when another writer landed in between, it is
        decided again from what they left, so neither write undoes the other. What did not land leaves nothing behind.
        `only`: the fields this write is about. The rest of a seat that is on record stays as it is THERE, whatever
        `seat_yobj` says of it; a seat that is not on record is filed whole."""
        from .app_role import MEMBERS_FOLDER
        given, active_path = seat_yobj, _uuid_shard(f"{MEMBERS_FOLDER}/active", seat_yobj["uuid"])
        for attempt in range(6):
            self.base_on_anchored()
            base, ours = self._tree.root_kuri, None
            try:
                if only and self._tree.has_path(active_path):
                    seat_yobj = {**json.loads(self._tree.retrieve(active_path, key=self.key)),
                                 **{k: given[k] for k in only if k in given}}
                else:
                    seat_yobj = given
                filed = self.file_operator_seat(seat_yobj, signer=signer, committed_at=committed_at, anchor=False)
                ours = self._tree.root_kuri
                self.anchor(signer=signer, committed_at=committed_at, from_root=base or "",
                            summary=f"seat {seat_yobj.get('operator_address')}")
                return filed
            except BaseException as exc:  # an interrupt too: what was filed must not stay behind
                now = self._drop_unlanded(base)
                if not isinstance(exc, Exception):
                    raise
                if ours is not None and now == ours:
                    return filed                                # it landed, and then something after it raised
                if now is None or now == base or attempt == 5:
                    raise
        raise AssertionError("unreachable")

    def file_operator_seat(self, seat_yobj: dict, *, signer: Any, committed_at: str,
                           anchor: bool = True) -> tuple[str, str]:
        """Seat an operator in the ACTIVE registry at `members/active/<aa>/<bb>/<uuid>.yobj` — re-seating the
        same address supersedes. ENFORCES NEVER-REINSTATE: if the address's uuid is already under
        `members/rotated/`, this RAISES `ValueError` (no override flag) — a dispensed address can never come
        back. Returns `(kuri, path)`. `anchor=False` only stages it (`file_operator_seat_pinned`)."""
        from .app_role import MEMBERS_FOLDER, OPERATOR_SEAT_YTYPE, own_request_book
        self._ensure_current()
        uuid = seat_yobj["uuid"]
        rotated_path = _uuid_shard(f"{MEMBERS_FOLDER}/rotated", uuid)
        if self._tree.has_path(rotated_path):
            rec = json.loads(self._tree.retrieve(rotated_path, key=self.key))
            raise ValueError(f"address {seat_yobj.get('operator_address')!r} was rotated on "
                             f"{rec.get('rotated_at')!r} and can never be reinstated")
        # A RE-SEAT SUPERSEDES THE SAME LEAF, so anything the incoming record omits is DROPPED — and
        # `console_user_id` is a LINK the custodian granted, not state the writer is restating. Three
        # constructors build this record (`join_accept`'s re-seat, the backfill, a rotation) and only one
        # of them ever knew about the field; `join_accept` is explicitly a re-runnable flow, so a second
        # run silently unlinked the operator's console account and nothing said so — the seat simply
        # looked like an operator who does not use the console.
        #
        # Carried HERE rather than at each call site because this is the single write every constructor
        # funnels through: fixing the callers fixes today's three and not the next one.
        #
        # Omission means KEEP, deliberately. An unlink is a distinct act and needs a distinct mechanism;
        # inferring it from a field a caller merely did not mention is how a link gets destroyed by a
        # flow that was not thinking about it — which is the bug this closes.
        active_path = _uuid_shard(f"{MEMBERS_FOLDER}/active", uuid)
        if "console_user_id" not in seat_yobj and self._tree.has_path(active_path):
            # A NON-EMPTY STRING, not merely "not None" — see `_kept_console_user_id`, which the
            # rotation reads too. `minLength: 1` refuses `""` on the way in, but a leaf written before
            # that schema change can hold one, and carrying it forward would make EVERY later write of
            # this seat invalid with no escape: omission means KEEP and there is no unlink mechanism, so
            # both a re-seat and a rotation would raise forever. An operator whose address cannot be
            # retired is a worse outcome than a dropped link.
            prior = _kept_console_user_id(json.loads(self._tree.retrieve(active_path, key=self.key)))
            if prior is not None:
                seat_yobj = {**seat_yobj, "console_user_id": prior}
        # `binds_to` / `machine_of` (1.3.0) are KEPT the same way: a re-seat that does not restate the binding
        # (a plain re-run) must not erase the one fact that stops a retry making a second person.
        if "binds_to" not in seat_yobj and self._tree.has_path(active_path):
            prior_rec = json.loads(self._tree.retrieve(active_path, key=self.key))
            if isinstance(prior_rec.get("binds_to"), str):
                seat_yobj = {**seat_yobj, "binds_to": prior_rec["binds_to"],
                             **({"machine_of": prior_rec["machine_of"]}
                                if isinstance(prior_rec.get("machine_of"), str) else {})}
        # The operator's OWN request book is KEPT, and never replaced: this record is what puts the book on the list, and
        # a book off the list is neither read nor protected, while its key and its asks still exist. Half a book on
        # record may be completed by a pair that agrees with it. Checked only when the pair CHANGES, so another
        # operator's bad record never stops a plain re-seat.
        pair = ("request_book", "request_channel")
        now = {k: seat_yobj[k] for k in pair if k in seat_yobj}
        had = {}
        if self._tree.has_path(active_path):
            prior_rec = json.loads(self._tree.retrieve(active_path, key=self.key))
            had = {k: prior_rec[k] for k in pair if k in prior_rec}
            if now and any(now.get(k) != v for k, v in had.items()):
                raise ValueError(f"{seat_yobj.get('operator_address')!r} already has the request book "
                                 f"{had.get('request_book')!r}; a seat never replaces it with another")
            seat_yobj = {**seat_yobj, **had}
            if had and seat_yobj.get("principal_channel") != prior_rec.get("principal_channel"):
                own_request_book(seat_yobj)          # a principal channel moved onto the request book stops the list too
        if now and now != had:
            own_request_book(seat_yobj)              # the type cannot say "both or neither": said here, for every caller
            other = self._request_book_also_on(seat_yobj)
            if other:
                raise ValueError(f"the request book {seat_yobj['request_book']!r} is already {other!r}'s; each "
                                 f"operator has their own")
        self._learn_operator_seat_type(signer=signer)
        return self._file_record(seat_yobj, active_path,
                                 OPERATOR_SEAT_YTYPE, signer=signer, committed_at=committed_at, anchor=anchor)

    def list_operator_seats(self, *, subtree: str = "active", tier: Optional[str] = None) -> list[dict]:
        """The operator_seat records in a subtree (`active` — the live members, the default — or `rotated`),
        the CURRENT version of each, optionally filtered by `tier`. Counting them IS the member count."""
        from .app_role import MEMBERS_FOLDER
        return self._list_records(f"{MEMBERS_FOLDER}/{subtree}",
                                  where=lambda r: tier is None or r.get("tier") == tier)

    def anchored_operator_seats(self, *, subtree: str = "active") -> list[dict]:
        """`list_operator_seats` at the root the CHAIN holds now, for a caller that only looks: the same records in the same
        order, reading `/members/<subtree>` alone. `list_operator_seats` loads this whole book, walks all of it once more
        and then opens the seats one by one: 42 s on a live archive, while the console waits 30.

        The root is asked of the chain on every call, so another writer's seat shows at once. What this session filed and
        did not anchor is NOT here: a writer deciding from its own work asks `list_operator_seats`.

        RAISES `LookupError` when the root, a folder or a seat cannot be read: never a shorter list. A book the chain holds
        nothing of has nothing to read there, and is answered as before."""
        from .request_books import seats_at
        try:
            read_root = getattr(self.archiver.mnembook, "channel_custodian_metadata", None)
            root = read_root(self.channel_id) if read_root is not None else None
            if not root:
                return self.list_operator_seats(subtree=subtree)
            return [rec for _state, rec in seats_at(self, root, (subtree,))]
        except Exception as exc:  # noqa: BLE001 (a damaged record is a ValueError too, which a caller reads as ITS mistake)
            raise LookupError(f"the operator seats could not be read from the ledger (channel {self.channel_id}): "
                              f"{type(exc).__name__}: {exc}") from exc

    def _learn_operator_seat_type(self, *, signer: Any) -> None:
        """Bring this book's `operator_seat` type up to date, staged into the caller's one anchor: a record that carries
        a newer field must never be refused by an older copy of the type."""
        from .app_role import OPERATOR_SEAT_LOCAL_TYPE
        self.define_type(OPERATOR_SEAT_LOCAL_TYPE, signer=signer, if_absent=True)

    def _all_operator_seats(self) -> list[tuple[str, dict]]:
        return [(state, rec) for state in ("active", "rotated") for rec in self.list_operator_seats(subtree=state)]

    def _request_book_also_on(self, seat: dict) -> Optional[str]:
        """Another operator whose record names this seat's request book, by uuid or by channel, or None."""
        for _state, rec in self._all_operator_seats():
            if rec.get("operator_address") != seat.get("operator_address") and any(
                    seat.get(k) is not None and rec.get(k) == seat[k] for k in ("request_book", "request_channel")):
                return rec.get("operator_address")
        return None

    def operator_request_books(self) -> list[dict]:
        """`[{uuid, channel, operator_address, state}]`: every operator's OWN request book, beside the shared one. The
        ONE list of them: what reads, answers or refuses to hand out a request book asks here.

        ONLY THE CUSTODIAN'S CH1 HOLDS IT. Any other book holds no seats and answers `[]`, which would read as "nobody
        has one": reach it through a caller that has established the book is ch1, never through whatever inventory is
        at hand. `state` is the seat's: a `rotated` operator's book stays listed (its key and its asks still exist) but
        a new ask in it may come from a stolen key. RAISES on a record that names half a book, or one book for two
        operators: a list that may be incomplete is not a list to protect by (`repair_operator_request_book`)."""
        self._ensure_current()
        return self.request_books_of(self._all_operator_seats())

    @staticmethod
    def request_books_of(seats: Any) -> list[dict]:
        """`operator_request_books` of `seats`, every seat of a ch1 as `[(state, record)]`, the active ones first."""
        from .app_role import own_request_book
        out: list[dict] = []
        for state, rec in seats:
            who = rec.get("operator_address")
            try:
                own = own_request_book(rec)
            except ValueError as exc:
                raise ValueError(f"the seat of {who!r} names a request book that cannot be read: {exc}") from None
            if own is None:
                continue
            uuid, channel = own
            clash = next((b for b in out if uuid == b["uuid"] or channel == b["channel"]), None)
            if clash and (clash["uuid"], clash["channel"], clash["operator_address"]) == (uuid, channel, who):
                continue                                     # one operator, both folders: the active record stands
            if clash:
                raise ValueError(f"the request book {uuid!r} (channel {channel}) of {who!r} is also recorded for "
                                 f"{clash['operator_address']!r}")
            out.append({"uuid": uuid, "channel": channel, "operator_address": who, "state": state})
        return sorted(out, key=lambda b: b["channel"])

    def request_book_records(self, chain: Any = None) -> list[dict]:
        """`[{operator_address, state, request_book, request_channel, problem}]`: every seat that names a request book,
        READABLE OR NOT, where `operator_request_books` raises on the first bad one. `chain` (`request_books.ChainView`)
        checks each against the chain as well, and adds `reader_missing` (its address) to a book the archive's own reading
        service is not on."""
        from .app_role import own_request_book
        self._ensure_current()
        out = []
        for state, rec in self._all_operator_seats():
            uuid, channel = rec.get("request_book"), rec.get("request_channel")
            if uuid is None and channel is None:
                continue
            problem, other = None, self._request_book_also_on(rec)
            try:
                own_request_book(rec)
            except ValueError as exc:
                problem = str(exc)
            problem = problem or (f"also recorded for {other}" if other else None) or (
                chain.pair_problem(uuid, channel, rec.get("operator_address")) if chain is not None else None)
            if chain is not None and not problem and state == "active" and rec.get("operator_address") not in chain.seated(channel):
                problem = f"{rec.get('operator_address')} is not seated on channel {channel}"
            if chain is not None and not problem and chain.custodian not in chain.writers(channel):
                problem = f"the custodian does not write to channel {channel}: no ask there can be answered (grant it actant there)"
            out.append({"operator_address": rec.get("operator_address"), "state": state, "request_book": uuid,
                        "request_channel": channel, "problem": problem})
            if chain is not None and not problem and chain.unread_by_reader(channel):
                out[-1]["reader_missing"] = chain.reader       # the record is right: a seat is missing, which `grant` gives
        return out

    def repair_operator_request_book(self, operator_address: str, *, request_book: Optional[str],
                                     request_channel: Optional[int], signer: Any, committed_at: str,
                                     chain: Any = None, dry_run: bool = False,
                                     forget_channel: Optional[int] = None, read_at: Optional[str] = None) -> Any:
        """The way back from a record that makes `operator_request_books` raise: give `operator_address`'s seat, active
        or rotated, the right pair, or `None, None` to take it off. Either way each value the record named must stay on
        it or on another operator's, so no repair can drop a book from the list. A record with nothing wrong is refused.

        With `chain` (`request_books.ChainView`) a record the chain contradicts is also wrong, the new pair must be a
        request book there, and a value may be dropped when the chain shows it hides no book. `forget_channel` names the
        ONE channel a person says is not this operator's book, and counts only beside a new pair. `dry_run` returns
        `{path, problem, before, after, drops, read_at}` and files nothing; `drops` is every channel the record stops
        naming. `read_at` is the root that was decided from: given back with the write, a ch1 that has moved since refuses.

        Decided from the ANCHORED ch1 and pinned to it: another writer's change in between is a refusal, never undone,
        and a write that did not land leaves nothing behind for the next one to carry."""
        from .app_role import MEMBERS_FOLDER, OPERATOR_SEAT_YTYPE, operator_seat_uuid, own_request_book
        self.base_on_anchored()
        base = self._tree.root_kuri
        if read_at is not None and base != read_at:
            raise ValueError("the principal book changed since the plan was read")
        uuid = operator_seat_uuid(operator_address)
        here = [(p, json.loads(self._tree.retrieve(p, key=self.key)))
                for p in (_uuid_shard(f"{MEMBERS_FOLDER}/{state}", uuid) for state in ("active", "rotated"))
                if self._tree.has_path(p)]
        if not here:
            raise ValueError(f"{operator_address!r} has no seat on record")

        def wrong_with(rec: dict) -> Optional[str]:
            try:
                own_request_book(rec)
            except ValueError as exc:
                return str(exc)
            other = self._request_book_also_on(rec)
            if other:
                return f"also recorded for {other}"
            pair = (rec.get("request_book"), rec.get("request_channel"))
            return chain.pair_problem(*pair, operator_address) if chain is not None and pair != (None, None) else None
        path, cur, problem = next(((p, rec, why) for p, rec in here if (why := wrong_with(rec))), (None, None, None))
        if cur is None:
            raise ValueError(f"the request book on {operator_address!r}'s seat reads correctly; nothing to repair")
        fixed = {k: v for k, v in cur.items() if k not in ("request_book", "request_channel")}
        if not (request_book is None and request_channel is None):
            fixed.update(request_book=request_book, request_channel=request_channel)
            own_request_book(fixed)
            other = self._request_book_also_on(fixed)
            if other:
                raise ValueError(f"the request book {request_book!r} is {other!r}'s; each operator has their own")
            wrong = chain.pair_problem(request_book, request_channel, operator_address) if chain is not None else None
            if wrong:
                raise ValueError(f"that is not an operator's own request book: {wrong}")
        # NOTHING NAMED IS LOST: each value this record drops is still on another operator's. A list that raises is safe;
        # one that reads clean without a book that exists is not. (Its own principal channel was never a request book.)
        # Whether a value is a plain typo only the chain can say: such a record stays for a caller that asks it.
        others = [rec for _state, rec in self._all_operator_seats() if rec.get("operator_address") != operator_address]
        drops: list = []
        for k in ("request_book", "request_channel"):
            v = cur.get(k)
            if v is None or str(v).strip().lower() == str(fixed.get(k)).lower():
                continue
            named = chain.names(k, v) if chain is not None else None
            if named is not None and named not in (request_channel, *(d["channel"] for d in drops)):
                drops.append({"channel": named, "is": chain.explained(named), "seated": chain.seated(named),
                              "operator_is_seated": operator_address in chain.seated(named)})
            if k == "request_channel" and v == cur.get("principal_channel"):
                continue
            meant = named is not None and request_channel is not None and named == forget_channel
            if not (any(rec.get(k) == v for rec in others) or meant
                    or (chain is not None and (named is None or not chain.ours(named)))):
                raise ValueError(f"no other seat names {k} {v!r}: dropping it would leave a book unlisted. What is wrong "
                                 f"with the record: {problem}. If something else is wrongly recorded there, mend that first")
        if dry_run:
            return {"path": path, "problem": problem, **{name: {k: rec.get(k) for k in ("request_book", "request_channel")}
                                     for name, rec in (("before", cur), ("after", fixed))}, "drops": drops,
                    "read_at": base}
        filed = ours = None
        try:
            self._learn_operator_seat_type(signer=signer)
            filed = self._file_record({**fixed, "updated_at": committed_at}, path, OPERATOR_SEAT_YTYPE, signer=signer,
                                      committed_at=committed_at, anchor=False)
            ours = self._tree.root_kuri
            self.anchor(signer=signer, committed_at=committed_at, from_root=base or "",
                        summary=f"repair the request book on {operator_address}'s seat")
        except BaseException as exc:  # an interrupt too: what was filed must not stay behind
            now = self._drop_unlanded(base)
            if not isinstance(exc, Exception):
                raise                                           # told to stop: stop, whatever landed
            if now is not None and now == ours:
                return filed                                    # it landed, and then something after it raised
            if now is not None and now != base:
                raise ValueError("the principal book changed while this was being written") from exc
            raise
        return filed

    def _drop_unlanded(self, base: Optional[str]) -> Optional[str]:
        """After a failed write: back to the root the chain holds, returned; when the chain cannot be asked, back to
        `base`, the root this session started from, and None. The filed tree is already in the local projection, and the
        next writer over it would carry it onto the chain, and drop whatever another writer had landed."""
        try:
            return self.roll_back_to_anchored()["anchored"]
        except Exception:  # noqa: BLE001 — the write's own failure is what is reported
            self._pending = []
            try:
                self.load(base or "")
            except Exception:  # noqa: BLE001 — the store is gone as well: nothing here can put it back
                logging.getLogger(__name__).error("ch%s: a write that did not land is still in the local projection; "
                                                  "load the anchored root before writing again", self.channel_id)
            return None

    def rotate_operator_seat(self, operator_address: str, *, rotated_to: str, reason: Optional[str] = None,
                             signer: Any, committed_at: str) -> tuple[str, str]:
        """Retire an operator address by MOVING its seat active→rotated (folder-state, no status flip):
        read the active seat (KeyError/ValueError if absent — a second rotate of the same address fails
        loud, there is no active seat left to move), rebuild it as a rotated record (rotated_at=committed_at,
        rotated_to, reason), file under `members/rotated/`, and unfile the active leaf — ONE anchor. The
        NEVER-REINSTATE wall (in `file_operator_seat`) makes this one-way. Returns the rotated `(kuri, path)`."""
        from .app_role import (MEMBERS_FOLDER, OPERATOR_SEAT_YTYPE, build_operator_seat,
                               operator_seat_uuid)
        self._ensure_current()
        uuid = operator_seat_uuid(operator_address)
        active_path = _uuid_shard(f"{MEMBERS_FOLDER}/active", uuid)
        if not self._tree.has_path(active_path):
            raise ValueError(f"no active operator_seat for {operator_address!r} — nothing to rotate "
                             f"(already rotated, or never seated)")
        cur = json.loads(self._tree.retrieve(active_path, key=self.key))
        # `console_user_id` RIDES THROUGH, like tier and principal_channel: this rebuilds the record
        # rather than editing it, so anything not named here is dropped. Losing the link on rotation
        # would leave the console unable to attribute the successor's decisions, and nothing would say
        # so — the seat would simply look like an operator who does not use the console.
        rotated = build_operator_seat(operator_address, cur["tier"], cur["principal_channel"],
                                      seated_at=cur["seated_at"], updated_at=committed_at,
                                      rotated_at=committed_at, rotated_to=rotated_to, reason=reason,
                                      console_user_id=_kept_console_user_id(cur),
                                      uuid=uuid)
        # The operator's own request book outlives the address: off this record it would be off the list. Moved AS IT IS,
        # not checked again: an address that cannot be retired is worse than a pair that needs a repair.
        rotated.update({k: cur[k] for k in ("request_book", "request_channel") if k in cur})
        self._learn_operator_seat_type(signer=signer)
        rotated_path = _uuid_shard(f"{MEMBERS_FOLDER}/rotated", uuid)
        return self._move_leaf(rotated, rotated_path, active_path, OPERATOR_SEAT_YTYPE,
                               signer=signer, committed_at=committed_at)

    # ---- watch subscriptions (the chain watcher's book-driven control plane) --------------------------

    def define_subscription_type(self, *, signer: Any, committed_at: str) -> str:
        """Define the book-local `watch_subscription` yType in this book's `/.ytypes/` (once, in the
        CUSTODIAN'S OWN principal book), so subscription rows validate against the resolved
        (base ⊕ watch_subscription) schema via the book-local resolver — no YIP, no global bundle.
        Idempotent. Anchors. Returns the type leaf kuri. Mirrors `define_policy_type`."""
        from .subscriptions import WATCH_SUBSCRIPTION_LOCAL_TYPE
        return self._define_record_type(WATCH_SUBSCRIPTION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def ensure_subscription_type(self, *, signer: Any, committed_at: str) -> Optional[str]:
        """Register-or-UPGRADE the book-local `watch_subscription` yType — the call every subscription write
        makes first, so a `WATCH_SUBSCRIPTION_LOCAL_TYPE` `$version` bump reaches a principal book an older
        build provisioned. `define_subscription_type` had NO caller anywhere, which is why the bump was
        inert. See `_ensure_record_type`."""
        from .subscriptions import WATCH_SUBSCRIPTION_LOCAL_TYPE
        return self._ensure_record_type(WATCH_SUBSCRIPTION_LOCAL_TYPE, signer=signer, committed_at=committed_at)

    def file_subscription(self, subscription_yobj: dict, *, signer: Any, committed_at: str) -> tuple[str, str]:
        """Record a `watch_subscription` row (from `physical.subscriptions.build_subscription`) UUID-sharded at
        `subscriptions/<aa>/<bb>/<uuid>.yobj` — re-filing the same uuid supersedes (a rewire or status flip).
        The watcher's watchlist is a PROJECTION of these rows, so wiring a channel is a filed record, no daemon."""
        self.ensure_subscription_type(signer=signer, committed_at=committed_at)
        return self._file_record(subscription_yobj, _uuid_shard(SUBSCRIPTIONS_FOLDER, subscription_yobj["uuid"]),
                                 "/ytypes/watch_subscription/", signer=signer, committed_at=committed_at)

    def list_subscriptions(self, *, status: Optional[str] = None) -> list[dict]:
        """The custodian's watch subscriptions — the CURRENT version of each — for the watchlist projection
        (`ops/regen-watchlist.py` wants `status="active"`)."""
        return self._list_records(SUBSCRIPTIONS_FOLDER, where=lambda r: status is None or r.get("status") == status)

    # `anchor` + `_next_anchor_seq` are inherited from `content.databook.Databook` — the anchor
    # that makes the inventory self-describing for a cold-start reader (`PrincipalChannelOf →
    # channel → custodian_metadata → root_kuri`) is the SAME batch commit+anchor every databook
    # runs; nothing inventory-specific remained in it.

    def get_asset(self, asset_uuid: str) -> dict:
        """The asset's CURRENT yObj (latest version), decrypted — read through the tree, so it works
        after a restart (`resume`/`load`) without this process having filed it. Looks the id up as both a
        UUID stem and a blake3(address) stem, so address-keyed entries resolve from the id alone."""
        path = self._paths.get(asset_uuid) or self._paths.get(_blake3_hex(asset_uuid))
        if path is None:
            raise KeyError(asset_uuid)
        return json.loads(self._tree.retrieve(path, key=self.key))

    def assets_by_folder(self) -> dict:
        """The book's ACTUAL contents grouped by folder — `{folder: [asset stem, …]}` — read from the tree
        projection (authoritative after a `load`/`resume` reseed). This is the on-chain-book truth the
        reconcile check diffs the local panel against: a folder the panel claims has N records but the
        book has fewer (or vice-versa) is drift. Stems are uuids (or blake3(address) for address-keyed
        folders) — the same keys the panel should record, so the two sides compare directly."""
        out: dict = {f: [] for f in FOLDERS}
        for stem, path in self._paths.items():
            folder = path.strip("/").split("/")[0]
            out.setdefault(folder, []).append(stem)
        return {f: sorted(v) for f, v in out.items()}

    def history(self, asset_uuid: str) -> list[str]:
        """Every kuri this asset has had THIS SESSION (oldest→newest). The full immutable trail lives as
        arikuris on the channel; after a restart this reseeds to the current version (see `_reseed`).
        Looks up by id or by blake3(address) stem, matching `get_asset`."""
        return list(self._history.get(asset_uuid) or self._history.get(_blake3_hex(asset_uuid)) or [])

    def permalink(self, asset_uuid: str) -> str:
        """The asset's permalink: `https://<chain>.local/<channel>/<path in book>` (all chains),
        keyed by the record's filed path — stable across state updates, because an update re-files the same
        path. Asking for one before the asset is filed is refused: it would be a link to nothing.

        When this book does not know its chain's NAME (`chain_name` unset) or sits on no channel yet, there
        is no `.local` host to build, so it falls back to the old late-bound identity
        `mnem://<book>/objects/assets/<uuid>.yobj`. Permalinks already written into records keep whichever
        form they were minted with; nothing is rewritten."""
        if self.chain_name and self.channel_id:
            from content.permalink import permalink as _permalink
            path = self._existing_path(asset_uuid)
            if path is None:
                raise KeyError(f"{asset_uuid!r} is not filed in this book; file it before linking to it")
            return _permalink(self.chain_name, self.channel_id, path)
        return f"mnem://{self.book_uuid}/objects/assets/{asset_uuid}.yobj"

    # ---- restart / reload --------------------------------------------------------------------------
    # `_ensure_current` / `resume` / `refresh` / `load` are inherited from `Databook`; the asset-index
    # reseed rides the `_on_reload` hook (see `__init__`). The historic failure this freshen prevents
    # (a fresh-process put+anchor cascading a root of ONLY the new records — a book that lost its records)
    # is documented on the base class.

    def finalized_root(self) -> Optional[str]:
        """The book's FINALIZED (GRANDPA-anchored) root — the head the chain can no longer revoke. Prefers
        the local two-head index (`repository.book_heads(...).anchored_root_kuri`, maintained by the
        content-plane watcher — no chain RPC), falls back to a direct finalized chain read
        (`channel_state_finalized`), and returns None when neither surface exists (a pre-finality client
        or a fake) so callers keep their best-head behavior. Distinct from `refresh`, which reads the BEST
        head as the write CAS base — the write tree MUST track best or an anchor orphans the unfinalized
        tail; this is a READ-side finality signal a governance loop gates its DECISIONS on."""
        repo = self.repository
        book_heads = getattr(repo, "book_heads", None) if repo is not None else None
        if book_heads is not None:
            anchored = (book_heads(self.book_uuid) or {}).get("anchored_root_kuri")
            if anchored:
                return anchored
        fin = getattr(self.archiver.mnembook, "channel_state_finalized", None)
        if fin is not None:
            try:
                state = fin(self.channel_id) or {}
            except Exception:  # noqa: BLE001 — a transient chain read: no finalized signal this call
                return None
            if state.get("finalized") and state.get("root"):
                return state["root"]
        return None

    def request_finalized(self, request: dict, finalized_root: str) -> bool:
        """Whether `request`'s leaf is present at `finalized_root` (from `finalized_root()`) — i.e. the
        chain has FINALIZED it, so a governance loop may act on it without risking a reorg revoking the
        ask it granted against. A `pull_request` (the numbered-queue lane, read via `list_pull_requests`)
        is not gated here. Conservative-for-liveness on the fuzzy edges: a malformed request or an
        unreadable finalized tree returns True (act at the best head) rather than stall governance; only a
        DEFINITIVE absence (`NotInTree`) returns False (defer)."""
        if request.get("kind") == "pull_request":
            return True
        from content import navigate
        from .requests import shard_path
        try:
            path = shard_path(request["created_at"], request["uuid"])
        except Exception:  # noqa: BLE001 — no stable shard key → not gateable; don't stall
            return True
        try:
            navigate.resolve(self._tree.store, finalized_root, path)
            return True
        except navigate.NotInTree:
            return False
        except Exception:  # noqa: BLE001 — finalized tree not locally readable → act at best (liveness)
            return True

    def _reseed(self) -> None:
        """After a reload, rebuild the stem→path map AND seed the session history with each asset's
        CURRENT kuri (keyed by the leaf stem — uuid, or blake3(address)). The prior history trail is
        on-chain as arikuris, not reconstructable from the current tree."""
        self._paths = {}
        self._history = {}
        # `leaf_map()`, NOT `walk()`. This runs from `_on_reload`, i.e. immediately after `TreeBook.load`
        # walked the whole stored tree to build exactly this path→kuri set. Re-walking it was a THIRD full
        # depth-first traversal of the book — on a live ledger, dozens of serial store round-trips to
        # recompute a dict already sitting in memory, paid on every open and every `refresh()` whose root
        # moved. `load()` builds `_leaves` from `walk_leaf_entries` over the same root, so the two agree by
        # construction; a whole-book walk is still the right shape here, it just already happened.
        for path, kuri in self._tree.leaf_map().items():
            # conversations/ + agents/ + .ytypes/ are NOT infra assets — keep them OUT of the asset index so
            # the census/reconcile stay pure ACROSS reloads (in-session they're already absent; this holds the
            # line after a restart, when walk() would otherwise re-fold them back into _paths).
            if path.strip("/").split("/")[0] in NON_INFRA_TOP:
                continue
            stem = _stem_of(path)
            self._paths[stem] = path
            self._history[stem] = [kuri]

    # ---- the find_principal hook --------------------------------------------------------

    def read_principal(self, channel_id: int) -> Optional[dict]:
        """The operator's principal yObj on `channel_id`, or None. The reader
        `content.principal.find_principal` injects: it resolves an address → its inventory channel, then
        reads the operator's principal here and verifies the co-signature binding. Returns None when
        `channel_id` isn't this book's channel (another operator's inventory isn't readable locally) or
        when no principal has been filed (inventory not yet bootstrapped). Reads only the `principals/`
        subtree (O(principals), not the whole book)."""
        if channel_id != self.channel_id or self.root_kuri is None:
            return None
        prefix = f"/{PRINCIPALS_FOLDER}/"
        for path in sorted(p for p in self._paths.values() if p.startswith(prefix)):
            yobj = json.loads(self._tree.retrieve(path, key=self.key))
            if yobj.get("ytype") == PRINCIPAL_YTYPE:
                return yobj
        return None
