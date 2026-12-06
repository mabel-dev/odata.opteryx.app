"""Permission handling utilities.

This module provides utilities for converting and handling permissions
between JWT format and Opteryx format.
"""

from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

from opteryx_shared_services.logging import get_logger

logger = get_logger()

# WHO MAY READ WHAT IS NOT DECIDED IN THIS SERVICE. Every allow/deny below is
# answered by opteryx-access -- the library the query engine's own gate is
# answered from -- so the listing, the per-dataset metadata and the query can
# never disagree about a caller. That includes the anonymous surface: what a
# caller with no Authorization header may read (the `demo` workspace, see
# `opteryx_access.UNAUTHENTICATED_WORKSPACE`) is an implicit grant in the
# library, not an allowlist here. This module only converts claims into the
# library's inputs and reports the library's answer in OData's terms.


# Entitlement that lifts row-level filtering entirely. Declared in opteryx-access
# with the rest of the `platform.*` rule; re-exported for the routes gated on it.
from opteryx_access import DATA_ADMIN_ENTITLEMENT  # noqa: E402,F401

# Some consumers namespace entitlements (authorize.opteryx uses
# "urn:opteryx:entitlement:user_admin"); the issuer currently emits them bare. Accept
# either so this does not silently stop matching if the issuer starts namespacing.
_ENTITLEMENT_URN_PREFIX = "urn:opteryx:entitlement:"


def entitlements_from_claims(claims: Dict[str, Any]) -> set:
    """Extract the caller's entitlements as a set of bare names.

    The identity store holds these as a list (`entitlements: ["user_admin",
    "data_admin"]`) but the issuer flattens them into a single comma-delimited
    `entitlement` claim. Both shapes are accepted, as is the plural key.

    Splitting on the delimiter is safe here: entitlements are multi-valued by
    definition, so a delimiter is unambiguous. The billing account is not — it has its
    own single-valued claim and is never parsed out of a delimited string.
    """
    raw = claims.get("entitlement") or claims.get("entitlements") or ()

    if isinstance(raw, str):
        values = [v for v in raw.replace(",", " ").split() if v]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(v).strip() for v in raw if str(v).strip()]
    else:
        logger.warning(f"Ignoring entitlement claim of unexpected type {type(raw).__name__}")
        return set()

    return {
        v[len(_ENTITLEMENT_URN_PREFIX) :] if v.startswith(_ENTITLEMENT_URN_PREFIX) else v
        for v in values
    }


def billing_account_from_claims(claims: Dict[str, Any]) -> Optional[str]:
    """Extract the caller's billing account from the JWT `billing_account` claim.

    This used to read `scope`. It must not: `scope` is an OAuth permission list,
    written by register.opteryx as comma-separated permission words, and reading it
    as a tenant identity billed every self-service user to whatever value happened to
    be sitting there — in practice the literal "opteryx", which is simultaneously the
    house account and the name of the system workspace, so billing rows read as though
    the workspace were the payer. The issuer now emits the account as its own claim.

    A single value by definition: a caller bills to one account or to none. There is
    nothing to split and nothing to disambiguate, which is the point of the separate
    claim — the old multi-valued `scope` was silently unbillable.

    Falls back to `sub` when the claim is absent: a caller with no explicit account
    bills to themselves rather than to the house account. Note this puts identities
    and tenant account names in one namespace — a `sub` equal to a tenant's account
    name would inherit that tenant's billing rows through the Eq visibility filter.

    Returns:
        The billing account, or None if the token carries neither claim.
    """
    billing_account = claims.get("billing_account")
    if billing_account is None:
        billing_account = claims.get("sub")

    if billing_account is None:
        return None
    if not isinstance(billing_account, str):
        logger.warning(
            f"Ignoring billing account of unexpected type {type(billing_account).__name__}"
        )
        return None

    billing_account = billing_account.strip()
    return billing_account or None


# `platform.*` (billing, usage, audit) is NOT decided here either. Any signed-in
# caller may read it -- an implicit floor grant in opteryx-access, so it reaches
# the engine's own gate, views and the relations they expand to alike -- and its
# rows are filtered to the caller's billing account by
# `opteryx_access.visibility_filters`. This service only supplies the inputs.


