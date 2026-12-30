"""The routes of the person's own identities (own_identity.py): the setup screen's list, the address to share, and which
address new archives use. Public facts only. Making one, backing it up and bringing it back are the join's own routes with
`@own` in the archive's place (join_api.py)."""
from __future__ import annotations

import base64

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, JSONResponse

from .own_identity import message_for, qr_svg
from .session import OWN_SLOT, JoinError, JoinService


def mount_own(app: FastAPI, svc: JoinService) -> None:
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page() -> HTMLResponse:
        return app.state.render("settings.html")

    @app.get("/api/own")
    def own():
        """Every identity this computer could join an archive with, one row per address, and the one new archives use."""
        try:
            return svc.own.overview()
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})

    @app.post("/api/own/use")
    def use(address: str = Form(...)):
        try:
            return {"default": svc.own.use(address.strip())}
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})

    @app.post("/api/own/take-back")
    def take_back(identity: str = Form(...)):
        """List an identity the vault still holds in this room again. Nothing is made and no key is copied."""
        try:
            return svc.own.take_back(identity)
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e).replace(f"{OWN_SLOT}: ", "")})

    @app.post("/api/own/share")
    def share(address: str = Form(...)):
        """The ready message and the QR code of an address this computer holds. Nothing is sent: the page shows them."""
        address = address.strip()
        try:
            if address not in {r["address"] for r in svc.own.people()}:
                raise JoinError("this computer holds no identity with that address")
        except JoinError as e:
            return JSONResponse(status_code=409, content={"error": str(e)})
        return {"address": address, "message": message_for(address),
                "qr": "data:image/svg+xml;base64," + base64.b64encode(qr_svg(address).encode()).decode()}
