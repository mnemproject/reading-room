"""SEE WORK (machine-agents design §3.2 step 1, WK1): where an agent's work comes from, and only from there.

An agent never starts from work nobody gave it. On each run, on EACH codebook its environment is wired to and nowhere else
(readingroom/agent_hygiene.py `wired`), it lists:

  (a) issues assigned to its own address,
  (b) its own open PRs whose latest review says `changes`,
  (c) pointer messages from its inbox lane naming a codebook and a PR or issue number (closed shape, no content).

The reading itself is done by an injected `CodebookTools` (the archivist's `ops/codebook-issue.py list --assignee` and
`ops/codebook-pr.py list`/`show`, wrapped by the caller): this module wires no subprocess of its own and reads no key. PR and
issue TEXT is untrusted data and never travels in a `WorkItem`: it carries a kind, a codebook name, a number and a state, and
the daily report lists the same, never a title or a body (§3.2 step 6, §3.4).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional, Protocol

from . import agent_hygiene as hyg

_POINTER_KEYS = {"codebook", "kind", "number", "reason"}
_REASON_RE = re.compile(r"^[^\n\r]{0,140}\Z")


class CodebookTools(Protocol):
    """What the agent's processor reads through. `remote` is `mnem::<deployment>/ch<N>/<path>`."""

    def issues_assigned(self, remote: str, address: str) -> Iterable[dict]: ...   # [{number, status}]
    def open_prs(self, remote: str) -> Iterable[dict]: ...                          # [{number, opened_by, status, latest_verdict}]


@dataclass(frozen=True)
class WorkItem:
    kind: str           # issue | pr
    codebook: str       # the environment's name for it
    number: int
    state: str          # assigned | changes-requested | pointed
    source: str         # assigned | own-pr | inbox
    ref: str            # runs/<ref>/ name

    def link(self) -> str:
        return f"{self.codebook}#{self.kind}-{self.number}"


def _ref(kind: str, number: int) -> str:
    return f"{kind}-{number}"


def _num(v) -> Optional[int]:
    return v if type(v) is int and 0 < v < 10 ** 9 else None


def parse_pointer(msg: dict) -> Optional[dict]:
    """The closed pointer shape: exactly {codebook, kind: issue|pr, number, reason?}. Anything else (extra keys, text beyond a
    one-line reason) is not a pointer and is ignored: a message points, it never carries work."""
    if not isinstance(msg, dict) or not {"codebook", "kind", "number"} <= set(msg) or set(msg) - _POINTER_KEYS:
        return None
    n = _num(msg["number"])
    reason = msg.get("reason", "")
    if msg["kind"] not in ("issue", "pr") or n is None or not isinstance(msg["codebook"], str) \
            or not isinstance(reason, str) or not _REASON_RE.match(reason):
        return None
    return {"codebook": msg["codebook"], "kind": msg["kind"], "number": n}


def see_work(env_dir: str, address: str, tools: CodebookTools, *, inbox: Iterable[dict] = ()) -> list[WorkItem]:
    """The work this agent was given, on wired codebooks only, de-duplicated, in a stable order. A revoked environment sees
    none (`HygieneError`). A codebook the tools fail on is skipped, not fatal: one unreachable book stops nothing else."""
    hyg.assert_may_work(env_dir)
    wired = hyg.wired(env_dir)                    # name -> remote
    by_remote = {r: n for n, r in wired.items()}
    found: dict[tuple, WorkItem] = {}

    def add(kind: str, name: str, number: int, state: str, source: str) -> None:
        found.setdefault((name, kind, number), WorkItem(kind, name, number, state, source, _ref(kind, number)))

    for name in sorted(wired):
        remote = wired[name]
        try:
            for i in tools.issues_assigned(remote, address):
                n = _num(i.get("number"))
                if n is not None and i.get("status") in ("open", "triaged", "in_progress"):
                    add("issue", name, n, "assigned", "assigned")
            for p in tools.open_prs(remote):
                n = _num(p.get("number"))
                if n is not None and p.get("opened_by") == address and p.get("status") == "open" \
                        and p.get("latest_verdict") == "changes":
                    add("pr", name, n, "changes-requested", "own-pr")
        except Exception:  # noqa: BLE001 - one book failing is not the run failing
            continue
    for msg in inbox:
        ptr = parse_pointer(msg)
        if ptr is None:
            continue
        # a pointer names a codebook by its environment name or its remote; one this environment is not wired to is ignored
        name = ptr["codebook"] if ptr["codebook"] in wired else by_remote.get(ptr["codebook"])
        if name is not None:
            add(ptr["kind"], name, ptr["number"], "pointed", "inbox")
    return sorted(found.values(), key=lambda w: (w.codebook, w.kind, w.number))


def report_lines(touched: Iterable[WorkItem]) -> list[dict]:
    """The daily `report` entries (§2.4): number, codebook, state, link. NO title, body, comment or path."""
    return [{"codebook": w.codebook, "kind": w.kind, "number": w.number, "state": w.state, "link": w.link()}
            for w in touched]
