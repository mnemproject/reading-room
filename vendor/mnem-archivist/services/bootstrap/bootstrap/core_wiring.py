"""What the archivist injects into mnem-core's stack wiring (B11 wave c, docs/b11-split-plan.md).

`bootstrap.plan`, `bootstrap.kilai_window` and `bootstrap.kilai` moved to mnem-core (`bootstrap_plan`, `kilai_window`,
`kilai_stacks`); `Stack`, `build_stack`, `session_commit` and the index stay here. Core reaches them only through
what is registered with it, and refuses when nothing is. `install()` registers the real ones; `bootstrap/__init__.py`
calls it, so every archivist caller and the Reading Room (which import `bootstrap.kilai` / `bootstrap.kilai_window`)
get them.

Every edge is resolved at CALL time (`bootstrap.stack.build_stack`, `bootstrap.session_commit.commit_window`, each
`index.*` class), as the lazy imports they replace were: importing the shims stays cheap and offline, and a test
that patches `bootstrap.stack.build_stack` (or an `index` class) is still seen.
"""
from __future__ import annotations

import importlib
from typing import Any, Optional


class ArchivistIndexFactories:
    """`mnem_core.stack_surface.IndexFactories` over the archivist's `index` and `physical.inventory`."""

    def memory_index(self) -> tuple:
        from index.outbox import InMemoryOutbox
        from index.pending_head import InMemoryPendingHeads
        from index.repository import InMemoryRepository
        return InMemoryRepository(), InMemoryOutbox(), InMemoryPendingHeads()

    def sqlite_index(self, path: str) -> tuple:
        from index.outbox import SqliteOutbox
        from index.pending_head import SqlitePendingHeads
        from index.repository import SqliteRepository
        return SqliteRepository(path), SqliteOutbox(path), SqlitePendingHeads(path)

    def datastore_index(self, client: Any, *, read_only: bool) -> tuple:
        from index.datastore_repository import DatastoreRepository
        if read_only:
            # READ-THROUGH the shared index: outbox and pending heads in memory, never the deployment's.
            from index.outbox import InMemoryOutbox
            from index.pending_head import InMemoryPendingHeads
            from index.read_through import ReadThroughIndexRepository
            return ReadThroughIndexRepository(DatastoreRepository(client)), InMemoryOutbox(), InMemoryPendingHeads()
        from index.outbox import DatastoreOutbox
        from index.pending_head import DatastorePendingHeads
        return DatastoreRepository(client), DatastoreOutbox(client), DatastorePendingHeads(client)

    def datastore_client(self, namespace: Optional[str] = None) -> Any:
        from index.datastore_repository import GoogleDatastoreClient
        return GoogleDatastoreClient() if namespace is None else GoogleDatastoreClient(namespace=namespace)

    def principal_book(self, archiver: Any, *, channel_id: int, book_uuid: str, key: bytes, repository: Any,
                       media_origin: str, chain_name: Optional[str]) -> Any:
        from physical.inventory import PrincipalBook
        return PrincipalBook(archiver, channel_id=channel_id, book_uuid=book_uuid, key=key, repository=repository,
                             media_origin=media_origin, chain_name=chain_name)


INDEX_FACTORIES = ArchivistIndexFactories()


def build_stack(config: Any, **kwargs: Any) -> Any:
    """`bootstrap.stack.build_stack`, looked up when called."""
    return importlib.import_module("bootstrap.stack").build_stack(config, **kwargs)


def commit_window(*args: Any, **kwargs: Any) -> dict:
    """`bootstrap.session_commit.commit_window`, looked up when called."""
    return importlib.import_module("bootstrap.session_commit").commit_window(*args, **kwargs)


def request_book(archiver: Any, *, channel_id: int, book_uuid: str, key: bytes, repository: Any) -> Any:
    """`physical.inventory.PrincipalBook` over a request book (`mnem_core.ops.kilai`'s PR queue), looked up when called."""
    return importlib.import_module("physical.inventory").PrincipalBook(archiver, channel_id=channel_id,
                                                                      book_uuid=book_uuid, key=key,
                                                                      repository=repository)


def pull_request_filer(request_book: Any, *, requester: str, signer: Any) -> Any:
    """`physical.requests.pull_request_filer`, looked up when called."""
    return importlib.import_module("physical.requests").pull_request_filer(request_book, requester=requester,
                                                                          signer=signer)


def pr_surface() -> Any:
    """The `bootstrap.pr_surface` module (the PR-merge decisions `kilai pr` runs)."""
    return importlib.import_module("bootstrap.pr_surface")


def install() -> None:
    """Register the archivist's stack builder, index factories and window committer with mnem-core, and the edges
    of the moved `ops/kilai.py` (B11 wave d: `mnem_core.ops.register_ops_edges`)."""
    from mnem_core.kilai_window import register_window_committer
    from mnem_core.stack_surface import register_stack_wiring
    register_stack_wiring(build_stack, INDEX_FACTORIES)
    register_window_committer(commit_window)
    from mnem_core.ops import register_ops_edges
    # `kilai_serve_script` (ops/kilai-serve.sh) is registered by the ops/kilai.py wrapper, which knows where ops/ is.
    register_ops_edges(principal_book=request_book, pull_request_filer=pull_request_filer, pr_surface=pr_surface)
