"""Run the published docs notebooks that use opteryx.app against this OData revision.

    python downstream/run_notebooks.py <notebook URL or path> [...]

These are the notebooks the docs send people to, fetched from where Colab opens
them (main of mabel-dev/docs.opteryx.app), so a break a reader would hit fails
the gate. It runs each one the way Colab would, top to bottom, with three
changes:

- `%%writefile` cells write their file; other `%` and `!` lines (the
  `%pip install`s) are skipped, because the gate installed the same packages;
- OData reads go to ODATA_URL: the driver is patched (odata_target), and the
  literal `https://odata.opteryx.app` in a cell is replaced, for the notebooks
  that call OData directly;
- credentials come from CLIENT_ID / CLIENT_SECRET, set as the
  OPTERYX_CLIENT_ID / OPTERYX_CLIENT_SECRET the notebooks read. Prompting for
  input fails instead of waiting.

Each notebook runs in its own empty folder. Every notebook runs even after one
fails; the exit status is non-zero if any failed.
"""

import builtins
import getpass
import json
import os
import sys
import tempfile
import traceback
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import odata_target  # noqa: E402  (patches the driver before any notebook connects)

PRODUCTION_ODATA = "https://odata.opteryx.app"


def _no_prompt(*_args, **_kwargs):
    raise RuntimeError("the notebook asked for input; the gate sets every credential it reads")


def _load(source: str) -> dict:
    if source.startswith(("https://", "http://")):
        with urllib.request.urlopen(source, timeout=60) as response:  # noqa: S310
            return json.load(response)
    return json.loads(Path(source).read_text(encoding="utf-8"))


def _run_cell(text: str, label: str, namespace: dict) -> None:
    lines = text.splitlines()
    if lines and lines[0].startswith("%%writefile"):
        target = Path(lines[0].split(maxsplit=1)[1].strip())
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")
        return
    if lines and lines[0].startswith("%%"):
        raise RuntimeError(f"{label}: cell magic {lines[0].split()[0]} is not supported by the gate")
    code = "\n".join(line for line in lines if not line.lstrip().startswith(("%", "!")))
    code = code.replace(PRODUCTION_ODATA, odata_target.ODATA_URL)
    exec(compile(code, label, "exec"), namespace)  # noqa: S102


def run(source: str) -> bool:
    name = source.rstrip("/").rsplit("/", 1)[-1]
    print(f"\n=== notebook {name}", flush=True)
    notebook = _load(source)
    namespace = {"__name__": "__main__", "display": lambda *a, **k: None}
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="notebook-") as folder:
        os.chdir(folder)
        try:
            for index, cell in enumerate(notebook["cells"]):
                if cell.get("cell_type") != "code":
                    continue
                _run_cell("".join(cell.get("source", [])), f"{name}[cell {index}]", namespace)
        except BaseException as error:  # noqa: BLE001  (SystemExit too: a cell may call sys.exit)
            traceback.print_exc()
            print(f"FAIL {name}: {type(error).__name__}: {error}", flush=True)
            return False
        finally:
            os.chdir(cwd)
    print(f"PASS {name}", flush=True)
    return True


def main() -> int:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    for name in ("ODATA_URL", "CLIENT_ID", "CLIENT_SECRET"):
        if not os.environ.get(name):
            sys.exit(f"the downstream gate needs {name}")
    os.environ["OPTERYX_CLIENT_ID"] = os.environ["CLIENT_ID"]
    os.environ["OPTERYX_CLIENT_SECRET"] = os.environ["CLIENT_SECRET"]
    os.environ.setdefault("MPLBACKEND", "Agg")
    os.environ.setdefault("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    builtins.input = _no_prompt
    getpass.getpass = _no_prompt

    results = [run(source) for source in sys.argv[1:]]
    print(f"\n{sum(results)} of {len(results)} notebooks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
