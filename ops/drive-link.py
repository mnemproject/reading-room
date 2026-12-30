#!/usr/bin/env python3
"""Make a mnemdrive link into a folder of a book — through the RUNNING Reading Room — connecting the book to
mnemdrive first when it is not on it.

    .venv/bin/python ops/drive-link.py --archive <archive> --book <uuid> \\
        --mode upload --folder /uploads/sam --for "Sam" --ttl 30 [--types images,video,documents | --types any]

`--for` is a NAME (the link's record stays in the book; an email is refused). `--types` limits an upload link to
file-type categories (images video audio sidecars documents presentations spreadsheets text — mnemdrive checks
each file's name and contents); left out, an upload link takes the room's default (images, video, audio,
sidecars, documents), and `any` takes any file. The plan says which, and its last line names it explicitly.

WITHOUT --yes IT ONLY PRINTS THE PLAN: which book, whether it is on mnemdrive, which request it would file
(`connect_drive` for a book that is not on mnemdrive, `create_book` with `drive: true` for a new one, or none),
and the link it would make. Nothing is filed and nothing is signed. Its LAST LINE is the command that acts on
exactly that plan: the same arguments plus `--as <identity>` (who the plan acts as) and
`--expect <none|connect_drive|create_book>` (what it would file), every value shell-quoted.

WITH --yes — the person's word, given in chat after they saw the plan — `--as` and `--expect` are required, and
the plan is read again: when it is not the plan they approved (another identity is active, or it would file
something else), nothing is done and the new plan is printed (exit 2). Otherwise it files the request if one is
needed, waits (checking every 15 s, up to --wait seconds) until the custodian has approved it and mnemdrive says
the book is `on`, collects the keys the custodian sealed (a new book only), and asks mnemdrive for the link. The
link is printed ONCE on stdout and nowhere else; it is not written to any file.

    --book B                  a book this room already holds
    --project P --new PURPOSE a new book in project P (id or uuid), made on mnemdrive (`create_book`, drive: true);
                              --label names it (default: the purpose); --namespace /team places it in that
                              namespace (`params.namespace`)

`--namespace` (NS7): the archivist will REQUIRE a namespace on every create_book (NS1b); this carries it on the
ask (`params.namespace`).

A new book asked for before (this room's filed log holds a create_book with the same name and params) is not
asked for twice: the plan says --yes would wait on that ask, or continue its thread once it is settled, or — when
the custodian's reply already names the book — to run again with `--book <uuid>`.

Connecting a book and creating one are chain writes the CUSTODIAN approves: this files the ask in the person's
name and waits; it never approves anything. Once something is filed, a timeout or a room that stops answering
says where things stand and how to resume. Exit codes: 0 done (or plan shown), 2 refused (including a plan that
changed, and an ask the custodian settled without doing it), 3 timed out or interrupted after filing.

A client of the room's own HTTP API (the same routes the browse page uses), like ops/save-folder.py: the room is
the one process that signs and files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
import time
from typing import Any, Callable, Optional
from urllib.parse import quote

POLL_SECONDS = 15
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_BOOK_IN_REPLY = re.compile(r"^book_uuid:\s*([0-9a-f-]{36})\s*$", re.M | re.I)
WAITING = ("pending", "in_progress", "pending-anchor")
#: settled without being done — the room's _SETTLED_REQUEST_STATUSES less `done`
ENDED = ("rejected", "failed", "closed", "answered")
REFUSED_STATES = ("unknown", "unsupported", "unreachable", "unreadable", "no_drive")
EXPECTS = ("none", "connect_drive", "create_book")


def namespace_error(path: str) -> Optional[str]:
    """None when `path` is a namespace path, else what is wrong — the archivist's rule
    (`physical.app_registry.validate_namespace_path`): `/a`, `/a/b-c`; at most 8 lowercase `[a-z0-9-]` segments,
    none empty or all digits; never the root `/`. Checked here so a typo is refused before the plan."""
    if not path.startswith("/") or path == "/":
        return f"{path!r} is not a namespace path (e.g. /team)"
    segs = path[1:].split("/")
    if len(segs) > 8:
        return f"{path!r} is more than 8 levels deep"
    bad = [s for s in segs if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", s) or s.isdigit()]
    return f"{path!r}: {bad[0]!r} is not a namespace segment (lowercase, digits, -; not all digits)" if bad else None


class Refused(Exception):
    """A refusal: said in a sentence, exit 2."""


class Ended(Refused):
    """The custodian settled the ask without doing it: exit 2, with their words."""


def _transient(e: BaseException) -> bool:
    """A room that stopped answering for a moment (a transport error), as opposed to one that said no."""
    return isinstance(e, OSError) or type(e).__module__.split(".")[0] == "httpx"


def params_digest(params: Optional[dict]) -> str:
    """The room's own fingerprint of an ask's params (readingroom.books._params_digest), so a create_book
    asked before is recognised by what was asked."""
    obj = params or {}
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _say(*parts: Any) -> None:
    print(*parts, file=sys.stderr)


class Room:
    """The running room's API. `client` is anything with httpx's `.get(url, params=)` / `.post(url, data=)`."""

    def __init__(self, client, room: str, archive: str):
        self.c, self.room, self.archive = client, room.rstrip("/"), archive
        self.api = f"{self.room}/api/archives/{quote(archive, safe='')}"

    @staticmethod
    def _json(r) -> Any:
        try:
            return r.json()
        except ValueError:
            return {"error": (getattr(r, "text", "") or "")[:300]}

    def get(self, path: str, **params) -> tuple:
        r = self.c.get(self.api + path, params=params or None)
        return r.status_code, self._json(r)

    def post(self, path: str, data: Optional[dict] = None) -> tuple:
        r = self.c.post(self.api + path, data=data or {})
        return r.status_code, self._json(r)

    def ok(self, what: str, got: tuple) -> Any:
        """The body, or Refused — a 5xx included (the wait loop reads those as the room stumbling)."""
        code, body = got
        if code >= 400 or (isinstance(body, dict) and body.get("error")):
            err = body.get("error") if isinstance(body, dict) else body
            raise Refused(f"the room refused {what} ({code}): {err}")
        return body

    # ---- the reads
    def drive(self) -> dict:
        return self.ok("the mnemdrive setting", self.get("/drive", about=0))

    def identity(self) -> Optional[str]:
        code, body = self.get("/identities")
        return body.get("active") if code == 200 and isinstance(body, dict) else None

    def status(self, book: str) -> dict:
        return self.ok("the book's mnemdrive status", self.get(f"/books/{quote(book, safe='')}/drive/status"))

    def requests(self) -> list:
        got = self.ok("the filed requests", self.get("/requests"))
        return got if isinstance(got, list) else []

    def created_book(self, request_uuid: str) -> Optional[str]:
        """The book a `create_book` reply names: the mailbox's reading of the reply, or the request's own
        `result` / `response` window."""
        code, box = self.get("/mailbox")
        if code == 200 and isinstance(box, dict):
            for it in box.get("items") or []:
                if isinstance(it, dict) and it.get("request_uuid") == request_uuid and \
                        isinstance(it.get("created_book"), str) and UUID.match(it["created_book"]):
                    return it["created_book"]
        for row in self.requests():
            if row.get("uuid") != request_uuid:
                continue
            res = row.get("result") if isinstance(row.get("result"), dict) else {}
            if isinstance(res.get("book_uuid"), str) and UUID.match(res["book_uuid"]):
                return res["book_uuid"]
            m = _BOOK_IN_REPLY.search(str(row.get("response") or ""))
            if m and UUID.match(m.group(1)):
                return m.group(1)
        return None


def _words(st: dict) -> str:
    s = st.get("state")
    words = {"on": "on mnemdrive", "key_pending": "connecting (mnemdrive waits for the key)",
             "off": "not on mnemdrive", "unknown": "mnemdrive does not serve this book",
             "no_drive": "no mnemdrive URL is set for this archive",
             "unsupported": "mnemdrive does not report status (an older mnemdrive)",
             "unreachable": "mnemdrive could not be reached", "unreadable": "the status could not be read"}
    out = words.get(s, f"state {s!r}")
    if st.get("reason") and s not in ("on", "off", "key_pending"):
        out += f" — {st['reason']}"
    asked = st.get("asked")
    if isinstance(asked, dict):
        out += f"; asked already ({asked.get('kind')} {str(asked.get('uuid') or '')[:8]}, {asked.get('status')})"
    return out


def _types_words(types: Optional[str]) -> str:
    if not types or types == "any":
        return "any file"
    names = types.split(",")
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _link_words(a) -> str:
    out = f"a {a.ttl}-day {a.mode} link into {a.folder} for {a.who}"
    if a.mode == "upload":
        out += f", taking {_types_words(a.types)}" + ("" if not a.types or a.types == "any" else " only")
    return out


def _resolve_types(a, drive: dict) -> None:
    """An upload link's `--types`, made explicit: left out, the room's default categories (what the Share sheet
    ticks); a room from before the filter offers none, and the link takes any file."""
    if a.mode != "upload" or a.types:
        return
    defaults = [t.get("name") for t in drive.get("file_types") or [] if isinstance(t, dict) and t.get("default")]
    a.types = ",".join(n for n in defaults if isinstance(n, str)) or "any"


def _create_params(a) -> dict:
    p = {"project_uuid" if UUID.match(a.project) else "project_id": a.project, "purpose": a.new, "drive": True}
    if a.namespace:
        p["namespace"] = a.namespace
    return p


def _earlier_create(room: Room, a, req: dict) -> Optional[dict]:
    """The newest create_book this room filed with the same name and params, or None."""
    digest = params_digest(req["params"])
    same = [r for r in room.requests() if isinstance(r, dict) and r.get("kind") == "create_book"
            and r.get("target") == req["target"] and r.get("params_digest") == digest
            and isinstance(r.get("uuid"), str)]
    return max(same, key=lambda r: str(r.get("filed_at") or "")) if same else None


def plan(room: Room, a) -> dict:
    """What would happen — read only. Raises Refused for what cannot happen at all."""
    drive = room.drive()
    if not drive.get("url"):
        raise Refused(f"no mnemdrive URL is set for {room.archive} — set it in the room's Share sheet first")
    who = room.identity()
    _resolve_types(a, drive)
    out = {"drive": drive["url"], "identity": who, "link": _link_words(a), "status": None, "request": None,
           "book": a.book, "follow": None, "made": None, "warn": None}
    if a.book:
        st = room.status(a.book)
        out["status"] = st
        if st.get("state") in REFUSED_STATES:
            raise Refused(f"book {a.book}: {_words(st)} — no link can be made into it from here")
        if st.get("state") == "off" and not (st.get("asked") or {}).get("waiting"):
            out["request"] = {"kind": "connect_drive", "target": a.book,
                              "params": {"reason": a.reason} if a.reason else None}
    else:
        req = {"kind": "create_book", "target": a.label or a.new, "params": _create_params(a)}
        out["request"] = req
        before = _earlier_create(room, a, req)
        if before:
            uuid, status = before["uuid"], before.get("status") or before.get("status_source") or "unknown"
            made = room.created_book(uuid)
            if made:
                out["request"], out["made"] = None, made
                out["warn"] = (f"this room asked for this book before ({uuid[:8]}), and the custodian's reply names "
                               f"it: {made}. Run again with --book {made} — --yes here would not make a second book.")
            elif status in ENDED:
                out["warn"] = (f"this room asked for this book before ({uuid[:8]}, {status}). --yes would continue "
                               f"that thread (a new ask in reply to it) rather than make a second book.")
            else:
                out["request"], out["follow"] = None, uuid
                out["warn"] = (f"this room asked for this book before ({uuid[:8]}, {status}). --yes would wait on "
                               f"that ask rather than file a second one.")
    if out["request"] and not drive.get("connect_supported"):
        raise Refused("this room's archivist predates the connect_drive request — update the room before "
                      "asking for a book on mnemdrive")
    out["expect"] = (out["request"] or {}).get("kind") or "none"
    return out


def show_plan(room: Room, a, p: dict) -> None:
    print(f"Archive:  {room.archive}   mnemdrive: {p['drive']}")
    if a.book:
        print(f"Book:     {a.book}")
        print(f"Status:   {_words(p['status'])}")
    else:
        print(f"Book:     a NEW book “{a.label or a.new}” in project {a.project} (purpose {a.new})"
              + (f" in namespace {a.namespace}" if a.namespace else ""))
        print("Status:   " + (f"made: {p['made']}" if p.get("made") else "not made yet"))
    r = p["request"]
    if r:
        params = f" params {json.dumps(r['params'])}" if r.get("params") else ""
        print(f"Request:  {r['kind']} on {r['target']}{params} — a chain write the custodian approves")
    elif p.get("follow"):
        print(f"Request:  none — waits on the ask already filed ({p['follow']})")
    else:
        print("Request:  none")
    if p.get("warn"):
        print(f"Note:     {p['warn']}")
    print(f"Link:     {p['link']}, signed as {p['identity'] or 'no identity (choose one in the room first)'}")


def resume_line(a, *, identity: Optional[str], expect: Optional[str], book: Optional[str] = None,
                act: bool = True) -> str:
    """The command that acts on a plan — every value shell-quoted. `book` replaces --project/--new/--label
    (a new book the custodian has made); `act=False` is the plan-only form."""
    q = shlex.quote
    parts = ["ops/drive-link.py", "--room", q(a.room), "--archive", q(a.archive)]
    book = book or a.book
    if book:
        parts += ["--book", q(book)]
    else:
        parts += ["--project", q(a.project), "--new", q(a.new)] + (["--label", q(a.label)] if a.label else [])
        if a.namespace:
            parts += ["--namespace", q(a.namespace)]
    parts += ["--mode", q(a.mode), "--folder", q(a.folder), "--for", q(a.who), "--ttl", q(str(a.ttl))]
    if a.mode == "upload" and a.types:
        parts += ["--types", q(a.types)]
    if a.reason:
        parts += ["--reason", q(a.reason)]
    if act:
        parts += ["--as", q(identity or ""), "--expect", q(expect or "none"), "--yes"]
    return " ".join(parts)


def _wait_on(a, room: Room, what: str, check: Callable[[], Optional[Any]], sleep, clock) -> Optional[Any]:
    """Poll `check` every POLL_SECONDS until it answers, or --wait runs out (None)."""
    deadline = clock() + a.wait
    while True:
        got = check()
        if got is not None:
            return got
        if clock() + POLL_SECONDS > deadline:
            return None
        _say(f"  waiting for {what} …")
        sleep(POLL_SECONDS)


def _request_row(room: Room, uuid: str) -> dict:
    return next((r for r in room.requests() if r.get("uuid") == uuid), {})


def _end_if_settled(room: Room, uuid: str, status: Optional[str]) -> None:
    """A status the custodian settled without doing the ask ends the wait, in their words."""
    if status not in ENDED:
        return
    try:
        said = _request_row(room, uuid).get("response")
    except Exception:  # noqa: BLE001 — the words are a courtesy; the status is the fact
        said = None
    raise Ended(f"the custodian's answer to the ask {uuid} is {status}: {said or 'no reason given'}")


def _mint(room: Room, a, book: str, identity: str) -> str:
    data = {"mode": a.mode, "folder": a.folder, "who": a.who, "ttl_days": str(a.ttl), "identity": identity}
    if a.mode == "upload":
        data["types"] = a.types or "any"
    got = room.ok("the link", room.post(f"/books/{quote(book, safe='')}/drive/links", data))
    url = got.get("url") if isinstance(got, dict) else None
    if not isinstance(url, str):
        raise Refused("the room answered without a link")
    return url


def run(room: Room, a, *, sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> int:
    try:
        p = plan(room, a)
    except Refused as e:
        _say(f"drive-link: {e}")
        return 2
    if not a.yes:
        show_plan(room, a, p)
        print()
        if p.get("made"):
            print("Nothing was filed and no link was made. Plan it again for the book the custodian made:")
            print(resume_line(a, identity=None, expect=None, book=p["made"], act=False))
        else:
            print("Nothing was filed and no link was made. Once the person has said so, run:")
            print(resume_line(a, identity=p["identity"], expect=p["expect"]))
        return 0
    # --yes: only the plan the person approved
    if p["identity"] != a.as_ or p["expect"] != a.expect:
        why = []
        if p["identity"] != a.as_:
            why.append(f"the room now acts as {p['identity'] or 'no identity'}, not {a.as_}")
        if p["expect"] != a.expect:
            why.append(f"it would now file {p['expect']}, not {a.expect}")
        _say(f"drive-link: this is not the plan that was approved ({'; '.join(why)}) — nothing was done. "
             f"The plan now:")
        show_plan(room, a, p)
        print()
        print(resume_line(a, identity=p["identity"], expect=p["expect"]))
        return 2
    if p.get("made"):
        _say(f"drive-link: {p['warn']}")
        return 2
    identity = a.as_
    book, req = a.book, p["request"]
    request_uuid = p.get("follow")
    show_plan(room, a, p)
    try:
        if book and p["status"].get("state") == "on":
            print(_mint(room, a, book, identity))
            return 0
        if req and req["kind"] == "connect_drive":
            data = {"reason": a.reason or "", "identity": identity}
            filed = room.ok("the connect_drive ask", room.post(f"/books/{quote(book, safe='')}/drive/connect", data))
            request_uuid = filed.get("uuid")
            _say(f"Filed connect_drive {request_uuid} — the custodian approves it.")
        elif req and req["kind"] == "create_book":
            filed = room.ok("the create_book ask", room.post("/requests", {
                "kind": "create_book", "target": req["target"], "params": json.dumps(req["params"]),
                "label": req["target"], "description": f"a new {a.new} book, on mnemdrive", "identity": identity}))
            request_uuid = filed.get("uuid")
            _say(f"Filed create_book {request_uuid} (drive: true) — the custodian approves it.")
        elif book:
            request_uuid = ((p["status"] or {}).get("asked") or {}).get("uuid")
    except Refused as e:
        _say(f"drive-link: {e}")
        return 2
    # FILED (or following an ask already filed): from here a room that stumbles is not a refusal — the ask
    # stands with the custodian, so say where things are and how to pick it up again
    try:
        if not book:
            # a NEW book: its uuid comes from the custodian's reply
            def made() -> Optional[str]:
                row = _request_row(room, request_uuid)
                _end_if_settled(room, request_uuid, row.get("status"))
                return room.created_book(request_uuid)
            book = _wait_on(a, room, "the custodian to make the book", made, sleep, clock)
            if not book:
                return _stand(room, a, None, request_uuid, f"waited {a.wait} s and the custodian has not made the "
                                                           f"book yet. Nothing more was done.")
            _say(f"The custodian made book {book}.")
        new_book = a.book is None

        def on() -> Optional[bool]:
            if new_book:
                room.post("/collect-keys")           # a key the custodian sealed to this person, unwrapped
            st = room.status(book)
            asked = st.get("asked") if isinstance(st.get("asked"), dict) else {}
            if request_uuid and asked.get("uuid") == request_uuid:
                _end_if_settled(room, request_uuid, asked.get("status"))
            return True if st.get("state") == "on" else None
        if not _wait_on(a, room, "the book to be on mnemdrive", on, sleep, clock):
            return _stand(room, a, book, request_uuid, f"waited {a.wait} s and the book is not on mnemdrive yet. "
                                                       f"Nothing more was done.")
    except Ended as e:
        _say(f"drive-link: {e}")
        return 2
    except Exception as e:  # noqa: BLE001 — a Refused GET, a 5xx or a transport error, after filing
        if not (isinstance(e, Refused) or _transient(e)):
            raise
        return _stand(room, a, book, request_uuid, f"the room stopped answering while waiting ({e}). "
                                                   f"The ask stands; nothing more was done.")
    try:
        print(_mint(room, a, book, identity))
    except Refused as e:
        _say(f"drive-link: {e}")
        return 2
    return 0


def _stand(room: Room, a, book: Optional[str], request_uuid: Optional[str], headline: str) -> int:
    """Where things stand, and the command that picks them up again — exit 3. Every read here may fail too."""
    _say(f"drive-link: {headline}")
    if request_uuid:
        try:
            row = _request_row(room, request_uuid)
            _say(f"  the ask {request_uuid} is {row.get('status') or row.get('status_source') or 'not read yet'}")
        except Exception as e:  # noqa: BLE001
            _say(f"  the ask {request_uuid}: its status could not be read ({e})")
    if book:
        try:
            _say(f"  book {book}: {_words(room.status(book))}")
        except Exception as e:  # noqa: BLE001
            _say(f"  book {book}: its status could not be read ({e})")
        _say(f"  to resume: {resume_line(a, identity=a.as_, expect='none', book=book)}")
    else:
        _say("  to resume once the custodian has made it: run again with --book <the uuid their reply names> "
             "(the room's mailbox shows it), or with the same arguments — the plan then waits on this ask:")
        _say(f"  {resume_line(a, identity=a.as_, expect='none')}")
    return 3


def parse(argv=None):
    ap = argparse.ArgumentParser(prog="drive-link", description=__doc__.split("\n\n")[0])
    ap.add_argument("--archive", required=True, help="the archive's name on this machine")
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--book", help="a book this room holds (uuid)")
    which.add_argument("--project", help="for a NEW book: the project (id or uuid) it belongs to")
    ap.add_argument("--new", metavar="PURPOSE", help="with --project: the new book's purpose (e.g. data)")
    ap.add_argument("--label", help="with --new: the new book's name (default: the purpose)")
    ap.add_argument("--namespace", help="with --new: the namespace path the new book is placed in (/team)")
    ap.add_argument("--mode", required=True, choices=("read", "upload"))
    ap.add_argument("--folder", required=True, help="the folder in the book the link opens (never /)")
    ap.add_argument("--for", dest="who", required=True, help="who the link is for: a NAME, recorded with it")
    ap.add_argument("--types", default=None,
                    help="upload links: file-type categories, comma-separated (images,video,audio,sidecars,"
                         "documents,presentations,spreadsheets,text), or `any`; default: the room's default")
    ap.add_argument("--ttl", type=int, required=True, choices=(1, 30, 90), help="days the link lasts")
    ap.add_argument("--reason", default=None, help="for connect_drive: why, for the custodian (optional)")
    ap.add_argument("--yes", action="store_true", help="act — only on the person's word, after the plan")
    ap.add_argument("--as", dest="as_", metavar="IDENTITY",
                    help="with --yes (required): the identity the approved plan acts as (from its last line)")
    ap.add_argument("--expect", choices=EXPECTS,
                    help="with --yes (required): what the approved plan files (from its last line)")
    ap.add_argument("--wait", type=int, default=1800, help="seconds to wait for the custodian (default 1800)")
    ap.add_argument("--room", default=os.environ.get("READING_ROOM_URL", "http://127.0.0.1:8377"),
                    help="the running Reading Room (default $READING_ROOM_URL or http://127.0.0.1:8377)")
    a = ap.parse_args(argv)
    if a.project and not a.new:
        ap.error("--project needs --new PURPOSE (the new book's purpose)")
    if a.book and (a.new or a.label or a.namespace):
        ap.error("--new/--label/--namespace make a new book; use them with --project, not --book")
    if a.namespace is not None:
        err = namespace_error(a.namespace)
        if err:
            ap.error(f"--namespace: {err}")
    a.folder = "/" + a.folder.strip().strip("/")
    if a.folder == "/":
        ap.error("a link opens a folder, never the whole book — name one with --folder")
    a.who = a.who.strip()
    if "@" in a.who:
        ap.error("--for is a name, not an email: the link's record stays in the book")
    if a.types is not None:
        if a.mode != "upload":
            ap.error("--types is for an upload link")
        a.types = ",".join(t.strip().lower() for t in a.types.split(",") if t.strip()) or None
        if a.types and "any" in a.types.split(",") and a.types != "any":
            ap.error("--types is `any` or a list of categories, not both")
    if a.yes and not (a.as_ and a.expect):
        ap.error("--yes acts on a plan the person approved: give --as and --expect from the plan's last line")
    a.room = a.room.rstrip("/")
    return a


def main(argv=None, *, client=None, sleep=time.sleep, clock=time.monotonic) -> int:
    a = parse(argv)
    room_url = a.room.rstrip("/")
    if client is None:
        import httpx
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from _asleep import WaitForChain  # noqa: E402 - beside this script
        # the room's guard wants a same-origin signal on every write; this client IS the room's origin
        client = httpx.Client(timeout=httpx.Timeout(30.0, read=300.0), headers={"Origin": room_url},
                              transport=WaitForChain())
    return run(Room(client, room_url, a.archive), a, sleep=sleep, clock=clock)


if __name__ == "__main__":
    sys.exit(main())
