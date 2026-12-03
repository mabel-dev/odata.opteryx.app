"""`Custom.Fieldnotes` on the service document.

Fieldnotes (formerly notebooks, mabel-dev/opteryx.app#573) are listed beside
`value`, never in it: they hold no rows and sit beside a workspace's
collections. Pinned here:

  RULE    `_fieldnotes_visible` is the one decision: anyone who can READ the
          workspace, however narrowly, as opteryx-access answers it.
  READ    `_get_fieldnotes` never reads a workspace the caller cannot see,
          fetches only the listing fields, and sorts its answer.
  EXTRA   Each entry carries its lineage (`reads`, fully qualified), whether
          the caller may edit it (whole-workspace WRITE) and whether they
          starred it (their own `$fieldnotes/starred/{principal}` only).
  SHAPE   Present for every caller, anonymous and empty included.
"""

from fastapi import Response

from app.auth.permissions import grants_from_policies
from app.routes.v4 import service_document as sd


# ---------------------------------------------------------------------------
# RULE
# ---------------------------------------------------------------------------


def test_demo_is_visible_to_everyone_including_no_identity():
    assert sd._fieldnotes_visible("demo", None, [])
    assert sd._fieldnotes_visible("demo", "alice", [])


def test_public_needs_a_signed_in_identity():
    assert not sd._fieldnotes_visible("public", None, [])
    assert sd._fieldnotes_visible("public", "alice", [])


def test_a_workspace_needs_a_grant():
    assert not sd._fieldnotes_visible("erp", "alice", [])


def test_a_grant_on_one_collection_is_enough():
    grants = grants_from_policies([{"pattern": "erp.sales.*", "role": "reader"}])
    assert sd._fieldnotes_visible("erp", "alice", grants)
    assert not sd._fieldnotes_visible("ledger", "alice", grants)


# ---------------------------------------------------------------------------
# READ -- against a fake Firestore that records what was asked of it
# ---------------------------------------------------------------------------


class _Doc:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return self._data


class _Snap:
    def __init__(self, data):
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return self._data


class _Items:
    def __init__(self, db, path, docs):
        self._db, self._path, self._docs = db, path, docs

    def document(self, doc_id):
        db, path = self._db, f"{self._path}/{doc_id}"

        class _Ref:
            def get(self):
                db.read.append(path)
                return _Snap(db.docs.get(path))

        return _Ref()

    def select(self, fields):
        self._db.selected.append((self._path, list(fields)))
        return self

    def stream(self):
        return iter(self._docs)


class _FakeFirestore:
    """`db.collection(ws).document(doc).collection(sub)` over a dict of paths."""

    def __init__(self, items, docs=None):
        self.items = items
        self.docs = docs or {}
        self.read = []
        self.selected = []

    def collection(self, workspace):
        db = self

        class _Workspace:
            def document(self, doc):
                class _Document:
                    def collection(self, sub):
                        path = f"{workspace}/{doc}/{sub}"
                        if sub == "items":
                            db.read.append(path)
                        return _Items(db, path, db.items.get(path, []))

                return _Document()

        return _Workspace()


def test_lists_visible_fieldnotes_sorted_with_titles():
    db = _FakeFirestore(
        {
            "demo/$fieldnotes/items": [
                _Doc("cve", {"title": "CVE lookup", "description": "One CVE."}),
                _Doc("arrivals", {}),
            ],
        }
    )

    listed = sd._get_fieldnotes(db, {"demo"}, None, [])

    assert [(n["name"], n["title"], n["description"]) for n in listed] == [
        ("arrivals", "arrivals", ""),
        ("cve", "CVE lookup", "One CVE."),
    ]


def test_never_reads_a_workspace_the_caller_cannot_see():
    db = _FakeFirestore({"erp/$fieldnotes/items": [_Doc("secret", {"title": "Secret"})]})

    assert sd._get_fieldnotes(db, {"erp", "public"}, "alice", []) == []
    assert db.read == ["public/$fieldnotes/items"]


def test_fetches_only_the_listing_fields_never_the_definition():
    db = _FakeFirestore({"public/$fieldnotes/items": [_Doc("a", {"title": "A"})]})

    sd._get_fieldnotes(db, {"public"}, "alice", [])

    assert db.selected == [("public/$fieldnotes/items", ["title", "description", "reads"])]


def test_reads_are_fully_qualified_and_missing_reads_are_none():
    db = _FakeFirestore(
        {"demo/$fieldnotes/items": [_Doc("cve", {"reads": ["security.epss", "security.cisa_kev"]}), _Doc("old", {})]}
    )

    listed = {n["name"]: n for n in sd._get_fieldnotes(db, {"demo"}, None, [])}

    assert listed["cve"]["reads"] == ["demo.security.epss", "demo.security.cisa_kev"]
    assert listed["old"]["reads"] == []


