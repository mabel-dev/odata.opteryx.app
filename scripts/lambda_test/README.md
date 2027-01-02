# Can AWS Lambda run odata?

A one-off test for the AWS outpost (`worker.opteryx/docs/aws-outpost-design.md`, §11). It runs the real odata
image on Lambda with a few extra routes, measures it, and is then deleted. Delete this folder once the
question is answered.

| Check | Passes if |
|---|---|
| First request after idle | under 10 seconds, four times out of four |
| A 25,000-row page | arrives whole, both plain and compressed |
| A long query | a request that runs for 75 seconds finishes |
| Reading S3 | the engine reads files with the function's own short-lived credentials |
| The sign-in header | reaches odata, and a wrong one is refused |
| Google without a stored key | reads the one database it may use, and is refused another |

It also prints S3 read speed and memory use. AWS limits a Lambda copy to 625 Mbps, about 78 MB a second, so a
large read will be slower than on Google. Those numbers inform the decision; they don't pass or fail it.

It does **not** test real catalog reads, the startup checks, forwarding logs to Google, or `$search`. The image
is also smaller than production's by the 2.4 GB embedding model, which AWS odata won't have either.

**Run on 2027-01-01: everything passed, including the Google check.** Results are in the design
document. The first request to a new image is much slower than later ones, and `measure` doesn't count it: call
`/lambda-test/start` straight after `create` to see it, and leave the function idle for 25 minutes for a true idle
start.

## Run it

Needs Docker running, a Google login that can read our private packages, and an AWS profile that can manage S3,
IAM, ECR, Lambda and CloudWatch Logs. Run from `odata.opteryx`:

```bash
python scripts/lambda_test/lambda_test.py build
```

```bash
python scripts/lambda_test/lambda_test.py create PROFILE
```

```bash
python scripts/lambda_test/lambda_test.py measure PROFILE
```

```bash
python scripts/lambda_test/lambda_test.py destroy PROFILE
```

`create` makes these in us-east-1, all named `odata-lambda-test`: a private bucket holding eight copies of a
34 MB ClickBench file, a role that can read only that bucket, an image repository, a function, a log group, and a
public address. The address has to be public because odata checks sign-in itself; every request without the
test's random token gets a 404. The image goes into a private repository in our own AWS account.

## The Google check

Run this after `measure` passes, and before `destroy`. It adds a test account to the Google project, so it is
separate. It trusts only the test function's role, and may read only the `catalogs` database.

```bash
gcloud iam workload-identity-pools create lambda-test --project=mabeldev --location=global
```

```bash
gcloud iam workload-identity-pools providers create-aws lambda-aws --project=mabeldev --location=global --workload-identity-pool=lambda-test --account-id=AWS_ACCOUNT --attribute-mapping="google.subject=assertion.arn,attribute.aws_role=assertion.arn.extract('assumed-role/{role}/')" --attribute-condition="assertion.arn.startsWith('arn:aws:sts::AWS_ACCOUNT:assumed-role/odata-lambda-test/')"
```

```bash
gcloud iam service-accounts create lambda-test --project=mabeldev
```

```bash
gcloud iam service-accounts add-iam-policy-binding lambda-test@mabeldev.iam.gserviceaccount.com --project=mabeldev --role=roles/iam.workloadIdentityUser --member="principalSet://iam.googleapis.com/projects/762690895289/locations/global/workloadIdentityPools/lambda-test/attribute.aws_role/odata-lambda-test"
```

```bash
gcloud projects add-iam-policy-binding mabeldev --member=serviceAccount:lambda-test@mabeldev.iam.gserviceaccount.com --role=roles/datastore.viewer --condition='expression=resource.name=="projects/mabeldev/databases/catalogs",title=lambda-test'
```

Google takes a few minutes to apply these. Then:

```bash
python scripts/lambda_test/lambda_test.py google PROFILE mabeldev projects/762690895289/locations/global/workloadIdentityPools/lambda-test/providers/lambda-aws lambda-test@mabeldev.iam.gserviceaccount.com catalogs jobs
```

Afterwards, remove the permission, the account and the pool:

```bash
gcloud projects remove-iam-policy-binding mabeldev --member=serviceAccount:lambda-test@mabeldev.iam.gserviceaccount.com --role=roles/datastore.viewer --condition='expression=resource.name=="projects/mabeldev/databases/catalogs",title=lambda-test'
```

```bash
gcloud iam service-accounts delete lambda-test@mabeldev.iam.gserviceaccount.com --project=mabeldev
```

```bash
gcloud iam workload-identity-pools delete lambda-test --project=mabeldev --location=global
```
