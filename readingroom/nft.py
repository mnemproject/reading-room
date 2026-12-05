"""Keep an NFT: its metadata JSON and every file that metadata references, CID-verified where IPFS.

A bookmark of an NFT is kept the way a video is kept: the bytes, not a link. This module resolves the
token's metadata URI (an EVM `tokenURI` / `uri` by `eth_call`, a Metarium `pallet-nfts` item read with
substrateinterface, or a URI given directly), fetches the metadata, then fetches every file it names
(`image`, `animation_url`, `properties.files[]`, any nested `ipfs://` / `ar://` …) into the bookmark
folder's `content/nft/`. For each `ipfs://` URI the CID is re-derived from the kept bytes with kubo and
recorded `verified` only on an exact match; every kept file also gets its CIDv1 under the project
profile for `content[].cid`.

The result is `content/nft/archive.json`:

    {"where_nft": {...},                       # the bookmark's `where.nft`
     "content": [{role, path, media_type, size, cid}],   # roles nft_metadata / nft_media
     "external_url": "…" | null,              # recorded, never fetched
     "fetched": [...], "errors": [...]}

Paths are relative to the bookmark folder and always under `content/`. Errors are recorded, never
swallowed; `archive_nft` returns `ok: False` when the metadata itself could not be fetched or parsed.

Fetching is guarded: only http(s) after resolution, every hop's host resolved and refused when it is
loopback / private / link-local / reserved (SSRF), redirects limited, per-file byte cap streamed to disk,
a cap on the number of files. Each hop connects to an address the guard already vetted (the URL is
rewritten to the IP; the name rides in `Host` and, for https, in SNI so the certificate is still checked
against it), trying the next vetted address when one refuses the connection, so a second DNS answer
can never rebind a fetch elsewhere.

These fetches IGNORE the proxy environment (`HTTP(S)_PROXY`, `ALL_PROXY`, `NO_PROXY`, netrc:
`trust_env=False`). Through a proxy the connection would be a CONNECT tunnel to the vetted IP and TLS
would be verified against that IP, not the name, so https would fail; and a proxy would resolve the
name again, undoing the pinning. A machine that can reach the internet only through a proxy cannot
archive NFT media with this module. (The JSON-RPC call to the RPC URL the person gives does honour the
proxy environment: it is their endpoint, not a URL taken from metadata.)

The two network edges (`_transport` for HTTP, `_rpc_post` for JSON-RPC) are module functions so tests
can replace them with recorded fixtures.
"""
from __future__ import annotations

import base64
import contextlib
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.parse
from typing import Any, Iterable, Iterator

# ipfs.io / dweb.link answer non-browser clients with 403/429 since their move to a service-worker
# gateway (seen 2026-11-10), so a path gateway that still serves bytes is tried after them.
DEFAULT_GATEWAYS = ("https://ipfs.io/ipfs/", "https://dweb.link/ipfs/", "https://gateway.pinata.cloud/ipfs/")
ARWEAVE_GATEWAY = "https://arweave.net/"
DEFAULT_MAX_BYTES = 2 * 1024 ** 3
DEFAULT_MAX_FILES = 64
DEFAULT_TIMEOUT = 60.0
MAX_REDIRECTS = 5
METADATA_MAX_BYTES = 64 * 1024 ** 2
MAX_REFS = 1024          # URIs collected from one metadata document; more is refused as runaway
MAX_DEPTH = 64           # nesting walked inside the metadata; deeper is refused
MAX_GATEWAY_TRIES = 3    # URLs tried per URI (gateways), so a dead ref costs a bounded number of hits

NFT_DIR = "content/nft"
METADATA_NAME = "metadata.json"
ARCHIVE_NAME = "archive.json"
RESERVED_NAMES = {METADATA_NAME, ARCHIVE_NAME}

SELECTOR_ERC721_TOKEN_URI = "0xc87b56dd"
SELECTOR_ERC1155_URI = "0x0e89341c"

# the project's CID profile for content[].cid
PROFILE_ARGS = ("--cid-version=1", "--raw-leaves", "--chunker=size-262144")

# fields read first, in this order; then every other nested ipfs:// / ar:// string
KNOWN_FIELDS = ("image", "image_url", "image_data", "animation_url", "audio", "video")

_EXT_OVERRIDES = {
    "image/svg+xml": ".svg", "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "video/mp4": ".mp4", "video/webm": ".webm", "audio/mpeg": ".mp3",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg", "model/gltf-binary": ".glb",
    "model/gltf+json": ".gltf", "text/html": ".html", "application/json": ".json",
    "text/plain": ".txt", "application/pdf": ".pdf",
}


class NftError(Exception):
    """A step that could not be done (bad URI, refused host, limit hit, RPC failure)."""


