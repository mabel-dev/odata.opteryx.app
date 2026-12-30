"""The Parquet files a finished job's results are stored in, and links to them.

The worker writes every result as zstd Parquet files under the job's own prefix
(`opteryx_shared_services.job_results`). `app.routes.v4.jobs` serves the rows of
a result; this lets the job's submitter take the files themselves, so a result
of any size can be downloaded whole.

A link is a V4 signed URL: whoever holds it can fetch that one file until it
expires, so it lives `LINK_LIFETIME` and is never logged. Nothing here decides
who may ask; the route has done that before calling.
"""

from __future__ import annotations

import datetime
import json
import re
from functools import lru_cache

from opteryx_shared_services import job_results
from opteryx_shared_services.config import get_config

LINK_LIFETIME = datetime.timedelta(minutes=15)

# Links issued for one file of one job, so a result can be downloaded in full
# this many times. We pay for the transfer. A customer who is leaving has no limit.
MAX_LINKS_PER_FILE = 3

PARTS_FILE = "manifest.json"

_FILE_NAME = re.compile(r"part-\d{4,9}\.parquet\Z")


class NoSuchFile(Exception):
    """The job's results have no file of that name."""


@lru_cache(maxsize=1)
def _storage_client():
    from google.cloud import storage

    return storage.Client()


def _bucket():
    name = get_config("RESULTS_BUCKET")
    if not name:
        raise RuntimeError("job results are not configured: RESULTS_BUCKET is unset")
    return _storage_client().bucket(name)


def list_files(job_id: str) -> list[dict]:
    """`name`, `rows`, `bytes` and checksums of each file, in the result's order.

    Raises NoSuchFile when the results were never published or are gone, or when
    a file the result names is missing: a short list would read as a whole result.
    """
    from google.api_core.exceptions import NotFound

    bucket = _bucket()
    try:
        manifest = json.loads(bucket.blob(f"{job_id}/{PARTS_FILE}").download_as_bytes())
    except NotFound as exc:
        raise NoSuchFile(job_id) from exc
    prefix = f"{job_id}/{job_results.DATA_DIRECTORY}/"
    stored = {blob.name[len(prefix) :]: blob for blob in bucket.list_blobs(prefix=prefix)}
    files = []
    for part in manifest["parts"]:
        name = part["path"].rsplit("/", 1)[-1]
        blob = stored.get(name)
        if blob is None:
            raise NoSuchFile(name)
        files.append(
            {
                "name": name,
                "rows": part["rows"],
                "bytes": blob.size,
                "md5": blob.md5_hash,
                "crc32c": blob.crc32c,
            }
        )
    return files


def link_count_field(name: str) -> str:
    """The job document field counting the links issued for one file."""
    if not _FILE_NAME.match(name):
        raise NoSuchFile(name)
    # Digits only: a `-` or `.` in a Firestore field path needs quoting.
    return "p" + name[len("part-") : -len(".parquet")]


def signed_link(job_id: str, name: str) -> str:
    """A link that downloads one file until `LINK_LIFETIME` has passed."""
    import google.auth
    from google.auth.transport.requests import Request

    link_count_field(name)
    blob = _bucket().blob(f"{job_id}/{job_results.DATA_DIRECTORY}/{name}")
    if not blob.exists():
        raise NoSuchFile(name)
    # Cloud Run's identity holds no private key, so the signing is done by IAM.
    # The service account needs `iam.serviceAccounts.signBlob` on itself.
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    credentials.refresh(Request())
    return blob.generate_signed_url(
        version="v4",
        method="GET",
        expiration=LINK_LIFETIME,
        service_account_email=credentials.service_account_email,
        access_token=credentials.token,
        response_disposition=f'attachment; filename="{job_id}-{name}"',
    )
