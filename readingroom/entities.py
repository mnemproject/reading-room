"""ENTITY SEARCH (E3; archivist entities plan B.4 and C.5, skill mnem-graph-review "Reuse before minting").

The graph review round links a photo to the people, places, things and events it shows, and must REUSE an entity
record before it mints one. The records live in the archive's entities volume (the `/entities` namespace's book):

    /people/<aa>/<uuid>.yobj           entity_individual
    /organisations/<aa>/<uuid>.yobj    entity_institution
    /places/<aa>/<uuid>.yobj           location
    /things/<aa>/<uuid>.yobj           thing
    /events/<YYYY>/<MM>/<DD>/<slug>.yobj    event

This searches them, READS ONLY: by name, label, display name, canonical key and aliases (people, organisations,
things), by coordinates within a radius (places: about 150 m by default), and by date (events). It reads the book
as the next push would land it: the anchored records from the index listing, overlaid with what is staged in this
room (an entity staged a minute ago in the same round is found; one staged for deletion is not). A record that cannot
be read is COUNTED and named in `unreadable`, never silently left out, so an empty answer is never mistaken for "no
such entity" when part of the volume could not be read. A near match is a candidate shown to the person; nothing here
merges or mints."""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Optional

from .session import JoinError

KINDS = {"people": "/people", "organisations": "/organisations", "places": "/places", "things": "/things",
         "events": "/events"}
MAX_DEPTH = 6
MAX_RESULTS = 200
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def norm(s) -> str:
    """The comparison form of a name: accents dropped, case folded, anything that is not a letter or digit one space.
    "Bedok Reservoir Park" and "bedok-reservoir  park" compare equal."""
    if not isinstance(s, str):
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", s).split())


