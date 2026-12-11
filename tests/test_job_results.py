"""`/job/{job_id}`: a job's results, read through the engine like a dataset.

The results are written here the way the worker publishes them (data files, a
`manifest.parquet`, a `catalog.json`), to a local directory standing in for the
results store, and read back through the real engine. The job's record comes
from a fake Firestore.
"""

import datetime
import json
import os
from functools import partial

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

# The app first: importing it is what sets the engine up for this service.
import app.catalog_resolver as catalog_resolver
from app import job_store
from app.routes.v4 import interface
from app.routes.v4 import jobs as job_routes

import opteryx
from opteryx.connectors import OpteryxConnector
from opteryx.connectors import Resolution
from opteryx_catalog.catalog.manifest import build_parquet_manifest_entry_from_morsel
from opteryx_catalog.catalog.manifest import encode_parquet_manifest
from opteryx_catalog.exceptions import DatasetNotFound
from opteryx_catalog.iops.fileio import InputFile

JOB = "20261210115900-abcdefgh01234567"
OTHER_JOB = "20261210115901-zyxwvuts76543210"
OWNER = "alice"


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


# --- a results store on local disk ------------------------------------------


class _LocalFileIO:
    """FileIO over local paths, recording every location read."""

    def __init__(self):
        self.reads = []

    def new_input(self, location):
        self.reads.append(location)
        try:
            with open(location, "rb") as handle:
                return InputFile(location, handle.read())
        except FileNotFoundError:
            return InputFile(location, None)


ROW_NUMBERS = "__opteryx_row_number"


