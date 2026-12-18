# ADR-004: Copy-on-write first, merge-on-read as a stretch goal

Status: accepted, 2026-12-18

## Context

Row-level changes (delete, upsert, overwrite) on immutable Parquet files need one of two designs. Copy-on-write rewrites every data file that holds an affected row. Merge-on-read writes small delete files and leaves readers to subtract them. Iceberg format v2 and Delta Lake (deletion vectors) support both.

## Decision

Floe implements copy-on-write only. A row-level operation plans candidate files with the same scan planner used for reads, has DuckDB select the rows to keep in each one, rewrites only files where something changed, and commits the removed and added files as one snapshot through the `RewriteFiles` primitive.

Upsert removes rows whose key matches an incoming row with a DuckDB anti-join, then adds the incoming rows. Existing rows with a NULL key never match. Incoming keys must be unique and non-null.

## Alternatives

- Merge-on-read with position deletes. Cheaper writes for small deletes, but every reader must join delete files, compaction must also fold deletes in, and the correctness argument for scan planning and compaction gets a second case. It is listed as a stretch goal and is not built.

## Consequences

- Reads stay simple: a snapshot is a set of data files and nothing else.
- Write amplification: deleting one row rewrites its whole file. With the default 1M-row file limit this is expensive for point deletes; the measurements section does not hide this.
- The conflict check for row-level operations (ADR-007) only needs file sets and the planner's "may match" test, because there are no delete files to reason about.
