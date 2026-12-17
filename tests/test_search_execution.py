"""$search (OData v4.01 §11.2.5.6) over a dataset's embedding index.

The owner creates the index with `CREATE EMBEDDING INDEX <name> ON t (<text column>)`;
$search MATCHes the text column it describes (the engine reads the stored vectors and
embeds only the search text), ANDed with $filter, and without $orderby ranks the rows most
similar first. Plan tests run through execute_odata_query, offline, against a local-store
copy of $planets with an index made by a test embedder (the core static-hash kernel under
a non-core identity: an index cannot pin the core one); the handler tests stand in for the
one Firestore read that finds the column.
"""

import json
from types import SimpleNamespace

import pytest

from app.odata.expression_parser import ODataExpressionParser
from app.routes.v4 import interface
from app.routes.v4.interface import execute_odata_query

TABLE = "ws.planets"
SEARCH = ("name", "Mars")
OWNER = [{"pattern": "*", "role": "owner"}]
_TEST_IDENTITY = "test-hash:256"


def _install(name, identity):
    from draken.ops.kernels._kernel_registry import lookup_kernel
    from opteryx.types.vectors.embedding_capability import register_embedding_capability

    register_embedding_capability(
        name, 256, lookup_kernel("draken_embed")[0], identity,
        query_kernel_ptr=lookup_kernel("draken_embed_query")[0],
    )


@pytest.fixture(scope="module")
def indexed(tmp_path_factory):
    """ws.planets: $planets on the local store, with an embedding index on `name`.

    The index is created before any row is written, so every file carries vectors."""
    import opteryx
    from opteryx.connectors import register_workspace
    from opteryx.connectors.local_store_connector import LocalStoreConnector
    from opteryx.types.vectors.embedding_capability import CORE_EMBEDDING_IDENTITY

    _install("test", _TEST_IDENTITY)
    register_workspace("ws", LocalStoreConnector, store_root=str(tmp_path_factory.mktemp("search")))
    session = opteryx.session(user="alice", access_policies=OWNER)
    for sql in (
        "CREATE TABLE ws.planets (id BIGINT, name VARCHAR)",
        "CREATE EMBEDDING INDEX name_embedding ON ws.planets (name)",
        "INSERT INTO ws.planets (id, name) SELECT id, name FROM $planets",
    ):
        for _ in session.execute_to_morsels(sql):
            pass
    yield
    _install("static-hash", CORE_EMBEDDING_IDENTITY)


def _query(**kwargs):
    return execute_odata_query(table_name=TABLE, identity="alice", access_policies=OWNER, **kwargs)


def _rows(result):
    return json.loads(result["value_bytes"])


class TestParseSearch:
    def setup_method(self):
        self.parse = ODataExpressionParser().parse_search

    def test_words_and_phrases_join(self):
        assert self.parse('red "big bicycle" blue') == "red big bicycle blue"

    def test_phrase_escapes(self):
        assert self.parse(r'"say \"hi\" \\ there"') == 'say "hi" \\ there'

    @pytest.mark.parametrize(
        "text, refused",
        [
            ("red AND blue", "AND"),
            ("red OR blue", "OR"),
            ("NOT red", "NOT"),
            ("(red blue)", "("),
            ('"red', '"'),
        ],
    )
    def test_operators_are_refused(self, text, refused):
        with pytest.raises(ValueError, match=f"does not support `\\{refused}`" if refused == "(" else f"`{refused}`"):
            self.parse(text)


@pytest.mark.usefixtures("indexed")
class TestSearchPlan:
    def test_matches_and_ranks_most_similar_first(self):
        rows = _rows(_query(search=SEARCH))
        assert rows and rows[0]["name"] == "Mars"

    def test_select_leaves_out_the_ranked_column(self):
        rows = _rows(_query(search=SEARCH, select_cols="id"))
        assert rows[0] == {"id": 4}

    def test_orderby_replaces_the_ranking(self):
        ranked = _rows(_query(search=SEARCH))
        ordered = _rows(_query(search=SEARCH, orderby_expr="id desc"))
        assert [r["id"] for r in ordered] == sorted((r["id"] for r in ranked), reverse=True)

    def test_filter_is_anded(self):
        rows = _rows(_query(search=SEARCH, filter_expr="id ne 4"))
        assert all(r["name"] != "Mars" for r in rows)

    def test_count_counts_the_matches(self):
        result = _query(search=SEARCH, count_requested=True)
        assert result["total_count"] == result["row_count"]
        assert result["total_count"] < 9

    @pytest.mark.parametrize("threshold, matches", [(0.0, 5), (None, 1), (0.99, 0)])
    def test_threshold_sets_how_close_a_match_is(self, threshold, matches):
        result = _query(search=("name", "Mars planet"), match_threshold=threshold, count_requested=True)
        assert result["row_count"] == matches
        assert result["total_count"] == matches

    def test_a_ranked_page_is_matched_after_it_is_taken(self):
        """Ranked + $top: Order(COSINE_DISTANCE) -> Limit -> MATCH, so each row embeds once.

        All three before $select's Project: they read the embedding index, which no
        projection carries."""
        from opteryx.planner.logical_planner import LogicalPlanStepType

        from app.odata.odata_to_logical_plan import ODataLogicalPlanBuilder

        plan = ODataLogicalPlanBuilder(TABLE).build(search=SEARCH, top=3, select_cols="id")
        nid = next(n for n, s in plan.nodes(True) if s.node_type == LogicalPlanStepType.Exit)
        chain = []
        while plan.ingoing_edges(nid):
            nid = plan.ingoing_edges(nid)[0][0]
            chain.append(plan[nid])
        types = [s.node_type for s in chain]
        assert types[:4] == [
            LogicalPlanStepType.Project,
            LogicalPlanStepType.Filter,
            LogicalPlanStepType.Limit,
            LogicalPlanStepType.Order,
        ]
        assert chain[1].condition.value == "_MATCH_AGAINST"
        assert chain[3].order_by[0][0].value == "COSINE_DISTANCE" and chain[3].order_by[0][1]
        # NULLS LAST: a row with no text has no distance and must not fill the page MATCH then empties.
        assert chain[3].order_by[0][2] is False
        assert LogicalPlanStepType.Filter not in types[2:]

    @pytest.mark.parametrize("threshold", [0.0, 0.2, None, 0.99])
    @pytest.mark.parametrize("top, skip", [(1, None), (2, None), (2, 1), (3, 2), (9, None), (2, 7)])
    def test_every_page_is_that_page_of_the_matches(self, threshold, top, skip):
        """The same rows as MATCHing every row first (the old plan, as SQL): the matches
        are a prefix of the order."""
        import opteryx

        search = ("name", "Mars planet")
        session = opteryx.session(user="alice", access_policies=OWNER)
        if threshold is not None:
            for _ in session.execute_to_morsels(f"SET match_threshold = {threshold}"):
                pass
        reference = [
            value
            for morsel in session.execute_to_morsels(
                f"SELECT id FROM {TABLE} WHERE MATCH (name) AGAINST ('Mars planet') "
                "ORDER BY COSINE_SIMILARITY(name, 'Mars planet') DESC"
            )
            for value in morsel.column(b"id").to_pylist()
        ]
        page = _rows(_query(search=search, match_threshold=threshold, top=top, skip=skip))
        start = skip or 0
        assert [r["id"] for r in page] == reference[start:start + top]

    def test_apply_is_refused(self):
        with pytest.raises(ValueError, match=r"\$apply"):
            _query(search=SEARCH, apply_expr="aggregate($count as Count)")


