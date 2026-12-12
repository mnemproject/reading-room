"""Obeying the custodian's cleanup command (Q12; docs/actants-and-invites-design.md §3, "The cleanup command (Q12),
specified"; §7.7 item 4; §10 row D).

WHAT ARRIVES. When the custodian removes this machine from a namespace (or retires or revokes it by hand), the
custodian toolbox files a `key_cleanup` command into THIS machine's own principal book, as a PUBLIC leaf at
`/cleanup/<YYYY-MM>/<DD>/<command_id>.yobj` whose `sealed` field is the signed command sealed to this machine's
enc_key (`content.key_cleanup`, the format both sides share). The command names book uuids and nothing else, a
per-address sequence number, an issue time and a 7-day expiry, and is signed by the custodian.

WHAT THE ROOM CHECKS, in order, and deletes NOTHING unless every check passes:
  1. the signature is the custodian's, and that custodian is the one THIS machine's own whoami names
     (`whoami.custodian.address`, read live from the principal book);
  2. the target is this machine's own address;
  3. it has not expired;
  4. its sequence number is not below the highest this machine has acted on (kept in the identity folder's working
     state, `cleanup-state.json` beside `seat.json`, never in the vault: a wiped room loses it and still has 5 and
     the expiry);
  5. THE CHAIN, read now, shows no seat of this address that still reaches any named book: not on the book's own
     channel and not on any namespace channel above it. A command for a book still reached through any seat is
     refused whole. This is what makes a replay after a re-seat harmless.
  When the seat sets cannot be read (the relay door serves no namespace reads; a node that does not answer; a held
  book whose channel this room does not know), it FAILS CLOSED: nothing is deleted and the answer is
  `cannot_verify`. On a relay-door archive cleanup therefore never runs; rotating the book's key (Q18) is the remedy.

WHAT IT MAY DO. On the person's click (the page's), drop the content-key entries for exactly the named books, for this
one address, from this machine's keyring in the operator vault (`JoinService.keyring_path()`, the one keyring API the
room uses), and nothing else. The room never reads, prints or copies a key here: it removes its own copy. Then it signs
the answer, `key_cleanup_done` (the TARGET's signature over `content.key_cleanup.done_message`), and STAGES it as a
public leaf at `/cleanup/done/<command_id>.yobj` in the principal book. The answer reaches the chain only when the
person pushes that batch on the review sheet: a chain write is the person's word. A command that cannot be obeyed
(cannot_verify, expired, or refused with its signer and target proven) may be answered the same way, with its outcome;
one whose signer or target is not proven is shown and never answered (this machine signs nothing for it)."""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .session import JoinError, _call

STATE_NAME = "cleanup-state.json"
_COMMAND_PATH_RE = re.compile(r"^/cleanup/\d{4}-\d{2}/\d{2}/[A-Za-z0-9-]{1,128}\.yobj$")
#: the outcomes a person may answer with besides `done`; `refused` only once signer and target are proven
ANSWERABLE = ("cannot_verify", "expired_not_verified", "refused")
_STALE = ("what would be dropped now is not what the sheet showed (or no sheet was shown): nothing deleted; look at "
          "the command again")
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


class CleanupError(JoinError):
    """Refused (an API 400): nothing was deleted, signed or staged by this call."""


class CleanupStale(CleanupError):
    """The obey sheet the person saw is not what would be done now (an API 409): nothing was deleted."""


def obey_digest(command_id: str, seq: Any, drop_books: list) -> str:
    """What the person's yes is bound to: the command, its seq and exactly the books whose entries would leave."""
    import hashlib
    body = json.dumps({"command_id": command_id, "seq": seq, "drop": sorted(drop_books)}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:32]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lock(key: tuple) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def still_reached(reader: Any, address: str, channel: int) -> Optional[int]:
    """The channel (the book's own, or a namespace above it) on which `address` holds a seat, or None. Raises
    when the chain cannot answer: a seat not read is never read as "no seat"."""
    chain = [int(channel)] + [int(a) for a in reader.namespace_ancestors(int(channel))]
    for ch in chain:
        if address in set(reader.channel_actants(ch)) or address in set(reader.channel_listeners(ch)):
            return ch
    return None


