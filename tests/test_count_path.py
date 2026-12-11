"""`/{ws}/{coll}/{ds}/$count` (OData v4 §11.2.10): a bare integer, text/plain.

Honours $filter and $search; refuses the options that shape rows. The route
tests stub the engine call; the last one runs the real engine on $planets.
"""

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.routes.v4 import interface
from app.routes.v4.interface import require_authentication, router

_PATH = "/api/v4/demo/security/exploit_db/$count"


@pytest.fixture
def client():
    def fake_require_authentication(request: Request):
        claims = {"identity": "test-user", "policies": [["anonymous-public", "reader", "public.*"]]}
        request.state.claims = claims
        return claims

    app = FastAPI()
    app.dependency_overrides[require_authentication] = fake_require_authentication
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def seen(monkeypatch):
    calls = []

    def fake_execute_odata_query(*args, **kwargs):
        calls.append(kwargs)
        return {"value_bytes": b"[]", "total_count": 1002, "committed_at": None, "snapshot_id": 7}

    monkeypatch.setattr(interface, "execute_odata_query", fake_execute_odata_query)
    monkeypatch.setattr(interface, "_refuse_if_billing_blocked", lambda *a, **k: None)
    monkeypatch.setattr(interface, "_search_column", lambda *a, **k: "text")
    return calls


def test_returns_a_bare_integer_as_plain_text(client, seen):
    response = client.get(_PATH)
    assert response.status_code == 200
    assert response.text == "1002"
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["OData-Version"] == "4.0"
    assert response.headers["X-Dataset-Snapshot-Id"] == "7"


def test_filter_and_search_reach_the_count(client, seen):
    response = client.get(_PATH, params={"$filter": "a eq 1", "$search": "gcp"})
    assert response.status_code == 200
    assert seen[0]["filter_expr"] == "a eq 1"
    assert seen[0]["search"] == ("text", "gcp")
    assert seen[0]["count_requested"] is True
    assert seen[0]["top"] == 0


@pytest.mark.parametrize("option", ["$top=5", "$skip=1", "$orderby=a", "$select=a", "$count=true", "$apply=x", "$compute=x"])
def test_row_shaping_options_are_refused(client, seen, option):
    response = client.get(f"{_PATH}?{option}")
    assert response.status_code == 400
    assert not seen


def test_json_only_client_is_not_acceptable(client, seen):
    assert client.get(_PATH, headers={"Accept": "application/json"}).status_code == 406


def test_unidentified_caller_is_refused_before_any_read(seen, monkeypatch):
    def anonymous(request: Request):
        request.state.claims = {}
        return {}

    monkeypatch.setattr("app.auth.permissions.anonymous_may_read", lambda claims, table: False)
    app = FastAPI()
    app.dependency_overrides[require_authentication] = anonymous
    app.include_router(router)
    response = TestClient(app, raise_server_exceptions=False).get(_PATH)
    assert response.status_code == 401
    assert not seen


def test_counts_the_real_engine():
    from app.routes.v4.interface import execute_odata_query

    everything = execute_odata_query(table_name="$planets", top=0, count_requested=True)["total_count"]
    earth = execute_odata_query(
        table_name="$planets", filter_expr="name eq 'Earth'", top=0, count_requested=True
    )["total_count"]
    assert everything == 9 and earth == 1
