"""Translate one SQL SELECT into the OData URL that returns the same rows -- or say why not.

Used by `POST /api/v4/$translate`, which Studio calls when someone asks for a
query's OData feed (web.opteryx ODATA-SHARE-DESIGN.md).

The answer is never a guess from the SQL's shape. Three steps:

1. BIND the SQL as the caller, through the engine's own front door
   (`opteryx.planner.bind_statement`): names resolved, `*` expanded, aliases
   attached, types settled.
2. EMIT OData query options by walking that bound plan. v1 accepts one linear
   shape -- Scan, Filter, Aggregate, Project, Distinct, Order, Limit -- and an
   emitter per expression kind; anything else is refused with a `code`.
3. PROVE it: build a plan from the emitted options with this service's own
   `ODataLogicalPlanBuilder`, bind it the way the row route does, and compare
   the two bound plans by `plan_signature`. Unequal is a refusal (`not_exact`).

`plan_signature` deliberately does not share code with the emitter. It is built
from the engine's expression trees, so an emitter bug (`>=` written as `gt`)
shows up as two different signatures rather than one bug agreeing with itself.
It normalises only what is provably the same query: AND/OR operand order,
`x IN (a, b)` against `x = a OR x = b`, redundant parentheses, numeric literal
spelling (1 vs 1.0), where in the pipeline a computed column is introduced,
DISTINCT against a group-by with no aggregates, and which columns a Scan reads
(projection is the optimizer's business, not a difference in rows).

A refusal is not an error: the caller still has the view fallback, which works
for every query. So the translator can afford to say no.
"""

from __future__ import annotations

import datetime
import decimal
import math
import re
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

# The largest $top the row route accepts (ODATA_MAX_TOP default). Read lazily
# from the interface module so a deployment override is respected.
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class Untranslatable(Exception):
    """The query has no OData equivalent (that v1 knows how to write)."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass
class Translation:
    ok: bool
    entity: Optional[str] = None  # "workspace/collection/dataset"
    table: Optional[str] = None  # "workspace.collection.dataset"
    params: Dict[str, str] = field(default_factory=dict)
    code: Optional[str] = None
    reason: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        if self.ok:
            return {"ok": True, "entity": self.entity, "params": self.params}
        return {"ok": False, "code": self.code, "reason": self.reason, "fallback": "view"}


# --------------------------------------------------------------------------------------
# Plan access helpers
# --------------------------------------------------------------------------------------


def _kind(obj) -> str:
    return type(obj).__name__


def _is_view_boundary(step) -> bool:
    """A view, spliced in by the relation resolver: a Subquery step that keeps the
    view's catalog name. A derived table (`FROM (SELECT ...) AS s`) has no relation."""
    return _kind(step) == "SubqueryStep" and bool(getattr(step, "relation", None))


def _linear_steps(plan) -> List[Any]:
    """The plan's steps from Scan to Exit, or Untranslatable if it isn't one chain.

    A view is one relation here, as it is one entity set on the feed: the engine has
    already expanded its body into the plan, so everything feeding a view boundary
    is dropped and the boundary itself stands in for the Scan. The OData side reads
    the view by name and expands the same body, so the two still compare like for like.
    """
    nodes = dict(plan.nodes(data=True))
    edges = list(plan.edges())
    children: Dict[Any, List[Any]] = {}
    parents: Dict[Any, List[Any]] = {}
    for source, target, *_ in edges:
        children.setdefault(source, []).append(target)
        parents.setdefault(target, []).append(source)

    body: set = set()
    for nid, step in nodes.items():
        if not _is_view_boundary(step):
            continue
        stack = list(parents.get(nid, []))
        while stack:
            upstream = stack.pop()
            if upstream not in body:
                body.add(upstream)
                stack.extend(parents.get(upstream, []))
    if body:
        nodes = {nid: step for nid, step in nodes.items() if nid not in body}
        children = {nid: [c for c in kids if c not in body] for nid, kids in children.items() if nid not in body}
        parents = {nid: [p for p in ps if p not in body] for nid, ps in parents.items() if nid not in body}
    roots = [n for n in nodes if not parents.get(n)]
    if len(roots) != 1:
        raise Untranslatable("multiple_sources", "This query reads more than one relation; an OData feed reads one.")
    order = []
    current = roots[0]
    seen = set()
    while current is not None:
        if current in seen:
            raise Untranslatable("shape", "This query's plan isn't a single chain of steps.")
        seen.add(current)
        order.append(nodes[current])
        nxt = children.get(current, [])
        if len(nxt) > 1:
            raise Untranslatable("shape", "This query's plan isn't a single chain of steps.")
        current = nxt[0] if nxt else None
    if len(order) != len(nodes):
        raise Untranslatable("multiple_sources", "This query reads more than one relation; an OData feed reads one.")
    return order


