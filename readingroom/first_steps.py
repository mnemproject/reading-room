"""What this room can see is done of somebody's first steps in an archive (the wizard `first-steps`).

Two readers: the wizard, where a step done by hand shows as done, and the local Archivist's page, which ticks its own list of
last steps from `GET /api/first-steps?genesis=<0x…>`. It is asked by the chain's genesis, never by a name: two archives can share
a name. `seen` reads only this machine's own files, so it is quick and it reaches nothing. The page's own question first has the
room read its mail (`Mail`): that runs beside the request, which waits for it a moment only.

A NAMESPACE COUNTS when it was made for this identity: its own ask for one was answered with one, or the chain seats it as an actant of
one. Being told that a book is in a namespace proves nothing: that namespace may be somebody else's.

A step is True when this room holds the proof (a reply that made a namespace, a push that landed), or when a chat reported the
wizard's step done. It is never False: another machine may have done it, so what is not seen here is only not known.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse

WIZARD = "first-steps"
PUSHED = "first-push.json"            # in the identity's folder: the first file this room pushed for it, outside its principal book
SEATED = "first-namespace.json"       # beside it: the first namespace the chain was seen to seat it on as an actant

MAIL_WAIT = 2.0                       # seconds the page waits for the mail; the local Archivist gives the whole answer 5
MAIL_EVERY = 30.0                     # seconds from the end of one read of an identity's mail to the next


def _keep(path: str, row: dict) -> None:
    if os.path.exists(path):
        return
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(row, f)
    os.replace(tmp, path)


def note_push(join: Any, archive: str, label: Optional[str], book: str, commit: str, at: str) -> None:
    from .books import is_principal_label
    if not is_principal_label(label):
        _keep(os.path.join(join.workspace(archive), PUSHED), {"book": book, "commit": commit, "at": at})


def note_seat(join: Any, archive: str, identity: str, address: Optional[str], path: Optional[str], channel: Any) -> None:
    """The chain seats `address` as an actant of the namespace at `path`, or (None) of no namespace, and then an earlier note goes.
    Noted for `identity` only when that is its address: the tree may have been read while the person switched to another identity."""
    if not address or join.address(archive, identity) != address:
        return
    note = os.path.join(join.workspace(archive, identity), SEATED)
    if path is not None:
        _keep(note, {"path": path, "channel": channel})
    else:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(note)


def _made_one(row: dict) -> bool:
    """Does this reply to an ask of ours name a namespace it made? A design's reply also lists the ones it only moved."""
    if isinstance(row.get("namespace"), dict):
        return True
    design = row.get("design")
    made = design.get("namespaces") if isinstance(design, dict) else None
    return any(isinstance(n, dict) and not {"moved", "old_path", "folders"} & set(n) for n in made or ())


def seen(books: Any, archive: str) -> dict:
    """`{step: True}` for each step this machine holds the proof of."""
    out: dict = {}
    with contextlib.suppress(Exception):               # no identity yet, or a damaged file: nothing is known
        folder = books.join.workspace(archive)
        for step, name in (("namespace", SEATED), ("first-file", PUSHED)):
            if os.path.exists(os.path.join(folder, name)):
                out[step] = True
        asked = {e["uuid"] for e in books._filed_log(archive)
                 if e.get("uuid") and e.get("kind") in ("create_namespace", "design_namespaces")}
        # in order: of a design's replies only the newest counts, for an undo takes back what the first one made
        if any(row.get("request_uuid") in asked and _made_one(row) for row in books._replies_in_order(archive)):
            out["namespace"] = True
    return out


