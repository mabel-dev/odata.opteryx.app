"""`json_value(column, '$.path')` -- one scalar out of a JSON document, as text.

An Opteryx extension: OData has no way to read inside a text column holding JSON.
The queries run over HTTP against a job's results, which is the row route's own
path through the real engine and needs no catalog.

The engine's `->>` fails a whole query on the first row that isn't JSON, and reads
`a.b` in its operand as two hops. Neither may show through here, so most tests run
over documents that include malformed ones, and keys that look like paths.
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from tests.test_job_results import JOB
from tests.test_job_results import _client
from tests.test_job_results import _completed
from tests.test_job_results import _publish
from tests.test_job_results import jobs  # noqa: F401 - a fixture
from tests.test_job_results import store  # noqa: F401 - a fixture

DOCUMENTS = [
    '{"node": "worker-1", "n": 10, "ok": true, "day": "2024-05-01", '
    '"hops": [{"ip": "10.0.0.1"}, {"ip": "10.0.0.2"}], "at": {"zone": "é"}}',
    '{"node": "worker-2", "n": 9, "ok": false, "hops": []}',
    '{"node": "worker-1", "n": 2.5}',
    '{"node": null, "n": "many"}',
    '{"other": "worker-1", "nested": {"node": "worker-1"}}',
    '["worker-1", 7]',
    '"worker-1"',
]
# Rows 7 to 10. A VARIANT column cannot hold the first three: they are null there.
NOT_DOCUMENTS = ['{"node": "worker-1"', "", '{"node": "worker-1"} tail', None]

COLUMNS = ("as_varchar", "as_nvarchar", "as_variant")


def _sql_text(value):
    return "NULL" if value is None else "'" + value.replace("'", "''") + "'"


@pytest.fixture
def ask(store, jobs):  # noqa: F811
    """GET a table of `documents` with OData options; every response is returned as it is."""

    def publish(documents, malformed=()):
        rows = [(d, d) for d in documents] + [(d, None) for d in malformed]
        values = ", ".join(f"({n}, {_sql_text(t)}, {_sql_text(v)})" for n, (t, v) in enumerate(rows))
        _publish(
            store["root"],
            JOB,
            sql=(
                "SELECT id, CAST(t AS VARCHAR) AS as_varchar, CAST(t AS NVARCHAR) AS as_nvarchar, "
                """('{"v":' || v || '}')->'v' AS as_variant """
                f"FROM (VALUES {values}) AS x(id, t, v)"
            ),
        )
        complete()

    def complete():
        jobs.docs[JOB] = _completed()

    def get(**options):
        return _client().get(
            f"/api/v4/job/{JOB}", params={f"${name}": value for name, value in options.items()}
        )

    get.publish = publish
    get.complete = complete
    return get


@pytest.fixture
def documents(ask):
    ask.publish(DOCUMENTS, NOT_DOCUMENTS)
    return ask


def _value(response):
    assert response.status_code == 200, response.text
    return response.json()["value"]


def _ids(ask, filter_expr):
    return [row["id"] for row in _value(ask(filter=filter_expr, select="id", orderby="id"))]


def _refusal(response):
    assert response.status_code == 400, response.text
    return response.json()["error"]["message"]


# --- $filter ----------------------------------------------------------------


@pytest.mark.parametrize("column", COLUMNS)
@pytest.mark.parametrize(
    "template,expected",
    [
        ("json_value({c}, '$.node') eq 'worker-1'", [0, 2]),
        ("json_value({c}, '$.nested.node') eq 'worker-1'", [4]),
        ("json_value({c}, '$.hops[1].ip') eq '10.0.0.2'", [0]),
        ("json_value({c}, '$[0]') eq 'worker-1'", [5]),
        ("json_value({c}, '$.at.zone') eq 'é'", [0]),
        # Neither a predicate nor its negation holds for a null
        ("json_value({c}, '$.node') ne 'worker-1'", [1]),
        ("not (json_value({c}, '$.node') eq 'worker-1')", [1]),
        # Missing key, JSON null, not an object, not JSON, null column: all null
        ("json_value({c}, '$.node') eq null", [3, 4, 5, 6, 7, 8, 9, 10]),
        ("json_value({c}, '$.node') ne null", [0, 1, 2]),
        # Other functions take the text it returns
        ("startswith(tolower(json_value({c}, '$.node')), 'work')", [0, 1, 2]),
        ("contains(json_value({c}, '$.node'), 'ker-2')", [1]),
        ("json_value({c}, '$.node') in ('worker-2', 'x')", [1]),
        # Numbers, booleans and dates are cast; what doesn't convert is null
        ("json_value({c}, '$.n') eq '10'", [0]),
        ("cast(json_value({c}, '$.n'), Edm.Int32) gt 9", [0]),
        ("cast(json_value({c}, '$.n'), Edm.Double) lt 9.5", [1, 2]),
        ("cast(json_value({c}, '$.ok'), Edm.Boolean) eq false", [1]),
        ("cast(json_value({c}, '$.day'), Edm.Date) ge 2024-01-01", [0]),
    ],
)
def test_filter(documents, column, template, expected):
    assert _ids(documents, template.format(c=column)) == expected


@pytest.mark.parametrize("column", COLUMNS)
def test_several_paths_of_one_column_survive_malformed_rows(documents, column):
    """The engine merges extractions from one column into a single step, which runs
    ahead of any guard written around each of them."""
    paths = [f"json_value({column}, '$.{key}')" for key in ("node", "hops[0].ip", "n")]

    assert _ids(documents, f"{paths[0]} eq 'worker-1' and {paths[1]} eq '10.0.0.1' and {paths[2]} eq '10'") == [0]
    assert _ids(documents, f"{paths[0]} eq 'worker-2' or {paths[1]} eq '10.0.0.1' or {paths[2]} eq '2.5'") == [0, 1, 2]


def test_count(documents):
    body = documents(filter="json_value(as_varchar, '$.node') eq 'worker-1'", count="true", top=0)
    assert body.status_code == 200, body.text
    assert body.json()["@odata.count"] == 2
    assert body.json()["value"] == []


def test_a_path_to_an_object_or_array_gives_its_json(documents):
    rows = _value(
        documents(compute="json_value(as_varchar, '$.hops') as hops", select="hops", orderby="id", top=2)
    )
    assert [json.loads(row["hops"]) for row in rows] == [[{"ip": "10.0.0.1"}, {"ip": "10.0.0.2"}], []]


# --- $compute and $apply ----------------------------------------------------


@pytest.mark.parametrize("column", COLUMNS)
def test_compute_then_filter_and_sort_on_the_alias(documents, column):
    rows = _value(
        documents(
            compute=(
                f"json_value({column}, '$.node') as node, "
                f"cast(json_value({column}, '$.n'), Edm.Double) as n"
            ),
            filter="n gt 1",
            select="id,node,n",
            orderby="node desc,n",
        )
    )
    assert rows == [
        {"id": 1, "node": "worker-2", "n": 9.0},
        {"id": 2, "node": "worker-1", "n": 2.5},
        {"id": 0, "node": "worker-1", "n": 10.0},
    ]


@pytest.mark.parametrize("column", COLUMNS)
def test_group_by_a_nested_value(documents, column):
    rows = _value(
        documents(
            apply=f"compute(json_value({column},'$.node') as x)/groupby((x),aggregate($count as n))",
            orderby="n desc",
        )
    )
    assert rows == [{"x": None, "n": 8}, {"x": "worker-1", "n": 2}, {"x": "worker-2", "n": 1}]


def test_filter_compute_and_group_in_one_pipeline(documents):
    rows = _value(
        documents(
            apply=(
                "filter(json_value(as_varchar,'$.node') ne null)"
                "/compute(json_value(as_varchar,'$.node') as node,"
                "cast(json_value(as_varchar,'$.n'),Edm.Double) as n)"
                "/groupby((node),aggregate(n with sum as total,n with max as top))"
            ),
            orderby="node",
        )
    )
    assert rows == [
        {"node": "worker-1", "total": 12.5, "top": 10.0},
        {"node": "worker-2", "total": 9.0, "top": 9.0},
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"orderby": "json_value(as_varchar, '$.node')"},
        {"apply": "groupby((json_value(as_varchar,'$.node')),aggregate($count as n))"},
    ],
)
def test_sorting_and_grouping_need_an_alias(documents, options):
    """$orderby and groupby take names, for every function: compute one first."""
    _refusal(documents(**options))


# --- keys are data ----------------------------------------------------------

AWKWARD_KEYS = [
    "commit-sha", "a.b", "sp ace", "$.a", "/a/b", "a/b", "~", "~1", "~0", "[0]", "a[0]", "", "0", "it's",
    'say "hi"', "back\\slash", "a)b", "(", "é", "日本", "a,b as c", "' OR 1=1 --", "'->>'a", "%", "\n",
]  # fmt: skip


def _path_for(key, quote):
    escaped = key.replace("\\", "\\\\").replace(quote, "\\" + quote)
    return f"$[{quote}{escaped}{quote}]".replace("'", "''")


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("key", AWKWARD_KEYS)
def test_a_quoted_key_reads_that_key_and_no_other(ask, key, quote):
    # The decoys are what a key would find if any part of it were read as syntax.
    decoys = {"a": {"b": "wrong"}, "b": "wrong", "commit": "wrong", "x": "wrong"}
    ask.publish(
        [json.dumps({**decoys, key: "right"}, ensure_ascii=False), json.dumps(decoys)], ["not json"]
    )
    call = f"json_value(as_varchar, '{_path_for(key, quote)}')"

    assert _ids(ask, f"{call} eq 'right'") == [0]
    assert _ids(ask, f"{call} eq null") == [1, 2]
    assert _value(ask(apply=f"filter({call} ne null)/compute({call} as x)/groupby((x))")) == [
        {"x": "right"}
    ]


@pytest.mark.parametrize("value", ["it's", "' or 1 eq 1 or '", "a)b", "%", "_"])
def test_a_compared_value_is_only_a_value(ask, value):
    ask.publish([json.dumps({"k": value}), json.dumps({"k": "other"})])
    quoted = value.replace("'", "''")
    assert _ids(ask, f"json_value(as_varchar, '$.k') eq '{quoted}'") == [0]


def test_a_very_deep_path(ask):
    ask.publish(['{"a": 1}'])
    assert _ids(ask, "json_value(as_varchar, '$" + ".a" * 2000 + "') eq null") == [0]


# --- refusals ---------------------------------------------------------------


@pytest.mark.parametrize(
    "path,problem",
    [
        ("node", "must start with `$`"),
        ("", "must start with `$`"),
        ("$", "must name a key or an array index"),
        ("$.", "cannot read `.` at character 2"),
        ("$..node", "cannot read `..node` at character 2"),
        ("$.commit-sha", "cannot read `-sha` at character 9"),
        ("$.a b", "cannot read ` b` at character 4"),
        ("$.0", "cannot read `.0` at character 2"),
        ("$.hops[-1]", "cannot read `[-1]` at character 7"),
        ("$.hops[01]", "cannot read `[01]` at character 7"),
        ("$.hops[*].ip", "cannot read `[*].ip` at character 7"),
        ("$.hops[0", "cannot read `[0` at character 7"),
        ("$[node]", "cannot read `[node]` at character 2"),
        ('$["node]', 'cannot read `["node]` at character 2'),
        ('$["a\\n"]', 'cannot read `["a\\n"]` at character 2'),
    ],
)
@pytest.mark.parametrize("option", ["filter", "compute", "apply"])
def test_a_bad_path_is_a_400_that_says_where(documents, path, problem, option):
    call = f"json_value(as_varchar, '{path}')"
    message = _refusal(
        documents(
            **{
                "filter": {"filter": f"{call} eq 'x'"},
                "compute": {"compute": f"{call} as x"},
                "apply": {"apply": f"compute({call} as x)/groupby((x))"},
            }[option]
        )
    )
    assert "json_value() path" in message
    assert problem in message


@pytest.mark.parametrize(
    "call,problem",
    [
        ("json_value(as_varchar)", "takes 2 arguments. 1 given"),
        ("json_value(as_varchar, '$.a', 'b')", "takes 2 arguments. 3 given"),
        ("json_value('{}', '$.a')", "must be a column name"),
        ("json_value(tolower(as_varchar), '$.a')", "must be a column name"),
        ("json_value(as_varchar, id)", "must be a quoted path"),
        ("json_value(as_varchar, 1)", "must be a quoted path"),
        ("json_value(id, '$.a')", "Expected JSON text"),
        ("json_value(nope, '$.a')", "nope"),
    ],
)
def test_bad_arguments_are_a_400(documents, call, problem):
    assert problem in _refusal(documents(filter=f"{call} eq 'x'"))


@pytest.mark.parametrize(
    "comparison,cast",
    [
        ("{} gt 10", "Edm.Int64"),
        ("10 lt {}", "Edm.Int64"),
        ("{} gt 1.5", "Edm.Double"),
        ("{} eq true", "Edm.Boolean"),
        ("{} ge 2024-01-01", "Edm.Date"),
        ("{} ge 2024-01-01T00:00:00Z", "Edm.DateTimeOffset"),
        ("{} in (1, 2)", "Edm.Int64"),
    ],
)
def test_an_uncast_comparison_says_what_cast_to_write(documents, comparison, cast):
    call = "json_value(as_varchar, '$[''n'']')"
    advice = f"cast({call}, {cast})"

    message = _refusal(documents(filter=comparison.format(call)))
    assert f"`{advice}`" in message
    assert "CASE" not in message

    # The advice, followed, is a query that runs.
    _ids(documents, comparison.format(advice))


def test_the_engines_limit_on_terms(documents):
    """17 json_value() terms joined by `or` run; one more is the engine's own refusal."""
    terms = [f"json_value(as_varchar, '$.k{i}') eq 'x'" for i in range(18)]
    assert _ids(documents, " or ".join(terms[:17])) == []
    assert "maximum is 16" in _refusal(documents(filter=" or ".join(terms)))


