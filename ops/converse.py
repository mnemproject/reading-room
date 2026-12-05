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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from readingroom import usage as U  # noqa: E402 — the repo's own module, found from the script's own folder

REVIEW = ".converse-review.json"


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


def _ok(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        body = {"error": r.text[:300]}
    if r.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        sys.exit(f"refused ({r.status_code}): {body.get('error') if isinstance(body, dict) else body}")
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
    s = sub.add_parser("stage"); s.add_argument("key"); s.add_argument("path")
    u = sub.add_parser("push"); u.add_argument("-m", "--message", required=True)
    o = sub.add_parser("done"); o.add_argument("key")
    x = sub.add_parser("actions"); x.add_argument("--since", default="")
    a = ap.parse_args(argv)
    room = a.room.rstrip("/")
    base = f"{room}/api/conversation"
    c = httpx.Client(timeout=httpx.Timeout(30.0, read=600.0), headers={"Origin": room})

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
            for w in s_.get("persons_words_name_other_chains") or []:
                print(f"  NOTE: this record carries your own words in exchange {w['exchange']}, verbatim, and "
                      f"they name another chain ({', '.join(g[:10] + '…' for g in w['names'])}); "
                      "that chain's operator does not see this record, but this one's does")
        for sk in out.get("skip") or []:
            print(f"not saved on {sk['genesis'][:10]}…: {sk['reason']}")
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
