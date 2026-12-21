"""Identity plan I4: move the room identities that still
keep their own keys into the operator vault, so every identity lives in the one tree.

AS DECIDED (2026-11-04):
- A room identity is matched to its vault twin by ADDRESS. The vault's keys win.
- A room copy that is BYTE-identical to the vault's is removed. One that differs in any byte (formatting included) is
  REFUSED and reported — never overwritten — and the operator resolves it.
- An identity only the room holds moves into the vault by a RENAME, never a copy. Where the two trees are on
  different filesystems (a vault on an external drive, a supported setup) a rename cannot be atomic, so that
  identity is REFUSED and reported.
- A dry run first (`plan`); `apply` is idempotent and records what it did in the identity's folder.

Two refinements were PROPOSED: comparing parsed key material instead of bytes, and a cross-device
copy-fsync-verify-remove. The first is now built for the KEYRING ONLY, opt-in (2026-11-15): with `merge_keyrings`, a room keyring that differs from the vault's is MERGED, not refused —
- the UNION of the two rings' per-book keys; a book that holds DIFFERENT keys in the two rings, or a differing
  default / single-key flag, still REFUSES (nothing is guessed);
- the vault's original is kept beside it (`content-keyring.pre-merge-<stamp>.json`) and the room's original MOVES into
  the vault too (`content-keyring.from-room-<stamp>.json`), so both originals survive and no key copy is left in the
  room's folder;
- the merged ring is re-read and checked to hold every key of both originals before the room's file leaves.
The join keys are never merged. With `same_parsed_join_keys` (2026-11-15) a room copy that parses to the
SAME fields and values as the vault's (only the formatting differs) is removed as a duplicate — re-checked at the
moment of removal; any difference in any field still refuses. The cross-device copy is still not built.

WHAT MOVES, per identity folder that still holds `join-keys.json` or `<archive>-keyring.json`: the join keys → the
vault identity's `keys/join-keys.json`, the keyring → its `keys/content-keyring.json`. Before them, nothing that moves
a key: the vault record for an identity it did not know (public fields only), the folder's SEAT, the backup marker
re-pointed at the vault's key file, a Packet 2 the vault has none of (its relay token into `keys/relay.token`), and the
folder's backup ack when the vault records none.

CRASH SAFETY. Everything that can refuse is checked in the PLAN, before anything is written (the one exception: a
keyring MERGE re-checks at apply time and refuses, restoring the vault's ring, if anything moved under it); the two key moves come
last, back to back; and the room reads a half-migrated folder from whichever side holds each file (`JoinService.
keyring_path`, `_read`'s vault fallback). So a run stopped at any step boundary leaves the folder readable, and the
next run finishes it. `apply` holds the identity lock, which the room's keyring writers take too.

Nothing here prints, logs or returns a key: plans and the record carry paths, names and addresses only."""
from __future__ import annotations

import errno
import json
import os
from datetime import datetime, timezone
from typing import Optional

from .session import _LABEL_NAME, SEAT_NAME, JoinError, JoinService, _call

#: What `apply` leaves in each identity folder it touched: the steps it took, appended as it goes.
RECORD_NAME = "vault-migration.json"
PENDING_NAME = ".key-backup-pending.json"
ACKS_NAME = "key-backup-acks.json"

DONE, MIGRATE, REFUSED = "done", "migrate", "refused"


