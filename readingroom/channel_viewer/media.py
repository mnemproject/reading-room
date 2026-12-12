"""Bytes for the browser: the media response both the room's `/media/<archive>/<book>` route and the channel viewer's
`/media` route send — the inline gate, the content type, HTTP Range (video seeking needs 206s), the download
disposition, and the headers that keep book-authored bytes inert on the serving origin.

Moved here from `readingroom/browse.py` and `browse_api.py` unchanged in behaviour (mnembyte-hosting-design §6b,
"one code base"): a fix to the gate reaches the room and every hosted viewer at once.
"""
from __future__ import annotations

import os
import re
from typing import Iterator, Optional, Union

# Only types a browser can render without executing book-authored code. html/svg/xml are DELIBERATELY absent: a
# staged .html served inline would run same-origin with the signing API (a co-writer's page could push a commit
# with YOUR key). They download. text/vtt is inert cue text; it must come back typed (not octet-stream + nosniff)
# or the viewer's <track> refuses it, so a video's sibling subtitles could never show.
INLINE_OK = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif",
                       "application/pdf", "text/plain", "application/json", "text/vtt"})

MIME_HINT = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+-]+(;[a-z0-9=.+-]+)*$")

UNSATISFIABLE = "unsatisfiable"


class ChunkedMedia:
    """A CHUNKED blob a record points at (`content.chunked`; staged by `KilaiLocal.put_stream`), opened
    by its manifest and never assembled into one buffer. The media route streams it: `iter_all` for a
    full response, `iter_span` for a Range — each holds ONE chunk's plaintext in memory at a time."""

    def __init__(self, archiver, manifest, channel_id: int, key: bytes):
        self.archiver, self.manifest, self.channel_id, self.key = archiver, manifest, channel_id, key

    @property
    def size(self) -> int:
        return int(self.manifest.size)

    def read_range(self, start: int, end: int) -> bytes:
        """Plaintext `[start, end)` — the archiver's `read_range`, fetching only the chunks it spans."""
        return self.archiver.read_range(self.manifest, start, end, self.channel_id, key=self.key)

    def iter_span(self, start: int, end: int) -> Iterator[bytes]:
        """Plaintext `[start, end)`, one chunk's slice at a time (a browser's `bytes=0-` asks for all of
        it, so the span is read chunk by chunk rather than as one `read_range` buffer)."""
        from content import chunked
        size_each = self.manifest.chunk_size
        for index, lo, hi in chunked.plan_range(self.manifest, start, end):
            base = index * size_each
            yield self.read_range(base + lo, base + hi)

    def iter_all(self) -> Iterator[bytes]:
        """Every chunk in order, the plaintext's blake3 checked at the end (`iter_plaintext`)."""
        return self.archiver.iter_plaintext(self.manifest, self.channel_id, key=self.key)


def parse_range(header: Optional[str], size: int):
    """One satisfiable bytes-range (start, end inclusive); None for a full response;
    UNSATISFIABLE when the range names bytes the entity does not have (-> 416)."""
    if not header or not header.lower().startswith("bytes="):
        return None
    if size <= 0:
        return None                     # an empty entity: always the full (empty) response
    spec = header[6:].split(",")[0].strip()
    try:
        start_s, _, end_s = spec.partition("-")
        if start_s == "":               # suffix form: bytes=-N
            n = int(end_s)
            if n <= 0:
                return None
            return max(0, size - n), size - 1
        start = int(start_s)
        if start >= size:               # BEFORE the order check: `bytes=<size>-` defaults its end to size-1,
            return UNSATISFIABLE        # which reads as end < start, so it was a full 200, not a 416
        end = int(end_s) if end_s else size - 1
        if start < 0 or end < start:
            return None
        return start, min(end, size - 1)
    except ValueError:
        return None


def is_inline(ctype: str) -> bool:
    """Whether `ctype` may be served inline (the gate above); anything else downloads as octet-stream."""
    return ctype.split(";")[0] in INLINE_OK or ctype.startswith(("video/", "audio/"))


def media_response(data: Union[bytes, ChunkedMedia], ctype: str, *, name: str, download: int = 0,
                   type_hint: str = "", range_header: Optional[str] = None):
    """The response for `data`: `type_hint` (a record's `source.mime_type`, checked for shape) wins over `ctype`;
    the inline gate turns anything executable into an octet-stream download; Range/206/416 for both a buffer
    and a chunked blob (streamed one chunk at a time, never one buffer); nosniff, a sandboxing CSP and a
    same-origin resource policy on every response. `name` is the download's filename source."""
    from urllib.parse import quote

    from fastapi.responses import Response, StreamingResponse

    hint = (type_hint or "").strip().lower()
    if hint and len(hint) < 120 and MIME_HINT.match(hint):
        ctype = hint
    if not is_inline(ctype):
        ctype, download = "application/octet-stream", 1
    headers = {"Accept-Ranges": "bytes",
               "X-Content-Type-Options": "nosniff",
               "Content-Security-Policy":
                   "default-src 'none'; sandbox; base-uri 'none'; form-action 'none'",
               "Cross-Origin-Resource-Policy": "same-origin",
               "Cache-Control": "no-store"}
    if download:
        base = os.path.basename(name.replace("\\", "/")) or "download.bin"
        safe = (base.encode("ascii", "ignore").decode() or "download.bin"
                ).replace('"', "").replace("\\", "")
        headers["Content-Disposition"] = (
            f'attachment; filename="{safe}"; filename*=UTF-8\'\'{quote(base, safe="")}')
    if isinstance(data, ChunkedMedia):
        size = data.size
        rng = parse_range(range_header, size)
        if rng == UNSATISFIABLE:
            headers["Content-Range"] = f"bytes */{size}"
            return Response(content=b"", status_code=416, headers=headers)
        if rng:
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            headers["Content-Length"] = str(end + 1 - start)
            return StreamingResponse(data.iter_span(start, end + 1), status_code=206,
                                     media_type=ctype, headers=headers)
        headers["Content-Length"] = str(size)
        return StreamingResponse(data.iter_all(), media_type=ctype, headers=headers)
    rng = parse_range(range_header, len(data))
    if rng == UNSATISFIABLE:
        headers["Content-Range"] = f"bytes */{len(data)}"
        return Response(content=b"", status_code=416, headers=headers)
    if rng:
        start, end = rng
        headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        return Response(content=data[start:end + 1], status_code=206,
                        media_type=ctype, headers=headers)
    return Response(content=data, media_type=ctype, headers=headers)