# --------------------------------------------------------------------------------------------- ABI


def abi_encode_uint256(n: int) -> str:
    if n < 0 or n >= 1 << 256:
        raise NftError(f"token id out of uint256 range: {n}")
    return format(n, "064x")


def abi_decode_string(data: str | bytes) -> str:
    """Decode an ABI-encoded `string` return value (offset, length, bytes)."""
    if isinstance(data, str):
        h = data[2:] if data.startswith(("0x", "0X")) else data
        try:
            raw = bytes.fromhex(h)
        except ValueError as e:
            raise NftError(f"return data is not hex: {e}") from None
    else:
        raw = bytes(data)
    if len(raw) < 64:
        raise NftError(f"return data too short for an ABI string ({len(raw)} bytes)")
    offset = int.from_bytes(raw[0:32], "big")
    if offset + 32 > len(raw):
        raise NftError("ABI string offset points past the return data")
    length = int.from_bytes(raw[offset:offset + 32], "big")
    start = offset + 32
    if start + length > len(raw):
        raise NftError("ABI string length runs past the return data")
    return raw[start:start + length].decode("utf-8", errors="replace")


def parse_token_id(token_id: str | int) -> int:
    if isinstance(token_id, int):
        return token_id
    t = str(token_id).strip()
    try:
        return int(t, 16) if t.lower().startswith("0x") else int(t, 10)
    except ValueError:
        raise NftError(f"token id is not a number: {token_id!r}") from None


def erc1155_substitute(uri: str, token_id: int) -> str:
    """ERC-1155: `{id}` becomes the token id as 64 lowercase hex chars, zero-padded, no 0x."""
    return uri.replace("{id}", format(token_id, "064x"))


# --------------------------------------------------------------------------------------------- EVM


def _rpc_post(url: str, payload: dict, timeout: float) -> dict:
    """One JSON-RPC POST. Replaced by tests."""
    import httpx

    r = httpx.post(url, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _rpc(url: str, method: str, params: list, timeout: float) -> Any:
    reply = _rpc_post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout)
    if not isinstance(reply, dict):
        raise NftError(f"{method}: RPC reply is not an object")
    if reply.get("error"):
        err = reply["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise NftError(f"{method}: {msg}")
    return reply.get("result")


def resolve_evm(rpc: str, contract: str, token_id: str | int, *, standard: str = "auto",
                timeout: float = 30.0) -> dict:
    """Read the token's metadata URI by eth_call. `standard` auto tries ERC-721 then ERC-1155.

    Returns {metadata_uri, standard, chain_id, observed_at_block, raw_uri}."""
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", contract or ""):
        raise NftError(f"not an EVM contract address: {contract!r}")
    tid = parse_token_id(token_id)
    arg = abi_encode_uint256(tid)
    chain_id = _rpc(rpc, "eth_chainId", [], timeout)
    block = _rpc(rpc, "eth_blockNumber", [], timeout)
    at = block if isinstance(block, str) and block.startswith("0x") else "latest"
    order = {"auto": ("erc721", "erc1155"), "erc721": ("erc721",), "erc1155": ("erc1155",)}
    if standard not in order:
        raise NftError(f"standard must be auto, erc721 or erc1155 for EVM: {standard!r}")
    failures = []
    for std in order[standard]:
        sel = SELECTOR_ERC721_TOKEN_URI if std == "erc721" else SELECTOR_ERC1155_URI
        try:
            ret = _rpc(rpc, "eth_call", [{"to": contract, "data": sel + arg}, at], timeout)
            if not ret or ret == "0x":
                raise NftError("empty return (no such function or token)")
            uri = abi_decode_string(ret)
            if not uri:
                raise NftError("empty URI")
        except NftError as e:
            failures.append(f"{std}: {e}")
            continue
        raw = uri
        if std == "erc1155":
            uri = erc1155_substitute(uri, tid)
        return {
            "metadata_uri": uri,
            "raw_uri": raw,
            "standard": std,
            "chain_id": str(int(chain_id, 16)) if isinstance(chain_id, str) and chain_id.startswith("0x")
            else (str(chain_id) if chain_id is not None else None),
            "observed_at_block": str(int(block, 16)) if at != "latest" else None,
        }
    raise NftError("could not read a metadata URI: " + "; ".join(failures))


# ------------------------------------------------------------------------------------ pallet-nfts


def decode_item_metadata(data: Any) -> bytes:
    """`Nfts.ItemMetadataOf(...).data` as substrateinterface hands it back -> raw bytes.

    scalecodec decodes a BoundedVec<u8> to a utf-8 string when it can and to a `0x…` hex string when
    it cannot; older versions hand back a list of ints or bytes."""
    if data is None:
        raise NftError("item has no metadata")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, list):
        return bytes(int(x) for x in data)
    if isinstance(data, str):
        if re.fullmatch(r"0x([0-9a-fA-F]{2})*", data):
            return bytes.fromhex(data[2:])
        return data.encode("utf-8")
    raise NftError(f"unrecognised metadata data: {type(data).__name__}")


