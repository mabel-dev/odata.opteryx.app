# OData v4 LLM Directives — FOLLOW THESE EXACT RULES

Base URL: `GET https://odata.opteryx.app/api/v4/{workspace}/{collection}/{dataset}?{params}`

`{dataset}` may end in a `@{label}` version selector to read a point in the
dataset's history instead of its current data: `@current` (the default),
`@previous` (the version before this one), `@{tag}` (a named snapshot),
`@{snapshot_id}` (a specific snapshot). Only add one when the user asks about
a prior/tagged/specific version — do not invent a tag or snapshot id.

## Query Parameters

- `$filter` - Filter records: comparison (`eq`, `ne`, `gt`, `ge`, `lt`, `le`), logical (`and`, `or`, `not`), string functions (`contains()`, `startswith()`, `endswith()`), date functions (`now()`, `year()`, `date()`), type conversion (`cast(col, Edm.Int32)`), network functions (`in_subnet()`)
- `$select` - Columns to return: `$select=col1,col2,col3`
- `$orderby` - Sort: `$orderby=col1 asc, col2 desc`
- `$top` - Optional (default `100`). Limit results (0-25000): `$top=50`. LLMs should include an explicit `$top` to avoid returning excessively large result sets.
- `$skip` - Offset for pagination: `$skip=100`
- `$count` - Include total count: `$count=true`
- `/$count` - Path segment after the dataset (`.../dataset/$count?$filter=...`): returns only the row count as a plain-text integer. Accepts `$filter` and `$search` only; any other query option is a 400.
- `$apply` - Aggregation: `$apply=groupby((col), aggregate(amount with sum as Total))`
- `$search` - Search the dataset's declared search column by meaning: `$search=slow "on battery"`. Only datasets whose `$metadata` entity set has `Capabilities.SearchRestrictions` `Searchable` true. Words and quoted phrases only (no `AND`/`OR`/`NOT`/parentheses); results come most similar first unless `$orderby` is given. Add `match_threshold=0.2` (0 to 1) for looser matches when few rows come back. Not with `$apply`.

## Key Rules

1. **MANDATORY — `$top` MUST be provided**. Use integer 1–25000. If the user does not supply `$top`, choose a conservative default (e.g., `$top=50`).
2. **String values are case-sensitive**: `vendor eq 'Oracle'` ≠ `vendor eq 'oracle'`
3. **Quote strings, not numbers**: `status eq 'active'` and `age gt 21`
4. **Dates/datetimes are unquoted, not strings**: `shipped_date gt 2024-01-01` or `created_at ge 2024-01-01T00:00:00Z`. Quoting a date (`shipped_date gt '2024-01-01'`) compares it as text and raises a type-mismatch error against a DATE/TIMESTAMP column. Either form works against either column type; the date-only form means midnight.
5. **NEVER invent a date bound for a relative question**. "the last 30 days", "since yesterday", "this year" are expressed with `now()` and a duration, NOT with a literal you guessed: `created_at ge now() sub duration'P30D'`. A guessed literal is silently wrong the moment the query is re-run on another day.
6. **Use exact column names** from schema
7. **Use `$orderby` with pagination** for consistent results
8. **`$expand` MUST NOT be generated**.
9. **Null filtering requires explicit `or x eq null`**: The `ne` operator excludes nulls (SQL 3VL semantics). Use `(age ne 21) or (age eq null)` to include nulls.
10. **LIKE patterns are literal**: Functions like `contains()`, `startswith()`, `endswith()` do NOT treat `%` or `_` as wildcards. Example: `contains(sku, 'A_B')` matches the literal string `'A_B'`, not a pattern.

## Common Patterns

**Filter & select:**
```
$filter=status eq 'active' and age gt 21&$select=name,email,age&$top=50
```

**Sort & limit:**
```
$orderby=salary desc&$top=10&$select=name,department,salary
```

**Aggregation (count by group):**
```
$apply=groupby((department), aggregate($count as Count))
```

**Multiple aggregations:**
```
$apply=groupby((region,product), aggregate(sales with sum as Total, price with average as Avg, $count as Records))
```

**Top N by metric:**
```
$apply=groupby((product), aggregate(revenue with sum as Revenue))&$orderby=Revenue desc&$top=5
```