def _publish(
    root, job_id, sql="SELECT id, name, gravity FROM $planets", parts=1, row_numbers=False,
    **catalog_overrides,
):
    """Write `sql`'s result in the worker's result layout under root/job_id.

    `row_numbers` numbers every file's rows in ROW_NUMBERS, as the worker does,
    and names the column in catalog.json; the job's record names it too
    (`_completed(row_number_column=ROW_NUMBERS)`).
    """
    from draken import vector_from_sequence
    from rugo import parquet as rugo_parquet

    session = opteryx.session()
    morsels = [m for m in session.execute_to_morsels(sql) if m.num_rows]
    combined = type(morsels[0]).combine(morsels) if len(morsels) > 1 else morsels[0]
    size = -(-combined.num_rows // parts)
    pieces = [combined.slice(i, size) for i in range(0, combined.num_rows, size)]

    prefix = os.path.join(root, job_id)
    os.makedirs(os.path.join(prefix, "data"), exist_ok=True)
    entries = []
    names = [n.decode("utf-8") if isinstance(n, bytes) else n for n in combined.column_names]
    columns = [{"name": n, "type": combined.column(n).type_name} for n in names]
    position = 0
    for index, piece in enumerate(pieces):
        if row_numbers:
            numbered = piece.copy()
            numbered.append_vector(
                ROW_NUMBERS.encode(),
                vector_from_sequence(range(position, position + piece.num_rows)),
            )
            position += piece.num_rows
            piece = numbered
        path = os.path.join(prefix, "data", f"part-{index:04d}.parquet")
        data = rugo_parquet.write_parquet_fast(piece, compression="zstd")
        with open(path, "wb") as handle:
            handle.write(data)
        entries.append(build_parquet_manifest_entry_from_morsel(piece, data, path, len(data)).to_dict())
    manifest = os.path.join(prefix, "manifest.parquet")
    with open(manifest, "wb") as handle:
        handle.write(encode_parquet_manifest(entries))

    if row_numbers:
        columns = columns + [{"name": ROW_NUMBERS, "type": "INT64"}]
    catalog = {
        "format-version": 1,
        "job-id": job_id,
        "schema": {"columns": columns},
        "bounds-are-ordinal": True,
        "snapshot": {
            "snapshot-id": 1765000000000,
            "timestamp-ms": 1765000000000,
            "manifest-list": manifest,
            "operation-type": "append",
            "summary": {"total-records": combined.num_rows},
            "read-sources": [],
        },
    }
    if row_numbers:
        catalog["row-number-column"] = ROW_NUMBERS
    catalog.update(catalog_overrides)
    with open(os.path.join(prefix, "catalog.json"), "w") as handle:
        handle.write(json.dumps(catalog))
    return prefix


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The `job` workspace, backed by tmp_path instead of the results bucket."""
    io = _LocalFileIO()
    factory = partial(
        job_store.JobResultMetastore,
        location_of=lambda job_id: os.path.join(str(tmp_path), job_id),
        io=io,
    )
    monkeypatch.setattr(
        catalog_resolver,
        "_job_results_resolution",
        lambda: Resolution(OpteryxConnector, {"catalog": factory}, version=f"test:{tmp_path}"),
    )
    return {"root": str(tmp_path), "io": io}


# --- the job's record ---------------------------------------------------------


class _Jobs:
    """A fake Firestore holding the `jobs` collection."""

    def __init__(self):
        self.docs = {}
        self.reads = []
        self.fail = False

    def collection(self, name):
        assert name == "jobs"
        return self

    def document(self, job_id):
        self.reads.append(job_id)
        return self

    def get(self):
        if self.fail:
            raise RuntimeError("firestore is down")
        data = self.docs.get(self.reads[-1])
        return type("Snap", (), {"exists": data is not None, "to_dict": lambda _self: data})()


@pytest.fixture
def jobs(monkeypatch):
    fake = _Jobs()
    monkeypatch.setattr(job_routes, "_jobs_client", lambda: fake)
    return fake


def _completed(owner=OWNER, **extra):
    return {"submitted_by": owner, "status": "COMPLETED", "started_at": _now(), **extra}


def _client(identity=OWNER):
    from tests.conftest import _build_app

    def authenticate(request: Request):
        claims = {"identity": identity, "billing_account": "acct_1"} if identity else {}
        request.state.claims = claims
        return claims

    app = _build_app(authenticate)
    before = len(app.router.routes)
    app.include_router(job_routes.router)
    # Ahead of the catalog routes, as app.routes mounts it: `/job/x/$metadata`
    # is also shaped like a dataset's path.
    added = app.router.routes[before:]
    app.router.routes[:] = added + app.router.routes[:before]
    return TestClient(app, raise_server_exceptions=False)


# --- reading ------------------------------------------------------------------


def test_the_owner_reads_the_results_with_query_options(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(
        f"/api/v4/job/{JOB}",
        params={"$filter": "id gt 6", "$select": "id,name", "$orderby": "id", "$count": "true"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["value"] == [
        {"id": 7, "name": "Uranus"},
        {"id": 8, "name": "Neptune"},
        {"id": 9, "name": "Pluto"},
    ]
    assert body["@odata.count"] == 3
    assert body["@odata.context"] == f"/api/v4/$metadata#job_{JOB}"


def test_results_across_several_files_are_read_whole(store, jobs):
    _publish(store["root"], JOB, parts=3)
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}", params={"$count": "true", "$top": "0"})

    assert response.status_code == 200, response.text
    assert response.json()["@odata.count"] == 9


def test_a_truncated_page_links_to_the_next_page_of_the_job(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}", params={"$top": "4", "$orderby": "id"})

    assert response.status_code == 200, response.text
    assert response.json()["@odata.nextLink"].startswith(f"/api/v4/job/{JOB}?")


def test_csv(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(
        f"/api/v4/job/{JOB}", params={"$format": "csv", "$select": "id", "$filter": "id lt 3", "$orderby": "id"}
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert f'filename="job_{JOB}.csv"' in response.headers["content-disposition"]
    assert response.content.decode("utf-8-sig").split("\r\n")[:3] == ["id", "1", "2"]


def test_search_is_refused(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}", params={"$search": "mars"})

    assert response.status_code == 400
    assert "$search" in response.text


def test_the_read_runs_in_a_session_that_can_read_only_the_job(store, jobs, monkeypatch):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()
    seen = []
    real_session = interface.opteryx.session

    def session(*args, **kwargs):
        seen.append(kwargs)
        return real_session(*args, **kwargs)

    monkeypatch.setattr(interface.opteryx, "session", session)

    assert _client().get(f"/api/v4/job/{JOB}").status_code == 200
    assert seen
    for kwargs in seen:
        assert kwargs["access_policies"] == [{"pattern": f"job.results.{JOB}", "role": "reader"}]


# --- who may read -------------------------------------------------------------


def test_someone_elses_job_is_not_found_and_its_results_are_never_touched(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed(owner="bob")

    response = _client().get(f"/api/v4/job/{JOB}")

    assert response.status_code == 404
    assert store["io"].reads == []
    assert "bob" not in response.text


def test_someone_elses_job_reads_exactly_like_a_missing_one(store, jobs):
    jobs.docs[JOB] = _completed(owner="bob")

    theirs = _client().get(f"/api/v4/job/{JOB}")
    missing = _client().get(f"/api/v4/job/{OTHER_JOB}")

    assert theirs.status_code == missing.status_code == 404
    assert theirs.json() == missing.json()
    assert jobs.reads == [JOB, OTHER_JOB]


def test_a_malformed_id_is_not_found_without_a_read(store, jobs):
    response = _client().get("/api/v4/job/..%2Fsecrets")

    assert response.status_code == 404
    assert jobs.reads == []


def test_an_anonymous_caller_is_refused(store, jobs):
    response = _client(identity=None).get(f"/api/v4/job/{JOB}")

    assert response.status_code == 401
    assert jobs.reads == []


def test_an_unfinished_job_is_a_409_with_retry_after(store, jobs):
    jobs.docs[JOB] = {"submitted_by": OWNER, "status": "RUNNING", "started_at": _now()}

    response = _client().get(f"/api/v4/job/{JOB}")

    assert response.status_code == 409
    assert response.headers["retry-after"] == str(job_routes.RETRY_AFTER_SECONDS)
    assert store["io"].reads == []


def test_a_failed_job_is_a_409_with_its_error(store, jobs):
    jobs.docs[JOB] = _completed(status="FAILED", error="division by zero")

    response = _client().get(f"/api/v4/job/{JOB}")

    assert response.status_code == 409
    assert "division by zero" in response.text


def test_expired_results_are_gone(store, jobs):
    jobs.docs[JOB] = _completed(started_at=_now() - datetime.timedelta(days=30))

    response = _client().get(f"/api/v4/job/{JOB}")

    assert response.status_code == 410
    assert store["io"].reads == []


def test_an_unreadable_record_is_a_503_not_a_404(store, jobs):
    jobs.fail = True

    response = _client().get(f"/api/v4/job/{JOB}")

    assert response.status_code == 503
    assert "firestore" not in response.text.lower()


def test_a_completed_job_with_no_published_results_is_not_found(store, jobs):
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}")

    assert response.status_code == 404


# --- no other way in ----------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        f"/api/v4/job/results/{JOB}",
        f"/api/v4/JOB/results/{JOB}",
        f"/api/v4/job/results/{JOB}/$count",
        f"/api/v4/job/results/{JOB}/$metadata",
    ],
)
def test_the_catalog_routes_never_reach_a_job(store, jobs, path):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(path)

    assert response.status_code == 404
    assert store["io"].reads == []


def test_the_store_serves_only_the_authorised_job(store):
    _publish(store["root"], JOB)
    _publish(store["root"], OTHER_JOB)
    metastore = job_store.JobResultMetastore(
        "job", location_of=lambda j: os.path.join(store["root"], j), io=store["io"]
    )

    with pytest.raises(DatasetNotFound):
        metastore.load_dataset(f"results.{JOB}")
    with job_store.authorize(OTHER_JOB):
        with pytest.raises(DatasetNotFound):
            metastore.load_dataset(f"results.{JOB}")
        assert metastore.load_dataset(f"results.{OTHER_JOB}").snapshot() is not None
    with pytest.raises(DatasetNotFound):
        metastore.load_dataset(f"results.{OTHER_JOB}")


def test_the_store_lists_nothing(store):
    _publish(store["root"], JOB)
    metastore = job_store.JobResultMetastore("job", location_of=lambda j: j, io=store["io"])

    with job_store.authorize(JOB):
        assert list(metastore.list_collections()) == []
        assert list(metastore.list_datasets("results")) == []
        assert list(metastore.list_views("results")) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"format-version": 2},
        {"job-id": OTHER_JOB},
        {"snapshot": {"snapshot-id": 1, "manifest-list": "/elsewhere/manifest.parquet"}},
    ],
)
def test_the_store_refuses_a_catalog_it_would_misread(store, overrides):
    _publish(store["root"], JOB, **overrides)
    metastore = job_store.JobResultMetastore(
        "job", location_of=lambda j: os.path.join(store["root"], j), io=store["io"]
    )

    with job_store.authorize(JOB):
        with pytest.raises(DatasetNotFound):
            metastore.load_dataset(f"results.{JOB}")


def test_the_store_only_serves_the_job_workspace():
    with pytest.raises(ValueError):
        job_store.JobResultMetastore("public", location_of=lambda j: j, io=None)


# --- resolution ---------------------------------------------------------------


def test_the_job_workspace_resolves_to_the_job_store(monkeypatch):
    import opteryx_catalog.iops.fileio as fileio

    monkeypatch.setattr(catalog_resolver, "get_config", lambda key, default=None: "results-store")
    # No storage client: resolving builds one, and needs no credentials to be tested.
    monkeypatch.setattr(fileio, "GcsFileIO", lambda *a, **k: object())
    catalog_resolver._job_factories.clear()

    for resolve in (catalog_resolver.resolve_workspace, catalog_resolver.resolve_workspace_settings):
        resolution = resolve("job")
        assert resolution.connector is OpteryxConnector
        assert resolution.config["catalog"].func is job_store.JobResultMetastore
        assert resolution.config["catalog"].keywords["location_of"]("x1") == "gs://results-store/x1"


def test_the_job_workspace_needs_a_configured_store(monkeypatch):
    monkeypatch.setattr(catalog_resolver, "get_config", lambda key, default=None: None)

    with pytest.raises(catalog_resolver.CatalogResolutionError):
        catalog_resolver.resolve_workspace("job")


# --- whole-result formats -----------------------------------------------------


def test_jsonl(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(
        f"/api/v4/job/{JOB}", params={"$format": "jsonl", "$select": "id,name", "$orderby": "id"}
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    lines = response.content.split(b"\n")
    assert lines[-1] == b""
    assert [json.loads(line) for line in lines[:-1]][:2] == [
        {"id": 1, "name": "Mercury"},
        {"id": 2, "name": "Venus"},
    ]
    assert len(lines) - 1 == 9


def test_an_empty_jsonl_result_is_an_empty_body(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}", params={"$format": "jsonl", "$filter": "id gt 100"})

    assert response.status_code == 200, response.text
    assert response.content == b""


class _Parquet:
    """A Parquet file read back with rugo (odata's own dependency; no pyarrow)."""

    def __init__(self, data):
        from rugo import parquet as rugo_parquet

        metadata = rugo_parquet.read_metadata_from_memoryview(memoryview(data))
        self.num_rows = metadata.num_rows
        self.column_names = [c.name for c in metadata.schema_columns]
        self.types = {c.name: c.logical_type for c in metadata.schema_columns}
        self._columns = {name: [] for name in self.column_names}
        for morsel in rugo_parquet.read_parquet(bytes(data)):
            for name in self.column_names:
                self._columns[name].extend(morsel.column(name.encode()).to_pylist())

    def column(self, name):
        return self._columns[name]


def _read_parquet(data):
    return _Parquet(data)


def test_parquet_keeps_the_engine_types(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(
        f"/api/v4/job/{JOB}", params={"$format": "parquet", "$orderby": "id", "$count": "true"}
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/vnd.apache.parquet"
    assert f'filename="job_{JOB}.parquet"' in response.headers["content-disposition"]
    assert response.headers["x-total-count"] == "9"
    table = _read_parquet(response.content)
    assert table.column_names == ["id", "name", "gravity"]
    assert table.column("id") == list(range(1, 10))
    assert table.types["gravity"].startswith("decimal")


def test_parquet_by_accept_header(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}", headers={"Accept": "application/vnd.apache.parquet"})

    assert response.status_code == 200, response.text
    assert _read_parquet(response.content).num_rows == 9


def test_an_empty_parquet_result_is_a_file_with_the_columns(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()

    for params in ({"$filter": "id gt 100"}, {"$top": "0", "$count": "true"}):
        response = _client().get(f"/api/v4/job/{JOB}", params={"$format": "parquet", "$select": "id,name", **params})

        assert response.status_code == 200, response.text
        table = _read_parquet(response.content)
        assert table.num_rows == 0
        assert table.column_names == ["id", "name"]


def test_a_truncated_file_says_so_in_headers(store, jobs, monkeypatch):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed()
    monkeypatch.setattr(interface, "_max_top", lambda: 4)

    response = _client().get(f"/api/v4/job/{JOB}", params={"$format": "parquet", "$orderby": "id"})

    assert response.status_code == 200, response.text
    assert _read_parquet(response.content).num_rows == 4
    assert response.headers["x-truncated"] == "true"
    assert f"</api/v4/job/{JOB}?" in response.headers["link"]


def test_ipv4_results_read_back_as_addresses(store, jobs):
    _publish(
        store["root"],
        JOB,
        sql="SELECT CAST('10.0.0.1' AS IPV4) AS addr, 1 AS n UNION ALL SELECT CAST('192.168.4.20' AS IPV4), 2",
    )
    jobs.docs[JOB] = _completed()

    response = _client().get(f"/api/v4/job/{JOB}", params={"$orderby": "n"})

    assert response.status_code == 200, response.text
    assert [row["addr"] for row in response.json()["value"]] == ["10.0.0.1", "192.168.4.20"]

    filtered = _client().get(
        f"/api/v4/job/{JOB}", params={"$filter": "in_subnet(addr, '192.168.0.0/16')", "$select": "n"}
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["value"] == [{"n": 2}]


def test_parquet_of_a_result_in_several_morsels_has_every_row(store, jobs):
    # One file per row, so the read comes back in several morsels.
    _publish(store["root"], JOB, sql="SELECT 1 AS n UNION ALL SELECT 2 UNION ALL SELECT 3", parts=3)
    jobs.docs[JOB] = _completed()

    for params in ({}, {"$filter": "n gt 1"}):
        response = _client().get(f"/api/v4/job/{JOB}", params={"$format": "parquet", **params})
        assert response.status_code == 200, response.text
        assert sorted(_read_parquet(response.content).column("n")) == (
            [1, 2, 3] if not params else [2, 3]
        )


# --- the job's own order ----------------------------------------------------

# Enough rows for more than one row group per file (rugo writes 65,536 a group),
# in three files: the engine reads both files and groups in parallel, so this
# comes back out of order unless the read sorts on the row numbers.
_ORDERED_SQL = "SELECT g, g % 3 AS bucket FROM generate_series(1, 210000) AS g ORDER BY g DESC"
_ORDERED_ROWS = list(range(210000, 0, -1))


@pytest.fixture
def ordered(store, jobs, monkeypatch):
    monkeypatch.setattr(interface, "_max_top", lambda: 300000)
    _publish(store["root"], JOB, sql=_ORDERED_SQL, parts=3, row_numbers=True)
    jobs.docs[JOB] = _completed(row_number_column=ROW_NUMBERS)


def _jsonl(response):
    assert response.status_code == 200, response.text[:300]
    return [json.loads(line) for line in response.content.splitlines()]


def test_results_come_back_in_the_jobs_order(ordered):
    for _ in range(3):
        rows = _jsonl(_client().get(f"/api/v4/job/{JOB}", params={"$format": "jsonl"}))
        assert [r["g"] for r in rows] == _ORDERED_ROWS
    assert set(rows[0]) == {"g", "bucket"}, "the row numbers are not returned"


@pytest.mark.parametrize("fmt", ["json", "csv", "parquet"])
def test_no_format_returns_the_row_numbers(ordered, fmt):
    response = _client().get(f"/api/v4/job/{JOB}", params={"$format": fmt, "$top": "5"})
    assert response.status_code == 200, response.text[:300]
    if fmt == "parquet":
        names = _Parquet(response.content).column_names
    elif fmt == "csv":
        names = response.text.splitlines()[0].split(",")
    else:
        names = list(response.json()["value"][0])
        assert [r["g"] for r in response.json()["value"]] == _ORDERED_ROWS[:5]
    assert ROW_NUMBERS not in names


def test_pages_walk_the_result_without_an_orderby(ordered):
    seen = []
    for skip in range(0, 210000, 70000):
        rows = _jsonl(
            _client().get(
                f"/api/v4/job/{JOB}",
                params={"$format": "jsonl", "$top": "70000", "$skip": str(skip)},
            )
        )
        seen.extend(r["g"] for r in rows)
    assert seen == _ORDERED_ROWS


def test_rows_an_orderby_ties_keep_the_jobs_order(ordered):
    rows = _jsonl(
        _client().get(f"/api/v4/job/{JOB}", params={"$format": "jsonl", "$orderby": "bucket"})
    )
    expected = sorted(_ORDERED_ROWS, key=lambda g: g % 3)  # stable: ties keep job order
    assert [r["g"] for r in rows] == expected


def test_a_select_naming_the_row_numbers_returns_them(ordered):
    response = _client().get(
        f"/api/v4/job/{JOB}", params={"$select": f"g,{ROW_NUMBERS}", "$top": "3"}
    )
    assert response.status_code == 200, response.text[:300]
    assert response.json()["value"] == [
        {"g": 210000, ROW_NUMBERS: 0},
        {"g": 209999, ROW_NUMBERS: 1},
        {"g": 209998, ROW_NUMBERS: 2},
    ]


def test_an_aggregate_is_not_ordered_by_row_numbers(ordered):
    response = _client().get(
        f"/api/v4/job/{JOB}",
        params={"$apply": "groupby((bucket),aggregate($count as n))", "$orderby": "bucket"},
    )
    assert response.status_code == 200, response.text[:300]
    assert response.json()["value"] == [
        {"bucket": 0, "n": 70000},
        {"bucket": 1, "n": 70000},
        {"bucket": 2, "n": 70000},
    ]


def test_a_count_only_read_does_not_name_the_row_numbers(ordered):
    response = _client().get(f"/api/v4/job/{JOB}", params={"$top": "0", "$count": "true"})
    assert response.status_code == 200, response.text[:300]
    assert response.json()["@odata.count"] == 210000


def test_a_row_number_column_name_the_engine_could_not_parse_is_ignored():
    from app.routes.v4.jobs import _result_order

    assert _result_order({"row_number_column": "x; DROP"}, None, None, None) == (None, frozenset())
    assert _result_order({}, "g desc", None, None) == ("g desc", frozenset())
    assert _result_order({"row_number_column": "rn"}, "g desc, rn", None, None) == (
        "g desc, rn", frozenset({"rn"})
    )


def test_pages_can_be_read_by_row_number(ordered):
    """Studio's infinite scroll asks for the rows after the ones it has by row
    number rather than $skip: files whose row numbers all fall below the cut
    are skipped on their manifest statistics, where $skip reads and sorts
    everything before the page."""
    rows = _jsonl(
        _client().get(
            f"/api/v4/job/{JOB}",
            params={"$format": "jsonl", "$top": "1000", "$filter": f"{ROW_NUMBERS} ge 140000"},
        )
    )
    assert [r["g"] for r in rows] == _ORDERED_ROWS[140000:141000]
    assert ROW_NUMBERS not in rows[0]


# --- describing the results ----------------------------------------------------


def test_the_owner_reads_the_columns_of_the_results(store, jobs):
    _publish(store["root"], JOB, row_numbers=True)
    jobs.docs[JOB] = _completed(row_number_column=ROW_NUMBERS)

    response = _client().get(f"/api/v4/job/{JOB}/$metadata")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/xml")
    assert 'Name="name"' in response.text
    assert 'Term="Custom.OriginalType"' in response.text
    assert 'Term="Custom.Snapshot.TotalRecords"' in response.text
    assert ROW_NUMBERS not in response.text


def test_someone_elses_job_has_no_columns_to_read(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = _completed(owner="bob")

    assert _client().get(f"/api/v4/job/{JOB}/$metadata").status_code == 404


def test_a_job_still_running_has_no_columns_yet(store, jobs):
    _publish(store["root"], JOB)
    jobs.docs[JOB] = {"submitted_by": OWNER, "status": "RUNNING", "started_at": _now()}

    assert _client().get(f"/api/v4/job/{JOB}/$metadata").status_code == 409
