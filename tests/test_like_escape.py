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


@pytest.mark.parametrize("text", [".^$|?*+()[]{}_", "(_", "a.b_", "\\d_", "[_]"])
@pytest.mark.parametrize("column", ["s", "tolower(s)"])
def test_regex_characters_are_literal(dataset, column, text):
    assert _odata_rows(dataset, f"contains({column}, '{text}')") == []


def test_every_regex_character_still_matches():
    text = "a.^$|?*+()[]{}\\_%"
    filter_expr = f"name ne null and contains(tolower(concat(name, '{text}')), '{text}')"
    plan = build_logical_plan(
        table_name="$planets", filter_expr=filter_expr, select_cols=None, orderby_expr=None, top=None, skip=None
    )
    session = opteryx.session()
    results, _ = session.execute_logical_plan(plan, connection=session)
    assert sum(morsel.num_rows for morsel in results) == 9


FOLDS = {"tolower": str.lower, "toupper": str.upper}


@pytest.mark.parametrize("negated", [False, True], ids=["plain", "not"])
@pytest.mark.parametrize("text", ["a_b", "A_B", "_", "%", "xx", "XX", "b", "IT'S_", "100%"])
@pytest.mark.parametrize("function", MATCHES)
@pytest.mark.parametrize("fold", FOLDS)
def test_case_folded_column(dataset, fold, function, text, negated):
    """tolower/toupper around the column gives the rows Python's own fold does,
    including text in the case that can never match."""
    if dataset.endswith("nvarchar") and text != FOLDS[fold](text):
        pytest.skip("LOWER/UPPER refuse NVARCHAR, and this text needs the real function")
    quoted = text.replace("'", "''")
    filter_expr = f"{'not ' if negated else ''}{function}({fold}(s), '{quoted}')"
    expected = [
        n
        for n, value in enumerate(ROWS)
        if value is not None and MATCHES[function](FOLDS[fold](value), text) != negated
    ]
    assert _odata_rows(dataset, filter_expr) == expected


@pytest.fixture(scope="module")
def wide_dataset():
    """40 text columns; the last holds the row number's text, the rest a filler."""
    repo_root = Path(__file__).resolve().parent.parent
    previous_cwd = Path.cwd()
    os.chdir(repo_root)
    name = "_tmp_odata_wide_search"
    directory = repo_root / "testdata" / name
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    cells = ", ".join(f"CAST('filler' AS VARCHAR) AS c{i}" for i in range(39))
    sql = (
        f"SELECT n, {cells}, CAST(a AS VARCHAR) AS c39 "
        "FROM (VALUES ('CVE_1', 0), ('cve-2', 1), ('other', 2)) AS v(a, n)"
    )
    morsel = next(iter(opteryx.session().execute_to_morsels(sql)))
    morsel.materialize()
    (directory / "part-0.parquet").write_bytes(write_parquet(morsel))
    try:
        yield f"testdata.{name}"
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        os.chdir(previous_cwd)


@pytest.mark.parametrize("text, expected", [("cve", [0, 1]), ("cve_", [0]), ("nope", [])])
def test_search_over_many_columns(wide_dataset, text, expected):
    """Explore's search box ORs one `contains(tolower(col), text)` per text column.
    As function calls, the 18th was refused: "expression needs 17 lazy-evaluation
    guards, maximum is 16"."""
    search = " or ".join(f"contains(tolower(c{i}), '{text}')" for i in range(40))
    assert _odata_rows(wide_dataset, f"n ge 0 and ({search})") == expected


def test_search_over_many_columns_in_apply(wide_dataset):
    search = " or ".join(f"contains(tolower(c{i}), 'cve')" for i in range(40))
    plan = build_logical_plan(
        table_name=wide_dataset,
        filter_expr=None,
        select_cols=None,
        orderby_expr=None,
        top=None,
        skip=None,
        apply_expr=f"filter({search})/groupby((c39), aggregate($count as n))",
    )
    session = opteryx.session()
    results, _ = session.execute_logical_plan(plan, connection=session)
    groups = []
    for morsel in results:
        morsel.materialize()
        groups.extend(morsel.column(b"c39").to_pylist())
    assert sorted(groups) == ["CVE_1", "cve-2"]
