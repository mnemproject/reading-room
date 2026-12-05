"""MP — the metadata policy registry: user-chosen EXIF/IPTC/XMP retention, applied at INGEST.

The user says what a photo's embedded metadata may enter the book:

    MP-1 personal          keep capture datetime + camera; strip location/software/serials
    MP-2 archive-detailed  keep EVERYTHING — and the bytes are sealed verbatim
    MP-3 no-location       keep everything except location
    MP-4 no-metadata       keep nothing

Stripping is REAL, with two enforcement surfaces:
  1. bytes — any policy that strips at all seals CLEANED bytes (`clean_bytes`: lossless chunk/
     segment surgery for PNG/JPEG stills, ffmpeg `-map_metadata -1` stream copy for containers —
     pixels/samples never re-encoded). Embedded metadata is all-or-nothing in the bytes; the
     policy-KEPT facts live in the yObj (queryable, sealed, cascaded), which is the metadata
     surface anyway. Only MP-2 seals original bytes verbatim.
  2. yObj — `apply()` filters the extracted tags to the kept namespaces, and `assert_compliant()`
     RE-CHECKS the kept set at filing time (closed-vocab walls are enforced at match/decision time,
     never trusted from authoring — the x:enum lesson).

Tag→namespace classification is heuristic over tag NAMES (ffprobe surfaces EXIF/XMP/container tags
flat); unknown tags classify `other`. A default-deny policy therefore fails CLOSED: a tag we can't
classify is kept only if the policy keeps `other`.
"""
from __future__ import annotations

import functools
import os
import struct
import tempfile
from dataclasses import dataclass
from typing import Optional

from .media_meta import REMUX_TIMEOUT_S, MetadataExtractionError, _run, _suffix, ffmpeg_available

# --- namespaces (closed vocabulary) ---------------------------------------------------

NS_DATETIME = "datetime"
NS_CAMERA = "camera"
NS_LOCATION = "location"
NS_SOFTWARE = "software"
NS_SERIAL = "serial"
NS_OTHER = "other"
NAMESPACES = (NS_DATETIME, NS_CAMERA, NS_LOCATION, NS_SOFTWARE, NS_SERIAL, NS_OTHER)

_NS_MARKERS = (  # first match wins — location/serial before camera so "GPSLatitude"/"SerialNumber" land right
    (NS_LOCATION, ("gps", "latitude", "longitude", "altitude", "location", "geotag", "city",
                   "country", "sublocation", "province", "state")),
    (NS_SERIAL, ("serial", "bodyserial", "lensserial", "imageuniqueid", "ownername", "artist",
                 "cameraownername")),
    (NS_CAMERA, ("make", "model", "lens", "exposure", "fnumber", "f_number", "iso", "focal",
                 "aperture", "shutter", "orientation", "flash", "whitebalance", "metering")),
    (NS_DATETIME, ("date", "time", "creation_time", "timestamp")),
    (NS_SOFTWARE, ("software", "encoder", "processing", "history", "tool", "creator_tool",
                   "hostcomputer", "firmware")),
)


@functools.lru_cache(maxsize=1024)
def classify_tag(name: str) -> str:
    # pure fn of `name` — memoized: the same tag names recur across every photo in a post/timeline, and
    # each kept tag is classified twice (apply + assert_compliant). maxsize bounds adversarial cardinality.
    n = (name or "").lower().replace(" ", "").replace("-", "").replace("_", "")
    # keep underscore-stripped AND raw forms in mind: markers are already compact
    raw = (name or "").lower()
    for ns, markers in _NS_MARKERS:
        if any(m in n or m in raw for m in markers):
            return ns
    return NS_OTHER


# --- the registry ----------------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    id: str
    name: str
    keep: Optional[frozenset]   # namespaces kept; None = keep ALL (archive)

    @property
    def keeps_everything(self) -> bool:
        return self.keep is None

    @property
    def bytes_verbatim(self) -> bool:
        """Only a policy that keeps everything seals original bytes; any strip ⇒ cleaned bytes."""
        return self.keeps_everything


REGISTRY: dict[str, Policy] = {
    "MP-1": Policy("MP-1", "personal", frozenset({NS_DATETIME, NS_CAMERA})),
    "MP-2": Policy("MP-2", "archive-detailed", None),
    "MP-3": Policy("MP-3", "no-location",
                   frozenset(set(NAMESPACES) - {NS_LOCATION})),
    "MP-4": Policy("MP-4", "no-metadata", frozenset()),
}


class UnknownPolicy(ValueError):
    """The MP id is not in the registry — closed vocabulary, enforced at use time."""


class PolicyViolation(RuntimeError):
    """A kept-metadata set contains a tag the policy strips — the filing-time re-check failed."""


def get(policy_id: str) -> Policy:
    try:
        return REGISTRY[str(policy_id)]
    except KeyError:
        raise UnknownPolicy(f"{policy_id!r} is not a registered metadata policy "
                            f"(registered: {sorted(REGISTRY)})") from None


def apply(policy_id: str, tags: dict) -> dict:
    """Filter extracted tags to what the policy keeps. Classification happens HERE, at decision
    time — the policy template only names namespaces."""
    pol = get(policy_id)
    if pol.keeps_everything:
        return dict(tags)
    return {k: v for k, v in tags.items() if classify_tag(k) in pol.keep}


