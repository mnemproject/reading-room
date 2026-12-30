#!/usr/bin/env python3
"""Keep a conversation in the principal book of every chain it worked on, through the RUNNING Reading Room
(readingroom/conversation.py).

The Reading Room works with any chain and any channel. A conversation is saved to the principal book of the
operator on each chain it did room work on (an action whose target is a metarium:// URI into that chain's books);
one that worked on no chain the room holds is not saved. The agent composes the `conversation` record (yettagam
YIP-0033) as it works and drives this script. The person never has to.

    converse.py where                       the chains this room holds, and the principal book each record goes to
    converse.py path "<title>" [--at ISO] [--parent PATH]
                                            propose a date-sharded path → SHOW it, get their yes; a sub-session
                                            passes its parent's path and nests under it
    converse.py draft <record.json>         measure its token usage from this session's transcript, fill it in,
                                            check + keep the whole conversation (every exchange; nothing sealed),
                                            and say where a save would put it — or that it would not be saved
    converse.py usage <record.json | key>   the usage a draft would carry now (window, then each exchange),
                                            measured and printed, nothing kept
    converse.py report [--archive A] [--by actant|agent|model|month|day] [--since D] [--until D] [--json]
                                            what the SAVED records carry, summed: one chain's principal book
                                            with --archive, else every chain this room holds (local only)
    converse.py drafts                      the kept conversations
    converse.py output <key> --command "<cmd>" [--exit N] [--duration S] [--cwd DIR] < output.txt
    converse.py output <key> --cast <file.cast>
                                            attach one terminal output to the draft: the ROOM gates it (refused
                                            outright if it touched key material, secrets redacted, cut to 200+200
                                            lines) and prints its id; tag the action `[output <id>]` at the END
                                            of its outcome. `outputs <key>` lists them, `--drop <id>` drops one
    converse.py output <key> --from-panel [--prompt REGEX] < tab.txt
                                            a Terminal-panel tab the PERSON named at save: split by prompt into one
                                            output per command, each gated by the room; prints only a summary per
                                            command (never the text). Record a command instead with ops/rec.py
    converse.py stage <key> <path>          on "save" / "archive it": one record per chain, staged ONCE in each
                                            chain's principal book, then show every batch
    converse.py push -m "<their message>"   on their word: push EXACTLY the batches `stage` showed
    converse.py done <key>                  retire the drafts once the pushes are anchored (push does this when it can)
    converse.py actions [--since ISO]       the room actions drafts did (pushes and the reads behind them), in the
                                            record's action shape: fold them into the exchange that did them

`stage` records the batches it showed in `<inbox>/.converse-review.json`; `push` sends only those sets (the room's
`expect_paths` guard refuses if anything else was staged in a principal book since). The room is the one writer.

Optional settings come from `.mnem/conversations.json` at the repo root, when there is one: `room`, `inbox`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _asleep import WaitForChain  # noqa: E402 - beside this script
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from readingroom import usage as U  # noqa: E402 — the repo's own module, found from the script's own folder

REVIEW = ".converse-review.json"

from readingroom.termout import PANEL_PROMPT, scrub_deep, split_panel  # noqa: E402,F401 — the room's own


def _cfg() -> dict:
    here = os.getcwd()
    while True:
        p = os.path.join(here, ".mnem", "conversations.json")
        if os.path.exists(p):
            with open(p) as f:
                cfg = json.load(f)
            if cfg.get("inbox") and not os.path.isabs(cfg["inbox"]):
                cfg["inbox"] = os.path.join(here, cfg["inbox"])      # the repo root's, wherever this runs from
            return cfg
        up = os.path.dirname(here)
        if up == here:
            return {}
        here = up


def _temp_roots() -> list:
    import tempfile
    roots = {tempfile.gettempdir(), os.environ.get("TMPDIR") or "", "/tmp", "/private/tmp"}
    return [os.path.realpath(r) for r in roots if r]


def _in_temp(path: str) -> bool:
    real = os.path.realpath(path)
    return any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in _temp_roots())


def _discard(path: str) -> None:
    """Remove a file the agent handed over, but only a scratch file: its real path is under a temp folder AND so is
    the folder it sits in (a symlink in home that points into temp is not scratch), and it does not name key material
    (the same rule `_take` applies before reading). Anything else is left alone: `--delete` is for the agent's own
    scratch files, never a way to remove a file by name."""
    from readingroom.termout import _KEY_COMMAND
    if not path or _KEY_COMMAND.search(path) or _KEY_COMMAND.search(os.path.realpath(path)):
        return
    if _in_temp(path) and _in_temp(os.path.dirname(os.path.abspath(path))):
        try:
            os.remove(path)
        except OSError:
            pass


def _discard_all(paths: list, delete: bool) -> None:
    if delete:
        for p in paths:
            _discard(p)


def _clean(record: dict) -> dict:
    """The record with lone surrogates replaced, once, AFTER `usage.fill` (which copies strings out of a transcript):
    the same copy is posted and printed, so nothing after the post can fail to encode either."""
    try:
        return scrub_deep(record)
    except ValueError as e:
        sys.exit(f"record refused: {e}")


def _take(path: str, delete: bool) -> str:
    """The text of a file the agent wrote, as UTF-8 (bad bytes replaced). Refuses a path that names key material
    (the vault, a keyring, join-keys.json, key backups, a recovery-words file: the room's own rule, termout's). With
    `delete` the file is removed as soon as it is read, even if it cannot be read, so a refusal, a crash or a
    failed request never leaves raw, ungated output lying around. Any problem is a one-line refusal naming the path."""
    from readingroom.termout import _KEY_COMMAND
    if _KEY_COMMAND.search(os.path.realpath(path)) or _KEY_COMMAND.search(path):
        sys.exit(f"refusing to read {path}: it names key material (the vault, a keyring, a key file or backup)")
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", errors="replace")
    except OSError as e:
        sys.exit(f"cannot read {path}: {e.strerror or e}")
    finally:
        if delete:
            _discard(path)


def _ok(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        body = {"error": r.text[:300]}
    if r.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        why = (body.get("error") or body.get("detail")) if isinstance(body, dict) else body
        sys.exit(f"refused ({r.status_code}): {why}")
    return body


def _route(route: dict) -> str:
    if route.get("nothing"):
        lines = ["not saved: it worked on no chain this room holds"]
    else:
        lines = ["a save puts it in:"]
        for r in route["save"]:
            lines.append(f"  {r['archive']} ({r['genesis'][:10]}…) as {r.get('identity')}, principal "
                         f"ch{r.get('principal_channel')} · exchanges {r['exchanges']}"
                         + (f" · ERROR {r['error']}" if r.get("error") else ""))
    for s in route.get("skip") or []:
        lines.append(f"  skipped {s['genesis'][:10]}… (ch{s['channels']}): {s['reason']}")
    return "\n".join(lines)


def _report(out: dict) -> str:
    where = (f"{out['archive']}'s principal book (ch{out.get('channel')})" if out.get("archive")
             else "every chain this room holds (local view, shared exchanges once)")
    span = " · ".join(x for x in (f"since {out['since']}" if out.get("since") else "",
                                  f"until {out['until']}" if out.get("until") else "") if x)
    lines = [f"usage in {where}" + (f" · {span}" if span else ""),
             f"{out['records']} record(s), {out['unmeasured']} without usage · "
             + U.summary({"totals": out["totals"], "prices": ", ".join(out.get("prices") or []) or "—",
                          "unpriced": out.get("unpriced")}).removeprefix("usage: ")]
    keys = [k for k in ("identity", "agent", "model", "month", "day") if out["rows"] and k in out["rows"][0]]
    for r in out["rows"]:
        cost = f"${r[U.COST] / 1e6:>10,.2f}" if U.COST in r else "  unpriced "
        name = "  ".join(f"{str(r[k]):18}" for k in keys)
        lines.append(f"  {name} {r['replies']:6} replies {r['input'] + r['cache_write'] + r['cache_read']:>14,} in "
                     f"{r['output']:>11,} out  {cost}")
    for a_, e in (out.get("errors") or {}).items():
        lines.append(f"  {a_}: not read ({e})")
    return "\n".join(lines)


def main(argv=None) -> int:
    cfg = _cfg()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--room", default=os.environ.get("READINGROOM_URL") or cfg.get("room", "http://127.0.0.1:8377"))
    ap.add_argument("--inbox", default=cfg.get("inbox") or os.path.join(os.path.expanduser("~"), ".mnem-converse"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("where")
    p = sub.add_parser("path"); p.add_argument("title"); p.add_argument("--at")
    p.add_argument("--parent", default="", help="the conversation path of the session that started this one: "
                   "the path nests under it, at <parent>/sessions/<HHMM>-<slug>.yobj")
    d = sub.add_parser("draft"); d.add_argument("record")
    d.add_argument("--no-usage", action="store_true", help="keep the record's usage as it is (do not measure)")
    g = sub.add_parser("usage"); g.add_argument("record", help="a record file, or the key of a kept draft")
    r_ = sub.add_parser("report"); r_.add_argument("--archive", default="")
    r_.add_argument("--by", default="actant", choices=list(U.BY))
    r_.add_argument("--since", default=""); r_.add_argument("--until", default="")
    r_.add_argument("--json", action="store_true")
    sub.add_parser("drafts")
    op = sub.add_parser("output"); op.add_argument("key"); op.add_argument("--command", default="")
    op.add_argument("--exit", type=int); op.add_argument("--duration", type=float); op.add_argument("--cwd", default="")
    op.add_argument("--cast", help="a recorded asciicast v2 file (ops/rec.py); its timing is kept when the gate allows")
    op.add_argument("--file", help="the command's output, read from this file instead of stdin")
    op.add_argument("--command-file", dest="command_file",
                    help="the command itself, read from a file the agent wrote with a FILE tool (so no shell ever "
                         "parses it a second time); the same file is what the agent runs with `sh`")
    op.add_argument("--from-panel-file", dest="from_panel_file",
                    help="a Terminal-panel tab's text, read from this file (written with a FILE tool, never through a "
                         "shell: the text is the person's and may contain anything)")
    op.add_argument("--delete", action="store_true",
                    help="remove the --file / --from-panel-file / --cast file once it is read, whatever the room answers")
    op.add_argument("--drop", help="drop this output id instead of adding one")
    op.add_argument("--from-panel", action="store_true",
                    help="stdin is a Terminal-panel tab's text: split it by prompt, one output per command")
    op.add_argument("--prompt", default=PANEL_PROMPT, help="the regex a prompt line matches; group `cmd` is the command")
    ol = sub.add_parser("outputs"); ol.add_argument("key")
    s = sub.add_parser("stage"); s.add_argument("key"); s.add_argument("path")
    u = sub.add_parser("push"); u.add_argument("-m", "--message", required=True)
    o = sub.add_parser("done"); o.add_argument("key")
    x = sub.add_parser("actions"); x.add_argument("--since", default="")
    a = ap.parse_args(argv)
    if a.cmd == "output":
        files = [x for x in (a.file, a.from_panel_file, a.cast, a.command_file) if x]

        def usage(msg: str):
            if a.delete:                       # a usage error must not leave the agent's scratch files behind
                for f in files:
                    _discard(f)
            sys.exit(msg)
        modes = [bool(a.drop), bool(a.from_panel or a.from_panel_file), bool(a.cast), bool(a.file)]
        if sum(modes) > 1:
            usage("give one of --drop, --from-panel / --from-panel-file, --cast, --file")
        if a.command_file and (a.command or a.cast or a.drop or a.from_panel or a.from_panel_file):
            usage("--command-file goes with the command's output (--file or stdin), and not with --command")
        if a.delete and not files:
            usage("--delete needs --file, --from-panel-file, --cast or --command-file: it removes what it reads")
        if a.delete:
            bad = [f for f in files if not _in_temp(f)]
            if bad:
                usage(f"--delete only removes files under a temp folder, not {bad[0]}")
    room = a.room.rstrip("/")
    base = f"{room}/api/conversation"
    c = httpx.Client(timeout=httpx.Timeout(30.0, read=600.0), headers={"Origin": room}, transport=WaitForChain())

    if a.cmd == "where":
        print(json.dumps(_ok(c.get(f"{base}/where")), indent=2))
    elif a.cmd == "actions":
        print(json.dumps(_ok(c.get(f"{room}/api/draft-actions", params={"since": a.since}))["actions"], indent=2))
    elif a.cmd == "path":
        at = a.at or datetime.now(timezone.utc).isoformat()
        print(_ok(c.post(f"{base}/propose-path", json={"at": at, "title": a.title,
                                                              "parent": a.parent}))["path"])
    elif a.cmd == "draft":
        with open(a.record, encoding="utf-8") as f:
            record = json.load(f)
        if not a.no_usage:
            try:
                record = U.fill(record)
            except U.UsageError as e:
                sys.exit(f"usage not measured: {e}")
        record = _clean(record)                 # a JSON `\ud83d` escape cannot be encoded: httpx raised before the request left
        out = _ok(c.post(f"{base}/draft", json={"record": record}))
        print(f"kept: {out['key']} · {out['exchanges']} exchange(s) · {out['edges']} edge(s)\n"
              f"{U.summary(record.get('usage'))}\n{_route(out['route'])}")
    elif a.cmd == "report":
        params = {"by": a.by, "since": a.since, "until": a.until}
        out = _ok(c.get(f"{room}/api/archives/{a.archive}/usage" if a.archive else f"{room}/api/usage",
                        params=params))
        if a.json:
            print(json.dumps(out, indent=2))
        else:
            print(_report(out))
    elif a.cmd == "usage":
        if os.path.exists(a.record):
            with open(a.record, encoding="utf-8") as f:
                record = json.load(f)
        else:
            record = _ok(c.get(f"{base}/draft", params={"key": a.record}))["record"]
        try:
            m = U.measure(record)
        except U.UsageError as e:
            sys.exit(f"usage not measured: {e}")
        print(U.summary(m["usage"]))
        for n, xu in sorted(m["exchanges"].items()):
            print(f"  exchange {n}: " + U.summary(xu).removeprefix("usage: "))
            for r in xu["by"]:
                cost = f" · ${r[U.COST] / 1e6:,.4f}" if U.COST in r else " · unpriced"
                print(f"      {r['agent']:12} {r['model']:22} {r['replies']:4} replies · "
                      f"{r['input'] + r['cache_write'] + r['cache_read']:>12,} in · {r['output']:>9,} out{cost}")
    elif a.cmd == "output" and (a.from_panel or a.from_panel_file):
        try:
            text = _take(a.from_panel_file, a.delete) if a.from_panel_file else sys.stdin.buffer.read().decode(
                "utf-8", errors="replace")
            r = c.post(f"{base}/outputs/panel",
                       json={"key": a.key, "text": text, **({"prompt": a.prompt} if a.prompt != PANEL_PROMPT else {})})
            out = _ok(r)
            for row in out["outputs"]:
                if row.get("refused"):
                    # why, never what: neither the command nor its output is repeated, as either may be the reason
                    print(f"refused  ({row['refused']})")
                else:
                    red = sum((row.get("counts") or {}).values())
                    print(f"{row['id']}  $ {row['command']}  ·  {row['size']} bytes"
                          + (f"  ·  {red} redacted" if red else ""))
            print("tag each kept output on its action as [output <id>]; the panel's text is not repeated here")
        finally:
            _discard_all(files, a.delete)       # whatever happened above, no scratch file is left behind
    elif a.cmd == "output":
        try:
            if a.drop:
                print(json.dumps(_ok(c.delete(f"{base}/outputs/{a.drop}", params={"key": a.key}))))
            else:
                command = _take(a.command_file, a.delete).strip("\n") if a.command_file else a.command
                form = {"key": a.key, "command": command, "cwd": a.cwd}
                if a.exit is not None:
                    form["exit"] = a.exit
                if a.duration is not None:
                    form["duration_s"] = a.duration
                if a.cast:
                    form["cast"] = _take(a.cast, a.delete)
                elif a.file:
                    form["text"] = _take(a.file, a.delete)
                else:
                    form["text"] = sys.stdin.buffer.read().decode("utf-8", errors="replace")
                m = _ok(c.post(f"{base}/outputs", json=form))
                red = sum((m.get("counts") or {}).values())
                cut = m.get("truncated") or {}
                print(f"{m['id']}  $ {m['command'] or '(no command)'}  ·  {m['size']} bytes"
                      + (f"  ·  {red} redacted" if red else "")
                      + (f"  ·  cut from {cut['lines']} lines" if cut.get("kept_tail") else "")
                      + f"\ntag the action's outcome with: [output {m['id']}]")
        finally:
            _discard_all(files, a.delete)       # e.g. a refused command file must not strand the output file
    elif a.cmd == "outputs":
        for m in _ok(c.get(f"{base}/outputs", params={"key": a.key}))["outputs"]:
            print(f"{m['id']}  $ {m['command'] or ''}  ·  {m['size']} bytes  ·  {m.get('timing')}")
    elif a.cmd == "drafts":
        for x in _ok(c.get(f"{base}/drafts"))["drafts"]:
            print(f"{x.get('key')}  ·  {x.get('exchanges')} exchange(s)  ·  {x.get('label') or ''}"
                  + ("  ·  staged" if x.get("staged_at") else ""))
    elif a.cmd == "stage":
        review = os.path.join(a.inbox, REVIEW)
        if os.path.exists(review):
            with open(review) as f:
                prev = json.load(f)
            if prev.get("key") != a.key and prev.get("batches"):
                sys.exit(f"the batches staged for {prev.get('key')} are not pushed yet ({review}) — push them first")
        # measure once more: the replies since the last draft (this save's own work included) belong to this
        # window, and the window closes where the measurement ends, so the next window starts there
        closed_at = None
        body = c.get(f"{base}/draft", params={"key": a.key})
        record = body.json().get("record") if body.status_code == 200 else None
        if isinstance(record, dict) and not body.json().get("staged_at"):
            try:
                record = U.fill(record)
            except U.UsageError as e:
                sys.exit(f"usage not measured: {e}")
            record = _clean(record)
            _ok(c.post(f"{base}/draft", json={"record": record}))
            closed_at = record["usage"].get("measured_at")
            print(U.summary(record.get("usage")))
        out = _ok(c.post(f"{base}/stage", json={"key": a.key, "path": a.path,
                                                **({"closed_at": closed_at} if closed_at else {})}))
        batches = [{"archive": s_["archive"], "book": s_["book"], "identity": s_.get("identity"),
                    "paths": s_["staged"]} for s_ in out["saved_to"]]
        os.makedirs(a.inbox, exist_ok=True)
        with open(review, "w") as f:                       # written first: what is staged is never forgotten
            json.dump({"key": out["key"], "batches": batches}, f, indent=2)
        for s_ in out["saved_to"]:
            print(f"staged in {s_['archive']}'s principal book {s_['book']} (ch{s_['channel']}, as "
                  f"{s_['identity']}; {s_['exchanges']} exchange(s)) — the batch a push would send:")
            r = c.get(f"{room}/api/archives/{s_['archive']}/books/{s_['book']}/pending")
            rows = r.json().get("rows", []) if r.status_code == 200 else [{"path": p_} for p_ in s_["staged"]]
            for row in rows:
                print(f"  {row.get('kind', 'add'):6} {row['path']}")
            info = out.get("outputs_info") or {}
            for oid, rel in (out.get("outputs", {}).get(s_["genesis"]) or {}).items():
                i = info.get(oid) or {}
                red = sum((i.get("counts") or {}).values())
                cutn = i.get("truncated") or {}
                print(f"  output {oid} → {rel}  ·  {i.get('size', '?')} bytes"
                      + (f"  ·  {red} redacted ({', '.join(f'{k} {v}' for k, v in sorted(i['counts'].items()))})" if red else "")
                      + (f"  ·  cut from {cutn['lines']} lines" if cutn.get("kept_tail") else "")
                      + ("  ·  timing dropped" if i.get("timing") == "none" and i.get("from_cast") else ""))
            for w in s_.get("persons_words_name_other_chains") or []:
                print(f"  NOTE: this record carries your own words in exchange {w['exchange']}, verbatim, and "
                      f"they name another chain ({', '.join(g[:10] + '…' for g in w['names'])}); "
                      "that chain's operator does not see this record, but this one's does")
        for sk in out.get("skip") or []:
            print(f"not saved on {sk['genesis'][:10]}…: {sk['reason']}")
        if out.get("outputs_dropped"):
            print(f"outputs not staged (their actions are in no chain's record): {', '.join(out['outputs_dropped'])}")
        if out.get("outputs_untagged"):
            print(f"outputs not staged (no action tags them): {', '.join(out['outputs_untagged'])}")
        print("\npush it on the person's word:  ops/converse.py push -m \"<their message>\"")
    elif a.cmd == "push":
        review = os.path.join(a.inbox, REVIEW)
        with open(review) as f:
            rv = json.load(f)
        for b in list(rv["batches"]):
            if not b.get("paths"):
                print(f"{b['archive']}: dropped: its review names no paths, and an empty review approves nothing")
                rv["batches"].remove(b)
                with open(review, "w") as f:
                    json.dump(rv, f, indent=2)
                continue
            r = c.post(f"{room}/api/archives/{b['archive']}/books/{b['book']}/approve",
                       data={"message": a.message, "expect_paths": "\n".join(b["paths"]), "expect_required": "1",
                             **({"identity": b["identity"]} if b.get("identity") else {})})
            try:
                out = r.json()
            except ValueError:
                out = {"error": r.text[:300]}
            if r.status_code == 200 and out.get("kind") == "fast_forward":
                print(f"{b['archive']}: pushed {out.get('commit_kuri')}")
                rv["batches"].remove(b)
                with open(review, "w") as f:                # a pushed batch is never sent twice
                    json.dump(rv, f, indent=2)
            elif out.get("needs") == "confirm_unlinked":
                # the soft graph gate (E3). A conversation record and what it files under /conversations/ are not
                # intake and never meet it, so this batch holds something else: it goes through its own intake
                print(f"{b['archive']}: NOT pushed: {(out.get('coverage') or {}).get('line')}; these are not "
                      f"conversation records and have no edges: {', '.join(out.get('unlinked') or [])}. Push them "
                      "through their own intake (graph review round, then its push), not with the conversation")
            else:
                print(f"{b['archive']}: NOT pushed ({r.status_code}): "
                      + json.dumps({k: out.get(k) for k in ("error", "kind", "conflicts", "state_warning")
                                    if out.get(k)}))
        if rv["batches"]:
            print(f"\n{len(rv['batches'])} batch(es) left in {review}; push again once the refusal is dealt with")
            return 1
        os.remove(review)
        r = c.post(f"{base}/done", json={"key": rv["key"]})
        print(f"drafts retired: {rv['key']}" if r.status_code == 200
              else f"pushed; retire the drafts once anchored: ops/converse.py done {rv['key']} "
                   f"({r.json().get('error')})")
    elif a.cmd == "done":
        _ok(c.post(f"{base}/done", json={"key": a.key}))
        print(f"drafts retired: {a.key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
