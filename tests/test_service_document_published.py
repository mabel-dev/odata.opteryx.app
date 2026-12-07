"""A signed-in caller's service document labels data they read only because it is
published to `anonymous`.

authenticate.opteryx adds the anonymous policies to every token as bare
`[role, pattern]` pairs, so nothing in the claim says which grants are the
caller's own. The document tells them apart against the same anonymous policies
a tokenless request reads under (app.auth.anonymous), and labels a dataset
reached only through them `always-allow-read-global-unauthenticated` -- the label
the tokenless document gives it -- so Studio can keep published data out of a
caller's tree until they ask for it.
"""

import time

from fastapi import Response

from app.auth import anonymous
from app.routes.v4 import service_document as sd

PUBLISHED = "always-allow-read-global-unauthenticated"


class DummyState:
    pass


class DummyRequest:
    state = DummyState()
    headers: dict = {}


def _dataset(resource, source="Table"):
    workspace, collection, name = resource.split(".")
    return sd.DatasetInfo(
        resource=resource, workspace=workspace, collection=collection, name=name, source=source
    )


def _document(monkeypatch, policies, datasets, published=("opteryx.benchmarks.*",)):
    monkeypatch.setattr(anonymous, "_cached", [[PUBLISHED, "reader", p] for p in published])
    monkeypatch.setattr(anonymous, "_cached_at", time.monotonic())
    monkeypatch.setattr(sd, "_get_firestore_client", lambda **kwargs: object())
    monkeypatch.setattr(sd, "_get_fieldnotes", lambda db, ids, identity, published, own: [])
    monkeypatch.setattr(sd, "_get_personal_datasets", lambda db, identity: [])
    monkeypatch.setattr(sd, "_get_workspace_datasets", lambda db, ids: list(datasets))
    monkeypatch.setattr(sd, "_get_tasks", lambda db, ids, **_kw: [])
    monkeypatch.setattr(sd, "_drop_unlistable_workspaces", lambda db, ids, **_kw: ids)
    monkeypatch.setattr(sd, "_starred_workspaces", lambda db, ids, identity: [])

    req = DummyRequest()
    req.state.claims = {"identity": "tester", "policies": policies}
    result = sd.get_service_document(req, Response())
    return {entry["name"]: entry for entry in result["value"]}


def test_data_read_only_through_a_published_policy_is_labelled(monkeypatch):
    names = _document(
        monkeypatch,
        # What the token carries: the published pattern beside the caller's own.
        [["reader", "opteryx.benchmarks.*"], ["owner", "opteryx.test.*"]],
        [_dataset("opteryx.benchmarks.telemetry"), _dataset("opteryx.test.planets")],
    )

    assert names["opteryx.benchmarks.telemetry"]["role"] == "reader"
    assert names["opteryx.benchmarks.telemetry"]["policy"] == PUBLISHED
    assert names["opteryx.test.planets"]["policy"] != PUBLISHED


def test_data_the_caller_holds_in_their_own_right_is_not_labelled(monkeypatch):
    """An owner of the workspace a published pattern sits in sees it as theirs."""
    names = _document(
        monkeypatch,
        [["reader", "opteryx.benchmarks.*"], ["owner", "opteryx.*"]],
        [_dataset("opteryx.benchmarks.telemetry")],
    )

    assert names["opteryx.benchmarks.telemetry"]["policy"] != PUBLISHED


def test_nothing_is_labelled_when_nothing_is_published(monkeypatch):
    names = _document(
        monkeypatch,
        [["reader", "opteryx.benchmarks.*"]],
        [_dataset("opteryx.benchmarks.telemetry")],
        published=(),
    )

    assert names["opteryx.benchmarks.telemetry"]["policy"] != PUBLISHED
