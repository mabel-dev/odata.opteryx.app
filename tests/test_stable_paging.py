"""Every `@odata.nextLink` can be followed to the last page: no 400, no row twice, none missing.

Datasets, views and jobs are read through the real engine, from several files each. The
engine reads files in parallel, so an unsorted read comes back in a different order each time.
"""

import json
from collections import Counter
from types import SimpleNamespace
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import opteryx
import pytest

from app.odata import row_order
from app.routes.v4 import interface
from tests import test_job_results as job_tests
from tests.test_job_results import jobs  # noqa: F401 - fixture
from tests.test_job_results import store  # noqa: F401 - fixture

OWNER = [{"pattern": "*", "role": "owner"}]
ROWS = 1200
DATASET = "/api/v4/ws/coll/notes"
VIEW = "/api/v4/ws/coll/notes_view"
TAGGED_VIEW = "/api/v4/ws/coll/tagged_view"
JOB = f"/api/v4/job/{job_tests.JOB}"

SQL = "SELECT g AS id, g % 7 AS k, CAST(g % 50 AS VARCHAR) AS name FROM generate_series(1, 1200) AS g"


@pytest.fixture(scope="module")
def tables(tmp_path_factory):
    from opteryx.connectors import register_workspace
    from opteryx.connectors.local_store_connector import LocalStoreConnector

    register_workspace("ws", LocalStoreConnector, store_root=str(tmp_path_factory.mktemp("paging")))
    session = opteryx.session(user="alice", access_policies=OWNER)
    statements = ["CREATE TABLE ws.coll.notes (id BIGINT, k BIGINT, name VARCHAR, tags ARRAY<VARCHAR>)"]
    # One file per INSERT.
    statements += [
        f"INSERT INTO ws.coll.notes (id, k, name, tags) SELECT g, g % 7, CAST(g % 50 AS VARCHAR), "
        f"SPLIT(CAST(g AS VARCHAR), '1') FROM generate_series({start + 1}, {start + 200}) AS g"
        for start in range(0, ROWS, 200)
    ]
    for statement in statements:
        for _ in session.execute_to_morsels(statement):
            pass


@pytest.fixture
def client(tables, store, jobs, monkeypatch):  # noqa: F811
    job_tests._publish(store["root"], job_tests.JOB, sql=SQL, row_group_rows=100, file_bytes=1)
    jobs.docs[job_tests.JOB] = job_tests._completed()
    session = opteryx.session(user="alice", access_policies=OWNER)
    for name, columns in (("notes_view", "id, k, name"), ("tagged_view", "id, k, name, tags")):
        for _ in session.execute_to_morsels(
            f"CREATE OR REPLACE VIEW ws.coll.{name} AS SELECT {columns} FROM ws.coll.notes"
        ):
            pass
    row_order._remembered.clear()  # so a test's first read of a view is a first read
    monkeypatch.setattr(
        interface,
        "_caller_context",
        lambda *_: SimpleNamespace(
            identity="alice", access_policies=OWNER, entitlements=[], billing_account=None,
            visibility_filters=None,
        ),
    )
    return job_tests._client()


def _walk(client, path, **params):
    """Every row of a read, following its links; and how many pages it took."""
    rows, pages = [], 0
    response = client.get(path, params=params)
    while True:
        assert response.status_code == 200, response.text[:400]
        body = response.json()
        rows += body["value"]
        pages += 1
        assert pages < 100
        if "@odata.nextLink" not in body:
            assert "X-Truncated" not in response.headers
            return rows, pages
        response = client.get(body["@odata.nextLink"])


def _counted(rows):
    return Counter(json.dumps(row, sort_keys=True) for row in rows)


READS = {
    "plain": {},
    "select": {"$select": "k"},
    "filter": {"$filter": "k ne 3"},
    "orderby unique": {"$orderby": "id desc"},
    "orderby ties": {"$orderby": "k desc"},
    "orderby ties, not selected": {"$orderby": "k", "$select": "id"},
    "compute": {"$compute": "id mul 2 as twice"},
    "compute, everything": {
        "$compute": "id mul 2 as twice", "$filter": "twice gt 100", "$orderby": "k", "$select": "id,twice",
    },
    "apply": {"$apply": "groupby((name,k),aggregate($count as n))"},
    "apply orderby ties": {"$apply": "groupby((name,k),aggregate($count as n))", "$orderby": "n"},
    "apply select drops a key": {
        "$apply": "groupby((name,k),aggregate($count as n))", "$select": "name,n",
    },
    "apply groupby twice": {"$apply": "groupby((id,k))/groupby((id),aggregate($count as n))"},
    "apply filter only": {"$apply": "filter(k ne 3)"},
    "apply compute only": {"$apply": "compute(id mul 2 as twice)/filter(twice gt 100)"},
    "apply computed key": {"$apply": "compute(id div 2 as half)/groupby((half),aggregate($count as n))"},
}


