#!/usr/bin/env python3
"""Save a folder of files on this machine into a book — through the RUNNING Reading Room.

    .venv/bin/python ops/save-folder.py ~/my-inbox --archive <archive> --book <uuid> --to /uploads/me

Drop files into a local folder and run this. Each new or changed file is uploaded to the room (which
stages the sealed bytes + a schema-complete record, exactly as the browser's upload does) and the whole
staged batch is shown. At a terminal it then asks, and on your `y` pushes the batch as ONE commit signed
by your key. Subfolders of the inbox are mirrored under `--to`. A file already saved with the same bytes
is skipped: the inbox keeps a ledger, `.reading-room-saved.json`, of what went into which book and
commit. Nothing in the inbox is moved or deleted.

WITHOUT A TERMINAL (an agent driving it) the push is two steps, so the person sees exactly what goes:

    save-folder.py <inbox> --archive <a> --book <uuid> --to /uploads/me --stage-only   # stage + show; stops
    save-folder.py <inbox> --archive <a> --book <uuid> --push -m "<their message>"     # pushes THAT batch

Between the two, the GRAPH REVIEW ROUND runs on the staged batch (skill mnem-graph-review): labels, descriptions
and edges, re-staged through the room's `POST …/graph/batch`. The room's soft gate refuses a push holding items
with no edges unless `--confirm-unlinked <digest>` gives the person's second confirmation of the list they saw
(the digest is printed beside it).

`--stage-only` records the batch it showed in `.reading-room-review.json`; `--push` uploads nothing and
pushes only that recorded set — the room's `expect_paths` guard refuses the push if anything was staged
or unstaged in the book since (a file added to the inbox afterwards, an upload from the browser).

WHY OVER HTTP AND NOT IN-PROCESS. The server caches each book's worktree and its staged log; a second
process staging into the same book would write a log the server then overwrites with its own. The
server is the one writer, so this is a client of its API — the same routes the review sheet uses.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _asleep import WaitForChain  # noqa: E402 - beside this script

LEDGER = ".reading-room-saved.json"
REVIEW = ".reading-room-review.json"


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _files(inbox: str):
    """(absolute path, path relative to the inbox with `/` separators) for every file, dot-names skipped
    at every level. `/` on every OS, so an inbox synced between a Mac and a PC keeps one ledger."""
    for d, dirs, names in os.walk(inbox):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        for n in sorted(names):
            if not n.startswith("."):
                p = os.path.join(d, n)
                yield p, os.path.relpath(p, inbox).replace(os.sep, "/")


def _load(inbox: str, name: str) -> dict:
    try:
        with open(os.path.join(inbox, name)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _dump(inbox: str, name: str, obj: dict) -> None:
    p = os.path.join(inbox, name)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
    os.replace(tmp, p)


def _list_digest(paths) -> str:
    """A short name for ONE list of items with no edges. `--confirm-unlinked <digest>` confirms exactly the list that
    was printed with it: if the list changed since (an item linked, a new one staged), the digests differ and the
    push stops before anything is sent."""
    return hashlib.sha256("\n".join(sorted(paths)).encode()).hexdigest()[:12]


def _print_unlinked(unlinked: list) -> None:
    for p in unlinked:
        print(f"  {p}")
    print(f"(this list's digest: {_list_digest(unlinked)} — to push these as they are, on the person's word for THIS "
          f"list: --push --confirm-unlinked {_list_digest(unlinked)})")


def _check(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        body = {"error": r.text[:300]}
    if isinstance(body, dict) and body.get("needs") == "confirm_unlinked":
        # the room's soft graph gate (E3): items with no edges are pushed only on a second confirmation
        unlinked = list(body.get("unlinked") or [])
        items = "\n".join(f"  {p}" for p in unlinked)
        raise SystemExit(
            f"save-folder: NOT pushed. {(body.get('coverage') or {}).get('line', '')}. These items have no edges:\n"
            f"{items}\nRun the graph review round (skill mnem-graph-review) to label and link them, then --push "
            "again. If the batch is thin for a good reason and the person, having seen THIS list, says so, push with "
            f"--confirm-unlinked {_list_digest(unlinked)} (a second confirmation of exactly this list; the room "
            "records it with the push).")
    if r.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        raise SystemExit(f"save-folder: the room refused ({r.status_code}): {body.get('error', body)}")
    return body


def _show_pending(pending: dict) -> list:
    paths = []
    for row in pending.get("rows") or []:
        path = row.get("path")
        paths.append(path)
        print(f"  {row.get('change') or row.get('kind') or '':10s} {path}  {row.get('size') or ''}")
    cov = pending.get("coverage")
    if cov:
        print(f"\nGraph coverage: {cov['line']}.")
        if cov.get("unlinked"):
            print("No edges yet (the graph review round links these before the push):")
            _print_unlinked(cov["unlinked"])
    return paths


def _approve(c, api: str, paths: list, message, identity=None, target=None, unlinked=None) -> dict:
    data = {"expect_paths": "\n".join(paths)}
    if unlinked:
        data["confirm_unlinked"] = "\n".join(unlinked)   # the person's second confirmation, for these items only
    if identity:
        data["identity"] = identity   # the identity the batch was shown under; the room refuses another
    if message:
        data["message"] = message     # else the room uses the message already set on the review sheet
    headers = {"X-Mnem-Target": target} if target else None   # the confirmed card; the room refuses elsewhere
    return _check(c.post(f"{api}/approve", data=data, headers=headers))


def _record_saved(inbox: str, book: str, staged: dict, res: dict) -> int:
    kind, commit = res.get("kind"), res.get("commit_kuri")
    print(f"\nPush: {kind}  commit {commit}")
    if kind != "fast_forward":
        print("Not a clean push — nothing is marked saved. The room's review sheet shows what happened.")
        return 1
    ledger = _load(inbox, LEDGER)
    book_ledger = ledger.setdefault(book, {})
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for path, (rel, digest) in staged.items():
        book_ledger[rel] = {"sha256": digest, "record": path, "commit": commit, "saved_at": now}
    _dump(inbox, LEDGER, ledger)
    review = _load(inbox, REVIEW)
    if review.pop(book, None) is not None:
        _dump(inbox, REVIEW, review)
    print(f"Saved. The inbox's ledger ({LEDGER}) now lists {len(book_ledger)} file(s) for this book.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="save-folder", description=__doc__.split("\n\n")[1])
    ap.add_argument("inbox", help="the local folder to save")
    ap.add_argument("--book", required=True, help="the book's uuid (see GET /api/archives/<archive>/holdings)")
    ap.add_argument("--to", default="/uploads", help="the folder in the book (default /uploads)")
    ap.add_argument("--archive", required=True, help="the archive's name on this machine (see GET /api/archives)")
    ap.add_argument("--room", default=os.environ.get("READING_ROOM_URL", "http://127.0.0.1:8377"),
                    help="the running Reading Room (default $READING_ROOM_URL or http://127.0.0.1:8377)")
    ap.add_argument("-m", "--message", default=None,
                    help="the commit message every reader sees in the feed (default: the one set on "
                         "the review sheet)")
    mode = ap.add_mutually_exclusive_group()
    ap.add_argument("--keep-case", action="store_true",
                    help="keep upper case in folder and file names (for identifiers such as a YouTube id); a name "
                         "that differs from an existing one only in case is refused")
    mode.add_argument("--stage-only", action="store_true", help="stage, show the batch, record it, and stop")
    mode.add_argument("--push", action="store_true",
                      help="upload nothing; push exactly the batch the last --stage-only showed")
    ap.add_argument("--target", default=None,
                    help="the fingerprint of the target card the person confirmed (ops/target-card.py); the room "
                         "refuses every upload and the push if they would land on another chain, book or identity")
    mode.add_argument("--dry-run", action="store_true", help="list what would be uploaded; touch nothing")
    ap.add_argument("--confirm-unlinked", metavar="DIGEST", default=None,
                    help="with --push: the person's SECOND confirmation that the items without edges go as they are "
                         "(the room's soft graph gate). DIGEST is printed beside the list they were shown (at "
                         "--stage-only, or in a refused --push); it confirms exactly that list, and the push stops "
                         "if the list has changed since. The room records it with the push. Never a standing "
                         "answer: one list, on their word")
    a = ap.parse_args(argv)
    if a.confirm_unlinked and not a.push:
        raise SystemExit("save-folder: --confirm-unlinked goes with --push, after the person has seen the batch")

    inbox = os.path.abspath(os.path.expanduser(a.inbox))
    if not os.path.isdir(inbox):
        raise SystemExit(f"save-folder: {inbox} is not a folder")
    room = a.room.rstrip("/")
    api = f"{room}/api/archives/{a.archive}/books/{a.book}"
    # the room's own guard wants a same-origin signal on every write; this client IS the room's origin
    # write=None: a large file (a 600 MB talk) is sent while the room seals and stores it, and it can stop
    # reading for longer than any fixed write timeout; read stays bounded so a dead room still fails
    client = httpx.Client(timeout=httpx.Timeout(30.0, read=1800.0, write=None), transport=WaitForChain(),
                          headers={"Origin": room, **({"X-Mnem-Target": a.target} if a.target else {})})

    if a.push:
        reviewed = _load(inbox, REVIEW).get(a.book)
        if not reviewed:
            raise SystemExit("save-folder: nothing reviewed to push — run with --stage-only first, show "
                             "the person the batch, then --push")
        if not reviewed.get("identity"):
            # a review recorded before the room had identities: nothing to hold the push to — say so
            print("Note: this batch was staged by an older save-folder that recorded no identity, so the "
                  "room cannot check it is pushed as the identity it was shown under. Re-run --stage-only "
                  "to record one.", file=sys.stderr)
        print("Pushing the batch shown at --stage-only"
              + (f", signed by {reviewed['identity']}:" if reviewed.get("identity") else ":"))
        for p in reviewed["paths"]:
            print(f"  {p}")
        with client as c:
            unlinked = None
            if a.confirm_unlinked:
                cov = _check(c.get(f"{api}/pending")).get("coverage") or {}
                unlinked = cov.get("unlinked") or []
                if _list_digest(unlinked) != a.confirm_unlinked.strip():
                    print(f"The items with no edges now ({cov.get('line')}):")
                    _print_unlinked(unlinked)
                    raise SystemExit(
                        f"save-folder: NOT pushed. --confirm-unlinked {a.confirm_unlinked} confirms a list that is "
                        "not the one in the batch now (an item was linked, or another was staged). Show the person "
                        "the list above; on their word, push with its digest.")
                if unlinked:
                    print(f"Second confirmation ({cov.get('line')}): these go with no edges, on the person's word:")
                    for p in unlinked:
                        print(f"  {p}")
            res = _approve(c, api, reviewed["paths"], a.message, reviewed.get("identity"),
                           a.target or reviewed.get("target"), unlinked)
        return _record_saved(inbox, a.book, {p: tuple(v) for p, v in reviewed["staged"].items()}, res)

    base = "/" + a.to.strip("/")
    saved = _load(inbox, LEDGER).get(a.book, {})
    todo = []
    for path, rel in _files(inbox):
        digest = _sha256(path)
        if (saved.get(rel) or {}).get("sha256") == digest:
            continue
        sub = os.path.dirname(rel)
        todo.append((path, rel, f"{base}/{sub}" if sub else base, digest))
    if not todo:
        print("Nothing new to save — every file in the inbox is already in the book.")
        return 0

    print(f"{len(todo)} file(s) to save into {a.archive}/{a.book} under {base}:")
    for _, rel, folder, _ in todo:
        print(f"  {rel}  →  {folder}/")
    if a.dry_run:
        return 0

    staged = {}
    with client as c:
        try:
            _check(c.get(f"{room}/healthz"))
        except httpx.HTTPError as e:
            raise SystemExit(f"save-folder: no Reading Room at {room} ({e}) — start it with "
                             f".venv/bin/readingroom serve")
        for path, rel, folder, digest in todo:
            with open(path, "rb") as f:
                out = _check(c.post(f"{api}/upload", data={"folder": folder, "keep_case": "1" if a.keep_case else ""},
                                    files={"file": (os.path.basename(path), f)}))
            for p in out.get("paths") or []:
                if p in staged:
                    # the room makes names URL-friendly, so `a b.txt` and `a-b.txt` land on one record;
                    # the second upload has just replaced the first in the staged batch
                    raise SystemExit(
                        f"save-folder: {rel!r} and {staged[p][0]!r} both become {p} in the book — rename "
                        f"one and run again. Nothing was pushed; unstage {p} on the review sheet "
                        f"({room}/review/{a.archive}/{a.book}) or re-run after renaming.")
                staged[p] = (rel, digest)
            print(f"  staged {rel} → {', '.join(out.get('paths') or [])}")

        print("\nThe staged batch for this book (everything here is pushed together):")
        pending = _check(c.get(f"{api}/pending"))
        paths = _show_pending(pending)
        identity = pending.get("identity")
        if identity:
            print(f"\nIt will be signed by {identity} ({pending.get('signer') or 'address unknown'}).")
        others = [p for p in paths if p not in staged]
        if others:
            print(f"\nNote: {len(others)} row(s) above were staged before this run (from the browser or "
                  f"an earlier run) and go in the same commit.")

        if a.stage_only or not sys.stdin.isatty():
            review = _load(inbox, REVIEW)
            prior = (review.get(a.book) or {}).get("staged") or {}
            review[a.book] = {"paths": paths, "identity": identity, "target": a.target,
                              "staged": {p: list(v) for p, v in {**prior, **staged}.items() if p in paths},
                              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            _dump(inbox, REVIEW, review)
            print(f"\nStaged, not pushed. To push exactly this batch: --push -m \"<message>\" "
                  f"(or review it at {room}/review/{a.archive}/{a.book})")
            return 0

        if input(f"\nPush these {len(paths)} change(s), signed by your key? [y/N] ").strip().lower() != "y":
            print("Not pushed. The batch stays staged; review it in the browser or run again.")
            return 1
        unlinked = (pending.get("coverage") or {}).get("unlinked") or []
        if unlinked and input(f"{len(unlinked)} item(s) above have no edges (the graph review round links them). "
                              "Push them as they are? [y/N] ").strip().lower() != "y":
            print("Not pushed. Link them (skill mnem-graph-review), then run again.")
            return 1
        res = _approve(c, api, paths, a.message, identity, None, unlinked)
    return _record_saved(inbox, a.book, staged, res)


if __name__ == "__main__":
    sys.exit(main())
