#!/usr/bin/env python3
"""Record one NON-INTERACTIVE command as an asciicast v2 file, timing and colour kept, for a conversation record
(docs/terminal-output-build-plan.md §4, T6).

    ops/rec.py [-o out.cast] [--width 120] [--height 40] -- <command> [args…]

The command runs under a pty (so tools that colour only a terminal still colour), its output is shown here as it
runs AND recorded, and its exit code is passed through. Then attach the file to the draft:

    ops/converse.py output <key> --cast out.cast

**Stdin is always /dev/null.** Nothing typed or piped ever reaches the command, so nothing typed can be echoed into
the recording (a pty echoes what it is fed, and the `"o"` events would carry it). A command that needs input reads
end-of-file and fails rather than recording what was typed. This is deliberate: it is for runs worth replaying (a
test suite, a build, a deploy), never for an interactive session.

The room gates the file again when it is attached (`termout.gate_cast`): key material refuses it, secrets are
redacted, and the timing is dropped if anything had to be removed. Recording stops at `RAW_CAP` characters; the
command still runs to the end, and the header says the recording was cut.

The stdlib pty is used rather than `asciinema rec`, which hands the child the terminal as its stdin.
"""
from __future__ import annotations

import argparse
import codecs
import fcntl
import json
import os
import pty
import selectors
import shlex
import signal
import struct
import subprocess
import sys
import termios
import time

RAW_CAP = 32 * 1024 * 1024        # characters recorded at most; the room's gate refuses more unread anyway
DRAIN_S = 0.5                     # after the command exits, how long a background writer may keep the pty busy


def _repo_relative(cwd: str) -> str:
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True,
                             timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    if top:
        rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(top))
        if not rel.startswith(".."):
            return rel
    return os.path.basename(cwd.rstrip("/"))


def record(cmd: list, *, width: int = 120, height: int = 40, echo=None) -> tuple:
    """Run `cmd` under a pty with stdin /dev/null. Returns `(cast_text, exit_code)`. `echo(bytes)` sees the output as
    it arrives (the terminal running this script, by default nothing)."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
    env = {**os.environ, "TERM": "xterm-256color", "COLUMNS": str(width), "LINES": str(height)}
    t0 = time.monotonic()
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave, env=env,
                             start_new_session=True, close_fds=True)
    except OSError:
        os.close(master), os.close(slave)
        raise
    os.close(slave)
    # Ctrl-C / SIGTERM here go to the command's own session (it is a session leader, cut off from this terminal so
    # it cannot open /dev/tty), then the recording is drained and written like any other end
    caught: list = []

    def forward(sig, _frame):
        caught.append(sig)
        try:
            os.killpg(p.pid, sig)
        except OSError:
            pass
    old = {s_: signal.signal(s_, forward) for s_ in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)}
    dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
    events, size, cut = [], 0, False
    exited_at = None
    finished = False
    sel = None
    try:
        # not select.select: it raises ValueError for any fd >= 1024. Made INSIDE the try so a failure here (EMFILE)
        # still restores the signal handlers, closes the pty and reaps the child
        sel = selectors.DefaultSelector()
        sel.register(master, selectors.EVENT_READ)
        while True:
            if exited_at is None and p.poll() is not None:
                exited_at = time.monotonic()
            if exited_at is not None and time.monotonic() - exited_at > DRAIN_S:
                break                           # a background process still writing must not keep us here
            try:
                r = sel.select(0.1)
            except InterruptedError:
                continue
            if r:
                try:
                    data = os.read(master, 65536)
                except OSError:                 # EIO: every writer has closed the pty
                    data = b""
                if not data:
                    break
                if echo:
                    try:
                        echo(data)
                    except OSError:             # our own stdout is gone (`| head`): keep recording, stop showing
                        echo = None
                        try:                    # and make the interpreter's flush at exit harmless (else exit 120)
                            os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
                        except OSError:
                            pass
                text = dec.decode(data)
                if text and not cut:
                    if size + len(text) > RAW_CAP:
                        text, cut = text[:RAW_CAP - size], True
                    size += len(text)
                    if text:
                        events.append([round(time.monotonic() - t0, 6), "o", text])
            elif exited_at is not None:
                break
        finished = True
    finally:
        # however the loop ended, nothing the command started outlives this run (a `while :` left in the
        # background would run forever, parent 1), and our own signal handlers come back
        if finished and p.poll() is None:
            p.wait()                            # it closed its output but is still running: wait, as a shell would
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        if sel is not None:
            sel.close()
        os.close(master)
        rc = p.wait()
        for s_, h in old.items():
            signal.signal(s_, h)
    if rc < 0:
        rc = 128 - rc                       # killed by signal N: the shell's 128+N
    tail = dec.decode(b"", final=True)
    if tail and not cut:
        events.append([round(time.monotonic() - t0, 6), "o", tail])
    mnem = {"exit": rc, "duration_s": round(time.monotonic() - t0, 3), "cwd": _repo_relative(os.getcwd()),
            "timing": "recorded"}
    if cut:
        mnem["recording_cut"] = True
    header = {"version": 2, "width": width, "height": height, "timestamp": int(time.time()),
              "command": shlex.join(cmd), "env": {"TERM": "xterm-256color"}, "mnem": mnem}
    lines = [json.dumps(header, ensure_ascii=False)] + [json.dumps(e, ensure_ascii=False) for e in events]
    return "\n".join(lines) + "\n", rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-o", "--out", default="", help="where to write the cast (default: rec-<time>.cast here)")
    ap.add_argument("--width", type=int, default=120)
    ap.add_argument("--height", type=int, default=40)
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="-- <command> [args…]")
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        ap.error("give the command after --")
    width = max(20, min(1000, a.width))
    height = max(5, min(1000, a.height))
    out = a.out or f"rec-{time.strftime('%Y%m%dT%H%M%S')}.cast"

    def echo(b: bytes) -> None:
        sys.stdout.buffer.write(b)
        sys.stdout.buffer.flush()
    cast, rc = record(cmd, width=width, height=height, echo=echo)
    with open(out, "w", encoding="utf-8") as f:
        f.write(cast)
    print(f"\n[rec] exit {rc} · {out} — attach it: ops/converse.py output <key> --cast {out}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
