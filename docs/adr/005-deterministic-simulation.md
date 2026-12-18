# ADR-005: Deterministic simulation with a token-passing thread scheduler

Status: accepted, 2026-12-18

## Context

Concurrency bugs in a commit protocol show up only under specific interleavings and faults. Tests that use real threads and real time find them by luck and cannot replay them.

## Decision

Concurrency tests run on `SimStore`, whose every operation calls a hook supplied by `floe.sim.Scheduler`. Each logical writer runs on its own thread, but the scheduler lets exactly one thread run at a time. At every store operation the running thread stops; the scheduler, using one seeded `random.Random`, picks the next thread to run, advances a logical clock, and decides whether to inject a fault (crash before or after the operation, ambiguous result on `put_if_absent`, transient error). Writers' own random choices (commit ids, snapshot ids, backoff) come from RNGs derived from the same seed.

The library code is unchanged: it is ordinary synchronous Python that does not know it is simulated.

## Consequences

- A run is a pure function of its seed. `tests/test_concurrency.py::test_same_seed_same_run` checks this by comparing full operation traces.
- Any failing seed is replayed with `FLOE_SEED=<seed> uv run pytest tests/test_concurrency.py -k replay -s`, which prints the trace and the version log.
- Interleavings are only explored at store-operation granularity. Races inside one process's memory (for example in the metadata cache) are not explored. They are covered instead by real-thread and multi-process tests on `LocalStore`, which are not deterministic.
- This follows the simulation testing approach described for FoundationDB (Zhou et al., SIGMOD 2021), at a much smaller scale.
