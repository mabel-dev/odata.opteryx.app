"""Shared setup for the downstream gate: the clients users run, against this revision.

Not part of `make t` (pyproject's testpaths is tests/ only). deploy.yaml runs it
against the canary revision before promoting it; see downstream/README.md.

Needs:
    ODATA_URL      the OData revision to read from (the canary's tagged URL)
    CLIENT_ID      an opteryx.app API client that can read public.security
    CLIENT_SECRET  its secret
"""

import os
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import odata_target  # noqa: E402,F401  (patches the driver before any connection)


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        # Fail, never skip: a gate that skips for want of a secret passes.
        raise pytest.UsageError(f"the downstream gate needs {name}")
    return value


@pytest.fixture(scope="session")
def engine():
    from sqlalchemy import create_engine

    _required("ODATA_URL")
    client_id = quote(_required("CLIENT_ID"), safe="")
    secret = quote(_required("CLIENT_SECRET"), safe="")
    engine = create_engine(f"opteryx://{client_id}:{secret}@opteryx.app:443/default?ssl=true")
    yield engine
    engine.dispose()
