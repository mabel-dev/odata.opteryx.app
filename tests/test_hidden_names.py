"""Hidden names: `_`-prefixed collections and datasets are left out of the
listings unless the request asks for them (app.odata.hidden).

A listing rule, not a permission: the same grants read a hidden dataset by name.
"""

from fastapi import Response

from app.odata.hidden import drop_hidden
from app.odata.hidden import include_hidden
from app.odata.hidden import is_hidden
from app.routes.v4 import service_document as sd


class _State:
    pass


class _Request:
    def __init__(self, query_params=None):
        self.state = _State()
        self.headers = {}
        self.query_params = query_params or {}


def _dataset(resource, source="Table"):
    workspace, collection, name = resource.split(".")
    return sd.DatasetInfo(
        resource=resource, workspace=workspace, collection=collection, name=name, source=source
    )


def test_a_leading_underscore_in_the_collection_or_dataset_hides_it():
    assert is_hidden("public.security._cve_risk_signals")
    assert is_hidden("public._staging.anything")
    assert not is_hidden("public.security.cisa_kev")
    # Only a LEADING underscore; one inside the name is just a name.
    assert not is_hidden("public.security.cve_risk_signals")


def test_include_hidden_reads_the_query_option():
    assert include_hidden(_Request({"include_hidden": "true"}))
    assert include_hidden(_Request({"include_hidden": "1"}))
    assert not include_hidden(_Request({"include_hidden": "false"}))
    assert not include_hidden(_Request())
    # A request object without query parameters at all lists nothing hidden.
    assert not include_hidden(object())


def test_drop_hidden_keeps_everything_when_asked():
    datasets = [_dataset("public.security.cisa_kev"), _dataset("public.security._vendor_weaknesses")]
    assert [d.resource for d in drop_hidden(datasets, _Request())] == ["public.security.cisa_kev"]
    assert len(drop_hidden(datasets, _Request({"include_hidden": "true"}))) == 2


def _serve(monkeypatch, datasets, claims, query_params=None):
    monkeypatch.setattr(sd, "_get_firestore_client", lambda **kwargs: object())
    monkeypatch.setattr(sd, "_get_fieldnotes", lambda db, ids, identity, published, own: [])
    monkeypatch.setattr(sd, "_get_personal_datasets", lambda db, identity: [])
    monkeypatch.setattr(sd, "_get_workspace_datasets", lambda db, ids, **_kw: list(datasets))
    monkeypatch.setattr(sd, "_get_tasks", lambda db, ids, **_kw: [])
    monkeypatch.setattr(sd, "_starred_workspaces", lambda db, ids, identity: [])
    monkeypatch.setattr(sd, "_drop_unlistable_workspaces", lambda db, ids, **_kw: ids)
    monkeypatch.setattr(sd, "_resolve_pending_sort_orders", lambda db, datasets: None)
    monkeypatch.setattr("app.auth.anonymous.anonymous_policy_claim", lambda: [])
    request = _Request(query_params)
    request.state.claims = claims
    return sd.get_service_document(request, Response())


CLAIMS = {"identity": "tester", "policies": [{"pattern": "analytics.*", "role": "reader"}]}
DATASETS = [_dataset("analytics.sales.orders"), _dataset("analytics.sales._orders_rollup", "MaterializedView")]


def test_the_service_document_leaves_hidden_names_out(monkeypatch):
    names = {entry["name"] for entry in _serve(monkeypatch, DATASETS, CLAIMS)["value"]}
    assert "analytics.sales.orders" in names
    assert "analytics.sales._orders_rollup" not in names


def test_the_service_document_lists_hidden_names_when_asked(monkeypatch):
    document = _serve(monkeypatch, DATASETS, CLAIMS, {"include_hidden": "true"})
    names = {entry["name"] for entry in document["value"]}
    assert "analytics.sales._orders_rollup" in names


def test_the_opteryx_workspace_is_hidden_from_anyone_not_an_owner_there():
    assert is_hidden("opteryx.ops.findings")
    assert is_hidden("opteryx.information_schema.tables")
    assert not is_hidden("opteryx.ops.findings", frozenset({"opteryx"}))
    # To an owner it is an ordinary workspace: `_` names are still hidden.
    assert is_hidden("opteryx.ops._staging", frozenset({"opteryx"}))


def test_owning_the_opteryx_workspace_is_read_from_the_policies():
    from app.odata.hidden import owned_owner_only_workspaces

    owner = [{"pattern": "opteryx.*", "role": "owner"}]
    reader = [{"pattern": "opteryx.*", "role": "reader"}]
    assert owned_owner_only_workspaces(owner, "tester") == {"opteryx"}
    assert owned_owner_only_workspaces(reader, "tester") == frozenset()
    assert owned_owner_only_workspaces([], None) == frozenset()


OPTERYX_DATASETS = [_dataset("opteryx.ops.findings"), _dataset("analytics.sales.orders")]


def test_the_service_document_hides_opteryx_from_a_reader(monkeypatch):
    claims = {
        "identity": "tester",
        "policies": [
            {"pattern": "analytics.*", "role": "reader"},
            {"pattern": "opteryx.*", "role": "reader"},
        ],
    }
    names = {entry["name"] for entry in _serve(monkeypatch, OPTERYX_DATASETS, claims)["value"]}
    assert "analytics.sales.orders" in names
    assert not any(name.startswith("opteryx.") for name in names)
    asked = _serve(monkeypatch, OPTERYX_DATASETS, claims, {"include_hidden": "true"})
    assert "opteryx.ops.findings" in {entry["name"] for entry in asked["value"]}


def test_the_service_document_lists_opteryx_to_an_owner(monkeypatch):
    claims = {"identity": "tester", "policies": [{"pattern": "opteryx.*", "role": "owner"}]}
    names = {entry["name"] for entry in _serve(monkeypatch, OPTERYX_DATASETS, claims)["value"]}
    assert "opteryx.ops.findings" in names