_STEP_CODES = {
    "JoinStep": ("join", "This query joins datasets; an OData feed reads one."),
    "UnionStep": ("union", "This query combines results with UNION; an OData feed reads one result."),
    "UnnestStep": ("unnest", "This query uses UNNEST, which OData can't express."),
    "WindowStep": ("window", "This query uses a window function, which OData can't express."),
    "HeapSortStep": ("shape", "This query's plan has a step OData can't express."),
    "FunctionDatasetStep": ("table_function", "This query reads a table function, not a dataset."),
    "SubqueryStep": ("subquery", "This query uses a subquery or CTE; an OData feed is one read of one dataset."),
}


def _scan_relation(scan) -> str:
    relation = getattr(scan, "relation", None)
    if not relation:
        raise Untranslatable("no_dataset", "This query doesn't read a dataset.")
    reads_past = any(getattr(scan, a, None) for a in ("at_date", "start_date", "end_date", "version_tag"))
    if reads_past or getattr(scan, "version", None) is not None:
        raise Untranslatable(
            "time_travel", "This query reads a past version of the dataset; feeds of past versions aren't supported yet."
        )
    return relation


# --------------------------------------------------------------------------------------
# Signature: the canonical form both bound plans are compared by
# --------------------------------------------------------------------------------------

_CHILD_ATTRS = ("left", "centre", "right", "parameters", "conditions", "results", "else_result")


def _identity(expr) -> Optional[bytes]:
    sc = getattr(expr, "schema_column", None)
    return getattr(sc, "identity", None) if sc is not None else None


def _canon_literal(value) -> Tuple:
    if value is None:
        return ("lit", "null")
    if isinstance(value, bool):
        return ("lit", "bool", value)
    if isinstance(value, (int, float, decimal.Decimal)):
        try:
            return ("lit", "num", decimal.Decimal(str(value)).normalize())
        except decimal.InvalidOperation:
            return ("lit", "num", str(value))
    if isinstance(value, bytes):
        return ("lit", "str", value.decode("utf-8", "surrogateescape"))
    if isinstance(value, str):
        return ("lit", "str", value)
    if isinstance(value, (tuple, list, set, frozenset)):
        return ("lit", "list", frozenset(_canon_literal(v) for v in value))
    if hasattr(value, "dtype") and str(getattr(value, "dtype", "")).startswith("datetime64"):
        return ("lit", "ts", str(value))
    if isinstance(value, (datetime.date, datetime.datetime)):
        return ("lit", "ts", value.isoformat())
    return ("lit", type(value).__name__, repr(value))


def _flatten(expr, kind: str) -> List[Any]:
    out = []
    stack = [expr]
    while stack:
        e = stack.pop()
        while _kind(e) == "Nested":
            e = e.centre
        if _kind(e) == kind:
            stack.append(e.left)
            stack.append(e.right)
        else:
            out.append(e)
    return out


