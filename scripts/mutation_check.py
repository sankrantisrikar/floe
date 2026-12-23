"""Break one safety rule at a time and check that the test suite notices.

A passing suite is only evidence if it can fail. Each mutant in
``tests/mutants.py`` disables one rule from DESIGN.md. This script runs the
whole suite under each mutant (``FLOE_MUTANT=<name>``, reduced seed counts)
and writes which tests caught it to ``results/mutation-check.txt``. Exit status
is non-zero if any survived.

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


def run(name: str | None) -> tuple[bool, list[str]]:
    env = dict(os.environ, FLOE_SEEDS="60", HYPOTHESIS_PROFILE="dev")
    env.pop("FLOE_MUTANT", None)
    if name:
        env["FLOE_MUTANT"] = name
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
    # Control: a test that fails anyway would make every mutant look caught.
    broken, failed = run(None)
    if broken:
        print(f"the suite fails without any mutant, so nothing can be concluded: {failed}")
        return 2
    survived = 0
    lines = ["CONTROL  no mutant: the suite passes"]
    print(lines[0], flush=True)
    for name in MUTANTS:
        caught, failed = run(name)
        files = sorted({f.split("::")[0] for f in failed})
        lines.append(
            f"{'CAUGHT  ' if caught else 'SURVIVED'} {name}: {len(failed)} failing tests in {', '.join(files) or '-'}"
        )
        print(lines[-1], flush=True)
        survived += not caught
    (ROOT / "results" / "mutation-check.txt").write_text("\n".join(lines) + "\n")
    return 1 if survived else 0


if __name__ == "__main__":
    raise SystemExit(main())
