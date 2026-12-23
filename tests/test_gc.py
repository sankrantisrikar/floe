"""Property 9: garbage collection safety.

Expiry and orphan removal must never delete a file that a retained snapshot
reaches, or that an in-flight commit will make reachable. Unit tests pin each
protection (minimum age, live leases, the commit fence, metadata needed by a
live commit). The scheduler test runs writers, slow writers, crashing writers,
snapshot expiry and an orphan sweeper with no minimum age (leases are the only
protection) together, over many seeds.
"""

from __future__ import annotations

import os
import random

import pytest

from floe import (
    CommitConflict,
    CommitFenced,
    Crash,
    Fault,
    LogicalClock,
    SimStore,
    SnapshotNotFound,
    Table,
)
from floe.env import Env
from floe.gc import commit_id_of, reachable, remove_orphans
from floe.log import load_latest
from floe.ops import AppendOp
from floe.sim import FaultRates, Scheduler

from conftest import TRIPS_SCHEMA, count_examples, trips
from workloads import Log, attempt, batch_table, check_history, delete_batch_op, open_table

pytestmark = pytest.mark.prop(9)

N_SEEDS = int(os.environ.get("FLOE_SEEDS", "150"))
TTL_MS = 5_000
MARGIN_MS = 500


def new_table(n=4, **props):
    store = SimStore(clock=LogicalClock())
    properties = {"commit.lease.ttl-ms": TTL_MS, "commit.lease.margin-ms": MARGIN_MS, **props}
    t = Table.create(
        store,
        TRIPS_SCHEMA,
        partition_by=[("zone", "identity")],
        properties=properties,
        seed=1,
        clock=store.clock,
    )
    for i in range(n):
        t.append(trips(i * 100, 10))
    return store, t


def all_reachable_exist(store, t: Table) -> None:
    meta = t.refresh()
    for path in reachable(t.env, meta.snapshots):
        assert store.exists(path), f"{path} is reachable from a retained snapshot but missing"


def test_commit_id_of_every_file_kind():
    cid = "c0123456789abcdef"
    for path in [
        f"data/zone=z1/{cid}-00003.parquet",
        f"data/{cid}-00000.parquet",
        f"metadata/m-{cid}-a2-1.manifest.json",
        f"metadata/snap-123456-{cid}-a1.mlist.json",
        f"metadata/v00000004-{cid}-a3.metadata.json",
        f"inflight/{cid}.json",
    ]:
        assert commit_id_of(path) == cid, path
    assert commit_id_of(f"data/zone={cid}/other.parquet") is None  # partition values do not count


# Expiry -----------------------------------------------------------------------


def test_expire_keeps_current_and_last_k_and_deletes_only_unshared_files():
    store, t = new_table(n=5)
    t.delete("trip_id < 100")  # the first batch's file is now reached only by old snapshots
    ids = [s.snapshot_id for s in t.snapshots()]
    r = t.expire_snapshots(retain_last=2)
    assert r.expired_snapshot_ids == sorted(ids[:-2])
    assert [s.snapshot_id for s in t.snapshots()] == ids[-2:]
    with pytest.raises(SnapshotNotFound):
        t.scan(snapshot_id=ids[0])
    # The retained pre-delete snapshot still reaches every data file.
    assert not any(p.startswith("data/") for p in r.deleted_files)
    t.scan(snapshot_id=ids[-2]).to_arrow()
    r = t.expire_snapshots(retain_last=1)
    assert [p for p in r.deleted_files if p.startswith("data/")], "the deleted batch's file stayed"
    all_reachable_exist(store, t)
    assert t.scan().count() == 40


def test_expire_by_age():
    store, t = new_table(n=3)
    cutoff = t.snapshots()[1].timestamp_ms
    r = t.expire_snapshots(older_than_ms=cutoff, retain_last=1)
    assert (
        r.expired_snapshot_ids == [t.metadata.snapshot_log[0][1]]
        or len(r.expired_snapshot_ids) == 1
    )
    assert len(t.snapshots()) == 2
    assert t.expire_snapshots(older_than_ms=cutoff, retain_last=1) is None


