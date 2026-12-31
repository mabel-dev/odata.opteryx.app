"""Both $metadata documents say which column has an embedding index.

opteryx-core's `CREATE EMBEDDING INDEX <name> ON <table> (<text column>)` makes
the index a hidden VECTOR column called `<name>`, stored with purpose
`{"type": "vector_index", "describes": "<text column>"}`. `SELECT *` leaves it
out, so no entity payload carries it: declaring it as a Property would describe
a field that never arrives. The contract (agreed with the architect,
2026-12-05):

- the index column is NOT declared, in either $metadata document;
- the TEXT column it describes carries `Custom.EmbeddingIndex` = the index name;
- beside it, `Custom.EmbeddingIndex.Model` = the `embedding_identity` table
  property, the embedder that made the vectors. It belongs to the index.
"""

import xml.etree.ElementTree as ET

import pytest
from fastapi import Response

from app.odata.edm_types import vector_index_describes
from app.routes.v4 import interface
from tests._opteryx_stubs import load_with_stubs

metadata = load_with_stubs("metadata_embedding_mod", "app", "routes", "v4", "metadata.py")

EDM = "{http://docs.oasis-open.org/odata/ns/edm}"
IDENTITY = "minilm-l6-v2:256:sha256:abc"
INDEX_PURPOSE = {"type": "vector_index", "describes": "body"}

STORED_COLUMNS = [
    {"name": "id", "type": "BIGINT"},
    {"name": "body", "type": "VARCHAR"},
    {"name": "title", "type": "VARCHAR"},
    {"name": "body_idx", "type": "VECTOR(384)", "purpose": INDEX_PURPOSE},
]


def _property_annotations(root, entity_type, prop):
    element = root.find(f".//{EDM}EntityType[@Name='{entity_type}']/{EDM}Property[@Name='{prop}']")
    assert element is not None, f"{prop} not declared"
    return {a.get("Term"): a.get("String") for a in element.findall(f"{EDM}Annotation")}


def _declared(root, entity_type):
    return [
        p.get("Name") for p in root.findall(f".//{EDM}EntityType[@Name='{entity_type}']/{EDM}Property")
    ]


# --- the purpose reader -------------------------------------------------------


def test_purpose_reader():
    assert vector_index_describes(INDEX_PURPOSE) == "body"
    assert vector_index_describes(None) is None
    assert vector_index_describes({"type": "something_else", "describes": "body"}) is None
    # An index column with a malformed purpose is still an index column -- it
    # is hidden -- it just cannot say what it describes.
    assert vector_index_describes({"type": "vector_index"}) == ""


# --- service-wide $metadata ---------------------------------------------------


def test_stored_columns_drop_the_index_and_mark_the_text_column():
    columns = metadata._columns_from_stored(STORED_COLUMNS)

    assert [c.name for c in columns] == ["id", "body", "title"]
    by_name = {c.name: c for c in columns}
    assert by_name["body"].embedding_index == "body_idx"
    assert by_name["title"].embedding_index == ""
    assert by_name["id"].embedding_index == ""


def test_stored_columns_without_an_index_are_unchanged():
    columns = metadata._columns_from_stored(STORED_COLUMNS[:3])
    assert [c.name for c in columns] == ["id", "body", "title"]
    assert all(c.embedding_index == "" for c in columns)


class _Request:
    class state:
        claims = {"identity": "tester", "policies": [{"pattern": "public.*", "role": "reader"}]}

    headers: dict = {}


def _service_document(monkeypatch, datasets, stored):
    monkeypatch.setattr(metadata, "_get_firestore_client", lambda **kwargs: object())
    monkeypatch.setattr(metadata, "_get_personal_datasets", lambda db, identity: datasets)
    monkeypatch.setattr(metadata, "_get_workspace_datasets", lambda db, ids: [])
    monkeypatch.setattr(
        metadata,
        "_facts_for",
        lambda db, ds: {
            d.resource: metadata._DatasetFacts(
                columns=metadata._columns_from_stored(stored), last_modified_ms=None
            )
            for d in ds
        },
    )
    return ET.fromstring(metadata.get_edmx_metadata(_Request()).body)


