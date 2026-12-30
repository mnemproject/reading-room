"""WRONG COPIES: an identity joined from its first phrase alone, standing in the way of the real one.

Until this was closed (public releases 0.2.0 to 0.11.0), the restore form could send a join request from the account words
alone to an archive that did not know the address. An identity whose enc key comes from elsewhere (its second phrase, or a
key made beside 12 words) was then written with the enc key those words make: the same address, another key. `_vault_knows`
refuses one address with two enc keys, so the real identity could not be brought back on ANY archive.

RECOGNISED, NEVER GUESSED. All of these, or it is not one:
  - its recorded enc key is the one the account words make, and the key now given is a different one;
  - its own record says how it came: `restored-from-words.json` with `from: words`, not seated, no second phrase; or
    `reused-from.json` naming an identity of the same address AND key that says so;
  - the key now given is PROVEN (the caller's part, `JoinService._restore`): it comes from the backup file, or the archive's
    published principal or a grant answers to it. A genuine identity of 2026-12-05 to 12-17 has the same record as a wrong
    copy, and two phrases typed from two papers must never push it aside.
An identity minted here, joined from a file, or restored where it was seated is never one.

WHAT IS DONE WITH IT, by its join (`join_state`).
  - Never sent, or refused: SET ASIDE. Its folders move, whole, out of every listing (`<vault>/set-aside/<archive>/…`,
    `<room>/join/<archive>/.wrong-copies/…`). Nothing in them is changed or deleted.
  - Waiting, accepted, or not known: KEPT, for that archive only. The archive has this key, or may take it yet, and seals
    the person's books to it, so this copy is what opens them there. It is not offered for another archive once the real
    identity is back (`superseded`). When the archive's own record names the real key, it is set aside too.
No key file is opened here; the caller has the words, and gives the enc key they make.

ONE PHRASE, ON THE PERSON'S OWN WORD (`ONE_PHRASE_FIELD`, own_identity.py `bring_back`). Someone who says they were only ever
given one phrase gets the identity its words make, not backed up, and marked in its vault record. The mark goes with it to every
archive it joins and into its backup file, and it makes the identity one of these copies: if a second phrase or the first
backup file turns up after all, the real identity comes back past it. For these, two typed phrases are enough once the person
has said yes to it (`UncheckedPair`): the only thing that said there was no second phrase was the person."""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
from datetime import datetime, timezone
from typing import Optional

from .session import JoinError

FOLDER = "set-aside"
#: Not the switcher's `.set-aside/`: that one offers a way back and is dropped when its address is added again.
ROOM_FOLDER = ".wrong-copies"
FREE = ("no", "refused")
#: Written by `adopt` beside a seat rebuilt from the vault, `{"sent": "unknown" | "no"}`: what was known of its join then.
REBUILT_NAME = ".rebuilt.json"
#: In the vault record: `{"since": …, "said": …}`, never taken off. It is in the key file too, which is written in one step with
#: the keys: a room that stopped before the record had it puts it back from there (`JoinService._heal_one_phrase`).
ONE_PHRASE_FIELD = "one_phrase"
#: What the page sends once the person has said it, word for word; nothing else is taken for it.
NEVER_SECOND = "never-had-one"


class SecondPhraseNeeded(JoinError):
    """The account words alone were given and nothing here can say whether they are the whole identity. The page asks for the
    second phrase or the file, and only there can the person say that there never was one."""


class UncheckedPair(JoinError):
    """Two typed phrases would set aside an identity the person uses with one phrase, and nothing here can say whether the two
    belong together. The page says what will happen and asks; only a yes goes on."""


UNCHECKED = ("this room cannot check that these two phrases belong together. If you go on, the identity you use with one phrase is "
             "set aside and the one these two phrases make takes its place. Nothing was changed")


def one_phrase(rec) -> bool:
    """Is this the identity of a person who said they never had a second phrase?"""
    return isinstance(rec, dict) and bool(rec.get(ONE_PHRASE_FIELD)) and not rec.get("pq_native")


