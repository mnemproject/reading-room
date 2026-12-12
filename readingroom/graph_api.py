"""Graph routes: the predicate vocabulary, add-edge (staged, user-approved), edges-of,
cache rebuild, and the graph page."""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .graph import GraphService, predicate_groups
from .session import JoinError


def _err(e: JoinError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": str(e)})


def mount_graph(app: FastAPI, svc: GraphService) -> None:
    @app.get("/graph/{archive}/{book}", response_class=HTMLResponse)
    def graph_page(archive: str, book: str) -> HTMLResponse:
        return app.state.render("graph.html", archive=archive, book=book)

    @app.get("/map/{archive}/{book}", response_class=HTMLResponse)
    def map_page(archive: str, book: str) -> HTMLResponse:
        """The channel's map: every record that links or is linked, drawn as one graph."""
        return app.state.render("map.html", archive=archive, book=book)

    @app.get("/api/archives/{archive}/books/{book}/graph/map")
    def channel_map(archive: str, book: str):
        try:
            return svc.channel_map(archive, book)
        except JoinError as e:
            return _err(e)

    @app.get("/api/graph/predicates")
    def predicates():
        return predicate_groups()

    @app.get("/api/archives/{archive}/books/{book}/graph")
    def edges_of(archive: str, book: str, path: str):
        try:
            return svc.edges_of(archive, book, path)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/graph/edge")
    def add_edge(archive: str, book: str, path: str = Form(...), predicate: str = Form(...),
                 target_path: str = Form(...), valid_from: str = Form("")):
        try:
            return svc.add_edge(archive, book, path, predicate, target_path,
                                valid_from or None)
        except JoinError as e:
            return _err(e)

    from .entities import EntityService
    entities = EntityService(svc.books, svc.browse, svc.staging)

    @app.get("/entities/{archive}/{book}", response_class=HTMLResponse)
    def entities_page(archive: str, book: str) -> HTMLResponse:
        """Find an entity to reuse (graph review B.4) and copy the metarium:// URI an edge to it stores."""
        return app.state.render("entities.html", archive=archive, book=book)

    @app.get("/api/archives/{archive}/books/{book}/entities/search")
    def entity_search(archive: str, book: str, q: str = "", kind: str = "", lat: Optional[float] = None,
                      lon: Optional[float] = None, radius_m: float = 150.0, date: str = "", limit: int = 50):
        """Search the entities volume (this book) by name, alias or canonical key, by coordinates, or by date.
        Reads only."""
        try:
            return entities.search(archive, book, q=q or None, kind=kind or None, lat=lat, lon=lon,
                                   radius_m=radius_m, date=date or None, limit=limit)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/graph/batch")
    def restage_batch(archive: str, book: str, request: Request, items: str = Form(...)):
        """Re-stage many records at once (label, description, edges in and out of the book), all or nothing,
        under one stage lock. `items` is a JSON list; see GraphService.restage_batch."""
        import json

        from .inbox_automation import ProcessorRecordRefused, refuse_processor_record_write
        try:
            parsed = json.loads(items)
        except json.JSONDecodeError as e:
            return _err(JoinError(f"items is not valid JSON: {e}"))
        # an inbox processor never re-stages a processor record or its type doc (every item's path is written)
        try:
            refuse_processor_record_write(
                getattr(request.state, "room_processor", None),
                paths=[i.get("path") for i in parsed if isinstance(i, dict)] if isinstance(parsed, list) else ())
        except ProcessorRecordRefused as e:
            return JSONResponse(status_code=403, content={"error": str(e)})
        try:
            return svc.restage_batch(archive, book, parsed)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/graph/edge/remove")
    def remove_edge(archive: str, book: str, path: str = Form(...), predicate: str = Form(...),
                    target_path: str = Form(...), valid_from: str = Form("")):
        try:
            return svc.remove_edge(archive, book, path, predicate, target_path, valid_from or None)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/graph/candidate")
    def candidate(archive: str, book: str, path: str, kuri: Optional[str] = None):
        try:
            return svc.candidate(archive, book, path, kuri)
        except JoinError as e:
            return _err(e)

    @app.get("/api/archives/{archive}/books/{book}/graph/backlinks")
    def backlink_state(archive: str, book: str):
        try:
            return svc.backlink_state(archive, book)
        except JoinError as e:
            return _err(e)

    @app.post("/api/archives/{archive}/books/{book}/graph/rebuild")
    def rebuild(archive: str, book: str):
        try:
            return svc.rebuild(archive, book)
        except JoinError as e:
            return _err(e)
