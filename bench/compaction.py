"""Query time before and after compaction, and metadata size as a share of data.

A table is built from many small appends (the small-file problem), a fixed
DuckDB query is timed over a full scan, the table is compacted with Floe's
bin-packing, and the same query is timed again. Timings are the median of
several runs in one process; the file read is included, since that is what
compaction changes.

    uv run python bench/compaction.py --dataset trips
"""

from __future__ import annotations

import argparse
import math
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

from floe import LocalStore, Table, inspect  # noqa: E402
from floe.datasets import get  # noqa: E402

SQL = {
    "trips": "SELECT zone, count(*) AS n, avg(fare) AS fare FROM t GROUP BY zone ORDER BY zone",
    "payments": "SELECT currency, count(*) AS n, sum(amount) AS total FROM t GROUP BY currency ORDER BY currency",
    "orders": "SELECT region, count(*) AS n, sum(total) AS total FROM t GROUP BY region ORDER BY region",
}


def same_results(a: list[dict], b: list[dict]) -> bool:
    if len(a) != len(b):
        return False
    for x, y in zip(a, b, strict=True):
        for k in x:
            u, v = x[k], y[k]
            if isinstance(u, float) and isinstance(v, float):
                if not math.isclose(u, v, rel_tol=1e-9):
                    return False
            elif u != v:
                return False
    return True


def timed(t: Table, sql: str, reps: int) -> tuple[float, list]:
    out = []
    result = None
    for _ in range(reps):
        fresh = Table.load(t.env.raw_store)  # cold metadata cache each time
        t0 = time.perf_counter()
        result = fresh.query(sql)
        out.append((time.perf_counter() - t0) * 1000)
    return statistics.median(out), result.to_pylist()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="trips")
    ap.add_argument("--appends", type=int, default=400)
    ap.add_argument("--rows", type=int, default=250)
    ap.add_argument("--reps", type=int, default=7)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    ds = get(a.dataset)
    root = tempfile.mkdtemp(prefix="floe-bench-compact-")
    try:
        t = Table.create(
            LocalStore(root, fsync=False), ds.schema, partition_by=ds.partition_by, seed=1
        )
        for b in range(a.appends):
            t.append(ds.generate(b * a.rows, a.rows, seed=a.seed))
        sql = SQL[a.dataset]
        before_files = len(t.scan().plan_files())
        before_storage = inspect.storage(LocalStore(root))
        before_ms, before_rows = timed(t, sql, a.reps)
        t0 = time.perf_counter()
        r = t.compact(target_file_bytes=64 * 1024 * 1024)
        compact_s = time.perf_counter() - t0
        after_files = len(t.scan().plan_files())
        after_ms, after_rows = timed(t, sql, a.reps)
        # Exact for counts and keys; floats only up to summation order, since
        # DuckDB adds values in file order and compaction changes that order.
        assert same_results(before_rows, after_rows), "compaction changed query results"
        t.expire_snapshots(retain_last=1)
        t.remove_orphans(min_age_ms=0)
        after_gc_storage = inspect.storage(LocalStore(root))
        out = {
            "appends": a.appends,
            "rows_per_append": a.rows,
            "rows": a.appends * a.rows,
            "sql": sql,
            "reps": a.reps,
            "files_before": before_files,
            "files_after": after_files,
            "query_ms_before": round(before_ms, 2),
            "query_ms_after": round(after_ms, 2),
            "speedup": round(before_ms / after_ms, 2),
            "compaction_s": round(compact_s, 2),
            "compaction_detail": r.metadata.last_commit.detail if r else None,
            "storage_before_compaction": before_storage,
            "storage_after_expire_and_gc": after_gc_storage,
        }
        print({k: v for k, v in out.items() if not k.startswith("storage")})
        common.write(f"compaction-{a.dataset}", out, seed=a.seed, dataset=a.dataset)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
