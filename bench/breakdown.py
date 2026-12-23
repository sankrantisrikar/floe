"""Where does a Floe query spend its time? Splits the two queries of baseline.py into stages.

uv run python bench/breakdown.py
"""

from __future__ import annotations

import shutil
import statistics
import tempfile
import time
from pathlib import Path

import common

from floe import LocalStore, Table
from floe.datasets import DATASETS
from floe.query import run_sql

APPENDS, ROWS, REPS, SEED = 200, 1000, 15, 7


def main() -> None:
    ds = DATASETS["trips"]
    root = Path(tempfile.mkdtemp(prefix="floe-bench-"))
    try:
        table = Table.create(LocalStore(root), ds.schema, seed=1)
        for i in range(APPENDS):
            table.append(ds.generate(i * ROWS, ROWS, seed=SEED))
        mid = APPENDS * ROWS // 2
        cases = {
            "Aggregate all 200,000 rows": (
                None,
                "SELECT zone, count(*), round(avg(fare), 6) FROM t GROUP BY zone ORDER BY zone",
            ),
            "Read 500 rows by id range": (
                f"trip_id >= {mid} and trip_id < {mid + 500}",
                "SELECT count(*), round(sum(fare), 6) FROM t",
            ),
        }
        rows = []
        for name, (where, sql) in cases.items():
            stages: dict[str, list[float]] = {"open": [], "plan": [], "read": [], "sql": []}
            for _ in range(REPS):
                t0 = time.perf_counter()
                t = Table.load(LocalStore(root))
                t1 = time.perf_counter()
                plan = t.scan(filter=where).plan()
                t2 = time.perf_counter()
                # The manifests are cached by now, so planning again inside the scan is cheap.
                data = t.scan(filter=where).to_arrow()
                t3 = time.perf_counter()
                run_sql({"t": data}, sql)
                t4 = time.perf_counter()
                for k, v in zip(stages, (t1 - t0, t2 - t1, t3 - t2, t4 - t3), strict=True):
                    stages[k].append(v * 1000)
            med = {f"{k}_ms": round(statistics.median(v), 2) for k, v in stages.items()}
            rows.append({"name": name, "files_read": plan.files_after_stats, **med})
            print(rows[-1])
        common.write("breakdown", {"reps": REPS, "queries": rows}, seed=SEED, dataset="trips")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
