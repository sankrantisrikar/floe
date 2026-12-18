"""Rewrite files: remove some data files and add others in one commit.

This is the primitive under delete, overwrite, upsert (milestone 5) and
compaction (milestone 6). The caller supplies ``plan``, which runs once against
the base version, reads what it needs and writes replacement files. The
operation's ``kind`` selects its row of the conflict matrix.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import conflicts
from ..commit import Change, CommitContext, ConcurrentCommit, Operation
from ..metadata import DataFile, TableMetadata

Plan = Callable[[CommitContext, TableMetadata], tuple[list[DataFile], list[DataFile]]]


class RewriteFilesOp(Operation):
    def __init__(
        self,
        kind: str,
        plan: Plan,
        *,
        may_match: conflicts.MayMatch | None = None,
        detail: dict[str, Any] | None = None,
    ):
        if kind not in conflicts.ROW_LEVEL | {"compact"}:
            raise ValueError(f"rewrite kind must be row-level or compact, got {kind!r}")
        self.name = kind
        self.kind = kind
        self.plan = plan
        self.may_match = may_match
        self.detail = detail if detail is not None else {}  # plan() may fill it in
        self.removed: list[DataFile] = []
        self.added: list[DataFile] = []

    def prepare(self, ctx: CommitContext, base: TableMetadata) -> None:
        self.removed, self.added = self.plan(ctx, base)

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        conflicts.check(
            self.kind,
            base=base,
            latest=latest,
            concurrent=concurrent,
            removed={f.path for f in self.removed},
            may_match=self.may_match,
        )

    def build(self, base: TableMetadata) -> Change:
        return Change(
            self.kind,
            added=list(self.added),
            removed={f.path for f in self.removed},
            detail=self.detail,
        )
