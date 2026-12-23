# Protocol review, 23 December 2026

DESIGN.md read claim by claim against the code, before extending the dashboard. Each suspected problem was reproduced first, then fixed with a test that fails without the fix. Details and causes are in [bugs-found.md](bugs-found.md).

| Area | What the design says | What the code did | Outcome |
|---|---|---|---|
| Commit point | One `put_if_absent` on the next version pointer; everything it references is written first | The same (`commit.run_commit`, `commit.claim`) | Holds. Every version in a contended run has one winner (`tests/test_api.py::test_writer_trace_has_one_winner_per_version`) |
| Concurrent writers, same row | The later commit is refused, never merged | The same. The loser fails on the overlap of removed files | Holds. Now shown by a race of two real threads (`test_race_on_one_row_keeps_exactly_one_update`) |
| Validation after a lost race | The loser checks every version it missed | If a sweep had already deleted a missed version's metadata, a raw `NotFound` escaped | Fixed: `CommitConflict` (bug 5) |
| Rollback against expiry | The matrix said this always conflicts | The code rebases if the target snapshot survived, and conflicts if it was expired | The code is right, because expiry changes no rows. Design corrected, missing test added |
| Snapshot visibility | A reader sees one version and only immutable files | The same in the library | Holds in the library. The dashboard could not open any older snapshot, because browsers rounded its id. Fixed |
| Schema evolution | Columns are matched by id, ids are never reused | The same (`io.project`, `ops/schema.py`) | Holds. The new row diff also compares by id |
| Durability on local disk | A committed version survives a crash | The parents of new partition directories were not synced | Fixed (bug 6). A limit remains on macOS, below |
| Manifest merging | Small manifests are merged on commit | Not implemented | Design corrected; listed under Known limits |

## Still open

- **macOS and power loss.** `os.fsync` on macOS hands data to the drive but does not make the drive empty its cache; that needs `F_FULLFSYNC`, which Floe does not call. The crash tests kill the writer, not the power. The fsync timings in the benchmarks have the same limit.
- **Temporary files.** A `LocalStore` writer killed between writing `.tmp-*` and renaming it leaves that file behind. Listings hide such files, so readers never see them, but the orphan sweep does not either, and they are never removed.
- **Writer starvation** under back-to-back commits, measured in [benchmarks.md](benchmarks.md).
