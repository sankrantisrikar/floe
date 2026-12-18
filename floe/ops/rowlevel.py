"""Copy-on-write row-level changes: delete, upsert, overwrite (DESIGN.md 7.4).

Each one plans the files that may hold affected rows with the scan planner,
rewrites only the files where something changed, and commits the removals and
replacements as one snapshot. DuckDB decides which rows match.

Concurrency (ADR-007): each operation carries a ``may_match`` test built from
its filter or key set. If a concurrent commit added a file that may hold an
affected row, or removed a file this operation rewrites, the commit fails
with ``CommitConflict`` instead of silently missing those rows.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pyarrow as pa

from ..commit import CommitContext
from ..errors import SchemaError
from ..expr import TRUE, And, Cmp, Expr, In, bind, nnf, simplify
from ..io import DEFAULT_MAX_ROWS_PER_FILE, read_data_file, write_data_files
from ..metadata import DataFile, TableMetadata
from ..plan import file_may_match, plan_scan
from ..query import anti_join, filter_rows
from ..schema import Schema, conform
from .rewrite import RewriteFilesOp

IN_LIST_LIMIT = 1000


def _bound(e: Expr | str | None, schema: Schema) -> Expr:
    return simplify(nnf(bind(e, schema)))


class _Matcher:
    """``may_match`` for the conflict check, bound once the base schema is known."""

    def __init__(self) -> None:
        self.expr: Expr = TRUE
        self.meta: TableMetadata | None = None

    def __call__(self, f: DataFile) -> bool:
        if self.meta is None:
            return True
        return file_may_match(f, self.expr, self.meta, self.meta.schema)


def _rewrite_matching(
    ctx: CommitContext,
    base: TableMetadata,
    expr: Expr,
    max_rows: int,
) -> tuple[list[DataFile], list[DataFile], int]:
    """Remove rows matching ``expr`` from every file that holds one."""
    schema = base.schema
    plan = plan_scan(ctx.env, base, base.current_snapshot(), schema, expr)
    removed: list[DataFile] = []
    added: list[DataFile] = []
    deleted = 0
    for f in plan.files:
        t = read_data_file(ctx.env, f.path, schema)
        keep = filter_rows(t, expr, schema, keep=False)
        if keep.num_rows == t.num_rows:
            continue
        removed.append(f)
        deleted += t.num_rows - keep.num_rows
        if keep.num_rows:
            added += write_data_files(ctx, schema, base.partition_spec, keep, max_rows=max_rows)
    return removed, added, deleted


def delete_op(
    filter: Expr | str,
    *,
    max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE,
    detail: dict[str, Any] | None = None,
) -> RewriteFilesOp:
    """Delete every row where ``filter`` is TRUE. ``detail`` is stored with the commit."""
    matcher = _Matcher()
    detail = {**(detail or {}), "filter": str(filter)}

    def plan(ctx: CommitContext, base: TableMetadata):
        expr = _bound(filter, base.schema)
        matcher.expr, matcher.meta = expr, base
        detail["filter"] = str(expr)
        removed, added, deleted = _rewrite_matching(ctx, base, expr, max_rows_per_file)
        detail["deleted_rows"] = deleted
        return removed, added

    return RewriteFilesOp("delete", plan, may_match=matcher, detail=detail)


def overwrite_op(
    filter: Expr | str,
    data: pa.Table,
    *,
    max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE,
    detail: dict[str, Any] | None = None,
) -> RewriteFilesOp:
    """Atomically delete rows matching ``filter`` and append ``data``.

    Floe does not check that ``data`` matches ``filter``.
    """
    matcher = _Matcher()
    detail = {**(detail or {}), "filter": str(filter), "rows": data.num_rows}

    def plan(ctx: CommitContext, base: TableMetadata):
        expr = _bound(filter, base.schema)
        matcher.expr, matcher.meta = expr, base
        detail["filter"] = str(expr)
        removed, added, deleted = _rewrite_matching(ctx, base, expr, max_rows_per_file)
        detail["deleted_rows"] = deleted
        added += write_data_files(
            ctx, base.schema, base.partition_spec, data, max_rows=max_rows_per_file
        )
        return removed, added

    return RewriteFilesOp("overwrite", plan, may_match=matcher, detail=detail)


def key_filter(keys: pa.Table, key: Sequence[str]) -> Expr:
    """A filter TRUE for every row whose key is in ``keys`` (and possibly others)."""
    e: Expr = TRUE
    for name in key:
        vals = keys.column(name).to_pylist()
        distinct = list(dict.fromkeys(vals))
        if len(key) == 1 and len(distinct) <= IN_LIST_LIMIT:
            leaf: Expr = In(name, tuple(distinct))
        else:
            leaf = And(Cmp(name, ">=", min(distinct)), Cmp(name, "<=", max(distinct)))
        e = leaf if e == TRUE else And(e, leaf)
    return e


def upsert_op(
    data: pa.Table,
    key: Sequence[str],
    *,
    max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE,
    detail: dict[str, Any] | None = None,
) -> RewriteFilesOp:
    """Replace rows whose key matches an incoming row, and insert the rest.

    Incoming keys must be non-null and unique. Existing rows with a NULL key
    never match.
    """
    key = list(key)
    if not key:
        raise SchemaError("upsert needs at least one key column")
    matcher = _Matcher()
    detail = {**(detail or {}), "key": key, "rows": data.num_rows}

    def plan(ctx: CommitContext, base: TableMetadata):
        schema = base.schema
        incoming = conform(data, schema)
        if incoming.num_rows == 0:
            return [], []
        keys = incoming.select(key)
        for name in key:
            if keys.column(name).null_count:
                raise SchemaError(f"upsert key {name!r} has NULL values")
        if keys.group_by(key).aggregate([]).num_rows != keys.num_rows:
            raise SchemaError("upsert keys are not unique within the incoming rows")
        expr = _bound(key_filter(keys, key), schema)
        matcher.expr, matcher.meta = expr, base
        scan = plan_scan(ctx.env, base, base.current_snapshot(), schema, expr)
        removed: list[DataFile] = []
        added: list[DataFile] = []
        replaced = 0
        for f in scan.files:
            t = read_data_file(ctx.env, f.path, schema)
            keep = anti_join(t, keys, key, schema)
            if keep.num_rows == t.num_rows:
                continue
            removed.append(f)
            replaced += t.num_rows - keep.num_rows
            if keep.num_rows:
                added += write_data_files(
                    ctx, schema, base.partition_spec, keep, max_rows=max_rows_per_file
                )
        added += write_data_files(
            ctx, schema, base.partition_spec, incoming, max_rows=max_rows_per_file
        )
        detail["replaced_rows"] = replaced
        return removed, added

    return RewriteFilesOp("upsert", plan, may_match=matcher, detail=detail)
