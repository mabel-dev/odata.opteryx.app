import datetime as dt
import re
from dataclasses import dataclass
from dataclasses import field
from typing import List as ListType
from typing import Optional
from typing import Tuple
from uuid import UUID

DURATION_PATTERN = re.compile(r"([+-])?P(\d+Y)?(\d+M)?(\d+D)?(?:T(\d+H)?(\d+M)?(\d+(?:\.\d+)?S)?)?")


def _literal_text(value) -> str:
    """A literal's value as text: string literals hold UTF-8 bytes."""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


_REGEX_SPECIAL = re.compile(r"[\\.^$|?*+()\[\]{}]")


def _case_folded_operand(node, text: str):
    """`x` when `node` is LOWER(x) and `text` is lower case, or UPPER(x) and upper.

    Then matching `text` in `node` is matching it in `x` ignoring case. None when
    `node` isn't a case fold, or the text's case means it has to be kept."""
    from opteryx.expression import NodeType

    if node.node_type != NodeType.FUNCTION or len(node.parameters or ()) != 1:
        return None
    if (node.value == "LOWER" and text == text.lower()) or (
        node.value == "UPPER" and text == text.upper()
    ):
        return node.parameters[0]
    return None


def try_parse_iso(value):
    """Try to parse a string/bytes value as ISO datetime.

    Uses Opteryx's parse_iso function to convert ISO-parseable strings to datetime.
    Returns the parsed datetime if successful, otherwise returns None.
    """
    if not isinstance(value, (str, bytes)):
        return None

    try:
        from opteryx.compiled.functions.timestamp import parse_iso as c_parse_iso

        # c_parse_iso requires bytes; OData literal text arrives as str.
        if isinstance(value, str):
            value = value.encode("utf-8")
        return c_parse_iso(value)
    except (ValueError, TypeError, ImportError):
        return None


# The grammar accepts up to 12 fractional-second digits (Edm precision allows
# them), but the engine stores microseconds and parse_iso reads at most 6. A
# literal with more used to fail parsing silently and fall back to a string,
# which surfaced as a string-vs-timestamp mismatch telling the caller to drop
# quotes they never wrote.
_FRACTIONAL_SECONDS = re.compile(r"\d{2}:\d{2}:\d{2}\.(\d+)")
_MAX_FRACTIONAL_DIGITS = 6


def _reject_excess_precision(text: str, kind: str) -> None:
    match = _FRACTIONAL_SECONDS.search(text)
    if match and len(match.group(1)) > _MAX_FRACTIONAL_DIGITS:
        from .exceptions import LiteralValueException

        raise LiteralValueException(
            f"Invalid {kind} literal `{text}`: at most {_MAX_FRACTIONAL_DIGITS} "
            "fractional-second digits (microseconds) are supported."
        )


@dataclass(frozen=True)
class _Node:
    """Base class for all AST nodes. Can override to_opteryx_node to customize conversion."""

    def to_opteryx_node(self, arena):
        """Convert to Opteryx node. Override in subclasses for specific behavior."""
        raise NotImplementedError(f"to_opteryx_node not implemented for {type(self).__name__}")


@dataclass(frozen=True)
class Identifier(_Node):
    name: str
    namespace: Tuple[str, ...] = field(default_factory=tuple)

    def full_name(self):
        return ".".join(self.namespace + (self.name,))

    def to_opteryx_node(self, arena):
        """Convert to Opteryx LogicalColumn."""
        from opteryx.expression import NodeType
        from opteryx.compiled.structures.expressions import LogicalColumn

        # LogicalColumn constructor: (node_type, source_column, ...)
        return LogicalColumn(NodeType.IDENTIFIER, self.name, arena=arena)


@dataclass(frozen=True)
class Attribute(_Node):
    owner: _Node
    attr: str


###############################################################################
# Literals
###############################################################################
@dataclass(frozen=True)
class _Literal(_Node):
    pass

    @property
    def py_val(self):
        raise NotImplementedError()


@dataclass(frozen=True)
class Null(_Literal):
    @property
    def py_val(self) -> None:
        return None

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        return Literal(value=None, type=NULL, arena=arena)


@dataclass(frozen=True)
class Integer(_Literal):
    val: str

    @property
    def py_val(self) -> int:
        return int(self.val)

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        return Literal(value=self.py_val, type=INT64, arena=arena)


@dataclass(frozen=True)
class Float(_Literal):
    val: str

    @property
    def py_val(self) -> float:
        return float(self.val)

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        return Literal(value=self.py_val, type=FLOAT64, arena=arena)


@dataclass(frozen=True)
class Boolean(_Literal):
    val: str

    @property
    def py_val(self) -> bool:
        return self.val.lower() == "true"

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        return Literal(value=self.py_val, type=BOOLEAN, arena=arena)


@dataclass(frozen=True)
class String(_Literal):
    val: str

    @property
    def py_val(self) -> str:
        return self.val

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        return Literal(value=self.val.encode("utf-8"), type=VARCHAR, arena=arena)


