"""`Custom.Fieldnotes` on the service document.

Fieldnotes (formerly notebooks, mabel-dev/opteryx.app#573) are listed beside
`value`, never in it: they hold no rows and sit beside a workspace's
collections. Pinned here:

  RULE    `_fieldnote_visible` is the one decision, per fieldnote, and
          control.opteryx's for opening one: READ on the fieldnote itself
          (published, when issued to `anonymous`), or, signed in, the
          caller's OWN READ on every dataset it `reads` - never by data
          published to `anonymous`. No reads: the whole workspace.
  READ    `_get_fieldnotes` lists nothing the caller cannot see, fetches
          only the listing fields, and sorts its answer.
  EXTRA   Each entry carries its lineage (`reads`, fully qualified), whether
          the caller may edit it (whole-workspace WRITE).
  SHAPE   Present for every caller, anonymous and empty included.
"""

import pytest
from fastapi import Response

from app.auth.permissions import grants_from_policies
from app.routes.v4 import service_document as sd


# ---------------------------------------------------------------------------
# RULE
# ---------------------------------------------------------------------------


# What every token carries, and what the tokenless claim is: the policies
# issued to `anonymous` (app.auth.anonymous). `opteryx`'s, as they are live:
# the data behind two fieldnotes, and those two fieldnotes themselves.
PUBLISHED = grants_from_policies(
    [
        {"pattern": "opteryx.benchmarks.*", "role": "reader"},
        {"pattern": "opteryx.coverage.*", "role": "reader"},
        {"pattern": "opteryx.fieldnotes.benchmarks", "role": "reader"},
        {"pattern": "opteryx.fieldnotes.coverage", "role": "reader"},
    ]
)
DATA_ONLY = grants_from_policies([{"pattern": "opteryx.benchmarks.*", "role": "reader"}])
# The `anonymous` reader policy on all of `public`, as it is live.
PUBLIC_READER = grants_from_policies([{"pattern": "public.*", "role": "reader"}])


def visible(workspace, name, reads, identity, published=(), own=()):
    return sd._fieldnote_visible(workspace, name, reads, identity, list(published), list(own))


def test_a_published_fieldnote_is_visible_to_everyone():
    for identity in (None, "alice"):
        assert visible("opteryx", "benchmarks", ["benchmarks.telemetry"], identity, PUBLISHED)


def test_publishing_one_fieldnote_does_not_reach_the_others():
    """The bug: every account holds the published `opteryx.benchmarks` read,
    and every `opteryx` fieldnote was listed to every account through it."""
    for identity in (None, "alice"):
        assert not visible("opteryx", "storage", ["ops.storage_physical_daily_by_kind"], identity, PUBLISHED)


def test_publishing_data_does_not_publish_the_fieldnotes_over_it():
    for identity in (None, "alice"):
        assert not visible("opteryx", "benchmarks", ["benchmarks.telemetry"], identity, DATA_ONLY)


def test_own_grants_on_everything_it_reads_are_enough():
    own = grants_from_policies([{"pattern": "erp.sales.*", "role": "reader"}])
    assert visible("erp", "q4", ["sales.orders"], "alice", own=own)
    assert not visible("erp", "q4", ["sales.orders", "ledger.entries"], "alice", own=own)
    assert not visible("erp", "q4", ["ledger.entries"], "alice", own=own)
    assert not visible("ledger", "q4", ["sales.orders"], "alice", own=own)


def test_a_grant_on_the_fieldnote_itself_is_enough():
    own = grants_from_policies([{"pattern": "erp.fieldnotes.q4", "role": "reader"}])
    assert visible("erp", "q4", ["ledger.entries"], "alice", own=own)
    assert not visible("erp", "q5", ["ledger.entries"], "alice", own=own)


def test_demo_reaches_nobody():
    # `demo` was dropped; the name is reserved and nothing in it is readable.
    for reads in (["security.epss"], []):
        assert not visible("demo", "cve", reads, None)
        assert not visible("demo", "cve", reads, "alice")


