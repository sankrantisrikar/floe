"""Stateful property tests: random operation sequences against the table and the oracle.

Properties covered here (numbering from DESIGN.md section 8.2):

1. Atomicity: a ``crash`` rule kills a commit at a random store operation; a
   fresh reader must see exactly the old or the new oracle state, and which one
   must agree with whether the version was claimed.
2. Isolation (sequential part): a pinned reader keeps returning its snapshot.
4. Model equivalence: after every step the table equals the oracle. Steps
   include append, delete (planned with pruning, and the full-scan rewrite
   primitive), upsert, overwrite, compaction and rollback.
5. Time travel: every snapshot, by id and by timestamp, equals oracle state k.

Runs on the simulated store and on the real filesystem.
"""

from __future__ import annotations

import shutil
import tempfile

import pyarrow as pa
import pytest
from hypothesis import event
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from floe import Crash, Fault, LocalStore, LogicalClock, SimStore, SnapshotNotFound, Table
from floe.store import FaultyStore

from conftest import TRIPS_SCHEMA, count_examples
from oracle import Oracle, canon
from predicates import matches_py, predicates, row_values
from workloads import compact_op, delete_where_op

COLUMNS = ["trip_id", "pickup_ts", "zone", "fare"]
PARTITIONINGS = [
    None,
    [("pickup_ts", "day")],
    [("zone", "identity")],
    [("pickup_ts", "month"), ("trip_id", "bucket[4]")],
    [("zone", "truncate[1]")],
]


def rows_of(t: pa.Table):
    return canon(t.to_pylist(), COLUMNS)


