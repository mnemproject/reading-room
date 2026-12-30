"""Machine mail: this machine's own mailbox, one part of the room's inbox processing.

Each identity x archive this room holds may have ONE mailbox: a name, and the book its mail travels through (the
person's MAIL BOOK once this identity has one (`mail_book`: machines with an address each, all writers on it), else the
identity's PRINCIPAL book, which only machines sharing that identity can write to). The room asks for it
(`status()["ask"]`), the person sets it up once, and what arrives is a task in the same list as every other task
(`inbox_automation`, kind `machine`).

IN THE BOOK: `/machines/<name>.md` (one card per machine) and `/mail/<to>/YYYY/MM/DD/<HHMMSS>-<from>-<random>.md` (one
per message; a day's messages is the widest folder). ON THIS MACHINE: `machine-mail.json` in the identity's own folder
(0600, no key in it): the name, the trusted addresses, what was read.

WHO SENT IT. The `from` in a message is only a claim. A message opens when the commit that added it carries a valid
signature by the address the person trusts HERE, NOW, for that name; otherwise it is `held`, with the reason, and its text
is not even fetched. Trust is judged at every read, so taking it away closes what it had opened. A name card is a claim
too. The custodian's directory label for an address (`address_kinds`, the nickname it answers for an address co-seated
with this one) is shown beside it, so a machine is found by its label; it informs the person's trust, never replaces it.

ONE BAD FILE COSTS ONLY ITSELF. Reading the commits files what was addressed here and moves on; a text that cannot be
fetched is listed with the reason and tried again at the next read, and one that is not a message stays held.

ONE ADDRESS, TWO MACHINES. Machines acting as one identity sign alike: a signature then proves the mail is from one of
them, not which. The directory gives an address one label, so such machines are told apart by their cards only.

THE MAIN MACHINE. Machines sharing one identity share its requests and email too. Only a mailbox marked `main` takes
those as tasks; the others leave them, so no task is done twice. It is this machine's own setting: the room cannot see
the other machine's, and suggests `main` only while the book has no card of another machine with the same address.

PUSHING. Every message is a permanent, signed commit. It is staged and left for review unless the person allowed pushes
for this mailbox (`allow_push`: messages to trusted machines, in this one book). Nothing but the message is ever pushed:
with anything else staged in the book, sending refuses. NOT SEALED to the recipient: whoever can read the book can read
the mail. LOOPS: a thread ends at MAX_TURNS messages.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Optional

from .address_kinds import lane_labels
from .session import JoinError

STATE_FILE = "machine-mail.json"
MAX_TURNS = 12
MAX_BODY = 20_000
PAGE = 50
NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?\Z")
CARD = re.compile(r"^/machines/([a-z0-9-]+)\.md\.yobj\Z")
MAIL = re.compile(r"^/mail/(?P<to>[a-z0-9-]+)/\d{4}/\d\d/\d\d/(?P<id>\d{6}-[a-z0-9-]+-[0-9a-f]{8})\.md\.yobj\Z")
FIELDS = ("from", "to", "sent_at", "subject", "thread", "turn", "in_reply_to")


def verified_signer(commit: dict) -> Optional[str]:
    """The address that signed this commit, or None when the signature does not verify."""
    from content.commit import verify_commit_signature

    from .history import _sr25519_verify
    signer = commit.get("signer")
    if not isinstance(signer, str) or verify_commit_signature(commit, _sr25519_verify) is not True:
        return None
    return signer


def compose(head: dict, body: str) -> bytes:
    lines = [f"{k}: {json.dumps(head[k], ensure_ascii=False)}" for k in FIELDS if head.get(k) is not None]
    return ("---\n" + "\n".join(lines) + "\n---\n\n" + body.strip() + "\n").encode()


def parse(raw: bytes) -> tuple:
    """(head, body) of a message; ValueError when it is not one."""
    text = raw.decode("utf-8")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError("no message header")
    top, body = text[4:].split("\n---\n", 1)
    head: dict = {}
    for line in top.split("\n"):
        key, sep, value = line.partition(": ")
        if not sep or key not in FIELDS or key in head:
            raise ValueError("a header line is not one of a message's")
        head[key] = json.loads(value)
    for key in ("from", "to", "sent_at", "thread"):
        if not isinstance(head.get(key), str):
            raise ValueError(f"the header has no {key}")
    if type(head.get("turn")) is not int or head["turn"] < 1:
        raise ValueError("the header has no turn")
    return head, body.strip()


def suggest_name(label: Any) -> str:
    """A machine name from the label this machine joined with (its directory nickname)."""
    s = re.sub(r"[^a-z0-9]+", "-", str(label or "").lower()).strip("-")[:32].strip("-")
    return s if NAME.match(s) else ""


class MachineMail:
    def __init__(self, join, mailbox, staging, browse, history, graph, *,
                 nickname: Callable[[str], Optional[str]] = lambda _a: None,
                 address_kinds: Optional[Callable[[str, list], dict]] = None,
                 seated: Optional[Callable[[str, str], list]] = None,
                 mail_book: Callable[[str], Optional[str]] = lambda _a: None):
        self.join, self.mailbox, self.staging = join, mailbox, staging
        self.browse, self.history, self.graph = browse, history, graph
        self._nickname, self._kinds, self._seated = nickname, address_kinds, seated
        self._mail_book = mail_book
        self._lock = threading.RLock()      # this file's own read-modify-write ONLY: never held over a chain or store read
        self._answering: set = set()        # (state file, message) being answered now: one answer each

    # ------------------------------------------------------------ this machine's own file

    def _path(self, archive: str) -> str:
        return os.path.join(self.join.workspace(archive), STATE_FILE)

    def _load(self, archive: str) -> dict:
        try:
            with open(self._path(archive), encoding="utf-8") as f:
                s = json.load(f)
        except FileNotFoundError:
            return {}
        except (ValueError, UnicodeDecodeError):
            raise JoinError(f"{archive}: this machine's mailbox file cannot be read; it was left as it is") from None
        return s if isinstance(s, dict) else {}

    def _save(self, archive: str, s: dict) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(self._path(archive), json.dumps(s, indent=1), mode=0o600)

    def _box(self, archive: str) -> dict:
        s = self._load(archive)
        if not s.get("name"):
            raise JoinError(f"{archive}: this machine has no mailbox yet: set it up first")
        return s

    def _address(self, archive: str) -> str:
        addr = self.join.address(archive)
        if not addr:
            raise JoinError(f"{archive}: this identity has no address yet")
        return addr

    # ------------------------------------------------------------ status, set-up

    def configured(self, archive: str) -> bool:
        return bool(self._load(archive).get("name"))

    def is_main(self, archive: str) -> bool:
        """True unless this machine's mailbox says another machine takes the shared mail (no mailbox: as before)."""
        s = self._load(archive)
        return not s.get("name") or bool(s.get("main"))

    def status(self, archive: str, *, main: bool = False) -> dict:
        """`main`: also work out whether a new mailbox here would be the main one. That reads every card, so a page asks
        for it only when its form is on screen; without it the suggestion's `main` is None."""
        s = self._load(archive)
        out = {"archive": archive, "configured": bool(s.get("name")), "dismissed": bool(s.get("dismissed")),
               "address": self.join.address(archive)}
        if out["configured"]:
            return {**out, **{k: s.get(k) for k in ("name", "book", "main", "allow_push")},
                    "mail_book": self._shared_book(archive), "review": f"/review/{archive}/{s['book']}"}
        try:
            book = self._shared_book(archive) or self.mailbox.principal(archive)["book"]
            taken = self._cards(archive, book)
        except JoinError as e:                # no principal book yet: there is nothing to set up, so nothing is asked
            return {**out, "suggested": None, "why": str(e)}
        return {**out, "suggested": {"name": suggest_name(self._nickname(archive)), "book": book,
                                     "main": not self._shares(archive, book, "") if main else None,
                                     "machines": taken}}

    def _shared_book(self, archive: str) -> Optional[str]:
        try:
            return self._mail_book(archive)
        except JoinError:           # its own file is damaged: the mail book part of the page says so, this mailbox works
            return None

    def setup(self, archive: str, book: str, name: str, *, main: Optional[bool] = None, reuse: bool = False,
              leave: bool = False) -> dict:
        """Name this machine's mailbox in `book` and STAGE its card, unless the book has it. Nothing is pushed. `main` left
        out keeps this machine's setting, or for a new mailbox is true only while no other machine of this ADDRESS has a card. A card this
        address already has under that name is taken over only with `reuse` (two machines may share the address); its mail
        is then read from the start, and what this name already answered counts as done. A mailbox that
        changes its book or its name stops reading what was sent to the old one, so messages still open there refuse it
        unless the person says `leave`."""
        if not NAME.match(name or ""):
            raise JoinError("a machine name is lower-case letters, digits and hyphens, 32 at most")
        old, addr = self._load(archive), self._address(archive)
        same = (old.get("name"), old.get("book")) == (name, book)
        if old.get("name") and not same and not leave:
            try:
                waiting = self.inbox(archive)
            except JoinError as e:
                raise JoinError(f"this machine's mailbox cannot be read now ({e}), so whether mail is still open in it is "
                                "not known: try later, or say any may stay behind (leave)") from e
            if waiting:
                raise JoinError(f"{len(waiting)} message(s) are still open in this machine's mailbox and would no longer be "
                                "read: answer or close them first, or say they may stay behind (leave)")
        cards, card, staged = self._cards(archive, book), f"/machines/{name}.md.yobj", None
        if main is None:
            main = (bool(old.get("main")) if old.get("name")
                    else not self._shares(archive, book, name))
        if name in cards:
            if not same and self._card_address(archive, book, name) != addr:
                raise JoinError(f"{name} is another machine's name in this book: choose another")
            if not same and not reuse:
                raise JoinError(f"your address already has a mailbox named {name} in this book: if this is that "
                                "machine, confirm it (reuse); if not, choose another name")
        else:
            staged = card
            if card not in self.staging.staged_paths(archive, book):
                text = f"# {name}\n\nMachine `{name}` reads its mail at `/mail/{name}/`.\n\nAddress: `{addr}`\n"
                self.staging.upload(archive, book, "/machines", f"{name}.md", text.encode())
        # nothing can be addressed to a machine before it has a card: a new name starts from the book as it is now
        rows = [] if same or reuse else self.history.commits(archive, book, limit=1)["rows"]
        with self._lock:
            old = self._load(archive)
            keep = old if old.get("book") == book else {}
            fresh = {"cursor": rows[0]["kuri"] if rows else None, "messages": {}}
            self._save(archive, {"name": name, "book": book, "main": main, "peers": keep.get("peers") or {},
                                 "allow_push": bool(keep.get("allow_push")),
                                 **({k: old[k] for k in fresh} if same else fresh)})
        return {**self.status(archive), "staged": staged}

    def configure(self, archive: str, *, main: Optional[bool] = None, allow_push: Optional[bool] = None) -> dict:
        """The PERSON's two settings."""
        with self._lock:
            s = self._box(archive)
            if main is not None:
                s["main"] = bool(main)
            if allow_push is not None:
                s["allow_push"] = bool(allow_push)
            self._save(archive, s)
        return self.status(archive)

    def dismiss(self, archive: str, dismissed: bool = True) -> dict:
        """The person's "not on this machine": the question is not asked again here."""
        with self._lock:
            self._save(archive, {**self._load(archive), "dismissed": bool(dismissed)})
        return self.status(archive)

    # ------------------------------------------------------------ the other machines

    def _cards(self, archive: str, book: str) -> list:
        names, cursor = [], None
        while True:
            page = self.browse.list_folder(archive, book, "/machines/", cursor)
            names += [m[1] for e in page["entries"] if (m := CARD.match(e.get("path") or ""))]
            cursor = page.get("next_cursor") or None
            if not cursor:
                return sorted(names)

    def _file(self, archive: str, book: str, path: str, kuri: Optional[str] = None) -> bytes:
        """The file a record holds. ValueError when it holds none, or one no message could be."""
        rec = self.browse.read_record(archive, book, path, kuri)
        digest = re.search(r"/([0-9a-f]{64})\.ydata$", str((rec.get("source") or {}).get("ypath")))
        if not digest:
            raise ValueError("the record holds no file")
        data, _ = self.browse.read_kuri_bytes(archive, book, f"blake3://{digest[1]}")
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("the file is too large")
        return bytes(data)

    def _shares(self, archive: str, book: str, name: str) -> bool:
        """Whether another machine than `name` acts as this same address, and so gets the same requests and email: its
        card is in `book` or, set up before there was a mail book, in the principal book. What cannot be read counts as
        one: two machines doing the same task is worse than being asked who is main. Machines of one address are often
        suggested one name, so a card called `name` is this machine's own only in `book`."""
        mine, books = self._address(archive), [book]
        try:
            books.append(self.mailbox.principal(archive)["book"])
        except JoinError:
            pass                                    # no principal book: no machine set up in one
        try:
            return any(self._card_address(archive, b, n) in (None, mine)
                       for b in dict.fromkeys(books) for n in self._cards(archive, b) if (b, n) != (book, name))
        except JoinError:
            return True

    def _card_address(self, archive: str, book: str, name: str) -> Optional[str]:
        try:
            text = self._file(archive, book, f"/machines/{name}.md.yobj").decode("utf-8")
        except (ValueError, JoinError):         # one unreadable card names no address; the other machines still show
            return None
        m = re.search(r"^Address: `([1-9A-HJ-NP-Za-km-z]{47,49})`$", text, re.M)
        return m[1] if m else None

    def peers(self, archive: str) -> dict:
        """The machines this one can find: every card in the mail book, and every address seated on it that the custodian
        labels as a machine. `label` is the directory's; `has_mailbox` says whether it can be written to."""
        s = self._box(archive)
        rows, note = {}, None
        for n in self._cards(archive, s["book"]):
            rows[n] = {"name": n, "address": self._card_address(archive, s["book"], n), "has_mailbox": True}
        for n, trusted in s["peers"].items():       # trusted before its card is here: known by the address the person gave
            rows.setdefault(n, {"name": n, "address": trusted, "has_mailbox": False})
        try:
            seated = list(self._seated(archive, s["book"])) if self._seated else []
        except Exception as e:  # noqa: BLE001 — the list of seats is an extra: the cards still stand
            seated, note = [], "who else sits on this book could not be read: " + (
                str(e) if isinstance(e, JoinError) else type(e).__name__)
        known = {r["address"] for r in rows.values()}
        addresses = list(dict.fromkeys([a for a in known if a] + seated))
        answers = self._kinds(archive, addresses) if self._kinds and addresses else {}
        for a in seated:
            label = lane_labels(answers.get(a)).get("nickname")
            if a not in known and label and answers[a].get("kind") == "machine":
                rows[f"{label} {a}"] = {"name": label, "address": a, "has_mailbox": False}
        out = []
        for key, r in rows.items():
            ans = answers.get(r["address"]) or {}
            label = lane_labels(ans)
            out.append({**r, "this_machine": r["has_mailbox"] and r["name"] == s["name"],
                        "label": label.get("nickname"), "person": label.get("slug"),
                        "checking": ans.get("kind") == "checking",
                        "trusted": s["peers"].get(key)})     # a seat that only shares a trusted name is keyed apart
        return {"machines": sorted(out, key=lambda r: (not r["this_machine"], r["name"])), "note": note,
                "checking": any(r["checking"] for r in out)}

    def trust(self, archive: str, name: str, address: str) -> dict:
        """The PERSON's word that mail signed by `address` is `name`'s."""
        from content.directory_machine import is_key_address
        with self._lock:
            s = self._box(archive)
            if not NAME.match(name or "") or not is_key_address(address):
                raise JoinError("trust takes a machine's name and its address")
            if name == s["name"]:
                raise JoinError(f"{name} is this machine")
            s["peers"][name] = address
            self._save(archive, s)
        return {"name": name, "address": address, "trusted": True}

    def untrust(self, archive: str, name: str) -> dict:
        with self._lock:
            s = self._box(archive)
            if s["peers"].pop(name, None) is None:
                raise JoinError(f"{name} is not a trusted machine here")
            self._save(archive, s)
        return {"name": name, "trusted": False}

    def check_processor_push(self, archive: str, book: str) -> None:
        """A processor's own push never carries mail the person kept for review: their `allow_push` decides that."""
        if not self._load(archive).get("allow_push") and any(
                MAIL.match(p) for p in self.staging.staged_paths(archive, book)):
            raise JoinError("this batch holds machine mail, and the person has not allowed it to go without their review: "
                            "leave it staged and mark the task needs_person")

    # ------------------------------------------------------------ send

    def send(self, archive: str, to: str, body: str, subject: Optional[str] = None,
             parent: Optional[dict] = None) -> dict:
        s = self._box(archive)
        book, me = s["book"], s["name"]
        if to not in s["peers"]:
            raise JoinError(f"{to} is not a trusted machine here (trusted: {', '.join(s['peers']) or 'none'})")
        if not (body or "").strip() or len(body) > MAX_BODY:
            raise JoinError(f"a message is 1 to {MAX_BODY} characters")
        now = time.gmtime()
        mid = f"{time.strftime('%H%M%S', now)}-{me}-{secrets.token_hex(4)}"
        head = {"from": me, "to": to, "sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", now), "subject": subject or None,
                "thread": parent["thread"] if parent else mid, "turn": parent["turn"] + 1 if parent else 1,
                "in_reply_to": parent["id"] if parent else None}
        if head["turn"] > MAX_TURNS:
            raise JoinError(f"this thread has reached {MAX_TURNS} messages: ask the person before starting another")
        if to not in self._cards(archive, book):
            raise JoinError(f"{to} has no mailbox in this book yet: its card is pushed from that machine first")
        if s.get("allow_push"):                    # pushed at once, so its chain is woken before anything is staged
            self.staging.books.awake.first(archive)
        folder = f"/mail/{to}/{time.strftime('%Y/%m/%d', now)}"
        path, review = f"{folder}/{mid}.md.yobj", f"/review/{archive}/{book}"
        out = {"id": mid, "path": path, "pushed": False, "review": review}
        # one lock from the check to the push, so nothing another caller stages can slip into the batch
        with self.staging.stage_lock(archive, book):
            n = self.staging.pending(archive, book)["count"]
            if n:
                raise JoinError(f"{n} change(s) are already staged in this book, so nothing was added: push or unstage "
                                f"them at {review}")
            self.staging.upload(archive, book, folder, f"{mid}.md", compose(head, body))
            try:
                self.graph.add_edge(archive, book, path, "rel:addressedTo", f"/machines/{to}.md.yobj")
                if parent:
                    self.graph.add_edge(archive, book, path, "rel:references", parent["path"])
            except Exception:
                self.staging.unstage(archive, book, path)      # only the message this call staged
                raise
            if s.get("allow_push"):
                res = self.staging.approve(archive, book, f"Mail: {me} to {to}", [path])
                if res.get("kind") != "fast_forward":
                    raise JoinError(f"the push did not land ({res.get('kind')}); the message is still staged: {review}")
                out.update(pushed=True, commit=res.get("commit_kuri"))
        return out

    def reply(self, archive: str, mid: str, body: str) -> dict:
        """Answer an open message. Pushed, it closes; only staged, it waits as `answered` and opens again if the person
        discards the answer."""
        parent = next((m for m in self.inbox(archive) if m["id"] == mid and m["status"] == "open"), None)
        key = (self._path(archive), mid)
        with self._lock:
            if parent is None or self._box(archive)["messages"][mid]["status"] != "new" or key in self._answering:
                raise JoinError(f"no open message {mid}")
            self._answering.add(key)
        try:
            out = self.send(archive, parent["from"], body, parent.get("subject"), parent)
            self._mark(archive, mid, "done" if out["pushed"] else "answered", reply=out["id"])
        finally:
            with self._lock:
                self._answering.discard(key)
        return out

    def _mark(self, archive: str, mid: str, status: str, **more: Any) -> None:
        with self._lock:
            s = self._box(archive)
            s["messages"][mid].update(status=status, **more)
            self._save(archive, s)

    # ------------------------------------------------------------ receive

    def _sync(self, archive: str) -> None:
        """Read the commits since the last look, oldest first, and file every message to this machine. No text is read
        here. An answer of this machine's own (its address, its name) settles the message it answers."""
        s = self._box(archive)
        me, book, start = s["name"], s["book"], s["cursor"]
        fresh, before, done = [], None, False
        while not done:
            page = self.history.commits(archive, book, before=before, limit=PAGE)
            for row in page["rows"]:
                if row["kuri"] == start:
                    done = True
                    break
                fresh.append(row)
            # an ancestor nobody can read: with a place to resume from, mail in between would be lost silently, so say
            # so; reading from the start, the readable part is all there is
            if not done and page.get("note") and start:
                raise JoinError(page["note"])
            before = page.get("next")
            done = done or not before
        got, replies, cursor = {}, set(), start
        try:
            for row in reversed(fresh):
                if (row.get("documents") or {}).get("added"):
                    commit = self.history.commit(archive, book, row["kuri"])["full"]
                    for d in commit.get("documents") or []:
                        m = MAIL.match(d.get("path") or "")
                        if not m or d.get("change") != "added":
                            continue
                        mid, sender = m["id"], m["id"][7:-9]
                        if m["to"] == me:
                            got[mid] = {"id": mid, "path": d["path"], "kuri": d["kuri"], "from": sender,
                                        "signer": verified_signer(commit), "status": "new"}
                        elif sender == me and verified_signer(commit) == self.join.address(archive):
                            replies.add(mid)
                            try:
                                replies.add(self._read(archive, book, d)[0].get("in_reply_to"))
                            except (ValueError, JoinError):
                                pass                # not readable: a staged answer is still known by its own id
                replies.discard(None)               # a first message answers nothing
                cursor = row["kuri"]                # advanced only past what was filed
        finally:
            if cursor != start:
                with self._lock:
                    now = self._box(archive)
                    if (now["name"], now["book"], now["cursor"]) == (me, book, start):      # else another read did it
                        now["cursor"] = cursor
                        for mid, m in got.items():
                            now["messages"].setdefault(mid, m)
                        for mid, m in now["messages"].items():
                            if mid in replies or m.get("reply") in replies:
                                m["status"] = "done"
                        self._save(archive, now)

    def _read(self, archive: str, book: str, doc: dict) -> tuple:
        """BY ADDRESS, not by path: the bytes that signed commit added, whatever the path holds now."""
        raw = self._file(archive, book, doc["path"], doc["kuri"])
        if len(raw) > 4 * MAX_BODY + 4096:
            raise ValueError("it is too long")
        try:
            head, body = parse(raw)
        except RecursionError:
            raise ValueError("its header cannot be read") from None
        if len(body) > MAX_BODY:
            raise ValueError("it is too long")
        return head, body

    def inbox(self, archive: str) -> list:
        """Open and held messages, oldest first. A held one carries its reason and never its text."""
        s = self._box(archive)
        waiting = [m for m in s["messages"].values() if m["status"] == "answered"]
        # what is staged is read BEFORE the commits: an answer pushed in between is then found in the commits
        staged = self.staging.staged_paths(archive, s["book"]) if waiting else set()
        self._sync(archive)
        for w in waiting:
            if not any(p.endswith(f"/{w['reply']}.md.yobj") for p in staged):
                with self._lock:
                    if self._box(archive)["messages"][w["id"]]["status"] == "answered":
                        self._mark(archive, w["id"], "new")        # the person discarded the answer
        s = self._box(archive)
        return [self._view(archive, s, m) for m in s["messages"].values() if m["status"] == "new"]

    def _view(self, archive: str, s: dict, m: dict) -> dict:
        def held(why: str) -> dict:
            return {**{k: m.get(k) for k in ("id", "path", "kuri", "signer")}, "status": "held", "why": why}
        if m["signer"] is None:
            return held("its commit is not verifiably signed")
        if s["peers"].get(m["from"]) != m["signer"]:
            return held(f"signed by {m['signer']}, which is not trusted here as {m['from']}")
        if m.get("bad"):
            return held(m["bad"])
        if "body" not in m:
            try:
                head, body = self._read(archive, s["book"], m)
                if (head["to"], head["from"]) != (s["name"], m["from"]):
                    raise ValueError("the header does not match where the message was filed")
                more = {**{k: head.get(k) for k in FIELDS}, "body": body}
            except ValueError as e:
                more = {"bad": f"not a readable message ({e})"}
            except JoinError as e:
                return held(f"it could not be read, and will be tried again ({e})")
            with self._lock:
                if self._still_new(archive, m["id"]):       # settled while it was read: leave it settled
                    self._mark(archive, m["id"], "new", **more)
            m = {**m, **more}
            if m.get("bad"):
                return held(m["bad"])
        return {**{k: v for k, v in m.items() if k != "reply"}, "status": "open"}

    def _still_new(self, archive: str, mid: str) -> bool:
        return (self._box(archive)["messages"].get(mid) or {}).get("status") == "new"

    def close(self, archive: str, mid: str) -> dict:
        """Settle a message without an answer; a held one is cleared the same way."""
        with self._lock:
            if not self._still_new(archive, mid):
                raise JoinError(f"no open message {mid}")
            self._mark(archive, mid, "done")
        return {"id": mid, "status": "done"}

    def settled(self, archive: str, kuri: str) -> None:
        """The task list settled the item `kuri`: when it is a message here, it closes."""
        with self._lock:
            for m in (self._load(archive).get("messages") or {}).values():
                if m.get("kuri") == kuri and m["status"] == "new":
                    self._mark(archive, m["id"], "done")