def visibility_filters_for_caller(claims: Dict[str, Any]) -> Dict[str, Any]:
    """The engine's `visibility_filters=` for this caller, as opteryx-access rules.

    The account is the token's `billing_account` claim and nothing else -- not
    the `sub` fallback `billing_account_from_claims` uses for metering, which
    would let an identity that happens to share a tenant's account name read
    that tenant's rows. A missing claim yields the deny-all filter, never `{}`.
    """
    from opteryx_access import visibility_filters

    return visibility_filters(
        identity=claims.get("identity"),
        billing_account=claims.get("billing_account"),
        entitlements=entitlements_from_claims(claims),
    )


def convert_policies_for_opteryx(policies: Optional[list]) -> List[Dict[str, str]]:
    """Convert JWT "policies" claim to Opteryx access_policies format.

    Accepts policies in various formats:
      - list of dicts: [{"id": ..., "role": "reader", "pattern": "benchmarks.*"}, ...]
      - list of lists/tuples: [[policy_id, role, pattern], ...]

    Returns:
        list: List of dicts in Opteryx format with "pattern", "role", and
              "policy" (the policy id, or None if the input format doesn't
              carry one) keys. Returns empty list if policies is None or empty.
    """
    if not policies:
        return []

    access_policies = []

    try:
        for p in policies:
            # dict format
            if isinstance(p, dict):
                role = p.get("role")
                pattern = p.get("pattern") or p.get("workspace") or p.get("resource")
                policy_id = p.get("id")
                if role and pattern:
                    access_policies.append({"pattern": pattern, "role": role, "policy": policy_id})
            # list/tuple format: [id, role, pattern, ...]
            elif isinstance(p, (list, tuple)) and len(p) >= 3:
                policy_id = p[0]
                role = p[1]
                pattern = p[2]
                if role and pattern:
                    access_policies.append({"pattern": pattern, "role": role, "policy": policy_id})
            # legacy/two-element tuples (role, pattern)
            elif isinstance(p, (list, tuple)) and len(p) == 2:
                role = p[0]
                pattern = p[1]
                if role and pattern:
                    access_policies.append({"pattern": pattern, "role": role, "policy": None})
    except Exception as exc:
        logger.warning(f"Failed to convert policies to Opteryx format: {exc}. Policies: {policies}")
        return []

    return access_policies


def get_access_policies_from_claims(claims: Dict[str, Any]) -> List[Dict[str, str]]:
    """Extract and convert JWT "policies" claim to Opteryx access policies.

    This function DOES NOT mutate the provided `claims` dict; it converts
    the token's "policies" claim on-the-fly and returns Opteryx-format
    access policies.

    Args:
        claims: JWT claims dict containing policies

    Returns:
        list: Access policies in Opteryx format

    Examples:
        >>> claims = {"policies": [["id", "reader", "public.*"]], "identity": "user@example.com"}
        >>> get_access_policies_from_claims(claims)
        [{"pattern": "public.*", "role": "reader"}]
    """
    policies = claims.get("policies", [])
    return convert_policies_for_opteryx(policies)


def role_allows_read(role: Optional[str]) -> bool:
    """Whether a role string permits reading -- asked of opteryx-access."""
    from opteryx_access import action_allowed_for_role

    if not role:
        return False
    return action_allowed_for_role(role.lower(), "READ")


def grants_from_policies(policies: List[Dict[str, str]]) -> list:
    """The caller's issued policies as opteryx-access `Grant`s.

    Patterns pass through `_pattern_for_matching`, so a bare-workstream pattern
    covers that workstream's relations here exactly as it always has.
    """
    from opteryx_access import parse_policy_claim

    return parse_policy_claim(
        {
            "policies": [
                {"role": p["role"], "pattern": _pattern_for_matching(p["pattern"])}
                for p in policies
                if p.get("pattern") and p.get("role")
            ]
        }
    )


