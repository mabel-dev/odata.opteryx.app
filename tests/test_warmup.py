"""Startup warming: reads each listed dataset as an anonymous caller, and can't break startup."""

import threading

import pytest

from app import warmup


@pytest.fixture
def reads(monkeypatch):
    from app.auth import anonymous
    from app.routes.v4 import interface

    calls = []
    monkeypatch.setattr(
        anonymous, "anonymous_policy_claim", lambda: [["published", "reader", "public.*"]]
    )
    monkeypatch.setattr(interface, "execute_odata_query", lambda **kwargs: calls.append(kwargs))
    return calls


def test_reads_every_dataset_as_an_anonymous_caller(reads):
    warmup.warm_datasets()

    assert [r["table_name"] for r in reads] == list(warmup.WARM_DATASETS)
    for read in reads:
        assert warmup.WARM_DATASETS[read["table_name"]] in read["apply_expr"]
        assert read.get("identity") is None and read.get("billing_account") is None
        # Never None: the engine reads that as owner of everything.
        assert [p["pattern"] for p in read["access_policies"]] == ["public.*"]
        assert read["visibility_filters"]


def test_only_public_datasets_are_warmed():
    assert all(name.startswith("public.") for name in warmup.WARM_DATASETS)


def test_a_failed_read_does_not_stop_the_rest(monkeypatch):
    seen = []

    def fail(table_name, column):
        seen.append(table_name)
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(warmup, "_warm", fail)
    warmup.warm_datasets()
    assert seen == list(warmup.WARM_DATASETS)


def test_start_does_not_wait_for_the_reads(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(warmup, "warm_datasets", lambda: release.wait(10))
    thread = warmup.start()
    try:
        assert thread.is_alive() and thread.daemon
    finally:
        release.set()
        thread.join(10)