class _Canon:
    """Canonicalise expressions of one bound plan. `env` maps a column identity to
    the canonical form of the expression that made it, so references to an alias,
    a computed column or an aggregate resolve to what they stand for."""

    def __init__(self):
        self.env: Dict[bytes, Tuple] = {}
        # Columns the latest projection published, by name: a reference the binder
        # left unresolved (no schema column) names one of these.
        self.by_name: Dict[str, Tuple] = {}

    def register(self, expr) -> Tuple:
        form = self.expr(expr)
        ident = _identity(expr)
        if ident is not None and _kind(expr) != "LogicalColumn":
            self.env.setdefault(ident, form)
        return form

    def expr(self, e) -> Tuple:
        if e is None:
            return ("none",)
        if isinstance(e, (list, tuple)):
            return tuple(self.expr(x) for x in e)
        kind = _kind(e)
        if kind == "Nested":
            return self.expr(e.centre)
        if kind == "LogicalColumn":
            sc = getattr(e, "schema_column", None)
            ident = _identity(e)
            if ident is not None and ident in self.env:
                return self.env[ident]
            if _kind(sc) == "SchemaColumn":
                return ("col", sc.name)
            if sc is None and e.value in self.by_name:
                return self.by_name[e.value]
            return ("ref", getattr(sc, "name", None) or e.value)
        if kind == "Literal":
            return _canon_literal(e.value)
        if kind in ("And", "Or"):
            return (kind.lower(), frozenset(self.expr(x) for x in _flatten(e, kind)))
        if kind == "Comparison" and e.value in ("InList", "NotInList"):
            values = e.right.value if _kind(e.right) == "Literal" else None
            if not isinstance(values, (tuple, list, set, frozenset)):
                return self._generic(e)
            left = self.expr(e.left)
            disj = ("or", frozenset(
                ("Comparison", "Eq", False, (("left", left), ("right", _canon_literal(v)))) for v in values
            ))
            if len(values) == 1:
                (disj,) = disj[1]
            return ("not", disj) if e.value == "NotInList" else disj
        if kind == "Not":
            return ("not", self.expr(e.centre))
        if kind == "Wildcard":
            return ("*",)
        return self._generic(e)

    def _generic(self, e) -> Tuple:
        children = []
        for attr in _CHILD_ATTRS:
            try:
                value = getattr(e, attr)
            except AttributeError:
                continue
            if value is None or value == () or value == []:
                continue
            children.append((attr, self.expr(value)))
        value = getattr(e, "value", None)
        if isinstance(value, str):
            value = value.upper() if _kind(e) in ("Function", "Aggregator") else value
        else:
            value = repr(value)
        negated = bool(getattr(e, "negated", False))
        extra = ()
        if _kind(e) == "Aggregator":
            extra = (repr(getattr(e, "duplicate_treatment", None)),)
        return (_kind(e), value, negated, tuple(children)) + extra


def _name_of(expr) -> str:
    alias = getattr(expr, "alias", None)
    if alias:
        return alias
    if _kind(expr) == "LogicalColumn":
        return expr.value
    sc = getattr(expr, "schema_column", None)
    return getattr(sc, "name", None) or str(expr)


def plan_signature(plan) -> Tuple:
    """What a bound plan returns, in a form two equivalent plans share."""
    steps = _linear_steps(plan)
    canon = _Canon()
    relation = None
    pre_filters: set = set()
    post_filters: set = set()
    groups = None
    aggregates = None
    output: Optional[Tuple] = None
    distinct = False
    order: Tuple = ()
    limit = None
    offset = None
    aggregated = False

    for step in steps:
        kind = _kind(step)
        if kind == "ScanStep" or _is_view_boundary(step):
            relation = _scan_relation(step)
        elif kind == "FilterStep":
            conj = frozenset(canon.expr(x) for x in _flatten(step.condition, "And"))
            (post_filters if aggregated else pre_filters).update(conj)
        elif kind in ("AggregateAndGroupStep", "AggregateStep"):
            aggregated = True
            groups = frozenset(canon.register(g) for g in (getattr(step, "groups", None) or ()))
            aggregates = frozenset(canon.register(a) for a in (getattr(step, "aggregates", None) or ()))
        elif kind == "ProjectStep":
            columns = []
            for column in step.columns:
                form = canon.register(column)
                columns.append((_name_of(column), form))
            canon.by_name = dict(columns)
            output = tuple(columns)
        elif kind == "DistinctStep":
            distinct = True
        elif kind == "OrderStep":
            order = tuple(
                (canon.expr(item[0]), bool(item[1]), bool(item[2])) for item in step.order_by
            )
        elif kind == "LimitStep":
            limit = getattr(step, "limit", None)
            offset = getattr(step, "offset", None) or None
        elif kind == "ExitStep":
            pass
        else:
            code, reason = _STEP_CODES.get(kind, ("shape", "This query has a step OData can't express."))
            raise Untranslatable(code, reason)

    if output is None:
        output = ("every column",)
    # SELECT DISTINCT cols == group by cols with no aggregates (both keep one row per
    # distinct combination). Only when no aggregate exists already.
    if distinct:
        if aggregated:
            raise Untranslatable("distinct_aggregate", "DISTINCT over an aggregate can't be written in OData.")
        groups = frozenset(form for _, form in output)
        aggregates = frozenset()
    return (
        ("relation", relation),
        ("where", frozenset(pre_filters)),
        ("group", groups),
        ("aggregates", aggregates),
        ("having", frozenset(post_filters)),
        ("output", output),
        ("order", order),
        ("limit", limit),
        ("offset", offset),
    )


