"""A materialized view in an Iceberg-bound workspace reports as one.

Its document in `datasets` is the bound catalog's listing entry, marked
`external-catalog` and naming no type; the registration is in `external-tables`. The
service document, the service-wide `$metadata` and the per-dataset `$metadata` each decide
the label, so all three are pinned to the same store here.
"""

import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest
from fastapi import Response

from app.odata.external_views import external_materialized_views
from app.routes.v4 import interface
from app.routes.v4 import metadata as md
from app.routes.v4 import service_document as sd

EDM = "http://docs.oasis-open.org/odata/ns/edm"
SCHEMA = [{"id": 1, "name": "n", "type": "BIGINT"}]


def _listed(name):
    return {
        "workspace": "public",
        "collection": "ns",
        "name": name,
        "external-catalog": True,
        "schema": SCHEMA,
        "description": f"about {name}",
    }


MV = {"dataset-type": "materialized_view"}
# `src` has a registration only because a trigger hangs off it.
STORE = {
    "public/ns/datasets/src": _listed("src"),
    "public/ns/datasets/mv": _listed("mv"),
    "public/ns/external-tables/src": {"name": "src"},
    "public/ns/external-tables/mv": MV,
    "public/ns/external-tables/unlisted": MV,
    "public/$dropped/external-tables/gone": MV,
    "native/ns/datasets/t": {"workspace": "native", "collection": "ns", "name": "t"},
    "native/ns/external-tables/never_read": MV,
}


class Ref:
    def __init__(self, db, path):
        self.db, self.path, self.id = db, path, path.rsplit("/", 1)[-1]

    @property
    def parent(self):
        return Ref(self.db, self.path.rsplit("/", 1)[0])

    def collection(self, name):
        return Ref(self.db, f"{self.path}/{name}")

    document = collection

    def get(self):
        data = self.db.store.get(self.path)
        return SimpleNamespace(exists=data is not None, to_dict=lambda: data)

    def list_documents(self):
        depth = self.path.count("/") + 2
        ids = {"/".join(p.split("/")[:depth]) for p in self.db.store if p.startswith(self.path + "/")}
        return [Ref(self.db, p) for p in sorted(ids)]

    def where(self, filter):
        self.db.reads.append(self.path)
        return Query(self.db, lambda p: p.rsplit("/", 1)[0] == self.path, [filter])


class Query:
    def __init__(self, db, belongs, filters=()):
        self.db, self.belongs, self.filters = db, belongs, list(filters)

    def where(self, filter):
        return Query(self.db, self.belongs, [*self.filters, filter])

    def limit(self, _):
        return self

    def stream(self):
        return [
            SimpleNamespace(id=p.rsplit("/", 1)[-1], reference=Ref(self.db, p), to_dict=lambda d=d: d)
            for p, d in self.db.store.items()
            if self.belongs(p)
            and all(d.get(f.field_path.strip("`")) == f.value for f in self.filters)
        ]


class DB:
    def __init__(self, store):
        self.store, self.reads = store, []

    def collection(self, name):
        return Ref(self, name)

    def collection_group(self, name):
        return Query(self, lambda p: p.split("/")[-2] == name)

    def get_all(self, refs):
        return [SimpleNamespace(exists=True, reference=r, to_dict=dict) for r in refs]


def test_the_service_document_names_views_listed_or_not():
    listed = sd._get_workspace_datasets(DB(STORE), {"public", "native"})
    assert {d.resource: d.source for d in listed} == {
        "public.ns.src": "ExternalTable",
        "public.ns.mv": "MaterializedView",
        "public.ns.unlisted": "MaterializedView",
        "native.ns.t": "Table",
    }


def test_the_service_wide_metadata_names_a_listed_view_and_keeps_its_columns():
    listed = md._get_workspace_datasets(DB(STORE), {"public", "native"})
    assert {d.resource: d.source for d in listed} == {
        "public.ns.src": "ExternalTable",
        "public.ns.mv": "MaterializedView",
        "native.ns.t": "Table",
    }
    assert [c.name for c in md._facts_for(None, listed)["public.ns.mv"].columns] == ["n"]


def test_a_native_workspace_costs_no_extra_read():
    db = DB(STORE)
    sd._get_workspace_datasets(db, {"native"})
    assert db.reads == []


def test_a_failed_read_leaves_the_listing_standing():
    class Broken(DB):
        def collection(self, name):
            raise RuntimeError("firestore is unavailable")

    assert external_materialized_views(Broken(STORE), {"public"}) == set()


class Catalog:
    def __init__(self, *_, **__):
        self.workspace = "public"

    def get_materialized_view(self, identifier):
        assert identifier == "ns.mv"
        return {"sql": "SELECT 1", "source-tables": ["public.ns.src"]}

    def list_triggers(self, source):
        return [
            {
                "kind": "materialized_view_refresh",
                "target-view": "public.ns.mv",
                "runs-as": "sam",
            }
        ]


@pytest.mark.parametrize(("name", "source"), [("mv", "MaterializedView"), ("src", "ExternalTable")])
def test_the_dataset_document_carries_the_registration(monkeypatch, name, source):
    monkeypatch.setattr(interface, "_get_firestore_client", lambda database=None, **_: DB(STORE))
    monkeypatch.setattr(interface, "OpteryxCatalog", Catalog)
    request = SimpleNamespace(
        state=SimpleNamespace(
            claims={"identity": "u", "policies": [["anonymous-public", "reader", "public.*"]]}
        ),
        headers={},
    )
    result = interface.dataset_metadata(
        request, Response(), workstream="public", collection="ns", dataset=name
    )
    found = {
        e.get("Term"): e.get("String") or e.get("Int") or e.get("Bool")
        for e in ET.fromstring(result.body).iter(f"{{{EDM}}}Annotation")
    }
    assert found["Custom.SourceType"] == source
    assert found["Custom.Description"] == f"about {name}"
    if name == "mv":
        assert found["Custom.Definition"] == "SELECT 1"
        assert found["Custom.MaterializedView.Materialized"] == "true"
        assert found["Custom.MaterializedView.SourceTables"] == "public.ns.src"
        assert found["Custom.MaterializedView.RunsAs"] == "sam"
    else:
        assert not [term for term in found if term.startswith("Custom.MaterializedView")]