def assert_compliant(policy_id: str, kept: dict) -> None:
    """The filing-time re-check: every kept tag must classify into a kept namespace. Raises
    `PolicyViolation` — never file a yObj whose kept metadata leaks a stripped namespace."""
    pol = get(policy_id)
    if pol.keeps_everything:
        return
    for k in kept:
        ns = classify_tag(k)
        if ns not in pol.keep:
            raise PolicyViolation(f"tag {k!r} classifies as {ns!r}, which {pol.id} ({pol.name}) strips")


def collect_tags(extracted: dict) -> dict:
    """Flatten `media_meta.extract` output (frame tags + every stream's tags + format tags) into one
    tag dict — the surface `apply()` filters. A still image's embedded metadata (PNG tEXt, JPEG
    EXIF) surfaces as FRAME tags; format-level tags win on a name clash."""
    em = (extracted or {}).get("extracted_metadata") or {}
    out: dict = dict(em.get("frame_tags") or {})
    for s in em.get("streams") or []:
        out.update(s.get("tags") or {})
    out.update((em.get("format") or {}).get("tags") or {})
    return out


def clean_bytes(data: bytes, mime_type: str) -> bytes:
    """Strip ALL embedded metadata; the pixels/samples are untouched, byte-for-byte.

    Stills get LOSSLESS surgery (a container remux can't reach them, and a re-encode would
    recompress the image): PNG drops its text/EXIF/time chunks, JPEG drops its APPn/COM segments.
    Everything else (video/audio containers) goes through ffmpeg `-map_metadata -1` stream copy.
    Raises `MetadataExtractionError` on an unsupported still format or a failed strip — a stripping
    policy must never silently seal dirty bytes."""
    m = (mime_type or "").lower().split(";")[0].strip()
    if m == "image/png":
        return _strip_png(data)
    if m in ("image/jpeg", "image/jpg"):
        return _strip_jpeg(data)
    if m.startswith("image/"):
        raise MetadataExtractionError(
            f"no lossless metadata strip for {mime_type} — convert at ingest (e.g. HEIC→JPEG) "
            f"or use MP-2 (archive keeps bytes verbatim)")
    return _ffmpeg_clean(data, mime_type)


# PNG ancillary chunks that carry metadata (text, EXIF, timestamps); critical chunks + pixels stay.
_PNG_METADATA_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}
_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _strip_png(data: bytes) -> bytes:
    if not data.startswith(_PNG_SIG):
        raise MetadataExtractionError("not a PNG (bad signature) — refusing to strip")
    out = bytearray(_PNG_SIG)
    i = len(_PNG_SIG)
    while i + 8 <= len(data):
        (length,) = struct.unpack(">I", data[i:i + 4])
        typ = data[i + 4:i + 8]
        end = i + 8 + length + 4                      # len + type + data + crc
        if end > len(data):
            raise MetadataExtractionError("truncated PNG chunk — refusing to strip")
        if typ not in _PNG_METADATA_CHUNKS:
            out += data[i:end]
        i = end
        if typ == b"IEND":
            break
    return bytes(out)


# JPEG segments that carry metadata: APP1 (EXIF/XMP), APP13 (IPTC/Photoshop), COM. APP0 (JFIF) stays.
_JPEG_METADATA_MARKERS = {0xE1, 0xED, 0xFE}


def _strip_jpeg(data: bytes) -> bytes:
    if data[:2] != b"\xff\xd8":
        raise MetadataExtractionError("not a JPEG (no SOI) — refusing to strip")
    out = bytearray(b"\xff\xd8")
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            raise MetadataExtractionError("malformed JPEG segment — refusing to strip")
        marker = data[i + 1]
        if marker == 0xDA:                            # SOS: entropy-coded image data to EOI — keep verbatim
            out += data[i:]
            return bytes(out)
        (length,) = struct.unpack(">H", data[i + 2:i + 4])
        end = i + 2 + length
        if marker not in _JPEG_METADATA_MARKERS:
            out += data[i:end]
        i = end
    raise MetadataExtractionError("JPEG has no scan data — refusing to strip")


def _ffmpeg_clean(data: bytes, mime_type: str) -> bytes:
    if not ffmpeg_available():
        raise MetadataExtractionError(
            "ffmpeg not found — required to strip embedded metadata (install ffmpeg). "
            "A stripping policy never silently seals unstripped bytes.")
    suffix = _suffix(mime_type)
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(data)
        inp = f.name
    out = inp + ".clean" + suffix
    try:
        # through media_meta's one spawn point: a timeout + ffmpeg's `-max_alloc` memory bound
        r = _run(["ffmpeg", "-y", "-loglevel", "error", "-i", inp,
                  "-map_metadata", "-1", "-map", "0", "-c", "copy", out],
                 timeout=REMUX_TIMEOUT_S, what=f"ffmpeg metadata strip ({mime_type})")
        if r.returncode != 0 or not os.path.exists(out):
            raise MetadataExtractionError(
                f"ffmpeg metadata strip failed ({mime_type}): {r.stderr[:200] or 'no output'}")
        with open(out, "rb") as fh:
            return fh.read()
    finally:
        for p in (inp, out):
            try:
                os.unlink(p)
            except OSError:
                pass
