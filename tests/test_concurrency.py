"""Concurrent writers under the seeded scheduler, plus real threads and processes on disk.

Property 3 (no lost updates) and the serializability of row-level changes.
Every simulated run is reproducible from its seed:

    FLOE_SEED=1234 uv run pytest tests/test_concurrency.py -k replay -s
"""

from __future__ import annotations

import multiprocessing as mp
import os
import random
import threading

import pyarrow as pa
import pytest

from floe import CommitConflict, Crash, LocalStore, Table
from floe.ops import delete_op, upsert_op
from floe.sim import FaultRates, Scheduler

from conftest import TRIPS_SCHEMA, count_examples
from workloads import (
    ACKED,
    ROWS_PER_BATCH,
    Log,
    attempt,
    batch_table,
    check_history,
    compact_op,
    delete_batch_op,
    open_table,
)

N_SEEDS = int(os.environ.get("FLOE_SEEDS", "150"))


def replay_hint(seed: int) -> str:
    return f"seed {seed} (replay: FLOE_SEED={seed} uv run pytest tests/test_concurrency.py -k replay -s)"


def setup(sched: Scheduler, partitioned: bool):
    store = sched.store()
    Table.create(
        store,
        TRIPS_SCHEMA,
        partition_by=[("zone", "identity")] if partitioned else None,
        properties={"commit.retry.max": 25},
        seed=sched.seed,
        clock=sched.clock,
    )
    return store


def appender(store, sched, name, batches, log):
    def run():
        t = open_table(store, sched, name)
        for b in batches:
            attempt(log, "append", b, lambda b=b: t.append(batch_table(b), detail={"batch": b}))

    return run


def deleter(store, sched, name, candidates, n, log):
    rng = random.Random(sched.writer_seed(name))

    def run():
        t = open_table(store, sched, name)
        for _ in range(n):
            b = rng.choice(candidates)
            planned = rng.random() < 0.5  # Table.delete with a filter, or the raw primitive

            def op(b=b, planned=planned):
                if planned:
                    f = f"trip_id >= {b * 1000} and trip_id <= {b * 1000 + 999}"
                    return t.commit(delete_op(f, detail={"batch": b}))
                return t.commit(delete_batch_op(b))

            for _try in range(3):  # re-plan from scratch on conflict, as a caller would
                if attempt(log, "delete", b, op) != "failed":
                    break

    return run


def upserter(store, sched, name, candidates, n, log):
    """Upsert whole batches, existing or new. A batch must never end up twice."""
    rng = random.Random(sched.writer_seed(name))

    def run():
        t = open_table(store, sched, name)
        for _ in range(n):
            b = rng.choice(candidates)
            data = batch_table(b).set_column(2, "zone", pa.array([f"u{b % 3}"] * ROWS_PER_BATCH))

            def op(b=b, data=data):
                return t.commit(upsert_op(data, ["trip_id"], detail={"batch": b}))

            for _try in range(3):
                if attempt(log, "upsert", b, op) != "failed":
                    break

    return run


def schema_changer(store, sched, name, n, log):
    def run():
        t = open_table(store, sched, name)
        for i in range(n):
            attempt(log, "schema", None, lambda i=i: t.add_column(f"c{i}", "int"))

    return run


def compactor(store, sched, name, n, log):
    def run():
        t = open_table(store, sched, name)
        for _ in range(n):
            attempt(log, "compact", None, lambda: t.commit(compact_op()))

    return run


def rollbacker(store, sched, name, n, log):
    rng = random.Random(sched.writer_seed(name))

    def run():
        t = open_table(store, sched, name)
        for _ in range(n):
            snaps = t.refresh().snapshots
            for _wait in range(60):  # each refresh is a yield point, so others make progress
                if len(snaps) >= 3:
                    break
                snaps = t.refresh().snapshots
            if len(snaps) < 2:
                continue
            target = rng.choice(snaps[:-1]).snapshot_id
            attempt(log, "rollback", None, lambda target=target: t.rollback_to(target))

    return run


def run_appenders(seed: int):
    rng = random.Random(seed)
    writers = rng.choice([2, 3, 4, 6, 8])
    per_writer = rng.randint(1, 4)
    rates = FaultRates(
        crash=rng.choice([0.0, 0.0, 0.01, 0.03]),
        ambiguous_claim=rng.choice([0.0, 0.1, 0.3]),
        transient=rng.choice([0.0, 0.05]),
        max_crashes=writers - 1,
    )
    sched = Scheduler(seed, rates)
    store = setup(sched, partitioned=rng.random() < 0.5)
    logs = []
    for w in range(writers):
        log = Log()
        logs.append(log)
        batches = [w * 100 + i for i in range(per_writer)]
        sched.spawn(f"w{w}", appender(store, sched, f"w{w}", batches, log))
    tasks = sched.run()
    for t in tasks.values():
        assert t.error is None or isinstance(t.error, Crash), (
            f"{replay_hint(seed)}: {t.name} raised {t.error!r}"
        )
    store.hook = None
    hist = check_history(store, logs, replay_hint(seed))
    acked = sum(o[2] == ACKED for log in logs for o in log.outcomes)
    return sched, hist, acked