# --- VARIANT columns are read by plain keys -----------------------------------
#
# The engine answers `column->'a'->>'b'` from the columns Parquet shredded the path
# into. Any other shape has it render and parse every document.


def _plan_text(**options):
    from opteryx.expression import format_expression

    from app.odata.odata_to_logical_plan import ODataLogicalPlanBuilder

    plan = ODataLogicalPlanBuilder("a.b.c").build(variant_columns=("Doc",), **options)
    found = []
    for _, step in plan.nodes(True):
        for value in step.field_values().values():
            for item in value if isinstance(value, (list, tuple)) else (value,):
                if hasattr(item, "node_type"):
                    found.append(format_expression(item))
    return " ".join(found)


@pytest.mark.parametrize(
    "path,direct",
    [
        ("$.node", True),
        ("$.a.b", True),
        ("$.hops[1].ip", True),
        ('$["commit-sha"]', True),
        ("$.é", True),
        # `->` would read these as something other than the one key they are
        ('$["a.b"]', False),
        ('$["/a"]', False),
        ('$["-1"]', False),
        ('$["01"]', False),
        ('$[""]', False),
        ('$.a["b c"]', False),
    ],
)
def test_only_plain_keys_of_a_variant_are_read_directly(path, direct):
    assert ("IS JSON" not in _plan_text(filter_expr=f"json_value(doc, '{path}') eq 'x'").upper()) is direct