def test_public_follows_the_anonymous_reader_policy_not_an_implicit_grant():
    """`public` is an ordinary workspace: its fieldnotes are visible through the
    `anonymous` reader policy on `public.*`, which every token carries, and not
    to a caller without it."""
    public_reader = grants_from_policies([{"pattern": "public.*", "role": "reader"}])
    for reads in (["security.epss"], []):
        for identity in (None, "alice"):
            assert visible("public", "users", reads, identity, public_reader)
            assert not visible("public", "users", reads, identity)


def test_no_reads_needs_the_whole_workspace():
    narrow = grants_from_policies([{"pattern": "opteryx.ops.*", "role": "reader"}])
    whole = grants_from_policies([{"pattern": "opteryx.*", "role": "reader"}])
    assert not visible("opteryx", "notes", [], "alice", DATA_ONLY, narrow)
    assert visible("opteryx", "notes", [], "alice", own=whole)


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
            "public/$fieldnotes/items": [
                _Doc("cve", {"title": "CVE lookup", "description": "One CVE."}),
                _Doc("arrivals", {}),
            ],
        }
    )

    listed = sd._get_fieldnotes(db, {"public"}, None, PUBLIC_READER, [])

    assert [(n["name"], n["title"], n["description"]) for n in listed] == [
        ("arrivals", "arrivals", ""),
        ("cve", "CVE lookup", "One CVE."),
    ]


def test_lists_nothing_the_caller_cannot_see():
    db = _FakeFirestore({"erp/$fieldnotes/items": [_Doc("secret", {"title": "Secret"})]})

    assert sd._get_fieldnotes(db, {"erp", "public"}, "alice", [], []) == []


def test_lists_only_the_published_fieldnotes_of_a_workspace():
    db = _FakeFirestore(
        {
            "opteryx/$fieldnotes/items": [
                _Doc("benchmarks", {"reads": ["benchmarks.telemetry"]}),
                _Doc("coverage", {"reads": ["coverage.native", "coverage.native_files"]}),
                _Doc("ops", {"reads": ["ops.findings"]}),
                _Doc("notes", {}),
            ]
        }
    )

    for identity in (None, "alice"):
        listed = sd._get_fieldnotes(db, {"opteryx"}, identity, PUBLISHED, [])
        assert [n["name"] for n in listed] == ["benchmarks", "coverage"]


def test_fetches_only_the_listing_fields_never_the_definition():
    db = _FakeFirestore({"public/$fieldnotes/items": [_Doc("a", {"title": "A"})]})

    sd._get_fieldnotes(db, {"public"}, "alice", [], [])

    assert db.selected == [("public/$fieldnotes/items", ["title", "description", "reads"])]


def test_reads_are_fully_qualified_and_missing_reads_are_none():
    db = _FakeFirestore(
        {"public/$fieldnotes/items": [_Doc("cve", {"reads": ["security.epss", "security.cisa_kev"]}), _Doc("old", {})]}
    )

    listed = {n["name"]: n for n in sd._get_fieldnotes(db, {"public"}, None, PUBLIC_READER, [])}

    assert listed["cve"]["reads"] == ["public.security.epss", "public.security.cisa_kev"]
    assert listed["old"]["reads"] == []


def test_can_edit_needs_write_over_the_whole_workspace():
    items = {"erp/$fieldnotes/items": [_Doc("q4", {"reads": ["sales.orders"]})]}
    whole = grants_from_policies([{"pattern": "erp.*", "role": "writer"}])
    part = grants_from_policies([{"pattern": "erp.sales.*", "role": "writer"}])
    reader = grants_from_policies([{"pattern": "erp.*", "role": "reader"}])

    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", [], whole)[0]["can_edit"] is True
    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", [], part)[0]["can_edit"] is False
    assert sd._get_fieldnotes(_FakeFirestore(items), {"erp"}, "alice", [], reader)[0]["can_edit"] is False


