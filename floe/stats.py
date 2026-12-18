"""Per-column statistics written into manifests (DESIGN.md section 3.3)."""

from __future__ import annotations

import pyarrow as pa
import pyarrow.compute as pc

from . import types as T
from . import values
from .metadata import ColumnStats
from .schema import Schema

STRING_STATS_LEN = 16


def truncate_lower(s: str, n: int = STRING_STATS_LEN) -> str:
    """A prefix is always <= the original, so it remains a valid lower bound."""
    return s[:n]


def truncate_upper(s: str, n: int = STRING_STATS_LEN) -> str | None:
    """Shortest string of length <= n that is >= every string with this prefix.

    Increment the last character that can be incremented. If none can, there is
    no short upper bound and the caller must omit the max.
    """
    if len(s) <= n:
        return s
    chars = list(s[:n])
    for i in range(len(chars) - 1, -1, -1):
        c = ord(chars[i])
        nxt = c + 1
        if 0xD800 <= nxt <= 0xDFFF:
            nxt = 0xE000
        if nxt <= 0x10FFFF:
            return "".join(chars[:i]) + chr(nxt)
    return None


def column_stats(col: pa.ChunkedArray, ftype: str) -> ColumnStats:
    nulls = col.null_count
    nans = None
    if ftype in T.FLOATING:
        isnan = pc.is_nan(col)
        nans = int(pc.sum(isnan).as_py() or 0)
        if nans:
            col = pc.filter(col, pc.invert(isnan))  # filter also drops nulls
    if not T.has_order_stats(ftype) or len(col) - col.null_count == 0:
        return ColumnStats(None, None, nulls, nans)
    mm = pc.min_max(col)
    lo, hi = mm["min"].as_py(), mm["max"].as_py()
    if lo is None:
        return ColumnStats(None, None, nulls, nans)
    if ftype == "string":
        lo, hi = truncate_lower(lo), truncate_upper(hi)
    return ColumnStats(values.encode(ftype, lo), values.encode(ftype, hi), nulls, nans)


def table_stats(t: pa.Table, schema: Schema) -> dict[int, ColumnStats]:
    return {f.id: column_stats(t.column(f.name), f.type) for f in schema.fields}