class _Dataset:
    def __init__(self, data):
        self.data = data
        self.path = []

    def collection(self, name):
        self.path.append(name)
        return self

    document = collection

    def get(self):
        return SimpleNamespace(exists=self.data is not None, to_dict=lambda: self.data)


class TestSearchHandler:
    def _serve(self, monkeypatch, data):
        store = _Dataset(data)
        calls = []
        monkeypatch.setattr(interface, "_get_firestore_client", lambda **kw: store)
        monkeypatch.setattr(
            interface,
            "execute_odata_query",
            lambda **kw: calls.append(kw) or {
                "value_bytes": b"[]", "row_count": 0, "col_names": [], "total_count": None,
                "has_more_rows": False, "took_ms": 0, "committed_at": None, "snapshot_id": None,
            },
        )
        return store, calls

    def test_declared_column_is_searched(self, authenticated_client, monkeypatch):
        store, calls = self._serve(monkeypatch, {"properties": {"embedding_column": "body"}})
        response = authenticated_client.get('/api/v4/ws/coll/notes?$search=slow "on battery"')
        assert response.status_code == 200, response.text
        assert store.path == ["ws", "coll", "datasets", "notes"]
        assert calls[0]["search"] == ("body", "slow on battery")

    @pytest.mark.parametrize(
        "data", [None, {}, {"properties": {"other": "x"}}, {"properties": {"search_column": "body"}}]
    )
    def test_undeclared_column_is_refused(self, authenticated_client, monkeypatch, data):
        _, calls = self._serve(monkeypatch, data)
        response = authenticated_client.get("/api/v4/ws/coll/notes?$search=slow")
        assert response.status_code == 400
        assert "CREATE EMBEDDING INDEX" in response.json()["error"]["message"]
        assert calls == []

    def test_threshold_reaches_the_query(self, authenticated_client, monkeypatch):
        _, calls = self._serve(monkeypatch, {"properties": {"embedding_column": "body"}})
        response = authenticated_client.get("/api/v4/ws/coll/notes?$search=slow&match_threshold=0.2")
        assert response.status_code == 200, response.text
        assert calls[0]["match_threshold"] == 0.2

    @pytest.mark.parametrize(
        "query, message",
        [
            ("match_threshold=0.2", "there is no $search"),
            ("$search=slow&match_threshold=1.5", "from 0 to 1"),
            ("$search=slow&match_threshold=-0.1", "from 0 to 1"),
            ("$search=slow&match_threshold=nan", "from 0 to 1"),
            ("$search=slow&match_threshold=high", "from 0 to 1"),
            ("$search=slow&match_threshold=0.2&match_threshold=0.3", "Multiple parameters"),
        ],
    )
    def test_threshold_refusals(self, client, query, message):
        response = client.get(f"/api/v4/ws/coll/notes?{query}")
        assert response.status_code == 400
        assert message in response.json()["error"]["message"]

    def test_ranked_search_pages_without_orderby(self, authenticated_client, monkeypatch):
        _, calls = self._serve(monkeypatch, {"properties": {"embedding_column": "body"}})
        response = authenticated_client.get("/api/v4/ws/coll/notes?$search=slow&$top=3&$skip=3")
        assert response.status_code == 200, response.text
        assert calls[0]["skip"] == 3

    def test_syntax_is_refused_before_the_catalog(self, client):
        response = client.get("/api/v4/ws/coll/notes?$search=a OR b")
        assert response.status_code == 400
        assert "`OR`" in response.json()["error"]["message"]

    def test_blank_search_is_absent(self, authenticated_client, monkeypatch):
        _, calls = self._serve(monkeypatch, None)
        response = authenticated_client.get("/api/v4/ws/coll/notes?$search=%20&$top=1")
        assert response.status_code == 200
        assert calls[0]["search"] is None
