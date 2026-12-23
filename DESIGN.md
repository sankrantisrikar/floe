# Floe design

**Atomic tables on plain files.**

Floe is a table format: a metadata layer that turns a directory of immutable Parquet files into a table with atomic commits, snapshot isolation, time travel, schema evolution, compaction and safe garbage collection. It is an independent implementation of ideas from the Apache Iceberg table spec [1] and the Delta Lake paper [2]. It is not compatible with either, and does not try to be.

Status: approved 2026-12-18. Built: sections 2 to 10, the test plan for properties 1 to 9 and the measurements in section 9 (milestones 1 to 8). Results are in [docs/benchmarks.md](docs/benchmarks.md) and `results/`. Checked against the code on 2026-12-23; what that found is in [docs/protocol-review.md](docs/protocol-review.md). Stretch goals (merge-on-read delete files, partition evolution) are not built.

---

## 1. Scope in one table

| In scope | Out of scope |
|---|---|
| Single table, many concurrent writers and readers | Multi-table transactions |
| Local filesystem store, simulated store with fault injection | Real object stores (S3, GCS, Azure). The interface allows one; none is tested |
| Append, delete, upsert (copy-on-write), overwrite, compaction, rollback, snapshot expiry, orphan cleanup | Merge-on-read delete files (stretch), partition evolution (stretch) |
| Schema evolution by column id | Default values for new required columns |
| Scan planning with partition and column-stat pruning | A query engine. DuckDB executes queries |
| Python library, thin FastAPI, one React page | A catalog service, a SQL DDL layer, streaming ingest, encryption |

Everything runs on one machine. Claims in the README are limited to what the tests in section 8 exercise.

---

## 2. Object store interface

The store is the only shared state. Its contract is deliberately small so a real object store could implement it.

```python
class ObjectStore(Protocol):
    def put(self, path: str, data: bytes) -> None: ...            # whole-object write, readers never see a partial object
    def put_if_absent(self, path: str, data: bytes) -> bool: ...  # THE atomic primitive. False if path exists
    def get(self, path: str) -> bytes: ...                        # NotFound if absent
    def exists(self, path: str) -> bool: ...
    def list(self, prefix: str) -> list[ObjectInfo]: ...          # path, size, created_at
    def delete(self, path: str) -> None: ...                      # idempotent
```

Assumptions, stated so they can be checked: `put_if_absent` is linearizable; `get` after a successful `put` or `put_if_absent` sees the object (read-after-write). Modern S3 offers both (conditional writes with `If-None-Match: *`), but Floe does not test against S3.

**LocalStore.** `put` writes to a temp file in the same directory, fsyncs, then `os.replace`s it into place. `put_if_absent` writes and fsyncs a temp file, then `os.link(tmp, final)`, which fails atomically with `FileExistsError` if `final` exists, then unlinks the temp file. Using `link` rather than `O_CREAT|O_EXCL` matters: an exclusive create followed by a write would let a reader observe an empty or half-written version file. The parent directory is fsynced after the link, and so is the parent of every directory the store creates.

**SimStore.** An in-memory dict plus a `FaultPlan` and a `Scheduler` (section 7). Before every operation it calls `scheduler.step(op)`, which can:

- pause the caller so another writer runs (interleaving),
- raise `Crash` (the writer process dies at this exact point),
- raise `TransientError` (the op did not happen, retry is safe),
- for `put_if_absent` only: apply the write and then raise `AmbiguousError` (the op happened but the caller does not know; models a timeout after the server accepted the request).

All randomness comes from one seed, so any failing run is replayed by its seed.

---

## 3. On-disk layout

```
<table>/
  data/
    pickup_ts_day=2026-03-01/
      c8f21...e2-00000.parquet          # immutable data files: <commit_id>-<n>.parquet
  metadata/
    v00000007-c8f21...e2-a1.metadata.json   # table metadata: version, commit id, attempt
    snap-4417-c8f21...e2-a1.mlist.json      # manifest list, one per snapshot
    m-c8f21...e2-a1-1.manifest.json         # manifest: data files + stats
  log/
    v00000001.json                      # version pointers, claimed with put_if_absent
    v00000002.json
    _hint                               # best-effort "latest is probably N", never trusted
  inflight/
    <commit_id>.json                    # lease for an in-flight commit (section 6)
```

Every file a commit writes carries its commit id in its name. That is how orphan cleanup recognises files that belong to a live lease without the lease listing them.

