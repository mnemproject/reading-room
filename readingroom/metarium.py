"""`metarium://` resolution: the Reading Room is the default place a metarium URI opens.

    metarium://<genesis>/<channel>/<path>[?l=<label>][#<kuri>]

names a yObj by chain coordinates: which chain (its genesis hash), which channel (the book's on-chain unit), and
the lookup path in that book, optionally pinned to one version (kuri) and carrying a readable label. A browser
extension maps a genesis to the room that serves it (`GET /metarium/hello` says which chains this room holds),
and rewrites the URI to `http://127.0.0.1:<port>/metarium/<genesis>/<channel>/<path>?kuri=…`.

The room resolves genesis → the archive whose join response names that genesis, and channel → the book on that
channel in the identity's keyring. It then reads the record the way browse does. What it cannot open, it says
honestly: a chain this room does not hold, or a book it holds no key for. In those cases the label from the URI
is still shown, as a reference you cannot follow.

Hard-drive yObjs: a tapped disk holds the same chain coordinates, so the URI is the same. Reading straight off
a mounted tap disk is a later source for `resolve`, and is not wired here yet.
"""
from __future__ import annotations

import io
from typing import Optional

from .conversation import ConversationError, format_uri, parse_uri
from .permalink import PermalinkError, parse_permalink, permalink_for
from .session import JoinError


def browse_href(archive: str, book: str, path: str) -> str:
    """The room's browse page opened AT what a link names: a folder opens as that folder; a record (a path
    ending in `.yobj`) opens its folder with the record selected. The book's root is the plain book link."""
    from urllib.parse import quote

    base = f"/browse/{quote(archive, safe='')}/{quote(book, safe='')}"
    p = "/" + (path or "").strip("/")
    if p == "/":
        return base
    if p.endswith(".yobj"):
        parent = p.rsplit("/", 1)[0] or "/"
        folder = parent if parent == "/" else parent + "/"
        return f"{base}?folder={quote(folder, safe='/')}&select={quote(p, safe='/')}"
    return f"{base}?folder={quote(p + '/', safe='/')}"