@pytest.mark.parametrize(
    "options",
    [
        {"filter_expr": "json_value(other, '$.a') eq 'x'"},
        # The alias hides the column, and is text
        {"compute_expr": "tolower(name) as doc", "filter_expr": "json_value(doc, '$.a') eq 'x'"},
        {"apply_expr": "groupby((k),aggregate(t with max as doc))/filter(json_value(doc,'$.a') eq 'x')"},
    ],
)
def test_a_column_not_known_to_be_variant_keeps_its_guard(options):
    assert "IS JSON" in _plan_text(**options).upper()


@pytest.mark.parametrize("wrap", ["cast({v}, Edm.Int32) gt 9", "tolower({v}) eq 'x'", "not ({v} in ('x', 'y'))"])
def test_a_variant_is_read_directly_inside_other_expressions(wrap):
    text = _plan_text(filter_expr=wrap.format(v="json_value(doc, '$.a')")).upper()
    assert "IS JSON" not in text and "->>" in text


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("key", [*AWKWARD_KEYS, "-1", "01"])
def test_a_quoted_key_of_a_variant_reads_that_key_and_no_other(ask, key, quote):
    decoys = {"a": {"b": "wrong"}, "b": "wrong", "commit": "wrong", "x": "wrong"}
    ask.publish([json.dumps({**decoys, key: "right"}, ensure_ascii=False), json.dumps(decoys), '["p", "q"]'])
    call = f"json_value(as_variant, '{_path_for(key, quote)}')"
    assert _ids(ask, f"{call} eq 'right'") == [0]
    assert _ids(ask, f"{call} in ('wrong', 'q')") == []