Every file except `log/_hint` is written once and never modified. The only object whose creation is contended is `log/vN.json`.

### 3.1 Version pointer (`log/v00000007.json`)

```json
{"version": 7, "metadata": "metadata/v00000007-c8f21...e2-a1.metadata.json",
 "commit_id": "c8f21...e2", "parent_version": 6}
```

`commit_id` lets a writer that got an ambiguous result read the pointer back and learn whether the version is its own.

### 3.2 Table metadata (`*.metadata.json`)

```json
{
  "format": "floe/1",
  "table_uuid": "1f3c...",
  "version": 7,
  "last_column_id": 9,
  "current_schema_id": 2,
  "schemas": [
    {"schema_id": 0, "fields": [
      {"id": 1, "name": "trip_id",  "type": "long",      "required": true},
      {"id": 2, "name": "pickup_ts","type": "timestamp", "required": true},
      {"id": 3, "name": "fare",     "type": "float",     "required": false}]},
    {"schema_id": 2, "fields": [
      {"id": 1, "name": "trip_id",  "type": "long",      "required": true},
      {"id": 2, "name": "pickup_ts","type": "timestamp", "required": true},
      {"id": 3, "name": "fare_usd", "type": "double",    "required": false},
      {"id": 9, "name": "tip",      "type": "double",    "required": false}]}
  ],
  "partition_spec": {"spec_id": 0, "fields": [
      {"source_id": 2, "transform": "day", "name": "pickup_ts_day"}]},
  "current_snapshot_id": 4417,
  "snapshots": [
    {"snapshot_id": 4417, "parent_id": 3920, "sequence": 5,
     "timestamp_ms": 1766000000123, "operation": "append",
     "schema_id": 2, "manifest_list": "metadata/snap-4417-c8f21...e2-a1.mlist.json",
     "summary": {"added_files": 3, "removed_files": 0, "added_rows": 30000,
                 "total_files": 41, "total_rows": 410000}}
  ],
  "snapshot_log": [{"timestamp_ms": 1766000000123, "snapshot_id": 4417}],
  "schema_log":   [{"schema_id": 2, "version": 6, "changes": ["rename 3 fare->fare_usd", "widen 3 float->double", "add 9 tip"]}],
  "properties": {"commit.retry.max": "8", "write.target-file-bytes": "134217728"}
}
```

Snapshot timestamps are forced monotonic: `ts = max(clock.now(), parent.ts + 1)`, so "the snapshot as of time T" has exactly one answer.

### 3.3 Manifest list and manifests

A manifest list names the manifests that make up one snapshot, with a per-manifest summary used to prune whole manifests:

```json
{"snapshot_id": 4417, "manifests": [
  {"path": "metadata/m-c8f21...e2-a1-1.manifest.json", "added_snapshot_id": 4417,
   "file_count": 3, "row_count": 30000,
   "partition_bounds": [{"field": "pickup_ts_day", "min": "2026-03-01", "max": "2026-03-03", "has_null": false}]}]}
```

A manifest lists data files. Stats are keyed by column id, not name:

```json
{"manifest_id": "0d93...", "schema_id": 2, "entries": [
  {"status": "added", "snapshot_id": 4417,
   "file": {"path": "data/pickup_ts_day=2026-03-01/c8f21...e2-00000.parquet",
            "partition": {"pickup_ts_day": "2026-03-01"},
            "record_count": 10000, "size_bytes": 412331,
            "stats": {"1": {"min": 10001, "max": 20000, "nulls": 0},
                      "3": {"min": 2.5, "max": 188.0, "nulls": 12, "nans": 0}}}}]}
```

Manifests are carried forward unchanged by appends. A commit that removes files rewrites only the manifests that contained them. Manifests are never merged, so their number grows with the number of commits until compaction replaces the files they list; Iceberg merges small ones [1]. JSON is chosen over Avro or Parquet for readability; the cost is measured (metadata bytes as a share of data bytes, planning time at 100K files) and reported, not assumed (ADR-002).

String stats are truncated to 16 characters: the min to its prefix (still a lower bound), the max to its prefix with the last character incremented (still an upper bound), or omitted if no such bound exists. Float min and max exclude NaN, which is counted separately.

---

## 4. Commit protocol

Every write operation (append, delete, upsert, overwrite, compact, schema change, rollback, expire) goes through one function, `commit(op)`. Steps, with the store operation in brackets:

