"""SQL -> OData translation for `POST /api/v4/$translate` (app/odata/sql_translate.py).

Three properties, all against the built-in $planets dataset so they need no
catalog or credentials:

1. The corpus: each SQL either translates to exactly the expected options or is
   refused with the expected `code`.
2. The check has teeth: a near miss (`ge` for `>`, a wrong sort direction, a
   dropped conjunct ...) binds to a DIFFERENT `plan_signature` than the SQL.
   Without this, an emitter bug would agree with itself.
3. Same rows: every translated query, run as SQL and run through
   `execute_odata_query` (the row route's entry point), returns the same rows.
"""

import decimal
import json
import re

import opteryx
import pytest

from app.odata.sql_translate import bind_odata
from app.odata.sql_translate import bind_sql
from app.odata.sql_translate import plan_signature
from app.odata.sql_translate import translate
from app.routes.v4.interface import execute_odata_query

TABLE = "$planets"


@pytest.fixture(scope="module")
def session():
    return opteryx.session()


TRANSLATES = [
    (
        "SELECT name, mass FROM $planets WHERE mass > 1 ORDER BY mass DESC LIMIT 5",
        {"$filter": "mass gt 1", "$select": "name,mass", "$orderby": "mass desc", "$top": "5"},
    ),
    ("SELECT * FROM $planets", {}),
    ("SELECT * FROM $planets ORDER BY id LIMIT 3 OFFSET 2", {"$orderby": "id asc", "$top": "3", "$skip": "2"}),
    ("SELECT name FROM $planets WHERE name LIKE 'M%'", {"$filter": "startswith(name, 'M')", "$select": "name"}),
    ("SELECT name FROM $planets WHERE name LIKE '%a%'", {"$filter": "contains(name, 'a')", "$select": "name"}),
    ("SELECT name FROM $planets WHERE name LIKE '%s'", {"$filter": "endswith(name, 's')", "$select": "name"}),
    ("SELECT name FROM $planets WHERE mass >= 1", {"$filter": "mass ge 1", "$select": "name"}),
    ("SELECT name FROM $planets WHERE mass > 1.5", {"$filter": "mass gt 1.5", "$select": "name"}),
    ("SELECT name FROM $planets WHERE id IN (1, 2, 3)", {"$filter": "(id eq 1 or id eq 2 or id eq 3)", "$select": "name"}),
    ("SELECT name FROM $planets WHERE id NOT IN (1, 2)", {"$filter": "not (id eq 1 or id eq 2)", "$select": "name"}),
    (
        "SELECT name FROM $planets WHERE id = 1 AND mass > 1 OR id = 4",
        {"$filter": "((id eq 1 and mass gt 1) or id eq 4)", "$select": "name"},
    ),
    ("SELECT name FROM $planets WHERE mass BETWEEN 1 AND 5", {"$filter": "(mass ge 1 and mass le 5)", "$select": "name"}),
    ("SELECT name FROM $planets WHERE id <> 1", {"$filter": "id ne 1", "$select": "name"}),
    ("SELECT name FROM $planets WHERE name IS NOT NULL", {"$filter": "name ne null", "$select": "name"}),
    ("SELECT name FROM $planets WHERE LOWER(name) = 'earth'", {"$filter": "tolower(name) eq 'earth'", "$select": "name"}),
    ("SELECT name FROM $planets WHERE name = 'O''Neil'", {"$filter": "name eq 'O''Neil'", "$select": "name"}),
    (
        "SELECT name FROM $planets WHERE TRY_CAST(id AS VARCHAR) = '3'",
        {"$filter": "cast(id, Edm.String) eq '3'", "$select": "name"},
    ),
    ("SELECT name FROM $planets ORDER BY name LIMIT 3", {"$select": "name", "$orderby": "name asc", "$top": "3"}),
    (
        "SELECT number_of_moons, COUNT(*) AS c FROM $planets GROUP BY number_of_moons",
        {"$apply": "groupby((number_of_moons), aggregate($count as c))"},
    ),
    (
        "SELECT COUNT(*) AS c, number_of_moons FROM $planets GROUP BY number_of_moons",
        {"$apply": "groupby((number_of_moons), aggregate($count as c))", "$select": "c,number_of_moons"},
    ),
    (
        (
            "SELECT number_of_moons, SUM(mass) AS t FROM $planets WHERE id > 2 "
            "GROUP BY number_of_moons HAVING SUM(mass) > 1 ORDER BY t DESC"
        ),
        {
            "$apply": "filter(id gt 2)/groupby((number_of_moons), aggregate(mass with sum as t))/filter(t gt 1)",
            "$orderby": "t desc",
        },
    ),
    ("SELECT DISTINCT number_of_moons FROM $planets", {"$apply": "groupby((number_of_moons))"}),
    ("SELECT COUNT(*) AS c FROM $planets", {"$apply": "aggregate($count as c)"}),
    ("SELECT COUNT(*) AS c FROM $planets WHERE id > 3", {"$apply": "filter(id gt 3)/aggregate($count as c)"}),
    (
        "SELECT AVG(mass) AS a, MIN(mass) AS lo, MAX(mass) AS hi FROM $planets",
        {"$apply": "aggregate(mass with average as a, mass with min as lo, mass with max as hi)"},
    ),
    (
        "SELECT name, mass * gravity AS w FROM $planets ORDER BY w DESC",
        {"$compute": "(mass mul gravity) as w", "$select": "name,w", "$orderby": "w desc"},
    ),
]

