"""A job's results, served to the engine as a read-only dataset.

The worker writes each finished job's results as a single-snapshot dataset
under the job's own prefix in the results store (the layout is
`opteryx_shared_services.job_results`): data files, a `manifest.parquet` in the
catalog's manifest format, and a `catalog.json` naming the schema and the one
snapshot. This module is the metastore that reads that layout, so the engine
plans over a job's results exactly as it plans over a catalog dataset - filter,
projection and file pruning included.

A job's results are addressed as the relation `job.results.<job_id>`. `job` is
a reserved workspace name: nobody can create a workspace called `job`, so the
name can only ever mean this store.

ACCESS. This store holds every job's results, and the engine resolves
relations by name alone, so the store itself refuses every job except the one
the current request has been authorised to read (`authorize`). The route
decides that authorisation from the job's own record before anything here
runs (`opteryx_shared_services.job_results.check_access`); this is the second
lock, so no other path into the engine - a generic dataset route, a SQL
translation, a policy that happens to match `job.*` - can reach a job's rows.
The store also lists nothing: an enumeration of job ids would be a list of
other people's work.

The results-store location comes from configuration; nothing here names one.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
from types import SimpleNamespace
from typing import Any
from typing import Callable
from typing import Iterable
from typing import Iterator
from typing import Optional

from opteryx_catalog.catalog.dataset import relation_schema_from_stored
from opteryx_catalog.catalog.metadata import Snapshot
from opteryx_catalog.catalog.metastore import Dataset
from opteryx_catalog.catalog.metastore import Metastore
from opteryx_catalog.exceptions import DatasetNotFound
from opteryx_catalog.exceptions import TagNotFound
from opteryx_catalog.exceptions import ViewNotFound
from opteryx_shared_services import job_results
from opteryx_shared_services.billing.unbilled import JOB_RESULTS_WORKSPACE

JOB_WORKSPACE = JOB_RESULTS_WORKSPACE
RESULTS_COLLECTION = "results"

# The catalog.json format this reader understands.
SUPPORTED_FORMAT_VERSION = 1

# The one job the current request may read, or None. A ContextVar so it
# follows the request through the engine (and into any worker thread started
# with a copied context), and so two concurrent requests never see each
# other's authorisation.
_authorized_job: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "authorized_job", default=None
)


def relation_name(job_id: str) -> str:
    """The engine relation a job's results are read as."""
    return f"{JOB_WORKSPACE}.{RESULTS_COLLECTION}.{job_id}"


@contextlib.contextmanager
def authorize(job_id: str) -> Iterator[None]:
    """Let the store serve `job_id` for the duration of the block, and nothing else.

    Call only once `check_access` has said READY for this caller.
    """
    if not job_results.is_valid_job_id(job_id):
        raise ValueError(f"not a job id: {job_id!r}")
    token = _authorized_job.set(job_id)
    try:
        yield
    finally:
        _authorized_job.reset(token)


def _job_id_from(identifier: str) -> Optional[str]:
    """`results.<job_id>` -> `<job_id>`; None for anything else."""
    collection, _, job_id = (identifier or "").partition(".")
    if collection.lower() != RESULTS_COLLECTION or not job_results.is_valid_job_id(job_id):
        return None
    return job_id


class JobResultDataset(Dataset):
    """One job's results: one snapshot, one manifest, never written."""

    def __init__(self, identifier: str, catalog: dict, io: Any):
        self.identifier = identifier
        self.io = io
        self._catalog = catalog
        self.bounds_are_ordinal = bool(catalog.get("bounds-are-ordinal"))

        columns = (catalog.get("schema") or {}).get("columns") or []
        self._schema = relation_schema_from_stored(identifier, columns)

        record = catalog.get("snapshot") or {}
        summary = record.get("summary") or {}
        self._snapshot = Snapshot(
            snapshot_id=int(record["snapshot-id"]),
            timestamp_ms=int(record.get("timestamp-ms") or record["snapshot-id"]),
            manifest_list=record.get("manifest-list"),
            operation_type=record.get("operation-type"),
            summary={key: summary.get(key) for key in summary},
            read_sources=record.get("read-sources"),
        )
        self._metadata = SimpleNamespace(
            dataset_identifier=identifier,
            location=None,
            schema=self._schema,
            current_schema_id=None,
            current_snapshot_id=self._snapshot.snapshot_id,
            properties={},
            author=None,
            description=None,
            snapshots=[self._snapshot],
            sort_orders=[],
        )

    @property
    def metadata(self) -> Any:
        return self._metadata

    def snapshots(self) -> Iterable[Any]:
        return [self._snapshot]

    def snapshot(self, snapshot_id: int | None = None) -> Any | None:
        if snapshot_id is None or int(snapshot_id) == self._snapshot.snapshot_id:
            return self._snapshot
        return None

    def previous_user_snapshot(self):
        # A job's results have one version. There is no previous one to read.
        return None

    def schema(self, schema_id: str | int | None = None):
        return self._schema

    def manifest_bytes(self, snapshot_id: int | None = None) -> bytes | None:
        snap = self.snapshot(snapshot_id)
        if snap is None or not snap.manifest_list:
            return None
        with self.io.new_input(snap.manifest_list).open() as stream:
            return stream.read()

    def delete_vectors_for(self, entries: Iterable[Any]) -> dict[str, list[int]]:
        # Results are written once and never have rows deleted.
        return {}


