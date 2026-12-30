#!/usr/bin/env python3
"""Keep a version of what you are making, in your own private library: one command, for any tool that can run one.

    .venv/bin/python ops/keep.py save <folder> [--title "Night tram"] [--note "warmer light"] [--tool Cursor] [--render still.png]
    .venv/bin/python ops/keep.py list [<folder>]          the projects, or the versions of the one on this folder
    .venv/bin/python ops/keep.py back <folder> <number> [--to <new folder>]
    .venv/bin/python ops/keep.py waiting                  what a push would send, and what it costs
    .venv/bin/python ops/keep.py push --batch <name> --target <fingerprint>       only on the person's yes to exactly that

It talks to the RUNNING Reading Room (docs/keep-this.md), which is the one writer. `save` never sends anything to the chain. The first save
of a project prints the target card and stops: show it to the person, and on their yes run it again with `--target <fingerprint>`.
Answers: 0 done, 1 refused, 3 the person has to say something first. `--json` prints the room's whole answer.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import quote

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _asleep import WaitForChain  # noqa: E402 - beside this script

ASK = 3


def _size(n: int) -> str:
    for u in ("bytes", "KB", "MB", "GB"):
        if n < 1000 or u == "GB":
            return f"{n:.0f} {u}" if u == "bytes" else f"{n:.1f} {u}"
        n /= 1000
    return ""


class Room:
    def __init__(self, url: str, as_json: bool):
        self.url, self.json = url.rstrip("/"), as_json
        self.c = httpx.Client(timeout=httpx.Timeout(30, read=1800, write=None), headers={"Origin": self.url}, trust_env=False,
                              transport=WaitForChain())

    def ask(self, method: str, path: str, **kw) -> tuple:
        try:
            r = self.c.request(method, self.url + path, **kw)
        except httpx.HTTPError as e:
            raise SystemExit(f"keep: the Reading Room did not answer at {self.url} ({type(e).__name__}). Start it, or give --room") from None
        try:
            body = r.json()
        except ValueError:
            body = {"error": f"the room answered {r.status_code}"}
        return r.status_code < 400, body

    def get(self, path: str) -> dict:
        ok, body = self.ask("GET", path)
        if not ok:
            raise SystemExit(f"keep: {body.get('error')}")
        return body

    def card(self, archive: str, book: str) -> str:
        return self.get(f"/api/archives/{quote(archive)}/books/{quote(book)}/target-card")["markdown"]


def _home(room: Room, archive: str) -> dict:
    homes = [h for h in room.get("/api/keep")["homes"] if archive in ("", h["archive"])]
    if not homes:
        raise SystemExit("keep: this computer is not connected to a mnembyte home with a library" + (f" called {archive}" if archive else ""))
    if len(homes) > 1:
        raise SystemExit("keep: say which home with --archive: " + ", ".join(h["archive"] for h in homes))
    return homes[0]


def _project(room: Room, folder: str) -> dict:
    want = os.path.realpath(os.path.expanduser(folder))
    for p in room.get("/api/keep")["projects"]:
        one = room.get(f"/api/keep/{quote(p['archive'])}/{p['project']}")
        if one["folder"] and os.path.exists(want) and os.path.exists(one["folder"]) and os.path.samefile(one["folder"], want):
            return one
    raise SystemExit(f"keep: nothing was kept of {want}")


def _cost(c: dict) -> str:
    return c.get("problem") or f"fee about {c['fee']}; your key has {c['balance'] or 'an amount that could not be read'}"


def save(room: Room, a) -> int:
    folder = os.path.abspath(os.path.expanduser(a.folder))
    known = [p for p in room.get("/api/keep")["projects"]] if not a.archive else []
    archive = a.archive or next((p["archive"] for p in known if room.get(f"/api/keep/{quote(p['archive'])}/{p['project']}")["folder"] == os.path.realpath(folder)), "")
    h = _home(room, archive)
    data = {"folder": folder, "title": a.title, "notes": a.note, "tool": a.tool, "render": os.path.abspath(os.path.expanduser(a.render)) if a.render else "",
            "full_render": "yes" if a.full_render else "", "not_secret": a.not_secret or []}
    if a.leave_out is not None:
        data["leave_out"] = a.leave_out or [""]
    ok, r = room.ask("POST", f"/api/archives/{quote(h['archive'])}/books/{quote(h['book'])}/keep", data=data,
                     headers={"X-Mnem-Target": a.target} if a.target else {})
    if room.json:
        print(json.dumps(r, indent=1, ensure_ascii=False))
    if not ok and r.get("target_required"):
        if not room.json:
            print(room.card(h["archive"], h["book"]))
        print("\nNothing was kept yet. Show the person this card. On their yes, run the same command again with --target <the fingerprint>.", file=sys.stderr)
        return ASK
    if not ok:
        print(f"keep: {r.get('error')}", file=sys.stderr)
        for s in r.get("secrets") or []:
            print(f"  {s['file']}{':' + str(s['line']) if s['line'] else ''}  {s['kind']}  (id {s['id']})", file=sys.stderr)
        if r.get("secrets"):
            print("Only when the PERSON says that one is not a secret: --not-secret <id>", file=sys.stderr)
        return ASK if r.get("secrets") else 1
    if not room.json:
        c = r["changed"]
        print(f"Kept version {r['number']} of {r['title']}: {r['files']} files. Added to the library: {r['new_files']} ({_size(r['new_bytes'])}), the render's preview included.")
        print(f"  {len(c['changed'])} changed, {len(c['added'])} added, {len(c['removed'])} gone since the version before.")
        if r["left_out"]:
            print("  Left out: " + ", ".join(f"{x['path']} ({x['why']})" for x in r["left_out"][:12]) + (" …" if r["left_out_count"] > 12 else ""))
        for x in r["leave_out_unmatched"]:
            print(f"  NOT LEFT OUT: nothing in the project is called {x!r}. If it was kept by mistake, take this version off what waits before you push.")
        for x in r["partly_checked"][:12]:
            print(f"  Only partly checked for secrets: {x['path']} ({x['why']})")
        if r["partly_checked_count"] > 12:
            print(f"  … and {r['partly_checked_count'] - 12} more only partly checked")
        if r["making_gaps"]:
            print("  The making record has open questions: " + (", ".join(r["making_gaps"]["unlisted"]) or "not everything could be compared") + f"  {room.url}/making/{r['project']}")
        if not r["taken_down"]["asked"]:
            print("  " + r["taken_down"]["note"])
        print(f"  {room.url}{r['page']}\n  It waits on this computer. A push would now cost: {_cost(r['cost'])}")
    return 0


def listing(room: Room, a) -> int:
    r = _project(room, a.folder) if a.folder else room.get("/api/keep")
    if room.json:
        print(json.dumps(r, indent=1, ensure_ascii=False))
    elif a.folder:
        for v in r["versions"]:
            print(f"{v['number']:>5}  {v['saved_at']}  {v['files']:>5} files  {_size(v['only_here']):>9} only here  {'waits' if v['state'] == 'waiting' else 'kept '}  {v['notes']}")
        for s in r["strange"]:
            print(f"{s['number']:>5}  not given back: {s['why']}")
        print(f"{_size(r['space']['bytes'])} in all; {_size(r['space']['if_nothing_were_shared'])} if nothing were shared")
    else:
        for p in r["projects"]:
            print(f"{p['title']}: {p['versions']} versions, {_size(p['bytes'])}, {p['waiting']} waiting  {room.url}/keep/{p['archive']}/{p['project']}")
    return 0


def back(room: Room, a) -> int:
    p = _project(room, a.folder)
    ok, r = room.ask("POST", f"/api/keep/{quote(p['archive'])}/{p['project']}/bring-back",
                     data={"number": a.number, "to": os.path.abspath(os.path.expanduser(a.to)) if a.to else ""})
    print(json.dumps(r, indent=1, ensure_ascii=False) if room.json else f"Version {r['number']} is in {r['folder']}, exactly as it was kept." if ok else f"keep: {r.get('error')}")
    return 0 if ok else 1


def waiting(room: Room, a) -> int:
    h = _home(room, a.archive)
    w = room.get(f"/api/keep/{quote(h['archive'])}/waiting")
    if room.json:
        print(json.dumps(w, indent=1, ensure_ascii=False))
        return 0
    if not w["batch"]:
        print("Nothing waits.")
        return 0
    for v in w["versions"]:
        print(f"  {v['title']}, version {v['number']}{': ' + v['notes'] if v['notes'] else ''}")
    for o in w["others"]:
        print(f"  {o}")
    print(f"{w['changes']} changes, signed as {w['identity']}. {_cost(w['cost'])}\n")
    print(room.card(h["archive"], h["book"]))
    print(f"\nShow the person this. On their yes to it: push --batch {w['batch']} --target <the fingerprint>")
    return 0


def push(room: Room, a) -> int:
    h = _home(room, a.archive)
    ok, r = room.ask("POST", f"/api/archives/{quote(h['archive'])}/books/{quote(h['book'])}/keep-push", data={"batch": a.batch}, headers={"X-Mnem-Target": a.target})
    if room.json:
        print(json.dumps(r, indent=1, ensure_ascii=False))
    elif ok:
        print(r["note"] + (f"\nCommit {r['commit']}" if r["commit"] else ""))
    if not ok:
        print(f"keep: {r.get('error')}", file=sys.stderr)
    return 0 if ok and not r["not_heard"] else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="keep", description=__doc__.split("\n\n")[0])
    ap.add_argument("--room", default=os.environ.get("READING_ROOM_URL", "http://127.0.0.1:8377"), help="the running Reading Room")
    ap.add_argument("--json", action="store_true", help="print the room's whole answer")
    ap.add_argument("--archive", default="", help="which mnembyte home, when this computer has several")
    sub = ap.add_subparsers(dest="what", required=True)
    s = sub.add_parser("save", help="keep the folder as the project's next version")
    s.add_argument("folder")
    s.add_argument("--title", default="", help="what you are making (asked for the first version; else the folder's name)")
    s.add_argument("--note", default="", help="what this version is")
    s.add_argument("--tool", default="", help="what it was made with")
    s.add_argument("--render", default="", help="a picture, film or sound of it; a small preview is kept")
    s.add_argument("--full-render", action="store_true", help="keep the render whole")
    s.add_argument("--leave-out", nargs="*", default=None, metavar="PATH", help="files or folders in the project to leave out, from now on; a full path or a path in the project (none given: leave out nothing)")
    s.add_argument("--not-secret", nargs="*", metavar="ID", help="only on the person's word: this finding is not a secret")
    s.add_argument("--target", default="", help="the target card's fingerprint the person said yes to; asked for once in a project")
    s.set_defaults(go=save)
    s = sub.add_parser("list", help="the projects, or one project's versions")
    s.add_argument("folder", nargs="?", default="")
    s.set_defaults(go=listing)
    s = sub.add_parser("back", help="get a version back, in a new folder")
    s.add_argument("folder")
    s.add_argument("number", type=int)
    s.add_argument("--to", default="")
    s.set_defaults(go=back)
    sub.add_parser("waiting", help="what a push would send, and what it costs").set_defaults(go=waiting)
    s = sub.add_parser("push", help="send exactly what `waiting` showed, on the person's yes")
    s.add_argument("--batch", required=True)
    s.add_argument("--target", required=True)
    s.set_defaults(go=push)
    a = ap.parse_args(argv)
    return a.go(Room(a.room, a.json), a)


if __name__ == "__main__":
    raise SystemExit(main())