REFUSED = [
    ("SELECT name FROM $planets WHERE name LIKE 'M_rs'", "like"),
    ("SELECT name AS n FROM $planets", "rename"),
    ("SELECT COUNT(*) FROM $planets", "unnamed_aggregate"),
    ("SELECT mass * 2 FROM $planets", "unnamed_expression"),
    ("SELECT COUNT(DISTINCT name) AS c FROM $planets", "aggregate"),
    ("SELECT name FROM $planets WHERE CAST(id AS VARCHAR) = '3'", "cast"),
    ("SELECT name FROM $planets WHERE name->'a'->>'b' = 'x'", "json"),
    ("WITH x AS (SELECT * FROM $planets) SELECT name FROM x", "subquery"),
    ("SELECT name FROM $planets LIMIT 2 OFFSET 2", "offset"),
    ("SELECT nam FROM $planets", "invalid"),
    ("SELECT name FROM $planets AS p JOIN $planets AS q ON p.id = q.id", None),
    ("DROP TABLE a.b.c", "not_a_query"),
    ("EXPLAIN SELECT name FROM $planets", "not_a_query"),
    ("SELECT name FROM $planets; SELECT name FROM $planets", "statements"),
]


@pytest.mark.parametrize("sql,expected", TRANSLATES)
def test_translates(session, sql, expected):
    result = translate(sql, session, allow_virtual=True)
    assert result.ok, (result.code, result.reason)
    assert result.entity == TABLE
    assert result.params == expected


@pytest.mark.parametrize("sql,code", REFUSED)
def test_refuses(session, sql, code):
    result = translate(sql, session, allow_virtual=True)
    assert not result.ok
    if code is not None:
        assert result.code == code, result.reason
    assert result.as_dict()["fallback"] == "view"


def test_virtual_datasets_have_no_feed(session):
    result = translate("SELECT name FROM $planets", session)
    assert not result.ok and result.code == "no_dataset"


NEAR_MISSES = [
    ("SELECT name FROM $planets WHERE mass > 1", {"$filter": "mass ge 1", "$select": "name"}),
    ("SELECT name FROM $planets WHERE mass > 1", {"$filter": "mass gt 2", "$select": "name"}),
    ("SELECT name FROM $planets WHERE mass > 1 AND id < 5", {"$filter": "mass gt 1", "$select": "name"}),
    ("SELECT name FROM $planets WHERE mass > 1 AND id < 5", {"$filter": "mass gt 1 or id lt 5", "$select": "name"}),
    ("SELECT name FROM $planets WHERE name LIKE 'M%'", {"$filter": "contains(name, 'M')", "$select": "name"}),
    ("SELECT name FROM $planets WHERE name LIKE 'M%'", {"$filter": "not startswith(name, 'M')", "$select": "name"}),
    ("SELECT name FROM $planets ORDER BY name", {"$select": "name", "$orderby": "name desc"}),
    ("SELECT name FROM $planets LIMIT 5", {"$select": "name", "$top": "6"}),
    ("SELECT name, mass FROM $planets", {"$select": "mass,name"}),
    ("SELECT name, mass FROM $planets", {"$select": "name"}),
    ("SELECT name FROM $planets WHERE id IN (1, 2)", {"$filter": "(id eq 1 or id eq 3)", "$select": "name"}),
    (
        "SELECT number_of_moons, SUM(mass) AS t FROM $planets GROUP BY number_of_moons",
        {"$apply": "groupby((number_of_moons), aggregate(mass with average as t))"},
    ),
    (
        "SELECT number_of_moons, SUM(mass) AS t FROM $planets GROUP BY number_of_moons",
        {"$apply": "groupby((number_of_moons), aggregate(mass with sum as total))"},
    ),
    (
        "SELECT number_of_moons, SUM(mass) AS t FROM $planets WHERE id > 2 GROUP BY number_of_moons",
        {"$apply": "groupby((number_of_moons), aggregate(mass with sum as t))/filter(number_of_moons gt 2)"},
    ),
    ("SELECT name, mass * gravity AS w FROM $planets", {"$compute": "mass add gravity as w", "$select": "name,w"}),
]


