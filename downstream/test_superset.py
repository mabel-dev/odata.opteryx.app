"""The SQL Superset generates for Opteryx, through opteryx-sqlalchemy, against this revision.

Superset itself is too heavy to install for a deploy gate, so this takes the
query shapes from the Opteryx engine spec (SUPERSET_SPEC, a copy of
superset/db_engine_specs/opteryx.py from the joocer/superset fork, fetched by
deploy.yaml) and runs them the way Superset does: every time grain in a chart
query over a virtual table, its date filters, SQL Lab's async submit, and the
schema discovery behind the dataset picker.

The spec's grain table is read from its source, not copied here, so a new or
changed grain is tested the next time the gate runs.
"""

import ast
import datetime
import os
from pathlib import Path

import pytest
from sqlalchemy import inspect
from sqlalchemy import text

KEV = "public.security.cisa_kev"
NVD = "public.security.nvd_vulnerabilities"
SINCE = datetime.datetime(2025, 1, 1)


def _spec_source() -> str:
    path = os.environ.get("SUPERSET_SPEC")
    if not path or not Path(path).is_file():
        raise pytest.UsageError("the downstream gate needs SUPERSET_SPEC: the Opteryx engine spec file")
    return Path(path).read_text(encoding="utf-8")


def _is_template_helper(node: ast.FunctionDef) -> bool:
    """A helper whose body is only a docstring, comments and `return <f-string>`."""
    body = [n for n in node.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    return len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.JoinedStr)


def time_grain_expressions(source: str) -> dict:
    """`OpteryxEngineSpec._time_grain_expressions`, keyed by grain name, from the spec's source.

    Only the spec's string-template helpers are evaluated, and only once they are
    checked to be nothing but `return f"..."`; nothing else in the file runs.
    """
    tree = ast.parse(source)
    namespace: dict = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("_"):
            if not _is_template_helper(node):
                raise AssertionError(f"{node.name} in the engine spec is no longer a plain template")
            exec(compile(ast.Module(body=[node], type_ignores=[]), "opteryx_spec", "exec"), namespace)  # noqa: S102
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "_time_grain_expressions" for t in node.targets):
            grains = {}
            for key, value in zip(node.value.keys, node.value.values):
                name = "NONE" if isinstance(key, ast.Constant) else ast.unparse(key).split(".")[-1]
                grains[name] = eval(compile(ast.Expression(value), "opteryx_spec", "eval"), {"__builtins__": {}}, namespace)  # noqa: S307
            return grains
    raise AssertionError("no _time_grain_expressions in the engine spec")


GRAINS = time_grain_expressions(_spec_source())


def rows(engine, sql):
    with engine.connect() as conn:
        return conn.execute(text(sql)).fetchall()


def test_spec_has_grains():
    assert len(GRAINS) > 10, GRAINS


@pytest.mark.parametrize("grain", sorted(GRAINS))
def test_chart_query_over_date_column(engine, grain):
    # A Superset time-series chart over a virtual dataset, with its DATE filter
    # written the way the spec's convert_dttm writes it.
    expr = GRAINS[grain].format(col="date_added")
    sql = f"""
    SELECT {expr} AS __timestamp, COUNT(*) AS count
      FROM (SELECT cve_id, vendor_project, date_added FROM {KEV}) AS virtual_table
     WHERE date_added >= CAST('{SINCE.date().isoformat()}' AS DATE)
     GROUP BY {expr}
     ORDER BY count DESC
     LIMIT 10000
    """
    result = rows(engine, sql)
    assert result, f"no rows for grain {grain}"
    assert all(count > 0 for _, count in result)


@pytest.mark.parametrize("grain", ["NONE", "DAY", "MONTH", "YEAR"])
def test_chart_query_over_timestamp_column(engine, grain):
    expr = GRAINS[grain].format(col="published_at")
    since = SINCE.isoformat(sep=" ", timespec="microseconds")
    sql = f"""
    SELECT {expr} AS __timestamp, severity, COUNT(*) AS count, AVG(cvss_score) AS avg_score
      FROM {NVD}
     WHERE published_at >= CAST('{since}' AS TIMESTAMP)
     GROUP BY {expr}, severity
     ORDER BY count DESC
     LIMIT 1000
    """
    result = rows(engine, sql)
    assert result


def test_sql_lab_async_submit(engine):
    # SQL Lab submits with execute_async and fetches once it has the job id.
    raw = engine.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute_async(f"SELECT vendor_project, COUNT(*) AS n FROM {KEV} GROUP BY vendor_project")
        assert cursor.statement_handle
        result = cursor.fetchall()
        assert result and [d[0] for d in cursor.description] == ["vendor_project", "n"]
    finally:
        raw.close()


def test_dataset_picker_discovery(engine):
    inspector = inspect(engine)
    assert "public.security" in inspector.get_schema_names()
    tables = inspector.get_table_names(schema="public.security") + inspector.get_view_names(schema="public.security")
    assert "cisa_kev" in tables
    assert inspector.get_columns("cisa_kev", schema="public.security")
    inspector.get_pk_constraint("cisa_kev", schema="public.security")
    inspector.get_foreign_keys("cisa_kev", schema="public.security")