# --------------------------------------------------------------------------------------
# Emitter: bound SQL plan -> OData query options
# --------------------------------------------------------------------------------------

_COMPARISON = {"Eq": "eq", "NotEq": "ne", "Gt": "gt", "GtEq": "ge", "Lt": "lt", "LtEq": "le"}
_ARITHMETIC = {"Plus": "add", "Minus": "sub", "Multiply": "mul", "Divide": "div", "Modulo": "mod"}
_FUNCTIONS = {
    "YEAR": "year", "MONTH": "month", "DAY": "day", "HOUR": "hour", "MINUTE": "minute",
    "SECOND": "second", "LOWER": "tolower", "UPPER": "toupper", "LENGTH": "length",
    "NOW": "now", "ROUND": "round", "FLOOR": "floor", "CEIL": "ceiling", "CEILING": "ceiling",
    "DATE": "date",
}
_AGGREGATES = {"SUM": "sum", "AVG": "average", "AVERAGE": "average", "MIN": "min", "MAX": "max"}
_EDM = {
    "VARCHAR": "Edm.String", "BOOLEAN": "Edm.Boolean", "INTEGER": "Edm.Int64",
    "BIGINT": "Edm.Int64", "INT64": "Edm.Int64", "INT32": "Edm.Int32", "INT16": "Edm.Int16",
    "INT8": "Edm.SByte", "DOUBLE": "Edm.Double", "FLOAT64": "Edm.Double", "FLOAT32": "Edm.Single",
    "DECIMAL": "Edm.Decimal", "DATE": "Edm.Date", "TIMESTAMP": "Edm.DateTimeOffset",
}


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _identifier(name: str) -> str:
    if not name or not _IDENTIFIER.match(name):
        raise Untranslatable(
            "column_name",
            f"The column name {name!r} can't be written in an OData URL; give it a plain alias (letters, digits, underscores).",
        )
    return name


