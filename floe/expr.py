"""Filter expressions (DESIGN.md section 7.3).

A filter is a small tree: comparisons, ``IN``, ``IS NULL``, ``IS NOT NULL``,
``AND``, ``OR``, ``NOT``. Build one in Python::

    from floe import col
    f = (col("fare") > 20) & col("zone").isin(["airport", "z1"])

or parse one from text, as the API does::

    parse("fare > 20 and zone in ('airport', 'z1')")

Before use a filter is *bound* to a schema: each column name becomes a column
id and each literal is converted to the column's type. Planning works on the
bound tree; DuckDB evaluates the same tree as SQL (``to_sql``), so the rows a
query returns and the files the planner keeps are judged by one definition.

Semantics are DuckDB's, which are SQL's three-valued logic plus a total order
on floating point values: NaN equals NaN and is greater than every other value,
including infinity, and ``-0.0 = 0.0``. A row matches only when the filter is
TRUE. NaN literals are rejected.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from . import types as T
from .errors import FloeError
from .schema import Schema

OPS = ("=", "!=", "<", "<=", ">", ">=")
NEGATE = {"=": "!=", "!=": "=", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}


class ExprError(FloeError):
    """A filter that cannot be parsed or bound to the schema."""


# Terms ----------------------------------------------------------------------


@dataclass(frozen=True)
class Ref:
    """A bound column: its id, its name in the bound schema, and its type."""

    id: int
    name: str
    type: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class PartRef:
    """A partition field, used by the planner after projecting a filter."""

    name: str
    type: str

    def __str__(self) -> str:
        return self.name


# Nodes ----------------------------------------------------------------------


class Expr:
    def __and__(self, other: Expr) -> Expr:
        return And(self, other)

    def __or__(self, other: Expr) -> Expr:
        return Or(self, other)

    def __invert__(self) -> Expr:
        return Not(self)


@dataclass(frozen=True)
class Const(Expr):
    value: bool

    def __str__(self) -> str:
        return "TRUE" if self.value else "FALSE"


TRUE = Const(True)
FALSE = Const(False)


@dataclass(frozen=True)
class Cmp(Expr):
    term: Any  # str when unbound, Ref or PartRef when bound
    op: str
    value: Any

    def __str__(self) -> str:
        return f"{self.term} {self.op} {_lit(self.value)}"


@dataclass(frozen=True)
class In(Expr):
    term: Any
    values: tuple
    negated: bool = False

    def __str__(self) -> str:
        vals = ", ".join(_lit(v) for v in self.values)
        return f"{self.term} {'NOT IN' if self.negated else 'IN'} ({vals})"


@dataclass(frozen=True)
class IsNull(Expr):
    term: Any
    negated: bool = False

    def __str__(self) -> str:
        return f"{self.term} IS {'NOT NULL' if self.negated else 'NULL'}"


@dataclass(frozen=True)
class And(Expr):
    a: Expr
    b: Expr

    def __str__(self) -> str:
        return f"({self.a} AND {self.b})"


@dataclass(frozen=True)
class Or(Expr):
    a: Expr
    b: Expr

    def __str__(self) -> str:
        return f"({self.a} OR {self.b})"


@dataclass(frozen=True)
class Not(Expr):
    a: Expr

    def __str__(self) -> str:
        return f"NOT {self.a}"


def _lit(v: Any) -> str:
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    if isinstance(v, dt.datetime):
        return f"TIMESTAMP '{v.isoformat(sep=' ')}'"
    if isinstance(v, dt.date):
        return f"DATE '{v.isoformat()}'"
    if isinstance(v, bytes):
        return "x'" + v.hex() + "'"
    return repr(v) if isinstance(v, float) else str(v)


class col:  # noqa: N801  (reads like a function: col("fare") > 10)
    """Builder for comparisons on a column name."""

    __hash__ = None  # type: ignore[assignment]

    def __init__(self, name: str):
        self.name = name

    def __eq__(self, v: Any) -> Cmp:  # type: ignore[override]
        return Cmp(self.name, "=", v)

    def __ne__(self, v: Any) -> Cmp:  # type: ignore[override]
        return Cmp(self.name, "!=", v)

    def __lt__(self, v: Any) -> Cmp:
        return Cmp(self.name, "<", v)

    def __le__(self, v: Any) -> Cmp:
        return Cmp(self.name, "<=", v)

    def __gt__(self, v: Any) -> Cmp:
        return Cmp(self.name, ">", v)

    def __ge__(self, v: Any) -> Cmp:
        return Cmp(self.name, ">=", v)

    def isin(self, values: Any) -> In:
        return In(self.name, tuple(values))

    def not_in(self, values: Any) -> In:
        return In(self.name, tuple(values), negated=True)

    def is_null(self) -> IsNull:
        return IsNull(self.name)

    def not_null(self) -> IsNull:
        return IsNull(self.name, negated=True)


# Binding ----------------------------------------------------------------------


def coerce(ftype: str, v: Any, name: str = "?") -> Any:
    """Convert a literal to the Python value of a column type, or raise ExprError."""

    def bad() -> ExprError:
        return ExprError(f"literal {v!r} does not fit column {name!r} of type {ftype}")

    if v is None:
        raise ExprError(f"NULL literal for {name!r}: use IS NULL instead")
    if isinstance(v, bool) and ftype != "boolean":
        raise bad()
    if ftype == "boolean":
        if isinstance(v, bool):
            return v
        raise bad()
    if ftype in T.INTEGRAL:
        if isinstance(v, int):
            return v
        if isinstance(v, float) and v.is_integer():
            return int(v)
        raise bad()
    if ftype in T.FLOATING:
        if isinstance(v, int | float | Decimal) and not isinstance(v, bool):
            f = float(v)
            if math.isnan(f):
                raise ExprError(f"NaN literal for {name!r} is not supported")
            return f
        raise bad()
    if T.parse_decimal(ftype):
        if isinstance(v, float) and not math.isfinite(v):
            raise bad()
        try:
            return Decimal(str(v)) if not isinstance(v, Decimal) else v
        except InvalidOperation as e:
            raise bad() from e
    if ftype == "string":
        if isinstance(v, str):
            return v
        raise bad()
    if ftype == "binary":
        if isinstance(v, bytes | bytearray):
            return bytes(v)
        raise bad()
    if ftype == "date":
        if isinstance(v, dt.datetime):
            raise bad()
        if isinstance(v, dt.date):
            return v
        if isinstance(v, str):
            try:
                return dt.date.fromisoformat(v)
            except ValueError as e:
                raise bad() from e
        raise bad()
    if ftype == "timestamp":
        if isinstance(v, dt.datetime):
            if v.tzinfo is not None:
                v = v.astimezone(dt.UTC).replace(tzinfo=None)
            return v
        if isinstance(v, dt.date):
            return dt.datetime(v.year, v.month, v.day)
        if isinstance(v, str):
            try:
                return coerce(ftype, dt.datetime.fromisoformat(v), name)
            except ValueError as e:
                raise bad() from e
        raise bad()
    raise bad()


def bind(e: Expr | str | None, schema: Schema) -> Expr:
    """Resolve column names against ``schema`` and coerce literals. Returns a bound tree."""
    if e is None:
        return TRUE
    if isinstance(e, str):
        e = parse(e)
    if isinstance(e, Const):
        return e
    if isinstance(e, And):
        return And(bind(e.a, schema), bind(e.b, schema))
    if isinstance(e, Or):
        return Or(bind(e.a, schema), bind(e.b, schema))
    if isinstance(e, Not):
        return Not(bind(e.a, schema))
    if isinstance(e, Cmp | In | IsNull):
        if isinstance(e.term, Ref):
            return e
        f = schema.find_name(e.term)
        if f is None:
            raise ExprError(f"no column named {e.term!r}; columns are {schema.names}")
        ref = Ref(f.id, f.name, f.type)
        if isinstance(e, IsNull):
            return IsNull(ref, e.negated)
        if not T.has_order_stats(f.type) and not (isinstance(e, Cmp) and e.op in ("=", "!=")):
            if isinstance(e, Cmp):
                raise ExprError(f"ordering comparisons on {f.type} column {f.name!r}")
        if isinstance(e, Cmp):
            if e.op not in OPS:
                raise ExprError(f"unknown operator {e.op!r}")
            return Cmp(ref, e.op, coerce(f.type, e.value, f.name))
        if not e.values:
            raise ExprError(f"empty IN list for {f.name!r}")
        return In(ref, tuple(coerce(f.type, v, f.name) for v in e.values), e.negated)
    raise ExprError(f"not a filter expression: {e!r}")


def nnf(e: Expr) -> Expr:
    """Push NOT down to the leaves.

    Valid under three-valued logic with a total order: NOT (a < v) is TRUE
    exactly when a >= v is TRUE, and both are unknown when a is NULL. De
    Morgan's laws hold in Kleene logic. The planner relies on this, because
    each leaf of an NNF tree can be judged on its own.
    """
    if isinstance(e, Not):
        a = e.a
        if isinstance(a, Not):
            return nnf(a.a)
        if isinstance(a, And):
            return Or(nnf(Not(a.a)), nnf(Not(a.b)))
        if isinstance(a, Or):
            return And(nnf(Not(a.a)), nnf(Not(a.b)))
        if isinstance(a, Const):
            return Const(not a.value)
        if isinstance(a, Cmp):
            return Cmp(a.term, NEGATE[a.op], a.value)
        if isinstance(a, In):
            return In(a.term, a.values, not a.negated)
        if isinstance(a, IsNull):
            return IsNull(a.term, not a.negated)
        raise ExprError(f"cannot negate {a!r}")
    if isinstance(e, And):
        return And(nnf(e.a), nnf(e.b))
    if isinstance(e, Or):
        return Or(nnf(e.a), nnf(e.b))
    return e


def simplify(e: Expr) -> Expr:
    """Fold TRUE and FALSE out of AND and OR."""
    if isinstance(e, And | Or):
        a, b = simplify(e.a), simplify(e.b)
        absorbing, neutral = (FALSE, TRUE) if isinstance(e, And) else (TRUE, FALSE)
        if a == absorbing or b == absorbing:
            return absorbing
        if a == neutral:
            return b
        if b == neutral:
            return a
        return type(e)(a, b)
    if isinstance(e, Not):
        a = simplify(e.a)
        return Const(not a.value) if isinstance(a, Const) else Not(a)
    return e


def refs(e: Expr) -> set[int]:
    """Column ids a bound expression reads."""
    if isinstance(e, And | Or):
        return refs(e.a) | refs(e.b)
    if isinstance(e, Not):
        return refs(e.a)
    if isinstance(e, Cmp | In | IsNull) and isinstance(e.term, Ref):
        return {e.term.id}
    return set()


# SQL ----------------------------------------------------------------------------


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def to_sql(e: Expr) -> tuple[str, list[Any]]:
    """A bound expression as a DuckDB SQL condition with ``?`` parameters.

    Literals always travel as parameters, never inside the SQL text.
    """
    params: list[Any] = []

    def go(x: Expr) -> str:
        if isinstance(x, Const):
            return "TRUE" if x.value else "FALSE"
        if isinstance(x, And):
            return f"({go(x.a)} AND {go(x.b)})"
        if isinstance(x, Or):
            return f"({go(x.a)} OR {go(x.b)})"
        if isinstance(x, Not):
            return f"(NOT {go(x.a)})"
        if not isinstance(x.term, Ref):
            raise ExprError("to_sql needs a bound expression")
        c = quote_ident(x.term.name)
        if isinstance(x, IsNull):
            return f"({c} IS {'NOT ' if x.negated else ''}NULL)"
        if isinstance(x, Cmp):
            params.append(_param(x.term.type, x.value))
            op = "<>" if x.op == "!=" else x.op
            return f"({c} {op} {_placeholder(x.term.type)})"
        if isinstance(x, In):
            ph = []
            for v in x.values:
                params.append(_param(x.term.type, v))
                ph.append(_placeholder(x.term.type))
            return f"({c} {'NOT IN' if x.negated else 'IN'} ({', '.join(ph)}))"
        raise ExprError(f"cannot translate {x!r}")

    return go(e), params


def _param(ftype: str, v: Any) -> Any:
    if T.parse_decimal(ftype):
        return str(v)  # cast in SQL so DuckDB keeps the exact decimal
    return v


def _placeholder(ftype: str) -> str:
    if T.parse_decimal(ftype):
        return f"CAST(? AS {ftype.upper()})"
    if ftype == "float":
        return "CAST(? AS DOUBLE)"
    return "?"


# Parsing --------------------------------------------------------------------------

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
      | (?P<str>'(?:[^']|'')*')
      | (?P<qid>"(?:[^"]|"")+")
      | (?P<op><=|>=|!=|<>|==|=|<|>)
      | (?P<punct>[(),])
      | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
    )""",
    re.VERBOSE,
)
_KEYWORDS = {"and", "or", "not", "in", "is", "null", "true", "false", "date", "timestamp"}


