"""Workloads and a history checker for concurrency tests.

Every row belongs to a batch: ``trip_id = batch * 1000 + i``. Writers append
whole batches, deleters delete whole batches, compactors merge files, and
rollbackers restore an older snapshot. Each commit records what it did in its
``detail``, so the checker can replay the version log against a plain model
(a set of row ids per snapshot) and compare every snapshot to it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

import pyarrow as pa
import pyarrow.compute as pc

from floe import AmbiguousError, CommitConflict, CommitFenced, Crash, NothingToCommit, Table
from floe.env import Env
from floe.errors import TransientError
from floe.io import read_data_file, write_data_files
from floe.log import latest_version, load_version, read_pointer
from floe.ops import RewriteFilesOp
from floe.table import Scan

from conftest import trips

ROWS_PER_BATCH = 6


def batch_rows(batch: int) -> set[int]:
    return {batch * 1000 + i for i in range(ROWS_PER_BATCH)}


def batch_table(batch: int) -> pa.Table:
    return trips(batch * 1000, ROWS_PER_BATCH)


def files_of(env: Env, meta) -> list:
    snap = meta.current_snapshot()
    return Scan(env, meta, snap, meta.schema).plan_files() if snap else []


def delete_batch_op(batch: int) -> RewriteFilesOp:
    """Copy-on-write delete of one batch, written against the RewriteFiles primitive."""
    lo, hi = batch * 1000, batch * 1000 + 999

    def may_match(f) -> bool:
        st = f.stats.get(1)  # trip_id
        if st is None or st.min is None:
            return True
        return not (st.max < lo or st.min > hi)

    def plan(ctx, base):
        removed, added = [], []
        for f in files_of(ctx.env, base):
            if not may_match(f):
                continue
            t = read_data_file(ctx.env, f.path, base.schema)
            ids = t.column("trip_id")
            hit = pc.and_(pc.greater_equal(ids, lo), pc.less_equal(ids, hi))
            keep = t.filter(pc.invert(hit))
            if keep.num_rows == t.num_rows:
                continue
            removed.append(f)
            if keep.num_rows:
                added += write_data_files(ctx, base.schema, base.partition_spec, keep)
        return removed, added

    return RewriteFilesOp("delete", plan, may_match=may_match, detail={"batch": batch})


def delete_where_op(pred, detail: dict | None = None) -> RewriteFilesOp:
    """Copy-on-write delete of every row where a test predicate is TRUE.

    Rows are selected by DuckDB through Floe's expression binding. Conservative
    conflict check (no stats pruning): milestone 5 adds ``Table.delete``.
    """
    from floe.expr import bind
    from floe.query import filter_rows

    def plan(ctx, base):
        removed, added = [], []
        e = bind(pred.floe(), base.schema)
        for f in files_of(ctx.env, base):
            t = read_data_file(ctx.env, f.path, base.schema)
            keep = filter_rows(t, e, base.schema, keep=False)
            if keep.num_rows == t.num_rows:
                continue
            removed.append(f)
            if keep.num_rows:
                added += write_data_files(ctx, base.schema, base.partition_spec, keep)
        return removed, added

    return RewriteFilesOp("delete", plan, may_match=None, detail=dict(detail or {}))


def compact_op(max_inputs: int = 8) -> RewriteFilesOp:
    """Merge up to ``max_inputs`` files of one partition into one. Rows are unchanged."""

    def plan(ctx, base):
        by_part: dict[str, list] = {}
        for f in files_of(ctx.env, base):
            by_part.setdefault(repr(sorted(f.partition.items())), []).append(f)
        groups = [g for g in by_part.values() if len(g) >= 2]
        if not groups:
            return [], []
        group = sorted(max(groups, key=len), key=lambda f: f.path)[:max_inputs]
        t = pa.concat_tables(read_data_file(ctx.env, f.path, base.schema) for f in group)
        return group, write_data_files(ctx, base.schema, base.partition_spec, t)

    return RewriteFilesOp("compact", plan, detail={})


# Outcomes -------------------------------------------------------------------

ACKED, FAILED, UNKNOWN = "acked", "failed", "unknown"


@dataclass
class Log:
    """What each writer believes happened."""

    outcomes: list[tuple[str, int | None, str, str]] = field(default_factory=list)

    def record(self, kind: str, batch: int | None, outcome: str, commit_id: str = "") -> None:
        self.outcomes.append((kind, batch, outcome, commit_id))


def attempt(log: Log, kind: str, batch: int | None, fn) -> str:
    """Run one commit and classify the outcome from the writer's point of view.

    acked: the call returned, so the commit is durable.
    failed: the call raised before claiming, so it must not be visible. A
        TransientError (the store's retries ran out) counts here: the commit
        engine reports a claim that might have landed as AmbiguousError instead.
    unknown: the writer crashed, or the claim stayed ambiguous. It may be visible once, or not at all.
    """
    try:
        r = fn()
    except Crash:
        log.record(kind, batch, UNKNOWN)
        raise
    except AmbiguousError:
        log.record(kind, batch, UNKNOWN)
        return UNKNOWN
    except (CommitConflict, CommitFenced, TransientError):
        log.record(kind, batch, FAILED)
        return FAILED
    except NothingToCommit:
        return "noop"
    if r is None:  # Table.compact / expire_snapshots with nothing to do
        return "noop"
    log.record(kind, batch, ACKED, r.commit_id)
    return ACKED


# History check --------------------------------------------------------------


def row_ids(t: pa.Table) -> list[int]:
    return sorted(t.column("trip_id").to_pylist())


@dataclass
class History:
    versions: int
    commits: list[tuple[int, str, dict, str]]  # version, operation, detail, commit_id
    snapshots_checked: int
    model: dict[int, tuple[int, ...]] = field(default_factory=dict)  # snapshot id -> sorted row ids


def check_history(store, logs: list[Log], context: str = "") -> History:
    """Replay the version log against a model and check every property we can see.

    - versions 1..V exist, each pointer names its predecessor: one line of history
    - each version's snapshot list extends the previous one's
    - every snapshot's rows equal the model after replaying commits in log order
    - acked commits appear exactly once, failed ones never, unknown ones at most once
    """
    env = Env(store)
    v_max = latest_version(env)
    assert v_max >= 1, context
    # Snapshot expiry may have deleted the files of expired snapshots; read only retained ones.
    retained = {s.snapshot_id for s in load_version(env, v_max).snapshots}
    # A multiset of row ids: an append is not idempotent, so a batch appended
    # after an upsert inserted it really is in the table twice.
    state: Counter[int] = Counter()
    model: dict[int, tuple[int, ...]] = {}
    prev = None
    commits = []
    checked = 0
    for v in range(1, v_max + 1):
        ptr = read_pointer(env, v)
        assert ptr.version == v and ptr.parent_version == (v - 1 if v > 1 else None), context
        meta = load_version(env, v)
        assert meta.version == v, context
        lc = meta.last_commit
        assert lc.commit_id == ptr.commit_id, context
        op, detail = lc.operation, lc.detail
        if prev is not None and op == "expire":
            gone = set(detail["expired_snapshot_ids"])
            assert prev.current_snapshot_id not in gone, (
                f"{context}: v{v} expired the current snapshot"
            )
            assert meta.snapshots == tuple(
                s for s in prev.snapshots if s.snapshot_id not in gone
            ), f"{context}: v{v} expiry changed more than it expired"
        elif prev is not None:
            assert meta.snapshots[: len(prev.snapshots)] == prev.snapshots, (
                f"{context}: v{v} rewrote history"
            )
        if op == "append":
            state = state + Counter(batch_rows(detail["batch"]))
        elif op == "delete":
            state = Counter(
                {r: n for r, n in state.items() if r not in batch_rows(detail["batch"])}
            )
        elif op == "upsert":
            # Every copy of a matching key is replaced by exactly one new row.
            state = state.copy()
            for r in batch_rows(detail["batch"]):
                state[r] = 1
        elif op in ("schema", "expire"):
            pass
        elif op == "rollback":
            state = Counter(model[detail["target_snapshot_id"]])
        elif op in ("compact", "create"):
            pass
        else:
            raise AssertionError(f"{context}: unexpected operation {op}")
        if lc.snapshot_id is not None:
            snap = meta.snapshot_by_id(lc.snapshot_id)
            assert snap.parent_id == (prev.current_snapshot_id if prev else None), (
                f"{context}: v{v} snapshot parent is not the previous current snapshot"
            )
            expected = sorted(state.elements())
            model[lc.snapshot_id] = tuple(expected)
            if lc.snapshot_id not in retained:
                commits.append((v, op, detail, lc.commit_id))
                prev = meta
                continue
            actual = row_ids(Scan(env, meta, snap, meta.schema).to_arrow())
            got = Counter(actual)
            assert actual == expected, (
                f"{context}: v{v} ({op} {detail}) has {len(actual)} rows, model has {len(expected)}; "
                f"extra={sorted((got - state).elements())[:5]} "
                f"missing={sorted((state - got).elements())[:5]}"
            )
            checked += 1
        commits.append((v, op, detail, lc.commit_id))
        prev = meta

    in_log: dict[str, int] = {}
    for _, _, _, cid in commits:
        in_log[cid] = in_log.get(cid, 0) + 1
    assert all(n == 1 for n in in_log.values()), f"{context}: a commit id was claimed twice"
    for log in logs:
        for kind, batch, outcome, cid in log.outcomes:
            if outcome == ACKED:
                assert in_log.get(cid) == 1, (
                    f"{context}: acked {kind} {batch} ({cid}) not in history"
                )
    appended = [d["batch"] for _, op, d, _ in commits if op == "append"]
    for log in logs:
        for kind, batch, outcome, _ in log.outcomes:
            if kind != "append":
                continue
            n = appended.count(batch)
            if outcome == ACKED:
                assert n == 1, f"{context}: acked append of batch {batch} appears {n} times"
            elif outcome == FAILED:
                assert n == 0, f"{context}: failed append of batch {batch} appears {n} times"
            else:
                assert n <= 1, f"{context}: unknown append of batch {batch} appears {n} times"
    return History(v_max, commits, checked, model)


def open_table(store, sched, name: str) -> Table:
    return Table.load(store, seed=sched.writer_seed(name), clock=sched.clock)
