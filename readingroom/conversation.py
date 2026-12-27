"""Conversation records: one window of a person-and-agent conversation, kept in the operator's PRINCIPAL book.

The room works with any chain and any channel, so a conversation is kept by the operator of EACH chain it did
room work on (`worked_on`: an agent action whose target is a metarium:// URI into that chain's books), in that
operator's principal book. Several chains: one record per chain (`split`), none naming another. No chain this
room holds: not saved.
The whole conversation is kept as ONE room-wide draft (`ConversationService.keep`) and routed on save
(`ConversationService.save`), which stages each chain's record through the per-archive path below.

The yType is `conversation` (yettagam YIP-0033), shipped here as a book-local type (`types/conversation.ytype`) and
filed into the principal book's `/.ytypes/` the way the bookmark types are. One record covers one WINDOW: the
exchanges between two commits. The agent composes it while the conversation happens, and the person never has to.

Since 1.1.0 a record also carries what its window used: `usage` for the window and `exchanges[].usage` per exchange,
by agent and model, with the cost at save. They are MEASURED from the agent's own session transcript by
`readingroom/usage.py` (`ops/converse.py draft` fills them in), checked here so the window is the sum of its exchanges,
and recomputed for each chain's record when a conversation is split.

    a DRAFT lives on this machine        <identity workspace>/conversations/drafts/<name>.json
                                         rewritten after every exchange, checked by the gate each time, never sealed
    "save" / "archive it" / "push"       the draft is STAGED once at its path in the principal book, shown to the
                                         person, and pushed on their word: one leaf, one commit

Why the draft is not staged per exchange: kilai's `stage` writes the sealed bytes through to origin storage before
any anchor, so restaging after every exchange would leave one orphaned blob per exchange. A local draft costs
nothing, and the gate still checks it every time.

The path is date-sharded: `/conversations/<YYYY>/<MM>/<DD>/<HHMM>-<slug>.yobj` (`propose_path`). Show it to the
person and get their yes before the first save.

Sub-sessions nest under the session that started them: `<parent without .yobj>/sessions/<HHMM>-<slug>.yobj`
(`propose_path(..., parent=)`), as deep as sessions start sessions. Each session still keeps and saves its OWN
record, on its own schedule: the parent only hands its path to the sub-session (in its brief), and the sub-session's
record carries a `part:isPartOf` edge to it. Nothing waits on the other, so either may be saved first.

Edges are the base `graph[]` triples, from the closed vocabulary (`content.predicates.CLOSED_PREDICATES`), written
when the record is written. A target in this book is a lookup path. A target elsewhere is a `metarium://` URI,
`metarium://<genesis>/<channel>/<path>[?l=<label>][#<kuri>]`, which names it by chain coordinates. A target that is
not a yObj (a pull request, a page) is its https URL.

This module is the ONE factory and the ONE gate for conversation records.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, unquote

from . import termout

TYPES_DIR = Path(__file__).resolve().parent / "types"
TYPE_NAME = "conversation"
YTYPE = "/ytypes/conversation/"
YTYPE_LABEL = "Conversation"

# -- terminal output kept beside a record (docs/terminal-output-build-plan.md §3, T4)
#: An action's outcome may END with one `[output oN]`: the id the room gave an uploaded output. After the split the
#: room rewrites it to the output's file name in that chain's record, `[output <n>-<i>.cast]`.
OUTPUT_TAG = re.compile(r"\[output (o[1-9][0-9]{0,5})\]\s*$")
_ANY_OUTPUT_TAG = re.compile(r"\[output [^\]]{0,64}\]")
_OUTPUT_ID = re.compile(r"o[1-9][0-9]{0,5}")
OUTPUT_YTYPE = "/ytypes/document/"
ROOT = "/conversations"

# every pattern is used with `fullmatch`, and digits are spelt [0-9]: Python's `$` also matches before a trailing
# newline and `\d` matches other scripts' digits, and either would let a path or a genesis through that is not one
_GENESIS_RE = re.compile(r"0x[0-9a-f]{64}")
_KURI_RE = re.compile(r"blake3://[0-9a-f]{64}")
_CHANNEL_RE = re.compile(r"0|[1-9][0-9]{0,8}")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SEG = r"[0-9]{4}-[a-z0-9][a-z0-9-]{0,63}"
_PATH_RE = re.compile(rf"/conversations/[0-9]{{4}}/[0-9]{{2}}/[0-9]{{2}}/{_SEG}(?:/sessions/{_SEG}){{0,8}}\.yobj")
SUB = "sessions"            # the folder a session's sub-sessions are kept in, beside its own record
SCHEME = "metarium://"
_lock = __import__("threading").Lock()     # the drafts folder: one writer at a time


class ConversationError(ValueError):
    """A conversation record, edge, path or URI that cannot be made or does not pass. The message names it."""


# ------------------------------------------------------------------ the type
def type_doc() -> dict:
    return json.loads((TYPES_DIR / f"{TYPE_NAME}.ytype").read_text(encoding="utf-8"))


def _version(d: Optional[dict]) -> tuple:
    raw = str((d or {}).get("$version") or "0.0.0")
    if not re.fullmatch(r"\d+\.\d+\.\d+", raw):
        raise ConversationError(f"type version {raw!r} is not MAJOR.MINOR.PATCH; refusing to compare it")
    return tuple(int(x) for x in raw.split("."))


def local_loader() -> Callable[[str], Optional[dict]]:
    """A schema loader that knows the shipped conversation type and falls back to the yettagam bundle."""
    from content import schema as S
    doc = type_doc()

    def load(name: str):
        short = str(name).strip("/").split("/")[-1]
        return doc if short == TYPE_NAME else S._load(name)
    return load


# ------------------------------------------------------------------ metarium:// URIs
# A record's graph[] targets and actions stay metarium:// (the chain-checked identity: it is how the room keeps
# each chain's exchanges in that chain's record). Its PERMALINK, https://<name>.local/<channel>/<path>, comes from
# readingroom/permalink.py and is reported beside it, never written into the record in its place.
def _permalink(archive: str, channel: int, path: str) -> Optional[str]:
    from .permalink import PermalinkError, permalink_for
    try:
        return permalink_for(archive, channel, path)
    except PermalinkError:
        return None


def format_uri(genesis: str, channel: int, path: str, *, kuri: Optional[str] = None,
               label: Optional[str] = None) -> str:
    """`metarium://<genesis>/<channel>/<path>[?l=<label>][#<kuri>]`. The query comes before the fragment (RFC 3986).
    The path keeps its `/`; anything else outside the unreserved set is percent-encoded."""
    parts = {"genesis": genesis, "channel": channel, "path": path, "kuri": kuri, "label": label}
    check_parts(parts)
    out = f"{SCHEME}{genesis}/{int(channel)}/{quote(path.lstrip('/'), safe='/-._~')}"
    if label:
        out += "?l=" + quote(label, safe="")
    if kuri:
        out += "#" + kuri
    return out


def parse_uri(uri: str) -> dict:
    """The parts of a `metarium://` URI: {genesis, channel, path, kuri, label}. Raises naming what is wrong."""
    if not isinstance(uri, str) or not uri.startswith(SCHEME):
        raise ConversationError(f"{uri!r} is not a metarium:// URI")
    rest = uri[len(SCHEME):]
    rest, _, kuri = rest.partition("#")
    rest, _, query = rest.partition("?")
    bits = rest.split("/", 2)
    if len(bits) < 3 or not bits[2]:
        raise ConversationError(f"{uri!r}: expected metarium://<genesis>/<channel>/<path>")
    label = None
    for kv in filter(None, query.split("&")):
        k, _, v = kv.partition("=")
        if k == "l":
            label = unquote(v)
    parts = {"genesis": bits[0], "channel": parse_channel(bits[1]), "path": "/" + unquote(bits[2]),
             "kuri": kuri or None, "label": label}
    check_parts(parts)
    return parts


def parse_channel(raw: str) -> int:
    if not isinstance(raw, str) or not _CHANNEL_RE.fullmatch(raw):
        raise ConversationError(f"the channel must be a whole number, not {raw!r}")
    return int(raw)


def _clean_path(path: str) -> bool:
    """An absolute book path with no empty, `.` or `..` segment (a trailing `/` for a folder is allowed) and no
    control characters. One spelling per path, so a self-edge cannot hide behind `//` or `/./`."""
    if not isinstance(path, str) or not path.startswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    segs = path[1:].split("/")
    if segs and segs[-1] == "":
        segs = segs[:-1]
    return bool(segs) and all(s not in ("", ".", "..") for s in segs)


def check_parts(p: dict) -> None:
    if not isinstance(p.get("genesis"), str) or not _GENESIS_RE.fullmatch(p["genesis"]):
        raise ConversationError(f"genesis {p.get('genesis')!r} is not 0x + 64 lowercase hex")
    if not isinstance(p["channel"], int) or isinstance(p["channel"], bool) or p["channel"] < 0:
        raise ConversationError(f"channel {p['channel']!r} is not a whole number")
    if not _clean_path(str(p["path"] or "")):
        raise ConversationError(f"path {p['path']!r} is empty, has an empty, `.` or `..` segment, or a control "
                                "character")
    if p.get("kuri") and not (isinstance(p["kuri"], str) and _KURI_RE.fullmatch(p["kuri"])):
        raise ConversationError(f"kuri {p['kuri']!r} is not blake3://<64 hex>")


# ------------------------------------------------------------------ paths
def slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", (text or "").lower()).strip("-")[:48].strip("-")
    return slug or "conversation"


def propose_path(at: datetime, title: str, parent: Optional[str] = None) -> str:
    """`/conversations/<YYYY>/<MM>/<DD>/<HHMM>-<slug>.yobj`, in UTC. With `parent` (the conversation path of the
    session that started this one), a sub-session: `<parent without .yobj>/sessions/<HHMM>-<slug>.yobj`, so the
    date shard is the parent's. A PROPOSAL: show it to the person first."""
    at = at.astimezone(timezone.utc) if at.tzinfo else at.replace(tzinfo=timezone.utc)
    if parent:
        return check_path(f"{check_path(parent)[:-len('.yobj')]}/{SUB}/{at:%H%M}-{slugify(title)}.yobj")
    return f"{ROOT}/{at:%Y/%m/%d}/{at:%H%M}-{slugify(title)}.yobj"