def _tokens(s: str) -> list[tuple[str, Any]]:
    out, pos = [], 0
    s = s.rstrip()
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            raise ExprError(f"cannot parse filter at {s[pos : pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup
        text = m.group(kind)
        if kind == "num":
            out.append(("lit", float(text) if any(c in text for c in ".eE") else int(text)))
        elif kind == "str":
            out.append(("lit", text[1:-1].replace("''", "'")))
        elif kind == "qid":
            out.append(("id", text[1:-1].replace('""', '"')))
        elif kind == "op":
            out.append(("op", {"==": "=", "<>": "!="}.get(text, text)))
        elif kind == "punct":
            out.append((text, text))
        elif text.lower() in _KEYWORDS:
            out.append((text.lower(), text))
        else:
            out.append(("id", text))
    return out


def parse(s: str) -> Expr:
    """Parse the small filter language used by the API and the dashboard."""
    toks = _tokens(s)
    i = 0

    def peek() -> str | None:
        return toks[i][0] if i < len(toks) else None

    def take(kind: str) -> Any:
        nonlocal i
        if peek() != kind:
            got = toks[i][1] if i < len(toks) else "end of filter"
            raise ExprError(f"expected {kind}, got {got!r}")
        i += 1
        return toks[i - 1][1]

    def literal() -> Any:
        k = peek()
        if k == "lit":
            return take("lit")
        if k in ("true", "false"):
            take(k)
            return k == "true"
        if k == "date":
            take("date")
            return dt.date.fromisoformat(take("lit"))
        if k == "timestamp":
            take("timestamp")
            return dt.datetime.fromisoformat(take("lit"))
        raise ExprError(f"expected a literal, got {toks[i][1] if i < len(toks) else 'end'!r}")

    def atom() -> Expr:
        k = peek()
        if k == "(":
            take("(")
            e = disj()
            take(")")
            return e
        if k == "true":
            take("true")
            return TRUE
        if k == "false":
            take("false")
            return FALSE
        name = take("id")
        k = peek()
        if k == "op":
            return Cmp(name, take("op"), literal())
        if k == "is":
            take("is")
            neg = peek() == "not"
            if neg:
                take("not")
            take("null")
            return IsNull(name, neg)
        neg = peek() == "not"
        if neg:
            take("not")
        take("in")
        take("(")
        vals = [literal()]
        while peek() == ",":
            take(",")
            vals.append(literal())
        take(")")
        return In(name, tuple(vals), neg)

    def neg() -> Expr:
        if peek() == "not":
            take("not")
            return Not(neg())
        return atom()

    def conj() -> Expr:
        e = neg()
        while peek() == "and":
            take("and")
            e = And(e, neg())
        return e

    def disj() -> Expr:
        e = conj()
        while peek() == "or":
            take("or")
            e = Or(e, conj())
        return e

    if not toks:
        return TRUE
    e = disj()
    if i != len(toks):
        raise ExprError(f"unexpected {toks[i][1]!r} in filter")
    return e
