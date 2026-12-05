"""The setup screen for a headset (`/headset`) and its API: on the ROOM (localhost only), never on the listener.

Every change here is the person's click on that screen: create the room's certificate authority, choose the
books to share, switch the read-only listener on or off, show a pairing code, remove a device. The room's own
same-origin guard covers every POST, as it covers every write.
"""
from __future__ import annotations

import base64
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .headset import HeadsetError, HeadsetService


def _err(e: Exception, code: int = 409) -> JSONResponse:
    return JSONResponse(status_code=code, content={"error": str(e)})


def ca_facts(ca) -> dict:
    """The authority as the setup screen explains it: whether it exists, its fingerprint, and its name constraint."""
    out = {"exists": bool(ca and ca.exists())}
    if not out["exists"]:
        return out
    from cryptography import x509
    with open(os.path.join(ca.folder, "ca.pem"), "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    try:
        ext = cert.extensions.get_extension_for_class(x509.NameConstraints)
        permitted = [getattr(n, "value", str(n)) for n in (ext.value.permitted_subtrees or [])]
        out["name_constraint"] = {"critical": ext.critical, "permitted": [str(p) for p in permitted]}
    except x509.ExtensionNotFound:
        out["name_constraint"] = None
    out["fingerprint"] = ca.fingerprint()
    out["path"] = ca.ca_path                      # where the certificate is, for the `adb push` the screen shows
    with __import__("contextlib").suppress(Exception):
        out["trusted_here"] = ca.is_trusted()
    return out


def mount_headset(app: FastAPI, svc: HeadsetService, ca_factory) -> None:
    @app.get("/headset")
    def headset_page():
        return app.state.render("headset.html")

    @app.get("/api/headset")
    def status():
        out = svc.status()
        out["ca"] = ca_facts(ca_factory())
        return out

    @app.post("/api/headset/ca")
    def make_ca():
        """Create the room's authority (the same as `readingroom tls init`). Trusting it anywhere stays the person's."""
        ca = ca_factory()
        ca.ensure()
        return ca_facts(ca)

    @app.get("/headset/ca.pem")
    def ca_pem():
        ca = ca_factory()
        if not ca.exists():
            return _err(HeadsetError("there is no authority yet"), 404)
        with open(os.path.join(ca.folder, "ca.pem"), "rb") as f:
            return Response(f.read(), media_type="application/x-x509-ca-cert",
                            headers={"Content-Disposition": 'attachment; filename="mnem-reading-room-ca.pem"'})

    @app.post("/api/headset/books")
    async def books(request: Request):
        body = await request.json()
        return {"books": svc.set_books(body.get("books") or [])}

    @app.post("/api/headset/config")
    async def config(request: Request):
        body = await request.json()
        try:
            svc.configure(mode=body.get("mode"), port=body.get("port"), keep_on=body.get("keep_on"))
        except (HeadsetError, ValueError, TypeError) as e:
            return _err(e)
        return svc.status()

    @app.post("/api/headset/on")
    async def on():
        try:
            return await svc.start()
        except (HeadsetError, OSError) as e:
            return _err(e)

    @app.post("/api/headset/off")
    async def off():
        return await svc.stop()

    @app.post("/api/headset/pair")
    def pair():
        try:
            got = svc.new_code()
        except HeadsetError as e:
            return _err(e)
        from .metarium import qr_svg
        # the code rides in the URL's FRAGMENT: the headset's page reads it, and no server ever logs it
        link = f"{got['url']}#{got['code']}"
        try:
            got["qr"] = "data:image/svg+xml;base64," + base64.b64encode(qr_svg(link)).decode()
        except Exception:  # noqa: BLE001 — no QR library: the code alone still pairs
            got["qr"] = None
        got["link"] = link
        return got

    @app.post("/api/headset/devices/{dev_id}/remove")
    def remove(dev_id: str):
        return {"removed": svc.remove(dev_id), **svc.status()}
