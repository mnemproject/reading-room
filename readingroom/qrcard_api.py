"""QR card routes: the sheet page, make a sheet, list, edit where a scan goes, attach, lock, and each card's QR.
A card's permalink comes from `readingroom.permalink.permalink_for`; there is no per-archive override."""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .qrcard import QrCardService
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def _natural(text: str) -> list:
    """`card 2` before `card 10`: the order the page shows a sheet in."""
    import re
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def mount_qrcards(app: FastAPI, svc: QrCardService) -> None:
    @app.get("/qrcards/{archive}/{book}", response_class=HTMLResponse)
    def qrcards_page(archive: str, book: str) -> HTMLResponse:
        return app.state.render("qrcards.html", archive=archive, book=book)

    @app.get("/api/archives/{archive}/books/{book}/qrcards")
    def list_cards(archive: str, book: str):
        try:
            return svc.list(archive, book)
        except JoinError as e:
            return _err(e)

    # SHEETS (readingroom/qrsheet.py): the paper and sticker layouts, and a sheet as a PDF at the paper's exact size.
    # Declared before /qrcards/{card_id} so `sheet.pdf` is never read as a card ID.
    @app.get("/api/qrcards/layouts")
    def layouts():
        from . import qrsheet
        return {"layouts": [dict(item, describe=qrsheet.describe(item)) for item in qrsheet.catalog()],
                "papers": {k: list(v) for k, v in qrsheet.PAPERS.items()}, "grid_sizes": list(qrsheet.GRID_SIZES)}

    @app.get("/api/qrcards/layout")
    def one_layout(id: str):
        from . import qrsheet
        try:
            item = qrsheet.layout(id)
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})
        return dict(item, describe=qrsheet.describe(item))

    @app.get("/api/archives/{archive}/books/{book}/qrcards/sheet.pdf")
    def sheet_pdf(archive: str, book: str, layout: str, batch: str = "", start: int = 1, outline: Optional[str] = None):
        from . import qrsheet
        try:
            lay = qrsheet.layout(layout)
            cards = [c for c in svc.list(archive, book)["cards"] if (c.get("batch") or "single") == (batch or "single")]
            if not cards:
                return JSONResponse(status_code=404, content={"error": "no cards on that sheet"})
            cards.sort(key=lambda c: _natural(c.get("label") or ""))
            pdf = qrsheet.sheet_pdf(lay, cards, start=start, title=f"QR cards · {archive}", brand=archive,
                                    outline=None if outline is None else outline in ("1", "true", "yes"))
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": str(e)})
        except JoinError as e:
            return _err(e)
        name = f"qr-cards-{archive}-{lay['id'].replace(':', '-')}.pdf"
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.post("/api/archives/{archive}/books/{book}/qrcards")
    def create(archive: str, book: str, count: int = Form(1), title: str = Form("")):
        try:
            return svc.create(archive, book, count, title)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/qrcards/{card_id}")
    def get_card(archive: str, book: str, card_id: str):
        try:
            return svc.get(archive, book, card_id)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/qrcards/{card_id}")
    def update(archive: str, book: str, card_id: str, label: Optional[str] = Form(None),
               redirect_to: Optional[str] = Form(None), original_url: Optional[str] = Form(None),
               ipfs: Optional[str] = Form(None)):
        try:
            return svc.update(archive, book, card_id, label=label, redirect_to=redirect_to,
                              original_url=original_url, ipfs=ipfs)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/qrcards/{card_id}/attach")
    def attach(archive: str, book: str, card_id: str, target: str = Form(...),
               redirect_to: Optional[str] = Form(None), original_url: Optional[str] = Form(None),
               ipfs: Optional[str] = Form(None)):
        try:
            return svc.attach(archive, book, card_id, target, redirect_to=redirect_to,
                              original_url=original_url, ipfs=ipfs)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/qrcards/{card_id}/lock")
    def lock(archive: str, book: str, card_id: str):
        try:
            return svc.lock(archive, book, card_id)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/qrcards/{card_id}/qr.svg")
    def qr(archive: str, book: str, card_id: str):
        try:
            return Response(svc.qr_svg(archive, book, card_id), media_type="image/svg+xml",
                            headers={"Cache-Control": "private, max-age=3600"})
        except JoinError as e:
            return _err(e)
