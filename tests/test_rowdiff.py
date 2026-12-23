"""Row-level snapshot diff, checked against the oracle's full copies of both snapshots."""

from __future__ import annotations

from collections import Counter

import pytest
from hypothesis import given
from hypothesis import strategies as st

from floe import LogicalClock, SimStore, Table
from floe.rowdiff import row_diff

from conftest import TRIPS_SCHEMA, trips
from oracle import Oracle, canon


def new_table(rows=20, per_file=5):
    store = SimStore(clock=LogicalClock())
    t = Table.create(store, TRIPS_SCHEMA, seed=1, clock=store.clock)
    for i in range(0, rows, per_file):
        t.append(trips(i, per_file))
    return t


def ends(t):
    s = t.snapshots()
    return s[-2].snapshot_id, s[-1].snapshot_id


def test_one_updated_row_is_one_changed_cell():
    t = new_table()
    row = {**t.scan(filter="trip_id = 7").to_arrow().to_pylist()[0], "fare": 999.0}
    before = row["fare"], t.scan(filter="trip_id = 7").to_arrow().column("fare")[0].as_py()
    t.upsert([row], "trip_id")
    d = row_diff(t, *ends(t), ["trip_id"])
    assert (d["added"], d["removed"], d["changed"]) == (0, 0, 1)
    assert d["rewritten_unchanged"] == 4  # the rest of the one file that was replaced
    assert d["files_shared"] == 3
    (c,) = d["changed_rows"]
    assert c["key"] == {"trip_id": 7}
    assert [(x["column"], x["before"], x["after"]) for x in c["cells"]] == [
        ("fare", before[1], before[0])
    ]


def test_compaction_changes_no_rows():
    t = new_table()
    t.compact()
    d = row_diff(t, *ends(t), ["trip_id"])
    assert (d["added"], d["removed"], d["changed"]) == (0, 0, 0)
    assert d["rewritten_unchanged"] == 20


def test_schema_changes_are_matched_by_id_and_are_not_row_changes():
    t = new_table()
    t.alter(("rename", "fare", "fare_usd"), ("drop", "zone"), ("add", "zone", "string"))
    t.compact()  # rewrites every row under the new schema
    d = row_diff(t, *ends(t), ["trip_id"])
    assert d["schema"]["renamed"] == [{"id": 4, "before": "fare", "after": "fare_usd"}]
    assert [f["id"] for f in d["schema"]["dropped"]] == [3]
    assert [(f["id"], f["name"]) for f in d["schema"]["added"]] == [(5, "zone")]
    assert (d["added"], d["removed"], d["changed"]) == (0, 0, 0)


def test_current_snapshot_is_compared_with_todays_schema():
    t = new_table()
    t.add_column("surge", "double")  # a version, but no snapshot
    d = row_diff(t, *ends(t), ["trip_id"])
    assert [f["name"] for f in d["schema"]["added"]] == ["surge"]


def test_duplicate_keys_are_not_paired():
    t = new_table(rows=5)
    t.append(trips(0, 5))
    first = t.snapshots()[-1].snapshot_id
    t.upsert([{**t.scan(filter="trip_id = 1").to_arrow().to_pylist()[0], "fare": 1.0}], "trip_id")
    d = row_diff(t, first, t.snapshots()[-1].snapshot_id, ["trip_id"])
    assert (d["added"], d["removed"], d["changed"]) == (1, 2, 0)


def test_nan_equals_nan():
    t = new_table(rows=5)
    row = t.scan(filter="trip_id = 1").to_arrow().to_pylist()[0]
    t.upsert([{**row, "fare": float("nan")}], "trip_id")
    t.compact(min_input_files=2)
    t.upsert([{**row, "trip_id": 2, "fare": 5.0}], "trip_id")
    d = row_diff(t, *ends(t), ["trip_id"])
    assert d["changed"] == 1 and d["changed_rows"][0]["key"] == {"trip_id": 2}


def test_too_large_reads_nothing_and_order_is_checked():
    t = new_table()
    a, b = t.snapshots()[0].snapshot_id, t.snapshots()[-1].snapshot_id
    d = row_diff(t, a, b, ["trip_id"], max_rows=3)
    assert d["too_large"] and d["rows_read"] == 0 and d["rows_to_compare"] == 15
    with pytest.raises(ValueError):
        row_diff(t, b, a, ["trip_id"])


OPS = st.lists(
    st.one_of(
        st.tuples(st.just("append"), st.integers(0, 30), st.integers(1, 6)),
        st.tuples(st.just("delete"), st.integers(0, 35), st.just(0)),
        st.tuples(st.just("upsert"), st.integers(0, 30), st.integers(1, 6)),
        st.tuples(st.just("compact"), st.just(0), st.just(0)),
        st.tuples(st.just("add"), st.just(0), st.just(0)),
        st.tuples(st.just("rename"), st.just(0), st.just(0)),
        st.tuples(st.just("rollback"), st.integers(0, 9), st.just(0)),
    ),
    min_size=1,
    max_size=9,
)


@given(ops=OPS, pick=st.integers(0, 9))
def test_counts_match_a_full_comparison_of_both_snapshots(ops, pick):
    """The diff reads only unshared files. Comparing complete copies of the two
    snapshots, kept by the oracle, must give the same multiset difference."""
    store = SimStore(clock=LogicalClock())
    t = Table.create(store, TRIPS_SCHEMA, seed=1, clock=store.clock)
    o = Oracle(t.schema.names)
    t.append(trips(0, 8))
    o.append(trips(0, 8).to_pylist())
    zone = "zone"
    for i, (kind, x, n) in enumerate(ops):
        if kind in ("append", "upsert"):
            rows = [
                {"trip_id": r["trip_id"], "pickup_ts": r["pickup_ts"], zone: f"w{i}"}
                for r in trips(x, n).to_pylist()
            ]
            if kind == "append":
                t.append(rows)
                o.append(rows)
            else:
                t.upsert(rows, "trip_id")
                o.upsert(rows, ["trip_id"])
        elif kind == "delete":
            t.delete(f"trip_id >= {x} and trip_id < {x + 4}")
            o.delete(lambda r, x=x: x <= r["trip_id"] < x + 4)
        elif kind == "compact":
            if t.compact() is not None:
                o.compact()
        elif kind == "add":
            t.add_column(f"c{i}", "double")
            o.schema(("add", f"c{i}"))
        elif kind == "rename":
            t.rename_column(zone, f"z{i}")
            o.schema(("rename", zone, f"z{i}"))
            zone = f"z{i}"
        else:
            k = x % len(o.snapshots)
            t.rollback_to(t.snapshots()[k].snapshot_id)
            o.rollback(k)
    snaps = t.snapshots()
    k = pick % len(snaps)
    d = row_diff(t, snaps[k].snapshot_id, snaps[-1].snapshot_id, ["trip_id"], limit=10**6)
    cols = t.schema.names
    before, after = canon(o.view(k), cols), canon(o.current, cols)
    assert d["removed"] + d["changed"] == (before - after).total()
    assert d["added"] + d["changed"] == (after - before).total()
    assert canon(d["added_rows"], cols) <= after - before
    assert canon(d["removed_rows"], cols) <= before - after
    # A pair is reported as changed exactly when its key is unique on both sides.
    gone = Counter(dict(r)["trip_id"] for r in (before - after).elements())
    came = Counter(dict(r)["trip_id"] for r in (after - before).elements())
    assert d["changed"] == sum(1 for x in gone if gone[x] == 1 and came[x] == 1)
