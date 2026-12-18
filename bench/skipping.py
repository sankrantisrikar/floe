"""Share of files skipped, with and without partitioning.

The same seeded rows are appended in the same batches to two tables, one with
the dataset's partition spec and one unpartitioned. For a fixed set of
selective filters, record how many files the planner skipped in each, at which
stage, and check that both tables return the same number of rows.

    uv run python bench/skipping.py --dataset trips
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

from floe import LocalStore, Table, inspect  # noqa: E402
from floe.datasets import get  # noqa: E402

QUERIES = {
    "trips": [
        "pickup_ts >= '2026-03-05' and pickup_ts < '2026-03-06'",
        "trip_id >= 50000 and trip_id < 51000",
        "zone = 'Airport' and fare > 60",
        "distance_km > 40",
        "tip is null and pickup_ts < '2026-03-03'",
    ],
    "payments": [
        "ts >= '2026-03-03' and ts < '2026-03-04'",
        "merchant_id = 42",
        "payment_id >= 50000 and payment_id < 51000",
        "amount > 2000",
        "status = 'declined' and ts >= '2026-03-05'",
    ],
    "orders": [
        "order_ts >= '2026-06-01' and order_ts < '2026-07-01'",
        "order_id >= 50000 and order_id < 51000",
        "customer_id = 777",
        "total > 600",
        "status = 'returned' and order_ts < '2026-04-01'",
    ],
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="trips")
    ap.add_argument("--batches", type=int, default=40)
    ap.add_argument("--rows", type=int, default=5000)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    ds = get(a.dataset)
    roots = {
        k: tempfile.mkdtemp(prefix=f"floe-bench-skip-{k}-")
        for k in ("partitioned", "unpartitioned")
    }
    try:
        tables = {
            "partitioned": Table.create(
                LocalStore(roots["partitioned"], fsync=False),
                ds.schema,
                partition_by=ds.partition_by,
                seed=1,
            ),
            "unpartitioned": Table.create(
                LocalStore(roots["unpartitioned"], fsync=False), ds.schema, seed=1
            ),
        }
        for b in range(a.batches):
            data = ds.generate(b * a.rows, a.rows, seed=a.seed)
            for t in tables.values():
                t.append(data)
        queries = []
        for q in QUERIES[a.dataset]:
            row = {"filter": q}
            counts = set()
            for name, t in tables.items():
                scan = t.scan(filter=q)
                p = scan.plan()
                n = scan.count()
                counts.add(n)
                stages = {}
                for s in p.skipped:
                    stages[s.stage] = stages.get(s.stage, 0) + s.files
                row[name] = {
                    "files_total": p.files_total,
                    "files_read": p.files_after_stats,
                    "skipped_share": round(1 - p.files_after_stats / p.files_total, 4)
                    if p.files_total
                    else None,
                    "skipped_by_stage": stages,
                    "bytes_total": p.bytes_total,
                    "bytes_read": p.bytes_planned,
                    "rows_matched": n,
                }
            assert len(counts) == 1, f"layouts disagree on {q}: {counts}"
            print(q, {k: row[k]["skipped_share"] for k in tables})
            queries.append(row)
        common.write(
            f"skipping-{a.dataset}",
            {
                "batches": a.batches,
                "rows_per_batch": a.rows,
                "partition_spec": [f"{t}({c})" for c, t in ds.partition_by],
                "storage": {k: inspect.storage(LocalStore(r)) for k, r in roots.items()},
                "queries": queries,
            },
            seed=a.seed,
            dataset=a.dataset,
        )
    finally:
        for r in roots.values():
            shutil.rmtree(r, ignore_errors=True)


if __name__ == "__main__":
    main()
