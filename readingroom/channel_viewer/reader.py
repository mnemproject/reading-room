"""The narrow interface the channel viewer reads ONE channel through, and the index-backed reader that meets it.

A `ChannelReader` answers four questions about one book, and nothing else:

    list_folder(folder, cursor, limit) -> {"entries": [{path, kuri, is_folder, ytype, size}], "next_cursor"}
    resolve(path)                      -> the leaf kuri at `path`, or None
    read_leaf(kuri)                    -> the readable bytes behind a leaf kuri (a record's JSON, a file's bytes)
    read_media(kuri)                   -> the blob a record's `source.ypath` names in this book (bytes or ChunkedMedia)

It has no way to name another book, and no write. Listings and path lookups are the INDEX PROJECTION's
(`GET /books/{b}/list`, keyset-paged, and `POST /books/{b}/resolve`, one keyed read per path), never a walk of
the book's tree, so a viewer's cost per request is O(page), not O(book). How a leaf's bytes are unsealed is the
host's business: the room unseals with the book key it holds; on mnembyte the drive reads and decrypts for the
viewer (§6b). `ObjectSource` is that seam.
"""
from __future__ import annotations

from typing import Callable, Optional, Protocol, Union, runtime_checkable

import httpx

from .media import ChunkedMedia

#: The most entries one page may ask the index for (the index caps again on its side).
MAX_PAGE = 500


class ReaderError(Exception):
    """The reader could not answer (the index refused or was unreachable, a blob would not open)."""


class NotFound(ReaderError):
    """Nothing at that path in this channel."""


@runtime_checkable
class ChannelReader(Protocol):
    book: str
    genesis: Optional[str]
    channel: Optional[int]
    label: str

    def list_folder(self, folder: str, cursor: Optional[str], limit: int) -> dict: ...

    def resolve(self, path: str) -> Optional[str]: ...

    def read_leaf(self, kuri: str) -> bytes: ...

    def read_media(self, kuri: str) -> Union[bytes, ChunkedMedia]: ...


class ObjectSource(Protocol):
    """How a host opens a leaf of this ONE book by its kuri."""

    def leaf_bytes(self, kuri: str) -> bytes: ...

    def media_bytes(self, kuri: str) -> Union[bytes, ChunkedMedia]: ...


def _json_of(r, what: str) -> dict:
    code = getattr(r, "status_code", None)
    if code == 404:
        raise NotFound(f"the index holds no {what}")
    if code != 200:
        text = (getattr(r, "text", "") or "")[:200]
        raise ReaderError(f"the index refused the {what} ({code}): {text}")
    try:
        body = r.json()
    except ValueError as e:
        raise ReaderError(f"the index answered the {what} with something that is not JSON") from e
    if not isinstance(body, dict):
        raise ReaderError(f"the index answered the {what} with something that is not an object")
    return body


class IndexChannelReader:
    """A `ChannelReader` over the index's listing and resolve routes for ONE book, and an `ObjectSource` for its
    bytes. The transports are callables so a host brings its own (the room signs listings with the acting
    identity; a hosted viewer talks to the tenant's index): `list_page(params)` GETs `/books/<book>/list` and
    `resolve_paths(paths)` POSTs `/books/<book>/resolve`, each returning an httpx-like response."""

    def __init__(self, book: str, *, list_page: Callable[[dict], object],
                 resolve_paths: Callable[[list], object], objects: ObjectSource,
                 genesis: Optional[str] = None, channel: Optional[int] = None, label: str = ""):
        self.book, self.genesis, self.channel = book, genesis, channel
        self.label = label or book
        self._list_page, self._resolve_paths, self._objects = list_page, resolve_paths, objects

    @classmethod
    def over_http(cls, client, book: str, objects: ObjectSource, **kw) -> "IndexChannelReader":
        """Over an `httpx.Client` whose base URL is the index (the hosted viewer's shape)."""
        return cls(book, list_page=lambda p: client.get(f"/books/{book}/list", params=p),
                   resolve_paths=lambda ps: client.post(f"/books/{book}/resolve", json={"paths": list(ps)}),
                   objects=objects, **kw)

    def list_folder(self, folder: str, cursor: Optional[str], limit: int) -> dict:
        params = {"folder": folder or "/", "limit": max(1, min(int(limit), MAX_PAGE))}
        if cursor:
            params["cursor"] = cursor
        try:
            r = self._list_page(params)
        except (OSError, httpx.HTTPError) as e:
            raise ReaderError(f"index unreachable: {type(e).__name__}") from e
        body = _json_of(r, "listing")
        return {"entries": list(body.get("entries") or []), "next_cursor": body.get("next_cursor")}

    def resolve(self, path: str) -> Optional[str]:
        try:
            r = self._resolve_paths([path])
        except (OSError, httpx.HTTPError) as e:
            raise ReaderError(f"index unreachable: {type(e).__name__}") from e
        kuri = (_json_of(r, "path lookup").get("kuris") or {}).get(path)
        return kuri if isinstance(kuri, str) and kuri.startswith("blake3://") else None

    def read_leaf(self, kuri: str) -> bytes:
        return self._objects.leaf_bytes(kuri)

    def read_media(self, kuri: str) -> Union[bytes, ChunkedMedia]:
        return self._objects.media_bytes(kuri)
