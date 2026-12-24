"""N6: "Your folder", where a new person's own namespace is shown on the home (Archivist setup plan §3A.6, build row N6).

After joining, the home shows **Your folder: parann/<archive>/<slug>/**. The room reads the person's SEAT (the namespace tree's own
seat on each namespace, proved by the chain's member sets) and picks the ONE namespace they are an ACTANT of directly under
`parann/<archive>/`. It links the folder's page and, when the folder holds exactly one book the person may write in, "Upload here".
It does NOT claim to set any upload default: no upload path reads this answer.

STATES. Only a promise with EVIDENCE is made; otherwise nothing is drawn:
  * `ready`       exactly one namespace under `/parann/<archive>` where the person is an actant, the chain read.
  * `several`     more than one: none is chosen; each is listed as a link.
  * `being_made`  ONLY when the chain was read, the person holds no actant seat directly under `/parann/<archive>` AND an invite names
                  a folder under it: `unconfirmed[].invited_as` (member sets not read for it), or `invited[]` with `seat_known` true,
                  no seat and `granted_as` actant (read, and no seat yet). A listener grant promises no folder.
  * `none`        everything else, drawn as nothing: an archive with no `parann/` (every existing tenant: nothing changes until the
                  person says so, §6.3), a person who writes elsewhere, an actant of the parent itself, a room name that is not a
                  slug, no namespace service, an unread or unbuilt tree, a listener-only seat, an archived folder (the home drops
                  archived namespaces, so it cannot be told from no folder). Never a promise, never an error.

PURE: reads the `by_namespace` answer the home already built; reads no chain, writes nothing, never signs.
"""
from __future__ import annotations

import re
from typing import Any, Optional

ROOT = "parann"
BEING_MADE = "Your folder is being made: your invitation named it and your custodian has not finished it yet. Nothing needs doing."
SEVERAL = "You have more than one folder here, so none is chosen for you."
_SEGMENT = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)


def parent(archive: str) -> str:
    return f"/{ROOT}/{archive}"


def _under(path: Any, parent_path: str) -> bool:
    """`path` is a direct child of `parent_path` (one more segment)."""
    return (isinstance(path, str) and path.startswith(parent_path + "/") and path != parent_path + "/"
            and "/" not in path[len(parent_path) + 1:])


def _writable_books(group: dict) -> list:
    return [b for b in group.get("books") or [] if isinstance(b, dict) and b.get("seat") == "actant"
            and isinstance(b.get("uuid"), str) and b["uuid"] and b.get("has_key") is not False]


def view(archive: str, by_namespace: Optional[dict], error: Optional[str] = None) -> dict:
    """What the home draws for "Your folder". `by_namespace` is `home_groups`' answer (None when the tree was not built;
    `error` is why). Never raises, never an error state; `none` draws nothing."""
    def none(why: str) -> dict:
        return {"state": "none", "why": why, "archive": archive}

    if not isinstance(archive, str) or not _SEGMENT.fullmatch(archive) or len(archive) > 40:
        return none("the archive's name here is not a folder-name")
    p = parent(archive)
    if not isinstance(by_namespace, dict):
        return none("the namespace tree was not read" + (f" ({error})" if error else ""))
    if by_namespace.get("source") != "chain":
        return none("the chain was not read, so no seat is proved")
    groups = [g for g in by_namespace.get("groups") or [] if isinstance(g, dict) and _under(g.get("path"), p)]
    # `found`: known only from the chain's list of my seats. Nobody named it to this person, so it is not "your folder"
    mine = [g for g in groups if g.get("seat") == "actant" and g.get("seat_known") and not g.get("found")]
    if not mine:
        # an actant of the parent (or of anything above it) is seated over the whole folder: nothing is being made for them
        for a in by_namespace.get("groups") or []:
            ap = a.get("path") if isinstance(a, dict) else None
            if (isinstance(ap, str) and a.get("seat") == "actant" and a.get("seat_known")
                    and (p == ap.rstrip("/") or p.startswith(ap.rstrip("/") + "/"))):
                return none("a seat over " + p[1:] + " itself, so no folder is being made")
        named = [u for u in by_namespace.get("unconfirmed") or [] if isinstance(u, dict) and _under(u.get("path"), p)
                 and u.get("invited_as")]
        # the window "joined, the invite names the folder, the seat is not given yet": the chain's member sets WERE read
        # (`seat_known`), the person holds no seat on it, and the invite's grant named it as an ACTANT folder
        named += [u for u in by_namespace.get("invited") or [] if isinstance(u, dict) and _under(u.get("path"), p)
                  and u.get("seat_known") is True and u.get("seat") is None and u.get("granted_as") == "actant"]
        if named:
            return {"state": "being_made", "why": "an invite names a folder under " + p[1:], "words": BEING_MADE,
                    "archive": archive}
        return none("no seat, and no invite naming a folder, under " + p[1:])
    if len(mine) > 1:
        return {"state": "several", "why": "more than one actant namespace", "words": SEVERAL, "archive": archive,
                "folders": [{"path": g["path"][1:] + "/", "namespace": g["path"]} for g in sorted(mine, key=lambda g: g["path"])]}
    g = mine[0]
    books = _writable_books(g)
    book = ({"uuid": books[0]["uuid"], "label": books[0].get("label"), "channel": books[0].get("channel")}
            if len(books) == 1 else None)
    return {"state": "ready", "path": g["path"][1:] + "/", "namespace": g["path"], "channel": g.get("channel"),
            "book": book, "archive": archive, "words": f"Your folder: {g['path'][1:]}/"}