def test_can_edit_needs_write_over_the_whole_workspace():
    items = {"erp/$fieldnotes/items": [_Doc("q4", {})]}
    whole = grants_from_policies([{"pattern": "erp.*", "role": "writer"}])
    part = grants_from_policies([{"pattern": "erp.sales.*", "role": "writer"}])
    reader = grants_from_policies([{"pattern": "erp.*", "role": "reader"}])

    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", whole)[0]["can_edit"] is True
    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", part)[0]["can_edit"] is False
    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", reader)[0]["can_edit"] is False


def test_nobody_anonymous_edits_or_stars_demo():
    db = _FakeFirestore({"demo/$fieldnotes/items": [_Doc("cve", {})]})
    [note] = sd._get_fieldnotes(db, {"demo"}, None, [])
    assert note["can_edit"] is False and note["starred"] is False
    assert db.read == ["demo/$fieldnotes/items"]


def test_starred_reads_only_the_callers_own_list():
    db = _FakeFirestore(
        {"public/$fieldnotes/items": [_Doc("a", {}), _Doc("b", {})]},
        docs={
            "public/$fieldnotes/starred/alice@x.com": {"names": ["b", "gone"]},
            "public/$fieldnotes/starred/bob": {"names": ["a"]},
        },
    )

    listed = sd._get_fieldnotes(db, {"public"}, "Alice@X.com", [])

    assert {n["name"]: n["starred"] for n in listed} == {"a": False, "b": True}
    assert "public/$fieldnotes/starred/alice@x.com" in db.read
    assert not any(path.endswith("/bob") for path in db.read)


def test_a_workspace_with_no_fieldnotes_reads_no_star_list():
    db = _FakeFirestore({})
    assert sd._get_fieldnotes(db, {"public"}, "alice", []) == []
    assert db.read == ["public/$fieldnotes/items"]


# ---------------------------------------------------------------------------
# SHAPE
# ---------------------------------------------------------------------------


class _State:
    pass


class _Request:
    state = _State()
    headers: dict = {}


def _document(monkeypatch, claims, fieldnotes):
    seen = {}

    def fake_get_fieldnotes(db, ids, identity, grants):
        seen.update(ids=set(ids), identity=identity)
        return fieldnotes

    monkeypatch.setattr(sd, "_get_firestore_client", lambda **kwargs: object())
    monkeypatch.setattr(sd, "_get_personal_datasets", lambda db, identity: [])
    monkeypatch.setattr(sd, "_get_workspace_datasets", lambda db, ids, **_kw: [])
    monkeypatch.setattr(sd, "_get_tasks", lambda db, ids, **_kw: [])
    monkeypatch.setattr(sd, "_drop_unlistable_workspaces", lambda db, ids, **_kw: ids)
    monkeypatch.setattr(sd, "_starred_workspaces", lambda db, ids, identity: [])
    monkeypatch.setattr(sd, "_get_fieldnotes", fake_get_fieldnotes)
    req = _Request()
    req.state.claims = claims
    return sd.get_service_document(req, Response()), seen


def test_a_signed_in_document_carries_the_fieldnotes_beside_value(monkeypatch):
    note = {"workspace": "erp", "name": "q4", "title": "Q4", "description": ""}
    doc, seen = _document(
        monkeypatch,
        {"identity": "alice", "policies": [{"pattern": "erp.*", "role": "reader"}]},
        [note],
    )

    assert doc["Custom.Fieldnotes"] == [note]
    assert all(entry["kind"] == "EntitySet" for entry in doc["value"])
    assert seen["identity"] == "alice"
    assert {"erp", "public"} <= seen["ids"]


def test_an_anonymous_document_carries_them_too(monkeypatch):
    doc, seen = _document(monkeypatch, {"identity": None, "policies": []}, [])

    assert doc["Custom.Fieldnotes"] == []
    assert seen["identity"] is None
    assert "demo" in seen["ids"]


def test_fieldnotes_is_an_allowed_origin_and_the_retired_hosts_are_not():
    """opteryx.app#573: notebooks.opteryx.app and demo.opteryx.app only 301
    to fieldnotes.opteryx.app, so only it runs queries from a browser."""
    from app.middleware.cors import CORS_ORIGINS

    assert "https://fieldnotes.opteryx.app" in CORS_ORIGINS
    assert "https://notebooks.opteryx.app" not in CORS_ORIGINS
    assert "https://demo.opteryx.app" not in CORS_ORIGINS