def test_rollback_rebases_over_an_expiry_that_kept_its_target():
    """Expiry changes no rows, so it does not invalidate a rollback whose target survives."""
    store, t = new_table(n=4)
    target = t.snapshots()[2]
    done = []

    def expire_first(op, path):
        if op == "put_if_absent" and path.startswith("log/v") and not done:
            done.append(1)
            store.hook = None
            Table.load(store, clock=store.clock, seed=5).expire_snapshots(retain_last=2)
        return None

    store.hook = expire_first
    try:
        r = t.rollback_to(target.snapshot_id)
    finally:
        store.hook = None
    assert r.attempts == 2
    assert Table.load(store).scan().count() == 30


def test_rollback_to_expired_snapshot_conflicts():
    from floe import CommitConflict

    _, t = new_table(n=3)
    first = t.snapshots()[0].snapshot_id
    t.expire_snapshots(retain_last=1)
    with pytest.raises(CommitConflict):
        t.rollback_to(first)


# Orphans --------------------------------------------------------------------------


def crash_at_claim(store, fn):
    """Run ``fn`` and kill the writer at its version claim: everything but the claim is written."""

    def hook(op, path):
        if op == "put_if_absent" and path.startswith("log/v"):
            return Fault.CRASH
        return None

    store.hook = hook
    try:
        with pytest.raises(Crash):
            fn()
    finally:
        store.hook = None


def test_orphans_of_a_dead_commit_wait_for_lease_expiry():
    store, t = new_table()
    before = set(store.paths())
    crash_at_claim(store, lambda: t.append(trips(900, 10)))
    leftovers = set(store.paths()) - before
    assert any(p.startswith("data/") for p in leftovers)
    assert any(p.startswith("inflight/") for p in leftovers)

    r = t.remove_orphans(min_age_ms=0)
    assert r.kept_live_lease > 0 and not r.deleted, "files of a live lease were deleted"

    store.clock.advance((TTL_MS + 1) / 1000)
    r = t.remove_orphans(min_age_ms=0)
    assert r.stale_leases_deleted == 1
    assert set(store.paths()) - before <= {"log/_hint"}, sorted(set(store.paths()) - before)
    all_reachable_exist(store, t)
    assert t.scan().count() == 40


def test_min_age_protects_young_files():
    store, t = new_table()
    crash_at_claim(store, lambda: t.append(trips(900, 10)))
    store.clock.advance((TTL_MS + 1) / 1000)  # lease expired, files young relative to min age
    r = t.remove_orphans(min_age_ms=60_000)
    assert r.kept_too_young > 0 and not r.deleted
    assert t.remove_orphans(min_age_ms=60_000, dry_run=True).kept_too_young > 0


def test_sweep_during_an_inflight_commit_keeps_its_files():
    """The sweep runs between a commit writing its files and claiming its version."""
    store, t = new_table()
    swept = []

    def hook(op, path):
        if op == "put_if_absent" and path.startswith("log/v") and not swept:
            store.hook = None
            swept.append(Table.load(store, clock=store.clock).remove_orphans(min_age_ms=0))
            store.hook = hook
        return None

    store.hook = hook
    try:
        t.append(trips(900, 10))
    finally:
        store.hook = None
    assert swept[0].kept_live_lease > 0 and not swept[0].deleted
    all_reachable_exist(store, t)
    assert Table.load(store).scan().count() == 50


def test_slow_commit_is_fenced_and_its_files_collected():
    store, t = new_table()
    v = t.version
    slowed = []

    def hook(op, path):
        if op == "put" and path.startswith("data/") and not slowed:
            slowed.append(path)
            store.clock.advance((TTL_MS + 1000) / 1000)  # the writer stalls past its lease
        return None

    store.hook = hook
    try:
        with pytest.raises(CommitFenced):
            t.append(trips(900, 10))
    finally:
        store.hook = None
    assert Table.load(store).version == v
    t.remove_orphans(min_age_ms=0)
    assert not store.exists(slowed[0])
    all_reachable_exist(store, t)