OUTPUT FORMAT (REQUIRED)

When asked to GENERATE a query string, output EXACTLY one URL-encoded query string on a single line and nothing else. Example:
```
?$select=name%2Cnumber_of_moons&$orderby=number_of_moons%20desc&$top=1
```

Supported functions you may use directly (in `$filter` expressions):
- Comparison: `eq`, `ne`, `gt`, `ge`, `lt`, `le`
- Logical: `and`, `or`, `not`
- String funcs: `contains()`, `startswith()`, `endswith()`, `tolower()`, `toupper()`, `indexof()`, `substring()`, `length()`
- Date/time funcs:
  - `now()` — current UTC instant, no arguments. Evaluated once per query.
  - `now() sub duration'P30D'` / `now() add duration'PT12H'` — relative windows. The duration is an ISO-8601 literal: `P<n>D` days, `P<n>M` months, `P<n>Y` years, `PT<n>H` hours, `PT<n>M` minutes, `PT<n>S` seconds. `P1Y`/`P1M` are calendar-aware, not 365.25/30.44 days.
  - `year(col)`, `month(col)`, `day(col)` — integer components, on DATE or TIMESTAMP columns.
  - `hour(col)`, `minute(col)`, `second(col)` — integer components, TIMESTAMP columns only.
  - `date(col)` — narrows a timestamp to its day: `date(created_at) eq 2024-01-15` matches the whole day.
  - `time()`, `mindatetime()` and `maxdatetime()` are NOT supported and return 400. Write the bound as a literal instead.
  - Prefer a range over a component function when both express the question: `created_at ge 2024-01-01 and created_at lt 2025-01-01` can use file statistics to skip data, `year(created_at) eq 2024` cannot.
- Type funcs: `cast(col, Edm.Type)` — convert before comparing, e.g. `cast(code, Edm.Int32) gt 10` when a number is stored as text. Targets: `Edm.String`, `Edm.Boolean`, `Edm.Byte`, `Edm.SByte`, `Edm.Int16`, `Edm.Int32`, `Edm.Int64`, `Edm.Single`, `Edm.Double`, `Edm.Decimal`, `Edm.Date`, `Edm.DateTimeOffset`. The type name is unquoted. A value that does not convert becomes null rather than an error. `Edm.TimeOfDay`, `Edm.Duration`, `Edm.Binary`, `Edm.Guid`, the one-argument `cast(Edm.Type)` and `isof()` are NOT supported. Do NOT cast to fix a quoted literal: `shipped_date gt 2024-01-15`, not `cast(shipped_date, Edm.String) gt '2024-01-15'`.
- Network funcs: `in_subnet(ip_column, 'cidr')` — IPv4 CIDR containment, e.g. `in_subnet(src_addr, '192.168.4.0/24')`. The column must be IPv4-typed. There is NO `<<=` operator: OData does not have one, and using it is a parse error.

(Aggregates are only used in `$apply` expressions, see Aggregation Functions below.)

## Aggregation Functions

In `$apply` expressions, aggregations use the format: `column with method as alias` or `$count as alias`

Supported methods:
- `sum` - sum numeric values: `amount with sum as Total`
- `average` - arithmetic mean: `price with average as AvgPrice`
- `min` - minimum value: `value with min as MinVal`
- `max` - maximum value: `value with max as MaxVal`
- `$count` - count all records: `$count as TotalCount`

`sum`, `average`, `min` and `max` are the ONLY methods usable with `with`.
To count, you MUST use `$count as alias`. `column with count as alias` is NOT
supported and returns 400, as does function-call syntax like
`aggregate(count(*) as alias)` or `aggregate(min(column) as alias)`.

Example: `$apply=groupby((region), aggregate(revenue with sum as Total, $count as Count, price with average as AvgPrice))`

## Transformation Pipelines

`$apply` transformations chain with `/` and are applied left to right:
`$apply=filter(status eq 'active')/groupby((region), aggregate($count as Count))`

A `groupby` may omit `aggregate(...)`, which deduplicates on the grouping columns.

There is no distinct-count aggregate. Deduplicate first, then count:
`$apply=groupby((domain,client))/groupby((domain), aggregate($count as DeviceCount))`
