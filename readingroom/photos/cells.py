#!/usr/bin/env python3
"""items.json -> cells.json: one 0.1-degree (~11 km) cell per place photographed, at the median coordinate.
    python3 cells.py <dir>/_raw
"""
import collections, json, os, statistics, sys
raw = sys.argv[1]
cells = collections.defaultdict(list)
for x in json.load(open(os.path.join(raw, "items.json")))["items"]:
    la, lo = (x.get("loc") or [None, None])[:2]
    if la is not None:
        cells[f"{round(la, 1):.1f},{round(lo, 1):.1f}"].append((la, lo))
out = [{"key": k, "lat": statistics.median(a for a, _ in v), "lon": statistics.median(b for _, b in v), "n": len(v)}
       for k, v in cells.items()]
out.sort(key=lambda c: -c["n"])
json.dump(out, open(os.path.join(raw, "cells.json"), "w"))
print(len(out), "cells")