class Refused(Exception):
    """This identity cannot be migrated as things stand; the message says why (no secret in it)."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _json(path: str, what: str):
    try:
        return json.loads(_bytes(path) or b"")
    except ValueError:
        raise Refused(f"its {what} does not parse — repair or remove it first") from None


def _existing(path: str) -> str:
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def same_device(a: str, b: str) -> bool:
    """Whether a rename from `a` to the place `b` can be atomic: both on one filesystem (`b` may not exist yet —
    its nearest existing parent decides)."""
    return os.stat(a).st_dev == os.stat(_existing(b)).st_dev


def move_no_clobber(src: str, dst: str) -> None:
    """Rename `src` to `dst`, refusing if `dst` exists — POSIX `rename` would overwrite it silently. A hard link
    is created first (it fails on an existing `dst`, atomically) and the old name removed: one file, two names for
    an instant, never a copy and never two files."""
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError as e:
        if e.errno == errno.EXDEV:
            raise
        # a filesystem without hard links: the caller holds the identity lock and has just checked `dst` is
        # absent, so a plain rename (the move that was decided) finishes the job
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "exists", dst) from None
        os.rename(src, dst)
        return
    os.unlink(src)


def _two_names(src: str, dst: str) -> bool:
    """ONE file under two REAL names: a move cut short between its link and its unlink. Never a symlink on either
    name, never one name reached by two paths (a directory symlink): removing the room's name then deletes the
    only copy."""
    if os.path.islink(src) or os.path.islink(dst):
        return False
    a, b = os.lstat(src), os.lstat(dst)
    return ((a.st_dev, a.st_ino) == (b.st_dev, b.st_ino) and a.st_nlink >= 2
            and os.path.realpath(src) != os.path.realpath(dst))


def _removable(src: str, dst: str, because: str) -> bool:
    """Whether removing the room's `src` leaves the key in the vault's `dst`: checked in the plan AND again at the
    moment of removal."""
    if not os.path.lexists(dst) or os.path.islink(dst) or os.path.islink(src):
        return False
    if because == CUT_SHORT:
        return _two_names(src, dst)
    if not os.path.samefile(src, dst) and because == SAME_PARSED:
        return _parsed_equal(_bytes(src), _bytes(dst))
    return not os.path.samefile(src, dst) and _bytes(dst) == _bytes(src)


class _Num(tuple):
    """A JSON number kept as its source text, so 1, 1.0 and true never compare equal."""


def _no_constant(name):
    raise ValueError(f"JSON constant {name} refused")


def _no_duplicates(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("a duplicated field")             # the field's NAME is never echoed
        d[k] = v
    return d


def _strict_json(raw: Optional[bytes]):
    """A join-keys file parsed the way its READERS can read it — strict UTF-8 (a BOM or UTF-16 refuses, as
    `json.load` on a UTF-8 text file does) — and stricter still: duplicate fields, NaN/Infinity refuse, and numbers
    keep their source text. Raises ValueError; the message never carries a value."""
    if raw is None:
        raise ValueError("missing")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("not UTF-8") from None
    if text.startswith("\ufeff"):
        raise ValueError("a byte-order mark")
    return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant,
                      parse_int=lambda t: _Num(("int", t)), parse_float=lambda t: _Num(("float", t)))


def _parsed_equal(a: Optional[bytes], b: Optional[bytes]) -> bool:
    """Two JSON files holding the SAME fields and values, however they are whitespace-formatted, both readable by
    the real loaders. Anything else — unparsable, a BOM, a duplicate field, 1 vs 1.0 vs true: False."""
    try:
        x, y = _strict_json(a), _strict_json(b)
    except (ValueError, RecursionError):
        return False
    return isinstance(x, dict) and x == y


SAME_PARSED = "the same fields and values as the vault's (only the formatting differs)"
CUT_SHORT = "the vault's own file, under a second name"


def _ring(path: str, whose: str):
    """A keyring parsed for the merge (never printed). A ring that does not parse refuses the merge."""
    from content.keyring import KeyRing
    try:
        return KeyRing.load(path)
    except (OSError, ValueError, TypeError, AttributeError):
        raise Refused(f"{whose} keyring does not parse — repair it first; nothing is merged") from None


def _resolves(ring, book: str):
    """The key `ring` answers for `book` (a listed key, or a catch-all default), or None when it answers nothing."""
    k = ring._keys.get(book)
    if k is not None:
        return k
    return ring._default if ring._default_covers_all() else None


def _empty(ring) -> bool:
    return not ring._keys and ring._default is None


def _merged_rings(room_path: str, vault_path: str) -> tuple:
    """(merged ring data, books only the room lists, books only the vault lists) — or Refused when the merge would
    change the key ANY book resolves to in either ring (a listed key against a listed key OR against the other ring's
    catch-all default), or would change which books a default answers for. Returns COUNTS and book ids, never keys."""
    room, vault = _ring(room_path, "the room's"), _ring(vault_path, "the vault's")
    if _empty(room) or _empty(vault):
        src = vault if _empty(room) else room                      # the merge IS the non-empty ring, model and all
        default, single, keys = src._default, src._single, dict(src._keys)
    else:
        if room._default_covers_all() != vault._default_covers_all():
            raise Refused("one keyring is single-key (a default for every book) and the other per-book — a person "
                          "decides which")
        if room._default is not None and vault._default is not None and room._default != vault._default:
            raise Refused("the room's and the vault's keyrings hold DIFFERENT default keys — a person decides which")
        books = set(room._keys) | set(vault._keys)
        clash = sorted(b for b in books if None not in (_resolves(room, b), _resolves(vault, b))
                       and _resolves(room, b) != _resolves(vault, b))
        if clash:
            raise Refused(f"{len(clash)} book(s) resolve to DIFFERENT keys in the room's and the vault's keyrings "
                          f"({', '.join(clash[:5])}{' …' if len(clash) > 5 else ''}) — nothing is merged; a person "
                          "decides which key is right")
        keys = dict(vault._keys)
        keys.update(room._keys)
        default = vault._default if vault._default is not None else room._default
        # a catch-all stays a catch-all (with listed keys that needs the flag); a per-book ring never becomes one
        single = room._default_covers_all() and (room._single or vault._single or bool(keys))
    data = {"default": default.hex() if default is not None else None,
            "keys": {k: v.hex() for k, v in sorted(keys.items())}, "single": bool(single)}
    return data, sorted(set(room._keys) - set(vault._keys)), sorted(set(vault._keys) - set(room._keys))


def _merge_step(src: str, dst: str) -> dict:
    if not same_device(src, dst):
        raise Refused("its keyring cannot be merged: the vault is on another filesystem, and the room's original "
                      "must MOVE into the vault (a copy is not what was decided)")
    _data, room_only, vault_only = _merged_rings(src, dst)
    return {"do": "merge keyring", "what": "keyring", "path": src, "vault_copy": dst,
            "room_only": len(room_only), "vault_only": len(vault_only)}


def _key_step(src: str, dst: str, what: str, *, merge: bool = False, same_parsed: bool = False) -> Optional[dict]:
    mine = _bytes(src)
    if mine is None:
        return None
    if os.path.islink(src) or os.path.islink(dst):
        raise Refused(f"its {what} or the vault's is a symbolic link — nothing is removed or moved through a link; "
                      "resolve it by hand")
    if os.path.lexists(dst) and os.path.samefile(src, dst):
        if _two_names(src, dst):
            return {"do": "remove", "what": what, "path": src, "vault_copy": dst, "because": CUT_SHORT}
        raise Refused(f"the vault's {what} IS the room's file, reached by another path (a linked folder) — removing "
                      "the room's would delete the only copy; resolve the link by hand")
    theirs = _bytes(dst)
    if theirs is None:
        if not same_device(src, dst):
            raise Refused(f"its {what} cannot be MOVED into the vault: the vault is on another filesystem, and a copy "
                          "is not what was decided (a person decides)")
        return {"do": "move", "what": what, "from": src, "to": dst}
    if theirs == mine:
        return {"do": "remove", "what": what, "path": src, "vault_copy": dst, "because": "byte-identical to the vault's"}
    if merge and what == "keyring":
        return _merge_step(src, dst)
    if same_parsed and what == "join keys" and _parsed_equal(mine, theirs):
        # 2026-11-15: a reformatted copy of the SAME join keys is a duplicate
        return {"do": "remove", "what": what, "path": src, "vault_copy": dst, "because": SAME_PARSED}
    hint = (" (or run with --merge-keyrings to merge the two)" if what == "keyring"
            else _how_join_keys_differ(mine, theirs)
            + (" (or run with --same-parsed-join-keys to remove the room's reformatted copy)"
               if _parsed_equal(mine, theirs) else ""))
    raise Refused(f"its {what} differs from the vault's ({dst}) — the vault's copy wins, so the room's is never "
                  f"written over: compare them and keep one{hint}")


ADDRESS_FIELD = "sr25519_address"


# the join-keys schema's field names (content.operator_vault.JOIN_KEYS_FIELDS, plus the label) — the ONLY names a
# diagnosis prints; a field the file invents is COUNTED, never named, since a name is file content too
KNOWN_JOIN_KEYS_FIELDS = ("sr25519_mnemonic", "sr25519_address", "enc_public_hex", "enc_private_hex", "profile", "name")


def _how_join_keys_differ(room: bytes, vault: bytes) -> str:
    """A DIAGNOSIS of two join-keys files that differ, in KNOWN FIELD NAMES and same/different only — never a value,
    since the values are secret keys (2026-11-15). The public chain address is compared,
    and named the same or different, but not printed either."""
    try:
        a, b = _strict_json(room), _strict_json(vault)
    except (ValueError, RecursionError) as e:
        which = "room's" if not _parses(room) else "vault's"
        return f" [the {which} file is not strict UTF-8 JSON the readers can load ({e})]"
    if not isinstance(a, dict) or not isinstance(b, dict):
        return " [one of the two files is not a JSON object]"
    known = [f for f in KNOWN_JOIN_KEYS_FIELDS]
    only_room = [f for f in known if f in a and f not in b]
    only_vault = [f for f in known if f in b and f not in a]
    changed = [f for f in known if f in a and f in b and a[f] != b[f]]
    others = sorted((set(a) | set(b)) - set(known))
    other_diff = sum(1 for k in others if a.get(k, _MISSING) != b.get(k, _MISSING))
    if ADDRESS_FIELD in a and ADDRESS_FIELD in b:
        addr = "SAME chain address" if a[ADDRESS_FIELD] == b[ADDRESS_FIELD] else "DIFFERENT chain addresses"
    else:
        addr = "chain address not in both"
    parts = [addr]
    if changed:
        parts.append("fields with different values: " + ", ".join(changed))
    if only_room:
        parts.append("only in the room's: " + ", ".join(only_room))
    if only_vault:
        parts.append("only in the vault's: " + ", ".join(only_vault))
    if other_diff:
        parts.append(f"{other_diff} other (unnamed) field(s) differ")
    if not (changed or only_room or only_vault or other_diff):
        parts.append("same fields and values — only the formatting differs")
    return " [" + "; ".join(parts) + "]"


_MISSING = object()


def _parses(raw: bytes) -> bool:
    try:
        _strict_json(raw)
        return True
    except (ValueError, RecursionError):
        return False


def _plan_one(join: JoinService, dep: str, ident: str, merge_keyrings: bool = False,
              same_parsed_join_keys: bool = False) -> dict:
    from content import operator_vault as ov
    d = os.path.join(join.archive_dir(dep), ident)
    legacy = os.path.join(d, "join-keys.json")
    room_ring = os.path.join(d, f"{dep}-keyring.json")
    has_seat = os.path.exists(os.path.join(d, SEAT_NAME))
    if not os.path.exists(legacy) and not os.path.exists(room_ring):
        return {"identity": ident, "address": join.address(dep, ident), "outcome": DONE,
                "reason": "seated: its keys are in the vault", "steps": []}
    if os.path.exists(legacy):
        keys = _json(legacy, "join-keys.json")
        address = str((keys if isinstance(keys, dict) else {}).get("sr25519_address") or "")
    elif has_seat:
        address = join._seat_unchecked(d)["address"]
    else:
        raise Refused("it holds a keyring and neither its join keys nor a seat")
    if not address:
        raise Refused("its join-keys.json names no address")
    root = join._vault_root()
    if ov.is_synced_location(root):
        raise Refused(f"the operator vault at {root} is in a cloud-synced folder")
    steps: list = []
    try:
        name = ov.identity_for_address(root, dep, address)
    except ov.UnknownChoice:
        name = None
    except ov.AmbiguousChoice as e:
        raise Refused(f"the vault records this address {len(e.options)} times ({', '.join(e.options)}) — resolve "
                      "that first") from None
    if name is None:
        try:
            with open(os.path.join(d, _LABEL_NAME), encoding="utf-8") as f:
                label = f.read().strip()
        except OSError:
            label = ""
        label = label or ident.split("--")[0]
        try:
            name = ov.identity_dirname(label, address)
        except ValueError:
            raise Refused(f"{label!r} cannot name a vault identity") from None
        if os.path.lexists(ov.identity_dir(root, dep, name)):
            raise Refused(f"the vault folder {name} exists and records another address")
        rec: dict = {}
        steps.append({"do": "record", "vault_identity": name, "label": label})
    else:
        # STRICT: a record that does not read must not pass as an active operator and be seated (it would then
        # fail closed at every key read and leave the identity stuck)
        try:
            rec = ov.read_identity(root, dep, name)
        except (ov.VaultError, OSError, ValueError) as e:
            raise Refused(f"the vault's record {name} does not read ({type(e).__name__}) — repair it first") from None
        if not isinstance(rec, dict):
            raise Refused(f"the vault's record {name} is missing or not a record — repair it first")
        problem = join._record_shape_problem(rec)
        if problem:
            raise Refused(f"the vault's record {name} does not read ({problem}) — repair it first")
        try:
            kind = ov.identity_kind(rec)
        except ov.VaultError as e:
            raise Refused(f"the vault's record {name} does not read ({type(e).__name__}) — repair it first") from None
        if kind != ov.OPERATOR:
            raise Refused(f"the vault records this address as the {kind} ({name})")
        if not ov.is_active(rec):
            raise Refused(f"the vault records {name} as {rec.get('status')!r} — set it back to active, or retire the "
                          "room's copy by hand")
    if has_seat:
        # which identity the seat names first, so a seat naming another identity says so; then the full check,
        # which also refuses a seat whose vault record does not read
        named = _call(join._load().vcli.read_workspace_seat, d)
        if named is None:
            raise Refused("its seat went away while it was being read — run the migration again")
        if named.get("address") != address or named.get("identity") != name:
            raise Refused(f"its seat names {named.get('identity')} ({named.get('address')}), not the vault's {name} "
                          "for this address")
        join._check_seat(d, named)         # the full check, on the SAME read
    else:
        steps.append({"do": "seat", "vault_identity": name})
    kdir = ov.keys_dir(root, dep, name)
    if os.path.exists(os.path.join(d, PENDING_NAME)):
        marker = _json(os.path.join(d, PENDING_NAME), "backup marker")
        if not isinstance(marker, dict):
            raise Refused("its backup marker is not a marker — repair or remove it first")
        if marker.get("keyfile") != os.path.join(kdir, ov.JOIN_KEYS_NAME):
            steps.append({"do": "repoint marker", "to": os.path.join(kdir, ov.JOIN_KEYS_NAME)})
    packet2_path = os.path.join(d, "join-response.json")
    if os.path.exists(packet2_path):
        packet2 = _json(packet2_path, "join-response.json (Packet 2)")
        if not isinstance(packet2, dict):
            raise Refused("its join-response.json (Packet 2) is not a join response")
        if not os.path.exists(os.path.join(ov.state_dir(root, dep, name), "join-response.json")):
            token = ov.read_relay_token(root, dep, name) if os.path.isdir(kdir) else None
            if token and packet2.get("relay_token") and packet2["relay_token"] != token:
                raise Refused("its Packet 2 carries a relay token other than the one the vault holds — keep one")
            steps.append({"do": "file packet 2"})
    if os.path.exists(os.path.join(d, ACKS_NAME)) and not ov.is_backed_up(rec):
        acks = _json(os.path.join(d, ACKS_NAME), "backup acks")
        if not (isinstance(acks, list) and all(isinstance(a, dict) for a in acks)):
            raise Refused("its key-backup-acks.json is not a list of acks — repair or remove it first")
        ack = acks[-1] if acks else None
        if ack and isinstance(ack.get("fingerprint"), dict) and ack["fingerprint"].get("sr25519_address") == address:
            steps.append({"do": "record backup"})
    # THE KEYS LAST, back to back: the keyring, then the join keys (once they leave, the folder is seated)
    for st in (_key_step(room_ring, os.path.join(kdir, ov.KEYRING_NAME), "keyring", merge=merge_keyrings),
               _key_step(legacy, os.path.join(kdir, ov.JOIN_KEYS_NAME), "join keys",
                         same_parsed=same_parsed_join_keys)):
        if st:
            steps.append(st)
    return {"identity": ident, "address": address, "vault_identity": name, "outcome": MIGRATE, "steps": steps}


def _guarded(join: JoinService, dep: str, ident: str, merge_keyrings: bool = False,
             same_parsed_join_keys: bool = False) -> dict:
    try:
        return _plan_one(join, dep, ident, merge_keyrings, same_parsed_join_keys)
    except Refused as e:
        return {"identity": ident, "address": None, "outcome": REFUSED, "reason": str(e), "steps": []}
    except JoinError as e:            # the room's own refusals carry their remedy, never a secret
        return {"identity": ident, "address": None, "outcome": REFUSED, "reason": str(e), "steps": []}
    except Exception as e:  # noqa: BLE001 — ONE identity that does not read is its own row, never the run's end
        from content import operator_vault as ov
        if isinstance(e, ov.VaultError):
            return {"identity": ident, "address": None, "outcome": REFUSED, "reason": str(e), "steps": []}
        return {"identity": ident, "address": None, "outcome": REFUSED, "steps": [],
                "reason": f"it does not read ({type(e).__name__}) — nothing was changed"}


def plan(join: JoinService, dep: str, *, merge_keyrings: bool = False, same_parsed_join_keys: bool = False) -> list:
    """The DRY RUN: what `apply` would do for each identity folder of `dep`. Reads, never writes."""
    return [_guarded(join, dep, i, merge_keyrings, same_parsed_join_keys) for i in join.identities(dep)]


def _record(d: str, root: str, name: str, step: dict, run_at: str) -> None:
    from content.keyring import atomic_write_text
    path = os.path.join(d, RECORD_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            log = json.load(f)
        if not isinstance(log, list):
            log = []
    except (OSError, ValueError):
        log = []
    if not log or log[-1].get("at") != run_at:
        log.append({"at": run_at, "vault": root, "vault_identity": name, "steps": []})
    log[-1]["steps"].append(step)
    atomic_write_text(path, json.dumps(log, indent=2), mode=0o600)


def _do(join: JoinService, dep: str, d: str, p: dict, s: dict) -> None:
    from content import operator_vault as ov
    from content.keyring import atomic_write_text
    root, name = join._vault_root(), p["vault_identity"]
    if s["do"] == "record":
        legacy = json.loads(_bytes(os.path.join(d, "join-keys.json")) or b"{}")
        got = ov.init_identity(root, dep, label=s["label"], ss58=p["address"],
                               enc_public_hex=legacy.get("enc_public_hex"), profile=legacy.get("profile") or {})
        if got != name:
            raise Refused(f"the vault named the new record {got}, not {name}")
    elif s["do"] == "seat":
        join._load().vcli.write_workspace_seat(d, deployment=dep, identity=name, address=p["address"], root=root)
    elif s["do"] == "repoint marker":
        mp = os.path.join(d, PENDING_NAME)
        with open(mp, encoding="utf-8") as f:
            marker = json.load(f)
        marker["keyfile"] = s["to"]
        atomic_write_text(mp, json.dumps(marker, indent=2), mode=0o600)
    elif s["do"] == "file packet 2":
        with open(os.path.join(d, "join-response.json"), encoding="utf-8") as f:
            packet2 = json.load(f)
        ov.write_state(root, dep, name, "join-response.json", packet2)
        os.remove(os.path.join(d, "join-response.json"))
    elif s["do"] == "record backup":
        with open(os.path.join(d, ACKS_NAME), encoding="utf-8") as f:
            ack = json.load(f)[-1]
        ov.record_backup(root, dep, name, where=str(ack.get("backed_up_at") or "recorded by the room"),
                         kinds=ack.get("kinds") or ov.REQUIRED_BACKUP_KINDS, fingerprint=dict(ack["fingerprint"]))
    elif s["do"] == "move":
        os.makedirs(os.path.dirname(s["to"]), mode=0o700, exist_ok=True)
        try:
            move_no_clobber(s["from"], s["to"])
        except FileExistsError:
            raise Refused(f"{s['to']} appeared while migrating — nothing is written over") from None
    elif s["do"] == "merge keyring":
        s.update(_merge_keyring(s["path"], s["vault_copy"]))   # the backup names go into the record
    elif s["do"] == "remove":
        # RE-CHECKED at the moment of removal: the vault's copy must still exist, still be a real file of its own (or
        # the same file under a second real name), and still hold the same bytes
        if not _removable(s["path"], s["vault_copy"], s["because"]):
            raise Refused(f"the vault's {s['what']} changed while migrating — the room's copy is kept")
        os.remove(s["path"])


def _same_answers(orig, merged) -> bool:
    """Every book `orig` answers for, `merged` answers with the same key — and a catch-all stays a catch-all."""
    if orig._default_covers_all() and _resolves(merged, "\x00not-a-book") != orig._default:
        return False
    return all(_resolves(merged, b) == k for b, k in orig._keys.items())


def _merge_keyring(src: str, dst: str) -> dict:
    """Merge the room's keyring `src` into the vault's `dst`, crash-safe and idempotent (the caller holds the
    identity lock; archivist-side vault writers do not, so the vault's bytes are read ONCE and checked again just
    before they are replaced). Recomputed from disk NOW, never from the plan:
      1. snapshot the vault's ring into a backup beside it (a new file, never over an existing one) — skipped when
         the vault's ring already IS the merge (a re-run after a kill between 3 and 5: the first backup is the
         original);
      2. compute the union from that backup and the room's ring;
      3. write it to the vault's ring (atomic), unless the vault's bytes changed since 1 (refused, nothing written);
      4. re-read it and check it answers every book of BOTH originals with the same key — or put the snapshot back;
      5. MOVE the room's original into the vault (0600), beside the backup.
    Returns the backup names (for the record). Nothing here prints, logs or returns a key."""
    from content.keyring import atomic_write_bytes, atomic_write_text
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    kdir, base = os.path.dirname(dst), os.path.splitext(os.path.basename(dst))[0]
    keep_vault = os.path.join(kdir, f"{base}.pre-merge-{stamp}.json")
    keep_room = os.path.join(kdir, f"{base}.from-room-{stamp}.json")
    if os.path.lexists(keep_vault) or os.path.lexists(keep_room):
        raise Refused("a merge backup with this timestamp already exists — run again in a second")
    snapshot = _bytes(dst)
    if snapshot is None:
        raise Refused("the vault's keyring vanished while merging — nothing is changed")
    atomic_write_bytes(keep_vault, snapshot, mode=0o600)
    data, _room_only, _vault_only = _merged_rings(src, keep_vault)
    out = {"vault_backup": os.path.basename(keep_vault), "room_original": os.path.basename(keep_room)}
    already = _ring(keep_vault, "the vault's")
    if json.loads(json.dumps(data))["keys"] == {k: v.hex() for k, v in already._keys.items()} and \
            data["single"] == already._single and data["default"] == (already._default.hex() if already._default
                                                                     is not None else None):
        os.remove(keep_vault)                    # the vault already holds the merge: its first backup is the original
        out["vault_backup"] = None
    else:
        if _bytes(dst) != snapshot:
            raise Refused("the vault's keyring changed while merging — nothing is written; run again")
        atomic_write_text(dst, json.dumps(data, indent=2), mode=0o600)
    merged = _ring(dst, "the merged")
    for whose, path in (("vault's original", keep_vault if out["vault_backup"] else dst), ("room's original", src)):
        if not _same_answers(_ring(path, f"the {whose}"), merged):
            if out["vault_backup"]:
                atomic_write_bytes(dst, snapshot, mode=0o600)
            raise Refused(f"the merged keyring does not answer every book of the {whose} with the same key — the "
                          "vault's ring is put back and the room's is kept")
    try:
        move_no_clobber(src, keep_room)
    except FileExistsError:
        raise Refused(f"{keep_room} appeared while merging — the room's keyring is kept where it is") from None
    os.chmod(keep_room, 0o600)
    return out


def _apply_one(join: JoinService, dep: str, p: dict) -> dict:
    d = os.path.join(join.archive_dir(dep), p["identity"])
    root, run_at, done = join._vault_root(), _now(), []
    try:
        for s in p["steps"]:
            _do(join, dep, d, p, s)
            done.append(s)
            _record(d, root, p["vault_identity"], s, run_at)      # after EVERY step, so a kill loses nothing
    except Refused as e:
        return dict(p, outcome=REFUSED, reason=f"stopped part way ({e}); a re-run continues from there", steps=done)
    except OSError as e:
        why = "the vault is on another filesystem" if e.errno == errno.EXDEV else type(e).__name__
        return dict(p, outcome=REFUSED, reason=f"stopped part way ({why}); a re-run continues from there", steps=done)
    except (Exception, SystemExit) as e:  # noqa: BLE001 — one identity's failure is its row, never the run's end
        from content import operator_vault as ov
        why = str(e) if isinstance(e, (JoinError, ov.VaultError)) else type(e).__name__
        return dict(p, outcome=REFUSED, reason=f"stopped part way ({why}); a re-run continues from there", steps=done)
    return dict(p, outcome=DONE, steps=done)


def apply(join: JoinService, dep: str, *, merge_keyrings: bool = False, same_parsed_join_keys: bool = False) -> list:
    """Do what `plan` says, under the identity lock (the room's keyring writers take it too), re-planning first so
    the run acts on what is on disk NOW. A refused identity is left exactly as it was; one already done is left
    alone."""
    with join._identity_lock(dep):
        return [_apply_one(join, dep, p) if p["outcome"] == MIGRATE else p
                for p in plan(join, dep, merge_keyrings=merge_keyrings,
                              same_parsed_join_keys=same_parsed_join_keys)]