def one_phrase_mark(from_file: bool) -> dict:
    return {"since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "said": "its backup file says so" if from_file else "the person said they never had a second phrase"}


def _state(ov, root: str, dep: str, name: str, what: str) -> Optional[dict]:
    try:
        got = ov.read_state(root, dep, name, what)
    except (ov.VaultError, OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def from_first_phrase(ov, root: str, dep: str, name: str, addr: str, _seen: tuple = ()) -> bool:
    """Its own record says it came from the account words alone, on an archive that did not seat it."""
    if (dep, name) in _seen or len(_seen) > 16:
        return False
    if one_phrase(_record(ov, root, dep, name)):
        return True
    back = _state(ov, root, dep, name, "restored-from-words.json")
    if back is not None:
        return back.get("from") == "words" and back.get("seated") is False and not back.get("pq_words")
    src = _state(ov, root, dep, name, "reused-from.json")
    if not src or not isinstance(src.get("archive"), str) or not isinstance(src.get("identity"), str):
        return False
    here = _enc(ov, root, dep, name)
    try:
        rec = ov.read_identity_safe(root, src["archive"], src["identity"]) or {}
    except (ov.VaultError, OSError, ValueError):
        rec = {}
    # a reuse carries the key along: another key there means another identity stands in the source's place now
    if isinstance(rec, dict) and str(rec.get("ss58") or "") == addr and here and rec.get("enc_public_hex") == here:
        return from_first_phrase(ov, root, src["archive"], src["identity"], addr, _seen + ((dep, name),))
    return bool(here) and (src["identity"], addr, here) in _set_aside_sources(root, src["archive"])


def _record(ov, root: str, dep: str, name: str) -> dict:
    try:
        rec = ov.read_identity_safe(root, dep, name)
    except (ov.VaultError, OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def _enc(ov, root: str, dep: str, name: str) -> str:
    return str(_record(ov, root, dep, name).get("enc_public_hex") or "")


def _set_aside_sources(root: str, dep: str) -> set:
    """`(identity, address, enc key)` of the wrong copies set aside for `dep`: only `set_aside` puts a folder there."""
    out = set()
    top = os.path.join(root, FOLDER, dep)
    try:
        names = os.listdir(top)
    except (OSError, ValueError):
        return out
    for n in names:
        try:
            with open(os.path.join(top, n, "identity.json"), encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("ss58"):
            out.add((n.rsplit("-", 2)[0], str(rec["ss58"]), str(rec.get("enc_public_hex") or "")))
    return out


def _mtime(path: str) -> Optional[int]:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _half_moved(root: str, room_dir: str, dep: str, name: str) -> Optional[str]:
    """The room folder of a copy whose move stopped between its two halves: it is in `.wrong-copies/`, and the vault's half
    never followed."""
    top = os.path.join(room_dir, ROOM_FOLDER)
    try:
        tails = [n for n in os.listdir(top) if re.fullmatch(re.escape(name) + r"-\d{8}T\d{6}Z-[0-9a-f]{4}", n)]
    except OSError:
        return None
    left = [n for n in tails if not os.path.isdir(os.path.join(root, FOLDER, dep, n))]
    return os.path.join(top, left[0]) if len(left) == 1 else None


def _switched_off(room_dir: str, name: str) -> Optional[str]:
    """The room folder of a copy the person set aside with the switcher, when there is exactly one."""
    top = os.path.join(room_dir, ".set-aside")
    try:
        hits = [n for n in os.listdir(top) if n == name or n.startswith(name + ".")]
    except OSError:
        return None
    return os.path.join(top, hits[0]) if len(hits) == 1 else None


def _rebuilt(room: str, state: str) -> bool:
    """Was this room folder made again from the vault, after the copy itself ("Add from vault")? A receipt that was only in
    the old one is gone then. Rooms before this module left no mark, so a seat written well after the copy says it too."""
    try:
        with open(os.path.join(room, REBUILT_NAME), encoding="utf-8") as f:
            return json.load(f).get("sent") != "no"
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        return True
    seat = _mtime(os.path.join(room, "seat.json"))
    made = [m for m in (_mtime(os.path.join(state, n)) for n in ("restored-from-words.json", "reused-from.json")) if m]
    return seat is None or not made or seat > max(made) + 60 * 10**9


def join_state(root: str, room_dir: str, dep: str, name: str) -> str:
    """`no` (never sent), `refused`, `waiting`, `accepted`, or `unknown`. The room's folder holds what a deposit writes (the
    receipt), the vault what an answer was filed as, and either may hold both; so both are read. A refusal counts only when
    it was written AFTER every receipt: a request sent again has the same uuid, and rooms before 0.11.0 kept the old
    refusal beside it. Whatever does not read, or may have been lost, is `unknown`: never taken for "not sent"."""
    from content import operator_vault as ov
    room, state = os.path.join(room_dir, name), ov.state_dir(root, dep, name)
    lost = False
    if not os.path.isdir(room):
        half = _half_moved(root, room_dir, dep, name) or _switched_off(room_dir, name)
        room, lost = half or room, half is None
    got: dict = {"intake-receipt.json": [], "join-response.json": []}
    for what, rows in got.items():
        for path in (os.path.join(room, what), os.path.join(state, what)):
            try:
                with open(path, encoding="utf-8") as f:
                    row = json.load(f)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                row = None
            when = _mtime(path)
            if isinstance(row, dict) and when is not None:
                rows.append((when, row))
            else:
                lost = True
    asked, answers = got["intake-receipt.json"], got["join-response.json"]
    if any(a.get("status") == "accepted" for _w, a in answers):
        return "accepted"
    if lost:
        return "unknown"
    if not asked:
        return "unknown" if answers or _rebuilt(room, state) else "no"
    sent = max(w for w, _r in asked)
    return "refused" if any(a.get("status") == "rejected" and w > sent for w, a in answers) else "waiting"


def known_whole(addr: str, enc: str, roots: tuple) -> bool:
    """Does this computer hold this address with this very key already, as an identity that is no wrong copy?"""
    from content import operator_vault as ov
    return any(str(r.get("ss58") or "") == addr and r.get("enc_public_hex") == enc
               and not from_first_phrase(ov, at, d, n, addr) for at in roots for d, n, r in _records(ov, at))


def _records(ov, root: str):
    try:
        deps = ov.list_deployments(root)
    except (ov.VaultError, OSError):
        return
    for d in deps:
        try:
            names = ov.list_identities(root, d)
        except (ov.VaultError, OSError):
            continue
        for n in names:
            try:
                rec = ov.read_identity_safe(root, d, n)
            except (ov.VaultError, OSError):
                continue
            if isinstance(rec, dict):
                yield d, n, rec


def has_second_phrase(addr: str, enc: str, roots: tuple) -> bool:
    """Does this computer know that `addr` has more than the key `enc` its account words make? Its record says it was born
    with a second phrase (also when only the account words were given for it), or names another key and is no wrong copy."""
    from content import operator_vault as ov
    return any(str(r.get("ss58") or "") == addr and (
        bool(r.get("pq_native")) or (r.get("enc_public_hex") not in (None, "", enc) and not from_first_phrase(ov, at, d, n, addr)))
        for at in roots for d, n, r in _records(ov, at))


def find(roots: tuple, addr: str, *, words_enc: str, given_enc: str) -> list[dict]:
    """The wrong copies of `addr` in these vaults (the archives', and the person's own): `[{at, archive, identity, said}]`.
    `said`: made on the person's word that there is no second phrase."""
    from content import operator_vault as ov
    if not words_enc or not given_enc or words_enc == given_enc:
        return []
    return [{"at": root, "archive": d, "identity": n, "said": one_phrase(rec)} for root in roots for d, n, rec in _records(ov, root)
            if str(rec.get("ss58") or "") == addr and rec.get("enc_public_hex") == words_enc
            and not rec.get("pq_native") and from_first_phrase(ov, root, d, n, addr)]


def _room_has(room_dir: str, name: str) -> bool:
    """Any room folder of this archive for the address in `name` (`<label>--<addr8>`), under any label, whether it reads or not:
    an older one can be `operator--…` where the vault says something else, or be in the middle of its move. The copies set
    aside by this module are not counted."""
    tail = "--" + name.rsplit("--", 1)[-1]
    try:
        top = os.listdir(room_dir)
    except FileNotFoundError:
        return False
    inner = [n for d in top if d.startswith(".") and d != ROOM_FOLDER and os.path.isdir(os.path.join(room_dir, d))
             for n in os.listdir(os.path.join(room_dir, d))]
    return any(n == name or tail in n for n in top + inner)


def is_leftover(root: str, store, dep: str, name: str, addr: str, encs: tuple) -> bool:
    """Is this what a restore or a join that stopped before it wrote the keys left of `addr`, and nothing else? A person's
    active record with one of these keys (`encs`), ALONE in its folder: no key file, history, book or anything added later;
    no backup and nothing a refresh writes; and no room folder of `store` for that address, whether it reads or not (an older
    one keeps its keys itself). No one can use such a record, and it stands in the real one's way. Whatever does not read is not one."""
    from content import operator_vault as ov

    from .session import not_a_persons
    rec = _record(ov, root, dep, name)
    if str(rec.get("ss58") or "") != addr or not rec.get("enc_public_hex") or rec["enc_public_hex"] not in encs \
            or any(rec.get(k) for k in ("backed_up", "signer", "headless", "principal_book", "whoami_refreshed_at")):
        return False
    try:
        if ov.identity_kind(rec) != ov.OPERATOR or not_a_persons(rec) or not ov.is_active(rec) \
                or addr in store.held_addresses(dep) or _room_has(store.archive_dir(dep), name) \
                or _half_moved(root, store.archive_dir(dep), dep, name):
            return False

        def fails(e):
            raise e
        top = ov.identity_dir(root, dep, name)
        return all(files == (["identity.json"] if at == top else []) and not any(os.path.islink(os.path.join(at, d)) for d in dirs)
                   for at, dirs, files in os.walk(top, onerror=fails))
    except Exception:  # noqa: BLE001
        return False


def leftovers(places: tuple, addr: str, encs: tuple) -> list[dict]:
    """Every `is_leftover` of `addr`, as `find`, with `left`. `places`: `(vault, its store)` pairs."""
    from content import operator_vault as ov
    return [{"at": root, "archive": d, "identity": n, "said": False, "left": True}
            for root, store in places for d, n, _rec in _records(ov, root)
            if is_leftover(root, store, d, n, addr, encs)]


def superseded(root: str, dep: str, name: str, rec: dict, also: tuple = ()) -> bool:
    """Is this a wrong copy of an identity this computer knows to have more (`has_second_phrase`): the real one is back, or an
    archive's own record showed that there is a second phrase? Looked for in this vault and in `also` (the person's own
    store). Then it serves its archive and is offered for no other."""
    from content import operator_vault as ov
    addr, enc = str(rec.get("ss58") or ""), rec.get("enc_public_hex")
    if not addr or not enc or not from_first_phrase(ov, root, dep, name, addr):
        return False
    return has_second_phrase(addr, str(enc), (root,) + tuple(also))


def set_aside(root: str, room_dir: str, copy: dict) -> list[tuple]:
    """Move one wrong copy out of every listing; the caller holds its archive's identity lock. Returns the moves made, for
    `put_back`. Both folders move or neither does."""
    from content import operator_vault as ov
    dep, name = copy["archive"], copy["identity"]
    tail = f"{name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{_secrets.token_hex(2)}"
    # the room's folder first: stopped between the two, `join_state` reads it there (`_half_moved`) and the next restore
    # moves the vault's half
    pairs = [(os.path.join(room_dir, name), os.path.join(room_dir, ROOM_FOLDER, tail)),
             (ov.identity_dir(root, dep, name), os.path.join(root, FOLDER, dep, tail))]
    done: list[tuple] = []
    try:
        for src, dst in pairs:
            if os.path.isdir(src):
                os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
                os.rename(src, dst)
                done.append((src, dst))
        pointer = ov.active_identity_path(root, dep)
        try:
            with open(pointer, encoding="utf-8") as f:
                chosen = json.load(f)
        except (OSError, ValueError):
            chosen = None
        if isinstance(chosen, dict) and chosen.get("identity") == name:      # it pointed at what is no longer listed
            kept = os.path.join(root, FOLDER, dep, tail + ".active-identity.json")
            os.rename(pointer, kept)
            done.append((pointer, kept))
    except BaseException:
        put_back(done)
        raise
    return done


def put_back(moves: list[tuple]) -> None:
    """Undo `set_aside`, last move first. What is already in its place again is never overwritten."""
    for src, dst in reversed(moves):
        try:
            if os.path.lexists(dst) and not os.path.lexists(src):
                os.rename(dst, src)
        except OSError:
            continue


UNPROVEN = ("this computer holds a copy of this address with another key, made from your recovery words alone, and nothing here "
            "proves that these two phrases belong together. Open your encrypted backup file instead, or bring this identity "
            "back on an archive that knows it, where the room can check. Nothing was changed")


def kept(dep: str, state: str) -> str:
    """Why a copy stays on `dep`, by what its archive has."""
    if state == "accepted":
        return (f"On {dep} you keep using the copy made from your recovery words alone, because that archive has its key and "
                "it opens your books there. This identity can be used there once the custodian has changed the key.")
    if state == "waiting":
        return (f"The copy made from your recovery words alone stays on {dep}, because its join request there may still be "
                "answered.")
    return (f"The copy made from your recovery words alone stays on {dep}, because this computer cannot tell whether its join "
            "request there was sent.")


def said(dep: str, aside: list[dict], stay: list[dict], own_slot: str) -> Optional[str]:
    """What the person is told, or None. `dep`: the archive just restored on. `own_slot`: the store that is no archive, which
    has no name to say."""
    out = []
    there = sorted({r["archive"] for r in aside if r["archive"] != own_slot})
    if aside and not there:
        out.append("A copy of this identity, made from your recovery words alone, was in the way. It was set aside, not deleted.")
    elif aside:
        out.append(f"A copy of this identity, made from your recovery words alone, was in the way on {', '.join(there)}. It "
                   "was set aside, not deleted.")
        others = [d for d in there if d != dep]
        if others:
            out.append(f"You can join {', '.join(others)} with this identity now.")
    out += [kept(r["archive"], r["state"]) for r in sorted(stay, key=lambda r: r["archive"])]
    return " ".join(out) or None