@pytest.mark.parametrize("sql,wrong", NEAR_MISSES)
def test_near_miss_has_a_different_signature(session, sql, wrong):
    expected = plan_signature(bind_sql(sql, session))
    assert plan_signature(bind_odata(TABLE, wrong, session)) != expected


def _sql_rows(session, sql):
    rows = []
    # Column by column, as the app reads morsels: CI has no pyarrow, so no to_arrow().
    for morsel in session.execute_to_morsels(sql):
        morsel.materialize()
        names = [n.decode() if isinstance(n, bytes) else n for n in morsel.column_names]
        columns = [morsel.column(n).to_pylist() for n in morsel.column_names]
        rows.extend(dict(zip(names, values)) for values in zip(*columns))
    return rows


def _odata_rows(params, table=TABLE):
    result = execute_odata_query(
        table_name=table,
        filter_expr=params.get("$filter"),
        select_cols=params.get("$select"),
        orderby_expr=params.get("$orderby"),
        top=int(params["$top"]) if "$top" in params else None,
        skip=int(params["$skip"]) if "$skip" in params else None,
        apply_expr=params.get("$apply"),
        compute_expr=params.get("$compute"),
    )
    return json.loads(result["value_bytes"])


def _value(v):
    # The row route writes a FLOAT32 by its shortest repr (108.9); Arrow widens it
    # to the nearest double (108.900001526). Same value, so compare at float32's
    # precision. Decimals arrive as text in JSON.
    if isinstance(v, (float, decimal.Decimal)) or (isinstance(v, str) and _NUMERIC.match(v)):
        return float(f"{float(v):.6g}")
    return v


_NUMERIC = re.compile(r"^-?\d+\.\d+$")


def _normalise(rows, ordered):
    rows = [{k: _value(v) for k, v in row.items()} for row in rows]
    if ordered:
        return [list(r.items()) for r in rows]
    return sorted((sorted(r.items(), key=lambda kv: kv[0]) for r in rows), key=repr)


@pytest.mark.parametrize("sql,expected", TRANSLATES)
def test_same_rows(session, sql, expected):
    result = translate(sql, session, allow_virtual=True)
    assert result.ok
    sql_rows = _sql_rows(opteryx.session(), sql)
    odata_rows = _odata_rows(result.params)
    ordered = "$orderby" in result.params
    assert _normalise(odata_rows, ordered) == _normalise(sql_rows, ordered)


# --------------------------------------------------------------------------------------
# The route: POST /api/v4/$translate
# --------------------------------------------------------------------------------------


def _client(claims):
    from fastapi import FastAPI
    from fastapi import Request
    from fastapi.testclient import TestClient

    from app.routes import router as all_routes
    from app.routes.v4.interface import require_authentication

    def fake_require_authentication(request: Request):
        request.state.claims = claims
        return claims

    app = FastAPI()
    app.dependency_overrides[require_authentication] = fake_require_authentication
    # Every route, not only this one: `$translate` must not be swallowed by the
    # `/{workstream}...` routes on the same prefix.
    app.include_router(all_routes)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def virtual_ok(monkeypatch):
    """Let the route translate $planets, which in production has no feed."""
    import app.odata.sql_translate as module

    real = module.translate
    monkeypatch.setattr(
        module, "translate", lambda sql, session, visibility_filters=None: real(sql, session, visibility_filters, allow_virtual=True)
    )


