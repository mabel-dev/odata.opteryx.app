"""$apply aggregate aliases that reuse an input column's name.

`groupby((referrer_kind), aggregate(visitors with sum as visitors))` over the
`opteryx.seo.referrals` view, then `$orderby=visitors desc`, was refused with
"an ORDER BY key the engine could not resolve here" (2026-12-07): with no
Project after the aggregate, `visitors` bound to the INPUT column the aggregate
read, which it does not emit. Not view-specific -- any alias equal to an input
column name did it; the view just named its column what you'd call its sum.
$filter and $select on such an alias failed the same way.

Runs through execute_odata_query against the built-in $planets dataset, like
test_compute_execution.py, so it needs no catalog or credentials.
"""

import json

from app.routes.v4.interface import execute_odata_query

TABLE = "$planets"
APPLY = "groupby((number_of_moons), aggregate(gravity with max as gravity))"


def _rows(result):
    return json.loads(result["value_bytes"])


def test_orderby_alias_that_shadows_its_operand():
    rows = _rows(execute_odata_query(table_name=TABLE, apply_expr=APPLY, orderby_expr="gravity desc"))
    gravities = [row["gravity"] for row in rows]
    assert len(rows) == 8
    assert gravities == sorted(gravities, reverse=True)
    assert rows[0] == {"number_of_moons": 79, "gravity": 23.1}


def test_orderby_and_top_alias_that_shadows_its_operand():
    rows = _rows(execute_odata_query(table_name=TABLE, apply_expr=APPLY, orderby_expr="gravity desc", top=2))
    assert [row["number_of_moons"] for row in rows] == [79, 14]


def test_select_alias_that_shadows_its_operand():
    rows = _rows(
        execute_odata_query(
            table_name=TABLE, apply_expr=APPLY, select_cols="number_of_moons,gravity", orderby_expr="gravity desc"
        )
    )
    assert rows[0] == {"number_of_moons": 79, "gravity": 23.1}


def test_filter_alias_that_shadows_its_operand():
    rows = _rows(execute_odata_query(table_name=TABLE, apply_expr=APPLY, filter_expr="gravity gt 10"))
    assert sorted(row["number_of_moons"] for row in rows) == [14, 79]


def test_ungrouped_aggregate_alias_that_shadows_its_operand():
    rows = _rows(
        execute_odata_query(table_name=TABLE, apply_expr="aggregate(gravity with max as gravity)", orderby_expr="gravity")
    )
    assert rows == [{"gravity": 23.1}]


def test_computed_group_key_orders():
    # Two stacked Projects (the compute's, then the aggregate outputs'): needs
    # opteryx-core >= 0.10.13, where the second no longer replaces the first's.
    rows = _rows(
        execute_odata_query(
            table_name=TABLE,
            apply_expr="compute(id mod 3 as Bucket)/groupby((Bucket), aggregate($count as Count))",
            orderby_expr="Bucket",
        )
    )
    assert [row["Bucket"] for row in rows] == [0, 1, 2]


def test_computed_group_key_selects():
    # Failed before opteryx-core 0.10.13 with "Column *Bucket* cannot be found".
    rows = _rows(
        execute_odata_query(
            table_name=TABLE,
            apply_expr="compute(id mod 3 as Bucket)/groupby((Bucket), aggregate($count as Count))",
            select_cols="Bucket,Count",
            orderby_expr="Bucket",
        )
    )
    assert rows == [{"Bucket": 0, "Count": 3}, {"Bucket": 1, "Count": 3}, {"Bucket": 2, "Count": 3}]


def test_computed_group_key_alias_that_shadows_its_operand():
    rows = _rows(
        execute_odata_query(
            table_name=TABLE,
            apply_expr="compute(id mod 3 as Bucket)/groupby((Bucket), aggregate(gravity with max as gravity))",
            orderby_expr="gravity desc",
        )
    )
    gravities = [row["gravity"] for row in rows]
    assert len(rows) == 3 and gravities == sorted(gravities, reverse=True)