@dataclass(frozen=True)
class Geography(_Literal):
    val: str

    def wkt(self):
        return self.val


@dataclass(frozen=True)
class Date(_Literal):
    val: str

    @property
    def py_val(self) -> dt.date:
        return dt.date.fromisoformat(self.val)

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR
        from opteryx.types.timestamps._datetime_conversion import date_to_int64_days

        # Try to parse ISO string to datetime for proper filtering
        parsed = try_parse_iso(self.val)
        if parsed is not None:
            # DATE literals must be encoded as int32 days-since-epoch, matching
            # how Opteryx's own CAST(... AS DATE) folding stores them.
            return Literal(value=date_to_int64_days(parsed), type=DATE, arena=arena)
        # Fallback to string if parsing fails
        return Literal(value=self.val.encode("utf-8"), type=VARCHAR, arena=arena)


@dataclass(frozen=True)
class Time(_Literal):
    val: str

    @property
    def py_val(self) -> dt.time:
        return dt.time.fromisoformat(self.val)

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        # Try to parse ISO string to datetime for proper filtering
        parsed = try_parse_iso(self.val)
        if parsed is not None:
            # A TIME literal holds microseconds since midnight.
            from opteryx.types.timestamps._datetime_conversion import time_to_int64_us

            if isinstance(parsed, dt.datetime):
                parsed = parsed.time()
            return Literal(value=time_to_int64_us(parsed), type=TIME(), arena=arena)
        _reject_excess_precision(self.val, "time")
        # Fallback to string if parsing fails
        return Literal(value=self.val.encode("utf-8"), type=VARCHAR, arena=arena)


@dataclass(frozen=True)
class DateTime(_Literal):
    val: str

    @property
    def py_val(self) -> dt.datetime:
        parsed = try_parse_iso(self.val)
        if parsed is None:
            raise ValueError(f"Invalid ISO datetime literal: {self.val!r}")
        return parsed

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR
        from opteryx.types.timestamps._datetime_conversion import timestamp_to_int64_us

        # Try to parse ISO string to datetime for proper filtering
        parsed = try_parse_iso(self.val)
        if parsed is not None:
            # TIMESTAMP literals must be encoded as int64 microseconds-since-epoch,
            # matching how Opteryx's own CAST(... AS TIMESTAMP) folding stores them.
            return Literal(value=timestamp_to_int64_us(parsed), type=TIMESTAMP(), arena=arena)
        _reject_excess_precision(self.val, "datetime")
        # Fallback to string if parsing fails
        return Literal(value=self.val.encode("utf-8"), type=VARCHAR, arena=arena)


@dataclass(frozen=True)
class Duration(_Literal):
    val: str

    @property
    def py_val(self) -> dt.timedelta:
        sign, years, months, days, hours, minutes, seconds = self.unpack()

        # Initialize days to 0 if None
        num_days = float(days or 0)

        # Approximate conversion, adjust as necessary for more precision
        num_days += float(years or 0) * 365.25  # Average including leap years
        num_days += float(months or 0) * 30.44  # Average month length

        delta = dt.timedelta(
            days=num_days,
            hours=float(hours or 0),
            minutes=float(minutes or 0),
            seconds=float(seconds or 0),
        )
        if sign and sign == "-":
            delta = -1 * delta
        return delta

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        # INTERVAL literals are a (months, microseconds) pair in Opteryx, not a
        # timedelta -- the same physical-encoding contract the DATE and TIMESTAMP
        # literals above follow. A timedelta here reached the expression compiler
        # and failed there with "interval: element must be a (months, us) tuple",
        # which made `now() sub duration'P30D'` -- the whole point of having a
        # clock -- unusable.
        #
        # Splitting years/months into the months half rather than approximating
        # them as 365.25/30.44 days is also what makes `P1Y` mean a calendar year:
        # month arithmetic is calendar-aware in the engine, day arithmetic is not.
        return Literal(value=self.interval_val, type=INTERVAL, arena=arena)

    @property
    def interval_val(self) -> Tuple[int, int]:
        """This duration as Opteryx's ``(months, microseconds)`` pair."""
        sign, years, months, days, hours, minutes, seconds = self.unpack()

        whole_months = int(years or 0) * 12 + int(months or 0)
        microseconds = round(
            (
                float(days or 0) * 86400
                + float(hours or 0) * 3600
                + float(minutes or 0) * 60
                + float(seconds or 0)
            )
            * 1_000_000
        )
        if sign == "-":
            return -whole_months, -microseconds
        return whole_months, microseconds

    def unpack(
        self,
    ) -> Tuple[
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
        Optional[str],
    ]:
        """
        Returns:
            ``(sign, years, months, days, hours, minutes, seconds)``
        """

        match = DURATION_PATTERN.fullmatch(self.val)
        if not match:
            raise ValueError(f"Could not unpack Duration with value {self.val}")

        sign, years, months, days, hours, minutes, seconds = match.groups()

        _years = years[:-1] if years else None
        _months = months[:-1] if months else None
        _days = days[:-1] if days else None
        _hours = hours[:-1] if hours else None
        _minutes = minutes[:-1] if minutes else None
        _seconds = seconds[:-1] if seconds else None

        return sign, _years, _months, _days, _hours, _minutes, _seconds