class _Emitter:
    def __init__(self):
        # identity -> the name an earlier step published it under (an alias of an
        # aggregate or a computed column), for references further down the plan.
        self.names: Dict[bytes, str] = {}

    def column(self, e) -> str:
        ident = _identity(e)
        if ident is not None and ident in self.names:
            return self.names[ident]
        sc = getattr(e, "schema_column", None)
        if _kind(sc) == "SchemaColumn":
            return _identifier(sc.name)
        raise Untranslatable("expression", "This query refers to a computed value OData can't name.")

    def literal(self, value) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            if not math.isfinite(value):
                raise Untranslatable("literal", "This query uses a number OData can't write.")
            return repr(value)
        if isinstance(value, decimal.Decimal):
            return str(value)
        if isinstance(value, bytes):
            return _quote(value.decode("utf-8"))
        if isinstance(value, str):
            return _quote(value)
        if hasattr(value, "dtype") and str(value.dtype).startswith("datetime64"):
            text = str(value)
            if "T" not in text:
                return text  # a date: 2024-01-15
            return text.split(".")[0] + "Z"
        if isinstance(value, datetime.datetime):
            return value.strftime("%Y-%m-%dT%H:%M:%SZ")
        if isinstance(value, datetime.date):
            return value.isoformat()
        raise Untranslatable("literal", f"This query uses a {type(value).__name__} value OData can't write.")

    def like(self, column: str, pattern, negated: bool) -> str:
        if isinstance(pattern, bytes):
            pattern = pattern.decode("utf-8")
        if not isinstance(pattern, str):
            raise Untranslatable("like", "This LIKE pattern can't be written in OData.")
        inner = pattern.strip("%")
        if "%" in inner or "_" in inner:
            raise Untranslatable(
                "like",
                "This LIKE pattern has a wildcard in the middle; OData matches only at the start, the end, or anywhere.",
            )
        starts, ends = pattern.startswith("%"), pattern.endswith("%")
        if starts and ends and inner:
            text = f"contains({column}, {_quote(inner)})"
        elif ends and inner:
            text = f"startswith({column}, {_quote(inner)})"
        elif starts and inner:
            text = f"endswith({column}, {_quote(inner)})"
        elif not starts and not ends:
            text = f"{column} eq {_quote(pattern)}"
        else:
            raise Untranslatable("like", "This LIKE pattern can't be written in OData.")
        return f"not {text}" if negated else text

    def expr(self, e) -> str:
        kind = _kind(e)
        ident = _identity(e)
        if ident is not None and ident in self.names:
            return self.names[ident]
        if kind == "Nested":
            return "(" + self.expr(e.centre) + ")"
        if kind == "LogicalColumn":
            return self.column(e)
        if kind == "Literal":
            return self.literal(e.value)
        if kind == "And":
            return f"({self.expr(e.left)} and {self.expr(e.right)})"
        if kind == "Or":
            return f"({self.expr(e.left)} or {self.expr(e.right)})"
        if kind == "Not":
            return f"not ({self.expr(e.centre)})"
        if kind == "Comparison":
            op = e.value
            if op in _COMPARISON:
                text = f"{self.expr(e.left)} {_COMPARISON[op]} {self.expr(e.right)}"
                return f"not ({text})" if getattr(e, "negated", False) else text
            if op in ("Like", "NotLike") and _kind(e.right) == "Literal" and _kind(e.left) == "LogicalColumn":
                negated = (op == "NotLike") != bool(getattr(e, "negated", False))
                return self.like(self.column(e.left), e.right.value, negated)
            if op in ("InList", "NotInList") and _kind(e.right) == "Literal":
                left = self.expr(e.left)
                values = list(e.right.value)
                if not values:
                    raise Untranslatable("in_list", "An empty IN list can't be written in OData.")
                text = "(" + " or ".join(f"{left} eq {self.literal(v)}" for v in values) + ")"
                return f"not {text}" if op == "NotInList" else text
            raise Untranslatable("operator", f"OData has no equivalent of this comparison ({op}).")
        if kind == "UnaryOperator":
            op = e.value
            centre = self.expr(e.centre)
            if op == "IsNull":
                return f"{centre} eq null"
            if op == "IsNotNull":
                return f"{centre} ne null"
            if op == "IsTrue":
                return f"{centre} eq true"
            if op == "IsFalse":
                return f"{centre} eq false"
            raise Untranslatable("operator", f"OData has no equivalent of {op}.")
        if kind == "BinaryOperator":
            op = e.value
            if op not in _ARITHMETIC:
                raise Untranslatable("operator", f"OData has no equivalent of this operator ({op}).")
            return f"({self.expr(e.left)} {_ARITHMETIC[op]} {self.expr(e.right)})"
        if kind == "Function":
            name = str(e.value).upper()
            if name not in _FUNCTIONS:
                raise Untranslatable("function", f"OData has no equivalent of the function {name}.")
            params = ", ".join(self.expr(p) for p in (e.parameters or ()))
            return f"{_FUNCTIONS[name]}({params})"
        if kind == "Cast":
            target = str(getattr(e, "value", "") or "").upper()
            if not target.startswith("TRY_"):
                raise Untranslatable(
                    "cast",
                    "OData's cast turns a value that doesn't convert into null, where CAST fails; use TRY_CAST for a feed.",
                )
            edm = _EDM.get(target[len("TRY_"):].split("(")[0])
            if edm is None:
                raise Untranslatable("cast", f"OData can't cast to {target}.")
            return f"cast({self.expr(e.left)}, {edm})"
        if kind == "ExtractionOperator" and e.value in ("Arrow", "LongArrow"):
            raise Untranslatable(
                "json",
                "OData's json_value gives null for text that isn't JSON, where -> and ->> fail; "
                "write the OData filter yourself with json_value, or save the query as a view.",
            )
        raise Untranslatable("expression", "This query uses an expression OData can't write.")


def _max_top() -> int:
    try:
        from app.routes.v4.interface import _max_top as configured

        return int(configured())
    except Exception:  # pragma: no cover - the interface module always defines it
        return 25000


