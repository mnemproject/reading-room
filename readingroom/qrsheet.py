"""QR CARD SHEETS: which paper, which sticker layout, where each card sits, and what fits on its face.

One source of geometry (millimetres) for the three ways a sheet leaves the room: the on-screen preview, the
browser's print, and the PDF download (`sheet_pdf`). A layout is one or more SECTIONS, each a grid of identical
labels (`cols` × `rows` of `w` × `h`, the first label's top-left at `left`/`top`, the next one `pitch_x` across and
`pitch_y` down). Several sections on one page make a MIXED sheet (large and small QRs together).

Three kinds:
  - `die-cut`: a commercial A4 sticker sheet. The numbers are the maker's published template (`source`); a layout we
    could not confirm from a published template says `verified: False`, and the page asks the person to print one
    test sheet on plain paper and hold it against a sticker sheet first.
  - `grid`: square labels of one size on any paper, with a gap and a margin, computed. A3, A2 and A1 have no standard
    die-cut sticker sheets: these are printed on a full sticker sheet (or paper) and cut along the outlines.
  - `mix`: sections of different sizes on one page.

The card face adapts to the label (`face`): a wide label puts the QR on the left and the ID, title and link on the
right; a square one stacks the ID under the QR. Small labels keep only the QR and the ID.
"""
from __future__ import annotations

import math
import re
from typing import Optional

PAPERS = {            # name → (width, height) in mm, portrait
    "A4": (210.0, 297.0), "A3": (297.0, 420.0), "A2": (420.0, 594.0), "A1": (594.0, 841.0),
    "Letter": (215.9, 279.4),
}
GRID_SIZES = (30, 40, 50, 70, 100)            # square label sizes offered for a grid (mm)
MIN_QR_MM = 18.0                              # below this a phone may struggle: the page says "test a scan first"


def _section(cols, rows, w, h, left, top, pitch_x, pitch_y) -> dict:
    return {"cols": cols, "rows": rows, "w": w, "h": h, "left": left, "top": top, "pitch_x": pitch_x, "pitch_y": pitch_y}


# Published A4 templates (Avery L-series; other makers copy these codes). Margins and pitch from the template
# tables; L7120's margins were not published where we looked, so it is centred and marked unverified.
_DIE_CUT = [
    ("avery-l7160", "Avery L7160 · 21 per sheet · 63.5 × 38.1 mm", _section(3, 7, 63.5, 38.1, 7.2, 15.15, 66.04, 38.1), True),
    ("avery-l7163", "Avery L7163 · 14 per sheet · 99.1 × 38.1 mm", _section(2, 7, 99.06, 38.1, 4.67, 15.15, 101.6, 38.1), True),
    ("avery-l7173", "Avery L7173 · 10 per sheet · 99.1 × 57 mm", _section(2, 5, 99.06, 57.0, 4.67, 6.0, 101.6, 57.0), True),
    ("avery-l7165", "Avery L7165 · 8 per sheet · 99.1 × 67.7 mm", _section(2, 4, 99.06, 67.73, 4.67, 13.04, 101.6, 67.73), True),
    ("avery-l7120", "Avery L7120 · 35 square QR labels · 35 × 35 mm", _section(5, 7, 35.0, 35.0, 17.5, 26.0, 35.0, 35.0), False),
]
_SOURCE = "Avery template tables (madegooddesigns.com label template list; avery.co.uk product pages)"


