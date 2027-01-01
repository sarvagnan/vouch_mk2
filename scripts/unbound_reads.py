"""List the files a pytest run reads that no active pack binds, before freezing a pack (D-64).

Run it in the project: `uv run python scripts/unbound_reads.py tests/test_unit.py`. It prints
the files Git tracks, or could track, outside `.vouch` and `src/`; it stores nothing.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from vouch_mk2.reads import classify_reads, open_git_project, read_listed_paths, shown_name
from vouch_mk2.store import DEFAULT_MAX_ARTIFACT_BYTES, Store, StoreError
from vouch_mk2.verify import read_active_pack_paths


HOOK_DIRECTORY = Path(__file__).resolve().parent / "reads_hook"
STORE_ROOT = ".vouch"


def _run_pytest(arguments: list[str], report: str, bytecode: str) -> int:
    """Run pytest under the recorder, with its output on standard error."""
    inherited = os.environ.get("PYTHONPATH")
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(HOOK_DIRECTORY), *([inherited] if inherited else [])]),
        "READS_OUT": report,
        # Cached bytecode would be read in place of the sources this script reports.
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPYCACHEPREFIX": bytecode,
    }
    status = subprocess.run(
        [sys.executable, "-m", "pytest", *arguments], env=environment, stdout=sys.stderr,
        check=False,
    ).returncode
    return status if status >= 0 else 128 - status


def main(arguments: list[str]) -> int:
    if not arguments:
        print("usage: unbound_reads.py PYTEST_ARGUMENT...", file=sys.stderr)
        return 2
    try:
        project = open_git_project(".")
        with Store.open(STORE_ROOT, read_only=True) as store:
            bound = read_active_pack_paths(store, store.read_snapshot())
    except (OSError, StoreError) as error:
        print(f"unbound_reads: {error}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="vouch-reads-") as directory:
        report = os.path.join(directory, "reads")
        status = _run_pytest(arguments, report, os.path.join(directory, "bytecode"))
        try:
            listed = read_listed_paths(report, max_bytes=DEFAULT_MAX_ARTIFACT_BYTES)
            reads = classify_reads(
                listed, project, directory=project.root, store_root=STORE_ROOT,
            )
        except (OSError, StoreError) as error:
            print(f"unbound_reads: {error}", file=sys.stderr)
            return status or 2
    unbound = sorted({*reads.tracked, *reads.untracked} - bound)
    shown = [name for name in unbound if not name.startswith("src/")]
    for name in shown:
        print(shown_name(name))
    print(f"{len(unbound) - len(shown)} more under src/", file=sys.stderr)
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