def emit_params(plan) -> Tuple[str, Dict[str, str]]:
    """The relation and OData query options for a bound SQL plan, or Untranslatable."""
    steps = _linear_steps(plan)
    emitter = _Emitter()
    relation = None
    pre_filters: List[str] = []
    apply_parts: List[str] = []
    compute: List[str] = []
    select: Optional[List[str]] = None
    orderby: List[str] = []
    top = skip = None
    aggregated = False
    agg_step = None
    distinct = False
    project_columns = None

    for step in steps:
        kind = _kind(step)
        if kind == "ScanStep" or _is_view_boundary(step):
            relation = _scan_relation(step)
        elif kind == "FilterStep":
            text = emitter.expr(step.condition)
            if aggregated:
                apply_parts.append(f"filter({text})")
            else:
                pre_filters.append(text)
        elif kind in ("AggregateAndGroupStep", "AggregateStep"):
            aggregated = True
            agg_step = step
        elif kind == "ProjectStep":
            if project_columns is not None:
                raise Untranslatable("shape", "This query projects twice, which OData can't express.")
            project_columns = list(step.columns)
            if aggregated:
                apply_parts_text, select = _emit_aggregate(emitter, agg_step, project_columns, pre_filters)
                apply_parts = apply_parts_text + apply_parts
                pre_filters = []
            else:
                select, compute = _emit_projection(emitter, project_columns)
        elif kind == "DistinctStep":
            distinct = True
        elif kind == "OrderStep":
            for item in step.order_by:
                expr, ascending = item[0], bool(item[1])
                if _kind(expr) != "LogicalColumn":
                    raise Untranslatable("order", "This query sorts by an expression; OData sorts by a column.")
                orderby.append(f"{emitter.column(expr)} {'asc' if ascending else 'desc'}")
        elif kind == "LimitStep":
            top = getattr(step, "limit", None)
            skip = getattr(step, "offset", None) or None
        elif kind == "ExitStep":
            pass
        else:
            code, reason = _STEP_CODES.get(kind, ("shape", "This query has a step OData can't express."))
            raise Untranslatable(code, reason)

    if relation is None:
        raise Untranslatable("shape", "This query doesn't read a dataset.")

    params: Dict[str, str] = {}
    if distinct:
        if aggregated or compute:
            raise Untranslatable("distinct", "DISTINCT over computed values can't be written in OData.")
        if project_columns is None:
            raise Untranslatable("distinct", "SELECT DISTINCT * can't be written in OData; list the columns.")
        names = select or [emitter.column(c) for c in project_columns]
        parts = []
        if pre_filters:
            parts.append(f"filter({' and '.join(pre_filters)})")
        parts.append(f"groupby(({','.join(names)}))")
        params["$apply"] = "/".join(parts)
        pre_filters = []
        select = None
    elif apply_parts:
        params["$apply"] = "/".join(apply_parts)
    if compute and "$apply" in params:
        raise Untranslatable("compute_apply", "Computed columns can't be combined with grouping in OData.")
    if compute:
        params["$compute"] = ",".join(compute)
    if pre_filters:
        params["$filter"] = " and ".join(pre_filters)
    if select:
        params["$select"] = ",".join(select)
    if orderby:
        params["$orderby"] = ",".join(orderby)
    if top is not None:
        if int(top) > _max_top():
            raise Untranslatable("limit", f"LIMIT {top} is more than an OData page can hold ({_max_top()}).")
        params["$top"] = str(int(top))
    if skip is not None:
        if not orderby:
            raise Untranslatable("offset", "OFFSET needs an ORDER BY to be repeatable over OData.")
        params["$skip"] = str(int(skip))
    return relation, params


def _emit_projection(emitter: _Emitter, columns) -> Tuple[Optional[List[str]], List[str]]:
    select: List[str] = []
    compute: List[str] = []
    for column in columns:
        if _kind(column) == "Wildcard":
            raise Untranslatable("shape", "This query's projection can't be written in OData.")
        if _kind(column) == "LogicalColumn":
            sc = getattr(column, "schema_column", None)
            source = getattr(sc, "name", None)
            alias = getattr(column, "alias", None)
            if _kind(sc) == "SchemaColumn" and (not alias or alias == source):
                select.append(_identifier(source))
                continue
            if _kind(sc) == "SchemaColumn":
                raise Untranslatable(
                    "rename",
                    f"OData can't rename a column ({source} AS {alias}); drop the alias or save the query as a view.",
                )
        alias = getattr(column, "alias", None)
        if not alias:
            raise Untranslatable(
                "unnamed_expression",
                "A computed column needs a name to appear in an OData feed; add AS <name>.",
            )
        name = _identifier(alias)
        compute.append(f"{emitter.expr(column)} as {name}")
        ident = _identity(column)
        if ident is not None:
            emitter.names[ident] = name
        select.append(name)
    return select, compute