@pytest.mark.parametrize("path", [DATASET, VIEW, JOB], ids=["dataset", "view", "job"])
@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
def test_the_pages_are_the_whole_result(client, path, read):
    whole = client.get(path, params={**read, "$top": "25000"})
    assert whole.status_code == 200, whole.text[:400]
    expected = whole.json()["value"]
    assert len(expected) > 300 and "@odata.nextLink" not in whole.json()
    assert "$row_id" not in expected[0]

    rows, pages = _walk(client, path, **{**read, "$top": "97"})
    assert pages > 3
    assert rows == expected


@pytest.mark.parametrize("path", [DATASET, VIEW, JOB], ids=["dataset", "view", "job"])
def test_the_default_page_size_pages_too(client, path, monkeypatch):
    # The service's own default is larger than this table.
    monkeypatch.setattr(interface, "_default_top", lambda: 100)
    rows, pages = _walk(client, path)
    assert pages == ROWS // 100
    assert sorted(row["id"] for row in rows) == list(range(1, ROWS + 1))


@pytest.mark.parametrize("path", [DATASET, VIEW, JOB], ids=["dataset", "view", "job"])
def test_skip_needs_no_orderby(client, path):
    pages = [client.get(path, params={"$top": "400", "$skip": str(s)}).json()["value"] for s in (0, 400, 800)]
    assert sorted(row["id"] for page in pages for row in page) == list(range(1, ROWS + 1))


def test_an_ungrouped_aggregate_has_no_next_page(client):
    rows, pages = _walk(client, DATASET, **{"$apply": "aggregate(id with max as m)", "$top": "1"})
    assert (rows, pages) == ([{"m": ROWS}], 1)


def test_a_searched_dataset_with_an_orderby_breaks_its_ties():
    from app.odata.odata_to_logical_plan import ODataLogicalPlanBuilder

    builder = ODataLogicalPlanBuilder("ws.coll.notes")
    builder.build(search=("name", "x"), orderby_expr="k", top=5, tie_break=("$row_id",))
    assert [name for name, _ in builder._order_terms("k")] == ["k", "$row_id"]


def test_a_file_links_to_a_page_that_follows_it(client):
    params = {"$format": "jsonl", "$top": "700", "$filter": "k ne 3"}
    first = client.get(DATASET, params=params)
    assert first.headers["X-Truncated"] == "true"
    second = client.get(first.headers["Link"].split(">")[0].lstrip("<"))
    assert second.status_code == 200 and "Link" not in second.headers
    ids = [json.loads(line)["id"] for r in (first, second) for line in r.content.splitlines()]
    assert sorted(ids) == [i for i in range(1, ROWS + 1) if i % 7 != 3]


# --- rows that cannot be put in order -----------------------------------------


def test_no_link_where_no_order_is_possible(client):
    """A view has no stored order, and an ARRAY cannot be sorted on."""
    response = client.get(TAGGED_VIEW, params={"$top": "10"})
    assert response.status_code == 200, response.text[:400]
    assert len(response.json()["value"]) == 10
    assert "@odata.nextLink" not in response.json()
    assert response.headers["X-Truncated"] == "true"

    refused = client.get(TAGGED_VIEW, params={"$top": "10", "$skip": "10"})
    assert refused.status_code == 400
    assert "$orderby" in refused.json()["error"]["message"]


@pytest.mark.parametrize("read", [{"$select": "id,k"}, {"$orderby": "id"}], ids=["select", "orderby"])
def test_leaving_the_column_out_or_choosing_an_order_pages(client, read):
    rows, _ = _walk(client, TAGGED_VIEW, **{**read, "$top": "250"})
    assert sorted(row["id"] for row in rows) == list(range(1, ROWS + 1))


def test_a_dataset_with_an_array_pages(client):
    rows, _ = _walk(client, DATASET, **{"$select": "id,tags", "$top": "250"})
    assert [row["id"] for row in rows] == [
        row["id"] for row in client.get(DATASET, params={"$top": "2000"}).json()["value"]
    ]


# --- a view's columns are remembered, so its next read is planned once -----------

CHANGING = "/api/v4/ws/coll/changing"


def _run(*statements):
    session = opteryx.session(user="alice", access_policies=OWNER)
    for statement in statements:
        for _ in session.execute_to_morsels(statement):
            pass


