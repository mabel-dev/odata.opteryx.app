"""Point the published opteryx-sqlalchemy driver at the OData revision under test.

The driver works out OData's address from the connection's host (`opteryx.app`
becomes `https://odata.opteryx.app`) and has no option to override it. For the
downstream gate, every read has to go to the canary revision instead, so this
module replaces that one method when `ODATA_URL` is set.

Statements are still submitted to the production jobs service. That is the
point: the canary reads the same jobs' results that users' clients will read
once it takes traffic.

Import this before any connection is made. It fails loudly if the driver no
longer has the method it patches, so a driver refactor can never leave the
gate quietly testing production OData instead of the canary.
"""

import os

from sqlalchemy_dialect import dbapi

ODATA_URL = os.environ.get("ODATA_URL", "").rstrip("/")

if ODATA_URL:
    if not callable(getattr(dbapi.Connection, "_odata_base_url", None)):
        raise RuntimeError(
            "opteryx-sqlalchemy no longer has Connection._odata_base_url, so the gate "
            "cannot point it at the canary. Update downstream/odata_target.py."
        )
    dbapi.Connection._odata_base_url = lambda self: ODATA_URL  # noqa: SLF001