class MetariumService:
    def __init__(self, books, browse):
        self.books = books
        self.browse = browse

    def chains(self) -> list:
        """Each archive this room holds that names a chain: {genesis, archive, channels}. The channels are
        the ones the active identity holds keys for. No keys, no book uuids. This is what an extension
        needs to send a URI here, and nothing more."""
        out = []
        for a in self.books.archives():
            g = (a.get("endpoints") or {}).get("genesis")
            if not g or not a.get("identity"):
                continue
            try:
                chans = sorted({int(b["channel"]) for b in self.books.books(a["name"])
                                if b.get("channel") is not None and b.get("has_key")})
            except (JoinError, ValueError, OSError):
                chans = []
            out.append({"genesis": g, "archive": a["name"], "channels": chans})
        return out

    def locate(self, genesis: str, channel: int) -> dict:
        """genesis + channel → {archive, book}, trying EVERY archive on that chain. Raises JoinError naming what
        this room does not hold."""
        on_chain = [c for c in self.chains() if c["genesis"] == genesis]
        if not on_chain:
            raise JoinError(f"this room holds no archive on chain {genesis[:10]}…")
        keyless = None
        for c in on_chain:
            for b in self.books.books(c["archive"]):
                if b.get("channel") is not None and int(b["channel"]) == int(channel):
                    if b.get("has_key"):
                        return {"archive": c["archive"], "book": b["uuid"], "label": b.get("label")}
                    keyless = c["archive"]
        if keyless:
            raise JoinError(f"channel {channel} on {keyless} is a book this identity holds no key for")
        raise JoinError(f"this room holds no book on channel {channel} of that chain")

    def resolve(self, genesis: str, channel: int, path: str, kuri: Optional[str] = None,
                label: Optional[str] = None) -> dict:
        """The record a URI names, or an honest refusal that still carries the label. Never raises for a
        reference the room cannot follow: that is a normal answer, not an error.

        A pinned `kuri` must be the leaf AT `path`: a store read by address alone would show any blob in the
        book under any path and label someone printed. Older versions are not matched against the path's
        history yet, so a pin to anything but the current leaf is refused, saying so."""
        from .session import _call
        uri = format_uri(genesis, channel, path, kuri=kuri, label=label)
        out = {"uri": uri, "genesis": genesis, "channel": channel, "path": path, "kuri": kuri, "label": label}
        try:
            where = self.locate(genesis, channel)
        except JoinError as e:
            return {**out, "found": False, "why": str(e), "permalink": self.to_permalink(genesis, channel, path)}
        out.update(archive=where["archive"], book=where["book"], book_label=where.get("label"),
                   permalink=_permalink_or_none(where["archive"], channel, path))
        try:
            if kuri:
                kl, _ = self.books.worktree(where["archive"], where["book"])
                # a FOLDER is no leaf: its version is its list yObj's kuri (what a graph edge to a folder pins)
                current = _call(kl.leaf_kuri_at, path) or _call(_node_kuri_at, kl, path)
                if current != kuri:
                    return {**out, "found": False,
                            "why": ("that version (kuri) is not the record at this path now, and this room "
                                    "cannot yet confirm that an older version was ever at this path"
                                    if current else "nothing is at this path in the book")}
            rec = self.browse.read_record(where["archive"], where["book"], path, kuri)
        except JoinError as e:
            return {**out, "found": False, "why": str(e)}
        edges = []
        for e in rec.get("graph") or [] if isinstance(rec, dict) else []:
            edges.append({**e, "href": self.href_for(e.get("yobj"), genesis=genesis, channel=channel)})
        return {**out, "found": True, "record": rec, "edges": edges,
                "label": (rec.get("label") if isinstance(rec, dict) else None) or label,
                "browse": browse_href(where["archive"], where["book"], path)}

    def link_for(self, archive: str, book: str, path: str) -> dict:
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        if not genesis or not row or row.get("channel") is None:
            raise JoinError("this book has no chain coordinates in the room yet (genesis or channel unknown)")
        uri = format_uri(genesis, int(row["channel"]), path)
        return {"uri": uri, "href": local_path(genesis, int(row["channel"]), path),
                "permalink": _permalink_or_none(archive, int(row["channel"]), path)}

    # -- metarium:// <-> https://<name>.local (readingroom/permalink.py)
    def archive_on(self, genesis: str, channel: int) -> Optional[str]:
        """The archive this room holds that a permalink for (genesis, channel) is named by: the one holding that
        channel's book, else the only archive on that chain. None when the room holds no archive there, or more
        than one and none holds the channel (no guessing between two names)."""
        try:
            return self.locate(genesis, channel)["archive"]
        except JoinError:
            pass
        on_chain = [a["name"] for a in self.books.archives()
                    if (a.get("endpoints") or {}).get("genesis") == genesis]
        return on_chain[0] if len(on_chain) == 1 else None

    def to_permalink(self, genesis: str, channel: int, path: str) -> Optional[str]:
        """The permalink naming the same record as metarium://<genesis>/<channel>/<path>, or None when this room
        holds no archive on that chain or the archive's name has no permalink host."""
        archive = self.archive_on(genesis, channel)
        return _permalink_or_none(archive, channel, path) if archive else None

    def to_metarium(self, url: str) -> str:
        """The metarium:// URI naming the same record as a permalink. Raises PermalinkError when the URL is not
        a permalink, and JoinError when this room holds no archive by that name (or it names no chain)."""
        p = parse_permalink(url)
        genesis = (self.books.join.join_response(p["name"]) or {}).get("genesis")
        if not genesis:
            raise JoinError(f"this room holds no archive called {p['name']!r} (or it names no chain yet)")
        return format_uri(genesis, p["channel"], p["path"])

    @staticmethod
    def href_for(target: Optional[str], *, genesis: str, channel: int) -> Optional[str]:
        """Where an edge target opens from a resolver page: a metarium URI and a same-book path open here; an
        https URL opens as itself; anything else is a reference without a link."""
        if not isinstance(target, str):
            return None
        if target.startswith("metarium://"):
            try:
                p = parse_uri(target)
            except ConversationError:
                return None
            return local_path(p["genesis"], p["channel"], p["path"], p.get("kuri"))
        if target.startswith("https://") and not any(ord(c) < 33 for c in target):
            return target
        if target.startswith("/"):
            from .conversation import _clean_path
            return local_path(genesis, channel, target) if _clean_path(target) else None
        return None


def _node_kuri_at(kl, path: str) -> str:
    """The anchored kuri of whatever is at `path` (a folder's list yObj included), or "" when nothing is."""
    from content import navigate
    from content.navigate import NotInTree
    from content.store import ContentError
    try:
        root = kl._origin_root()
        return navigate.resolve(kl._proxy_store(), root, path) if root else ""
    except (NotInTree, ContentError):
        return ""


def _permalink_or_none(archive: str, channel: int, path: str) -> Optional[str]:
    try:
        return permalink_for(archive, channel, path)
    except PermalinkError:
        return None


def local_path(genesis: str, channel: int, path: str, kuri: Optional[str] = None) -> str:
    from urllib.parse import quote
    out = f"/metarium/{genesis}/{int(channel)}/{quote(path.lstrip('/'), safe='/-._~')}"
    return out + (f"?kuri={quote(kuri, safe='')}" if kuri else "")


def qr_svg(uri: str) -> bytes:
    """A printable QR of `uri` as SVG (no Pillow needed). Error correction M: survives a creased print."""
    try:
        import qrcode
        import qrcode.exceptions
        import qrcode.image.svg
    except ImportError as e:  # pragma: no cover - the archivist's runtime deps carry it
        raise JoinError("QR rendering needs the `qrcode` package (pip install qrcode)") from e
    q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4,
                      image_factory=qrcode.image.svg.SvgPathImage)
    q.add_data(uri)
    try:
        q.make(fit=True)
    except qrcode.exceptions.DataOverflowError:
        raise JoinError("that link is too long for a QR code") from None
    buf = io.BytesIO()
    q.make_image().save(buf)
    return buf.getvalue()
