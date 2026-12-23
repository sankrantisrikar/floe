# Resume bullets

Every number is measured and comes from the file named after it. The machine is an Apple M4 laptop with 16 GB of memory.

- Built a transactional table format over Parquet in Python (about 5,500 lines): atomic commits through one conditional write, optimistic concurrency with a conflict matrix, time travel, schema changes by column id, compaction and garbage collection, with a React explorer that shows two real writers racing for one row.
- Tested nine safety properties with an independent model and a seeded simulator that injects crashes, delays and ambiguous writes: 15,269 tests pass (`results/test-report.json`), the suite caught all 15 deliberately broken versions (`results/mutation-check.txt`), and it found four real concurrency and data bugs. Compaction cut a query over 3,457 small files from 575 ms to 56 ms (`results/bench-compaction-payments.json`).

Built with substantial help from Claude Code. Use a bullet only if you can explain the mechanism behind it without notes; [interview.md](interview.md) lists where to start.