def _emit_aggregate(emitter: _Emitter, agg_step, columns, pre_filters) -> Tuple[List[str], Optional[List[str]]]:
    groups = list(getattr(agg_step, "groups", None) or ())
    aggregates = list(getattr(agg_step, "aggregates", None) or ())
    group_names = []
    for g in groups:
        if _kind(g) != "LogicalColumn" or _kind(getattr(g, "schema_column", None)) != "SchemaColumn":
            raise Untranslatable("group_expression", "This query groups by an expression; OData groups by columns.")
        group_names.append(emitter.column(g))

    # The projection names each aggregate (SUM(x) AS total); OData needs that name.
    alias_of: Dict[bytes, str] = {}
    output: List[str] = []
    for column in columns:
        ident = _identity(column)
        alias = getattr(column, "alias", None)
        if _kind(column) == "LogicalColumn" and _kind(getattr(column, "schema_column", None)) == "SchemaColumn":
            source = column.schema_column.name
            if alias and alias != source:
                raise Untranslatable("rename", f"OData can't rename a grouped column ({source} AS {alias}).")
            output.append(_identifier(source))
            continue
        if _kind(column) not in ("Aggregator", "LogicalColumn"):
            raise Untranslatable("expression", "This query computes on an aggregate, which OData can't express.")
        if not alias:
            raise Untranslatable(
                "unnamed_aggregate", "An aggregate needs a name to appear in an OData feed; add AS <name>."
            )
        alias_of[ident] = _identifier(alias)
        output.append(alias)

    clauses = []
    for agg in aggregates:
        ident = _identity(agg)
        name = alias_of.get(ident)
        if name is None:
            raise Untranslatable(
                "hidden_aggregate", "This query uses an aggregate it doesn't return, which OData can't express."
            )
        func = str(agg.value).upper()
        params = list(agg.parameters or ())
        if getattr(agg, "duplicate_treatment", None) not in (None, "", "All", "ALL"):
            raise Untranslatable("aggregate", f"OData has no equivalent of {func}(DISTINCT …).")
        if func == "COUNT" and len(params) == 1 and _kind(params[0]) == "Wildcard":
            clauses.append(f"$count as {name}")
        elif func in _AGGREGATES and len(params) == 1 and _kind(params[0]) == "LogicalColumn":
            clauses.append(f"{emitter.column(params[0])} with {_AGGREGATES[func]} as {name}")
        else:
            raise Untranslatable("aggregate", f"OData's aggregate supports SUM, AVG, MIN, MAX of a column and COUNT(*), not {func}.")
        emitter.names[ident] = name

    parts = []
    if pre_filters:
        parts.append(f"filter({' and '.join(pre_filters)})")
    if group_names and clauses:
        parts.append(f"groupby(({','.join(group_names)}), aggregate({', '.join(clauses)}))")
    elif group_names:
        parts.append(f"groupby(({','.join(group_names)}))")
    elif clauses:
        parts.append(f"aggregate({', '.join(clauses)})")
    else:
        raise Untranslatable("shape", "This aggregate can't be written in OData.")
    default_order = group_names + [c.split(" as ")[-1] for c in clauses]
    select = None if output == default_order else output
    return parts, select


# --------------------------------------------------------------------------------------
# Binding both sides and comparing
# --------------------------------------------------------------------------------------


def bind_sql(sql: str, session, visibility_filters=None):
    """Parse, rewrite and bind `sql` as `session`'s user -- `Session.check`'s path."""
    from opteryx.models import QueryTelemetry
    from opteryx.planner import bind_statement
    from opteryx.planner.plan_context import PlanContext

    plan_context = PlanContext()
    plan_context.variables = session.context.variables
    plan_context.execution_context = session.context
    bound, _clean_sql, _ast = bind_statement(
        operation=sql,
        parameters=None,
        visibility_filters=visibility_filters,
        execution_context=session.context,
        query_id="translate",
        telemetry=QueryTelemetry("translate"),
        plan_context=plan_context,
        schema_only=True,
    )
    return bound


