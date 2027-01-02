"""Can AWS Lambda run odata? Creates a test function, measures it, and deletes it.

  build                     build the image here (needs Docker, and a Google login for our packages)
  create PROFILE            make the test bucket, role, image repository and function in us-east-1
  measure PROFILE           run the checks and print what passed
  google PROFILE PROJECT PROVIDER ACCOUNT ALLOWED_DB REFUSED_DB
                            check the function can use a Google account without a key (README.md)
  destroy PROFILE           delete everything `create` made

PROFILE is an AWS profile that can manage S3, IAM, ECR, Lambda and CloudWatch Logs.
`create` stops if any resource already exists. `destroy` deletes only the names below.
"""

import base64
import json
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REGION = "us-east-1"
NAME = "odata-lambda-test"
LOGS = f"/aws/lambda/{NAME}"
MEMORY_MB = 3008  # new AWS accounts may not be allowed more
FILE_COPIES = 8
HERE = pathlib.Path(__file__).resolve().parent
ODATA = HERE.parents[1]
HITS = ODATA.parent / "opteryx-core/testdata/clickbench_tiny/hits_48.parquet"
STATE = pathlib.Path.home() / ".aws" / f"{NAME}.json"  # the address and token; never printed


def run(*command, **kwargs):
    subprocess.run([str(part) for part in command], check=True, **kwargs)


def aws(profile, service):
    import boto3

    return boto3.Session(profile_name=profile, region_name=REGION).client(service)


def account(profile):
    return aws(profile, "sts").get_caller_identity()["Account"]


def build():
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    credentials.refresh(Request())
    platform = ("docker", "buildx", "build", "--platform", "linux/amd64", "--provenance=false", "--load")
    with tempfile.TemporaryDirectory() as no_model:
        # An empty folder in place of the embedding model: 2.4 GB the test doesn't use.
        (pathlib.Path(no_model) / "qwen3").mkdir()
        run(
            *platform, "--secret", "id=gar_token,env=GAR_TOKEN",
            "--build-context", f"qwen3={no_model}", "-t", f"{NAME}-base", ODATA,
            env={**os.environ, "GAR_TOKEN": credentials.token},
        )
    run(
        *platform, "--build-arg", f"ODATA_IMAGE={NAME}-base",
        "-f", HERE / "Dockerfile", "-t", NAME, ODATA,
    )


def role_policy(account_id):
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:ListBucket"],
                "Resource": [
                    f"arn:aws:s3:::{NAME}-{account_id}",
                    f"arn:aws:s3:::{NAME}-{account_id}/*",
                ],
            },
            {
                "Effect": "Allow",
                "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                "Resource": f"arn:aws:logs:{REGION}:{account_id}:log-group:{LOGS}:*",
            },
        ],
    }


def create(profile):
    account_id = account(profile)
    bucket = f"{NAME}-{account_id}"
    if STATE.exists():
        sys.exit(f"{STATE} exists: run destroy first")

    s3 = aws(profile, "s3")
    if bucket in [b["Name"] for b in s3.list_buckets()["Buckets"]]:
        sys.exit(f"{bucket} exists: run destroy first")
    s3.create_bucket(Bucket=bucket)
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
        },
    )
    s3.upload_file(str(HITS), bucket, "hits/hits_0.parquet")
    for copy in range(1, FILE_COPIES):
        s3.copy({"Bucket": bucket, "Key": "hits/hits_0.parquet"}, bucket, f"hits/hits_{copy}.parquet")

    logs = aws(profile, "logs")
    logs.create_log_group(logGroupName=LOGS)
    logs.put_retention_policy(logGroupName=LOGS, retentionInDays=7)

    iam = aws(profile, "iam")
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}
        ],
    }
    role = iam.create_role(RoleName=NAME, AssumeRolePolicyDocument=json.dumps(trust))["Role"]["Arn"]
    iam.put_role_policy(RoleName=NAME, PolicyName=NAME, PolicyDocument=json.dumps(role_policy(account_id)))

    ecr = aws(profile, "ecr")
    repository = ecr.create_repository(repositoryName=NAME)["repository"]["repositoryUri"]
    login = ecr.get_authorization_token()["authorizationData"][0]
    user, password = base64.b64decode(login["authorizationToken"]).decode().split(":", 1)
    image = f"{repository}:test"
    run("docker", "login", "--username", user, "--password-stdin", login["proxyEndpoint"], input=password.encode())
    run("docker", "tag", NAME, image)
    run("docker", "push", image)

    token = secrets.token_urlsafe(32)
    functions = aws(profile, "lambda")
    time.sleep(15)  # a new role takes a few seconds to become usable
    functions.create_function(
        FunctionName=NAME,
        PackageType="Image",
        Code={"ImageUri": image},
        Role=role,
        Architectures=["x86_64"],
        MemorySize=MEMORY_MB,
        Timeout=300,
        Environment={"Variables": {"TEST_TOKEN": token, "TEST_BUCKET": bucket}},
    )
    functions.get_waiter("function_active_v2").wait(FunctionName=NAME)
    url = functions.create_function_url_config(
        FunctionName=NAME, AuthType="NONE", InvokeMode="RESPONSE_STREAM"
    )["FunctionUrl"]
    # odata checks sign-in itself, so its address has to be open. The token guards this one.
    functions.add_permission(
        FunctionName=NAME, StatementId="url", Action="lambda:InvokeFunctionUrl",
        Principal="*", FunctionUrlAuthType="NONE",
    )
    functions.add_permission(
        FunctionName=NAME, StatementId="invoke", Action="lambda:InvokeFunction",
        Principal="*", InvokedViaFunctionUrl=True,
    )
    STATE.touch(mode=0o600)
    STATE.write_text(json.dumps({"url": url.rstrip("/"), "token": token}))
    print("created")


