"""The real odata service with four extra routes, for finding out whether Lambda can run it.

Test only. Differences from production: no embedding model, no startup checks, no cache
warm-up (it reads Google storage), and every request needs the test's token, because the
function's address is public.
"""

import time

STARTED = time.monotonic()

import hmac  # noqa: I001
import os
import resource

# First, as in production: it decides which copy of the engine is loaded.
from app import main
from app import warmup

import opteryx
from fastapi import Response
from opteryx.managers.secrets import ObjectStoreCredential
from opteryx.types.vectors import embedding_capability

embedding_capability.load_qwen3_capability = lambda: None
warmup.start = lambda: None

IMPORTED_SECONDS = round(time.monotonic() - STARTED, 2)
BUCKET = os.environ["TEST_BUCKET"]
HITS = f"READ_PARQUET('s3://{BUCKET}/hits/*.parquet', credentials => 'lambda_test.role')"

app = main.service
requests_served = 0


def _role_credential(_context, reference: str, _path: str) -> ObjectStoreCredential:
    """The function's own short-lived credentials, for the test bucket only."""
    return ObjectStoreCredential(
        kind="aws_access_key",
        reference=reference,
        secret={
            "access_key_id": os.environ["AWS_ACCESS_KEY_ID"],
            "secret_access_key": os.environ["AWS_SECRET_ACCESS_KEY"],
            "session_token": os.environ["AWS_SESSION_TOKEN"],
            "region": os.environ["AWS_REGION"],
        },
        admits=lambda path: path.startswith(f"s3://{BUCKET}/"),
    )


opteryx.register_secret_resolver(_role_credential)


def _query(sql: str) -> bytes:
    from rugo.jsonl import write_jsonl

    session = opteryx.session()
    try:
        return b"".join(write_jsonl(morsel) for morsel in session.execute_to_morsels(sql))
    finally:
        session.close()


@app.get("/lambda-test/start")
def start() -> dict:
    """How this copy started, and what it is running on."""
    global requests_served
    requests_served += 1
    with open("/proc/cpuinfo") as cpuinfo:
        cpu = cpuinfo.read()
    return {
        "first_request": requests_served == 1,
        "import_seconds": IMPORTED_SECONDS,
        "vcpus": os.cpu_count(),
        "avx2": "avx2" in cpu,
        "memory_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
    }


@app.get("/lambda-test/rows")
def rows(n: int = 25000) -> Response:
    """`n` whole rows, sent in one piece as the service sends any page."""
    return Response(_query(f"SELECT * FROM {HITS} LIMIT {n}"), media_type="application/x-ndjson")


@app.get("/lambda-test/scan")
def scan() -> dict:
    """Read three text columns of every file in S3, twice, and time each."""
    seconds = []
    for _ in range(2):
        started = time.monotonic()
        answer = _query(
            f"SELECT COUNT(*) AS n, SUM(LENGTH(URL)) AS u, SUM(LENGTH(Title)) AS t, "
            f"SUM(LENGTH(Referer)) AS r FROM {HITS}"
        )
        seconds.append(round(time.monotonic() - started, 2))
    return {"seconds": seconds, "answer": answer.decode().strip()}


@app.get("/lambda-test/long")
def long(seconds: int = 75) -> dict:
    """Keep the engine busy for `seconds` before sending anything."""
    started, queries = time.monotonic(), 0
    while time.monotonic() - started < seconds:
        _query(
            "SELECT g % 1000 AS k, COUNT(*) AS c FROM GENERATE_SERIES(1, 5000000) AS g "
            "GROUP BY g % 1000"
        )
        queries += 1
    return {"seconds": round(time.monotonic() - started, 1), "queries": queries}


@app.get("/lambda-test/empty")
def empty(status: int = 304) -> Response:
    """A reply with no body, as `$metadata` sends when the client already has it."""
    return Response(status_code=status, headers={"ETag": '"test"'})


def google_credentials():
    """A Google service account reached from the function's AWS role: no key is stored."""
    from google.auth import aws

    return aws.Credentials.from_info(
        {
            "type": "external_account",
            "audience": f"//iam.googleapis.com/{os.environ['GOOGLE_PROVIDER']}",
            "subject_token_type": "urn:ietf:params:aws:token-type:aws4_request",
            "token_url": "https://sts.googleapis.com/v1/token",
            "service_account_impersonation_url": (
                "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                f"{os.environ['GOOGLE_ACCOUNT']}:generateAccessToken"
            ),
            "credential_source": {
                "environment_id": "aws1",
                "regional_cred_verification_url": (
                    "https://sts.{region}.amazonaws.com"
                    "?Action=GetCallerIdentity&Version=2011-06-15"
                ),
            },
        },
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


@app.get("/lambda-test/google")
def google(allowed: str, refused: str) -> dict:
    """Read a document from the database this account may use, then from one it may not."""
    from google.api_core.exceptions import PermissionDenied
    from google.cloud import firestore

    credentials = google_credentials()
    answer = {}
    for database in (allowed, refused):
        client = firestore.Client(
            project=os.environ["GOOGLE_PROJECT"], credentials=credentials, database=database
        )
        started = time.monotonic()
        try:
            client.collection("lambda_test").document("probe").get(timeout=30)
            outcome = "read"
        except PermissionDenied:
            outcome = "refused"
        answer[database] = {"outcome": outcome, "seconds": round(time.monotonic() - started, 2)}
    return answer


class RequireToken:
    """404 for any request without the test's token, except the adapter's readiness check."""

    def __init__(self, wrapped, token: str):
        self.wrapped = wrapped
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health/live":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await Response(status_code=404)(scope, receive, send)
                return
        await self.wrapped(scope, receive, send)


service = RequireToken(app, os.environ["TEST_TOKEN"])
