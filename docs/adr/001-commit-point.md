# ADR-001: The commit point is put_if_absent on a numbered pointer object

Status: accepted, 2026-12-18

## Context

Object stores have no multi-object transactions. A table format needs exactly one operation that decides which of several racing writers wins, and that operation must leave no half-done state for readers.

## Decision

A commit writes its data files, manifests, manifest list and metadata file under unique names first. It then calls `put_if_absent("log/v{N+1}.json", pointer)`, where the pointer is a small JSON object naming the metadata file and the commit id. Success is the commit point. Failure means another writer took version N+1; the writer re-reads, validates its operation against what changed and tries N+2.

On an ambiguous result (the store may or may not have applied the write), the writer repeats the same `put_if_absent`. If its first attempt landed, the repeat returns False and reading the pointer back shows its own commit id.

## Alternatives

- Claim the metadata file name itself with `put_if_absent`. Equally correct, but the commit point would be a large object whose content depends on the base version, and a lost race would leave a large object behind in the contended name space.
- A mutable "current" pointer updated with compare-and-swap on an ETag. Needs a conditional overwrite, which is a stronger primitive than the brief allows.

## Consequences

- Readers find the latest version by probing `v{N+1}` from a hint. The hint is an optimisation and is never trusted.
- Every lost race leaves orphan manifests and metadata, cleaned up by orphan removal.
- This follows Iceberg's "write metadata, then swap a pointer" and Delta Lake's numbered log entries, simplified to one primitive.
