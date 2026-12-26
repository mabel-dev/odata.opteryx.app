"""`contains`, `startswith` and `endswith` match their text literally.

The engine's LIKE has no escape character. The service used to backslash-escape
`_`, `%` and `\\` into a LIKE pattern, so those filters silently returned the wrong
rows, and the old tests checked only that the backslash was there. These run the
query and compare the rows with Python's own string methods.
"""

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import opteryx
import pytest
from opteryx.connectors import DiskConnector
from opteryx.constants import ResultType
from rugo.parquet import write_parquet

from app.odata.odata_to_logical_plan import build_logical_plan

opteryx.register_workspace("testdata", DiskConnector)

ROWS = [
    "a_b", "axb", "a%b", "ab", "a\\b", "a\\_b", "a\\%b", "a\\\\b",
    "xx_yy", "é_b", "100%", "_lead", "trail_", "", "it's_x", None,
]  # fmt: skip

TEXTS = ["a_b", "_", "%", "\\", "a%b", "a\\b", "a\\_b", "é_", "it's_", "b", "a", ""]

MATCHES = {
    "contains": lambda value, text: text in value,
    "startswith": str.startswith,
    "endswith": str.endswith,
}


@pytest.fixture(scope="module", params=["VARCHAR", "NVARCHAR"])
def dataset(request):
    repo_root = Path(__file__).resolve().parent.parent
    previous_cwd = Path.cwd()
    os.chdir(repo_root)
    name = f"_tmp_odata_literal_text_{request.param.lower()}"
    directory = repo_root / "testdata" / name
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    tuples = ", ".join(
        "({}, {})".format("NULL" if s is None else "'" + s.replace("'", "''") + "'", n)
        for n, s in enumerate(ROWS)
    )
    sql = f"SELECT CAST(a AS {request.param}) AS s, n FROM (VALUES {tuples}) AS v(a, n)"
    morsel = next(iter(opteryx.session().execute_to_morsels(sql)))
    morsel.materialize()
    (directory / "part-0.parquet").write_bytes(write_parquet(morsel))
    try:
        yield f"testdata.{name}"
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        os.chdir(previous_cwd)


def _odata_rows(dataset_name, filter_expr):
    plan = build_logical_plan(
        table_name=dataset_name,
        filter_expr=filter_expr,
        select_cols=None,
        orderby_expr=None,
        top=None,
        skip=None,
    )
    session = opteryx.session()
    results, result_type = session.execute_logical_plan(plan, connection=session)
    assert result_type == ResultType.TABULAR
    values = []
    for morsel in results:
        morsel.materialize()
        values.extend(morsel.column(b"n").to_pylist())
    return sorted(values)


@pytest.mark.parametrize("negated", [False, True], ids=["plain", "not"])
@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("function", MATCHES)
def test_text_matches_literally(dataset, function, text, negated):
    quoted = text.replace("'", "''")
    filter_expr = f"{'not ' if negated else ''}{function}(s, '{quoted}')"
    # A NULL value satisfies neither the filter nor its negation.
    expected = [
        n
        for n, value in enumerate(ROWS)
        if value is not None and MATCHES[function](value, text) != negated
    ]
    assert _odata_rows(dataset, filter_expr) == expected


def test_function_wrapped_column(dataset):
    assert _odata_rows(dataset, "startswith(toupper(s), 'A_')") == [0]


def test_combined_filters(dataset):
    assert _odata_rows(dataset, "contains(s, 'a_b') or endswith(s, '%')") == [0, 10]
