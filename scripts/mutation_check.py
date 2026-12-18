"""Break one safety rule at a time and check that the test suite notices.

A passing suite is only evidence if it can fail. Each mutant in
``tests/mutants.py`` disables one rule from DESIGN.md. This script runs the
whole suite under each mutant (``FLOE_MUTANT=<name>``, reduced seed counts)
and reports which tests caught it. Exit status is non-zero if any survived.

    uv run python scripts/mutation_check.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from mutants import MUTANTS  # noqa: E402


def run(name: str) -> tuple[bool, list[str]]:
    env = dict(os.environ, FLOE_MUTANT=name, FLOE_SEEDS="60", HYPOTHESIS_PROFILE="dev")
    env.pop("FLOE_REPORT", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "--tb=no",
            "-rf",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    failed = re.findall(r"^FAILED (\S+)", proc.stdout, re.M)
    return proc.returncode != 0, failed


def main() -> int:
    survived = 0
    for name in MUTANTS:
        caught, failed = run(name)
        files = sorted({f.split("::")[0] for f in failed})
        print(
            f"{'CAUGHT  ' if caught else 'SURVIVED'} {name}: {len(failed)} failing tests in {', '.join(files) or '-'}"
        )
        survived += not caught
    return 1 if survived else 0


if __name__ == "__main__":
    raise SystemExit(main())
