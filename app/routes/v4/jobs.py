"""`/job/{job_id}`: the results of a job, read like any dataset.

A job's results are published by the worker as a single-snapshot dataset (see
app.job_store), so this route serves them with the same query options and
formats as a dataset's row route: `$filter`, `$select`, `$orderby`, `$top`,
`$skip`, `$count`, `$apply`, `$compute`, and the same output formats (`$format=csv`,
`jsonl` or `parquet` for the whole result as a file).

ACCESS. Only the job's submitter may read its results. The job's own record
decides that, and it is read before anything else: the results store is never
touched for a job the caller may not read, so a job that does not exist, one
someone else submitted, and a malformed id all get the same 404 after the same
single read, and say nothing about whether any results exist. Whether a job is
still running, failed or has expired is told only to its owner.

The read is metered to the caller's billing account like any other. The payment
block (402) is not applied: the job was paid for when it ran.
"""

from __future__ import annotations

import re
from functools import lru_cache
from types import SimpleNamespace
from typing import Any
from typing import Optional

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import Response
from opteryx_shared_services import job_results
from opteryx_shared_services.config import get_config
from opteryx_shared_services.logging import get_logger

from app import job_store
from app.auth.deps import require_authentication
from app.odata.content_negotiation import MEDIA_CSV
from app.odata.content_negotiation import MEDIA_JSON
from app.odata.content_negotiation import MEDIA_JSONL
from app.odata.content_negotiation import MEDIA_PARQUET
from app.odata.content_negotiation import require_acceptable

logger = get_logger()

router = APIRouter(
    prefix="/api/v4",
    tags=["OData v4"],
    dependencies=[Depends(require_authentication)],
)

# How long a client is asked to wait before trying a job that has not finished.
RETRY_AFTER_SECONDS = 5


@lru_cache(maxsize=4)
def _firestore_client(database: str):
    from google.cloud import firestore

    return firestore.Client(database=database)


def _jobs_client():
    """The Firestore client for the database the `jobs` collection is in."""
    return _firestore_client(get_config("JOBS_FIRESTORE_DATABASE", "(default)"))


def _refuse_unless_ready(access: job_results.Access) -> None:
    """The HTTP answer for every outcome but READY."""
    outcome = access.outcome
    if outcome is job_results.Outcome.READY:
        return
    if outcome is job_results.Outcome.PENDING:
        raise HTTPException(
            status_code=409,
            detail=access.message,
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        )
    if outcome is job_results.Outcome.FAILED:
        raise HTTPException(status_code=409, detail=access.message)
    if outcome is job_results.Outcome.EXPIRED:
        raise HTTPException(status_code=410, detail=access.message)
    raise HTTPException(status_code=404, detail="job not found")


def _no_search_column() -> str:
    raise HTTPException(status_code=400, detail="$search is not available on job results.")


