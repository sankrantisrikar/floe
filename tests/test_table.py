"""Milestone 1: create, append, read, reopen, time travel by id and timestamp."""

import pyarrow as pa
import pytest

from floe import SnapshotNotFound, Table, TableExists, TableNotFound
from floe.metadata import HINT_PATH

from conftest import TRIPS_SCHEMA, ids, trips


def test_create_and_read_empty(store):
    t = Table.create(store, TRIPS_SCHEMA)
    assert t.version == 1
    assert t.current_snapshot() is None
    assert t.to_arrow().num_rows == 0
    assert t.to_arrow().column_names == ["trip_id", "pickup_ts", "zone", "fare"]


def test_create_twice_fails(store):
    Table.create(store, TRIPS_SCHEMA)
    with pytest.raises(TableExists):
        Table.create(store, TRIPS_SCHEMA)


def test_load_missing_table(store):
    with pytest.raises(TableNotFound):
        Table.load(store)


def test_append_and_read_back(store):
    t = Table.create(store, TRIPS_SCHEMA)
    r1 = t.append(trips(0, 100))
    r2 = t.append(trips(100, 50))
    assert (r1.version, r2.version) == (2, 3)
    out = t.to_arrow()
    assert ids(out) == list(range(150))
    snap = t.current_snapshot()
    assert snap.summary["total_rows"] == 150 and snap.summary["added_rows"] == 50
    assert snap.parent_id == r1.snapshot_id
    # Data round-trips exactly, not just the ids.
    expected = pa.concat_tables([trips(0, 100), trips(100, 50)]).sort_by("trip_id")
    assert out.sort_by("trip_id").cast(expected.schema).equals(expected)


def test_reopen_sees_same_table(store):
    t = Table.create(store, TRIPS_SCHEMA, partition_by=[("pickup_ts", "day")])
    t.append(trips(0, 200))
    t2 = Table.load(store)
    assert t2.version == t.version
    assert ids(t2.to_arrow()) == list(range(200))
    assert t2.metadata.partition_spec == t.metadata.partition_spec


def test_partitioned_layout_and_stats(store):
    t = Table.create(store, TRIPS_SCHEMA, partition_by=[("pickup_ts", "day")])
    t.append(trips(0, 200))  # 17-minute spacing: 200 trips span 3 days
    files = t.scan().plan_files()
    days = sorted(f.partition["pickup_ts_day"] for f in files)
    assert days == ["2026-03-01", "2026-03-02", "2026-03-03"]
    for f in files:
        assert f.path.startswith(f"data/pickup_ts_day={f.partition['pickup_ts_day']}/")
        st = f.stats[1]
        assert st.nulls == 0 and st.min <= st.max
    assert sum(f.record_count for f in files) == 200


@pytest.mark.prop(5)
def test_time_travel_by_id_and_timestamp(store):
    t = Table.create(store, TRIPS_SCHEMA)
    snaps = [t.append(trips(i * 10, 10)).metadata.current_snapshot() for i in range(4)]
    for k, s in enumerate(snaps):
        assert ids(t.scan(snapshot_id=s.snapshot_id).to_arrow()) == list(range((k + 1) * 10))
        assert ids(t.scan(as_of_ms=s.timestamp_ms).to_arrow()) == list(range((k + 1) * 10))
    ts = [s.timestamp_ms for s in snaps]
    assert ts == sorted(set(ts)), "snapshot timestamps must be strictly increasing"
    with pytest.raises(SnapshotNotFound):
        t.scan(as_of_ms=ts[0] - 1)
    with pytest.raises(SnapshotNotFound):
        t.scan(snapshot_id=12345)


@pytest.mark.prop(2)
def test_handle_is_a_consistent_view(store):
    writer = Table.create(store, TRIPS_SCHEMA)
    writer.append(trips(0, 10))
    reader = Table.load(store)
    writer.append(trips(10, 10))
    assert ids(reader.to_arrow()) == list(range(10))  # pinned to what it loaded
    reader.refresh()
    assert ids(reader.to_arrow()) == list(range(20))


def test_append_list_of_dicts_and_missing_optional_columns(store):
    t = Table.create(store, TRIPS_SCHEMA)
    import datetime as dt

    t.append([{"trip_id": 1, "pickup_ts": dt.datetime(2026, 1, 1)}])
    row = t.to_arrow().to_pylist()[0]
    assert row["zone"] is None and row["fare"] is None


def test_empty_append_makes_empty_snapshot(store):
    t = Table.create(store, TRIPS_SCHEMA)
    r = t.append(trips(0, 0))
    assert r.snapshot_id is not None
    assert t.current_snapshot().summary["added_files"] == 0


def test_stale_or_missing_hint_still_finds_latest(store):
    t = Table.create(store, TRIPS_SCHEMA)
    for i in range(3):
        t.append(trips(i * 5, 5))
    store.put(HINT_PATH, b"2")
    assert Table.load(store).version == 4
    store.delete(HINT_PATH)
    assert Table.load(store).version == 4
    store.put(HINT_PATH, b"garbage")
    assert Table.load(store).version == 4


def test_max_rows_per_file_splits(store):
    t = Table.create(store, TRIPS_SCHEMA)
    t.append(trips(0, 25), max_rows_per_file=10)
    assert sorted(f.record_count for f in t.scan().plan_files()) == [5, 10, 10]


def test_layout_on_disk(tmp_path):
    from floe import LocalStore

    store = LocalStore(tmp_path)
    t = Table.create(store, TRIPS_SCHEMA, partition_by=[("zone", "identity")])
    t.append(trips(0, 14))
    names = {p.relative_to(tmp_path).parts[0] for p in tmp_path.rglob("*") if p.is_file()}
    assert names == {"data", "metadata", "log"}  # the lease was removed after commit
    assert (tmp_path / "log" / "v00000002.json").is_file()
    assert len(list((tmp_path / "data").iterdir())) == 7  # zones z0..z6