@pytest.fixture
def plans(client, monkeypatch):
    """What each read planned: "run" for a plan executed (or refused), "columns" for a look at them."""
    made = []
    execute, relation_columns = interface._execute_and_serialize_rows, row_order.relation_columns

    def counted_execute(*args, **kwargs):
        made.append("run")
        return execute(*args, **kwargs)

    def counted_columns(*args, **kwargs):
        made.append("columns")
        return relation_columns(*args, **kwargs)

    monkeypatch.setattr(interface, "_execute_and_serialize_rows", counted_execute)
    monkeypatch.setattr(row_order, "relation_columns", counted_columns)
    return made


@pytest.mark.parametrize(
    "read",
    [{}, {"$select": "k"}, {"$orderby": "k desc"}, {"$compute": "id mul 2 as twice", "$select": "id,twice"},
     {"$filter": "k ne 3"}],
    ids=["plain", "select", "orderby", "compute", "filter"],
)
def test_a_known_view_is_planned_once(client, plans, read):
    first = client.get(VIEW, params={**read, "$top": "500"}).json()
    assert len(plans) > 1
    plans.clear()
    assert client.get(VIEW, params={**read, "$top": "500"}).json() == first
    assert plans == ["run"]


def test_a_known_view_computed_without_a_select_checks_its_columns(client, plans):
    """Its columns are asked for by name, so the rows can't show that one was added."""
    read = {"$compute": "id mul 2 as twice", "$top": "500"}
    first = client.get(VIEW, params=read).json()
    plans.clear()
    assert client.get(VIEW, params=read).json() == first
    assert plans == ["run", "columns"]


@pytest.mark.parametrize("path", [DATASET, VIEW, JOB], ids=["dataset", "view", "job"])
@pytest.mark.parametrize("option", ["$compute", "$apply"])
def test_a_computed_column_has_its_alias(client, path, option):
    clause = "id mul 2 as twice,name as label"
    params = {option: clause if option == "$compute" else f"compute({clause})", "$top": "5"}
    for _ in range(2):  # and the same once a view is known
        for row in client.get(path, params=params).json()["value"]:
            assert row["twice"] == row["id"] * 2 and row["label"] == row["name"]
            assert set(row) - {"tags"} == {"id", "k", "name", "twice", "label"}


def test_a_dataset_is_not_remembered(client, plans):
    client.get(DATASET, params={"$top": "5"})
    assert plans == ["run"] and not row_order._remembered


def test_a_known_view_with_an_array_is_planned_once_when_it_all_fits(client, plans):
    for _ in range(2):
        plans.clear()
        assert len(client.get(TAGGED_VIEW, params={"$top": "5000", "$orderby": "id"}).json()["value"]) == ROWS
    assert plans == ["run"]


@pytest.mark.parametrize(
    "before, after",
    [
        ("k", "k, id"),
        ("k, id", "k"),
        ("k, id", "k, name AS id"),
        ("k, id AS x", "k, tags AS x"),
        ("k, tags AS x", "k, id AS x"),
    ],
    ids=["column added", "column removed", "type changed", "now unsortable", "now sortable"],
)
@pytest.mark.parametrize(
    "read", [{}, {"$orderby": "k"}, {"$select": "k"}, {"$compute": "k mul 2 as twice"}],
    ids=["plain", "orderby", "select", "compute"],
)
def test_a_view_that_was_replaced_reads_as_if_never_seen(client, before, after, read):
    _run(f"CREATE OR REPLACE VIEW ws.coll.changing AS SELECT {before} FROM ws.coll.notes")
    params = {**read, "$top": "300"}
    client.get(CHANGING, params=params)
    assert row_order.recall("ws.coll.changing")
    _run(f"CREATE OR REPLACE VIEW ws.coll.changing AS SELECT {after} FROM ws.coll.notes")

    def settled(response):
        # An ARRAY can't be sorted on, so which of the tied rows come back isn't fixed.
        body = response.json()
        rows = body["value"] if "tags" not in after or read.get("$select") else len(body["value"])
        return response.status_code, rows, body.get("@odata.nextLink"), response.headers.get("X-Truncated")

    changed = settled(client.get(CHANGING, params=params))
    row_order._remembered.clear()
    assert changed == settled(client.get(CHANGING, params=params))
    assert changed[0] == 200


@pytest.mark.parametrize("read", [{}, {"$compute": "id mul 2 as twice"}], ids=["plain", "compute"])
def test_a_view_replaced_by_a_table_pages_like_a_table(client, plans, monkeypatch, read):
    _run("DROP TABLE IF EXISTS ws.coll.swapped", "CREATE VIEW ws.coll.swapped AS SELECT id, k FROM ws.coll.notes")
    path = "/api/v4/ws/coll/swapped"
    client.get(path)
    # The live catalog says which snapshot of a table was read; the local store does not.
    monkeypatch.setattr(interface, "_dataset_freshness", lambda *_: (1, 1797182203654))
    _run("DROP VIEW ws.coll.swapped", "CREATE TABLE ws.coll.swapped (id BIGINT, k BIGINT)",
         "INSERT INTO ws.coll.swapped (id, k) SELECT 1000 - g, g FROM generate_series(1, 500) AS g")
    # As stored, which is not the order of its columns.
    first = client.get(path, params={**read, "$top": "97"}).json()["value"]
    assert [row["id"] for row in first] == list(range(999, 902, -1))
    assert row_order.recall("ws.coll.swapped") is None
    plans.clear()
    client.get(path)
    assert plans == ["run"]