def parent_of(path: str) -> Optional[str]:
    """The conversation path of the session that started this one, or None for a top-level session."""
    check_path(path)
    head, sep, _ = path.rpartition(f"/{SUB}/")
    return f"{head}.yobj" if sep else None


def check_path(path: str) -> str:
    if not isinstance(path, str) or not _PATH_RE.fullmatch(path):
        raise ConversationError(f"{path!r} is not a conversation path — expected "
                                f"{ROOT}/<YYYY>/<MM>/<DD>/<HHMM>-<slug>.yobj, or a sub-session under one at "
                                f"…/<HHMM>-<slug>/{SUB}/<HHMM>-<slug>.yobj (propose_path makes one)")
    return path


# ------------------------------------------------------------------ edges
def _closed_predicates() -> frozenset:
    from content.predicates import CLOSED_PREDICATES
    return CLOSED_PREDICATES


def _target_kind(target: str) -> str:
    """L1 (docs/metarium-links-plan.md, readingroom/links.py): a path in this book, a metarium:// URI, or an outside
    https page. A room URL, a `.local` permalink and a path that starts with a book's uuid are refused, saying why."""
    from .links import BOOK, EXTERNAL, LinkError, classify
    try:
        kind = classify(target).kind
    except LinkError as e:
        raise ConversationError(f"edge target: {e}") from None
    return {BOOK: "path", EXTERNAL: "https"}.get(kind, "metarium")


def _same_target(a: str, b: str, *, here: Optional[dict]) -> bool:
    """Does edge target `a` name the record at `b` (a path in this book)? `here` = {genesis, channel} of this book."""
    from content.cascade import normalize_path
    if a.startswith(SCHEME):
        if not here:
            return False
        p = parse_uri(a)
        return (p["genesis"] == here.get("genesis") and p["channel"] == here.get("channel")
                and normalize_path(p["path"]) == normalize_path(b))
    if a.startswith("/"):
        return normalize_path(a) == normalize_path(b)
    return False


def edge(predicate: str, ytype: str, ytype_label: str, yobj: str, yobj_label: str, *,
         source: str, here: Optional[dict] = None) -> dict:
    """THE one edge builder. All five fields; the predicate in the closed vocabulary; no self-edge (`source` is the
    record's own path, `here` its book's {genesis, channel}, so a metarium:// URI naming itself is caught too)."""
    fields = {"predicate": predicate, "ytype": ytype, "ytype_label": ytype_label, "yobj": yobj,
              "yobj_label": yobj_label}
    missing = [k for k, v in fields.items() if not isinstance(v, str) or not v.strip()]
    if missing:
        raise ConversationError(f"an edge needs all five fields; missing or empty: {missing}")
    if predicate not in _closed_predicates():
        raise ConversationError(f"{predicate!r} is not in the vocabulary, and the vocabulary is closed — widening "
                                "it is a YIP, not a keyword argument (content.predicates.CLOSED_PREDICATES)")
    _target_kind(yobj)
    if not ytype.startswith("/ytypes/"):
        raise ConversationError(f"edge ytype {ytype!r} is not a /ytypes/<name>/ path")
    if source and _same_target(yobj, source, here=here):
        raise ConversationError(f"an edge from {source} points at itself — a self-edge is permanent once sealed "
                                "and makes a backlink walk cycle")
    return fields


# ------------------------------------------------------------------ the factory + the gate
def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(value, where: str, errs: list) -> Optional[datetime]:
    """An RFC 3339 instant WITH its zone, parsed; a problem goes into `errs` and gives None."""
    if not isinstance(value, str) or not value:
        errs.append(f"{where} is missing")
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        errs.append(f"{where} {value!r} is not an RFC 3339 date-time")
        return None
    if t.tzinfo is None or "T" not in value.upper():
        errs.append(f"{where} {value!r} needs a date, a time and a zone (Z or ±hh:mm)")
        return None
    return t


def build(record: dict, *, path: str) -> dict:
    """Fill what the agent should never have to spell: the base type fields and a uuid (kept if present). The
    agent's composition (summary, window, exchanges, components, edges) is taken as given and then checked."""
    if not isinstance(record, dict):
        raise ConversationError("a conversation record is a JSON object")
    doc = type_doc()
    out = dict(record)
    out.update(ytype=YTYPE, ytype_label=YTYPE_LABEL, ytype_version=doc["$version"],
               ytype_uri=f"https://yettagam.net/ytypes/{TYPE_NAME}/{doc['$version']}/{TYPE_NAME}.ytype")
    out.setdefault("uuid", str(_uuid.uuid4()))
    out.setdefault("name", Path(path).name[:-len(".yobj")])
    out.setdefault("graph", [])
    out.setdefault("status", "draft")
    return out


def check(record: dict, *, path: str, here: Optional[dict] = None) -> dict:
    """Validate strictly against the book-local type, then what no JSON Schema says: exchanges numbered 1..n in
    order, components citing exchanges that exist, every edge through `edge()`, the path a conversation path.
    Returns the record; raises ConversationError naming every problem."""
    from content import schema as S
    check_path(path)
    if record.get("ytype") != YTYPE:
        raise ConversationError(f"ytype must be {YTYPE}, not {record.get('ytype')!r} (build() sets it)")
    try:
        S.validate_yobj_strict(record, load=local_loader())
    except Exception as e:  # noqa: BLE001 — the archivist's own message, passed on verbatim
        raise ConversationError(str(e)) from None
    errs: list[str] = []
    ns = [x.get("n") for x in record["exchanges"]]
    if ns != list(range(1, len(ns) + 1)):
        errs.append(f"exchanges must be numbered 1..{len(ns)} in order, not {ns}")
    for i, x in enumerate(record["exchanges"]):
        if not str((x.get("person") or {}).get("text") or "").strip():
            errs.append(f"exchanges[{i}]: the person's words are empty — they are kept verbatim, never left out")
    have = set(ns)
    for comp in ("decisions", "plans", "artifacts", "questions_open", "follow_ups"):
        for j, c in enumerate(record.get(comp) or []):
            if c.get("exchange") is not None and c["exchange"] not in have:
                errs.append(f"{comp}[{j}] cites exchange {c['exchange']}, which this record does not hold")
            if c.get("target"):
                try:
                    _target_kind(c["target"])
                except ConversationError as e:
                    errs.append(f"{comp}[{j}]: {e}")
    ids = [c.get("id") for comp in ("decisions", "plans", "artifacts", "questions_open", "follow_ups")
           for c in record.get(comp) or [] if c.get("id")]
    if len(ids) != len(set(ids)):
        errs.append(f"component ids repeat: {sorted({i for i in ids if ids.count(i) > 1})}")
    seen = set()
    for k, e in enumerate(record.get("graph") or []):
        try:
            edge(e.get("predicate"), e.get("ytype"), e.get("ytype_label"), e.get("yobj"), e.get("yobj_label"),
                 source=path, here=here)
        except ConversationError as err:
            errs.append(f"graph[{k}]: {err}")
        key = (e.get("predicate"), e.get("yobj"))
        if key in seen:
            errs.append(f"graph[{k}]: the same edge twice ({key[0]} → {key[1]})")
        seen.add(key)
    # `format: date-time` is not enforced by the schema gate, and ISO strings with offsets do not sort as text:
    # parse every timestamp, require its zone, and compare the instants
    w = record["window"]
    opened = _ts(w.get("opened_at"), "window.opened_at", errs)
    closed = _ts(w.get("closed_at"), "window.closed_at", errs) if w.get("closed_at") is not None else None
    if opened and closed and closed < opened:
        errs.append("window.closed_at is before window.opened_at")
    from . import usage as U
    errs.extend(U.problems(record))
    for i, x in enumerate(record["exchanges"]):
        _ts(x.get("at"), f"exchanges[{i}].at", errs)
        for j, a in enumerate(((x.get("agent") or {}).get("actions") or [])):
            if a.get("at") is not None:
                _ts(a.get("at"), f"exchanges[{i}].agent.actions[{j}].at", errs)
    if errs:
        raise ConversationError("; ".join(errs))
    return record


# ------------------------------------------------------------------ which chains a conversation worked on
_COMPONENTS = ("decisions", "plans", "artifacts", "questions_open", "follow_ups")
# The action kinds that are ROOM work on a book. Talk (message, decision), work elsewhere (pr, artifact, command)
# and an action whose outcome says it did not happen never make a conversation one that worked on a chain.
ROOM_KINDS = frozenset({"read", "browse", "upload", "stage", "push", "request", "resolve", "edit"})
_DID_NOT_HAPPEN = re.compile(r"\b(refused|refusal|failed|failure|error|denied|rejected|not (done|pushed|staged))\b",
                             re.I)
_NEGATED_BY = ("no", "not", "without", "never", "zero", "0")


def _did_not_happen(outcome: str) -> bool:
    """A failure word anywhere in the outcome, unless the word right before it negates it ("no error", "not
    refused", "without failure"): "push refused: relay 413" did not happen, "pushed, no error" did."""
    for m in _DID_NOT_HAPPEN.finditer(outcome):
        if m.group(0).lower().startswith("not "):
            return True
        # negated only by a negator RIGHT before it, whitespace only: "no error" is, "no, refused" is not
        if not re.search(r"\b(" + "|".join(_NEGATED_BY) + r")\s+$", outcome[:m.start()], re.I):
            return True
    return False


def _counts(action: dict) -> bool:
    return (isinstance(action, dict) and action.get("kind") in ROOM_KINDS
            and not _did_not_happen(str(action.get("outcome") or "")))


def _chain_of(target) -> Optional[tuple]:
    """(genesis, channel) when a target names something in a book on a chain, else None. The conversation lane
    itself (a path under /conversations/) is not work on a chain: saving a record must never be the reason it is
    worth saving."""
    if not isinstance(target, str) or not target.startswith(SCHEME):
        return None
    p = parse_uri(target)
    if p["path"] == ROOT or p["path"].startswith(ROOT + "/"):
        return None
    return p["genesis"], p["channel"]