@dataclass(frozen=True)
class GUID(_Literal):
    val: str

    @property
    def py_val(self) -> UUID:
        return UUID(self.val)


@dataclass(frozen=True)
class List(_Literal):
    val: ListType[_Literal]

    @property
    def py_val(self) -> list:
        return [v.py_val for v in self.val]

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

        # Convert each element to a node, then extract Python values
        element_nodes = [item.to_opteryx_node(arena) for item in self.val]
        value_list = tuple(node.value for node in element_nodes)

        # Determine the element type (all elements should have the same type)
        element_types = {node.type for node in element_nodes}
        element_type = element_types.pop() if len(element_types) == 1 else VARCHAR

        return Literal(value=value_list, type=ARRAY(element_type), arena=arena)


###############################################################################
# Arithmetic
###############################################################################
@dataclass(frozen=True)
class _BinOpToken(_Node):
    pass


@dataclass(frozen=True)
class Add(_BinOpToken):
    pass


@dataclass(frozen=True)
class Sub(_BinOpToken):
    pass


@dataclass(frozen=True)
class Mult(_BinOpToken):
    pass


@dataclass(frozen=True)
class Div(_BinOpToken):
    pass


@dataclass(frozen=True)
class Mod(_BinOpToken):
    pass


@dataclass(frozen=True)
class BinOp(_Node):
    op: _BinOpToken
    left: _Node
    right: _Node

    def to_opteryx_node(self, arena):
        """Convert a binary arithmetic expression to an Opteryx BINARY_OPERATOR node."""
        from opteryx.compiled.structures.expressions import BinaryOperator

        left_node = self.left.to_opteryx_node(arena)
        right_node = self.right.to_opteryx_node(arena)

        op_map = {
            "Add": "Plus",
            "Sub": "Minus",
            "Mult": "Multiply",
            "Div": "Divide",
            "Mod": "Modulo",
        }

        op_name = op_map.get(type(self.op).__name__)
        if op_name is None:
            raise ValueError(f"Unknown binary operator: {type(self.op).__name__}")

        return BinaryOperator(value=op_name, left=left_node, right=right_node, arena=arena)


###############################################################################
# Comparison
###############################################################################
@dataclass(frozen=True)
class _Comparator(_Node):
    pass


@dataclass(frozen=True)
class Eq(_Comparator):
    pass


@dataclass(frozen=True)
class NotEq(_Comparator):
    pass


@dataclass(frozen=True)
class Lt(_Comparator):
    pass


@dataclass(frozen=True)
class LtE(_Comparator):
    pass


@dataclass(frozen=True)
class Gt(_Comparator):
    pass


@dataclass(frozen=True)
class GtE(_Comparator):
    pass


@dataclass(frozen=True)
class In(_Comparator):
    pass


def _refuse_uncast_json_value(node: _Node, other: _Node) -> None:
    """Refuse json_value() against a number, boolean or date, saying what cast to write.

    json_value() returns text, so the engine refuses this too, but its message shows
    the SQL json_value() becomes, which the caller never wrote.
    """
    if not (isinstance(node, Call) and node.func.name == "json_value"):
        return
    if isinstance(other, List):
        other = other.val[0]
    edm_type = {
        Integer: "Edm.Int64",
        Float: "Edm.Double",
        Boolean: "Edm.Boolean",
        Date: "Edm.Date",
        DateTime: "Edm.DateTimeOffset",
    }.get(type(other))
    if edm_type is None:
        return

    from .exceptions import JsonPathException

    call = "json_value(...)"
    if isinstance(node.args[0], Identifier) and isinstance(node.args[1], String):
        path = node.args[1].val.replace("'", "''")
        call = f"json_value({node.args[0].full_name()}, '{path}')"
    raise JsonPathException(
        f"json_value() returns text, so it cannot be compared with `{other.val}` as it is. "
        f"Cast it first: `cast({call}, {edm_type})`."
    )


