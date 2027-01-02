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

Owner-only workspaces: the whole of the `opteryx` system workspace is hidden by
the same rule from anyone who does not hold `owner` there -- left out of the
listings, `information_schema` included, unless `include_hidden=true`, and
still read by name under whatever grants the caller has. Deliberately so for
its published (public READ) datasets too: queryable by anyone, listed to no
non-owner. Owning a single asset anywhere in it lifts the hide -- that caller
is an owner of the workspace -- and to them it is an ordinary workspace,
where only `_` names are hidden. Its fieldnotes (`Custom.Fieldnotes`) follow the
workspace: a published one still opens by URL, but is listed to no non-owner.
"""

from __future__ import annotations

from fastapi import Request

HIDDEN_PREFIX = "_"

# The query option that lists hidden names too. Not `$`-prefixed: OData reserves
# those for system query options, and custom options must not start with `$`.
INCLUDE_HIDDEN_PARAMETER = "include_hidden"

_TRUE = {"1", "true", "yes", "on"}

# Workspaces hidden in full from every caller who is not an owner there.
OWNER_ONLY_WORKSPACES = frozenset({"opteryx"})

OWNER_ROLE = "owner"


def owned_owner_only_workspaces(policies: list, identity: str | None) -> frozenset:
    """The OWNER_ONLY_WORKSPACES the caller holds `owner` in, anywhere in them.

    Roles are `opteryx_access.workspace_roles` (implicit grants, then issued
    policies), the same reading `information_schema` is offered from. An
    anonymous caller holds no issued role in a workspace, so owns none.
    """
    from opteryx_access import workspace_roles

    from app.auth.permissions import grants_from_policies

    grants = grants_from_policies(policies)
    return frozenset(
        workspace
        for workspace in OWNER_ONLY_WORKSPACES
        if OWNER_ROLE in workspace_roles(workspace, identity, grants)
    )


def is_hidden(resource: str, owned_workspaces: frozenset | set = frozenset()) -> bool:
    """Whether `resource` (`workspace.collection.dataset`) is under a hidden name.

    `owned_workspaces` are the OWNER_ONLY_WORKSPACES the caller owns; any other
    owner-only workspace is hidden in full.
    """
    segments = resource.split(".")
    if segments[0] in OWNER_ONLY_WORKSPACES and segments[0] not in owned_workspaces:
        return True
    return any(segment.startswith(HIDDEN_PREFIX) for segment in segments[1:])


def include_hidden(request: Request) -> bool:
    """Whether the request asked for hidden names to be listed."""
    params = getattr(request, "query_params", None) or {}
    value = params.get(INCLUDE_HIDDEN_PARAMETER)
    return value is not None and value.strip().lower() in _TRUE


def drop_hidden(
    datasets: list, request: Request, owned_workspaces: frozenset | set = frozenset()
) -> list:
    """`datasets` without the hidden ones, unless the request asked for them."""
    if include_hidden(request):
        return datasets
    return [
        dataset for dataset in datasets if not is_hidden(dataset.resource, owned_workspaces)
    ]


def drop_hidden_fieldnotes(
    fieldnotes: list[dict], request: Request, owned_workspaces: frozenset | set = frozenset()
) -> list[dict]:
    """`fieldnotes` without those of a workspace hidden in full from the caller,
    unless the request asked for hidden names. Otherwise a hidden workspace
    would still be listed, holding nothing but its published fieldnotes."""
    if include_hidden(request):
        return fieldnotes
    return [note for note in fieldnotes if not is_hidden(note["workspace"], owned_workspaces)]