1. **Load base.** Read `log/_hint` [get], then probe `log/v{N+1}`, `v{N+2}`, ... [exists] until one is absent. The last present version is `B`. Read its pointer and metadata [get x2]. The hint only saves probes; correctness never depends on it.
2. **Take a lease.** Write `inflight/<commit_id>.json` [put] with the commit start time. Garbage collection will not delete files named by a live lease (section 6).
3. **Write data files.** Unique names, `data/<partition>/<commit_id>-<n>.parquet` [put each]. Each file is written with Parquet field ids (`PARQUET:field_id`) for every column.
4. **Write manifests and manifest list** for the new snapshot on top of `B` [put each].
5. **Write metadata** `metadata/v<B+1>-<commit_id>-a<attempt>.metadata.json` [put] with `version = B+1`, the new snapshot appended, `current_snapshot_id` set.
6. **Fence check.** If the commit has been running longer than `lease_ttl - safety_margin`, abort (section 6 explains why).
7. **Claim.** `put_if_absent(log/v{B+1}, pointer)` [the one atomic op].
   - `True`: the commit is durable. This is the commit point.
   - `False`: lost the race. Go to 8.
   - `AmbiguousError`: read `log/v{B+1}` back [get]. If its `commit_id` is ours, treat as `True`; otherwise as `False`. If the read itself fails, retry the read; the answer is fixed once the object exists.
8. **Rebase on conflict.** Load latest version `L` and every metadata between `B` and `L`. Run the operation's validation (section 5) against the files added and removed in `(B, L]`. If it fails, raise `CommitConflict` (the caller may re-plan from scratch, for example a delete re-reads data). If it passes, rebuild steps 4 and 5 on top of `L`, reusing the data files from step 3, set `B = L`, back off with seeded jitter, go to 6. If the metadata of a version in `(B, L]` has already been swept, the check is impossible and the commit fails with `CommitConflict`. After `commit.retry.max` attempts, raise `CommitConflict`.
9. **After success.** Delete the lease [delete]; write `log/_hint` [put]; return the snapshot id. Failures here are harmless.

Why a separate pointer object rather than claiming the metadata file name directly: the commit point is a tiny object whose content is fully determined before the claim, and metadata files keep a unique name, so a lost race never leaves a half-claimed name behind. This mirrors Iceberg's "write metadata, then swap a pointer" design and Delta's numbered log entries [1, 2]. See ADR-001.

**Readers** take one version (step 1), then read only immutable objects reachable from it. That is the whole of snapshot isolation: nothing a reader touches can change under it. Reads by snapshot id or timestamp start from the latest metadata and select an older snapshot from its `snapshots` list.

**Rollback** to snapshot `S` is a normal commit that creates a new snapshot whose manifest list is `S`'s, with `parent_id` = the current snapshot. History stays a single line and a rollback can itself be rolled back.

---

## 5. Conflict matrix

Notation for a commit `X` with base `B` that lost the race to commits `C` in `(B, L]`:

- `R(X)` files `X` removes, `A(X)` files it adds, `P(X)` its row predicate (for delete and overwrite) or key set (for upsert).
- `Added(C)`, `Removed(C)`: union of files added and removed by all of `C`.
- "may match" means the file's partition or column stats cannot rule out `P(X)` (the same evaluator as scan planning, section 7).

| X \ concurrent C contains... | append | delete / upsert / overwrite | compact | schema change | rollback | expire |
|---|---|---|---|---|---|---|
| **append** | rebase | rebase | rebase | conflict if new schema cannot read X's columns by id, else rebase | conflict | rebase |
| **delete / upsert / overwrite** | conflict if any file in `Added(C)` may match `P(X)`, else rebase | conflict if `R(X) ∩ Removed(C) ≠ ∅` or any `Added(C)` may match `P(X)` | conflict if `R(X) ∩ Removed(C) ≠ ∅` | conflict | conflict | rebase |
| **compact** | rebase | conflict for each bin that intersects `Removed(C)`; other bins commit (partial success) | same as left | rebase (output files are written with the schema the inputs had) | conflict | rebase |
| **schema change** | rebase | rebase | rebase | conflict if `current_schema_id` changed | conflict | rebase |
| **rollback** | conflict | conflict | conflict | conflict | conflict | conflict if the target snapshot was expired, else rebase (expiry changes no rows) |
| **expire** | rebase | rebase | rebase | rebase | rebase, recompute retained set | rebase, recompute |

