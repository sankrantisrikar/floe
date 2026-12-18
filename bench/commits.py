"""Commit throughput and retry rate at 1, 2, 4, 8 and 16 writers.

Each writer is a separate OS process appending small batches to one table on
the local filesystem (fsync on) for a fixed duration, back to back (the worst
case) or with a pause between commits (``--pause-ms``). Reported per writer
count: acknowledged commits per second, the share of commits that needed a
retry, attempts per commit, and commits that gave up.

    uv run python bench/commits.py --dataset trips --seconds 8
"""

from __future__ import annotations

import argparse
import multiprocessing as mp
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

from floe import CommitConflict, LocalStore, Table  # noqa: E402
from floe.datasets import get  # noqa: E402

ROWS = 100


def writer(root: str, dataset: str, w: int, deadline: float, q, pause_s: float) -> None:
    ds = get(dataset)
    t = Table.load(LocalStore(root), seed=1000 + w)
    acked = gave_up = 0
    attempts = []
    i = 0
    while time.time() < deadline:
        start = (w * 1_000_000) + i * ROWS
        i += 1
        try:
            r = t.append(ds.generate(start, ROWS, seed=start))
            acked += 1
            attempts.append(r.attempts)
        except CommitConflict:
            gave_up += 1
        if pause_s:
            time.sleep(pause_s)
    q.put((acked, gave_up, attempts))


def run(dataset: str, writers: int, seconds: float, pause_s: float = 0.0) -> dict:
    ds = get(dataset)
    root = tempfile.mkdtemp(prefix="floe-bench-commits-")
    try:
        Table.create(
            LocalStore(root),
            ds.schema,
            partition_by=ds.partition_by,
            properties={"commit.retry.max": 50},
            seed=1,
        )
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        start_at = time.time() + 2.0  # let every process import before the clock starts
        deadline = start_at + seconds
        procs = [
            ctx.Process(target=_delayed, args=(root, dataset, w, start_at, deadline, q, pause_s))
            for w in range(writers)
        ]
        for p in procs:
            p.start()
        results = [q.get() for _ in procs]
        for p in procs:
            p.join()
        acked = sum(r[0] for r in results)
        gave_up = sum(r[1] for r in results)
        attempts = [a for r in results for a in r[2]]
        final = Table.load(LocalStore(root))
        assert final.scan().count() == acked * ROWS, "row count does not match acknowledged commits"
        return {
            "writers": writers,
            "seconds": seconds,
            "acked_commits": acked,
            "gave_up": gave_up,
            "commits_per_s": round(acked / seconds, 2),
            "retried_share": round(sum(a > 1 for a in attempts) / len(attempts), 4)
            if attempts
            else None,
            "mean_attempts": round(statistics.mean(attempts), 3) if attempts else None,
            "max_attempts": max(attempts, default=None),
            "acked_per_writer": sorted(r[0] for r in results),
            "top_writer_share": round(max(r[0] for r in results) / acked, 4) if acked else None,
            "final_version": final.version,
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _delayed(root, dataset, w, start_at, deadline, q, pause_s):
    time.sleep(max(0.0, start_at - time.time()))
    writer(root, dataset, w, deadline, q, pause_s)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="trips")
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--writers", default="1,2,4,8,16")
    ap.add_argument(
        "--pause-ms",
        type=float,
        default=0.0,
        help="sleep between a writer's commits; 0 = back to back",
    )
    a = ap.parse_args()
    rows = []
    for n in [int(x) for x in a.writers.split(",")]:
        r = run(a.dataset, n, a.seconds, a.pause_ms / 1000)
        print(r)
        rows.append(r)
    common.write(
        "commits" if not a.pause_ms else f"commits-paced-{a.pause_ms:g}ms",
        {
            "rows_per_commit": ROWS,
            "pause_ms": a.pause_ms,
            "fsync": True,
            "store": "LocalStore",
            "process_per_writer": True,
            "runs": rows,
        },
        dataset=a.dataset,
    )


if __name__ == "__main__":
    main()
