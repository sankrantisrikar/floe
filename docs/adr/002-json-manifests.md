# ADR-002: JSON manifests, with size and planning cost measured

Status: accepted, 2026-12-18

## Context

Manifests list data files with their partition values and per-column stats. Iceberg stores them as Avro; Delta Lake stores its log as JSON with Parquet checkpoints. A binary format is smaller and faster to parse; JSON is readable with any tool and needs no schema registry.

## Decision

Manifests, manifest lists, metadata and version pointers are compact JSON (`json.dumps` with no spaces). Values in stats and partitions use a readable typed encoding (ISO dates and timestamps, decimals as strings, binary as hex, NaN and infinity as strings). Parsed manifests are cached by path, which is safe because every metadata object is immutable once written.

## Alternatives

- Avro or Parquet manifests. Smaller and faster at 100K files, but adds a dependency for the format and makes the on-disk layout harder to inspect in the dashboard and in tests.

## Consequences

- Metadata is easy to read and to diff, and the dashboard can show it as is.
- The cost is measured, not assumed: `bench/` reports planning time at 1K, 10K and 100K files and metadata bytes as a share of data bytes (see docs/benchmarks.md). At 100,000 files a cold plan takes far longer than a warm one, and that gap is mostly reading and parsing JSON.