def read_access(
    policies: List[Dict[str, str]],
    relation: str,
    identity: Optional[str],
    grants: Optional[list] = None,
) -> Optional[Tuple[str, Optional[str]]]:
    """`(role, policy)` under which `identity` may read `relation`, or None.

    THE decision for every catalog object this service lists or describes, and
    it is opteryx-access's: `can_perform_action` says whether, and only then is
    the answer described -- by the implicit grant that decided it and that
    grant's label (`implicit_access`), or else by the first issued policy that
    covers the relation. `identity` None is an anonymous caller.

    `grants` is `grants_from_policies(policies)`, passed by a caller deciding
    many relations so it is converted once.
    """
    from opteryx_access import can_perform_action
    from opteryx_access import implicit_access

    if grants is None:
        grants = grants_from_policies(policies)
    if not can_perform_action(grants, relation, "READ", identity=identity):
        return None
    # Reported in the order the library decides: capping implicit grants, then
    # issued policies, then the floor (`platform.*`) that only adds READ.
    implicit = implicit_access(relation, identity, include_floor=False)
    if implicit is not None:
        held, label = implicit
        return held.role, label
    issued = read_grant_for_relation(policies, relation)
    if issued is not None:
        return issued
    floor = implicit_access(relation, identity)
    if floor is not None:
        held, label = floor
        return held.role, label
    return None


def without_anonymous_policies(
    policies: List[Dict[str, str]], anonymous_policies: List[Dict[str, str]]
) -> List[Dict[str, str]]:
    """`policies` less every entry that is one of the policies issued to `anonymous`.

    authenticate.opteryx adds the anonymous policies to every token it mints, as
    bare `[role, pattern]` pairs indistinguishable from the caller's own grants.
    What is left here is what the caller holds in their own right, so a relation
    `read_access` allows under `policies` but not under this was reached only
    because it is published to everyone -- the service document labels it so.

    Matched on (role, pattern), the only things the token carries. A grant the
    caller was issued on exactly a published pattern is removed with it; that
    only relabels a relation anyone may read anyway.
    """
    published = {
        (p.get("role"), _pattern_for_matching(p["pattern"]))
        for p in anonymous_policies
        if p.get("role") and p.get("pattern")
    }
    if not published:
        return policies
    return [
        p
        for p in policies
        if not (
            p.get("pattern")
            and (p.get("role"), _pattern_for_matching(p["pattern"])) in published
        )
    ]


def anonymous_may_read(claims: Dict[str, Any], relation: str) -> bool:
    """Whether a caller with no credentials at all may read `relation`.

    `claims` are the tokenless caller's, as `require_authentication` built them:
    their `policies` are the policies issued to `anonymous` (see
    app.auth.anonymous). Without them only `demo` would be readable.
    """
    return read_access(get_access_policies_from_claims(claims), relation, None) is not None


def _pattern_for_matching(pattern: str) -> str:
    """Normalise a policy pattern to something matchable against a full relation name.

    A pattern with no dot names a whole workstream rather than a relation —
    `convert_policies_for_opteryx` derives patterns from a policy's `workspace` field
    when it has no `pattern` field, which yields exactly that shape. Expanding it to
    `<workstream>.*` keeps those grants working; without it they would match no
    three-part relation name at all.
    """
    return pattern if "." in pattern else f"{pattern}.*"


def workstream_from_pattern(pattern: str) -> str:
    """The workstream a policy pattern can reach — everything before the first dot.

    This is deliberately a SUPERSET of what the policy grants: `opteryx.ops.findings`
    reaches into the `opteryx` workstream but grants only one relation within it. Use
    it to decide which workspaces to *fetch* from the catalog, never to decide whether
    the caller may see a given dataset — `read_grant_for_relation` does that.
    """
    return pattern.split(".", 1)[0]


def accessible_workstreams(policies: List[Dict[str, str]]) -> set:
    """The set of workstreams any of `policies` reaches into (a superset — see above)."""
    return {
        workstream_from_pattern(p["pattern"])
        for p in policies
        if p.get("pattern") and p.get("role")
    }


