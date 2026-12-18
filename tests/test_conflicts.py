"""The conflict matrix (DESIGN.md section 5), one deterministic race per row.

``race`` lets operation B commit at the worst moment for operation A: after A
has prepared and written everything, just before A claims its version.
Rows for expiry are tested with that operation in milestone 6.
"""

from __future__ import annotations

import pyarrow as pa
import pyarrow.compute  # noqa: F401  (pa.compute in assertions)
import pytest

from floe import CommitConflict, LogicalClock, SimStore, Table

from conftest import TRIPS_SCHEMA
from workloads import batch_rows, batch_table, compact_op, delete_batch_op, row_ids

pytestmark = pytest.mark.prop(3)


def fresh(batches=(1, 2)):
    store = SimStore(clock=LogicalClock())
    t = Table.create(
        store, TRIPS_SCHEMA, partition_by=[("zone", "identity")], seed=1, clock=store.clock
    )
    for b in batches:
        t.append(batch_table(b), detail={"batch": b})
    return store


def race(store, a_fn, b_fn):
    """Run A; just before A's first claim, run B to completion. Return A's result or error."""
    a = Table.load(store, seed=10, clock=store.clock)
    b = Table.load(store, seed=20, clock=store.clock)
    fired = []

    def hook(op, path):
        if op == "put_if_absent" and path.startswith("log/v") and not fired:
            fired.append(path)
            store.hook = None
            b_fn(b)
            store.hook = hook
        return None

    store.hook = hook
    try:
        return a_fn(a)
    finally:
        store.hook = None
        assert fired, "B never ran: A did not reach its claim"


def rows(store):
    return set(row_ids(Table.load(store).to_arrow()))


APPEND = lambda n: lambda t: t.append(batch_table(n), detail={"batch": n})  # noqa: E731
DELETE = lambda n: lambda t: t.commit(delete_batch_op(n))  # noqa: E731
COMPACT = lambda t: t.commit(compact_op())  # noqa: E731


def ROLLBACK(t):
    return t.rollback_to(t.refresh().snapshots[0].snapshot_id)


def test_append_vs_append_rebases():
    store = fresh()
    r = race(store, APPEND(3), APPEND(4))
    assert r.attempts == 2
    assert rows(store) == batch_rows(1) | batch_rows(2) | batch_rows(3) | batch_rows(4)


@pytest.mark.parametrize("winner", [DELETE(1), COMPACT], ids=["delete", "compact"])
def test_append_vs_data_ops_rebases(winner):
    store = fresh()
    race(store, APPEND(3), winner)
    assert batch_rows(3) <= rows(store)


def test_append_vs_rollback_conflicts():
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, APPEND(3), ROLLBACK)
    assert rows(store) == batch_rows(1)


def test_delete_vs_append_of_matching_rows_conflicts():
    # A deletes batch 3 while B appends batch 3. Serializable: A must not miss B's rows.
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, DELETE(3), APPEND(3))
    assert batch_rows(3) <= rows(store)


def test_delete_vs_append_of_other_rows_rebases():
    store = fresh()
    r = race(store, DELETE(1), APPEND(3))
    assert r.attempts == 2
    assert rows(store) == batch_rows(2) | batch_rows(3)


def test_delete_vs_delete_of_same_files_conflicts():
    store = fresh(batches=(1,))  # one batch: both deletes rewrite the same files
    with pytest.raises(CommitConflict):
        race(store, DELETE(1), DELETE(1))
    assert rows(store) == set()


def test_delete_vs_delete_of_disjoint_files_rebases():
    store = fresh()
    race(store, DELETE(1), DELETE(2))
    assert rows(store) == set()


@pytest.mark.prop(7)
def test_delete_vs_compaction_conflicts():
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, DELETE(1), COMPACT)
    assert rows(store) == batch_rows(1) | batch_rows(2)


@pytest.mark.prop(7)
def test_compaction_vs_delete_conflicts_and_never_resurrects():
    # Property 7's core case: compaction read batch 1's files, then a delete removed them.
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, COMPACT, DELETE(1))
    assert rows(store) == batch_rows(2), "deleted rows came back"


def test_compaction_vs_append_rebases():
    store = fresh()
    r = race(store, COMPACT, APPEND(3))
    assert r.attempts == 2
    assert rows(store) == batch_rows(1) | batch_rows(2) | batch_rows(3)


@pytest.mark.parametrize(
    "winner",
    [APPEND(3), DELETE(1), COMPACT, ROLLBACK],
    ids=["append", "delete", "compact", "rollback"],
)
def test_rollback_vs_anything_conflicts(winner):
    store = fresh()
    before = None

    def b(t):
        nonlocal before
        winner(t)
        before = rows(store)

    with pytest.raises(CommitConflict):
        race(store, ROLLBACK, b)
    assert rows(store) == before