Rules behind the table:

- **Appends never conflict on data.** They only add new files, so their effect commutes with anything except a concurrent rollback (which would silently discard either the rollback or the append, so it is refused).
- **Row-level changes give serializable isolation, not just snapshot isolation.** A delete must fail if a concurrent commit added a row it would have deleted. Iceberg calls this validating "no conflicting data" [1]; Delta checks the same with its read predicates [2]. The check is conservative: stats that cannot rule a file out count as a conflict.
- **Removing a file twice is always a conflict.** This is the rule that stops compaction from resurrecting deleted rows: if a delete rewrote file `f` and compaction also read `f`, whichever commits second sees `f ∈ Removed(C)` and fails. Compaction then retries only the unaffected bins.
- **Expire is metadata-only** and always rebases; it recomputes which snapshots to drop against the latest version and never drops the current snapshot.

The matrix is implemented as one `validate(op, base, concurrent)` function and tested row by row in `tests/test_conflicts.py`, plus implicitly by the property tests.

---

## 6. Failure cases

| Failure | What the table looks like | Cleanup |
|---|---|---|
| Crash before step 7 | Exactly the old version. Unreferenced data, manifest, metadata files and a stale lease remain | Orphan cleanup after the lease expires |
| Crash after a successful claim, before step 9 | Exactly the new version. Lease and hint are stale | Lease expires; hint is never trusted |
| Ambiguous claim, writer then crashes | Old or new version, whichever the store applied. The table is consistent either way; the caller does not know if it was acknowledged, and it was not acknowledged | None needed |
| Lost race, validation passes | New snapshot on top of the winner | Files from earlier attempts' manifests become orphans |
| Lost race, validation fails | Unchanged. Caller gets `CommitConflict` | Orphans |
| Torn write of any file | Impossible on LocalStore (temp file + rename/link). SimStore never exposes partial objects | |
| Reader reads while a commit is in flight | Sees the version it loaded; new files are unreachable from it | |
| Clock jumps backwards | Snapshot timestamps stay monotonic (section 3.2). Lease ages are measured with the writer's own monotonic clock | |
| Store error on a non-claim op | Commit aborts, no version claimed | Orphans |

### 6.1 Garbage collection and the in-flight commit problem

Two jobs:

- **Expire snapshots** older than a retention window (keeping at least the last `k` and always the current one). This is a commit. Only after it succeeds are files deleted that are reachable from expired snapshots and from no retained snapshot, computed from the metadata of the version the expiry itself committed.
- **Remove orphans:** files under `data/` and `metadata/` that are reachable from no retained snapshot in the latest metadata.

The hard case is an orphan sweep racing a slow commit: the commit's new data files are unreachable from every snapshot until its claim succeeds, so they look exactly like orphans. Floe protects them three ways:

1. A file is a deletion candidate only if it is older than `orphan.min_age`.
2. Files whose name carries the commit id of a live lease (`inflight/<commit_id>.json`, younger than `lease_ttl`) are never deleted. The lease is written before any other file of the commit.
3. A writer refuses to claim a version (step 6) once its commit has run longer than `lease_ttl - safety_margin`, so a file it wrote can never become reachable after its lease has expired.

The limit, stated plainly: rule 3 assumes the gap between the fence check and the claim is shorter than `safety_margin`, and that writers and the GC agree on elapsed time within that margin. On one machine this holds. Across machines it would need bounded clock skew, which Floe does not test. Iceberg leaves this to an operator-chosen `older_than`; Floe adds the lease and fence so the property test can check it (ADR-006).

The sweep reads in a fixed order: list files, then list leases, then read the latest metadata. A writer deletes its lease only after its claim, so any file the sweep listed is covered either by a lease it saw or by a claim the later metadata read sees. If a concurrent expiry deletes files of snapshots the sweep's metadata still lists, the sweep re-reads a newer version. It also keeps the committed metadata of every version at or after the base version recorded in a live lease, because that writer will need those versions to validate.

Expiry can also remove the files of a writer's base snapshot while the writer is still working on it (the base has gone stale and a newer snapshot is current). The commit engine treats a missing base file as a lost race: it validates against the newer versions and rebases, and fails with `CommitConflict` if the operation no longer holds (for example a rollback whose target was expired). Readers still reading an expired snapshot may fail with `NotFound`; they never see other rows. `expire_snapshots(protect=[...])` keeps chosen snapshots, like a tag.

