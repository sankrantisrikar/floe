"""Append: add new data files. Rebases over every concurrent commit except a
rollback, or a schema change that requires a column the files lack. See
DESIGN.md section 5."""

from __future__ import annotations

from typing import Any

import pyarrow as pa

from .. import conflicts
from ..commit import Change, CommitContext, ConcurrentCommit, Operation
from ..io import DEFAULT_MAX_ROWS_PER_FILE, write_data_files
from ..metadata import DataFile, TableMetadata


class AppendOp(Operation):
    name = "append"

    def __init__(
        self,
        data: pa.Table,
        max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE,
        detail: dict[str, Any] | None = None,
    ):
        self.data = data
        self.max_rows = max_rows_per_file
        self.detail = dict(detail or {})
        self.files: list[DataFile] = []
        self.written_schema = None

    def prepare(self, ctx: CommitContext, base: TableMetadata) -> None:
        self.written_schema = base.schema
        self.files = write_data_files(
            ctx, base.schema, base.partition_spec, self.data, max_rows=self.max_rows
        )

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        conflicts.check(
            "append",
            base=base,
            latest=latest,
            concurrent=concurrent,
            written_schema=self.written_schema,
        )

    def build(self, base: TableMetadata) -> Change:
        return Change("append", added=list(self.files), detail=self.detail)