def test_rollback_restores_contents_as_a_new_snapshot():
    store = fresh(batches=(1, 2, 3))
    t = Table.load(store)
    first = t.snapshots()[0]
    r = t.rollback_to(first.snapshot_id)
    snap = t.current_snapshot()
    assert snap.snapshot_id == r.snapshot_id != first.snapshot_id
    assert snap.parent_id == t.snapshots()[-2].snapshot_id
    assert rows(store) == batch_rows(1)
    t.rollback_to(t.snapshots()[-2].snapshot_id)  # roll back the rollback
    assert rows(store) == batch_rows(1) | batch_rows(2) | batch_rows(3)


def test_rewrite_rejects_unknown_kind():
    from floe.ops import RewriteFilesOp

    with pytest.raises(ValueError):
        RewriteFilesOp("append", lambda ctx, base: ([], []))


# Schema changes (milestone 5) --------------------------------------------------

ADD_COL = lambda name: lambda t: t.add_column(name, "int")  # noqa: E731


def TABLE_DELETE(n):
    return lambda t: t.delete(f"trip_id >= {n * 1000} and trip_id <= {n * 1000 + 999}")


def UPSERT(n, zone):
    data = batch_table(n).set_column(2, "zone", pa.array([zone] * 6))
    return lambda t: t.upsert(data, "trip_id")


def test_append_vs_schema_change_rebases_and_reads_by_id():
    store = fresh()
    r = race(store, APPEND(3), ADD_COL("tip"))
    assert r.attempts == 2
    t = Table.load(store)
    assert t.schema.names[-1] == "tip"
    assert rows(store) == batch_rows(1) | batch_rows(2) | batch_rows(3)
    assert set(t.to_arrow().column("tip").to_pylist()) == {None}


def test_append_vs_drop_of_its_column_rebases():
    store = fresh()
    race(store, APPEND(3), lambda t: t.drop_column("fare"))
    t = Table.load(store)
    assert "fare" not in t.schema.names
    assert rows(store) == batch_rows(1) | batch_rows(2) | batch_rows(3)


@pytest.mark.parametrize("loser", [TABLE_DELETE(1), UPSERT(1, "zq")], ids=["delete", "upsert"])
def test_row_level_vs_schema_change_conflicts(loser):
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, loser, ADD_COL("tip"))
    assert rows(store) == batch_rows(1) | batch_rows(2)


def test_schema_vs_schema_conflicts():
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, ADD_COL("a"), ADD_COL("b"))
    assert Table.load(store).schema.names[-1] == "b"


@pytest.mark.parametrize(
    "winner", [APPEND(3), DELETE(1), COMPACT], ids=["append", "delete", "compact"]
)
def test_schema_vs_data_ops_rebases(winner):
    store = fresh()
    r = race(store, ADD_COL("tip"), winner)
    assert r.attempts == 2
    assert Table.load(store).schema.names[-1] == "tip"


def test_compaction_vs_schema_change_rebases():
    store = fresh()
    race(store, COMPACT, ADD_COL("tip"))
    assert rows(store) == batch_rows(1) | batch_rows(2)


# Planned deletes and upserts (milestone 5) -----------------------------------------


def test_table_delete_vs_append_of_matching_rows_conflicts():
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, TABLE_DELETE(3), APPEND(3))
    assert batch_rows(3) <= rows(store)


def test_table_delete_vs_append_of_other_rows_rebases_using_stats():
    # B's file is ruled out by its trip_id stats, so A rebases instead of failing.
    store = fresh()
    r = race(store, TABLE_DELETE(1), APPEND(3))
    assert r.attempts == 2
    assert rows(store) == batch_rows(2) | batch_rows(3)


def test_upsert_vs_append_of_same_keys_conflicts():
    # Without the check, the table would end with two rows per key.
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, UPSERT(3, "zq"), APPEND(3))
    t = Table.load(store).to_arrow()
    assert sorted(t.column("trip_id").to_pylist()) == sorted(
        batch_rows(1) | batch_rows(2) | batch_rows(3)
    )


def test_upsert_vs_upsert_of_same_keys_conflicts():
    store = fresh()
    with pytest.raises(CommitConflict):
        race(store, UPSERT(1, "za"), UPSERT(1, "zb"))
    t = Table.load(store).to_arrow()
    assert len(t) == 12 and t.filter(pa.compute.equal(t["zone"], "zb")).num_rows == 6


def test_upsert_vs_append_of_other_keys_rebases():
    store = fresh()
    r = race(store, UPSERT(1, "zq"), APPEND(3))
    assert r.attempts == 2
    t = Table.load(store).to_arrow()
    assert sorted(t.column("trip_id").to_pylist()) == sorted(
        batch_rows(1) | batch_rows(2) | batch_rows(3)
    )
