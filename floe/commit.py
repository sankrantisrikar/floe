"""The commit protocol (DESIGN.md section 4).

Every write goes through ``run_commit``. An ``Operation`` does its expensive
work (writing data files) once in ``prepare``, then ``build`` describes its
effect on top of any base version, and ``validate`` decides whether the effect
still holds after other commits won the race. The engine owns everything else:
leases, manifests, metadata, the claim, ambiguous results, rebase and backoff.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from . import values
from .env import Env
from .errors import AmbiguousError, CommitConflict, CommitFenced, NotFound, TransientError
from .log import load_latest, load_version, read_manifest, read_manifest_list
from .metadata import (
    ADDED,
    EXISTING,
    HINT_PATH,
    CommitInfo,
    DataFile,
    Manifest,
    ManifestEntry,
    ManifestList,
    ManifestRef,
    PartitionBound,
    Snapshot,
    TableMetadata,
    VersionPointer,
    dumps,
    lease_path,
    loads,
    log_path,
    manifest_list_path,
    manifest_path,
    metadata_path,
)
from .partition import PartitionSpec
from .schema import Schema

DEFAULT_MAX_ATTEMPTS = 10
DEFAULT_LEASE_TTL_MS = 10 * 60 * 1000
DEFAULT_LEASE_MARGIN_MS = 30 * 1000
MAX_AMBIGUOUS_RETRIES = 16


@dataclass
class Change:
    """The effect of an operation on top of one base version."""

    operation: str
    added: list[DataFile] = field(default_factory=list)
    removed: set[str] = field(default_factory=set)
    new_schema: Schema | None = None
    schema_changes: list[str] = field(default_factory=list)
    creates_snapshot: bool = True
    detail: dict[str, Any] = field(default_factory=dict)
    # Rollback: start from this snapshot's manifests instead of the current snapshot's.
    source_snapshot: Snapshot | None = None
    # Expiry: snapshots to remove from the metadata (never the current one).
    expire: frozenset[int] = frozenset()


@dataclass
class CommitContext:
    env: Env
    commit_id: str
    file_seq: int = 0

    def next_file_seq(self) -> int:
        n = self.file_seq
        self.file_seq += 1
        return n


class ConcurrentCommit:
    """A commit that won while ours was in flight: one version in (base, latest]."""

    def __init__(self, env: Env, version: int, metadata: TableMetadata):
        self.env = env
        self.version = version
        self.metadata = metadata

    @property
    def operation(self) -> str:
        return self.metadata.last_commit.operation

    @property
    def snapshot(self) -> Snapshot | None:
        sid = self.metadata.last_commit.snapshot_id
        return None if sid is None else self.metadata.snapshot_by_id(sid)

    def added_files(self) -> list[DataFile]:
        snap = self.snapshot
        if snap is None:
            return []
        out = []
        try:
            for ref in read_manifest_list(self.env, snap.manifest_list).manifests:
                if ref.added_snapshot_id != snap.snapshot_id:
                    continue  # only manifests written by this snapshot can hold its added files
                for e in read_manifest(self.env, ref.path).entries:
                    if e.status == ADDED and e.snapshot_id == snap.snapshot_id:
                        out.append(e.file)
        except NotFound as e:
            raise CommitConflict(
                f"cannot validate against version {self.version}: its snapshot was expired"
            ) from e
        return out

    def removed_files(self) -> set[str]:
        snap = self.snapshot
        if snap is None:
            return set()
        try:
            return set(read_manifest_list(self.env, snap.manifest_list).removed_files)
        except NotFound as e:
            raise CommitConflict(
                f"cannot validate against version {self.version}: its snapshot was expired"
            ) from e


class Operation(ABC):
    name: str = "operation"

    def prepare(self, ctx: CommitContext, base: TableMetadata) -> None:
        """Do the one-time work, such as writing data files. Called once per commit."""

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        """Raise ``CommitConflict`` if this operation no longer holds on ``latest``."""

    @abstractmethod
    def build(self, base: TableMetadata) -> Change:
        """Describe this operation's effect on top of ``base``."""


@dataclass
class CommitResult:
    version: int
    metadata: TableMetadata
    snapshot_id: int | None
    commit_id: str
    attempts: int


# Manifest building ----------------------------------------------------------


