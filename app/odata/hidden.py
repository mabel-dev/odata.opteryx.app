"""Hidden names: a collection or dataset whose name starts with `_` is not listed.

A listing rule, NOT a permission. A hidden dataset is read exactly as any other
-- by name, under the same grants -- and is named wherever lineage names it. It
is only left out of the two catalog listings (the service document and the
service-wide `$metadata`) unless the request asks for it with
`include_hidden=true`, which Studio's "Hidden" catalog category sends.

The rule is on the NAME, so every consumer agrees without reading anything: the
convention is the declaration. Only the segments after the workspace count -- a
workspace name cannot start with `_` (opteryx-access refuses it) -- and the
virtual `information_schema` is never hidden.
"""

from __future__ import annotations

from fastapi import Request

HIDDEN_PREFIX = "_"

# The query option that lists hidden names too. Not `$`-prefixed: OData reserves
# those for system query options, and custom options must not start with `$`.
INCLUDE_HIDDEN_PARAMETER = "include_hidden"

_TRUE = {"1", "true", "yes", "on"}


def is_hidden(resource: str) -> bool:
    """Whether `resource` (`workspace.collection.dataset`) is under a hidden name."""
    return any(segment.startswith(HIDDEN_PREFIX) for segment in resource.split(".")[1:])


def include_hidden(request: Request) -> bool:
    """Whether the request asked for hidden names to be listed."""
    params = getattr(request, "query_params", None) or {}
    value = params.get(INCLUDE_HIDDEN_PARAMETER)
    return value is not None and value.strip().lower() in _TRUE


def drop_hidden(datasets: list, request: Request) -> list:
    """`datasets` without the hidden ones, unless the request asked for them."""
    if include_hidden(request):
        return datasets
    return [dataset for dataset in datasets if not is_hidden(dataset.resource)]