def _genesis_of(target) -> Optional[str]:
    """The chain any metarium:// target names, the conversation lane included (used to keep one chain's
    coordinates out of another chain's record)."""
    if isinstance(target, str) and target.startswith(SCHEME):
        try:
            return parse_uri(target)["genesis"]
        except ConversationError:
            return None
    return None


def output_tags(record: dict) -> dict:
    """{output id: (exchange n, action position 1-based)} for every `[output oN]` tag in the record's action
    outcomes. Refuses, naming the action: more than one tag on an action, a tag that is not at the END of its
    outcome, or one id on two actions (two files would land at one path and one would be lost)."""
    seen: dict = {}
    for x in record.get("exchanges") or []:
        if not isinstance(x, dict):
            continue
        acts = (x.get("agent") or {}).get("actions") if isinstance(x.get("agent"), dict) else None
        for i, a in enumerate(acts or [], 1):
            out = a.get("outcome") if isinstance(a, dict) else None
            if not isinstance(out, str) or not _ANY_OUTPUT_TAG.search(out):
                continue
            m = OUTPUT_TAG.search(out)
            if len(_ANY_OUTPUT_TAG.findall(out)) > 1 or not m:
                raise ConversationError(f"exchange {x.get('n')} action {i}: an output is tied to its action by ONE "
                                        "`[output oN]` at the END of the outcome")
            oid = m.group(1)
            if oid in seen:
                raise ConversationError(f"output {oid} is tagged on two actions (exchange {seen[oid][0]} action "
                                        f"{seen[oid][1]}, and exchange {x.get('n')} action {i}); each output "
                                        "belongs to one action")
            seen[oid] = (x.get("n"), i)
    return seen


def worked_on(record: dict) -> dict:
    """Which chains the conversation did room work on, read from the agent's actions: a ROOM action
    (`ROOM_KINDS`, and not refused or failed) whose target is a `metarium://` URI names a book on that chain. Returns {genesis: {"channels": [...], "exchanges": [n, ...]}}
    in first-seen order, where `exchanges` are the ones that acted on that chain. Empty: nothing to save."""
    out: dict = {}
    for x in record.get("exchanges") or []:
        for i, a in enumerate(((x.get("agent") or {}).get("actions") or [])):
            if not _counts(a):
                continue
            try:
                c = _chain_of(a.get("target"))
            except ConversationError as e:
                raise ConversationError(f"exchange {x.get('n')}, action {i}: {e}") from None
            if not c:
                continue
            row = out.setdefault(c[0], {"channels": [], "exchanges": []})
            if c[1] not in row["channels"]:
                row["channels"].append(c[1])
            if x.get("n") not in row["exchanges"]:
                row["exchanges"].append(x.get("n"))
    return out


def _named_by_person(x: dict, names: Optional[dict]) -> set:
    """The worked-on chains the PERSON's own words in exchange `x` name (by genesis or endpoint host)."""
    if not names:
        return set()
    text = str(((x.get("person") or {}) if isinstance(x.get("person"), dict) else {}).get("text") or "").lower()
    return {g for g, marks in names.items() if any(m and m in text for m in marks)}


def _assign(record: dict, names: Optional[dict] = None) -> dict:
    """{exchange n: set of genesis}. An exchange that acted on a chain belongs to that chain. One that acted on
    none (talk, a plan, a decision) continues the thread before it, so it goes with the exchange that came last;
    talk before any chain work goes with the first exchange that did some. A save (an action on the conversation
    lane) belongs to the chain it saved to, when that chain was worked on.

    The person's own words are never rewritten or refused, so they are routed instead: with `names`
    ({genesis: marks}), an exchange whose person text names a worked-on chain ALSO goes to that chain, and talk
    that names one goes only there."""
    worked = set(worked_on(record))
    own = {}
    for x in record.get("exchanges") or []:
        gs = set()
        for a in ((x.get("agent") or {}).get("actions") or []):
            g = _genesis_of(a.get("target")) if _counts(a) else None
            if g in worked:
                gs.add(g)
        own[x.get("n")] = gs
    first = next((g for g in own.values() if g), set())
    out, last = {}, first
    by_n = {x.get("n"): x for x in record.get("exchanges") or []}
    for n, gs in own.items():
        if gs:
            last = gs
        named = _named_by_person(by_n.get(n) or {}, names) & worked
        out[n] = (set(gs) | named) if gs else (named or set(last))
    return out


def split(record: dict, names: Optional[dict] = None) -> dict:
    """{genesis: record} — the conversation as each chain's operator keeps it. Each chain's record holds only its
    exchanges (renumbered 1..k), the components they cite or that point into that chain, and the edges and actions
    that name no OTHER chain: nothing about another chain's books lands in this chain's book, whether or not that
    other chain was worked on. With several chains, a lookup-path target (/…, "this book") is ambiguous, so such
    edges are dropped and such component targets cleared; a person's address is dropped too, since it is one
    chain's account. Sibling records carry no edge to each other: a link would put one chain's coordinates in the
    other's book. Free text is the agent's to write; `ConversationService.save` refuses a record whose text still
    names another chain the conversation worked on."""
    chains = list(worked_on(record))
    many = len(chains) > 1
    assign = _assign(record, names)
    out = {}
    for g in chains:
        def other(t, g=g) -> bool:
            return (_genesis_of(t) or g) != g
        rec = copy.deepcopy(record)
        if many:
            rec.pop("uuid", None)
            for p in rec.get("participants") or []:
                p.pop("address", None)
        renum, kept = {}, []
        for x in rec.get("exchanges") or []:
            if g not in assign.get(x.get("n"), ()):
                continue
            renum[x["n"]] = len(kept) + 1
            x["n"] = renum[x["n"]]
            agent = x.get("agent") or {}
            if agent.get("actions"):
                agent["actions"] = [a for a in agent["actions"] if not other(a.get("target"))]
            kept.append(x)
        rec["exchanges"] = kept
        for comp in _COMPONENTS:
            if comp not in rec:
                continue
            items = []
            for c in rec[comp] or []:
                tg = _genesis_of(c.get("target"))
                if tg is not None and tg != g:
                    continue
                if many and c.get("target") and tg is None and not str(c["target"]).startswith("https://"):
                    c.pop("target")
                if c.get("exchange") is not None and c["exchange"] in renum:
                    c["exchange"] = renum[c["exchange"]]
                elif tg == g:
                    c.pop("exchange", None)        # it points into this chain from another chain's exchange
                elif c.get("exchange") is not None or (many and g != chains[0]):
                    continue                       # another chain's, or (no exchange, no chain) kept once
                items.append(c)
            rec[comp] = items
        rec["graph"] = [e for e in rec.get("graph") or [] if not other(e.get("yobj"))
                        and not (many and not str(e.get("yobj") or "").startswith((SCHEME, "https://")))]
        _split_usage(rec, shared={n for n, gs in assign.items() if len(gs) > 1}, renum=renum, many=many)
        out[g] = rec
    return out


def _split_usage(rec: dict, *, shared: set, renum: dict, many: bool) -> None:
    """A chain's record keeps the usage of the exchanges it holds, and its window usage is recomputed from them
    (never copied from the whole conversation). An exchange that went to two chains keeps its full usage in both,
    marked `shared` (plan D1). A subagent that spent nothing here is not a participant here."""
    from . import usage as U
    if not U.measured(rec):
        return
    back = {new: old for old, new in renum.items()}
    for x in rec.get("exchanges") or []:
        xu = x.get("usage")
        if not isinstance(xu, dict):
            continue
        if back.get(x.get("n")) in shared:
            xu["shared"] = True
        else:
            xu.pop("shared", None)
    rec["usage"] = U.recompute(rec)
    if many:
        U.drop_idle_subagents(rec)


# ------------------------------------------------------------------ the service
def _write_json(p: str, obj: dict) -> None:
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, p)


