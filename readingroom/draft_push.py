"""Push a draft (or a folder, the selection, or a collection of it) to a channel: plan → stage → confirm.

    plan     what would go where: one row per item (draft path → record path in the book), what is HELD and why,
             the collection records, and the conversation record per chain (filled by the conversation path).
             Nothing is touched. Saved at drafts/<id>/pushes/<plan>.json and kept, with its outcome.
    stage    the bytes are read from each pointer's origin and sealed under the TARGET book's key:
               a folder item  → staging.upload_file(the file on disk)
               Apple Photos   → exported (a copy) into a private temp folder, then upload_file, then deleted
               a channel item → read from its book (the version pinned in the pointer), spooled, upload_file;
                                the new record carries `identity:replicates` → the source's metarium:// URI
             then the `collection` type and the collection records (members filed by date, the collection
             listing them, sub-collections as items). Refused when the book already holds other staged
             changes: the batch the person confirms is exactly this push.
    confirm  ONLY on the person's word: one commit per book (`approve` with expect_paths = what was staged),
             then the head read back and the push written to the draft's history and its connection.
    cancel   unstages what this plan staged.

THE SCREENSHOT RULE (the person's own, optional): `MNEM_ROOM_SCREENSHOT_ARCHIVES`, a comma-separated list of
archive names, says which archives screenshots may go to. A screenshot bound for any other archive is HELD, and the
plan lists it. Unset, screenshots go wherever the rest of the push goes.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .conversation import ConversationError, edge, format_uri, parse_uri
from .drafts import DraftError, _now, clean_path, parent, parse_target, slug
from .session import JoinError

SCREENSHOT_ARCHIVES_ENV = "MNEM_ROOM_SCREENSHOT_ARCHIVES"
COLLECTION_TYPE = Path(__file__).resolve().parent / "types" / "collection.ytype"
REPLICATES = "identity:replicates"


def screenshot_archives() -> Optional[tuple]:
    """The archives screenshots may go to, or None when the person set no rule (read at every plan)."""
    raw = os.environ.get(SCREENSHOT_ARCHIVES_ENV, "").strip()
    return tuple(a.strip() for a in raw.split(",") if a.strip()) if raw else None


def collection_type() -> dict:
    return json.loads(COLLECTION_TYPE.read_text(encoding="utf-8"))


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DraftPushService:
    def __init__(self, drafts, *, books, browse, staging, metarium,
                 exporter: Optional[Callable[[list, str], dict]] = None,
                 conversation=None) -> None:
        self.drafts, self.books, self.browse, self.staging, self.metarium = drafts, books, browse, staging, metarium
        from .draft_sources import export_photos
        self.exporter = exporter or export_photos
        self.conversation = conversation        # filled by the conversation path; None = no record proposed

    # ---------------------------------------------------------------- storage
    def _pdir(self, did: str) -> str:
        p = os.path.join(self.drafts._dir(did), "pushes")
        os.makedirs(p, exist_ok=True)
        return p

    def _load(self, did: str, pid: str) -> dict:
        if not isinstance(pid, str) or not pid.isalnum() or len(pid) > 32:
            raise DraftError(f"{pid!r} is not a push plan id")
        try:
            with open(os.path.join(self._pdir(did), f"{pid}.json"), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            raise DraftError(f"no push plan {pid} in this draft") from None

    def _save(self, did: str, plan: dict) -> None:
        p = os.path.join(self._pdir(did), f"{plan['plan_id']}.json")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)

    def pushes(self, did: str) -> list:
        d = self._pdir(did)
        out = []
        for f in sorted(os.listdir(d)):
            if f.endswith(".json"):
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    p = json.load(fh)
                out.append({k: p.get(k) for k in ("plan_id", "uri", "what", "state", "created", "outcome")})
        return out

    # ---------------------------------------------------------------- what
    def _members(self, did: str, what: str) -> tuple[list, list]:
        """(item paths, collections to file). A collection brings its sub-collections, recursively, once each."""
        if what == "draft":
            return self.drafts.under(did, ["/"]), []
        if what == "selection":
            sel = self.drafts.get(did)["selection"] or {}
            return self.drafts.under(did, sel.get("ticked") or []), []
        if what.startswith("folder:"):
            return self.drafts.under(did, [what[len("folder:"):]]), []
        if what.startswith("collection:"):
            seen, order, paths = set(), [], []

            def walk(name: str, depth: int) -> None:
                if name in seen:
                    return
                if depth > 32:
                    raise DraftError("collections nest deeper than 32; is there a loop?")
                seen.add(name)
                c = self.drafts.collection(did, name)
                order.append(c)
                paths.extend(c.get("items") or [])
                for k in c.get("children") or []:
                    walk(k, depth + 1)
            walk(what[len("collection:"):], 0)
            return list(dict.fromkeys(paths)), order
        raise DraftError("push what? one of: draft, selection, folder:<path>, collection:<name>")

    def _connection(self, did: str, uri: str) -> dict:
        m = self.drafts._meta(did)
        conn = next((c for c in m.get("connections") or [] if c["uri"] == uri), None)
        if not conn:
            raise DraftError("that connection is not on this draft; add it first")
        parts = parse_target(uri)
        try:
            where = self.metarium.locate(parts["genesis"], parts["channel"])
        except JoinError as e:
            raise DraftError(str(e)) from None
        return {**conn, "archive": where["archive"], "book": where["book"], "genesis": parts["genesis"],
                "channel": parts["channel"], "sub_path": "/" + parts["path"].strip("/")}

    @staticmethod
    def _dest(sub_path: str, draft_path: str) -> tuple[str, str, str]:
        """(folder, filename, record path) in the book for one draft item. Folders mirror the draft's layout
        under the connection's sub-path; a record pointer (`x.png.yobj`) keeps its own name."""
        from .staging import record_dest
        folder = (sub_path.rstrip("/") + parent(draft_path)).rstrip("/") or "/"
        name = draft_path.rsplit("/", 1)[-1]
        if name.endswith(".yobj"):
            name = name[:-5]
        return folder, name, record_dest(folder, name, keep_case=True)

    # ---------------------------------------------------------------- plan
    def plan(self, did: str, uri: str, what: str) -> dict:
        self.drafts._open_meta(did)
        conn = self._connection(did, uri)
        paths, cols = self._members(did, what)
        if not paths and not cols:
            raise DraftError("nothing to push: the choice holds no items")
        tree = self.drafts.tree(did)
        rows, held = [], []
        shots_ok = screenshot_archives()
        for p in paths:
            n = tree.get(p)
            if not n or n.get("t") != "item":
                held.append({"draft_path": p, "why": "no longer in the draft"})
                continue
            if n.get("kind") == "screenshot" and shots_ok is not None and conn["archive"] not in shots_ok:
                held.append({"draft_path": p, "why": "a screenshot: screenshots go to "
                             + ", ".join(shots_ok) + " only (" + SCREENSHOT_ARCHIVES_ENV + ")"})
                continue
            folder, name, dest = self._dest(conn["sub_path"], p)
            rows.append({"draft_path": p, "dest_path": dest, "folder": folder, "filename": name,
                         "kind": n.get("kind"), "size": n.get("size"),
                         "origin": self.drafts.origin_of(did, n)["kind"]})
        dests = [r["dest_path"] for r in rows]
        dup = {d for d in dests if dests.count(d) > 1}
        if dup:
            raise DraftError(f"two items would land on the same record: {sorted(dup)[:3]} — rename one in the draft")
        collections = [{"name": c["name"], "label": c.get("label") or c["name"],
                        "dest_path": f"{conn['sub_path'].rstrip('/')}/collections/{c['name']}.yobj",
                        "items": len(c.get("items") or []), "children": c.get("children") or []} for c in cols]
        plan = {"plan_id": uuid.uuid4().hex[:16], "draft": did, "uri": uri, "what": what, "state": "planned",
                "created": _now(), "books": [{"archive": conn["archive"], "book": conn["book"],
                                              "label": conn.get("label"), "sub_path": conn["sub_path"],
                                              "genesis": conn["genesis"], "channel": conn["channel"],
                                              "rows": rows, "held": held, "collections": collections}],
                "staged": [], "conversation": [], "outcome": None}
        plan["conversation"] = self._conversation_preview(did, plan)
        self._save(did, plan)
        self.drafts._log(did, "plan_push", {"uri": uri, "what": what},
                         result={"plan": plan["plan_id"], "rows": len(rows), "held": len(held)})
        return plan

    # ---------------------------------------------------------------- stage
    def stage(self, did: str, pid: str) -> dict:
        self.drafts._open_meta(did)
        plan = self._load(did, pid)
        if plan["state"] not in ("planned",):
            raise DraftError(f"this plan is {plan['state']}; make a new plan to push again")
        out = []
        for b in plan["books"]:
            a, bk = b["archive"], b["book"]
            already = self.staging.pending(a, bk).get("rows") or []
            if already:
                raise DraftError(f"{b.get('label') or bk} already holds {len(already)} staged change(s); push or "
                                 "unstage them first, so the batch you confirm is exactly this push")
            staged, results = [], []
            work = tempfile.mkdtemp(prefix="draft-push-")
            try:
                exported = self._export_photos(did, b["rows"], work)
                for r in b["rows"]:
                    try:
                        res = self._stage_one(did, b, r, exported, work)
                        r["record_path"] = res["path"]
                        r["record_ytype"] = res.get("ytype")
                        r["record_label"] = res.get("label")
                        staged.append(res["path"])
                        results.append({"draft_path": r["draft_path"], "ok": True, "path": res["path"]})
                    except (JoinError, DraftError, OSError, ConversationError) as e:
                        results.append({"draft_path": r["draft_path"], "ok": False, "error": str(e)})
            finally:
                shutil.rmtree(work, ignore_errors=True)
            if b["collections"]:
                staged += self._stage_collections(did, b)
            b["staged"] = list(dict.fromkeys(staged))
            b["results"] = results
            pend = self.staging.pending(a, bk)
            # graph coverage (E3, C.5): "35 items, 112 edges, 0 items with none" — shown before the confirm
            b["coverage"] = pend.get("coverage")
            out.append({"archive": a, "book": bk, "results": results, "coverage": b["coverage"],
                        "pending": pend.get("rows") or []})
        plan["state"] = "staged"
        plan["staged_at"] = _now()
        self._save(did, plan)
        self.drafts._log(did, "stage_push", {"plan": pid},
                         result={"staged": sum(len(b["staged"]) for b in plan["books"]),
                                 "failed": sum(1 for b in plan["books"] for x in b["results"] if not x["ok"])})
        return {"plan_id": pid, "books": out}

    def _export_photos(self, did: str, rows: list, work: str) -> dict:
        tree = self.drafts.tree(did)
        want = []
        for r in rows:
            n = tree.get(r["draft_path"]) or {}
            if r["origin"] == "apple-photos":
                want.append({"id": n["ref"], "filename": (n.get("meta") or {}).get("filename") or r["filename"]})
        return self.exporter(want, os.path.join(work, "photos")) if want else {}

    def _stage_one(self, did: str, b: dict, r: dict, exported: dict, work: str) -> dict:
        n = self.drafts.item(did, r["draft_path"])
        kind = r["origin"]
        a, bk = b["archive"], b["book"]
        if kind == "folder":
            res = self.staging.upload_file(a, bk, r["folder"], r["filename"], self._folder_file(did, n),
                                           keep_case=True)
        elif kind == "apple-photos":
            f = exported.get(n["ref"])
            if not f:
                raise DraftError("Photos did not export it (is it still in the library and downloadable?)")
            res = self.staging.upload_file(a, bk, r["folder"], r["filename"], f, keep_case=True)
            os.remove(f)
        elif kind == "channel":
            return self._stage_from_channel(b, r, n, work)
        else:
            raise DraftError(f"no way to read a {kind} item")
        rec = res.get("record") or {}
        return {"path": res["paths"][0], "ytype": rec.get("ytype"), "label": rec.get("label")}

    def _folder_file(self, did: str, n: dict) -> str:
        """The file a folder pointer names, only if it is STILL a regular file inside its origin folder (no link
        swapped in on the way) and unchanged since the pull that the person arranged."""
        root = os.path.realpath(self.drafts.origin_of(did, n)["path"])
        ref = n["ref"]
        real = os.path.realpath(ref)
        if not (real == ref and real.startswith(root.rstrip("/") + "/")):
            raise DraftError(f"{ref} now leads outside {root} (a link?); not pushed")
        try:
            st = os.lstat(ref)
        except OSError:
            raise DraftError(f"{ref} is not there any more (is the disk mounted?)") from None
        import stat as _stat
        if not _stat.S_ISREG(st.st_mode):
            raise DraftError(f"{ref} is no longer a plain file; not pushed")
        if n.get("size") is not None and st.st_size != n["size"]:
            raise DraftError(f"{ref} changed since the last pull ({n['size']} → {st.st_size} bytes); pull again")
        return ref

    def _stage_from_channel(self, b: dict, r: dict, n: dict, work: str) -> dict:
        """Re-seal a record from another book under this book's key; the copy names its source."""
        src = parse_uri(n["ref"])
        where = self.metarium.locate(src["genesis"], src["channel"])
        rec = self.browse.read_record(where["archive"], where["book"], src["path"], src.get("kuri"))
        a, bk = b["archive"], b["book"]
        source_uri = n["ref"]
        has_media = isinstance(rec, dict) and isinstance(rec.get("source"), dict) and rec["source"].get("ypath")
        if has_media:
            data, _ctype = self.browse.read_bytes(where["archive"], where["book"], src["path"])
            spool = os.path.join(work, uuid.uuid4().hex)
            with open(spool, "wb") as f:
                if isinstance(data, (bytes, bytearray)):
                    f.write(data)
                else:
                    for chunk in data.iter_all():
                        f.write(chunk)
            filename = rec.get("label") if isinstance(rec.get("label"), str) and "." in rec.get("label", "") \
                else r["filename"]
            res = self.staging.upload_file(a, bk, r["folder"], filename, spool, keep_case=True)
            os.remove(spool)
            path, new = res["paths"][0], dict(res.get("record") or {})
        else:
            path, new = r["dest_path"], dict(rec)
            new.pop("anchor_path", None)
        new["graph"] = [g for g in new.get("graph") or [] if g.get("predicate") != REPLICATES] + [
            edge(REPLICATES, rec.get("ytype") or "/ytypes/base/", rec.get("ytype_label") or "Record", source_uri,
                 rec.get("label") or src["path"].rsplit("/", 1)[-1], source=path)]
        if has_media:
            self.staging.edit_record(a, bk, path, new)
        else:
            from content.tree import canonical_json
            self.staging.upload(a, bk, r["folder"], path.rsplit("/", 1)[-1], canonical_json(new).encode(),
                                keep_case=True)
        return {"path": path, "ytype": new.get("ytype"), "label": new.get("label")}

    def _stage_collections(self, did: str, b: dict) -> list:
        """The `collection` type (once per book, never a downgrade), then one record per collection: its items are
        the members' records in this book, in the draft's order, with when and where; sub-collections are items."""
        from content.tree import canonical_json
        a, bk = b["archive"], b["book"]
        doc = collection_type()
        staged = []
        t = self.staging.stage_type(a, bk, "collection", doc)
        if t.get("staged"):
            staged.append(t["path"])
        by_draft = {r["draft_path"]: r for r in b["rows"] if r.get("record_path")}
        dest_of = {c["name"]: c["dest_path"] for c in b["collections"]}
        tree = self.drafts.tree(did)
        version = doc["$version"]
        for c in b["collections"]:
            full = self.drafts.collection(did, c["name"])
            items, order = [], 0
            for p in full.get("items") or []:
                r = by_draft.get(p)
                if not r:
                    continue                                     # held or failed: not in this book
                meta = (tree.get(p) or {}).get("meta") or {}
                yt = r.get("record_ytype") or "/ytypes/media/"
                order += 1
                it = {"yobj_name": r["record_path"].rsplit("/", 1)[-1][:-5], "ytype": yt,
                      "ytype_name": yt.strip("/").split("/")[-1], "ytype_label": yt.strip("/").split("/")[-1].title(),
                      "yobj": r["record_path"], "yobj_label": r.get("record_label") or r["filename"],
                      "order": order, "kind": r.get("kind") or "file"}
                if meta.get("taken_at"):
                    it["taken_at"] = meta["taken_at"]
                place = meta.get("place") or self._photo_place(did, meta)
                if place:
                    it["place"] = place
                items.append(it)
            for k in full.get("children") or []:
                order += 1
                items.append({"yobj_name": k, "ytype": "/ytypes/collection/", "ytype_name": "collection",
                              "ytype_label": "Collection", "yobj": dest_of.get(k, f"/{b['sub_path'].strip('/')}/collections/{k}.yobj".replace("//", "/")),
                              "yobj_label": next((x["label"] for x in b["collections"] if x["name"] == k), k),
                              "order": order, "kind": "collection"})
            times = sorted(i["taken_at"] for i in items if i.get("taken_at"))
            m = self.drafts._meta(did)
            rec = {"ytype": "/ytypes/collection/", "ytype_label": "Collection", "ytype_version": version,
                   "ytype_uri": f"https://yettagam.net/ytypes/collection/{version}/collection.ytype",
                   "name": c["name"], "label": c["label"], "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL,
                                                                                f"{did}/{c['name']}/{c['dest_path']}")),
                   "description": full.get("description") or self._story_summary(did, full) or
                   f"{len(items)} items, arranged in the draft {m['name']}.",
                   "graph": [], "items": items, "leaf_count": len(items),
                   "made_in": {"draft": m["name"], "origins": [o["kind"] for o in m["origins"]]}}
            if times:
                rec["period"] = {"start": times[0], "end": times[-1]}
            res = self.staging.upload(a, bk, parent(c["dest_path"]), c["dest_path"].rsplit("/", 1)[-1],
                                      canonical_json(rec).encode(), keep_case=True)
            staged += res.get("paths") or [c["dest_path"]]
        return staged

    def _photo_place(self, did: str, meta: dict) -> Optional[str]:
        """The place a photos draft's derived views gave this picture ("Florence, Italy"), if they did."""
        pid = (meta.get("photos_id") or "")[:8].lower()
        t = meta.get("taken_at") or ""
        if not pid or len(t) < 10:
            return None
        day = os.path.join(self.drafts.views_dir(did), "photos", t[:4], t[5:7], t[8:10])
        if not os.path.isdir(day):
            return None
        for f in os.listdir(day):
            if f.startswith(pid + "-") and f.endswith(".yobj"):
                try:
                    with open(os.path.join(day, f), encoding="utf-8") as fh:
                        place = json.load(fh).get("place")
                    if not place:
                        return None
                    with open(os.path.join(self.drafts.views_dir(did), place.lstrip("/")), encoding="utf-8") as fh:
                        pl = json.load(fh)
                    return ", ".join(x for x in (pl.get("label"), pl.get("country")) if x)
                except (OSError, ValueError):
                    return None
        return None

    def _story_summary(self, did: str, c: dict) -> Optional[str]:
        story = c.get("story")
        if not isinstance(story, str) or not story.startswith("views/"):
            return None
        p = os.path.join(self.drafts._dir(did), story)
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f).get("summary")
        except (OSError, ValueError):
            return None

    # ---------------------------------------------------------------- confirm / cancel
    def confirm(self, did: str, pid: str, message: str, confirm_unlinked: Optional[list] = None) -> dict:
        """The push. Signs with the person's key, one commit per book. Call it only on their word.

        THE SOFT GATE (E3): every book's coverage is checked BEFORE the first book is pushed, and `confirm_unlinked`
        must EQUAL the union of every book's items with no edges (a missing, extra or stale path is refused: the
        person confirmed a list that is not this push). EVERY book's stage lock is held from that check through the
        last push (taken in one sorted order, the lock is re-entrant so each `approve` takes it again), so no book's
        batch can change between the check and its signature: a push never lands half because book N moved after
        book 1 went. `approve` checks each book's list again under that same lock."""
        import contextlib

        from .staging import UnlinkedItems
        if not (message or "").strip():
            raise DraftError("a push needs a commit message")
        plan = self._load(did, pid)
        if plan["state"] != "staged":
            raise DraftError(f"this plan is {plan['state']}; stage it (and look at the batch) before confirming")
        named = sorted({p.strip() for p in (confirm_unlinked or []) if p and p.strip()})
        books = [b for b in plan["books"] if b.get("staged")]
        out = []
        with contextlib.ExitStack() as held:
            for key in sorted({(b["archive"], b["book"]) for b in books}):
                held.enter_context(self.staging.stage_lock(*key))
            per_book, covs = {}, []
            for b in books:
                try:
                    covs.append(self.staging.check_graph_gate(b["archive"], b["book"])["coverage"])
                except UnlinkedItems as e:
                    covs.append(e.coverage)
                    per_book[(b["archive"], b["book"])] = e.coverage["unlinked"]
            every = sorted({p for u in per_book.values() for p in u})
            if named != every:
                total = {k: sum(c.get(k) or 0 for c in covs) for k in ("items", "edges", "without_edges")}
                line = f"{total['items']} items, {total['edges']} edges, {total['without_edges']} items with none"
                extra = sorted(set(named) - set(every))
                why = (f"{line}: {', '.join(every[:8])}{' …' if len(every) > 8 else ''}. The graph review round "
                       "links each item before a push; if this batch is thin for a good reason, confirm these items "
                       "a second time." if every else f"{line}.")
                if extra:
                    why += (f" You confirmed {', '.join(extra[:8])}, which is not an item with no edges in this push"
                            " — confirm exactly the items that have none now.")
                raise UnlinkedItems(why + " Nothing was pushed.",
                                    {**total, "with_edges": total["items"] - total["without_edges"],
                                     "unlinked": every, "exempt": sum(c.get("exempt") or 0 for c in covs),
                                     "line": line})
            for b in books:
                res = self.staging.approve(b["archive"], b["book"], message.strip(), expect_paths=b["staged"],
                                           confirm_unlinked=per_book.get((b["archive"], b["book"])) or None)
                if res.get("kind") != "fast_forward":
                    raise DraftError(f"{b.get('label') or b['book']}: the push did not land ({res.get('kind')}); "
                                     f"nothing more was pushed")
                try:
                    head = self.books.head(b["archive"], b["book"])
                except JoinError as e:
                    head = {"error": str(e)}
                out.append({"archive": b["archive"], "book": b["book"], "commit": res.get("commit_kuri"),
                            "head": head, "paths": b["staged"], "graph_gate": res.get("graph_gate")})
        plan["state"] = "pushed"
        plan["outcome"] = {"at": _now(), "message": message.strip(), "books": out}
        plan["actions"] = self._actions(did, plan, out)
        self._save(did, plan)
        self._journal(did, plan["actions"])
        self.drafts.note_push(did, plan["uri"], {"commit": [x["commit"] for x in out],
                                                  "paths": sum(len(x["paths"]) for x in out),
                                                  "books": [x["book"] for x in out], "plan": pid})
        return {"plan_id": pid, "books": out, "conversation": plan.get("conversation") or [],
                "actions": plan["actions"]}

    def cancel(self, did: str, pid: str) -> dict:
        plan = self._load(did, pid)
        if plan["state"] == "pushed":
            raise DraftError("this plan was pushed; there is nothing to cancel")
        dropped = 0
        for b in plan["books"]:
            for p in b.get("staged") or []:
                try:
                    self.staging.unstage(b["archive"], b["book"], p)
                    dropped += 1
                except JoinError:
                    pass
        plan["state"] = "cancelled"
        self._save(did, plan)
        self.drafts._log(did, "cancel_push", {"plan": pid}, result={"unstaged": dropped})
        return {"plan_id": pid, "unstaged": dropped}

    # ---------------------------------------------------------------- the conversation record
    def _targets(self, did: str, plan: dict) -> list:
        """(kind, metarium URI, outcome) for what a push reads and writes: the read sources (channel origins), and
        the place written (the collection records, or the connection's sub-path)."""
        out = []
        m = self.drafts._meta(did)
        for o in m["origins"]:
            if o["kind"] == "channel" and not o.get("removed"):
                out.append(("read", o["uri"], f"read from the draft {m['name']}"))
        for b in plan["books"]:
            where = [c["dest_path"] for c in b["collections"]] or [b["sub_path"] if b["sub_path"] != "/" else
                                                                   (b["rows"][0]["dest_path"] if b["rows"] else None)]
            for path in filter(None, where):
                out.append(("push", format_uri(b["genesis"], int(b["channel"]), path, label=b.get("label")),
                            f"{len(b['rows'])} records from the draft {m['name']}"
                            + (f", {len(b['held'])} held ({'; '.join(sorted({h['why'] for h in b['held']}))})"
                               if b["held"] else "")))
        return out

    def _conversation_preview(self, did: str, plan: dict) -> list:
        """Per chain the push touches: the principal book its conversation record goes to, and the actions it
        will carry. The record itself is composed by the agent (the person's words, verbatim) and saved through
        the conversation path, split by chain; this says where, before anything is signed."""
        chains = {}
        if self.conversation is not None:
            try:
                chains = {c["genesis"]: c for c in self.conversation.chains()}
            except Exception:  # noqa: BLE001 - a preview never blocks a plan
                chains = {}
        out: dict = {}
        for kind, uri, outcome in self._targets(did, plan):
            g = parse_uri(uri)["genesis"]
            row = out.setdefault(g, {"genesis": g, "archive": (chains.get(g) or {}).get("archive"),
                                     "principal_book": (chains.get(g) or {}).get("principal_book"),
                                     "principal_channel": (chains.get(g) or {}).get("principal_channel"),
                                     "actions": []})
            row["actions"].append({"kind": kind, "target": uri, "outcome": outcome})
        return list(out.values())

    def _actions(self, did: str, plan: dict, books: list) -> list:
        """The conversation actions a confirmed push did, in YIP-0033 shape: kind, metarium:// target, outcome
        with the commit kuri and counts, time."""
        commits = {(x["archive"], x["book"]): x.get("commit") for x in books}
        acts = []
        for kind, uri, outcome in self._targets(did, plan):
            if kind == "push":
                b = next((b for b in plan["books"] if parse_uri(uri)["channel"] == int(b["channel"])), None)
                c = commits.get((b["archive"], b["book"])) if b else None
                outcome += f"; commit {c}" if c else ""
            acts.append({"kind": kind, "target": uri, "outcome": outcome, "at": _iso_now()})
        return acts

    def _journal(self, did: str, actions: list) -> None:
        p = os.path.join(self.drafts._dir(did), "actions.jsonl")
        with open(p, "a", encoding="utf-8") as f:
            for a in actions:
                f.write(json.dumps({**a, "draft": did}, ensure_ascii=False) + "\n")

    def actions(self, since: str = "") -> list:
        """Every room action drafts did (pushes and the reads behind them), across drafts, at or after `since`
        (ISO time): what the agent folds into the conversation record so a save keeps it per chain."""
        out = []
        root = self.drafts.root
        for did in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            p = os.path.join(root, did, "actions.jsonl")
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        a = json.loads(line)
                    except ValueError:
                        continue
                    if not since or (a.get("at") or "") >= since:
                        out.append(a)
        out.sort(key=lambda a: a.get("at") or "")
        return out