@router.get(
    "/job/{job_id}",
    summary="Read a job's results",
    description=(
        "Read the results of a job you submitted, with the same query options and formats as "
        "a dataset's row route. Only the job's submitter can read its results. A job that is "
        "still running or that failed returns 409, and results past their retention return 410."
    ),
    responses={
        200: {"description": "Result rows"},
        400: {"description": "Malformed query option"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "No such job, or not one you submitted"},
        406: {"description": "Accept header admits none of the formats this route returns"},
        409: {"description": "The job has not finished, or it finished without results"},
        410: {"description": "The job's results are past their retention and have been deleted"},
        503: {"description": "The job's record could not be read"},
    },
    dependencies=[Depends(require_acceptable(MEDIA_JSON, MEDIA_CSV, MEDIA_JSONL, MEDIA_PARQUET))],
)
def read_job_results(
    request: Request,
    response: Response,
    job_id: str,
    filter: Optional[str] = Query(None, alias="$filter", description="Row filter, as on the dataset row route."),
    select: Optional[str] = Query(None, alias="$select", description="Columns to return, comma-separated."),
    orderby: Optional[str] = Query(None, alias="$orderby", description="Sort order, as on the dataset row route."),
    top: Optional[int] = Query(None, alias="$top", description="Maximum rows to return."),
    skip: Optional[int] = Query(None, alias="$skip", description="Rows to skip."),
    count: Optional[str] = Query(None, alias="$count", description="'true' to include the total row count."),
    compute: Optional[str] = Query(None, alias="$compute", description="Computed columns, as on the dataset row route."),
    apply: Optional[str] = Query(None, alias="$apply", description="Aggregation, as on the dataset row route."),
) -> Any:
    """Read a job's results with OData query options."""
    # Imported here: interface.py registers the engine's permissions layer on
    # import, and this module must not be the one that decides when that is.
    from app.auth.permissions import entitlements_from_claims
    from app.routes.v4.interface import _serve_rows

    response.headers["OData-Version"] = "4.0"

    claims = getattr(request.state, "claims", None) or {}
    identity = claims.get("identity")
    if identity is None:
        raise HTTPException(status_code=401, detail="Missing or invalid credentials")

    try:
        access = job_results.check_access(job_id, identity, _jobs_client)
    except Exception as exc:  # noqa: BLE001 - an outage, not an answer
        logger.warning(f"job record unreadable: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="the job's record could not be read") from None
    _refuse_unless_ready(access)

    relation = job_store.relation_name(job_id)
    # This session can read exactly this one relation, and nothing else. The
    # read is attributed to the caller's billing account.
    caller = SimpleNamespace(
        identity=identity,
        access_policies=[{"pattern": relation, "role": "reader"}],
        entitlements=sorted(entitlements_from_claims(claims)),
        billing_account=claims.get("billing_account"),
        visibility_filters=None,
    )

    orderby, hidden = _result_order(access.job, orderby, select, apply)

    with job_store.authorize(job_id):
        return _serve_rows(
            request,
            table_name=relation,
            link_path=f"/api/v4/job/{job_id}",
            context_fragment=f"job_{job_id}",
            file_stem=f"job_{job_id}",
            caller_fn=lambda: caller,
            search_column_fn=_no_search_column,
            filter=filter,
            orderby=orderby,
            select=select,
            top=top,
            skip=skip,
            count=count,
            apply=apply,
            compute=compute,
            search=request.query_params.get("$search"),
            match_threshold=request.query_params.get("match_threshold"),
            version_kwargs={},
            hidden_columns=hidden,
        )


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _result_order(job: dict, orderby: Optional[str], select: Optional[str], apply: Optional[str]):
    """The `$orderby` to run and the columns to hide, for a read of `job`'s results.

    Results are stored with each row's position in the result, in a column the
    job's record names (`row_number_column`). The engine reads a result's files
    and row groups in parallel, so without sorting on it rows come back in no
    particular order, not the order the job's query gave them. So:

    - no `$orderby`: sort on it, which is the job's own order (and makes
      `$skip` well-defined, so paging works without one);
    - an `$orderby`: add it last, so rows the caller's order ties keep the
      job's order, and pages do not overlap;
    - `$apply`: neither; the rows it returns are new ones, with no position.

    It is hidden from the response unless `$select` names it. A result stored
    before row numbers were written has none and is read as it always was.
    """
    column = job.get("row_number_column")
    if not isinstance(column, str) or not _IDENTIFIER.fullmatch(column):
        return orderby, frozenset()
    selected = {c.strip() for c in (select or "").split(",")}
    hidden = frozenset() if column in selected else frozenset({column})
    if apply and apply.strip():
        return orderby, hidden
    if not (orderby and orderby.strip()):
        return column, hidden
    named = {term.strip().split()[0] for term in orderby.split(",") if term.strip()}
    if column in named:
        return orderby, hidden
    return f"{orderby}, {column}", hidden
