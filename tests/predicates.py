"""Row predicates for tests, with two independent evaluators.

``py(row)`` evaluates over a Python dict for the oracle; ``arrow(table)``
evaluates over an Arrow table for the library side. Both use SQL three-valued
logic: a comparison with NULL is unknown (None), NOT unknown is unknown, and a
row is deleted only when the predicate is TRUE.

Milestone 4 adds Floe's own expression language and planner; these test
predicates stay as the independent reference.
"""

from __future__ import annotations

import datetime as dt
import operator
from dataclasses import dataclass
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from hypothesis import strategies as st

_PY = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "==": operator.eq,
    "!=": operator.ne,
}
_PC = {
    "<": pc.less,
    "<=": pc.less_equal,
    ">": pc.greater,
    ">=": pc.greater_equal,
    "==": pc.equal,
    "!=": pc.not_equal,
}


class Pred:
    def py(self, row: dict[str, Any]) -> bool | None:
        raise NotImplementedError

    def arrow(self, t: pa.Table) -> pa.ChunkedArray:
        raise NotImplementedError


@dataclass(frozen=True)
class Cmp(Pred):
    col: str
    op: str
    value: Any

    def py(self, row):
        v = row.get(self.col)
        if v is None:
            return None
        return _PY[self.op](v, self.value)

    def arrow(self, t):
        col = t.column(self.col)
        return _PC[self.op](col, pa.scalar(self.value, type=col.type))

    def __repr__(self):
        return f"({self.col} {self.op} {self.value!r})"


@dataclass(frozen=True)
class IsNull(Pred):
    col: str

    def py(self, row):
        return row.get(self.col) is None

    def arrow(self, t):
        return pc.is_null(t.column(self.col))

    def __repr__(self):
        return f"({self.col} IS NULL)"


@dataclass(frozen=True)
class In(Pred):
    col: str
    values: tuple

    def py(self, row):
        v = row.get(self.col)
        if v is None:
            return None
        return v in self.values

    def arrow(self, t):
        col = t.column(self.col)
        hit = pc.is_in(col, value_set=pa.array(list(self.values), type=col.type))
        # is_in returns false for null inputs; SQL says unknown.
        return pc.if_else(pc.is_null(col), pa.scalar(None, pa.bool_()), hit)

    def __repr__(self):
        return f"({self.col} IN {list(self.values)})"


@dataclass(frozen=True)
class And(Pred):
    a: Pred
    b: Pred

    def py(self, row):
        x, y = self.a.py(row), self.b.py(row)
        if x is False or y is False:
            return False
        if x is None or y is None:
            return None
        return True

    def arrow(self, t):
        return pc.and_kleene(self.a.arrow(t), self.b.arrow(t))

    def __repr__(self):
        return f"({self.a!r} AND {self.b!r})"


@dataclass(frozen=True)
class Or(Pred):
    a: Pred
    b: Pred

    def py(self, row):
        x, y = self.a.py(row), self.b.py(row)
        if x is True or y is True:
            return True
        if x is None or y is None:
            return None
        return False

    def arrow(self, t):
        return pc.or_kleene(self.a.arrow(t), self.b.arrow(t))

    def __repr__(self):
        return f"({self.a!r} OR {self.b!r})"


@dataclass(frozen=True)
class Not(Pred):
    a: Pred

    def py(self, row):
        x = self.a.py(row)
        return None if x is None else not x

    def arrow(self, t):
        return pc.invert(self.a.arrow(t))

    def __repr__(self):
        return f"(NOT {self.a!r})"


def matches_py(p: Pred, row: dict) -> bool:
    return p.py(row) is True


def matches_arrow(p: Pred, t: pa.Table) -> pa.ChunkedArray:
    return pc.fill_null(p.arrow(t), False)


# Strategies -----------------------------------------------------------------

ZONES = ["z0", "z1", "z2", "z3", "airport", "Ünïcode-zone-with-a-long-name-0001"]
DAY0 = dt.datetime(2026, 3, 1)


def timestamps():
    return st.datetimes(min_value=DAY0, max_value=DAY0 + dt.timedelta(days=4))


def fares():
    return st.one_of(
        st.none(),
        st.floats(min_value=-5, max_value=500, allow_nan=False, width=64),
        st.just(float("nan")),
    )


def zones():
    return st.one_of(
        st.none(),
        st.sampled_from(ZONES),
        st.text(st.characters(exclude_categories=("Cs",)), max_size=20),
    )


def row_values():
    """A row without trip_id; the state machine assigns unique ids."""
    return st.fixed_dictionaries({"pickup_ts": timestamps(), "zone": zones(), "fare": fares()})


def atoms(max_trip_id: int = 2000):
    return st.one_of(
        st.builds(
            Cmp, st.just("trip_id"), st.sampled_from(list(_PY)), st.integers(-1, max_trip_id)
        ),
        st.builds(
            Cmp,
            st.just("fare"),
            st.sampled_from(["<", "<=", ">", ">="]),
            st.floats(-10, 510, allow_nan=False),
        ),
        st.builds(Cmp, st.just("pickup_ts"), st.sampled_from(["<", ">="]), timestamps()),
        st.builds(
            Cmp, st.just("zone"), st.sampled_from(["==", "!=", "<", ">="]), st.sampled_from(ZONES)
        ),
        st.builds(IsNull, st.sampled_from(["zone", "fare"])),
        st.builds(
            In, st.just("zone"), st.lists(st.sampled_from(ZONES), min_size=1, max_size=3).map(tuple)
        ),
    )


def predicates(max_trip_id: int = 2000):
    return st.recursive(
        atoms(max_trip_id),
        lambda inner: st.one_of(
            st.builds(And, inner, inner), st.builds(Or, inner, inner), st.builds(Not, inner)
        ),
        max_leaves=4,
    )
