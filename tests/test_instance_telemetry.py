"""Instance telemetry: audit records name their process, lifecycle lines bracket it."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opteryx_shared_services import audit as audit_module

from app import telemetry as telemetry_module
from app.telemetry import InstanceTelemetry


class _Captured:
    def __init__(self):
        self.records = []

    def audit(self, payload, *args, **kwargs):
        self.records.append(payload)

    def warning(self, *args, **kwargs):
        pass


def test_audit_records_carry_instance_and_contiguous_seq(monkeypatch):
    captured = _Captured()
    monkeypatch.setattr(audit_module, "logger", captured)
    telemetry = InstanceTelemetry(revision="odata-00042-abc")

    app = FastAPI()
    app.add_middleware(audit_module.AuditMiddleware, extra_fields=telemetry.audit_fields)

    @app.get("/probe")
    def probe():
        return {"ok": True}

    client = TestClient(app)
    for _ in range(3):
        assert client.get("/probe").status_code == 200

    assert [r["instance_seq"] for r in captured.records] == [1, 2, 3]
    for record in captured.records:
        assert record["instance_id"] == telemetry.instance_id
        assert record["instance_started_at"] == telemetry.started_at_ms
        assert record["revision"] == "odata-00042-abc"
        # The audit core is untouched: the hook only adds fields.
        assert record["path"] == "/probe" and record["status"] == 200


def test_lifecycle_lines_bracket_the_instance(monkeypatch):
    captured = _Captured()
    monkeypatch.setattr(telemetry_module, "logger", captured)
    telemetry = InstanceTelemetry(revision="r1")

    telemetry.started()
    telemetry.audit_fields()
    telemetry.audit_fields()
    telemetry.stopped()

    start, stop = captured.records
    assert start["severity"] == stop["severity"] == "TELEMETRY"
    assert (start["event"], stop["event"]) == ("instance.start", "instance.stop")
    assert start["instance_id"] == stop["instance_id"] == telemetry.instance_id
    assert stop["reason"] == "shutdown"
    # A reader checks this against the count of the instance's audit records.
    assert stop["requests_served"] == 2
    assert stop["uptime_ms"] >= 0


def test_two_processes_are_told_apart():
    assert InstanceTelemetry().instance_id != InstanceTelemetry().instance_id


def test_a_failing_logger_never_raises(monkeypatch):
    class _Broken(_Captured):
        def audit(self, payload, *args, **kwargs):
            raise OSError("stdout closed")

    monkeypatch.setattr(telemetry_module, "logger", _Broken())
    InstanceTelemetry().stopped()


def _run_lifespan(main):
    import asyncio

    async def run():
        async with main.lifespan(main.service):
            pass

    asyncio.run(run())


def test_service_lifespan_writes_start_and_clean_stop(monkeypatch):
    from app import main

    captured = _Captured()
    monkeypatch.setattr(telemetry_module, "logger", captured)
    monkeypatch.setattr(main, "_start_instance", lambda: None)
    _run_lifespan(main)

    assert [r["event"] for r in captured.records] == ["instance.start", "instance.stop"]
    assert captured.records[1]["reason"] == "shutdown"


def test_service_lifespan_records_a_failed_start(monkeypatch):
    import pytest

    from app import main

    captured = _Captured()
    monkeypatch.setattr(telemetry_module, "logger", captured)

    def boom():
        raise RuntimeError("no model")

    monkeypatch.setattr(main, "_start_instance", boom)
    with pytest.raises(RuntimeError):
        _run_lifespan(main)

    assert [r["event"] for r in captured.records] == ["instance.start", "instance.stop"]
    assert captured.records[1]["reason"] == "startup_failed: RuntimeError"
