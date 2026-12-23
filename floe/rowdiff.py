"""What changed between two snapshots, row by row and column by column.

``inspect.diff`` compares file lists. Under copy-on-write that overstates a
change: updating one row replaces a whole file, so thousands of rows appear as
removed and added again. This module reads only the files the two snapshots do
not share, cancels rows that were merely rewritten, and pairs what is left by
key to find the cells that changed.

Columns are compared by id, never by name: a rename is a schema change and not
a change to every row, and a column dropped and re-added under the same name is
a new column. Dropped columns are reported in ``schema`` and not compared.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import Any

from .inspect import live_entries
from .io import read_data_file
from .metadata import DataFile
from .schema import Schema
from .table import Table

DEFAULT_MAX_ROWS = 500_000
_NAN = ("nan",)  # NaN != NaN, so rows are compared through a stand-in


def _schema_of(table: Table, snapshot_id: int) -> Schema:
    """The schema a plain read of this snapshot uses: today's for the current one."""
    meta = table.metadata
    if snapshot_id == meta.current_snapshot_id:
        return meta.schema
    return meta.schema_by_id(meta.snapshot_by_id(snapshot_id).schema_id)


def schema_diff(a: Schema, b: Schema) -> dict[str, Any]:
    """Columns added, dropped, renamed and retyped from ``a`` to ``b``, matched by id."""
    out: dict[str, Any] = {
        "from_schema_id": a.schema_id,
        "to_schema_id": b.schema_id,
        "added": [f.to_dict() for f in b.fields if a.find_id(f.id) is None],
        "dropped": [f.to_dict() for f in a.fields if b.find_id(f.id) is None],
        "renamed": [],
        "retyped": [],
    }
    for f in b.fields:
        old = a.find_id(f.id)
        if old is None:
            continue
        if old.name != f.name:
            out["renamed"].append({"id": f.id, "before": old.name, "after": f.name})
        if (old.type, old.required) != (f.type, f.required):
            out["retyped"].append({"id": f.id, "name": f.name, "before": old.type, "after": f.type})
    return out


def _rows(table: Table, files: list[DataFile], schema: Schema) -> Counter:
    """Rows of ``files`` as a multiset of value tuples in ``schema`` order."""
    out: Counter = Counter()
    for f in files:
        t = read_data_file(table.env, f.path, schema)
        cols = [t.column(i).to_pylist() for i in range(t.num_columns)]
        for row in zip(*cols, strict=True):
            out[tuple(_NAN if isinstance(v, float) and math.isnan(v) else v for v in row)] += 1
    return out


def _plain(v: Any) -> Any:
    return math.nan if v is _NAN else v


def row_diff(
    table: Table,
    from_id: int,
    to_id: int,
    key: Sequence[str] = (),
    *,
    limit: int = 50,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Rows added, removed and changed from an older snapshot to a newer one.

    ``key`` names columns (in the newer schema) that identify a row. A removed
    row and an added row with the same key, unique on both sides, are one
    changed row. Without a key, or for duplicate keys, they stay a removal and
    an addition. Counts are exact; at most ``limit`` examples of each are
    returned. If the unshared files hold more than ``max_rows`` rows, no file is
    read and ``too_large`` is true.
    """
    meta = table.metadata
    a_snap, b_snap = meta.snapshot_by_id(from_id), meta.snapshot_by_id(to_id)
    if a_snap.sequence > b_snap.sequence:
        raise ValueError("row_diff goes from an older snapshot to a newer one")
    a_schema, b_schema = _schema_of(table, from_id), _schema_of(table, to_id)
    a = {f.path: f for f, _ in live_entries(table, a_snap)}
    b = {f.path: f for f, _ in live_entries(table, b_snap)}
    old_files = [a[p] for p in sorted(set(a) - set(b))]
    new_files = [b[p] for p in sorted(set(b) - set(a))]
    to_read = sum(f.record_count for f in old_files + new_files)
    out: dict[str, Any] = {
        "from": from_id,
        "to": to_id,
        "key": list(key),
        "schema": schema_diff(a_schema, b_schema),
        "files_read": len(old_files) + len(new_files),
        "files_shared": len(set(a) & set(b)),
        "rows_read": to_read,
        "too_large": to_read > max_rows,
    }
    if out["too_large"]:
        out["files_read"] = out["rows_read"] = 0
        out["rows_to_compare"] = to_read
        return out

    # Both sides are read with the newer schema: ids it added are null in older
    # files, ids it dropped are not compared, widened values are cast.
    old, new = _rows(table, old_files, b_schema), _rows(table, new_files, b_schema)
    same = old & new
    old, new = old - same, new - same

    names = b_schema.names
    pos = [names.index(b_schema.by_name(k).name) for k in key]

    def by_key(rows: Counter) -> dict[tuple, list[tuple]]:
        groups: dict[tuple, list[tuple]] = defaultdict(list)
        for r in rows.elements():
            k = tuple(r[i] for i in pos)
            if pos and None not in k:
                groups[k].append(r)
        return groups

    changed = []
    old_by, new_by = by_key(old), by_key(new)
    for k, olds in old_by.items():
        news = new_by.get(k, [])
        if len(olds) == 1 and len(news) == 1:
            changed.append((k, olds[0], news[0]))
    for _, o, n in changed:
        old[o] -= 1
        new[n] -= 1
    old, new = +old, +new

    def example(r: tuple) -> dict[str, Any]:
        return {n: _plain(v) for n, v in zip(names, r, strict=True)}

    def first(rows: Counter) -> list[dict[str, Any]]:
        order = sorted(rows.elements(), key=lambda r: repr([r[i] for i in pos] or r))
        return [example(r) for r in order[:limit]]

    changed.sort(key=lambda c: repr(c[0]))
    out.update(
        {
            "added": new.total(),
            "removed": old.total(),
            "changed": len(changed),
            "rewritten_unchanged": same.total(),
            "columns": names,
            "added_rows": first(new),
            "removed_rows": first(old),
            "changed_rows": [
                {
                    "key": dict(zip(key, k, strict=True)),
                    "cells": [
                        {"id": f.id, "column": f.name, "before": _plain(x), "after": _plain(y)}
                        for f, x, y in zip(b_schema.fields, o, n, strict=True)
                        if x != y
                    ],
                }
                for k, o, n in changed[:limit]
            ],
        }
    )
    return out
