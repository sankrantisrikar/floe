"""Property 7: compaction safety.

Compaction must never change table contents, and must never bring back rows
that a concurrent delete removed. Unit tests cover bin-packing and partial
commits; the scheduler test races compactions against deletes, upserts and
appends over many seeds and replays the log against a model (``check_history``).
The stateful model test (``test_model.py``) also runs ``Table.compact`` as one
of its rules, with the invariant that the table equals the oracle.
"""

from __future__ import annotations

import os
import random

import pytest
from test_conflicts import race, rows

from floe import CommitConflict, Crash, LogicalClock, SimStore, Table
from floe.metadata import DataFile
from floe.ops.compact import pack, plan_bins
from floe.sim import FaultRates, Scheduler

from conftest import TRIPS_SCHEMA, count_examples, trips
from workloads import (
    Log,
    attempt,
    batch_rows,
    batch_table,
    check_history,
    delete_batch_op,
    open_table,
)

pytestmark = pytest.mark.prop(7)

N_SEEDS = int(os.environ.get("FLOE_SEEDS", "150"))


def df(path, size, part=None):
    return DataFile(path, part or {}, 1, size, 0, {})


def test_pack_is_first_fit_decreasing():
    files = [df(f"f{i}", s) for i, s in enumerate([50, 70, 20, 30, 60, 10])]
    bins = pack(files, 100)
    assert [[f.size_bytes for f in b] for b in bins] == [[70, 30], [60, 20, 10], [50]]
    assert pack(list(reversed(files)), 100) == bins  # input order does not matter


def test_plan_bins_respects_partitions_and_size():
    files = [
        df("a1", 10, {"d": "1"}),
        df("a2", 10, {"d": "1"}),
        df("b1", 10, {"d": "2"}),  # alone in its partition: nothing to merge with
        df("big", 90, {"d": "1"}),  # not small: >= 0.75 * 100
    ]
    bins = plan_bins(files, 100)
    assert [[f.path for f in b] for b in bins] == [["a1", "a2"]]


def small_table(n=8, days=2):
    store = SimStore(clock=LogicalClock())
    t = Table.create(
        store, TRIPS_SCHEMA, partition_by=[("pickup_ts", "day")], seed=1, clock=store.clock
    )
    for i in range(n):
        t.append(trips(i * 100, 20, day=1 + i % days))
    return store, t


def test_compaction_keeps_rows_and_reduces_files():
    store, t = small_table()
    before = sorted(t.to_arrow().to_pylist(), key=lambda r: r["trip_id"])
    r = t.compact(target_file_bytes=1_000_000)
    assert r.metadata.last_commit.detail["bins"] == 2  # one per day
    assert len(t.scan().plan_files()) == 2
    assert sorted(t.to_arrow().to_pylist(), key=lambda r: r["trip_id"]) == before
    assert t.compact(target_file_bytes=1_000_000) is None  # nothing left to do


def test_compaction_output_respects_row_limit():
    _, t = small_table()
    t.compact(target_file_bytes=1_000_000, max_rows_per_file=30)
    assert all(f.record_count <= 30 for f in t.scan().plan_files())
    assert t.scan().count() == 160


def test_partial_commit_drops_only_bins_that_lost_inputs():
    store, _ = small_table()

    def delete_day1_row(t):
        t.delete("trip_id = 0")  # rewrites one day-1 file

    r = race(store, lambda t: t.compact(target_file_bytes=1_000_000), delete_day1_row)
    d = r.metadata.last_commit.detail
    assert d["bins"] == 1 and d["dropped_bins"] == 1
    t = Table.load(store)
    assert t.scan(filter="trip_id = 0").count() == 0, "a deleted row came back"
    assert t.scan().count() == 159


def test_compaction_fails_when_every_bin_lost_inputs():
    store, _ = small_table(n=4, days=1)
    with pytest.raises(CommitConflict):
        race(
            store,
            lambda t: t.compact(target_file_bytes=1_000_000),
            lambda t: t.delete("trip_id < 400"),
        )
    assert rows(store) == set()


def test_compaction_after_schema_change_reads_by_id():
    _, t = small_table()
    t.add_column("tip", "int")
    t.append(trips(5000, 3).append_column("tip", __import__("pyarrow").array([1, 2, 3], "int32")))
    t.rename_column("fare", "amount")
    before = sorted(map(str, t.to_arrow().to_pylist()))
    t.compact(target_file_bytes=1_000_000)
    assert sorted(map(str, t.to_arrow().to_pylist())) == before


# Racing compactions against deletes under the scheduler ------------------------------


def run_compaction_race(seed: int):
    rng = random.Random(seed)
    rates = FaultRates(
        crash=rng.choice([0.0, 0.01]),
        ambiguous_claim=rng.choice([0.0, 0.1]),
        transient=rng.choice([0.0, 0.05]),
        max_crashes=1,
    )
    sched = Scheduler(seed, rates)
    store = sched.store()
    t0 = Table.create(
        store,
        TRIPS_SCHEMA,
        partition_by=[("zone", "identity")] if rng.random() < 0.5 else None,
        properties={"commit.retry.max": 25},
        seed=seed,
        clock=sched.clock,
    )
    batches = list(range(1, rng.randint(4, 9)))
    for b in batches:
        t0.append(batch_table(b), detail={"batch": b})
    logs = []

    def compactor(name, n):
        log = Log()
        logs.append(log)

        def run():
            t = open_table(store, sched, name)
            for _ in range(n):
                target = rng.choice([2_000, 10_000, 1_000_000])
                attempt(
                    log,
                    "compact",
                    None,
                    lambda target=target: t.compact(target_file_bytes=target),
                )

        return run

    def deleter(name, n):
        log = Log()
        logs.append(log)
        r = random.Random(sched.writer_seed(name))

        def run():
            t = open_table(store, sched, name)
            for _ in range(n):
                b = r.choice(batches)
                attempt(log, "delete", b, lambda b=b: t.commit(delete_batch_op(b)))

        return run

    def appender(name, bs):
        log = Log()
        logs.append(log)

        def run():
            t = open_table(store, sched, name)
            for b in bs:
                attempt(log, "append", b, lambda b=b: t.append(batch_table(b), detail={"batch": b}))

        return run

    for i in range(rng.randint(1, 3)):
        sched.spawn(f"cmp{i}", compactor(f"cmp{i}", rng.randint(1, 3)))
    for i in range(rng.randint(1, 2)):
        sched.spawn(f"del{i}", deleter(f"del{i}", rng.randint(1, 3)))
    sched.spawn("app", appender("app", [100 + i for i in range(rng.randint(0, 3))]))
    tasks = sched.run()
    for task in tasks.values():
        assert task.error is None or isinstance(task.error, Crash), (seed, task.name, task.error)
    store.hook = None
    hist = check_history(store, logs, f"seed {seed}")
    compactions = [d for _, op, d, _ in hist.commits if op == "compact"]
    return hist, compactions


@pytest.mark.parametrize("seed", range(N_SEEDS))
def test_compaction_never_resurrects_deleted_rows(seed):
    hist, _ = run_compaction_race(2_000_000 + seed)
    count_examples(7, hist.snapshots_checked)


def test_compaction_race_is_not_vacuous():
    committed = partial = 0
    for seed in range(60):
        _, comps = run_compaction_race(2_000_000 + seed)
        committed += len(comps)
        partial += sum(1 for d in comps if d["dropped_bins"])
    assert committed > 40, committed
    assert partial > 0, "no compaction ever committed a partial set of bins"


def test_batches_are_whole():
    assert len(batch_rows(1)) == 6
