#!/usr/bin/env python3
"""Lay a draft channel over a photo library's metadata: photos by day, places, visits, a timeline.

    python3 build.py <channel dir>

Reads  <dir>/_raw/items.json        (from photos-dump.js: id, time, location, filename, favourite)
       <dir>/_raw/places-cache.json (from geocode.swift: cell -> place names)
Writes <dir>/photos/YYYY/MM/DD/*.yobj, places/**.yobj, visits/YYYY/*.yobj, timeline/YYYY.yobj,
       site/data.js, channel.json. outbox/ is created once and never touched again.

Nothing is copied out of Photos: each record points at the asset by its Photos identifier, so the
picture stays in iCloud Photos and on the phone. Re-running rebuilds everything except outbox/.
"""
import collections, datetime as dt, glob, hashlib, json, os, re, shutil, sys

DIR = os.path.abspath(sys.argv[1])
RAW = os.path.join(DIR, "_raw")
GAP_DAYS = 2            # a visit ends when the place changes or no photo for this long
INFER_HOURS = 4         # an untagged photo takes the place of the nearest tagged one within this window
REBUILT = ["photos", "places", "visits", "timeline", "site/data.js"]


def slug(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return s or "unknown"


def uid(*parts):
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


def write(rel, obj):
    p = os.path.join(DIR, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def local_naive(iso):
    # Photos hands JXA the wall-clock time it shows; JXA read it in this Mac's zone. Undo that.
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def kind_of(name):
    ext = name.rsplit(".", 1)[-1].lower()
    if ext in ("mov", "mp4", "3gp", "m4v"):
        return "video"
    if ext == "png":
        return "screenshot"
    return "photo"


def place_of(rec):
    if not rec or rec.get("none"):
        return None
    town = rec.get("locality") or rec.get("subadmin") or rec.get("name") or rec.get("ocean") or rec.get("water")
    country = rec.get("country") or rec.get("ocean") or "Somewhere"
    region = rec.get("admin") or ""
    return {"town": town or region or country, "region": region, "country": country,
            "cc": (rec.get("cc") or "xx").lower(), "tz": rec.get("tz", "")}


def main():
    items = json.load(open(os.path.join(RAW, "items.json")))["items"]
    cache = json.load(open(os.path.join(RAW, "places-cache.json")))

    for r in REBUILT:
        p = os.path.join(DIR, r)
        shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else (os.path.exists(p) and os.remove(p))

    # places, keyed by town/region/country
    places = {}
    cell_place = {}
    for key, rec in cache.items():
        pl = place_of(rec)
        if not pl:
            continue
        pkey = f"{pl['cc']}/{slug(pl['region'])}/{slug(pl['town'])}"
        places.setdefault(pkey, dict(pl, key=pkey, cells=[]))["cells"].append(key)
        cell_place[key] = pkey

    rows = []
    for x in items:
        if not x.get("t"):
            continue
        t = local_naive(x["t"])
        la, lo = (x.get("loc") or [None, None])[:2]
        pkey = None
        if la is not None:
            pkey = cell_place.get(f"{round(la, 1):.1f},{round(lo, 1):.1f}")
        rows.append({"id": x["id"], "t": t, "lat": la, "lon": lo, "f": x["f"], "fav": bool(x.get("fav")),
                     "kind": kind_of(x["f"]), "place": pkey, "how": "gps" if pkey else None})
    rows.sort(key=lambda r: r["t"])

    # untagged photos borrow the place of the nearest tagged neighbour in time
    tagged = [i for i, r in enumerate(rows) if r["place"]]
    j = 0
    for i, r in enumerate(rows):
        if r["place"] or r["kind"] == "screenshot":   # a screenshot shows a screen, not where you stood
            continue
        while j + 1 < len(tagged) and tagged[j + 1] < i:
            j += 1
        best = None
        for k in (tagged[j] if tagged else None, tagged[j + 1] if j + 1 < len(tagged) else None):
            if k is None:
                continue
            gap = abs((rows[k]["t"] - r["t"]).total_seconds()) / 3600
            if gap <= INFER_HOURS and (best is None or gap < best[0]):
                best = (gap, k)
        if best:
            r["place"], r["how"] = rows[best[1]]["place"], "nearby-in-time"

    # visits: consecutive runs in one place
    visits = []
    for r in rows:
        if not r["place"]:
            continue
        v = visits[-1] if visits else None
        if v and v["place"] == r["place"] and (r["t"] - v["end"]).days < GAP_DAYS:
            v["end"] = r["t"]; v["items"].append(r)
        else:
            visits.append({"place": r["place"], "start": r["t"], "end": r["t"], "items": [r]})

    # home base per year: the place with the most photo-days that year
    days_by_year = collections.defaultdict(lambda: collections.defaultdict(set))
    for r in rows:
        if r["place"]:
            days_by_year[r["t"].year][r["place"]].add(r["t"].date())
    home = {y: max(c, key=lambda p: len(c[p])) for y, c in days_by_year.items()}

    for v in visits:
        v["id"] = uid(v["place"], v["start"].isoformat())
        v["days"] = len({r["t"].date() for r in v["items"]})
        v["home"] = home.get(v["start"].year) == v["place"]
        for r in v["items"]:
            r["visit"] = v["id"]

    # --- write records ---
    for r in rows:
        d = r["t"]
        pid = r["id"].split("/")[0]
        rec = {
            "ytype": "draft:photo", "ytype_label": "Photo (pointer)", "uuid": pid.lower(),
            "label": r["f"], "kind": r["kind"], "favourite": r["fav"],
            "taken_at": d.isoformat(timespec="seconds"),
            "location": ({"lat": r["lat"], "lon": r["lon"]} if r["lat"] is not None else None),
            "place": (f"/places/{r['place']}.yobj" if r["place"] else None), "place_from": r["how"],
            "visit": (f"/visits/{d.year}/{r['visit']}.yobj" if r.get("visit") else None),
            "source": {"app": "Apple Photos (iCloud)", "local_identifier": r["id"], "filename": r["f"],
                       "bytes": "stay in iCloud Photos; not copied"},
        }
        write(f"photos/{d:%Y/%m/%d}/{pid[:8].lower()}-{slug(r['f'])}.yobj", rec)

    place_visits = collections.defaultdict(list)
    for v in visits:
        place_visits[v["place"]].append(v)
    for pkey, pl in places.items():
        vs = place_visits.get(pkey, [])
        if not vs:
            continue
        items_here = [r for v in vs for r in v["items"]]
        lat = sorted(r["lat"] for r in items_here if r["lat"] is not None)
        lon = sorted(r["lon"] for r in items_here if r["lon"] is not None)
        pl.update(lat=lat[len(lat) // 2] if lat else None, lon=lon[len(lon) // 2] if lon else None,
                  photos=len(items_here), visits=len(vs), days=sum(v["days"] for v in vs),
                  first=vs[0]["start"].date().isoformat(), last=vs[-1]["end"].date().isoformat())
        write(f"places/{pkey}.yobj", {
            "ytype": "draft:place", "ytype_label": "Place", "uuid": uid(pkey), "label": pl["town"],
            "region": pl["region"], "country": pl["country"], "cc": pl["cc"], "timezone": pl["tz"],
            "centre": {"lat": pl["lat"], "lon": pl["lon"]}, "photos": pl["photos"], "visits": pl["visits"],
            "days": pl["days"], "first_seen": pl["first"], "last_seen": pl["last"],
            "visit_list": [f"/visits/{v['start'].year}/{v['id']}.yobj" for v in vs],
        })

    for v in visits:
        pl = places[v["place"]]
        write(f"visits/{v['start'].year}/{v['id']}.yobj", {
            "ytype": "draft:visit", "ytype_label": "Visit", "uuid": v["id"],
            "label": f"{pl['town']}, {v['start']:%d %b %Y}", "place": f"/places/{v['place']}.yobj",
            "start": v["start"].isoformat(timespec="minutes"), "end": v["end"].isoformat(timespec="minutes"),
            "days": v["days"], "home_base": v["home"], "photos": len(v["items"]),
            "items": [f"/photos/{r['t']:%Y/%m/%d}/{r['id'].split('/')[0][:8].lower()}-{slug(r['f'])}.yobj"
                      for r in v["items"]],
        })

    by_year = collections.defaultdict(list)
    for v in visits:
        by_year[v["start"].year].append(v)
    for y, vs in by_year.items():
        write(f"timeline/{y}.yobj", {
            "ytype": "draft:timeline", "ytype_label": "Year", "label": str(y),
            "home_base": f"/places/{home[y]}.yobj" if y in home else None,
            "photos": sum(1 for r in rows if r["t"].year == y),
            "visits": [f"/visits/{y}/{v['id']}.yobj" for v in vs],
        })

    # --- the page's data (compact) ---
    def pid8(r):
        return r["id"].split("/")[0][:8].lower()
    site = {
        "built": dt.datetime.now().isoformat(timespec="seconds"),
        "totals": {"items": len(rows), "gps": sum(1 for r in rows if r["how"] == "gps"),
                   "inferred": sum(1 for r in rows if r["how"] == "nearby-in-time"),
                   "placed": sum(1 for r in rows if r["place"])},
        "years": {y: {"photos": sum(1 for r in rows if r["t"].year == y), "home": home.get(y)}
                  for y in sorted({r["t"].year for r in rows})},
        "places": {k: {"town": p["town"], "region": p["region"], "country": p["country"], "cc": p["cc"],
                       "lat": p["lat"], "lon": p["lon"], "photos": p["photos"], "visits": p["visits"],
                       "days": p["days"], "first": p["first"], "last": p["last"]}
                   for k, p in places.items() if p.get("photos")},
        "visits": [{"id": v["id"], "p": v["place"], "s": v["start"].date().isoformat(),
                    "e": v["end"].date().isoformat(), "d": v["days"], "n": len(v["items"]), "home": v["home"],
                    "fav": sum(1 for r in v["items"] if r["fav"]),
                    "v": sum(1 for r in v["items"] if r["kind"] == "video")} for v in visits],
    }
    # stories are written by hand (not rebuilt). A visit's id follows its first photo, so a rule change can
    # move it: re-link each stop to the visit in the same town whose dates overlap, and refresh the counts.
    site["stories"] = []
    for f in sorted(glob.glob(os.path.join(DIR, "stories", "*", "*.yobj"))):
        s = json.load(open(f))
        relinked, used = 0, set()
        for st in s.get("route", []):
            path = os.path.join(DIR, st["visit"].lstrip("/"))
            if not os.path.exists(path):
                for v in visits:
                    p = places[v["place"]]
                    if p["town"] == st["place"] and v["id"] not in used \
                            and v["start"].date().isoformat() <= st["to"] and v["end"].date().isoformat() >= st["from"]:
                        st["visit"] = f"/visits/{v['start'].year}/{v['id']}.yobj"
                        relinked += 1
                        break
                else:
                    st["visit_lost"] = True
                    continue
            vrec = json.load(open(os.path.join(DIR, st["visit"].lstrip("/"))))
            used.add(vrec["uuid"])
            st["items"] = vrec["photos"]
            st.pop("visit_lost", None)
        if s.get("route"):
            s["items"] = sum(st["items"] for st in s["route"])
            route_refs = {st["visit"] for st in s["route"]}
            s["graph"] = [g for g in s.get("graph", []) if g.get("rel") != "route"] + \
                [{"rel": "route", "to": v} for v in dict.fromkeys(st["visit"] for st in s["route"])]
            with open(f, "w") as fh:
                json.dump(s, fh, ensure_ascii=False, indent=1)
        if relinked:
            print(f"  {os.path.basename(f)}: re-linked {relinked} stop(s)")
        nm = os.path.splitext(os.path.basename(f))[0]
        site["stories"].append({"name": nm, "label": s.get("label"), "s": s.get("start"), "e": s.get("end"),
                                "review": os.path.exists(os.path.join(DIR, "reviews", nm, "picks.json"))})
    os.makedirs(os.path.join(DIR, "site"), exist_ok=True)
    with open(os.path.join(DIR, "site/data.js"), "w") as f:
        f.write("window.TRELLIS=" + json.dumps(site, ensure_ascii=False, separators=(",", ":")) + ";\n")
    shutil.copy(os.path.join(os.path.dirname(__file__), "..", "site", "index.html"), os.path.join(DIR, "site/index.html"))

    manifest_p = os.path.join(DIR, "channel.json")
    manifest = json.load(open(manifest_p)) if os.path.exists(manifest_p) else {}
    manifest.update({
        "kind": "draft-channel", "never_pushed": True, "chain": None,
        "built": site["built"], "counts": {"photos": len(rows), "places": len(site["places"]),
                                           "visits": len(visits), "years": len(by_year)},
    })
    with open(manifest_p, "w") as f:
        json.dump(manifest, f, indent=1)

    ob = os.path.join(DIR, "outbox")
    if not os.path.isdir(ob):
        os.makedirs(ob)
        with open(os.path.join(ob, "outbox.json"), "w") as f:
            json.dump({"targets": {}}, f, indent=1)

    print(json.dumps(manifest["counts"]), json.dumps(site["totals"]))


if __name__ == "__main__":
    main()