def test_service_metadata_annotates_the_indexed_column(monkeypatch):
    root = _service_document(
        monkeypatch,
        [
            metadata.DatasetInfo(
                "public.ns.notes", "public", "ns", "notes", embedding_identity=IDENTITY
            )
        ],
        STORED_COLUMNS,
    )

    assert _declared(root, "public_ns_notes") == ["id", "body", "title"]
    body = _property_annotations(root, "public_ns_notes", "body")
    assert body["Custom.EmbeddingIndex"] == "body_idx"
    assert body["Custom.EmbeddingIndex.Model"] == IDENTITY
    assert "Custom.EmbeddingIndex" not in _property_annotations(root, "public_ns_notes", "title")


def test_service_metadata_index_without_identity_names_no_model(monkeypatch):
    root = _service_document(
        monkeypatch,
        [metadata.DatasetInfo("public.ns.notes", "public", "ns", "notes")],
        STORED_COLUMNS,
    )
    body = _property_annotations(root, "public_ns_notes", "body")
    assert body["Custom.EmbeddingIndex"] == "body_idx"
    assert "Custom.EmbeddingIndex.Model" not in body


def test_listing_reads_the_identity_property():
    class _Parent:
        id = "ns"

    class _Ref:
        parent = type("Coll", (), {"parent": _Parent()})()
        path = "public/ns/datasets/notes"

    class Doc:
        id = "notes"
        reference = _Ref()

        def to_dict(self):
            return {
                "name": "notes",
                "workspace": "public",
                "namespace": "ns",
                "properties": {"embedding_column": "body", "embedding_identity": IDENTITY},
            }

    class Query:
        def where(self, **kwargs):
            return self

        def limit(self, n):
            return self

        def stream(self):
            return iter([Doc()])

    class Db:
        def collection_group(self, name):
            return Query() if name == "datasets" else _Empty()

    class _Empty(Query):
        def stream(self):
            return iter([])

    [listed] = metadata._get_workspace_datasets(Db(), {"public"})
    assert listed.embedding_identity == IDENTITY


# --- per-dataset $metadata ----------------------------------------------------


class _Field:
    def __init__(self, field_id, name, type_, purpose=None, nullable=True):
        self.id = field_id
        self.name = name
        self.type = type_
        self.nullable = nullable
        self.element_type = None
        self.purpose = purpose


class _Metadata:
    dataset_type = None
    current_schema_id = 7
    sort_orders = None
    author = None
    description = None
    describer = None

    def __init__(self, properties):
        self.properties = properties


class _Dataset:
    def __init__(self, columns, properties):
        self._columns = columns
        self.metadata = _Metadata(properties)

    def schema(self):
        return type("Schema", (), {"columns": self._columns})()

    def describe(self):
        return {}

    def snapshot(self):
        return None


class _Workspace:
    def __init__(self, dataset):
        self._dataset = dataset

    def load_dataset(self, identifier):
        return self._dataset

    def load_view(self, identifier):
        raise KeyError(identifier)

    def list_tags(self, identifier):
        return []


class _DummyState:
    claims = {"identity": "test-user", "policies": [["anonymous-public", "reader", "public.*"]]}


class _DummyRequest:
    state = _DummyState()
    headers: dict = {}


@pytest.fixture
def render(monkeypatch):
    def _render(columns, properties, external=None):
        workspace = _Workspace(_Dataset(columns, properties))
        monkeypatch.setattr(interface, "OpteryxCatalog", lambda *a, **kw: workspace)
        monkeypatch.setattr(interface, "_external_catalog_stub", lambda *a, **kw: external)
        result = interface.dataset_metadata(
            _DummyRequest(), Response(), workstream="public", collection="ns", dataset="notes_idx_test"
        )
        body = result.content if hasattr(result, "content") else result.body
        return ET.fromstring(body.decode())

    return _render


def _entity_type_name(root):
    return root.find(f".//{EDM}EntityType").get("Name")