Old `log/vN.json` pointers are kept (about 150 bytes each). Metadata files older than the last `metadata.keep` versions are deleted; their pointers then dangle, which is fine because only the latest pointer is ever followed.

---

## 7. Library internals

### 7.1 Schema evolution by column id

Every column has an id from `last_column_id`, assigned once and never reused. Data files store the id in Parquet field metadata. Reads map file columns to the requested schema **by id only**:

- id in the file and in the schema: read it, cast if the type was widened, use the current name;
- id in the schema, not in the file (column added later): all nulls;
- id in the file, not in the schema (column dropped): ignored.

So: rename changes only metadata; reorder changes only metadata; drop then re-add with the same name creates a new id, and old files that held the old id return nulls for the new column. That last case is property 6.

Allowed type widening: `int -> long`, `float -> double`, `decimal(p, s) -> decimal(p', s)` with `p' > p`. Required to optional is allowed; optional to required is not. Adding a required column is not supported (no defaults). Column stats stay valid under widening because every widening preserves order.

### 7.2 Partitioning

Hidden partitioning in the Iceberg style [1]: the spec derives partition values from source column ids with a transform (`identity`, `day`, `month`, `bucket[N]`, `truncate[W]`). Writers compute partitions; users filter on the source column (`pickup_ts >= ...`) and the planner projects that predicate onto the partition transform. Partition evolution is a stretch goal.

### 7.3 Scan planning

A filter is a small expression tree (`and`, `or`, `not`, `=`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `is_null`, `not_null`), bound to column ids against the current schema. One evaluator answers "can a file with these bounds contain a matching row?" with three-valued logic, so `not` stays sound. Planning has three stages, each counted:

1. manifests: prune with `partition_bounds` from the manifest list;
2. files, partition: prune with each entry's partition values;
3. files, stats: prune with per-column min, max, null and NaN counts.

The result is a `ScanPlan`: the surviving files, the residual filter, and `{manifests_total, manifests_kept, files_total, files_after_partition, files_after_stats, reasons}`. The dashboard funnel is this object.

**Semantics.** Filters follow DuckDB, because DuckDB evaluates them: SQL three-valued logic, plus a total order on floats in which NaN equals NaN and sorts above every other value, and `-0.0 = 0.0`. With a total order, pushing `NOT` down to the leaves (`NOT (a < v)` becomes `a >= v`) is exact, so the planner judges each leaf on its own. Stats exclude NaN and count it separately, so any file with a NaN in a column is kept for every comparison on that column. NaN and NULL literals are rejected. Literals reach DuckDB as query parameters, never as SQL text.

**Projection onto partitions.** A leaf on a source column becomes a weaker leaf on each partition field derived from it. For the order-preserving transforms (`year`, `month`, `day`, `truncate`), strict bounds become inclusive (`ts < 10:00 on 2 March` becomes `day <= 2 March`); for `bucket`, only `=` and `IN` project; `!=` and `NOT IN` never project. `IS NULL` projects to every transform, since a transform maps NULL to NULL and only NULL.

**Execution:** Floe reads each planned file with PyArrow, projects it to the requested schema by id (7.1), and hands the Arrow stream to DuckDB, which applies the residual filter and runs the user's SQL. Floe never evaluates the residual itself, so pruning bugs cannot hide behind a second filter in Floe.

### 7.4 Row-level changes (copy-on-write)

- **delete(P):** plan files that may match `P`; read each; drop matching rows; write a replacement if any rows remain; commit removing the originals and adding the replacements. Files where nothing matched are left alone.
- **upsert(rows, key):** plan files whose key bounds may contain incoming keys (an `IN` list up to 1,000 distinct keys, a min/max range beyond that); rewrite them without the matching keys, using a DuckDB anti-join; commit those rewrites plus the incoming rows in one snapshot. Incoming keys must be unique and non-null; existing rows with a NULL key never match.
- **overwrite(P, rows):** delete(P) plus append, atomically.

Merge-on-read delete files are a stretch goal.

### 7.5 Compaction

Per partition, take live files smaller than `0.75 x target_file_bytes`, bin-pack them (first-fit decreasing) into bins near the target, rewrite each bin to one file, and commit a `replace` operation. It is an ordinary commit: it can lose races and retries like any writer. On conflict, bins whose inputs were removed concurrently are dropped and the rest are committed.

