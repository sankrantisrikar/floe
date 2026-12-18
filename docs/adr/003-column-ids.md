# ADR-003: Columns are identified by id, stored as Parquet field ids

Status: accepted, 2026-12-18

## Context

Schema evolution must not rewrite data. Matching columns by name breaks on rename, and on the case where a column is dropped and a new column later reuses its name: old data would reappear under the new column.

## Decision

Every column gets an integer id from the table's `last_column_id` counter, once, and ids are never reused. Data files store the id as Parquet field metadata (`PARQUET:field_id`). Reads match file columns to schema columns by id only: a file column whose id is not in the schema is ignored, and a schema column whose id is not in the file reads as nulls.

## Consequences

- Rename and reorder are metadata-only.
- Drop then re-add with the same name gives a new id, so old files return nulls for it. Tested in `tests/test_metadata.py::test_projection_is_by_id_not_name`.
- Files written by other tools without field ids cannot be added to a Floe table. That is acceptable: Floe writes all of its own files.
- This is the approach of the Iceberg spec.
