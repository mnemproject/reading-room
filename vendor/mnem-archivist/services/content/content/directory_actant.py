"""The DIRECTORY — who writes to a deployment's shared inbox, and where their mail is processed.

A deployment's `directory` project holds one `actant` record per person (or agent) who may reach the
deployment by email, plus that actant's MEMORY: what the agent has learned about them, one note per mail it
processed, and the deeper subject notes and per-actant skills it loads on demand. A scheduled agent reads
the shared mailbox (projects@…), looks the AUTHENTICATED sender up here by email, finds the actant's
PROCESSING ENVIRONMENT (a project's codebook + databook on this chain), and acts there — then writes what it
did back into the memory.

The record type is the global `actant` (YIP-0031, yettagam 6.5.0 — generalized from an app's
book-local actant type, with the chain fields — genesis, deployment, processing environments — folded in;
ONE type, not an `actant` + a `metarium_actant`). It is ALSO defined BOOK-LOCALLY in the directory
databook's `/.ytypes/` with the same fields and shapes, and resolves local-first; the local copy is the
STRICTER of the two on purpose — it enforces `enum` on `status` and `source` where the published type only
advises `x:enum` — so a record this module accepts is one the global schema accepts, never the reverse. ONE
exception, until YIP-0031 is amended: the local type (1.1.0) also accepts the FOLDER form of a processing
environment (`{project_id, book, folder, roles, default}` — a project as a folder in a team book), which the
published type, requiring `codebook` + `databook`, does not yet know. The
index and memory types (`actant_index`, `actant_memory`, `memory_note`) are book-local only (no YIP — they
are this agent's working notes, not a shared vocabulary).

THE DIRECTORY IS ATTRIBUTION, NEVER PERMISSION. Whether a sender is "one of ours" is answered here; whether
the AGENT may write into an environment's books is answered by the chain seat; whether a listed address may
sign anything is answered by the chain. Nothing in this module grants anything — the same wall
an app's book-local actant `addresses` was built around. A reader that treats a directory row as an
authorization re-opens
the escalation the wall exists to close. And because a `From:` header is a CLAIM, the caller looks a sender
up only after the mailbox has authenticated the message (DMARC/DKIM alignment); an unauthenticated mail is a
stranger's, whatever its header says.

ONLY REGISTERED ACTANTS ARE LOOKED UP. `lookup` answers None for an unknown email and that is the end of it:
the mail stays unread in the mailbox for the operator; nothing about a stranger is ever written on chain.

Layout (LBFS; every growing folder is SHARDED UP FRONT — `aa` is two characters of the key, as the request
book's `directory/<aa>/<bb>/` cards and every other record folder do; an ss58's shard is `address[1:3]`
because every address on a Metarium chain starts with `5`, a slug's is its first two characters):

    /.ytypes/{actant,actant_index,actant_memory,memory_note}.ytype
    /actants/<aa>/<address>.yobj                       the actant, keyed by the canonical ss58
    /actants/index.yobj                                 email → actant path (a DERIVED cache; `rebuild_index`)
    /.memory/actants/<aa>/<address>/profile.yobj        actant_memory (superseded in place; carries the
                                                        subject + skill INDEXES so a read is a point lookup)
    /.memory/actants/<aa>/<address>/notes/<YYYY-MM>/<DD>/<email-uuid>.yobj   memory_note (date-sharded)
    /.memory/actants/<aa>/<address>/subjects/<ss>/<slug>.md                  deeper notes, by path from the index
    /.memory/actants/<aa>/<address>/skills/<ss>/<name>/SKILL.md              per-actant skills, by path from the index
    /.memory/custodian/…                                 the custodian's story and conversations (content.custodian_memory)

Reads are point lookups, never folder walks: email → index → actant path → profile → the subject/skill paths
it names. TRANSPORT-AGNOSTIC: `DirectoryBook` takes a `read(path) -> bytes | None` and a
`write(path, bytes, ytype)` — a `Databook` under test or at the custodian's seat, a shallow `KilaiLocal` for
the agent (`ops/directory.py`) — so the same code answers the same way everywhere. Every `.yobj` it writes
is a CONCRETE book-local type validated strictly before the bytes leave this module, so a transport that
validates again (kilai's `stage`, `Databook.file_record`) accepts what this module accepted.

TENANTED BY CONSTRUCTION: every record carries the chain `genesis` and the deployment name, a
`DirectoryBook` is bound to ONE genesis and refuses another's record on WRITE and ignores it on READ, and
the agent's identity, books and mailbox labels are all per-deployment. Two tenants never share a directory.

ONE WRITER AT A TIME. The email index and each profile are read-modify-write leaves with no CAS of their
own: two writers racing on the same book lose a row (last add wins). The scheduled run is sequential per
tenant, and the custodian's seat hook writes only when the run is not — keep it that way.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid5

from . import charges as _charges
from . import compensation as _comp
from . import concierge_chores as _chores
from . import contract as _contract
from . import custodian_memory as _custodian
from . import project_folder as _projects
from . import residents_jobs as _jobs
from . import residents_settings as _rsettings
from .addresses import _SS58_RE, is_ss58, normalize_email  # noqa: F401 — re-exported; their home is the leaf module
from .book_paths import BOOK_FOLDER_PATTERN, check_book_folder, is_book_folder  # noqa: F401 — re-exported
from .book_local_types import _semver, local_type_path
from .schema import YObjValidationError, _load as _load_global, validate_yobj_strict, ytype_name

ACTANT_YTYPE = "/ytypes/actant/"
ACTANT_INDEX_YTYPE = "/ytypes/actant_index/"
ACTANT_MEMORY_YTYPE = "/ytypes/actant_memory/"
MEMORY_NOTE_YTYPE = "/ytypes/memory_note/"
YTYPE_LEAF_YTYPE = "/ytypes/ytype/"

ACTANTS_FOLDER = "actants"
MEMORY_FOLDER = ".memory/actants"
INDEX_PATH = f"/{ACTANTS_FOLDER}/index.yobj"
#: Where the custodian files each actant's COPY of its record — in the actant's OWN principal book, beside
#: `/whoami.yobj`, SEALED with that book's key. The directory stays the source of truth; the copy is a
#: projection, so the seat can read who it is without a key to the directory (`principal_copy`).
PRINCIPAL_COPY_PATH = "/actant.yobj"
#: The pair form's LEGACY rules path: a record that carries it (every record filed before C11 does) has no
#: `instructions_path` of its own, and its rules are read from `environment_rules_paths` (CONCIERGE.md first).
DEFAULT_INSTRUCTIONS_PATH = "/PROCESSING.md"
#: A project's rules for the concierge, written only by the concierge service's `approve_processing`; the
#: legacy name is still read when the new one is absent, until every project has moved.
RULES_NAME = "CONCIERGE.md"
LEGACY_RULES_NAME = "PROCESSING.md"

ACTANT_STATUSES = ("active", "retired")
REGISTRATION_SOURCES = ("join", "backfill", "manual")
NOTE_STATUSES = ("processed", "deferred")

_ACTANT_UUID_NAMESPACE = UUID("7c0e4d2a-9b61-4f3e-8a2d-5e1f0c9b7a31")
_GENESIS_RE = re.compile(r"^0x[0-9a-f]{64}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
#: A tag or alias: `[A-Za-z0-9][A-Za-z0-9._/-]{0,127}` with no leading, trailing or doubled `/`, so a
#: project id like `exhibitions/example-show` is a tag — each `/` must be followed by a non-`/` character.
_TAG_BODY = r"[A-Za-z0-9](?:[A-Za-z0-9._-]|/(?=[A-Za-z0-9._-])){0,127}"
_TAG_FULL_RE = re.compile(rf"^{_TAG_BODY}$")
_SUBJECT_TAG_RE = re.compile(rf"^\s*\[({_TAG_BODY})\]")



# ---- the book-local type documents (the YIP-0031 `actant`, same fields, stricter enums; the three working types) ----

def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _list(desc: str, items: Optional[dict] = None) -> dict:
    return {"type": "array", "items": items or {"type": "string"}, "description": desc}


_BOOK_COORDS = {"type": "object",
                "properties": {"uuid": _s("the book's uuid"), "channel": {"type": "integer"}},
                "required": ["uuid", "channel"]}

_PAIR_FIELDS = ("codebook", "databook", "instructions_path")
_FOLDER_FIELDS = ("book", "folder")
FOLDER_RULES_NAME = RULES_NAME
LABEL_CHARS = 80
ALIASES = 8

# A processing environment is EXACTLY ONE of two shapes (`oneOf`, each shape refusing the other's fields so
# an item carrying both matches neither):
#   the PAIR    {project_id, codebook, databook, roles, default, instructions_path} — a project as two books
#               (e.g. a team, or `example`);
#   the FOLDER  {project_id, book, folder, roles, default} — a project as a folder in a team book, its rules
#               at `<folder>/CONCIERGE.md` (C11 renamed PROCESSING.md).
# Either shape may carry `label` and `aliases[]` (local type 1.2.0, C11): the names a footer shows and a subject tag
# or a `work on <name>` line may use. The second local-only exception to YIP-0031, after the folder form.
_PROCESSING_ENVIRONMENT = {
    "type": "object",
    "properties": {
        "project_id": _s("the project whose books are this environment"),
        "codebook": {**_BOOK_COORDS, "description": "PAIR form: the project's code book — where its rules "
                                                     "(CONCIERGE.md, else PROCESSING.md) and the environment's own "
                                                     ".memory/ live"},
        "databook": {**_BOOK_COORDS, "description": "PAIR form: the project's data book — where outputs are "
                                                     "written"},
        "instructions_path": _s("PAIR form: lookup path of the processing instructions inside the codebook "
                                "(unset or /PROCESSING.md: /CONCIERGE.md, else /PROCESSING.md)"),
        "book": {**_BOOK_COORDS, "description": "FOLDER form: the team book that holds the project's folder — "
                                                 "where outputs are written"},
        "folder": {"type": "string", "pattern": BOOK_FOLDER_PATTERN,
                   "description": "FOLDER form: the project's folder in `book` — an absolute path, no empty, "
                                  "`.`, `..` or dot segment; the rules are <folder>/CONCIERGE.md"},
        "label": _s("a short name for the project, shown in the concierge's footer (default: project_id)"),
        "aliases": _list("short names a subject tag `[alias]` or a `work on <alias>` line may use"),
        "roles": _list("the actant's roles on the project (the whoami vocabulary) — attribution, not permission"),
        "default": {"type": "boolean", "description": "the environment used when a mail names none"},
    },
    "required": ["project_id"],
    "oneOf": [
        {"required": ["codebook", "databook"],
         "not": {"anyOf": [{"required": [f]} for f in _FOLDER_FIELDS]}},
        {"required": list(_FOLDER_FIELDS),
         "not": {"anyOf": [{"required": [f]} for f in _PAIR_FIELDS]}},
    ],
}

# The person fields — what the builder accepts as free `**optional` keys (the chain fields are named args).
PERSON_FIELDS = ("preferred_contact", "role", "title", "bio", "statement", "practice", "photo", "links",
                 "location", "timezone")
ARRAY_PERSON_FIELDS = ("links",)

ACTANT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.2.1",      # 1.1.0: the FOLDER form; 1.2.0: an environment's label + aliases; 1.2.1: descriptions only
    "$role": "type-definition",
    "name": "actant",
    "label": "Actant",
    "description": ("A person (or agent) who acts in books under one canonical chain address on one chain "
                    "(genesis). Generalized from an app's book-local actant type (YIP-0031). `addresses` is a "
                    "directory, never a permission: the chain seat decides what a key may do."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "display_name": _s("the name they go by"),
            "address": _s("their canonical ss58 — public"),
            "addresses": _list("other ss58 addresses this actant signs with, confirmed seated — a directory, "
                               "never a permission"),
            "addresses_pending": _list("addresses asked for, awaiting the custodian's seat"),
            "emails": _list("how to reach them; the first is preferred — the mailbox lookup key"),
            "emails_pending": _list("email addresses this actant has declared but nobody has confirmed — the "
                                    "self-asserted mirror of addresses_pending; never a lookup key until a "
                                    "custodian moves it into emails"),
            "preferred_contact": _s("preferred method of communication"),
            "role": _s("free text — what they are to the project"),
            "title": _s("a title"),
            "bio": _s("a paragraph"),
            "statement": _s("their own words about the work"),
            "practice": _s("what they make"),
            "photo": _s("lookup path of their picture (an image yObj), not a URL"),
            "links": _list("public web addresses they choose to publish"),
            "location": _s("where they are"),
            "timezone": _s("IANA zone"),
            "status": {"type": "string", "enum": list(ACTANT_STATUSES), "description": "active or retired"},
            # the chain
            "genesis": {"type": "string", "pattern": _GENESIS_RE.pattern,
                        "description": "the chain genesis this actant acts on — part of the record's identity"},
            "deployment": _s("the deployment's name on that chain"),
            "processing_environments": {"type": "array", "items": _PROCESSING_ENVIRONMENT,
                                        "description": "where this actant's mail is processed; may be empty"},
            "principal_book": {**_BOOK_COORDS, "description": "the actant's principal book"},
            "rpc": _s("a chain door, when one is known"),
            "registered_at": _s("ISO 8601 — when the record was filed"),
            "registered_by": _s("ss58 of who filed it"),
            "source": {"type": "string", "enum": list(REGISTRATION_SOURCES),
                       "description": "how the record came to be"},
        },
        # the same `required` as the published type; the BUILDER insists on `genesis` and `deployment` too
        # (a directory record without its chain is meaningless), the schema stays the global one.
        "required": ["display_name", "address"],
    },
}

ACTANT_INDEX_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "actant_index",
    "label": "Actant index",
    "description": ("The directory's email → actant-path index: ONE leaf, superseded in place, a DERIVED cache "
                    "of the actant records (rebuild it from /actants/** at any time). Book-local (no YIP)."),
    "kind": "concrete",
    "final": False,
    "singleton": True,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "emails": {"type": "object", "additionalProperties": {"type": "string"},
                       "description": "normalized email → lookup path of the actant record"},
            "updated_at": _s("ISO 8601"),
        },
        "required": ["emails"],
    },
}

_INDEX_ENTRY = {"type": "object",
                "properties": {"slug": _s("the slug / name"), "one_liner": _s("what it is about, in one line"),
                               "path": _s("lookup path of the note or SKILL.md"),
                               "updated_at": _s("ISO 8601")},
                "required": ["slug", "path"]}

ACTANT_MEMORY_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.1",      # 1.1.0: the sender's current context; 1.1.1: descriptions only
    "$role": "type-definition",
    "name": "actant_memory",
    "label": "Actant memory",
    "description": ("The agent's standing picture of ONE actant — one leaf per actant, superseded in place. "
                    "Carries the INDEXES of the deeper subject notes and per-actant skills so a read is a "
                    "point lookup. Book-local working notes, never a shared vocabulary (no YIP)."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "address": _s("the actant's canonical ss58 — the record this memory is about"),
            "summary": _s("who they are to this agent, in a paragraph"),
            "preferences": {"type": "object", "description": "how they like things done (free keys)"},
            "environments_seen": _list("project_ids their mail has been processed in"),
            "last_seen": _s("ISO 8601 of the latest mail processed"),
            "mails_processed": {"type": "integer"},
            "open_threads": _list("subjects still waiting on something"),
            "subjects": _list("the subject-note index", _INDEX_ENTRY),
            "skills": _list("the per-actant skill index", _INDEX_ENTRY),
            "context": {"type": "object",
                        "properties": {"project_id": _s("the environment their mail goes to when it names none"),
                                       "set_at": _s("ISO 8601 — the switch mail's received time"),
                                       "set_by": _s("gmail:<id> — the switch mail, read by the concierge service")},
                        "required": ["project_id", "set_at", "set_by"],
                        "description": "the sender's CURRENT context: set only by the concierge service, from the "
                                       "sender's own authenticated `work on <name>` line"},
            "updated_at": _s("ISO 8601"),
        },
        "required": ["address", "updated_at"],
    },
}

_DECISION = {"type": "object",
             "properties": {"question": _s("what was decided (e.g. is a link warranted? which folder?)"),
                            "answer": _s("the decision"), "because": _s("the reasons, from the mail and the tree"),
                            "by": _s("the deciding model's id"), "at": _s("ISO 8601")},
             "required": ["question", "answer"]}

MEMORY_NOTE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "memory_note",
    "label": "Memory note",
    "description": ("One processed mail: what was asked, what the agent did, where the outputs went. "
                    "Date-sharded under the actant's memory. Written ONLY for registered actants."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "address": _s("the actant's canonical ss58"),
            "email_uuid": _s("the mail's stable id (the connector's message id, or the envelope leaf uuid)"),
            "received_at": _s("ISO 8601 — when the mail arrived (the shard key)"),
            "subject": _s("the mail's subject line"),
            "asked": _s("what the mail asked for, in the agent's words"),
            "did": _s("what the agent did"),
            "outputs": _list("lookup paths written in the environment's databook"),
            "environment": _s("the project_id the mail was processed in"),
            "subjects_touched": _list("subject slugs this mail bore on"),
            "status": {"type": "string", "enum": list(NOTE_STATUSES)},
            "decisions": _list("the judgement calls made on this mail — the archivist's own convention: "
                               "every call recorded with its reasons and the deciding model", _DECISION),
        },
        "required": ["address", "email_uuid", "received_at", "status"],
    },
}

# ---- the RESIDENT tier ---------------------------------------------
# A resident is an email-verified person known to this directory WITHOUT a chain key: they act only through the
# residents portal, and the concierge attests what they did. It is its OWN book-local type, not an `actant` with a
# `tier` field, on purpose:
#   - `actant` is the published YIP-0031 type and REQUIRES `address`; a key-less person would need that requirement
#     weakened in a shared vocabulary, for a tier that is this deployment's own;
#   - `lookup` (the mailbox's "is this one of ours, and where is their work processed") answers ACTANTS only; a
#     resident answers `resident_by_email`. Two types make it impossible for one reader to answer with the other's
#     record by forgetting to check a tier field — the step from "email-verified" to "holds a key" is closed by
#     construction;
#   - a resident becomes an actant when they join with their own key (a new `actant` record), never by mutation.
# Residents keep their OWN email index (`/residents/index.yobj`), confirmed and pending apart; `rebuild_index`
# (actants) never touches it. An invite refuses an address any actant or live resident already holds (confirmed or
# pending), case-insensitively.

RESIDENT_YTYPE = "/ytypes/resident/"
RESIDENT_INDEX_YTYPE = "/ytypes/resident_index/"
RESIDENTS_FOLDER = "residents"
RESIDENT_INDEX_PATH = f"/{RESIDENTS_FOLDER}/index.yobj"
RESIDENT_STATUSES = ("pending", "active", "retired")
_RESIDENT_UUID_NAMESPACE = UUID("2b8f4c1e-6d3a-4e9b-8c7f-1a0e5d2b9f64")

RESIDENT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.1",      # 1.0.1: descriptions only
    "$role": "type-definition",
    "name": "resident",
    "label": "Resident",
    "description": ("An email-verified person known to the tenant's directory, with NO chain key: they act only "
                    "through the residents portal, attested by the concierge. Invited PENDING, active once the "
                    "invited address is confirmed. A directory, never a permission: rights live in the "
                    "residents_settings record. Book-local."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "resident_id": _s("res- + 12 hex — stable for the resident's life"),
            "display_name": _s("the name they go by, when they have given one"),
            "emails": _list("confirmed addresses — the lookup key"),
            "emails_pending": _list("the invited address, until it is confirmed — never a lookup key"),
            "status": {"type": "string", "enum": list(RESIDENT_STATUSES),
                       "description": "pending (invited), active (confirmed) or retired"},
            "genesis": {"type": "string", "pattern": _GENESIS_RE.pattern,
                        "description": "the chain genesis of the directory that knows them"},
            "invited_by": _s("who invited them: a holder id (resident id or ss58), or exactly \"custodian\" for the "
                             "custodian's own invite"),
            "invited_at": _s("ISO 8601"),
            "confirmed_at": _s("ISO 8601 — when the invited address was confirmed"),
            "retired_at": _s("ISO 8601"),
        },
        "required": ["resident_id", "emails", "status", "genesis", "invited_by", "invited_at"],
    },
}

RESIDENT_INDEX_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "resident_index",
    "label": "Resident index",
    "description": ("normalized email → resident path, confirmed (`emails`) and invited (`pending`) apart. A "
                    "derived cache of the resident records; retired residents are not in it. Book-local."),
    "kind": "concrete",
    "final": False,
    "singleton": True,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object", "properties": {
        "emails": {"type": "object", "additionalProperties": {"type": "string"}},
        "pending": {"type": "object", "additionalProperties": {"type": "string"}},
        "updated_at": _s("ISO 8601")}},
}

LOCAL_TYPES: tuple = (ACTANT_LOCAL_TYPE, ACTANT_INDEX_LOCAL_TYPE, ACTANT_MEMORY_LOCAL_TYPE,
                      MEMORY_NOTE_LOCAL_TYPE) + _custodian.LOCAL_TYPES \
    + (_projects.PROJECTS_INDEX_LOCAL_TYPE,) \
    + _chores.LOCAL_TYPES \
    + (RESIDENT_LOCAL_TYPE, RESIDENT_INDEX_LOCAL_TYPE) + _rsettings.LOCAL_TYPES \
    + _jobs.LOCAL_TYPES \
    + _comp.LOCAL_TYPES + _contract.LOCAL_TYPES \
    + _charges.LOCAL_TYPES
# the custodian's story; the projects index (content.project_folder); the chores record; the resident tier and the
# residents settings record (content.residents_settings); the residents' jobs, submissions, reviews
# (content.residents_jobs); compensation agreements and the signed contracts they rest on (content.compensation,
# content.contract — R7); the charges residents earn under them (content.charges — R8)


# ---- keys, slugs, paths -------------------------------------------------------------------------------

def slugify(text: str) -> str:
    """A subject/skill slug: ascii, lower, `-` separated, ≤ 63 chars, never empty."""
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:63].rstrip("-")
    if not s:
        raise ValueError(f"nothing slug-worthy in {text!r}")
    return s


def _shard_ss58(address: str) -> str:
    if not is_ss58(address):
        raise ValueError(f"not an ss58 address: {address!r}")
    return address[1:3]


def _shard_slug(slug: str) -> str:
    if not _SLUG_RE.match(slug or ""):
        raise ValueError(f"not a slug: {slug!r} (use slugify())")
    return slug[:2] if len(slug) >= 2 else slug + "_"


def actant_path(address: str) -> str:
    return f"/{ACTANTS_FOLDER}/{_shard_ss58(address)}/{address}.yobj"


def principal_copy(record: Any, *, expect_address: Optional[str] = None) -> tuple:
    """`(record, principal_book_uuid, principal_channel)` for filing the actant's copy at
    `PRINCIPAL_COPY_PATH` in its own principal book — or `ValueError` saying why this record cannot be.

    The TARGET comes from the record and nowhere else: a copy is filed into the book the directory says is
    this actant's, so no flag can point one person's record into another person's book. Refused: a record
    that is not an `actant`, has no ss58 `address`, no `principal_book {uuid, channel > 0}`, or (with
    `expect_address`) is another actant's. The Reading Room checks the same address on read."""
    if not isinstance(record, dict) or record.get("ytype") != ACTANT_YTYPE:
        raise ValueError(f"not an actant record (ytype {ACTANT_YTYPE})")
    address = str(record.get("address") or "")
    if not is_ss58(address):
        raise ValueError(f"the record's address is not an ss58: {address!r}")
    if expect_address is not None and address != expect_address:
        raise ValueError(f"the record is {address}'s, not {expect_address}'s")
    pb = record.get("principal_book")
    if not isinstance(pb, dict) or not pb.get("uuid"):
        raise ValueError(f"the record for {address} names no principal book — the copy has nowhere to go "
                         f"(the seat files it; a hand-registered actant has none until it is seated)")
    try:
        channel = int(pb.get("channel"))
    except (TypeError, ValueError):
        channel = 0
    if channel <= 0:
        raise ValueError(f"the record for {address} names principal channel {pb.get('channel')!r}, not a real one")
    return record, str(pb["uuid"]), channel


