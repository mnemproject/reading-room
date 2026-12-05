"""Project mode — file a book's north_star / milestone / skill yObjs into its tree, and read the
project state back.

Every book is a project run toward a north star. mnem-archivist stores
everything in the book's content-addressed tree (not a DB): the north star at
`/project/north_star.yobj`, milestones under `/project/milestones/`, skills in the reserved
`/skills/` namespace. Each is a schema-valid yObj (built + validated via the factory/gate), sealed
+ cascaded like any leaf.

The mode state machine (forming → active → complete → preserved) is PURE here. Persisting the
*current* mode is a book-level fact that belongs in the channel's custodian metadata — deferred;
this module persists the project's content (the yObjs), and derives
"is this book a project?" from the presence of a north star in the tree.
"""
from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid5

from .book_local_types import define_local_type, book_local_resolver, local_type_path
from .inspect import read_record
from .milestone import build_milestone
from .navigate import NotInTree
from .north_star import build_north_star
from .schema import validate_yobj
from .skill import build_skill

NORTH_STAR_PATH = "/project/north_star.yobj"
MILESTONES_PREFIX = "/project/milestones/"
SKILLS_PREFIX = "/skills/"

# PM6 (tree-content): the current mode + north-star pointer are a book-level fact persisted as a
# book-local yObj in the tree — no chain interaction beyond the root_kuri anchoring that already
# happens on every commit. (The architecturally-pure home is the channel's custodian metadata; that
# is an existing-extrinsic chain write, deferred to an attended slice.) This DOGFOODS the book-local
# type scoping: `project_state` is defined per-book in /.ytypes/, not in the global schema.
PROJECT_STATE_PATH = "/project/state.yobj"
PROJECT_STATE_YTYPE = "/ytypes/project_state/"
_PROJECT_STATE_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "project_state", "label": "Project State",
    "description": "Book-local: the book's current project mode + north-star pointer.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"mode": {"type": "string"}, "north_star_path": {"type": "string"}},
               "required": ["mode"]},
}
_PROJECT_STATE_UUID_NAMESPACE = UUID("4f3e2d1c-0b9a-4807-8615-243342414f50")

# --- mode state machine (pure; persistence via custodian metadata is deferred) -------

MODE_FORMING = "forming"
MODE_ACTIVE = "active"
MODE_COMPLETE = "complete"
MODE_PRESERVED = "preserved"
PROJECT_MODES = (MODE_FORMING, MODE_ACTIVE, MODE_COMPLETE, MODE_PRESERVED)

_TRANSITIONS: dict[str, set] = {
    MODE_FORMING: {MODE_ACTIVE},
    MODE_ACTIVE: {MODE_COMPLETE, MODE_PRESERVED},  # active->preserved: perpetual harvest / direct preserve
    MODE_COMPLETE: {MODE_PRESERVED},
    MODE_PRESERVED: set(),  # terminal
}


def can_transition(from_mode, to_mode: str) -> bool:
    return to_mode in PROJECT_MODES and to_mode in _TRANSITIONS.get(from_mode or MODE_FORMING, set())


# --- tree storage of the project yObjs -----------------------------------------------


def _file_yobj(book: Any, path: str, yobj: dict, *, key: bytes, signer: Any, load=None) -> str:
    """Validate (base ⊕ type) then seal + file the yObj at `path`, tagged with its ytype. `load` lets a
    book-local type resolve (e.g. project_state). Returns the leaf kuri."""
    validate_yobj(yobj, require_schema=True, load=load)
    return book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=yobj["ytype"])


def _ensure_project_state_type(book: Any, *, key: bytes, signer: Any) -> None:
    """Define the book-local `project_state` type once (idempotent)."""
    try:
        book.resolve(local_type_path("project_state"))
    except NotInTree:
        define_local_type(book, _PROJECT_STATE_TYPE_DOC, key=key, signer=signer)


