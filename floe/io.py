"""Writing and reading Parquet data files.

Writes attach Parquet field ids. Reads map file columns to the requested schema
by field id only (DESIGN.md section 7.1): renamed columns keep their data,
dropped columns are ignored, columns added later read as nulls, and widened
columns are cast.
"""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from . import partition as P
from . import types as T
from . import values
from .env import Env
from .metadata import DataFile
from .partition import PartitionSpec
from .schema import Schema, conform, field_id_of
from .stats import table_stats

DEFAULT_MAX_ROWS_PER_FILE = 1_000_000


def split_by_partition(
    t: pa.Table, schema: Schema, spec: PartitionSpec
) -> list[tuple[dict[str, Any], pa.Table]]:
    """Group rows by partition tuple. Groups keep first-seen order, so output is deterministic."""
    if spec.is_unpartitioned:
        return [({}, t)]
    keys = []
    for pf in spec.fields:
        src = schema.by_id(pf.source_id)
        keys.append([P.apply(pf.transform, src.type, v) for v in t.column(src.name).to_pylist()])
    groups: dict[tuple, list[int]] = {}
    for i, k in enumerate(zip(*keys, strict=True)):
        groups.setdefault(k, []).append(i)
    rtypes = spec.field_types(schema)
    out = []
    for k, idx in groups.items():
        part = {
            pf.name: values.encode(rtypes[pf.name], v) for pf, v in zip(spec.fields, k, strict=True)
        }
        out.append((part, t.take(pa.array(idx, type=pa.int64()))))
    return out


def parquet_bytes(t: pa.Table) -> bytes:
    buf = pa.BufferOutputStream()
    pq.write_table(t, buf, compression="zstd")
    return buf.getvalue().to_pybytes()


def write_data_files(
    ctx: Any,
    schema: Schema,
    spec: PartitionSpec,
    data: pa.Table,
    *,
    max_rows: int = DEFAULT_MAX_ROWS_PER_FILE,
) -> list[DataFile]:
    """Conform ``data`` to ``schema``, split it by partition and write one or more files per partition.

    File names start with the commit id, which is how orphan cleanup recognises
    files that belong to an in-flight commit (DESIGN.md section 6.1). ``ctx`` is
    the ``CommitContext``; its counter keeps names unique across calls.
    """
    env, commit_id = ctx.env, ctx.commit_id
    t = conform(data, schema)
    files: list[DataFile] = []
    for part, chunk in split_by_partition(t, schema, spec):
        for start in range(0, max(chunk.num_rows, 1), max_rows):
            piece = chunk.slice(start, max_rows)
            if piece.num_rows == 0:
                continue
            prefix = spec.path_for(part)
            n = ctx.next_file_seq()
            path = f"data/{prefix + '/' if prefix else ''}{commit_id}-{n:05d}.parquet"
            blob = parquet_bytes(piece)
            env.store.put(path, blob)
            files.append(
                DataFile(
                    path=path,
                    partition=part,
                    record_count=piece.num_rows,
                    size_bytes=len(blob),
                    schema_id=schema.schema_id,
                    stats=table_stats(piece, schema),
                )
            )
    return files


def project(file_table: pa.Table, schema: Schema) -> pa.Table:
    """Map a file's columns to ``schema`` by field id."""
    by_id = {}
    for i, f in enumerate(file_table.schema):
        fid = field_id_of(f)
        if fid is not None:
            by_id[fid] = i
    n = file_table.num_rows
    cols = []
    for f in schema.fields:
        target = T.to_arrow(f.type)
        if f.id in by_id:
            col = file_table.column(by_id[f.id])
            if col.type != target:
                col = col.cast(target)
        else:
            col = pa.chunked_array([pa.nulls(n, target)], type=target)
        cols.append(col)
    return pa.Table.from_arrays(cols, schema=schema.to_arrow())


def read_data_file(env: Env, path: str, schema: Schema) -> pa.Table:
    """Read a whole file, or only the columns of ``schema``, matched by field id."""
    raw = env.store.get(path)
    pf = pq.ParquetFile(pa.BufferReader(raw))
    wanted = {f.id for f in schema.fields}
    names = [f.name for f in pf.schema_arrow if field_id_of(f) in wanted]
    return project(pf.read(columns=names), schema)
