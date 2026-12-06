"""Row-level visibility of `platform.*`, as this service wires it.

The RULE -- any signed-in caller reads `platform.*`, every row filtered to their
billing account, data_admin / opteryx_runner / xb500 exempt -- is declared once in
opteryx-access and tested there. What is pinned here is only this service's part:
which claims it hands the library, and that what it reports matches what the
engine enforces.

Opteryx leaves relations absent from `visibility_filters` UNFILTERED, so the
assertions that matter are that a filter is always present for a non-exempt
caller and that it is keyed on the caller's `billing_account` claim alone.
"""

from fnmatch import fnmatchcase

from opteryx_access import DENY_ALL_ACCOUNT
from opteryx_access import EVERY_ACCOUNT
from opteryx_access import PLATFORM_READ_POLICY
from opteryx_access import ROW_FILTERED_NAMESPACE

from app.auth.permissions import (
    DATA_ADMIN_ENTITLEMENT,
    billing_account_from_claims,
    entitlements_from_claims,
    get_access_policies_from_claims,
    read_access,
    visibility_filters_for_caller,
)

SCOPED = {"identity": "u", "billing_account": "acme"}

TENANT_RELATIONS = (
    "platform.billing.charges_daily",
    "platform.billing.charges_daily_by_workspace",
    "platform.billing.charges_daily_by_actor",
    # What the views above expand to. Views run with the caller's rights, so
    # these have to be readable too or the views 403.
    "platform.billing.charges_daily_metered",
    "platform.billing.charges_daily_storage",
    "platform.billing.usage_daily_by_workspace",
    "platform.billing.usage_daily_by_actor",
    "platform.billing.events",
)


def _predicate(claims):
    return visibility_filters_for_caller(claims).get(ROW_FILTERED_NAMESPACE)


def test_every_platform_relation_is_covered_by_the_filter():
    for relation in TENANT_RELATIONS:
        assert fnmatchcase(relation, ROW_FILTERED_NAMESPACE), relation


def test_account_is_scoped_to_the_callers_own_account():
    assert _predicate(SCOPED) == [[("billing_account", "Eq", "acme")], [("billing_account", "Eq", EVERY_ACCOUNT)]]


def test_the_filter_reads_the_billing_account_claim_not_sub():
    """`billing_account_from_claims` falls back to `sub` for METERING. The filter
    must not: an identity named like a tenant's account would read its rows."""
    claims = {"identity": "acme", "sub": "acme"}
    assert _predicate(claims) == [[("billing_account", "Eq", DENY_ALL_ACCOUNT)], [("billing_account", "Eq", EVERY_ACCOUNT)]]


def test_unknown_account_denies_rather_than_leaking():
    for claims in (
        {"identity": "u", "billing_account": None},
        {"identity": None, "billing_account": None},
        {},
    ):
        assert _predicate(claims) == [[("billing_account", "Eq", DENY_ALL_ACCOUNT)], [("billing_account", "Eq", EVERY_ACCOUNT)]]


def test_data_admin_is_exempt_whichever_way_the_claim_is_shaped():
    for claims in (
        {"identity": "b", "billing_account": "opteryx", "entitlement": "user_admin,data_admin"},
        {"identity": "b", "billing_account": "opteryx", "entitlements": ["data_admin"]},
        {"identity": "b", "billing_account": None, "entitlement": "urn:opteryx:entitlement:data_admin"},
    ):
        assert visibility_filters_for_caller(claims) == {}


def test_other_entitlements_do_not_grant_exemption():
    claims = {"identity": "u", "billing_account": "acme", "entitlement": "user_admin"}
    assert _predicate(claims) == [[("billing_account", "Eq", "acme")], [("billing_account", "Eq", EVERY_ACCOUNT)]]
    assert DATA_ADMIN_ENTITLEMENT not in entitlements_from_claims(claims)


def test_platform_jobs_are_exempt_by_identity_not_account():
    assert visibility_filters_for_caller({"identity": "xb500", "billing_account": "opteryx"}) == {}
    assert _predicate({"identity": "joocer", "billing_account": "opteryx"}) == [[("billing_account", "Eq", "opteryx")], [("billing_account", "Eq", EVERY_ACCOUNT)]]


def test_no_policies_are_appended_to_the_token():
    """`platform` and `public` are the library's implicit grants, which the
    engine applies itself; the session gets the token's policies and nothing more."""
    assert get_access_policies_from_claims({"identity": "u", "policies": []}) == []


def test_a_signed_in_caller_reads_every_platform_relation():
    for relation in TENANT_RELATIONS:
        assert read_access([], relation, "u") == ("reader", PLATFORM_READ_POLICY), relation


def test_an_anonymous_caller_reads_no_platform_relation():
    for relation in TENANT_RELATIONS:
        assert read_access([], relation, None) is None, relation


def test_an_issued_policy_is_reported_ahead_of_the_platform_floor():
    policies = [{"pattern": "platform.*", "role": "owner", "policy": "pol-1"}]
    assert read_access(policies, "platform.billing.events", "joocer") == ("owner", "pol-1")


def test_billing_account_comes_from_its_own_claim():
    """Many users bill to one account, so the account is carried explicitly rather
    than inferred from identity."""
    claims = {"sub": "bastian", "identity": "bastian", "billing_account": "acme"}
    assert billing_account_from_claims(claims) == "acme"


def test_scope_is_never_read_as_a_billing_account():
    """Regression: `scope` is an OAuth permission list, not a tenant identity."""
    assert billing_account_from_claims({"sub": "bastian", "scope": "opteryx"}) == "bastian"
    assert billing_account_from_claims({"sub": "bastian", "scope": "read,write"}) == "bastian"
    claims = {"sub": "bastian", "scope": "opteryx", "billing_account": "acme"}
    assert billing_account_from_claims(claims) == "acme"


def test_absent_account_bills_to_the_caller_themselves():
    """An unscoped individual bills to themselves, not to the house account — which
    is exactly what platform.billing.attribution resolves them to."""
    assert billing_account_from_claims({"sub": "bastian"}) == "bastian"
    assert billing_account_from_claims({"sub": "bastian", "billing_account": None}) == "bastian"


def test_unidentifiable_caller_yields_no_account():
    assert billing_account_from_claims({}) is None
    assert billing_account_from_claims({"sub": None}) is None
    assert billing_account_from_claims({"sub": "   "}) is None
    assert billing_account_from_claims({"billing_account": ["acme"]}) is None
