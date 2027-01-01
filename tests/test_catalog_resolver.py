"""app.catalog_resolver: a workspace's stored catalog secret."""

from types import SimpleNamespace

import app.catalog_resolver as catalog_resolver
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
