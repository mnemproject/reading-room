"""`readingroom join --headless`: the join of a machine with no browser (actants design §8; Q10, Q15; §10 row D).

    readingroom join --headless --link-file <path> --nickname <name>       mint, deposit, print what to confirm
    readingroom join --headless --poll <archive>                           ask whether the custodian answered

A CI runner, a cloud VM or a Cloud Run job is invited by the custodian ("Add a machine") or by an interactive machine
of the same person (`invite_actant`), as a LISTENER of its namespaces; only the custodian, by hand, may seat a headless
machine as actant (Q10). This is the same `JoinService` the web join uses, with the page left off.

THE LINK COMES BY FILE, NEVER ARGV (§8.1), so it does not sit in a process list. It must be a HEADLESS link: the
invite's preview (what the custodian published to the intake) must name at least one namespace, every one of them as
`listener`. A link that would seat an actant is an INTERACTIVE link (a self-invite for a workstation, §7.1) and is
refused, and so is a link whose preview cannot be read or names no namespace: the CLI cannot tell it is meant for a
headless machine, so it does not guess. This is a guard against mistakes: nothing can prove a person sits at a
machine (§7.5), which is why the custodian's hand is on every actant seat.

THE RECOVERY WORDS ARE THIS MACHINE'S OWN (Q15), printed ONCE to this console for its owner to store, never shared
with another machine and never written anywhere by this command. Then it deposits, writes the headless mark beside
`seat.json` (a headless machine never creates an invite, §7.1), and prints the address (and its first 8 and last 4),
the machine fingerprint and the nickname: the owner confirms that exact address from one of their interactive
machines, in the room (§7.3)."""
from __future__ import annotations

import json
import os
import sys
from typing import Optional, TextIO

from .actants import short
from .session import JoinError, JoinService

LINK_MAX = 4096


class HeadlessRefusal(JoinError):
    """The headless join refused: nothing was minted or sent."""


def interactive_refusal(brings: Optional[dict]) -> Optional[str]:
    """None when the preview is a headless machine's (≥1 namespace, every seat `listener`), else why the link is
    refused here."""
    if not isinstance(brings, dict):
        return ("the invite's preview cannot be read, so this cannot tell the link is for a headless machine: refused "
                "(open it in the room's browser page if it is for an interactive machine)")
    if brings.get("namespaces_unreadable"):
        return ("a namespace seat in the invite's preview could not be read, so this cannot tell the link is for a "
                "headless machine: refused (ask your custodian for a new link)")
    ns = brings.get("namespaces") or []
    if any(n.get("seat") == "actant" for n in ns):
        return ("this link seats an actant, so it is an INTERACTIVE link (a workstation's invite): the headless join "
                "refuses it; open it in the room's browser page on that workstation")
    if not ns:
        return ("this link names no namespace seat, so this cannot tell it is for a headless machine: refused (a "
                "headless machine is invited as a listener of a namespace)")
    return None


def _read_link(path: str) -> str:
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        text = f.read(LINK_MAX + 1)
    link = text.strip()
    if not link or len(text) > LINK_MAX or len(link.split()) != 1:
        raise HeadlessRefusal("the link file holds one link and nothing else")
    return link