def metadata_uri_from_item_bytes(raw: bytes) -> str:
    """The item's metadata bytes are either a URI or the JSON itself. Inline JSON becomes a
    `data:application/json;base64,` URI so the rest of the pipeline treats it the same way."""
    text = raw.decode("utf-8", errors="replace").strip().strip("\x00")
    if not text:
        raise NftError("item metadata is empty")
    if text.startswith(("{", "[")):
        doc = json.loads(text)  # must be JSON, or this raises
        # a Reading Room mint sets a POINTER, not the metadata: {"ipfs": …, "metarium": …} (nft_mint.pointer).
        # Follow its ipfs:// URI (anyone can read it); the metarium:// one needs a room.
        if isinstance(doc, dict) and doc and set(doc) <= {"ipfs", "metarium"} and \
                isinstance(doc.get("ipfs"), str) and doc["ipfs"].startswith("ipfs://"):
            return doc["ipfs"]
        return "data:application/json;base64," + base64.b64encode(text.encode("utf-8")).decode()
    return text


def resolve_pallet_nfts(ws: str, collection: int | str, item: int | str, *, substrate=None) -> dict:
    """Read `Nfts.ItemMetadataOf(collection, item)` at the current head.

    Returns {metadata_uri, standard, chain_id (genesis hash), observed_at_block (block hash)}."""
    if substrate is None:
        from substrateinterface import SubstrateInterface

        substrate = SubstrateInterface(url=ws)
    coll, it = int(collection), int(item)
    block_hash = substrate.get_chain_head()
    genesis = substrate.get_block_hash(0)
    result = substrate.query("Nfts", "ItemMetadataOf", [coll, it], block_hash=block_hash)
    value = getattr(result, "value", result)
    if not value:
        raise NftError(f"no metadata for item {coll}/{it}")
    data = value.get("data") if isinstance(value, dict) else value
    try:
        uri = metadata_uri_from_item_bytes(decode_item_metadata(data))
    except ValueError as e:
        raise NftError(f"item metadata is neither a URI nor JSON: {e}") from None
    return {"metadata_uri": uri, "standard": "pallet-nfts", "chain_id": genesis,
            "observed_at_block": block_hash}


# ------------------------------------------------------------------------------------------- URIs


def parse_ipfs(uri: str) -> tuple[str, str] | None:
    """`ipfs://<cid>[/path]` or `ipfs://ipfs/<cid>[/path]` -> (cid, "/path" or "")."""
    if not uri.lower().startswith("ipfs://"):
        return None
    rest = uri[len("ipfs://"):]
    if rest.startswith("ipfs/"):
        rest = rest[len("ipfs/"):]
    rest = rest.split("?", 1)[0].split("#", 1)[0]
    cid, _, path = rest.partition("/")
    if not cid:
        return None
    return cid, ("/" + path if path else "")


def fetch_urls(uri: str, gateways: Iterable[str]) -> list[str]:
    """The http(s) URLs to try for a URI, in order."""
    low = uri.lower()
    if low.startswith("ipfs://"):
        p = parse_ipfs(uri)
        if not p:
            raise NftError(f"malformed ipfs URI: {uri}")
        cid, path = p
        return [g.rstrip("/") + "/" + cid + path for g in gateways]
    if low.startswith("ar://"):
        tx = uri[len("ar://"):]
        if not tx:
            raise NftError(f"malformed ar URI: {uri}")
        return [ARWEAVE_GATEWAY + tx]
    if low.startswith(("http://", "https://")):
        return [uri]
    raise NftError(f"refused scheme: {uri.split(':', 1)[0]}")


def decode_data_uri(uri: str, max_bytes: int) -> tuple[bytes, str]:
    """data:[<mediatype>][;base64],<data> -> (bytes, media type)."""
    if not uri.lower().startswith("data:") or "," not in uri:
        raise NftError("malformed data: URI")
    head, payload = uri[5:].split(",", 1)
    parts = head.split(";")
    media = parts[0].strip().lower() or "text/plain"
    if any(p.strip().lower() == "base64" for p in parts[1:]):
        if len(payload) * 3 // 4 > max_bytes + 3:
            raise NftError(f"data: URI over the {max_bytes}-byte limit")
        try:
            raw = base64.b64decode(urllib.parse.unquote(payload) + "=" * (-len(payload) % 4))
        except ValueError as e:
            raise NftError(f"bad base64 in data: URI: {e}") from None
    else:
        raw = urllib.parse.unquote_to_bytes(payload)
    if len(raw) > max_bytes:
        raise NftError(f"data: URI over the {max_bytes}-byte limit")
    return raw, media


