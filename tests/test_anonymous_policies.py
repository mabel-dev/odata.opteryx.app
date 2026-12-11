"""A tokenless request reads under the policies issued to `anonymous`.

authenticate.opteryx adds those policies to every token; a request with no
token never reaches it, and odata is the only service that serves one, so
`require_authentication` reads the same rows (app.auth.anonymous) and makes
them the tokenless caller's `policies` claim. Reads they allow are reported
under GLOBAL_UNAUTHENTICATED_READ_POLICY, as `demo` reads are.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from opteryx_access import ANONYMOUS_PRINCIPAL, GLOBAL_UNAUTHENTICATED_READ_POLICY

from app.auth import anonymous
from app.auth.permissions import anonymous_may_read, get_access_policies_from_claims, read_access


class _Doc:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return dict(self._data)


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.reads = 0

    def collection_group(self, name):
        assert name == "access"
        return self

    def where(self, *, filter):
        assert (filter.field_path, filter.op_string, filter.value) == (
            "principal",
            "==",
            ANONYMOUS_PRINCIPAL,
        )
        return self

    def stream(self):
        self.reads += 1
        return [
            _Doc(f"p{i}", row)
            for i, row in enumerate(self.rows)
            if row["principal"] == ANONYMOUS_PRINCIPAL
        ]


ROWS = [
    {"principal": ANONYMOUS_PRINCIPAL, "role": "reader", "pattern": "opteryx.benchmarks.*"},
    {"principal": ANONYMOUS_PRINCIPAL, "role": "reader", "pattern": "opteryx.coverage.*"},
    {"principal": ANONYMOUS_PRINCIPAL, "role": "writer", "pattern": "opteryx.ops.*"},
]


@pytest.fixture
def store(monkeypatch):
    db = _FakeDb(ROWS)
    monkeypatch.setattr("app.core._get_firestore_client", lambda **kw: db)
    anonymous.invalidate_anonymous_policy_cache()
    yield db
    anonymous.invalidate_anonymous_policy_cache()


def _claims():
    return {"identity": None, "policies": anonymous.anonymous_policy_claim()}


def test_the_claim_is_the_reader_policies_labelled_as_global_reads(store):
    assert anonymous.anonymous_policy_claim() == [
        [GLOBAL_UNAUTHENTICATED_READ_POLICY, "reader", "opteryx.benchmarks.*"],
        [GLOBAL_UNAUTHENTICATED_READ_POLICY, "reader", "opteryx.coverage.*"],
    ]


def test_the_claim_is_cached(store):
    anonymous.anonymous_policy_claim()
    anonymous.anonymous_policy_claim()
    assert store.reads == 1


def test_an_unreadable_store_fails_loudly(monkeypatch):
    monkeypatch.setattr("app.core._get_firestore_client", lambda **kw: None)
    anonymous.invalidate_anonymous_policy_cache()
    with pytest.raises(HTTPException) as raised:
        anonymous.anonymous_policy_claim()
    assert raised.value.status_code == 504


def test_a_tokenless_request_carries_the_anonymous_policies(store):
    from starlette.requests import Request

    from app.auth.deps import require_authentication

    request = Request({"type": "http", "headers": []})
    claims = require_authentication(request, authorization=None)
    assert claims["identity"] is None
    assert claims["policies"] == anonymous.anonymous_policy_claim()
    assert request.state.claims is claims


@pytest.mark.parametrize("relation", ["opteryx.benchmarks.telemetry", "opteryx.coverage.native"])
def test_anonymous_reads_what_was_published_under_the_global_label(store, relation):
    claims = _claims()
    assert anonymous_may_read(claims, relation)
    assert read_access(get_access_policies_from_claims(claims), relation, None) == (
        "reader",
        GLOBAL_UNAUTHENTICATED_READ_POLICY,
    )


@pytest.mark.parametrize(
    "relation", ["opteryx.ops.findings", "opteryx.information_schema.tables", "public.x.y"]
)
def test_anonymous_reads_nothing_else(store, relation):
    assert not anonymous_may_read(_claims(), relation)


def test_demo_is_not_readable(store):
    # `demo` was dropped; the name is reserved and reaches nothing.
    assert not anonymous_may_read(_claims(), "demo.security.cisa_kev")
