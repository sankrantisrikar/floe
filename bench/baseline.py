"""What do Floe's guarantees cost, against a plain folder of Parquet files?

The baseline is what people do without a table format: each writer drops a
Parquet file into a folder and DuckDB reads the folder with a glob. Same rows,
same file sizes, same compression, same fsync calls per data file. The folder
has no atomic multi-file commit, no snapshots, no safe deletes and no history,
so this measures the price of those, not a like-for-like race.

    uv run python bench/baseline.py
"""

from __future__ import annotations

import argparse
import shutil
import statistics
import tempfile
import time
from pathlib import Path

import common
import duckdb

from floe import LocalStore, Table
from floe.datasets import DATASETS
from floe.io import parquet_bytes


def stats(times: list[float]) -> dict[str, float]:
    q1, med, q3 = statistics.quantiles(times, n=4)
    return {"median": round(med, 2), "q1": round(q1, 2), "q3": round(q3, 2)}


def ms(fn, reps: int) -> dict[str, float]:
    times = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000)
    return stats(times)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--appends", type=int, default=200)
    ap.add_argument("--rows", type=int, default=1000)
    ap.add_argument("--reps", type=int, default=15)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    ds = DATASETS["trips"]
    root = Path(tempfile.mkdtemp(prefix="floe-bench-"))
    try:
        # Unpartitioned, so both sides write exactly one data file per append.
        table = Table.create(LocalStore(root / "floe"), ds.schema, seed=1)
        folder = LocalStore(root / "plain")
        batches = [ds.generate(i * a.rows, a.rows, seed=a.seed) for i in range(a.appends)]
        plain_ms, floe_ms = [], []
        # Interleaved, so drift in disk speed hits both sides alike.
        for i, batch in enumerate(batches):
            t0 = time.perf_counter()
            folder.put(f"part-{i:05d}.parquet", parquet_bytes(batch))
            t1 = time.perf_counter()
            table.append(batch)
            t2 = time.perf_counter()
            plain_ms.append((t1 - t0) * 1000)
            floe_ms.append((t2 - t1) * 1000)

        glob = str(root / "plain" / "*.parquet")
        total = a.appends * a.rows
        where = f"trip_id >= {total // 2} and trip_id < {total // 2 + 500}"
        agg = "SELECT zone, count(*) AS n, round(avg(fare), 6) AS fare FROM {} GROUP BY zone ORDER BY zone"
        point = "SELECT count(*) AS n, round(sum(fare), 6) AS fare FROM {}"

        def plain(sql: str):
            con = duckdb.connect(config={"threads": 1})  # Floe runs DuckDB with one thread
            try:
                return con.sql(sql).fetchall()
            finally:
                con.close()

        def floe(sql: str, filter: str | None = None):
            # A fresh handle: metadata is read from disk, not from the cache.
            out = Table.load(LocalStore(root / "floe")).query(sql, filter=filter)
            return [tuple(r.values()) for r in out.to_pylist()]

        queries = {
            "full": (
                lambda: plain(agg.format(f"read_parquet('{glob}')")),
                lambda: floe(agg.format("t")),
            ),
            "selective": (
                lambda: plain(point.format(f"read_parquet('{glob}') WHERE {where}")),
                lambda: floe(point.format("t"), where),
            ),
        }
        timings = {}
        for name, (p, f) in queries.items():
            assert p() == f(), f"{name}: the two sides disagree"
            timings[name] = {"plain": ms(p, a.reps), "floe": ms(f, a.reps)}
        scan = Table.load(LocalStore(root / "floe")).scan(filter=where).plan()

        labels = [
            ("append", f"Append {a.rows:,} rows"),
            ("full", f"Aggregate all {total:,} rows"),
            ("selective", "Read 500 rows by id range"),
        ]
        timings["append"] = {"plain": stats(plain_ms), "floe": stats(floe_ms)}
        comparisons = [
            {
                "name": label,
                "plain_ms": timings[k]["plain"]["median"],
                "floe_ms": timings[k]["floe"]["median"],
                "plain_quartiles_ms": [timings[k]["plain"]["q1"], timings[k]["plain"]["q3"]],
                "floe_quartiles_ms": [timings[k]["floe"]["q1"], timings[k]["floe"]["q3"]],
                "samples": len(plain_ms) if k == "append" else a.reps,
            }
            for k, label in labels
        ]
        for c in comparisons:
            print(c)
        common.write(
            "baseline",
            {
                "appends": a.appends,
                "rows_per_append": a.rows,
                "reps": a.reps,
                "fsync": True,
                "duckdb_threads": 1,
                "selective_filter": where,
                "selective_files_read_by_floe": scan.files_after_stats,
                "files": a.appends,
                "comparisons": comparisons,
            },
            seed=a.seed,
            dataset="trips",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
