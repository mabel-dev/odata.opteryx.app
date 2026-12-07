"""Convert parsed $apply AST into Opteryx logical plan nodes.

This module provides a small builder that maps the vendored $apply AST
(`parse_apply`) into Opteryx typed plan steps by mutating the
`ODataLogicalPlanBuilder` (adding nodes via its `_add_node` method).

Only a focused subset is implemented: FilterTransform, ComputeTransform,
GroupByTransform, AggregateTransform and the common aggregate methods (COUNT, SUM, AVG,
MIN, MAX). The builder is intentionally small and relies on the
`ODataLogicalPlanBuilder` to supply helper methods for filters and node
insertion.

OData's aggregate method names are NOT the engine's aggregator names, and
where they coincide it is a coincidence -- see `_METHOD_TO_AGGREGATOR`.
"""

from typing import Any
from typing import Optional

from odata_query.apply import parse_apply, AggregateTransform, ComputeTransform, GroupByTransform, FilterTransform
from opteryx.compiled.structures.expressions import Aggregator
from opteryx.compiled.structures.expressions import LogicalColumn
from opteryx.compiled.structures.expressions import Wildcard
from opteryx.compiled.structures.plan_steps import AggregateAndGroupStep
from opteryx.compiled.structures.plan_steps import AggregateStep
from opteryx.compiled.structures.plan_steps import ProjectStep
from opteryx.expression import NodeType


# OData $apply aggregate method -> Opteryx aggregator name (opteryx.operators
# .aggregate.helpers.AGGREGATORS). Spelled out in full rather than relying on
# `method.upper()`: four of the five happen to uppercase to the engine's own
# name, but OData's "average" is the engine's "AVG", and uppercasing alone
# produced an unregistered "AVERAGE" aggregator -- which surfaced as a 500,
# not the 400 an unsupported shape earns. Anything the parser can emit must
# have an entry here; an unmapped method is a ValueError (a 400), never a
# mistranslation. Keys are the parser's own lowercase spellings
# (odata_query.apply: "count", "sum", "average", "min", "max").
_METHOD_TO_AGGREGATOR: dict = {
    "count": "COUNT",
    "sum": "SUM",
    "average": "AVG",
    "min": "MIN",
    "max": "MAX",
}


def _aggregator_for(method: str) -> str:
    """Resolve an OData aggregate method to its Opteryx aggregator name."""
    try:
        return _METHOD_TO_AGGREGATOR[method.lower()]
    except KeyError:
        raise ValueError(
            f"Unsupported aggregate method '{method}'. "
            f"Expected: {', '.join(sorted(_METHOD_TO_AGGREGATOR))}"
        ) from None


def _build_aggregate_node(func: str, prop: Optional[str], alias: str, arena) -> Aggregator:
    """Build an Aggregator expression for one $apply aggregate expression.

    `prop` is None for COUNT(*) (OData's "$count"); every other function takes
    a single column-identifier parameter.
    """
    if prop is None:
        parameter = Wildcard(arena=arena)
    else:
        parameter = LogicalColumn(node_type=NodeType.IDENTIFIER, source_column=prop, source=None, alias=None, arena=arena)
        parameter.query_column = prop
    return Aggregator(value=func, parameters=[parameter], alias=alias, arena=arena)


def _group_column(col: str, arena) -> LogicalColumn:
    group_col = LogicalColumn(node_type=NodeType.IDENTIFIER, source_column=col, source=None, alias=None, arena=arena)
    group_col.query_column = col
    return group_col


def _add_output_project(odata_builder: Any, build_outputs) -> int:
    """Project an aggregation's output columns, as the engine's SQL planner does.

    SQL always plans a Project of the SELECT list above an aggregate, so
    whatever follows (HAVING, ORDER BY, the outer query) names the aggregate's
    OUTPUT columns. Without it a later identifier binds against the relation
    the aggregate read, where the aggregate's operand still sits under its own
    name: `aggregate(visitors with sum as visitors)` then `$orderby=visitors`
    bound the input `visitors`, a column the aggregate does not emit, and the
    engine refused it ("an ORDER BY key the engine could not resolve here").
    $filter and $select after the aggregate failed the same way. Only an alias
    equal to an input column name hit it, which is why it looked view-specific:
    a view's columns are often what you would call the sum of them.

    `build_outputs` makes fresh nodes: the binder rewrites the nodes it binds,
    so the Project must not share them with the aggregate step.

    Not after a `compute(...)` in the same pipeline (the caller skips it): the
    engine binds each Project's new columns into one `$project` schema and a
    second Project replaces the first's, so a computed group key projected
    here vanishes and `compute(id mod 3 as B)/groupby((B), ...)` + `$orderby=B`
    would break. `$select=B` on that shape already does, for the same reason.
    """
    project_node = ProjectStep(columns=build_outputs(), passthrough_columns=[], except_columns=[])
    odata_builder.current_step_id = odata_builder._add_node(project_node)
    return odata_builder.current_step_id