def test_sweep_keeps_metadata_a_live_commit_needs():
    """A commit whose base is old must still find the metadata of every later version."""
    store, t = new_table()
    done = []

    def others_then_sweep(op, path):
        if op == "put_if_absent" and path.startswith("log/v") and not done:
            done.append(1)
            store.hook = None
            other = Table.load(store, clock=store.clock, seed=5)
            for i in range(5):
                other.append(trips(2000 + i * 10, 5))
            r = other.remove_orphans(min_age_ms=0, keep_metadata=1)
            assert r.live_leases == 1
            store.hook = others_then_sweep
        return None

    store.hook = others_then_sweep
    try:
        r = t.append(trips(900, 10))  # loses the race, validates against 5 newer versions
    finally:
        store.hook = None
    assert r.attempts == 2
    assert Table.load(store).scan().count() == 40 + 25 + 10


def test_sweep_before_the_lease_is_visible_is_a_conflict_not_a_missing_file():
    """The base is loaded before the lease is written. A sweep in that gap may
    delete metadata of versions the writer later has to validate against. The
    commit cannot be checked, so it must be refused as a conflict."""
    store, t = new_table()
    done = []

    def others_then_sweep(op, path):
        if op == "put" and path.startswith("inflight/") and not done:
            done.append(1)
            store.hook = None
            other = Table.load(store, clock=store.clock, seed=5)
            for i in range(3):
                other.append(trips(2000 + i * 10, 5))
            r = other.remove_orphans(min_age_ms=0, keep_metadata=1)
            assert r.live_leases == 0 and r.deleted
            store.hook = others_then_sweep
        return None

    store.hook = others_then_sweep
    try:
        with pytest.raises(CommitConflict):
            t.append(trips(900, 10))
    finally:
        store.hook = None
    assert Table.load(store).scan().count() == 40 + 15  # nothing of the refused append


def test_metadata_older_than_keep_is_deleted():
    store, t = new_table(n=6)
    r = t.remove_orphans(min_age_ms=0, keep_metadata=2)
    meta_left = [p for p in store.paths() if p.endswith(".metadata.json")]
    assert len(meta_left) == 2 and r.deleted
    assert Table.load(store).scan().count() == 60


# Random interleavings under the scheduler ---------------------------------------


class SlowAppendOp(AppendOp):
    """An append that stalls in the middle, sometimes past its lease."""

    def __init__(self, data, clock, stall_s, **kw):
        super().__init__(data, **kw)
        self.clock = clock
        self.stall_s = stall_s

    def prepare(self, ctx, base):
        super().prepare(ctx, base)
        self.clock.advance(self.stall_s)