def test_dataset_metadata_annotates_the_indexed_column(render):
    root = render(
        [
            _Field(1, "id", "BIGINT", nullable=False),
            _Field(2, "body", "VARCHAR"),
            _Field(3, "title", "VARCHAR"),
            _Field(4, "body_idx", "VECTOR(384)", purpose=INDEX_PURPOSE),
        ],
        {"embedding_column": "body", "embedding_identity": IDENTITY},
    )
    name = _entity_type_name(root)

    assert _declared(root, name) == ["id", "body", "title"]
    body = _property_annotations(root, name, "body")
    assert body["Custom.EmbeddingIndex"] == "body_idx"
    assert body["Custom.EmbeddingIndex.Model"] == IDENTITY
    assert "Custom.EmbeddingIndex" not in _property_annotations(root, name, "title")


def test_dataset_metadata_index_column_first_does_not_become_the_key(render):
    root = render(
        [
            _Field(4, "body_idx", "VECTOR(384)", purpose=INDEX_PURPOSE),
            _Field(1, "id", "BIGINT", nullable=False),
            _Field(2, "body", "VARCHAR"),
        ],
        {"embedding_identity": IDENTITY},
    )
    name = _entity_type_name(root)
    key = root.find(f".//{EDM}EntityType[@Name='{name}']/{EDM}Key/{EDM}PropertyRef")
    assert key.get("Name") == "id"


def test_dataset_metadata_without_an_index_has_no_index_terms(render):
    root = render(
        [_Field(1, "id", "BIGINT", nullable=False), _Field(2, "body", "VARCHAR")],
        {},
    )
    terms = {a.get("Term") for a in root.iter(f"{EDM}Annotation")}
    assert "Custom.EmbeddingIndex" not in terms
    assert "Custom.EmbeddingIndex.Model" not in terms


TEXT_INDEX = {"type": "text_index", "describes": "body"}


def test_stored_text_index_column_is_not_declared():
    """A text index column is hidden too, and is not an embedding index of its column."""
    words = {"name": "body_words", "type": "ARRAY<NVARCHAR>", "purpose": TEXT_INDEX}
    columns = metadata._columns_from_stored([*STORED_COLUMNS[:3], words])
    assert [c.name for c in columns] == ["id", "body", "title"]
    assert all(c.embedding_index == "" for c in columns)
    assert [c.text_index for c in columns] == ["", "body_words", ""]


def test_dataset_metadata_does_not_declare_a_text_index_column(render):
    root = render(
        [
            _Field(3, "body_words", "ARRAY<NVARCHAR>", purpose=TEXT_INDEX),
            _Field(1, "id", "BIGINT", nullable=False),
            _Field(2, "body", "VARCHAR"),
        ],
        {},
    )
    name = _entity_type_name(root)
    assert _declared(root, name) == ["id", "body"]
    assert _property_annotations(root, name, "body")["Custom.TextIndex"] == "body_words"
    assert "Custom.TextIndex" not in _property_annotations(root, name, "id")
    assert "Custom.EmbeddingIndex" not in {a.get("Term") for a in root.iter(f"{EDM}Annotation")}


def test_an_external_table_does_not_declare_a_text_index_column(render):
    external = {
        "schema": [
            {"id": 1, "name": "id", "type": "BIGINT"},
            {"id": 2, "name": "body_words", "type": "ARRAY<NVARCHAR>", "purpose": TEXT_INDEX},
        ]
    }
    root = render([], {}, external)
    assert _declared(root, _entity_type_name(root)) == ["id"]


def test_dataset_metadata_tolerates_a_catalog_without_purpose(render):
    """Older catalog wheels have no SchemaColumn.purpose: everything is declared."""

    class Legacy:
        def __init__(self, field_id, name, type_):
            self.id, self.name, self.type = field_id, name, type_
            self.nullable = True
            self.element_type = None

    root = render([Legacy(1, "id", "BIGINT"), Legacy(2, "body", "VARCHAR")], {})
    assert _declared(root, _entity_type_name(root)) == ["id", "body"]
