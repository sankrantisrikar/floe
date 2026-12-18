"""Property 1, exhaustively: a crash at every store operation of every kind of commit.

For each operation kind, count the store operations its commit performs, then
re-run it on a fresh copy of the same table once per operation index, killing
the writer there. A fresh reader must see exactly the old or the new state;
the new state if and only if the version pointer was claimed. The table must
accept further commits afterwards. Runs on the simulated store and on disk.
"""

from __future__ import annotations

import pyarrow as pa
import pytest

from floe import Crash, Fault, LocalStore, LogicalClock, SimStore, Table, TableNotFound
from floe.store import FaultyStore

from conftest import TRIPS_SCHEMA, count_examples, trips
from oracle import Oracle, canon
from predicates import Cmp, matches_py
from workloads import compact_op, delete_where_op

pytestmark = pytest.mark.prop(1)

COLUMNS = ["trip_id", "pickup_ts", "zone", "fare"]


def build(kind_store, tmp_path, name):
    if kind_store == "sim":
        inner = SimStore(clock=LogicalClock())
        clock = inner.clock
    else:
        inner = LocalStore(tmp_path / name, fsync=False)
        clock = None
    store = FaultyStore(inner)
    t = Table.create(store, TRIPS_SCHEMA, partition_by=[("zone", "identity")], seed=1, clock=clock)
    oracle = Oracle(COLUMNS)
    snaps = []
    for start, n in [(0, 30), (100, 30), (200, 30)]:
        rows = trips(start, n)
        snaps.append(t.append(rows).snapshot_id)
        oracle.append(rows.to_pylist())
    return store, clock, oracle, snaps


DELETE_PRED = Cmp("trip_id", "<", 115)
UPSERT_ROWS = trips(110, 10).set_column(2, "zone", pa.array(["zU"] * 10))  # 110-119 exist

OPS = {
    "append": (
        lambda t, snaps: t.append(trips(500, 25), max_rows_per_file=10),
        lambda o: o.append(trips(500, 25).to_pylist()),
    ),
    "delete": (
        lambda t, snaps: t.commit(delete_where_op(DELETE_PRED)),
        lambda o: o.delete(lambda r: matches_py(DELETE_PRED, r)),
    ),
    "table-delete": (
        lambda t, snaps: t.delete(DELETE_PRED.floe(), max_rows_per_file=7),
        lambda o: o.delete(lambda r: matches_py(DELETE_PRED, r)),
    ),
    "upsert": (
        lambda t, snaps: t.upsert(UPSERT_ROWS, "trip_id", max_rows_per_file=7),
        lambda o: o.upsert(UPSERT_ROWS.to_pylist(), ["trip_id"]),
    ),
    "schema": (
        lambda t, snaps: t.alter(("rename", "fare", "price"), ("add", "tip", "int")),
        lambda o: (o.schema(("rename", "fare", "price")), o.schema(("add", "tip"))),
    ),
    "compact": (lambda t, snaps: t.commit(compact_op()), lambda o: o.compact()),
    "binpack": (lambda t, snaps: t.compact(target_file_bytes=10**6), lambda o: o.compact()),
    "expire": (lambda t, snaps: t.expire_snapshots(retain_last=1), lambda o: None),
    "rollback": (lambda t, snaps: t.rollback_to(snaps[0]), lambda o: o.rollback(0)),
}


def read_rows(store, clock):
    return canon(Table.load(store, seed=99, clock=clock).to_arrow().to_pylist(), COLUMNS)