def test_route_translates(virtual_ok):
    response = _client({"identity": "test-user"}).post(
        "/api/v4/$translate", json={"sql": "SELECT name FROM $planets WHERE name LIKE 'M%' ORDER BY name"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["entity"] == "$planets"
    assert body["params"] == {"$filter": "startswith(name, 'M')", "$select": "name", "$orderby": "name asc"}
    assert body["path"] == "/api/v4/%24planets?$filter=startswith(name,%20'M')&$select=name&$orderby=name%20asc"


def test_route_refuses_with_a_reason(virtual_ok):
    response = _client({"identity": "test-user"}).post(
        "/api/v4/$translate", json={"sql": "SELECT name AS n FROM $planets"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body == {"ok": False, "code": "rename", "reason": body["reason"], "fallback": "view"}
    assert "rename" in body["reason"]


def test_route_needs_a_signed_in_caller():
    response = _client({"identity": None}).post("/api/v4/$translate", json={"sql": "SELECT 1"})
    assert response.status_code == 401


def test_route_needs_sql():
    response = _client({"identity": "test-user"}).post("/api/v4/$translate", json={})
    assert response.status_code == 422


# --------------------------------------------------------------------------------------
# Views: one relation, as they are one entity set on the feed
# --------------------------------------------------------------------------------------

VIEW = "testing.views.moons"
# A body the translator would refuse on its own: a join.
VIEW_BODY = (
    "SELECT p.name AS planet, p.mass AS mass, q.name AS moon "
    "FROM $planets AS p INNER JOIN $planets AS q ON p.id = q.id"
)


@pytest.fixture
def stand_in_view(monkeypatch):
    """Make VIEW a catalog view over VIEW_BODY, as the catalog would."""
    import opteryx.managers.views as views

    real = views.resolve_relation

    def resolve(relation, telemetry, catalog_cache=None, memo=None, *, plan_context):
        if relation == VIEW:
            return "view", views._view_as_plan(VIEW_BODY, plan_context=plan_context)
        return real(relation, telemetry, catalog_cache, memo, plan_context=plan_context)

    monkeypatch.setattr(views, "resolve_relation", resolve)


VIEW_TRANSLATES = [
    (f"SELECT * FROM {VIEW}", {}),
    (f"SELECT planet, moon FROM {VIEW} WHERE mass > 100 ORDER BY moon LIMIT 4",
     {"$filter": "mass gt 100", "$select": "planet,moon", "$orderby": "moon asc", "$top": "4"}),
    (f"SELECT planet, COUNT(*) AS c FROM {VIEW} GROUP BY planet",
     {"$apply": "groupby((planet), aggregate($count as c))"}),
]


@pytest.mark.parametrize("sql,expected", VIEW_TRANSLATES)
def test_view_translates_to_its_own_feed(session, stand_in_view, sql, expected):
    result = translate(sql, session, allow_virtual=True)
    assert result.ok, (result.code, result.reason)
    assert result.table == VIEW
    assert result.params == expected


def test_view_near_miss_has_a_different_signature(session, stand_in_view):
    sql = f"SELECT planet FROM {VIEW} WHERE mass > 100"
    expected = plan_signature(bind_sql(sql, session))
    assert plan_signature(bind_odata(VIEW, {"$filter": "mass gt 10", "$select": "planet"}, session)) != expected


def test_view_inside_a_join_is_still_refused(session, stand_in_view):
    result = translate(f"SELECT v.moon FROM {VIEW} AS v JOIN $planets AS p ON v.planet = p.name", session, allow_virtual=True)
    assert not result.ok


def test_cte_is_not_read_as_a_view(session):
    result = translate("WITH x AS (SELECT * FROM $planets) SELECT * FROM x", session, allow_virtual=True)
    assert (result.ok, result.code) == (False, "subquery")


@pytest.mark.parametrize("sql,expected", VIEW_TRANSLATES)
def test_view_same_rows(session, stand_in_view, sql, expected):
    result = translate(sql, session, allow_virtual=True)
    assert result.ok
    ordered = "$orderby" in result.params
    sql_rows = _sql_rows(opteryx.session(), sql)
    assert sql_rows
    assert _normalise(_odata_rows(result.params, VIEW), ordered) == _normalise(sql_rows, ordered)
