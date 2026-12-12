"""Crossings: picked items headed for named lists, gathered in a tray, staged together, committed at once.

A CROSSING is one move of a selection into one list: `{src_book, items: [folder paths], dst_book,
dst_list, times}`. The tray holds as many as you like, each aimed at a different list. Nothing touches a
book until "stage all", and nothing is signed until "commit all".

WHAT A CROSSING DOES TO ITS ITEMS depends on where it goes:
- LINK (`dst_book == src_book`): each item folder is copied to `<dst_list>/<name>` as records naming the
  same sealed blobs (`StagingService.move(copy=True)`). No bytes move; the store keeps one copy.
- RE-SEAL (another book) and the PASSPORT (another chain) are not built yet. They need the bytes read
  out and sealed again under the destination's key. Such a crossing waits in the tray and says so.

COMMIT ALL means one commit PER BOOK, pushed one after another. A book's staged batch is pushed whole,
so commit-all refuses a book whose batch also holds changes that are not from your crossings (another
session's, or the browser's) unless you say to push them together. Each push names the exact set of paths
it expects (`expect_paths`), so a batch that changed since it was read is refused, never pushed blind.

The tray lives in the room's own data folder (`crossings/<archive>.json`). It holds paths and choices,
never key material.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Optional

from .session import JoinError
from .staging import UnlinkedItems

_LIST = re.compile(r"^/[^\x00-\x1f]+$")
STATES = ("planned", "staged", "committed", "waiting")


class CrossingService:
    def __init__(self, books, staging):
        self.books, self.staging = books, staging
        self._lock = threading.Lock()

    # ---- the tray --------------------------------------------------------------------------------------
    def _path(self, archive: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", archive or ""):
            raise JoinError("an archive name is letters, digits, dot, dash or underscore")
        return os.path.join(self.books.root, "crossings", f"{archive}.json")

    def _load(self, archive: str) -> list:
        try:
            with open(self._path(archive)) as f:
                return json.load(f)
        except FileNotFoundError:
            return []

    def _save(self, archive: str, rows: list) -> None:
        p = self._path(archive)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rows, f, indent=2, ensure_ascii=False)
        os.replace(tmp, p)

    def list(self, archive: str) -> dict:
        rows = self._load(archive)
        return {"crossings": rows, "books": self._book_states(archive, rows)}

    def add(self, archive: str, src_book: str, items: list, dst_book: str, dst_list: str,
            times: bool = False, clips: Optional[dict] = None, title: str = "") -> dict:
        """Put a crossing in the tray. `items` are folder (or record) paths in `src_book`; `clips` maps an
        item to its picked [{start, end, text}] and rides along only when `times` is set."""
        dst_list = "/" + (dst_list or "").strip().strip("/")
        if dst_list == "/" or not _LIST.match(dst_list) or any(s in ("", ".", "..") for s in dst_list.split("/")[1:]):
            raise JoinError("name the list as a folder path, like /lists/my-list")
        items = [i.strip().rstrip("/") for i in (items or []) if i and i.strip()]
        if not items:
            raise JoinError("a crossing carries at least one item")
        if not src_book or not dst_book:
            raise JoinError("a crossing names the book it comes from and the book it goes to")
        row = {"id": uuid.uuid4().hex[:12], "src_book": src_book, "dst_book": dst_book,
               "dst_list": dst_list, "items": items, "times": bool(times),
               "clips": (clips or {}) if times else {}, "title": title.strip()[:200],
               "mode": "link" if src_book == dst_book else "re-seal",
               "state": "planned" if src_book == dst_book else "waiting",
               "note": None if src_book == dst_book else
                       "a crossing between books is not built yet: it needs the bytes sealed again "
                       "under the destination book's key. It waits here.",
               "staged_paths": [], "results": [], "commit": None,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        with self._lock:
            rows = self._load(archive)
            rows.append(row)
            self._save(archive, rows)
        return row

    def remove(self, archive: str, cid: str) -> dict:
        """Drop a crossing from the tray. A STAGED crossing is unstaged first (its own paths only)."""
        with self._lock:
            rows = self._load(archive)
            row = next((r for r in rows if r["id"] == cid), None)
            if not row:
                raise JoinError(f"no crossing {cid} in the tray")
            if row["state"] == "staged":
                for p in row["staged_paths"]:
                    self.staging.unstage(archive, row["dst_book"], p)
            rows = [r for r in rows if r["id"] != cid]
            self._save(archive, rows)
        return {"removed": cid}

    # ---- stage all -------------------------------------------------------------------------------------
    @staticmethod
    def _name_of(item: str) -> str:
        """The name an item takes inside its list: a bookmark folder keeps its name; for media kept under
        `<bookmark>/content/`, the bookmark folder's."""
        segs = [s for s in item.split("/") if s]
        if segs and segs[-1] == "content" and len(segs) > 1:
            segs = segs[:-1]
        name = segs[-1] if segs else "item"
        return name

    def stage_all(self, archive: str) -> dict:
        """Stage every planned link crossing. Each item that stages is recorded on its crossing; one that
        is refused is reported with the room's sentence and the rest go on. Waiting crossings stay put."""
        out = []
        with self._lock:
            rows = self._load(archive)
            for row in rows:
                if row["state"] != "planned":
                    continue
                staged, results = [], []
                for item in row["items"]:
                    src = item[: -len("/content")] if item.endswith("/content") else item
                    dst = f"{row['dst_list']}/{self._name_of(item)}"
                    try:
                        res = self.staging.move(archive, row["dst_book"], src, dst, copy=True)
                        paths = [c["to"] for c in res.get("copied", [])]
                        staged += paths
                        results.append({"item": item, "to": dst, "ok": True, "records": len(paths)})
                        clips = (row.get("clips") or {}).get(item)
                        if row["times"] and clips:
                            body = json.dumps({"from": item, "clips": clips}, indent=2,
                                              ensure_ascii=False).encode() + b"\n"
                            up = self.staging.upload(archive, row["dst_book"], dst, "clips.json", body,
                                                     keep_case=True)
                            staged += list(up.get("paths") or [])
                    except JoinError as e:
                        results.append({"item": item, "to": dst, "ok": False, "error": str(e)})
                row["staged_paths"], row["results"] = staged, results
                row["state"] = "staged" if staged else "planned"
                out.append({"id": row["id"], "list": row["dst_list"], "state": row["state"],
                            "results": results})
            self._save(archive, rows)
        return {"staged": out, "books": self._book_states(archive, self._load(archive))}

    # ---- commit all ------------------------------------------------------------------------------------
    def _book_states(self, archive: str, rows: list) -> list:
        """Per destination book with staged crossings: how many staged paths are ours, how many are not."""
        out = []
        for book in sorted({r["dst_book"] for r in rows if r["state"] == "staged"}):
            ours = {p for r in rows if r["dst_book"] == book and r["state"] == "staged" for p in r["staged_paths"]}
            try:
                pend = {row["path"] for row in self.staging.pending(archive, book)["rows"]}
            except JoinError as e:
                out.append({"book": book, "error": str(e)})
                continue
            out.append({"book": book, "ours": len(ours & pend), "missing": sorted(ours - pend),
                        "others": sorted(pend - ours)})
        return out

    def commit_all(self, archive: str, message: str = "", include_others: bool = False,
                   confirm_unlinked: Optional[list] = None) -> dict:
        """Push every book that holds staged crossings: one commit per book, one after another, each
        pushing exactly the batch read just before it. A book whose batch also carries changes not from
        the crossings is refused unless `include_others`; a book whose crossing paths went missing is
        refused outright (something unstaged them)."""
        results = []
        with self._lock:
            rows = self._load(archive)
            states = self._book_states(archive, rows)
            # THE CONFIRMATION IS EXACT ACROSS BOOKS TOO (E3): each book gets its own share of the list below, so a
            # path that is in NO book's batch would otherwise be dropped unseen. The person confirmed a list that is
            # not these batches: refuse before anything is signed
            named = sorted({p.strip() for p in (confirm_unlinked or []) if p and p.strip()})
            batched = {p for b in states if not b.get("error") for p in b.get("others", [])} | {
                p for r in rows if r["state"] == "staged" for p in r["staged_paths"]}
            stray = [p for p in named if p not in batched]
            if stray:
                raise JoinError(f"you confirmed {', '.join(stray[:8])}{' …' if len(stray) > 8 else ''}, which is not "
                                "staged in any book these crossings push; look at the batches again and confirm the "
                                "items that have no edges now. Nothing was pushed.")
            for b in states:
                book = b["book"]
                mine = [r for r in rows if r["dst_book"] == book and r["state"] == "staged"]
                if b.get("error"):
                    results.append({"book": book, "ok": False, "error": b["error"]})
                    continue
                if b["missing"]:
                    results.append({"book": book, "ok": False, "error":
                                    f"{len(b['missing'])} crossing path(s) are no longer staged — "
                                    "re-stage or remove those crossings first"})
                    continue
                if b["others"] and not include_others:
                    results.append({"book": book, "ok": False, "others": b["others"], "error":
                                    f"this book's batch also holds {len(b['others'])} staged change(s) that "
                                    "are not from your crossings; a push sends the whole batch. Push them "
                                    "together, or wait until they are pushed or dropped"})
                    continue
                lists = sorted({r["dst_list"] for r in mine})
                n = sum(len(r["items"]) for r in mine)
                msg = (message.strip() or
                       f"crossings: {n} item(s) into {', '.join(lists)}")
                own = sorted({p for r in mine for p in r["staged_paths"]})
                expect = sorted(set(own) | set(b["others"]))
                try:
                    # THE EXEMPTION IS THE CROSSING'S OWN PATHS ONLY (E3): records filed earlier, carried here. What
                    # else is staged in this book (`include_others`) is intake like any other and meets the soft
                    # gate: items with no edges go only with `confirm_unlinked` naming exactly them
                    res = self.staging.approve(archive, book, message=msg, expect_paths=expect,
                                               graph_exempt="crossing: records filed earlier, carried to "
                                                            "another book",
                                               graph_exempt_paths=own,
                                               # the confirmation names paths across books: this book's share of it
                                               confirm_unlinked=[p for p in (confirm_unlinked or []) if p in expect]
                                               or None)
                except UnlinkedItems as e:
                    results.append({"book": book, "ok": False, **e.payload()})
                    continue
                except JoinError as e:
                    results.append({"book": book, "ok": False, "error": str(e)})
                    continue
                ok = res.get("kind") == "fast_forward"
                if ok:
                    for r in mine:
                        r["state"], r["commit"] = "committed", res.get("commit_kuri")
                results.append({"book": book, "ok": ok, "kind": res.get("kind"),
                                "commit": res.get("commit_kuri"), "message": msg, "lists": lists,
                                **({"conflicts": res["conflicts"]} if res.get("conflicts") else {})})
            self._save(archive, rows)
        return {"results": results}

    def clear_committed(self, archive: str) -> dict:
        with self._lock:
            rows = [r for r in self._load(archive) if r["state"] != "committed"]
            self._save(archive, rows)
        return {"left": len(rows)}
