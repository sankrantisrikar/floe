"""Unit tests for filter expressions: parsing, binding, NNF, SQL and the range evaluator."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pyarrow as pa
import pytest
from hypothesis import given
from hypothesis import strategies as st

from floe import ExprError, col, parse
from floe.expr import FALSE, TRUE, And, Cmp, In, IsNull, Not, Or, bind, nnf, simplify, to_sql
from floe.plan import Range, may_match
from floe.query import filter_rows
from floe.schema import Schema

from conftest import TRIPS_SCHEMA
from predicates import matches_py, predicates, row_values

SCHEMA = Schema.from_arrow(TRIPS_SCHEMA)


def test_builder_and_parser_agree():
    a = (col("fare") > 20) & (col("zone").isin(["a", "b"]) | col("zone").is_null())
    b = parse("fare > 20 and (zone in ('a', 'b') or zone is null)")
    assert bind(a, SCHEMA) == bind(b, SCHEMA)


@pytest.mark.parametrize(
    "text",
    [
        "trip_id = 3",
        "trip_id == 3",
        "trip_id <> 3",
        "not trip_id >= 3",
        "zone not in ('x', 'it''s')",
        "zone is not null",
        "pickup_ts >= '2026-03-02'",
        "pickup_ts < timestamp '2026-03-02 10:00:00'",
        '"fare" <= 1e3',
        "true",
        "false or fare > -1.5",
    ],
)
def test_parse_and_bind(text):
    e = bind(parse(text), SCHEMA)
    sql, params = to_sql(simplify(nnf(e)))
    assert sql and isinstance(params, list)


@pytest.mark.parametrize(
    "text, err",
    [
        ("nope = 1", "no column"),
        ("trip_id = 'x'", "does not fit"),
        ("trip_id = 1.5", "does not fit"),
        ("fare = 'cheap'", "does not fit"),
        ("pickup_ts > 'yesterday'", "does not fit"),
        ("trip_id = ", "literal"),
        ("trip_id = 1 garbage", "unexpected"),
        ("zone in ()", "literal"),
        ("(trip_id = 1", r"expected \)"),
        ("trip_id ~ 1", "cannot parse"),
    ],
)
def test_bad_filters(text, err):
    with pytest.raises(ExprError, match=err):
        bind(parse(text), SCHEMA)


def test_nan_and_null_literals_rejected():
    with pytest.raises(ExprError, match="NaN"):
        bind(col("fare") > float("nan"), SCHEMA)
    with pytest.raises(ExprError, match="IS NULL"):
        bind(Cmp("zone", "=", None), SCHEMA)


def test_literals_are_parameters_not_sql():
    sql, params = to_sql(bind(col("zone") == "x'); drop table t; --", SCHEMA))
    assert "drop" not in sql and params == ["x'); drop table t; --"]


def test_nnf_pushes_not_to_leaves():
    e = bind(Not(And(col("fare") < 5, Or(col("zone").is_null(), col("trip_id").isin([1])))), SCHEMA)
    n = nnf(e)

    def no_not(x):
        if isinstance(x, Not):
            return False
        if isinstance(x, And | Or):
            return no_not(x.a) and no_not(x.b)
        return True

    assert no_not(n)
    assert isinstance(n, Or) and n.a == bind(col("fare") >= 5, SCHEMA)
    assert isinstance(n.b, And) and n.b.a == IsNull(n.b.a.term, True)
    assert isinstance(n.b.b, In) and n.b.b.negated


def test_simplify():
    assert simplify(And(TRUE, FALSE)) == FALSE
    assert simplify(Or(FALSE, Cmp("a", "=", 1))) == Cmp("a", "=", 1)
    assert simplify(Not(TRUE)) == FALSE


@given(rows=st.lists(row_values(), max_size=30), pred=predicates())
def test_duckdb_agrees_with_oracle_and_nnf(rows, pred):
    """DuckDB, via to_sql, matches the plain-Python evaluator, before and after NNF."""
    rows = [{"trip_id": i, **r} for i, r in enumerate(rows)]
    t = pa.Table.from_pylist(rows, schema=SCHEMA.to_arrow()) if rows else SCHEMA.empty_table()
    want = sorted(r["trip_id"] for r in rows if matches_py(pred, r))
    for e in (bind(pred.floe(), SCHEMA), simplify(nnf(bind(pred.floe(), SCHEMA)))):
        got = filter_rows(t, e, SCHEMA).column("trip_id").to_pylist()
        assert sorted(got) == want
        rest = filter_rows(t, e, SCHEMA, keep=False).column("trip_id").to_pylist()
        assert sorted(rest + got) == sorted(r["trip_id"] for r in rows)


# The range evaluator: truth table for single leaves ---------------------------

R = Range(lo=10, hi=20, has_values=True, has_null=False)
F = bind(col("trip_id") == 0, SCHEMA).term


@pytest.mark.parametrize(
    "op, v, expect",
    [
        ("=", 9, False),
        ("=", 10, True),
        ("=", 21, False),
        ("!=", 15, True),
        ("<", 10, False),
        ("<", 11, True),
        ("<=", 10, True),
        ("<=", 9, False),
        (">", 20, False),
        (">", 19, True),
        (">=", 20, True),
        (">=", 21, False),
    ],
)
def test_range_cmp(op, v, expect):
    ok, why = may_match(Cmp(F, op, v), lambda _: R)
    assert ok is expect
    assert (why is None) is expect


def test_range_special_cases():
    def m(e, r):
        return may_match(e, lambda _: r)[0]

    point = Range(lo=5, hi=5, has_values=True, has_null=False)
    assert not m(Cmp(F, "!=", 5), point)
    assert m(Cmp(F, "!=", 5), Range(lo=5, hi=5, has_values=True, has_null=True)) is False
    assert not m(In(F, (5,), negated=True), point)
    assert not m(In(F, (1, 2, 30)), R) and m(In(F, (1, 12)), R)
    all_null = Range(has_values=False, has_null=True, all_null=True)
    assert not m(Cmp(F, "<", 100), all_null)
    assert m(IsNull(F), all_null) and not m(IsNull(F, True), all_null)
    assert not m(IsNull(F), R) and m(IsNull(F, True), R)
    nan = Range(lo=1, hi=2, has_values=True, has_null=False, has_nan=True)
    assert m(Cmp(F, ">", 1e9), nan) and m(Cmp(F, "=", 1e9), nan)
    unbounded = Range(lo=None, hi=None)
    assert m(Cmp(F, "<", -1e9), unbounded)
    assert not m(FALSE, R) and m(TRUE, R)
    assert not m(And(Cmp(F, ">", 5), Cmp(F, ">", 25)), R)
    assert m(Or(Cmp(F, ">", 25), Cmp(F, "<", 11)), R)
    assert not m(Or(Cmp(F, ">", 25), Cmp(F, "<", 10)), R)


def test_coercions():
    sch = Schema.from_arrow(
        pa.schema(
            [
                ("d", pa.date32()),
                ("ts", pa.timestamp("us")),
                ("x", pa.decimal128(10, 2)),
                ("b", pa.bool_()),
                ("f", pa.float32()),
            ]
        )
    )
    assert bind(col("d") == "2026-03-01", sch).value == dt.date(2026, 3, 1)
    assert bind(col("ts") >= dt.date(2026, 3, 1), sch).value == dt.datetime(2026, 3, 1)
    aware = dt.datetime(2026, 3, 1, 5, tzinfo=dt.timezone(dt.timedelta(hours=5)))
    assert bind(col("ts") >= aware, sch).value == dt.datetime(2026, 3, 1)
    assert bind(col("x") == 1.5, sch).value == Decimal("1.5")
    assert bind(col("b") == True, sch).value is True  # noqa: E712
    with pytest.raises(ExprError):
        bind(col("b") == 1, sch)
    with pytest.raises(ExprError):
        bind(col("d") == dt.datetime(2026, 3, 1), sch)
    t = pa.table(
        {
            "d": pa.array([dt.date(2026, 3, 1)]),
            "ts": pa.array([dt.datetime(2026, 3, 1)], pa.timestamp("us")),
            "x": pa.array([Decimal("1.50")], pa.decimal128(10, 2)),
            "b": [True],
            "f": pa.array([0.5], pa.float32()),
        },
        schema=sch.to_arrow(),
    )
    for e in [col("x") == 1.5, col("f") == 0.5, col("d") == "2026-03-01", col("b") == True]:  # noqa: E712
        assert filter_rows(t, bind(e, sch), sch).num_rows == 1
