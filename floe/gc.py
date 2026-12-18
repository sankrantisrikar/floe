"""Garbage collection: snapshot expiry and orphan removal (DESIGN.md section 6.1).

**Expiry** is a metadata-only commit that drops old snapshots from the table
metadata. It always keeps the current snapshot and the last ``retain_last``
snapshots. Only after the commit succeeds does it delete files that the expired
snapshots reached and no retained snapshot reaches, computed from the metadata
it committed.

**Orphan removal** deletes files under ``data/`` and ``metadata/`` that no
retained snapshot reaches. Those include files written by a commit that is
still in flight, which look exactly like orphans until its claim lands. They
are protected three ways:

1. a file younger than ``min_age_ms`` is never a candidate;
2. a file whose name carries the commit id of a live lease is never deleted;
3. a writer refuses to claim once its commit has run longer than the lease
   TTL minus a margin (the fence in ``commit.run_commit``), so a file can never
   become reachable after its lease stopped protecting it.

The sweep reads in a fixed order: list files, then list leases, then read the
latest metadata. A writer deletes its lease only after its claim, so a file
that was listed is either covered by a lease that was still there, or by a
claim the metadata read already sees.

Committed metadata files are kept for the last ``keep_metadata`` versions and
for every version at or after the base of a live commit (it needs them to
validate). Version pointers in ``log/`` are never deleted.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from . import conflicts
from .commit import Change, ConcurrentCommit, Operation
from .env import Env
from .errors import NotFound, NothingToCommit
from .log import latest_version, load_latest, read_manifest, read_manifest_list, read_pointer
from .metadata import Snapshot, TableMetadata, loads

DEFAULT_ORPHAN_MIN_AGE_MS = 60 * 60 * 1000
DEFAULT_KEEP_METADATA = 20

_COMMIT_ID = re.compile(r"(?:^|[-_])(c[0-9a-f]{16})(?=[-.])")


def commit_id_of(path: str) -> str | None:
    """The commit id in a file name written by ``run_commit``, if any."""
    m = _COMMIT_ID.search(path.rsplit("/", 1)[-1])
    return m.group(1) if m else None


def reachable(env: Env, snapshots: Iterable[Snapshot], *, missing_ok: bool = False) -> set[str]:
    """Every manifest list, manifest and data file the snapshots reach.

    ``missing_ok`` is for expired snapshots only: an orphan sweep may already
    have collected part of what they reached. For retained snapshots a missing
    file is an error and is raised.
    """
    out: set[str] = set()
    for snap in snapshots:
        out.add(snap.manifest_list)
        try:
            refs = read_manifest_list(env, snap.manifest_list).manifests
        except NotFound:
            if not missing_ok:
                raise
            continue
        for ref in refs:
            if ref.path in out:
                continue
            out.add(ref.path)
            try:
                out.update(e.file.path for e in read_manifest(env, ref.path).entries)
            except NotFound:
                if not missing_ok:
                    raise
    return out


# Expiry -----------------------------------------------------------------------


def choose_expired(
    meta: TableMetadata,
    older_than_ms: int | None,
    retain_last: int,
    protect: Iterable[int] = (),
) -> frozenset[int]:
    """Snapshots to expire: not current, not among the newest ``retain_last``,
    not in ``protect`` (like a tag), and (if given) committed before ``older_than_ms``."""
    by_seq = sorted(meta.snapshots, key=lambda s: s.sequence)
    keep = {s.snapshot_id for s in by_seq[-max(1, retain_last) :]} | set(protect)
    if meta.current_snapshot_id is not None:
        keep.add(meta.current_snapshot_id)
    return frozenset(
        s.snapshot_id
        for s in by_seq
        if s.snapshot_id not in keep and (older_than_ms is None or s.timestamp_ms < older_than_ms)
    )


class ExpireSnapshotsOp(Operation):
    name = "expire"

    def __init__(
        self, older_than_ms: int | None = None, retain_last: int = 1, protect: Iterable[int] = ()
    ):
        self.older_than_ms = older_than_ms
        self.retain_last = retain_last
        self.protect = frozenset(protect)
        self.expired: list[Snapshot] = []

    def prepare(self, ctx: Any, base: TableMetadata) -> None:
        if not choose_expired(base, self.older_than_ms, self.retain_last, self.protect):
            raise NothingToCommit("no snapshot is old enough to expire")

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        conflicts.check("expire", base=base, latest=latest, concurrent=concurrent)

    def build(self, base: TableMetadata) -> Change:
        ids = choose_expired(base, self.older_than_ms, self.retain_last, self.protect)
        if not ids:
            raise NothingToCommit("no snapshot is old enough to expire")
        self.expired = [s for s in base.snapshots if s.snapshot_id in ids]
        return Change(
            "expire",
            creates_snapshot=False,
            expire=ids,
            detail={"expired_snapshot_ids": sorted(ids)},
        )


@dataclass
class ExpireResult:
    version: int
    commit_id: str
    expired_snapshot_ids: list[int]
    deleted_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "expired_snapshot_ids": self.expired_snapshot_ids,
            "deleted_files": len(self.deleted_files),
        }


def delete_expired_files(env: Env, op: ExpireSnapshotsOp, committed: TableMetadata) -> list[str]:
    """After a successful expiry: delete what only the expired snapshots reached."""
    keep = reachable(env, committed.snapshots)
    # A concurrent orphan sweep may already have removed some of these files.
    doomed = reachable(env, op.expired, missing_ok=True) - keep
    for path in sorted(doomed):
        env.store.delete(path)
    env.emit("gc.expire", deleted=len(doomed), version=committed.version)
    return sorted(doomed)


# Orphans -------------------------------------------------------------------------


@dataclass
class OrphanReport:
    scanned: int = 0
    reachable: int = 0
    deleted: list[str] = field(default_factory=list)
    kept_too_young: int = 0
    kept_live_lease: int = 0
    kept_metadata: int = 0
    stale_leases_deleted: int = 0
    live_leases: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "reachable": self.reachable,
            "deleted": len(self.deleted),
            "kept_too_young": self.kept_too_young,
            "kept_live_lease": self.kept_live_lease,
            "kept_metadata": self.kept_metadata,
            "stale_leases_deleted": self.stale_leases_deleted,
            "live_leases": self.live_leases,
        }


def remove_orphans(
    env: Env,
    *,
    min_age_ms: int = DEFAULT_ORPHAN_MIN_AGE_MS,
    keep_metadata: int = DEFAULT_KEEP_METADATA,
    dry_run: bool = False,
) -> OrphanReport:
    store = env.store
    report = OrphanReport()

    # 1. Files. Listed first: anything written later is simply not considered.
    files = store.list("data/") + store.list("metadata/")
    report.scanned = len(files)

    # 2. Leases, before the metadata (see the module docstring for why).
    now = env.clock.now_ms()
    live: dict[str, int] = {}  # commit id -> base version
    stale: list[str] = []
    for info in store.list("inflight/"):
        try:
            lease = loads(store.get(info.path))
        except NotFound:
            continue  # finished between list and get
        cid = lease["commit_id"]
        if now - int(lease["started_ms"]) < int(lease["ttl_ms"]):
            live[cid] = int(lease.get("base_version", 0))
        else:
            stale.append(info.path)
    report.live_leases = len(live)

    # 3. The latest metadata, and what its snapshots reach. A concurrent expiry
    # can delete files of snapshots this metadata still lists; if so, read a
    # newer version (reading later than the leases keeps the argument above).
    meta = load_latest(env)
    for _attempt in range(20):
        try:
            keep = reachable(env, meta.snapshots)
            break
        except NotFound:
            meta = load_latest(env, at_least=meta.version)
    else:
        raise NotFound("table metadata kept changing under the orphan sweep")
    report.reachable = len(keep)
    v = latest_version(env, meta.version)
    first_kept = max(1, v - keep_metadata + 1)
    if live:
        first_kept = min(first_kept, max(1, min(live.values())))
    for version in range(first_kept, v + 1):
        try:
            keep.add(read_pointer(env, version).metadata)
        except NotFound:
            pass

    doomed: list[str] = []
    for info in files:
        if info.path in keep:
            if info.path.endswith(".metadata.json"):
                report.kept_metadata += 1
            continue
        if now - info.created_ms < min_age_ms:
            report.kept_too_young += 1
            continue
        if commit_id_of(info.path) in live:
            report.kept_live_lease += 1
            continue
        doomed.append(info.path)

    if not dry_run:
        for path in doomed:
            store.delete(path)
        for path in stale:  # expired: its commit is fenced and can no longer claim
            store.delete(path)
            report.stale_leases_deleted += 1
    report.deleted = doomed
    env.emit("gc.orphans", **report.to_dict())
    return report