class Mail:
    """Has the room read the mail of the archives asked about, without holding the page up. `read(archive, identity)` is what
    `POST …/mailbox/apply` does, for one identity. Each identity's mail is read by one thread at a time, and not again until `every`
    seconds after the last read ended, however it ended. `look` waits `wait` seconds at most, and only for the reads it started: a slow
    one goes on by itself, and the next question shows what it found. Nothing here raises."""

    def __init__(self, read: Callable[[str, str], Any], identity: Callable[[str], Optional[str]], *, wait: float = MAIL_WAIT,
                 every: float = MAIL_EVERY, clock: Callable[[], float] = time.monotonic) -> None:
        self._read, self._identity, self._wait, self._every, self._clock = read, identity, wait, every, clock
        self._lock = threading.Lock()
        self._running: set = set()
        self._ended: dict = {}

    def look(self, archives: list) -> None:
        started = []
        for archive in archives:
            with contextlib.suppress(Exception):       # no identity acts there, or no thread to be had: no mail is read
                got = self._start(archive)
                if got is not None:
                    started.append(got)
        until = time.monotonic() + self._wait
        for ended in started:
            ended.wait(max(0.0, until - time.monotonic()))

    def _start(self, archive: str) -> Optional[threading.Event]:
        key = (archive, self._identity(archive))
        if not key[1]:
            return None
        with self._lock:
            last = self._ended.get(key)
            if key in self._running or (last is not None and self._clock() - last < self._every):
                return None
            self._running.add(key)
        ended = threading.Event()

        def run() -> None:
            try:
                with contextlib.suppress(Exception):   # mail that cannot be read is only not known yet
                    self._read(*key)
            finally:
                with self._lock:
                    self._running.discard(key)
                    self._ended[key] = self._clock()
                ended.set()
        try:
            threading.Thread(target=run, daemon=True, name=f"first-steps-mail:{archive}").start()
        except BaseException:
            with self._lock:
                self._running.discard(key)
            raise
        return ended


def mail_reader(join: Any, mailbox: Any, collect: Callable[[str], dict], namespaces: Any) -> Callable[[str, str], None]:
    """What `Mail` runs for one identity: the mailbox's own `apply`, then one look at the chain for its seats (a namespace made for
    it in the console comes with no reply to it). Over the relay the chain's seats cannot be read, so there only an answered ask counts.
    What arrived is kept for the home to say (`told=False`). A key held in a browser extension is left out: it would ask the person to sign."""
    def read(archive: str, identity: str) -> None:
        with join.acting(archive, identity):
            if (join.signer_of(archive, identity) or {}).get("kind") != "vault":
                return
            with contextlib.suppress(Exception):       # the seats are read even when the mail cannot be
                mailbox.apply(archive, collect=collect, told=False)
            namespaces.writes_somewhere(archive)       # what it finds is kept through `note_seat`
    return read


def done(books: Any, wizards: Any, archive: str) -> list:
    """The steps that are done, as this room sees them or as a chat reported them, for the archive's acting identity."""
    got = set(seen(books, archive))
    with contextlib.suppress(Exception):
        for r in wizards.runs(archive):
            if r["wizard"] == WIZARD and "problem" not in r:
                got |= {c["id"] for c in wizards.run(archive, r["id"])["conversations"] if c["state"] == "done"}
    return sorted(got)


def mount_first_steps(app: FastAPI, books: Any, wizards: Any, chains: Any, mail: Optional[Mail] = None) -> None:
    @app.get("/first-steps")
    def page(genesis: str):
        """The Archivist page's link. An archive nobody joined from here yet has no wizard: joining is the first step."""
        held = next((c["archive"] for c in chains() if c["genesis"] == genesis), None)
        return RedirectResponse(f"/wizards/{quote(held, safe='')}" if held else "/join", status_code=303)

    @app.get("/api/first-steps")
    def first_steps(genesis: str):
        if not re.fullmatch(r"0x[0-9a-f]{64}", genesis):
            return JSONResponse(status_code=400, content={"error": "name the chain by its genesis hash"})
        held = [c["archive"] for c in chains() if c["genesis"] == genesis]
        if mail is not None:
            mail.look(held)
        return {"genesis": genesis, "done": sorted({s for a in held for s in done(books, wizards, a)})}