def get(path, token=None, encoding="identity"):
    """(status, body, seconds to the first byte, seconds in all)."""
    state = json.loads(STATE.read_text())
    request = urllib.request.Request(
        state["url"] + path,
        headers={"Authorization": f"Bearer {token or state['token']}", "Accept-Encoding": encoding},
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=330) as response:
            first = response.read(1)
            to_first = time.monotonic() - started
            body = first + response.read()
            return response.status, body, to_first, time.monotonic() - started
    except urllib.error.HTTPError as error:
        elapsed = time.monotonic() - started
        # Lambda never closes a streamed reply that has no body (seen 2027-01-01), so the
        # token check's empty 404 is not read.
        return error.code, b"" if error.code == 404 else error.read(), elapsed, elapsed


def set_environment(functions, **changes):
    """Changing a setting also makes Lambda start a new copy for the next request."""
    variables = functions.get_function_configuration(FunctionName=NAME)["Environment"]["Variables"]
    functions.update_function_configuration(
        FunctionName=NAME, Environment={"Variables": {**variables, **changes}}
    )
    functions.get_waiter("function_updated_v2").wait(FunctionName=NAME)


def report(passed, name, detail):
    print(f"{'PASS' if passed else 'FAIL'}  {name}: {detail}", flush=True)


def measure(profile):
    functions = aws(profile, "lambda")

    status, *_ = get("/lambda-test/start", token="wrong")
    report(status == 404, "a request without the token is refused", f"HTTP {status}")

    starts = []
    for attempt in range(4):
        set_environment(functions, ATTEMPT=f"{time.time()}")
        status, body, _, seconds = get("/lambda-test/start")
        cold = status == 200 and json.loads(body)["first_request"]
        starts.append((status, cold, round(seconds, 1)))
        print(f"      start {attempt + 1}: {seconds:.1f}s HTTP {status} {body.decode()[:200]}", flush=True)
    report(
        all(ok == 200 and cold and seconds < 10 for ok, cold, seconds in starts),
        "first request after idle, under 10s", starts,
    )
    status, _, _, seconds = get("/lambda-test/start")
    print(f"      a request to a running copy: {seconds:.2f}s HTTP {status}", flush=True)

    bodies = []
    for encoding in ("identity", "br"):
        status, body, first, seconds = get("/lambda-test/rows", encoding=encoding)
        sent = len(body)
        if status == 200 and encoding == "br":
            import brotli

            body = brotli.decompress(body)
        bodies.append(body)
        complete = status == 200 and body.count(b"\n") == 25000
        report(
            complete, f"25,000 rows arrive whole ({encoding})",
            f"HTTP {status}, {sent / 1e6:.1f} MB sent, first byte {first:.1f}s, all {seconds:.1f}s",
        )

    status, body, _, seconds = get("/lambda-test/long?seconds=75")
    report(status == 200 and seconds > 60, "a query of over a minute finishes", f"HTTP {status}, {seconds:.0f}s")

    status, body, _, _ = get("/lambda-test/scan")
    report(status == 200, "the engine reads S3 with the function's own credentials", f"HTTP {status} {body.decode()[:300]}")

    time.sleep(15)  # logs arrive a few seconds late
    print("\nLambda's own record of each request:")
    events = aws(profile, "logs").filter_log_events(logGroupName=LOGS, filterPattern='"REPORT"')["events"]
    for event in events[-12:]:
        print("  ", " ".join(event["message"].split()))


def google(profile, project, provider, service_account, allowed, refused):
    set_environment(
        aws(profile, "lambda"),
        GOOGLE_PROJECT=project, GOOGLE_PROVIDER=provider, GOOGLE_ACCOUNT=service_account,
    )
    status, body, _, _ = get(f"/lambda-test/google?allowed={allowed}&refused={refused}")
    print(f"      HTTP {status} {body.decode()[:300]}")
    answer = json.loads(body) if status == 200 else {}
    report(answer.get(allowed, {}).get("outcome") == "read", "a Google account without a stored key", allowed)
    report(answer.get(refused, {}).get("outcome") == "refused", "access limited to one database", refused)


def destroy(profile):
    from botocore.exceptions import ClientError

    def delete(what, action, **arguments):
        try:
            action(**arguments)
            print("deleted", what)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code not in (
                "ResourceNotFoundException", "NoSuchEntity", "NoSuchBucket", "RepositoryNotFoundException"
            ):
                raise
            print("not there:", what)

    bucket = f"{NAME}-{account(profile)}"
    s3, iam = aws(profile, "s3"), aws(profile, "iam")
    delete("function and address", aws(profile, "lambda").delete_function, FunctionName=NAME)
    delete("image repository", aws(profile, "ecr").delete_repository, repositoryName=NAME, force=True)
    delete("role policy", iam.delete_role_policy, RoleName=NAME, PolicyName=NAME)
    delete("role", iam.delete_role, RoleName=NAME)
    delete("logs", aws(profile, "logs").delete_log_group, logGroupName=LOGS)
    for copy in range(FILE_COPIES):
        delete(f"file {copy}", s3.delete_object, Bucket=bucket, Key=f"hits/hits_{copy}.parquet")
    delete("bucket", s3.delete_bucket, Bucket=bucket)
    STATE.unlink(missing_ok=True)


COMMANDS = {"build": build, "create": create, "measure": measure, "google": google, "destroy": destroy}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[sys.argv[1]](*sys.argv[2:])
