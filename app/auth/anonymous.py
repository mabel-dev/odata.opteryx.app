"""The policies a request with no token reads under.

A policy issued to the principal `anonymous` (`opteryx_access.ANONYMOUS_PRINCIPAL`)
publishes data to anyone with an internet connection -- the wrenchy-bench results
in `opteryx.benchmarks`, say, read by public fieldnotes. authenticate.opteryx adds
those policies to every token it mints. A request with NO token never reaches
authenticate, and this service is the only one that serves such requests, so it
reads the same rows itself and hands them to `require_authentication` as the
tokenless caller's `policies` claim. Everything downstream then decides and lists
from that claim, exactly as it does for a token.

Each row is emitted as `[label, "reader", pattern]` -- the three-element claim
form `convert_policies_for_opteryx` reads -- so a read it allows is reported under
`GLOBAL_UNAUTHENTICATED_READ_POLICY`. That shape never leaves this service.

Only `reader` rows are kept. opteryx-access refuses to issue anything else to
`anonymous`, and refuses an anonymous caller every action but READ in any case; a
row that says otherwise was written around both and is dropped, loudly.

Cached briefly: every tokenless request needs these, and they change only when an
owner publishes or withdraws something. A stale entry can only delay a change by
`ANONYMOUS_POLICY_TTL_SECONDS`.

No fallback. If the policy store cannot be read the request fails with a 504, as
every other route here does when Firestore is unavailable -- an empty list would
quietly take published data offline, and a stale one would quietly keep withdrawn
data online.
"""

from __future__ import annotations

import threading
import time

from fastapi import HTTPException, status
from opteryx_shared_services.logging import get_logger

logger = get_logger()

ANONYMOUS_POLICY_TTL_SECONDS = 60

# The only role an anonymous policy may confer.
ANONYMOUS_ROLE = "reader"

_lock = threading.Lock()
_cached_at: float = 0.0
_cached: list[list[str]] | None = None


def _read_from_store() -> list[list[str]]:
    from google.cloud.firestore import FieldFilter
    from opteryx_access import ANONYMOUS_PRINCIPAL, GLOBAL_UNAUTHENTICATED_READ_POLICY
    from opteryx_shared_services.config import get_config

    from app.core import _get_firestore_client

    db = _get_firestore_client(database=get_config("FIRESTORE_DATABASE"))
    if db is None:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="dependent service unavailable: firestore",
        )

    query = db.collection_group("access").where(
        filter=FieldFilter("principal", "==", ANONYMOUS_PRINCIPAL)
    )
    claim: list[list[str]] = []
    for doc in query.stream():
        data = doc.to_dict() or {}
        role = data.get("role")
        pattern = data.get("pattern")
        if role != ANONYMOUS_ROLE:
            logger.warning(
                f"anonymous policies: skipping policy {doc.id} - only {ANONYMOUS_ROLE!r} may be "
                f"issued to {ANONYMOUS_PRINCIPAL!r}, found role={role!r}"
            )
            continue
        if not pattern:
            logger.warning(f"anonymous policies: skipping policy {doc.id} - no pattern")
            continue
        claim.append([GLOBAL_UNAUTHENTICATED_READ_POLICY, ANONYMOUS_ROLE, pattern])
    return claim


def anonymous_policy_claim() -> list[list[str]]:
    """The tokenless caller's `policies` claim: one `[label, "reader", pattern]` per anonymous policy."""
    global _cached, _cached_at

    with _lock:
        if _cached is not None and time.monotonic() - _cached_at < ANONYMOUS_POLICY_TTL_SECONDS:
            return [list(entry) for entry in _cached]
        _cached = _read_from_store()
        _cached_at = time.monotonic()
        return [list(entry) for entry in _cached]


def invalidate_anonymous_policy_cache() -> None:
    """Forget the cached claim, so the next tokenless request reads the store."""
    global _cached, _cached_at

    with _lock:
        _cached = None
        _cached_at = 0.0
