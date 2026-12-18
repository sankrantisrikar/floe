"""Compaction by bin-packing (DESIGN.md section 7.5).

Per partition, files smaller than ``small_fraction * target_file_bytes`` are
packed first-fit decreasing into bins of at most ``target_file_bytes``. Each bin
with at least ``min_input_files`` files is rewritten as one file (more if it
exceeds the row limit). The rows are unchanged; only their layout changes.

Compaction is an ordinary commit and races like any writer. When it loses,
each bin is checked on its own: a bin whose inputs a concurrent commit removed
(a delete, an upsert, another compaction) is dropped, because committing it
would bring removed rows back. The remaining bins are committed. If no bin
survives, the commit fails with ``CommitConflict``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pyarrow as pa

from .. import conflicts
from ..commit import Change, CommitContext, ConcurrentCommit, Operation
from ..errors import CommitConflict, NothingToCommit
from ..expr import Expr
from ..io import DEFAULT_MAX_ROWS_PER_FILE, read_data_file, write_data_files
from ..metadata import DataFile, TableMetadata
from ..plan import plan_scan

DEFAULT_TARGET_FILE_BYTES = 64 * 1024 * 1024


@dataclass
class Bin:
    inputs: list[DataFile]
    outputs: list[DataFile] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(f.size_bytes for f in self.inputs)


def pack(files: list[DataFile], capacity: int) -> list[list[DataFile]]:
    """First-fit decreasing by size. Ties broken by path, so packing is deterministic."""
    bins: list[list[DataFile]] = []
    room: list[int] = []
    for f in sorted(files, key=lambda f: (-f.size_bytes, f.path)):
        for i, r in enumerate(room):
            if f.size_bytes <= r:
                bins[i].append(f)
                room[i] -= f.size_bytes
                break
        else:
            bins.append([f])
            room.append(capacity - f.size_bytes)
    return bins


def plan_bins(
    files: list[DataFile],
    target_file_bytes: int,
    *,
    small_fraction: float = 0.75,
    min_input_files: int = 2,
) -> list[list[DataFile]]:
    by_part: dict[tuple, list[DataFile]] = {}
    for f in files:
        if f.size_bytes < small_fraction * target_file_bytes:
            by_part.setdefault(tuple(sorted(f.partition.items())), []).append(f)
    out = []
    for key in sorted(by_part, key=repr):
        out += [b for b in pack(by_part[key], target_file_bytes) if len(b) >= min_input_files]
    return out


class CompactOp(Operation):
    name = "compact"

    def __init__(
        self,
        *,
        target_file_bytes: int = DEFAULT_TARGET_FILE_BYTES,
        small_fraction: float = 0.75,
        min_input_files: int = 2,
        max_rows_per_file: int = DEFAULT_MAX_ROWS_PER_FILE,
        filter: Expr | str | None = None,
    ):
        if target_file_bytes <= 0:
            raise ValueError("target_file_bytes must be positive")
        self.target = target_file_bytes
        self.small_fraction = small_fraction
        self.min_input_files = max(2, min_input_files)
        self.max_rows = max_rows_per_file
        self.filter = filter
        self.bins: list[Bin] = []
        self.dropped_bins = 0

    def prepare(self, ctx: CommitContext, base: TableMetadata) -> None:
        # Only files that may hold rows matching ``filter`` (all files by default).
        files = plan_scan(ctx.env, base, base.current_snapshot(), base.schema, self.filter).files
        groups = plan_bins(
            files,
            self.target,
            small_fraction=self.small_fraction,
            min_input_files=self.min_input_files,
        )
        if not groups:
            raise NothingToCommit("no partition has enough small files to compact")
        schema = base.schema
        for group in groups:
            data = pa.concat_tables(read_data_file(ctx.env, f.path, schema) for f in group)
            outputs = write_data_files(
                ctx, schema, base.partition_spec, data, max_rows=self.max_rows
            )
            self.bins.append(Bin(list(group), outputs))

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        # Rollback and other whole-commit conflicts first; file overlap per bin below.
        conflicts.check("compact", base=base, latest=latest, concurrent=concurrent)
        gone: set[str] = set()
        for c in concurrent:
            gone |= c.removed_files()
        keep = [b for b in self.bins if not gone & {f.path for f in b.inputs}]
        self.dropped_bins += len(self.bins) - len(keep)
        self.bins = keep
        if not keep:
            raise CommitConflict("every compaction bin lost an input to a concurrent commit")

    def build(self, base: TableMetadata) -> Change:
        removed = {f.path for b in self.bins for f in b.inputs}
        added = [f for b in self.bins for f in b.outputs]
        detail: dict[str, Any] = {
            "bins": len(self.bins),
            "input_files": len(removed),
            "output_files": len(added),
            "dropped_bins": self.dropped_bins,
            "target_file_bytes": self.target,
        }
        return Change("compact", added=added, removed=removed, detail=detail)
