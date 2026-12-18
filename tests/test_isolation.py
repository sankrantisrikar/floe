"""Property 2: snapshot isolation for readers, under the seeded scheduler.

Readers run interleaved with writers that append, delete, compact and roll
back, at store-operation granularity. Three kinds of reader:

- pinned handle: loads once, re-reads its version many times
- pinned by id: re-loads the latest version each time but reads one fixed snapshot
- latest: loads the latest version each time; each read must equal the model
  state of the snapshot it loaded, so it never sees part of a commit

Snapshot expiry joins the writers in milestone 6.
"""

from __future__ import annotations

import os
import random

import pytest

from floe import Crash, Table
from floe.sim import FaultRates, Scheduler

from conftest import TRIPS_SCHEMA, count_examples
from test_concurrency import appender, compactor, deleter, replay_hint, rollbacker
from workloads import Log, batch_table, check_history, open_table, row_ids

pytestmark = pytest.mark.prop(2)

N_SEEDS = int(os.environ.get("FLOE_SEEDS", "150"))


def run(seed: int):
    rng = random.Random(seed)
    sched = Scheduler(seed, FaultRates(ambiguous_claim=0.1, transient=0.05))
    store = sched.store()
    t = Table.create(
        store,
        TRIPS_SCHEMA,
        partition_by=[("zone", "identity")] if rng.random() < 0.5 else None,
        properties={"commit.retry.max": 25},
        seed=seed,
        clock=sched.clock,
    )
    for b in (900, 901):
        t.append(batch_table(b), detail={"batch": b})
    pinned_sid = t.current_snapshot().snapshot_id

    logs, all_batches = [], [900, 901]
    for w in range(3):
        log = Log()
        logs.append(log)
        batches = [w * 100 + i for i in range(3)]
        all_batches += batches
        sched.spawn(f"app{w}", appender(store, sched, f"app{w}", batches, log))
    for name, fn in [
        ("del", lambda log: deleter(store, sched, "del", all_batches, 2, log)),
        ("cmp", lambda log: compactor(store, sched, "cmp", 2, log)),
        ("rb", lambda log: rollbacker(store, sched, "rb", 1, log)),
    ]:
        log = Log()
        logs.append(log)
        sched.spawn(name, fn(log))

    observations: list[tuple[str, int, list[int]]] = []

    def pinned_handle():
        h = open_table(store, sched, "r-handle")
        first = row_ids(h.to_arrow())
        for _ in range(8):
            assert row_ids(h.to_arrow()) == first, "a pinned handle's rows changed"
        observations.append(("pinned", h.current_snapshot().snapshot_id, first))

    def pinned_by_id():
        for _ in range(8):
            h = open_table(store, sched, "r-id")
            observations.append(
                ("by-id", pinned_sid, row_ids(h.scan(snapshot_id=pinned_sid).to_arrow()))
            )

    def latest():
        for _ in range(8):
            h = open_table(store, sched, "r-latest")
            snap = h.current_snapshot()
            observations.append(("latest", snap.snapshot_id, row_ids(h.to_arrow())))

    sched.spawn("r-handle", pinned_handle)
    sched.spawn("r-id", pinned_by_id)
    sched.spawn("r-latest", latest)
    tasks = sched.run()
    for task in tasks.values():
        assert task.error is None or isinstance(task.error, Crash), (
            f"{replay_hint(seed)}: {task.name} raised {task.error!r}"
        )
    store.hook = None
    hist = check_history(store, logs, replay_hint(seed))
    for kind, sid, rows in observations:
        assert rows == sorted(hist.model[sid]), (
            f"{replay_hint(seed)}: {kind} reader saw rows not in snapshot {sid}"
        )
    count_examples(2, len(observations))
    return observations


@pytest.mark.parametrize("seed", range(N_SEEDS))
def test_readers_see_whole_snapshots(seed):
    run(2_000_000 + seed)


def test_readers_overlap_with_writes():
    """Guard against a vacuous test: latest-readers must observe several different snapshots."""
    distinct = [len({sid for k, sid, _ in run(2_000_000 + s) if k == "latest"}) for s in range(20)]
    assert sum(d > 1 for d in distinct) >= 15, distinct
