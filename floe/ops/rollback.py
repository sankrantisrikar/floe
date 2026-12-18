"""Rollback: a new snapshot whose contents are an older snapshot's.

History stays one line: the new snapshot's parent is the current snapshot, and
a rollback can itself be rolled back. A rollback conflicts with any concurrent
commit other than expiry, and with an expiry that removed its target.
"""

from __future__ import annotations

from .. import conflicts
from ..commit import Change, ConcurrentCommit, Operation
from ..errors import CommitConflict, SnapshotNotFound
from ..metadata import TableMetadata


class RollbackOp(Operation):
    name = "rollback"

    def __init__(self, snapshot_id: int):
        self.snapshot_id = snapshot_id

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        conflicts.check("rollback", base=base, latest=latest, concurrent=concurrent)

    def build(self, base: TableMetadata) -> Change:
        try:
            target = base.snapshot_by_id(self.snapshot_id)
        except SnapshotNotFound as e:
            raise CommitConflict(f"rollback target {self.snapshot_id} no longer exists") from e
        return Change(
            "rollback",
            source_snapshot=target,
            detail={"target_snapshot_id": self.snapshot_id},
        )
