"""The order a page of rows is cut from.

OData v4.01 Part 1 §11.2.6.3/§11.2.6.4: where `$orderby` does not impose a unique
order, the service must impose a stable one. The engine reads files in parallel, so
without a sort the same query returns its rows in a different order each time, and
pages cut from it repeat some rows and drop others. Every page is therefore sorted
by the caller's `$orderby` and then by a tie-break that leaves no two different rows
equal:

- `$row_id`, a row's position in the relation's stored order, where the relation has
  one. An unfiltered page then reads only the files and row groups that hold it;
- after an aggregation, its group keys: one row each, by definition;
- otherwise (a view, a virtual table) every returned column. Rows equal in all of
  them are the same row to the caller, so which comes first cannot matter. Finding out
  that a relation is one of these takes two extra plans, a refused `$row_id` and a look
  at its columns, so the columns are remembered (`recall`) and checked (`still_holds`).

A `$search` with no `$orderby` is not handled here: it is ranked by similarity or BM25, and
exactly equal scores may page unstably (ruled 2026-12-05).
"""

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import List
from typing import Optional
from typing import Tuple

from odata_query.apply import AggregateTransform
from odata_query.apply import ApplyParseError
from odata_query.apply import ComputeTransform
from odata_query.apply import GroupByTransform
from odata_query.apply import parse_apply

from app.odata.expression_parser import ODataExpressionParser

from opteryx.exceptions import ColumnNotFoundError
from opteryx.exceptions import NotSupportedError
from opteryx.exceptions import UnsupportedSyntaxError

# Offered by the engine on a session opened with `row_id=True`; never part of `*`.
ROW_ID = "$row_id"

# Types the engine refuses as an ORDER BY key, as `Session.check` spells them.
_UNSORTABLE = ("ARRAY", "STRUCT", "VECTOR", "VARIANT", "INTERVAL")

SKIP_NEEDS_ORDER = (
    "$skip requires $orderby here: these rows have no stored order and a column that "
    "cannot be sorted, so paging them would repeat some rows and drop others. Add $orderby "
    "on a column (or columns) that uniquely identify a row, or leave that column out with $select."
)


@dataclass(frozen=True)
class RowOrder:
    """How a read is ordered beyond the caller's `$orderby`.

    `tie_break`: columns sorted on last, ascending.
    `row_id_columns`: the relation's columns, given when `$row_id` has to be carried
    through a computed projection (see ODataLogicalPlanBuilder._add_compute_node).
    `stable`: False when pages of this read cannot be made to fit together.
    """

    tie_break: Tuple[str, ...] = ()
    row_id_columns: Optional[Tuple[str, ...]] = None
    stable: bool = True


def _transforms(apply_expr: Optional[str]) -> list:
    if not (apply_expr and apply_expr.strip()):
        return []
    try:
        return list(parse_apply(apply_expr).transformations)
    except (ApplyParseError, ValueError):
        return []  # The plan builder reports it, with the expression.


def aggregation_keys(apply_expr: Optional[str]) -> Optional[Tuple[str, ...]]:
    """The columns that identify a row of `$apply`'s output, or None if it does not aggregate.

    Empty for an ungrouped aggregate, which returns one row.
    """
    for transform in reversed(_transforms(apply_expr)):
        if isinstance(transform, GroupByTransform):
            return tuple(transform.properties)
        if isinstance(transform, AggregateTransform):
            return ()
    return None


def computed_names(compute_expr: Optional[str], apply_expr: Optional[str]) -> List[str]:
    """The names `$compute`, or `compute(...)` inside `$apply`, adds."""
    clauses = [compute_expr] if compute_expr and compute_expr.strip() else []
    clauses += [t.compute_expr for t in _transforms(apply_expr) if isinstance(t, ComputeTransform)]
    parser = ODataExpressionParser()
    return [node.alias for clause in clauses for node in parser.parse_compute(clause)]


def names_row_id(select: Optional[str], orderby: Optional[str]) -> bool:
    """Whether the caller wrote `$row_id`. No other option's grammar allows it."""
    terms = (select or "").split(",") + (orderby or "").split(",")
    return any(term.split()[:1] and term.split()[0].lower() == ROW_ID for term in terms)


def row_id_unavailable(exc: Exception) -> bool:
    """Whether a read failed only because its relation has no `$row_id`."""
    if isinstance(exc, ColumnNotFoundError):
        return exc.column == ROW_ID
    # A manifest that does not record every file's row count.
    return isinstance(exc, UnsupportedSyntaxError) and f"`{ROW_ID}` cannot be read" in str(exc)


