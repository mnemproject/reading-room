"""The mailbox: the operator's incoming correspondence, read off their OWN principal book.

A custodian answers into the operator's principal book, never out of band: a `correspondence_response`
(the reply to a request, with its outcome), a `correspondence_relay` (a request routed to this operator),
a `discovery_response` (the custodian's curated coordinates — what you may join), and inbound `email`
(the post office files it into the same `/correspondence` shard tree). Each lands at
`<lane>/<YYYY-MM>/<DD>/<uuid>.yobj` as a CLEARTEXT envelope whose `sealed` payload only the operator's
enc-private key opens — so the room reads the leaf RAW (a book-key unseal would fail on plaintext) and
opens it with the key the join minted.

The mechanics are `ops/read-correspondence.py`'s, verbatim: `walk_all_leaves` (the whole lane tree, never
path-pruned — a reply can land in any past shard, late), `select_unread` (seen by uuid, never a
water-mark), and `content.correspondence`'s openers. What this adds is the room's own attention model:
the principal book's anchored ROOT is remembered per visit, so a moved root — the only signal that
anything new can be in the book — is what flags "your inbox changed" on the home page without walking a
single folder; the walk itself runs only when the root moved. Opened envelopes are cached by kuri (a kuri
names immutable bytes, so the cache can never be stale).
"""
from __future__ import annotations

import json
import re
import os
import time
from typing import Any, Callable, Optional

from . import archivist
from .books import BookService, _now, is_principal_label
from .browse import BrowseService
from .session import JoinError, _call

#: The ENVELOPE lanes — the three trees whose leaves are messages with an unread model. `/deployments` is
#: deliberately NOT here: it carries standing facts (what is RUNNING), one leaf per (project, code book),
#: superseded in place by a redeploy. Putting it in this dict would give every redeploy an "unread" badge
#: and file it in the mailbox as if the custodian had written to you. It is read by `deployments()` below.
#: when a delivered key could not be read to compare it with the held one, how long until it is asked for again
KEYS_RETRY_SECONDS = 15 * 60

LANES = {"correspondence": "/correspondence", "relay": "/relay", "discovery": "/discovery"}


#: The shape version of a cached summary. The cache is keyed by kuri and deliberately never invalidated —
#: a kuri names immutable bytes, so re-opening an envelope can only produce the same payload. That
#: reasoning covers the CONTENT and not the SUMMARY: when `_summary` learns to keep a new field (the
#: books-scope share's `project_uuid`, which is what teaches the home page a book's project), every
#: already-cached envelope keeps its older shape for good, and the feature reads as broken on exactly the
#: envelopes the operator already has. Bump this whenever `_summary`'s output gains or loses a field.
SUMMARY_VERSION = 12     # 7: a reply's `namespace` ({path, channel, book_uuid}) — NS4; 8: an email's sender read from its sealed body;
                         # 9: a namespace design's reply (`design`); 10: what it retired and moved;
                         # 11: the old place of a folder moved with its contents; 12: which folders inside it fit, and which moved alone


def _seen_key(lane: str, uuid: str) -> str:
    """The read-state key. A leaf's basename is the REQUEST's uuid, and one request can have a leaf in two
    lanes (a relayed request AND its reply), so the uuid alone marked one read when the other was."""
    return f"{lane or 'correspondence'}:{uuid}"


# The actions a delivered envelope makes possible, derived from `physical.requests`' CLOSED vocabulary.
# WHY THIS IS SERVER-SIDE: which kind answers which intent, and what params that kind accepts, are facts
# about the request vocabulary — `_validate_join_project_params`, `_validate_connect_book_params` and the
# rest are the authority, and a browser guessing them files governance records that get refused at the
# custodian (or worse, accepted with a field nothing reads). The page renders what this offers.
#
# WHERE EACH KIND LANDS. Some kinds the custodian's CONSOLE can act on directly. Every other delegable kind — `grant_read`, `grant_write`,
# `message` — is filed exactly the same way and is just as valid; it is simply answered by the
# custodian or a standing policy rather than by a button. The console says so itself
# ("grant_read isn't a recognized console action"), so an action that does not say it up front leaves
# the operator watching a console queue their ask will never appear in.
CONSOLE_KINDS = ("create_book", "join_project", "new_project", "connect_book",
                 "expose_service", "attach_apex", "link_domain", "connect_drive",
                 # a tap's shelf records into the custodian's inventory (ops/shelf.py file; pointer-only)
                 "file_shelf_records",
                 # a new namespace (NS1a): NON-DELEGABLE, so the custodian approves it by hand in the console
                 "create_namespace",
                 # a whole tree in one request (readingroom/namespace_design.py): non-delegable, approved by hand
                 "design_namespaces")


def _route(kind: str) -> dict:
    """The lane this kind is answered on — annotated onto every offered action, so a new kind cannot
    be added without one."""
    if kind in CONSOLE_KINDS:
        return {"route": "console",
                "route_note": "your custodian approves this in their console"}
    if kind == "message":
        return {"route": "correspondence",
                "route_note": "correspondence, not a governance decision — it asks a person"}
    return {"route": "custodian loop",
            "route_note": "a standing policy may answer this, otherwise your custodian does — their "
                          "console does not act on this kind"}


