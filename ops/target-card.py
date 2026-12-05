#!/usr/bin/env python3
"""Print the TARGET CARD for a book (docs/target-card-plan.md): where work is about to land, as markdown an agent
shows in chat before it acts. Read-only; it asks the running Reading Room.

    .venv/bin/python ops/target-card.py --archive <a> --book <uuid> [--to /folder] [--action "stage 14 files"]
                                        [--png card.png | --svg card.svg] [--json]

Show the markdown to the person and wait for their yes. Then pass the fingerprint it ends with to the write:
`ops/save-folder.py … --target <fingerprint>`, or `-H 'X-Mnem-Target: <fingerprint>'` from curl. A write
carrying it is refused (409) when it would land on another chain, channel, book or identity.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import httpx


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--archive", required=True, help="the archive's name on this machine")
    ap.add_argument("--book", required=True, help="the book's uuid (see GET /api/archives/<archive>/holdings)")
    ap.add_argument("--to", default=None, help="the folder in the book the work lands in")
    ap.add_argument("--action", default=None, help="what is about to happen, in a few words")
    ap.add_argument("--room", default=os.environ.get("READING_ROOM_URL", "http://127.0.0.1:8377"))
    ap.add_argument("--png", default=None, help="also save the card as a PNG here (to show as an image)")
    ap.add_argument("--svg", default=None, help="also save the card as an SVG here")
    ap.add_argument("--json", action="store_true", help="print the card's JSON instead of the markdown")
    a = ap.parse_args(argv)

    room = a.room.rstrip("/")
    base = f"{room}/api/archives/{a.archive}/books/{a.book}/target-card"
    params = {k: v for k, v in (("path", a.to), ("action", a.action)) if v}
    try:
        with httpx.Client(timeout=30.0) as c:
            r = c.get(base, params=params)
            if r.status_code != 200:
                raise SystemExit(f"target-card: {r.json().get('error', r.text) if r.headers.get('content-type', '').startswith('application/json') else r.text}")
            card = r.json()
            for kind, out in (("png", a.png), ("svg", a.svg)):
                if not out:
                    continue
                img = c.get(f"{base}.{kind}", params=params)
                if img.status_code != 200:
                    print(f"target-card: no {kind.upper()} ({img.text})", file=sys.stderr)
                    continue
                with open(out, "wb") as f:
                    f.write(img.content)
                print(f"saved {os.path.abspath(out)}", file=sys.stderr)
    except httpx.HTTPError as e:
        raise SystemExit(f"target-card: no Reading Room at {room} ({e}) — start it with .venv/bin/readingroom serve")
    print(json.dumps(card, indent=2) if a.json else card["markdown"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