### 7.6 Deterministic simulation

Concurrency tests use the SimStore and a seeded `Scheduler`, in the style of FoundationDB's simulation testing [3]. Each logical writer runs on its own thread, but only one thread runs at a time: every store operation is a yield point where the scheduler, using its seeded RNG, picks which waiting thread continues and whether to inject a fault. The library code is unchanged and synchronous. A logical clock replaces wall time in simulation. Given a seed, the interleaving, the faults and therefore the outcome are identical on every run; failing seeds go into `docs/bugs-found.md` and become regression tests.

---

## 8. Test plan

### 8.1 Oracle

`tests/oracle.py` is a reference model written separately from the library: a list of snapshots, each a list of Python dicts keyed by column name. Operations are direct list manipulations (`append` extends, `delete` filters, `rename` renames dict keys, `drop` removes a key, `add` sets the new key to `None`, `widen` casts, `compact` is the identity, `rollback` copies a past state). It does not import `floe`. Rows are compared as order-independent multisets, so duplicates count; NaN is compared through a stand-in value.

Test predicates (`tests/predicates.py`) have two independent evaluators, Python over dicts for the oracle and PyArrow over tables for the library side, both with SQL three-valued logic.

Concurrent runs have a second oracle: `tests/workloads.py::check_history` replays the version log in order against a set of row ids and compares every snapshot to it.

**Mutation checks.** `tests/mutants.py` holds broken variants of Floe, each disabling one rule of this design. `make mutants` runs the suite under each and fails if one survives. Results are in `docs/bugs-found.md`.

### 8.2 Properties

| # | Property | How it is tested | Store |
|---|---|---|---|
| 1 | Atomicity | For each operation type, count the store ops `n` in a commit, then for every `k` in `1..n` run the commit with a crash at op `k`; assert a fresh reader sees exactly the old or new oracle state. Also with ambiguous claim results | Sim |
| 2 | Isolation | Pin a reader to snapshot `s`, record its rows; run concurrent commits, compaction and expiry of other snapshots, re-reading at every scheduler step; assert identical rows | Sim |
| 3 | No lost updates | N writers (2 to 16) each append tagged rows; assert every acknowledged commit's rows appear exactly once, no unacknowledged-and-absent ambiguity is counted as lost, and versions `1..V` form one parent chain | Sim, many seeds; Local, threads and processes |
| 4 | Model equivalence | Hypothesis `RuleBasedStateMachine`: rules for append, delete, upsert, overwrite, compact, schema ops, rollback, expire; invariant compares current table to the oracle | Sim and Local |
| 5 | Time travel | Same machine: invariant reads every retained snapshot by id and by timestamp and compares to oracle state `k` | Sim and Local |
| 6 | Schema evolution | Stateful test with schema rules interleaved with writes, including drop-then-re-add-same-name; every old file read under every later schema | Local |
| 7 | Compaction safety | Contents unchanged by compaction (stateful invariant); plus scheduler test racing compaction against deletes, asserting deleted rows never reappear | Sim |
| 8 | Pruning soundness | Hypothesis generates random filters over random tables; assert rows are equal with pruning on and off, and that pruning-off reads every file | Local |
| 9 | GC safety | Random interleavings of commits (some slow, some crashed), expiry and orphan sweeps; after each sweep assert every file reachable from every retained snapshot exists, and every in-flight commit that later succeeds finds its files | Sim |

Plus ordinary unit tests: store contracts run against both stores, the conflict matrix row by row, expression evaluator truth tables, partition transforms, stats truncation.

### 8.3 Results that the explorer reads

`make test` runs pytest with a small plugin that writes `results/test-report.json`: per property, pass or fail, Hypothesis example count, seeds run, duration, git commit and timestamp. The Evidence view renders only this file, `results/mutation-check.txt` and `results/bench-*.json`. A missing file is reported as missing.

---

## 9. Measurements

Each benchmark writes a JSON file under `results/` that includes the hardware (`Apple M4, 10 cores, 16 GB RAM, macOS 27.0.1, local APFS SSD`), Python and library versions, and the seed.