@pytest.mark.parametrize("column", ["as_varchar", "as_variant"])
def test_filter_and_count_agree(documents, column):
    body = documents(filter=f"json_value({column}, '$.node') eq 'worker-1'", count="true", select="id").json()
    assert body["@odata.count"] == len(body["value"]) == 2


@pytest.mark.parametrize("malformed", ["{not json", "", '{"node"'])
@pytest.mark.parametrize(
    "options,expected",
    [
        ({"filter": "json_value(doc, '$.node') eq 'a'", "select": "id"}, [{"id": 0}]),
        ({"filter": "json_value(doc, '$.node') eq null", "select": "id"}, [{"id": 1}]),
        (
            {"compute": "json_value(doc, '$.node') as node", "select": "id,node", "orderby": "id"},
            [{"id": 0, "node": "a"}, {"id": 1, "node": None}, {"id": 2, "node": "b"}],
        ),
        (
            {
                "apply": "compute(json_value(doc,'$.node') as node)/groupby((node),aggregate($count as n))",
                "orderby": "node",
            },
            [{"node": "a", "n": 1}, {"node": "b", "n": 1}, {"node": None, "n": 1}],
        ),
        ({"filter": "json_value(doc, '$.node') ne null", "count": "true", "top": "0"}, 2),
    ],
)
def test_a_variant_held_as_text_reads_malformed_rows_as_null(ask, store, malformed, options, expected):  # noqa: F811
    """How files written before the Parquet VARIANT type hold the column."""
    values = ", ".join(
        f"({n}, {_sql_text(v)})" for n, v in enumerate(['{"node": "a"}', malformed, '{"node": "b"}'])
    )
    _publish(
        store["root"],
        JOB,
        sql=f"SELECT id, CAST(d AS VARCHAR) AS doc FROM (VALUES {values}) AS x(id, d)",
        schema={"columns": [{"name": "id", "type": "INT64"}, {"name": "doc", "type": "VARIANT"}]},
    )
    ask.complete()
    response = ask(**options)
    if isinstance(expected, int):
        assert _value(response) == [] and response.json()["@odata.count"] == expected
    else:
        key = lambda row: repr(sorted(row.items(), key=repr))  # noqa: E731
        assert sorted(_value(response), key=key) == sorted(expected, key=key)
