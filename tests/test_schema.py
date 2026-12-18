"""Property 6: schema evolution by column id.

Unit tests pin each change and its errors. ``SchemaMachine`` interleaves schema
changes with writes (append, delete, upsert, compaction, rollback) and, after
every step, reads every snapshot two ways: with the schema it was written
under, and with today's schema. So every old data file is read under every
later schema. The oracle (``oracle.py``) models schema changes as plain dict
key edits and never sees a column id. Names are drawn from a small pool, so
dropping a column and adding another with the same name happens often; the
old values must never come back.
"""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile

import pyarrow as pa
import pytest
from hypothesis import event
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from floe import LocalStore, SchemaError, SimStore, Table

from conftest import TRIPS_SCHEMA, count_examples, trips
from oracle import Oracle, canon
from predicates import Cmp, In, IsNull, matches_py, row_values

BASE = ["trip_id", "pickup_ts", "zone", "fare"]
POOL = ["x", "y", "z", "w"]
INITIAL = {"int": "long", "float": "double", "string": None}


# Unit tests ------------------------------------------------------------------


def table():
    t = Table.create(SimStore(), TRIPS_SCHEMA, partition_by=[("pickup_ts", "day")], seed=1)
    t.append(trips(0, 10))
    return t


def test_add_reads_null_from_old_files():
    t = table()
    t.add_column("tip", "int")
    assert t.to_arrow().column("tip").to_pylist() == [None] * 10
    assert t.schema.by_name("tip").id == 5


def test_drop_then_readd_same_name_never_resurrects():
    t = table()
    t.add_column("tip", "int")
    t.append([{"trip_id": 100, "pickup_ts": dt.datetime(2026, 3, 1), "tip": 42}])
    t.drop_column("tip")
    t.add_column("tip", "int")
    assert t.schema.by_name("tip").id == 6
    assert set(t.to_arrow().column("tip").to_pylist()) == {None}
    assert t.scan(filter="tip = 42").count() == 0
    assert t.scan(filter="tip is null").count() == 11
    # The old snapshot, read as it was, still has its value.
    old = t.snapshots()[1].snapshot_id
    assert 42 in t.scan(snapshot_id=old).to_arrow().column("tip").to_pylist()


def test_rename_keeps_data_and_stats():
    t = table()
    t.rename_column("fare", "amount")
    assert t.to_arrow().column("amount").to_pylist() == trips(0, 10).column("fare").to_pylist()
    plan = t.scan(filter="amount > 1000").plan()
    assert plan.files_after_stats == 0  # stats are keyed by id, so they survive the rename
    with pytest.raises(Exception, match="no column named 'fare'"):
        t.scan(filter="fare > 1").plan()


def test_widen_and_reorder():
    t = table()
    t.add_column("n", "int")
    t.append([{"trip_id": 50, "pickup_ts": dt.datetime(2026, 3, 1), "n": 7}])
    t.widen_column("n", "long")
    t.reorder_columns(["n", "zone", "trip_id", "pickup_ts", "fare"])
    out = t.to_arrow()
    assert out.schema.names == ["n", "zone", "trip_id", "pickup_ts", "fare"]
    assert out.schema.field("n").type == pa.int64()
    assert sorted(x for x in out.column("n").to_pylist() if x is not None) == [7]
    assert t.scan(filter="n >= 7").count() == 1


def test_make_optional_and_several_steps_in_one_commit():
    t = table()
    r = t.alter(("make_optional", "trip_id"), ("add", "a", "string"), ("rename", "a", "b"))
    assert not t.schema.by_name("trip_id").required
    assert t.schema.names[-1] == "b"
    assert len(r.metadata.schema_log[-1]["changes"]) == 3
    assert r.snapshot_id is None  # metadata only: no new snapshot


@pytest.mark.parametrize(
    "steps, match",
    [
        ([("drop", "pickup_ts")], "partition spec uses it"),
        ([("drop", "nope")], "no column"),
        ([("add", "zone", "int")], "already used"),
        ([("rename", "zone", "fare")], "already used"),
        ([("widen", "fare", "float")], "cannot change"),
        ([("widen", "zone", "long")], "cannot change"),
        ([("add", "q", "map<int,int>")], "unsupported type"),
        ([("reorder", ["zone"])], "every column"),
        ([("frobnicate", "zone")], "unknown schema change"),
    ],
)
def test_invalid_changes(steps, match):
    t = table()
    v = t.version
    with pytest.raises(SchemaError, match=match):
        t.alter(*steps)
    assert Table.load(t.env.raw_store).version == v