class ApplyLogicalPlanBuilder:
    """Build logical plan nodes from a parsed $apply pipeline."""

    def __init__(self) -> None:
        pass

    def apply_pipeline_to_builder(self, odata_builder: Any, apply_expr: str) -> str:
        """Parse `apply_expr` and apply transformations to `odata_builder`.

        Args:
            odata_builder: an instance of `ODataLogicalPlanBuilder` with methods
                `_add_node`, `_add_filter_node`, and attribute `current_step_id`.
            apply_expr: raw $apply expression string

        Returns:
            step_id of the last node added
        """
        pipeline = parse_apply(apply_expr)

        last_step = odata_builder.current_step_id
        # See _add_output_project: no output Project once a compute has made one.
        computed = False

        for transform in pipeline.transformations:
            if isinstance(transform, FilterTransform):
                # Use existing filter helper on builder
                odata_builder.current_step_id = odata_builder._add_filter_node(transform.filter_expr)
                last_step = odata_builder.current_step_id

            elif isinstance(transform, ComputeTransform):
                # Same node $compute adds, but placed in the pipeline, so a
                # later groupby can group on the alias: compute(year(ts) as
                # yr)/groupby((yr), ...) is the only way to group by a
                # derived value, since groupby takes property names only.
                odata_builder.current_step_id = odata_builder._add_compute_node(transform.compute_expr)
                computed = True
                last_step = odata_builder.current_step_id

            elif isinstance(transform, GroupByTransform):
                # Group columns
                def _outputs(transform=transform, arena=odata_builder.arena):
                    group_cols = [_group_column(col, arena) for col in transform.properties]
                    # Aggregates (may be None)
                    aggs = []
                    if transform.aggregate:
                        for expr in transform.aggregate.expressions:
                            func = _aggregator_for(expr.method)
                            prop = expr.property_path  # None for $count
                            aggs.append(_build_aggregate_node(func, prop, expr.alias, arena))
                    return group_cols, aggs

                group_cols, aggs = _outputs()

                agg_node = AggregateAndGroupStep()
                agg_node.groups = group_cols
                agg_node.aggregates = aggs
                # Required by the physical planner for AggregateAndGroup nodes:
                # the full output column list (groups + aggregates), in order.
                agg_node.projection = group_cols + aggs
                last_step = odata_builder._add_node(agg_node)
                odata_builder.current_step_id = last_step
                # See ODataLogicalPlanBuilder._pending_aggregate_columns: Exit
                # can't resolve a wildcard against this node's output directly.
                odata_builder._pending_aggregate_columns = group_cols + aggs
                if not computed:
                    last_step = _add_output_project(odata_builder, lambda: [c for part in _outputs() for c in part])

            elif isinstance(transform, AggregateTransform):
                def _aggregates(transform=transform, arena=odata_builder.arena):
                    aggs = []
                    for expr in transform.expressions:
                        func = _aggregator_for(expr.method)
                        prop = expr.property_path
                        prop = None if prop == "$count" else prop
                        aggs.append(_build_aggregate_node(func, prop, expr.alias, arena))
                    return aggs

                aggs = _aggregates()

                # No group by -> global aggregation; use the ungrouped "Aggregate"
                # step type (rather than AggregateAndGroup), which doesn't
                # require a projection.
                agg_node = AggregateStep()
                agg_node.groups = []
                agg_node.aggregates = aggs
                last_step = odata_builder._add_node(agg_node)
                odata_builder.current_step_id = last_step
                odata_builder._pending_aggregate_columns = aggs
                if not computed:
                    last_step = _add_output_project(odata_builder, _aggregates)

            else:
                transform_type = type(transform).__name__
                raise ValueError(f"Unsupported $apply transformation: {transform_type}")

        return last_step
