"""Running filters and SQL with DuckDB.

Floe plans which files to read and projects them to the scan schema by column
id. DuckDB does all row-level evaluation: the residual filter of a scan, the
row selection of a copy-on-write delete, and any SQL a user runs over a scan.
Floe never filters rows itself, so a pruning bug cannot be hidden by a second
filter inside Floe (DESIGN.md 7.3).
"""

from __future__ import annotations

from typing import Any

import duckdb
import pyarrow as pa

from .expr import TRUE, Expr, quote_ident, to_sql
from .schema import Schema


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"threads": 1})
    return con


def _restore(t: pa.Table, schema: Schema) -> pa.Table:
    """DuckDB drops field ids and nullability; put the scan schema back."""
    target = schema.to_arrow()
    cols = [
        t.column(i).cast(target.field(i).type)
        if t.column(i).type != target.field(i).type
        else t.column(i)
        for i in range(t.num_columns)
    ]
    return pa.Table.from_arrays(cols, schema=target)


def filter_rows(t: pa.Table, e: Expr, schema: Schema, *, keep: bool = True) -> pa.Table:
    """Rows of ``t`` where bound expression ``e`` is TRUE (or, with keep=False, not TRUE).

    ``t`` must have the columns of ``schema``, which ``e`` was bound to.
    """
    if e == TRUE:
        return t if keep else t.slice(0, 0)
    cond, params = to_sql(e)
    if not keep:
        cond = f"NOT coalesce({cond}, FALSE)"
    cols = ", ".join(quote_ident(n) for n in t.column_names)
    con = _connect()
    try:
        con.register("floe_scan", t)
        out = con.sql(f"SELECT {cols} FROM floe_scan WHERE {cond}", params=params)
        return _restore(out.to_arrow_table(), schema)
    finally:
        con.close()


def anti_join(t: pa.Table, keys: pa.Table, key: list[str], schema: Schema) -> pa.Table:
    """Rows of ``t`` whose key is not in ``keys``. Rows with a NULL key always stay."""
    cols = ", ".join("f." + quote_ident(n) for n in t.column_names)
    on = " AND ".join(f"f.{quote_ident(k)} = k.{quote_ident(k)}" for k in key)
    con = _connect()
    try:
        con.register("f", t)
        con.register("k", keys)
        out = con.sql(f"SELECT {cols} FROM f ANTI JOIN k ON {on}")
        return _restore(out.to_arrow_table(), schema)
    finally:
        con.close()


def run_sql(tables: dict[str, pa.Table], sql: str, params: list[Any] | None = None) -> pa.Table:
    """Run ``sql`` with each Arrow table registered under its name."""
    con = _connect()
    try:
        for name, t in tables.items():
            con.register(name, t)
        return con.sql(sql, params=params).to_arrow_table()
    finally:
        con.close()
