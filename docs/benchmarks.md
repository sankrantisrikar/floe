# Benchmarks

Reproduce with `make bench`, then `make tables`. The tables are generated from `results/`; the text around them is written by hand and describes the run shown.

## Environment

<!-- results:environment -->
| File | Commit | Date | Python | pyarrow | DuckDB | Load at start |
|---|---|---|---|---|---|---|
| `bench-baseline.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.9 |
| `bench-breakdown.json` | b0bd20e | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 2.7 |
| `bench-commits-paced-20ms.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 7.7 |
| `bench-commits.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.2 |
| `bench-compaction-orders.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.4 |
| `bench-compaction-payments.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.5 |
| `bench-compaction-trips.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.5 |
| `bench-planning.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 4.9 |
| `bench-skipping-orders.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.6 |
| `bench-skipping-payments.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.6 |
| `bench-skipping-trips.json` | 99eba65 | 2026-12-23 | 3.13.5 | 26.0.1 | 2.0.1 | 3.6 |

Machine: Apple M4, 10 cores, 16 GB RAM, macOS 27.0.1, local SSD, APFS.
<!-- /results -->

## Against a plain folder

The baseline is what people do without a table format: drop a Parquet file into a folder and let DuckDB read it with a glob. Both sides get the same 200 batches of 1,000 rows, the same compression and the same fsync calls per data file, and appends alternate between them. Floe opens the table afresh for every query, so its metadata is read from disk. Both use one DuckDB thread, and both must return the same answer.

<!-- results:baseline -->
**Against a plain folder of Parquet files** (`results/bench-baseline.json`; median, with the middle half of the samples in brackets)

| Measurement | Samples | Plain folder | Floe | Floe / plain |
|---|---|---|---|---|
| Append 1,000 rows | 200 each | 0.59 ms (0.58 to 0.6) | 2.26 ms (2.08 to 2.42) | 3.8x |
| Aggregate all 200,000 rows | 15 each | 18.4 ms (18.24 to 18.55) | 50.73 ms (50.5 to 50.97) | 2.8x |
| Read 500 rows by id range | 15 each | 14.62 ms (14.52 to 14.79) | 21.44 ms (21.23 to 21.61) | 1.5x |
<!-- /results -->

Floe was slower in all three. In return the folder has no atomic commit across files, no snapshots, no safe deletes and no history.

- **Append.** The folder writes one file. Floe writes the same file plus a manifest, manifest list, metadata file, lease and version pointer, each synced to disk.
- **Queries.** The table below splits a Floe query into stages.

<!-- results:breakdown -->
**Where a Floe query spends its time** (`results/bench-breakdown.json`, medians of 15)

| Query | Files read | Open the table | Plan | Read and filter files | Run the SQL |
|---|---|---|---|---|---|
| Aggregate all 200,000 rows | 200 | 0.76 ms | 6.31 ms | 32.61 ms | 10.76 ms |
| Read 500 rows by id range | 1 | 0.75 ms | 6.53 ms | 7.91 ms | 6.72 ms |
<!-- /results -->

The full aggregate spends most of its time reading. `Table.query` reads every column of every planned file, one file after another, and hands the result to DuckDB; it does not tell the scan which columns the SQL needs. DuckDB reading the folder directly can skip the unused ones. Passing the column list down is the obvious next improvement and is not done. In the id range query the planner narrows 200 files to one, but reading 200 appends' worth of metadata costs about as much as the SQL itself, and the plain folder can skip by Parquet footer statistics too. Skipping files pays off when files are larger or storage is slower than here, which was not measured.

## Commit throughput

Each writer is a separate process appending 100 rows at a time for 8 seconds, with fsync on.

<!-- results:commits -->
**Commit throughput** (`results/bench-commits.json`, `results/bench-commits-paced-20ms.json`)

| Writers | Back to back: commits/s | attempts per commit | busiest writer's share | 20 ms pause: commits/s | attempts per commit | busiest writer's share | gave up |
|---|---|---|---|---|---|---|---|
| 1 | 198.12 | 1 | 100.0% | 37.38 | 1 | 100.0% | 0 / 0 |
| 2 | 195.62 | 1.018 | 99.9% | 65.75 | 1.048 | 50.4% | 0 / 0 |
| 4 | 180.62 | 1.058 | 99.7% | 78.62 | 1.183 | 42.3% | 0 / 0 |
| 8 | 156.62 | 1.141 | 99.4% | 82.75 | 1.461 | 39.7% | 0 / 0 |
| 16 | 117.88 | 1.357 | 98.3% | 81.88 | 1.73 | 39.7% | 0 / 4 |
<!-- /results -->

Back to back is the worst case: every writer commits in a tight loop. Throughput falls from 198 to 118 commits per second between 1 and 16 writers, and the protocol is not fair. One writer lands more than 98% of the commits, because a writer that has just won already holds the newest metadata and can build its next commit before a loser has read what it missed.

With a 20 ms pause, two writers share evenly. From four writers on the split is uneven, and with 16 writers 4 commits gave up after 50 attempts. No acknowledged commit was lost in any run; each run checks the final row count. Fixing fairness needs more than optimistic retries, such as a commit queue. It is not done.

## Scan planning time

<!-- results:planning -->
**Scan planning time** (`results/bench-planning.json`, median of 5 runs)

| Data files | Manifests | No filter, cold | No filter, warm | One day of 100, cold | One day, warm | Files kept (one day) |
|---|---|---|---|---|---|---|
| 1,000 | 1 | 4.04 ms | 0.32 ms | 5.6 ms | 1.93 ms | 10 |
| 10,000 | 10 | 43.29 ms | 3.21 ms | 61.8 ms | 19.79 ms | 100 |
| 100,000 | 100 | 725.91 ms | 32.5 ms | 916.83 ms | 207.63 ms | 1,000 |
<!-- /results -->

Planning reads only metadata. "Cold" uses a fresh handle that has to read and parse the JSON manifests, and the gap to "warm" is the price of that choice ([ADR-002](adr/002-json-manifests.md)). The tables have 10-row files, 1,000 per commit, spread over 100 days. Every commit covers all 100 days, so no manifest can be skipped as a whole and the day filter is decided file by file. That makes it slower to plan than no filter.

## Files skipped by the planner

<!-- results:skipping -->
**Files skipped by the planner** (`results/bench-skipping-<dataset>.json`, 200,000 rows in 40 appends)

| Dataset | Filter | Partitioned: files skipped | Unpartitioned: files skipped |
|---|---|---|---|
| trips | `pickup_ts >= '2026-03-05' and pickup_ts < '2026-03-06'` | 97.7% of 86 | 95.0% of 40 |
| trips | `trip_id >= 50000 and trip_id < 51000` | 98.8% of 86 | 97.5% of 40 |
| trips | `zone = 'Airport' and fare > 60` | 46.5% of 86 | 12.5% of 40 |
| trips | `distance_km > 40` | 84.9% of 86 | 70.0% of 40 |
| trips | `tip is null and pickup_ts < '2026-03-03'` | 96.5% of 86 | 95.0% of 40 |
| payments | `ts >= '2026-03-03' and ts < '2026-03-04'` | 99.1% of 872 | 97.5% of 40 |
| payments | `merchant_id = 42` | 87.8% of 872 | 0.0% of 40 |
| payments | `payment_id >= 50000 and payment_id < 51000` | 99.1% of 872 | 97.5% of 40 |
| payments | `amount > 2000` | 97.0% of 872 | 57.5% of 40 |
| payments | `status = 'declined' and ts >= '2026-03-05'` | 10.8% of 872 | 5.0% of 40 |
| orders | `order_ts >= '2026-06-01' and order_ts < '2026-07-01'` | 98.2% of 108 | 95.0% of 40 |
| orders | `order_id >= 50000 and order_id < 51000` | 99.1% of 108 | 97.5% of 40 |
| orders | `customer_id = 777` | 0.0% of 108 | 0.0% of 40 |
| orders | `total > 600` | 1.8% of 108 | 0.0% of 40 |
| orders | `status = 'returned' and order_ts < '2026-04-01'` | 99.1% of 108 | 97.5% of 40 |
<!-- /results -->

Rows are generated in time order, so min and max values alone skip most files for filters on time or id. Partitioning matters for columns unrelated to arrival order: bucketing by merchant takes `merchant_id = 42` from 0% to 87.8%. A filter on a uniformly spread column (`customer_id = 777`) skips nothing in either layout. The partitioned tables also have more and smaller files, which is part of why they skip a larger share.

## Compaction and metadata size

<!-- results:compaction -->
**Compaction and metadata size** (`results/bench-compaction-<dataset>.json`, 100,000 rows in 400 appends)

| Dataset | Files before / after | Query before | Query after | Speed-up | Metadata / data, before compaction | after expiry and GC |
|---|---|---|---|---|---|---|
| trips | 423 / 24 | 86.8 ms | 14.77 ms | 5.88x | 1525.0% | 158.9% |
| payments | 3,457 / 280 | 574.52 ms | 55.56 ms | 10.34x | 494.3% | 149.9% |
| orders | 434 / 35 | 83.86 ms | 16.97 ms | 4.94x | 1962.8% | 185.9% |
<!-- /results -->

The tables are 400 appends of 250 rows, the small-file problem on purpose. Results match before and after compaction (floats up to summation order). Metadata is far larger than the data here because the data is tiny and every metadata file lists all kept snapshots. After expiry and cleanup, most of what remains is the 20 newest metadata files that cleanup keeps deliberately (`gc.metadata.keep`).

## Test evidence

<!-- results:tests -->
**Tests** (`results/test-report.json`, 2026-12-23T17:56:27+00:00, commit 07c6a0d, Hypothesis profile `deep`, 3000 seeds per simulation workload): 15269 passed, 0 failed.

| # | Property | Tests | Passed | Generated cases / checked states |
|---|---|---|---|---|
| 1 | Atomicity | 49 | 49 | 4,105 |
| 2 | Isolation | 3004 | 3004 | 70,066 |
| 3 | No lost updates | 6040 | 6040 | 0 |
| 4 | Model equivalence | 3001 | 3001 | 37,108 |
| 5 | Time travel | 3003 | 3003 | 3,564 |
| 6 | Schema evolution | 16 | 16 | 798,625 |
| 7 | Compaction safety | 6012 | 6012 | 30,460 |
| 8 | Pruning soundness | 4 | 4 | 4,599 |
| 9 | Garbage collection safety | 3013 | 3013 | 12,914 |
<!-- /results -->

A test can count toward several properties. In the simulation tests each seed is one test, so the last column counts only Hypothesis examples and is 0 for property 3, which is tested by simulation alone.

<!-- results:mutants -->
**Broken on purpose** (`results/mutation-check.txt`): 15 of 15 mutants caught.

| Mutant | Result | Failing tests |
|---|---|---|
| delete-ignores-concurrent-rows | caught | 35 |
| rollback-conflicts-disabled | caught | 7 |
| no-validation-dead-removals-skipped | caught | 78 |
| ambiguous-claim-treated-as-lost | caught | 112 |
| unresolved-claim-reported-as-not-committed | caught | 2 |
| pointer-published-before-metadata | caught | 187 |
| time-travel-off-by-one | caught | 3 |
| rollback-restores-wrong-snapshot | caught | 23 |
| readers-not-pinned | caught | 64 |
| pruning-ignores-nan | caught | 6 |
| projection-keeps-strict-bounds | caught | 3 |
| gc-ignores-leases | caught | 29 |
| expire-deletes-shared-files | caught | 110 |
| commit-fence-disabled | caught | 17 |
| compaction-keeps-lost-bins | caught | 50 |
<!-- /results -->

## Limits of these numbers

- One laptop in normal use, not an idle test machine: the load column above is the one-minute average when each benchmark started, partly left over from the benchmark before it.
- One run of each benchmark. Differences of a few percent mean nothing.
- `fsync` on macOS does not empty the drive's cache, so commit times are lower than on a system that waits for stable storage.
- Data is synthetic and small: at most 200,000 rows, or 100,000 files of 10 rows for planning.
- Rows are generated in time order, which flatters any filter on time or id.