def _is_fetchable_ref(s: str) -> bool:
    return s.lower().startswith(("ipfs://", "ar://"))


def collect_refs(meta: Any, *, max_refs: int = MAX_REFS,
                 max_depth: int = MAX_DEPTH) -> tuple[list[tuple[str, str]], str | None]:
    """(field, value) pairs the metadata references, and its external_url (not fetched).

    Known fields first (image, image_url, image_data, animation_url, audio, video, properties.image,
    properties.files[].uri) with any scheme; then every other nested string that is an ipfs:// or
    ar:// URI, its field a dotted path. The walk is iterative; metadata nested deeper than
    `max_depth` or naming more than `max_refs` URIs is refused (NftError) as runaway."""
    refs: list[tuple[str, str]] = []
    seen_fields: set[str] = set()
    external = None
    if not isinstance(meta, dict):
        return refs, external
    if isinstance(meta.get("external_url"), str):
        external = meta["external_url"]
    for f in KNOWN_FIELDS:
        v = meta.get(f)
        if isinstance(v, str) and v.strip():
            refs.append((f, v.strip()))
            seen_fields.add(f)
    props = meta.get("properties")
    if isinstance(props, dict):
        if isinstance(props.get("image"), str) and props["image"].strip():
            refs.append(("properties.image", props["image"].strip()))
            seen_fields.add("properties.image")
        files = props.get("files")
        if isinstance(files, list):
            for i, entry in enumerate(files):
                v = entry.get("uri") if isinstance(entry, dict) else entry if isinstance(entry, str) else None
                if isinstance(v, str) and v.strip():
                    key = f"properties.files.{i}.uri" if isinstance(entry, dict) else f"properties.files.{i}"
                    refs.append((key, v.strip()))
                    seen_fields.add(key)

    def too_many() -> None:
        if len(refs) > max_refs:
            raise NftError(f"metadata names more than {max_refs} URIs; refused as runaway")

    too_many()
    # depth-first, in document order, without recursion
    stack: list[tuple[Any, str, int]] = [(meta, "", 0)]
    while stack:
        node, path, depth = stack.pop()
        if isinstance(node, (dict, list)):
            if depth >= max_depth:
                raise NftError(f"metadata nested deeper than {max_depth} levels; refused")
            items = node.items() if isinstance(node, dict) else enumerate(node)
            children = [(v, f"{path}.{k}" if path else str(k), depth + 1) for k, v in items]
            stack.extend(reversed(children))
        elif isinstance(node, str) and path not in seen_fields and path != "external_url":
            if _is_fetchable_ref(node.strip()):
                refs.append((path, node.strip()))
                too_many()
    return refs, external


# --------------------------------------------------------------------------------------- fetching


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified) and ip.is_global


def _resolve_host(host: str, port: int) -> list:
    """Every address a host name resolves to. Replaced by tests (no DNS offline)."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise NftError(f"cannot resolve {host}: {e}") from None
    return [ipaddress.ip_address(i[4][0].split("%", 1)[0]) for i in infos]


def check_url_safe(url: str) -> list:
    """Refuse anything but http(s) to a host whose every address is public. -> the vetted addresses
    (the fetch connects to one of these, so a second DNS answer can't rebind it elsewhere)."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise NftError(f"refused scheme: {u.scheme or '(none)'}")
    host = u.hostname
    if not host:
        raise NftError(f"no host in URL: {url}")
    if host.lower() in ("localhost",) or host.lower().endswith((".localhost", ".local", ".internal")):
        raise NftError(f"refused host: {host}")
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        raise NftError(f"bad port in URL: {url}") from None
    try:
        addrs = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        addrs = _resolve_host(host, port)
    if not addrs:
        raise NftError(f"cannot resolve {host}")
    for ip in addrs:
        if not _ip_is_public(ip):
            raise NftError(f"refused host {host}: resolves to non-public address {ip}")
    return addrs


_HTTPX_TRANSPORT = None  # an httpx transport for tests (httpx.MockTransport); None = the network


def pinned_request(url: str, ip) -> tuple[str, dict, dict]:
    """The URL rewritten to connect to the vetted `ip`, plus the Host header and (https) the SNI /
    certificate name, so TLS verification and the virtual host still use the name.
    -> (url, headers, request extensions)."""
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    default = 443 if u.scheme == "https" else 80
    port = u.port or default
    ip = ipaddress.ip_address(ip)
    ip_host = f"[{ip}]" if ip.version == 6 else str(ip)
    target = f"{u.scheme}://{ip_host}:{port}{u.path or '/'}" + (f"?{u.query}" if u.query else "")
    name_host = f"[{host}]" if ":" in host else host
    headers = {"Host": name_host if port == default else f"{name_host}:{port}",
               "User-Agent": "mnem-reading-room-nft/1"}
    ext = {"sni_hostname": host} if u.scheme == "https" else {}
    return target, headers, ext


@contextlib.contextmanager
def _transport(url: str, timeout: float, ip) -> Iterator[tuple[int, dict, Iterable[bytes]]]:
    """One GET to `url`, connecting to the already-vetted `ip`, without following redirects ->
    (status, lower-cased headers, byte chunks). Replaced by tests."""
    import httpx

    target, headers, ext = pinned_request(url, ip)
    # trust_env=False: no proxy from the environment (see the module docstring)
    with httpx.Client(follow_redirects=False, timeout=timeout, transport=_HTTPX_TRANSPORT,
                      trust_env=False) as client:
        req = client.build_request("GET", target, headers=headers, extensions=ext)
        r = client.send(req, stream=True)
        try:
            yield r.status_code, {k.lower(): v for k, v in r.headers.items()}, r.iter_bytes(1 << 16)
        finally:
            r.close()


def _is_connect_error(e: BaseException) -> bool:
    """A failure to open the connection (worth trying the host's next address), as opposed to a
    reply that came back."""
    import httpx

    return isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError))


