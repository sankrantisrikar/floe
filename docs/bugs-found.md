# Bugs found by the tests

Every entry is a real failure produced by a test in this repository, with the seed or test that reproduces it, the cause and the fix. Nothing here is invented. If a milestone's tests found no library bug, this file says so.

## Library bugs

### 1. Appending a list of dicts silently dropped unknown columns (milestone 1 code, found in milestone 5)

- **Found by:** `tests/test_schema.py::test_append_of_dropped_column_is_rejected`, on its first run. Deterministic, no seed needed.
- **Symptom:** after `drop_column("tip")`, `table.append([{"trip_id": 1, ..., "tip": 1}])` succeeded and stored the row without `tip`. The test expected a `SchemaError`, which is what an Arrow table with the same extra column already raised.
- **Cause:** `Table.append` turned a list of dicts into Arrow with `pa.Table.from_pylist(rows, schema=...)`, which ignores keys that are not in the schema. The check for unknown columns in `schema.conform` never saw them.
- **Fix:** `Table._rows` compares the dict keys with the schema and raises `SchemaError` naming the unknown columns, for append, upsert and overwrite.

### Milestones 1 to 4

The milestone 1 to 4 suites passed against the library on their first full runs and found no library bug at the time; bug 1 above sat in milestone 1 code until a milestone 5 test exercised it. Every failure seen while building milestones 3 to 5 apart from bug 1 was a bug in a test (listed below under test weaknesses). That proves little on its own, so the suite's ability to find bugs is checked directly (next section).

## Test sensitivity checks

`tests/mutants.py` holds deliberately broken variants of Floe, each disabling one rule from DESIGN.md. `make mutants` runs the whole suite under each one (`FLOE_MUTANT=<name>`, 60 seeds per simulation workload, Hypothesis `dev` profile) and fails if any mutant survives. Result on 2026-12-18:

| Mutant | Rule it breaks | Failing tests | Caught in |
|---|---|---|---|
| delete-ignores-concurrent-rows | serializable check on rows added concurrently (ADR-007) | 27 | concurrency, conflicts, isolation |
| rollback-conflicts-disabled | rollback conflicts with any concurrent commit | 6 | concurrency, conflicts |
| no-validation-dead-removals-skipped | no conflict checks, and removing a dead file is silently skipped | 64 | concurrency, conflicts, isolation |
| ambiguous-claim-treated-as-lost | an ambiguous claim must be resolved by reading back | 89 | commit faults, concurrency, isolation |
| pointer-published-before-metadata | the version is claimed only after its metadata is written | 106 | atomicity, commit faults, concurrency, isolation |
| time-travel-off-by-one | the snapshot as of T includes a snapshot committed at T | 3 | model, table |
| rollback-restores-wrong-snapshot | rollback restores exactly its target | 21 | concurrency, conflicts, isolation, model |
| readers-not-pinned | a table handle reads the version it loaded | 63 | isolation, model, table |
| pruning-ignores-nan | a file holding NaN cannot be skipped by a comparison (NaN sorts above every value) | 1 | pruning |
| projection-keeps-strict-bounds | `ts < v` projects to `day(ts) <= day(v)`, not `<` | 1 | pruning (unit test) |

All 10 were caught. The two pruning mutants were added in milestone 4 and checked against the whole suite on their own. A mutant that no test catches would be listed here as a gap.

## Weaknesses found in the tests themselves

### History checker modelled rows as a set (milestone 5)

- **Found by:** `tests/test_concurrency.py::test_mixed_workload_matches_serial_replay`, seed 1000003 (`FLOE_SEED=1000003 uv run pytest tests/test_concurrency.py -k replay -s`), right after upserts were added to the workload.
- **Symptom:** "v13 (append batch 101) has 54 rows, model has 48", with six duplicate row ids.
- **Cause:** an upsert inserted batch 101, then an append of batch 101 committed after it. In that serial order the table really does hold the batch twice: an append is not idempotent. The checker kept row ids as a set, so it could not represent the correct answer. The library was right.
- **Fix:** the checker keeps a multiset (`Counter`) of row ids. Appends add one copy per row, upserts set each matching key to exactly one copy, deletes remove all copies. Duplicates that the serial order does not explain still fail the check.

### Pruning property missed a projection bug at the default profile (milestone 4)

- **Found by:** the `projection-keeps-strict-bounds` mutant survived `tests/test_pruning.py` under the `dev` Hypothesis profile (40 examples).
- **Cause:** generated filters on `pickup_ts` used only `<` and `>=`, and a failing case needs a day-partitioned spec, a strict bound inside a day that holds earlier rows, and that file surviving manifest pruning. 40 examples rarely produced all three.
- **Fix:** the generator now uses all four range operators on `pickup_ts` and checks up to 8 filters per generated table, and a unit test pins the projection of strict bounds. Under the `ci` profile (150 examples) the property test alone also fails on this mutant.

### Stateful model test mostly ran on empty tables (milestone 3)

- **Found by:** Hypothesis `event()` statistics over 150 examples of `tests/test_model.py`.
- **Cause:** appends were 1 of 8 equally weighted rules and deletes with broad predicates emptied tables; the crash rule's operation index went up to 40 while a commit takes 12 to 20 store operations. 38% of runs had no snapshot, 60% ended with an empty table, and some crash outcomes (rollback crashing after its claim) never occurred.
- **Fix:** every run starts with a non-empty append, a second append rule doubles append weight, and crash points are drawn from 1 to 24. After the fix: no run without snapshots, 15% ending empty, and all eight crash outcomes (four operations, crashing before or after the claim) occur.

### Expected parent list for an empty history (milestone 3)

- **Found by:** first run of `tests/test_model.py`.
- **Cause:** the invariant expected `[None]` as the parent list of a table with no snapshots.
- **Fix:** expect `[]`. A test bug; the library was right.

### Rollback was almost never exercised (milestone 2)

- **Found by:** counting outcomes over 300 `run_mixed` seeds. 0 rollbacks were acknowledged and 1 was attempted.
- **Cause:** the rollback writer looked at the table once, usually before two snapshots existed, and then gave up.
- **Fix:** the rollback writer now refreshes (each refresh is a scheduler yield point) until history exists. After the fix, the same 300 seeds gave 99 acknowledged rollbacks and 183 refused by conflict, and appends that raced a rollback were refused as the matrix requires.
