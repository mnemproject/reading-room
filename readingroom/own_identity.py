"""The person's identities BEFORE any archive: made, brought back and backed up with no archive named.

WHERE THEY LIVE. In the operator vault, under a root of their own INSIDE it, in exactly the vault's own layout:

    <vault>/own/deployments/own_identities/identities/<label>--<addr8>/{identity.json, keys/, state/}

  - NO PRETEND ARCHIVE. Every listing (mnem operator, VAULT.md, LOCAL.md, `choose`, this room) walks
    `<vault>/deployments/`, so nothing there gains a name, and a person with one archive still has "the only one".
    A reserved name under `deployments/` would have shown up in all of them until mnem-core learned to hide it.
  - THE SAME CODE. mnem-core takes a vault root on every call, so the mint, the backup gate, the backup file, the word
    check and the restore below ARE `JoinService`'s, pointed at this root. Nothing about a key is written a second time.
    mnem operator reads it with `--vault <vault>/own`.
  - BACKED UP. The archivist's backups copy the operator vault whole, this folder with it, and a mint deposits its
    key-custody copy first, as every mint does.

HOW IT JOINS. `JoinService.portable_identities` offers these beside the identities of other archives, and
`JoinService.reuse(dep, OWN, identity)` carries one into an archive: the same words, the same address, never minted
again. The copy here stays, so a second and a third archive join from the same place.

It is never an archive: nothing is sent, polled or registered for it (`OWN` is not a name an archive can have)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Optional

from .session import OWN, OWN_SLOT, JoinError, JoinService, not_a_persons

VAULT_FOLDER = "own"
DEFAULT_NAME = "new-archives.json"


def _given_enc(enc_private_hex: Optional[str], pq_words: Optional[str]) -> str:
    """The public half of the encryption key these make, or "" (then `restore` says what is wrong with them)."""
    from . import pqnative
    from .session import _words_of
    try:
        if (pq_words or "").strip():
            return pqnative.pq_identity_for(_words_of(pq_words)).x25519_public.hex()
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        return X25519PrivateKey.from_private_bytes(bytes.fromhex((enc_private_hex or "").strip())).public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    except Exception:  # noqa: BLE001 — never echo key material
        return ""


class OwnIdentities(JoinService):
    """`JoinService` over the vault root `<vault>/own`, with one slot (`OWN_SLOT`) and no archive behind it."""

    def __init__(self, join: JoinService):
        super().__init__(os.path.join(join.root, "own"))
        self.join = join
        # wrong word checks are counted per KEY, wherever it is checked: one count, shared with the archives'
        self._word_fail_lock, self._word_fails = join._word_fail_lock, join._word_fails

    @property
    def own(self):
        return None                       # this IS the person's own store: it has none of its own

    def _vault_root(self) -> str:
        return os.path.join(self.join._vault_root(), VAULT_FOLDER)

    def _vault_arg(self) -> str:
        return self._vault_root()

    def _refresh_local_md(self, dep: str) -> None:
        """No map is written here: LOCAL.md is mnem operator's, at the real root."""

    def _archives(self):
        return self.join

    def _vault_knows(self, root: str, addr: str, enc_pub_hex: str, dep: str, allow=frozenset()) -> None:
        """Bringing an identity back here asks the WHOLE vault about its address first, with `JoinService`'s own rules
        (never a machine's or an agent's; never with another enc key), and never takes a custodian's as a person's."""
        from content import operator_vault as ov
        super()._vault_knows(root, addr, enc_pub_hex, dep, allow)
        main = self.join._vault_root()
        try:
            listed = ov.list_deployments(main)
        except (ov.VaultError, OSError):
            listed = []
        for d in listed:
            try:
                recs = [ov.read_identity_safe(main, d, n) or {} for n in ov.list_identities(main, d)]
            except (ov.VaultError, OSError):
                continue
            for rec in recs:
                if not isinstance(rec, dict) or rec.get("ss58") != addr:
                    continue
                try:
                    person = ov.identity_kind(rec) == ov.OPERATOR
                except ov.VaultError:
                    person = False
                if not person:
                    raise JoinError(f"{addr} is an agent's or a custodian's on {d}; it is not a person's identity")
        self.join._vault_knows(main, addr, enc_pub_hex, dep, allow)

    def bring_back(self, words: str, *, enc_private_hex: Optional[str] = None, pq_words: Optional[str] = None,
                   label: Optional[str] = None, never_second: str = "", one_phrase: bool = False,
                   pair_ok: bool = False) -> dict:
        """Bring an identity back with NO archive to ask. `JoinService.restore`'s unseated path, which asks no chain.

        With no archive, nothing can say that the account words alone are the whole identity: one made since
        December 2026 has a second phrase that its encryption key comes from. So this takes the backup file, or both
        phrases. The account words alone need the archive's link, which lets the room check, or the person's own word that
        they NEVER had a second phrase (`never_second`, wrong_copies.py `NEVER_SECOND`): then the identity comes back marked
        and not backed up, and nothing is sent before it has a new backup. `one_phrase`: the backup file carries that mark."""
        from . import wrong_copies
        from .session import _derive_from_words, _words_of
        addr, _priv, words_enc = _derive_from_words(_words_of(words))
        del _priv
        alone = not (enc_private_hex or "").strip() and not (pq_words or "").strip()
        never = str(never_second or "").strip()
        if never and (never != wrong_copies.NEVER_SECOND or not alone):
            raise JoinError("saying that there never was a second phrase goes with the recovery words alone")
        roots = (self.join._vault_root(), self._vault_root())
        given = _given_enc(enc_private_hex, pq_words)
        if not alone and not given:
            raise JoinError("those are not 24 valid PQ words. A word is misspelt, missing or out of order. Nothing was changed"
                            if (pq_words or "").strip() else "the backup file's enc key is not a key — the file is damaged")
        self.join._heal_one_phrase(addr)
        self._heal_one_phrase(addr)
        if alone and wrong_copies.has_second_phrase(addr, words_enc.hex(), roots):
            raise JoinError("this computer knows this identity, and it has more than these words. Give your 24 PQ words too "
                            "(your second phrase), or your backup file. Nothing was changed")
        if alone and not never:
            raise wrong_copies.SecondPhraseNeeded(
                "give your 24 PQ words too (your second phrase), or your backup file. If your identity has no "
                "second phrase, paste the link of an archive you are in, so this room can check it there")
        held = next((r for r in self.people() if r["address"] == addr), None)
        found = wrong_copies.find(roots, addr, words_enc=words_enc.hex(), given_enc=given)
        wrong = {(OWN if c["at"] == roots[1] else c["archive"], c["identity"]) for c in found}
        if held and not {tuple(s) for s in held["sources"]} <= wrong:       # a copy with another key is not this identity
            raise JoinError(f"this computer already holds that identity ({held['label']}). Choose it from the list")
        kept = next((r for r in self.in_vault() if r["address"] == addr), None)
        if kept and (OWN, kept["identity"]) not in wrong:
            return self._back_from_vault(kept, enc_private_hex, pq_words)
        return self.restore(OWN_SLOT, words, enc_private_hex=enc_private_hex, pq_words=pq_words, label=label, join=True,
                            pair_ok=pair_ok, one_phrase="said" if never else "file" if one_phrase else None)

    def in_vault(self) -> list[dict]:
        """The person's own identities that the vault holds and this room does not list: a vault that came back from a
        backup, or a room whose own folder was reset. No archive's listing shows them, so the setup screen must."""
        from content import operator_vault as ov
        root = self._vault_root()
        return [v for v in self.vault_identities(OWN_SLOT) if v["has_keys"] and v["status"] == "active"
                and not not_a_persons(ov.read_identity_safe(root, OWN_SLOT, v["identity"]))]

    def take_back(self, identity: str) -> dict:
        """List one of `in_vault` in this room again: `JoinService.adopt`, which copies nothing secret. The address new
        archives use stays the one it was, also when it was in use only because there was no other."""
        was = self.default()
        if identity not in {v["identity"] for v in self.in_vault()}:
            raise JoinError("your vault holds no such identity that this room does not already list")
        out = self.adopt(OWN_SLOT, identity)
        if was and self.default() is None:
            self.use(was)
        return out

    def _back_from_vault(self, kept: dict, enc_private_hex: Optional[str], pq_words: Optional[str]) -> dict:
        """The words were given for an identity the vault still holds: the same keys, or a refusal; nothing is written twice."""
        from content import operator_vault as ov

        from . import pqnative
        from .session import _words_of
        try:
            rec = ov.read_identity_safe(self._vault_root(), OWN_SLOT, kept["identity"]) or {}
            keys = ov.read_join_keys(self._vault_root(), OWN_SLOT, kept["identity"]) or {}
        except (ov.VaultError, OSError) as e:
            raise JoinError("your vault holds that identity, but its keys there do not read "
                            f"({type(e).__name__}). It needs a look by hand; nothing was changed") from None
        same = (not (enc_private_hex or "").strip() or enc_private_hex.strip().lower() == keys.get("enc_private_hex")) and \
               (not (pq_words or "").strip() or pqnative.pq_identity_for(_words_of(pq_words), keys.get("enc_public_hex")) is not None)
        if not same:
            raise JoinError("your vault holds that identity with another encryption key than the one given here. Check that "
                            "both phrases are from the same paper")
        out = self.take_back(kept["identity"])
        if (pq_words or "").strip() and not kept["backed_up"]:
            # both phrases were given and matched: that is the backup, recorded as a restore records it
            when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            self.confirm_backup(OWN_SLOT, "the encrypted backup file (opened to bring this identity back, " + when + ")"
                                if (enc_private_hex or "").strip() else
                                "the recovery words and the 24 PQ words (typed in to bring this identity back, " + when + ")",
                                out["identity"])
        return {"identity": out["identity"], "address": out["address"], "active": out["active"], "principal_channel": None,
                "endpoints_from": None, "from": "vault", "keyring": None, "next": "deposit",
                "born_native": pqnative.born_native(rec, keys), "pq_words_missing": False}

    # ------------------------------------------------------------------ its backup

    def confirm_backup(self, dep: str, location: str, identity: Optional[str] = None) -> dict:
        """The same record, and then the same backup recorded for every archive that already has a copy of these keys (a
        join made before the backup was done), as `reuse` carries it to one joined after."""
        ack = super().confirm_backup(dep, location, identity)
        pub = self.public(dep, identity) or {}
        mine = (pub.get("sr25519_address"), pub.get("enc_public_hex"))
        if not all(mine):
            return ack
        jr = self._load()
        for d in self.join.deployments():
            try:
                for i in self.join.identities(d):
                    there = self.join.public(d, i) or {}
                    if (there.get("sr25519_address"), there.get("enc_public_hex")) == mine \
                            and jr.is_backup_pending(self.join.workspace(d, i)):
                        self.join.confirm_backup(d, location, i)
            except Exception:  # noqa: BLE001 — it stays "backup to do" there, and its gate stays closed
                continue
        return ack

    def backup_material(self, dep: str, identity: Optional[str] = None) -> dict:
        """The file belongs to no archive, so it names none (never this store's own slot)."""
        return dict(super().backup_material(dep, identity), archive="")

    # ------------------------------------------------------------------ who this computer can join as

    def people(self) -> list[dict]:
        """One row per ADDRESS this computer could join a new archive with: the ones made here with no archive, and the
        ones of the archives this room holds. The same offer `portable_identities` makes, with no archive excluded."""
        return self.join.portable_identities(None)

    def staying(self, rows: Optional[list] = None) -> list[dict]:
        """The identities this room holds that are NOT offered for another archive (a browser wallet's, an agent's, one
        whose record does not read), so that no page makes one look lost. Each keeps its archive and its access."""
        rows = self.people() if rows is None else rows
        offered = {r["address"] for r in rows}
        out = []
        for dep in self.join.deployments():
            try:
                idents = self.join.identities(dep)
            except JoinError:
                continue
            for i in idents:
                try:
                    addr = self.join.address(dep, i)
                except (JoinError, OSError, ValueError):
                    addr = None
                if addr is None or addr not in offered:
                    out.append({"archive": dep, "identity": i, "label": i.split("--")[0], "address": addr})
        return out

    def _default_path(self) -> str:
        return os.path.join(self.root, DEFAULT_NAME)

    def default(self, rows: Optional[list] = None) -> Optional[str]:
        """The address new archives use: the one the person chose while this computer still holds it, else the only one
        there is. Several and no choice is None: the page asks, it never guesses."""
        rows = self.people() if rows is None else rows
        try:
            with open(self._default_path(), encoding="utf-8") as f:
                chosen = (json.load(f) or {}).get("address")
        except (OSError, ValueError, AttributeError):
            chosen = None
        held = [r["address"] for r in rows]
        return chosen if chosen in held else held[0] if len(held) == 1 else None

    def use(self, address: str) -> str:
        """New archives use `address` from now on. No archive already joined changes."""
        from content.keyring import atomic_write_text
        if address not in {r["address"] for r in self.people()}:
            raise JoinError("this computer holds no identity with that address that could join an archive")
        try:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            atomic_write_text(self._default_path(), json.dumps({"address": address}), mode=0o600)
        except OSError as e:
            raise JoinError(f"the choice could not be saved ({e.strerror or type(e).__name__})") from e
        return address

    def overview(self) -> dict:
        rows = self.people()
        return {"identities": rows, "default": self.default(rows), "staying": self.staying(rows),
                "in_vault": [{k: v[k] for k in ("identity", "label", "address", "backed_up")} for v in self.in_vault()
                             if v["address"] not in {r["address"] for r in rows}],
                "own_count": len(self.identities(OWN_SLOT))}


def message_for(address: str) -> str:
    return ("Hello. I would like to join your archive. This is my address:\n\n" + address +
            "\n\nPlease ask the archive's custodian to invite it. They will give you a link. Send me the link and I can join.")


def qr_svg(text: str) -> str:
    """The QR of `text` as one SVG path (`qrsheet`'s own matrix), with the four-module quiet zone a camera needs."""
    from .qrsheet import _qr_matrix
    m = _qr_matrix(text)
    n = len(m) + 8
    path = "".join(f"M{x + 4} {y + 4}h1v1h-1z" for y, row in enumerate(m) for x, on in enumerate(row) if on)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<path fill="#fff" d="M0 0h{n}v{n}H0z"/><path d="{path}"/></svg>')
