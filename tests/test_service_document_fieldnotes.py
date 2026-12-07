"""`Custom.Fieldnotes` on the service document.

Fieldnotes (formerly notebooks, mabel-dev/opteryx.app#573) are listed beside
`value`, never in it: they hold no rows and sit beside a workspace's
collections. Pinned here:

  RULE    `_fieldnote_visible` is the one decision, per fieldnote: the caller
          may READ every dataset it `reads`, as opteryx-access answers it;
          one that records no reads needs READ over the whole workspace.
  READ    `_get_fieldnotes` lists nothing the caller cannot see, fetches
          only the listing fields, and sorts its answer.
  EXTRA   Each entry carries its lineage (`reads`, fully qualified), whether
          the caller may edit it (whole-workspace WRITE).
  SHAPE   Present for every caller, anonymous and empty included.
"""

from fastapi import Response

from app.auth.permissions import grants_from_policies
from app.routes.v4 import service_document as sd


# ---------------------------------------------------------------------------
# RULE
# ---------------------------------------------------------------------------


# What every token carries, and what the tokenless claim is: the policies
# published to `anonymous` (app.auth.anonymous).
PUBLISHED = grants_from_policies(
    [
        {"pattern": "opteryx.benchmarks.*", "role": "reader"},
        {"pattern": "opteryx.coverage.*", "role": "reader"},
    ]
)


def test_a_fieldnote_over_published_data_is_visible_to_everyone():
    reads = ["benchmarks.summary", "coverage.native"]
    assert sd._fieldnote_visible("opteryx", reads, None, PUBLISHED)
    assert sd._fieldnote_visible("opteryx", reads, "alice", PUBLISHED)


def test_the_published_grant_does_not_reach_the_rest_of_the_workspace():
    """The bug: a reader of `opteryx.benchmarks` was listed every `opteryx`
    fieldnote, because visibility was decided per workspace."""
    assert not sd._fieldnote_visible("opteryx", ["ops.findings"], "alice", PUBLISHED)
    assert not sd._fieldnote_visible("opteryx", ["ops.findings"], None, PUBLISHED)


def test_every_read_must_be_readable_not_just_one():
    reads = ["benchmarks.summary", "ops.findings"]
    assert not sd._fieldnote_visible("opteryx", reads, "alice", PUBLISHED)


def test_a_grant_on_what_it_reads_is_enough():
    grants = grants_from_policies([{"pattern": "erp.sales.*", "role": "reader"}])
    assert sd._fieldnote_visible("erp", ["sales.orders"], "alice", grants)
    assert not sd._fieldnote_visible("erp", ["ledger.entries"], "alice", grants)
    assert not sd._fieldnote_visible("ledger", ["sales.orders"], "alice", grants)


def test_demo_and_public_follow_their_implicit_grants():
    assert sd._fieldnote_visible("demo", ["security.epss"], None, [])
    assert sd._fieldnote_visible("demo", ["security.epss"], "alice", [])
    assert not sd._fieldnote_visible("public", ["demo.users"], None, [])
    assert sd._fieldnote_visible("public", ["demo.users"], "alice", [])


def test_no_reads_needs_the_whole_workspace():
    assert sd._fieldnote_visible("demo", [], None, [])
    assert not sd._fieldnote_visible("opteryx", [], "alice", PUBLISHED)
    assert not sd._fieldnote_visible("opteryx", [], None, PUBLISHED)
    whole = grants_from_policies([{"pattern": "opteryx.*", "role": "reader"}])
    assert sd._fieldnote_visible("opteryx", [], "alice", whole)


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


def test_lists_nothing_the_caller_cannot_see():
    db = _FakeFirestore({"erp/$fieldnotes/items": [_Doc("secret", {"title": "Secret"})]})

    assert sd._get_fieldnotes(db, {"erp", "public"}, "alice", []) == []


def test_lists_only_the_published_fieldnotes_of_a_workspace():
    db = _FakeFirestore(
        {
            "opteryx/$fieldnotes/items": [
                _Doc("bench", {"reads": ["benchmarks.summary"]}),
                _Doc("cover", {"reads": ["coverage.native", "coverage.native_files"]}),
                _Doc("ops", {"reads": ["ops.findings"]}),
                _Doc("notes", {}),
            ]
        }
    )

    for identity in (None, "alice"):
        listed = sd._get_fieldnotes(db, {"opteryx"}, identity, PUBLISHED)
        assert [n["name"] for n in listed] == ["bench", "cover"]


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
    items = {"erp/$fieldnotes/items": [_Doc("q4", {"reads": ["sales.orders"]})]}
    whole = grants_from_policies([{"pattern": "erp.*", "role": "writer"}])
    part = grants_from_policies([{"pattern": "erp.sales.*", "role": "writer"}])
    reader = grants_from_policies([{"pattern": "erp.*", "role": "reader"}])

    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", whole)[0]["can_edit"] is True
    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", part)[0]["can_edit"] is False
    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", reader)[0]["can_edit"] is False


def test_nobody_anonymous_edits_demo():
    db = _FakeFirestore({"demo/$fieldnotes/items": [_Doc("cve", {})]})
    [note] = sd._get_fieldnotes(db, {"demo"}, None, [])
    assert note["can_edit"] is False and "starred" not in note
    assert db.read == ["demo/$fieldnotes/items"]


def test_a_workspace_with_no_fieldnotes_reads_only_its_items():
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
