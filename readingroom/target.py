"""THE TARGET CARD (docs/target-card-plan.md): where a piece of work is about to land, shown BEFORE it lands.

A save can land in a look-alike book (`family-photos`) when the person meant the archive called `family`: two
names alike, and nothing on screen said which chain the work was going to. So whenever the room, or an
agent driving it, settles on a chain and a channel, it shows this card and waits for the person's yes in chat.

The card says, in names rather than addresses: the archive and its chain (permalink host, genesis shortened), who
acts (the actant's display name, else the identity's label — never an ss58 as the name), the project, the data book
(channel, short uuid, label), whether the project has a code book (its channel), and the folder the work lands in
(its permalink and metarium:// link). It warns when the book or project is NAMED LIKE ANOTHER ARCHIVE this room
holds — exactly the mistake it exists to catch.

It names the NAMESPACE the book sits in (NS4): from a record the room holds (an ask or a reply named it, or the
whoami names its project's), else from the chain's parent pointers through the namespace tree. The namespace is
SHOWN and is NOT in the fingerprint (Q-A4, 2026-12-05): moving a book to another namespace does not change
what a yes was given to, and putting it in would change every fingerprint already confirmed.

Its FINGERPRINT is 8 hex characters over (genesis, channel, book, acting identity): the "where" a wrong-archive
mistake changes. A write that carries `X-Mnem-Target: <fingerprint>` is refused when it resolves elsewhere
(`target_api.py`), so a confirmed card is checked by code, not only by an agent's discipline. The folder is shown
and confirmed by sight; it is not in the fingerprint, because one push spans every folder of its batch.

Nothing here writes. Unknown facts are None and say so; nothing is guessed.
"""
from __future__ import annotations

import hashlib
import io
import re
from html import escape
from typing import Optional

from .books import BookService
from .conversation import ConversationError, format_uri
from .permalink import PermalinkError, permalink_for
from .session import JoinError, permalink_host

ACTION_MAX = 120
_MIN_LOOKALIKE = 4          # a 3-letter archive name inside a label is noise, not a warning


def short(value: Optional[str], head: int = 6, tail: int = 4) -> Optional[str]:
    """`0x1234ab…cdef` — enough to tell two apart at a glance, never mistaken for the whole."""
    if not isinstance(value, str) or not value:
        return None
    return value if len(value) <= head + tail + 1 else f"{value[:head]}…{value[-tail:]}"


def fingerprint(genesis: Optional[str], channel, book: str, identity: Optional[str]) -> str:
    raw = "\n".join(str(x if x is not None else "") for x in (genesis, channel, book, identity))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def _clean_action(action: Optional[str]) -> Optional[str]:
    if not action:
        return None
    a = " ".join(str(action).split())          # one line: no newline can forge a second row in chat
    return a[:ACTION_MAX] or None


