# OData v4 LLM Directives — FOLLOW THESE EXACT RULES

Base URL: `GET https://odata.opteryx.app/api/v4/{workspace}/{collection}/{dataset}?{params}`

This service only reads data. To run SQL, use the jobs API: https://jobs.opteryx.app/LLM_INSTRUCTIONS.md

## Before you write a query

- **Authentication**: send `Authorization: Bearer <access token>`. The `public` workspace needs no token. Get a token from `https://authenticate.opteryx.app/token` with the `client_credentials` grant; it is short-lived, so get a new one on a `401`. Never put a token in the URL.
- **Find datasets**: `GET https://odata.opteryx.app/api/v4/` lists the datasets the caller can read. Each entry's `url` is the path to query.
- **Get the schema**: `GET .../{dataset}/$metadata` returns the column names and types as XML (do not ask for JSON). Read it before writing a query. If you cannot, ask the user for the column names.
- **Read a job's results**: `GET https://odata.opteryx.app/api/v4/job/{execution_id}` serves the results of a jobs API query the caller submitted, with the same query options except `$search`. `409` means the job has not finished or it failed; `410` means the results have expired.

`{dataset}` may end in a `@{label}` version selector to read a point in the
dataset's history instead of its current data: `@current` (the default),
`@previous` (the version before this one), `@{tag}` (a named snapshot),
`@{snapshot_id}` (a specific snapshot). Only add one when the user asks about
a prior/tagged/specific version — do not invent a tag or snapshot id.

## Query Parameters

- `$filter` - Filter records: comparison (`eq`, `ne`, `gt`, `ge`, `lt`, `le`), logical (`and`, `or`, `not`), string functions (`contains()`, `startswith()`, `endswith()`), date functions (`now()`, `year()`, `date()`), type conversion (`cast(col, Edm.Int32)`), network functions (`in_subnet()`), values inside JSON (`json_value()`)
- `$select` - Columns to return: `$select=col1,col2,col3`
- `$orderby` - Sort: `$orderby=col1 asc, col2 desc`
- `$top` - Rows to return, from 0 to 100000: `$top=50`. The service defaults to `5000`, but always send one (rule 1).
- `$skip` - Offset for pagination: `$skip=100`. To read page after page, follow `@odata.nextLink` instead (rule 7).
- `$count` - Include the number of matching rows as `@odata.count`: `$count=true`. With `$top=0` it returns the count and no rows.
- `$compute` - Add calculated columns: `$compute=price mul quantity as Total`. The new column can be used in `$select`, `$filter` and `$orderby`. Not with `$apply`; see Transformation Pipelines.
- `$format` - `csv`, `jsonl` or `parquet` return the rows as a file. Omit it for JSON. Without `$top`, these return up to the 100000 maximum, not 5000 rows.
- `/$count` - Path segment after the dataset (`.../dataset/$count?$filter=...`): returns only the row count as a plain-text integer. Accepts `$filter` and `$search` only; any other query option is a 400.
- `$apply` - Aggregation: `$apply=groupby((col), aggregate(amount with sum as Total))`
- `$search` - Search the dataset's indexed text: `$search=slow battery`. Only datasets whose `$metadata` entity set has `Capabilities.SearchRestrictions` `Searchable` true. If a column has a `Custom.TextIndex` annotation, it finds rows holding any of the words (`fail*` for words starting with `fail`), best match first: use the exact words, names or codes to find. Otherwise it searches by meaning, most similar first; add `match_threshold=0.2` (0 to 1) for looser matches when few rows come back (refused with a text index). Words and quoted phrases only (no `AND`/`OR`/`NOT`/parentheses). `$orderby` replaces the ranking. Not with `$apply`.

## Key Rules

