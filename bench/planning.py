"""Planning time at 1K, 10K and 100K data files.

The table is built from real Parquet files of 10 rows each, appended in
commits of 1,000 files, partitioned by day. Planning reads only metadata, so
it is timed on its own: a fresh handle (cold cache, every manifest read and
parsed from disk) and a warm one (manifests cached). Two filters: none, and a
selective one on the partition column (one day of 100).

    uv run python bench/planning.py --sizes 1000,10000,100000
"""

from __future__ import annotations

import argparse
import datetime as dt
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

import pyarrow as pa

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

from floe import LocalStore, Table, inspect  # noqa: E402

ROWS_PER_FILE = 10
FILES_PER_COMMIT = 1000
DAYS = 100
SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False),
        pa.field("ts", pa.timestamp("us"), nullable=False),
        pa.field("v", pa.float64()),
    ]
)
T0 = dt.datetime(2026, 1, 1)


def batch(start_file: int, n_files: int) -> pa.Table:
    ids, ts, v = [], [], []
    for f in range(start_file, start_file + n_files):
        day = f % DAYS
        for r in range(ROWS_PER_FILE):
            i = f * ROWS_PER_FILE + r
            ids.append(i)
            ts.append(T0 + dt.timedelta(days=day, seconds=f % 86400))
            v.append(float(i % 997))
    return pa.table({"id": ids, "ts": ts, "v": v}, schema=SCHEMA)


def build(root: str, n_files: int) -> float:
    t = Table.create(LocalStore(root, fsync=False), SCHEMA, partition_by=[("ts", "day")], seed=1)
    t0 = time.perf_counter()
    for start in range(0, n_files, FILES_PER_COMMIT):
        k = min(FILES_PER_COMMIT, n_files - start)
        # Rows are grouped by day within a commit; one file per (day, 10 rows).
        t.append(batch(start, k), max_rows_per_file=ROWS_PER_FILE)
    return time.perf_counter() - t0


def time_plan(root: str, filt: str | None, cold: bool, reps: int) -> list[float]:
    out = []
    warm = Table.load(LocalStore(root, fsync=False))
    warm.scan(filter=filt).plan()
    for _ in range(reps):
        t = Table.load(LocalStore(root, fsync=False)) if cold else warm
        t0 = time.perf_counter()
        plan = t.scan(filter=filt).plan()
        out.append((time.perf_counter() - t0) * 1000)
    return out, plan


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", default="1000,10000,100000")
    ap.add_argument("--reps", type=int, default=5)
    a = ap.parse_args()
    filters = {"none": None, "one_day": "ts >= '2026-02-10' and ts < '2026-02-11'"}
    runs = []
    for n in [int(x) for x in a.sizes.split(",")]:
        root = tempfile.mkdtemp(prefix="floe-bench-plan-")
        try:
            build_s = build(root, n)
            st = inspect.storage(LocalStore(root))
            row = {"files": n, "build_s": round(build_s, 1), "storage": st, "plans": {}}
            for name, f in filters.items():
                for cold in (True, False):
                    ms, plan = time_plan(root, f, cold, a.reps)
                    row["plans"][f"{name}_{'cold' if cold else 'warm'}"] = {
                        "median_ms": round(statistics.median(ms), 2),
                        "min_ms": round(min(ms), 2),
                        "files_total": plan.files_total,
                        "files_planned": plan.files_after_stats,
                        "manifests_total": plan.manifests_total,
                        "manifests_kept": plan.manifests_kept,
                    }
            print(n, row["plans"])
            runs.append(row)
        finally:
            shutil.rmtree(root, ignore_errors=True)
    common.write(
        "planning",
        {
            "rows_per_file": ROWS_PER_FILE,
            "files_per_commit": FILES_PER_COMMIT,
            "partitioning": "day(ts), 100 days",
            "reps": a.reps,
            "filters": filters,
            "runs": runs,
        },
    )


if __name__ == "__main__":
    main()
