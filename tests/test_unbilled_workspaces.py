"""Reads of the free workspaces (`public`, ...) bill nothing here.

Which workspaces are free is the shared billing rule
(`opteryx_shared_services.billing.unbilled`); the engine applies it to every
session opened with `unbilled_workspaces=...` (opteryx-core 0.10.16+, see the
UNBILLED WORKSPACES section of `opteryx/planner/data_processed.py`). This
service's part is to pass that set to every session that plans or runs a
caller's query, so the first half of this file pins that each one does.

The second half runs the real engine through the row route's own session: the
local test data stands in for `public` by giving its connector the resolved
workspace a catalog connector carries, which is the property the meter reads.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import opteryx
from opteryx.connectors import DiskConnector
from opteryx.connectors.filesystem_connector import FileSystemTable
from opteryx.planner.data_processed import MINIMUM_BILLED_BYTES
from opteryx_shared_services.billing.unbilled import unbilled_workspaces

from app.routes import clickbench
from app.routes.v4 import interface

# Under the repo root: `testdata/tpch/...` ships with the repo.
opteryx.register_workspace("testdata", DiskConnector)

NATION = "testdata.tpch.nation"
READER = [{"pattern": "testdata.*", "role": "reader"}]


def test_public_is_free_to_read():
    assert "public" in unbilled_workspaces()


# --- every session this service opens carries the set -------------------------


class _Stop(Exception):
    """Raised by the spy to end the request once the session is built."""


@pytest.fixture
def captured_session(monkeypatch):
    captured = {}

    def _spy(**kwargs):
        captured.update(kwargs)
        raise _Stop()

    monkeypatch.setattr(interface.opteryx, "session", _spy)
    monkeypatch.setattr(interface, "register_default_connector", lambda: None)
    return captured


def test_the_row_route_session_passes_the_unbilled_workspaces(captured_session):
    with pytest.raises(_Stop):
        interface.execute_odata_query(table_name="testdata.planets", top=1)

    assert captured_session["unbilled_workspaces"] == unbilled_workspaces()


def test_the_translate_session_passes_the_unbilled_workspaces(captured_session):
    class _Request:
        class state:
            claims = {"identity": "alice"}

    with pytest.raises(_Stop):
        interface.translate_sql(_Request(), interface.TranslateRequest(sql="SELECT 1"))

    assert captured_session["unbilled_workspaces"] == unbilled_workspaces()


def test_the_clickbench_session_passes_the_unbilled_workspaces(monkeypatch):
    captured = {}

    def _spy(**kwargs):
        captured.update(kwargs)
        raise _Stop()

    monkeypatch.setattr(clickbench.opteryx, "session", _spy)
    with pytest.raises(_Stop):
        clickbench._run_one_query(
            "q01", "SELECT 1", {"unbilled_workspaces": unbilled_workspaces()}, 1
        )
    # _run_one_query passes the route's kwargs through untouched; the route is
    # what builds them, so read its source for the kwarg rather than drive a
    # 43-query streamed battery.
    import inspect

    assert "unbilled_workspaces=unbilled_workspaces()" in inspect.getsource(clickbench)
    assert captured["unbilled_workspaces"] == unbilled_workspaces()


# --- the real engine, through the row route's session -------------------------


@pytest.fixture
def testdata_is_public(monkeypatch):
    """The test data's connector reports `public`, as a catalog connector would."""
    monkeypatch.setattr(FileSystemTable, "workspace", "public", raising=False)


@pytest.fixture
def row_route_sessions(monkeypatch):
    """The real sessions the row route opens, and the telemetry its row read
    records onto (`_new_read_telemetry`: the route hands the engine its own
    telemetry object, so the meter is on that, not on `session._telemetry`)."""
    sessions = []
    telemetries = []
    real_session = opteryx.session
    real_telemetry = interface._new_read_telemetry

    def _keep_session(**kwargs):
        session = real_session(**kwargs)
        sessions.append((session, kwargs))
        return session

    def _keep_telemetry():
        made = real_telemetry()
        telemetries.append(made["telemetry"])
        return made

    monkeypatch.setattr(interface.opteryx, "session", _keep_session)
    monkeypatch.setattr(interface, "_new_read_telemetry", _keep_telemetry)
    monkeypatch.setattr(interface, "register_default_connector", lambda: None)
    previous = os.getcwd()
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    yield sessions, telemetries
    os.chdir(previous)


def test_a_public_only_read_bills_nothing(testdata_is_public, row_route_sessions):
    interface.execute_odata_query(table_name=NATION, top=5, identity="alice", access_policies=READER)

    _, telemetries = row_route_sessions
    (telemetry,) = telemetries
    assert telemetry.read_bytes > 0, "the read is still measured"
    assert telemetry.billing_bytes == 0


def test_the_same_read_of_a_private_workspace_is_billed(monkeypatch, row_route_sessions):
    monkeypatch.setattr(FileSystemTable, "workspace", "acme", raising=False)
    interface.execute_odata_query(table_name=NATION, top=5, identity="alice", access_policies=READER)

    _, telemetries = row_route_sessions
    (telemetry,) = telemetries
    assert telemetry.billing_bytes >= MINIMUM_BILLED_BYTES


def test_public_joined_to_private_bills_only_the_private_side(testdata_is_public, row_route_sessions):
    """OData reads one entity set, so the join runs as SQL in a session built
    with exactly the kwargs the row route used. `$planets` names no workspace,
    so it is billed as any private read is."""
    interface.execute_odata_query(table_name=NATION, top=1, identity="alice", access_policies=READER)
    sessions, _ = row_route_sessions
    _, kwargs = sessions[0]

    session = opteryx.session(**kwargs)
    for _ in session.execute_to_morsels(
        f"SELECT n.n_name, p.name FROM {NATION} AS n CROSS JOIN $planets AS p"
    ):
        pass
    telemetry = session._telemetry
    by_scan = sorted(telemetry._reading["billing_bytes_by_scan"].values())

    assert by_scan[0] == 0, "the public side bills nothing"
    assert len(by_scan) == 2 and by_scan[1] >= MINIMUM_BILLED_BYTES
    assert telemetry.billing_bytes == by_scan[1]
    assert telemetry.billing_bytes >= MINIMUM_BILLED_BYTES
