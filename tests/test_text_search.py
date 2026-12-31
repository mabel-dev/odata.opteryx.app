"""$search over a dataset's text indexes: any of the words, ranked by BM25.

As in test_search_execution.py, queries run offline through execute_odata_query against a
local-store table, and the handler tests stand in for the Firestore reads.
"""

import json
from types import SimpleNamespace

import pytest

from app.odata.odata_to_logical_plan import TextSearch
from app.routes.v4 import interface
from app.routes.v4.interface import execute_odata_query

TABLE = "ws.chat"
OWNER = [{"pattern": "*", "role": "owner"}]
BODY = TextSearch(("body",), "deploy worker")
BOTH = TextSearch(("title", "body"), "deploy worker")


@pytest.fixture(scope="module")
def chat(tmp_path_factory):
    import opteryx
    from opteryx.connectors import register_workspace
    from opteryx.connectors.local_store_connector import LocalStoreConnector

    register_workspace("ws", LocalStoreConnector, store_root=str(tmp_path_factory.mktemp("text")))
    session = opteryx.session(user="alice", access_policies=OWNER)
    for sql in (
        "CREATE TABLE ws.chat (id BIGINT, title VARCHAR, body VARCHAR)",
        "CREATE TEXT INDEX body_words ON ws.chat (body)",
        "CREATE TEXT INDEX title_words ON ws.chat (title)",
        "INSERT INTO ws.chat VALUES "
        "(1, 'deploy', 'we deployed the worker and the deploy failed'), "
        "(2, 'lunch', 'sandwiches and nothing else at all today'), "
        "(3, NULL, 'deploy deploy deploy'), "
        "(4, 'worker', 'the worker is slow'), "
        "(5, 'worker', NULL), "
        "(6, 'other', 'a long text about many things and one deploy among the other words here')",
    ):
        for _ in session.execute_to_morsels(sql):
            pass


def _query(**kwargs):
    return execute_odata_query(table_name=TABLE, identity="alice", access_policies=OWNER, **kwargs)


def _rows(**kwargs):
    return json.loads(_query(**kwargs)["value_bytes"])


def _ids(**kwargs):
    return [row["id"] for row in _rows(select_cols="id", **kwargs)]


@pytest.mark.usefixtures("chat")
class TestTextSearch:
    def test_rows_are_ranked_as_bm25_ranks_them(self):
        import opteryx

        session = opteryx.session(user="alice", access_policies=OWNER)
        reference = [
            value
            for morsel in session.execute_to_morsels(
                f"SELECT id, BM25(body, 'deploy worker') AS s FROM {TABLE} "
                "WHERE MATCH (body) AGAINST ('deploy worker') ORDER BY s DESC"
            )
            for value in morsel.column(b"id").to_pylist()
        ]
        assert reference[0] == 1 and sorted(reference) == [1, 3, 4, 6]
        assert _ids(search=BODY) == reference
        assert _ids(search=BODY, top=2, skip=1) == reference[1:3]

    def test_every_indexed_column_is_searched(self):
        """5 matches by its title alone: its NULL body must not lose that score."""
        found = _ids(search=BOTH)
        assert found[0] == 1 and sorted(found) == [1, 3, 4, 5, 6]
        assert found.index(5) < found.index(6)

    def test_the_index_columns_are_not_returned(self):
        assert list(_rows(search=BODY)[0]) == ["id", "title", "body"]

    def test_filter_and_count(self):
        result = _query(search=BODY, filter_expr="id ne 3", top=1, count_requested=True)
        assert (result["row_count"], result["total_count"], result["has_more_rows"]) == (1, 3, True)
        assert _query(search=BODY, top=0, count_requested=True)["total_count"] == 4

    def test_orderby_replaces_the_ranking(self):
        assert _ids(search=BODY, orderby_expr="id desc") == [6, 4, 3, 1]

    @pytest.mark.parametrize("search", [BODY, BOTH])
    def test_compute(self, search):
        """The score is worked out beside the computed columns, and is not returned."""
        rows = _rows(search=search, compute_expr="id mul 2 as twice")
        assert list(rows[0]) == ["id", "title", "body", "twice"]
        assert [row["id"] for row in rows] == _ids(search=search)
        filtered = _rows(
            search=search, compute_expr="id mul 2 as twice", filter_expr="twice gt 2",
            select_cols="twice", top=1,
        )
        assert filtered == [{"twice": 8}]

    def test_compute_over_a_columns_name_is_refused(self):
        """The columns could not be told apart, and the score would be returned with them."""
        with pytest.raises(ValueError, match="Use another name"):
            _rows(search=BODY, compute_expr="id mul 2 as title")

    @pytest.mark.parametrize("text", ["absent", "!!"])
    def test_nothing_found(self, text):
        assert _ids(search=TextSearch(("body",), text)) == []

    def test_a_readers_row_filter_applies(self):
        assert 3 not in _ids(search=BODY, visibility_filters={TABLE: [("id", "NotEq", 3)]})

    def test_apply_is_refused(self):
        with pytest.raises(ValueError, match=r"\$apply"):
            _query(search=BODY, apply_expr="aggregate($count as Count)")