@contextlib.contextmanager
def _open_vetted(url: str, timeout: float, vetted: list) -> Iterator[tuple[int, dict, Iterable[bytes]]]:
    """`_transport` to the first vetted address that accepts the connection; every one of them passed
    `check_url_safe`, and each attempt keeps the same Host / SNI binding."""
    seen: list = []
    for ip in vetted:
        if ip not in seen:
            seen.append(ip)
    failures = []
    for ip in seen:
        stack = contextlib.ExitStack()
        try:
            opened = stack.enter_context(_transport(url, timeout, ip))
        except Exception as e:  # noqa: BLE001 - a connect failure moves on; anything else is raised
            stack.close()
            if not _is_connect_error(e):
                raise
            failures.append(f"{ip}: {type(e).__name__}: {e}")
            continue
        with stack:
            yield opened
        return
    host = urllib.parse.urlsplit(url).hostname
    raise NftError(f"could not connect to {host} at any vetted address ({'; '.join(failures)})")


def http_get_to_file(url: str, dest: str, *, max_bytes: int, timeout: float) -> tuple[str, int, str]:
    """GET `url` into `dest`, following up to MAX_REDIRECTS redirects, every hop SSRF-checked and
    connected to a vetted address, the body streamed and cut off past `max_bytes`.
    -> (media type, size, final URL)."""
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        vetted = check_url_safe(current)
        with _open_vetted(current, timeout, vetted) as (status, headers, chunks):
            if status in (301, 302, 303, 307, 308):
                loc = headers.get("location")
                if not loc:
                    raise NftError(f"redirect {status} without a location from {current}")
                current = urllib.parse.urljoin(current, loc)
                continue
            if status != 200:
                raise NftError(f"HTTP {status} from {current}")
            clen = headers.get("content-length")
            if clen and clen.isdigit() and int(clen) > max_bytes:
                raise NftError(f"{current}: {clen} bytes is over the {max_bytes}-byte limit")
            size = 0
            try:
                with open(dest, "wb") as out:
                    for chunk in chunks:
                        size += len(chunk)
                        if size > max_bytes:
                            raise NftError(f"{current}: over the {max_bytes}-byte limit")
                        out.write(chunk)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.remove(dest)
                raise
            media = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            return media, size, current
    raise NftError(f"too many redirects from {url}")


# -------------------------------------------------------------------------------------------- CID


