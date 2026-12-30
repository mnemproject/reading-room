"""Set up my mnembyte home (plan step 2.6): the agent wizard (`wizards.py`) with one definition of its own, laid over what is
really so. The page and the chat's routes are `mnembyte_setup_api.py`; the words are `mnembyte_setup_words.py`.

ONE WIZARD, NOT TWO. The steps, the prompts, what the person accepts and what a chat claims are a run of `WizardService`. What is
new is `seen`: each step but the profile is looked up in the real state, so a step that is done is passed over whoever did it, and a
step that is undone again (the computer was removed on the site) is offered again. The run is kept under the name this home's archive
will have, by an identity folder of its own (`RUN_AS`), because on the first day there is neither an archive nor an identity.

WHERE EACH STEP LOOKS. connect: the connection's last known state. look: the home is open here, as the connection's own identity.
channel, work, license: the records in the place the person picked, staged ones included. save: none of these is staged any more.
making: the making records on this computer. The profile is on the site and no machine is let into it, so the person says so.

WHAT IT WRITES. It stages into the place the person picked, through the room's own services, and only with the fingerprint of the
target card that was shown. `save` is the one act that signs; the route takes it only from the person's click. State of its own:
`<data dir>/mnembyte-setup.json`, which place and which records this setup is about. Losing it loses nothing: they are picked again.

PATHS are the approved ones of the services it uses: `/market/channels/`, `/files/YYYY/MM/DD/`, `/media/items/…`, `/licenses/…`."""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import mimetypes
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import market as mk
from . import media_lists as ml
from .chain_awake import ChainAsleep
from .licenses import PRESETS
from .mnembyte_connect import ConnectError, MnembyteConnect, archive_name, within
from .mnembyte_setup_words import LICENSES, MEDIUMS, STEPS, WORDS
from .session import JoinError
from .staging import UnlinkedItems
from .wizards import DEFINITIONS, WizardConflict, WizardError, WizardService, load_definitions

log = logging.getLogger("readingroom.mnembyte_setup")

WIZARD = "set-up-my-home"
RUN_AS = "setup"
STATE = "mnembyte-setup.json"
FRESH = 3.0                                                 # seconds one look at the real state is good for
LAST_LOOK = 5.0                                             # seconds a disconnect waits, in all, to learn what is not saved yet
SKIPPABLE = ("profile", "channel", "license", "making")     # the others are what the rest stands on
#: `ConnectError`s after which a save goes on: the site gave no answer, and the chain itself still decides who may save
NO_ANSWER = ("ask_failed", "offline", "limit")
#: what is noted of one place
PLACE_NOTES = ("book", "place", "channel", "work", "as", "unsaved", "lost")
PERSON_SAYS = ("profile",)                                  # the room cannot look for itself


class SetupError(Exception):
    """Refused. `word` is a key of `mnembyte_setup_words.PROBLEMS`; `why` is this room's own sentence, if there is one."""

    def __init__(self, word: str, why: str = ""):
        super().__init__(word)
        self.word, self.why = word, why


class Unlinked(Exception):
    """The push asks a second time: these records point to nothing (`staging.approve`)."""

    def __init__(self, paths: list):
        super().__init__("unlinked")
        self.paths = paths


def medium_of(filename: str) -> Optional[str]:
    """audio, video, gif or image, by the file's name as the upload will read it; None for anything else."""
    mime = mimetypes.guess_type(filename or "")[0] or ""
    kind = "gif" if mime == "image/gif" else mime.split("/")[0]
    return kind if kind in ml.ITEM_KINDS else None


