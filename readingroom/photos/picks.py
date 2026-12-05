#!/usr/bin/env python3
"""Choose the photos that test a story's segments: the edges of each visit, a middle frame, the photos
whose place was borrowed, and the unplaced photos in the gaps. Then export small previews of exactly those.

    python3 picks.py <dir> /stories/2024/my-trip.yobj [--no-export]

Writes <dir>/reviews/<story>/picks.json and <dir>/thumbs/<id8>.jpg (480 px). Photos exports a COPY of each
picked item into a scratch folder, which is deleted once its preview is made. The original stays in Photos.
"""
import glob, json, os, shutil, subprocess, sys, tempfile

DIR, STORY = os.path.abspath(sys.argv[1]), sys.argv[2]
EDGE, GAP_MAX = 3, 3
BATCH = int(sys.argv[sys.argv.index("--batch") + 1]) if "--batch" in sys.argv else 6
story = json.load(open(os.path.join(DIR, STORY.lstrip("/"))))
name = os.path.splitext(os.path.basename(STORY))[0]
out_dir = os.path.join(DIR, "reviews", name)
thumbs = os.path.join(DIR, "thumbs")
os.makedirs(out_dir, exist_ok=True); os.makedirs(thumbs, exist_ok=True)


def rec(path):
    r = json.load(open(os.path.join(DIR, path.lstrip("/"))))
    return {"path": path, "id": r["source"]["local_identifier"], "id8": r["uuid"][:8], "t": r["taken_at"],
            "kind": r["kind"], "fav": r["favourite"], "place_from": r["place_from"], "file": r["source"]["filename"]}


def tagged(r, why):
    return dict(r, why=why)


segments, chosen = [], {}
prev_end = None
for stop in story["route"]:
    v = json.load(open(os.path.join(DIR, stop["visit"].lstrip("/"))))
    items = [rec(p) for p in v["items"]]
    picks = [tagged(r, "first") for r in items[:EDGE]]
    mids = items[EDGE:-EDGE] if len(items) > 2 * EDGE else []
    if mids:
        picks.append(tagged(mids[len(mids) // 2], "middle"))
    borrowed = [r for r in items if r["place_from"] == "nearby-in-time"]
    picks += [tagged(r, "place borrowed") for r in borrowed[:4] if r["path"] not in {p["path"] for p in picks}]
    picks += [tagged(r, "last") for r in items[-EDGE:] if r["path"] not in {p["path"] for p in picks}]
    picks += [tagged(r, "favourite") for r in items if r["fav"] and r["path"] not in {p["path"] for p in picks}]
    picks.sort(key=lambda r: r["t"])

    # unplaced photos between the previous segment and this one
    gap = []
    if prev_end:
        cands = []
        for d in {prev_end[:10], v["start"][:10]}:
            y, m, dd = d.split("-")
            for f in glob.glob(os.path.join(DIR, "photos", y, m, dd, "*.yobj")):
                p = "/" + os.path.relpath(f, DIR)
                r = rec(p)
                if r["place_from"] is None and prev_end[:16] < r["t"][:16] < v["start"]:
                    cands.append(r)
        cands.sort(key=lambda r: r["t"])
        if len(cands) > GAP_MAX:
            cands = [cands[0], cands[len(cands) // 2], cands[-1]]
        gap = [tagged(r, "unplaced, between") for r in cands]
    prev_end = v["end"]

    segments.append({"visit": stop["visit"], "label": stop["place"], "from": v["start"], "to": v["end"],
                     "items": v["photos"], "note": stop.get("note"), "place": v["place"],
                     "gap_before": gap, "picks": picks})
    for r in picks + gap:
        chosen[r["id8"]] = (r["id"], r["file"])

json.dump({"story": STORY, "label": story["label"], "segments": segments},
          open(os.path.join(out_dir, "picks.json"), "w"), ensure_ascii=False, indent=1)
print(len(segments), "segments,", len(chosen), "pictures")

if "--no-export" in sys.argv:
    sys.exit(0)

EXPORT_JS = """
function run(argv){
  const P = Application('Photos');
  const ids = $.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, null).js.trim().split('\\n');
  P.export(ids.map(i => P.mediaItems.byId(i)), {to: Path(argv[1]), usingOriginals: false, timeout: 1800});
  return 'ok';
}
"""
js = os.path.join(out_dir, ".export.js")
open(js, "w").write(EXPORT_JS)
stem = lambda f: os.path.splitext(f)[0].lower()
todo = [(k, v) for k, v in chosen.items() if not os.path.exists(os.path.join(thumbs, k + ".jpg"))]
# batches of 6 whose filenames do not collide, so each exported file maps back to one item
batches = []
for item in todo:
    for b in batches:
        if len(b) < BATCH and stem(item[1][1]) not in {stem(x[1][1]) for x in b}:
            b.append(item); break
    else:
        batches.append([item])
done = 0
for b in batches:
    tmp = tempfile.mkdtemp(prefix="pick-")
    try:
        ids = os.path.join(tmp, ".ids")
        open(ids, "w").write("\n".join(lid for _, (lid, _) in b))
        out = os.path.join(tmp, "out"); os.makedirs(out)
        subprocess.run(["osascript", "-l", "JavaScript", js, ids, out], check=True, capture_output=True, timeout=1800)
        exported = {stem(f): os.path.join(out, f) for f in os.listdir(out)}
        for id8, (lid, fname) in b:
            src = exported.get(stem(fname))
            if not src:
                print("  not exported", id8, fname, flush=True); continue
            subprocess.run(["qlmanage", "-t", "-s", "480", "-o", out, src], capture_output=True, timeout=120)
            if os.path.exists(src + ".png"):
                subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "70", src + ".png", "--out",
                                os.path.join(thumbs, id8 + ".jpg")], capture_output=True)
                done += 1
        print(f"  {done}/{len(todo)}", flush=True)
    except subprocess.SubprocessError as e:
        print("  batch failed", getattr(e, "stderr", b"")[:300], flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
print("previews in", thumbs)
