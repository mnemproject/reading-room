"""The channel viewer: the browse view over ONE channel, shared by the Reading Room and the viewer mnembyte hosts
(mnembyte-hosting-design §6b, "one code base").

- `media`   — the media response (the inline gate, Range, download), the room's `/media` route's and the viewer's
- `render`  — breadcrumbs, listing rows, which viewer an item opens in, which blob a record's media is
- `paths`   — the single-channel limit as path grammar (`OutsideChannel`)
- `reader`  — `ChannelReader`, the narrow interface (list a folder, resolve a path, read a leaf or its media), and
              `IndexChannelReader`, which meets it over the index projection
- `app`     — `create_viewer_app(reader)`, the read-only viewer app

This package imports nothing of the room's services (staging, join, keys, books, session): a host brings a reader,
and the room's own is `readingroom.browse.room_channel_reader`. `tests/test_channel_viewer.py` holds it to that.
"""
from .paths import OutsideChannel
from .reader import ChannelReader, IndexChannelReader, NotFound, ReaderError

__all__ = ["ChannelReader", "IndexChannelReader", "NotFound", "OutsideChannel", "ReaderError", "create_viewer_app"]


def create_viewer_app(reader, **kw):
    """The read-only viewer over `reader`'s one channel (see `app.create_viewer_app`)."""
    from .app import create_viewer_app as make
    return make(reader, **kw)
