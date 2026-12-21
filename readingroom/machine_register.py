"""Minting this machine's own identity and registering it (organization plan O14-O16, room B2, second half).

THE MODEL (O16). The person's ROOT identity is made from their recovery words and is present on any machine where the
words were entered. A MACHINE identity is minted on ONE machine, kept in that machine's keystore (the operator vault),
and does the everyday seats and signing. It is NOT a recovery-word identity: no words are shown, no backup is asked
for, the room invents no recovery path (it is retired with the machine, and the root's words recreate nothing here).

WHERE THE KEY LIVES. In the operator vault, in the SAME layout every identity there has (`keys/join-keys.json`, 0600,
written by the archivist's own `VaultSink`); the only difference is a non-secret `machine` block in the vault's
`identity.json` (`{name, root, minted_at}`) that marks it, and a backup ack that says in words that none is kept. The
sr25519 seed is generated in this process (never shown, returned, logged or written outside the vault); the room's data
dir holds the seat (`seat.json`) and working state only, as for every identity.

THE FLOW, nothing signed without the person's yes:
1. `mint(archive, name, click=True)`: the person's click. Refused unless the acting identity is the ROOT (a vault
   identity whose words open here, not a machine identity) and the room holds no machine identity for this archive yet.
2. `plan(archive)`: reads the directory, REFUSES a machine name the archive already lists for this person (before
   anything is signed), builds the v2 bundle (`register_machine`) or the address bundle (`add_machine_address`, when the
   directory already lists a machine of this person with THIS machine's fingerprint), has the machine key sign it (its
   own proof of possession; a local signature, no chain write), STAGES it in the root's principal book and returns the
   sheet: the machine name, the new address, which identity signs (the root), the machine ID's fingerprint, what is
   sent (identity fields only: NO specs, O16), the two acts and a digest of exactly that.
3. `confirm(archive, digest)`: the person's ONE yes. Pushes exactly the staged bundle and files ONE request, signed
   with the root from this machine. A retry after a failed filing files it without a second push.
4. `status(archive)`: pending (with the custodian's reason), done or refused (with the reason). When it is `done`, the
   room's acting identity for the archive becomes the machine identity, ONCE (through the existing identity switcher:
   `JoinService.set_active`); the root stays held and selectable (it approves the next machine), and a person who
   switches back is not switched again.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets as _secrets
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from content import directory_machine as dm

from .session import NO_BACKUP_NOTE, JoinError, _call, machine_mark

KIND_REGISTER = "register_machine"
KIND_ADD = "add_machine_address"
MARK = "machine"                      # the key of the non-secret block in the vault's identity.json
STATE_NAME = "machine-register.json"
NO_BACKUP = (f"none kept: a machine identity is {NO_BACKUP_NOTE}; it is retired with this machine "
             "(organization plan O16)")
DIGEST_FIELDS = ("archive", "flow", "identity", "address", "machine_root", "target_fingerprint", "machine", "machine_identity", "machine_address",
                 "fingerprint", "holds_root", "main", "principal_book", "staged", "actions", "kind", "target",
                 "params", "good_at")
_OPEN = {None, "", "pending", "in_progress", "routed", "answered"}
_REFUSED = {"rejected", "closed", "failed"}
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
DESCRIPTION_LIMIT = getattr(dm, "DESCRIPTION_CHARS", 280)
DESCRIPTION_NOTE = ("optional: in your own words, what this machine is good at (for example testing, high-end graphics, "
                    "coding, front end, game development). It is your claim, not a measurement: no numbers, no "
                    "specs, no operating system or model names, no host names or addresses. Exactly this text is "
                    "sent, and only when you confirm the sheet.")


class PageTokens:
    """A confirmation token the server puts ONLY in the rendered page (never in a JSON answer). Every write of this module
    (mint, plan, confirm, retire, activate) must carry it as `X-Mnem-Confirm`, so a cross-site request or a script that
    only has the JSON API cannot drive them; `confirm` CONSUMES it (the page reloads for the next). It is a guard against
    blind driving, not against a local process that opens the page itself: the person's yes is the digest of the sheet."""
    TTL = 30 * 60

    def __init__(self) -> None:
        self._t: dict = {}
        self._lock = threading.Lock()

    def issue(self, archive: str) -> str:
        import time
        tok = _secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._t = {k: v for k, v in self._t.items() if v[1] > now}
            self._t[tok] = (archive, now + self.TTL)
        return tok

    def check(self, archive: str, tok: Optional[str], *, consume: bool = False) -> bool:
        import time
        with self._lock:
            v = self._t.get(tok or "")
            if not v or v[0] != archive or v[1] < time.time():
                return False
            if consume:
                self._t.pop(tok, None)
            return True


class MachineRegisterError(JoinError):
    """Refused (an API 400). Nothing was minted, signed, pushed or filed by this call."""


class MachineRegisterStale(MachineRegisterError):
    """The sheet confirmed is not what would be acted on now (an API 409)."""