def grid(paper: str, size: float, gap: float = 5.0, margin: float = 10.0) -> dict:
    """A grid of `size`-mm square labels on `paper`, `gap` between them, at least `margin` from every edge, the whole
    grid centred. Refuses a size that does not fit even once."""
    if paper not in PAPERS:
        raise ValueError(f"no paper called {paper!r}: one of {', '.join(PAPERS)}")
    if not (10 <= size <= 400) or not (0 <= gap <= 50) or not (0 <= margin <= 50):
        raise ValueError("a grid label is 10–400 mm, its gap 0–50 mm, its margin 0–50 mm")
    pw, ph = PAPERS[paper]
    cols = int((pw - 2 * margin + gap) // (size + gap))
    rows = int((ph - 2 * margin + gap) // (size + gap))
    if cols < 1 or rows < 1:
        raise ValueError(f"a {size:g} mm label does not fit on {paper} with a {margin:g} mm margin")
    used_w, used_h = cols * size + (cols - 1) * gap, rows * size + (rows - 1) * gap
    s = _section(cols, rows, size, size, (pw - used_w) / 2, (ph - used_h) / 2, size + gap, size + gap)
    return _layout(f"grid:{paper}:{size:g}:{gap:g}:{margin:g}",
                   f"{paper} grid · {cols * rows} × {size:g} mm squares", paper, "grid", [s],
                   source="computed: cut along the outlines", verified=True)


def mix(paper: str, big: float, small: float, gap: float = 5.0, margin: float = 10.0) -> dict:
    """One row of `big` squares across the top, then as many rows of `small` squares as fit below."""
    top = grid(paper, big, gap, margin)["sections"][0]
    pw, ph = PAPERS[paper]
    y0 = top["top"] + top["h"] + gap * 2
    cols = int((pw - 2 * margin + gap) // (small + gap))
    rows = int((ph - margin - y0 + gap) // (small + gap))
    if cols < 1 or rows < 1:
        raise ValueError(f"no room for {small:g} mm labels under a row of {big:g} mm on {paper}")
    used_w = cols * small + (cols - 1) * gap
    big_row = dict(top, rows=1)
    small_rows = _section(cols, rows, small, small, (pw - used_w) / 2, y0, small + gap, small + gap)
    n_big, n_small = big_row["cols"], cols * rows
    return _layout(f"mix:{paper}:{big:g}:{small:g}:{gap:g}:{margin:g}",
                   f"{paper} mixed · {n_big} × {big:g} mm + {n_small} × {small:g} mm", paper, "mix",
                   [big_row, small_rows], source="computed: cut along the outlines", verified=True)


def _layout(lid, label, paper, kind, sections, *, source, verified) -> dict:
    out = {"id": lid, "label": label, "paper": paper, "page_mm": list(PAPERS[paper]), "kind": kind,
           "sections": sections, "source": source, "verified": verified}
    out["capacity"] = sum(s["cols"] * s["rows"] for s in sections)
    out["faces"] = [face(s["w"], s["h"]) for s in sections]
    out["qr_mm"] = round(min(f["qr"] for f in out["faces"]), 1)
    out["outline"] = kind != "die-cut"          # a die-cut sheet is already cut: no printed outline
    return out


def catalog() -> list:
    """Every ready-made layout, die-cut first, then a grid of each offered size on each paper, then a mixed A4/A3."""
    out = [_layout(lid, label, "A4", "die-cut", [s], source=_SOURCE, verified=v) for lid, label, s, v in _DIE_CUT]
    for paper in PAPERS:
        for size in GRID_SIZES:
            try:
                out.append(grid(paper, size))
            except ValueError:
                pass
    out.append(mix("A4", 90, 40))
    out.append(mix("A3", 120, 50))
    return out


_GRID_ID = re.compile(r"^grid:([A-Za-z0-9]+):(\d+(?:\.\d+)?)(?::(\d+(?:\.\d+)?))?(?::(\d+(?:\.\d+)?))?$")
_MIX_ID = re.compile(r"^mix:([A-Za-z0-9]+):(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)(?::(\d+(?:\.\d+)?))?(?::(\d+(?:\.\d+)?))?$")


def layout(lid: str) -> dict:
    """The layout named `lid`: a die-cut id, `grid:<paper>:<size>[:<gap>[:<margin>]]` or
    `mix:<paper>:<big>:<small>[:<gap>[:<margin>]]`. Raises ValueError for anything else."""
    lid = str(lid or "")
    for item in catalog()[: len(_DIE_CUT)]:
        if item["id"] == lid:
            return item
    m = _GRID_ID.match(lid)
    if m:
        return grid(m[1], float(m[2]), float(m[3] or 5), float(m[4] or 10))
    m = _MIX_ID.match(lid)
    if m:
        return mix(m[1], float(m[2]), float(m[3]), float(m[4] or 5), float(m[5] or 10))
    raise ValueError(f"no sheet layout called {lid!r}")


def slots(lay: dict) -> list:
    """Every label on one page, in reading order (section by section, row by row): [{x, y, w, h, section}]."""
    out = []
    for i, s in enumerate(lay["sections"]):
        for r in range(s["rows"]):
            for c in range(s["cols"]):
                out.append({"x": s["left"] + c * s["pitch_x"], "y": s["top"] + r * s["pitch_y"],
                            "w": s["w"], "h": s["h"], "section": i})
    return out


def place(lay: dict, n: int, start: int = 1) -> list:
    """Where `n` cards go when the first sheet's labels before `start` are already used: [{page, slot}], one per
    card, in order. Later pages start at the first label."""
    per = lay["capacity"]
    if not 1 <= start <= per:
        raise ValueError(f"start at a label from 1 to {per}")
    out, k = [], start - 1
    for _ in range(n):
        out.append({"page": k // per, "slot": k % per})
        k += 1
    return out


def face(w: float, h: float) -> dict:
    """What fits on a `w` × `h` mm label, all in mm: the QR's side and position, the ID's font size and where the
    title, link and writing lines go (or None when they do not fit). `side` puts the QR left of the text; `stack`
    puts the ID under it."""
    pad = max(1.5, min(w, h) * 0.06)
    if w >= h * 1.35:
        qr = min(h - 2 * pad, w * 0.5)
        tx, tw = pad + qr + pad * 1.5, w - qr - pad * 3.5
        id_pt = max(5.0, min(tw / (7 * 0.6) * 72 / 25.4, h * 0.26 * 72 / 25.4, 20.0))
        return {"mode": "side", "pad": pad, "qr": round(qr, 2), "qr_x": pad, "qr_y": pad,
                "text_x": tx, "text_w": tw, "id_pt": round(id_pt, 1),
                "title": h >= 22 and tw >= 22, "link": h >= 30 and tw >= 30, "lines": h >= 45 and tw >= 30,
                "brand": h >= 30, "scan_note": h >= 40}
    band = max(3.5, min(w, h) * 0.12)
    title = h >= 80
    qr = max(5.0, min(w - 2 * pad, h - 2 * pad - band - (band * 0.8 if title else 0)))
    id_pt = max(5.0, min((w - 2 * pad) / (7 * 0.6) * 72 / 25.4, band * 0.75 * 72 / 25.4, 22.0))
    return {"mode": "stack", "pad": pad, "qr": round(qr, 2), "qr_x": (w - qr) / 2, "qr_y": pad,
            "id_y": pad + qr + band * 0.8, "id_pt": round(id_pt, 1), "title": title,
            "title_y": pad + qr + band * 1.6, "link": h >= 70, "lines": False, "brand": False, "scan_note": False}


def describe(lay: dict) -> str:
    """One line for the page: how many, how big the QR is, and whether to test it first."""
    bits = [f"{lay['capacity']} per sheet", f"QR {lay['qr_mm']:g} mm", lay["paper"]]
    if lay["qr_mm"] < MIN_QR_MM:
        bits.append("small QR: test a scan before printing many")
    if not lay["verified"]:
        bits.append("margins not confirmed: print one test sheet on plain paper and hold it against a sticker sheet")
    return " · ".join(bits)


def pages_needed(lay: dict, n: int, start: int = 1) -> int:
    return max(1, math.ceil((start - 1 + n) / lay["capacity"]))


def safe_title(text: Optional[str]) -> str:
    """A title for the PDF's built-in fonts (Windows-1252). Characters outside it become `?`; the browser's print
    shows every script."""
    return (text or "").encode("cp1252", "replace").decode("cp1252")


# ------------------------------------------------------------------ the PDF (vector, no dependency beyond qrcode)
_PT = 72 / 25.4                     # points per mm
_MM = 25.4 / 72                     # mm per point
_FONTS = {"H": "Helvetica", "HB": "Helvetica-Bold", "C": "Courier", "CB": "Courier-Bold"}
_AVG = {"H": 0.52, "HB": 0.56, "C": 0.6, "CB": 0.6}     # average glyph width, in em, for fitting text


def _esc(text: str) -> bytes:
    b = safe_title(text).encode("cp1252")
    return b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _fit(text: str, font: str, pt: float, width_mm: float) -> str:
    """`text` cut to what fits in `width_mm` at `pt` (an estimate from the font's average width), with an ellipsis."""
    most = int(width_mm / (pt * _MM * _AVG[font]))
    text = text or ""
    if len(text) <= most:
        return text
    return text[: max(0, most - 1)] + "…" if most > 1 else ""


def _wrap(text: str, font: str, pt: float, width_mm: float, lines: int) -> list:
    per = max(1, int(width_mm / (pt * _MM * _AVG[font])))
    out = [text[i:i + per] for i in range(0, len(text or ""), per)]
    return out[:lines]


class _Page:
    def __init__(self, page_h_mm: float):
        self.h = page_h_mm
        self.ops: list = []

    def rect(self, x, y, w, h, *, fill=True, gray=0.0, line=0.25):
        X, Y, W, H = x * _PT, (self.h - y - h) * _PT, w * _PT, h * _PT
        if fill:
            self.ops.append(b"%.3f g %.3f %.3f %.3f %.3f re f" % (gray, X, Y, W, H))
        else:
            self.ops.append(b"%.3f G %.2f w %.3f %.3f %.3f %.3f re S" % (gray, line, X, Y, W, H))

    def text(self, x, y_baseline, text, font="H", pt=8.0, gray=0.0, *, center_w=None):
        if not text:
            return
        if center_w is not None:
            x = x + max(0.0, (center_w - len(text) * pt * _MM * _AVG[font]) / 2)
        self.ops.append(b"BT %.3f g /%s %.2f Tf %.3f %.3f Td (%s) Tj ET" % (
            gray, font.encode(), pt, x * _PT, (self.h - y_baseline) * _PT, _esc(text)))

    def path_fill(self, rects: list, gray=0.0):
        """Many rectangles filled as ONE path: no edge between neighbours for a viewer to anti-alias into a seam."""
        if not rects:
            return
        body = b" ".join(b"%.3f %.3f %.3f %.3f re" % (x * _PT, (self.h - y - h) * _PT, w * _PT, h * _PT)
                         for x, y, w, h in rects)
        self.ops.append(b"%.3f g " % gray + body + b" f")

    def rotated(self, cx, cy, text, font, pt, degrees, rgb):
        """`text` centred on (cx, cy) mm, turned `degrees` anticlockwise, in colour `rgb`."""
        a = math.radians(degrees)
        half = len(text) * pt * _MM * _AVG[font] / 2
        x = cx - half * math.cos(a) + (pt * _MM * 0.35) * math.sin(a)
        y = cy + half * math.sin(a) + (pt * _MM * 0.35) * math.cos(a)        # y grows downward in mm
        c, s_ = math.cos(a), math.sin(a)
        self.ops.append(b"BT %.3f %.3f %.3f rg /%s %.2f Tf %.4f %.4f %.4f %.4f %.3f %.3f Tm (%s) Tj ET" % (
            rgb[0], rgb[1], rgb[2], font.encode(), pt, c, s_, -s_, c, x * _PT, (self.h - y) * _PT, _esc(text)))

    def line(self, x1, y, x2, gray=0.75, width=0.3):
        self.ops.append(b"%.3f G %.2f w %.3f %.3f m %.3f %.3f l S" % (
            gray, width, x1 * _PT, (self.h - y) * _PT, x2 * _PT, (self.h - y) * _PT))


def _qr_matrix(payload: str) -> list:
    import qrcode
    import qrcode.constants
    q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
    q.add_data(payload)
    q.make(fit=True)
    return q.get_matrix()


PREVIEW_RGB = (0.86, 0.36, 0.36)


def _preview(pg: _Page, slot: dict) -> None:
    """A STAGED card is not in the archive yet: PREVIEW across the label, as on the page."""
    size = min(slot["w"], slot["h"])
    pt = max(7.0, min(28.0, size * 0.42))
    pg.rotated(slot["x"] + slot["w"] / 2, slot["y"] + slot["h"] / 2, "PREVIEW", "HB", pt, 30, PREVIEW_RGB)


def _draw_card(pg: _Page, slot: dict, f: dict, card: dict, outline: bool) -> None:
    x0, y0, w, h = slot["x"], slot["y"], slot["w"], slot["h"]
    if outline:
        pg.rect(x0, y0, w, h, fill=False, gray=0.7, line=0.25)
    m = _qr_matrix(card.get("qr") or card.get("permalink") or "")
    n = len(m)
    cell = f["qr"] / n
    qx, qy = x0 + f["qr_x"], y0 + f["qr_y"]
    runs = []
    for r, row in enumerate(m):                      # runs of dark modules, one rectangle each, one path in all
        c = 0
        while c < n:
            if row[c]:
                s = c
                while c < n and row[c]:
                    c += 1
                runs.append((qx + s * cell, qy + r * cell, (c - s) * cell, cell))
            else:
                c += 1
    pg.path_fill(runs)
    did, title, link = card.get("display_id", ""), card.get("title_text", ""), card.get("permalink") or ""
    if f["mode"] == "side":
        tx, tw = x0 + f["text_x"], f["text_w"]
        y = y0 + f["pad"]
        if f["brand"]:
            pg.text(tx, y + 7 * _MM, _fit(card.get("brand") or "", "HB", 7, tw), "HB", 7)
            y += 8 * _MM + 1
        y += f["id_pt"] * _MM * 0.85
        pg.text(tx, y, did, "CB", f["id_pt"], gray=0.0)
        if f["title"]:
            y += 4.2
            tpt = max(5.5, min(7.5, tw / (max(1, len(title)) * _MM * _AVG["H"])))    # shrink a little before cutting
            pg.text(tx, y, _fit(title, "H", tpt, tw), "H", tpt)
        link_lines = _wrap(link, "C", 5, tw, 2) if f["link"] else []
        bottom = y0 + h - f["pad"] - len(link_lines) * 2.2
        if f["lines"]:
            ly = y + 6.5
            while ly < bottom - 1.5:
                pg.line(tx, ly, tx + tw)
                ly += 5.6
        for i, part in enumerate(link_lines):
            pg.text(tx, bottom + 1.8 + i * 2.2, part, "C", 5, gray=0.45)
    else:
        inner = w - 2 * f["pad"]
        pg.text(x0 + f["pad"], y0 + f["id_y"], did, "CB", f["id_pt"], center_w=inner)
        if f["title"]:
            pg.text(x0 + f["pad"], y0 + f["title_y"], _fit(title, "H", 7, inner), "H", 7, center_w=inner)
        if f["link"]:
            part = _fit(link, "C", 4.5, inner)
            pg.text(x0 + f["pad"], y0 + h - f["pad"], part, "C", 4.5, gray=0.45, center_w=inner)
    if card.get("staged"):
        _preview(pg, slot)


def sheet_pdf(lay: dict, cards: list, *, start: int = 1, outline: Optional[bool] = None, title: str = "",
              brand: str = "") -> bytes:
    """The sheet as a PDF at the paper's exact size, one page per sheet: each card's QR as vector rectangles, its ID,
    and (where the label has room) its title, writing lines and link. A card still STAGED (not pushed) carries a
    PREVIEW mark across it. `cards` are the room's card views
    (display_id, label, qr, permalink). `brand` is the name printed at the top of a wide label: the chain's (the
    archive's) name, so a card on a wall says which archive it belongs to. `outline` draws cut lines (default: grids and mixed sheets, not die-cut)."""
    outline = lay["outline"] if outline is None else outline
    pw, ph = lay["page_mm"]
    sl = slots(lay)
    pages = [_Page(ph) for _ in range(pages_needed(lay, len(cards), start))]
    for card, pos in zip(cards, place(lay, len(cards), start)):
        s = sl[pos["slot"]]
        auto = re.fullmatch(r"card [A-Z0-9]{3}-[A-Z0-9]{3}", card.get("label") or "")
        _draw_card(pages[pos["page"]], s, lay["faces"][s["section"]],
                   dict(card, title_text="" if auto else (card.get("label") or ""), brand=brand), outline)
    objs: list = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font_ids = {k: add(b"<< /Type /Font /Subtype /Type1 /BaseFont /%s /Encoding /WinAnsiEncoding >>" % v.encode())
                for k, v in _FONTS.items()}
    res = b"<< /Font << " + b" ".join(b"/%s %d 0 R" % (k.encode(), i) for k, i in font_ids.items()) + b" >> >>"
    pages_id = len(objs) + 1 + 2 * len(pages) + 0          # placeholder index, fixed below
    page_ids = []
    kids_at = len(objs) + 1                                  # the Pages object comes first, then each page + stream
    add(b"")                                                 # Pages, filled in below
    for pg in pages:
        stream = b"\n".join(pg.ops)
        sid = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.3f %.3f] /Resources %s /Contents %d 0 R >>"
                            % (kids_at, pw * _PT, ph * _PT, res, sid)))
    objs[kids_at - 1] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % i for i in page_ids) + \
        b"] /Count %d >>" % len(page_ids)
    info = add(b"<< /Title (%s) /Producer (Reading Room) >>" % _esc(title or "QR cards"))
    cat = add(b"<< /Type /Catalog /Pages %d 0 R >>" % kids_at)
    del pages_id
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, cat, info, xref)
    return bytes(out)