class JobResultMetastore(Metastore):
    """The metastore for the reserved `job` workspace. Read-only, lists nothing.

    `location_of(job_id)` is where a job's results live - `gs://{bucket}/{job_id}`
    in a deployment (see `results_location`) - and `io` is the FileIO they are
    read through.
    """

    # The `job` workspace has no catalog entry of its own; what this store loads
    # is the dataset.
    serves_catalog_records: bool = True

    def __init__(self, workspace: str, location_of: Callable[[str], str], io: Any):
        if (workspace or "").lower() != JOB_WORKSPACE:
            raise ValueError(f"the job results store only serves the {JOB_WORKSPACE!r} workspace")
        self.workspace = JOB_WORKSPACE
        self._location_of = location_of
        self.io = io

    # --- reads -------------------------------------------------------------

    def load_dataset(self, identifier: str, load_history: bool = False) -> JobResultDataset:
        job_id = _job_id_from(identifier)
        # Anything but the one job this request was authorised for reads as
        # absent - the same answer as a job that does not exist.
        if job_id is None or job_id != _authorized_job.get():
            raise DatasetNotFound(identifier)
        prefix = self._location_of(job_id)
        try:
            with self.io.new_input(f"{prefix}/{job_results.CATALOG_FILE}").open() as stream:
                catalog = json.loads(stream.read())
        except FileNotFoundError as exc:
            # A finished job whose results were never published in this layout
            # (written before it existed, or publishing failed).
            raise DatasetNotFound(identifier) from exc
        self._check(catalog, job_id, prefix, identifier)
        return JobResultDataset(identifier, catalog, self.io)

    @staticmethod
    def _check(catalog: dict, job_id: str, prefix: str, identifier: str) -> None:
        """Refuse a catalog.json this reader would misread, or that points elsewhere."""
        if catalog.get("format-version") != SUPPORTED_FORMAT_VERSION:
            raise DatasetNotFound(identifier)
        if catalog.get("job-id") != job_id:
            raise DatasetNotFound(identifier)
        manifest = (catalog.get("snapshot") or {}).get("manifest-list")
        if manifest is not None and manifest != f"{prefix}/{job_results.MANIFEST_FILE}":
            raise DatasetNotFound(identifier)

    def get_relation(self, identifier: str):
        try:
            return "dataset", self.load_dataset(identifier)
        except DatasetNotFound:
            return None, None

    def dataset_exists(self, identifier: str) -> bool:
        return self.get_relation(identifier)[0] == "dataset"

    def load_view(self, identifier: str):
        raise ViewNotFound(identifier)

    def property_graph_exists(self, identifier) -> bool:
        return False

    def get_workspace_properties(self) -> dict:
        # Live, never deleted: the engine re-checks a cached catalog with this.
        return {"name": JOB_WORKSPACE}

    # --- nothing to enumerate ----------------------------------------------

    def collection_exists(self, namespace: str) -> bool:
        return False

    def list_collections(self) -> Iterable[str]:
        return []

    def list_datasets(self, namespace: str) -> Iterable[str]:
        return []

    def list_views(self, namespace: str) -> Iterable[str]:
        return []

    def list_triggers(self, identifier: str) -> Iterable[str]:
        return []

    def list_vector_indexes(self, identifier: str) -> list[dict]:
        return []

    def list_tags(self, identifier: str) -> list[dict]:
        return []

    def resolve_tag(self, identifier: str, name: str) -> int:
        raise TagNotFound(f"Tag not found: {name} on {identifier}")


def results_location(bucket: str) -> Callable[[str], str]:
    """`location_of` for a deployment's results bucket."""

    def _location_of(job_id: str) -> str:
        return job_results.result_prefix(bucket, job_id)

    return _location_of