def partition_bounds(
    files: Iterable[DataFile], spec: PartitionSpec, schema: Schema
) -> tuple[PartitionBound, ...]:
    files = list(files)
    if spec.is_unpartitioned or not files:
        return ()
    rtypes = spec.field_types(schema)
    out = []
    for pf in spec.fields:
        t = rtypes[pf.name]
        vals = [values.decode(t, f.partition.get(pf.name)) for f in files]
        present = [v for v in vals if v is not None]
        out.append(
            PartitionBound(
                pf.name,
                values.encode(t, min(present)) if present else None,
                values.encode(t, max(present)) if present else None,
                len(present) < len(vals),
            )
        )
    return tuple(out)


def _write_manifest(
    env: Env,
    base: TableMetadata,
    entries: list[ManifestEntry],
    path: str,
    snapshot_id: int,
) -> ManifestRef:
    m = Manifest(path.rsplit("/", 1)[-1].split(".")[0], tuple(entries))
    env.store.put(path, dumps(m.to_dict()))
    env.cache.put(path, m)
    files = [e.file for e in entries]
    return ManifestRef(
        path=path,
        added_snapshot_id=snapshot_id,
        file_count=len(files),
        row_count=sum(f.record_count for f in files),
        data_bytes=sum(f.size_bytes for f in files),
        partition_bounds=partition_bounds(files, base.partition_spec, base.schema),
    )


def _build_snapshot_manifests(
    ctx: CommitContext,
    base: TableMetadata,
    change: Change,
    snapshot_id: int,
    attempt: int,
) -> tuple[list[ManifestRef], dict[str, int]]:
    env = ctx.env
    parent = base.current_snapshot()
    source = change.source_snapshot or parent
    parent_refs = read_manifest_list(env, source.manifest_list).manifests if source else ()
    removed = set(change.removed)
    found: set[str] = set()
    removed_entries: list[ManifestEntry] = []
    refs: list[ManifestRef] = []
    n = 0

    def next_path() -> str:
        nonlocal n
        n += 1
        return manifest_path(ctx.commit_id, attempt, n)

    if change.added:
        entries = [ManifestEntry(ADDED, snapshot_id, f) for f in change.added]
        refs.append(_write_manifest(env, base, entries, next_path(), snapshot_id))

    for ref in parent_refs:
        if removed:
            m = read_manifest(env, ref.path)
            hit = [e for e in m.entries if e.file.path in removed]
            if hit:
                found.update(e.file.path for e in hit)
                removed_entries.extend(hit)
                keep = [
                    ManifestEntry(EXISTING, e.snapshot_id, e.file)
                    for e in m.entries
                    if e.file.path not in removed
                ]
                if keep:
                    refs.append(_write_manifest(env, base, keep, next_path(), snapshot_id))
                continue
        refs.append(ref)

    missing = removed - found
    if missing:
        # A file this operation removes is no longer live: someone else removed it.
        raise CommitConflict(f"{len(missing)} file(s) to remove are no longer in the table")

    ps = source.summary if source else {}
    added_rows = sum(f.record_count for f in change.added)
    added_bytes = sum(f.size_bytes for f in change.added)
    removed_rows = sum(e.file.record_count for e in removed_entries)
    removed_bytes = sum(e.file.size_bytes for e in removed_entries)
    summary = {
        "added_files": len(change.added),
        "removed_files": len(removed_entries),
        "added_rows": added_rows,
        "removed_rows": removed_rows,
        "added_bytes": added_bytes,
        "removed_bytes": removed_bytes,
        "total_files": ps.get("total_files", 0) + len(change.added) - len(removed_entries),
        "total_rows": ps.get("total_rows", 0) + added_rows - removed_rows,
        "total_bytes": ps.get("total_bytes", 0) + added_bytes - removed_bytes,
    }
    return refs, summary


def _new_snapshot_id(env: Env, base: TableMetadata) -> int:
    taken = {s.snapshot_id for s in base.snapshots}
    while True:
        sid = env.rng.getrandbits(62)
        if sid and sid not in taken:
            return sid


