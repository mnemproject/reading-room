"""FR9: the read-only page that shows what an AI has filed under `research/`, with each item's date shard.
The page reads through the room's existing GET routes (archives, books, list); this module adds only the page."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from . import research


def mount_research_filed(app: FastAPI) -> None:
    @app.get("/filed", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        return app.state.render("filed.html", templates=research.TEMPLATES)