@dataclass(frozen=True)
class Compare(_Node):
    comparator: _Comparator
    left: _Node
    right: _Node

    def to_opteryx_node(self, arena):
        _refuse_uncast_json_value(self.left, self.right)
        _refuse_uncast_json_value(self.right, self.left)

        from opteryx.expression import NodeType
        from opteryx.compiled.structures.expressions import Comparison
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.compiled.structures.expressions import Or
        from opteryx.compiled.structures.expressions import UnaryOperator

        left_node = self.left.to_opteryx_node(arena)
        right_node = self.right.to_opteryx_node(arena)

        # Check if comparing to NULL - convert to IS NULL / IS NOT NULL unary operators
        if right_node.node_type == NodeType.LITERAL and str(right_node.type) == "NULL":
            if isinstance(self.comparator, Eq):
                return UnaryOperator(value="IsNull", centre=left_node, arena=arena)
            elif isinstance(self.comparator, NotEq):
                return UnaryOperator(value="IsNotNull", centre=left_node, arena=arena)

        # Special-case IN: expand `col IN (a,b,c)` into `col = a OR col = b OR col = c`
        if isinstance(self.comparator, In) and isinstance(self.right, List):
            # Build equality comparisons for each element
            element_nodes = [elem.to_opteryx_node(arena) for elem in self.right.val]
            eq_nodes = [
                Comparison(value="Eq", left=left_node, right=en, arena=arena)
                for en in element_nodes
            ]

            # Fold into a chain of ORs
            if not eq_nodes:
                # Empty IN () should return a constant-false literal, not col = false
                from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

                return Literal(value=False, type=BOOLEAN, arena=arena)

            result = eq_nodes[0]
            for en in eq_nodes[1:]:
                result = Or(value="Or", left=result, right=en, arena=arena)
            return result

        # Map comparator types to operator names
        comparator_map = {
            "Eq": "Eq",
            "NotEq": "NotEq",
            "Lt": "Lt",
            "LtE": "LtEq",
            "Gt": "Gt",
            "GtE": "GtEq",
            # "In" handled specially above
        }

        op_name = comparator_map.get(type(self.comparator).__name__)
        if op_name is None:
            raise ValueError(f"Unknown comparator: {type(self.comparator).__name__}")

        return Comparison(value=op_name, left=left_node, right=right_node, arena=arena)


###############################################################################
# Boolean ops
###############################################################################
@dataclass(frozen=True)
class _BoolOpToken(_Node):
    pass


@dataclass(frozen=True)
class And(_BoolOpToken):
    pass


@dataclass(frozen=True)
class Or(_BoolOpToken):
    pass


@dataclass(frozen=True)
class BoolOp(_Node):
    op: _BoolOpToken
    left: _Node
    right: _Node

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import And as AndExpression
        from opteryx.compiled.structures.expressions import Or as OrExpression

        op_map = {
            "And": (AndExpression, "And"),
            "Or": (OrExpression, "Or"),
        }

        result = op_map.get(type(self.op).__name__)
        if result is None:
            raise ValueError(f"Unknown boolean operator: {type(self.op).__name__}")

        op_class, op_value = result
        left_node = self.left.to_opteryx_node(arena)
        right_node = self.right.to_opteryx_node(arena)

        return op_class(value=op_value, left=left_node, right=right_node, arena=arena)


###############################################################################
# Unary ops
###############################################################################
@dataclass(frozen=True)
class _UnaryOpToken(_Node):
    pass


@dataclass(frozen=True)
class Not(_UnaryOpToken):
    pass


@dataclass(frozen=True)
class USub(_UnaryOpToken):
    pass


@dataclass(frozen=True)
class UnaryOp(_Node):
    op: _UnaryOpToken
    operand: _Node

    def to_opteryx_node(self, arena):
        from opteryx.compiled.structures.expressions import Not as NotExpression

        if isinstance(self.op, Not):
            operand_node = self.operand.to_opteryx_node(arena)
            return NotExpression(centre=operand_node, arena=arena)
        else:
            raise ValueError(f"Unknown unary operator: {type(self.op).__name__}")


###############################################################################
# Function calls
###############################################################################
@dataclass(frozen=True)
class NamedParam(_Node):
    name: Identifier
    param: _Node


# The OData v4 date component functions that Opteryx answers through EXTRACT.
# The OData spelling is also the EXTRACT part name, so the mapping is the identity
# and this stays a set rather than a dict.
_ODATA_DATE_PARTS = frozenset({"year", "month", "day", "hour", "minute", "second"})

# OData v4 datetime functions this service does not implement, mapped to the
# nearest thing a caller can write instead. See the refusal in Call.to_opteryx_node.
_UNSUPPORTED_DATETIME_FUNCTIONS = {
    "time": "compare the timestamp column directly, or use hour()/minute()/second()",
    "mindatetime": "write the lower bound as a literal, e.g. 1900-01-01T00:00:00Z",
    "maxdatetime": "write the upper bound as a literal, e.g. 2999-12-31T23:59:59Z",
}


# cast(expr, Edm.X) targets (OData v4 §5.1.1.10.1), mapped to the Opteryx type
# the CAST node produces. Each is the inverse of app/odata/edm_types.py for that
# Edm type, so a cast result is declared back to the caller as the type they
# asked for.
CAST_TARGETS = {
    "Edm.String": "VARCHAR",
    "Edm.Boolean": "BOOLEAN",
    "Edm.Byte": "UINT8",
    "Edm.SByte": "INT8",
    "Edm.Int16": "INT16",
    "Edm.Int32": "INT32",
    "Edm.Int64": "INT64",
    "Edm.Single": "FLOAT32",
    "Edm.Double": "FLOAT64",
    "Edm.Decimal": "DECIMAL",
    "Edm.Date": "DATE",
    "Edm.DateTimeOffset": "TIMESTAMP",
}