def join_headless(svc: JoinService, *, link_file: str, nickname: str, out: TextIO = sys.stdout) -> dict:
    """Mint and deposit as a headless machine. Returns the public facts printed (never the words)."""
    link = _read_link(link_file)
    look = svc.lookup_link(link)
    if not look.get("invite"):
        raise HeadlessRefusal("a headless machine joins through an invite link (…?invite=…), not a bare intake link")
    why = interactive_refusal(look.get("brings"))
    if why:
        raise HeadlessRefusal(why)
    if (look.get("brings") or {}).get("unreadable"):
        raise HeadlessRefusal("part of this invite's preview could not be read, so this cannot tell what it is for: refused "
                              "(ask your custodian for a new link). Nothing was made or sent")
    if (look.get("brings") or {}).get("for_address"):
        raise HeadlessRefusal("this invite is for one address, and a headless machine makes a new one. Ask for a machine "
                              "invite. Nothing was made or sent")
    dep = look.get("name")
    if not dep:
        raise HeadlessRefusal(look.get("note") or "this machine cannot hold that archive under its own name")
    minted = svc.mint(dep, nickname)
    words = minted.pop("words", None) or []
    pq_words = minted.pop("pq_words", None) or []
    minted.pop("check_positions", None)
    minted.pop("pq_check_positions", None)
    if words:
        print("THIS MACHINE'S RECOVERY WORDS, shown once. Write them down for this machine alone; they are never "
              "shown again and never shared with another machine:", file=out)
        print("  " + " ".join(words), file=out)
    if pq_words:
        # BORN POST-QUANTUM NATIVE (design PD2/PD6, build plan N5): the machine's enc key comes from a SEPARATE 24-word
        # PQ seed. A headless machine has no browser backup gate: both phrases are printed once, to its owner's console
        print("THIS MACHINE'S 24 PQ WORDS, shown once. " + (minted.get("pq_warning") or "") + " Write them down beside "
              "the recovery words, for this machine alone:", file=out)
        print("  " + " ".join(pq_words), file=out)
    printed_both = bool(words) and bool(pq_words)
    del words, pq_words
    if minted.get("born_native") and not printed_both:
        raise HeadlessRefusal("this machine's two phrases could not be shown, so nothing is sent: its PQ seed has no "
                              "recovery. Set this identity aside and join again")
    # THE MACHINE PATH (N5): a headless machine takes no browser backup gate, and NO backup is recorded for it — a print
    # to a console is not a backup anyone can check. The headless mark below (written BEFORE the deposit) is what lets
    # its join request go; the identity stays un-backed-up, so it is never a root and its ack is never carried.
    svc.mark_headless(dep, nickname)        # the vault record (the gate reads it) and the room folder's mark
    receipt = svc.deposit(dep, link)
    from .machine_id import MachineId
    fp = None
    if look.get("genesis"):
        try:
            fp = MachineId(svc.root).fingerprint(look["genesis"])
        except Exception:  # noqa: BLE001 — the fingerprint is a hint (§7.5)
            fp = None
    facts = {"archive": dep, "nickname": nickname, "address": minted["address"], "short": short(minted["address"]),
             "fingerprint": fp, "request": receipt.get("uuid"),
             "next": ("confirm THIS address from one of your interactive machines (Me and my machines, in the room), "
                      "then wait for your custodian; check with: readingroom join --headless --poll " + dep)}
    print(json.dumps(facts, indent=2), file=out)
    return facts


def poll_headless(svc: JoinService, archive: str, out: TextIO = sys.stdout) -> dict:
    res = svc.poll(archive)
    print(json.dumps(res, indent=2, default=str), file=out)
    return res


def main(args) -> int:
    from .wiring import Config
    svc = JoinService(Config.from_env().resolved_data_dir)
    try:
        if args.poll:
            poll_headless(svc, args.poll)
        else:
            if not args.link_file or not args.nickname:
                raise HeadlessRefusal("--link-file and --nickname are both needed (the link is never passed on the "
                                      "command line)")
            join_headless(svc, link_file=args.link_file, nickname=args.nickname)
    except JoinError as e:
        print(f"readingroom join: {e}", file=sys.stderr)
        return 1
    return 0


def add_parser(sub) -> None:
    j = sub.add_parser("join", help="join an archive from a terminal, as a headless machine (no browser)")
    j.add_argument("--headless", action="store_true", required=True,
                   help="required: an interactive machine joins in the room's browser page")
    j.add_argument("--link-file", help="a file holding the invite link (never the command line)")
    j.add_argument("--nickname", help="this machine's nickname (2 to 32 letters, digits, spaces, - _ .)")
    j.add_argument("--poll", metavar="ARCHIVE", help="ask whether the custodian answered this machine's join")


__all__ = ["join_headless", "poll_headless", "interactive_refusal", "HeadlessRefusal", "add_parser", "main"]