class MnembyteSetup:
    def __init__(self, connect: MnembyteConnect, books: Any, staging: Any, market: Any, lists: Any, targets: Any, data_dir: str, *,
                 making: Callable[[], Any] = lambda: None, clock: Callable[[], float] = time.time):
        self.connect, self.books, self.staging, self.market, self.lists = connect, books, staging, market, lists
        self.targets, self.making, self.clock = targets, making, clock
        self.path = os.path.join(data_dir, STATE)
        self.wizards = WizardService(os.path.join(data_dir, "wizards"), lambda archive: RUN_AS, seen=self.seen, now=clock, must_see=True,
                                     definitions=load_definitions(os.path.join(DEFINITIONS, "mnembyte")))
        connect.before_close = self.last_look
        self._lock = threading.Lock()
        self._one = threading.RLock()                       # one act on the home at a time: a second press finds the first one's work
        self._look: tuple = (0.0, None)                     # (when, facts)

    @property
    def archive(self) -> str:
        return archive_name(self.connect.site)

    # ---- which place, which records -----------------------------------------------------------------------------
    # `{"last": home, "homes": {home: {book, place, channel, work, as, unsaved, lost, file, name, brought, behind}}}`, strings all but
    # `behind`. `as` is the key that staged; `unsaved` is "1" from then until none of it waits, and `lost` is "1" when it still did at the
    # moment that key was given up; `file` is the upload that is under way; `brought` is "1" when something was brought in since the run
    # turned to this home. `behind` is `{book: the first seven}`: places that were left with something unsaved in them.

    def _notes(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                got = json.load(f)
            def strings(m: dict) -> dict:
                return {k: v for k, v in m.items() if isinstance(v, str)}
            homes = {str(h): {**strings(m), "behind": {b: strings(n) for b, n in (m.get("behind") or {}).items()}}
                     for h, m in got["homes"].items()}
            return {"last": str(got["last"]), "homes": homes}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {"last": "", "homes": {}}

    def _mine(self, home: str) -> dict:
        return self._notes()["homes"].get(home, {})

    def _keep(self, home: str, *, turn: bool = False, **new: str) -> None:
        """`turn`: from now on the run is about this home (`_another_home`)."""
        self._change(home, lambda mine: mine.update(new), turn=turn)

    def _change(self, home: str, change: Callable[[dict], None], *, turn: bool = False) -> None:
        from content.keyring import atomic_write_text
        with self._lock:
            notes = self._notes()
            mine = {"behind": {}, **notes["homes"].get(home, {})}
            change(mine)
            homes = {**notes["homes"], home: mine}
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                last = home if turn else notes["last"] or home
                atomic_write_text(self.path, json.dumps({"last": last, "homes": homes}, indent=1), mode=0o600)
            except OSError:                                 # the records are found again without it
                log.warning("mnembyte setup: its notes could not be written", exc_info=True)
            self._look = (0.0, None)

    def _staged(self, f: dict, book: str, **new: str) -> None:
        now = f["connection"]

        def change(mine: dict) -> None:
            self._to_place(mine, book)
            mine.update(name=now["home"]["name"], place=f["place"]["name"], unsaved="1", lost="", brought="1", file="",
                        **{"as": now["identity"]}, **new)
            # what an earlier key left behind was said until now
            mine["behind"] = {b: n for b, n in mine["behind"].items() if n.get("as") == now["identity"]}
        self._change(now["home"]["id"], change)

    @staticmethod
    def _to_place(mine: dict, book: str) -> None:
        """The setup goes on in `book`. What is unsaved in the place it leaves stays noted, and comes back with that place."""
        if mine.get("book") == book:
            return
        if mine.get("book") and mine.get("unsaved"):
            mine["behind"][mine["book"]] = {k: mine.get(k, "") for k in PLACE_NOTES}
        mine.update({**dict.fromkeys(PLACE_NOTES, ""), "book": book, **mine["behind"].pop(book, {})})

    @staticmethod
    def _unsettled(mine: dict) -> list:
        """The notes, one for each place, of what was not saved as far as is known."""
        return [n for n in (mine, *mine.get("behind", {}).values()) if n.get("unsaved")]

    def _settle(self, archive: str, home: str, identity: str, *, last: bool = False) -> None:
        """Look at each place where this key left something unsaved: does it still wait? `identity` is the one this room acts as now.
        `last`: the key is about to be given up, so what waits now is lost to the next one. Whoever gives it up does not wait for
        an upload or a save going on in such a place: after `LAST_LOOK` seconds it is not known, and that is what is said."""
        until = time.monotonic() + LAST_LOOK
        for note in self._unsettled(self._mine(home)):
            if note.get("as") != identity:
                continue
            try:
                def look(book: str = note["book"]) -> Any:
                    return self.staging.staged_paths(archive, book)
                so = contextvars.copy_context()             # the identity this request is pinned to goes along
                staged = within(max(0.0, until - time.monotonic()), lambda so=so, look=look: so.run(look)) if last else look()
            except Exception as e:  # noqa: BLE001 — not known: the note stays as it is
                log.warning("mnembyte setup: a place could not be looked at (%s)", type(e).__name__)
                continue
            waits = any(note.get(k) in staged for k in ("channel", "work"))
            if waits and not last:
                continue

            def change(mine: dict) -> None:
                now = mine if mine.get("book") == note["book"] else mine["behind"].get(note["book"])
                if now is None or any(now.get(k) != note.get(k) for k in PLACE_NOTES):
                    return                                  # something was done in between
                if waits:
                    now["lost"] = "1"
                elif now is mine:                           # it was saved, here or on the place's own page, or taken out there
                    mine["unsaved"] = ""
                else:
                    del mine["behind"][note["book"]]
            self._change(home, change)

    def last_look(self) -> None:
        """Before this key is given up, here or because the site took it out: afterwards nobody can tell what was saved."""
        now, archive = self.connect.current(), self.archive
        if now and now["home"] and self.books.join.active_identity(archive) == now["identity"]:
            self._settle(archive, now["home"]["id"], now["identity"], last=True)

    # ---- what is really so --------------------------------------------------------------------------------------

    def fresh(self) -> None:
        """Forget the last look: something was just done."""
        self._look = (0.0, None)

    def facts(self) -> dict:
        """What is so now. It never raises: `problem` says what could not be read, and then nothing is guessed."""
        at, got = self._look
        if got is not None and time.monotonic() - at < FRESH:
            return got
        got = self._facts()
        self._look = (time.monotonic(), got)
        return got

    def _facts(self) -> dict:
        out: dict = {"connection": None, "archive": None, "opened": False, "problem": "", "places": [], "place": None, "channel": None,
                     "work": None, "license": None, "saved": False, "making": None, "making_unread": False, "waits": 0,
                     "mine_waits": False, "left": False, "left_maybe": False, "left_home": "", "left_home_sure": False, "left_places": [],
                     "can_open": self.connect.opener is not None}
        try:
            svc = self.making()
            if svc is not None:
                out["making"] = bool(svc.list())
        except Exception as e:  # noqa: BLE001 — its own page says what is wrong with it
            log.warning("mnembyte setup: the making records could not be read (%s)", type(e).__name__)
            out["making_unread"] = True
        try:
            out["archive"], now = self.archive, self.connect.current()
        except ConnectError:                                # the connect step says what is wrong with the setting
            return out
        out["connection"] = now
        if not now or now["state"] != "connected":
            return out
        notes, home = self._notes(), now["home"]["id"]
        homes, mine = notes["homes"], notes["homes"].get(home, {})
        # every connection has a key of its own, and what waits, waits under the key that put it there
        old = [n for n in self._unsettled(mine) if n.get("as") != now["identity"]]
        out["left"] = any(n.get("lost") for n in old)
        out["left_maybe"] = bool(old) and not out["left"]
        if notes["last"] != home or not mine.get("brought"):  # said until something is brought in here
            for h, m in homes.items():
                if h != home and not out["left_home"] and self._unsettled(m):
                    out["left_home"], out["left_home_sure"] = m.get("name") or h, any(n.get("lost") for n in self._unsettled(m))
        try:
            self._home(out, now)
        except Exception as e:  # noqa: BLE001 — a chain, an index or a store that does not answer: said, never guessed
            log.warning("mnembyte setup: the home could not be read (%s)", type(e).__name__)
            out["problem"] = "unreadable"
        return out

    def _home(self, out: dict, now: dict) -> None:
        archive, join = out["archive"], self.books.join
        out["opened"] = archive in join.deployments() and join.active_identity(archive) == now["identity"]
        if not out["opened"]:
            return
        names = {str(c["id"]): c["name"] for c in now["channels"] or []}
        out["places"] = [{"book": b["uuid"], "channel": b["channel"], "name": names[str(b["channel"])]}
                         for b in self.books.books(archive) if b["has_key"] and str(b["channel"]) in names]
        if not out["places"]:                               # let into places whose keys are not here: the opening stopped half way
            out["opened"], out["problem"] = not names, "" if names else "no_channel"
            return
        self._settle(archive, now["home"]["id"], now["identity"])
        mine = self._mine(now["home"]["id"])
        out["place"] = next((p for p in out["places"] if p["book"] == mine.get("book")),
                            out["places"][0] if len(out["places"]) == 1 else None)
        here = {p["book"] for p in out["places"]}
        for n in self._unsettled(mine):
            if n.get("as") == now["identity"]:
                if n["book"] != (out["place"] or {}).get("book"):
                    out["left_places"].append({"book": n["book"], "name": n.get("place") or n["book"]})
            elif out["left_maybe"] and n.get("book") in here and any(
                    n.get(k) and self.market.read(archive, n["book"], n[k]) is None for k in ("channel", "work")):
                out["left"], out["left_maybe"] = True, False    # it is not in the home, so it was not saved
        if out["place"] is None:
            return
        book = out["place"]["book"]
        out["channel"] = self._first(archive, book, mine.get("channel"), (mk.CHANNELS_ROOT,), 0, 20, lambda t: t == mk.CHANNEL)
        out["work"] = work = self._first(archive, book, mine.get("work"), [f"{ml.ITEMS_ROOT}{k}/" for k in ml.ITEM_KINDS], 3, 3,
                                         lambda t: t in ml.ITEM_KINDS.values())
        staged = self.staging.staged_paths(archive, book)
        out["waits"] = len(staged)
        known = {mine[k] for k in ("channel", "work") if mine.get(k)}
        out["mine_waits"] = bool(known & staged)
        if work is None:
            return
        ref = work["record"].get("license_ref") or ""
        ours = {work["path"], ref, *(f.get("path") for f in work["record"].get("files") or [])}
        if out["channel"]:
            ours.add(out["channel"]["path"])
        if ref:
            rec = self.market.read(archive, book, ref) if ref.startswith("/") else None
            out["license"] = {"ref": ref, "preset": (rec or {}).get("preset"), "label": (rec or {}).get("label") or ref,
                              "names": (rec or {}).get("attribution") or ""}
        out["saved"] = not (ours & staged)

    def _first(self, archive: str, book: str, known: Optional[str], roots: Any, depth: int, limit: int,
               fits: Callable[[str], bool]) -> Optional[dict]:
        """The record this setup made, else the newest one there is, by its own time. As the next save would leave it."""
        def look(path: str) -> Optional[dict]:
            rec = self.market.read(archive, book, path)
            return {"path": path, "record": rec} if rec and fits(mk.type_of(rec)) else None
        got = look(known) if known else None
        if got is None:
            paths = {p for root in roots for p in (*self.market._pending_under(archive, book, root),
                                                   *self.market._records(archive, book, root, depth, limit))}
            got = max(filter(None, map(look, paths)), key=lambda x: (str(x["record"].get("created_at") or ""), x["path"]), default=None)
        return got

    def seen(self, archive: str) -> dict:
        """For the wizard: done, not done, or None where this room cannot tell."""
        f = self.facts()
        now = f["connection"]
        out: dict = {"connect": bool(now and now["state"] == "connected"), "look": f["opened"], "making": f["making"]}
        if f["problem"] == "unreadable":
            out["look"] = f["opened"] or None
            return out
        return {**out, "channel": f["channel"] is not None, "work": f["work"] is not None, "license": f["license"] is not None,
                "save": f["work"] is not None and f["saved"]}

    # ---- the run ------------------------------------------------------------------------------------------------

    def run(self) -> Optional[dict]:
        """The run on show: the newest that is not finished, else the newest. None before the first."""
        rows = [r for r in self.wizards.runs(self.archive) if "problem" not in r]
        row = next((r for r in rows if not r["finished"]), rows[0] if rows else None)
        if row:
            self._another_home(row["id"])
        return self.wizards.run(self.archive, row["id"]) if row else None

    def _another_home(self, run_id: str) -> None:
        """What the person said, skipped and agreed to was about one home. For another one on the same site, all of it is asked again."""
        now = self.facts()["connection"]
        if not now or now["state"] != "connected" or self._notes()["last"] == now["home"]["id"]:
            return
        with self._one:
            last = self._notes()["last"]
            if last and last != now["home"]["id"]:
                self.wizards.start_over(self.archive, run_id)
            self._keep(now["home"]["id"], turn=True, brought="")

    def start(self) -> dict:
        return self.run() or self.wizards.start(self.archive, WIZARD)["run"]

    def at(self, step: str) -> tuple:
        """`(archive, run, step)`, for the wizard's own acts."""
        run = self.run()
        if run is None:
            raise WizardConflict("nothing is started yet: the person presses Start on the page")
        return self.archive, run["id"], step

    def step(self, act: str, step: str, digest: str = "") -> None:
        """The person's acts on a step. The route has checked their click."""
        if step not in STEPS or (act == "skip" and step not in SKIPPABLE) or (act == "did" and step not in PERSON_SAYS):
            raise SetupError("moved")
        at = self.at(step)
        try:
            if act == "accept":
                self.wizards.accept(*at, digest)
            elif act == "did":
                self.wizards.person_did(*at, WORDS["person_did"])
            else:
                {"skip": self.wizards.skip, "reopen": self.wizards.reopen, "take-back": self.wizards.take_back}[act](*at)
        except WizardConflict as e:
            log.info("mnembyte setup: %s of %s: %s", act, step, e)
            raise SetupError("moved") from None

    # ---- what is staged, and saved ------------------------------------------------------------------------------

    def _place(self) -> tuple:
        """`(facts, archive, book)` as they are now, or a refusal that says what is missing."""
        self.fresh()
        f = self.facts()
        if not (f["connection"] and f["connection"]["state"] == "connected"):
            raise SetupError("not_connected")
        if f["problem"]:
            raise SetupError(f["problem"])
        if not f["opened"]:
            raise SetupError("not_open")
        if f["place"] is None:
            raise SetupError("place")
        return f, f["archive"], f["place"]["book"]

    def card(self, path: Optional[str], action: str) -> dict:
        """The target card of the place that was picked."""
        f = self.facts()
        try:
            return self.targets.card(f["archive"], f["place"]["book"], path=path, action=action)
        except Exception as e:  # noqa: BLE001 — without a card nothing may be written, so the form is not shown
            log.warning("mnembyte setup: no target card (%s)", type(e).__name__)
            raise SetupError("unreadable") from None

    def _agreed(self, target: str) -> tuple:
        f, archive, book = self._place()
        if self.targets.check(archive, book, target) is not None:
            raise SetupError("target")
        return f, archive, book

    def _do(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except (UnlinkedItems, SetupError):
            raise
        except JoinError as e:
            raise SetupError("refused", str(e)) from None
        except Exception as e:  # noqa: BLE001 — a store or a chain that does not answer
            log.warning("mnembyte setup: not done (%s)", type(e).__name__)
            raise SetupError("unreadable") from None
        finally:
            self.fresh()

    def pick(self, book: str) -> None:
        with self._one:
            self.fresh()
            f = self.facts()
            if f["problem"] or book not in [p["book"] for p in f["places"]]:
                raise SetupError(f["problem"] or "place")
            if f["mine_waits"] and book != f["place"]["book"]:
                raise SetupError("place_waits")
            if f["place"] is None or book != f["place"]["book"] or not self._mine(f["connection"]["home"]["id"]).get("book"):
                self._change(f["connection"]["home"]["id"], lambda mine: self._to_place(mine, book))

    def name_channel(self, target: str, title: str, medium: str) -> dict:
        title = (title or "").strip()
        if not 1 <= len(title) <= 80:
            raise SetupError("channel_name")
        if medium not in MEDIUMS:
            raise SetupError("medium")
        with self._one:
            f, archive, book = self._agreed(target)
            if f["channel"]:
                raise SetupError("moved")
            out = self._do(lambda: self.market.create_channel(archive, book, medium, title))
            self._staged(f, book, channel=out["path"])
        return {"path": out["path"]}

    def files_folder(self) -> str:
        return f"/files/{datetime.fromtimestamp(self.clock(), timezone.utc):%Y/%m/%d}"

    def bring_in(self, target: str, title: str, filename: str, path: str) -> dict:
        """The file at `path` (the route's own private copy), as a piece of work in the place that was agreed."""
        with self._one:
            return self._bring_in(target, title, filename, path)

    def _bring_in(self, target: str, title: str, filename: str, path: str) -> dict:
        name = os.path.basename((filename or "").replace("\\", "/"))
        if not name:
            raise SetupError("no_file")
        medium = medium_of(name)
        if medium is None:
            raise SetupError("file_kind")
        title = (title or "").strip() or os.path.splitext(name)[0].strip()
        if not 1 <= len(title) <= 200:
            raise SetupError("work_title")
        f, archive, book = self._agreed(target)
        if f["work"]:
            raise SetupError("moved")
        folder = self.files_folder()

        def go() -> dict:
            from .staging import record_dest
            home, dest = f["connection"]["home"]["id"], record_dest(folder, name, False)
            under_way = f"{f['connection']['identity']} {dest}"
            with self.staging.stage_lock(archive, book):    # so that nothing gets that name between the look and the upload
                before = self.staging.staged_paths(archive, book)
                if dest in before and self._mine(home).get("file") == under_way:
                    before = before - {dest}                # this setup's own, from a program that ended half way
                elif dest in before:
                    raise SetupError("file_waits", name)
                elif self.market.read(archive, book, dest) is not None:
                    raise SetupError("file_there", name)
                self._keep(home, file=under_way)
                try:
                    up = self.staging.upload_file(archive, book, folder, name, path)
                except Exception:
                    self._keep(home, file="")
                    raise
            try:
                return self.lists.create_item(archive, book, medium, title, up["paths"])
            except Exception:
                for p in up["paths"]:                       # no file without its piece is left behind
                    if p not in before:
                        self.staging.unstage(archive, book, p)
                self._keep(home, file="")
                raise
        out = self._do(go)
        self._staged(f, book, work=out["path"])
        return {"path": out["path"]}

    def license(self, target: str, preset: str, name: str = "") -> dict:
        """`name`: how others must name the person, for the licenses that ask for it."""
        if preset not in LICENSES:
            raise SetupError("license")
        name = " ".join((name or "").split()) if "by" in PRESETS[preset]["conditions"] else ""
        if "by" in PRESETS[preset]["conditions"] and not 1 <= len(name) <= 200:
            raise SetupError("license_name")
        with self._one:
            return self._license(target, preset, name)

    def _license(self, target: str, preset: str, name: str) -> dict:
        f, archive, book = self._agreed(target)
        if not f["work"] or f["license"]:
            raise SetupError("moved")
        item = f["work"]["path"]

        def go() -> dict:
            with self.staging.stage_lock(archive, book):
                seller = self.books.join.address(archive)
                ref, new = self.market._plan_license(archive, book, "", preset, seller=seller, attribution=name, rights=None)
                held = (self.market.read(archive, book, ref) or {}).get("attribution") if new is None and name else None
                if held and held != name:                   # one license of a kind in a place: it is never given another name
                    raise SetupError("license_other", held)
                staged: list = []
                try:
                    if new is not None:
                        staged += self.market._ensure_types(archive, book, ("license",))
                        self.staging.edit_record(archive, book, ref, new)
                        staged.append(ref)
                    self.staging.edit_record(archive, book, item, {**self.market.read(archive, book, item), "license_ref": ref})
                except Exception:
                    self.market._rollback(archive, book, staged)
                    raise
            return {"path": item, "license_ref": ref}
        out = self._do(go)
        self._staged(f, book, work=item)
        return out

    def waiting(self) -> dict:
        """Everything staged in the place, which is what a save sends: `rows` in plain names, `paths` to agree to, `identity`. New
        descriptions of types are only counted; one that would be changed or taken out is a row like any other."""
        f = self.facts()
        where = (f["archive"], f["place"]["book"])
        seen = self._seen_now(*where)                       # before the rows: a change in between is refused, never missed
        got = self.staging.pending(*where)
        rows, support = [], 0
        for r in got["rows"]:
            rec = r.get("record") if isinstance(r.get("record"), dict) else {}
            if r["path"].startswith("/.ytypes/") and r["change"] == "added":
                support += 1
                continue
            rows.append({"path": r["path"], "change": r["change"], "names": rec.get("attribution") or "",
                         "name": rec.get("title") or rec.get("label") or r["path"].rsplit("/", 1)[-1]})
        return {"rows": rows, "support": support, "paths": [r["path"] for r in got["rows"]], "identity": got["identity"], "seen": seen}

    def _seen_now(self, archive: str, book: str) -> str:
        """Names exactly what is staged: the records as they are, not only their paths."""
        return self._digest(self.staging.actions_at(archive, book, self.staging.staged_paths(archive, book)))

    @staticmethod
    def _digest(actions: list) -> str:
        return hashlib.sha256(json.dumps(actions, sort_keys=True, default=str).encode()).hexdigest()

    def save(self, target: str, message: str, paths: list, identity: str, seen: str, confirm: Optional[list] = None) -> Optional[dict]:
        """Push exactly what was shown. `{"notice": …}` when it is saved and something about it has to be said.
        The person's own act: `mnembyte_setup_api` takes it only from their click."""
        message = (message or "").strip()
        if not message:
            raise SetupError("message")
        if not paths or not identity:
            raise SetupError("changed")
        try:
            self.connect.ask()                              # it may have been taken out on the site since
        except ConnectError as e:
            if e.word not in NO_ANSWER:
                raise
            log.info("mnembyte setup: the site did not answer before the save (%s)", e.word)
        with self._one:
            return self._save(target, message, paths, identity, seen, confirm)

    def _save(self, target: str, message: str, paths: list, identity: str, seen: str, confirm: Optional[list]) -> Optional[dict]:
        f, archive, book = self._agreed(target)
        have = self._do(lambda: self.staging.staged_paths(archive, book))
        if not have:
            raise SetupError("nothing")
        actions = self._do(lambda: self.staging.actions_at(archive, book, have))
        if have != set(paths) or self._digest(actions) != seen:
            raise SetupError("changed")
        try:
            out = self.staging.approve(archive, book, message, sorted(paths), expect_identity=identity, expect_actions=actions,
                                       confirm_unlinked=confirm or None)
        except UnlinkedItems as e:
            raise Unlinked(list(e.coverage["unlinked"])) from None
        except ChainAsleep as e:
            raise SetupError("asleep", str(e)) from None
        except JoinError as e:
            raise SetupError("save_failed", str(e)) from None
        except Exception as e:  # noqa: BLE001 — it may have been signed: never said to be saved, never said not to be
            log.warning("mnembyte setup: a save did not come back (%s)", type(e).__name__)
            raise SetupError("save_failed") from None
        finally:
            self.fresh()
        if out.get("kind") != "fast_forward":
            raise SetupError("clash" if out.get("conflicts") else "conflict")
        home = f["connection"]["home"]["id"]                # written down now: under the next key nobody could tell any more
        mine = self._mine(home)
        if mine.get("book") == book and mine.get("as") == f["connection"]["identity"]:
            self._keep(home, unsaved="")
        if out.get("state_warning"):
            log.warning("mnembyte setup: saved, but %s", out["state_warning"])
            return {"notice": WORDS["saved_but"]}
        return None


__all__ = ["MnembyteSetup", "SetupError", "Unlinked", "WizardError"]