def materialize(
    ctx: CommitContext, base: TableMetadata, change: Change, attempt: int
) -> tuple[TableMetadata, str]:
    """Write manifests, manifest list and metadata for ``change`` on top of ``base``."""
    env = ctx.env
    now = env.clock.now_ms()
    meta = base

    if change.expire:
        if base.current_snapshot_id in change.expire:
            raise ValueError("the current snapshot cannot be expired")
        meta = meta.evolve(
            snapshots=tuple(s for s in meta.snapshots if s.snapshot_id not in change.expire),
            snapshot_log=tuple(e for e in meta.snapshot_log if e[1] not in change.expire),
        )

    if change.new_schema is not None:
        s = change.new_schema
        meta = meta.evolve(
            schemas=meta.schemas + (s,),
            current_schema_id=s.schema_id,
            last_column_id=max(meta.last_column_id, s.max_id),
            schema_log=meta.schema_log
            + (
                {
                    "schema_id": s.schema_id,
                    "version": base.version + 1,
                    "changes": change.schema_changes,
                },
            ),
        )

    snapshot_id = None
    ts = now
    if change.creates_snapshot:
        parent = base.current_snapshot()
        ts = max(now, parent.timestamp_ms + 1) if parent else now
        if meta.snapshot_log:
            ts = max(ts, meta.snapshot_log[-1][0] + 1)
        snapshot_id = _new_snapshot_id(env, base)
        refs, summary = _build_snapshot_manifests(ctx, meta, change, snapshot_id, attempt)
        ml = ManifestList(snapshot_id, tuple(refs), tuple(sorted(change.removed)))
        ml_path = manifest_list_path(snapshot_id, ctx.commit_id, attempt)
        env.store.put(ml_path, dumps(ml.to_dict()))
        env.cache.put(ml_path, ml)
        snap = Snapshot(
            snapshot_id=snapshot_id,
            parent_id=base.current_snapshot_id,
            sequence=base.last_sequence + 1,
            timestamp_ms=ts,
            operation=change.operation,
            schema_id=meta.current_schema_id,
            manifest_list=ml_path,
            summary=summary,
        )
        meta = meta.evolve(
            snapshots=meta.snapshots + (snap,),
            current_snapshot_id=snapshot_id,
            snapshot_log=meta.snapshot_log + ((ts, snapshot_id),),
            last_sequence=base.last_sequence + 1,
        )

    meta = meta.evolve(
        version=base.version + 1,
        last_commit=CommitInfo(change.operation, ctx.commit_id, snapshot_id, ts, change.detail),
    )
    path = metadata_path(meta.version, ctx.commit_id, attempt)
    env.store.put(path, dumps(meta.to_dict()))
    env.cache.put(path, meta)
    return meta, path


# The claim ------------------------------------------------------------------


def claim(env: Env, pointer: VersionPointer) -> bool:
    """``put_if_absent`` the version pointer, resolving ambiguous results.

    After an ambiguous result we retry the same ``put_if_absent``. If our first
    attempt did land, the retry returns False and the read-back shows our
    commit id. If it did not land, the retry decides the race normally.

    Errors mean exactly one thing to the caller: ``TransientError`` (retries
    exhausted) only if no attempt can have landed, ``AmbiguousError`` if one
    might have.
    """
    path = log_path(pointer.version)
    data = dumps(pointer.to_dict())
    ambiguous = False
    for _ in range(MAX_AMBIGUOUS_RETRIES):
        try:
            if env.store.put_if_absent(path, data):
                return True
            if not ambiguous:
                return False
            owner = VersionPointer.from_dict(loads(env.store.get(path)))
            return owner.commit_id == pointer.commit_id
        except AmbiguousError:
            ambiguous = True
            env.emit("commit.ambiguous", commit_id=pointer.commit_id, version=pointer.version)
            continue
        except TransientError as e:
            # Before any ambiguity a transient error means the claim did not
            # happen, which callers may rely on. After one, our pointer may
            # already be in place, so "did not happen" would be a lie.
            if ambiguous:
                raise AmbiguousError(
                    f"could not resolve the claim of version {pointer.version}: {e}"
                ) from e
            raise
    raise AmbiguousError(f"could not resolve the claim of version {pointer.version}")


# The engine -----------------------------------------------------------------