def test_a_mistake_is_reported_the_same_once_a_view_is_known(client):
    for params in ({"$filter": "nope eq 1"}, {"$select": "nope"}, {"$orderby": "nope"}, {"$top": "10", "$skip": "10"}):
        row_order._remembered.clear()
        unknown = client.get(TAGGED_VIEW, params=params)
        client.get(TAGGED_VIEW, params={"$top": "5"})
        assert row_order.recall("ws.coll.tagged_view")
        known = client.get(TAGGED_VIEW, params=params)
        assert unknown.status_code == 400
        assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())


def test_knowing_a_view_lets_nobody_else_read_it(client, monkeypatch):
    client.get(VIEW)
    assert row_order.recall("ws.coll.notes_view")
    monkeypatch.setattr(
        interface,
        "_caller_context",
        lambda *_: SimpleNamespace(
            identity="mallory", access_policies=[], entitlements=[], billing_account=None, visibility_filters=None,
        ),
    )
    known = client.get(VIEW)
    row_order._remembered.clear()
    unknown = client.get(VIEW)
    assert unknown.status_code >= 400
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())


def test_only_so_many_views_are_remembered(monkeypatch):
    monkeypatch.setattr(row_order, "_MOST_REMEMBERED", 2)
    row_order._remembered.clear()
    for name in ("a", "b"):
        row_order.remember(name, None, None, [("id", "BIGINT")])
    row_order.recall("a")
    row_order.remember("c", None, None, [("id", "BIGINT")])
    assert [row_order.recall(name) is not None for name in ("a", "b", "c")] == [True, False, True]
    row_order._remembered.clear()


# --- `$row_id` is not a dataset's column ---------------------------------------


@pytest.mark.parametrize("read", [{"$select": "id,$row_id"}, {"$orderby": "$row_id desc"}])
def test_a_dataset_does_not_offer_the_row_id(client, read):
    response = client.get(DATASET, params=read)
    assert response.status_code == 400
    assert "$row_id" in response.json()["error"]["message"]


def test_an_unknown_column_is_still_named(client):
    for path in (DATASET, VIEW, JOB):
        response = client.get(path, params={"$filter": "nope eq 1"})
        assert response.status_code == 400
        assert "nope" in response.json()["error"]["message"]


# --- one version of the data -----------------------------------------------------


@pytest.fixture
def served(client, monkeypatch):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {
            "value_bytes": b'[{"id":1}]', "row_count": 1, "col_names": ["id"], "total_count": None,
            "has_more_rows": True, "stable_order": True, "took_ms": 0, "committed_at": 1,
            "snapshot_id": kwargs.get("version") or 1797182203654,
        }

    monkeypatch.setattr(interface, "execute_odata_query", fake)
    return calls


@pytest.mark.parametrize("label", ["", "@current", "@previous"])
def test_the_next_page_reads_the_same_snapshot(client, served, label):
    first = client.get(f"{DATASET}{label}?$top=1").json()
    link = first["@odata.nextLink"]
    assert parse_qs(urlsplit(link).query) == {
        "$top": ["1"], "$skip": ["1"], "$skiptoken": ["1797182203654"],
    }
    second = client.get(link).json()
    assert served[1]["version"] == 1797182203654 and "version_tag" not in served[1]
    # The path and context do not change between pages: clients resolve types by them.
    assert second["@odata.context"] == first["@odata.context"]
    assert "%24skip=2&%24skiptoken=1797182203654" in second["@odata.nextLink"]


@pytest.mark.parametrize("path", [f"{DATASET}@v1", f"{DATASET}@12345", JOB])
def test_a_version_that_cannot_move_is_not_pinned(client, served, path):
    assert "skiptoken" not in client.get(f"{path}?$top=1").json()["@odata.nextLink"]
    assert client.get(f"{path}?$top=1&$skiptoken=5").status_code == 400


@pytest.mark.parametrize("token", ["abc", "-1", "0", "1.5", "²", "9" * 30])
def test_a_token_the_service_did_not_write_is_refused(client, served, token):
    response = client.get(DATASET, params={"$skiptoken": token})
    assert response.status_code == 400
    assert served == []
