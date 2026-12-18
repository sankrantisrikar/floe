"""Deliberately broken variants of Floe, for checking that the tests can fail.

Activated for a whole pytest run with ``FLOE_MUTANT=<name>`` (see conftest.py).
``scripts/mutation_check.py`` runs the relevant tests under each mutant and
expects them to fail. Each mutant disables one rule from DESIGN.md.
"""

from __future__ import annotations

import floe.commit as commit_mod
import floe.conflicts as conflicts_mod
import floe.gc as gc_mod
import floe.metadata as metadata_mod
import floe.ops.compact as compact_mod
import floe.ops.rollback as rollback_mod
import floe.plan as plan_mod
import floe.table as table_mod
from floe.errors import AmbiguousError, SnapshotNotFound


def _delete_ignores_concurrent_rows():
    real = conflicts_mod.check

    def check(kind, **kw):
        kw["may_match"] = lambda f: False
        return real(kind, **kw)

    conflicts_mod.check = check


def _rollback_conflicts_disabled():
    real = conflicts_mod.check

    def check(kind, **kw):
        if kind == "rollback":
            return None
        kw["concurrent"] = [c for c in kw["concurrent"] if c.operation != "rollback"]
        return real(kind, **kw)

    conflicts_mod.check = check


def _no_validation_and_dead_removals_skipped():
    conflicts_mod.check = lambda kind, **kw: None
    real = commit_mod._build_snapshot_manifests

    def build(ctx, base, change, snapshot_id, attempt):
        live = set()
        snap = base.current_snapshot()
        if snap:
            for ref in commit_mod.read_manifest_list(ctx.env, snap.manifest_list).manifests:
                live |= {e.file.path for e in commit_mod.read_manifest(ctx.env, ref.path).entries}
        change.removed = {p for p in change.removed if p in live}
        return real(ctx, base, change, snapshot_id, attempt)

    commit_mod._build_snapshot_manifests = build


def _ambiguous_claim_treated_as_lost():
    def claim(env, pointer):
        try:
            return env.store.put_if_absent(
                commit_mod.log_path(pointer.version), commit_mod.dumps(pointer.to_dict())
            )
        except AmbiguousError:
            return False

    commit_mod.claim = claim


def _unresolved_claim_reported_as_not_committed():
    """While resolving an ambiguous claim, let a TransientError escape (it tells
    the caller the commit did not happen, though it may have)."""

    def claim(env, pointer):
        path = commit_mod.log_path(pointer.version)
        data = commit_mod.dumps(pointer.to_dict())
        ambiguous = False
        for _ in range(commit_mod.MAX_AMBIGUOUS_RETRIES):
            try:
                if env.store.put_if_absent(path, data):
                    return True
            except AmbiguousError:
                ambiguous = True
                continue
            if not ambiguous:
                return False
            owner = commit_mod.VersionPointer.from_dict(commit_mod.loads(env.store.get(path)))
            return owner.commit_id == pointer.commit_id
        raise AmbiguousError("unresolved")

    commit_mod.claim = claim


def _pointer_published_before_metadata():
    """Claim the version first and write the metadata file afterwards."""
    real_materialize = commit_mod.materialize
    pending = {}

    def materialize(ctx, base, change, attempt):
        put = ctx.env.store.put
        held = {}

        def put_deferring_metadata(path, data):
            if path.endswith(".metadata.json"):
                held[path] = data
            else:
                put(path, data)

        ctx.env.store.put = put_deferring_metadata
        try:
            meta, path = real_materialize(ctx, base, change, attempt)
        finally:
            ctx.env.store.put = put
        pending[path] = held[path]
        return meta, path

    real_claim = commit_mod.claim

    def claim(env, pointer):
        won = real_claim(env, pointer)
        if won:
            env.store.put(pointer.metadata, pending.pop(pointer.metadata))
        return won

    commit_mod.materialize = materialize
    commit_mod.claim = claim


def _time_travel_off_by_one():
    def snapshot_as_of(self, timestamp_ms):
        found = None
        for ts, sid in self.snapshot_log:
            if ts < timestamp_ms:  # should be <=
                found = sid
        if found is None:
            raise SnapshotNotFound("none")
        return self.snapshot_by_id(found)

    metadata_mod.TableMetadata.snapshot_as_of = snapshot_as_of


