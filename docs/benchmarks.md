# Benchmarks

Reproduce with `make bench`, then `make tables`. The tables are generated from `results/`; the text around them is written by hand and describes the run shown.

## Environment

<!-- results:environment -->
<!-- /results -->

## Against a plain folder

The baseline is what people do without a table format: drop a Parquet file into a folder and let DuckDB read it with a glob. Both sides get the same 200 batches of 1,000 rows, the same compression and the same fsync calls per data file, and appends alternate between them. Floe opens the table afresh for every query, so its metadata is read from disk. Both use one DuckDB thread, and both must return the same answer.

<!-- results:baseline -->
<!-- /results -->

BASELINE_TEXT

## Commit throughput

Each writer is a separate process appending 100 rows at a time for 8 seconds, with fsync on.

<!-- results:commits -->
<!-- /results -->

COMMITS_TEXT

## Scan planning time

<!-- results:planning -->
<!-- /results -->

PLANNING_TEXT

## Files skipped by the planner

<!-- results:skipping -->
<!-- /results -->

SKIPPING_TEXT

## Compaction and metadata size

<!-- results:compaction -->
<!-- /results -->

COMPACTION_TEXT

## Test evidence

<!-- results:tests -->
<!-- /results -->

A test can count toward several properties. In the simulation tests each seed is one test, so the last column counts only Hypothesis examples and is 0 for property 3, which is tested by simulation alone.

<!-- results:mutants -->
<!-- /results -->

## Limits of these numbers

- One laptop, one run of each benchmark. Differences of a few percent mean nothing.
- `fsync` on macOS does not empty the drive's cache, so commit times are lower than on a system that waits for stable storage.
- Data is synthetic and small: at most 200,000 rows, or 100,000 files of 10 rows for planning.
- Rows are generated in time order, which flatters any filter on time or id.