class CleanupService:
    """`chain(archive)` is `BookService.namespace_reader`: `(reader, None)` or `(None, why)`. `verify` is the sr25519
    verifier (`content.reqauth.sr25519_verifier()`); both are seams for the suite's chain double."""

    def __init__(self, books: Any, browse: Any, staging: Any, mailbox: Any, *,
                 chain: Optional[Callable[[str], tuple]] = None, verify: Optional[Callable] = None,
                 clock: Callable[[], str] = _now) -> None:
        self.books = books
        self.join = books.join
        self.browse = browse
        self.staging = staging
        self.mailbox = mailbox
        self._chain = chain or books.namespace_reader
        self._verify = verify
        self._clock = clock

    # ------------------------------------------------------------------ plumbing

    def _verifier(self):
        if self._verify is not None:
            return self._verify
        from content.reqauth import sr25519_verifier
        return sr25519_verifier()

    def _state_path(self, archive: str) -> str:
        return os.path.join(self.join.workspace(archive), STATE_NAME)

    def _state(self, archive: str) -> dict:
        try:
            with open(self._state_path(archive), encoding="utf-8") as f:
                s = json.load(f)
            return s if isinstance(s, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _save_state(self, archive: str, state: dict) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(self._state_path(archive), json.dumps(state, indent=1, sort_keys=True), mode=0o600)

    def _principal(self, archive: str) -> dict:
        pb = self.books.principal_book(archive)
        if not pb or not pb.get("book"):
            raise CleanupError(f"{archive}: no principal book known: cleanup commands arrive there")
        return pb

    def _custodian(self, archive: str) -> Optional[str]:
        """The custodian THIS machine's own whoami names, read live (None when it cannot be read)."""
        live = self.books.live_whoami(archive)
        who = live[0] if live else None
        c = ((who or {}).get("custodian") or {}).get("address")
        return c if isinstance(c, str) and c else None

    def _list(self, archive: str, book: str, folder: str) -> list:
        try:
            return list(self.browse.list_folder(archive, book, folder).get("entries") or [])
        except JoinError:
            return []

    def _leaves(self, archive: str, book: str) -> list:
        rc = self.mailbox._rc()
        return [e for e in rc.walk_all_leaves(lambda f: self._list(archive, book, f), "/cleanup")
                if _COMMAND_PATH_RE.match(str(e.get("path") or ""))]

    def _answered(self, archive: str, book: str) -> set:
        """Command ids answered: anchored under `/cleanup/done/`, or staged there and waiting to be pushed."""
        out = set()
        for e in self._list(archive, book, "/cleanup/done"):
            name = str(e.get("name") or e.get("path") or "").rsplit("/", 1)[-1]
            if name.endswith(".yobj"):
                out.add(name[:-5])
        return out

    def _staged(self, archive: str, book: str) -> set:
        try:
            paths = self.staging.staged_paths(archive, book)
        except Exception:  # noqa: BLE001
            return set()
        return {p.rsplit("/", 1)[-1][:-5] for p in paths if str(p).startswith("/cleanup/done/")
                and str(p).endswith(".yobj")}

    def _open(self, archive: str, kl, entry: dict) -> dict:
        from content.key_cleanup import open_envelope
        raw = _call(self.mailbox._raw, kl, entry.get("kuri"))
        leaf = json.loads(raw)
        return open_envelope(leaf, self.mailbox._enc_priv(archive))

    def _held_books(self, archive: str) -> tuple:
        """`(ring_path, the uuids the keyring maps, coords from books.json)`."""
        from content.keyring import KeyRing
        path = self.join.keyring_path(archive)
        held: set = set()
        if path and os.path.exists(path):
            held = set(KeyRing.load(path).book_uuids())
        return path, held, (self.join._read(archive, "books.json") or {})

    # ------------------------------------------------------------------ the checks

    def evaluate(self, archive: str, cmd: dict, *, state: Optional[dict] = None) -> dict:
        """The verdict on one command, read now: `obey` (every check holds), `refused`, `cannot_verify` or
        `expired_not_verified`, with the reason and whether this machine may answer it. Deletes nothing."""
        from content.key_cleanup import command_refusal
        address = self.join.address(archive)
        state = self._state(archive) if state is None else state
        base = {"command_id": cmd.get("command_id"), "seq": cmd.get("seq"), "issued_at": cmd.get("issued_at"),
                "expires_at": cmd.get("expires_at"), "named": len(cmd.get("book_uuids") or ())}
        custodian = self._custodian(archive)
        if not custodian:
            return {**base, "verdict": "cannot_verify", "answerable": False,
                    "reason": "this machine's whoami cannot be read here, so the custodian it names is not known; "
                              "nothing deleted"}
        why = command_refusal(cmd, own_address=address, custodian=custodian, now=self._clock(),
                              verify=self._verifier(), highest_seq=state.get("highest_seq"))
        if why is not None:
            if "expired" in why:
                return {**base, "verdict": "expired_not_verified", "answerable": True, "reason": why}
            # a lower sequence number: signer and target are proven, so the answer is this machine's to sign
            return {**base, "verdict": "refused", "answerable": why.startswith("sequence "), "reason": why}
        # the command's chain must be this archive's: one custodian key may serve several chains, and a command signed
        # for another chain is not this machine's to obey (book uuids differ per archive, but the check is free)
        genesis = (self.join.archive_record(archive) or {}).get("genesis")
        if not genesis:
            return {**base, "verdict": "cannot_verify", "answerable": False,
                    "reason": "this archive's chain is not known here, so the command's chain cannot be checked; "
                              "nothing deleted"}
        if str(cmd.get("genesis") or "").lower() != str(genesis).lower():
            return {**base, "verdict": "refused", "answerable": False,
                    "reason": "the command is for another chain than this archive's; nothing deleted"}
        pb = self._principal(archive)
        try:
            ring_path, held, coords = self._held_books(archive)
        except Exception as exc:  # noqa: BLE001
            return {**base, "verdict": "cannot_verify", "answerable": True,
                    "reason": f"this machine's keyring cannot be read ({type(exc).__name__}); nothing deleted"}
        named = list(cmd["book_uuids"])
        if pb["book"] in named:
            return {**base, "verdict": "refused", "answerable": True,
                    "reason": "the command names this machine's own principal book, which no cleanup drops; "
                              "nothing deleted"}
        to_drop = [b for b in named if b in held]
        unplaced = [b for b in to_drop if not str((coords.get(b) or {}).get("channel") or "").isdigit()]
        if unplaced:
            return {**base, "verdict": "cannot_verify", "answerable": True, "held": len(to_drop),
                    "reason": f"{len(unplaced)} named book(s) held here have no known channel, so their seats cannot "
                              "be read; nothing deleted"}
        reader, cwhy = self._chain(archive)
        if reader is None:
            return {**base, "verdict": "cannot_verify", "answerable": True, "held": len(to_drop),
                    "reason": f"the seat sets cannot be read here ({cwhy}); nothing deleted"}
        try:
            for b in to_drop:
                ch = int(coords[b]["channel"])
                try:
                    hit = still_reached(reader, address, ch)
                except Exception as exc:  # noqa: BLE001 — a seat not read is never "no seat"
                    return {**base, "verdict": "cannot_verify", "answerable": True, "held": len(to_drop),
                            "reason": f"the seats over channel {ch} could not be read ({type(exc).__name__}); "
                                      "nothing deleted"}
                if hit is not None:
                    where = "its own channel" if hit == ch else f"namespace channel {hit} above it"
                    return {**base, "verdict": "refused", "answerable": True, "held": len(to_drop),
                            "reason": f"this machine still reaches the book on channel {ch} through a seat on {where}; "
                                      "nothing deleted"}
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        labels = [{"book": b, "label": str((coords.get(b) or {}).get("label") or b),
                   "channel": int(coords[b]["channel"])} for b in to_drop]
        return {**base, "verdict": "obey", "answerable": True, "held": len(to_drop), "drops": labels,
                "named_books": named, "digest": obey_digest(cmd["command_id"], cmd["seq"], to_drop),
                "reason": f"no seat of this machine reaches the {len(named)} named book(s); "
                          f"{len(to_drop)} key entr{'y' if len(to_drop) == 1 else 'ies'} held here would be dropped"}

    # ------------------------------------------------------------------ the page's read

    def commands(self, archive: str) -> dict:
        """Every cleanup command in this machine's principal book, each with its verdict now and whether it is
        answered. A leaf that does not open is listed as unreadable, never dropped."""
        pb = self._principal(archive)
        kl, _ = self.books.worktree(archive, pb["book"])
        answered, staged, state = self._answered(archive, pb["book"]), self._staged(archive, pb["book"]), \
            self._state(archive)
        out = []
        for e in self._leaves(archive, pb["book"]):
            cid = str(e["path"]).rsplit("/", 1)[-1][:-5]
            try:
                cmd = self._open(archive, kl, e)
            except Exception as exc:  # noqa: BLE001 — one bad leaf must not hide the others
                out.append({"command_id": cid, "path": e["path"], "verdict": "unreadable", "answerable": False,
                            "reason": f"the command does not open with this machine's key ({type(exc).__name__})"})
                continue
            v = self.evaluate(archive, cmd, state=state)
            v.update({"path": e["path"], "answered": cid in answered, "staged": cid in staged,
                      "acted": (state.get("acted") or {}).get(cid)})
            out.append(v)
        out.sort(key=lambda r: (str(r.get("issued_at") or ""), r.get("seq") or 0), reverse=True)
        return {"archive": archive, "principal_book": pb["book"], "commands": out,
                "highest_seq": state.get("highest_seq")}

    def _find(self, archive: str, command_id: str) -> tuple:
        pb = self._principal(archive)
        kl, _ = self.books.worktree(archive, pb["book"])
        for e in self._leaves(archive, pb["book"]):
            if str(e["path"]).rsplit("/", 1)[-1] == f"{command_id}.yobj":
                return pb, self._open(archive, kl, e)
        raise CleanupError(f"no cleanup command {command_id} in this machine's principal book")

    # ------------------------------------------------------------------ the person's click

    def _drop(self, archive: str, named: list) -> int:
        """Remove exactly the named books' entries from this address's keyring. Never reads a key out. The CALLER holds
        `JoinService._identity_lock(archive)`, the one lock every keyring writer takes (`collect_keys`,
        `register_keys`, `mnem migrate-identities`), so the read, the filter and the write are one step and the path
        is resolved under it; on Windows only its in-process half holds, as for every other writer."""
        from content.keyring import KeyRing
        ring_path = self.join.keyring_path(archive)
        if not ring_path or not os.path.exists(ring_path):
            return 0
        ring = KeyRing.load(ring_path)
        if not ring.per_book:
            raise CleanupError("this keyring holds one key for every book: one book's key cannot be dropped "
                               "from it; nothing deleted")
        keys = ring._keys  # noqa: SLF001 — the ring's own map, rebuilt without the named entries
        keep = {k: v for k, v in keys.items() if k not in set(named)}
        dropped = len(keys) - len(keep)
        if dropped:
            KeyRing(keep, default=ring._default, single=ring._single).save(ring_path)  # noqa: SLF001
        del keys, keep, ring
        return dropped

    def _stage_answer(self, archive: str, pb: dict, cmd: dict, outcome: str, dropped: int,
                      reason: Optional[str]) -> dict:
        from uuid import NAMESPACE_URL, uuid5

        from content.key_cleanup import KEY_CLEANUP_DONE_YTYPE, build_done, done_message, done_path
        address = self.join.address(archive)
        body = build_done(command_id=cmd["command_id"], target=address, outcome=outcome, dropped=dropped,
                          at=self._clock(), reason=(reason[:200] if reason else None))
        signer = self.join.chain_signer(archive, what="answer a cleanup command")
        if getattr(signer, "ss58_address", address) != address:
            raise CleanupError("this room's signer is not the acting identity: nothing was signed")
        sig = signer.sign(done_message(body))
        sig = (sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)).removeprefix("0x")
        leaf = {"ytype": KEY_CLEANUP_DONE_YTYPE, "ytype_label": "Key cleanup answer",
                "name": f"key-cleanup-done-{cmd['command_id'][:8]}", "label": f"key cleanup answer {cmd['seq']}",
                "description": f"answer to key cleanup command {cmd['command_id']}: {outcome}",
                "uuid": str(uuid5(NAMESPACE_URL, f"mnem:key_cleanup_done:{cmd['command_id']}")), "graph": [],
                **body, "signature": sig}
        path = done_path(cmd["command_id"])
        out = self.staging.stage_cleanup_done(archive, pb["book"], path, json.dumps(leaf, sort_keys=True).encode())
        return {"path": path, "staged": out, "outcome": outcome, "dropped": dropped,
                "review": f"/review/{archive}/{pb['book']}",
                "next": "the answer is staged in your principal book: push it from the review sheet"}

    def plan_obey(self, archive: str, command_id: str) -> dict:
        """The sheet before the click (§3: the person is shown each command and what would be dropped): the books the
        command names, the ones whose entries this machine holds and would drop, and the digest the yes must carry.
        Deletes, signs and stages nothing."""
        _pb, cmd = self._find(archive, command_id)
        if command_id in (self._state(archive).get("acted") or {}):
            raise CleanupError("this command was obeyed here already: its answer is `done`")
        v = self.evaluate(archive, cmd)
        if v["verdict"] != "obey":
            raise CleanupError(f"not obeyed: {v['reason']}")
        return {**v, "effect": "these books' content keys leave this machine's keyring (this machine can no longer "
                               "read them); then a signed answer `done` is staged in your principal book for you to "
                               "push"}

    def obey(self, archive: str, command_id: str, digest: Optional[str] = None) -> dict:
        """The person's yes to the obey sheet: re-check everything now, and only when the verdict is `obey` AND what
        would be dropped is what the sheet showed (`digest`), drop the named books' key entries for this address and
        stage the signed `done`. Anything else deletes nothing. A retry of an obeyed command re-stages its answer."""
        with _lock(("cleanup", archive)):
            pb, cmd = self._find(archive, command_id)
            state = self._state(archive)
            acted = (state.get("acted") or {}).get(command_id)
            if acted is None:
                # 1. every check, read now and OUTSIDE the keyring lock: the live whoami, the chain dial and the seat
                # reads over each held book's channel can each take seconds, and `_identity_lock` is held by every
                # keyring writer of EVERY archive (its in-process half is one process-wide lock), so none of that
                # network waiting happens under it
                v = self.evaluate(archive, cmd, state=state)
                if v["verdict"] != "obey":
                    raise CleanupError(f"not obeyed: {v['reason']}")
                if not digest or digest != v["digest"]:
                    raise CleanupStale(_STALE)
                # 2. under the lock, local reads only: the keyring again, then the drop. The digest is recomputed from
                # the keyring as it is NOW over the books the command names; it equals the confirmed one only if the
                # held set is exactly the one the checks above read the seats for, so a key collected (or dropped)
                # since the evaluate refuses as stale and nothing leaves.
                #
                # The window that remains: the chain can change between the seat reads in (1) and the drop (a seat
                # made in those moments is not seen). That is accepted. The seat check is advisory to the sheet, the
                # person confirmed that sheet, and every read-then-act has the same gap; the guarantee that matters,
                # "drop only books the sheet showed and the seats were read for", holds. The chain cannot be
                # re-checked under the lock without a network read: this room keeps no local seat cache that a
                # chain event updates, so a "cheap re-check" would be re-reading the result in (1).
                with self.join._identity_lock(archive):
                    try:
                        _ring_path, held_now, _coords = self._held_books(archive)
                    except Exception as exc:  # noqa: BLE001
                        raise CleanupError(f"not obeyed: this machine's keyring cannot be read ({type(exc).__name__}); "
                                           "nothing deleted") from exc
                    sheet_books = [d["book"] for d in v["drops"]]
                    now_drop = [b for b in cmd["book_uuids"] if b in held_now]
                    if obey_digest(cmd["command_id"], cmd["seq"], now_drop) != digest \
                            or sorted(now_drop) != sorted(sheet_books):
                        raise CleanupStale(_STALE)
                    # exactly the books the confirmed sheet showed (the digest binds them), never every named book
                    dropped = self._drop(archive, sheet_books)
                    # recorded BEFORE the answer is staged: a retry after a failed staging stages the same count and
                    # never re-runs the checks against a keyring it already changed
                    state["highest_seq"] = max(int(state.get("highest_seq") or 0), int(cmd["seq"]))
                    state.setdefault("acted", {})[command_id] = {"outcome": "done", "dropped": dropped,
                                                                 "at": self._clock(), "seq": cmd["seq"]}
                    self._save_state(archive, state)
                acted = state["acted"][command_id]
            return self._stage_answer(archive, pb, cmd, "done", int(acted["dropped"]), None)

    def answer(self, archive: str, command_id: str) -> dict:
        """The person's click for a command that is NOT obeyed: stage the signed answer with its outcome
        (cannot_verify, expired_not_verified or refused) and the reason. Deletes nothing."""
        with _lock(("cleanup", archive)):
            pb, cmd = self._find(archive, command_id)
            if command_id in (self._state(archive).get("acted") or {}):
                raise CleanupError("this command was obeyed here: its answer is `done`")
            v = self.evaluate(archive, cmd)
            if v["verdict"] == "obey":
                raise CleanupError("every check holds for this command: obey it, or leave it")
            if not v.get("answerable") or v["verdict"] not in ANSWERABLE:
                raise CleanupError(f"this machine signs no answer for it: {v['reason']}")
            return self._stage_answer(archive, pb, cmd, v["verdict"], 0, v["reason"])


__all__ = ["CleanupService", "CleanupError", "CleanupStale", "obey_digest", "still_reached", "STATE_NAME"]