# The mapping is INTENT → KIND, straight from the operator skill's own table:
#   a shared PROJECT  -> nothing (read-only; the room no longer files join_project — see the projects-scope
#                                        branch below)
#   a shared BOOK     -> connect_book  (book A subscribes to book B's channel — needs one of MY books;
#                                        offered first while I hold one, because it is the one the
#                                        custodian's console can approve)
#                     -> grant_read / grant_write  (seat me directly on the book — decided off-console)
#   a shared APEX     -> nothing one-click: `link_domain` needs a host and a resource to bind, which is a
#                        decision, not a coordinate. Offered as a message instead.
#   a REPLY / a RELAY -> message, threaded with in_reply_to
def envelope_actions(item: dict, *, my_books: list, my_address: str) -> list:
    """The offerable actions for one opened envelope. Each is `{kind, target, params, label, note,
    in_reply_to}` plus the `needs` a form must collect — never a half-filled ask."""
    p = item.get("payload") or {}
    kind, req = item.get("kind"), item.get("request_uuid")
    out: list = []
    if kind == "discovery":
        scope = p.get("scope")
        # a books-scope share always names the project its books belong to (the builder requires it), and
        # the approver of a carriage ask benefits from seeing which project the book came from
        under = p.get("project_uuid")
        for entry in p.get("shared") or []:
            if not isinstance(entry, dict):
                continue
            if scope == "projects":
                # READ-ONLY since the namespaces model (docs/namespaces-and-services-design.md): a projects-scope
                # share still renders, but the room offers no one-click `join_project` — projects are replaced by
                # namespaces, whose seats come from an invite or the custodian, not from a join ask.
                continue
            elif scope == "books" and entry.get("book_uuid"):
                buuid, ch = entry["book_uuid"], entry.get("channel_id")
                label = entry.get("purpose") or buuid[:8]
                subscribers = [b for b in my_books if b.get("uuid") != buuid]
                # a share's channel_id is custodian-supplied text; a non-numeric one drops the field
                # rather than raising out of here and taking EVERY action on this envelope with it
                chan = str(ch) if ch is not None else ""
                chan = int(chan) if chan.lstrip("-").isdigit() else None
                # carriage needs a book of mine to subscribe AND an address to seat. Offering it
                # without either renders a required picker with nothing in it — a form that cannot be
                # submitted, which is worse than not offering the ask at all.
                if subscribers and my_address:
                    out.append({"kind": "connect_book", "target": buuid,
                                "params": {"grantee": my_address,
                                           **({"channel_id": chan} if chan is not None else {})},
                                "label": f"Subscribe one of my books to {label}", "subject": label,
                                "in_reply_to": req,
                                "note": "book-to-book carriage: one of YOUR books subscribes to this one's "
                                        "channel. The chain seats an ADDRESS, so the grantee is named, not "
                                        "inferred." + (f" Shared under project {under}." if under else ""),
                                "needs": [{"name": "subscriber_book_uuid", "label": "which of your books subscribes",
                                           "kind": "book", "options": subscribers},
                                          {"name": "access", "label": "access", "kind": "choice",
                                           "options": [{"value": "read", "label": "read (listener)"},
                                                       {"value": "read_write", "label": "read + write (listener + actant)"}]},
                                          {"name": "reason", "label": "why (for the approver)", "optional": True}]})
                for k, verb in (("grant_read", "read"), ("grant_write", "read + write")):
                    out.append({"kind": k, "target": buuid, "params": {},
                                "label": f"Ask for {verb} on {label}", "subject": label,
                                "in_reply_to": req,
                                "note": f"asks your custodian to seat you directly for {verb} on this "
                                        f"book. Delegable, so it is decided off the console."
                                + ("" if subscribers and my_address else
                                   " Book-to-book carriage is the other route and is not offered here: "
                                   "it needs a book of your own to do the subscribing."),
                                "needs": []})
            elif scope == "domains" and entry.get("apex"):
                out.append({"kind": "message", "target": f"about the apex {entry['apex']}", "params": {},
                            "label": f"Ask about {entry['apex']}", "subject": entry["apex"],
                            "in_reply_to": req,
                            "note": "binding a host under an apex (`link_domain`) needs a host AND the "
                                    "resource to bind it to — a decision, not a coordinate — so this opens "
                                    "the question with your custodian instead of filing a half-formed ask",
                            "needs": [{"name": "body", "label": "your question", "kind": "text"}]})
    if kind in ("response", "relay"):
        subj = p.get("target") or (f"your request {str(req or '')[:8]}" if req else "your request")
        out.append({"kind": "message", "target": f"re: {subj}", "params": {},
                    "label": "Reply to your custodian", "subject": subj, "in_reply_to": req,
                    "note": "continues this thread — a re-ask is a new question, never an edit of a "
                            "settled one, so it files with in_reply_to rather than overwriting",
                    "needs": [{"name": "body", "label": "your reply", "kind": "text"}]})
    for a in out:
        a.update(_route(a["kind"]))
    return out


def mail_state_ok(state: Any) -> bool:
    """Whether `mailbox-state.json` holds what this module writes there."""
    return (isinstance(state, dict) and isinstance(state.get("cache") or {}, dict)
            and all(isinstance(state.get(k) or [], list) for k in ("listing", "seen", "applied"))
            and all(isinstance(e, dict) and all(isinstance(e.get(k), str) for k in ("lane", "path", "uuid"))
                    for e in state.get("listing") or [])
            and all(isinstance(m, dict) for m in (state.get("cache") or {}).values())
            and all(isinstance(k, str) for n in ("seen", "applied") for k in state.get(n) or []))