def _rollback_restores_wrong_snapshot():
    real = rollback_mod.RollbackOp.build

    def build(self, base):
        change = real(self, base)
        target = change.source_snapshot
        if target.parent_id is not None:
            change.source_snapshot = base.snapshot_by_id(target.parent_id)
        return change

    rollback_mod.RollbackOp.build = build


def _readers_not_pinned():
    real = table_mod.Table.scan

    def scan(self, snapshot_id=None, as_of_ms=None, **kw):
        self.refresh()
        return real(self, snapshot_id, as_of_ms, **kw)

    table_mod.Table.scan = scan


def _pruning_ignores_nan():
    """Trust min/max even when the file holds NaN, which sorts above every value."""
    real = plan_mod.stats_range

    def stats_range(f, ref):
        r = real(f, ref)
        if not r.has_nan:
            return r
        st = f.stats.get(ref.id)
        comparable = f.record_count - st.nulls - (st.nans or 0)
        return plan_mod.Range(r.lo, r.hi, comparable > 0, r.has_null, r.all_null, False)

    plan_mod.stats_range = stats_range


def _projection_keeps_strict_bounds():
    """Project ts < v onto day(ts) < day(v), which drops rows earlier on day(v)."""
    plan_mod._INCLUSIVE = {"=": "=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}


def _gc_ignores_leases():
    """Orphan removal no longer recognises files of in-flight commits."""
    gc_mod.commit_id_of = lambda path: None


def _expire_deletes_shared_files():
    """Delete everything the expired snapshots reached, even files retained ones share."""

    def delete_expired_files(env, op, committed):
        doomed = gc_mod.reachable(env, op.expired)
        for p in sorted(doomed):
            env.store.delete(p)
        return sorted(doomed)

    table_mod.delete_expired_files = delete_expired_files


def _commit_fence_disabled():
    """A writer claims even after its lease expired."""
    real = metadata_mod.TableMetadata.prop

    def prop(self, key, default):
        if key == "commit.lease.margin-ms":
            return -(10**15)
        return real(self, key, default)

    metadata_mod.TableMetadata.prop = prop


def _compaction_keeps_lost_bins():
    """Compaction commits every bin after losing a race, and the engine skips dead removals."""
    real_check = conflicts_mod.check
    compact_mod.CompactOp.validate = lambda self, base, latest, concurrent: real_check(
        "compact", base=base, latest=latest, concurrent=concurrent
    )
    real = commit_mod._build_snapshot_manifests

    def build(ctx, base, change, snapshot_id, attempt):
        if change.operation == "compact":
            live = set()
            snap = base.current_snapshot()
            if snap:
                for ref in commit_mod.read_manifest_list(ctx.env, snap.manifest_list).manifests:
                    live |= {
                        e.file.path for e in commit_mod.read_manifest(ctx.env, ref.path).entries
                    }
            change.removed = {p for p in change.removed if p in live}
        return real(ctx, base, change, snapshot_id, attempt)

    commit_mod._build_snapshot_manifests = build


MUTANTS = {
    "delete-ignores-concurrent-rows": _delete_ignores_concurrent_rows,
    "rollback-conflicts-disabled": _rollback_conflicts_disabled,
    "no-validation-dead-removals-skipped": _no_validation_and_dead_removals_skipped,
    "ambiguous-claim-treated-as-lost": _ambiguous_claim_treated_as_lost,
    "unresolved-claim-reported-as-not-committed": _unresolved_claim_reported_as_not_committed,
    "pointer-published-before-metadata": _pointer_published_before_metadata,
    "time-travel-off-by-one": _time_travel_off_by_one,
    "rollback-restores-wrong-snapshot": _rollback_restores_wrong_snapshot,
    "readers-not-pinned": _readers_not_pinned,
    "pruning-ignores-nan": _pruning_ignores_nan,
    "projection-keeps-strict-bounds": _projection_keeps_strict_bounds,
    "gc-ignores-leases": _gc_ignores_leases,
    "expire-deletes-shared-files": _expire_deletes_shared_files,
    "commit-fence-disabled": _commit_fence_disabled,
    "compaction-keeps-lost-bins": _compaction_keeps_lost_bins,
}


def apply(name: str) -> None:
    MUTANTS[name]()
