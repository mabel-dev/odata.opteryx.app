"""app.catalog_resolver: a workspace's stored catalog secret, and its Google account."""

from types import SimpleNamespace

import app.catalog_resolver as catalog_resolver
import pytest
from opteryx_catalog.security import kms


def test_a_nested_secret_is_not_left_in_the_binding(monkeypatch):
    stored = {"aws": {"region": "eu-west-2", "access-key-id": "AKIDEXAMPLE"}}
    binding = SimpleNamespace(
        kind="iceberg",
        config=stored,
        auth_mode="stored",
        ciphertext="envelope",
        kms_key="key",
        inject_as="aws.secret-access-key",
        preserve_sql_case=False,
        allow_writes=False,
        google_service_account=None,
        region=None,
        version=1,
    )
    monkeypatch.setattr(catalog_resolver, "_catalogs_firestore", lambda: None)
    monkeypatch.setattr(catalog_resolver, "read_catalog_binding", lambda client, name: binding)
    monkeypatch.setattr(kms, "decrypt_secret", lambda ciphertext, key: b"PLAINTEXT-SECRET")
    assert catalog_resolver.resolve_workspace("lake").config["aws"] == {
        "region": "eu-west-2",
        "access-key-id": "AKIDEXAMPLE",
        "secret-access-key": "PLAINTEXT-SECRET",
    }
    assert stored == {"aws": {"region": "eu-west-2", "access-key-id": "AKIDEXAMPLE"}}


ACCOUNT = "ws-1@opteryx-workspaces.iam.gserviceaccount.com"
ANOTHERS = "ws-2@opteryx-workspaces.iam.gserviceaccount.com"


def _resolve(monkeypatch, **fields):
    binding = SimpleNamespace(
        **{
            "kind": "iceberg",
            "config": {},
            "auth_mode": "ambient",
            "preserve_sql_case": False,
            "region": None,
            "version": 1,
            **fields,
        }
    )
    monkeypatch.setattr(catalog_resolver, "_catalogs_firestore", lambda: None)
    monkeypatch.setattr(catalog_resolver, "read_catalog_binding", lambda client, name: binding)
    return catalog_resolver.resolve_workspace("lake")


@pytest.mark.parametrize("recorded", [ACCOUNT, None])
def test_the_recorded_google_account_replaces_one_the_customer_named(monkeypatch, recorded):
    """None too: one they could name would open another customer's catalog. They choose
    where their secret goes, so it is another way to name one."""
    monkeypatch.setattr(kms, "decrypt_secret", lambda ciphertext, key: ANOTHERS.encode())
    in_config = {"config": {"google_service_account": ANOTHERS}}
    as_secret = {
        "auth_mode": "stored",
        "ciphertext": "envelope",
        "kms_key": "key",
        "inject_as": "google_service_account",
    }
    for named in (in_config, as_secret):
        resolution = _resolve(monkeypatch, google_service_account=recorded, **named)
        assert resolution.config["google_service_account"] == recorded


def test_changing_the_google_account_replaces_the_cached_connector(monkeypatch):
    """opteryx-core keeps a connector until its version changes."""
    accounts = (None, ACCOUNT, ANOTHERS)
    versions = {_resolve(monkeypatch, google_service_account=a).version for a in accounts}
    assert len(versions) == 3


def test_other_kinds_are_not_given_a_google_account(monkeypatch):
    resolution = _resolve(monkeypatch, kind="postgres", google_service_account=ACCOUNT)
    assert "google_service_account" not in resolution.config


def test_another_regions_workspace_is_refused_before_its_secret_is_opened(monkeypatch):
    monkeypatch.delenv("OPTERYX_REGION", raising=False)
    opened = []
    monkeypatch.setattr(kms, "decrypt_secret", lambda *a: opened.append(a) or b"SECRET")
    stored = {"auth_mode": "stored", "ciphertext": "c", "kms_key": "k", "inject_as": "token"}
    for region in ("aws-us-east-1", "mars"):
        with pytest.raises(catalog_resolver.WrongRegionError, match=region):
            _resolve(monkeypatch, region=region, google_service_account=None, **stored)
    assert opened == []

    monkeypatch.setenv("OPTERYX_REGION", "aws-us-east-1")
    _resolve(monkeypatch, region="aws-us-east-1", google_service_account=None, **stored)
    assert len(opened) == 1
    monkeypatch.setattr(catalog_resolver, "read_catalog_binding", lambda *a: None)
    with pytest.raises(catalog_resolver.WrongRegionError, match="gcp-us-east1"):
        catalog_resolver.resolve_workspace("native")


def test_the_callers_reply_names_the_address_to_use():
    """Through the service's own handlers: the generic one would hide the message."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.main import service

    probe = FastAPI(exception_handlers=service.exception_handlers)

    @probe.get("/api/v4/lake/web/hits")
    def read():
        message = catalog_resolver.regions.refusal("workspace 'lake'", "aws-us-east-1")
        raise catalog_resolver.WrongRegionError(message)

    response = TestClient(probe, raise_server_exceptions=False).get("/api/v4/lake/web/hits")
    assert response.status_code == 409
    assert "https://odata.aws-us-east-1.opteryx.app" in response.json()["error"]["message"]