class Kubo:
    """`ipfs add --only-hash` in a throwaway IPFS_PATH. `available` is False when no `ipfs` binary."""

    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("ipfs")
        self._tmp: str | None = None

    @property
    def available(self) -> bool:
        return bool(self.binary)

    def _env(self) -> dict:
        if self._tmp is None:
            self._tmp = tempfile.mkdtemp(prefix="nft-ipfs-")
            repo = os.path.join(self._tmp, "repo")
            r = subprocess.run([self.binary, "init", "-e", "-p", "test"], capture_output=True, text=True,
                               env=dict(os.environ, IPFS_PATH=repo), timeout=120)
            if r.returncode != 0:
                raise NftError(f"ipfs init failed: {r.stderr.strip()[:200]}")
        return dict(os.environ, IPFS_PATH=os.path.join(self._tmp, "repo"))

    def _run(self, *args: str) -> str:
        if not self.binary:
            raise NftError("kubo (ipfs) not found on PATH")
        r = subprocess.run([self.binary, *args], capture_output=True, text=True, env=self._env(),
                           timeout=3600)
        if r.returncode != 0:
            raise NftError(f"ipfs {args[0]} failed: {(r.stderr or r.stdout).strip()[:200]}")
        return r.stdout.strip()

    def add_hash(self, path: str, *args: str) -> str:
        return self._run("add", "--only-hash", "-Q", *args, "--", path)

    def base32(self, cid: str) -> str:
        out = self._run("cid", "base32", "--", cid)
        if not re.fullmatch(r"b[a-z2-7]{20,}", out):
            raise NftError(f"not a CID: {cid[:80]!r}")
        return out

    def profile_cid(self, path: str) -> str:
        return self.add_hash(path, *PROFILE_ARGS)

    def verify(self, path: str, cid: str) -> tuple[bool, str | None]:
        """Does `path` hash to `cid` under any of the settings kubo uses by default for that CID's
        version? -> (verified, note)."""
        try:
            want = self.base32(cid)
        except NftError as e:
            return False, f"not a CID: {e}"
        if cid.startswith("Qm"):
            candidates = [("--cid-version=0",)]
        else:
            candidates = [("--cid-version=1",), ("--cid-version=1", "--raw-leaves=false"),
                          ("--cid-version=1", "--chunker=size-1048576"),
                          ("--cid-version=1", "--raw-leaves=false", "--chunker=size-1048576")]
        for args in candidates:
            got = self.base32(self.add_hash(path, *args))
            if got == want:
                return True, None
        return False, "CID re-derived from the kept bytes does not match the URI's CID"

    def close(self) -> None:
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None


# ---------------------------------------------------------------------------------------- archive