def relation_columns(
    session, table_name: str, version=None, version_tag=None, visibility_filters=None
) -> Optional[List[Tuple[str, str]]]:
    """`(name, type)` of the relation's columns, or None if it does not bind.

    Bound as the caller and never run: it reads the catalog and no data.
    """
    if "`" in table_name:
        return None
    sql = "SELECT * FROM " + ".".join(f"`{part}`" for part in table_name.split("."))
    if version_tag is not None:
        sql += " VERSION AS OF '" + version_tag.replace("'", "''") + "'"
    elif version is not None:
        sql += " VERSION AS OF " + ("PREVIOUS" if version == 0 else str(int(version)))
    checked = session.check(sql, visibility_filters=visibility_filters)
    if not checked.ok:
        return None
    return [(column.name, column.type) for column in checked.columns]


def variant_names(columns: Optional[List[Tuple[str, str]]]) -> Tuple[str, ...]:
    """The names of the VARIANT columns among `columns`."""
    return tuple(name for name, type_ in columns or [] if str(type_).upper() == "VARIANT")


def order_by_columns(
    columns: Optional[List[Tuple[str, str]]], selected: List[str], computed: List[str], has_orderby: bool
) -> RowOrder:
    """The order for a relation without `$row_id`: by every column the caller gets back."""
    types = {name.lower(): type_ for name, type_ in columns or []}
    returned = selected or ([name for name, _ in columns or []] + computed)
    sortable = tuple(
        name for name in returned
        if not str(types.get(name.lower(), "")).upper().startswith(_UNSORTABLE)
    )
    if columns is not None and len(sortable) == len(returned):
        return RowOrder(tie_break=sortable)
    if has_orderby:
        # The caller chose an order; break its ties as far as the types allow.
        return RowOrder(tie_break=sortable if columns is not None else ())
    return RowOrder(stable=False)


# --- relations known to have no `$row_id` ------------------------------------------

# What planning raises when a remembered column has gone, or can no longer be sorted on.
# The caller's own mistakes raise these too; either way the read starts again without
# the memory, so what the caller is told never depends on it.
OUTDATED = (ColumnNotFoundError, NotSupportedError, UnsupportedSyntaxError)

Columns = List[Tuple[str, str]]

_MOST_REMEMBERED = 4096
_remembered: "OrderedDict[tuple, Tuple[Tuple[str, str], ...]]" = OrderedDict()
_lock = Lock()


def _key(table_name: str, version, version_tag) -> tuple:
    return table_name.lower(), version, version_tag


def recall(table_name: str, version=None, version_tag=None) -> Optional[Columns]:
    """The columns of a relation that had no `$row_id` when last read, or None.

    Only ever used to order a read that is itself planned, and so authorised, as the
    caller: never an answer in its own right.
    """
    with _lock:
        key = _key(table_name, version, version_tag)
        columns = _remembered.get(key)
        if columns is None:
            return None
        _remembered.move_to_end(key)
        return list(columns)


def remember(table_name: str, version, version_tag, columns: Optional[Columns]) -> None:
    """Keep a relation's columns for its next read, or with None, forget them."""
    with _lock:
        key = _key(table_name, version, version_tag)
        _remembered.pop(key, None)
        if columns is not None:
            _remembered[key] = tuple(columns)
            if len(_remembered) > _MOST_REMEMBERED:
                _remembered.popitem(last=False)


def still_holds(
    columns: Columns, returned: List[str], computed: List[str], selected: bool,
    snapshot_id, has_more_rows: bool, read_columns,
) -> bool:
    """Whether a read ordered by remembered columns came back in the order it should have.

    A view can be replaced at any time. A column that went is refused by the engine
    (`OUTDATED`); this finds the changes it would not notice.
    """
    if snapshot_id is not None:
        return False  # a table now, with a `$row_id` to page by
    if computed and not selected:
        # These rows are of the remembered columns by name, so a new one can't show itself.
        return read_columns() == columns
    known = {name.lower() for name, _ in columns} | {name.lower() for name in computed}
    if any(name.lower() not in known for name in returned):
        return False  # a new column, which the order leaves out
    if has_more_rows and any(str(type_).upper().startswith(_UNSORTABLE) for _, type_ in columns):
        # There may be no next page because of a type: make sure it is still that type.
        return read_columns() == columns
    return True
