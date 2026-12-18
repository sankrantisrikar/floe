"""The conflict matrix (DESIGN.md section 5), in one function.

Called after a commit lost the race, with every commit that won in between.
Raises ``CommitConflict`` when the losing operation no longer holds on the
latest version; returns normally when it can be rebased.

Operation kinds:

- ``append``: adds files only.
- ``delete``, ``overwrite``, ``upsert``: row-level changes. They remove files
  and may add rewritten ones. They need serializable isolation: a concurrent
  commit must not have added a row they would have changed.
- ``compact``: replaces files with files holding the same rows.
- ``schema``: changes the current schema, no data.
- ``rollback``: makes an older snapshot current again.
- ``expire``: removes old snapshots from metadata, no data change.
"""

from __future__ import annotations

from collections.abc import Callable

from .commit import ConcurrentCommit
from .errors import CommitConflict
from .metadata import DataFile, TableMetadata
from .schema import Schema

ROW_LEVEL = frozenset({"delete", "overwrite", "upsert"})
KINDS = ROW_LEVEL | {"append", "compact", "schema", "rollback", "expire"}

# A predicate over a data file's partition and stats: "may this file contain a
# row the operation would have changed?" None means "assume yes".
MayMatch = Callable[[DataFile], bool]


def check(
    kind: str,
    *,
    base: TableMetadata,
    latest: TableMetadata,
    concurrent: list[ConcurrentCommit],
    removed: frozenset[str] | set[str] = frozenset(),
    may_match: MayMatch | None = None,
    written_schema: Schema | None = None,
) -> None:
    if kind not in KINDS:
        raise ValueError(f"unknown operation kind {kind!r}")
    for c in concurrent:
        other = c.operation
        where = f"version {c.version} ({other})"

        # Expiry changes no data and never touches the current snapshot.
        if other == "expire":
            continue

        # Expiry rebases over everything; it recomputes what to drop on rebase.
        if kind == "expire":
            continue

        # A rollback asserts "the table is exactly snapshot S". Any commit in
        # between would be silently discarded by it, or would discard it.
        if kind == "rollback" or other == "rollback":
            raise CommitConflict(f"{kind} raced a commit at {where}")

        if other == "schema":
            if kind == "compact":
                continue  # compaction writes outputs with the inputs' columns
            if kind == "append":
                # Files are read by column id: the new schema can read them
                # unless it requires a column they do not have.
                _check_readable(written_schema, c.metadata.schema, where)
                continue
            raise CommitConflict(f"{kind} raced a schema change at {where}")

        if kind == "schema":
            continue  # data commits do not invalidate a schema change
        if kind == "append":
            continue  # appends commute with all data operations

        # Remaining: kind in ROW_LEVEL or compact, against a data operation.
        lost = set(removed) & c.removed_files()
        if lost:
            raise CommitConflict(
                f"{kind} would remove {len(lost)} file(s) already removed by {where}"
            )
        if kind in ROW_LEVEL and other != "compact":
            # A compaction's outputs only hold rows that were already in the
            # files it removed, so the overlap check above covers it.
            for f in c.added_files():
                if may_match is None or may_match(f):
                    raise CommitConflict(
                        f"{kind} may miss rows in {f.path} added concurrently by {where}"
                    )

    if kind == "schema" and latest.current_schema_id != base.current_schema_id:
        raise CommitConflict("schema changed concurrently")


def _check_readable(written: Schema | None, new: Schema, where: str) -> None:
    if written is None:
        raise CommitConflict(f"append raced a schema change at {where}")
    have = {f.id for f in written.fields}
    missing = [f.name for f in new.fields if f.required and f.id not in have]
    if missing:
        raise CommitConflict(
            f"schema change at {where} requires columns {missing} that the appended files lack"
        )