def digest_of(sheet: dict) -> str:
    body = {k: sheet.get(k) for k in DIGEST_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def sends_text(desc: Optional[str]) -> str:
    """What the sheet says is sent: identity fields, plus the person's own description only when they wrote one."""
    base = ("the machine's name, its address with its own signature, this machine ID's per-chain fingerprint, and "
            "that the root is on it")
    if desc is None:
        return f"identity fields only: {base}. No OS, model or other specs are sent."
    return f"identity fields: {base}; and the description you wrote, exactly as shown. No OS, model or other specs are sent."


def describe(text: Any) -> dict:
    """MC3: the check of a machine's free-text description, and the PREVIEW of exactly what would be sent. Pure: it reads
    nothing, signs nothing and writes nothing. The wall is mnem-core's own (`directory_machine.description_refusal`, the
    one the archivist applies to the same text, MC1/MC2): it is NOT reimplemented here, so the room and the custodian can
    never disagree about what is refused. A blank or absent description is no description (the field is optional); any
    other text is checked VERBATIM (the room never trims, rewrites or adds to it) and `text` is returned unchanged."""
    out = {"limit": DESCRIPTION_LIMIT, "ok": True, "text": None, "refusal": None, "sent": False,
           "note": DESCRIPTION_NOTE}
    if text is None or (isinstance(text, str) and not text.strip()):
        return out
    check = getattr(dm, "description_refusal", None)
    if check is None:
        out.update(ok=False, refusal="this room's mnem-core is too old to check a description (it needs 0.22 or newer): "
                                     "nothing can be sent; leave the field empty or update the room")
        return out
    why = check(text)
    if why:
        out.update(ok=False, refusal=str(why))
        return out
    out.update(text=text, sent=True)
    return out


def clean_description(text: Any) -> Optional[str]:
    """The text to send (verbatim), None for no description; MachineRegisterError, with core's reason, when it is refused."""
    d = describe(text)
    if not d["ok"]:
        raise MachineRegisterError(f"machine description: {d['refusal']} Nothing was signed or staged.")
    return d["text"]


def clean_name(name: Any) -> str:
    n = str(name or "").strip().lower()
    if not _NAME_RE.match(n):
        raise MachineRegisterError("a machine name is lowercase letters, digits and hyphens (at most 40), starting "
                                   "with a letter or digit, e.g. “studio-mac”")
    return n


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def person_machines(directory: dict, person: str) -> list:
    """The machine records of `person` (by root address) in the directory read."""
    out = []
    for r in (directory or {}).get("machines") or []:
        o = dm.owner_of(r)
        if o and o[0] == "person" and dm.same_address(o[1], person):
            out.append(r)
    return out


def _claimed_by(directory: dict, address: str) -> Optional[tuple]:
    """`(person, machine)` of the machine record that lists `address`, else None."""
    for r in (directory or {}).get("machines") or []:
        if any(dm.same_address(a.get("address"), address) for a in dm.machine_address_entries(r)):
            return ((dm.owner_of(r) or (None, None))[1], r.get("machine"))
    return None


def _ov():
    from content import operator_vault as ov
    return ov


def _no_backup_ack(rec: dict) -> bool:
    return any(NO_BACKUP_NOTE in str(a.get("where") or "") for a in (rec.get("backed_up") or []) if isinstance(a, dict))


def _knows_person(directory: dict, person: str) -> bool:
    for p in ((directory or {}).get("people") or {}).values():
        if any(dm.same_address(a.get("address"), person) for a in (p or {}).get("addresses") or []):
            return True
    return False


class MachineRegisterService:
    """`join` JoinService, `books` BookService, `staging` StagingService, `machine` machine_id.MachineService,
    `directory(archive)` departments.directory_from_books bound to the room (raises with the reason)."""

    def __init__(self, join: Any, books: Any, staging: Any, machine: Any, directory: Callable[[str], dict]) -> None:
        self.join, self.books, self.staging, self.machine, self._dir = join, books, staging, machine, directory
        self.tokens = PageTokens()

    # -- who is who -------------------------------------------------------------------------------------------
    def _mark(self, archive: str, identity: str) -> Optional[dict]:
        """The `machine` block of this identity's vault record, or None (a root, or any ordinary identity)."""
        from content import operator_vault as ov
        try:
            seat = self.join._any_seat(self.join.workspace(archive, identity))
            if seat is None:
                return None
            rec = ov.read_identity_safe(seat["vault"], archive, seat["identity"]) or {}
        except Exception:  # noqa: BLE001 — an identity that does not read is not a machine identity here
            return None
        return machine_mark(rec)

    def _vault_rec(self, archive: str, identity: str) -> Optional[dict]:
        try:
            seat = self.join._any_seat(self.join.workspace(archive, identity))
            return _ov().read_identity_safe(seat["vault"], archive, seat["identity"]) if seat else None
        except Exception:  # noqa: BLE001
            return None

    def _vault_marked(self, archive: str) -> list:
        """`[(vault name, record)]` of every NOT-retired machine-marked identity the vault holds for the archive, whether or
        not this room holds it (a mint that did not finish leaves one with no room folder)."""
        ov = _ov()
        root = self.join._vault_root()
        out = []
        try:
            names = ov.list_identities(root, archive) if archive in ov.list_deployments(root) else []
        except (ov.VaultError, OSError):
            names = []
        for n in names:
            try:
                rec = ov.read_identity_safe(root, archive, n) or {}
            except (ov.VaultError, OSError):
                continue
            if machine_mark(rec) is not None and rec.get("status") != "retired":
                out.append((n, rec))
        return out

    def machine_identity(self, archive: str) -> Optional[dict]:
        """`{identity, address, name, root}` of the machine identity this room holds for the archive, or None."""
        for ident in self.join.identities(archive):
            m = self._mark(archive, ident)
            if m is not None:
                try:
                    addr = self.join.address(archive, ident)
                except JoinError:
                    continue
                return {"identity": ident, "address": addr, "name": m.get("name"), "root": m.get("root")}
        return None

    def _root(self, archive: str) -> tuple:
        """`(identity, address)` of the acting identity when it is the ROOT-holder here: a vault identity whose words
        open on this machine and that is not a machine identity."""
        ident = self.join.active_identity(archive)
        if not ident:
            raise MachineRegisterError("no identity acts here")
        if self._mark(archive, ident) is not None:
            raise MachineRegisterError(
                "the room is acting as this machine's own identity. The root (the identity made from your recovery "
                "words) approves a new machine: switch to it first, or enter your words on this machine if it is "
                "not here")
        if self.join.signer_of(archive, ident).get("kind") != "vault":
            raise MachineRegisterError("this identity's key is in a browser extension, so it is not a root held on "
                                       "this machine: a machine is registered from the identity made from your "
                                       "recovery words")
        rec = self._vault_rec(archive, ident)
        if not rec or not _ov().is_backed_up(rec) or _no_backup_ack(rec):
            raise MachineRegisterError("this identity has no recovery-word backup recorded (or says it has none), so it "
                                       "is not a root: only the identity made from your recovery words approves a "
                                       "machine")
        keys = self.join.keys(archive, ident) or {}
        held = bool(keys.get("sr25519_mnemonic"))
        del keys
        addr = self.join.address(archive, ident)
        if not held or not addr:
            raise MachineRegisterError("your recovery words are not held on this machine, so the root is not here "
                                       "to approve a machine")
        return ident, addr

    # -- the genesis / fingerprint ----------------------------------------------------------------------------
    def _fingerprint(self, archive: str) -> str:
        g = self.machine.genesis(archive)
        if not g:
            raise MachineRegisterError("this archive's chain (genesis) is not known here, so this machine has no "
                                       "fingerprint on it")
        return self.machine.machine.fingerprint(g)

    def _directory(self, archive: str, why_for: str) -> dict:
        try:
            return self._dir(archive)
        except Exception as exc:  # noqa: BLE001 — DirectoryUnavailable carries its reason
            raise MachineRegisterError(f"the directory cannot be read here ({exc or type(exc).__name__}), so "
                                       f"{why_for}: nothing was done") from exc

    # -- mint -------------------------------------------------------------------------------------------------
    def mint(self, archive: str, name: Any, *, click: Any = None) -> dict:
        """Mint this machine's identity into the operator vault. Returns the PUBLIC facts only."""
        from content import operator_vault as ov
        if click is not True:
            raise MachineRegisterError("a machine identity is minted only on your click: nothing was minted")
        name = clean_name(name)
        root_ident, root = self._root(archive)
        try:
            label = f"machine-{name}"
            ov.identity_dirname(label, "x" * 8)
        except ValueError as exc:
            raise MachineRegisterError(f"that name cannot name an identity ({exc})") from exc
        # EVERYTHING that can refuse is checked BEFORE a key exists: the directory must read, it must know this person,
        # the name must be free (or be this machine's own), and the vault must hold no machine key for this archive
        d = self._directory(archive, "the machine name and person cannot be checked, so no key is minted")
        if not _knows_person(d, root):
            raise MachineRegisterError(f"the directory does not list {root} as a person, so no machine can be "
                                       "registered for it: nothing was minted")
        fp = self._fingerprint(archive)
        for r in person_machines(d, root):
            if r.get("machine") == name and not (r.get("fingerprint") == fp and r.get("status", "active") == "active"):
                raise MachineRegisterError(f"the archive already lists a machine named “{name}” for you: pick "
                                           "another name")
        marked = self._vault_marked(archive)
        if marked:
            raise MachineRegisterError(
                "the operator vault already holds a machine identity for this archive"
                + (" (this room holds it)" if self.machine_identity(archive) else " that this room does not hold: a mint "
                   "that did not finish")
                + ". It is not minted twice; retire it first if it was never registered. Nothing was minted.")
        taken = {n.split("--")[0] for n in self.join.identities(archive)}
        try:
            taken |= {n.split("--")[0] for n in ov.list_identities(self.join._vault_root(), archive)}
        except (ov.VaultError, OSError):
            pass
        if label in taken:
            raise MachineRegisterError(f"an identity labelled {label!r} is already here: pick another name")
        jr = self.join._load()
        vroot = self.join._vault_root()
        with self.join._identity_lock(archive):
            if self.machine_identity(archive):
                raise MachineRegisterError("this machine already has a machine identity for this archive: it is not "
                                           "minted twice (a machine's key is retired with the machine)")
            from content.seed_words import new_mnemonic
            from substrateinterface import Keypair

            from . import pqnative
            phrase = new_mnemonic()          # the archivist's one place a new phrase is minted (24 words, 256 bits)
            kp = Keypair.create_from_mnemonic(phrase, ss58_format=42)
            addr = kp.ss58_address
            # BORN POST-QUANTUM NATIVE (design PD2, build plan N5): the machine's enc key comes from its OWN separate
            # 24-word PQ seed, minted here beside its account words. A NO_BACKUP machine identity keeps the PQ seed in
            # the vault only (0600), unbacked, like its account words: it is retired with the machine, and its grants go
            # to the next machine identity. It takes no browser backup gate.
            pq = pqnative.new_pq_keys(bytes(kp.public_key))
            enc_priv, enc_pub = bytes.fromhex(pq["enc_private_hex"]), bytes.fromhex(pq["enc_public_hex"])
            pq_words = pq.pop("pq_words")
            del kp
            folder = ov.identity_dirname(label, addr)
            if os.path.lexists(ov.identity_dir(vroot, archive, folder)):
                raise MachineRegisterError("the vault already has that folder: nothing was minted")
            secrets = {"name": archive, "sr25519_address": addr, "sr25519_mnemonic": phrase,
                       "enc_public_hex": enc_pub.hex(), "enc_private_hex": enc_priv.hex(),
                       "profile": {"device": label, MARK: {"name": name, "root": root, "minted_at": _now(),
                                                                 "backup": NO_BACKUP}},
                       "enc_derivation": pq["enc_derivation"], "pq_native": dict(pq["pq_native"])}
            del phrase, enc_priv
            seed = self._seed_read(archive, root_ident)       # BEFORE the staging folder: reads can run the crash finisher
            base = self.join.archive_dir(archive)
            os.makedirs(base, mode=0o700, exist_ok=True)
            staging = os.path.join(base, f".minting-{_secrets.token_hex(4)}")   # a crashed mint is finished by the room
            os.makedirs(staging, mode=0o700)
            sink = jr.VaultSink(self.join._ns(archive, label, dep_dir=staging), archive)
            try:
                vroot2, ident = _call(sink, secrets, pq_words=pq_words)
                del secrets, pq_words
                final = os.path.join(base, ident)
                if os.path.lexists(final):
                    raise MachineRegisterError("the room already has a folder for that identity: nothing was minted")
                jr.vcli.write_workspace_seat(staging, deployment=archive, identity=ident, address=addr, root=vroot2)
                self._seed_write(archive, seed, vroot2, ident, staging)
                os.rename(staging, final)
                # a single-identity archive may have no pointer: two identities and none chosen would leave nothing acting
                if self.join.shared_active(archive) is None:
                    try:
                        self.join._write_active(archive, root_ident)
                    except JoinError:
                        pass
            except BaseException as exc:
                import shutil
                shutil.rmtree(staging, ignore_errors=True)
                sink.rollback()
                if isinstance(exc, MachineRegisterError):
                    raise
                if isinstance(exc, (ov.VaultError, SystemExit)):
                    raise MachineRegisterError("the vault refused the identity — nothing was minted") from None
                if isinstance(exc, OSError):
                    raise MachineRegisterError(f"{type(exc).__name__}: {exc.strerror or 'could not write'} — "
                                               "nothing was minted") from None
                raise
        return {"minted": True, "identity": ident, "address": addr, "machine": name, "root": root,
                "backup": "none", "active": False,
                "born_native": True,
                "note": ("minted into this machine's keystore. It is not a recovery-word identity: no words, no "
                         "backup, and it is retired with this machine. Its post-quantum key comes from its own 24 PQ "
                         "words, kept in this machine's vault only and never backed up: it is retired with this "
                         "machine too, and its grants go to the next machine identity. Nothing is registered yet; the "
                         "next step shows a sheet.")}

    def _seed_read(self, archive: str, root_ident: str) -> tuple:
        """The PUBLIC coordinates the machine identity needs to read the archive: the endpoints and the books list less
        the principal book. Never a key, a keyring or the root's principal book."""
        from .session import _principal_label
        endpoints, _ = self.join._archive_endpoints(archive, None)
        coords = self.join._read(archive, "books.json", root_ident) or {}
        keep = {u: i for u, i in coords.items() if isinstance(i, dict) and not _principal_label(i.get("label"))}
        return endpoints, keep

    @staticmethod
    def _seed_write(archive: str, seed: tuple, vroot: str, ident: str, staging: str) -> None:
        from content import operator_vault as ov
        from content.keyring import atomic_write_text
        endpoints, keep = seed
        ov.write_state(vroot, archive, ident, "join-response.json",
                       {"status": "accepted", "deployment": archive, "keyring": [], "machine_identity": True,
                        **endpoints})
        if keep:
            atomic_write_text(os.path.join(staging, "books.json"), json.dumps(keep, indent=2), mode=0o600)

    # -- state ------------------------------------------------------------------------------------------------
    def _state_path(self, archive: str, machine_ident: str) -> str:
        return os.path.join(self.join.workspace(archive, machine_ident), STATE_NAME)

    def _state(self, archive: str, machine_ident: str) -> dict:
        try:
            with open(self._state_path(archive, machine_ident), encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            return {}
        return s if isinstance(s, dict) else {}

    def _save(self, archive: str, machine_ident: str, state: dict) -> None:
        from content.keyring import atomic_write_text
        atomic_write_text(self._state_path(archive, machine_ident), json.dumps(state, indent=2), mode=0o600)

    def _lock(self, archive: str) -> threading.Lock:
        with _LOCKS_GUARD:
            return _LOCKS.setdefault(archive, threading.Lock())

    # -- the plan ---------------------------------------------------------------------------------------------
    def plan(self, archive: str, name: Any = None, good_at: Any = None) -> dict:
        root_ident, root = self._root(archive)
        desc = clean_description(good_at)         # refused before anything is read, signed or staged
        mid = self.machine_identity(archive)
        if not mid:
            raise MachineRegisterError("this machine has no machine identity yet: mint one first (your click). "
                                       "Nothing was staged.")
        if not mid.get("root") or not dm.same_address(mid["root"], root):
            raise MachineRegisterError("this machine's identity was minted under another root; the root that minted it "
                                       "must be the one acting to register it. Nothing was staged.")
        fp = self._fingerprint(archive)
        directory = self._directory(archive, "the machine name and address cannot be checked")
        if not _knows_person(directory, root):
            raise MachineRegisterError(f"the directory does not list {root} as a person, so no machine can be "
                                       "registered for it. Nothing was staged.")
        address = mid["address"]
        claimed = _claimed_by(directory, address)
        mine = person_machines(directory, root)
        if claimed:
            where = "this machine" if claimed[0] and dm.same_address(claimed[0], root) else f"{claimed[0]}'s machine"
            raise MachineRegisterError(f"{address} is already listed (on {where} “{claimed[1]}”): nothing to "
                                       "register. Nothing was staged.")
        here = [r for r in mine if r.get("fingerprint") == fp and r.get("status", "active") == "active"]
        if here:
            flow, machine = "add", here[0]["machine"]
            if desc is not None:
                raise MachineRegisterError("this machine is already registered, so a description is not part of "
                                           "adding an address: ask your custodian to change the description of a "
                                           "listed machine. Nothing was signed or staged.")
        else:
            machine = clean_name(name or mid.get("name"))
            if any(r.get("machine") == machine for r in mine):
                raise MachineRegisterError(f"the archive already lists a machine named “{machine}” for you (names "
                                           "are unique per person, and kept after a machine retires): pick another "
                                           "name. Nothing was signed or staged.")
            flow = "register"
        with self._lock(archive):
            return self._plan_locked(archive, root_ident, root, mid, flow, machine, fp, desc)

    def _sign(self, archive: str, ident: str, message: bytes) -> str:
        signer = self.join.chain_signer(archive, ident, what="the machine identity's proof of possession")
        sig = signer.sign(message)
        return (sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)).removeprefix("0x")

    def _plan_locked(self, archive: str, root_ident: str, root: str, mid: dict, flow: str, machine: str,
                     fp: str, desc: Optional[str] = None) -> dict:
        from content.reqauth import sr25519_verifier
        pb = self.books.principal_book(archive)
        if not pb or not pb.get("book"):
            raise MachineRegisterError("no principal book is known for the root yet: the bundle is staged there")
        book = pb["book"]
        st = self._state(archive, mid["identity"])
        prior = st.get("plan") or {}
        pushed = bool(prior) and (st.get("pushed") or {}).get("digest") == prior.get("digest")
        if pushed and (st.get("filed") or {}).get("digest") != prior.get("digest"):
            raise MachineRegisterError("your last sheet was pushed but its request is not filed yet: confirm it "
                                       "first (nothing is pushed twice). Nothing was staged.")
        if prior.get("actions") and not pushed:
            self.staging.unstage_exact(archive, prior["principal_book"]["book"], prior["actions"])
        open_ = self._latest(archive, root_ident, st)
        if open_ and open_.get("state") == "done":
            raise MachineRegisterError("your last request was answered done: this machine is registered. Nothing was "
                                       "staged.")
        if open_ and open_.get("state") != "refused":
            raise MachineRegisterError(f"your last request (request {open_.get('uuid')}) is {open_.get('state')}"
                                       f"{': ' + open_['why'] if open_.get('why') else ''}; a new bundle would replace "
                                       "the one it reads. Wait for the answer. Nothing was staged.")
        others = sorted(self.staging.staged_paths(archive, book))
        if others:
            raise MachineRegisterError(f"your principal book has other staged changes ({', '.join(others[:5])}"
                                       f"{' …' if len(others) > 5 else ''}): push or unstage them in review first, so "
                                       "the push this sheet asks for carries only the bundle. Nothing was staged.")
        address = mid["address"]
        nonce = dm.new_bundle_nonce()
        if flow == "register":
            sig = self._sign(archive, mid["identity"], dm.bundle_signing_message(root, address, machine, nonce))
            bundle = dm.build_machine_bundle(root, machine=machine, addresses=[{"address": address, "signature": sig}],
                                             spec={}, fingerprint=fp, nonce=nonce, holds_root=True, main=False,
                                             **({"good_at": desc} if desc is not None else {}))
            path, kind = dm.bundle_path(machine), KIND_REGISTER
            ok = dm.verify_bundle_signatures(bundle, sr25519_verifier())
        else:
            sig = self._sign(archive, mid["identity"], dm.address_signing_message(root, address, machine, nonce))
            bundle = dm.build_address_bundle(root, machine=machine, address=address, signature=sig, nonce=nonce)
            path, kind = dm.address_bundle_path(machine), KIND_ADD
            ok = sr25519_verifier()(address, dm.address_signing_message(root, address, machine, nonce), sig) is True
        if not ok:
            raise MachineRegisterError("the machine key's own signature did not verify: nothing was staged")
        raw = dm.bundle_bytes(bundle)
        sha = dm.bundle_sha256(raw)
        # the preview IS the sent text: the filed bytes carry exactly the description shown, or none
        if json.loads(raw).get("good_at") != desc:
            raise MachineRegisterError("the bundle does not carry exactly the description shown: nothing was staged")
        try:
            self.staging.stage_machine_bundle(archive, book, path, raw)
        except JoinError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MachineRegisterError(f"the bundle could not be staged ({type(exc).__name__}: {exc})") from exc
        staged = [path]
        from .target import fingerprint as target_fp
        sheet = {"archive": archive, "flow": flow, "identity": root_ident, "address": root, "machine": machine,
                 "machine_root": mid["root"], "target_fingerprint": target_fp(
                     self.machine.genesis(archive), pb.get("channel"), book, root_ident), "machine_identity": mid["identity"], "machine_address": address,
                 "fingerprint": fp,
                 "fingerprint_short": fp[:8], "holds_root": flow == "register", "main": False,
                 "good_at": desc,
                 "sends": sends_text(desc),
                 "principal_book": {"book": book, "channel": pb.get("channel")}, "staged": staged,
                 "actions": self.staging.actions_at(archive, book, staged), "kind": kind, "target": root,
                 "params": {"machine": machine, "bundle_path": path, "bundle_sha256": sha},
                 "message": ("Register this machine" if flow == "register" else "Add an address to this machine"),
                 "acts": [f"push the staged bundle to your principal book ({path})",
                          f"file {kind} (target {root}, params machine, bundle_path, bundle_sha256), signed by "
                          f"{root_ident} ({root}), the root, from this machine"]}
        sheet["digest"] = digest_of(sheet)
        st = {"plan": sheet, **{k: v for k, v in st.items() if k == "activated"}}
        self._save(archive, mid["identity"], st)
        return sheet

    def discard(self, archive: str) -> dict:
        self._root(archive)                  # the sheet is the root's: nobody else unstages it
        mid = self.machine_identity(archive)
        if not mid:
            return {"discarded": False, "note": "nothing to discard"}
        with self._lock(archive):
            st = self._state(archive, mid["identity"])
            plan = st.get("plan") or {}
            if not plan:
                return {"discarded": False, "note": "nothing to discard"}
            if (st.get("pushed") or {}).get("digest") == plan.get("digest"):
                if (st.get("filed") or {}).get("digest") == plan.get("digest"):
                    return {"discarded": False, "note": "already filed: nothing to discard"}
                self._save(archive, mid["identity"], {k: v for k, v in st.items() if k in ("activated",)})
                return {"discarded": True, "unstaged": 0,
                        "note": "dropped; it was pushed, so the bundle stays in your principal book until a new one "
                                "replaces it, and no request was filed for it"}
            removed = self.staging.unstage_exact(archive, plan["principal_book"]["book"], plan.get("actions") or [])
            self._save(archive, mid["identity"], {k: v for k, v in st.items() if k in ("activated",)})
            return {"discarded": True, "unstaged": len(removed)}

    # -- the person's yes -------------------------------------------------------------------------------------
    def confirm(self, archive: str, digest: Optional[str], *, target: Optional[str] = None) -> dict:
        """`target` is the target-card fingerprint the person was shown with the sheet (`X-Mnem-Target`)."""
        with self._lock(archive):
            return self._confirm_locked(archive, digest, target)

    def _confirm_locked(self, archive: str, digest: Optional[str], target: Optional[str]) -> dict:
        mid = self.machine_identity(archive)
        if not mid:
            raise MachineRegisterError("no machine identity here: nothing was pushed or filed")
        st = self._state(archive, mid["identity"])
        plan = st.get("plan")
        if not plan:
            raise MachineRegisterError("nothing is planned: read the sheet first")
        if not digest or digest != plan.get("digest") or digest_of(plan) != plan.get("digest"):
            raise MachineRegisterStale("what would be pushed and filed is not what the sheet showed: nothing was "
                                       "pushed or filed; read the sheet again")
        if not target or str(target).strip().lower() != plan.get("target_fingerprint"):
            raise MachineRegisterStale("the confirmed target (X-Mnem-Target) is not this sheet's target "
                                       f"({plan.get('target_fingerprint')}): nothing was pushed or filed; show the "
                                       "person the target and ask again")
        if (st.get("filed") or {}).get("digest") == digest:
            raise MachineRegisterError(f"this sheet was already filed (request {st['filed'].get('uuid')}): nothing "
                                       "was filed again")
        root_ident, root = self._root(archive)
        if (root_ident, root, mid["identity"], mid["address"], mid.get("root")) != (
                plan["identity"], plan["address"], plan["machine_identity"], plan["machine_address"],
                plan.get("machine_root")):
            raise MachineRegisterStale("your identities changed since the sheet was made: nothing was pushed or "
                                       "filed; read the sheet again")
        book = plan["principal_book"]["book"]
        pushed = st.get("pushed") if (st.get("pushed") or {}).get("digest") == digest else None
        if pushed is None:
            # the name is checked again against the directory as it is NOW, before anything is signed or pushed
            directory = self._directory(archive, "the machine name cannot be checked again")
            if _claimed_by(directory, plan["machine_address"]):
                raise MachineRegisterStale("the directory now lists this address: nothing was pushed or filed")
            if plan["flow"] == "add" and not any(r.get("machine") == plan["machine"]
                                                 and r.get("status", "active") == "active"
                                                 for r in person_machines(directory, root)):
                raise MachineRegisterStale("the machine this address was to join is no longer active: nothing was "
                                           "pushed or filed")
            if plan["flow"] == "register" and any(r.get("machine") == plan["machine"]
                                                  for r in person_machines(directory, root)):
                raise MachineRegisterStale(f"the archive now lists a machine named “{plan['machine']}” for you: "
                                           "nothing was pushed or filed; plan again with another name")
            res = self.staging.approve(archive, book, message=plan["message"], expect_identity=plan["identity"],
                                       expect_actions=plan["actions"],
                                       graph_exempt="a machine registration bundle (directory)",
                                       graph_exempt_paths=plan["staged"])
            if res.get("kind") != "fast_forward":
                raise MachineRegisterError(f"the push did not land ({res.get('kind')}): nothing was filed; the "
                                           "bundle is still staged")
            pushed = {"digest": digest, "commit_kuri": res.get("commit_kuri")}
            st["pushed"] = pushed
            self._save(archive, mid["identity"], st)
        attempt = st.get("attempt") if (st.get("attempt") or {}).get("digest") == digest else None
        if attempt:
            # an earlier attempt may have LANDED before it failed to answer: look before filing again
            landed = self._landed(archive, plan, attempt)
            if landed:
                st["filed"] = {"digest": digest, "uuid": landed.get("uuid"), "kind": plan["kind"]}
                self._save(archive, mid["identity"], st)
                return {"filed": True, "pushed": pushed, "request": {k: landed.get(k) for k in ("uuid", "path", "filed_at")},
                        "machine": plan["machine"], "state": "pending",
                        "note": "an earlier attempt had already landed: nothing was filed again"}
        st["attempt"] = {"digest": digest, "at": _now()}
        self._save(archive, mid["identity"], st)
        try:
            entry = self.books.file_request(
                archive, plan["kind"], plan["target"], json.dumps(plan["params"]),
                description=("a person registers a machine of their own" if plan["flow"] == "register"
                             else "a person adds an address to a machine of their own"))
        except JoinError as exc:
            raise MachineRegisterError(f"pushed (commit {pushed.get('commit_kuri')}), but the request was not "
                                       f"filed: {exc}. Confirm again to file it; nothing is pushed twice.") from exc
        st["filed"] = {"digest": digest, "uuid": entry.get("uuid"), "kind": plan["kind"]}
        self._save(archive, mid["identity"], st)
        return {"filed": True, "pushed": pushed, "request": {k: entry.get(k) for k in ("uuid", "path", "filed_at")},
                "machine": plan["machine"], "state": "pending",
                "note": "pushed to your principal book and filed, signed by the root; your custodian answers"}

    def _landed(self, archive: str, plan: dict, attempt: dict) -> Optional[dict]:
        try:
            with self.join.acting(archive, plan["identity"]):
                log = self.books.my_requests(archive)
        except Exception as exc:  # noqa: BLE001
            raise MachineRegisterError("an earlier attempt to file may have landed, and the filed requests cannot be "
                                       f"read to tell ({type(exc).__name__}): nothing was filed again; try again "
                                       "shortly") from exc
        return next((e for e in log if e.get("kind") == plan["kind"] and e.get("target") == plan["target"]
                     and str(e.get("filed_at") or "") >= attempt["at"]), None)

    # -- the read-back ----------------------------------------------------------------------------------------
    def _latest(self, archive: str, root_ident: str, st: dict) -> Optional[dict]:
        """The filed request's state, read AS the root (whose request log it is, whoever acts now). None when nothing
        was filed."""
        filed = st.get("filed") or {}
        if not filed.get("uuid"):
            return None
        try:
            with self.join.acting(archive, root_ident):
                log = self.books.my_requests(archive)
        except Exception as exc:  # noqa: BLE001 — unreadable is unknown, never "not filed"
            return {"state": "unknown", "uuid": filed["uuid"], "why": f"the filed requests cannot be read "
                                                                         f"({type(exc).__name__})"}
        e = next((x for x in log if x.get("uuid") == filed["uuid"]), None)
        if e is None:
            return {"state": "unknown", "uuid": filed["uuid"], "why": "the request is not in the room's filed log"}
        return status_of(e)

    def status(self, archive: str) -> dict:
        """Where the machine stands: nothing minted / minted / sheet staged / pending / done / refused. A `done` answer
        makes the machine identity the acting one, once."""
        mid = self.machine_identity(archive)
        if not mid:
            return {"state": "no_machine_identity", "can_mint": self._can_mint(archive),
                    "orphan": bool(self._vault_marked(archive))}
        st = self._state(archive, mid["identity"])
        plan, filed = st.get("plan"), st.get("filed")
        out = {"machine_identity": {k: mid[k] for k in ("identity", "address", "name")}, "plan": None,
               "request": None, "switched": False}
        if plan and (filed or {}).get("digest") != plan.get("digest"):
            out["plan"] = plan
        root_ident = (plan or {}).get("identity")
        if not (filed and root_ident):
            out["state"] = "staged" if out["plan"] else "minted"
            return out
        req = self._latest(archive, root_ident, st) or {"state": "unknown"}
        out["request"] = req
        out["state"] = {"done": "registered"}.get(req["state"], req["state"])
        out["can_activate"] = bool(req["state"] == "done" and not st.get("activated")
                                   and self.join.active_identity(archive) != mid["identity"])
        out["active"] = self.join.active_identity(archive)
        out["activated"] = (self._state(archive, mid["identity"]).get("activated") or None)
        return out

    def _can_mint(self, archive: str) -> dict:
        try:
            self._root(archive)
            return {"ok": True}
        except JoinError as exc:
            return {"ok": False, "why": str(exc)}

    def activate(self, archive: str) -> dict:
        """Registered: everyday work now signs as the machine identity. A POST (the person's click), once, recorded, so a
        later switch back to the root (which approves the next machine) is theirs. Through the identity switcher."""
        with self._lock(archive):
            mid = self.machine_identity(archive)
            if not mid:
                raise MachineRegisterError("no machine identity here")
            st = self._state(archive, mid["identity"])
            plan, filed = st.get("plan"), st.get("filed")
            req = self._latest(archive, plan["identity"], st) if (plan and filed) else None
            if not req or req.get("state") != "done":
                raise MachineRegisterError("this machine is not registered yet: the room keeps acting as it does now")
            if st.get("activated"):
                raise MachineRegisterError("this room already switched to the machine identity once; choose it in the "
                                           "identity switcher if you want it again")
            self.join.set_active(archive, mid["identity"])
            st["activated"] = {"at": _now(), "identity": mid["identity"]}
            self._save(archive, mid["identity"], st)
            return {"activated": True, "active": mid["identity"], "address": mid["address"]}

    def retire(self, archive: str, *, click: Any = None) -> dict:
        """Retire a machine identity that was never registered (or whose registration was refused), or a leftover of a mint
        that did not finish. Nothing is deleted: the vault record is marked retired and the room's folder is set aside."""
        if click is not True:
            raise MachineRegisterError("retiring is only on your click: nothing was done")
        ov = _ov()
        with self._lock(archive), self.join._identity_lock(archive):
            marked = self._vault_marked(archive)
            mid = self.machine_identity(archive)
            if not marked and not mid:
                raise MachineRegisterError("there is no machine identity to retire here")
            if mid:
                if self.join.active_identity(archive) == mid["identity"]:
                    raise MachineRegisterError("the room acts as this machine identity: switch to your root first")
                st = self._state(archive, mid["identity"])
                plan = st.get("plan")
                if st.get("filed") or st.get("pushed"):
                    req = self._latest(archive, plan["identity"], st) if plan else None
                    if not req or req.get("state") != "refused":
                        raise MachineRegisterError("a request for this machine was filed and is not refused: it is "
                                                   "with your custodian (or registered). Nothing was retired.")
                if plan and plan.get("actions") and not st.get("pushed"):
                    self.staging.unstage_exact(archive, plan["principal_book"]["book"], plan["actions"])
            root = self.join._vault_root()
            stamp = _now()
            for n, rec in marked:
                rec.update({"status": "retired", "retired_at": stamp, "retired_by": "reading-room",
                            "retired_reason": "a machine identity retired before it was registered"})
                ov.write_identity(root, archive, n, rec)
            if mid:
                base = self.join.archive_dir(archive)
                aside = os.path.join(base, self.join.SET_ASIDE_DIR)
                os.makedirs(aside, mode=0o700, exist_ok=True)
                dest = os.path.join(aside, mid["identity"])
                if os.path.exists(dest):
                    dest = f"{dest}.{stamp.replace(':', '')}"
                os.rename(os.path.join(base, mid["identity"]), dest)
        return {"retired": True, "identities": [n for n, _ in marked],
                "note": "retired; its key stays in the vault (nothing is deleted). A new one can be minted."}

    def offer(self, archive: str) -> dict:
        """What the `/machine` card offers next: the real action behind “register this address on this machine”."""
        s = self.status(archive)
        step = {"no_machine_identity": "mint", "minted": "plan", "staged": "confirm"}.get(s["state"], s["state"])
        return {"step": step, "can_mint": s.get("can_mint"), "state": s["state"],
                "machine_identity": s.get("machine_identity")}


def status_of(entry: dict) -> dict:
    """One filed `register_machine` / `add_machine_address` as the page shows it."""
    status = entry.get("status")
    res = entry.get("result") if isinstance(entry.get("result"), dict) else {}
    row = {"uuid": entry.get("uuid"), "filed_at": entry.get("filed_at"), "status": status,
           "status_source": entry.get("status_source")}
    if entry.get("status_source") == "pending-anchor":
        return {**row, "state": "pending", "why": "filed; anchoring on the chain"}
    if status == "done":
        return {**row, "state": "done", "why": "registered by your custodian"}
    reason = entry.get("response") or res.get("reason")
    for v in res.values():
        if isinstance(v, dict) and v.get("reason") and not reason:
            reason = v["reason"]
    if status in _REFUSED:
        return {**row, "state": "refused", "why": reason or f"your custodian answered {status}"}
    return {**row, "state": "pending",
            "why": (f"with your custodian: {reason}" if reason else "with your custodian") if status in _OPEN
            else f"status {status}"}
