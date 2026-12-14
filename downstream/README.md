# Downstream gate

The clients users run, tested against a new OData revision before it takes traffic.
In `deploy.yaml` it's the `downstream` job. It runs against the canary after
`scripts/canary_check.py` passes, and the `promote` job waits for it. If any of it fails,
traffic stays on the revision that was already serving.

It's a separate job with no Google credentials. It runs code from PyPI, from other repos and
from the docs notebooks, and none of that should be able to act as the deploy identity. The
only secret it has is the opteryx.app test client's.

| Suite | What it runs | Catches |
|---|---|---|
| `test_sqlalchemy.py` | opteryx-sqlalchemy from PyPI | the read path: types, nulls, empty results, paging, streaming, formats, schema discovery, and the dbt unit-test query shape |
| `test_superset.py` | the SQL the Superset engine spec generates (upstream apache/superset), through the same driver | every time grain, date filters, virtual tables, SQL Lab's async submit, the dataset picker |
| `run_dbt.py` | dbt-opteryx from PyPI, with its own integration feature matrix at the release's tag | everything dbt sends: introspection, materialisations, data and unit tests, snapshots, docs |
| `run_notebooks.py` | the docs notebooks that use opteryx.app (dbt, SQLAlchemy, OData), fetched from where Colab opens them | anything a reader following the docs would hit, such as the dbt notebook's unit test failing with a 400 on 2026-12-14 |

All of them use the **published** clients, never the code at their repos' heads, because
those are what users have installed.

Statements go to the production jobs service. Only reads go to the canary, through
`odata_target.py`, which points the driver's OData address at `ODATA_URL`.

## Running it by hand

```bash
pip install pytest opteryx-sqlalchemy dbt-opteryx
export ODATA_URL=https://odata.opteryx.app CLIENT_ID=... CLIENT_SECRET=...
curl -fsSL https://raw.githubusercontent.com/apache/superset/master/superset/db_engine_specs/opteryx.py -o /tmp/opteryx_spec.py
SUPERSET_SPEC=/tmp/opteryx_spec.py python -m pytest -q downstream
git clone --branch version-$(pip show dbt-opteryx | sed -n 's/^Version: //p') https://github.com/mabel-dev/dbt-opteryx /tmp/dbt-opteryx
OPTERYX_WORKSPACE=opteryx_ci OPTERYX_COLLECTION=odata_gate python downstream/run_dbt.py /tmp/dbt-opteryx
pip install pandas matplotlib requests
python downstream/run_notebooks.py https://raw.githubusercontent.com/mabel-dev/docs.opteryx.app/main/docs-site/public/notebooks/build-models-with-dbt-on-opteryx-app.ipynb
```

To gate on a new docs notebook that uses opteryx.app, add it to the `Docs notebooks` step in
`deploy.yaml`.

## What it can't do

- **It doesn't run on pull requests.** A PR has no deployed revision to test against. A
  break is stopped at deploy, after the merge, before users see it.
- **The dbt matrix only covers what dbt-opteryx's integration project contains.** A dbt
  failure it doesn't exercise gets past it unless a docs notebook hits it. Add it to that
  project.
- **The notebook changes are kept small.** `%pip` lines are skipped (the job installs the
  same packages), and cell magics other than `%%writefile` fail the run, so a notebook that
  needs one fails loudly instead of being skipped.
