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
still running, failed or has expired is told only to its owner. The submitter must
also still be allowed to read what the job read: results outlive a grant by up to
ten days, so the statement is checked again on each read.

`/job/{job_id}/files` lists the Parquet files a result is stored in, and
`/job/{job_id}/files/{name}` gives a short-lived link to one of them, for taking a
result of any size whole.

The read is metered to the caller's billing account like any other. The payment
block (402) is not applied: the job was paid for when it ran.
"""

from __future__ import annotations

import datetime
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
from opteryx_catalog.exceptions import DatasetNotFound
from opteryx_shared_services import job_results
from opteryx_shared_services import regions
from opteryx_shared_services.config import get_config
from opteryx_shared_services.logging import get_logger

from app import job_store
from app import result_files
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


def _ready_access(request: Request, job_id: str, claims: dict) -> job_results.Access:
    """The job's access record, once the caller is known to be allowed to read it.

    Raises the HTTP answer for every other outcome: 401 for no identity, 404 for
    a job that is not the caller's, 409/410 for one that is not (or no longer)
    readable, 503 when the job's record cannot be read.
    """
    identity = claims.get("identity")
    if identity is None:
        raise HTTPException(status_code=401, detail="Missing or invalid credentials")

    try:
        access = job_results.check_access(job_id, identity, _jobs_client)
    except Exception as exc:  # noqa: BLE001 - an outage, not an answer
        logger.warning(f"job record unreadable: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="the job's record could not be read") from None
    _refuse_unless_ready(access)
    elsewhere = regions.refusal(f"job {job_id}", access.job.get("region"))
    if elsewhere:
        raise HTTPException(status_code=409, detail=elsewhere)
    _refuse_unless_still_readable(access.job, claims)
    return access


def _refuse_unless_still_readable(job: dict, claims: dict) -> None:
    """403 unless the caller's grants today still allow the statement that made these results.

    The names first, which costs a parse. A name that is not granted may still be a
    view, which is authorized by what it reads, so a refusal is referred to the
    engine: the same two steps jobs.opteryx takes when a statement is submitted.
    Only a statement that reads is checked; any other's result holds no rows of a table.
    """
    import opteryx

    from app.auth.permissions import billing_account_from_claims
    from app.auth.permissions import entitlements_from_claims
    from app.auth.permissions import get_access_policies_from_claims
    from app.auth.permissions import grants_from_policies
    from app.auth.permissions import read_access
    from app.routes.v4.interface import register_default_connector

    identity = claims.get("identity")
    policies = get_access_policies_from_claims(claims)
    info = opteryx.analyze_query(job["sql_text"], user=identity)
    if not info["is_read"]:
        return
    grants = grants_from_policies(policies)
    relations = [name for name in info["tables"] if name.count(".") == 2]
    if all(read_access(policies, name, identity, grants) for name in relations):
        return

    register_default_connector()
    session = opteryx.session(
        user=identity,
        access_policies=policies,
        entitlements=sorted(entitlements_from_claims(claims)),
        billing_account=billing_account_from_claims(claims),
    )
    try:
        allowed = session.check(job["sql_text"], params=job.get("parameters") or None).ok
    except Exception as exc:  # noqa: BLE001 - an outage, not an answer
        logger.warning(f"could not check access to a job's sources: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="your access could not be checked") from None
    finally:
        session.close()
    if not allowed:
        raise HTTPException(
            status_code=403, detail="You can no longer read the data these results came from."
        )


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
    skip: Optional[int] = Query(None, alias="$skip", description="Rows to skip, as on the dataset row route."),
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
    _ready_access(request, job_id, claims)
    identity = claims.get("identity")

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
            # A result's stored order is the job's own order, which the read is sorted
            # back into (app/odata/row_order.py). The caller may name the position too.
            row_id=True,
        )


NS_EDMX = "http://docs.oasis-open.org/odata/ns/edmx"
NS_EDM = "http://docs.oasis-open.org/odata/ns/edm"


def _job_catalog(job_id: str) -> dict:
    """The stored schema and snapshot of a job's results (its `catalog.json`).

    Read through the same store the engine reads, so it is refused for any job
    but the one this request was authorised for.
    """
    from app import catalog_resolver

    resolution = catalog_resolver._job_results_resolution()
    store = resolution.config["catalog"](job_store.JOB_WORKSPACE)
    with job_store.authorize(job_id):
        try:
            dataset = store.load_dataset(f"{job_store.RESULTS_COLLECTION}.{job_id}")
        except DatasetNotFound:
            raise HTTPException(status_code=404, detail="job not found") from None
    return dataset._catalog


@router.get(
    "/job/{job_id}/$metadata",
    summary="Describe a job's results",
    description=(
        "The OData `$metadata` (EDMX) document for the results of a job you submitted: each "
        "column's type, and the number of rows. Free: it reads the result's description, not "
        "its rows. Same access and status codes as the rows route."
    ),
    responses={
        200: {"description": "EDMX metadata document returned as XML"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "No such job, or not one you submitted"},
        409: {"description": "The job has not finished, or it finished without results"},
        410: {"description": "The job's results are past their retention and have been deleted"},
    },
)
def read_job_metadata(request: Request, job_id: str) -> Any:
    """Describe a job's result columns, the way a dataset's `$metadata` does."""
    from xml.etree import ElementTree as ET

    from app.odata.edm_types import edm_property
    from app.odata.edm_types import EDM_UNKNOWN
    from app.routes.v4.metadata_cache import xml_response

    claims = getattr(request.state, "claims", None) or {}
    _ready_access(request, job_id, claims)
    catalog = _job_catalog(job_id)

    columns = [
        c
        for c in (catalog.get("schema") or {}).get("columns") or []
        if isinstance(c, dict) and c.get("name")
    ]
    if not columns:
        raise HTTPException(status_code=404, detail="job not found")

    # No ET.register_namespace here: it is process-global and would make the
    # service's main $metadata emit xmlns:edmx twice.
    edmx = ET.Element(f"{{{NS_EDMX}}}Edmx", attrib={"Version": "4.0", "xmlns:edmx": NS_EDMX})
    services = ET.SubElement(edmx, f"{{{NS_EDMX}}}DataServices")
    schema = ET.SubElement(services, f"{{{NS_EDM}}}Schema", attrib={"Namespace": "job", "xmlns": NS_EDM})
    entity = ET.SubElement(schema, f"{{{NS_EDM}}}EntityType", attrib={"Name": "results"})
    key = ET.SubElement(entity, f"{{{NS_EDM}}}Key")
    ET.SubElement(key, f"{{{NS_EDM}}}PropertyRef", attrib={"Name": columns[0]["name"]})
    for index, column in enumerate(columns):
        prop = edm_property(column["name"], column.get("type"), column.get("element-type") or column.get("element_type"))
        attrib = {
            "Name": column["name"],
            "Type": prop.type or EDM_UNKNOWN,
            "Nullable": "false" if index == 0 else "true",
        }
        attrib.update(prop.facets or {})
        element = ET.SubElement(entity, f"{{{NS_EDM}}}Property", attrib=attrib)
        if prop.source_type:
            ET.SubElement(
                element,
                f"{{{NS_EDM}}}Annotation",
                attrib={"Term": "Custom.OriginalType", "String": prop.source_type},
            )
    total = ((catalog.get("snapshot") or {}).get("summary") or {}).get("total-records")
    if isinstance(total, int):
        ET.SubElement(
            schema,
            f"{{{NS_EDM}}}Annotation",
            attrib={"Term": "Custom.Snapshot.TotalRecords", "Int": str(total)},
        )
    ET.SubElement(
        ET.SubElement(schema, f"{{{NS_EDM}}}EntityContainer", attrib={"Name": "Container"}),
        f"{{{NS_EDM}}}EntitySet",
        attrib={"Name": "results", "EntityType": "job.results"},
    )
    xml = '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(edmx, encoding="unicode")
    return xml_response(xml, {"OData-Version": "4.0", "Cache-Control": "private, no-store"})


_FILES_RESPONSES = {
    401: {"description": "Missing or invalid authentication"},
    403: {"description": "You can no longer read the data these results came from"},
    404: {"description": "No such job or file, or not a job you submitted"},
    409: {"description": "The job has not finished, or it finished without results"},
    410: {"description": "The job's results are past their retention and have been deleted"},
    503: {"description": "The job's record or its files could not be read"},
}


@router.get(
    "/job/{job_id}/files",
    summary="List a job's result files",
    description=(
        "The Parquet files that hold the complete result of a job you submitted, in order, "
        "with each file's rows, size and checksums. Use this to download a result of any size: "
        "ask for a link to each file with `/job/{job_id}/files/{name}`. Free."
    ),
    responses={200: {"description": "The files"}, **_FILES_RESPONSES},
)
def list_job_files(request: Request, response: Response, job_id: str) -> Any:
    claims = getattr(request.state, "claims", None) or {}
    access = _ready_access(request, job_id, claims)
    try:
        files = result_files.list_files(job_id)
    except result_files.NoSuchFile:
        raise HTTPException(status_code=404, detail="job not found") from None
    except Exception as exc:  # noqa: BLE001 - an outage, not an answer
        logger.error(f"result files unreadable: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=503, detail="the files could not be read") from None

    response.headers["Cache-Control"] = "private, no-store"
    expires = job_results.started_at(access.job) + datetime.timedelta(
        days=job_results.RESULT_RETENTION_DAYS
    )
    return {
        "job_id": job_id,
        "format": "parquet",
        "total_rows": sum(f["rows"] for f in files),
        "total_bytes": sum(f["bytes"] for f in files),
        "expires_at": expires.isoformat(),
        "files": files,
    }


@router.get(
    "/job/{job_id}/files/{name}",
    summary="Get a link to one result file",
    description=(
        "A link that downloads one of the files `/job/{job_id}/files` lists. It works for 15 "
        "minutes, supports range requests, and works for anyone who has it, so do not share it. "
        "Ask again for a new one. Each file can be linked to 3 times."
    ),
    responses={
        200: {"description": "The link"},
        429: {"description": "This file has already been linked to 3 times"},
        **_FILES_RESPONSES,
    },
)
def link_job_file(request: Request, response: Response, job_id: str, name: str) -> Any:
    claims = getattr(request.state, "claims", None) or {}
    access = _ready_access(request, job_id, claims)
    job = access.job
    try:
        counter = result_files.link_count_field(name)
        # `leaving_export` is set by jobs.opteryx: a customer who is leaving has no limit.
        if (
            not job.get("leaving_export")
            and (job.get("file_links") or {}).get(counter, 0) >= result_files.MAX_LINKS_PER_FILE
        ):
            raise HTTPException(
                status_code=429,
                detail=(
                    f"This file has already been linked to {result_files.MAX_LINKS_PER_FILE} "
                    "times. Run the query again to download it again."
                ),
            )
        issued = datetime.datetime.now(datetime.timezone.utc)
        url = result_files.signed_link(job_id, name)
    except result_files.NoSuchFile:
        raise HTTPException(status_code=404, detail="no such file") from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - an outage, not an answer
        logger.error(f"result file could not be linked: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=503, detail="the file could not be linked") from None

    # A cost control, not a security boundary: a link is not withheld because the
    # count could not be written, as the billing checks also allow on a failed read.
    try:
        from google.cloud.firestore import Increment

        _jobs_client().collection("jobs").document(job_id).update(
            {f"file_links.{counter}": Increment(1)}
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(f"file link not counted for job {job_id}: {type(exc).__name__}: {exc}")

    response.headers["Cache-Control"] = "private, no-store"
    return {
        "name": name,
        "url": url,
        "expires_at": (issued + result_files.LINK_LIFETIME).isoformat(),
    }