def _clean_folder(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    p = "/" + str(path).strip().strip("/")
    if p == "/":
        return "/"
    if any(seg in ("", ".", "..") for seg in p[1:].split("/")) or "\n" in p:
        raise JoinError(f"{path!r} is not a clean folder in a book")
    return p


class TargetService:
    def __init__(self, books: BookService, namespaces=None):
        self.books = books
        # the namespace tree (readingroom.namespaces.NamespaceService) — the chain's placement of a book whose
        # namespace no record names; None leaves the card to what the records say
        self.namespaces = namespaces

    def _namespace(self, archive: str, book_ident: dict, channel) -> Optional[dict]:
        """`{path, via}` — the namespace the card shows, or None when nothing says. A record first; else the
        chain's placement (a namespace channel no record names shows as `(ch<N>)`, which is the truth)."""
        if book_ident.get("namespace"):
            return {"path": book_ident["namespace"], "via": "a record"}
        if self.namespaces is None:
            return None
        try:
            found = self.namespaces.namespace_of(archive, channel)
        except Exception:  # noqa: BLE001 — the row is information; a read that fails says "not known"
            return None
        if not found:
            return None
        return {"path": found["path"], "via": "the chain" if found.get("source") == "chain" else "a record"}

    # ------------------------------------------------------------------ who acts
    def _actor(self, archive: str) -> dict:
        join = self.books.join
        ident = join.active_identity(archive)
        st = join.state(archive)
        address = st.get("address")
        display = None
        try:
            from .actant import ActantCache
            summary = (ActantCache(self.books).cached(archive) or {}).get("summary")
            # a cache whose record names another address is not this identity's (the switcher's same rule)
            if isinstance(summary, dict) and address and summary.get("address") == address:
                display = summary.get("display_name") or None
        except Exception:  # noqa: BLE001 — the name is a courtesy; the label below always exists
            display = None
        label = ident.split("--")[0] if ident else None
        return {"name": display or label or "no active identity", "identity": ident, "label": label,
                "address_short": short(address, 6, 4)}

    # ------------------------------------------------------------------ the card
    def card(self, archive: str, book: str, path: Optional[str] = None, action: Optional[str] = None) -> dict:
        archives = {a["name"]: a for a in self.books.archives()}
        if archive not in archives:
            raise JoinError(f"{archive!r}: this room holds no archive by that name")
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        rows = {b["uuid"]: b for b in self.books.books(archive)}
        row = rows.get(book)
        if row is None:
            raise JoinError(f"{archive}: no book {book!r} is offered here (see /api/archives/{archive}/holdings)")
        channel = row.get("channel")
        ident = self.books.book_identity(archive, book)
        project_id = ident.get("project_id")

        namespace = self._namespace(archive, ident, channel)
        code_book = None
        if project_id:
            try:
                h = self.books.holdings(archive)
            except Exception:  # noqa: BLE001 — "not known" is an honest answer; a 500 is not
                h = {}
            for g in h.get("projects") or []:
                if g.get("project_id") != project_id:
                    continue
                for b in g.get("books") or []:
                    if b.get("kind") == "code book" and b.get("uuid") != book:
                        code_book = {"channel": b.get("channel"), "uuid_short": (b.get("uuid") or "")[:8],
                                     "label": b.get("label")}
        if code_book is None and namespace and self.namespaces is not None:
            # NO PROJECT CODE BOOK: the namespace's repo, when the namespace holds exactly ONE this room can see —
            # two would be a guess, and the card never guesses
            try:
                ns = self.namespaces.get(archive, namespace["path"])
            except Exception:  # noqa: BLE001 — not found / not read: "no code book known" is honest
                ns = {}
            repos = [b for b in ns.get("repos") or [] if b.get("uuid") != book]
            if len(repos) == 1:
                code_book = {"channel": repos[0].get("channel"), "uuid_short": (repos[0].get("uuid") or "")[:8],
                             "label": repos[0].get("label"), "via": "the namespace"}

        folder = _clean_folder(path)
        permalink = uri = None
        if folder and folder != "/" and isinstance(channel, int):
            try:
                permalink = permalink_for(archive, channel, folder)
            except PermalinkError:
                permalink = None
            if genesis:
                try:
                    uri = format_uri(genesis, channel, folder)
                except ConversationError:
                    uri = None

        actor = self._actor(archive)
        label = row.get("label")
        warnings = self._lookalikes(archive, archives, label, project_id)
        if not row.get("has_key"):
            warnings.append("this room holds no key for this book: it can be named, not read or written")
        if actor["identity"] is None:
            warnings.append("no identity is active on this archive: choose one before acting")

        return {
            "archive": {"name": archive, "permalink_host": permalink_host(archive),
                        "genesis": genesis, "genesis_short": short(genesis, 6, 4)},
            "identity": actor,
            "namespace": namespace,
            "project": ({"project_id": project_id, "project_uuid_short": (ident.get("project_uuid") or "")[:8] or None,
                         "roles": ident.get("roles") or []} if project_id else None),
            "data_book": {"uuid": book, "uuid_short": book[:8], "channel": channel, "label": label,
                          "kind": row.get("kind")},
            "code_book": code_book,
            "folder": ({"path": folder, "permalink": permalink, "uri": uri} if folder else None),
            "action": _clean_action(action),
            "warnings": warnings,
            "fingerprint": fingerprint(genesis, channel, book, actor["identity"]),
        }

    def check(self, archive: str, book: str, claimed: str) -> Optional[str]:
        """None when `claimed` is this (archive, book)'s fingerprint as it resolves NOW, else why not."""
        claimed = (claimed or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", claimed):
            return f"X-Mnem-Target {claimed!r} is not a target-card fingerprint (8 hex characters)"
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        if row is None:
            return f"the confirmed target does not match: {archive} offers no book {book!r}"
        now = fingerprint(genesis, row.get("channel"), book, self.books.join.active_identity(archive))
        if now != claimed:
            return (f"the confirmed target ({claimed}) is not where this write goes ({now}: {archive} · "
                    f"ch{row.get('channel')} · {book[:8]} · as {self.books.join.active_identity(archive)}) — "
                    f"nothing was done; show the person the card for this target and ask again")
        return None

    @staticmethod
    def _lookalikes(archive: str, archives: dict, label: Optional[str], project_id: Optional[str]) -> list:
        out = []
        hay = {"book label": (label or "").lower(), "project": (project_id or "").lower()}
        for other in archives:
            if other == archive or len(other) < _MIN_LOOKALIKE:
                continue
            for what, text in hay.items():
                # a whole word of the label (`family-photos` names `family`; `familyalbum`
                # does not)
                if re.search(rf"(?<![a-z0-9]){re.escape(other.lower())}(?![a-z0-9])", text):
                    out.append(f"the {what} names another archive you hold, {other!r} — this is {archive!r}; "
                               f"ask which one they mean")
        return out


# ---------------------------------------------------------------------- renders
def _rows(c: dict) -> list:
    a, i, p, d, cb, f = c["archive"], c["identity"], c["project"], c["data_book"], c["code_book"], c["folder"]
    ns = c.get("namespace")
    chain = " · ".join(x for x in (a.get("permalink_host"), a.get("genesis_short")) if x) or "chain not known"
    rows = [("Archive", a["name"]), ("Chain", chain),
            ("Acting as", i["name"] + (f" ({i['address_short']})" if i.get("address_short") else "")),
            ("Namespace", (ns["path"] + (" (from the chain)" if ns.get("via") == "the chain" else ""))
             if ns else "not known"),
            ("Project", (f"{p['project_id']}" + (f" · {p['project_uuid_short']}" if p.get("project_uuid_short") else "")
                         + (f" · {', '.join(p['roles'])}" if p.get("roles") else "")) if p
             else "none (a book in its namespace)" if ns else "not recorded"),
            ("Data book", f"ch{d['channel']} · {d['uuid_short']} · {d.get('label') or 'no label'}"),
            ("Code book", f"ch{cb['channel']} · {cb['uuid_short']}" if cb else "no code book known")]
    if f:
        rows.append(("Folder", f["path"]))
        if f.get("permalink"):
            rows.append(("Permalink", f["permalink"]))
    if c.get("action"):
        rows.append(("Action", c["action"]))
    rows.append(("Fingerprint", c["fingerprint"]))
    return rows


def _md_cell(s: str) -> str:
    return str(s).replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")


def markdown(c: dict) -> str:
    lines = [f"**Target — {_md_cell(c['archive']['name'])}** (confirm before I act)", "", "| | |", "|---|---|"]
    lines += [f"| {k} | {_md_cell(v)} |" for k, v in _rows(c)]
    for w in c["warnings"]:
        lines += ["", f"⚠️ {_md_cell(w)}"]
    lines += ["", f"Reply **yes** to act on `{c['fingerprint']}`, or name the archive and book you meant."]
    return "\n".join(lines)


W, PAD, ROW, LABEL_W = 720, 24, 30, 130


def _warn_lines(c: dict) -> list:
    """Warnings wrapped to the card's width — a warning cut short is the one line that must be read whole."""
    import textwrap
    out = []
    for w in c["warnings"]:
        out += [("⚠ " if i == 0 else "  ") + line for i, line in enumerate(textwrap.wrap(w, 84))]
    return out


def svg(c: dict) -> str:
    rows = _rows(c)
    warn = _warn_lines(c)
    h = PAD * 2 + 44 + ROW * len(rows) + (22 * len(warn) + 12 if warn else 0)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{h}" viewBox="0 0 {W} {h}" '
           f'font-family="ui-monospace, Menlo, monospace" font-size="15">',
           f'<rect width="{W}" height="{h}" rx="14" fill="#fbfaf7" stroke="#1f2a37" stroke-width="2"/>',
           f'<text x="{PAD}" y="{PAD + 20}" font-size="20" font-weight="700" fill="#1f2a37">'
           f'Target · {escape(c["archive"]["name"])}</text>',
           f'<text x="{W - PAD}" y="{PAD + 20}" text-anchor="end" fill="#8a5a00" font-weight="700">'
           f'{escape(c["fingerprint"])}</text>']
    y = PAD + 44
    for k, v in rows:
        y += ROW
        v = str(v)
        v = v if len(v) <= 68 else v[:67] + "…"
        out.append(f'<text x="{PAD}" y="{y}" fill="#6b7280">{escape(k)}</text>'
                   f'<text x="{PAD + LABEL_W}" y="{y}" fill="#111827">{escape(v)}</text>')
    if warn:
        y += 12
        for w in warn:
            y += 22
            out.append(f'<text x="{PAD}" y="{y}" fill="#b42318" font-size="13" xml:space="preserve">{escape(w)}</text>')
    out.append("</svg>")
    return "".join(out)


def png(c: dict) -> bytes:
    """The same card as a PNG, which Claude can open as an image in chat. Needs Pillow (present through the
    archivist; the room declares it as an optional extra) — ImportError says so to the route."""
    from PIL import Image, ImageDraw, ImageFont
    rows = _rows(c)
    warn = _warn_lines(c)
    h = PAD * 2 + 44 + ROW * len(rows) + (22 * len(warn) + 12 if warn else 0)
    scale = 2
    img = Image.new("RGB", (W * scale, h * scale), "#fbfaf7")
    d = ImageDraw.Draw(img)

    def font(size):
        for name in ("Menlo.ttc", "DejaVuSansMono.ttf", "Consolas.ttf", "Courier New.ttf"):
            try:
                return ImageFont.truetype(name, size * scale)
            except OSError:
                continue
        return ImageFont.load_default(size * scale)

    f15, f20, f13 = font(15), font(20), font(13)
    d.rounded_rectangle([1, 1, W * scale - 2, h * scale - 2], radius=14 * scale, outline="#1f2a37", width=2 * scale)
    d.text((PAD * scale, (PAD + 4) * scale), f"Target · {c['archive']['name']}", fill="#1f2a37", font=f20)
    d.text(((W - PAD) * scale, (PAD + 4) * scale), c["fingerprint"], fill="#8a5a00", font=f15, anchor="ra")
    y = PAD + 44
    for k, v in rows:
        y += ROW
        v = str(v)
        v = v if len(v) <= 68 else v[:67] + "…"
        d.text((PAD * scale, (y - 15) * scale), k, fill="#6b7280", font=f15)
        d.text(((PAD + LABEL_W) * scale, (y - 15) * scale), v, fill="#111827", font=f15)
    if warn:
        y += 12
        for w in warn:
            y += 22
            d.text((PAD * scale, (y - 13) * scale), w.replace("⚠", "!"), fill="#b42318", font=f13)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
