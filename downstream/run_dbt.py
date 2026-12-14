"""Run dbt-opteryx's own integration feature matrix against this OData revision.

    python downstream/run_dbt.py <checkout of mabel-dev/dbt-opteryx>

The checkout must be at the tag of the dbt-opteryx release that is installed
(deploy.yaml does this), so its list of expected failures matches the adapter
under test. Its runner drives dbt in this process, which is why patching the
driver here (odata_target) reaches every statement dbt runs.

Needs ODATA_URL, CLIENT_ID and CLIENT_SECRET, as the pytest suites do, plus
OPTERYX_WORKSPACE / OPTERYX_COLLECTION for where dbt builds its models.
"""

import os
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import odata_target  # noqa: E402  (patches the driver before dbt connects)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    for name in ("ODATA_URL", "CLIENT_ID", "CLIENT_SECRET"):
        if not os.environ.get(name):
            sys.exit(f"the downstream gate needs {name}")
    if not odata_target.ODATA_URL:
        sys.exit("ODATA_URL is set but the driver was not patched")

    runner = Path(sys.argv[1]) / "tests" / "integration" / "run.py"
    if not runner.is_file():
        sys.exit(f"no dbt-opteryx integration runner at {runner}")
    sys.argv = [str(runner)]
    runpy.run_path(str(runner), run_name="__main__")  # exits with the matrix's result


if __name__ == "__main__":
    main()
