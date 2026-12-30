"""MANY CHANNELS IN ONE QUESTION TO THE CHAIN, for the read that draws the folders.

That read asks four things of every channel, one after another, and the client asks for the newest block before each: 741 questions
and 35 seconds for 55 channels on a real archive, before the seats. `Batch` asks for a storage item of many channels at once and answers
from that.

It only saves questions. What a batch did not bring (the node refused it, the client has no such call, a channel is missing
from the answer) is asked one by one as before, so a failure is still that channel's own and never reads as "none". It lives
as long as one read of the tree: nothing else is given a remembered answer.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Optional

_LOG = logging.getLogger("readingroom.chain")

MODULE = "Metarium"
AT_ONCE = 50        #: channels in one question: a channel's record can be long
DEEPEST = 8         #: as the client's own walk (`namespace_ancestors`)
_MISSING = object()


class Batch:
    """A chain reader over `real`. `ask(what, channels)` brings many at once; it never raises."""

    def __init__(self, real: Any):
        self._real = real
        self._kept: dict = {}           # (storage item, channel) -> its value
        self._off = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    # ---------------------------------------------------------------- bringing

    def places(self, channels: Iterable[int]) -> None:
        """Every namespace above `channels`, one level a question."""
        level = set(channels)
        for _ in range(DEEPEST):
            self._bring("ChannelParent", level)
            level = {up for up in (self._kept.get(("ChannelParent", c)) for c in level) if type(up) is int}
            if not level:
                return

    def kinds(self, channels: Iterable[int]) -> None:
        self._bring("NamespaceChannels", channels)

    def people(self, channels: Iterable[int]) -> None:
        self._bring("Channels", channels)

    def books(self, channels: Iterable[int]) -> None:
        self._bring("ChannelBookUuid", channels)

    def _bring(self, item: str, channels: Iterable[int]) -> None:
        todo = sorted({int(c) for c in channels} - {c for i, c in self._kept if i == item})
        for at in range(0, len(todo), AT_ONCE):
            if self._off:
                return
            try:
                client = self._real._client
                with self._real.pinned_runtime():
                    keys = [client.create_storage_key(MODULE, item, [c]) for c in todo[at:at + AT_ONCE]]
                    for key, value in client.query_multi(keys) or []:
                        self._kept[(item, int(key.params[0]))] = getattr(value, "value", value)
            except Exception as exc:  # noqa: BLE001 — asked one by one below, where a failure is said
                _LOG.info("the chain did not answer for many channels at once (%s); asking one by one", type(exc).__name__)
                self._off = True

    def seated(self, new: Iterable[int], known: Iterable[int]) -> None:
        """What is read of the channels a person is seated on: `new` may be folders, `known` are read already."""
        self.kinds(new)
        folders = {c for c in new if self._kept.get(("NamespaceChannels", c))}
        self.places(folders)
        self.people(self._with_above(folders))
        self.books(folders | set(known))

    def _with_above(self, channels: Iterable[int]) -> set:
        out = set(channels)
        for c in channels:
            up = self._kept.get(("ChannelParent", c))
            while type(up) is int and up not in out:
                out.add(up)
                up = self._kept.get(("ChannelParent", up))
        return out

    # ---------------------------------------------------------------- answering, as the client does

    def namespace_ancestors(self, channel: int) -> list:
        out: list = []
        cur = int(channel)
        while len(out) < DEEPEST:
            up = self._kept.get(("ChannelParent", cur), _MISSING)
            if up is _MISSING:
                return self._real.namespace_ancestors(channel)
            if up is None:
                break
            cur = int(up)
            out.append(cur)
        return out

    def is_namespace(self, channel: int) -> bool:
        got = self._kept.get(("NamespaceChannels", int(channel)), _MISSING)
        return self._real.is_namespace(channel) if got is _MISSING else bool(got)

    def book_uuid_of(self, channel: int) -> Optional[str]:
        got = self._kept.get(("ChannelBookUuid", int(channel)))
        if got in (None, "", 0, "0x"):
            return None if ("ChannelBookUuid", int(channel)) in self._kept else self._real.book_uuid_of(channel)
        from mnembook.client import _decode_utf8_value
        return _decode_utf8_value(got)

    def _members(self, channel: int, field: str) -> list:
        got = self._kept.get(("Channels", int(channel)), _MISSING)
        if not isinstance(got, dict) or not isinstance(got.get(field), (list, tuple)):
            return getattr(self._real, "channel_" + field)(channel)
        return [str(a) for a in got[field]]

    def channel_actants(self, channel: int) -> list:
        return self._members(channel, "actants")

    def channel_listeners(self, channel: int) -> list:
        return self._members(channel, "listeners")


def of(reader: Any) -> Any:
    """`reader` with the batches, when it is the real client: only that one can be asked for many at once."""
    client = getattr(reader, "_client", None)
    able = all(callable(getattr(client, m, None)) for m in ("create_storage_key", "query_multi")) and callable(
        getattr(reader, "pinned_runtime", None))
    return Batch(reader) if able else reader


def bring(reader: Any, what: str, *channels: Iterable[int]) -> None:
    if isinstance(reader, Batch):
        getattr(reader, what)(*channels)
