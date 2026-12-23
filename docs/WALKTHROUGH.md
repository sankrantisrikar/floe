# A 15-minute tour of Floe

This is the order I would walk a senior data-infrastructure engineer through the project, with the questions I would expect and honest answers. Times are rough.

## 0. Before you start (1 minute)

```
make demo        # builds the page and serves http://127.0.0.1:8000
```

Press **Start guided demo**, and let it run while you read section 1. Everything on the page comes from the API, which calls the library on tables under `.demo/`.

## 1. The one idea: a commit is a `put_if_absent` (3 minutes)

Open `floe/store/base.py`. The store has six operations; `put_if_absent` is the only atomic one. Every other guarantee is built on it.

Open `floe/commit.py`, function `run_commit`. A commit:

1. writes a lease, `inflight/<commit id>.json`, naming the version it builds on;
2. writes new data files (Parquet, every file name contains the commit id);
3. writes manifests, a manifest list and a metadata file, all new immutable objects;
4. checks its lease has not expired (the fence);
5. claims the next version with `put_if_absent(log/v<N+1>.json)`.

Step 5 is the commit point (ADR-001). Before it, nothing a reader can find has changed. After it, the new version is complete, because everything it points to was written first. A crash anywhere leaves the old version or the new one, never a mix. The **Kill a writer mid-commit** button under **Writers** does this on a real table and lists the files the dead writer left behind.

If the claim fails, another writer took version N+1. `_rebase` reads the versions committed since this writer's base, asks `floe/conflicts.py` whether they conflict with what it is doing, and if not, rebuilds its metadata on the new base and tries N+2. Data files are not rewritten.

## 2. Conflicts (2 minutes)

`floe/conflicts.py` is the conflict matrix (DESIGN.md section 5). Two appends never conflict. A delete conflicts with a concurrent commit only if that commit added rows the delete's filter could match (judged from file stats, so it is conservative) or removed a file the delete is rewriting (ADR-007). Compaction conflicts only on the bins whose input files were removed concurrently; it drops those bins and commits the rest. A schema change conflicts with appends only if the appended files lack a column the new schema requires.

Under **Writers**, press **Race two updates to one row**. Both threads are held just before their claim until the other arrives, so both have built on the same version; the store then picks a winner. The loser's update came from a row that no longer exists, so it is refused, and the diff shows one changed cell. Then press **Run writers**: appends do not conflict, so losers rebase and land on a later version. In the claim map every version has exactly one filled cell. No acknowledged commit is lost; the tests check that on every seed.

## 3. Reading: snapshots and pruning (3 minutes)

A version points at a metadata file; the metadata lists snapshots; a snapshot points at a manifest list; manifests list data files with partition values and per-column min, max, null and NaN counts. A reader loads one version and reads only what it references, so it never sees a half-written commit, and it keeps reading the same snapshot however many commits land meanwhile.

Open an older commit in the timeline: every view now reads that snapshot. Time travel costs nothing, because old files are never modified.

`floe/plan.py` plans a scan in three stages: manifest partition bounds, file partition values, file column stats. Each skip records its reason. Filters on a source column are projected onto partition transforms (`ts < '2026-03-02'` becomes `day(ts) <= 2026-03-02`, inclusive, because the day holds earlier rows). DuckDB then applies the filter to the surviving files. Try the example filters under **Scan plan**.

## 4. Schema evolution by column id (1 minute)

Columns are identified by id, stored as Parquet field ids (ADR-003). Rename is metadata only. Drop then add a column with the same name: the new column gets a new id, so old files have no data for it and it reads as null. The guided demo does this; **Changes** then lists the old column as dropped and the new one, with its new id, as added.

## 5. Garbage collection without losing data (2 minutes)

Expiry is a commit that removes snapshots from metadata; after it lands, files reachable only from expired snapshots are deleted. Orphan removal deletes files no version references. The danger is a slow writer whose files are not referenced yet. Floe handles it with leases plus a fence (ADR-006): the sweep spares any file whose commit id has a live lease, and a writer whose lease has expired refuses to claim. The sweep reads the file list first, then leases, then metadata, so a commit that lands during the sweep is seen.

## 6. How it is tested (3 minutes)

- `tests/oracle.py` is a separate, deliberately simple model: a list of row multisets per snapshot.
- `tests/test_model.py` is a Hypothesis state machine that drives Floe and the oracle with the same operations, crashes included, and compares every snapshot.
- `floe/sim/scheduler.py` runs threads one at a time in an order chosen by a seeded RNG, on the in-memory store with injected crashes, transient errors, ambiguous results and delays. Any failure prints its seed and replays exactly.
- `tests/mutants.py` holds 15 deliberately broken versions of Floe, each removing one safety rule. `make mutants` runs the suite against each; all 15 are caught (`results/mutation-check.txt`).
- `docs/bugs-found.md` lists six library bugs (four found by the tests, with seeds, and two by reviewing the design against the code), the bugs of the demo itself, and one weakness found by the benchmarks.

The **Evidence** view shows the last committed test run, read from `results/test-report.json`.

## Five questions a senior engineer will ask

**1. "Would this work on S3?"**
Not tested, so I do not claim it. S3 has conditional writes (`If-None-Match: *` on PUT) since 2024, which is the `put_if_absent` Floe needs, and listing is strongly consistent. What changes on a real object store: the ambiguous-result case becomes common (a timeout after the write landed), which Floe resolves by reading back the claimed pointer and checking its commit id; latency per operation goes from microseconds to tens of milliseconds, so commit throughput under contention would drop a lot; and lease expiry relies on clock agreement between writers and the sweeper, which a real deployment would need to bound. All of those are exercised only against the simulated store.

**2. "Why not just use Iceberg or Delta?"**
For real work, you should. Floe exists to show the mechanisms end to end in code small enough to read in an afternoon, with tests that check the hard properties directly. It borrows Iceberg's metadata tree and Delta's numbered log with a conditional put as the commit point (references in DESIGN.md). It is not compatible with either.

**3. "How do you know the concurrency tests would catch a real bug?"**
Two ways. They did catch real ones (docs/bugs-found.md: bugs 2 and 3 are race conditions, bug 4 only appeared at 3,000 seeds), each with a replayable seed. And the mutation check removes one safety rule at a time and confirms the suite fails each time. That shows the tests are sensitive to the rules I thought of; it cannot show there is no rule I missed.

**4. "Where does it fall over?"**
Contention: every writer retries against one version counter, and a rebase re-reads the metadata of each version it missed, so throughput stops scaling past a few writers (see docs/benchmarks.md). Metadata: manifests are JSON (ADR-002), so planning time grows with file count; docs/benchmarks.md shows the measured curve. Row-level operations are copy-on-write only, so a delete of one row rewrites a whole file. Single machine only.

**5. "What would you do next?"**
Merge-on-read delete files so small deletes stop rewriting files; a binary manifest format and manifest merging to keep planning flat at large file counts; partition evolution; and a run against a real object store with conditional writes to measure the ambiguous-result path for real.