# Edm types that are valid cast targets in the standard but that this service
# cannot produce, mapped to what a caller can write instead.
_UNSUPPORTED_CAST_TARGETS = {
    # Opteryx cannot narrow a TIMESTAMP to a TIME ("CAST TIMESTAMP64 -> TIME is
    # not supported"), and a string cast would be the only other source.
    "Edm.TimeOfDay": "compare the timestamp column directly, or use hour()/minute()/second()",
    # Opteryx has no cast into INTERVAL from any type.
    "Edm.Duration": "write the interval as a literal, e.g. duration'P30D'",
    # Binary columns are served as plain strings (see app/odata/edm_types.py), so
    # an Edm.Binary result would be declared base64 and delivered as raw bytes.
    "Edm.Binary": "compare against the column as Edm.String",
    "Edm.Guid": "compare against the column as Edm.String",
}

# The lookup is case-insensitive: a caller who wrote `edm.int32` meant Edm.Int32
# and nothing else, and messages still quote the canonical spelling.
_CAST_TARGET_NAMES = {name.lower(): name for name in (*CAST_TARGETS, *_UNSUPPORTED_CAST_TARGETS)}


def _cast_target(type_arg: "_Node") -> str:
    """The Opteryx type for cast()'s type argument, or raise naming what to write.

    The standard spells the type as a bare qualified name (`Edm.Int32`). A quoted
    name is accepted too: some clients still send the pre-v4 `'Edm.Int32'` form,
    and there is nothing else it could mean.
    """
    from .exceptions import CastTargetException

    if isinstance(type_arg, Identifier):
        type_name = type_arg.full_name()
    elif isinstance(type_arg, String):
        type_name = type_arg.val
    else:
        raise CastTargetException(
            "The second argument to cast() must be a type name, e.g. cast(price, Edm.Int32)."
        )

    canonical = _CAST_TARGET_NAMES.get(type_name.lower())
    if canonical in CAST_TARGETS:
        return CAST_TARGETS[canonical]
    if canonical in _UNSUPPORTED_CAST_TARGETS:
        raise CastTargetException(
            f"cast() to {canonical} is not supported by this service. "
            f"Instead, {_UNSUPPORTED_CAST_TARGETS[canonical]}."
        )
    raise CastTargetException(
        f"cast() cannot produce '{type_name}'. "
        f"Supported target types: {', '.join(CAST_TARGETS)}."
    )


# One hop of a json_value() path: `.key`, `[0]`, `['any key']` or `["any key"]`.
# Inside a quoted key a backslash escapes a quote or another backslash.
_JSON_PATH_HOP = re.compile(
    r"""\.(?P<name>[^\W\d]\w*)
      | \[(?P<index>0|[1-9][0-9]*)\]
      | \['(?P<single>(?:[^'\\]|\\['"\\])*)'\]
      | \["(?P<double>(?:[^"\\]|\\['"\\])*)"\]""",
    re.VERBOSE,
)
_JSON_PATH_ESCAPE = re.compile(r"\\(.)")


def _json_pointer(path: str) -> str:
    """The RFC 6901 pointer for a json_value() path, or raise naming the bad part.

    `$.hops[0]['commit-sha']` -> `/hops/0/commit-sha`. Opteryx's `->>` reads its
    operand as a path of its own, in which `a.b` is two hops, unless it starts with
    `/`: then it is a pointer, whose only syntax is the `/` and `~` escaped here. So
    whatever a key holds, it reaches the engine as that key and nothing else.
    """
    from .exceptions import JsonPathException

    def refuse(problem: str):
        raise JsonPathException(
            f"Invalid json_value() path `{path}`: {problem}. Write a path like `$.node`, "
            '`$.hops[0].ip` or `$["commit-sha"]`.'
        )

    if not path.startswith("$"):
        refuse("it must start with `$`")
    if path == "$":
        refuse("it must name a key or an array index after `$`")

    pointer = ""
    position = 1
    while position < len(path):
        hop = _JSON_PATH_HOP.match(path, position)
        if hop is None:
            refuse(f"cannot read `{path[position:]}` at character {position + 1}")
        key = hop[hop.lastgroup]
        if hop.lastgroup in ("single", "double"):
            key = _JSON_PATH_ESCAPE.sub(r"\1", key)
        pointer += "/" + key.replace("~", "~0").replace("/", "~1")
        position = hop.end()
    return pointer


# A key `->` and `->>` read as that one key: no `.` or leading `/`, which they take as
# syntax, and no `-1` or `01`, which they could take as a position in an array.
_JSON_PLAIN_KEY = re.compile(r"0|[1-9][0-9]*|[^\W\d][\w-]*")


def _json_plain_keys(path: str) -> Optional[ListType[str]]:
    """The keys of a json_value() path, or None if any of them is not a plain one."""
    keys = [
        key.replace("~1", "/").replace("~0", "~") for key in _json_pointer(path)[1:].split("/")
    ]
    return keys if all(_JSON_PLAIN_KEY.fullmatch(key) for key in keys) else None