def string_list(value) -> tuple:
    """(a list of strings, whether the value was malformed). A record's list field (aliases) is used for matching and
    returned to the page ONLY in this form: a number is no list, a bare string is not a list of one-character
    aliases, and a non-string entry is dropped. The malformed record stays searchable by its other fields and is
    named in the answer's `odd` list."""
    if value is None:
        return [], False
    if not isinstance(value, list):
        return [], True
    kept = [a for a in value if isinstance(a, str)]
    return kept, len(kept) != len(value)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres (haversine, mean Earth radius)."""
    r = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


class EntityService:
    def __init__(self, books, browse, staging):
        self.books = books
        self.browse = browse
        self.staging = staging

    # ------------------------------------------------------------------ reading the volume
    def _walk(self, archive: str, book: str, folder: str, depth: int = 0):
        """(path, listing kuri) for every `.yobj` under `folder` in the ANCHORED book, paging the index listing."""
        if depth > MAX_DEPTH:
            raise JoinError(f"folder nesting deeper than {MAX_DEPTH} at {folder}: not an entities layout")
        cursor = None
        while True:
            try:
                listing = self.browse.list_folder(archive, book, folder, cursor=cursor, limit=500)
            except JoinError as e:
                if depth == 0 and ("404" in str(e) or "not found" in str(e).lower()):
                    return                     # the kind's folder is not there yet: nothing anchored under it
                raise
            for entry in listing.get("entries") or []:
                if entry.get("is_folder"):
                    yield from self._walk(archive, book, entry["path"], depth + 1)
                elif str(entry.get("path", "")).endswith(".yobj"):
                    yield entry["path"], entry.get("kuri")
            cursor = listing.get("next_cursor")
            if not cursor:
                return

    def _records(self, archive: str, book: str, folders: list) -> tuple:
        """({path: (record, staged?)}, [unreadable paths]) under `folders`, anchored overlaid with staged."""
        from content.cascade import normalize_path
        out: dict = {}
        unreadable: list = []
        under = tuple(f.rstrip("/") + "/" for f in folders)
        anchored: dict = {}
        for f in folders:
            for path, kuri in self._walk(archive, book, f):
                anchored[path] = kuri
        kl, _ = self.staging._kl(archive, book)
        staged_add, staged_gone = {}, set()
        for a in kl.pending_log.actions:
            if not a.path.startswith(under) or not a.path.endswith(".yobj"):
                continue
            if a.kind == "add":
                staged_add[a.path] = a
                staged_gone.discard(a.path)
            else:
                staged_gone.add(a.path)
                staged_add.pop(a.path, None)
        kuris = [k for p, k in anchored.items() if k and p not in staged_add and p not in staged_gone]
        batch = self.browse.read_records(archive, book, kuris) if kuris else {"records": {}, "errors": {}}
        for path, kuri in anchored.items():
            if path in staged_add or path in staged_gone:
                continue
            rec = (batch.get("records") or {}).get(kuri) if kuri else None
            if rec is None:
                try:
                    rec = self.browse.read_record(archive, book, path)
                except JoinError:
                    unreadable.append(path)
                    continue
            if isinstance(rec, dict):
                out[normalize_path(path)] = (rec, False)
            else:
                unreadable.append(path)
        for path, a in staged_add.items():
            rec = self.staging._staged_record(kl, a.content_kuri)
            if isinstance(rec, dict):
                out[path] = (rec, True)
            else:
                unreadable.append(path)
        return out, sorted(unreadable)

    # ------------------------------------------------------------------ search
    def search(self, archive: str, book: str, *, q: Optional[str] = None, kind: Optional[str] = None,
               lat: Optional[float] = None, lon: Optional[float] = None, radius_m: float = 150.0,
               date: Optional[str] = None, limit: int = 50) -> dict:
        if kind is not None and kind not in KINDS:
            raise JoinError(f"kind is one of {', '.join(KINDS)}, not {kind!r}")
        if (lat is None) != (lon is None):
            raise JoinError("coordinates are a pair: send both lat and lon")
        if lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise JoinError("lat is between -90 and 90, lon between -180 and 180")
        if not (0 < radius_m <= 50_000):
            raise JoinError("radius_m is between 0 and 50 000 metres")
        want = norm(q) if q else ""
        if q is not None and q.strip() and not want:
            raise JoinError("the search text has no letters or digits to match")
        day = None
        if date:
            m = _DATE.match(date.strip())
            if not m:
                raise JoinError("date is YYYY-MM-DD")
            day = m.groups()
        if not (want or lat is not None or day):
            raise JoinError("search by q (a name, alias or canonical key), by lat+lon (places), or by date (events)")
        limit = max(1, min(int(limit), MAX_RESULTS))

        if day and kind in (None, "events") and not want and lat is None:
            folders = [f"/events/{day[0]}/{day[1]}/{day[2]}"]
        elif lat is not None and not want and kind is None:
            folders = [KINDS["places"]]
        else:
            folders = [KINDS[kind]] if kind else list(KINDS.values())
        records, unreadable = self._records(archive, book, folders)

        # the URI an edge to each hit stores (Q-A8: another book is linked by its metarium:// URI)
        from .conversation import format_uri
        genesis = (self.books.join.join_response(archive) or {}).get("genesis")
        row = next((b for b in self.books.books(archive) if b.get("uuid") == book), None)
        channel = int(row["channel"]) if row and row.get("channel") is not None else None

        def uri(path: str) -> Optional[str]:
            return format_uri(genesis, channel, path) if genesis and channel is not None else None

        hits, odd = [], []
        for path, (rec, staged) in records.items():
            aliases, malformed = string_list(rec.get("aliases"))
            if malformed:
                odd.append(path)
            k = next((name for name, root in KINDS.items() if path.startswith(root + "/")), None)
            if kind and k != kind:
                continue
            score, match, dist = 0, None, None
            if want:
                fields = [("canonical_key", rec.get("canonical_key")), ("name", rec.get("name")),
                          ("display_name", rec.get("display_name")), ("label", rec.get("label"))]
                fields += [("alias", a) for a in aliases]
                for field, value in fields:
                    v = norm(value)
                    if not v:
                        continue
                    s = 3 if v == want else 2 if v.startswith(want) else 1 if want in v else 0
                    if s > score:
                        score, match = s, field
                if not score:
                    continue
            if lat is not None:
                c = rec.get("coordinates") if isinstance(rec.get("coordinates"), dict) else None
                try:
                    dist = distance_m(lat, lon, float(c["lat"]), float(c["lon"])) if c else None
                except (KeyError, TypeError, ValueError):
                    dist = None
                if dist is None or dist > radius_m:
                    continue
            if day and k == "events":
                starts = str(rec.get("starts_at") or "")
                if not starts.startswith("-".join(day)) and not path.startswith(f"/events/{day[0]}/{day[1]}/{day[2]}/"):
                    continue
            elif day and not (want or lat is not None):
                continue
            hits.append({"path": path, "kind": k, "ytype": rec.get("ytype"), "label": rec.get("label"),
                         "name": rec.get("name"), "display_name": rec.get("display_name"),
                         "canonical_key": rec.get("canonical_key"), "aliases": aliases,
                         "coordinates": rec.get("coordinates"), "starts_at": rec.get("starts_at"),
                         "uri": uri(path), "staged": staged,
                         "absorbed_by": rec.get("absorbed_by"), "match": match,
                         "score": score, "distance_m": round(dist, 1) if dist is not None else None})
        # exact before prefix before substring; nearest first; a retired record (absorbed_by) after the living ones
        hits.sort(key=lambda h: (bool(h["absorbed_by"]), -h["score"],
                                 h["distance_m"] if h["distance_m"] is not None else 0.0, h["path"]))
        return {"results": hits[:limit], "total": len(hits), "scanned": len(records), "unreadable": unreadable,
                "odd": sorted(odd),
                "complete": not unreadable,
                "note": ("a near match is a candidate to show the person, never merged silently; a retired record "
                         "names its survivor in absorbed_by")}