def address_of_path(path: str) -> Optional[str]:
    """The inverse of `actant_path`, or None for a path that is not an actant leaf."""
    m = re.match(rf"^/{ACTANTS_FOLDER}/([1-9A-HJ-NP-Za-km-z]{{2}})/(5[1-9A-HJ-NP-Za-km-z]+)\.yobj$", path or "")
    return m.group(2) if m and m.group(2)[1:3] == m.group(1) else None


def memory_root(address: str) -> str:
    return f"/{MEMORY_FOLDER}/{_shard_ss58(address)}/{address}"


def profile_path(address: str) -> str:
    return f"{memory_root(address)}/profile.yobj"


def note_path(address: str, received_at: str, email_uuid: str) -> str:
    """Date-sharded by the mail's arrival (`received_at` ISO 8601, date part): the one unbounded stream."""
    day = (received_at or "")[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        raise ValueError(f"received_at must start with an ISO date, got {received_at!r}")
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", email_uuid or "")
    if not stem:
        raise ValueError("email_uuid is required")
    return f"{memory_root(address)}/notes/{day[:7]}/{day[8:10]}/{stem}.yobj"


def subject_path(address: str, slug: str) -> str:
    return f"{memory_root(address)}/subjects/{_shard_slug(slug)}/{slug}.md"


def skill_path(address: str, name: str) -> str:
    return f"{memory_root(address)}/skills/{_shard_slug(name)}/{name}/SKILL.md"


def parse_subject_tag(subject: str) -> Optional[str]:
    """`[example] a question` → `example`; None when the subject names no environment."""
    m = _SUBJECT_TAG_RE.match(subject or "")
    return m.group(1) if m else None


# ---- builders (pure) -----------------------------------------------------------------------------------

def _envelope(ytype: str, label: str, name: str, display: str, description: str, uuid: str) -> dict:
    return {"ytype": ytype, "ytype_label": label, "name": name, "label": display,
            "description": description, "uuid": uuid, "graph": []}


def _names(env: dict, label: Optional[str], aliases: Iterable[str]) -> dict:
    """`env` with its `label` and `aliases`, each checked: a label is one line of at most LABEL_CHARS; an
    alias is tag-shaped (so `[alias]` works in a subject), at most ALIASES of them, none twice."""
    if label is not None:
        if not isinstance(label, str) or not label.strip() or len(label) > LABEL_CHARS \
                or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", label):
            raise ValueError(f"an environment's label is one line of at most {LABEL_CHARS} characters, got {label!r}")
        env["label"] = label.strip()
    if isinstance(aliases, (str, bytes)):
        raise ValueError("aliases is a list")
    got = [str(a) for a in aliases or ()]
    if got:
        if len(got) > ALIASES:
            raise ValueError(f"an environment has at most {ALIASES} aliases")
        for a in got:
            if not _TAG_FULL_RE.match(a):
                raise ValueError(f"an alias is tag-shaped ([A-Za-z0-9][A-Za-z0-9._/-], no stray /), got {a!r}")
        if len({a.casefold() for a in got}) != len(got):
            raise ValueError("an alias is listed twice")
        env["aliases"] = got
    return env


def build_processing_environment(project_id: str, codebook: dict, databook: dict, *,
                                 roles: Iterable[str] = (), default: bool = False,
                                 instructions_path: Optional[str] = None, label: Optional[str] = None,
                                 aliases: Iterable[str] = ()) -> dict:
    """The PAIR form: a project as a codebook (its rules, at `instructions_path` when one is set, else
    `environment_rules_paths`) and a databook (its outputs)."""
    if not project_id:
        raise ValueError("project_id is required")
    if instructions_path is not None and not instructions_path.startswith("/"):
        raise ValueError(f"instructions_path is a lookup path inside the codebook, got {instructions_path!r}")
    env = {"project_id": project_id, "codebook": _coords(codebook, "codebook"),
           "databook": _coords(databook, "databook"), "roles": [str(r) for r in roles], "default": bool(default)}
    if instructions_path is not None:
        env["instructions_path"] = instructions_path
    return _names(env, label, aliases)


def _coords(c: Any, what: str) -> dict:
    if not isinstance(c, dict) or not c.get("uuid") or c.get("channel") is None:
        raise ValueError(f"{what} needs {{uuid, channel}}, got {c!r}")
    return {"uuid": str(c["uuid"]), "channel": int(c["channel"])}


def build_folder_environment(project_id: str, book: dict, folder: str, *, roles: Iterable[str] = (),
                             default: bool = False, label: Optional[str] = None, aliases: Iterable[str] = ()) -> dict:
    """The FOLDER form: a project as a folder in a team book. Its rules are `<folder>/CONCIERGE.md` (else the
    legacy PROCESSING.md) and its outputs are written into `book`."""
    if not project_id:
        raise ValueError("project_id is required")
    try:
        check_book_folder(folder)                 # content.book_paths: the one strict rule
    except ValueError as e:
        raise ValueError(f"folder — {e}") from None
    return _names({"project_id": project_id, "book": _coords(book, "book"), "folder": folder,
                   "roles": [str(r) for r in roles], "default": bool(default)}, label, aliases)


def environment_shape(env: dict) -> str:
    """`pair` or `folder` — an item is EXACTLY one shape; both, or neither, is refused (the schema's
    `oneOf`, said again in Python so a builder never hands the book what the book will reject)."""
    if not isinstance(env, dict) or not env.get("project_id"):
        raise ValueError(f"a processing environment names its project_id, got {env!r}")
    if "label" in env or "aliases" in env:
        _names({}, env.get("label"), env.get("aliases") or ())
    pair = [f for f in _PAIR_FIELDS if f in env]
    folder = [f for f in _FOLDER_FIELDS if f in env]
    if pair and folder:
        raise ValueError(f"processing environment {env['project_id']!r} is both shapes ({pair + folder}) — "
                         f"a pair (codebook + databook) or a folder (book + folder), never both")
    if folder:
        if "book" not in env or "folder" not in env:
            raise ValueError(f"processing environment {env['project_id']!r}: the folder form needs book and folder")
        _coords(env["book"], "book")
        try:
            check_book_folder(env["folder"])
        except ValueError as e:
            raise ValueError(f"processing environment {env['project_id']!r}: folder — {e}") from None
        return "folder"
    if "codebook" in env and "databook" in env:
        _coords(env["codebook"], "codebook")
        _coords(env["databook"], "databook")
        return "pair"
    raise ValueError(f"processing environment {env['project_id']!r} is neither shape — a pair (codebook + "
                     f"databook) or a folder (book + folder)")


def environment_rules_paths(env: dict) -> list:
    """Where the project's rules are read, in order — the first that exists wins and every later one is a
    FALLBACK the run reports: `<folder>/CONCIERGE.md` then `<folder>/PROCESSING.md` (inside the team
    book); for a pair, its own `instructions_path` when one is set, else `/CONCIERGE.md` then `/PROCESSING.md`
    (inside the codebook's working tree). The legacy default `/PROCESSING.md` that every pair record filed before
    C11 carries counts as unset."""
    if environment_shape(env) == "folder":
        return [f"{env['folder']}/{RULES_NAME}", f"{env['folder']}/{LEGACY_RULES_NAME}"]
    own = env.get("instructions_path")
    if own and own != DEFAULT_INSTRUCTIONS_PATH:
        return [own]
    return [f"/{RULES_NAME}", f"/{LEGACY_RULES_NAME}"]


def environment_rules_path(env: dict) -> str:
    """The preferred rules path (`environment_rules_paths`' first)."""
    return environment_rules_paths(env)[0]


def environment_names(env: dict) -> list:
    """Every name that selects `env`: its project_id, its label, its aliases (compared case-insensitively)."""
    out = [env.get("project_id"), env.get("label")] + list(env.get("aliases") or [])
    return list(dict.fromkeys(n for n in out if isinstance(n, str) and n.strip()))


def environment_label(env: dict) -> str:
    """What a footer calls `env`: its label, else its project_id."""
    return env.get("label") or env["project_id"]


def find_environment(actant: dict, name: Optional[str]) -> Optional[dict]:
    """The ONE environment of `actant` that `name` names (project_id, label or alias, case-insensitive), or None
    — for no match, and for a name two environments answer to (never a guess)."""
    key = (name or "").strip().casefold()
    if not key:
        return None
    hits = [e for e in actant.get("processing_environments") or []
            if key in {n.casefold() for n in environment_names(e)}]
    return hits[0] if len(hits) == 1 else None


def environment_book(env: dict) -> dict:
    """The `{uuid, channel}` the environment's outputs are written into: the pair's databook, the folder's book."""
    return _coords(env["book"] if environment_shape(env) == "folder" else env["databook"],
                   "book" if "book" in env else "databook")


def _emails(values: Iterable[str]) -> list:
    out: list = []
    for m in values or ():
        n = normalize_email(m)
        if n not in out:
            out.append(n)
    return out


def build_actant(display_name: str, address: str, *, genesis: str, deployment: str,
                 processing_environments: Iterable[dict] = (), emails: Iterable[str] = (),
                 emails_pending: Iterable[str] = (), registered_at: str, registered_by: str,
                 source: str = "manual", addresses: Iterable[str] = (), addresses_pending: Iterable[str] = (),
                 status: str = "active", principal_book: Optional[dict] = None, rpc: Optional[str] = None,
                 **optional: Any) -> dict:
    """A `/ytypes/actant/` yObj. `uuid` is uuid5 of (genesis, address) — one record per actant per chain, so
    a re-file supersedes in place. `emails` / `emails_pending` are normalized (the lookup key and its
    unconfirmed mirror); an address in both lands in `emails` only. The person fields (`PERSON_FIELDS`)
    ride `**optional` and are copied verbatim."""
    if not display_name:
        raise ValueError("display_name is required")
    if not is_ss58(address):
        raise ValueError(f"address must be an ss58, got {address!r}")
    if not _GENESIS_RE.match(genesis or ""):
        raise ValueError(f"genesis must be 0x + 64 lowercase hex, got {genesis!r}")
    if not deployment:
        raise ValueError("deployment is required")
    if source not in REGISTRATION_SOURCES:
        raise ValueError(f"source must be one of {REGISTRATION_SOURCES}, got {source!r}")
    if status not in ACTANT_STATUSES:
        raise ValueError(f"status must be one of {ACTANT_STATUSES}, got {status!r}")
    if not registered_at or not registered_by:
        raise ValueError("registered_at and registered_by are required (the caller's clock and hand)")
    envs = list(processing_environments)
    if sum(1 for e in envs if e.get("default")) > 1:
        raise ValueError("at most one processing environment may be the default")
    seen: set = set()
    names: dict = {}
    for e in envs:
        environment_shape(e)                      # exactly one shape, well-formed — before anything is built
        if e["project_id"] in seen:
            raise ValueError(f"processing environment {e['project_id']!r} listed twice")
        seen.add(e["project_id"])
        for n in environment_names(e):            # a name selects ONE environment (a tag, a switch, the footer)
            other = names.setdefault(n.casefold(), e["project_id"])
            if other != e["project_id"]:
                raise ValueError(f"the name {n!r} would select both {other} and {e['project_id']}")
    mails = _emails(emails)
    pending = [m for m in _emails(emails_pending) if m not in mails]
    unknown = set(optional) - set(PERSON_FIELDS)
    if unknown:
        raise ValueError(f"not actant fields: {sorted(unknown)}")
    for k in ARRAY_PERSON_FIELDS:
        if k in optional and optional[k] is not None and not isinstance(optional[k], list):
            raise ValueError(f"{k} is a list")
    for k, vals in (("addresses", addresses), ("addresses_pending", addresses_pending)):
        for v in vals:
            if not is_ss58(str(v)):
                raise ValueError(f"{k} holds a non-address: {v!r}")
    yobj = _envelope(ACTANT_YTYPE, "Actant", f"actant-{address}", display_name,
                     f"{display_name} on {deployment}", str(uuid5(_ACTANT_UUID_NAMESPACE, f"{genesis}:{address}")))
    yobj.update({"display_name": display_name, "address": address, "emails": mails, "status": status,
                 "genesis": genesis, "deployment": deployment, "processing_environments": envs,
                 "registered_at": registered_at, "registered_by": registered_by, "source": source})
    if pending:
        yobj["emails_pending"] = pending
    for k, vals in (("addresses", addresses), ("addresses_pending", addresses_pending)):
        vals = [str(v) for v in vals]
        if vals:
            yobj[k] = vals
    if principal_book is not None:
        yobj["principal_book"] = {"uuid": str(principal_book["uuid"]), "channel": int(principal_book["channel"])}
    if rpc:
        yobj["rpc"] = rpc
    for k, v in optional.items():
        if v is not None:
            yobj[k] = v
    return yobj


def current_context(profile: Optional[dict]) -> Optional[str]:
    """The project_id of the sender's current context in their memory profile, or None."""
    ctx = (profile or {}).get("context")
    return ctx.get("project_id") if isinstance(ctx, dict) and isinstance(ctx.get("project_id"), str) else None


def choose_environment(actant: dict, project_hint: Optional[str] = None,
                       current: Optional[str] = None) -> Optional[dict]:
    """The environment a mail is processed in: the one the subject tag names (its project_id, label or alias),
    else the sender's CURRENT context (a project_id; ignored when it is no longer one of theirs), else the
    default, else the only one. A tag routes that one mail and never moves the current context. None means
    "this actant has nowhere for this mail to go" — the run defers it, it never guesses between two."""
    envs = actant.get("processing_environments") or []
    if project_hint:
        return find_environment(actant, project_hint)
    if current:
        for e in envs:
            if e.get("project_id") == current:
                return e
    defaults = [e for e in envs if e.get("default")]
    if defaults:
        return defaults[0]
    return envs[0] if len(envs) == 1 else None


# ---- routing a mail to a project, with evidence -------------

_ANY_TAG_RE = re.compile(rf"\[({_TAG_BODY})\]")
_LETTERS_RE = re.compile(r"[^\W\d_]+")            # letters only — digits and underscores never make a token
_WEAK_TOKENS = frozenset({"the", "and", "for", "with", "from", "into", "our", "its", "of", "a", "an", "to"})


def _whole_words(phrase: str) -> "re.Pattern":
    """`phrase` as whole words, case-insensitive and Unicode-aware: "prop" never matches "propositions",
    "Ana" never matches inside "Anaïs"."""
    return re.compile(rf"(?<!\w){re.escape(phrase.strip())}(?!\w)", re.IGNORECASE | re.UNICODE)


def _tokens(text: str) -> set:
    """The letter words of `text` worth matching on: three or more letters, not a filler word."""
    return {t for t in (w.casefold() for w in _LETTERS_RE.findall(text or "")) if len(t) >= 3 and t not in _WEAK_TOKENS}


def _str_list(value: Any, what: str) -> list:
    """A list of strings, or a clean TypeError — never a bare string iterated one character at a time."""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{what} is a list, got {type(value).__name__}")
    return list(value)


def _member_keys(members: Any, project_id: str) -> set:
    """What a candidate's `members` names, comparable to a sender: ss58s verbatim, emails normalized. A member
    is a string or a dict carrying `address` and/or `email`."""
    out: set = set()
    for m in _str_list(members, f"{project_id}'s members"):
        if isinstance(m, str):
            vals = [m]
        elif isinstance(m, dict):
            vals = [m.get("address"), m.get("email")]
        else:
            raise TypeError(f"{project_id}'s members are strings or {{address, email}} dicts, got {m!r}")
        for v in vals:
            if isinstance(v, str) and v.strip():
                out.add(_sender_key(v))
    return out


def _sender_key(s: str) -> str:
    s = (s or "").strip()
    if "@" in s:
        try:
            return normalize_email(s)
        except ValueError:
            return s.lower()
    return s


def _is_active(c: dict) -> bool:
    status = c.get("status")
    if status is None:
        return True                                   # no status recorded counts as active
    if not isinstance(status, str):
        raise TypeError(f"{c['project_id']}'s status is a string, got {status!r}")
    return status.strip().casefold() == "active"


def _candidate_fault(c: Any) -> Optional[str]:
    """Why one candidate cannot be routed to (a short reason for the evidence), or None when it is sound."""
    if not isinstance(c, dict):
        return "not a project dict"
    if not isinstance(c.get("project_id"), str) or not c["project_id"]:
        return "bad project_id"
    if c.get("title") is not None and not isinstance(c["title"], str):
        return "bad title"
    for field, check in (("aliases", lambda: _str_list(c.get("aliases"), "aliases")),
                         ("members", lambda: _member_keys(c.get("members"), c["project_id"])),
                         ("status", lambda: _is_active(c))):
        try:
            check()
        except TypeError:
            return f"bad {field}"
    return None


def route_mail(candidates: Iterable[dict], *, subject: str, body_excerpt: str, sender_address: str,
               thread_project: Optional[str] = None, attachment_names: Iterable[str] = (),
               aliases: Optional[dict] = None, thread_id: Optional[str] = None) -> dict:
    """Which project one mail belongs to, and why — PURE, no I/O.

    `candidates` are the projects the mail could go to: dicts with `project_id`, and as known `title`,
    `aliases[]`, `members[]` (ss58s or emails, or `{address, email}` dicts) and `status` (idle|active|closed;
    compared case-insensitively, a missing or None status counts as active). `aliases` is an extra
    `{project_id: [alias…]}` (the learned ones, P5). The evidence, strongest first:

      1. a `[project_id]` subject tag naming a candidate (case-insensitive);
      2. `thread_project` — the thread is already filed under a candidate;
      3. the sender is a member of an ACTIVE candidate;
      4. a candidate's title or alias in the subject or body (case-insensitive, whole words);
      5. an attachment name carrying a title or alias token (three or more letters, not a filler word).

    Rules 1 and 2: the first that names anything settles it — one project decides, two or more make the
    mail ambiguous, and no weaker rule breaks that tie. Rule 3: membership of exactly ONE active project
    decides; membership of several narrows the choice to those projects, and rules 4 then 5 choose among
    them — exactly one decides, none or several leave the mail ambiguous over the sender's projects. With
    no membership, rules 4 then 5 run over every candidate the same way (one decides, several ambiguous).
    No rule → None, not ambiguous. `evidence` names every rule that fired, strongest first, deciding or
    not. Returns `{project_id, ambiguous, evidence, candidates}` — `candidates` the decided project, or the
    projects the mail is ambiguous over, or [] when nothing fired. A malformed top-level argument is a
    TypeError. A malformed CANDIDATE (a string `aliases`, a non-dict, no project_id) is skipped, named in
    `evidence` ("candidate quarry skipped: bad aliases") — and makes routing MORE cautious, never less: a
    tag or thread naming a skipped project is ambiguous over what it names; and while any candidate is
    skipped, rules 3–5 never decide alone — they are ambiguous over what they found plus the skipped
    project_ids. Nothing fired → still None, not ambiguous."""
    if isinstance(candidates, (str, bytes, dict)):
        raise TypeError("candidates is a list of project dicts")
    cands: list = []
    skipped: list = []                                       # one bad project record never stops every mail…
    skipped_ids: list = []                                   # …and never lets the others decide without it
    for i, c in enumerate(candidates or ()):
        fault = _candidate_fault(c)
        if fault:
            known = isinstance(c, dict) and isinstance(c.get("project_id"), str) and c["project_id"]
            if known and c["project_id"] not in skipped_ids:
                skipped_ids.append(c["project_id"])
            skipped.append(f"candidate {c['project_id'] if known else f'#{i + 1}'} skipped: {fault}")
            continue
        cands.append(c)
    if aliases is not None and not isinstance(aliases, dict):
        raise TypeError(f"aliases is a {{project_id: [alias…]}} mapping, got {type(aliases).__name__}")
    extra = {k: _str_list(v, f"aliases[{k!r}]") for k, v in (aliases or {}).items()}
    for name, value in (("subject", subject), ("body_excerpt", body_excerpt), ("sender_address", sender_address),
                        ("thread_project", thread_project), ("thread_id", thread_id)):
        if value is not None and not isinstance(value, str):
            raise TypeError(f"{name} is a string, got {type(value).__name__}")
    if isinstance(attachment_names, (str, bytes)):
        raise TypeError("attachment_names is a list of file names, got a bare string")
    files = list(attachment_names or ())
    if any(not isinstance(f, str) for f in files):
        raise TypeError("attachment_names holds file-name strings")
    ids = [c["project_id"] for c in cands]
    every_id = ids + [p for p in skipped_ids if p not in ids]          # rules 1–2 can name a skipped project
    by_lower = {pid.casefold(): pid for pid in every_id}

    def names(c: dict) -> list:
        out = [c.get("title")] + _str_list(c.get("aliases"), f"{c['project_id']}'s aliases") \
            + extra.get(c["project_id"], [])
        return list(dict.fromkeys(n.strip() for n in out if isinstance(n, str) and n.strip()))

    def settle(projects: list, evidence: list) -> dict:
        if len(projects) == 1:
            return {"project_id": projects[0], "ambiguous": False, "evidence": evidence, "candidates": projects}
        return {"project_id": None, "ambiguous": bool(projects), "evidence": evidence, "candidates": projects}

    # every rule, over every candidate — the evidence is what fired, whatever decides
    tagged = list(dict.fromkeys(by_lower[t.casefold()] for t in _ANY_TAG_RE.findall(subject or "")
                                if t.casefold() in by_lower))
    threaded = [thread_project] if thread_project and thread_project in every_id else []
    me = _sender_key(sender_address or "")
    member_of = [c["project_id"] for c in cands
                 if me and _is_active(c) and me in _member_keys(c.get("members"), c["project_id"])]
    text = f"{subject or ''}\n{body_excerpt or ''}"
    named, said = [], []
    for c in cands:
        hits = [n for n in names(c) if _whole_words(n).search(text)]
        if hits:
            named.append(c["project_id"])
            said.append(f"the mail names {', '.join(repr(h) for h in hits)} ({c['project_id']})")
    file_words = [(f, _tokens(f)) for f in files]
    attached, seen_lines = [], []
    for c in cands:
        toks = {t for n in names(c) for t in _tokens(n)}
        for fname, words in file_words:
            hit = sorted(toks & words)
            if hit:
                if c["project_id"] not in attached:
                    attached.append(c["project_id"])
                seen_lines.append(f"attachment {fname!r} carries {', '.join(repr(h) for h in hit)} ({c['project_id']})")

    evidence = [f"subject tag [{t}]" for t in tagged]
    if threaded:
        evidence.append(f"thread {thread_id[:4]}… already filed under {thread_project}" if thread_id
                        else f"the thread is already filed under {thread_project}")
    if member_of:
        evidence.append(f"sender {sender_address} is a member of {', '.join(member_of)}")
    evidence += said + seen_lines + skipped

    for projects in (tagged, threaded):                     # rules 1–2: the first that names anything settles
        if projects:
            named_skipped = [p for p in projects if p in skipped_ids]
            if named_skipped:                                # it names a project we cannot read: ask
                evidence.append(f"{', '.join(named_skipped)} was skipped, so the mail cannot be routed to it — "
                                "ask")
                return {"project_id": None, "ambiguous": True, "evidence": evidence, "candidates": projects}
            return settle(projects, evidence)

    def cautious(result: dict) -> dict:
        """With any candidate skipped, rules 3–5 never decide alone: what they found, plus the skipped."""
        if not skipped or not result["candidates"]:
            return result
        over = list(dict.fromkeys(result["candidates"] + skipped_ids))
        evidence.append("a candidate was skipped, so the weaker evidence does not decide alone — ask")
        return {"project_id": None, "ambiguous": True, "evidence": evidence, "candidates": over}

    if len(member_of) == 1:
        return cautious(settle(member_of, evidence))
    scope = member_of or ids                                 # several memberships narrow rules 4–5 to them
    for found in (named, attached):
        within = [p for p in found if p in scope]
        if len(within) == 1:
            return cautious(settle(within, evidence))
        if within:
            return cautious(settle(member_of or within, evidence))
    return cautious(settle(member_of, evidence))


def build_actant_memory(address: str, *, updated_at: str, summary: Optional[str] = None,
                        preferences: Optional[dict] = None, environments_seen: Iterable[str] = (),
                        last_seen: Optional[str] = None, mails_processed: int = 0,
                        open_threads: Iterable[str] = (), subjects: Iterable[dict] = (),
                        skills: Iterable[dict] = (), context: Optional[dict] = None) -> dict:
    """`context` is the sender's current context — every rebuild of a profile passes the old one on, or a
    note, a summary or a subject would silently drop it."""
    if not is_ss58(address):
        raise ValueError(f"address must be an ss58, got {address!r}")
    if not updated_at:
        raise ValueError("updated_at is required (the caller's clock)")
    if context is not None:
        if not isinstance(context, dict):
            raise ValueError("a context is {project_id, set_at, set_by}")
        context = build_context(context.get("project_id"), context.get("set_at"), context.get("set_by"))
    yobj = _envelope(ACTANT_MEMORY_YTYPE, "Actant memory", f"memory-{address}", f"Memory of {address}",
                     summary or f"what the agent knows about {address}",
                     str(uuid5(_ACTANT_UUID_NAMESPACE, f"memory:{address}")))
    yobj.update({"address": address, "updated_at": updated_at, "mails_processed": int(mails_processed),
                 "environments_seen": list(dict.fromkeys(environments_seen)),
                 "open_threads": list(open_threads), "subjects": list(subjects), "skills": list(skills)})
    if summary is not None:
        yobj["summary"] = summary
    if preferences is not None:
        yobj["preferences"] = dict(preferences)
    if last_seen is not None:
        yobj["last_seen"] = last_seen
    if context is not None:
        yobj["context"] = context
    return yobj


_SET_BY_RE = re.compile(r"^gmail:[A-Za-z0-9_-]{1,128}$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def build_context(project_id: Any = None, set_at: Any = None, set_by: Any = None) -> dict:
    """`{project_id, set_at, set_by}`: the environment, the switch mail's received time (UTC ISO 8601) and the
    mail itself (`gmail:<id>`)."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("a context names its project_id")
    if not isinstance(set_at, str) or not _ISO_RE.match(set_at):
        raise ValueError(f"a context's set_at is YYYY-MM-DDTHH:MM:SSZ, got {set_at!r}")
    if not isinstance(set_by, str) or not _SET_BY_RE.match(set_by):
        raise ValueError(f"a context's set_by is gmail:<id>, got {set_by!r}")
    return {"project_id": project_id, "set_at": set_at, "set_by": set_by}


def _newer(ctx: dict, than: Optional[dict]) -> bool:
    """Whether `ctx` replaces `than`: a LATER switch does, an older one never; two in the same second are ordered
    by their mail id, so the outcome never depends on which the run happened to read first. (`set_at` is always
    `YYYY-MM-DDTHH:MM:SSZ`, so the strings order as the times do.)"""
    if not isinstance(than, dict) or not isinstance(than.get("set_at"), str):
        return True
    return (ctx["set_at"], ctx["set_by"]) > (than["set_at"], str(than.get("set_by") or ""))


def build_memory_note(address: str, *, email_uuid: str, received_at: str, status: str = "processed",
                      subject: Optional[str] = None, asked: Optional[str] = None, did: Optional[str] = None,
                      outputs: Iterable[str] = (), environment: Optional[str] = None,
                      subjects_touched: Iterable[str] = (), decisions: Iterable[dict] = ()) -> dict:
    if not is_ss58(address):
        raise ValueError(f"address must be an ss58, got {address!r}")
    for name, value in (("outputs", outputs), ("subjects_touched", subjects_touched), ("decisions", decisions)):
        # a bare string is iterable — it would be filed one CHARACTER per entry, immutably
        if isinstance(value, (str, bytes)) or (value is not None and not isinstance(value, (list, tuple))):
            raise ValueError(f"{name} is a list")
    if status not in NOTE_STATUSES:
        raise ValueError(f"status must be one of {NOTE_STATUSES}, got {status!r}")
    note_path(address, received_at, email_uuid)                   # validates received_at + email_uuid
    yobj = _envelope(MEMORY_NOTE_YTYPE, "Memory note", f"note-{email_uuid}", subject or f"mail {email_uuid}",
                     did or asked or f"a mail from {address}",
                     str(uuid5(_ACTANT_UUID_NAMESPACE, f"note:{address}:{email_uuid}")))
    yobj.update({"address": address, "email_uuid": email_uuid, "received_at": received_at, "status": status,
                 "outputs": list(outputs), "subjects_touched": [slugify(s) for s in subjects_touched]})
    decided = []
    for d in decisions:
        if not isinstance(d, dict) or not str(d.get("question") or "").strip() or not str(d.get("answer") or "").strip():
            raise ValueError("a decision names its question and its answer")
        decided.append({k: str(d[k])[:2000] for k in ("question", "answer", "because", "by", "at") if d.get(k)})
    if decided:
        yobj["decisions"] = decided
    for k, v in (("subject", subject), ("asked", asked), ("did", did), ("environment", environment)):
        if v is not None:
            yobj[k] = v
    return yobj


def fold_note_into_memory(profile: Optional[dict], note: dict, *, now: str,
                          previous_status: Optional[str] = None) -> dict:
    """The profile after a note: counts, last_seen, environments_seen; open_threads gains a deferred mail's
    subject and loses it when a later mail on the same subject is processed. `previous_status` is the status
    of an EARLIER note for the same mail (a retry, a deferred mail now processed): a mail is counted once,
    on its first `processed`, and `last_seen` never moves backwards. PURE — the summary and the preferences
    are the agent's prose and change only through `DirectoryBook.update_profile`."""
    address = note["address"]
    base = profile or build_actant_memory(address, updated_at=now)
    if base.get("address") != address:
        raise ValueError("the note and the profile are about different actants")
    threads = list(base.get("open_threads") or [])
    subj = note.get("subject")
    if note.get("status") == "deferred" and subj and subj not in threads:
        threads.append(subj)
    elif note.get("status") == "processed" and subj in threads:
        threads.remove(subj)
    envs = list(base.get("environments_seen") or [])
    if note.get("environment") and note["environment"] not in envs:
        envs.append(note["environment"])
    counted = note.get("status") == "processed" and previous_status != "processed"
    last_seen = max(filter(None, (base.get("last_seen"), note.get("received_at"))), default=None)
    return build_actant_memory(
        address, updated_at=now, summary=base.get("summary"), preferences=base.get("preferences"),
        environments_seen=envs, last_seen=last_seen,
        mails_processed=int(base.get("mails_processed") or 0) + (1 if counted else 0),
        open_threads=threads, subjects=base.get("subjects") or [], skills=base.get("skills") or [],
        context=base.get("context"))


def build_email_index(records: Iterable[dict], *, now: Optional[str] = None) -> dict:
    """`/actants/index.yobj` (`actant_index`): normalized email → the actant's path. A DERIVED cache of the
    records (rebuild it from `/actants/**` any time); two actants claiming one email is a refusal, not a
    silent last-wins. Only `emails` index — never `emails_pending`."""
    emails: dict = {}
    for r in records:
        if r.get("status", "active") == "retired":
            continue
        p = actant_path(r["address"])
        for m in r.get("emails") or []:
            n = normalize_email(m)
            if n in emails and emails[n] != p:
                raise ValueError(f"{n} is claimed by two actants: {emails[n]} and {p}")
            emails[n] = p
    return _index_yobj(emails, now=now)


def _index_yobj(emails: dict, *, now: Optional[str] = None) -> dict:
    yobj = _envelope(ACTANT_INDEX_YTYPE, "Actant index", "actants-index", "Email index",
                     "normalized email → actant path", str(uuid5(_ACTANT_UUID_NAMESPACE, "index")))
    yobj["emails"] = dict(sorted(emails.items()))
    if now:
        yobj["updated_at"] = now
    return yobj


def index_lookup(index: Optional[dict], email: str) -> Optional[str]:
    if not index:
        return None
    return (index.get("emails") or {}).get(normalize_email(email))


# ---- the book -----------------------------------------------------------------------------------------

Reader = Callable[[str], Optional[bytes]]
Writer = Callable[[str, bytes, str], Any]


def _dump(yobj: dict) -> bytes:
    return json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode("utf-8")


class StaleChores(Exception):
    """`file_chores` was given an `if_digest` that is not the stored record's. `current` is what is stored."""

    def __init__(self, current: str):
        super().__init__(f"the chores record changed since it was read (now {current})")
        self.current = current


class StaleResidentsSettings(Exception):
    """`file_residents_settings` was given an `if_digest` that is not the stored record's."""

    def __init__(self, current: str):
        super().__init__(f"the residents settings record changed since it was read (now {current})")
        self.current = current


class StaleAgreement(Exception):
    """A compensation write's `if_digest` is not the stored leaf's (the resident's active agreement, or a
    contract). `current` is what is stored."""

    def __init__(self, current: str):
        super().__init__(f"the record changed since it was read (now {current})")
        self.current = current


class ResidentConflict(ValueError):
    """The address already belongs to an actant or a live resident (confirmed or pending)."""


# ---- residents: records, paths --------------------------------------------------------------------------------

def new_resident_id() -> str:
    """`res-` + 12 hex of a uuid4: stable for the resident's life, unguessable enough to name, never a secret."""
    from uuid import uuid4
    return "res-" + uuid4().hex[:12]


def _check_resident_id(resident_id: Any) -> str:
    if not isinstance(resident_id, str) or not _rsettings.RESIDENT_ID_RE.fullmatch(resident_id):
        raise ValueError(f"resident_id is res-<12 hex>, got {resident_id!r}")
    return resident_id


def resident_path(resident_id: str) -> str:
    rid = _check_resident_id(resident_id)
    return f"/{RESIDENTS_FOLDER}/{rid[4:6]}/{rid}.yobj"


def build_resident(resident_id: str, *, genesis: str, status: str, invited_by: str, invited_at: str,
                   emails: Iterable[str] = (), emails_pending: Iterable[str] = (),
                   display_name: Optional[str] = None, confirmed_at: Optional[str] = None,
                   retired_at: Optional[str] = None) -> dict:
    """A `/ytypes/resident/` yObj. `uuid` is uuid5 of (genesis, resident_id): one record per resident per chain.
    Pending → exactly one pending address and none confirmed; active → at least one confirmed and `confirmed_at`;
    retired → `retired_at`. Emails are checked by `residents_settings.check_email` (lower-case, one @, no spaces)."""
    _check_resident_id(resident_id)
    if not _GENESIS_RE.match(genesis or ""):
        raise ValueError(f"genesis must be 0x + 64 lowercase hex, got {genesis!r}")
    if status not in RESIDENT_STATUSES:
        raise ValueError(f"status must be one of {RESIDENT_STATUSES}, got {status!r}")
    _rsettings.check_inviter_id(invited_by, "invited_by")
    for k, v in (("invited_at", invited_at), ("confirmed_at", confirmed_at), ("retired_at", retired_at)):
        if v is not None and not _ISO_RE.match(v):
            raise ValueError(f"{k} is an ISO 8601 instant (YYYY-MM-DDTHH:MM:SSZ)")
    if invited_at is None:
        raise ValueError("invited_at is required")
    mails = [_rsettings.check_email(m, "emails") for m in emails]
    pending = [_rsettings.check_email(m, "emails_pending") for m in emails_pending]
    mails = list(dict.fromkeys(mails))
    pending = [m for m in dict.fromkeys(pending) if m not in mails]
    if status == "pending" and (mails or len(pending) != 1):
        raise ValueError("a pending resident has exactly one invited address and none confirmed")
    if status == "active" and (not mails or not confirmed_at):
        raise ValueError("an active resident has a confirmed address and confirmed_at")
    if status == "retired" and not retired_at:
        raise ValueError("a retired resident has retired_at")
    if display_name is not None and (not isinstance(display_name, str) or not display_name.strip()
                                     or len(display_name) > LABEL_CHARS):
        raise ValueError(f"display_name is text of at most {LABEL_CHARS} characters")
    shown = display_name or resident_id
    yobj = _envelope(RESIDENT_YTYPE, "Resident", resident_id, shown, f"resident {resident_id}",
                     str(uuid5(_RESIDENT_UUID_NAMESPACE, f"{genesis}:{resident_id}")))
    yobj.update({"resident_id": resident_id, "emails": mails, "status": status, "genesis": genesis,
                 "invited_by": invited_by, "invited_at": invited_at})
    for k, v in (("emails_pending", pending), ("display_name", display_name), ("confirmed_at", confirmed_at),
                 ("retired_at", retired_at)):
        if v:
            yobj[k] = v
    return yobj


def _resident_index_yobj(emails: dict, pending: dict, *, now: Optional[str] = None) -> dict:
    yobj = _envelope(RESIDENT_INDEX_YTYPE, "Resident index", "residents-index", "Resident email index",
                     "normalized email → resident path", str(uuid5(_RESIDENT_UUID_NAMESPACE, "index")))
    yobj["emails"] = dict(sorted(emails.items()))
    yobj["pending"] = dict(sorted(pending.items()))
    if now:
        yobj["updated_at"] = now
    return yobj


class DirectoryBook:
    """The directory databook through a `read` and a `write`. `genesis` binds the book to ONE chain: a
    record from another genesis is refused at the door and ignored when read back, which is what keeps two
    tenants' directories apart even if a hand pointed one agent at the other's book.

    `read(path)` returns the leaf's plaintext bytes or None when the path is not in the tree. `write(path,
    data, ytype)` stages/files one leaf; whether that lands immediately (a `Databook`) or on the caller's
    push (a shallow `KilaiLocal`) is the transport's business — `DirectoryBook` never anchors. Types resolve
    from THIS BUILD's docs first (so a type staged but not yet pushed, or never pushed, still validates),
    then the book's `/.ytypes/`, then the global bundle."""

    def __init__(self, read: Reader, write: Writer, *, genesis: str,
                 delete: Optional[Callable[[str], Any]] = None,
                 children: Optional[Callable[[str], list]] = None):
        if not _GENESIS_RE.match(genesis or ""):
            raise ValueError(f"genesis must be 0x + 64 lowercase hex, got {genesis!r}")
        self._read, self._write, self.genesis = read, write, genesis
        self._delete = delete          # retires a leaf (a folder-state MOVE); None: this transport cannot
        self._children = children      # the names directly under a folder ([] when absent); None: cannot list
        self._types = {d["name"]: d for d in LOCAL_TYPES}

    # -- types --
    def resolver(self) -> Callable[[str], dict]:
        """Local-first type loading (the shape `schema.validate_yobj(load=…)` takes)."""
        def load(name: str) -> dict:
            own = self._types.get(ytype_name(name))
            if own is not None:
                return own
            raw = self._read(local_type_path(name))
            return json.loads(raw) if raw is not None else _load_global(ytype_name(name))
        return load

    def ensure_types(self) -> list[str]:
        """Define or upgrade the book-local types: write when the book holds none, an OLDER `$version`, or
        the same version with a different document (a corrected doc). Never downgrade a book that is
        ahead of this build. Returns the names written."""
        written = []
        for doc in LOCAL_TYPES:
            path = local_type_path(doc["name"])
            raw = self._read(path)
            if raw is not None:
                have = json.loads(raw)
                if _semver(have.get("$version")) > _semver(doc["$version"]):
                    continue
                if _semver(have.get("$version")) == _semver(doc["$version"]) and \
                        json.dumps(have, sort_keys=True) == json.dumps(doc, sort_keys=True):
                    continue
            self._write(path, json.dumps(doc).encode("utf-8"), YTYPE_LEAF_YTYPE)
            written.append(doc["name"])
        return written

    def _file(self, yobj: dict, path: str) -> str:
        clean = {k: v for k, v in yobj.items() if not k.startswith("_")}   # caller hints never reach the leaf
        validate_yobj_strict(clean, load=self.resolver())
        self._write(path, _dump(clean), clean["ytype"])
        return path

    def _record(self, path: str) -> Optional[dict]:
        raw = self._read(path)
        return json.loads(raw) if raw is not None else None

    def _unfile(self, path: str) -> None:
        """Retire the leaf at `path` (the other half of a folder-state move). Refused when the transport was given
        no `delete`, BEFORE anything is staged by the caller that needs it."""
        if self._delete is None:
            raise RuntimeError("this directory transport cannot retire a leaf (no delete was given)")
        self._delete(path)

    @property
    def custodian(self) -> "_custodian.CustodianMemory":
        """The custodian's own story and conversations (`content.custodian_memory`), over this book's
        read and validated file — the same one-writer-at-a-time rule as the rest of the book."""
        return _custodian.CustodianMemory(self._read, self._file)

    # -- the concierge's chores (content.concierge_chores) --
    def chores_state(self) -> tuple:
        """(stored record or None, compare-and-set digest, problem or None) — `concierge_chores.leaf_state` over
        the stored leaf. A leaf that is not a JSON object is a problem, never "no record"."""
        return _chores.leaf_state(self._read(_chores.CHORES_PATH))

    def chores_record(self) -> Optional[dict]:
        """The stored chores record as filed, or None. The caller re-checks it (`concierge_chores.from_record`)."""
        return self.chores_state()[0]

    def file_chores(self, rec: dict, *, if_digest: str) -> str:
        """Replace the chores record, but only if the stored leaf still has `if_digest` (`absent` = none yet; a
        malformed leaf has a digest too, so an approved write can repair it). Compare-and-set inside the caller's
        one-writer lock. A mismatch raises `StaleChores` and stages nothing."""
        _have, current, _problem = self.chores_state()
        if current != if_digest:
            raise StaleChores(current)
        if rec.get("ytype") != _chores.CHORES_YTYPE:
            raise ValueError("file_chores takes a concierge_chores record (concierge_chores.build_chores)")
        return self._file(rec, _chores.CHORES_PATH)

    # -- the residents settings (content.residents_settings) --
    def residents_settings_state(self) -> tuple:
        """(stored record or None, compare-and-set digest, problem or None) over the stored leaf."""
        return _rsettings.leaf_state(self._read(_rsettings.SETTINGS_PATH))

    def residents_settings(self) -> dict:
        """The EFFECTIVE settings, read now (never cached): a missing or invalid record is the safe defaults —
        nobody holds any right."""
        stored, current, problem = self.residents_settings_state()
        eff = _rsettings.effective(stored)
        if problem:
            eff.update(source="invalid", problem=problem)
        eff["digest"] = current
        return eff

    def file_residents_settings(self, rec: dict, *, if_digest: str) -> str:
        """Replace the settings record, but only if the stored leaf still has `if_digest` — as `file_chores`."""
        _have, current, _problem = self.residents_settings_state()
        if current != if_digest:
            raise StaleResidentsSettings(current)
        if rec.get("ytype") != _rsettings.SETTINGS_YTYPE:
            raise ValueError("file_residents_settings takes a residents_settings record (build_settings)")
        return self._file(rec, _rsettings.SETTINGS_PATH)

    def file_residents_logo(self, data: bytes, cid: str) -> str:
        """Keep the place's logo beside the settings record, at `residents_settings.logo_path(cid)`. The
        bytes are the concierge service's own re-encoding (`residents_logo.normalise`); `cid` must be theirs (checked here)."""
        from .ipfs_cid import cid_of_bytes
        if not data or cid_of_bytes(bytes(data)) != cid:
            raise ValueError("file_residents_logo takes the logo's bytes and the CID of exactly those bytes")
        path = _rsettings.logo_path(cid)
        self._write(path, bytes(data), "/ytypes/image/")
        return path

    def unfile_residents_logo(self, cid: str) -> bool:
        """Take the logo named `cid` out of the live tree (a replaced or removed logo; its bytes stay in the book's
        history). True when there was a leaf to retire."""
        path = _rsettings.logo_path(cid)
        if self._read(path) is None:
            return False
        self._unfile(path)
        return True

    def residents_logo(self, cid: str) -> Optional[bytes]:
        """The kept logo named `cid`, or None when it is missing or its bytes are not the ones `cid` names."""
        from .ipfs_cid import cid_of_bytes
        try:
            path = _rsettings.logo_path(cid)
        except ValueError:
            return None
        raw = self._read(path)
        if raw is None or cid_of_bytes(bytes(raw)) != cid:
            return None
        return bytes(raw)

    # -- residents: the email-only tier --
    def _resident_index(self) -> tuple:
        idx = self._record(RESIDENT_INDEX_PATH) or {}
        return dict(idx.get("emails") or {}), dict(idx.get("pending") or {})

    def read_resident(self, resident_id: str) -> Optional[dict]:
        """A resident leaf of THIS chain, or None."""
        try:
            path = resident_path(resident_id)
        except ValueError:
            return None
        rec = self._record(path)
        if not rec or rec.get("ytype") != RESIDENT_YTYPE or rec.get("genesis") != self.genesis \
                or rec.get("resident_id") != resident_id:
            return None
        return rec

    def _claimed(self, email: str, *, mine: Optional[str] = None) -> Optional[str]:
        """Who already holds `email` (an actant path, or another live resident's path), or None."""
        actant = self._index().get(email)
        if actant:
            return actant
        emails, pending = self._resident_index()
        for p in (emails.get(email), pending.get(email)):
            if p and p != mine:
                return p
        return None

    def _file_resident(self, *recs: dict, now: str) -> None:
        """File the records and re-derive their rows of the resident index (dropped when retired) in ONE index
        write — so several records changed in one commit (a replaced invite) compose."""
        emails, pending = self._resident_index()
        for rec in recs:
            path = resident_path(rec["resident_id"])
            emails = {m: p for m, p in emails.items() if p != path}
            pending = {m: p for m, p in pending.items() if p != path}
            if rec["status"] != "retired":
                for m in rec.get("emails") or []:
                    emails[m] = path
                for m in rec.get("emails_pending") or []:
                    pending[m] = path
            self._file(rec, path)
        self._file(_resident_index_yobj(emails, pending, now=now), RESIDENT_INDEX_PATH)

    def pending_holder(self, email: str) -> Optional[str]:
        """The resident id whose PENDING invite holds `email`, or None."""
        try:
            key = _rsettings.check_email(email)
        except ValueError:
            return None
        path = self._resident_index()[1].get(key)
        return path.rsplit("/", 1)[-1].removesuffix(".yobj") if path else None

    def _retired(self, rec: dict, now: str) -> dict:
        return build_resident(rec["resident_id"], genesis=self.genesis, status="retired",
                              invited_by=rec["invited_by"], invited_at=rec["invited_at"],
                              emails=rec.get("emails") or [], emails_pending=rec.get("emails_pending") or [],
                              display_name=rec.get("display_name"), confirmed_at=rec.get("confirmed_at"),
                              retired_at=now)

    def invite_resident(self, email: str, invited_by: str, *, now: str, resident_id: Optional[str] = None,
                        replacing: Optional[str] = None) -> dict:
        """A NEW resident, PENDING on `email`. Refuses (ResidentConflict) an address any actant or live resident
        already holds, confirmed or pending — case-insensitively. Whether `invited_by` may invite is the CALLER's
        check against the current settings (`holder_rights`); this writes only.

        `replacing` names a PENDING resident whose invite holds this very address and is dead (its link expired
        unused, or its mail never went — the CALLER decides that from its own records): it is retired in the same
        commit, so its link can never be accepted, and the address is invited afresh."""
        key = _rsettings.check_email(email)
        _rsettings.check_inviter_id(invited_by, "invited_by")
        old = None
        if replacing is not None:
            old = self.read_resident(replacing)
            if not old or old.get("status") != "pending" or key not in (old.get("emails_pending") or []):
                raise ResidentConflict("the invite to replace is not a pending invite of this address")
        holder = self._claimed(key, mine=resident_path(replacing) if old else None)
        if holder:
            raise ResidentConflict(f"{key} already belongs to {holder}")
        rid = resident_id or new_resident_id()
        if self.read_resident(rid) is not None:
            raise ResidentConflict(f"{rid} already exists")
        rec = build_resident(rid, genesis=self.genesis, status="pending", invited_by=invited_by, invited_at=now,
                             emails_pending=[key])
        if old:
            self._file_resident(self._retired(old, now), rec, now=now)
        else:
            self._file_resident(rec, now=now)
        return rec

    def confirm_resident(self, resident_id: str, email: str, *, now: str) -> dict:
        """PENDING → ACTIVE: `email` must be the resident's invited address. Refused if the address was claimed by
        an actant in the meantime, or the resident is not pending."""
        key = _rsettings.check_email(email)
        rec = self.read_resident(resident_id)
        if rec is None:
            raise ValueError(f"no resident {resident_id}")
        if rec.get("status") != "pending":
            raise ValueError(f"{resident_id} is {rec.get('status')}, not pending")
        if key not in (rec.get("emails_pending") or []):
            raise ValueError("that address is not the one this resident was invited at")
        holder = self._claimed(key, mine=resident_path(resident_id))
        if holder:
            raise ResidentConflict(f"{key} already belongs to {holder}")
        out = build_resident(resident_id, genesis=self.genesis, status="active", invited_by=rec["invited_by"],
                             invited_at=rec["invited_at"], emails=[key],
                             emails_pending=[m for m in rec.get("emails_pending") or [] if m != key],
                             display_name=rec.get("display_name"), confirmed_at=now)
        self._file_resident(out, now=now)
        return out

    def retire_resident(self, resident_id: str, *, now: str) -> dict:
        """→ RETIRED: out of the index, so they resolve to nobody and hold no rights from the next request on."""
        rec = self.read_resident(resident_id)
        if rec is None:
            raise ValueError(f"no resident {resident_id}")
        if rec.get("status") == "retired":
            return rec
        out = self._retired(rec, now)
        self._file_resident(out, now=now)
        return out

    def resident_by_email(self, email: str) -> Optional[dict]:
        """The ACTIVE resident whose CONFIRMED address `email` is, or None (a pending address is nobody yet)."""
        try:
            key = _rsettings.check_email(email)
        except ValueError:
            return None
        path = self._resident_index()[0].get(key)
        if not path:
            return None
        rid = path.rsplit("/", 1)[-1].removesuffix(".yobj")
        rec = self.read_resident(rid)
        if not rec or rec.get("status") != "active" or key not in (rec.get("emails") or []):
            return None            # a stale index row never vouches for a record that no longer lists the mail
        return rec

    def pending_resident(self, resident_id: str) -> Optional[dict]:
        rec = self.read_resident(resident_id)
        return rec if rec and rec.get("status") == "pending" else None

    def resident_rights(self, resident_id: str) -> Optional[frozenset]:
        """The rights an ACTIVE resident holds under the CURRENT settings record (read now), or None when they are
        not an active resident. Never cached: a retired resident or a revoked right stops at the next call."""
        rec = self.read_resident(resident_id)
        if not rec or rec.get("status") != "active":
            return None
        return _rsettings.rights_of(self.residents_settings(), resident_id)

    def holder_rights(self, holder_id: str) -> Optional[frozenset]:
        """`resident_rights` for a resident id; for an ss58, the rights of an ACTIVE actant of this chain. None
        for anyone else."""
        if not isinstance(holder_id, str):
            return None
        if _rsettings.RESIDENT_ID_RE.fullmatch(holder_id):
            return self.resident_rights(holder_id)
        if is_ss58(holder_id) and self.active_actant(holder_id) is not None:
            return _rsettings.rights_of(self.residents_settings(), holder_id)
        return None

    # -- who signs in to the residents portal --
    def portal_holder_by_email(self, email: str) -> Optional[dict]:
        """Who signs in to the residents portal with `email`, or None.

        An ACTIVE resident at a CONFIRMED address wins (`resident_by_email`). Else an actant of this chain — ONLY
        when the CURRENT settings name its ss58 as a key in `rights`. That opt-in is decided BEFORE any actant record
        is read, from reads every non-resident pays alike (the settings and the email index), so a stranger and an
        actant the settings do not name cost the same reads: the answer's timing never says "an actant has this
        address". Only a named address's record is then read — the ONE record filed at that address — and it must
        be active, of this chain, and still list the mail (a stale index row never vouches).

        The answer: `{kind, holder_id, display_name, emails, status, rights}`, with `rights` read from the SAME
        settings read as the opt-in. An actant's `emails` is the ONE email asked about, never its other emails, and
        nothing else from its record is carried."""
        try:
            key = _rsettings.check_email(email)
        except ValueError:
            return None
        rec = self.resident_by_email(key)
        eff = self.residents_settings()                       # read once per lookup, by everyone
        if rec is not None:
            return {"kind": "resident", "holder_id": rec["resident_id"], "display_name": rec.get("display_name"),
                    "emails": list(rec.get("emails") or []), "status": "active",
                    "rights": _rsettings.rights_of(eff, rec["resident_id"])}
        path = self._index().get(key)                         # every non-resident pays this read too
        address = address_of_path(path) if isinstance(path, str) else None
        if address is None or address not in (eff.get("rights") or {}):
            return None                                       # a stranger and a not-named actant part here
        own = self.active_actant(address)                     # the record at the address's OWN path, this chain
        if own is None or own.get("address") != address or key not in (own.get("emails") or []):
            return None
        return {"kind": "actant", "holder_id": address, "display_name": own.get("display_name"),
                "emails": [key], "status": "active", "rights": _rsettings.rights_of(eff, address)}

    def portal_holder_rights(self, holder_id: str) -> Optional[frozenset]:
        """The rights a portal holder has NOW, or None when it is nobody to the portal: an active resident's
        (`resident_rights`); an ss58's only when the current settings name it in `rights` (checked FIRST, so an
        unknown ss58 and a not-named actant cost the same read) AND it is an ACTIVE actant of this chain.
        `holder_rights` keeps its own meaning for its other callers."""
        if not isinstance(holder_id, str):
            return None
        if _rsettings.RESIDENT_ID_RE.fullmatch(holder_id):
            return self.resident_rights(holder_id)
        if is_ss58(holder_id):
            eff = self.residents_settings()
            if holder_id in (eff.get("rights") or {}):
                own = self.active_actant(holder_id)
                if own is not None and own.get("address") == holder_id:
                    return _rsettings.rights_of(eff, holder_id)
        return None

    # -- residents' jobs (content.residents_jobs) --
    def _checked(self, path: str, check) -> Optional[dict]:
        """The leaf at `path` through `check` (a `from_*_record`), or None — a leaf that fails the walls is not an
        answer, and never a 500."""
        try:
            raw = self._read(path)
            return check(json.loads(raw)) if raw is not None else None
        except (ValueError, RecursionError):
            return None

    def read_job(self, path: str) -> Optional[dict]:
        """The job filed at `path`, re-checked, or None. The path must be the one the record itself names."""
        rec = self._checked(path, _jobs.from_job_record)
        if rec is None or _jobs.job_path(rec["created_at"], rec["job_id"]) != path:
            return None
        return rec

    def file_job(self, rec: dict) -> str:
        """File (or supersede) a job at its own path, re-checked first."""
        rec = _jobs.from_job_record(rec)
        return self._file(rec, _jobs.job_path(rec["created_at"], rec["job_id"]))

    def read_submission(self, job: dict, n: int) -> Optional[dict]:
        rec = self._checked(_jobs.submission_path(job, n), _jobs.from_submission_record)
        return rec if rec and rec["job_id"] == job["job_id"] and rec["n"] == n else None

    def submissions_count(self, job: dict) -> int:
        """How many rounds the job has: the round folders are read in order until one is missing (no counter)."""
        n = 0
        while n < _jobs.MAX_SUBMISSIONS and self._read(_jobs.submission_path(job, n + 1)) is not None:
            n += 1
        return n

    def file_submission(self, job: dict, rec: dict) -> str:
        """File submission n of `job` — once: a round that already holds one is refused."""
        rec = _jobs.from_submission_record(rec)
        if rec["job_id"] != job["job_id"]:
            raise ValueError("the submission is for another job")
        path = _jobs.submission_path(job, rec["n"])
        if self._read(path) is not None:
            raise ValueError(f"submission {rec['n']} is already filed")
        return self._file(rec, path)

    def read_review(self, job: dict, n: int, reviewer: str) -> Optional[dict]:
        rec = self._checked(_jobs.review_path(job, n, reviewer), _jobs.from_review_record)
        if not rec or rec["job_id"] != job["job_id"] or rec["submission"] != n or rec["by"]["resident"] != reviewer:
            return None
        return rec

    def file_review(self, job: dict, rec: dict) -> str:
        """File a reviewer's verdict on round n — once per reviewer per round."""
        rec = _jobs.from_review_record(rec)
        if rec["job_id"] != job["job_id"]:
            raise ValueError("the review is for another job")
        path = _jobs.review_path(job, rec["submission"], rec["by"]["resident"])
        if self._read(path) is not None:
            raise ValueError("that reviewer has already reviewed this submission")
        return self._file(rec, path)

    # -- compensation agreements (content.compensation) --
    # The status is the folder: proposed/<YYYY-MM>/<id>, active/<aa>/<bb>/<resident> (ONE per resident, by its path),
    # ended/<YYYY-MM>/<id> (the month of proposal). Every change is a compare-and-set inside the caller's one-writer
    # lock, and a move stages the new leaf and retires the old one in the same commit.
    def read_agreement(self, path: str) -> Optional[dict]:
        """The agreement at `path`, re-checked, or None — and None too when the record is not in the folder its
        status names (a leaf out of place is not an answer)."""
        rec = self._checked(path, _comp.from_record)
        if rec is None or _comp.path_of(rec) != path:
            return None
        return rec

    def agreement_state(self, resident: str) -> tuple:
        """(the resident's ACTIVE agreement or None, the compare-and-set digest of its leaf). A leaf that fails the
        walls reads as no agreement, but keeps its digest, so an approved write can replace it."""
        path = _comp.active_path(resident)
        raw = self._read(path)
        rec = self.read_agreement(path)
        if rec is not None and rec["resident"] != resident:
            rec = None
        return rec, _comp.raw_digest(raw)

    def active_agreement(self, resident: str) -> Optional[dict]:
        try:
            return self.agreement_state(resident)[0]
        except ValueError:
            return None

    def _resident_emails(self, resident: str) -> list:
        rec = self.read_resident(resident)
        return list((rec or {}).get("emails") or [])

    def proposal_standing(self, rec: dict) -> Optional[tuple]:
        """Where this proposal already stands — ("proposed" | "active" | "ended", path) — or None when it was never
        filed. An agreement id that is filed with OTHER terms is refused (ValueError): a retried propose never
        files twice, and never re-opens an agreement that was applied or ended."""
        rec = _comp.from_record(rec)
        want = _comp.digest(_comp.proposal_of(rec))
        active = self.active_agreement(rec["resident"])
        found = [("proposed", _comp.proposed_path(rec), self.read_agreement(_comp.proposed_path(rec))),
                 ("active", _comp.active_path(rec["resident"]),
                  active if active and active["agreement_id"] == rec["agreement_id"] else None),
                 ("ended", f"/{_comp.FOLDER}/ended/{rec['created_at'][:7]}/{rec['agreement_id']}.yobj", None)]
        found[2] = (found[2][0], found[2][1], self.read_agreement(found[2][1]))
        for state, path, have in found:
            if have is not None:
                if _comp.digest(_comp.proposal_of(have)) != want:
                    raise ValueError("another proposal is filed under that agreement id")
                return state, path
            if state != "active" and self._read(path) is not None:
                raise ValueError("another record is filed under that agreement id")
        return None

    def file_proposal(self, rec: dict) -> str:
        """File a PROPOSED agreement at its own path — once (a retry, in any state since, stages nothing). Its
        contract must already be filed in the resident's own contracts folder and name the resident among its
        parties."""
        rec = _comp.from_record(rec)
        if rec["status"] != "proposed":
            raise ValueError("file_proposal takes a proposed agreement")
        standing = self.proposal_standing(rec)
        if standing is not None:
            return standing[1]
        contract, _ = self.contract_state(rec["contract"])
        why = _comp.contract_names(contract, rec["resident"], self._resident_emails(rec["resident"]))
        if why:
            raise ValueError(why)
        return self._file(rec, _comp.proposed_path(rec))

    def contract_state(self, path: str) -> tuple:
        """(the contract record at `path` or None, its leaf's compare-and-set digest)."""
        raw = self._read(_comp.check_contract_path(path))
        try:
            obj = json.loads(raw) if raw is not None else None
        except (ValueError, RecursionError):
            obj = None
        return (obj if isinstance(obj, dict) and obj.get("ytype") == _contract.CONTRACT_YTYPE else None,
                _comp.raw_digest(raw))

    def file_contract(self, rec: dict, *, path: str, if_digest: str, now: str) -> tuple:
        """File (or move) a `contract` at its own lookup path, in a resident's contracts folder — only if the stored
        leaf still has `if_digest`, and only along the contract's closed machine. A signed, countersigned or active
        contract never changes what it says: any write over one may change only `status` and `updated_at` (and
        `signed_copy`, on a move INTO signed | countersigned). While an ACTIVE agreement rests on it, every write but
        an ending must keep its content digest equal to the agreement's `contract_digest`; a move to expired |
        terminated ENDS that agreement in the same commit. The concierge never signs: this records what the
        custodian reports. Returns (path, the ended agreement or None)."""
        if not isinstance(rec, dict) or rec.get("ytype") != _contract.CONTRACT_YTYPE:
            raise ValueError("file_contract takes a contract record (content.contract.build_contract)")
        path = _comp.check_contract_path(path)
        rid = _comp.resident_of_contract(path)
        if rid is None:
            raise ValueError("a contract is filed in a resident's contracts folder (compensation.contract_folder)")
        have, current = self.contract_state(path)
        if current != if_digest:
            raise StaleAgreement(current)
        frm, to = (have or {}).get("status"), rec.get("status")
        if have is not None and frm != to and to not in _contract.TRANSITIONS.get(frm, ()):
            raise ValueError(f"a contract does not move from {frm} to {to}")
        if have is not None and frm in _comp.SIGNED_STATES:
            may = {"status", "updated_at", "ytype_version"} | (
                {"signed_copy"} if frm != to and to in ("signed", "countersigned") else set())
            changed = sorted(k for k in set(have) | set(rec) if k not in may and have.get(k) != rec.get(k))
            if changed:
                raise ValueError(f"a {frm} contract does not change what it says ({changed[:5]}); terminate it and "
                                 "file a new one")
        resting = self.active_agreement(rid)
        ended = None
        if resting is not None and resting["contract"] == path:
            if have is not None and frm != to and to in _contract.TERMINAL:
                ended = self.end_agreement(rid, if_digest=self.agreement_state(rid)[1], now=now,
                                           reason=f"the contract was {to}")
            elif _comp.contract_content_digest(rec) != resting.get("contract_digest"):
                raise ValueError("an active agreement rests on this contract: its content cannot change (only its "
                                 "status; expired or terminated ends the agreement)")
        self._file(rec, path)
        return path, ended

    def activate_agreement(self, proposal_path: str, *, proposal_digest: str, if_digest: str, set_by: dict,
                           now: str) -> tuple:
        """proposed → active, in ONE commit: the proposal leaf MOVES to the resident's active path, and the
        previous active agreement (if any) MOVES to ended/. Refused, with nothing staged: a proposal that is not
        the one approved (`proposal_digest`), an active leaf that is not `if_digest` (StaleAgreement), a contract
        that is not the resident's, or not countersigned or active. The contract's digest is pinned in the record.
        Returns (active record, the ended record or None)."""
        proposal = self.read_agreement(proposal_path)
        if proposal is None or proposal["status"] != "proposed":
            raise LookupError("no such proposal")
        if _comp.digest(proposal) != proposal_digest:
            raise ValueError("the proposal is not the one that was approved (proposal_digest)")
        rid = proposal["resident"]
        previous, current = self.agreement_state(rid)
        if current != if_digest:
            raise StaleAgreement(current)
        contract, _ = self.contract_state(proposal["contract"])
        why = _comp.contract_allows(contract, rid, self._resident_emails(rid))
        if why:
            raise ValueError(why)
        active = _comp.activate(proposal, set_by={**set_by, "proposal_digest": proposal_digest},
                                contract_digest=_comp.contract_content_digest(contract), now=now)
        ended = _comp.end(previous, now=now, reason=f"superseded by {active['agreement_id']}") if previous else None
        self._unfile(proposal_path)                         # may refuse (no delete): before anything is staged
        if ended is not None:
            self._file(ended, _comp.ended_path(ended))
        self._file(active, _comp.active_path(rid))
        return active, ended

    def end_agreement(self, resident: str, *, if_digest: str, now: str, reason: Optional[str] = None) -> dict:
        """active → ended: the leaf MOVES to ended/<YYYY-MM>/. The resident then has no agreement."""
        previous, current = self.agreement_state(resident)
        if current != if_digest:
            raise StaleAgreement(current)
        if previous is None:
            raise LookupError("no active agreement")
        ended = _comp.end(previous, now=now, reason=reason)
        self._unfile(_comp.active_path(resident))
        self._file(ended, _comp.ended_path(ended))
        return ended

    # -- charges (content.charges) --
    # /charges/<status>/<aa>/<bb>/<resident>/<YYYY-MM>/<charge_id>.yobj — the status is the folder, a move MOVES the
    # leaf; an expense's receipt bytes at /charges/receipts/<aa>/<bb>/<resident>/<YYYY-MM>/<hex>.<ext>. The resident
    # is the read key. No counters: every list and total is read from the leaves.
    def _names(self, folder: str) -> list:
        if self._children is None:
            raise RuntimeError("this directory transport cannot list a folder (no children was given)")
        return [n for n in self._children(folder) or [] if isinstance(n, str)]

    def read_charge(self, path: str) -> Optional[dict]:
        """The charge at `path`, re-checked, or None — None too when it is not in the folder its status names."""
        rec = self._checked(path, _charges.from_record)
        if rec is None or _charges.path_of(rec) != path:
            return None
        return rec

    def charge_months(self, status: str, resident: str) -> list:
        """The months a resident has charges in, in one state — read from their own subtree."""
        return sorted(m for m in self._names(_charges.resident_folder(status, resident))
                      if re.fullmatch(r"\d{4}-\d\d", m))

    def charges_of(self, resident: str, *, status: Optional[str] = None, month: Optional[str] = None) -> list:
        """A resident's charges, read from the leaves (newest month first), filtered by status and/or month."""
        rid = _comp.check_resident(resident)
        out = []
        for st in ([status] if status else _charges.STATUSES):
            months = [month] if month else self.charge_months(st, rid)
            for m in sorted(months, reverse=True):
                folder = f"{_charges.resident_folder(st, rid)}/{m}"
                for name in sorted(self._names(folder)):
                    if name.endswith(".yobj"):
                        rec = self.read_charge(f"{folder}/{name}")
                        if rec is not None and rec["resident"] == rid:
                            out.append(rec)
        return sorted(out, key=lambda c: (c["date"], c["created_at"], c["charge_id"]), reverse=True)

    def find_charge(self, resident: str, charge_id: str, *, date: Optional[str] = None) -> Optional[dict]:
        """The charge with this id, in whatever state it is now — point reads when its date is known, else a read of
        each state's months. The one-charge-per-source check."""
        if date is not None:
            for st in _charges.STATUSES:
                rec = self.read_charge(_charges.charge_path(st, date, resident, charge_id))
                if rec is not None:
                    return rec
            return None
        for st in _charges.STATUSES:
            for m in self.charge_months(st, resident):
                rec = self.read_charge(f"{_charges.resident_folder(st, resident)}/{m}/{charge_id}.yobj")
                if rec is not None:
                    return rec
        return None

    def file_charge(self, rec: dict, *, receipt: Optional[bytes] = None) -> tuple:
        """File a NEW open charge at its own path — once: when a charge with its id is already filed (in any state)
        nothing is staged and that charge is answered. An expense's receipt bytes are filed beside it, and must be
        what its record says (content id, size). Returns (the charge, whether it was filed now)."""
        rec = _charges.from_record(rec)
        if rec["status"] != "open":
            raise ValueError("a new charge is open")
        # a job charge's date is its approval's, so its id and date find it; a milestone or an expense may be
        # retried on another day, so every month is read
        have = self.find_charge(rec["resident"], rec["charge_id"],
                                date=rec["date"] if rec["source"] == "job" else None)
        if have is not None:
            return have, False
        # a leaf with this id in ANY state that today's factory no longer reads back is still that charge: never
        # file a second open one beside it (raw existence, not `from_record`)
        if self.charge_leaf_exists(rec["resident"], rec["charge_id"],
                                   date=rec["date"] if rec["source"] == "job" else None):
            raise ValueError("a record with that charge id is already filed")
        if rec["source"] == "expense":
            if self.receipt_claimed(rec["resident"], rec["ref"]) is not None:
                raise ValueError("that receipt already backs one of your expense claims")
            if receipt is None or _charges.receipt_cid(bytes(receipt)) != rec["receipt"]["cid"] \
                    or len(receipt) != rec["receipt"]["size"]:
                raise ValueError("the receipt's bytes are not the ones the charge names")
            self._write(rec["receipt"]["path"], bytes(receipt), "/ytypes/document/")
        elif receipt is not None:
            raise ValueError("only an expense carries a receipt")
        self._file(rec, _charges.path_of(rec))
        return rec, True

    def charge_leaf_exists(self, resident: str, charge_id: str, *, date: Optional[str] = None) -> bool:
        """Whether ANY leaf is filed under this charge id, in any of the four states — raw reads, whatever is in it.
        With a date, its month's four paths; without, every month of the resident in every state."""
        for st in _charges.STATUSES:
            months = [date[:7]] if date else self.charge_months(st, resident)
            for m in months:
                if self._read(f"{_charges.resident_folder(st, resident)}/{m}/{charge_id}.yobj") is not None:
                    return True
        return False

    def receipt_claimed(self, resident: str, cid: str) -> Optional[dict]:
        """The resident's NON-void expense charge this receipt (content id) already backs, or None."""
        return next((c for st in _charges.STATUSES if st != "void" for c in self.charges_of(resident, status=st)
                     if c["source"] == "expense" and c["ref"] == cid), None)

    def move_charge(self, path: str, to: str, *, at: str, void: Optional[dict] = None) -> dict:
        """Move the charge at `path` along its machine: the leaf MOVES to the new state's folder in this commit."""
        have = self.read_charge(path)
        if have is None:
            raise LookupError("no such charge")
        new = _charges.transition(have, to, at=at, void=void)
        self._unfile(path)                                   # may refuse (no delete): before anything is staged
        self._file(new, _charges.path_of(new))
        return new

    def expenses_in(self, resident: str, month: str, currency: str) -> "Decimal":
        """The sum of the resident's NON-void expense charges in `currency` dated in `month` — read from the
        leaves, never a counter."""
        from decimal import Decimal
        return sum((Decimal(c["amount"]) for st in _charges.STATUSES if st != "void"
                    for c in self.charges_of(resident, status=st, month=month)
                    if c["source"] == "expense" and c["currency"] == currency), Decimal(0))

    def _actant_at(self, path: str) -> Optional[dict]:
        """An actant leaf of THIS chain, or None — another tenant's record is not an answer."""
        rec = self._record(path)
        if not rec or rec.get("ytype") != ACTANT_YTYPE or rec.get("genesis") != self.genesis:
            return None
        return rec

    # -- actants --
    def read_actant(self, address: str) -> Optional[dict]:
        return self._actant_at(actant_path(address))

    def active_actant(self, address: str) -> Optional[dict]:
        rec = self.read_actant(address)
        return rec if rec and rec.get("status", "active") != "retired" else None

    def _index(self) -> dict:
        idx = self._record(INDEX_PATH) or {}
        return dict(idx.get("emails") or {})

    def _write_index(self, emails: dict, *, now: Optional[str] = None) -> None:
        self._file(_index_yobj(emails, now=now), INDEX_PATH)

    def register(self, record: dict, *, now: Optional[str] = None) -> str:
        """File an `actant` and refresh the email index. Refuses another chain's record, and an email
        already claimed by a DIFFERENT actant — both BEFORE anything is written. Returns the record's path."""
        if record.get("ytype") != ACTANT_YTYPE:
            raise ValueError("register takes an actant (build_actant)")
        if record.get("genesis") != self.genesis:
            raise ValueError(f"this directory is bound to genesis {self.genesis}; the record says "
                             f"{record.get('genesis')!r} — another tenant's actant is never filed here")
        for e in record.get("processing_environments") or []:
            try:                                  # the shape AND the strict folder rule the schema's pattern
                environment_shape(e)              # can only approximate — before anything is written
            except (ValueError, TypeError) as err:
                raise YObjValidationError(f"actant: {err}") from None
        record = dict(record)
        record["emails"] = _emails(record.get("emails") or [])
        if record.get("emails_pending"):
            record["emails_pending"] = [m for m in _emails(record["emails_pending"]) if m not in record["emails"]]
        mine = actant_path(record["address"])
        index = self._index()
        for m in record["emails"]:
            other = index.get(m)
            if other and other != mine:
                raise ValueError(f"{m} is already claimed by {other}")
        emails = {m: p for m, p in index.items() if p != mine}      # drop the actant's old emails
        if record.get("status", "active") != "retired":
            for m in record["emails"]:
                emails[m] = mine
        self._file(record, mine)
        self._write_index(emails, now=now)
        return mine

    def lookup(self, email: str) -> Optional[dict]:
        """The registered, ACTIVE actant of this chain behind an email, or None — and None is final: an
        unknown sender is not looked for anywhere else, and nothing is written about them."""
        key = normalize_email(email)
        path = (self._record(INDEX_PATH) or {}).get("emails", {}).get(key)
        if not path or address_of_path(path) is None:
            return None
        rec = self._actant_at(path)
        if not rec or rec.get("status") == "retired":
            return None
        if key not in (rec.get("emails") or []):
            return None            # a stale index row never vouches for a record that no longer lists the mail
        return rec

    def rebuild_index(self, records: Iterable[dict], *, now: Optional[str] = None) -> dict:
        """Recompute `/actants/index.yobj` from the records the caller enumerated (a folder listing is the
        transport's job). Refuses a record from another genesis."""
        recs = list(records)
        for r in recs:
            if r.get("genesis") != self.genesis:
                raise ValueError(f"record {r.get('address')} belongs to genesis {r.get('genesis')!r}")
        index = build_email_index(recs, now=now)
        self._file(index, INDEX_PATH)
        return index

    def indexed_addresses(self) -> list[str]:
        """Every address the current index points at — what `rebuild_index` must not forget."""
        return sorted({a for a in (address_of_path(p) for p in self._index().values()) if a})

    # -- memory --
    def read_profile(self, address: str) -> Optional[dict]:
        return self._record(profile_path(address))

    def read_memory(self, address: str, *, subjects: Iterable[str] = (), skills: Iterable[str] = ()) -> dict:
        """The profile plus the NAMED subject notes and skills, read by the paths the profile's indexes
        give — never a folder walk. Unknown names are reported, not invented."""
        profile = self.read_profile(address)
        out: dict = {"address": address, "profile": profile, "subjects": {}, "skills": {}, "missing": []}
        idx_s = {e["slug"]: e["path"] for e in (profile or {}).get("subjects") or []}
        idx_k = {e["slug"]: e["path"] for e in (profile or {}).get("skills") or []}
        for slug in subjects:
            path = idx_s.get(slug)
            raw = self._read(path) if path else None
            if raw is None:
                out["missing"].append(f"subject:{slug}")
            else:
                out["subjects"][slug] = raw.decode("utf-8")
        for name in skills:
            path = idx_k.get(name)
            raw = self._read(path) if path else None
            if raw is None:
                out["missing"].append(f"skill:{name}")
            else:
                out["skills"][name] = raw.decode("utf-8")
        return out

    def _require_active(self, address: str) -> dict:
        rec = self.active_actant(address)
        if rec is None:
            raise ValueError(f"{address} is not a registered, active actant here; nothing is written")
        return rec

    def note(self, note: dict, *, now: str) -> tuple[str, str]:
        """File a `memory_note` at ITS path (never a caller-supplied one) and fold it into the profile. ONLY
        for a registered, active actant — a note about a stranger is refused (nothing about an unknown
        sender is written on chain). Re-filing the same mail counts it once."""
        if note.get("ytype") != MEMORY_NOTE_YTYPE:
            raise ValueError("note takes a memory_note (build_memory_note)")
        actant = self._require_active(note["address"])
        if note.get("environment") and note["environment"] not in {
                e["project_id"] for e in actant.get("processing_environments") or []}:
            raise ValueError(f"{note['environment']!r} is not one of {note['address']}'s processing environments")
        npath = note_path(note["address"], note["received_at"], note["email_uuid"])
        previous = self._record(npath)
        self._file(note, npath)
        profile = fold_note_into_memory(self.read_profile(note["address"]), note, now=now,
                                        previous_status=(previous or {}).get("status"))
        ppath = self._file(profile, profile_path(note["address"]))
        return npath, ppath

    def update_profile(self, address: str, *, now: str, summary: Optional[str] = None,
                       preferences: Optional[dict] = None) -> str:
        """The agent's prose about the actant. Requires a registered, active actant."""
        self._require_active(address)
        base = self.read_profile(address) or build_actant_memory(address, updated_at=now)
        prof = build_actant_memory(
            address, updated_at=now, summary=summary if summary is not None else base.get("summary"),
            preferences=preferences if preferences is not None else base.get("preferences"),
            environments_seen=base.get("environments_seen") or [], last_seen=base.get("last_seen"),
            mails_processed=base.get("mails_processed") or 0, open_threads=base.get("open_threads") or [],
            subjects=base.get("subjects") or [], skills=base.get("skills") or [], context=base.get("context"))
        return self._file(prof, profile_path(address))

    def set_context(self, address: str, project_id: str, *, set_at: str, set_by: str, now: str) -> dict:
        """Make `project_id` the actant's CURRENT context — the concierge service's act, from a switch mail they read and
        verified themselves. Refuses a project that is not one of the actant's environments. An OLDER switch never
        replaces a newer one: it is answered `{changed: False}` with the context that stands."""
        rec = self._require_active(address)
        if project_id not in {e.get("project_id") for e in rec.get("processing_environments") or []}:
            raise ValueError(f"{project_id!r} is not one of {address}'s processing environments")
        ctx = build_context(project_id, set_at, set_by)
        base = self.read_profile(address) or build_actant_memory(address, updated_at=now)
        have = base.get("context")
        if not _newer(ctx, have):
            return {"changed": False, "context": have, "profile": profile_path(address)}
        prof = build_actant_memory(
            address, updated_at=now, summary=base.get("summary"), preferences=base.get("preferences"),
            environments_seen=base.get("environments_seen") or [], last_seen=base.get("last_seen"),
            mails_processed=base.get("mails_processed") or 0, open_threads=base.get("open_threads") or [],
            subjects=base.get("subjects") or [], skills=base.get("skills") or [], context=ctx)
        return {"changed": True, "context": ctx, "profile": self._file(prof, profile_path(address))}

    def write_subject(self, address: str, slug: str, text: str, *, one_liner: str, now: str) -> str:
        """A deeper subject note (markdown) + its index row in the profile."""
        return self._write_indexed(address, "subjects", slug, subject_path(address, slug), text,
                                   one_liner=one_liner, now=now)

    def write_skill(self, address: str, name: str, text: str, *, one_liner: str, now: str) -> str:
        """A per-actant SKILL.md + its index row in the profile."""
        return self._write_indexed(address, "skills", name, skill_path(address, name), text,
                                   one_liner=one_liner, now=now)

    def _write_indexed(self, address: str, kind: str, slug: str, path: str, text: str, *,
                       one_liner: str, now: str) -> str:
        self._require_active(address)
        if not one_liner:
            raise ValueError("one_liner is required — it is what the agent reads to decide whether to load this")
        self._write(path, text.encode("utf-8"), "/ytypes/document/")
        base = self.read_profile(address) or build_actant_memory(address, updated_at=now)
        rows = [e for e in base.get(kind) or [] if e.get("slug") != slug]
        rows.append({"slug": slug, "one_liner": one_liner, "path": path, "updated_at": now})
        rows.sort(key=lambda e: e["slug"])
        prof = build_actant_memory(
            address, updated_at=now, summary=base.get("summary"), preferences=base.get("preferences"),
            environments_seen=base.get("environments_seen") or [], last_seen=base.get("last_seen"),
            mails_processed=base.get("mails_processed") or 0, open_threads=base.get("open_threads") or [],
            subjects=rows if kind == "subjects" else base.get("subjects") or [],
            skills=rows if kind == "skills" else base.get("skills") or [], context=base.get("context"))
        self._file(prof, profile_path(address))
        return path
