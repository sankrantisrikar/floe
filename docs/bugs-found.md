# Bugs found by the tests

Every entry is a real defect, with how it was found, the test (and seed, if any) that reproduces it, the cause and the fix. Most were found by the tests; those found by review or by hand say so. Nothing here is invented. If a milestone's tests found no library bug, this file says so.

## Library bugs

### 1. Appending a list of dicts silently dropped unknown columns (milestone 1 code, found in milestone 5)

- **Found by:** `tests/test_schema.py::test_append_of_dropped_column_is_rejected`, on its first run. Deterministic, no seed needed.
- **Symptom:** after `drop_column("tip")`, `table.append([{"trip_id": 1, ..., "tip": 1}])` succeeded and stored the row without `tip`. The test expected a `SchemaError`, which is what an Arrow table with the same extra column already raised.
- **Cause:** `Table.append` turned a list of dicts into Arrow with `pa.Table.from_pylist(rows, schema=...)`, which ignores keys that are not in the schema. The check for unknown columns in `schema.conform` never saw them.
- **Fix:** `Table._rows` compares the dict keys with the schema and raises `SchemaError` naming the unknown columns, for append, upsert and overwrite.

### 2. Snapshot expiry reported failure after a successful commit (milestone 6)

- **Found by:** `tests/test_gc.py::test_gc_never_deletes_needed_files`, seed 3000071 (the test's seed is `3_000_000 + index`; rerun with `uv run pytest "tests/test_gc.py::test_gc_never_deletes_needed_files[71]"`).
- **Symptom:** the expiring writer raised `NotFound` on a manifest list of a snapshot it had just expired.
- **Cause:** after the expiry commit landed, a concurrent orphan sweep (no minimum age) saw the expired snapshot's files as unreachable and deleted them. The expiry's own clean-up then tried to read those manifest lists to find what to delete. No needed file was lost, but a committed expiry was reported to its caller as an error.
- **Fix:** when computing what expired snapshots reached, files that are already gone are skipped (`reachable(..., missing_ok=True)`). Reachability of retained snapshots stays strict, so a missing retained file still raises. The orphan sweep got the matching fix: if a concurrent expiry deletes files of snapshots its metadata still lists, it re-reads a newer version, which keeps the lease-before-metadata ordering intact.

### 3. A writer with a stale base crashed when expiry removed its base snapshot's files (milestone 6)

- **Found by:** `tests/test_isolation.py::test_readers_see_whole_snapshots`, seeds 2000081 and 2000127 (`uv run pytest "tests/test_isolation.py::test_readers_see_whole_snapshots[81]"`), as soon as an expirer joined that workload.
- **Symptom:** an appender (seed 2000081) and a rollback (seed 2000127) died with `NotFound` on a manifest list.
- **Cause:** the writer loaded version N, another commit made N's snapshot non-current, and an expiry removed that snapshot and deleted its manifest list. The writer then built its manifests on top of its stale base and read the deleted file. The commit engine only rebased after a lost claim, not after this.
- **Fix:** `run_commit` treats `NotFound` while building on a base as a lost race when a newer version exists: it validates against the concurrent commits and rebases (a rollback whose target was expired then fails with `CommitConflict`). If no newer version exists, the error is raised, because then it would be real damage. `NotFound` while preparing (reading base data files) becomes `CommitConflict`, and so does a concurrent snapshot whose files are gone during validation.
- **Why property 9 did not find it:** its workload had no rollbacks and its appends rarely kept a stale base across an expiry. The isolation workload did both.

### 4. A claim that might have landed could be reported as not committed (milestone 2 code, found in milestone 8)

- **Found by:** `make deep` (3,000 seeds per workload), `tests/test_isolation.py::test_readers_see_whole_snapshots`, seed 2001292 (`FLOE_SEEDS=3000 uv run pytest "tests/test_isolation.py::test_readers_see_whole_snapshots[1292]"`). It passed at 150 and 1,000 seeds.
- **Symptom:** an appender raised `TransientError`: one store operation failed six times in a row (at the workload's 5% transient rate, about 1 in 64 million operations), so the retrying store gave up. The test treated any such error as unexpected.
- **Cause, in two parts.** In this run the error hit a manifest write before the claim, so the commit had not happened and raising was right; the test simply had no outcome class for it (a test gap). Looking at where else the error could surface showed a real library gap: in `claim`, after an ambiguous `put_if_absent`, a `TransientError` during the retry or the read-back escaped as is. That tells the caller "did not happen" when the pointer may already be in place, so a caller that retries would commit the same rows twice.
- **Fix:** `claim` raises `AmbiguousError` for any failure after an ambiguous result, so a `TransientError` from a commit now always means it did not land. New tests `test_unresolvable_ambiguous_claim_is_reported_as_ambiguous` (landed and not landed) and `test_transient_failure_before_the_claim_means_not_committed` fail without the fix. The workloads now classify `TransientError` as a failed commit, and the history check confirms such commits are not visible. A new mutant restores the old `claim` and is caught.

### 5. A commit could fail with `NotFound` instead of `CommitConflict` (found by review, December 23)

- **Found by:** reading `run_commit` against DESIGN.md section 6.1, then reproducing it. Now `tests/test_gc.py::test_sweep_before_the_lease_is_visible_is_a_conflict_not_a_missing_file`.
- **Symptom:** an append raised `NotFound: metadata/v00000003-...metadata.json`.
- **Cause:** a writer loads its base version before it writes its lease. If other writers commit and an orphan sweep runs inside that gap, the sweep sees no lease and may delete the metadata of versions the writer still has to validate against. `_rebase` read them without handling the missing file. It takes a sweep with a very small `min_age_ms` and `keep_metadata`; the defaults (one hour, 20 versions) make it very unlikely. No data was lost and nothing was wrongly committed, but callers that retry on `CommitConflict` would not have retried.
- **Why the random GC workload missed it:** it always sweeps with `keep_metadata=10**9`, so it never deletes committed metadata.
- **Fix:** `_rebase` turns the missing metadata into `CommitConflict`: a commit that cannot be validated is refused.

### 6. New partition directories were not synced to disk (found by review, December 23)

- **Found by:** reading `LocalStore`. Now `tests/test_store.py::test_local_put_syncs_every_directory_it_creates`, which checks which directories are synced; no power cut was simulated.
- **Cause:** `put` synced the directory holding the new file, but when it had just created that directory (the first file of a new partition) it did not sync the parent that lists it. After a power cut the version pointer could survive while the partition directory did not.
- **Fix:** each directory `LocalStore` creates is followed by a sync of its parent. A limit remains on macOS, where `fsync` does not force the drive to empty its own cache; see Known limits in the README.

### Milestones 1 to 4

The milestone 1 to 4 suites passed against the library on their first full runs and found no library bug at the time; bug 1 above sat in milestone 1 code until a milestone 5 test exercised it, and bug 4 sat in milestone 2 code until the 3,000-seed run. Every failure seen while building milestones 3 to 5 apart from bug 1 was a bug in a test (listed below under test weaknesses). That proves little on its own, so the suite's ability to find bugs is checked directly (next section).

## Test sensitivity checks

`tests/mutants.py` holds deliberately broken variants of Floe, each disabling one rule from DESIGN.md. `make mutants` runs the whole suite under each one (`FLOE_MUTANT=<name>`, 60 seeds per simulation workload, Hypothesis `dev` profile) and fails if any mutant survives. Result on 2026-12-19 (raw output in `results/mutation-check.txt`):

| Mutant | Rule it breaks | Failing tests | Caught in |
|---|---|---|---|
| delete-ignores-concurrent-rows | serializable check on rows added concurrently (ADR-007) | 35 | concurrency, conflicts, gc, isolation |
| rollback-conflicts-disabled | rollback conflicts with any concurrent commit | 7 | concurrency, conflicts, isolation |
| no-validation-dead-removals-skipped | no conflict checks, and removing a dead file is silently skipped | 74 | compaction, concurrency, conflicts, gc, isolation |
| ambiguous-claim-treated-as-lost | an ambiguous claim must be resolved by reading back | 112 | commit faults, compaction, concurrency, gc, isolation |
| unresolved-claim-reported-as-not-committed | after an ambiguous claim, failure to resolve it is reported as ambiguous (bug 4) | 2 | commit faults |
| pointer-published-before-metadata | the version is claimed only after its metadata is written | 184 | api, atomicity, commit faults, compaction, concurrency, gc, isolation, model |
| time-travel-off-by-one | the snapshot as of T includes a snapshot committed at T | 3 | model, table |
| rollback-restores-wrong-snapshot | rollback restores exactly its target | 21 | concurrency, conflicts, isolation, model, schema |
| readers-not-pinned | a table handle reads the version it loaded | 64 | isolation, model, table |
| pruning-ignores-nan | a file holding NaN cannot be skipped by a comparison (NaN sorts above every value) | 7 | api, model, pruning, schema |
| projection-keeps-strict-bounds | `ts < v` projects to `day(ts) <= day(v)`, not `<` | 2 | pruning |
| gc-ignores-leases | orphan removal spares files of live commits (ADR-006) | 29 | gc |
| expire-deletes-shared-files | expiry deletes only files no retained snapshot reaches | 109 | atomicity, gc, isolation, model |
| commit-fence-disabled | a writer past its lease must not claim (ADR-006) | 17 | commit faults, gc |
| compaction-keeps-lost-bins | compaction drops bins whose inputs a concurrent commit removed | 50 | compaction, gc |

All 15 mutants were caught by the full suite (run of 2026-12-18, settings as above). A mutant that no test catches would be listed here as a gap; there are none at present.

## Weaknesses found in the tests themselves

### The mutation check could not tell a caught mutant from a broken suite (December 23)

- **Found by:** reading the output of a rerun: `tests/test_api.py` failed under all 15 mutants, including ones that cannot affect it.
- **Cause:** the rerun emptied `results/mutation-check.txt` before starting, and a new API test required that file to have content, so one test failed whatever the mutant. The script counted any failure as a catch. The other failing tests showed that the mutants were caught, but the script alone would have reported "caught" even if they had not been.
- **Fix:** the script first runs the suite with no mutant and stops if anything fails, and it writes its output only at the end. The results in the repository come from a run with that control.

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

## Found by hand

### Time travel, diff and rollback never worked in the browser (milestone 7 code, found December 23)

- **Found by:** reviewing the API before extending it. Reproduced by passing a real response through Node's `JSON.parse`: snapshot `485051007773969384` came back as `485051007773969400`, and the API answered 400 `SnapshotNotFound`.
- **Cause:** snapshot ids are 62-bit integers and were sent as JSON numbers. JavaScript numbers are exact only up to 2^53, so nearly every id was rounded, and every request that named one failed: clicking a snapshot, comparing two, rolling back, and step 2 of the guided demo.
- **Why the tests missed it:** `tests/test_api.py` parses JSON in Python, whose integers are exact. The library was never affected.
- **Fix:** the API sends snapshot ids as strings. `test_snapshot_ids_survive_a_browser` converts every number in the responses to a double, as a browser does, and fails without the fix.
- **Related:** the time-travel caption showed the snapshot's `sequence` as its version. They differ, because creating a table and changing its schema take a version but no snapshot. The caption now uses the version.

### The event stream outlived the page (milestone 7 code, found December 23)

- **Found by:** the script that records the demo video, which hung waiting for the server to stop.
- **Cause:** the WebSocket handler noticed a closed page only when it next sent an event. With no commits happening it never did, so each page load left a task behind, and stopping `make demo` waited for ever once a page had been open.
- **Fix:** the handler also waits on the socket and ends when the page closes or the server stops. `test_event_stream_ends_when_the_page_closes` times out without the fix.

### A load that failed during a reset left its error on screen (found December 23)

- **Found by:** a browser test of the guided demo that had passed before and began to fail on every run, after changes to styling and labels only.
- **Cause:** the page reads the table when it opens, and the demo starts by deleting and rebuilding that table. A read that landed in between failed with the path of a metadata file. The page kept load errors in the same place as the errors of buttons, which only the next button press cleared, so the message stayed although the next load had worked.
- **Fix:** load errors are kept apart and cleared by the next load that succeeds. The test forces the failure instead of waiting for it.
- **Test:** `web/e2e/live.spec.ts`, "a load that fails during a reset leaves no error behind".

### The demo writers broke after a column rename (milestone 7 code, found in milestone 8)

- **Found by:** using the dashboard while preparing the README screenshot: after renaming `tip` to `tip_usd`, **Kill a writer mid-commit** returned `SchemaError: columns not in table schema: ['tip']`.
- **Cause:** the API's data generators always emit the dataset's original column names, and the append was given them as is. The library was right to refuse.
- **Fix:** `api/app.py` maps generated columns onto the current schema by column id (renamed columns keep receiving values, dropped ones are left out, added ones are null). `tests/test_api.py::test_generators_follow_schema_changes` fails without the fix.

## Found by the benchmarks

### Writer starvation under sustained contention (not fixed)

- **Found by:** `bench/commits.py` (`results/bench-commits.json`, `results/bench-commits-paced-20ms.json`). Not a safety bug: every acknowledged commit is present in every run, and the simulation tests never assumed fairness.
- **Symptom:** with 2 to 16 writer processes committing back to back, one writer landed 98.6% to 99.9% of all commits; each of the others landed one or two in 8 seconds. With a 20 ms pause between commits, 2 writers split evenly, 4 to 16 did not (the busiest took about 40%), and at 16 writers 4 commits gave up after 50 attempts.
- **Cause:** a writer that has just won already holds the newest metadata and builds its next commit on it at once. A writer that lost must re-read the latest version, load every version it missed to validate against, and back off, so by the time it claims, the winner has usually committed again. Lowering the backoff cap from 200 ms to 10 ms (tried, not kept) did not change the split and made some writers give up.
- **Status:** reported under Known limits in the README. A fix needs more than optimistic retries, for example a commit queue, or a winner yielding after a commit.