@dataclass(frozen=True)
class Call(_Node):
    func: Identifier
    args: ListType[_Node]

    def to_opteryx_node(self, arena):
        from opteryx.expression import NodeType
        from opteryx.compiled.structures.expressions import BinaryOperator
        from opteryx.compiled.structures.expressions import Cast
        from opteryx.compiled.structures.expressions import Comparison
        from opteryx.compiled.structures.expressions import Function
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.compiled.structures.expressions import Not as NotExpression

        # Get function name
        func_name = self.func.name

        # cast(expr, Edm.X) -> CAST(expr AS <opteryx type>). Handled before the
        # arguments are converted: the type name parses as an Identifier, and
        # converting it would turn `Edm.Int32` into a reference to a column `Int32`.
        #
        # The one-argument form casts the current instance ($it) to a derived
        # entity type. This service's entity types have no derived types, so it is
        # refused rather than treated as a no-op that silently matches everything.
        if func_name == "cast":
            from .exceptions import CastTargetException

            if len(self.args) == 1:
                raise CastTargetException(
                    "cast() with one argument casts the entity to a derived type, and "
                    "this service's entity types have none. Pass the property to cast "
                    "as well, e.g. cast(price, Edm.Int32)."
                )
            target = _cast_target(self.args[1])
            parameters = None
            if target == "DECIMAL":
                # Edm.Decimal carries no precision/scale here, and the runtime CAST
                # node needs both; this is the engine's own default for a bare
                # DECIMAL, stated rather than left implicit.
                from opteryx.types.logical_type import INT64

                parameters = [Literal(value=18, type=INT64, arena=arena), Literal(value=6, type=INT64, arena=arena)]
            # TRY_, because OData defines a failed cast as null (§5.1.1.10.1), not
            # an error. A plain CAST fails the whole query on the first value it
            # cannot convert -- one empty string in a text column of numbers -- and
            # that DataError surfaced as a 500.
            return Cast(
                left=self.args[0].to_opteryx_node(arena), value=f"TRY_{target}", parameters=parameters, arena=arena
            )

        # json_value(column, '$.path') ->
        #     (CASE WHEN column IS JSON THEN CAST(column AS VARCHAR) END) ->> '/path'
        #
        # `->>` fails the whole query on the first row that is not JSON, so those rows
        # are made null before it reads them. The CASE has to be around the column, not
        # around the extraction: the engine merges two extractions from one column into
        # one step that runs ahead of the expression holding them, CASE included.
        #
        # The CAST is for VARIANT columns, which CASE cannot return; on a text column it
        # does nothing.
        if func_name == "json_value":
            from opteryx.compiled.structures.expressions import Case
            from opteryx.compiled.structures.expressions import ExtractionOperator
            from opteryx.compiled.structures.expressions import UnaryOperator
            from opteryx.types.logical_type import VARCHAR

            from .exceptions import JsonPathException

            column, path = self.args
            if not isinstance(column, Identifier):
                raise JsonPathException(
                    "The first argument to json_value() must be a column name, "
                    "e.g. json_value(labels, '$.node')."
                )
            if not isinstance(path, String):
                raise JsonPathException(
                    "The second argument to json_value() must be a quoted path, "
                    "e.g. json_value(labels, '$.node')."
                )
            pointer = _json_pointer(path.val).encode("utf-8")
            document = Case(
                conditions=[
                    UnaryOperator(value="IsJsonValue", centre=column.to_opteryx_node(arena), arena=arena)
                ],
                results=[
                    Cast(left=column.to_opteryx_node(arena), value="VARCHAR", parameters=None, arena=arena)
                ],
                else_result=None,
                arena=arena,
            )
            return ExtractionOperator(
                value="LongArrow",
                left=document,
                right=Literal(value=pointer, type=VARCHAR, arena=arena),
                arena=arena,
            )

        # Convert arguments to Opteryx nodes
        arg_nodes = [arg.to_opteryx_node(arena) for arg in self.args]

        # Handle 'not' function as a NOT operator
        if func_name == "not" and len(arg_nodes) == 1:
            return NotExpression(centre=arg_nodes[0], arena=arena)

        # Handle indexof specially - needs parameter swap and adjustment
        # OData: indexof(string, substring) returns 0-based index, -1 if not found
        # SQL: POSITION(substring IN string) returns 1-based index, 0 if not found
        # Conversion: POSITION(substring, string) - 1
        if func_name == "indexof" and len(arg_nodes) == 2:
            # Swap parameters: indexof(string, substring) → POSITION(substring, string)
            string_node = arg_nodes[0]
            substring_node = arg_nodes[1]

            # Create POSITION(substring, string) call
            position_call = Function(value="POSITION", parameters=[substring_node, string_node], arena=arena)

            # Subtract 1 to convert from 1-based to 0-based (POSITION(...) - 1)
            from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

            return BinaryOperator(
                value="Minus",
                left=position_call,
                right=Literal(value=1, type=INT64, arena=arena),
                arena=arena,
            )

        # Handle substring specially - OData is 0-based, SQL is 1-based
        # OData: substring(string, start, length) where start is 0-based
        # SQL: SUBSTRING(string, start, length) where start is 1-based
        # Conversion: SUBSTRING(string, start+1, length)
        if func_name == "substring" and len(arg_nodes) >= 2:
            string_node = arg_nodes[0]
            start_node = arg_nodes[1]

            # Add 1 to start position to convert from 0-based to 1-based
            from opteryx.types.logical_type import ARRAY, BOOLEAN, DATE, FLOAT64, INT64, INTERVAL, NULL, TIME, TIMESTAMP, VARCHAR

            adjusted_start = BinaryOperator(
                value="Plus",
                left=start_node,
                right=Literal(value=1, type=INT64, arena=arena),
                arena=arena,
            )

            # Build parameter list with adjusted start
            params = [string_node, adjusted_start]
            if len(arg_nodes) > 2:  # If length is provided
                params.append(arg_nodes[2])

            return Function(value="SUBSTRING", parameters=params, arena=arena)

        # now() -> the query's wall clock, as Edm.DateTimeOffset (OData v4 §5.1.1.7).
        # Opteryx spells this NOW(); the planner folds it to a single timestamp per
        # plan (see opteryx.planner.expression_traits), so every row in a query sees
        # the same instant rather than the clock drifting mid-scan.
        #
        # Without a clock a caller has no way to express a relative window --
        # "the last 30 days" has to be written as a hardcoded literal range, which
        # is silently wrong the moment the query is reused on another day.
        if func_name == "now" and not arg_nodes:
            return Function(value="NOW", parameters=[], arena=arena)

        # year/month/day/hour/minute/second(temporal) -> EXTRACT(part, temporal).
        # Opteryx has no YEAR()/MONTH()/... function of its own: the part name is a
        # VARCHAR argument to a single EXTRACT function. These were previously mapped
        # name-for-name onto functions that do not exist, so every one of them reached
        # the binder and failed there with "FUNCTION 'YEAR' has no function_ref".
        if func_name in _ODATA_DATE_PARTS and len(arg_nodes) == 1:
            from opteryx.types.logical_type import VARCHAR

            return Function(
                value="EXTRACT",
                parameters=[Literal(value=func_name.encode("utf-8"), type=VARCHAR, arena=arena), arg_nodes[0]],
                arena=arena,
            )

        # date(timestamp) -> the date part, as Edm.Date. Opteryx spells this as a
        # cast rather than a function -- DATE is a type name there, and DATE(x) is
        # refused outright ("DATE is a type name, not a function").
        if func_name == "date" and len(arg_nodes) == 1:
            return Cast(left=arg_nodes[0], value="DATE", parameters=None, arena=arena)

        # The remaining OData v4 datetime functions have no Opteryx equivalent, and
        # are refused HERE rather than being handed to the binder as a function name
        # it has never heard of -- that failure surfaces as
        # "FUNCTION 'TIME' has no function_ref - not bound", which tells a caller
        # nothing about what to write instead.
        #
        #   time(x)         Opteryx cannot narrow a TIMESTAMP to a TIME at all
        #                   ("CAST TIMESTAMP64 -> TIME is not supported").
        #   mindatetime()   the extreme values of Edm.DateTimeOffset, whose range is
        #   maxdatetime()   not the range of Opteryx's TIMESTAMP64, so a literal
        #                   substitute would quietly mean something else.
        if func_name in _UNSUPPORTED_DATETIME_FUNCTIONS:
            from .exceptions import UnsupportedFunctionException

            raise UnsupportedFunctionException(
                func_name, _UNSUPPORTED_DATETIME_FUNCTIONS[func_name]
            )

        # in_subnet(ip_column, 'cidr') -> IPv4 CIDR containment.
        # Opteryx spells this `addr <<= '10.0.0.0/8'`, whose canonical operator name
        # is IPContainedBy (see opteryx-core operator_catalog). OData has no
        # containment operator of its own, so this is an Opteryx extension -- without
        # it callers fall back on startswith() prefix matching, which is only exact
        # on byte boundaries (/8, /16, /24).
        #
        # The left operand must be an IPV4 (or integer) column: the binder keys
        # IPContainedBy on (INTEGER, VARCHAR), because an IPv4 address is held as its
        # 32-bit value. A VARCHAR address column is a bind-time type error here, not
        # something this layer silently casts.
        if func_name == "in_subnet" and len(arg_nodes) == 2:
            from opteryx.types.logical_type import VARCHAR

            ip_node, cidr_node = arg_nodes
            if cidr_node.node_type == NodeType.LITERAL and cidr_node.type != VARCHAR:
                from .exceptions import ArgumentTypeException

                raise ArgumentTypeException(
                    "in_subnet",
                    expected_type="a quoted CIDR string, e.g. '192.168.4.0/24'",
                )
            return Comparison(value="IPContainedBy", left=ip_node, right=cidr_node, arena=arena)

        # The search text matches literally, but the engine's LIKE has no escape
        # character, so text holding `%` or `_` cannot become a LIKE pattern.
        if func_name in ("contains", "startswith", "endswith") and len(arg_nodes) == 2:
            col_node, text_node = arg_nodes
            if text_node.node_type == NodeType.LITERAL:
                text = _literal_text(text_node.value)
                # tolower(col) searched for lower-case text (or toupper for upper) is
                # a case-insensitive match on col itself. Each function call in an OR
                # counts towards the engine's limit of 16 lazy-evaluation guards, so a
                # search across 18 columns was refused; a comparison doesn't count.
                folded = _case_folded_operand(col_node, text)
                if "%" not in text and "_" not in text:
                    # The LIKE that SQL would spell, which $translate compares against
                    pattern = {
                        "contains": f"%{text}%",
                        "startswith": f"{text}%",
                        "endswith": f"%{text}",
                    }[func_name]
                    if pattern == "%":
                        # The engine reads LIKE '%' as IS NOT NULL, so a `not` around it
                        # would match the null rows. '%%' means the same and is left alone.
                        pattern = "%%"
                    like = Literal(value=pattern.encode("utf-8"), type=text_node.type, arena=arena)
                    return Comparison(
                        value="Like" if folded is None else "ILike",
                        left=col_node if folded is None else folded,
                        right=like,
                        arena=arena,
                    )
                if func_name == "startswith":
                    return Function(value="_STARTS_WITH", parameters=arg_nodes, arena=arena)
                if func_name == "endswith":
                    return Function(value="_ENDS_WITH", parameters=arg_nodes, arena=arena)
                # contains(field, 'a_b') -> field RLIKE 'a_b', regex characters escaped.
                # The engine's (?i) is ASCII-only, so other text keeps its tolower().
                regex = _REGEX_SPECIAL.sub(r"\\\g<0>", text)
                if folded is not None and text.isascii():
                    col_node, regex = folded, f"(?i){regex}"
                rlike = Literal(value=regex.encode("utf-8"), type=text_node.type, arena=arena)
                return Comparison(value="RLike", left=col_node, right=rlike, arena=arena)

        # For all other functions, create a function call node
        # Map OData function names to SQL/Opteryx function names
        sql_func_name = func_name.upper()  # Default: uppercase the function name

        # Explicit mappings for OData functions → Opteryx functions
        odata_to_sql_functions = {
            "tolower": "LOWER",
            "toupper": "UPPER",
            "length": "LENGTH",
            # indexof handled specially above (parameter swap + 0-based adjustment)
            # substring handled specially above (0-based → 1-based start position)
            "concat": "CONCAT",
            "trim": "TRIM",
            # year/month/day/hour/minute/second handled specially above (EXTRACT),
            # now() and date() likewise -- Opteryx has no function of those names.
            "round": "ROUND",
            "floor": "FLOOR",
            "ceiling": "CEIL",  # Note: SQL uses CEIL, not CEILING
        }

        sql_func_name = odata_to_sql_functions.get(func_name, sql_func_name)

        return Function(value=sql_func_name, parameters=arg_nodes, arena=arena)