class TableMachine(RuleBasedStateMachine):
    @initialize(
        kind=st.sampled_from(["sim", "local"]),
        partitioning=st.sampled_from(PARTITIONINGS),
        first=st.lists(row_values(), min_size=1, max_size=40),
    )
    def init(self, kind, partitioning, first):
        self.dir = None
        if kind == "local":
            self.dir = tempfile.mkdtemp(prefix="floe-model-")
            inner = LocalStore(self.dir, fsync=False)
            self.clock = None
        else:
            inner = SimStore(clock=LogicalClock())
            self.clock = inner.clock
        self.store = FaultyStore(inner)
        self.seed = 0
        self.table = Table.create(
            self.store,
            TRIPS_SCHEMA,
            partition_by=partitioning,
            seed=self.next_seed(),
            clock=self.clock,
        )
        self.oracle = Oracle(COLUMNS)
        self.snap_ids: list[int] = []  # parallel to oracle.snapshots
        self.next_id = 0
        self.pinned: list[tuple[Table, int]] = []
        self.expired: set[int] = set()  # oracle snapshot indexes removed by expiry
        self._do("append", (self.make_rows(first), 7))
        count_examples(4)

    def next_seed(self) -> int:
        self.seed += 1
        return self.seed

    def reopen(self) -> Table:
        return Table.load(self.store, seed=self.next_seed(), clock=self.clock)

    def make_rows(self, values):
        rows = []
        for v in values:
            rows.append({"trip_id": self.next_id, **v})
            self.next_id += 1
        return rows

    # Operations -------------------------------------------------------------

    def _apply(self, kind, arg):
        """Run one operation on the library. Returns the commit result."""
        if kind == "append":
            rows, split = arg
            return self.table.append(
                pa.Table.from_pylist(rows, schema=TRIPS_SCHEMA), max_rows_per_file=split
            )
        if kind == "delete":
            return self.table.delete(arg.floe(), max_rows_per_file=8)
        if kind == "delete_raw":  # the RewriteFiles primitive with a full-scan plan
            return self.table.commit(delete_where_op(arg))
        if kind == "upsert":
            return self.table.upsert(
                pa.Table.from_pylist(arg, schema=TRIPS_SCHEMA), "trip_id", max_rows_per_file=6
            )
        if kind == "overwrite":
            pred, rows = arg
            return self.table.overwrite(
                pred.floe(), pa.Table.from_pylist(rows, schema=TRIPS_SCHEMA)
            )
        if kind == "compact":
            return self.table.commit(compact_op())
        if kind == "binpack":
            return self.table.compact(target_file_bytes=arg)
        if kind == "expire":
            return self.table.expire_snapshots(retain_last=arg)
        if kind == "rollback":
            return self.table.rollback_to(self.snap_ids[arg])
        raise AssertionError(kind)

    def _model(self, kind, arg):
        if kind == "append":
            return self.oracle.append(arg[0])
        if kind in ("delete", "delete_raw"):
            return self.oracle.delete(lambda r: matches_py(arg, r))
        if kind == "upsert":
            return self.oracle.upsert(arg, ["trip_id"])
        if kind == "overwrite":
            pred, rows = arg
            return self.oracle.overwrite(lambda r: matches_py(pred, r), rows)
        if kind in ("compact", "binpack"):
            return self.oracle.compact()
        if kind == "rollback":
            return self.oracle.rollback(arg)
        raise AssertionError(kind)

    def _do(self, kind, arg):
        r = self._apply(kind, arg)
        if kind == "expire":
            if r is not None:
                self._expired(r.expired_snapshot_ids)
            return
        if r is None:  # bin-packing found nothing to do: no commit
            return
        self._model(kind, arg)
        self.snap_ids.append(r.snapshot_id)

    def _expired(self, ids):
        gone = set(ids)
        self.expired |= {k for k, sid in enumerate(self.snap_ids) if sid in gone}
        self.pinned = [(h, k) for h, k in self.pinned if k not in self.expired]
        event("expire committed")

    def retained(self) -> list[int]:
        return [k for k in range(len(self.snap_ids)) if k not in self.expired]

    @rule(values=st.lists(row_values(), max_size=25), split=st.integers(1, 30))
    def append(self, values, split):
        self._do("append", (self.make_rows(values), split))

    @rule(values=st.lists(row_values(), min_size=5, max_size=30))
    def append_more(self, values):
        """A second append rule, so appends outweigh deletes and tables stay non-trivial."""
        self._do("append", (self.make_rows(values), 10))

    @rule(pred=predicates())
    def delete(self, pred):
        self._do("delete", pred)

    @rule(pred=predicates())
    def delete_raw(self, pred):
        self._do("delete_raw", pred)

    def upsert_rows(self, data):
        """Rows for an upsert: some existing trip ids (replaced) and some new ones."""
        existing = sorted({r["trip_id"] for r in self.oracle.current})
        old = data.draw(
            st.lists(st.sampled_from(existing), unique=True, max_size=8)
            if existing
            else st.just([]),
            label="replaced ids",
        )
        values = data.draw(st.lists(row_values(), min_size=len(old), max_size=len(old) + 6))
        rows = [{"trip_id": tid, **v} for tid, v in zip(old, values, strict=False)]
        return rows + self.make_rows(values[len(old) :])

    @rule(data=st.data())
    def upsert(self, data):
        rows = self.upsert_rows(data)
        if rows:
            self._do("upsert", rows)

    @rule(pred=predicates(), values=st.lists(row_values(), max_size=10))
    def overwrite(self, pred, values):
        self._do("overwrite", (pred, self.make_rows(values)))

    @precondition(lambda self: self.snap_ids)
    @rule()
    def compact(self):
        self._do("compact", None)

    @rule(size=st.sampled_from([1_000, 4_000, 1_000_000]))
    def binpack(self, size):
        """Table.compact: bin-packing per partition (property 7: contents unchanged)."""
        self._do("binpack", size)

    @precondition(lambda self: len(self.snap_ids) >= 3)
    @rule(keep=st.integers(1, 3))
    def expire(self, keep):
        self._do("expire", keep)

    @precondition(lambda self: self.snap_ids)
    @rule(data=st.data())
    def rollback(self, data):
        self._do("rollback", data.draw(st.sampled_from(self.retained()), label="target"))

    @rule(
        data=st.data(),
        kind=st.sampled_from(["append", "delete", "upsert", "compact", "rollback"]),
        fault=st.sampled_from([Fault.CRASH, Fault.CRASH_AFTER]),
        at=st.integers(1, 24),
    )
    def crash(self, data, kind, fault, at):
        """Property 1: kill the writer at its ``at``-th store operation."""
        if kind == "append":
            arg = (self.make_rows(data.draw(st.lists(row_values(), min_size=1, max_size=10))), 4)
        elif kind == "delete":
            arg = data.draw(predicates())
        elif kind == "upsert":
            arg = self.upsert_rows(data)
            if not arg:
                return
        elif kind == "rollback":
            if not self.snap_ids:
                return
            arg = data.draw(st.sampled_from(self.retained()))
        else:
            arg = None
        old_version = self.table.refresh().version
        n = {"i": 0}

        def hook(op, path):
            n["i"] += 1
            return fault if n["i"] == at else None

        self.store.hook = hook
        try:
            r = self._apply(kind, arg)
            crashed = False
        except Crash:
            crashed = True
        finally:
            self.store.hook = None

        fresh = self.reopen()
        if not crashed:
            event(f"crash rule: {kind} finished before op {at}")
            self._model(kind, arg)
            self.snap_ids.append(r.snapshot_id)
        elif fresh.version == old_version + 1:
            # The claim landed before the crash: the commit is durable.
            assert fresh.metadata.last_commit.operation == kind
            event(f"crash rule: {kind} crashed after its claim (new state)")
            self._model(kind, arg)
            self.snap_ids.append(fresh.current_snapshot().snapshot_id)
        else:
            assert fresh.version == old_version, "a crashed commit left a gap or extra version"
            event(f"crash rule: {kind} crashed before its claim (old state)")
        self.table = fresh
        count_examples(1)

    @rule()
    def pin_reader(self):
        """Property 2: remember a reader pinned at the current version."""
        if self.snap_ids:
            self.pinned.append((self.reopen(), len(self.snap_ids) - 1))
            self.pinned = self.pinned[-3:]

    @precondition(lambda self: self.snap_ids)
    @rule(data=st.data())
    def time_travel(self, data):
        """Property 5 for one random retained snapshot, by id and by timestamp."""
        k = data.draw(st.sampled_from(self.retained()), label="k")
        self.check_snapshot(self.reopen(), k)
        count_examples(5)

    # Checks -----------------------------------------------------------------

    def check_snapshot(self, t: Table, k: int):
        if k in self.expired:
            with pytest.raises(SnapshotNotFound):
                t.scan(snapshot_id=self.snap_ids[k])
            return
        expected = canon(self.oracle.snapshots[k], COLUMNS)
        sid = self.snap_ids[k]
        assert rows_of(t.scan(snapshot_id=sid).to_arrow()) == expected, f"snapshot {k} by id"
        snap = t.metadata.snapshot_by_id(sid)
        assert rows_of(t.scan(as_of_ms=snap.timestamp_ms).to_arrow()) == expected, (
            f"snapshot {k} by time"
        )
        if k + 1 < len(self.snap_ids) and k + 1 not in self.expired:
            nxt = t.metadata.snapshot_by_id(self.snap_ids[k + 1]).timestamp_ms
            assert t.metadata.snapshot_as_of(nxt - 1).snapshot_id == sid

    @invariant()
    def matches_oracle(self):
        """Property 4: a fresh reader and the writer's handle both see the oracle's current state."""
        if not hasattr(self, "table"):
            return
        expected = canon(self.oracle.current, COLUMNS)
        assert rows_of(self.reopen().to_arrow()) == expected
        assert rows_of(self.table.to_arrow()) == expected

    @invariant()
    def history_is_one_line(self):
        if not hasattr(self, "table"):
            return
        meta = self.reopen().metadata
        kept = self.retained()
        assert [s.snapshot_id for s in meta.snapshots] == [self.snap_ids[k] for k in kept]
        parents = [s.parent_id for s in meta.snapshots]
        assert parents == [self.snap_ids[k - 1] if k else None for k in kept]
        summary = meta.current_snapshot().summary if meta.snapshots else {"total_rows": 0}
        assert summary["total_rows"] == len(self.oracle.current)

    @invariant()
    def pinned_readers_are_stable(self):
        for handle, k in getattr(self, "pinned", []):
            assert rows_of(handle.to_arrow()) == canon(self.oracle.snapshots[k], COLUMNS)
        if getattr(self, "pinned", None):
            count_examples(2)

    def teardown(self):
        if hasattr(self, "table"):
            n = len(self.snap_ids)
            event(
                f"snapshots per run: {'0' if n == 0 else '1-5' if n <= 5 else '6-15' if n <= 15 else '16+'}"
            )
            rows = len(self.oracle.current)
            event(f"final rows: {'0' if rows == 0 else '1-20' if rows <= 20 else '21+'}")
            fresh = self.reopen()
            for k in range(len(self.snap_ids)):
                self.check_snapshot(fresh, k)
        if getattr(self, "dir", None):
            shutil.rmtree(self.dir, ignore_errors=True)


TestTableModel = pytest.mark.prop(1, 2, 4, 5, 7)(TableMachine.TestCase)