1. **MANDATORY — `$top` MUST be provided**. Use an integer from 1 to 100000, or 0 to get only a count. If the user does not supply `$top`, choose a conservative default (e.g., `$top=50`).
2. **String values are case-sensitive**: `vendor eq 'Oracle'` ≠ `vendor eq 'oracle'`
3. **Quote strings, not numbers**: `status eq 'active'` and `age gt 21`
4. **Dates/datetimes are unquoted, not strings**: `shipped_date gt 2024-01-01` or `created_at ge 2024-01-01T00:00:00Z`. Quoting a date (`shipped_date gt '2024-01-01'`) compares it as text and raises a type-mismatch error against a DATE/TIMESTAMP column. Either form works against either column type; the date-only form means midnight.
5. **NEVER invent a date bound for a relative question**. "the last 30 days", "since yesterday", "this year" are expressed with `now()` and a duration, NOT with a literal you guessed: `created_at ge now() sub duration'P30D'`. A guessed literal is silently wrong the moment the query is re-run on another day.
6. **Use exact column names** from schema
7. **Page by following `@odata.nextLink`**. If the response has one, there are more rows: request that link next, exactly as given, resolved against `https://odata.opteryx.app`, until a response has none. No `$orderby` is needed: rows come in a fixed order, and every page reads the same version of the data. If a response has the header `X-Truncated: true` and no link, there are more rows but no way to order them: add `$orderby` on a column that uniquely identifies a row. If you read only some of the rows, say so in your answer.
8. **`$expand` MUST NOT be generated**. It is not supported and returns 501. To combine datasets, use SQL through the jobs API.
9. **Null filtering requires explicit `or x eq null`**: The `ne` operator excludes nulls (SQL 3VL semantics). Use `(age ne 21) or (age eq null)` to include nulls.
10. **LIKE patterns are literal**: Functions like `contains()`, `startswith()`, `endswith()` do NOT treat `%` or `_` as wildcards. Example: `contains(sku, 'A_B')` matches the literal string `'A_B'`, not a pattern.
11. **Escape a quote by doubling it**: `name eq 'O''Brien'`.
12. **Send each query option once**. A repeated option returns 400.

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

## Output Format (required when asked for a query string)

When asked to GENERATE a query string, output EXACTLY one URL-encoded query string on a single line and nothing else. Example:
```
?$select=name%2Cnumber_of_moons&$orderby=number_of_moons%20desc&$top=1
```

Supported functions you may use directly (in `$filter` expressions):
- Comparison: `eq`, `ne`, `gt`, `ge`, `lt`, `le`
- Logical: `and`, `or`, `not`
- Lists: `in`, e.g. `name in ('Mars','Venus')`
- Arithmetic: `add`, `sub`, `mul`, `div`, `mod`
- String funcs: `contains()`, `startswith()`, `endswith()`, `tolower()`, `toupper()`, `indexof()`, `substring()`, `length()`, `concat()`, `trim()`. `matchesPattern()` is NOT supported.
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
- JSON funcs: `json_value(column, 'path')` — reads one value out of JSON held in a text or JSON column, e.g. `json_value(details, '$.request.status') eq 'failed'`. An Opteryx extension, not standard OData.
  - Path: starts with `$`, then `.key`, `[n]` (from 0) or `["quoted-key"]`: `'$.hops[0].ip'`, `'$["commit-sha"]'`. No wildcards or negative positions (400).
  - The result is ALWAYS text. Quote what you compare it with, or cast it: `cast(json_value(details, '$.bytes'), Edm.Int64) gt 1000`. `json_value(details, '$.bytes') gt 1000` is a 400.
  - A missing key, a JSON null, a null column and text that isn't JSON all give null.
  - To sort or group by it, name it first: `$compute=json_value(details, '$.status') as Status&$orderby=Status`, or see Transformation Pipelines. `$orderby=json_value(...)` and `groupby((json_value(...)))` are 400s.
  - It reads and parses the whole column, and file statistics cannot skip data for it. Add a filter on an ordinary column (a date, say) when there is one. Prefer it to `contains()` on JSON text, which also matches the same characters in other keys.
  - There is NO `->`, `->>`, `json_extract()` or `json_query()` in OData.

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

To group by a calculated value, calculate it inside `$apply`:
`$apply=compute(year(created_at) as Year)/groupby((Year), aggregate($count as Count))`
`$apply=compute(json_value(details, '$.status') as Status)/groupby((Status), aggregate($count as Count))`

A `groupby` may omit `aggregate(...)`, which deduplicates on the grouping columns.

There is no distinct-count aggregate. Deduplicate first, then count:
`$apply=groupby((domain,client))/groupby((domain), aggregate($count as DeviceCount))`

## Errors

The body is `{"error": {"code": ..., "message": ...}}`. An empty `value` list with a `200` means the query ran and matched nothing.

- `400` - the query is wrong. `message` says why; fix that and try again.
- `401` - the token is missing, invalid or expired. Get a new one.
- `403` - the user may not read this dataset. Stop and tell them.
- `404` - no such dataset, tag or previous version. Check the path against the service document.
- `501` - the option is not supported. Write the query another way.
- `503` - the dataset could not be read, or the platform is in maintenance. Try again later.