@dataclass(frozen=True)
class VariantJsonValue(Call):
    """json_value() over a column known to be VARIANT. The parser never makes one:
    see `ODataExpressionParser`, which knows the columns' types.

    column->'a'->>'b', with no guard: every value a VARIANT holds is JSON. The engine
    reads that shape, and only that shape, from the columns Parquet shredded the path
    into. The guarded form, or a `/a/b` pointer, has it render and parse every document.
    """

    def to_opteryx_node(self, arena):
        column, path = self.args
        keys = _json_plain_keys(path.val) if isinstance(path, String) else None
        if keys is None:
            return super().to_opteryx_node(arena)

        from opteryx.compiled.structures.expressions import ExtractionOperator
        from opteryx.compiled.structures.expressions import Literal
        from opteryx.types.logical_type import VARCHAR

        node = column.to_opteryx_node(arena)
        for position, key in enumerate(keys, start=1):
            node = ExtractionOperator(
                value="LongArrow" if position == len(keys) else "Arrow",
                left=node,
                right=Literal(value=key.encode("utf-8"), type=VARCHAR, arena=arena),
                arena=arena,
            )
        return node


###############################################################################
# Collections
###############################################################################
@dataclass(frozen=True)
class _CollectionOperator(_Node):
    pass


@dataclass(frozen=True)
class Any(_CollectionOperator):
    pass


@dataclass(frozen=True)
class All(_CollectionOperator):
    pass


@dataclass(frozen=True)
class Lambda(_Node):
    identifier: Identifier
    expression: _Node


@dataclass(frozen=True)
class CollectionLambda(_Node):
    owner: _Node
    operator: _CollectionOperator
    lambda_: Optional[Lambda]