def test_nobody_anonymous_edits_public():
    db = _FakeFirestore({"public/$fieldnotes/items": [_Doc("cve", {})]})
    [note] = sd._get_fieldnotes(db, {"public"}, None, PUBLIC_READER, [])
    assert note["can_edit"] is False and "starred" not in note
    assert db.read == ["public/$fieldnotes/items"]


def test_a_workspace_with_no_fieldnotes_reads_only_its_items():
    db = _FakeFirestore({})
    assert sd._get_fieldnotes(db, {"public"}, "alice", [], []) == []
    assert db.read == ["public/$fieldnotes/items"]


# ---------------------------------------------------------------------------
# SHAPE
# ---------------------------------------------------------------------------


PUBLISHED_CLAIM = [
    {"pattern": "public.*", "role": "reader"},
    {"pattern": "opteryx.fieldnotes.benchmarks", "role": "reader"},
]


class _State:
    pass


class _Request:
    state = _State()
    headers: dict = {}


def _document(monkeypatch, claims, fieldnotes):
    seen = {}

    def fake_get_fieldnotes(db, ids, identity, published, own):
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
        {
            "identity": "alice",
            "policies": [
                {"pattern": "public.*", "role": "reader"},
                {"pattern": "erp.*", "role": "reader"},
            ],
        },
        [note],
    )

    assert doc["Custom.Fieldnotes"] == [note]
    assert all(entry["kind"] == "EntitySet" for entry in doc["value"])
    assert seen["identity"] == "alice"
    assert {"erp", "public"} <= seen["ids"]


def test_an_anonymous_document_carries_them_too(monkeypatch):
    doc, seen = _document(
        monkeypatch, {"identity": None, "policies": [{"pattern": "public.*", "role": "reader"}]}, []
    )

    assert doc["Custom.Fieldnotes"] == []
    assert seen["identity"] is None
    assert seen["ids"] == {"public"}


OPTERYX_NOTE = {"workspace": "opteryx", "name": "benchmarks", "title": "B", "description": ""}
PUBLIC_NOTE = {"workspace": "public", "name": "cve", "title": "CVE", "description": ""}


@pytest.mark.parametrize("identity", [None, "newcomer"])
def test_published_opteryx_fieldnotes_are_not_listed_to_a_non_owner(monkeypatch, identity):
    """`opteryx` is hidden in full from non-owners (app.odata.hidden); its
    published fieldnotes must not bring the workspace back into the tree."""
    doc, _ = _document(
        monkeypatch, {"identity": identity, "policies": PUBLISHED_CLAIM}, [OPTERYX_NOTE, PUBLIC_NOTE]
    )
    assert doc["Custom.Fieldnotes"] == [PUBLIC_NOTE]


def test_opteryx_fieldnotes_are_listed_to_an_owner_and_when_hidden_names_are_asked_for(monkeypatch):
    owner = [{"pattern": "opteryx.*", "role": "owner"}]
    doc, _ = _document(monkeypatch, {"identity": "alice", "policies": owner}, [OPTERYX_NOTE])
    assert doc["Custom.Fieldnotes"] == [OPTERYX_NOTE]

    monkeypatch.setattr(_Request, "query_params", {"include_hidden": "true"}, raising=False)
    doc, _ = _document(
        monkeypatch, {"identity": "newcomer", "policies": PUBLISHED_CLAIM}, [OPTERYX_NOTE]
    )
    assert doc["Custom.Fieldnotes"] == [OPTERYX_NOTE]


def test_fieldnotes_is_an_allowed_origin_and_the_retired_hosts_are_not():
    """opteryx.app#573: notebooks.opteryx.app and demo.opteryx.app only 301
    to fieldnotes.opteryx.app, so only it runs queries from a browser."""
    from app.middleware.cors import CORS_ORIGINS

    assert "https://fieldnotes.opteryx.app" in CORS_ORIGINS
    assert "https://notebooks.opteryx.app" not in CORS_ORIGINS
    assert "https://demo.opteryx.app" not in CORS_ORIGINS