def _safe_stem(field: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", field.replace(".", "-")).strip("-.") or "file"
    return s[:80]


def _ext_for(media: str, uri: str) -> str:
    if media in _EXT_OVERRIDES:
        return _EXT_OVERRIDES[media]
    if media:
        g = mimetypes.guess_extension(media)
        if g:
            return g
    path = urllib.parse.urlsplit(uri).path if not uri.startswith("data:") else ""
    ext = os.path.splitext(path)[1].lower()
    if re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return ext
    return ".bin"


def _media_for(media: str, name: str) -> str:
    if media and media not in ("application/octet-stream", "binary/octet-stream"):
        return media
    return mimetypes.guess_type(name)[0] or media or "application/octet-stream"


def _unique_name(stem: str, ext: str, taken: set[str]) -> str:
    """A name not yet used in the folder, compared case-insensitively: on a case-insensitive disk
    (APFS, NTFS) `Media-x.png` and `media-x.png` are one file. `taken` holds casefolded names."""
    reserved = {r.casefold() for r in RESERVED_NAMES}
    name = stem + ext
    n = 2
    while name.casefold() in taken or name.casefold() in reserved:
        name = f"{stem}-{n}{ext}"
        n += 1
    taken.add(name.casefold())
    return name


def _fetch_any(uri: str, dest: str, *, gateways, max_bytes, timeout, fetched: list) -> tuple[str, int]:
    """Fetch a URI (ipfs/ar/http(s)/data) into dest, trying each gateway URL. -> (media, size)."""
    if uri.lower().startswith("data:"):
        raw, media = decode_data_uri(uri, max_bytes)
        with open(dest, "wb") as f:
            f.write(raw)
        fetched.append({"uri": uri[:64] + ("…" if len(uri) > 64 else ""), "url": None, "ok": True,
                        "size": len(raw)})
        return media, len(raw)
    errs = []
    for url in fetch_urls(uri, gateways)[:MAX_GATEWAY_TRIES]:
        try:
            media, size, final = http_get_to_file(url, dest, max_bytes=max_bytes, timeout=timeout)
        except Exception as e:  # noqa: BLE001 - every failure is recorded and the next gateway tried
            msg = str(e) if isinstance(e, NftError) else f"{type(e).__name__}: {e}"
            fetched.append({"uri": uri, "url": url, "ok": False, "error": msg})
            errs.append(msg)
            continue
        fetched.append({"uri": uri, "url": final, "ok": True, "size": size})
        return media, size
    raise NftError("; ".join(errs) or f"nothing to fetch for {uri}")


def archive_nft(folder: str, *, metadata_uri: str, chain: str, token_id: str | int,
                standard: str | None = None, contract: str | None = None, chain_id: str | None = None,
                observed_at_block: str | None = None, gateways: Iterable[str] = DEFAULT_GATEWAYS,
                max_bytes: int = DEFAULT_MAX_BYTES, max_files: int = DEFAULT_MAX_FILES,
                timeout: float = DEFAULT_TIMEOUT, kubo: Kubo | None = None) -> dict:
    """Fetch the metadata and every file it references into `<folder>/content/nft/` and write
    `archive.json`. Returns the archive dict plus `ok` (False when the metadata could not be kept)."""
    gateways = list(gateways)
    out_dir = os.path.join(folder, *NFT_DIR.split("/"))
    os.makedirs(out_dir, exist_ok=True)
    own_kubo = kubo is None
    kubo = kubo or Kubo()
    where: dict[str, Any] = {"chain": chain, "token_id": str(parse_token_id(token_id))}
    if chain_id:
        where["chain_id"] = str(chain_id)
    if standard:
        where["standard"] = standard
    if contract is not None:
        where["contract"] = str(contract)
    where["metadata_uri"] = metadata_uri
    if observed_at_block:
        where["observed_at_block"] = str(observed_at_block)
    content: list[dict] = []
    fetched: list[dict] = []
    errors: list[dict] = []
    media_entries: list[dict] = []
    archive: dict[str, Any] = {"where_nft": where, "content": content, "external_url": None,
                               "fetched": fetched, "errors": errors}

    def keep(path_abs: str, rel: str, role: str, media: str, size: int) -> str:
        """Add the file to content[] with its profile CID; raises NftError (and adds nothing) when
        the CID can't be computed, so content[] never carries a null cid."""
        cid = kubo.profile_cid(path_abs)
        if not re.fullmatch(r"b[a-z2-7]{20,}", cid or ""):
            raise NftError(f"kubo returned an unexpected CID for {rel}: {cid!r}")
        content.append({"role": role, "path": rel, "media_type": media, "size": size, "cid": cid})
        return cid

    def verify(uri: str, path_abs: str) -> tuple[bool | None, str | None]:
        p = parse_ipfs(uri)
        if not p:
            return None, None
        cid, sub = p
        if sub:
            return False, "path inside a directory CID: a directory CID cannot be re-derived from one file"
        if not kubo.available:
            return False, "kubo (ipfs) not found on PATH; not verified"
        try:
            return kubo.verify(path_abs, cid)
        except NftError as e:
            return False, str(e)

    try:
        if not kubo.available:
            errors.append({"field": "kubo", "error": "kubo (ipfs) is required to compute content CIDs "
                           "and verify ipfs:// URIs, and was not found on PATH; nothing was fetched"})
            archive["ok"] = False
            return archive
        # ---- the metadata
        meta_abs = os.path.join(out_dir, METADATA_NAME)
        meta_rel = f"{NFT_DIR}/{METADATA_NAME}"
        try:
            _media, size = _fetch_any(metadata_uri, meta_abs, gateways=gateways,
                                      max_bytes=min(max_bytes, METADATA_MAX_BYTES), timeout=timeout,
                                      fetched=fetched)
            with open(meta_abs, "rb") as f:
                meta = json.loads(f.read().decode("utf-8-sig"))
            if not isinstance(meta, dict):
                raise NftError("metadata is JSON but not an object")
        except RecursionError:
            errors.append({"uri": metadata_uri, "field": "metadata",
                           "error": "metadata JSON is nested too deeply to parse; refused"})
            archive["ok"] = False
            return archive
        except (NftError, ValueError, OSError) as e:
            errors.append({"uri": metadata_uri, "field": "metadata", "error": str(e)})
            archive["ok"] = False
            return archive
        try:
            keep(meta_abs, meta_rel, "nft_metadata", "application/json", size)
        except NftError as e:
            errors.append({"uri": metadata_uri, "field": "metadata", "error": f"CID: {e}"})
            archive["ok"] = False
            return archive
        where["metadata_path"] = meta_rel
        v, note = verify(metadata_uri, meta_abs)
        if v is not None:
            archive["metadata_verified"] = v
            if note:
                archive["metadata_verify_note"] = note

        # ---- what it references
        if isinstance(meta.get("external_url"), str):
            archive["external_url"] = meta["external_url"]
        try:
            refs, _external = collect_refs(meta, max_refs=max(MAX_REFS, max_files))
        except (NftError, RecursionError) as e:
            msg = str(e) if isinstance(e, NftError) else "metadata nested too deeply; refused"
            errors.append({"uri": metadata_uri, "field": "metadata", "error": msg})
            where["media"] = media_entries
            archive["ok"] = False
            return archive
        taken: set[str] = set()
        by_uri: dict[str, dict] = {}
        attempts = 0  # every ref tried (kept or failed) counts against max_files
        for field, value in refs:
            inline_svg = field == "image_data" and value.lstrip().startswith("<")
            entry: dict[str, Any] = {"uri": "image_data:inline-svg" if inline_svg else value,
                                     "field": field}
            media_entries.append(entry)
            if not inline_svg and value in by_uri:
                for k in ("path", "cid", "verified"):
                    if k in by_uri[value]:
                        entry[k] = by_uri[value][k]
                continue
            if attempts >= max_files:
                errors.append({"uri": entry["uri"], "field": field,
                               "error": f"max-files limit ({max_files}) reached; not fetched"})
                continue
            attempts += 1
            stem = _safe_stem(field)
            tmp = os.path.join(out_dir, f".partial-{len(media_entries)}")
            try:
                if inline_svg:
                    raw = value.encode("utf-8")
                    if len(raw) > max_bytes:
                        raise NftError(f"inline image_data over the {max_bytes}-byte limit")
                    with open(tmp, "wb") as f:
                        f.write(raw)
                    media, size = "image/svg+xml", len(raw)
                else:
                    if not (value.lower().startswith(("ipfs://", "ar://", "http://", "https://", "data:"))):
                        raise NftError(f"not a fetchable URI: {value[:80]}")
                    media, size = _fetch_any(value, tmp, gateways=gateways, max_bytes=max_bytes,
                                             timeout=timeout, fetched=fetched)
            except (NftError, OSError) as e:
                with contextlib.suppress(OSError):
                    os.remove(tmp)
                errors.append({"uri": entry["uri"], "field": field, "error": str(e)})
                if not inline_svg:
                    by_uri[value] = {}
                continue
            name = _unique_name(stem, _ext_for(media, value), taken)
            dest = os.path.join(out_dir, name)
            os.replace(tmp, dest)
            rel = f"{NFT_DIR}/{name}"
            try:
                cid = keep(dest, rel, "nft_media", _media_for(media, name), size)
            except NftError as e:
                with contextlib.suppress(OSError):
                    os.remove(dest)
                errors.append({"uri": entry["uri"], "field": field, "error": f"CID: {e}"})
                if not inline_svg:
                    by_uri[value] = {}
                continue
            entry["path"] = rel
            entry["cid"] = cid
            v, note = verify(value, dest) if not inline_svg else (None, None)
            if v is not None:
                entry["verified"] = v
                if note:
                    errors.append({"uri": value, "field": field, "error": f"not verified: {note}"})
            if not inline_svg:
                by_uri[value] = {k: entry[k] for k in ("path", "cid", "verified") if k in entry}
        where["media"] = media_entries
        archive["ok"] = True
        return archive
    finally:
        with open(os.path.join(out_dir, ARCHIVE_NAME), "w") as f:
            json.dump(archive, f, indent=2, sort_keys=False)
            f.write("\n")
        if own_kubo:
            kubo.close()


def resolve(*, rpc: str | None = None, contract: str | None = None, token_id: str | None = None,
            standard: str = "auto", substrate_ws: str | None = None, collection: str | None = None,
            item: str | None = None, metadata_uri: str | None = None, timeout: float = 30.0,
            substrate=None) -> dict:
    """Pick the resolver from what was given. -> {metadata_uri, standard, chain_id, observed_at_block,
    contract, token_id}."""
    if metadata_uri:
        if token_id is None:
            raise NftError("--token-id is required with --metadata-uri")
        tid = parse_token_id(token_id)
        uri = erc1155_substitute(metadata_uri, tid) if standard == "erc1155" else metadata_uri
        return {"metadata_uri": uri, "standard": None if standard == "auto" else standard,
                "chain_id": None, "observed_at_block": None, "contract": contract, "token_id": str(tid)}
    if rpc:
        if contract is None or token_id is None:
            raise NftError("--contract and --token-id are required with --rpc")
        r = resolve_evm(rpc, contract, token_id, standard=standard, timeout=timeout)
        r.update(contract=contract, token_id=str(parse_token_id(token_id)))
        return r
    if substrate_ws:
        if collection is None or item is None:
            raise NftError("--collection and --item are required with --substrate-ws")
        r = resolve_pallet_nfts(substrate_ws, collection, item, substrate=substrate)
        r.update(contract=str(int(collection)), token_id=str(int(item)))
        return r
    raise NftError("give --metadata-uri, --rpc (EVM) or --substrate-ws (pallet-nfts)")


__all__ = [
    "NftError", "Kubo", "abi_decode_string", "abi_encode_uint256", "erc1155_substitute", "resolve_evm",
    "decode_item_metadata", "metadata_uri_from_item_bytes", "resolve_pallet_nfts", "parse_ipfs",
    "fetch_urls", "decode_data_uri", "collect_refs", "check_url_safe", "http_get_to_file", "archive_nft",
    "resolve",
]