def run_mixed(seed: int):
    rng = random.Random(seed)
    n_app = rng.randint(2, 4)
    rates = FaultRates(
        crash=rng.choice([0.0, 0.01]),
        ambiguous_claim=rng.choice([0.0, 0.1]),
        transient=rng.choice([0.0, 0.05]),
        max_crashes=1,
    )
    sched = Scheduler(seed, rates)
    store = setup(sched, partitioned=rng.random() < 0.5)
    logs = []
    all_batches = []
    for w in range(n_app):
        log = Log()
        logs.append(log)
        batches = [w * 100 + i for i in range(rng.randint(2, 4))]
        all_batches += batches
        sched.spawn(f"app{w}", appender(store, sched, f"app{w}", batches, log))
    for name, make in [
        ("del", lambda log: deleter(store, sched, "del", all_batches, rng.randint(1, 3), log)),
        ("cmp", lambda log: compactor(store, sched, "cmp", rng.randint(1, 2), log)),
        ("rb", lambda log: rollbacker(store, sched, "rb", rng.randint(0, 2), log)),
        (
            "ups",
            lambda log: upserter(
                store, sched, "ups", all_batches + [900, 901], rng.randint(0, 2), log
            ),
        ),
        ("sch", lambda log: schema_changer(store, sched, "sch", rng.randint(0, 2), log)),
    ]:
        log = Log()
        logs.append(log)
        sched.spawn(name, make(log))
    tasks = sched.run()
    for t in tasks.values():
        assert t.error is None or isinstance(t.error, Crash), (
            f"{replay_hint(seed)}: {t.name} raised {t.error!r}"
        )
    store.hook = None
    hist = check_history(store, logs, replay_hint(seed))
    count_examples(4, hist.snapshots_checked)
    return sched, hist, logs


@pytest.mark.prop(3)
@pytest.mark.parametrize("seed", range(N_SEEDS))
def test_appenders_no_lost_updates(seed):
    run_appenders(seed)


@pytest.mark.prop(3, 4, 5, 7)
@pytest.mark.parametrize("seed", range(N_SEEDS))
def test_mixed_workload_matches_serial_replay(seed):
    run_mixed(1_000_000 + seed)


@pytest.mark.prop(3)
def test_simulation_actually_races():
    """Guard against a vacuous suite: the seeds above must produce real conflicts and retries."""
    conflicts = retries = ambiguous = crashes = 0
    for seed in range(40):
        sched, _, _ = run_appenders(seed)
        sig = sched.trace_signature()
        claims = [e for e in sig if e[1] == "put_if_absent" and e[2].startswith("log/v")]
        conflicts += len(claims) - len({e[2] for e in claims})
        ambiguous += sum(e[3] == "ambiguous" for e in sig)
        crashes += sum(e[3] in ("crash", "crash_after") for e in sig)
        retries += sum(1 for e in sig if e[1] == "put" and "-a2." in e[2])
    assert conflicts > 50 and retries > 20 and ambiguous > 5 and crashes > 0, (
        conflicts,
        retries,
        ambiguous,
        crashes,
    )


def test_same_seed_same_run():
    a, ha, _ = run_appenders(77)
    b, hb, _ = run_appenders(77)
    assert a.trace_signature() == b.trace_signature()
    assert ha.commits == hb.commits
    c, _, _ = run_appenders(78)
    assert c.trace_signature() != a.trace_signature()


def test_replay():
    """Run one seed with full output, for debugging a reported failure."""
    seed = int(os.environ.get("FLOE_SEED", "0"))
    sched, hist, logs = run_mixed(seed)
    for e in sched.trace:
        print(e.step, e.task, e.op, e.path, e.fault or "")
    for v, op, detail, cid in hist.commits:
        print(f"v{v} {op} {detail} {cid}")


# Real concurrency on the local filesystem ------------------------------------


@pytest.mark.prop(3)
def test_local_threads_no_lost_updates(tmp_path):
    store = LocalStore(tmp_path, fsync=False)
    Table.create(store, TRIPS_SCHEMA, properties={"commit.retry.max": 100})
    logs = [Log() for _ in range(8)]
    barrier = threading.Barrier(8)

    def work(w):
        t = Table.load(store)
        barrier.wait()
        for i in range(6):
            b = w * 100 + i
            attempt(logs[w], "append", b, lambda b=b: t.append(batch_table(b), detail={"batch": b}))

    threads = [threading.Thread(target=work, args=(w,)) for w in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert all(o[2] == ACKED for log in logs for o in log.outcomes)
    hist = check_history(store, logs, "local threads")
    assert hist.versions == 1 + 8 * 6


def _process_writer(root: str, w: int, n: int, q) -> None:
    store = LocalStore(root)
    t = Table.load(store)
    out = []
    for i in range(n):
        b = w * 100 + i
        try:
            r = t.append(batch_table(b), detail={"batch": b})
            out.append(("append", b, ACKED, r.commit_id))
        except CommitConflict:
            out.append(("append", b, "failed", ""))
    q.put(out)


@pytest.mark.prop(3)
def test_local_processes_no_lost_updates(tmp_path):
    store = LocalStore(tmp_path)
    Table.create(store, TRIPS_SCHEMA, properties={"commit.retry.max": 100})
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_process_writer, args=(str(tmp_path), w, 5, q)) for w in range(4)]
    for p in procs:
        p.start()
    logs = []
    for _ in procs:
        log = Log()
        log.outcomes = q.get(timeout=120)
        logs.append(log)
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    assert all(o[2] == ACKED for log in logs for o in log.outcomes)
    hist = check_history(store, logs, "local processes")
    assert hist.versions == 1 + 4 * 5
