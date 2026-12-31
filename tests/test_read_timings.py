"""A row read's AUDIT record says how long it planned and how long it ran."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from opteryx_shared_services import audit as audit_module

from app import telemetry as telemetry_module
from app.routes.v4 import interface
from app.routes.v4.interface import require_authentication, router
from app.telemetry import ReadTimings

_FIELDS = {"read_ms", "planning_ms", "running_ms", "plans", "resolve_ms", "bind_ms", "optimize_ms"}


@pytest.fixture
def clock(monkeypatch):
    """A clock that only moves when told to."""
    now = SimpleNamespace(s=0.0)
    monkeypatch.setattr(telemetry_module, "time", SimpleNamespace(perf_counter=lambda: now.s))
    return now


def test_planning_and_running_are_told_apart(clock):
    timings = ReadTimings()
    engine = SimpleNamespace(time_planning_binder=0, time_planning_optimizer=0)

    with timings.planning(engine):
        clock.s += 2
        engine.time_planning_binder = 1_500_000_000

    def rows():
        clock.s += 3
        yield "a"
        clock.s += 1
        yield "b"

    seen = []
    for row in timings.running(rows()):
        clock.s += 10  # the caller serializing: not the engine's time
        seen.append(row)

    assert seen == ["a", "b"]
    assert timings.audit_fields(26_000.4) == {
        "read_ms": 26000,
        "planning_ms": 2000,
        "running_ms": 4000,
        "plans": 1,
        "resolve_ms": 0,
        "bind_ms": 1500,
        "optimize_ms": 0,
    }


def test_a_refused_plan_counts(clock):
    timings = ReadTimings()
    with pytest.raises(ValueError):
        with timings.planning(SimpleNamespace()):
            clock.s += 1
            raise ValueError("refused")
    with timings.planning(SimpleNamespace()):
        clock.s += 1

    fields = timings.audit_fields(2000)
    assert fields["plans"] == 2 and fields["planning_ms"] == 2000


def test_an_error_while_running_still_reaches_the_caller(clock):
    def rows():
        clock.s += 1
        raise RuntimeError("scan failed")
        yield

    timings = ReadTimings()
    with pytest.raises(RuntimeError):
        list(timings.running(rows()))
    assert timings.running_s == 1


def test_the_engine_is_not_handed_the_timings():
    handed = {}
    session = SimpleNamespace(execute_logical_plan=lambda plan, **kw: handed.update(kw) or (iter([1]), "TABULAR"))
    read_telemetry = {"query_id": "q", "telemetry": SimpleNamespace(), "timings": ReadTimings()}

    results, _ = interface._start_plan(session, "plan", None, read_telemetry)

    assert list(results) == [1]
    assert "timings" not in handed and handed["query_id"] == "q"
    assert read_telemetry["timings"].plans == 1


def test_a_real_read_is_timed(monkeypatch):
    import os

    import opteryx
    from opteryx.connectors import DiskConnector

    opteryx.register_workspace("testdata", DiskConnector)
    monkeypatch.setattr(interface, "register_default_connector", lambda: None)
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    result = interface.execute_odata_query(
        table_name="testdata.tpch.nation", top=5, identity="alice",
        access_policies=[{"pattern": "testdata.*", "role": "reader"}],
    )

    timings = result["timings"]
    assert result["row_count"] == 5
    assert set(timings) == _FIELDS and timings["plans"] >= 1
    assert timings["planning_ms"] + timings["running_ms"] <= timings["read_ms"] + 2  # rounding
    assert timings["read_ms"] > 0


@pytest.mark.parametrize("path", ["", "/$count"])
def test_the_audit_record_carries_them(monkeypatch, path):
    records = []
    monkeypatch.setattr(
        audit_module, "logger", SimpleNamespace(audit=lambda r, *a, **k: records.append(r), warning=lambda *a, **k: None)
    )
    monkeypatch.setattr(
        interface,
        "execute_odata_query",
        lambda *a, **k: {
            "value_bytes": b'[{"a":1}]', "row_count": 1, "col_names": ["a"], "total_count": 1,
            "has_more_rows": False, "took_ms": 1.0, "committed_at": None, "snapshot_id": None,
            "timings": ReadTimings().audit_fields(1.0),
        },
    )

    def fake_auth(request: Request):
        request.state.claims = {"identity": "u", "policies": [["p", "reader", "public.*"]]}
        return request.state.claims

    app = FastAPI()
    app.dependency_overrides[require_authentication] = fake_auth
    app.include_router(router)
    app.add_middleware(audit_module.AuditMiddleware)

    response = TestClient(app).get("/api/v4/demo/security/exploit_db" + path)

    assert response.status_code == 200, response.text
    assert _FIELDS <= set(records[-1])