def _write_mode(book: Any, mode: str, *, key: bytes, signer: Any) -> None:
    state = {
        "ytype": PROJECT_STATE_YTYPE, "ytype_label": "Project State",
        "name": "project-state", "label": "Project state", "description": f"project mode: {mode}",
        "uuid": str(uuid5(_PROJECT_STATE_UUID_NAMESPACE, f"project_state:{getattr(book, 'book_uuid', 'book')}")),
        "graph": [], "mode": mode, "north_star_path": NORTH_STAR_PATH,
    }
    _file_yobj(book, PROJECT_STATE_PATH, state, key=key, signer=signer, load=book_local_resolver(book, key=key))


def _read_mode(book: Any, *, key: bytes):
    try:
        return read_record(book, PROJECT_STATE_PATH, key=key).get("mode")
    except NotInTree:
        return None


def start_project(book: Any, *, outcome: str, key: bytes, signer: Any, **north_star_kwargs) -> dict:
    """Put a book into project mode (forming): file its north_star yObj + persist the mode. Returns the
    project state."""
    ns = build_north_star(outcome=outcome, **north_star_kwargs)
    _file_yobj(book, NORTH_STAR_PATH, ns, key=key, signer=signer)
    _ensure_project_state_type(book, key=key, signer=signer)
    _write_mode(book, MODE_FORMING, key=key, signer=signer)
    return get_project(book, key=key)


def set_project_mode(book: Any, mode: str, *, key: bytes, signer: Any) -> dict:
    """Advance the book's mode (guarded by the state machine), persisted to the tree."""
    current = _read_mode(book, key=key)
    if current is None:
        raise ValueError("book is not in project mode; call start_project first")
    if mode == current:
        return get_project(book, key=key)
    if not can_transition(current, mode):
        raise ValueError(f"illegal project-mode transition {current} -> {mode}")
    _write_mode(book, mode, key=key, signer=signer)
    return get_project(book, key=key)


def add_milestone(book: Any, *, target: str, key: bytes, signer: Any, **milestone_kwargs) -> dict:
    m = build_milestone(target=target, **milestone_kwargs)
    _file_yobj(book, f"{MILESTONES_PREFIX}{m['name']}.yobj", m, key=key, signer=signer)
    return m


def install_skill(book: Any, *, name: str, entrypoint: str, key: bytes, signer: Any, **skill_kwargs) -> dict:
    s = build_skill(name=name, entrypoint=entrypoint, **skill_kwargs)
    _file_yobj(book, f"{SKILLS_PREFIX}{s['name']}.yobj", s, key=key, signer=signer)
    return s


def get_project(book: Any, *, key: bytes) -> dict:
    """The book's project state read from the tree: north star, milestones (ordered by sequence then
    name), and installed skills. `in_project_mode` is True iff a north star is present."""
    try:
        north_star = read_record(book, NORTH_STAR_PATH, key=key)
    except NotInTree:
        north_star = None
    milestones: list = []
    skills: list = []
    # Decode ONLY the project/skill namespaces — a book may hold raw (non-yObj) leaves elsewhere,
    # so we filter paths first and read_record only what we know is a yObj.
    for path, _kuri in book.walk():
        if path.startswith(MILESTONES_PREFIX):
            milestones.append(read_record(book, path, key=key))
        elif path.startswith(SKILLS_PREFIX):
            skills.append(read_record(book, path, key=key))
    milestones.sort(key=lambda m: (m.get("sequence") if m.get("sequence") is not None else 1_000_000,
                                   m.get("name") or ""))
    skills.sort(key=lambda s: s.get("name") or "")
    mode = _read_mode(book, key=key)
    if mode is None and north_star is not None:
        mode = MODE_FORMING  # north star present but pre-PM6 state (or mid-create) — read as forming
    return {
        "in_project_mode": north_star is not None,
        "mode": mode,
        "north_star": north_star,
        "milestones": milestones,
        "skills": skills,
    }
