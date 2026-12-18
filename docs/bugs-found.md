# Bugs found by the tests

Every entry is a real failure produced by a test in this repository, with the seed or test that reproduces it, the cause and the fix. Nothing here is invented. If a milestone's tests found no library bug, this file says so.

## Library bugs

### Milestones 1 and 2: none found

The milestone 1 and 2 suites passed against the library on their first full run, so they have not yet found a library bug. That proves little on its own, so the suite's ability to find bugs was checked directly (next section).

## Test sensitivity checks

`scripts/mutation_check.py` disables one safety rule at a time and runs the seeded simulation workloads until one fails. Result on 2026-12-18 (`make mutants`):

| Mutant | Caught by |
|---|---|
| Delete ignores rows added by concurrent commits (no serializable check) | `run_mixed` seed 1000000: a delete commit's snapshot kept rows the replayed log says it deleted |
| Rollback conflicts disabled | `run_mixed` seed 1000045 |
| No validation at all, and removing an already-removed file is silently skipped | `run_mixed` seed 1000005: deleted rows reappeared |
| An ambiguous claim treated as a lost race | `run_appenders` seed 0: an acknowledged batch appeared twice |

Every mutant was caught within the first 50 seeds.

## Weaknesses found in the tests themselves

### Rollback was almost never exercised (milestone 2)

- **Found by:** counting outcomes over 300 `run_mixed` seeds. 0 rollbacks were acknowledged and 1 was attempted.
- **Cause:** the rollback writer looked at the table once, usually before two snapshots existed, and then gave up.
- **Fix:** the rollback writer now refreshes (each refresh is a scheduler yield point) until history exists. After the fix, the same 300 seeds gave 99 acknowledged rollbacks and 183 refused by conflict, and appends that raced a rollback were refused as the matrix requires.
