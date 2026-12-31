"""$metadata states, per entity set, whether $search works on it.

An absent SearchRestrictions means "searchable" to a client, so every set says
so either way: searchable only where the owner declared a search column.
"""

import xml.etree.ElementTree as ET

from tests._opteryx_stubs import load_with_stubs

metadata = load_with_stubs("metadata_mod", "app", "routes", "v4", "metadata.py")

EDM = "{http://docs.oasis-open.org/odata/ns/edm}"
EDMX = "{http://docs.oasis-open.org/odata/ns/edmx}"


class _Request:
    class state:
        claims = {"identity": "tester", "policies": [{"pattern": "public.*", "role": "reader"}]}

    headers: dict = {}


def _document(monkeypatch, datasets, columns=(("id", "Edm.Int64", {}),)):
    monkeypatch.setattr(metadata, "_get_firestore_client", lambda **kwargs: object())
    monkeypatch.setattr(metadata, "_get_personal_datasets", lambda db, identity: datasets)
    monkeypatch.setattr(metadata, "_get_workspace_datasets", lambda db, ids: [])
    monkeypatch.setattr(
        metadata,
        "_facts_for",
        lambda db, ds: {
            d.resource: metadata._DatasetFacts(columns=list(columns), last_modified_ms=None)
            for d in ds
        },
    )
    return ET.fromstring(metadata.get_edmx_metadata(_Request()).body)


def _restrictions(root, name):
    entity_set = root.find(f".//{EDM}EntitySet[@Name='{name}']")
    record = entity_set.find(f"{EDM}Annotation[@Term='Capabilities.SearchRestrictions']/{EDM}Record")
    return {p.get("Property"): p.get("Bool") or p.get("EnumMember") for p in record}


def test_search_restrictions_follow_the_declared_column(monkeypatch):
    root = _document(
        monkeypatch,
        [
            metadata.DatasetInfo("public.ns.notes", "public", "ns", "notes", search_column="body"),
            metadata.DatasetInfo("public.ns.plain", "public", "ns", "plain"),
        ],
    )

    include = root.find(f"{EDMX}Reference/{EDMX}Include")
    assert include.get("Namespace") == "Org.OData.Capabilities.V1"
    assert include.get("Alias") == "Capabilities"

    notes = _restrictions(root, "public_ns_notes")
    assert notes["Searchable"] == "true"
    assert notes["UnsupportedExpressions"].split() == [
        f"Capabilities.SearchExpressions/{flag}" for flag in ("AND", "OR", "NOT", "group")
    ]
    assert _restrictions(root, "public_ns_plain") == {"Searchable": "false"}


def test_a_text_index_makes_a_set_searchable(monkeypatch):
    body = metadata.EdmProperty("body", "Edm.String", {}, text_index="body_words")
    root = _document(
        monkeypatch, [metadata.DatasetInfo("public.ns.chat", "public", "ns", "chat")], [body]
    )
    assert _restrictions(root, "public_ns_chat")["Searchable"] == "true"
