"""Asking an archive's keeper before its chain is used, where the chain node may be asleep (docs/design/auto-pause.md).

The keeper is a small service that stops the chain node while nobody uses the archive and starts it when somebody does.
Nothing is asked unless `MNEM_KEEPER_URL` is set. A keeper that is not there or does not answer never stands in the way: the
chain is then used as it was before there was one. Only the standard library is imported.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

_IDENTITY = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?format=full&audience="
#: how long an answer of "awake" is kept. It counted as a use, and the node never sleeps within an hour of one
KEEP = 30.0
#: how long a keeper that did not answer is left alone
QUIET = 60.0
STEP = 5.0


@dataclass(frozen=True)
class Answer:
    ok: bool                               # the chain can be used (or nobody could say, and then it is tried)
    words: str = ""                        # why not, for a person
    boot: Optional[float] = None           # when the node last woke: a connection from before it is dead


def _http(method: str, url: str, headers: dict, body: Optional[bytes], timeout: float) -> bytes:  # pragma: no cover - the real thing
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - Google's metadata server and the configured keeper
        return r.read()


class KeeperClient:
    def __init__(self, url: str, *, http: Callable[..., bytes] = _http, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.url, self._http, self._clock, self._sleep = url.rstrip("/"), http, clock, sleep
        self._lock = threading.Lock()
        self._token: "tuple[str, float]" = ("", 0.0)
        self._good: "tuple[Optional[Answer], float]" = (None, 0.0)
        self._quiet = 0.0

    @classmethod
    def from_env(cls) -> "Optional[KeeperClient]":
        url = (os.environ.get("MNEM_KEEPER_URL") or "").strip()
        return cls(url) if url else None

    def _auth(self) -> str:
        with self._lock:
            if self._token[1] < self._clock():
                got = self._http("GET", _IDENTITY + urllib.parse.quote(self.url, safe=""), {"Metadata-Flavor": "Google"}, None, 5)
                self._token = (got.decode().strip(), self._clock() + 45 * 60)
            return self._token[0]

    def ask(self, method: str, path: str, body: Any = None, *, timeout: float = 30) -> Optional[dict]:
        """The keeper's answer; None when there is none to be had."""
        if self._clock() < self._quiet:
            return None
        try:
            head = {"Authorization": f"Bearer {self._auth()}", "Content-Type": "application/json"}
            got = json.loads(self._http(method, self.url + path, head,
                                        None if method == "GET" else json.dumps(body or {}).encode(), timeout))
            if not isinstance(got, dict):
                raise ValueError
            return got
        except Exception as e:  # noqa: BLE001 - no keeper is no reason to stop
            log.warning("the keeper did not answer %s (%s): going on without it", path, type(e).__name__)
            self._quiet = self._clock() + QUIET
            return None

    def look(self) -> Answer:
        """Is it awake? Does not wake it and does not count as a use."""
        got = self.ask("GET", "/state")
        return Answer(True) if got is None else _answer(got)

    def need(self, wait: float) -> Answer:
        """The chain is needed: wake it if it sleeps, and wait up to `wait` seconds for it."""
        kept, until = self._good
        if kept is not None and self._clock() < until:
            return kept
        end, said = self._clock() + wait, None
        while True:
            got = self.ask("POST", "/wake")
            if got is None and said is None:
                return Answer(True)
            if got is None:                                  # it has just said that the node is not up: that stands
                self._quiet = 0.0
            else:
                said = _answer(got)
                if said.ok:
                    self._good = (said, self._clock() + KEEP)
                    return said
                if got.get("phase") not in ("waking", "stopping"):
                    return said
            if self._clock() + STEP > end:
                return said
            self._sleep(STEP)

    def seats_end(self, at: Optional[float]) -> None:
        """When the next seat ends, so that the node is up to end it."""
        self.ask("POST", "/wake-at", {"at": at}, timeout=10)


def _answer(got: dict) -> Answer:
    if got.get("awake"):
        return Answer(True, boot=got.get("awake_since"))
    return Answer(False, str(got.get("words") or "This archive is asleep."))
