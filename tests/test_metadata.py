import datetime as dt
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from floe import SchemaError, values
from floe import partition as P
from floe.io import parquet_bytes, project
from floe.metadata import ColumnStats, DataFile, Manifest, ManifestEntry, dumps, loads
from floe.schema import Field, Schema, conform
from floe.stats import column_stats, truncate_upper
from floe.types import can_widen


def test_schema_assigns_ids_and_roundtrips():
    s = Schema.from_arrow(
        pa.schema([pa.field("a", pa.int64(), nullable=False), ("b", pa.string())])
    )
    assert [(f.id, f.name, f.type, f.required) for f in s.fields] == [
        (1, "a", "long", True),
        (2, "b", "string", False),
    ]
    assert Schema.from_dict(loads(dumps(s.to_dict()))) == s


def test_schema_rejects_duplicates():
    with pytest.raises(SchemaError):
        Schema.of([Field(1, "a", "long"), Field(2, "a", "long")])
    with pytest.raises(SchemaError):
        Schema.of([Field(1, "a", "long"), Field(1, "b", "long")])


def test_field_ids_survive_parquet():
    s = Schema.of([Field(7, "x", "long"), Field(9, "y", "string")])
    t = conform(pa.table({"x": [1, 2], "y": ["a", None]}), s)
    back = pq.read_table(pa.BufferReader(parquet_bytes(t)))
    assert [f.metadata[b"PARQUET:field_id"] for f in back.schema] == [b"7", b"9"]


def test_projection_is_by_id_not_name():
    old = Schema.of([Field(1, "fare", "float"), Field(2, "zone", "string")])
    file_t = conform(pa.table({"fare": [1.5, 2.5], "zone": ["a", "b"]}), old)
    # Renamed 1, widened 1, dropped 2, added 3, and reused the name "zone" for id 3.
    new = Schema.of([Field(1, "fare_usd", "double"), Field(3, "zone", "string")], schema_id=1)
    out = project(file_t, new)
    assert out.column_names == ["fare_usd", "zone"]
    assert out.column("fare_usd").to_pylist() == [1.5, 2.5]
    assert out.column("zone").to_pylist() == [None, None]  # old "zone" data must not come back


def test_conform_errors():
    s = Schema.of([Field(1, "a", "long", required=True), Field(2, "b", "string")])
    with pytest.raises(SchemaError):
        conform(pa.table({"b": ["x"]}), s)  # missing required
    with pytest.raises(SchemaError):
        conform(pa.table({"a": [1], "zzz": [1]}), s)  # unknown column
    with pytest.raises(SchemaError):
        conform(pa.table({"a": pa.array([None], pa.int64())}), s)  # null in required
    assert conform(pa.table({"a": [1]}), s).column("b").to_pylist() == [None]


def test_widening_rules():
    assert can_widen("int", "long") and can_widen("float", "double")
    assert can_widen("decimal(9,2)", "decimal(12,2)")
    assert not can_widen("long", "int")
    assert not can_widen("decimal(9,2)", "decimal(12,3)")
    assert not can_widen("long", "double")


@pytest.mark.parametrize(
    "t,v",
    [
        ("date", dt.date(2026, 3, 1)),
        ("timestamp", dt.datetime(2026, 3, 1, 12, 30, 0, 123456)),
        ("decimal(10,2)", Decimal("12.34")),
        ("binary", b"\x00\xff"),
        ("double", 1.25),
        ("string", "hello"),
        ("long", 42),
    ],
)
def test_value_encoding_roundtrips(t, v):
    assert values.decode(t, loads(dumps(values.encode(t, v)))) == v


def test_string_stats_truncation_keeps_bounds():
    long_a = "a" * 20
    assert truncate_upper(long_a) == "a" * 15 + "b"
    assert truncate_upper(long_a) >= long_a
    st = column_stats(pa.chunked_array([["b" * 30, "a" * 30]]), "string")
    assert st.min == "a" * 16 and st.min <= "a" * 30
    assert st.max >= "b" * 30


def test_float_stats_exclude_nan():
    st = column_stats(pa.chunked_array([[1.0, float("nan"), None, 3.0]]), "double")
    assert (st.min, st.max, st.nulls, st.nans) == (1.0, 3.0, 1, 1)
    st = column_stats(pa.chunked_array([[None, None]], type=pa.float64()), "double")
    assert (st.min, st.max, st.nulls) == (None, None, 2)


def test_partition_transforms():
    ts = dt.datetime(2026, 3, 9, 23, 59)
    assert P.apply("day", "timestamp", ts) == dt.date(2026, 3, 9)
    assert P.apply("month", "timestamp", ts) == "2026-03"
    assert P.apply("year", "date", ts.date()) == 2026
    assert P.apply("truncate[10]", "long", -3) == -10
    assert P.apply("truncate[2]", "string", "abc") == "ab"
    b = P.apply("bucket[16]", "string", "merchant-1")
    assert 0 <= b < 16 and b == P.apply("bucket[16]", "string", "merchant-1")
    with pytest.raises(SchemaError):
        P.check_transform("day", "string")


def test_manifest_roundtrip():
    f = DataFile("data/x.parquet", {"d": "2026-03-01"}, 10, 1234, 0, {1: ColumnStats(1, 9, 0)})
    m = Manifest("m1", (ManifestEntry("added", 5, f),))
    assert Manifest.from_dict(loads(dumps(m.to_dict()))) == m
