"""A ceiling on what one query may read from storage.

A wide, unfiltered `$orderby` over a very large table plans a full-width scan; on the
deployed instance that stalls on storage reads for minutes, or is killed for memory
and takes the instance's other requests with it. opteryx-core's `execute_logical_plan`
takes `max_read_bytes` and refuses at plan time, before any IO; this service sets it,
and turns the refusal into a 400 the caller can act on.

Run through execute_odata_query against the built-in $planets, as
test_compute_execution.py does. $planets reads no bytes from storage, so the refusal
itself is provoked by a limit the engine cannot be under: see test_..._refused.
"""

import json

import opteryx
import pytest
from fastapi import FastAPI
from fastapi import Request
from fastapi.testclient import TestClient

from app.routes.v4 import interface
from app.routes.v4.interface import execute_odata_query
from app.routes.v4.interface import require_authentication
from app.routes.v4.interface import router

needs_guard = pytest.mark.skipif(
    not hasattr(opteryx.exceptions, "QueryTooLargeError"),
    reason="the installed opteryx-core predates max_read_bytes",
)


def _config(monkeypatch, **values):
    real = interface.get_config

    def get_config(key, default=None):
        return values[key] if key in values else real(key, default)

    monkeypatch.setattr(interface, "get_config", get_config)


@needs_guard
def test_the_default_limit_is_32_gb(monkeypatch):
    monkeypatch.delenv("ODATA_MAX_READ_BYTES", raising=False)
    assert interface._read_limit_kwargs() == {"max_read_bytes": 32_000_000_000}


@needs_guard
def test_the_limit_is_configurable_and_zero_turns_it_off(monkeypatch):
    _config(monkeypatch, ODATA_MAX_READ_BYTES="5000000000")
    assert interface._read_limit_kwargs() == {"max_read_bytes": 5_000_000_000}
    _config(monkeypatch, ODATA_MAX_READ_BYTES="0")
    assert interface._read_limit_kwargs() == {}


def test_an_engine_without_the_guard_is_not_given_the_argument(monkeypatch):
    monkeypatch.setattr(interface, "_QUERY_TOO_LARGE", ())
    assert interface._read_limit_kwargs() == {}


@needs_guard
def test_a_normal_read_is_unaffected():
    result = execute_odata_query("$planets", top=3)
    assert len(json.loads(result["value_bytes"])) == 3


@needs_guard
def test_the_service_asks_the_engine_to_enforce_its_limit(monkeypatch):
    asked = {}

    def refuse(self, logical_plan, **kwargs):
        asked.update(kwargs)
        raise opteryx.exceptions.QueryTooLargeError(40_700_000_000, kwargs["max_read_bytes"])

    monkeypatch.delenv("ODATA_MAX_READ_BYTES", raising=False)
    monkeypatch.setattr(type(opteryx.session()), "execute_logical_plan", refuse)
    with pytest.raises(opteryx.exceptions.QueryTooLargeError):
        execute_odata_query("$planets", top=3)
    assert asked["max_read_bytes"] == 32_000_000_000


@pytest.fixture
def client():
    def fake_require_authentication(request: Request):
        claims = {"identity": "test-user", "policies": [["anonymous-public", "reader", "public.*"]]}
        request.state.claims = claims
        return claims

    app = FastAPI()
    app.dependency_overrides[require_authentication] = fake_require_authentication
    app.include_router(router)
    return TestClient(app)


@needs_guard
def test_a_plan_over_the_limit_is_a_400_with_the_engines_advice(client, monkeypatch):
    def refuse(*args, **kwargs):
        raise opteryx.exceptions.QueryTooLargeError(40_700_000_000, 32_000_000_000)

    monkeypatch.setattr(interface, "execute_odata_query", refuse)
    response = client.get("/api/v4/public/demo/big_table")
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "40.7 GB" in detail
    assert "Name only the columns you need" in detail
    assert not detail.startswith("Invalid query"), "it is not wrapped as a syntax error"