def bind_odata(table: str, params: Dict[str, str], session, visibility_filters=None):
    """Build the row route's plan for `params` and bind it as `session`'s user."""
    from opteryx.models import QueryTelemetry
    from opteryx.planner.binder import do_bind_phase
    from opteryx.planner.plan_rewriter import do_plan_rewrite
    from opteryx.planner.relation_resolver import do_resolve_relations

    from app.odata.odata_to_logical_plan import ODataLogicalPlanBuilder

    plan = ODataLogicalPlanBuilder(table).build(
        filter_expr=params.get("$filter"),
        select_cols=params.get("$select"),
        orderby_expr=params.get("$orderby"),
        top=int(params["$top"]) if "$top" in params else None,
        skip=int(params["$skip"]) if "$skip" in params else None,
        apply_expr=params.get("$apply"),
        compute_expr=params.get("$compute"),
    )
    telemetry = QueryTelemetry("translate")
    plan_context = plan.plan_context
    plan = do_resolve_relations(plan, None, telemetry, plan_context=plan_context)
    plan = do_plan_rewrite(plan, telemetry, plan_context=plan_context)
    return do_bind_phase(
        plan,
        execution_context=session.context,
        query_id="translate",
        visibility_filters=visibility_filters,
        telemetry=telemetry,
        plan_context=plan_context,
    )


def translate(sql: str, session, visibility_filters=None, allow_virtual: bool = False) -> Translation:
    """The OData URL parts that return the same rows as `sql`, or why there are none.

    Raises only for failures that aren't about the query (an unreachable catalog):
    a query that doesn't bind -- a typo, a missing permission -- comes back as a
    refusal carrying the engine's message, so the caller can show it.
    """
    # One query, and nothing but a query, before anything is bound: the parse is the
    # engine's own, so "is this a SELECT" is answered by its grammar, not a regex.
    from opteryx.planner import parse_statement

    try:
        _clean_sql, statements = parse_statement(sql)
    except Exception as error:
        if type(error).__module__.startswith("opteryx"):
            return Translation(ok=False, code="invalid", reason=str(error).split("\n")[0])
        raise
    if len(statements) != 1:
        return Translation(ok=False, code="statements", reason="An OData feed is one query; this text has more than one statement.")
    statement = statements[0]
    if not (isinstance(statement, dict) and list(statement.keys()) == ["Query"]):
        return Translation(ok=False, code="not_a_query", reason="Only a SELECT can be an OData feed.")
    # A CTE is spliced into the plan exactly as a view is, under its own name; refusing
    # WITH here is what lets the plan walk read every named boundary as a catalog view.
    if statement["Query"].get("with"):
        return Translation(
            ok=False, code="subquery", reason="This query uses a WITH clause; an OData feed is one read of one dataset."
        )

    try:
        sql_plan = bind_sql(sql, session, visibility_filters)
    except PermissionError as error:
        return Translation(ok=False, code="permission", reason=str(error))
    except Exception as error:  # SqlError and friends: the statement is wrong
        if type(error).__module__.startswith("opteryx"):
            return Translation(ok=False, code="invalid", reason=str(error).split("\n")[0])
        raise

    try:
        relation, params = emit_params(sql_plan)
        expected = plan_signature(sql_plan)
    except Untranslatable as refusal:
        return Translation(ok=False, code=refusal.code, reason=refusal.reason)

    if not allow_virtual and (relation.startswith("$") or relation.count(".") != 2):
        return Translation(
            ok=False, code="no_dataset", reason="This query doesn't read a catalog dataset, so it has no feed."
        )

    try:
        odata_plan = bind_odata(relation, params, session, visibility_filters)
        actual = plan_signature(odata_plan)
    except Untranslatable as refusal:
        return Translation(ok=False, code="not_exact", reason=refusal.reason)
    except Exception:
        return Translation(
            ok=False,
            code="not_exact",
            reason="The OData version of this query didn't check out as the same query.",
        )

    if actual != expected:
        return Translation(
            ok=False,
            code="not_exact",
            reason="The OData version of this query wouldn't return exactly the same rows.",
        )
    return Translation(
        ok=True,
        entity=relation.replace(".", "/"),
        table=relation,
        params=params,
    )