def run_commit(env: Env, op: Operation, *, max_attempts: int | None = None) -> CommitResult:
    store = env.store
    commit_id = env.new_id("c")
    ctx = CommitContext(env, commit_id)
    base = load_latest(env)
    attempts_allowed = max_attempts or base.prop("commit.retry.max", DEFAULT_MAX_ATTEMPTS)
    ttl_ms = base.prop("commit.lease.ttl-ms", DEFAULT_LEASE_TTL_MS)
    margin_ms = base.prop("commit.lease.margin-ms", DEFAULT_LEASE_MARGIN_MS)
    started = env.clock.monotonic()
    lease = lease_path(commit_id)
    env.emit("commit.start", commit_id=commit_id, operation=op.name, base_version=base.version)

    attempt = 0
    try:
        store.put(
            lease,
            dumps(
                {
                    "commit_id": commit_id,
                    "started_ms": env.clock.now_ms(),
                    "ttl_ms": ttl_ms,
                    "base_version": base.version,
                }
            ),
        )
        try:
            op.prepare(ctx, base)
        except NotFound as e:
            # Files of the base snapshot vanished: snapshot expiry removed them
            # after a newer commit made the base stale. Re-plan from scratch.
            raise CommitConflict(f"base version {base.version} is no longer readable") from e
        while True:
            attempt += 1
            change = op.build(base)
            try:
                new_meta, meta_path = materialize(ctx, base, change, attempt)
            except NotFound as e:
                # The base is stale and snapshot expiry deleted files of its
                # snapshots. That can only happen once a newer version exists,
                # so treat it like a lost race: validate and rebase.
                latest = load_latest(env)
                if latest.version == base.version:
                    raise
                if attempt >= attempts_allowed:
                    raise CommitConflict(
                        f"commit {commit_id} gave up after {attempt} attempts"
                    ) from e
                base = _rebase(env, op, commit_id, attempt, base, latest)
                continue

            elapsed_ms = (env.clock.monotonic() - started) * 1000
            if elapsed_ms > ttl_ms - margin_ms:
                raise CommitFenced(
                    f"commit {commit_id} ran {elapsed_ms:.0f} ms, past its lease of {ttl_ms} ms"
                )

            pointer = VersionPointer(new_meta.version, meta_path, commit_id, base.version)
            if claim(env, pointer):
                break

            env.emit(
                "commit.conflict",
                commit_id=commit_id,
                operation=op.name,
                version=pointer.version,
                attempt=attempt,
            )
            if attempt >= attempts_allowed:
                raise CommitConflict(f"commit {commit_id} gave up after {attempt} attempts")
            latest = load_latest(env, at_least=base.version + 1)
            base = _rebase(env, op, commit_id, attempt, base, latest)
    except Exception as e:
        try:
            store.delete(lease)
        except Exception:
            pass
        env.emit(
            "commit.failed",
            commit_id=commit_id,
            operation=op.name,
            attempts=attempt,
            error=type(e).__name__,
            message=str(e),
        )
        raise

    try:
        store.delete(lease)
        store.put(HINT_PATH, str(new_meta.version).encode())
    except Exception:
        pass  # both are optional: leases expire and the hint is never trusted
    env.emit(
        "commit.success",
        commit_id=commit_id,
        operation=op.name,
        version=new_meta.version,
        snapshot_id=new_meta.last_commit.snapshot_id,
        attempts=attempt,
    )
    return CommitResult(
        new_meta.version, new_meta, new_meta.last_commit.snapshot_id, commit_id, attempt
    )


def _rebase(
    env: Env,
    op: Operation,
    commit_id: str,
    attempt: int,
    base: TableMetadata,
    latest: TableMetadata,
) -> TableMetadata:
    """Validate ``op`` against every commit in (base, latest], back off, return the new base."""
    try:
        concurrent = [
            ConcurrentCommit(env, v, load_version(env, v))
            for v in range(base.version + 1, latest.version + 1)
        ]
    except NotFound as e:
        # A sweep that listed leases before ours was written may have deleted
        # metadata of a version we missed. What it did cannot be checked, so the
        # commit is refused rather than rebased blindly.
        raise CommitConflict(
            f"cannot validate against versions {base.version + 1} to {latest.version}: "
            "their metadata was removed"
        ) from e
    op.validate(base, latest, concurrent)
    env.emit(
        "commit.retry",
        commit_id=commit_id,
        operation=op.name,
        attempt=attempt,
        new_base=latest.version,
    )
    env.clock.sleep(min(0.2, 0.002 * (2**attempt)) * (0.5 + env.rng.random()))
    return latest


def read_lease(env: Env, commit_id: str) -> dict[str, Any] | None:
    try:
        return loads(env.store.get(lease_path(commit_id)))
    except NotFound:
        return None
