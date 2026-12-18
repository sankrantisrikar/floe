# ADR-006: Leases and a commit fence make orphan removal safe against slow commits

Status: accepted, 2026-12-18

## Context

A commit writes data files, manifests and metadata before it claims a version. Until the claim lands, those files are reachable from no snapshot, so they look exactly like the leftovers of a crashed commit. An orphan sweep that deletes them would leave the commit, once it claims, pointing at missing files. Iceberg leaves this to an operator-chosen `older_than` age (default three days); a sweep with a short age can corrupt a table that has a slow writer.

## Decision

Three rules, all in the library and all tested (property 9):

1. **Lease.** The first thing a commit writes is `inflight/<commit_id>.json` with its start time, TTL (`commit.lease.ttl-ms`, default 10 minutes) and base version. Every file the commit writes has its commit id in its name. The sweep never deletes a file whose commit id has a live lease.
2. **Fence.** Before claiming, a writer checks how long its commit has run on its own monotonic clock. Past `ttl - margin` (`commit.lease.margin-ms`, default 30 seconds) it gives up with `CommitFenced` instead of claiming. So a file can never become reachable after its lease stopped protecting it.
3. **Order of reads in the sweep.** List files, then list leases, then read the latest metadata. A writer deletes its lease only after its claim succeeded, so a listed file is covered either by a lease that was still there or by a claim the later metadata read sees.

The sweep also keeps the committed metadata of every version at or after the base of a live lease, because that writer needs those versions to validate its rebase. A minimum file age (`gc.orphan.min-age-ms`, default 1 hour) applies on top.

## Alternatives

- Age only (Iceberg's approach). Simple, but safety then depends on an operator guess about the slowest writer.
- A lock held by the sweeper. Needs a coordination service, which the brief rules out.

## Consequences

- The fence assumes the time between the fence check and the claim is shorter than the margin, and that writers and the sweeper agree on elapsed time within the margin. On one machine this holds. Across machines it needs bounded clock skew, which Floe does not test.
- Tests run the sweep with no minimum age, so the leases and the fence are the only protection being exercised. Three mutants (`gc-ignores-leases`, `commit-fence-disabled`, `expire-deletes-shared-files`) show the tests fail when a rule is removed.
- A commit that stalls past its lease fails and its files are collected. That is the intended trade: a slow writer loses its commit, the table never loses data.
