#!/usr/bin/env python3
"""Make a bookmark record (docs/bookmark-build-plan.md).

  new   FOLDER [--id ID]        create FOLDER/content/ and FOLDER/answers.json (the what/why/who/how/when/where to fill)
  build FOLDER [--rpc URL]      fingerprint every file under content/, merge answers.json, validate, write bookmark.yobj
                                (--rpc fills answers.encounter from the chain's latest finalized block when it is empty)
  check FILE [--folder FOLDER]  validate a bookmark.yobj; with --folder, also each content file's size and CID

Writes only inside FOLDER. Uploading is the room's job: put bookmark.yobj and content/ into the book with
ops/save-folder.py (the types first: POST …/bookmark-types).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from readingroom import bookmark as B  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new"); n.add_argument("folder"); n.add_argument("--id")
    b = sub.add_parser("build"); b.add_argument("folder"); b.add_argument("--rpc")
    c = sub.add_parser("check"); c.add_argument("file"); c.add_argument("--folder")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "new":
            f = Path(a.folder)
            (f / B.CONTENT_DIR).mkdir(parents=True, exist_ok=True)
            ans = f / "answers.json"
            if ans.exists():
                print(f"{ans} exists; left as it is")
            else:
                t = json.loads(json.dumps(B.ANSWERS_TEMPLATE))
                t["id"] = a.id or f.name
                ans.write_text(json.dumps(t, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"wrote {ans}: fill it in, put the files under {f / B.CONTENT_DIR}/, then build")
        elif a.cmd == "build":
            f = Path(a.folder)
            answers = json.loads((f / "answers.json").read_text(encoding="utf-8"))
            enc = answers.get("encounter") or {}
            if a.rpc and not (str(enc.get("block_hash", "")).startswith("0x") and enc.get("block_number")):
                answers["encounter"] = B.finalized_encounter(a.rpc)
            rec = B.build(f, answers)
            out = B.write(f, rec)
            print(f"wrote {out}: {len(rec['content'])} file(s), valid")
        else:
            rec = json.loads(Path(a.file).read_text(encoding="utf-8"))
            B.check(rec, folder=Path(a.folder) if a.folder else None)
            print(f"{a.file}: valid" + (" and every file matches" if a.folder else ""))
    except B.BookmarkError as e:
        print(f"bookmark: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
