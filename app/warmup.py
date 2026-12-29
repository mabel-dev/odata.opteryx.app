"""Read the busiest public datasets once when an instance starts.

The engine's manifest, footer and chunk caches live in this process's memory, so
every new instance starts with them empty and the first caller of each dataset
pays to fill them. This pays it instead, for the datasets below.

Each read counts rows by the date column that dataset's clients filter on. That
fetches the manifest, the footers and that one column. A plain `$count` would not
do: the engine can answer it from the manifest without opening a file.

In a background thread, one dataset at a time, so it never delays startup and
competes little with the request that started the instance. It is an optimisation
and nothing depends on it: a read that fails is logged and the next one runs.

The reads are an anonymous caller's, under the policies published to `anonymous`,
so warming can reach nothing a request without a token could not.

Cloud Run gives this service CPU only while a request is in flight (or the
instance is starting), so a pass can pause part-way and resume with the next
request.
"""

from __future__ import annotations

import threading
import time

from opteryx_shared_services.logging import get_logger

logger = get_logger()

# Dataset -> the date column its clients filter on.
WARM_DATASETS = {
    "public.security.nvd_vulnerabilities": "published_at",
    "public.security.cisa_kev": "date_added",
    "public.security.vulncheck_kev": "date_added",
    "public.geopolitics.gdelt_events": "event_date",
    "public.astronomy.exoplanets": "rowupdate",
}


def _warm(table_name: str, column: str) -> None:
    from app.auth.anonymous import anonymous_policy_claim
    from app.auth.permissions import get_access_policies_from_claims, visibility_filters_for_caller
    from app.routes.v4.interface import execute_odata_query

    # What require_authentication gives a request with no token.
    claims = {"identity": None, "policies": anonymous_policy_claim(), "billing_account": None}
    execute_odata_query(
        table_name=table_name,
        apply_expr=f"groupby(({column}),aggregate($count as n))",
        top=1,
        access_policies=get_access_policies_from_claims(claims),
        visibility_filters=visibility_filters_for_caller(claims),
    )


def warm_datasets() -> None:
    """Read every dataset in `WARM_DATASETS`. Never raises."""
    for table_name, column in WARM_DATASETS.items():
        started = time.monotonic()
        try:
            _warm(table_name, column)
        except Exception as exc:
            logger.warning(f"warmup: {table_name} not warmed: {type(exc).__name__}: {exc}")
        else:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info(f"warmup: {table_name} read in {elapsed_ms}ms")


def start() -> threading.Thread:
    """Warm in the background. A daemon, so it never holds up a shutdown."""
    thread = threading.Thread(target=warm_datasets, name="warmup", daemon=True)
    thread.start()
    return thread
