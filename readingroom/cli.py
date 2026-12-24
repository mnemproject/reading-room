"""`mnem` — the Reading Room from a terminal.

THE SAME LOGIC THE WEB UI USES, with the HTTP layer left off. Every command here calls the services in
`readingroom/*.py` that `*_api.py` wraps for the browser, built through the SAME `wiring.Core` the server
builds them through; there is no second copy of the operator lifecycle and there must never be one. A
command that needs behaviour the web has is a command that calls the same method, or a gap in that
service — never a reimplementation beside it.

NO INTELLIGENCE, and that is a design constraint rather than an omission: no model, no agent loop, no
daemon, no background poll. Every act is a verb the operator typed, and every wait is theirs.

WHY IT LIVES IN THIS REPO. A standalone tool would have to copy `books`/`staging`/`session`/`identity`
or re-bridge to them, and would then grow a second operator lifecycle that drifts. Packaging — a released
CLI cannot assume a sibling `MNEM_ARCHIVIST_ROOT` checkout — is a distribution concern of the entry point
and of nothing below it. See docs/cli-build-plan.md.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from .wiring import Config, Core

#: A door gets this long to answer. Short, because `doctor` is what an operator runs when something is
#: already wrong and a diagnostic that hangs is one more thing to diagnose.
_DIAL_TIMEOUT = 5.0

OPEN, PENDING, SHUT = "open", "pending", "shut"


def _out(obj: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, sort_keys=True, default=str))
    elif isinstance(obj, str):
        print(obj)
    else:
        print(json.dumps(obj, indent=2, sort_keys=True, default=str))


# ---- doctor ------------------------------------------------------------------------------------------
#
# EVERY DOOR IS A STATE, NEVER A TRACEBACK. This is the command an operator runs when something is wrong,
# so it is the one command that must not fail: a missing checkout, an unreachable index, an absent vault
# and a chain that will not answer are all ANSWERS here, each with the thing that supplies it named. A
# doctor that raises has told the operator only that it, too, is broken.
#
# AND EVERY DOOR IS KNOCKED ON. The first cut printed `ok` for the index, the media store and the relay
# by testing that a STRING for each was present in `join-response.json` — so a 500-storming index, an
# expired relay bearer and dead DNS all read as three open doors. That is worse than not asking: an
# operator debugging a dead index is told the index is fine and goes looking somewhere else. A door is
# open when something at the other end ANSWERED, and nothing else earns the word.


def _probe(name: str, fn) -> dict:
    """One door, reported. Never raises — the failure IS the reading, and the reason is the useful half."""
    try:
        state, detail = fn()
        return {"door": name, "state": state, "detail": detail}
    except SystemExit as e:                      # `archivist.root()` exits on a missing checkout
        return {"door": name, "state": SHUT, "detail": str(e)}
    except Exception as e:                       # noqa: BLE001 — a doctor reports, it does not propagate
        return {"door": name, "state": SHUT, "detail": f"{type(e).__name__}: {e}"}


def _dial(url: str) -> tuple:
    """Knock. ANY HTTP STATUS IS AN ANSWER — a 401, a 404 and a 500 all prove something is listening and
    reachable, which is the question `doctor` is asking; only a connection that never completes is a shut
    door. Distinguishing "listening but unhappy" from "open" would need to know each service's healthy
    shape, and guessing wrong there costs more than the detail line already tells them."""
    try:
        # the timeout IS the contract of this function: a DROP-firewalled endpoint answers nothing
        # and closes nothing, so without it `mnem doctor` hangs forever on the very machine most
        # likely to need it
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"),
                                    timeout=_DIAL_TIMEOUT) as r:
            return OPEN, f"HTTP {r.status} — {url}"
    except urllib.error.HTTPError as e:
        return OPEN, f"HTTP {e.code} (answered) — {url}"
    except Exception as e:  # noqa: BLE001 — URLError, timeout, DNS, TLS: nothing answered
        return SHUT, f"{type(e).__name__}: {e} — {url}"


def _key_exchange(url: str, asked: dict) -> str:
    """NOT A DOOR: how the connection to an open one agrees its key (readingroom/tlsgroup.py). A classical
    exchange is reported and never fails the run, because the connection works. One handshake per host."""
    from . import tlsgroup
    try:
        parts = urllib.parse.urlsplit(url)
        origin = (parts.scheme, parts.hostname, parts.port or 443)
    except ValueError as e:
        return f"not checked ({type(e).__name__})"
    if origin not in asked:
        asked[origin] = tlsgroup.line(url, timeout=_DIAL_TIMEOUT)
    return asked[origin]


def _door_archivist() -> tuple:
    from . import archivist
    r = archivist.root()
    archivist.ensure_services_importable()
    import content  # noqa: F401 — the import IS the assertion
    return OPEN, f"{r} (services importable)"


def _door_data_dir(core: Core) -> tuple:
    d = core.config.resolved_data_dir
    return (OPEN if os.path.isdir(d) else SHUT), d


#: Which join steps are a SHUT door and which are merely unfinished. A join in flight is the ordinary
#: state of a machine that has started a second archive — reading it as a fault made `mnem doctor` exit 1
#: forever for a scripter, which is the opposite of what an exit code is for.
_STEP_STATE = {"done": OPEN, "mint": PENDING, "deposit": PENDING, "waiting": PENDING,
               "register": PENDING, "rejected": SHUT, "misconfigured": SHUT,
               # several identities and none active: nothing is broken, a person has to pick one
               "choose": PENDING,
               # custodian mode: the machine acts as the custodian; nothing is broken, the room waits for
               # a switch back to an operator identity
               "custodian": PENDING}


def env_line(args) -> int:
    """Session start: one plain line per environment that has no scheduled task yet (readingroom/environment_check.py).
    Stat only, no key opened; it never fails a script: the reminder is information."""
    try:
        from . import environment_check as ec
        from .environments import agents_capability, room_answers_as
        from .wiring import Config
        cfg = Config.from_env()
        sched = os.path.expanduser(cfg.scheduled_tasks_dir or "~/.claude/scheduled-tasks")
        roots = [r for r in (cfg.archives_dir, cfg.agents_dir) if r]
        st = ec.status(roots, scheduled_tasks_dir=sched, answers_as=room_answers_as,
                       unsupported=agents_capability()["note"] or None)
        if args.json:
            print(json.dumps(st["reminders"]))
        else:
            for r in st["reminders"]:
                print(r["line"])
    except Exception:  # noqa: BLE001  a reminder is information: it never fails a session start
        pass
    return 0


def doctor(args) -> int:
    """What this machine can and cannot reach, one line per door.

    It answers in the order an operator hits them: the source of record, then their own workspace, then
    each archive they have joined — its join step, its keyring, its identity — and then it DIALS every
    endpoint that archive named. Exit 1 means at least one door is SHUT; a join still in flight is
    `pending` and does not fail the run, so this stays usable in a script."""
    core = args.core
    doors = [_probe("archivist", _door_archivist), _probe("data-dir", lambda: _door_data_dir(core))]
    facts: list = []

    asked: dict = {}                             # host -> its key-exchange line: several endpoints share a host
    archives: list = []
    try:
        archives = core.books.archives()
    except Exception as e:  # noqa: BLE001
        doors.append({"door": "archives", "state": SHUT, "detail": f"{type(e).__name__}: {e}"})

    for a in archives:
        name = a.get("name")
        step = str(a.get("step"))
        doors.append({"door": f"archive:{name}", "state": _STEP_STATE.get(step, PENDING),
                      "detail": f"step={step} books={a.get('books')} "
                                f"address={str(a.get('address') or '')[:12]}…"})

        # THE KEYRING IS A DOOR: every key is collected, some are, or none are — and a seat whose keys
        # were never collected reads exactly like a seat that was never granted, until you look here.
        doors.append(_probe(f"  {name}.keyring", lambda n=name: _door_keyring(core, n)))
        doors.append(_probe(f"  {name}.identity", lambda n=name: _door_identity(core, n)))
        doors.append(_probe(f"  {name}.reachable", lambda n=name: _door_reachable(core, n)))

        for k, v in (a.get("endpoints") or {}).items():
            if not v:
                continue
            if str(v).startswith(("http://", "https://")):
                doors.append(_probe(f"  {name}.{k}", lambda u=str(v): _dial(u)))
                if doors[-1]["state"] == OPEN:
                    facts.append({"fact": f"{name}.{k} key exchange", "value": _key_exchange(str(v), asked)})
            else:
                # NOT A DOOR. A genesis hash is a fact about which chain this is; the first cut listed it
                # beside the index and the relay with an `ok` against it, which is a category error an
                # operator cannot read past — there is nothing at the other end of a hash to be open.
                facts.append({"fact": f"{name}.{k}", "value": str(v)})

    # NOT A DOOR: which build this is (readingroom/_build.py, written by the build; a checkout is `source`)
    from . import BUILD
    facts.append({"fact": "version", "value": f"{BUILD['version']} ({BUILD['line']} line"
                                              + (f", {BUILD['commit'][:12]})" if BUILD["commit"] else ")")})

    # NOT A DOOR either: whether a signed release is waiting. Said here so Claude can tell the person at the
    # start of a session; the update itself happens only on their press (or their yes, through the room).
    try:
        from .updates_api import view as _updates_view
        facts.append({"fact": "updates", "value": _updates_view(core.config.resolved_data_dir)["line"]})
    except Exception as e:  # noqa: BLE001 — a fact that cannot be read is said, never a failed run
        facts.append({"fact": "updates", "value": f"could not read ({type(e).__name__})"})

    shut = [d for d in doors if d["state"] == SHUT]
    if args.json:
        _out({"doors": doors, "facts": facts, "ok": not shut}, as_json=True)
    else:
        for d in doors:
            mark = {OPEN: "open  ", PENDING: "…     ", SHUT: "SHUT  "}[d["state"]]
            print(f"{mark}{d['door']:28s} {d['detail']}")
        for f in facts:
            print(f"      {f['fact']:28s} {f['value']}")
        pending = [d for d in doors if d["state"] == PENDING]
        line = f"\n{len(doors) - len(shut) - len(pending)}/{len(doors)} doors open"
        if pending:
            line += f", {len(pending)} in flight"
        if shut:
            line += f" — shut: {', '.join(d['door'].strip() for d in shut)}"
        print(line)
    return 1 if shut else 0


def _door_reachable(core: Core, archive: str) -> tuple:
    """Whether `PrincipalChannelOf[address]` resolves ON CHAIN — the one fact that decides whether
    anything can ever be DELIVERED to this operator.

    THE DOCTOR WAS BLIND TO EXACTLY THE FAILURE IT EXISTS TO CATCH. `state()` has carried `reachable`
    since the bind report was made durable, for the reason that comment gives — "a report nobody
    stores is a report nobody reads: the register response is shown once, and an operator who missed
    it had no way to learn they were unreachable". The web reads it back; this command dropped it, so
    `mnem doctor` reported every door open on a machine whose operator no reply could reach. That
    failure surfaces in the CUSTODIAN's console, which is the one place its owner cannot see —
    `registered ≠ reachable`, inside the command written to answer "is this machine working".

    Unset is SHUT rather than pending: nothing the operator does next fixes it by itself and the
    remedy is a specific act. Unknown — nobody has looked — is pending, because it is a question."""
    st = core.join.state(archive)
    if st.get("step") in ("mint", "deposit"):
        return PENDING, "no seat yet — reachability is a question for a seated operator"
    bind = st.get("principal_channel") if isinstance(st.get("principal_channel"), dict) else {}
    if st.get("reachable"):
        chan = bind.get("channel")
        return OPEN, f"PrincipalChannelOf resolves{f' → #{chan}' if chan else ''}"
    if not bind.get("known"):
        return PENDING, ("nobody has looked yet — open the room, or ask your custodian to confirm "
                         "your principal channel is bound")
    return SHUT, ("PrincipalChannelOf is NOT set for this address, so your custodian cannot deliver "
                  "replies, relays or shares to you — and the failure shows in THEIR console, not "
                  f"yours. {bind.get('error') or 'ask your custodian to bind your principal channel.'}")


def _door_identity(core: Core, archive: str) -> tuple:
    """Who this machine is on this archive, resolved through the SAME `IdentityService` the status bar
    reads — so `doctor` and the web page cannot disagree about the operator.

    THE CHAIN READING IS A DETAIL, NOT THE VERDICT. A relay-only deployment has no RPC to dial and is
    perfectly healthy; calling the identity shut because no node answered would send an operator to
    debug a node they deliberately do not run. The address resolving is the door; what the chain said
    about it rides along."""
    ident = core.identity.identity(archive)
    if not ident.get("available"):
        return PENDING, str(ident.get("error") or "no identity bound yet")
    bal = ident.get("balance") or {}
    reading = bal.get("mai") if bal.get("available") else f"balance unread — {bal.get('error')}"
    return OPEN, f"{ident.get('address')} · {reading}"


def _door_keyring(core: Core, archive: str) -> tuple:
    st = core.join.state(archive)
    books = st.get("keyring_books") or []
    if not books:
        return (PENDING if st.get("step") != "done" else SHUT), \
               "no keys collected — register the seat once the custodian has accepted"
    return OPEN, f"{len(books)} book key(s) at {st.get('keyring_path')}"


# ---- identity ------------------------------------------------------------------------------------------


def whoami(args) -> int:
    """The operator's own identity on an archive — address and balance, then what the principal book says
    about them: the whoami (principal book, projects + roles) and the directory record (YIP-0034
    `/identity.json`: handle, name, email, principal channel), or the actant copy for an older seat."""
    out = dict(args.core.identity.identity(args.archive))
    archive = out.get("archive")
    if archive and out.get("available"):
        from .identity_record import records
        try:
            r = records(args.core.books, archive)
            d = r["directory"]
            out["whoami"] = r["whoami"]["summary"]
            out["directory"] = {"available": bool(d.get("summary")), "summary": d.get("summary"),
                                **{k: d[k] for k in ("note", "error", "stale", "source") if d.get(k)}}
            out["record"] = r["record"]
        except Exception as e:  # noqa: BLE001 — the address above is still the answer; say why the rest is not
            out["records_error"] = f"{type(e).__name__}: {e}"
    _out(out, as_json=args.json)
    return 0


def archives(args) -> int:
    """Every archive this machine has joined."""
    rows = args.core.books.archives()
    if args.json:
        _out(rows, as_json=True)
    else:
        for a in rows:
            host = a.get("permalink_host")
            print(f"{a.get('name'):24s} {str(a.get('identity') or '-'):32s} "
                  f"{str(a.get('step')):10s} {a.get('books')} book(s)  "
                  + (f"https://{host}/" if host else "no permalink host (the name is not a slug — re-join to rename)"))
    return 0


def migrate_identities(args) -> int:
    """Identity plan I4: move the room identities that still keep their own keys into the operator vault. A DRY
    RUN unless `--apply`: it says, per identity, what would move, what would be removed as a byte-identical copy,
    and what is refused and why. Exit 1 when anything is refused, so a script can tell."""
    from . import migrate
    join = args.core.join
    deps = [args.archive] if args.archive else join.deployments()
    merge = bool(getattr(args, "merge_keyrings", False))
    sp = bool(getattr(args, "same_parsed_join_keys", False))
    report = {d: (migrate.apply(join, d, merge_keyrings=merge, same_parsed_join_keys=sp) if args.apply
                  else migrate.plan(join, d, merge_keyrings=merge, same_parsed_join_keys=sp)) for d in deps}
    if args.json:
        _out(report, as_json=True)
    else:
        verb = "did" if args.apply else "would do"
        for d, rows in report.items():
            for r in rows:
                head = f"{d}/{r['identity']}  {r['outcome'].upper()}"
                print(head + (f" — {r['reason']}" if r.get("reason") else ""))
                for st in r["steps"]:
                    what = "" if st["do"] == "merge keyring" else (st.get("what") or st.get("vault_identity") or "")
                    extra = (f"(room-only books: {st['room_only']}, vault-only books: {st['vault_only']})"
                             if st["do"] == "merge keyring" else "")
                    if st["do"] == "remove" and st.get("because"):
                        extra += f" — {st['because']}"
                    print(f"    {verb}: {st['do']} {what}{extra}".rstrip())
        if not args.apply and any(r["outcome"] == migrate.MIGRATE for rows in report.values() for r in rows):
            print("\nthis was a dry run — run again with --apply to do it")
    return 1 if any(r["outcome"] == migrate.REFUSED for rows in report.values() for r in rows) else 0


class Refusal(Exception):
    """A refusal this command raises itself, carrying the sentence the operator needs. Rendered exactly
    like `JoinError` — see `main`."""


def build_parser() -> argparse.ArgumentParser:
    # `--json` on the TOP parser and on every leaf, so both `mnem --json doctor` and the form a scripter
    # actually types — `mnem doctor --json` — work. SUPPRESS is what makes that safe: without it the
    # leaf's own default (False) overwrites a `--json` given before the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")

    p = argparse.ArgumentParser(
        prog="mnem", parents=[common],
        description="The Reading Room from a terminal — codebooks, identity and access, without a browser.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _leaf(name: str, help: str, *, archive: bool = False):
        sp = sub.add_parser(name, parents=[common], help=help)
        if archive:
            sp.add_argument("archive", help="the archive's name in this machine's vault")
        return sp

    _leaf("doctor", "what this machine can and cannot reach (exit 1 if any door is shut)").set_defaults(
        fn=doctor)

    w = _leaf("whoami", "this operator's identity on an archive")
    w.add_argument("--archive", default=None)
    w.set_defaults(fn=whoami)

    _leaf("archives", "the archives this machine has joined").set_defaults(fn=archives)

    _leaf("env-line", "the one reminder line for each environment with no scheduled task yet (information only; "
                      "always exits 0)").set_defaults(fn=env_line)

    m = _leaf("migrate-identities", "move identities that still keep their own keys into the operator vault "
                                    "(a dry run unless --apply)")
    m.add_argument("--archive", default=None)
    m.add_argument("--apply", action="store_true", help="do it (after reading the dry run)")
    m.add_argument("--merge-keyrings", action="store_true",
                   help="merge a room keyring that differs from the vault's (union; a book with two different "
                        "keys still refuses; both originals are kept in the vault)")
    m.add_argument("--same-parsed-join-keys", action="store_true",
                   help="remove a room join-keys copy that holds the SAME fields and values as the vault's and "
                        "differs only in formatting (any other difference still refuses)")
    m.set_defaults(fn=migrate_identities)

    return p


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False          # neither position given it; SUPPRESS leaves the attribute absent
    args.core = Core()
    try:
        return int(args.fn(args) or 0)
    except Exception as e:         # noqa: BLE001
        # A REFUSAL CARRIES ITS SENTENCE, NOT A STACK TRACE. `session._call` funnels every ops-script
        # `SystemExit` into `JoinError`, so this path carries the security refusals too — the genesis
        # mismatch that says "do NOT register; contact the custodian out-of-band" is the last thing an
        # operator should have to read off the bottom of a traceback. The web layer renders these as a
        # 409 with the sentence on every single route; the terminal renders them as the sentence.
        from .session import JoinError
        if isinstance(e, (JoinError, Refusal)):
            print(f"mnem: {e}", file=sys.stderr)
            return 1
        raise
    finally:
        args.core.close()


if __name__ == "__main__":       # pragma: no cover — the console-script path is what ships
    sys.exit(main())