def sound_mail_state(state: Any) -> dict:
    """The state without what is damaged in it, which is read again. What the person has read, and what the room has done,
    can be read nowhere else: every good entry of those is kept."""
    if mail_state_ok(state):
        return state
    if not isinstance(state, dict):
        return {}
    out = {k: v for k, v in state.items() if k not in ("cache", "listing", "walked_root", "every_page")}
    for k in ("seen", "applied"):
        out[k] = [x for x in state[k] if isinstance(x, str)] if isinstance(state.get(k), list) else []
    cache = state.get("cache")
    out["cache"] = {k: v for k, v in cache.items() if isinstance(v, dict)} if isinstance(cache, dict) else {}
    return out


class MailboxService:
    def __init__(self, books: BookService, browse: BrowseService,
                 on_namespace_reply: Optional[Callable[[str], Any]] = None):
        self.books = books
        self.browse = browse
        # called with the archive when a newly read reply names a namespace (the namespace tree forgets its
        # cache, so the new name shows at once rather than after its TTL)
        self.on_namespace_reply = on_namespace_reply

    # ------------------------------------------------------------- plumbing

    def _rc(self):
        return archivist.core_ops("read_correspondence")

    def _state_path(self, archive: str) -> str:
        return os.path.join(self.books.join.workspace(archive), "mailbox-state.json")

    def _load(self, archive: str) -> dict:
        try:
            with open(self._state_path(archive), encoding="utf-8") as f:
                state = json.load(f)
        except (FileNotFoundError, ValueError):
            return {}
        return sound_mail_state(state)

    def _save(self, archive: str, state: dict) -> None:
        from content.keyring import atomic_write_text
        os.makedirs(os.path.dirname(self._state_path(archive)), exist_ok=True)
        atomic_write_text(self._state_path(archive), json.dumps(state, indent=1), mode=0o600)

    def principal(self, archive: str) -> dict:
        """The operator's principal book — the join response names its channel; books.json (the keyring
        the same response delivered) names the book on that channel."""
        resp = self.books.join._read(archive, "join-response.json") or {}
        coords = self.books.join._read(archive, "books.json") or {}
        pch = resp.get("principal_channel")
        # compare as STRINGS: `build_join_response` carries `principal_channel` as an int while
        # `ops/seal-content-key.py` writes a keyring entry's channel as a str, and a type-strict compare
        # fell through to the label heuristic and then to a refusal whose remedy would not have helped
        if pch is not None:
            for uuid, info in coords.items():
                if str(info.get("channel")) == str(pch):
                    return {"book": uuid, "channel": info.get("channel"), "label": info.get("label")}
        for uuid, info in coords.items():
            if is_principal_label(info.get("label")):
                return {"book": uuid, "channel": info.get("channel"), "label": info.get("label")}
        if resp.get("principal") == "none":
            raise JoinError("a mnembyte home has no mailbox here")
        raise JoinError(f"{archive}: no principal book known — the join response names none, and none of "
                        "your books is labelled as one; re-poll the join response")

    def _enc_priv(self, archive: str) -> bytes:
        keys = self.books.join.keys(archive) or {}
        if not keys.get("enc_private_hex"):
            raise JoinError(f"{archive}: no enc-private key in the join workspace — the mailbox is sealed "
                            "to the key the join minted")
        del keys
        # the 96-byte hybrid key: from the PQ seed alone for a born-native identity (N5), from the words otherwise;
        # opens v1 and v2 leaves
        return self.books.join.reader_private(archive)

    def _raw(self, kl, kuri: str) -> bytes:
        """The envelope bytes. Delivered envelopes are PUBLIC leaves (plaintext JSON, payload sealed to the
        operator's enc key); a leaf delivered the old way is opaque book-sealed bytes — unseal those.

        DISCRIMINATE BY PARSE, never by a leading byte. A sealed blob is `nonce || ciphertext` with a
        12-byte random nonce, so ~0.8% of sealed envelopes begin with `{` or `[` (2 in 256) — those were
        handed to `json.loads` as if they were cleartext and cached as permanently unreadable, since the
        cache is keyed by kuri and deliberately never invalidated. A parse either yields the envelope or
        it does not.

        Both branches read the CONTENT kuri: a source-bearing leaf (a `Stack.commit`/`ingest()` envelope)
        is a cleartext wrapper naming the sealed bytes elsewhere, so unsealing the LEAF kuri there fails
        with a DecryptionError and the envelope could never open."""
        store = kl._proxy_store()
        content_kuri = kl._content_kuri(store, kuri)
        raw = bytes(store.get(content_kuri))
        try:
            json.loads(raw)
            return raw
        except (ValueError, UnicodeDecodeError):
            return kl._archiver().retrieve(content_kuri, kl.origin.channel_id, key=kl.key)

    # ---------------------------------------------------------------- walk

    def _walk(self, archive: str, book: str) -> tuple[list[dict], list[str]]:
        """Every envelope in the three lanes, and the listings that FAILED.

        A lane the book has never received lists as empty; a listing that RAISES is one we could not look
        at, whatever its words are (a page that is no listing too), never "there is nothing". A truncated walk stamped as complete is invisible until the root moves again,
        so the failures come back with the listing and the caller declines to remember it."""
        rc = self._rc()
        failed: list[str] = []

        def list_fn(folder: str) -> list[dict]:
            try:
                return self.browse.list_all(archive, book, folder)
            except JoinError as e:
                failed.append(f"{folder}: {e}")
                return []

        out: list[dict] = []
        for lane, folder in LANES.items():
            for e in rc.walk_all_leaves(list_fn, folder):
                out.append({"lane": lane, "path": e["path"], "kuri": e.get("kuri"),
                            "uuid": rc._leaf_uuid(e["path"])})
        return out, failed

    # ---------------------------------------------------------------- open

    def deployments(self, archive: str) -> dict:
        """What the custodian is RUNNING for this operator, keyed `"<project_uuid>/<code_book>"`.

        The fourth lane, and the only one that answers no ask — so it is read here rather than shown in the
        mailbox: a service is a standing fact, superseded in place by a redeploy, and an unread badge on a
        redeploy would be a message the custodian never wrote.

        Reads the operator's OWN principal book: `DeploymentDeliverer` files the leaf PUBLIC (plaintext
        envelope) with the facts sealed to the enc-key the join minted, so the bytes come back raw and
        `open_deployment_leaf` recovers them. Degrades per leaf — one unreadable service must not cost the
        row of every other, and an absent `/deployments` tree simply means nothing is deployed yet."""
        import content.correspondence as corr
        from content.keywrap import KeyUnwrapError

        rc = self._rc()
        pb = self.principal(archive)
        kl, _ = self.books.worktree(archive, pb["book"])

        def list_fn(folder: str) -> list[dict]:
            try:
                return self.browse.list_all(archive, pb["book"], folder)
            except JoinError:
                return []

        out: dict = {}
        for rec in self._delivered(archive, list_fn, kl, rc, corr, KeyUnwrapError):
            if rec.get("unreadable"):
                out[rec["path"]] = {"path": rec["path"], "unreadable": rec["unreadable"]}
                continue
            key = f"{rec.get('project_uuid')}/{rec.get('code_book')}"
            out[key] = rec
        return out

    def _delivered(self, archive, list_fn, kl, rc, corr, KeyUnwrapError, code_books=None) -> list:
        """Every `service.yobj` copy in my principal book, opened, one record per PATH (a code book may run several
        named services; the path is `…/<code_book>[/<service>]/service.yobj`). A leaf that will not open is
        `{path, unreadable}`."""
        out: list = []
        enc_priv = self._enc_priv(archive)
        for e in rc.walk_all_leaves(list_fn, rc.DEPLOYMENTS_FOLDER):
            path = e["path"]
            if code_books is not None:
                # /deployments/<project>/<code_book>/…: skip other books' copies before fetching or decrypting them
                segs = [x for x in str(path).split("/") if x]
                if len(segs) < 3 or segs[2] not in code_books:
                    continue
            try:
                leaf = json.loads(_call(self._raw, kl, e.get("kuri")))
                payload = corr.open_deployment_leaf(leaf, enc_priv)
            except (JoinError, KeyUnwrapError, ValueError, UnicodeDecodeError, KeyError, TypeError) as exc:
                out.append({"path": path, "unreadable": str(exc)})
                continue
            out.append({**payload, "path": path, "kuri": e.get("kuri")})
        return out

    def delivered_services(self, archive: str, code_books=None, unread: Optional[list] = None) -> list:
        """The delivered service copies for the namespace page and the book row (namespaces design §4, §6 PR 3), one
        per path, narrowed and safe to draw: no filter on who asked for the deploy (every actant gets a copy), and
        no seat check either: the namespace service shows a copy only under a book the person holds an actant seat
        over (`NamespaceService.services_for`). Status is the custodian's INTENT as of the copy's last change
        (`delivered_at`), never health. `code_books` (a set of uuids) limits the read to those books' copies.
        A copy that could not be opened is left out, and its path is added to `unread` when the caller gives one."""
        import content.correspondence as corr
        from content.keywrap import KeyUnwrapError
        rc = self._rc()
        pb = self.principal(archive)
        kl, _ = self.books.worktree(archive, pb["book"])

        def list_fn(folder: str) -> list[dict]:
            try:
                return self.browse.list_all(archive, pb["book"], folder)
            except JoinError:
                return []

        out = []
        for rec in self._delivered(archive, list_fn, kl, rc, corr, KeyUnwrapError, code_books):
            if rec.get("unreadable"):
                if unread is not None:
                    unread.append(rec["path"])
                continue
            segs = [x for x in str(rec["path"]).split("/") if x]
            # /deployments/<project>/<code_book>[/<service>]/service.yobj
            name = rec.get("service") or (segs[3] if len(segs) == 5 else None)
            ep = rec.get("endpoint")
            out.append({"code_book": str(rec.get("code_book") or ""), "project_uuid": rec.get("project_uuid"),
                        "service": str(name) if name else None, "status": str(rec.get("status") or "unknown")[:40],
                        "endpoint": ep if isinstance(ep, str) and re.match(r"https?://", ep) else None,
                        "provider_ref": rec.get("provider_ref") if isinstance(rec.get("provider_ref"), str) else None,
                        "last_change": rec.get("delivered_at"), "path": rec["path"]})
        return out

    def open_item(self, archive: str, lane: str, kuri: str, path: str) -> dict:
        """One envelope, opened: the cleartext meta plus the payload the operator's key recovers. A leaf
        that will not open is reported as such — never dropped, never a 500."""
        import content.correspondence as corr
        import content.envelope as env
        from content.keywrap import KeyUnwrapError
        pb = self.principal(archive)
        kl, _ = self.books.worktree(archive, pb["book"])
        raw = _call(self._raw, kl, kuri)
        try:
            leaf = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as e:
            raise JoinError(f"{path}: not a readable envelope (sealed or foreign bytes) — ask the custodian "
                            f"to redeliver: {e}") from e
        if not isinstance(leaf, dict):
            raise JoinError(f"{path}: not an envelope")
        item: dict = {"lane": lane, "path": path, "kuri": kuri, "uuid": self._rc()._leaf_uuid(path),
                      "ytype": leaf.get("ytype"), "request_uuid": leaf.get("request_uuid"),
                      "meta": {k: leaf.get(k) for k in ("responded_at", "relayed_at", "shared_at", "origin_book",
                                                        "requester", "received_at", "from", "to") if leaf.get(k)}}
        enc_priv = self._enc_priv(archive)
        try:
            if leaf.get("ytype") == env.EMAIL_YTYPE:
                body = env.open_email_body(leaf, enc_priv)
                item.update({"kind": "email", "subject": body.get("subject"), "text": body.get("text"),
                             "html": body.get("html"),
                             # the sender is SEALED in the body, never on the cleartext leaf: read it from
                             # there, or every email previews as "from ?" and no blocked list can match it
                             "meta": dict(item["meta"], quarantined=leaf.get("quarantined"),
                                          verdicts=leaf.get("verdicts"),
                                          **({"from": body.get("from") or body.get("envelope_from")}
                                             if (body.get("from") or body.get("envelope_from")) else {}))})
            elif leaf.get("ytype") == corr.RELAY_YTYPE:
                item.update({"kind": "relay", "payload": corr.open_relay_leaf(leaf, enc_priv)})
            elif leaf.get("ytype") == corr.DISCOVERY_RESPONSE_YTYPE:
                item.update({"kind": "discovery", "payload": corr.open_discovery_leaf(leaf, enc_priv)})
            elif leaf.get("ytype") == corr.RESPONSE_YTYPE:
                item.update({"kind": "response", "payload": corr.open_response_leaf(leaf, enc_priv)})
            else:
                item.update({"kind": "unknown", "error": f"not a correspondence envelope (ytype {leaf.get('ytype')!r})"})
        except KeyUnwrapError as e:
            item.update({"kind": item.get("kind") or lane, "error": f"could not open the sealed payload ({e}) — "
                                                                    "is this the key the join minted?"})
        except Exception as e:  # noqa: BLE001 — one bad leaf must never take the inbox down
            item.update({"kind": item.get("kind") or lane, "error": f"{type(e).__name__}: {e}"})
        return item

    @staticmethod
    def _summary(item: dict) -> dict:
        """What the list shows for an item — one title, one preview line, one date."""
        p = item.get("payload") or {}
        kind = item.get("kind")
        meta = item.get("meta") or {}
        extra: dict = {}
        if kind == "response":
            title = f"Reply to your request {str(item.get('request_uuid') or '')[:8]}"
            preview = str(p.get("response") or "")
            # A FULFILMENT REPORT IS A SHARE TOO. `new_project`'s reply names the project and its code +
            # data books as `key: value` lines (the tool's own report shape); read them, and the holdings
            # group those books under their project exactly as a curated books-scope share would — instead
            # of two `granted book …` rows under "project not recorded" right after the project was made.
            facts = dict(re.findall(r"^([a-z_]+):\s*(\S.*?)\s*$", preview, flags=re.M))
            # the books a fulfilment MADE: `namespace_book_uuid` is the namespace's own book, never one of them —
            # sweeping it in would file the namespace's book under the project
            made = {k: v for k, v in facts.items() if k.endswith("_book_uuid") and k != "namespace_book_uuid" and v}
            books = list(made.values())
            if facts.get("project_uuid") and books:
                labels = {v: f"{k[:-len('_book_uuid')]} book · {facts.get('project_id') or facts['project_uuid'][:8]}"
                          for k, v in made.items()}
                extra = {"scope": "books", "project_uuid": facts["project_uuid"], "shared_books": books,
                         "shared_projects": [{"project_uuid": facts["project_uuid"],
                                              "project_id": facts.get("project_id"),
                                              "display": facts.get("project_id")}],
                         "book_labels": labels, "facts": facts}
            elif facts.get("book_uuid"):
                # `create_book`'s reply names the ONE book it made as `book_uuid:` and no project — the
                # project and the name are in the ask this answers, which the holdings join by
                # `request_uuid` against the filed log
                extra = {"created_book": facts["book_uuid"], "facts": facts}
            # THE NAMESPACE A REPLY NAMES (NS4). A `create_namespace` reply IS the namespace (`namespace:` its
            # path, `namespace_channel:`, `namespace_book_uuid:` its own book); a `new_project` or `create_book`
            # placed in one names it the same way. Kept so the namespace tree can NAME the chain's channel —
            # the chain holds parent pointers, never names.
            ns = facts.get("namespace")
            if isinstance(ns, str) and ns.startswith("/"):
                ch = facts.get("namespace_channel")
                extra = dict(extra or {"facts": facts})
                # fullmatch on ASCII digits: str.isdigit() is true for "²", and int("²") raises
                extra["namespace"] = {"path": ns,
                                      "channel": int(ch) if isinstance(ch, str) and re.fullmatch(r"[1-9][0-9]*", ch)
                                      else None,
                                      "book_uuid": facts.get("namespace_book_uuid")}
                if facts.get("namespace_book_uuid"):
                    labels = dict(extra.get("book_labels") or {})
                    labels.setdefault(facts["namespace_book_uuid"], f"namespace book · {ns}")
                    extra["book_labels"] = labels
            # A NAMESPACE DESIGN'S REPLY is one JSON object: said as a sentence, with the folders it made kept so the tree
            # can name their channels. Its book keys are opened on the design's own page, one at a time
            from .namespace_design_reply import reply_facts
            try:
                design = reply_facts(preview)
            except Exception:  # noqa: BLE001 — one odd reply is shown as its text, and never hides the rest
                design = None
            if design:
                title, preview = "Reply to your folder design", design["sentence"]
                extra = {"design": design}
            status = p.get("status")
            when = meta.get("responded_at")
        elif kind == "relay":
            title = f"A request routed to you: {p.get('kind') or 'request'}"
            preview = f"{p.get('target') or ''} — from {p.get('requester') or meta.get('requester') or '?'}"
            status = p.get("status")
            when = meta.get("relayed_at")
        elif kind == "discovery":
            shared = p.get("shared") or []
            title = f"What you may join — {p.get('scope') or 'discovery'} ({len(shared)})"
            preview = ", ".join(str(s.get("display") or s.get("project_id") or s.get("book_uuid") or s.get("apex") or "")
                                for s in shared[:4] if isinstance(s, dict))
            status = None
            when = meta.get("shared_at")
            # A books-scope share is the ONE place an operator legitimately learns that a book belongs to
            # a project: it arrives scoped to a `project_uuid`, carrying that project's books. Kept on the
            # summary so the home page can group by project without re-walking or re-unsealing anything —
            # and so the grouping can only ever say what a human actually curated.
            extra = {"scope": p.get("scope"), "project_uuid": p.get("project_uuid"),
                     "shared_books": [s["book_uuid"] for s in shared
                                      if isinstance(s, dict) and s.get("book_uuid")],
                     # the project's own NAME travels with its uuid: a curated share carries
                     # `{project_id, project_uuid, display}`, and dropping the first two left the home page
                     # showing a raw uuid for a project the custodian had just named in plain words
                     "shared_projects": [{"project_uuid": s["project_uuid"],
                                          "project_id": s.get("project_id"),
                                          "display": s.get("display")}
                                         for s in shared
                                         if isinstance(s, dict) and s.get("project_uuid")],
                     # A DOMAINS share carries apexes, and they were being dropped here — so the one
                     # place an operator learns which apexes they may bind a host under never reached the
                     # page. A share is a flat SET of apexes by construction (`validate_shared` refuses an
                     # apex nested under another, because a listing beneath a shared parent is an
                     # enumeration oracle over other operators' deployments), so this keeps a set.
                     "shared_apexes": [s["apex"] for s in shared
                                       if isinstance(s, dict) and isinstance(s.get("apex"), str)
                                       and s["apex"]]}
        elif kind == "email":
            title = item.get("subject") or "(no subject)"
            preview = f"from {meta.get('from') or '?'} — " + str(item.get("text") or "")[:160]
            status = "quarantined" if meta.get("quarantined") else None
            when = meta.get("received_at")
        else:
            title = f"{item.get('lane')} leaf {item.get('uuid', '')[:8]}"
            preview = item.get("error") or ""
            status = None
            when = None
        return {"_v": SUMMARY_VERSION,
                "lane": item["lane"], "kind": kind, "uuid": item["uuid"], "path": item["path"],
                "kuri": item["kuri"], "request_uuid": item.get("request_uuid"), "title": title,
                "preview": preview[:200], "status": status, "at": when, "error": item.get("error"),
                **extra}

    # --------------------------------------------------------------- inbox

    def inbox(self, archive: str, force: bool = False) -> dict:
        """The inbox: the principal book's live root, whether it moved since the operator last looked,
        and every envelope with its read state. The lane walk runs only when the root moved (or on
        `force`) — the root IS the change signal; opened envelopes are cached by kuri.

        ONE lock spans the state's read-modify-write. Between loading it and writing it back this does
        seconds of network I/O (a chain read, a lane walk, an authorize+fetch+unwrap per uncached leaf),
        and a `mark_read` filed in that window was overwritten by the poll's own stale `seen` — the click
        vanished with no error. Same discipline as the staging lock."""
        pb = self.principal(archive)
        head = self.books.head(archive, pb["book"])
        root = head.get("root_kuri")
        lock = self.books._build_lock(("mailbox", archive, pb["book"]))
        with lock:
            state = self._load(archive)
            cache: dict = state.get("cache") or {}
            listing: list = state.get("listing") or []
            # a walk from before every page was read may have saved a part as the whole: it is made once more
            walked_root = state.get("walked_root") if state.get("every_page") else None
            before = (state.get("listing"), state.get("walked_root"))
        failed: list = []
        named_namespace = False
        # without the book's version there is nothing to walk, and a walk that failed in part saw a part: what was listed
        # before stands until a whole walk says otherwise
        if root and (force or root != walked_root or not listing):
            found, failed = self._walk(archive, pb["book"])
            paths = {e.get("path") for e in found}
            listing = found + [e for e in listing if e.get("path") not in paths] if failed else found
        items = []
        for e in listing:
            k = e.get("kuri")
            # a row cached under an OLDER summary shape is re-read: same bytes, better reading
            stale = cache.pop(k, None) if root and k and (cache.get(k) or {}).get("_v") != SUMMARY_VERSION else None
            if root and k and k not in cache:            # with no root the archive is not answering: nothing is opened either
                try:
                    cache[k] = self._summary(self.open_item(archive, e["lane"], k, e["path"]))
                    if cache[k].get("namespace") or cache[k].get("design"):
                        named_namespace = True
                except JoinError as err:
                    # a re-read that fails must not COST the row. The envelope was readable once and
                    # this is a relay/unwrap failure now, so the older-shape summary stays; only an
                    # envelope never read at all degrades to "unreadable".
                    cache[k] = stale or {
                        "lane": e["lane"], "kind": "unreadable", "uuid": e["uuid"], "path": e["path"],
                        "kuri": k, "title": f"{e['lane']} leaf {e['uuid'][:8]}", "preview": str(err),
                        "status": None, "at": None, "error": str(err)}
            items.append(dict(cache.get(k) or {"lane": e["lane"], "uuid": e["uuid"], "path": e["path"],
                                               "kuri": k, "title": e["uuid"], "preview": "",
                                               "kind": "unknown"}))
        # `at` is whatever the writer put on the leaf: an epoch int beside an ISO string made the
        # comparison raise, and one odd leaf took the WHOLE inbox down
        items.sort(key=lambda s: (str(s.get("at") or ""), str(s.get("path") or "")), reverse=True)
        with lock:
            state = self._load(archive)          # re-read: a mark_read may have landed during the I/O
            # and so may another reader's whole walk (the home, the inbox processor, the first steps). Nothing here says which
            # of the two looked last: what it opened is kept, and its listing and root stand. If this one saw more, the root
            # has moved since that one, and the next read walks again
            newer = {k: v for k, v in (state.get("cache") or {}).items() if isinstance(v, dict) and v.get("_v") == SUMMARY_VERSION}
            state["cache"] = {**cache, **newer}
            overtaken = (state.get("listing"), state.get("walked_root")) != before
            if not overtaken:
                state["listing"] = listing
            # remember the root ONLY for a COMPLETE walk. Stamping a truncated one hides every envelope
            # it missed until the root happens to move again, so a reply lost to a momentary index blip
            # would never reach a polling inbox.
            if root is not None and not failed and not overtaken:
                state["walked_root"], state["every_page"] = root, True
            elif failed and not overtaken:
                state["walked_root"] = None      # the listing saved above is a part: an older root must not vouch for it
            self._save(archive, state)
            seen = set(state.get("seen") or [])
        if named_namespace and self.on_namespace_reply is not None:
            try:
                self.on_namespace_reply(archive)
            except Exception:  # noqa: BLE001 — a cache hint; the inbox must not fail on it
                pass
        for s in items:
            s["read"] = _seen_key(s["lane"], s["uuid"]) in seen
        return {"principal": pb, "root": root, "seen_root": state.get("seen_root"),
                "changed": bool(root) and root != state.get("seen_root"),
                "unread": sum(1 for s in items if not s["read"]), "count": len(items), "items": items,
                "incomplete": bool(failed), "listing_errors": failed[:4],
                "head_error": head.get("error")}

    # ---------------------------------------------------------------- apply (the machine's read)

    def apply(self, archive: str, collect: Optional[Callable[[str], dict]] = None, *, told: Optional[bool] = True) -> dict:
        """READ THE MAIL AS THE ROOM, not as the operator. Correspondence is for two readers: the human,
        who marks envelopes read at their own pace (`seen`), and the room itself, which must ACT on what
        arrived — a fulfilment reply names a new project's books (the holdings group them), a curated share
        offers coordinates, a key delivery lands under `/keyring` (the room collects it). Those effects
        used to wait on the human opening the inbox, or on a page happening to re-read a cache.

        TWO CURSORS, DELIBERATELY. `applied` (envelope kuris the room has acted on) and `applied_root` (the
        principal-book root at the last apply) are kept BESIDE `seen` and never touch it: what the room has
        applied is not what the operator has read, and marking one as the other would clear a human's
        unread count for mail they never saw. Idempotent — a second call with nothing new applies nothing.

        `collect` is the key-collection seam (`BrowseService.collect_keys`): a grants leaf is not an
        envelope in any lane, but it moves the same root, so a root change is what triggers a collection.

        `told=False` is for a caller that shows nobody the answer: its `new` and `effects` are also kept, and the next caller
        that shows them (`told=True`) gets them with its own, once. `told=None` reports its own run only and leaves what is
        kept alone (the inbox processor's timer, which shows a count of its own). Of two calls at the same time, the one that
        ends first has what both found."""
        box = self.inbox(archive)
        pb = self.principal(archive)
        lock = self.books._build_lock(("mailbox", archive, pb["book"]))   # the inbox's own lock
        with lock:
            state = self._load(archive)
        applied = set(state.get("applied") or [])
        new = [s for s in box.get("items") or [] if s.get("kuri") and s["kuri"] not in applied]
        effects: list = []
        for s in new:
            kind = s.get("kind")
            if kind == "response" and s.get("scope") == "books" and s.get("shared_books"):
                pid = ((s.get("shared_projects") or [{}])[0] or {}).get("project_id") or s.get("project_uuid")
                effects.append({"kind": "project_learned", "project": pid, "books": list(s["shared_books"]),
                                "labels": s.get("book_labels") or {}, "from": s["kuri"]})
            elif kind == "response":
                effects.append({"kind": "reply", "request_uuid": s.get("request_uuid"), "from": s["kuri"]})
            elif kind == "discovery":
                effects.append({"kind": "offered", "scope": s.get("scope"), "from": s["kuri"],
                                "books": list(s.get("shared_books") or []),
                                "projects": [x.get("project_id") or x.get("project_uuid")
                                             for x in (s.get("shared_projects") or []) if isinstance(x, dict)]})
            elif kind == "relay":
                effects.append({"kind": "relayed_request", "from": s["kuri"]})
        root = box.get("root")
        root_moved = bool(root) and root != state.get("applied_root")
        collected: dict = {}
        # held keys still to be compared with the delivered ones (absent: a room that never compared any), or the time
        # to ask again for what could not be read
        due = state.get("keys_unchecked", True)
        unchecked = due if isinstance(due, bool) else not (
            isinstance(due, (int, float)) and 0 < due - time.time() <= KEYS_RETRY_SECONDS)   # further off: the clock was wrong
        if collect is not None and (root_moved or not state.get("applied_root") or unchecked):
            try:
                collected = collect(archive) or {}
            except Exception as e:  # noqa: BLE001 — a collection that fails is reported, not fatal to the apply
                collected = {"error": str(e)}
            if collected.get("collected"):
                effects.append({"kind": "keys_collected", "books": list(collected["collected"]),
                                "v1_for_born_native": list(collected.get("v1_for_born_native") or [])})
        with lock:
            state = self._load(archive)          # re-read: a mark_read may have landed meanwhile
            by_now = set(state.get("applied") or [])         # another apply may have ended meanwhile, and said these
            new = [s for s in new if s["kuri"] not in by_now]
            effects = [e for e in effects if e.get("from") not in by_now]
            state["applied"] = sorted(applied | by_now | {s["kuri"] for s in new})
            if root and not collected.get("error"):      # a collection that failed is tried again at the next apply
                state["applied_root"] = root
            if collected and not collected.get("error"):
                state["keys_unchecked"] = (True if collected.get("unchecked") else
                                           time.time() + KEYS_RETRY_SECONDS if collected.get("retry") else False)
            state["applied_at"] = _now()
            count = len(new)
            if told is not None:
                kept = state.pop("untold", None)
                kept = kept if isinstance(kept, dict) else {}
                was = kept["new"] if type(kept.get("new")) is int else 0
                every = [e for e in (kept["effects"] if isinstance(kept.get("effects"), list) else []) if isinstance(e, dict)] + effects
                if told:
                    count, effects = was + count, every
                elif was + count or every:
                    state["untold"] = {"new": was + count, "effects": every}
            self._save(archive, state)
        return {"new": count, "effects": effects, "applied": len(state["applied"]),
                "root": root, "root_moved": root_moved, "collected": collected,
                # the human's view rides along so one call serves the badge too — and is untouched by it
                "unread": box.get("unread"), "changed": box.get("changed"), "count": box.get("count")}

    def actions_for(self, archive: str, lane: str, kuri: str, path: str = "") -> dict:
        """The actions this envelope makes possible, with everything the room already knows filled in.

        The envelope is re-opened rather than trusted from the client: a caller-supplied kind could
        otherwise choose which actions are offered, and these file GOVERNANCE records."""
        item = self.open_item(archive, lane, kuri, path)
        addr = self.books.join.address(archive) or ""
        return {"kind": item.get("kind"), "request_uuid": item.get("request_uuid"),
                "address": addr,
                "actions": envelope_actions(item, my_books=self.books.books(archive), my_address=addr)}


    def mark_read(self, archive: str, uuids: list[str], lane: str = "") -> dict:
        """Mark envelopes read, under the SAME lock as `inbox` — whose long I/O would otherwise write back
        a `seen` snapshot taken before this call and silently discard it."""
        pb = self.principal(archive)
        with self.books._build_lock(("mailbox", archive, pb["book"])):
            state = self._load(archive)
            seen = set(state.get("seen") or [])
            seen.update(_seen_key(lane, u) for u in uuids if u)
            state["seen"] = sorted(seen)
            self._save(archive, state)
        return {"seen": len(seen)}

    def seen_root(self, archive: str) -> dict:
        """The operator has LOOKED at the inbox at this root — the 'changed' flag clears until it moves."""
        pb = self.principal(archive)
        root = self.books.head(archive, pb["book"]).get("root_kuri")
        with self.books._build_lock(("mailbox", archive, pb["book"])):
            state = self._load(archive)
            state["seen_root"] = root
            self._save(archive, state)
        return {"seen_root": root}