def run_gc_race(seed: int):
    rng = random.Random(seed)
    rates = FaultRates(
        crash=rng.choice([0.0, 0.01, 0.02]),
        ambiguous_claim=rng.choice([0.0, 0.1]),
        transient=rng.choice([0.0, 0.05]),
        max_crashes=2,
    )
    sched = Scheduler(seed, rates)
    store = sched.store()
    Table.create(
        store,
        TRIPS_SCHEMA,
        partition_by=[("zone", "identity")] if rng.random() < 0.5 else None,
        properties={
            "commit.retry.max": 25,
            "commit.lease.ttl-ms": TTL_MS,
            "commit.lease.margin-ms": MARGIN_MS,
        },
        seed=seed,
        clock=sched.clock,
    )
    logs: list[Log] = []
    problems: list[str] = []

    def writer(name, fn):
        log = Log()
        logs.append(log)
        sched.spawn(name, lambda: fn(open_table(store, sched, name), log))

    def appends(first):
        def run(t, log):
            for b in range(first, first + rng.randint(2, 4)):
                attempt(log, "append", b, lambda b=b: t.append(batch_table(b), detail={"batch": b}))

        return run

    def slow_appends(t, log):
        for b in range(500, 500 + rng.randint(1, 3)):
            stall = rng.choice([0.0, 1.0, 4.0, 6.0, 9.0])
            op = SlowAppendOp(batch_table(b), sched.clock, stall, detail={"batch": b})
            attempt(log, "append", b, lambda op=op: t.commit(op))

    def deletes(t, log):
        for _ in range(rng.randint(1, 3)):
            b = rng.choice([1, 2, 3, 101, 102])
            attempt(log, "delete", b, lambda b=b: t.commit(delete_batch_op(b)))

    def compactions(t, log):
        for _ in range(rng.randint(1, 2)):
            for _wait in range(80):
                if len(t.refresh().snapshots) >= 4:
                    break
            attempt(log, "compact", None, lambda: t.compact(target_file_bytes=1_000_000))

    def expiries(t, log):
        for _ in range(rng.randint(1, 3)):
            k = rng.randint(1, 3)
            for _wait in range(80):  # each refresh is a yield point: let history build up
                if len(t.refresh().snapshots) > k + 1:
                    break
            attempt(log, "expire", None, lambda k=k: t.expire_snapshots(retain_last=k))

    def sweeps(t, log):
        env = Env(store, clock=sched.clock)
        for _ in range(rng.randint(1, 4)):
            remove_orphans(env, min_age_ms=0, keep_metadata=10**9)
            # Everything reachable must exist, unless an expiry has since made it unreachable.
            # A concurrent expiry may delete files of snapshots this metadata still
            # lists. A missing file is a bug only if the latest version still reaches it.
            meta = load_latest(env)
            missing = {
                p
                for p in reachable(env, meta.snapshots, missing_ok=True)
                if not env.store.exists(p)
            }
            if missing:
                missing &= reachable(env, load_latest(env).snapshots, missing_ok=True)
            if missing:
                problems.append(f"sweep lost reachable files: {sorted(missing)[:3]}")

    writer("app0", appends(1))
    writer("app1", appends(101))
    writer("slow", slow_appends)
    writer("del", deletes)
    writer("cmp", compactions)
    writer("exp", expiries)
    writer("gc", sweeps)
    tasks = sched.run()
    for task in tasks.values():
        assert task.error is None or isinstance(task.error, Crash), (seed, task.name, task.error)
    assert not problems, (seed, problems)
    store.hook = None
    env = Env(store, clock=sched.clock)
    final = load_latest(env)
    for p in reachable(env, final.snapshots):
        assert store.exists(p), (seed, p)
    remove_orphans(env, min_age_ms=0, keep_metadata=10**9)  # a last sweep with nothing running
    hist = check_history(store, logs, f"seed {seed}")
    return hist, logs


@pytest.mark.parametrize("seed", range(N_SEEDS))
def test_gc_never_deletes_needed_files(seed):
    hist, _ = run_gc_race(3_000_000 + seed)
    count_examples(9, hist.snapshots_checked)


def test_gc_race_is_not_vacuous():
    """The seeds above must include fenced commits, expiries and slow commits that still succeed."""
    from collections import Counter

    c = Counter()
    for seed in range(40):
        hist, logs = run_gc_race(3_000_000 + seed)
        c["expire"] += sum(op == "expire" for _, op, _, _ in hist.commits)
        c["compact"] += sum(op == "compact" for _, op, _, _ in hist.commits)
        for log in logs:
            for kind, batch, outcome, _ in log.outcomes:
                if kind == "append" and batch is not None and batch >= 500:
                    c[f"slow {outcome}"] += 1
    assert c["expire"] > 10 and c["compact"] > 5, c
    assert c["slow acked"] > 5 and c["slow failed"] > 5, c
