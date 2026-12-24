"""Which blobs this room put into a book: what `POST …/blob` sealed, by address, with the kuris that ride the add.

A record may only name blobs this room put for that book (staging.py, "objects: bytes by address"), so every blob is
remembered here and every record's `derivatives` are looked up here. One small SQLite file per worktree,
`blobs-put.db`: a put writes a few pages and a lookup reads a few, however many blobs the book holds, and a put that is
cut off is rolled back by the next open.

It replaces `blobs-put.json`, which was read whole for every blob and every record, and written whole for every blob:
filing 96,717 blobs that way writes hundreds of GB. A JSON left by an older room is taken in once, and again if
an older room writes it later. It is never changed or removed here."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from typing import Optional

DB = "blobs-put.db"
LEGACY = "blobs-put.json"


class BlobLedger:
    def __init__(self, dep_dir: str):
        self.dir = dep_dir

    @contextlib.contextmanager
    def _open(self):
        os.makedirs(self.dir, exist_ok=True)
        con = sqlite3.connect(os.path.join(self.dir, DB), timeout=30)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS blobs (kuri TEXT PRIMARY KEY, size INTEGER NOT NULL, "
                        "derivatives TEXT NOT NULL) WITHOUT ROWID")
            con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self._take_in_legacy(con)
            yield con
        finally:
            con.close()

    def _take_in_legacy(self, con: sqlite3.Connection) -> None:
        path = os.path.join(self.dir, LEGACY)
        try:
            st = os.stat(path)
        except OSError:
            return
        stamp = f"{st.st_size}:{st.st_mtime_ns}"
        if con.execute("SELECT 1 FROM meta WHERE key='legacy' AND value=?", (stamp,)).fetchone():
            return
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            rows = [(k, int(v["size"]), json.dumps(v["derivative_kuris"])) for k, v in old.items()]
        except OSError:
            return                          # unreadable just now: tried again at the next open
        except (ValueError, KeyError, TypeError, AttributeError):
            rows = []                       # not a ledger: it vouches for nothing, as before
        with con:                           # the rows and the stamp land together, or neither does
            con.executemany("INSERT OR IGNORE INTO blobs VALUES (?,?,?)", rows)
            con.execute("INSERT OR REPLACE INTO meta VALUES ('legacy', ?)", (stamp,))

    def add(self, kuri: str, size: int, derivative_kuris: list) -> None:
        with self._open() as con, con:
            con.execute("INSERT OR REPLACE INTO blobs VALUES (?,?,?)", (kuri, int(size), json.dumps(derivative_kuris)))

    def get(self, kuri: str) -> Optional[dict]:
        with self._open() as con:
            row = con.execute("SELECT size, derivatives FROM blobs WHERE kuri=?", (kuri,)).fetchone()
        return {"size": row[0], "derivative_kuris": json.loads(row[1])} if row else None