@pytest.mark.parametrize("kind_store", ["sim", "local"])
@pytest.mark.parametrize("kind", list(OPS))
@pytest.mark.parametrize("fault", [Fault.CRASH, Fault.CRASH_AFTER], ids=["before", "after"])
def test_crash_at_every_operation(kind_store, kind, fault, tmp_path):
    run, model = OPS[kind]

    store, clock, oracle, snaps = build(kind_store, tmp_path, "count")
    t = Table.load(store, seed=2, clock=clock)
    n0 = store.op_count
    run(t, snaps)
    n_ops = store.op_count - n0
    assert n_ops >= 6

    outcomes = []
    for k in range(1, n_ops + 1):
        store, clock, oracle, snaps = build(kind_store, tmp_path, f"{kind}-{fault.value}-{k}")
        old = canon(oracle.current, COLUMNS)
        model(oracle)
        new = canon(oracle.current, COLUMNS)
        t = Table.load(store, seed=2, clock=clock)
        v0 = t.version
        counter = {"i": 0}

        def hook(op, path, counter=counter, k=k):
            counter["i"] += 1
            return fault if counter["i"] == k else None

        store.hook = hook
        with pytest.raises(Crash):
            run(t, snaps)
        store.hook = None

        after = Table.load(store, seed=3, clock=clock)
        claimed = after.version == v0 + 1
        assert after.version in (v0, v0 + 1), f"op {k}/{n_ops}: version jumped"
        seen = read_rows(store, clock)
        assert seen == (new if claimed else old), (
            f"op {k}/{n_ops}: {'new' if claimed else 'old'} version has wrong rows"
        )
        outcomes.append(claimed)

        after.append(trips(900, 3).select(["trip_id", "pickup_ts"]))  # the table keeps working
        assert Table.load(store, seed=4, clock=clock).version == after.version
        count_examples(1)

    # Crashing before the claim leaves the old state, after it the new one.
    assert False in outcomes and True in outcomes
    first_new = outcomes.index(True)
    assert all(outcomes[first_new:]), "once the claim has happened, every later crash must keep it"


@pytest.mark.parametrize("kind_store", ["sim", "local"])
def test_ambiguous_claim_then_crash(kind_store, tmp_path):
    """The claim lands, the writer is told "unknown", then dies while checking. The commit stands."""
    store, clock, oracle, snaps = build(kind_store, tmp_path, "amb")
    t = Table.load(store, seed=2, clock=clock)
    v0 = t.version
    state = {"stage": 0}

    def hook(op, path):
        if op == "put_if_absent" and path.startswith("log/v") and state["stage"] == 0:
            state["stage"] = 1
            return Fault.AMBIGUOUS
        if state["stage"] == 1:
            return Fault.CRASH  # dies on its next operation, while resolving
        return None

    store.hook = hook
    with pytest.raises(Crash):
        t.append(trips(500, 5))
    store.hook = None
    oracle.append(trips(500, 5).to_pylist())
    assert Table.load(store, seed=3, clock=clock).version == v0 + 1
    assert read_rows(store, clock) == canon(oracle.current, COLUMNS)


@pytest.mark.parametrize("kind_store", ["sim", "local"])
def test_crash_during_create(kind_store, tmp_path):
    """Creating a table is a commit too: afterwards there is no table, or an empty one."""
    probe = SimStore() if kind_store == "sim" else LocalStore(tmp_path / "probe", fsync=False)
    s = FaultyStore(probe)
    Table.create(s, TRIPS_SCHEMA)
    n_ops = s.op_count
    for k in range(1, n_ops + 1):
        for fault in (Fault.CRASH, Fault.CRASH_AFTER):
            inner = (
                SimStore()
                if kind_store == "sim"
                else LocalStore(tmp_path / f"c{k}{fault.value}", fsync=False)
            )
            store = FaultyStore(
                inner,
                hook=lambda op, path, k=k, fault=fault, c=[0]: (
                    c.__setitem__(0, c[0] + 1),
                    fault if c[0] == k else None,
                )[1],
            )
            with pytest.raises(Crash):
                Table.create(store, TRIPS_SCHEMA)
            store.hook = None
            try:
                t = Table.load(store)
            except TableNotFound:
                Table.create(store, TRIPS_SCHEMA)  # nothing visible, so creating again works
                continue
            assert t.version == 1 and t.to_arrow().num_rows == 0
            t.append(pa.Table.from_pylist([], schema=TRIPS_SCHEMA))