class ConversationService:
    """Drafts on this machine, the type filed into the principal book, and a draft staged ONCE on "save".
    The room's server is the one writer: every stage goes through StagingService's lock and worktree.

    A draft's life: kept (rewritten every exchange) → staged (`staged_at`; no more rewrites, no second stage)
    → done (`done`, after the push is anchored: moved to `drafts/done/`)."""

    def __init__(self, books, staging, browse=None):
        self.books = books
        self.staging = staging
        self._browse = browse

    # -- usage reports (plan: docs/conversation-usage-plan.md): what the records in a principal book STORED
    @property
    def browse(self):
        if self._browse is None:
            from .browse import BrowseService
            self._browse = BrowseService(self.books)
        return self._browse

    def _entries(self, archive: str, book: str) -> list:
        """Every conversation leaf in the book: one paged `ytype=` listing (it spans folders), or, from an index
        that does not take it, a walk of /conversations/."""
        from .session import JoinError
        out, cursor = [], None
        while True:
            params = {"ytype": YTYPE, "order": "asc", "limit": 500, **({"cursor": cursor} if cursor else {})}
            try:
                r = self.books.index_listing(archive, book, "list", params)
            except Exception as e:  # noqa: BLE001 — httpx or OS: the index is not there
                raise JoinError(f"index unreachable: {type(e).__name__}") from None
            if r.status_code != 200:
                break
            page = r.json()
            out += [e for e in page.get("entries") or [] if not e.get("is_folder")]
            cursor = page.get("next_cursor")
            if not cursor:
                return out
        out, todo = [], [ROOT + "/"]
        while todo:
            folder, cursor = todo.pop(), None
            while True:
                try:
                    page = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=200)
                except JoinError:
                    if folder == ROOT + "/":
                        return []                   # no conversation saved in this book yet
                    raise
                for e in page.get("entries") or []:
                    p = "/" + str(e.get("path") or "").strip("/")
                    if p == folder.rstrip("/"):
                        continue
                    if e.get("is_folder"):
                        todo.append(p + "/")
                    elif p.endswith(".yobj"):
                        out.append({**e, "path": p})
                cursor = page.get("next_cursor")
                if not cursor:
                    break
        return out

    def records(self, archive: str, *, since: Optional[str] = None, until: Optional[str] = None) -> list:
        """The conversation records saved in this archive's principal book (pushed: what the index lists).
        The range is the report's to apply, by when each window OPENED: a path's date is the day it was saved
        (or, for a sub-session, its parent's), so it says nothing reliable about the window."""
        pb = self.principal(archive)
        kuris = [e["kuri"] for e in self._entries(archive, pb["book"]) if e.get("kuri")]
        got = self.browse.read_records(archive, pb["book"], kuris)["records"] if kuris else {}
        return [r for r in (got.get(k) for k in kuris) if isinstance(r, dict) and r.get("ytype") == YTYPE]

    def usage(self, archive: str, *, by: str = "actant", since: Optional[str] = None,
              until: Optional[str] = None) -> dict:
        """One chain's report: the stored usage of the records in its principal book. It names this chain only."""
        from . import usage as U
        pb = self.principal(archive)
        out = U.report(self.records(archive, since=since, until=until), by=by, since=since, until=until)
        return {"archive": archive, "book": pb["book"], "channel": pb.get("channel"), **out}

    def usage_all(self, *, by: str = "actant", since: Optional[str] = None, until: Optional[str] = None) -> dict:
        """Every chain this room holds, added up on this machine (a shared exchange counted once). Local only:
        never written to any book, since it names several chains."""
        from . import usage as U
        recs, per, errors = [], [], {}
        for c in self.chains():
            a = c.get("archive")
            if not a:
                continue
            try:
                got = self.records(a, since=since, until=until)
            except Exception as e:  # noqa: BLE001 — one chain unreachable is said, the rest still add up
                errors[a] = str(e)
                continue
            recs += got
            per.append({"archive": a, **{k: v for k, v in U.report(got, by=by, since=since, until=until).items()
                                         if k in ("records", "unmeasured", "totals")}})
        return {**U.report(recs, by=by, since=since, until=until, once=True), "chains": per,
                **({"errors": errors} if errors else {})}

    # -- where
    def principal(self, archive: str) -> dict:
        from .session import JoinError
        pb = self.books.private_book(archive)
        if (not pb or pb.get("channel") is None) and self.books.is_home(archive):
            raise JoinError("this home has no private place for it: its library was not opened to this computer. Connect again "
                            "and pick the library")
        if not pb or pb.get("channel") is None:
            raise JoinError("no principal book is known for this identity yet — the join response names it")
        return pb

    def here(self, archive: str) -> dict:
        """{genesis, channel, book} of the principal book: what a metarium:// URI to it is made from."""
        from .session import JoinError
        pb = self.principal(archive)
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        if not isinstance(genesis, str) or not _GENESIS_RE.fullmatch(genesis):
            raise JoinError("this identity's join response names no chain (genesis), so its records cannot be "
                            "named by metarium:// or checked for self-edges")
        return {"genesis": genesis, "channel": int(pb["channel"]), "book": pb["book"]}

    def _drafts_dir(self, archive: str, sub: str = "") -> str:
        d = os.path.join(self.books.join.workspace(archive), "conversations", "drafts", sub)
        os.makedirs(d, exist_ok=True)
        return d

    @staticmethod
    def _file_for(path: str) -> str:
        return check_path(path)[len(ROOT) + 1:-len(".yobj")].replace("/", "_") + ".json"

    def _read(self, archive: str, path: str) -> Optional[dict]:
        p = os.path.join(self._drafts_dir(archive), self._file_for(path))
        if not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except ValueError as e:
            raise ConversationError(f"the draft for {path} is not readable JSON ({e}); discard it and save again") \
                from None

    # -- drafts
    @staticmethod
    def _scrubbed(record: dict) -> dict:
        """The record with lone surrogates replaced (`termout.scrub_deep`); a refusal, not a silent merge, when two
        keys would become one."""
        try:
            return termout.scrub_deep(record)
        except ValueError as e:
            raise ConversationError(str(e)) from None

    def save_draft(self, archive: str, path: str, record: dict, *, key: Optional[str] = None,
                   outputs: Optional[dict] = None) -> dict:
        """Check and keep the draft locally. Called after every exchange; nothing is sealed or sent. `key` names
        the kept conversation it was made from (room-wide saves), so a staged record has exactly one owner."""
        record = self._scrubbed(record)         # as in `keep`: nothing the draft holds may fail to be written
        here = self.here(archive)
        rec = check(build(record, path=path), path=path, here=here)
        if rec.get("status") != "draft":
            raise ConversationError("a draft has status draft; it is closed when it is staged")
        uri = format_uri(here["genesis"], here["channel"], path)
        with _lock:
            old = self._read(archive, path)
            if old and old.get("staged_at"):
                raise ConversationError(f"{path} is already staged (at {old['staged_at']}) — push it, or discard "
                                        "it, before writing to it again; the next window is a new path")
            if old and old.get("staging"):
                raise ConversationError(f"{path} is being staged — it cannot be rewritten now; the next window is a "
                                        "new path")
            if os.path.exists(os.path.join(self._drafts_dir(archive, "done"), self._file_for(path))):
                raise ConversationError(f"{path} was already pushed — the next window is a new path")
            body = {"path": path, "record": rec, "updated_at": _now(), "uri": uri, **({"key": key} if key else {}),
                    **({"outputs": dict(outputs)} if outputs else {})}
            _write_json(os.path.join(self._drafts_dir(archive), self._file_for(path)), body)
        return {"path": path, "uri": uri, "permalink": _permalink(archive, here["channel"], path),
                "exchanges": len(rec["exchanges"]),
                "edges": len(rec.get("graph") or []), "updated_at": body["updated_at"]}

    def drafts(self, archive: str) -> list:
        d = self._drafts_dir(archive)
        out = []
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    body = json.load(f)
                rec = body["record"]
                out.append({"path": body["path"], "label": rec.get("label"), "uri": body.get("uri"),
                            "exchanges": len(rec.get("exchanges") or []), "updated_at": body.get("updated_at"),
                            "staged_at": body.get("staged_at")})
            except (ValueError, KeyError, TypeError) as e:
                out.append({"file": name, "error": f"unreadable draft ({type(e).__name__})"})
        return out

    def draft(self, archive: str, path: str) -> dict:
        body = self._read(archive, path)
        if body is None:
            raise ConversationError(f"no draft at {path}")
        return body

    def discard(self, archive: str, path: str) -> dict:
        """Drop the local draft. A STAGED draft's leaf is not unstaged here: that is the review sheet's call."""
        with _lock:
            p = os.path.join(self._drafts_dir(archive), self._file_for(path))
            if os.path.exists(p):
                os.remove(p)
        return {"path": path, "discarded": True}

    # -- the type, and the one stage
    def _ensure_type_locked(self, kl) -> list:
        """Stage the conversation type into the book's /.ytypes/ when absent or older (bookmark's rule). The
        caller holds the book's stage lock."""
        from content.book_local_types import local_type_path
        from content.tree import canonical_json

        from .session import JoinError, _call
        doc = type_doc()
        path = local_type_path(TYPE_NAME)
        if any(a.path == path and a.kind == "add" for a in kl.pending_log.actions):
            return []
        existing = None
        try:
            existing = json.loads(_call(kl.read_shallow, path))
        except JoinError as e:
            if "NotInTree" not in str(e):
                raise
        if existing is not None and _version(existing) >= _version(doc):
            return []
        _call(kl.stage, path, canonical_json(doc).encode(), recorded_at=_now(), ytype="/ytypes/ytype/")
        return [path]

    def stage(self, archive: str, path: str, *, closed_at: Optional[str] = None) -> dict:
        """Close the draft (status closed, window.closed_at) and stage it ONCE at its path in the principal book,
        the type first when the book does not hold it yet, under ONE hold of the book's stage lock. Refuses when
        anything else is staged in the principal book, so the batch the person is shown is exactly this record
        (and its type). The push is the person's: the approve route, with expect_paths = `staged`."""
        from content.book_local_types import local_type_path
        from content.tree import canonical_json

        from .session import _call
        here = self.here(archive)
        book = here["book"]
        draft_file = os.path.join(self._drafts_dir(archive), self._file_for(path))
        with _lock:
            body = self.draft(archive, path)
            if body.get("staged_at"):
                raise ConversationError(f"{path} was already staged at {body['staged_at']} — push it (or unstage "
                                        "it on the review sheet and discard the draft)")
            if body.get("staging"):
                raise ConversationError(f"{path} is being staged (since {body['staging']['at']}), or that stage "
                                        "stopped after the storage write — run the same save again")
            rec = dict(body["record"])
            rec["status"] = "closed"
            rec["window"] = {**rec["window"], "closed_at": rec["window"].get("closed_at") or closed_at or _now()}
            rec = check(rec, path=path, here=here)
            # mark the draft BEFORE letting go of the lock: save_draft refuses a draft being staged, so what is
            # written back below is exactly the body that was staged, and a resume can tell its own leaf
            body["staging"] = {"key": body.get("key"), "at": _now()}
            _write_json(draft_file, body)
        outputs = dict(body.get("outputs") or {})
        mine = {path, local_type_path(TYPE_NAME)} | set(outputs)
        stored = False
        try:
            types, staged = self._stage_locked(archive, book, path, rec, mine, outputs)
            stored = True
        finally:
            if not stored:              # nothing reached the book: the draft is a plain draft again
                with _lock:
                    now = self._read(archive, path)
                    if now is not None and now.get("staging") == body["staging"]:
                        now.pop("staging", None)
                        _write_json(draft_file, now)
        with _lock:
            body.pop("staging", None)
            body["record"] = rec
            body["staged_at"] = _now()
            _write_json(draft_file, body)
        return {"book": book, "channel": here["channel"], "path": path, "type_staged": types,
                "staged": staged, "uri": body.get("uri")}

    def _stage_locked(self, archive: str, book: str, path: str, rec: dict, mine: set,
                      outputs: Optional[dict] = None) -> tuple:
        """The storage write, under the book's stage lock only (not the module lock): the stage lock serializes
        stages into this book, and the pending-path refusal turns a racing second stage of `path` into a refusal.
        The record's terminal outputs are staged first, as raw bytes, and the record LAST, all in this one hold:
        a record pending in the book means its outputs are pending too. Re-staging an output that a stopped run
        left pending is idempotent (kilai keeps one action per path)."""
        from content.tree import canonical_json

        from .session import _call
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            pending = {a.path for a in kl.pending_log.actions}
            other = sorted(pending - mine)
            if other:
                raise ConversationError("other work is staged in the principal book, so this record would be "
                                        f"pushed with it: {', '.join(other[:5])}"
                                        + (" …" if len(other) > 5 else "")
                                        + " — push or unstage that first")
            if path in pending:
                raise ConversationError(f"{path} is already staged in the principal book (by another save, or "
                                        "a draft discarded while staged) — push or unstage it first")
            if _call(kl.leaf_kuri_at, path):
                raise ConversationError(f"{path} is already in the principal book — the next window is a new "
                                        "path")
            types = self._ensure_type_locked(kl)
            for opath in sorted(outputs or {}):
                if _call(kl.leaf_kuri_at, opath):
                    raise ConversationError(f"{opath} is already in the principal book — the next window is a new "
                                            "path")
                _call(kl.stage, opath, str(outputs[opath]).encode("utf-8"), recorded_at=_now())
            _call(kl.stage, path, canonical_json(rec).encode(), recorded_at=_now(), ytype=YTYPE,
                  load=local_loader())
            self.staging._save(archive, book, kl)
            return types, sorted({a.path for a in kl.pending_log.actions})

    def done(self, archive: str, path: str) -> dict:
        """After the push: the record is anchored at its path, so the draft retires to drafts/done/."""
        check_path(path)
        from .session import _call
        book = self.here(archive)["book"]
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            anchored = _call(kl.leaf_kuri_at, path)
            pending = any(a.path == path for a in kl.pending_log.actions)
        if not anchored or pending:
            raise ConversationError(f"{path} is not anchored in the principal book yet — push it first (an early "
                                    "read right after a push can lag; try again in a minute)")
        self._retire(archive, path)
        return {"path": path, "done": True, "leaf": anchored}

    def _retire(self, archive: str, path: str) -> None:
        """Move a per-archive draft to drafts/done/, without its cast text: the casts are anchored in the book."""
        with _lock:
            src = os.path.join(self._drafts_dir(archive), self._file_for(path))
            if os.path.exists(src):
                kept = self._read(archive, path)
                if kept and kept.pop("outputs", None) is not None:
                    _write_json(src, kept)
                os.replace(src, os.path.join(self._drafts_dir(archive, "done"), self._file_for(path)))

    # -- the conversation as a whole: kept once, saved to the principal of every chain it worked on
    #
    # The Reading Room works with any chain and any channel. A conversation is kept by the operator of each chain
    # it did room work on, in that operator's principal book; a conversation that worked on no chain this room
    # holds is not saved at all. The agent keeps ONE draft of the whole conversation here (room-wide, not per
    # archive). On "save" the room routes it: one record per chain (`split`), each staged once in that chain's
    # principal book (the archive's ACTIVE identity, the one the work was done as).

    def _room_dir(self, sub: str = "") -> str:
        d = os.path.join(self.books.join.root, "conversations", "drafts", sub)
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    @staticmethod
    def draft_key(record: dict) -> str:
        """A conversation's draft key: its opening second plus its agent session, so one session's next window
        is a new draft and two sessions never share one."""
        if not isinstance(record, dict):
            raise ConversationError("a conversation record is a JSON object")
        w = record.get("window") if isinstance(record.get("window"), dict) else {}
        errs: list = []
        opened = _ts(w.get("opened_at"), "window.opened_at", errs)
        if errs:
            raise ConversationError("; ".join(errs))
        env = record.get("environment") if isinstance(record.get("environment"), dict) else {}
        sid = str(env.get("session_id") or "")
        if not sid:
            # no session id: the conversation's own first message, so two sessions opened in the same second
            # do not share a draft, and the same conversation keeps its key from exchange to exchange
            ex = record.get("exchanges")
            first = ex[0] if isinstance(ex, list) and ex and isinstance(ex[0], dict) else {}
            person = first.get("person") if isinstance(first.get("person"), dict) else {}
            sid = "first:" + json.dumps([str(first.get("at")), str(person.get("text"))])
        tag = hashlib.sha256(sid.encode()).hexdigest()[:8]
        return f"{opened.astimezone(timezone.utc):%Y%m%dT%H%M%S}-{tag}"

    def _archive_on(self, genesis: str, channels: list) -> Optional[dict]:
        """The archive this room holds on `genesis`, with an active identity: the one holding a key for a channel
        the conversation worked on, else the first on that chain. None when the room holds none."""
        from .session import JoinError
        on = [a for a in self.books.archives()
              if (a.get("endpoints") or {}).get("genesis") == genesis and a.get("identity")]
        on.sort(key=lambda a: self.books.is_home(a["name"]))   # a home on the same chain never takes an archive's records
        for a in on:
            try:
                held = {int(b["channel"]) for b in self.books.books(a["name"])
                        if b.get("channel") is not None and b.get("has_key")}
            except (JoinError, ValueError, OSError):
                continue
            if held & {int(c) for c in channels}:
                return a
        return on[0] if on else None

    def chains(self) -> list:
        """Every chain this room holds an archive on, with the principal book a record there would go to."""
        from .session import JoinError
        out = []
        for a in self.books.archives():
            g = (a.get("endpoints") or {}).get("genesis")
            if not g or not a.get("identity"):
                continue
            row = {"genesis": g, "archive": a["name"], "identity": a.get("identity")}
            try:
                h = self.here(a["name"])
                row.update(principal_channel=h["channel"], principal_book=h["book"])
            except (JoinError, ConversationError) as e:
                row["error"] = str(e)
            out.append(row)
        return out

    def route(self, record: dict) -> dict:
        """Where a save would put this conversation: {"save": [one row per chain the room holds],
        "skip": [chains it worked on that this room holds no archive on], "nothing": bool}."""
        from .session import JoinError
        save, skip = [], []
        assign = _assign(record, self._names(record))
        for g, w in worked_on(record).items():
            a = self._archive_on(g, w["channels"])
            if a is None:
                skip.append({"genesis": g, "channels": w["channels"],
                             "reason": "this room holds no archive on that chain"})
                continue
            row = {"genesis": g, "archive": a["name"], "identity": a.get("identity"), "channels": w["channels"],
                   "exchanges": [n for n, gs in assign.items() if g in gs], "worked_in": w["exchanges"]}
            try:
                h = self.here(a["name"])
                row.update(principal_channel=h["channel"], principal_book=h["book"])
            except (JoinError, ConversationError) as e:
                row["error"] = str(e)
            save.append(row)
        return {"save": save, "skip": skip, "nothing": not save}

    def _room_read(self, key: str, sub: str = "") -> Optional[dict]:
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}-(?:[0-9a-f]{8}|nosession)", str(key or "")):
            raise ConversationError(f"{key!r} is not a conversation draft key")
        p = os.path.join(self._room_dir(sub), f"{key}.json")
        if not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except ValueError as e:
            raise ConversationError(f"the draft {key} is not readable JSON ({e}); discard it and keep it again") \
                from None

    # -- terminal output beside a record (plan §3): uploaded against the kept draft's key, gated HERE on the
    # server (termout), kept in the room's own directory until every chain's record is anchored

    def _outputs_dir(self, key: str) -> str:
        self._room_read(key)                    # validates the key's shape (never a path)
        return self._room_dir(os.path.join("outputs", key))

    def _drop_outputs_dir(self, key: str) -> None:
        import shutil
        d = os.path.join(self.books.join.root, "conversations", "drafts", "outputs", key)
        if re.fullmatch(r"[0-9]{8}T[0-9]{6}-(?:[0-9a-f]{8}|nosession)", key) and os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)

    def _output_metas(self, key: str) -> dict:
        d = os.path.join(self.books.join.root, "conversations", "drafts", "outputs", key)
        out: dict = {}
        if not os.path.isdir(d):
            return out
        for name in os.listdir(d):
            if name.endswith(".json") and _OUTPUT_ID.fullmatch(name[:-5]):
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    out[name[:-5]] = json.load(f)
        return out

    def _output_cast(self, key: str, oid: str) -> str:
        if not _OUTPUT_ID.fullmatch(oid):
            raise ConversationError(f"{oid!r} is not an output id")
        with open(os.path.join(self._outputs_dir(key), f"{oid}.cast"), encoding="utf-8") as f:
            return f.read()

    @staticmethod
    def _frozen(body: Optional[dict], key: str) -> None:
        if body is None:
            raise ConversationError(f"no draft {key} — keep the conversation first, then attach its outputs")
        if body.get("saving") or body.get("staged_at"):
            raise ConversationError(f"the draft {key} is being saved or is staged — its outputs cannot change now "
                                    "(push it, or run the same save again to finish it)")

    def add_output(self, key: str, *, command: str = "", text: Optional[str] = None, cast: Optional[str] = None,
                   exit_code: Optional[int] = None, duration_s: Optional[float] = None, cwd: str = "") -> dict:
        """Gate one terminal output and keep it for the draft `key`. `text` is plain output (timing none); `cast`
        is a recorded asciicast v2 (its own header's command wins). A refused output is never written, and the
        refusal names why, never what. Returns its id, to be tagged on its action as `[output <id>]`."""
        if (text is None) == (cast is None):
            raise ConversationError("send the output as text or as a cast, one of them")
        for name, v in (("command", command), ("cwd", cwd)):
            if not isinstance(v, str):
                raise ConversationError(f"{name} is a string")
        for name, v in (("text", text), ("cast", cast)):
            if v is not None and not isinstance(v, str):
                raise ConversationError(f"{name} is a string")
        if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)
                                      or not -2 ** 31 <= exit_code < 2 ** 31):
            raise ConversationError("exit is a 32-bit integer")
        if duration_s is not None and (isinstance(duration_s, bool) or not isinstance(duration_s, (int, float))
                                       or not math.isfinite(duration_s) or duration_s < 0):
            raise ConversationError("duration_s is a non-negative number")
        from_cast = cast is not None
        if cast is not None:
            c, g = termout.gate_cast(cast)
            if c is not None and g.ok and len(c.encode("utf-8")) > termout.CAST_CAP:
                # a recording of very many tiny events stores several times its text: keep the text, drop the timing
                hdr = json.loads(c.split("\n", 1)[0])["mnem"]       # NOT splitlines(): the header may hold U+2028
                c = termout.to_cast(g, exit_code=hdr.get("exit"), duration_s=hdr.get("duration_s"))
        else:
            g = termout.gate(command, text, cwd=cwd)
            c = termout.to_cast(g, exit_code=exit_code, duration_s=duration_s,
                                timestamp=int(datetime.now(timezone.utc).timestamp())) if g.ok else None
        if not g.ok or c is None:
            raise ConversationError("output refused: " + (g.refused or "it is over the size limit (256 KB after the "
                                                           "line cut)"))
        stored = len(c.encode("utf-8"))                # what is kept AND staged: the cast, not its text
        if stored > termout.CAST_CAP:
            raise ConversationError(f"output refused: it is {stored // 1024} KB as a cast, above the "
                                    f"{termout.CAST_CAP // 1024} KB limit")
        with _lock:
            self._frozen(self._room_read(key), key)
            d = self._outputs_dir(key)
            metas = self._output_metas(key)
            over = termout.window_check([m["size"] for m in metas.values()] + [stored])
            if over:
                raise ConversationError(over)
            ids = [int(m[1:]) for m in metas] + [int(x[1:]) for x in self._retired_ids(key)]
            oid = f"o{max(ids, default=0) + 1}"
            meta = {"id": oid, "command": g.command, "size": stored, "counts": g.counts,
                    "truncated": g.truncated, "exit": exit_code, "at": _now(), "from_cast": from_cast,
                    "timing": json.loads(c.split("\n", 1)[0])["mnem"].get("timing")}
            with open(os.path.join(d, f"{oid}.cast"), "w", encoding="utf-8") as f:
                f.write(c)
            _write_json(os.path.join(d, f"{oid}.json"), meta)
        return meta

    def add_panel(self, key: str, text: str, *, prompt: Optional[str] = None) -> dict:
        """A Terminal-panel tab the person named at save: refused WHOLE when any line touched key material (the
        split is a heuristic and must never be what stands between a key and the record), else split by prompt and
        each command kept through `add_output`. Returns per-command summaries only: never the tab's text, and a
        refused command is reported without repeating it."""
        with _lock:
            self._frozen(self._room_read(key), key)
        if len(text or "") > termout.RAW_CAP:
            raise ConversationError("the tab is larger than the panel limit; nothing from it is kept")
        why = termout.panel_refusal(text)
        if why:
            raise ConversationError("panel refused: " + why)
        if prompt is not None and not isinstance(prompt, str):
            raise ConversationError("--prompt is a regular expression, a string")
        if prompt:
            try:
                re.compile(prompt)
            except re.error as e:
                raise ConversationError(f"--prompt is not a valid regular expression ({e})") from None
            if "(?P<cmd>" not in prompt:
                raise ConversationError("--prompt needs a named group `cmd` for the command")
        parts = termout.split_panel(text, prompt or termout.PANEL_PROMPT)
        if not parts:
            raise ConversationError("no prompt lines found in that tab, so no commands were kept (try --prompt)")
        rows = []
        for cmd, body in parts:
            try:
                m = self.add_output(key, command=cmd, text=body)
                rows.append({"id": m["id"], "command": m["command"], "size": m["size"], "counts": m["counts"]})
            except ConversationError as e:
                rows.append({"refused": str(e).replace("output refused: ", "")})
        return {"key": key, "outputs": rows}

    def _retired_ids(self, key: str) -> list:
        p = os.path.join(self.books.join.root, "conversations", "drafts", "outputs", key, "retired.json")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return list(json.load(f))

    def outputs(self, key: str) -> list:
        self._room_read(key)
        return sorted(self._output_metas(key).values(), key=lambda m: int(m["id"][1:]))

    def drop_output(self, key: str, oid: str) -> dict:
        """Drop one kept output (to act on the window-cap message). Its id is never handed out again, so a tag
        left on an action cannot quietly point at a different output."""
        if not _OUTPUT_ID.fullmatch(str(oid or "")):
            raise ConversationError(f"{oid!r} is not an output id")
        with _lock:
            self._frozen(self._room_read(key), key)
            d = self._outputs_dir(key)
            if not os.path.exists(os.path.join(d, f"{oid}.json")):
                raise ConversationError(f"no output {oid} on the draft {key}")
            for ext in (".cast", ".json"):
                os.remove(os.path.join(d, oid + ext))
            _write_json(os.path.join(d, "retired.json"), sorted(set(self._retired_ids(key)) | {oid}))
        return {"key": key, "dropped": oid}

    def _check_tags(self, key: str, rec: dict) -> None:
        unknown = sorted(set(output_tags(rec)) - set(self._output_metas(key)))
        if unknown:
            raise ConversationError(f"the record tags output(s) this draft does not hold: {', '.join(unknown)} — "
                                    "upload them first (converse.py output), or take the tag off the action")

    def _bind_outputs(self, sub: dict, r: dict, path: str, metas: dict) -> dict:
        """In ONE chain's record (after `split` renumbered it): each surviving `[output oN]` tag becomes
        `[output <n>-<i>.cast]`, its file goes at `<record folder>/outputs/<n>-<i>.cast`, and the record gets one
        rel:creates edge to it, a metarium:// URI into this chain only. Returns {output id: its book path}."""
        folder = path[:-len(".yobj")]
        bound: dict = {}
        for x in sub.get("exchanges") or []:
            for i, a in enumerate((x.get("agent") or {}).get("actions") or [], 1):
                m = OUTPUT_TAG.search(str(a.get("outcome") or ""))
                if not m:
                    continue
                oid, name = m.group(1), f"{x['n']}-{i}.cast"
                rel = f"{folder}/outputs/{name}"
                a["outcome"] = OUTPUT_TAG.sub(f"[output {name}]", a["outcome"])
                cmd = (metas.get(oid) or {}).get("command") or ""
                label = f"{x['n']}.{i} $ {cmd[:80]}" if cmd else f"{x['n']}.{i} terminal output"
                sub.setdefault("graph", []).append(edge(
                    "rel:creates", OUTPUT_YTYPE, "terminal output",
                    format_uri(r["genesis"], r["principal_channel"], rel), label, source=path))
                bound[oid] = rel
        return bound

    def keep(self, record: dict) -> dict:
        """Check and keep the WHOLE conversation as one local draft, after every exchange. Nothing is sealed or
        sent. Returns its key and where a save would put it: a conversation that worked on no chain this room
        holds says so (`nothing`), and is not saved."""
        if not isinstance(record, dict):
            raise ConversationError("a conversation record is a JSON object")
        record = self._scrubbed(record)         # a lone surrogate (JSON \ud83d) cannot be written to a UTF-8 file
        probe = propose_path(datetime.now(timezone.utc), str(record.get("label") or ""))
        rec = check(build(record, path=probe), path=probe)
        key = self.draft_key(rec)
        if rec.get("status") != "draft":
            raise ConversationError("a draft has status draft; it is closed when it is staged")
        rec.pop("uuid", None), rec.pop("name", None)
        route = self.route(rec)
        with _lock:
            old = self._room_read(key)
            if old and old.get("staged_at"):
                raise ConversationError(f"the draft {key} is already staged (at {old['staged_at']}) — push it, or "
                                        "discard it, before writing to it again; the next window is a new draft")
            if old and old.get("saving"):
                raise ConversationError(f"the draft {key} is being saved to {old['saving']['path']} (or that save "
                                        "stopped part-way: run it again) — the next exchange is a new window")
            if self._room_read(key, "done"):
                raise ConversationError(f"the draft {key} was already saved — the next window is a new draft "
                                        "(a new window.opened_at)")
            self._check_tags(key, rec)
            body = {"key": key, "record": rec, "updated_at": _now()}
            _write_json(os.path.join(self._room_dir(), f"{key}.json"), body)
        return {"key": key, "exchanges": len(rec["exchanges"]), "edges": len(rec.get("graph") or []),
                "route": route, "updated_at": body["updated_at"]}

    def kept(self) -> list:
        d, out = self._room_dir(), []
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    body = json.load(f)
                rec = body["record"]
                out.append({"key": body["key"], "label": rec.get("label"),
                            "exchanges": len(rec.get("exchanges") or []), "updated_at": body.get("updated_at"),
                            "staged_at": body.get("staged_at"), "saved_to": body.get("saved_to")})
            except (ValueError, KeyError, TypeError) as e:
                out.append({"file": name, "error": f"unreadable draft ({type(e).__name__})"})
        return out

    def kept_one(self, key: str) -> dict:
        body = self._room_read(key)
        if body is None:
            raise ConversationError(f"no draft {key}")
        return {**body, "route": self.route(body["record"])}

    def forget(self, key: str) -> dict:
        """Drop a kept draft, and the per-chain drafts a save made from it. A record already STAGED stays staged
        in its principal book: unstage it on the review sheet (or push it) — the answer names where."""
        with _lock:
            body = self._room_read(key)
            if body is not None:
                os.remove(os.path.join(self._room_dir(), f"{key}.json"))
            self._drop_outputs_dir(key)
        still, seen = [], set()
        for s_ in (body or {}).get("saved_to") or []:
            seen.add((s_["archive"], s_["path"]))
            prior = self._read(s_["archive"], s_["path"])
            if prior is not None and not self._owns(prior, key, legacy=True):
                continue                            # another conversation's record now: never ours to drop
            self.discard(s_["archive"], s_["path"])
            still.append({"archive": s_["archive"], "book": s_["book"], "path": s_["path"]})
        # a save that stopped before it wrote anything down still left per-chain drafts at its routed path
        saving_path = ((body or {}).get("saving") or {}).get("path")
        if saving_path:
            try:
                rows = self.route(body["record"])["save"]
            except Exception:  # noqa: BLE001 — a draft that no longer routes has nothing more to drop
                rows = []
            planned = ((body or {}).get("saving") or {}).get("planned") or {}
            for r in rows:
                for rel in (planned.get(r["genesis"]) or {}).values():
                    try:
                        pending_out = self._in_book(r["archive"], r["principal_book"], rel)
                    except Exception:  # noqa: BLE001 — unsure: say it may be pending
                        pending_out = True
                    if pending_out:
                        # the discarded conversation's output is still staged: a push from this book would carry it
                        still.append({"archive": r["archive"], "book": r["principal_book"], "path": rel,
                                      "why": "an output of the discarded conversation; unstage it on the review sheet"})
                if (r["archive"], saving_path) in seen:
                    continue
                prior = self._read(r["archive"], saving_path)
                if prior is None or not self._owns(prior, key):
                    continue
                # only a leaf in the book counts: a staging marker is a crash before the book was touched, and a
                # `staged_at` whose record was since unstaged on the review sheet is just as stale (keeping that
                # draft would make "discard and keep again" refuse on the same path for ever)
                unsure = False
                try:
                    staged = self._in_book(r["archive"], r["principal_book"], saving_path)
                except Exception:  # noqa: BLE001 — unsure (the chain is unreachable): keep it, a re-save resumes it
                    staged, unsure = True, True
                if staged:
                    # its record is in the book: keep the draft (a re-save resumes it) and say where it is staged
                    still.append({"archive": r["archive"], "book": r["principal_book"], "path": saving_path,
                                  **({"why": "could not reach the chain to check, so the draft is kept: "
                                             "a re-save resumes it, or discard again later"} if unsure else {})})
                    continue
                self.discard(r["archive"], saving_path)
        return {"key": key, "discarded": True, **({"still_staged": still} if still else {})}

    def _update(self, key: str, **fields) -> dict:
        """Re-read the kept draft under the lock and change only `fields` (None removes one), so a save never
        writes back a stale copy of the record."""
        with _lock:
            body = self._room_read(key)
            if body is None:
                raise ConversationError(f"the draft {key} was discarded while it was being saved")
            for k, v in fields.items():
                if v is None:
                    body.pop(k, None)
                else:
                    body[k] = v
            _write_json(os.path.join(self._room_dir(), f"{key}.json"), body)
            return body

    def save(self, key: str, path: str, *, closed_at: Optional[str] = None) -> dict:
        """On "save": route the kept conversation and stage one record per chain it worked on, at `path` (the
        person approved it) in that chain's principal book, each through the per-archive `save_draft` + `stage`.
        Refuses when it worked on no chain this room holds: such a conversation is not saved.

        Every destination is checked before anything is staged. A save that still stops part-way (a storage
        write fails, another writer stages in between) keeps what it staged in `saved_to` and stays `saving`:
        `keep` refuses meanwhile, and running the same save again (same path) stages only what is left."""
        check_path(path)
        if closed_at is not None:                # checked before anything is written: a bad one used to 500 in _write_json
            errs: list = []
            _ts(closed_at, "closed_at", errs)
            if errs:
                raise ConversationError("; ".join(errs))
        with _lock:
            body = self._room_read(key)
            if body is None:
                raise ConversationError(f"no draft {key}")
            if body.get("staged_at"):
                raise ConversationError(f"the draft {key} was already staged at {body['staged_at']} — push it")
            saving = body.get("saving")
            if saving and saving.get("path") != path:
                raise ConversationError(f"a save of {key} to {saving['path']} stopped part-way — run it again with "
                                        "that path to finish it")
            body["saving"] = {"path": path, "at": (saving or {}).get("at") or _now(),
                              "closed_at": (saving or {}).get("closed_at")
                              or (body["record"].get("window") or {}).get("closed_at") or closed_at or _now(),
                              # a stopped save's outputs → paths: a re-run must stage exactly these (plan §3)
                              **({"planned": saving["planned"]} if (saving or {}).get("planned") else {})}
            _write_json(os.path.join(self._room_dir(), f"{key}.json"), body)
        try:
            return self._save(key, path, body)
        except Exception:
            try:
                staged_any = any(((p_ := self._read(r["archive"], path) or {}).get("staged_at")
                                  or p_.get("staging")) and self._owns(p_, key)
                                 for r in self.route(body["record"])["save"])
            except Exception:  # noqa: BLE001 — unsure means keep it marked: a resume is always safe
                staged_any = True
            if not staged_any:
                # outputs go in before their record: a stop between them leaves outputs pending and no record, and
                # the re-run must still know them as its own (`saving.planned`), so the save stays marked
                try:
                    plan = ((self._room_read(key) or {}).get("saving") or {}).get("planned") or {}
                    staged_any = any(self._in_book(r["archive"], r["principal_book"], rel)
                                     for r in self.route(body["record"])["save"]
                                     for rel in (plan.get(r["genesis"]) or {}).values())
                except Exception:  # noqa: BLE001 — unsure means keep it marked
                    staged_any = True
            with _lock:
                now = self._room_read(key)
                if now is not None and now.get("saving") and not now.get("saved_to") and not staged_any:
                    now.pop("saving", None)         # nothing was staged: the draft is a plain draft again
                    _write_json(os.path.join(self._room_dir(), f"{key}.json"), now)
            raise

    def _save(self, key: str, path: str, body: dict) -> dict:
        rec = body["record"]
        closed = body["saving"]["closed_at"]
        route = self.route(rec)
        if route["nothing"]:
            raise ConversationError("this conversation worked on no chain this room holds, so it is not saved"
                                    + (f" (it worked on {len(route['skip'])} chain(s) the room holds no archive on)"
                                       if route["skip"] else "") + " — discard the draft")
        bad = [r for r in route["save"] if r.get("error")]
        if bad:
            raise ConversationError("; ".join(f"{r['archive']}: {r['error']}" for r in bad))
        names = self._names(rec)
        tags = output_tags(rec)
        metas = self._output_metas(key)
        unknown = sorted(set(tags) - set(metas))
        if unknown:
            raise ConversationError(f"the record tags output(s) this draft does not hold: {', '.join(unknown)} — "
                                    "upload them, or take the tag off the action")
        parts = split(rec, names)
        by_words = [{"exchange": x.get("n"), "names": sorted(_named_by_person(x, names))}
                    for x in rec.get("exchanges") or [] if _named_by_person(x, names)]
        plans, planned = [], {}
        for r in route["save"]:
            sub = copy.deepcopy(parts[r["genesis"]])
            sub["window"] = {**sub["window"], "closed_at": closed}
            sub["environment"] = {**(sub.get("environment") or {}), "genesis": r["genesis"],
                                  "deployment": r["archive"], "identity": r["identity"]}
            bound = self._bind_outputs(sub, r, path, metas)            # tags → this chain's <n>-<i>.cast + edges
            casts = {rel: self._output_cast(key, oid) for oid, rel in bound.items()}
            self._refuse_other_chains(r, sub, rec, route)
            self._refuse_outputs(key, r, bound, casts, rec, route)
            if bound:
                planned[r["genesis"]] = bound          # chains with no outputs are not part of the plan (F3)
            plans.append((r, sub, casts))
        kept_ids = {oid for b in planned.values() for oid in b}
        over = termout.window_check(metas[o]["size"] for o in kept_ids)
        if over:
            raise ConversationError(over)
        prior_plan = (body.get("saving") or {}).get("planned")
        if prior_plan is not None and prior_plan != planned:
            raise ConversationError("the outputs this stopped save planned no longer match the draft — discard the "
                                    "draft and keep it again")
        if prior_plan is None:
            body = self._update(key, saving={**body["saving"], "planned": planned})
        done = {s_["archive"] for s_ in body.get("saved_to") or []}
        todo = []
        for r, sub, casts in plans:
            if r["archive"] in done:
                continue
            prior = self._read(r["archive"], path)
            if prior and prior.get("staging") and not prior.get("staged_at") and self._owns(prior, key) \
                    and not self._in_book(r["archive"], r["principal_book"], path):
                # a crash left the marker before anything reached the book: the draft is a plain draft again
                with _lock:
                    prior.pop("staging", None)
                    _write_json(os.path.join(self._drafts_dir(r["archive"]), self._file_for(path)), prior)
                todo.append((r, sub, casts))
                continue
            if prior and (prior.get("staged_at") or prior.get("staging")) and self._owns(prior, key):
                # staged by this save's stopped run and not yet written down: take it over only when the
                # principal book still holds exactly that record (and its type) pending
                staged = self._pending_exactly(r["archive"], r["principal_book"], path, extra=set(casts))
                if prior.get("staging"):      # the storage write landed and the write-back did not: finish it
                    with _lock:
                        prior.pop("staging", None)
                        prior["staged_at"] = _now()
                        _write_json(os.path.join(self._drafts_dir(r["archive"]), self._file_for(path)), prior)
                carried = [{"exchange": x.get("n"), "names": sorted(n_)}
                           for x in prior["record"].get("exchanges") or []
                           if (n_ := _named_by_person(x, names) - {r["genesis"]})]
                self._record_saved(key, r, path, prior["record"], prior.get("uri"), staged=staged, carried=carried)
                continue
            todo.append((r, sub, casts))
        # check every destination still to do before staging any of them
        for r, sub, casts in todo:
            check(build(sub, path=path), path=path,
                  here={"genesis": r["genesis"], "channel": r["principal_channel"]})
            self._clear_to_stage(r["archive"], r["principal_book"], path, extra=set(casts))
        for r, sub, casts in todo:
            self.save_draft(r["archive"], path, sub, key=key, outputs=casts)
            st = self.stage(r["archive"], path, closed_at=closed)
            carried = [{"exchange": x.get("n"), "names": sorted(n_)} for x in sub.get("exchanges") or []
                       if (n_ := _named_by_person(x, names) - {r["genesis"]})]
            self._record_saved(key, r, path, sub, st.get("uri"), staged=st["staged"], carried=carried)
        body = self._update(key, staged_at=_now(), saving=None)
        dropped = sorted(set(tags) - kept_ids)
        untagged = sorted(set(metas) - set(tags))
        return {"key": key, "path": path, "saved_to": body["saved_to"], "skip": route["skip"],
                **({"outputs": planned,
                    "outputs_info": {o: {k: metas[o].get(k) for k in ("size", "counts", "truncated", "timing",
                                                                         "from_cast")} for o in kept_ids}}
                   if kept_ids else {}),
                **({"outputs_dropped": dropped} if dropped else {}),
                **({"outputs_untagged": untagged} if untagged else {}),
                **({"routed_by_the_persons_words": by_words} if by_words else {})}

    @staticmethod
    def _owns(prior: dict, key: str, *, legacy: bool = False) -> bool:
        """Is this per-chain draft the one kept conversation `key` made? A draft written before drafts carried a
        key counts only where `legacy` says this save's own `saved_to` led here (a discard), never for a resume."""
        owner = prior.get("key") or (prior.get("staging") or {}).get("key")
        return owner == key if owner else legacy

    def _names(self, record: dict) -> dict:
        """{genesis: marks} for every chain this conversation worked on: its genesis, and the hosts of the
        archive the room holds there (minus hosts another worked-on chain shares)."""
        worked = worked_on(record)
        hosts = {}
        for g, w in worked.items():
            a = self._archive_on(g, w["channels"])
            hosts[g] = self._hosts(a["name"]) if a else set()
        out = {}
        for g in worked:
            shared = set().union(*(h for o, h in hosts.items() if o != g)) if len(hosts) > 1 else set()
            out[g] = {g.lower()} | (hosts[g] - shared)
        return out

    def _hosts(self, archive: str) -> set:
        """The hosts an archive's own endpoints live on (its index, media and relay): a link to one of them
        names that chain as surely as its genesis does."""
        from urllib.parse import urlsplit
        for a in self.books.archives():
            if a["name"] == archive:
                return {h for v in (a.get("endpoints") or {}).values()
                        if isinstance(v, str) and (h := (urlsplit(v).hostname or "").lower())
                        and h not in ("localhost", "127.0.0.1", "::1")}
        return set()

    def _other_names(self, r: dict, whole: dict, route: dict) -> dict:
        """{genesis: lowercase marks} for every OTHER chain this conversation worked on: its genesis, and the hosts
        of the archive the room holds there (minus hosts this chain shares)."""
        names = {g: {g.lower()} for g in worked_on(whole) if g != r["genesis"]}
        mine = self._hosts(r["archive"])
        for o in route["save"]:
            if o["genesis"] != r["genesis"] and o["genesis"] in names:
                names[o["genesis"]] |= self._hosts(o["archive"]) - mine
        return names

    def _refuse_outputs(self, key: str, r: dict, bound: dict, casts: dict, whole: dict, route: dict) -> None:
        """An output that names another chain this conversation worked on cannot be staged in this chain's book.
        Unlike record text it cannot be rewritten: the agent drops it and uploads a version that does not. Names
        the output (by the id the agent holds) and the line."""
        names = self._other_names(r, whole, route)
        if not names:
            return
        for oid, rel in bound.items():
            for where, text in self._cast_view(casts[rel]):
                low = text.lower()
                for g, marks in names.items():
                    if any(m in low for m in marks):
                        raise ConversationError(
                            f"output {oid} names another chain this conversation worked on ({g[:10]}…) in {where} "
                            f"— drop it (converse.py output {key} --drop {oid}), upload a version that does not "
                            "name that chain, and save again; nothing was staged by this check")

    @staticmethod
    def _cast_view(cast: str) -> list:
        """[(where, text)] for what a cast shows: its header's command, title and working folder, and each line of
        its output as the person would read it: the `"o"` events decoded and joined (a name split across two events
        is one name), colour and escape codes removed (one inside a name does not hide it). Line numbers are the
        OUTPUT's, not the file's."""
        rows = cast.split("\n")             # NOT splitlines(): NEL, U+2028 and friends are inside event lines
        try:
            head = json.loads(rows[0])
        except (ValueError, IndexError):
            head = {}
        out = []
        for label, v in (("its command", head.get("command")), ("its title", head.get("title")),
                         ("its working folder", (head.get("mnem") or {}).get("cwd"))):
            if isinstance(v, str) and v:
                out.append((label, v))
        body = []
        for ln in rows[1:]:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, list) and len(ev) >= 3 and ev[1] == "o" and isinstance(ev[2], str):
                body.append(ev[2])
        raw = "".join(body)
        shown = termout.strip_ansi(raw).replace("\r\n", "\n").split("\n")
        for n, line in enumerate(shown, 1):
            out.append((f"line {n} of its output", line))
        # and the rows the viewer DRAWS (cursor moves, overwrites, tabs, wraps), where a name can be composed out of
        # pieces that never sit side by side in the bytes
        width = head.get("width") if isinstance(head, dict) else None
        timing = ((head.get("mnem") or {}).get("timing") if isinstance(head, dict) else None)
        frames = [] if timing == "recorded" and len(body) > 1 else None
        bounds, total = [], 0
        if frames is not None:
            for ev in body:
                total += termout.utf16_len(ev)
                bounds.append(total)
        drawn = termout.drawn_rows(raw, width, bounds, frames)
        for n, row in enumerate(drawn, 1):
            out.append((f"row {n} as the terminal draws it", row))
        # a recorded cast is REPLAYED: a name can be on screen at one moment and overwritten by the next
        seen = set(drawn)
        for fr in frames or []:
            if fr and fr not in seen:
                seen.add(fr)
                out.append(("a frame of its replay", fr))
        return out

    def _refuse_other_chains(self, r: dict, sub: dict, whole: dict, route: dict) -> None:
        """Principal books on different chains can belong to different identities and custodians, so a chain's
        record must not carry another chain this conversation worked on — not in a target (split drops those)
        and not in free text either, which only the agent can rewrite. Refuses naming the chain and the field."""
        others = [g for g in worked_on(whole) if g != r["genesis"]]
        if not others:
            return
        mine = self._hosts(r["archive"])
        names = {g: {g.lower()} for g in others}
        for o in route["save"]:
            if o["genesis"] != r["genesis"]:
                names[o["genesis"]] |= self._hosts(o["archive"]) - mine

        def walk(v, where):
            if isinstance(v, dict):
                for k, x in v.items():
                    yield from walk(x, f"{where}.{k}" if where else k)
            elif isinstance(v, list):
                for i, x in enumerate(v):
                    yield from walk(x, f"{where}[{i}]")
            elif isinstance(v, str):
                yield where, v.lower()
        for where, text in walk(sub, ""):
            if re.fullmatch(r"exchanges\[[0-9]+\]\.person\.text", where):
                continue                # the person's words are kept verbatim: they are routed, never refused
            for g, marks in names.items():
                if any(m in text for m in marks):
                    raise ConversationError(
                        f"the record for {r['archive']} names another chain this conversation worked on "
                        f"({g[:10]}…) in {where} — rewrite that text so it does not, keep the draft again, and "
                        "save again; nothing was staged by this check")

    def _in_book(self, archive: str, book: str, path: str) -> bool:
        """Is `path` pending or anchored in the book?"""
        from .session import _call
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            return any(a.path == path for a in kl.pending_log.actions) or bool(_call(kl.leaf_kuri_at, path))

    def _pending_exactly(self, archive: str, book: str, path: str, extra: frozenset = frozenset()) -> list:
        from content.book_local_types import local_type_path
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            pending = {a.path for a in kl.pending_log.actions}
        if path not in pending:
            raise ConversationError(f"{archive}: {path} was staged by this save but is no longer pending (pushed or "
                                    "unstaged on the review sheet) — discard the draft and keep it again")
        other = sorted(pending - {path, local_type_path(TYPE_NAME)} - set(extra))
        if other:
            raise ConversationError(f"{archive}: other work is staged in the principal book, so the record would "
                                    f"be pushed with it: {', '.join(other[:5])}" + (" …" if len(other) > 5 else "")
                                    + " — push or unstage that first")
        gone = sorted(set(extra) - pending)
        if gone:
            raise ConversationError(f"{archive}: the record is staged but its output(s) are no longer pending "
                                    f"(unstaged on the review sheet?): {', '.join(gone[:5])} — unstage the record "
                                    "too, then discard the draft and keep it again (re-attach the outputs with "
                                    "converse.py output), so it never points at an output the book lacks")
        return sorted(pending)

    def _record_saved(self, key: str, r: dict, path: str, sub: dict, uri: Optional[str],
                      staged: list, carried: Optional[list] = None) -> None:
        with _lock:
            body = self._room_read(key)
            if body is None:
                raise ConversationError(f"the draft {key} was discarded while it was being saved")
            rows = [s_ for s_ in body.get("saved_to") or [] if s_["archive"] != r["archive"]]
            rows.append({"genesis": r["genesis"], "archive": r["archive"], "identity": r["identity"],
                         "book": r["principal_book"], "channel": r["principal_channel"], "path": path,
                         "staged": staged, "uri": uri, "exchanges": len(sub["exchanges"]),
                         **({"persons_words_name_other_chains": carried} if carried else {})})
            body["saved_to"] = rows
            _write_json(os.path.join(self._room_dir(), f"{key}.json"), body)

    def _clear_to_stage(self, archive: str, book: str, path: str, extra: frozenset = frozenset()) -> None:
        from content.book_local_types import local_type_path

        from .session import _call
        with self.staging.stage_lock(archive, book):
            kl, _ = self.staging._kl(archive, book)
            pending = {a.path for a in kl.pending_log.actions}
            other = sorted(pending - {path, local_type_path(TYPE_NAME)} - set(extra))
            if other:
                raise ConversationError(f"{archive}: other work is staged in the principal book, so the record "
                                        f"would be pushed with it: {', '.join(other[:5])}"
                                        + (" …" if len(other) > 5 else "") + " — push or unstage that first")
            if path in pending:
                raise ConversationError(f"{archive}: {path} is already staged in the principal book by another "
                                        "save — push or unstage it first, or pick a new path")
            if _call(kl.leaf_kuri_at, path):
                raise ConversationError(f"{archive}: {path} is already in the principal book — pick a new path")
        prior = self._read(archive, path)
        if prior and (prior.get("staged_at") or prior.get("staging")):
            raise ConversationError(f"{archive}: {path} is already staged — push it first")

    def saved(self, key: str) -> dict:
        """After the pushes: every record is anchored, so each per-archive draft retires, then the kept one."""
        with _lock:
            body = self._room_read(key)
        if body is None or not body.get("staged_at"):
            raise ConversationError(f"the draft {key} has not been staged"
                                    + (" completely — run the same stage again" if body and body.get("saving") else ""))
        done = [self.done(s["archive"], s["path"]) for s in body["saved_to"]]
        with _lock:
            src = os.path.join(self._room_dir(), f"{key}.json")
            if os.path.exists(src):
                os.replace(src, os.path.join(self._room_dir("done"), f"{key}.json"))
            self._drop_outputs_dir(key)         # every chain is anchored: the kept copies have done their job
        return {"key": key, "done": done}
