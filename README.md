# Floe

**A folder of Parquet files that behaves like a database table: atomic commits, safe concurrent writers, time travel and schema changes, tested by breaking it on purpose.**

Floe is a small transactional table format written from first principles in Python, with a storage explorer to watch it work.

![Two writers update the same row at the same moment. One claims the next version, the other is refused, and the diff shows the one cell that changed.](docs/media/demo.gif)

This is an excerpt from a recording of the real explorer. [Watch the full 77-second tour (MP4)](docs/media/demo.mp4), [click through a recorded run](https://sankrantisrikar.github.io/floe/) (a replay of saved answers, with nothing running behind it), or run the real thing with `make demo`.

![The storage explorer: commit timeline on the left, and a claim map of six writers competing for versions, one winner per version](docs/media/explorer-light.png)

## The problem

Parquet files are immutable and have no idea they belong together. If two jobs write to the same folder, a reader can see half of one job's files. Deleting a row means replacing a file while someone may be reading it. Renaming a column breaks every older file. Table formats such as Apache Iceberg and Delta Lake solve this with a metadata layer over the files.

Floe builds that layer from scratch, small enough to read in an afternoon, to show how each guarantee works and to test it directly. It borrows its ideas from the Iceberg spec and the Delta Lake paper. It is not compatible with either.

## How it works

```mermaid
flowchart LR
  W1[writer A] -->|"1. write new files"| D[("data/*.parquet")]
  W2[writer B] -->|"1. write new files"| D
  W1 -->|"2. claim v8"| L{{"log/v8.json<br/>put_if_absent"}}
  W2 -->|"2. claim v8"| L
  L -->|won| V["v8 is the table"]
  L -->|lost| C{"does it conflict<br/>with v8?"}
  C -->|"no: rebase"| N["claim v9"]
  C -->|yes| X["refused:<br/>CommitConflict"]
  V --> M["metadata"] --> S["snapshots"] --> MF["manifests:<br/>partitions, min/max"] --> D
  R[reader] -->|"reads one version"| V
```

A commit writes its data and metadata first, where nobody can see them. Then it claims the next version number with a single `put_if_absent` on `log/v<N>.json`. Before that claim nothing has changed; after it, everything the version points to already exists. A crash at any point leaves the old version or the new one.

A writer that loses the claim checks what it missed against a [conflict matrix](DESIGN.md#5-conflict-matrix). Two appends do not conflict, so the loser rebases and tries the next number. Two updates to the same row do, so the loser is refused. Readers load one version and see exactly that snapshot, whatever lands meanwhile.

[DESIGN.md](DESIGN.md) has the full protocol, [docs/adr/](docs/adr/) the seven main decisions, and [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md) a 15-minute tour with the questions a senior engineer would ask.

## Quickstart

You need [uv](https://docs.astral.sh/uv/) and Node 20 or later. No accounts, keys or cloud services.

```
make demo
```

This builds the explorer and serves it on http://127.0.0.1:8000. Press **Start guided demo**. The data is synthetic and seeded; the writers, races and files under `.demo/` are real.

As a library:

```python
from floe import LocalStore, Table
from floe.rowdiff import row_diff

t = Table.create(LocalStore("/tmp/rides"), schema, partition_by=[("pickup_ts", "day")])
t.append(arrow_table)
t.upsert(changes, key="trip_id")
t.delete("fare < 0")
t.rename_column("fare", "fare_usd")

t.scan(filter="pickup_ts >= '2026-03-05' and zone = 'Airport'").plan().summary()
t.query("SELECT zone, avg(fare_usd) FROM t GROUP BY zone")
t.query("SELECT count(*) FROM t", snapshot_id=older)      # time travel
row_diff(t, older, newer, key=["trip_id"])                # rows and cells that changed

t.compact(); t.expire_snapshots(retain_last=10); t.remove_orphans()
```

## Results

<!-- results:summary -->
| What | Baseline | Floe |
|---|---|---|
| Append 1,000 rows | plain Parquet folder: 0.59 ms | 2.26 ms |
| Aggregate all 200,000 rows | plain Parquet folder: 18.4 ms | 50.73 ms |
| Read 500 rows by id range | plain Parquet folder: 14.62 ms | 21.44 ms |
| Files skipped for `merchant_id = 42` | no partitioning: 0.0% | bucketed by merchant: 87.8% |
| Query over 3,457 small files | before compaction: 574.52 ms | after, 280 files: 55.56 ms |
| Commits per second, back to back | 1 writer: 198.12 | 16 writers: 117.88 |
| Planning over 100,000 files, metadata not cached | - | 725.91 ms |

Tests: 15,269 passed and 0 failed at commit 07c6a0d (`make deep`: Hypothesis profile `deep`, 3,000 seeds per simulation workload). The suite caught 15 of 15 versions of the library broken on purpose.

Machine: Apple M4, 10 cores, 16 GB RAM, macOS 27.0.1, local SSD, APFS.
<!-- /results -->

The guarantees are not free: a plain folder was faster in all three measurements, and [docs/benchmarks.md](docs/benchmarks.md) explains where the time goes. That page has every table, the method, the environment and the limits of each measurement. All tables are generated from the files in `results/` by `make tables`, and CI fails if they drift.

### What the tests check

Nine properties (atomicity, isolation, no lost updates, model equivalence, time travel, schema evolution, compaction safety, pruning soundness, garbage collection safety) are checked in two ways:

- **Against an oracle.** Hypothesis drives Floe and a deliberately simple in-memory model with the same random operations and compares every snapshot.
- **Under a simulated scheduler.** Concurrent writers run on an in-memory store that injects crashes, transient errors, ambiguous results and delays from a seed. A failure prints its seed and replays exactly.

To show that the suite can fail, `make mutants` removes one safety rule at a time and requires the tests to notice. [docs/bugs-found.md](docs/bugs-found.md) lists the real bugs found so far, with causes and fixes, including one that had made time travel unusable in the dashboard. This is evidence, not proof: nothing here is formally verified.

## Design trade-offs

| Choice | Gains | Costs |
|---|---|---|
| One version counter, claimed optimistically ([ADR-001](docs/adr/001-commit-point.md)) | One atomic operation carries every guarantee | Writers contend for one number; under constant load one can starve the others |
| JSON manifests ([ADR-002](docs/adr/002-json-manifests.md)) | Readable with any tool | Slow to parse at 100,000 files; metadata outgrows small tables |
| Column ids, not names ([ADR-003](docs/adr/003-column-ids.md)) | Renames and drops never touch data | Files need Floe's metadata to be read correctly |
| Copy-on-write ([ADR-004](docs/adr/004-copy-on-write-first.md)) | Reads stay simple | Changing one row rewrites its whole file |
| Leases protect files in flight ([ADR-006](docs/adr/006-leases-and-commit-fence.md)) | Cleanup can run beside writers | Relies on clocks that agree |

## Known limits

- **Single machine.** Storage is a local disk or the simulated store. No object store (S3, GCS, Azure) has been tested, and nothing here is a claim about distributed use.
- **Writer fairness.** Committing back to back, one writer takes nearly every version. No acknowledged commit is lost, but others wait and may give up.
- **Power loss on macOS.** `fsync` there does not make the drive empty its own cache. The crash tests kill the writer, not the power.
- **Metadata growth.** Every metadata file lists all kept snapshots, and manifests are never merged. Regular expiry and compaction are required.
- **Leftover temporary files.** A writer killed between writing a temporary file and renaming it leaves it behind for good. Readers never see it.
- **Not built:** merge-on-read deletes, partition evolution, multi-table transactions, a catalog, authentication. The demo API binds to 127.0.0.1 and is only for the demo.

## Running the tests

| Command | What it runs |
|---|---|
| `make test` | The full Python suite, a few minutes |
| `make deep` | The same with 3,000 seeds per simulation and 1,000 examples per property |
| `make mutants` | The suite against each deliberately broken version |
| `make e2e` | Browser tests of the explorer and of the static replay |
| `make bench` | Every benchmark; writes `results/bench-*.json` |
| `make lint` | Ruff check and format |

`make record` re-creates everything recorded from real runs: the static replay of the explorer (labelled as a recording), and the video and screenshots on this page.

## Repository

```
floe/      the library: commit.py, conflicts.py, plan.py, gc.py, rowdiff.py, ops/, store/, sim/
api/       FastAPI demo server: views and demo drivers, no table logic
web/       the storage explorer (React, TypeScript), its browser tests and the recorded replay
tests/     oracle, property tests, simulated concurrency, mutants
bench/     benchmarks
results/   machine-written results only
docs/      design decisions, benchmarks, protocol review, bugs found, walkthrough
```

## Licence and attribution

MIT, see [LICENSE](LICENSE). All data is synthetic and generated by `floe/datasets.py`. The interface font is Schibsted Grotesk, under the SIL Open Font License ([copy](web/licenses/schibsted-grotesk-OFL.txt)).

**AI assistance.** This project was built with substantial help from Claude Code, Anthropic's coding agent, which wrote much of the code, tests and documentation under Srikar Sankranti's direction. Results in this repository come from running the commands above, not from the model.

References: [Apache Iceberg table spec](https://iceberg.apache.org/spec/); Armbrust et al., "Delta Lake: High-Performance ACID Table Storage over Cloud Object Stores", PVLDB 13(12), 2020; Zhou et al., "FoundationDB: A Distributed Unbundled Transactional Key Value Store", SIGMOD 2021, for deterministic simulation testing.