| Benchmark | Method |
|---|---|
| Commit throughput and retry rate at 1, 2, 4, 8, 16 writers | Separate processes appending 100-row batches to a LocalStore table (fsync on) for 8 s, back to back and with a 20 ms pause; per-writer counts recorded |
| Planning time at 1K, 10K, 100K files | Tables of that many real 10-row Parquet files, written 1,000 per commit, partitioned by day over 100 days; planning timed cold (fresh handle) and warm, with and without a one-day filter |
| Share of files skipped | Fixed set of selective queries on partitioned and unpartitioned copies of the same data |
| Append and query time against a plain folder of Parquet files | 200 appends of 1,000 rows to each side, interleaved, fsync on; DuckDB with one thread reads the folder with a glob, Floe through a fresh handle |
| Where a query spends its time | The same table and queries; open, plan, read and SQL timed apart |
| Query time before and after compaction | Table built from many small appends, timed with DuckDB, then compacted and timed again |
| Metadata size share | Bytes under `metadata/` and `log/` over bytes under `data/` |

Datasets are synthetic and seeded, behind one switch (`--dataset trips|payments|orders`): ride trips (partitioned by pickup day), card payments (by day, with a merchant bucket), e-commerce orders (by order month).

---

## 10. API and storage explorer

**API (FastAPI, `api/app.py`)**, thin: it calls the library and returns what it returns. Read-only views per dataset: `GET /api/datasets`, `/api/{name}/summary`, `/snapshots`, `/files?snapshot_id=`, `/diff?from_id=&to_id=` (files), `/row-diff?from_id=&to_id=` (rows and schema, `floe/rowdiff.py`), `/plan?filter=&snapshot_id=`, `/schemas`, plus `/api/results` (the test report and `bench-*.json` files) and `/api/meta`. Demo drivers: `POST /api/demo/reset?dataset=`, `/api/{name}/append`, `/delete`, `/upsert`, `/schema`, `/compact`, `/rollback`, `/expire`, `/gc`, `/lab/race` (two threads held at the claim until both are there, then released), `/lab/writers` (N real threads appending at once) and `/lab/crash` (a writer killed just before or just after its k-th write, through `FaultyStore`). A WebSocket (`/api/ws`) streams commit, conflict, retry and GC events from the library's listener hook. Tables live under `.demo/` (`FLOE_DEMO_DIR`). Snapshot ids are sent as strings, because they are 62-bit and JavaScript would round them. No table logic lives in the API.

**Storage explorer (React, Vite, TypeScript)**, one page. The commit timeline is always visible; opening an older commit makes every view read that snapshot. The views are rows and files, changes (a row-level diff with changed cells and schema changes matched by column id), writers, scan plan, schema, and evidence. The writers view draws a claim map: one row per writer, one column per version, a filled cell for the claim that won and a hollow one for each that lost. A column with two filled cells would be a broken commit protocol. A guided demo of about 75 seconds drives the real API. `make replay` records that run and builds a static copy of the page that plays the recorded responses back and says so.

---

## 11. Decisions to record as ADRs

1. ADR-001 Commit point is `put_if_absent` on a small numbered pointer object.
2. ADR-002 JSON manifests, with size and planning cost measured.
3. ADR-003 Column identity by id, stored as Parquet field ids.
4. ADR-004 Copy-on-write first, merge-on-read as a stretch goal.
5. ADR-005 Deterministic simulation with a token-passing thread scheduler.
6. ADR-006 Leases and a commit fence to make orphan cleanup safe against slow commits.
7. ADR-007 Serializable validation for row-level operations (conservative, stats-based).

## 12. Repository layout

```
floe/            library: store/, metadata.py, log.py, commit.py, conflicts.py, schema.py,
                 partition.py, stats.py, expr.py, plan.py, io.py, query.py, ops/, gc.py,
                 inspect.py, rowdiff.py, sim/
api/             FastAPI app
web/             React + Vite + TypeScript storage explorer, browser tests, recorded replay
tests/           unit, property, simulation tests; oracle.py
bench/           benchmark scripts
results/         machine-written results only
docs/            adr/, benchmarks.md, bugs-found.md, protocol-review.md, WALKTHROUGH.md, RESUME.md, media/
Makefile         make demo, make test, make bench
```

Python package: distribution `floe-table` (the PyPI name `floe` is taken), import name `floe`.

## References

1. Apache Iceberg Table Spec, version 2. https://iceberg.apache.org/spec/
2. M. Armbrust et al. "Delta Lake: High-Performance ACID Table Storage over Cloud Object Stores." PVLDB 13(12), 2020.
3. J. Zhou et al. "FoundationDB: A Distributed Unbundled Transactional Key Value Store." SIGMOD 2021 (section on simulation testing).
