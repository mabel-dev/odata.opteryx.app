"""Materialized views in a workspace bound to an external (Iceberg) catalog.

There, `{collection}/datasets` holds only a projection of the bound catalog's listing,
which every refresh rewrites and which cannot say that a table is a view. The view's
registration is in `{collection}/external-tables/{name}` (opteryx-catalog's
EXTERNAL_TABLES_SUBCOLLECTION), so that is where these look.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from google.cloud.firestore_v1.base_query import FieldFilter
from opteryx_shared_services.logging import get_logger

logger = get_logger()

# Duplicated, not imported: the route modules stay importable without the catalog package.
EXTERNAL_TABLES_SUBCOLLECTION = "external-tables"
MATERIALIZED_VIEW_DATASET_TYPE = "materialized_view"

_MAX_READS_IN_FLIGHT = 8


def external_materialized_views(db, workspaces: set[str]) -> set[tuple[str, str, str]]:
    """`(workspace, collection, name)` of every view registered in these bound workspaces.

    One read per collection. A collection-group query would be one per workspace, but needs
    an index that does not exist. Not fatal: a failure leaves views listed as the external
    tables they are stored as, and is logged as an error.
    """
    if not workspaces:
        return set()

    def _views(collection_ref) -> list[tuple[str, str, str]]:
        registered = collection_ref.collection(EXTERNAL_TABLES_SUBCOLLECTION).where(
            filter=FieldFilter("`dataset-type`", "==", MATERIALIZED_VIEW_DATASET_TYPE)
        )
        return [
            (collection_ref.parent.id, collection_ref.id, doc.id) for doc in registered.stream()
        ]

    try:
        collections = [
            ref
            for workspace in sorted(workspaces)
            for ref in db.collection(workspace).list_documents()
            if not ref.id.startswith("$")
        ]
        with ThreadPoolExecutor(max_workers=_MAX_READS_IN_FLIGHT) as pool:
            return {view for views in pool.map(_views, collections) for view in views}
    except Exception as exc:  # noqa: BLE001 - Firestore boundary
        logger.error(f"Materialized views in bound workspaces are unreadable: {type(exc)} {exc}")
        return set()


def is_external_materialized_view(db, workspace: str, collection: str, name: str) -> bool:
    """Whether one table of a bound workspace is registered as a materialized view."""
    if db is None:
        return False
    record = (
        db.collection(workspace)
        .document(collection)
        .collection(EXTERNAL_TABLES_SUBCOLLECTION)
        .document(name)
        .get()
    )
    return (record.to_dict() or {}).get("dataset-type") == MATERIALIZED_VIEW_DATASET_TYPE
