"""Append: add new data files. Appends rebase over every concurrent commit except
a rollback or a schema change (DESIGN.md section 5, first row)."""

from __future__ import annotations

import pyarrow as pa

from ..commit import Change, CommitContext, ConcurrentCommit, Operation
from ..errors import CommitConflict
from ..io import DEFAULT_MAX_ROWS_PER_FILE, write_data_files
from ..metadata import DataFile, TableMetadata


class AppendOp(Operation):
    name = "append"

    def __init__(self, data: pa.Table, max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE):
        self.data = data
        self.max_rows = max_rows_per_file
        self.files: list[DataFile] = []
        self.schema_id: int | None = None

    def prepare(self, ctx: CommitContext, base: TableMetadata) -> None:
        self.schema_id = base.current_schema_id
        self.files = write_data_files(
            ctx.env,
            ctx.commit_id,
            base.schema,
            base.partition_spec,
            self.data,
            max_rows=self.max_rows,
        )

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        for c in concurrent:
            if c.operation == "rollback":
                raise CommitConflict(f"append raced a rollback at version {c.version}")
        if latest.current_schema_id != self.schema_id:
            # Milestone 5 relaxes this to "conflict only if the new schema cannot read these columns".
            raise CommitConflict("append raced a schema change")

    def build(self, base: TableMetadata) -> Change:
        return Change("append", added=list(self.files))
