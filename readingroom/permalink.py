"""PERMALINKS (docs/archive-name-build-plan.md, N2): the ONE place the room mints and reads them.

    http://<archive name>.local:8377/<channel>/<path in book>

The archive's name is the folder it is held under (N1: it comes from the intake link), so the host is
`permalink_host(name)`; a name that is not a slug has no permalink. The channel is its NUMBER. The path keeps its
`/` and percent-encodes the rest exactly as a `metarium://` URI does, so the two forms name the same record:

    metarium://<genesis>/<channel>/<path>   the chain-checked identity (records, graph edges, push targets)
    http://<name>.local:8377/<channel>/<path>   the permalink people print, scan and paste

`MetariumService.to_permalink` / `to_metarium` map one to the other through the archive this room holds on that
chain. A permalink carries no version pin (`#kuri`) and no label: it names the record at the path.

D2, AMENDED 2026-11-30 (docs/metarium-links-plan.md, L2): the room mints `http://<name>.local:8377/…`, on the room's
standard port, because that opens with no certificate and no port forward. When the room serves https this computer
trusts, a visit to the http form is redirected there (server.py). A permalink is DERIVED, never stored in a record:
records store metarium:// URIs (readingroom/links.py), so changing the port or scheme re-mints nothing.
An AGENT'S ROOM (docs/agent-environments.md) runs on its own port, so the port minted is the one this room serves
(`set_port`, called by create_app); the person's room serves 8377. `parse_permalink` still reads every form minted before: `https://<name>.local/…` and http with any port.
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote, unquote

from .conversation import ConversationError, _clean_path, parse_channel
from .session import permalink_host


class PermalinkError(ValueError):
    """Not a permalink, or one that cannot be minted. The message names what is wrong."""


#: the room's standard port: what a permalink names by default (D2 as amended 2026-11-30)
PORT = 8377
#: the port THIS room runs on (create_app sets it from Config.port): an agent's room (docs/agent-environments.md)
#: runs on its own port, and its permalinks must name the room that serves them
_running_port = PORT


def set_port(port: int) -> None:
    """Mint permalinks on `port` from now on (the server calls this once with the port it serves)."""
    global _running_port
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise PermalinkError(f"{port!r} is not a port")
    _running_port = port


def room_port() -> int:
    return _running_port

# scheme, host (<name>.local), optional port (http only; https permalinks minted before 2026-11-30 name none),
# then /<channel>/<path>
_URL_RE = re.compile(r"(?P<scheme>https?)://(?P<host>[a-z0-9-]{1,63})\.local(?::(?P<port>[0-9]{1,5}))?"
                     r"/(?P<channel>[^/?#]*)/(?P<path>[^?#]+)\Z")


def permalink_for(archive: str, channel: int, path: str) -> Optional[str]:
    """The permalink of the record at `path` in channel `channel` of `archive`, or None when the archive's name is
    not a slug (it has no host until it is re-joined under one). Raises PermalinkError for a bad channel or path."""
    host = permalink_host(archive)
    if host is None:
        return None
    if isinstance(channel, bool) or not isinstance(channel, int) or channel < 0:
        raise PermalinkError(f"the channel must be a whole number, not {channel!r}")
    if not _clean_path(path) or path == "/":
        raise PermalinkError(f"{path!r} is not a clean path in a book")
    return f"http://{host}:{_running_port}/{channel}/{quote(path.lstrip('/'), safe='/-._~')}"


def parse_permalink(url: str) -> dict:
    """{name, channel, path} of a permalink. Raises PermalinkError naming what is wrong."""
    m = _URL_RE.match(url) if isinstance(url, str) else None
    if not m:
        raise PermalinkError(f"{url!r} is not a permalink (http://<name>.local:{_running_port}/<channel>/<path>)")
    if m["scheme"] == "https" and m["port"]:
        raise PermalinkError(f"{url!r}: a permalink names no port")
    name = m["host"]
    if permalink_host(name) is None:
        raise PermalinkError(f"{url!r}: {name!r} cannot be an archive name")
    try:
        channel = parse_channel(m["channel"])
    except ConversationError as e:
        raise PermalinkError(str(e)) from None
    path = "/" + unquote(m["path"])
    if not _clean_path(path):
        raise PermalinkError(f"{url!r}: {path!r} is not a clean path in a book")
    return {"name": name, "channel": channel, "path": path}


def host_name(host: str) -> Optional[str]:
    """The archive name a Host header (`<name>.local[:port]`) asks for: the name, "" for a `.local` host that
    cannot be an archive name, or None when the host is not a `.local` name at all (not ours to answer)."""
    h = (host or "").strip().lower()
    if h.startswith("["):
        return None
    h = h.rsplit(":", 1)[0] if ":" in h else h
    if not h.endswith(".local"):
        return None
    name = h[: -len(".local")]
    return name if permalink_host(name) else ""


def is_permalink(url: str) -> bool:
    try:
        parse_permalink(url)
        return True
    except PermalinkError:
        return False
