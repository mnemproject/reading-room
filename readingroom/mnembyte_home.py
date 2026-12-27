"""Opening a mnembyte home in this room (docs/connect-protocol.md, "The opening"): what `mnembyte_connect.HomeOpener` asks for.

THE SITE IS NOT BELIEVED. What it says is checked against the chain first: which chain it is, which book each channel holds, and
that this room's own key may write there. Only then is anything written, and a home that was open before must be on the same chain
under the same keys.

THE WRITES GO IN AN ORDER THAT CAN STOP ANYWHERE. The keys go into the vault's keyring (merged, never replaced), then the join
answer into the vault, then the seat into `join/<archive>/<identity>` in one rename, then the machine is pointed at it. Until that
rename there is no archive to see, and opening again does all of it again, to the same place. No key and no part of a sealed one is
written outside the vault.

NO PRINCIPAL BOOK. A home has none, and the join answer kept here names none. What needs a private place asks
`BookService.private_book`, which is the home's library when that was let in."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .mnembyte_connect import ConnectError, _plain, within
from .session import SEAT_NAME, JoinError, _call, machine_mark

log = logging.getLogger("readingroom.mnembyte_home")

NEEDED = ("rpc", "content_index", "media")
MOST_CHANNELS = 50
CHAIN_READ_SECONDS = 10.0                                   # for one answer of the chain, and
CHAIN_SECONDS = 30.0                                        # for all of them together
INSIDE = (".lan", ".local", ".localdomain", ".localhost", ".internal", ".intranet", ".corp", ".home", ".home.arpa")


def connect_chain(rpc: str) -> Any:
    """A reader of the chain at `rpc`; it signs nothing."""
    from mnembook.client import connect
    from mnembook.transport import probe_reachable
    if not probe_reachable(rpc):
        raise ConnectionError("not reachable")
    return connect(rpc, auto_sign=False, read_timeout=CHAIN_READ_SECONDS)


def _address(value: Any, schemes: tuple, local: bool) -> str:
    """A service's address: encrypted, and a name out on the internet, unless the site itself is a test one on this computer. Never a
    number: there are many ways to write 127.0.0.1, and no service of a home is reached by one."""
    if not isinstance(value, str) or not 0 < len(value) <= 300 or re.search(r"[\s\x00-\x1f]", value):
        raise ValueError("not an address")
    u = urlsplit(value)
    if not u.hostname or "@" in u.netloc or u.query or u.fragment or u.scheme not in schemes + (("http", "ws") if local else ()):
        raise ValueError("not a plain address")
    name = u.hostname.lower().removesuffix(".")
    if not local and (not re.fullmatch(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])?", name) or name.endswith(INSIDE)):
        raise ValueError("not a name out on the internet")
    return value.rstrip("/")


def _label(raw: Any) -> str:
    """The channel's name. The room knows a request book and a principal book by their labels, so a channel somebody NAMED like one
    must not be taken for it."""
    from .books import _is_request_book, is_principal_label
    text = _plain(raw)
    return f"Channel “{text}”" if is_principal_label(text) or _is_request_book({"label": text}) else text


class Opener:
    """`HomeOpener`. `chain(rpc)` answers a reader of the chain there."""

    def __init__(self, join: Any, *, chain: Callable[[str], Any] = connect_chain):
        self.join, self.chain = join, chain

    # ---- opening ----------------------------------------------------------------------------------------------

    def open(self, *, archive: str, identity: str, folder: str, home: dict, opening: dict) -> str:
        """The lock is taken for the writes alone: nobody else in this room waits for a chain that does not answer."""
        address, site, private = self._own(folder)
        try:
            said = self._read(opening, home, local=site.startswith("http://"))
            self._as_before(archive, identity, said)
        except ConnectError:
            raise
        except Exception as e:  # noqa: BLE001 — it may quote what the site sent
            log.warning("mnembyte home: what the site sent to open it with does not read (%s)", type(e).__name__)
            raise ConnectError("home_wrong") from None
        try:
            within(CHAIN_SECONDS, lambda: self._on_the_chain(said, address))
        except TimeoutError:
            log.warning("mnembyte home: the chain did not answer in time")
            raise ConnectError("home_no_chain") from None
        keys = self._unsealed(said, private)
        del private
        with self.join._identity_lock(archive):
            self._as_before(archive, identity, said)        # again: another program may have opened it meanwhile
            self._write(archive, identity, address, home, said, keys)
        show = sorted(said["books"], key=lambda uuid: said["books"][uuid]["room"] == "library")[0]    # the private one is last
        return f"/browse/{archive}/{show}"

    def _own(self, folder: str) -> tuple:
        """`(address, the site its key was made for, the private key its content keys are sealed to)`, in this process only."""
        from . import pqnative
        site: list = []

        def ours(rec: Optional[dict]) -> None:
            mark = machine_mark(rec) or {}
            if not isinstance(mark.get("site"), str):
                raise ValueError("not a key made for a home")
            site.append(mark["site"])
        rec, keys = self.join._checked_keys(folder, guard=ours)
        if not pqnative.born_native(rec, keys):
            raise ValueError("not a post-quantum key")
        return keys["sr25519_address"], site[0], pqnative.reader_private(keys, born=True, pq_words=self.join._pq_words_in(folder))

    @staticmethod
    def _read(opening: dict, home: dict, *, local: bool) -> dict:
        """The opening as this room understands it, or a refusal. Nothing of it is believed yet."""
        missing = opening["missing"]
        if not isinstance(missing, list) or not all(isinstance(x, str) for x in missing):
            raise ValueError("missing")
        if "later" in missing:
            raise ConnectError("home_later")
        if any(name in missing or opening.get(name) is None for name in NEEDED):
            raise ConnectError("home_no_address")
        if opening["home"] != home["id"] or opening["principal"] != "none":
            raise ValueError("another home, or a principal book")
        if not re.fullmatch(r"0x[0-9a-f]{64}", opening["genesis"]):
            raise ValueError("genesis")
        entries, books = opening["keyring"], {}
        if not isinstance(entries, list) or not 0 < len(entries) <= MOST_CHANNELS:
            raise ValueError("keyring")
        for e in entries:
            if type(e["key_number"]) is not int or e["key_number"] != 0:
                raise ConnectError("home_newer_key")
            if not isinstance(e["bookUUID"], str) or not re.fullmatch(r"[1-9][0-9]{0,9}", e["channel"]) or e["bookUUID"] in books:
                raise ValueError("an entry")
            if not isinstance(e["room"], str) or e["named_by"] not in ("site", "person"):
                raise ValueError("an entry")
            books[e["bookUUID"]] = {"channel": int(e["channel"]), "label": _label(e["book_label"]), "room": _plain(e["room"], 30),
                                    "named_by": e["named_by"]}
        if len({b["channel"] for b in books.values()}) != len(books):
            raise ValueError("a channel twice")
        return {"genesis": opening["genesis"], "rpc": _address(opening["rpc"], ("wss", "https"), local),
                **{name: _address(opening[name], ("https",), local) for name in ("content_index", "media")}, "books": books,
                "keyring": [{k: e[k] for k in ("bookUUID", "channel", "book_label", "sealed_key_b64", "sha256", "scheme")}
                            for e in entries]}

    def _as_before(self, archive: str, identity: str, said: dict) -> None:
        """A home is on one chain for good."""
        from content import operator_vault as ov
        root = self.join._vault_root()
        for name in ov.list_identities(root, archive):
            before = ov.read_state(root, archive, name, "join-response.json")
            if before and before.get("genesis") != said["genesis"]:
                log.warning("mnembyte home: the site names another chain than this home was opened on")
                raise ConnectError("home_wrong")

    def _on_the_chain(self, said: dict, address: str) -> None:
        from content.book_id import book_uuid
        try:
            chain = self.chain(said["rpc"])
        except Exception as e:  # noqa: BLE001
            log.warning("mnembyte home: the chain could not be reached (%s)", type(e).__name__)
            raise ConnectError("home_no_chain") from None
        try:
            if str(chain.genesis_hash()) != said["genesis"]:
                log.warning("mnembyte home: the chain at that address is not the one the site named")
                raise ConnectError("home_wrong")
            for uuid, book in said["books"].items():
                if uuid != book_uuid(said["genesis"], book["channel"]) or chain.book_uuid_of(book["channel"]) != uuid:
                    log.warning("mnembyte home: channel %s does not hold the book the site named", book["channel"])
                    raise ConnectError("home_wrong")
            for book in said["books"].values():
                if address not in [str(a) for a in chain.channel_actants(book["channel"])]:
                    raise ConnectError("home_no_seat")
        except ConnectError:
            raise
        except Exception as e:  # noqa: BLE001 — an unknown is never read as "no"
            log.warning("mnembyte home: the chain did not answer (%s)", type(e).__name__)
            raise ConnectError("home_no_chain") from None
        finally:
            try:
                chain.close()
            except Exception:  # noqa: BLE001 — a reader that will not close
                pass

    @staticmethod
    def _unsealed(said: dict, private: bytes) -> dict:
        from content.keygrants import unwrap_join_keyring

        from . import pqnative
        try:
            if pqnative.v1_keyring_entries(said):
                raise ValueError("not sealed as this key is")
            return _call(unwrap_join_keyring, said, private)
        except Exception as e:  # noqa: BLE001
            log.warning("mnembyte home: a content key did not open (%s)", type(e).__name__)
            raise ConnectError("home_wrong") from None

    # ---- writing ----------------------------------------------------------------------------------------------

    def _write(self, archive: str, identity: str, address: str, home: dict, said: dict, keys: dict) -> None:
        from content import operator_vault as ov
        from content.keyring import KeyRing, atomic_write_text
        root = self.join._vault_root()
        path = ov.keyring_path(root, archive, identity)
        ring = KeyRing.load(path) if os.path.exists(path) else KeyRing({})
        for uuid, key in keys.items():                      # key number 0 is one key for good
            if uuid in ring.book_uuids() and ring.key_for(uuid) != key:
                log.warning("mnembyte home: the site sent another key for a book this room has one for")
                raise ConnectError("home_wrong")
            ring.set(uuid, key)
        ring.save(path)
        # `relay_url` is left out: it asks for a token, and rooms are given none (docs/connect-protocol.md). With it here,
        # the room could choose that door and be refused.
        ov.write_state(root, archive, identity, "join-response.json", {
            "status": "accepted", "deployment": archive, "genesis": said["genesis"], "rpc": said["rpc"],
            "content_index": said["content_index"], "media": said["media"], "principal": "none",
            "home": {"id": home["id"], "name": home["name"]}, "keyring": said["keyring"]})

        base = self.join.archive_dir(archive)
        seat, aside = os.path.join(base, identity), os.path.join(base, self.join.SET_ASIDE_DIR, identity)
        if not os.path.exists(seat) and os.path.isdir(aside):
            os.rename(aside, seat)                          # disconnecting was cut short: what was staged is still in it
        books = {}
        if os.path.isdir(seat):
            try:
                with open(os.path.join(seat, "books.json"), encoding="utf-8") as f:
                    books = {k: v for k, v in json.load(f).items() if isinstance(v, dict)}
            except (OSError, ValueError, AttributeError):
                books = {}                                  # it is made again from the opening
        books = {**books, **{u: {**books.get(u, {}), **b} for u, b in said["books"].items()}}

        def fill(where: str) -> None:
            atomic_write_text(os.path.join(where, "books.json"), json.dumps(books, indent=2), mode=0o600)
            self.join._load().vcli.write_workspace_seat(where, deployment=archive, identity=identity, address=address, root=root)
        if os.path.isdir(seat):
            fill(seat)
        else:
            os.makedirs(base, mode=0o700, exist_ok=True)
            for name in os.listdir(base):                   # of an opening that was cut short
                if name.startswith(".opening-"):
                    shutil.rmtree(os.path.join(base, name), ignore_errors=True)
            staging = os.path.join(base, f".opening-{secrets.token_hex(4)}")
            os.makedirs(staging, mode=0o700)
            fill(staging)
            os.rename(staging, seat)
        self.join.set_active(archive, identity)

    # ---- the end ----------------------------------------------------------------------------------------------

    def close(self, *, archive: str, identity: str) -> None:
        """This key is over, here or on the site: the home is no longer an archive of this room. Nothing is deleted. The folder,
        with anything that was staged and not saved, goes to `join/<archive>/.set-aside/`, and the keys stay in the vault."""
        with self.join._identity_lock(archive):
            base = self.join.archive_dir(archive)
            seat = os.path.join(base, identity)
            if os.path.isdir(seat):
                try:
                    with open(os.path.join(seat, SEAT_NAME), encoding="utf-8") as f:
                        address = json.load(f)["address"]
                except (OSError, ValueError, KeyError, TypeError):
                    address = None
                aside = os.path.join(base, self.join.SET_ASIDE_DIR)
                os.makedirs(aside, mode=0o700, exist_ok=True)
                to = os.path.join(aside, identity)
                if os.path.exists(to):
                    to += "." + secrets.token_hex(4)
                pointer = self.join.shared_active(archive)
                if address and pointer and pointer.get("address") == address:
                    os.remove(self.join._shared_active_path(archive))
                os.rename(seat, to)
