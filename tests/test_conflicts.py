"""The conflict matrix (DESIGN.md section 5), one deterministic race per row.

``race`` lets operation B commit at the worst moment for operation A: after A
has prepared and written everything, just before A claims its version.
Rows for schema changes and expiry are tested with those operations in
milestones 5 and 6.
"""

from __future__ import annotations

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