class _Store:
    """The dataset's document, and the one its `current-schema-id` names."""

    def __init__(self, documents, path=()):
        self.documents, self.path = documents, path

    def collection(self, name):
        return _Store(self.documents, (*self.path, name))

    document = collection

    def get(self):
        data = self.documents.get("/".join(self.path))
        return SimpleNamespace(exists=data is not None, to_dict=lambda: data)


def _column(name, purpose=None):
    return {"name": name, "type": "VARCHAR", "purpose": purpose}


TEXT_INDEX = _column("body_words", {"type": "text_index", "describes": "body"})
EMBEDDING = {"embedding_column": "title"}


class TestHandler:
    def _serve(self, monkeypatch, properties, *columns):
        store = _Store({
            "ws/coll/datasets/chat": {"current-schema-id": "s2", "properties": properties},
            "ws/coll/datasets/chat/schemas/s1": {"columns": [TEXT_INDEX]},
            "ws/coll/datasets/chat/schemas/s2": {"columns": list(columns)},
        })
        calls = []
        monkeypatch.setattr(interface, "_get_firestore_client", lambda **kw: store)
        monkeypatch.setattr(
            interface,
            "execute_odata_query",
            lambda **kw: calls.append(kw) or {
                "value_bytes": b"[]", "row_count": 0, "col_names": [], "total_count": 0,
                "has_more_rows": False, "took_ms": 0, "committed_at": None, "snapshot_id": None,
            },
        )
        return calls

    @pytest.mark.parametrize("properties", [None, EMBEDDING])
    @pytest.mark.parametrize("path", ["chat", "chat/$count"])
    def test_a_text_index_is_searched_first(self, authenticated_client, monkeypatch, properties, path):
        calls = self._serve(monkeypatch, properties, _column("title"), _column("body"), TEXT_INDEX)
        response = authenticated_client.get(f"/api/v4/ws/coll/{path}?$search=deploy failed")
        assert response.status_code == 200, response.text
        assert calls[0]["search"] == TextSearch(("body",), "deploy failed")

    def test_without_one_the_embedding_index_is(self, authenticated_client, monkeypatch):
        calls = self._serve(monkeypatch, EMBEDDING, _column("title"), _column("body"))
        response = authenticated_client.get("/api/v4/ws/coll/chat?$search=deploy")
        assert response.status_code == 200, response.text
        assert calls[0]["search"] == ("title", "deploy")

    def test_a_dropped_index_is_not_searched(self, authenticated_client, monkeypatch):
        self._serve(monkeypatch, None, _column("body"))
        response = authenticated_client.get("/api/v4/ws/coll/chat?$search=deploy")
        assert response.status_code == 400

    @pytest.mark.parametrize("path", ["chat", "chat/$count"])
    def test_a_threshold_is_refused(self, authenticated_client, monkeypatch, path):
        calls = self._serve(monkeypatch, None, _column("body"), TEXT_INDEX)
        response = authenticated_client.get(f"/api/v4/ws/coll/{path}?$search=deploy&match_threshold=0.2")
        assert response.status_code == 400
        assert "match_threshold" in response.json()["error"]["message"]
        assert calls == []
