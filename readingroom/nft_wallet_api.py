"""My NFTs (plan R7) and Transfer (plan R8): the page, its read, and the transfer's three routes.

    GET  /nfts/<archive>                                  the page
    GET  /api/archives/<a>/nfts/mine                      collections owned, items held, their records and ledger,
                                                          items sent, and an unfinished transfer
    POST /api/archives/<a>/nfts/transfer/plan             {collection, item, dest}: check and price (no write)
    POST /api/archives/<a>/books/<nfts>/nfts/transfer     on the person's click: sign Nfts.transfer, wait for
                                                          Transferred, record it in the ledger, push the nfts book
    POST /api/archives/<a>/books/<nfts>/nfts/transfer/discard   forget a transfer that never landed

The writes go under /api/archives/<a>/books/<nfts book>/…, so a write carrying `X-Mnem-Target` is held to the target
card of the book it writes (target_api), like every other book write.
"""
from __future__ import annotations

from typing import Optional

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import nft_mint as N
from .nft_wallet import WalletService
from .session import JoinError


def _err(e: Exception) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(e)})


def mount_nft_wallet(app: FastAPI, svc: WalletService, transfer=None) -> None:
    @app.get("/nfts/{archive}", response_class=HTMLResponse)
    def page(archive: str) -> HTMLResponse:
        return app.state.render("nfts.html", archive=archive)

    @app.get("/api/archives/{archive}/nfts/mine")
    def mine(archive: str):
        # an unfinished transfer is said whatever else fails: it may be the only record of where an NFT went
        pending, pending_error = None, None
        if transfer is not None:
            try:
                pending = transfer.state(archive)
            except JoinError as e:
                pending_error = str(e)
        try:
            out = svc.mine(archive)
        except (JoinError, N.NftMintError) as e:
            return JSONResponse(status_code=400, content={"error": str(e), "transfer": pending,
                                                          "transfer_error": pending_error})
        out["transfer"] = pending
        if pending_error:
            out["transfer_error"] = pending_error
        return out

    if transfer is None:
        return

    @app.post("/api/archives/{archive}/nfts/transfer/plan")
    def plan(archive: str, b: dict = Body(...)):
        try:
            return transfer.plan(archive, b)
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nfts/transfer")
    def push(archive: str, book: str, b: dict = Body(...)):
        try:
            return transfer.push(archive, book, b)
        except (JoinError, N.NftMintError) as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/nfts/transfer/discard")
    def discard(archive: str, book: str, b: Optional[dict] = Body(default=None)):
        try:
            return transfer.discard(archive, book)
        except (JoinError, N.NftMintError) as e:
            return _err(e)