def test_append_of_dropped_column_is_rejected():
    t = table()
    t.add_column("tip", "int")
    t.drop_column("tip")
    with pytest.raises(SchemaError, match="not in table schema"):
        t.append([{"trip_id": 1, "pickup_ts": dt.datetime(2026, 3, 1), "tip": 1}])


# The stateful property ----------------------------------------------------------


class SchemaMachine(RuleBasedStateMachine):
    @initialize(
        kind=st.sampled_from(["sim", "local"]),
        partitioning=st.sampled_from(
            [None, [("pickup_ts", "day")], [("trip_id", "bucket[3]")], [("zone", "identity")]]
        ),
        first=st.lists(row_values(), min_size=1, max_size=20),
    )
    def init(self, kind, partitioning, first):
        self.dir = tempfile.mkdtemp(prefix="floe-schema-") if kind == "local" else None
        store = LocalStore(self.dir, fsync=False) if self.dir else SimStore()
        self.table = Table.create(store, TRIPS_SCHEMA, partition_by=partitioning, seed=1)
        self.store = store
        self.oracle = Oracle(BASE)
        self.types: dict[str, str] = {}  # extra column name -> current type
        self.snap_ids: list[int] = []
        self.next_id = 0
        self.salt = 0
        self.append_rows(first)
        count_examples(6)

    # Helpers

    def extras(self) -> list[str]:
        return [c for c in self.oracle.columns if c not in BASE]

    def extra_value(self, name: str, tid: int):
        """Deterministic values per column, with nulls. Floats are exact in float32."""
        h = (tid * 31 + self.salt * 7 + len(name)) % 11
        if h == 0:
            return None
        t = self.types[name]
        if t in ("int", "long"):
            return h - 5
        if t in ("float", "double"):
            return h / 4
        return f"s{h % 4}"

    def rows(self, values):
        out = []
        for v in values:
            r = {"trip_id": self.next_id, **v}
            for c in self.extras():
                r[c] = self.extra_value(c, self.next_id)
            out.append(r)
            self.next_id += 1
        return out

    def arrow(self, rows):
        return pa.Table.from_pylist(rows, schema=self.table.refresh().schema.to_arrow())

    def record(self, result):
        self.snap_ids.append(result.snapshot_id)

    def append_rows(self, values):
        self.salt += 1
        rows = self.rows(values)
        r = self.table.append(self.arrow(rows), max_rows_per_file=7)
        self.oracle.append(rows)
        self.record(r)

    def change(self, step, oracle_step=None):
        self.table.alter(step)
        self.oracle.schema(oracle_step or step)
        event(f"schema change: {step[0]}")

    # Data rules

    @rule(values=st.lists(row_values(), min_size=1, max_size=15))
    def append(self, values):
        self.append_rows(values)

    @rule(data=st.data())
    def delete(self, data):
        choices = [
            Cmp("trip_id", op, data.draw(st.integers(0, self.next_id))) for op in ("<", ">=")
        ]
        for c in self.extras():
            choices.append(IsNull(c))
            if self.types[c] in ("int", "long"):
                choices.append(Cmp(c, data.draw(st.sampled_from(["<", ">", "=="])), 0))
            if self.types[c] == "string":
                choices.append(In(c, ("s1", "s2")))
        pred = data.draw(st.sampled_from(choices), label="pred")
        r = self.table.delete(pred.floe())
        self.oracle.delete(lambda row: matches_py(pred, row))
        self.record(r)

    @rule(data=st.data())
    def upsert(self, data):
        existing = sorted({r["trip_id"] for r in self.oracle.current})
        if not existing:
            return
        ids = data.draw(st.lists(st.sampled_from(existing), min_size=1, max_size=5, unique=True))
        values = data.draw(st.lists(row_values(), min_size=len(ids), max_size=len(ids)))
        self.salt += 1
        rows = []
        for tid, v in zip(ids, values, strict=True):
            r = {"trip_id": tid, **v}
            for c in self.extras():
                r[c] = self.extra_value(c, tid)
            rows.append(r)
        res = self.table.upsert(self.arrow(rows), "trip_id")
        self.oracle.upsert(rows, ["trip_id"])
        self.record(res)

    @rule()
    def compact(self):
        from workloads import compact_op

        r = self.table.commit(compact_op())
        self.oracle.compact()
        self.record(r)

    @rule(data=st.data())
    def rollback(self, data):
        k = data.draw(st.integers(0, len(self.snap_ids) - 1), label="target")
        r = self.table.rollback_to(self.snap_ids[k])
        self.oracle.rollback(k)
        self.record(r)

    # Schema rules

    @precondition(lambda self: len(self.extras()) < len(POOL))
    @rule(data=st.data(), ftype=st.sampled_from(sorted(INITIAL)))
    def add(self, data, ftype):
        name = data.draw(st.sampled_from([n for n in POOL if n not in self.oracle.columns]))
        self.change(("add", name, ftype))
        self.types[name] = ftype

    @precondition(lambda self: self.extras())
    @rule(data=st.data())
    def drop(self, data):
        name = data.draw(st.sampled_from(self.extras()))
        self.change(("drop", name))
        del self.types[name]

    @rule(data=st.data(), ftype=st.sampled_from(sorted(INITIAL)))
    def drop_and_readd(self, data, ftype):
        """The case property 6 is about: a dropped name comes back as a new column."""
        if not self.extras():
            name = data.draw(st.sampled_from(POOL))
            self.change(("add", name, ftype))
            self.types[name] = ftype
            self.append_rows(data.draw(st.lists(row_values(), min_size=1, max_size=5)))
        name = data.draw(st.sampled_from(self.extras()))
        self.change(("drop", name))
        del self.types[name]
        self.change(("add", name, ftype))
        self.types[name] = ftype

    @precondition(lambda self: self.extras() and len(self.extras()) < len(POOL))
    @rule(data=st.data())
    def rename(self, data):
        old = data.draw(st.sampled_from(self.extras()))
        new = data.draw(st.sampled_from([n for n in POOL if n not in self.oracle.columns]))
        self.change(("rename", old, new))
        self.types[new] = self.types.pop(old)

    @precondition(lambda self: any(INITIAL[t] for t in self.types.values() if t in INITIAL))
    @rule(data=st.data())
    def widen(self, data):
        name = data.draw(st.sampled_from([n for n, t in self.types.items() if INITIAL.get(t)]))
        new = INITIAL[self.types[name]]
        conv = int if new == "long" else float
        self.change(("widen", name, new), ("widen", name, conv))
        self.types[name] = new

    @rule(data=st.data())
    def reorder(self, data):
        cols = data.draw(st.permutations(self.oracle.columns))
        self.change(("reorder", list(cols)))

    # Checks

    def same(self, got: pa.Table, rows, columns):
        assert got.schema.names == columns
        assert canon(got.to_pylist(), columns) == canon(rows, columns)

    @invariant()
    def current_matches(self):
        if not hasattr(self, "table"):
            return
        fresh = Table.load(self.store)
        assert fresh.schema.names == self.oracle.columns
        self.same(fresh.to_arrow(), self.oracle.current, self.oracle.columns)

    @invariant()
    def every_snapshot_under_every_schema(self):
        if not hasattr(self, "table"):
            return
        fresh = Table.load(self.store)
        for k, sid in enumerate(self.snap_ids):
            as_written = fresh.scan(snapshot_id=sid).to_arrow()
            self.same(as_written, self.oracle.snapshots[k], self.oracle.snap_columns[k])
            today = fresh.scan(snapshot_id=sid, current_schema=True).to_arrow()
            self.same(today, self.oracle.view(k), self.oracle.columns)
            count_examples(6)

    def teardown(self):
        if hasattr(self, "table"):
            ids = [f.id for s in self.table.metadata.schemas for f in s.fields]
            event(f"schemas per run: {min(len(self.table.metadata.schemas), 6)}+")
            names = {}
            for s in self.table.metadata.schemas:
                for f in s.fields:
                    names.setdefault(f.name, set()).add(f.id)
            if any(len(v) > 1 for v in names.values()):
                event("a name was reused with a new column id")
            assert len(set(ids)) <= self.table.metadata.last_column_id
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


TestSchemaEvolution = pytest.mark.prop(6)(SchemaMachine.TestCase)
pytestmark = pytest.mark.prop(6)