def virtual_information_schema_role(
    policies: List[Dict[str, str]],
    workstream: str,
    name: str,
    entitlements: Optional[List[str]] = None,
    *,
    identity: Optional[str],
) -> Optional[str]:
    """The role under which `<workstream>.information_schema.<name>` is offered to a
    caller holding `policies`, or None when it is not offered to them at all.

    Each virtual table has a required action (`VIRTUAL_INFORMATION_SCHEMA_ACTIONS`
    - the one the engine gates its rows on), and the table is offered where the
    caller holds a role in the workspace that confers it. Whether a role confers
    an action is asked of opteryx-access, the library the engine's own gate is
    answered from, so the listing cannot offer a table the query would return
    empty, nor withhold one it would fill.

    The roles held in the workspace are `opteryx_access.workspace_roles`:
    implicit grants first (the caller's own `personal`, `public`/`samples` for
    any signed-in caller, `demo` for everyone), then issued policies -- a role on
    one relation counting as a role held in its workstream. That is the right
    grain for deciding which tables to OFFER: a caller who owns one dataset
    there can see that dataset's triggers, so the triggers table has rows for
    them, while the engine decides row by row what is in it.

    The role reported is the FIRST qualifying one in that order, as
    `read_grant_for_relation` reports the first qualifying grant.
    """
    from opteryx_access import workspace_roles
    from opteryx_access.actions import action_allowed_for_role

    from app.odata.virtual_datasets import VIRTUAL_INFORMATION_SCHEMA_ACTIONS

    action = VIRTUAL_INFORMATION_SCHEMA_ACTIONS.get(name)
    if action is None:
        return None

    for role in workspace_roles(workstream, identity, grants_from_policies(policies)):
        if action_allowed_for_role(role, action):
            return role

    # An entitlement confers the action without a role: `automation_admin::public`
    # is AUTOMATE on `public.*`, held by an account no policy can grant it to.
    # Resolved by opteryx-access, the same library the engine's gate is answered
    # from, so this offers exactly the tables that query would fill. Reported as
    # `entitlement`, which is deliberately not a role name.
    if entitlements:
        from opteryx_access import entitlement_permits_workspace_action
        from opteryx_access import resolve_entitlements

        for entitlement in resolve_entitlements(entitlements):
            if entitlement_permits_workspace_action(entitlement, workstream, action):
                return "entitlement"
    return None


def visible_virtual_information_schema(
    policies: List[Dict[str, str]],
    workstream: str,
    entitlements: Optional[List[str]] = None,
    *,
    identity: Optional[str],
) -> List[Tuple[str, str]]:
    """Every virtual information_schema table offered in `workstream` to a caller
    holding `policies`, as `(name, role)` in registry order."""
    from app.odata.virtual_datasets import VIRTUAL_INFORMATION_SCHEMA_TABLES

    offered = []
    for name in VIRTUAL_INFORMATION_SCHEMA_TABLES:
        role = virtual_information_schema_role(
            policies, workstream, name, entitlements=entitlements, identity=identity
        )
        if role is not None:
            offered.append((name, role))
    return offered


def read_grant_for_relation(
    policies: List[Dict[str, str]], relation: str
) -> Optional[Tuple[str, Optional[str]]]:
    """The first read-capable ISSUED policy covering `relation`, as `(role, policy_id)`.

    Reporting, not deciding: `read_access` asks opteryx-access whether the read
    is allowed, then uses this to say which policy allowed it. It matches with
    the library's own `resource_matches` -- the whole relation name, normalized
    the same way on every platform -- so the policy named is one the engine's
    gate would also have matched. Matching on anything less (e.g. collapsing the
    pattern to its workstream) would let a grant on one relation disclose every
    relation beside it.
    """
    from opteryx_access import resource_matches

    for policy in policies:
        role = policy.get("role")
        pattern = policy.get("pattern")
        if not role or not pattern or not role_allows_read(role):
            continue
        if resource_matches(relation, _pattern_for_matching(pattern)):
            return role, policy.get("policy")
    return None
