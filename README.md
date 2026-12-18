# Floe

**Atomic tables on plain files.**

Floe is a small table format written from first principles: a metadata layer that turns a folder of immutable Parquet files into a table with atomic commits, snapshot isolation, time travel, schema evolution by column id, copy-on-write deletes and upserts, compaction and garbage collection. It borrows its ideas from the Apache Iceberg table spec and the Delta Lake paper (Armbrust et al., VLDB 2020). It is not compatible with either and does not try to be.

It is a learning and portfolio project, built to show the mechanisms end to end and to test the hard properties directly. It runs on one machine, against the local filesystem or an in-memory simulated store. It has not been run against a real object store.

![The Floe dashboard: snapshot history as an ice core, file layout per partition, scan planning funnel, concurrency lab, schema history and safety properties](docs/screenshot.png)

## Run it

```
make demo
```

That installs the Python and web dependencies (needs [uv](https://docs.astral.sh/uv/) and Node 20 or later), builds the dashboard and serves it on http://127.0.0.1:8000. Press **Load demo data**, then **Play 90-second demo**. No accounts, keys or network services are involved.

Other targets: `make test` (full suite, writes `results/test-report.json`), `make deep` (long soak), `make mutants`, `make bench`, `make lint`.

```python
from floe import LocalStore, Table

t = Table.create(LocalStore("/tmp/rides"), schema, partition_by=[("pickup_ts", "day")])
t.append(arrow_table)
t.delete("fare < 0")
t.upsert(changes, key="trip_id")
t.rename_column("fare", "fare_usd")
t.scan(filter="pickup_ts >= '2026-03-05' and zone = 'Airport'").plan().summary()
t.query("SELECT zone, avg(fare_usd) FROM t GROUP BY zone", snapshot_id=old_id)
t.compact(); t.expire_snapshots(retain_last=10); t.remove_orphans()
```

## How it works, briefly

A commit writes new data files, manifests and a metadata file, then claims the next version number with a single `put_if_absent` on `log/v<N>.json`. That claim is the commit point: before it nothing visible has changed, after it everything the version references already exists. A writer that loses the claim checks the commits it missed against a conflict matrix and, if they do not conflict, retries on top of them. Readers load one version and see exactly that snapshot. Garbage collection is made safe against slow writers with leases and a commit fence. Details are in [DESIGN.md](DESIGN.md) and the ADRs in [docs/adr/](docs/adr/); a 15-minute tour is in [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md).

| Part | Where | Size |
|---|---|---|
| Library | `floe/` | 5,367 lines of Python |
| Tests, oracle, simulation workloads | `tests/` | 4,418 lines |
| API (read-only views and demo drivers, no table logic) | `api/app.py` | 584 lines |
| Dashboard (React, Vite, TypeScript) | `web/src/` | 1,178 lines |

## What was tested, and how

Nine properties are checked against a separate, deliberately simple oracle (`tests/oracle.py`) using Hypothesis stateful tests, and against concurrent workloads run on a deterministic scheduler over a simulated store that injects crashes, transient errors, ambiguous results and delays. A failing concurrent run prints its seed and replays exactly.

**Tests** (`results/test-report.json`, 2026-12-18T19:15:27+00:00, commit ac1c27c, Hypothesis profile `deep`, 3000 seeds per simulation workload): 15249 passed, 0 failed.

| # | Property | Tests | Passed | Generated cases / checked states |
|---|---|---|---|---|
| 1 | Atomicity | 49 | 49 | 4,658 |
| 2 | Isolation | 3004 | 3004 | 73,760 |
| 3 | No lost updates | 6040 | 6040 | 0 |
| 4 | Model equivalence | 3001 | 3001 | 37,053 |
| 5 | Time travel | 3003 | 3003 | 3,484 |
| 6 | Schema evolution | 16 | 16 | 796,019 |
| 7 | Compaction safety | 6012 | 6012 | 30,460 |
| 8 | Pruning soundness | 4 | 4 | 4,951 |
| 9 | Garbage collection safety | 3011 | 3011 | 12,913 |

A test can count toward several properties. In the seeded simulation tests each test is one seed (3,000 per workload in this run), so their last column counts only Hypothesis examples and is 0 for property 3, which is tested by simulation alone. Commits after ac1c27c change only the demo API, the dashboard and the docs; the API's tests (`tests/test_api.py`) run in the default `make test`.

To check that the tests can fail, `tests/mutants.py` holds 15 deliberately broken versions of Floe, each removing one safety rule (for example, publishing the version pointer before its metadata, or letting orphan cleanup ignore in-flight commits). The suite catches all 15 (`results/mutation-check.txt`). The tests also found four real library bugs, three of them in concurrent or fault-injected runs; each is written up with its seed, cause and fix in [docs/bugs-found.md](docs/bugs-found.md).

This is evidence, not proof. The properties hold for the operations, schedules and faults the tests generate; there is no formal verification.

## Results

Every number below is copied from the file named with it, by `scripts/results_table.py`. All were measured on one machine:

Hardware: Apple M4, 10 cores, 16 GB RAM, macOS 27.0.1, local SSD, APFS

**Commit throughput** (`results/bench-commits.json`, `results/bench-commits-paced-20ms.json`)

| Writers | Back to back: commits/s | attempts per commit | busiest writer's share | 20 ms pause: commits/s | attempts per commit | busiest writer's share | gave up |
|---|---|---|---|---|---|---|---|
| 1 | 215.38 | 1 | 100.0% | 25.38 | 1 | 100.0% | 0 / 0 |
| 2 | 209.38 | 1.016 | 99.9% | 56.0 | 1.1 | 50.4% | 0 / 0 |
| 4 | 198.5 | 1.052 | 99.8% | 69.38 | 1.308 | 42.7% | 0 / 0 |
| 8 | 179.0 | 1.133 | 99.4% | 74.5 | 1.629 | 39.8% | 0 / 0 |
| 16 | 146.88 | 1.296 | 98.6% | 75.12 | 1.91 | 39.8% | 0 / 4 |

The back-to-back case is the worst case: each writer process commits in a tight loop. Throughput falls from 215 to 147 commits per second as writers go from 1 to 16, and the protocol is not fair: one writer lands about 99% of the commits while the others spend most of the run backing off and rebasing. A writer that has just won already holds the newest metadata, so it builds its next commit before a loser can re-read and validate what it missed. With a 20 ms pause between commits, two writers share the table evenly, but at 4 or more the split is still uneven, and at 16 writers 4 commits gave up after 50 attempts. No acknowledged commit was lost in any run (each run checks the final row count). Fixing fairness would need something beyond optimistic retries, such as a commit queue or leases on the version counter; it is not done.

**Scan planning time** (`results/bench-planning.json`, median of 5 runs)

| Data files | Manifests | No filter, cold | No filter, warm | One day of 100, cold | One day, warm | Files kept (one day) |
|---|---|---|---|---|---|---|
| 1,000 | 1 | 4.13 ms | 0.27 ms | 5.62 ms | 1.86 ms | 10 |
| 10,000 | 10 | 56.2 ms | 2.98 ms | 73.85 ms | 18.72 ms | 100 |
| 100,000 | 100 | 1032.79 ms | 30.81 ms | 1466.73 ms | 193.49 ms | 1,000 |

Planning reads only metadata. The tables have 10-row files written 1,000 per commit, partitioned by day over 100 days; each commit's manifest spans all 100 days, so for this layout manifest-level pruning keeps every manifest and the day filter is decided file by file, which makes it slower than no filter. Manifests are JSON (ADR-002), and the cold numbers are dominated by reading and parsing them.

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

The generator emits rows in time order, so even unpartitioned files are clustered by time and id, and min/max statistics skip most files for those filters without any partitioning. Partitioning matters most for columns unrelated to arrival order: the merchant bucket takes `merchant_id = 42` from 0% to 87.8% of files skipped. Filters on uniformly spread columns (`customer_id = 777`) skip nothing in either layout. The partitioned tables also have more, smaller files, which is part of why they skip a larger share.

**Compaction and metadata size** (`results/bench-compaction-<dataset>.json`, 100,000 rows in 400 appends)

| Dataset | Files before / after | Query before | Query after | Speed-up | Metadata / data, before compaction | after expiry and GC |
|---|---|---|---|---|---|---|
| trips | 423 / 24 | 83.87 ms | 13.53 ms | 6.2x | 1525.0% | 158.9% |
| payments | 3,457 / 280 | 542.3 ms | 52.9 ms | 10.25x | 494.3% | 149.9% |
| orders | 434 / 35 | 81.19 ms | 15.64 ms | 5.19x | 1962.8% | 185.9% |

The small-file tables are 400 appends of 250 rows. Compaction bin-packs them per partition and commits like any other writer; query results match before and after (floats up to summation order). Metadata is large relative to data here because the data is small (about 2.3 MB of Parquet for 100,000 rows) and every metadata file lists all retained snapshots, so each new metadata file is larger than the last until snapshots are expired. After expiry and orphan cleanup, most of what remains is the 20 most recent metadata files that GC keeps on purpose (`gc.metadata.keep`).

## Known limits

- **Single machine only.** Storage is the local filesystem or the in-memory simulated store. No real object store (S3, GCS, Azure) has been tested. The design needs only conditional put and consistent listing, but latency, ambiguous results and clock skew on a real store are untested.
- **Writer fairness.** Under sustained concurrent writes one writer can starve the others (see Results). Correctness holds; throughput and latency per writer do not.
- **Planning at scale.** Manifests are JSON and are read in full; cold planning over 100,000 files takes about a second on the machine above. There is no manifest merging or binary manifest format.
- **Metadata growth.** The metadata file grows with the number of retained snapshots; regular expiry is required.
- **Copy-on-write only.** A delete or upsert rewrites every file that may contain a matching row. Merge-on-read delete files (a stretch goal) are not built.
- **No partition evolution.** The partition spec is fixed at creation (a stretch goal, not built).
- **Leases depend on clocks.** Orphan cleanup trusts lease expiry times written by other processes; on one machine they share a clock, across machines this would need a bound on skew.
- **Lab numbers are not benchmarks.** The dashboard's concurrency lab uses threads in one process for illustration; the benchmark uses separate processes.
- **Not production software.** No authentication, no multi-table transactions, no catalog. The API binds to 127.0.0.1 and is meant for the demo only.

## Repository

```
floe/        library: store/, commit.py, conflicts.py, metadata.py, schema.py, partition.py,
             expr.py, plan.py, query.py, gc.py, ops/, sim/, inspect.py, datasets.py
api/         FastAPI app: read-only views and demo drivers
web/         React + Vite + TypeScript dashboard
tests/       oracle, property tests, simulation workloads, mutants
bench/       benchmarks; each writes results/bench-*.json with the hardware it ran on
results/     machine-written results only
docs/        adr/, bugs-found.md, WALKTHROUGH.md, RESUME.md
```

## References

1. Apache Iceberg Table Spec, version 2. https://iceberg.apache.org/spec/
2. M. Armbrust et al. "Delta Lake: High-Performance ACID Table Storage over Cloud Object Stores." PVLDB 13(12), 2020.
3. J. Zhou et al. "FoundationDB: A Distributed Unbundled Transactional Key Value Store." SIGMOD 2021, for the deterministic simulation approach.
