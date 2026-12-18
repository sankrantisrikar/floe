# ADR-007: Serializable validation for row-level operations

Status: accepted, 2026-12-18

## Context

When a delete loses the commit race, it can rebase onto the winner. Snapshot isolation would only require that the files it rewrote are still live. That allows a lost delete: a concurrent append adds a row that matches the delete's predicate, the delete commits after it, and the row survives even though the history says the delete ran last.

## Decision

Row-level operations (delete, overwrite, upsert) validate against every concurrent commit:

1. No file they remove may have been removed concurrently.
2. No file added concurrently may contain a matching row. "May contain" is decided from the file's partition values and column stats, conservatively: if the stats cannot rule a file out, it counts as a conflict.

Compaction outputs are exempt from rule 2, because they only hold rows that were already in the files the compaction removed, which rule 1 covers. Iceberg calls rule 2 validating "no conflicting data"; Delta Lake checks concurrent appends against a transaction's read predicates.

As a second line of defence, the commit engine refuses any change that removes a file not live in its base, independent of the operation's own validation.

## Consequences

- The checker in `tests/workloads.py` replays the version log as a serial history and compares every snapshot to it, so a missed conflict shows up as a wrong snapshot. `scripts/mutation_check.py` confirms that removing rule 2 is caught.
- Conservative stats mean some deletes conflict when they did not need to. The caller re-plans and retries. The rate is visible in the concurrency lab.
