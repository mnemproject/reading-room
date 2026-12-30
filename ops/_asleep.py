"""For the scripts that ask the room to sign something: an archive whose chain sleeps is woken by the room first, and until it is up
the room answers 503 with `X-Room-Asleep` and does nothing (readingroom/chain_awake.py). This sends the same request again until it
is let in. Only on that answer: anything else, and an answer that was lost, is handed back and never sent again."""
from __future__ import annotations

import sys
import time

import httpx

STEP, LONGEST = 5.0, 12 * 60.0


class WaitForChain(httpx.HTTPTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return waited(request, super().handle_request)


def waited(request, send, *, sleep=time.sleep, clock=time.time):
    if request.method != "POST":
        return send(request)
    end, told = clock() + LONGEST, False
    while True:
        response = send(request)
        if response.status_code != 503 or response.headers.get("X-Room-Asleep") != "waking" or clock() + STEP > end \
                or not _can_repeat(request):
            return response
        response.read()
        response.close()
        # what was staged when it was confirmed: the room refuses when that changed while the chain woke
        if response.headers.get("X-Room-Batch"):
            request.headers.setdefault("X-Room-Batch", response.headers["X-Room-Batch"])
        if not told:
            print("Waking the chain, this takes a few minutes. Your batch is safe.", file=sys.stderr, flush=True)
            told = True
        sleep(STEP)
        if clock() > end:               # the computer slept meanwhile: what was confirmed long ago is not sent now
            return response


def _can_repeat(request) -> bool:
    """A body that is held whole; none of the acts sends a file."""
    try:
        request.read()
        return True
    except httpx.StreamError:
        return False
