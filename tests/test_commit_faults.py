"""Commit behaviour under lost races, ambiguous claims and crashes (milestone 1 scope).

The full property suite for atomicity and concurrency lands in milestones 2 and 3.
"""

import pytest

from floe import CommitConflict, CommitFenced, Crash, Fault, LogicalClock, SimStore, Table
from floe.errors import AmbiguousError, TransientError

from conftest import TRIPS_SCHEMA, ids, trips


def make_table(rows=10):
    store = SimStore(clock=LogicalClock())
    t = Table.create(store, TRIPS_SCHEMA, seed=1, clock=store.clock)
    if rows:
        t.append(trips(0, rows))
    return store, t


def count_ops(fn, store):
    n0 = store.op_count
    fn()
    return store.op_count - n0


@pytest.mark.prop(3)
def test_lost_race_append_rebases():
    store, a = make_table()
    b = Table.load(store, seed=2, clock=store.clock)
    fired = {"done": False}

    def hook(op, path):
        # Just before writer A claims its version, writer B commits.
        if op == "put_if_absent" and path.startswith("log/v") and not fired["done"]:
            fired["done"] = True
            store.hook = None
            b.append(trips(1000, 5))
            store.hook = hook

    store.hook = hook
    r = a.append(trips(2000, 5))
    store.hook = None
    assert r.attempts == 2
    final = Table.load(store)
    assert ids(final.to_arrow()) == list(range(10)) + list(range(1000, 1005)) + list(
        range(2000, 2005)
    )
    chain = [s.parent_id for s in final.snapshots()]
    assert chain[1:] == [s.snapshot_id for s in final.snapshots()][:-1], "history is one line"


@pytest.mark.prop(1, 3)
def test_ambiguous_claim_that_landed_is_recognised():
    store, t = make_table()
    plan = {"armed": True}

    def hook(op, path):
        if op == "put_if_absent" and path.startswith("log/v") and plan["armed"]:
            plan["armed"] = False
            return Fault.AMBIGUOUS  # the write lands, the caller is told "unknown"
        return None

    store.hook = hook
    r = t.append(trips(100, 5))
    store.hook = None
    assert r.attempts == 1 and r.version == 3
    assert ids(Table.load(store).to_arrow()) == list(range(10)) + list(range(100, 105))


@pytest.mark.prop(1, 3)
def test_ambiguous_claim_that_lost_is_recognised():
    store, a = make_table()
    b = Table.load(store, seed=2, clock=store.clock)
    plan = {"armed": True}

    def hook(op, path):
        # B claims v3 first; A's claim of v3 then "times out" without landing.
        if op == "put_if_absent" and path == "log/v00000003.json" and plan["armed"]:
            plan["armed"] = False
            store.hook = None
            b.append(trips(1000, 5))
            store.hook = hook
            return Fault.AMBIGUOUS
        return None

    store.hook = hook
    r = a.append(trips(2000, 5))
    store.hook = None
    assert r.version == 4 and r.attempts == 2
    assert ids(Table.load(store).to_arrow()) == list(range(10)) + list(range(1000, 1005)) + list(
        range(2000, 2005)
    )


@pytest.mark.prop(1)
@pytest.mark.parametrize("fault", [Fault.CRASH, Fault.CRASH_AFTER])
def test_crash_at_every_store_op_of_an_append(fault):
    """Atomicity for one append: crash at op k, for every k. Readers see old or new, nothing else."""
    store, t = make_table()
    n = count_ops(lambda: t.append(trips(100, 30)), store)
    old, new = list(range(10)), list(range(10)) + list(range(100, 130))
    outcomes = set()
    for k in range(1, n + 1):
        store, t = make_table()
        counter = {"i": 0}

        def hook(op, path, counter=counter, k=k):
            counter["i"] += 1
            return fault if counter["i"] == k else None

        store.hook = hook
        with pytest.raises(Crash):
            t.append(trips(100, 30))
        store.hook = None
        seen = ids(Table.load(store).to_arrow())
        assert seen in (old, new), f"crash at op {k}/{n} exposed a partial table"
        outcomes.add("new" if seen == new else "old")
        # And the table keeps working afterwards.
        Table.load(store).append(trips(500, 1))
    # Crashes before the claim leave the old table; crashes after it leave the new one.
    assert outcomes == {"old", "new"}
    assert n >= 10, f"expected a commit to take many store ops, got {n}"


def test_transient_errors_are_retried():
    store, t = make_table()
    counter = {"i": 0}

    def hook(op, path):
        counter["i"] += 1
        return Fault.TRANSIENT if counter["i"] % 3 == 0 else None

    store.hook = hook
    t.append(trips(100, 5))
    store.hook = None
    assert ids(Table.load(store).to_arrow()) == list(range(10)) + list(range(100, 105))


def test_gives_up_after_max_attempts():
    store, a = make_table()
    b = Table.load(store, seed=2, clock=store.clock)

    def hook(op, path):
        # Someone else always wins the race.
        if op == "put_if_absent" and path.startswith("log/v"):
            store.hook = None
            b.append(trips(9000 + store.op_count, 1))
            store.hook = hook

    store.hook = hook
    with pytest.raises(CommitConflict):
        a.append(trips(2000, 5))
    store.hook = None
    assert 2000 not in ids(Table.load(store).to_arrow())


@pytest.mark.prop(1)
def test_slow_commit_is_fenced():
    store, t = make_table()

    def hook(op, path):
        if op == "put" and path.startswith("data/"):
            store.clock.advance(11 * 60)  # longer than the 10 minute lease

    store.hook = hook
    with pytest.raises(CommitFenced):
        t.append(trips(100, 5))
    store.hook = None
    assert ids(Table.load(store).to_arrow()) == list(range(10))
    assert not [p for p in store.paths() if p.startswith("inflight/")]


@pytest.mark.prop(1, 3)
@pytest.mark.parametrize("landed", [True, False])
def test_unresolvable_ambiguous_claim_is_reported_as_ambiguous(landed):
    """If the store keeps failing while a claim is being resolved, the caller is
    told the outcome is unknown, never that the commit failed (found as
    seed 2001292 of the isolation workload; see docs/bugs-found.md)."""
    store, t = make_table()
    other = Table.load(store, seed=2, clock=store.clock)
    claim_path = "log/v00000003.json"
    plan = {"armed": True}

    def hook(op, path):
        if path != claim_path or (plan["armed"] and op != "put_if_absent"):
            return None
        if plan["armed"]:
            plan["armed"] = False
            if not landed:  # another writer takes v3 first, so ours cannot land
                store.hook = None
                other.append(trips(1000, 5))
                store.hook = hook
            return Fault.AMBIGUOUS
        return Fault.TRANSIENT  # every retry and read-back of the claim fails

    store.hook = hook
    with pytest.raises(AmbiguousError):
        t.append(trips(100, 5))
    store.hook = None
    rows = ids(Table.load(store).to_arrow())
    assert rows == list(range(10)) + (list(range(100, 105)) if landed else list(range(1000, 1005)))


@pytest.mark.prop(1, 3)
def test_transient_failure_before_the_claim_means_not_committed():
    store, t = make_table()

    def hook(op, path):
        return Fault.TRANSIENT if op == "put" and path.endswith(".manifest.json") else None

    store.hook = hook
    with pytest.raises(TransientError):
        t.append(trips(100, 5))
    store.hook = None
    assert ids(Table.load(store).to_arrow()) == list(range(10))
