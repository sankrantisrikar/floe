"""The public table API."""

from __future__ import annotations

import random
from collections.abc import Iterable, Sequence
from typing import Any

import pyarrow as pa

from .clock import Clock
from .commit import CommitResult, Operation, claim, run_commit
from .env import Env, Listener
from .errors import NothingToCommit, SchemaError, TableExists
from .expr import TRUE, Expr, refs
from .gc import (
    DEFAULT_KEEP_METADATA,
    DEFAULT_ORPHAN_MIN_AGE_MS,
    ExpireResult,
    ExpireSnapshotsOp,
    OrphanReport,
    delete_expired_files,
    remove_orphans,
)
from .io import read_data_file
from .log import load_latest
from .metadata import (
    HINT_PATH,
    CommitInfo,
    DataFile,
    Snapshot,
    TableMetadata,
    VersionPointer,
    dumps,
    metadata_path,
)
from .ops import AppendOp, RollbackOp, SchemaChangeOp, delete_op, overwrite_op, upsert_op
from .ops.compact import DEFAULT_TARGET_FILE_BYTES, CompactOp
from .partition import PartitionSpec
from .plan import ScanPlan, plan_scan
from .query import filter_rows, run_sql
from .schema import Schema
from .store.base import ObjectStore


def _env(store, clock, seed, rng, listeners) -> Env:
    kw: dict[str, Any] = {"store": store}
    if clock is not None:
        kw["clock"] = clock
    if rng is not None:
        kw["rng"] = rng
    elif seed is not None:
        kw["rng"] = random.Random(seed)
    if listeners:
        kw["listeners"] = list(listeners)
    return Env(**kw)


class Table:
    """A handle on one table. Cheap to create; holds the version it last loaded.

    Reads use the loaded version until ``refresh()`` is called, so a handle is
    also a consistent view. Writes always commit against the latest version.
    """

    def __init__(self, env: Env, metadata: TableMetadata):
        self.env = env
        self._meta = metadata

    # Construction

    @classmethod
    def create(
        cls,
        store: ObjectStore,
        schema: pa.Schema | Schema,
        partition_by: Sequence[tuple[str, str]] | None = None,
        properties: dict[str, Any] | None = None,
        *,
        clock: Clock | None = None,
        seed: int | None = None,
        rng: random.Random | None = None,
        listeners: Iterable[Listener] = (),
    ) -> Table:
        env = _env(store, clock, seed, rng, listeners)
        sch = Schema.from_arrow(schema) if isinstance(schema, pa.Schema) else schema
        spec = PartitionSpec.build(sch, partition_by)
        commit_id = env.new_id("c")
        now = env.clock.now_ms()
        meta = TableMetadata(
            table_uuid=env.new_id("t"),
            version=1,
            last_column_id=sch.max_id,
            current_schema_id=sch.schema_id,
            schemas=(sch,),
            partition_spec=spec,
            current_snapshot_id=None,
            snapshots=(),
            snapshot_log=(),
            schema_log=({"schema_id": sch.schema_id, "version": 1, "changes": ["create"]},),
            properties={k: str(v) for k, v in (properties or {}).items()},
            last_commit=CommitInfo("create", commit_id, None, now),
        )
        path = metadata_path(1, commit_id, 1)
        env.store.put(path, dumps(meta.to_dict()))
        if not claim(env, VersionPointer(1, path, commit_id, None)):
            raise TableExists(f"a table already exists in {store!r}")
        env.store.put(HINT_PATH, b"1")
        env.emit(
            "commit.success",
            commit_id=commit_id,
            operation="create",
            version=1,
            snapshot_id=None,
            attempts=1,
        )
        return cls(env, meta)

    @classmethod
    def load(
        cls,
        store: ObjectStore,
        *,
        clock: Clock | None = None,
        seed: int | None = None,
        rng: random.Random | None = None,
        listeners: Iterable[Listener] = (),
    ) -> Table:
        env = _env(store, clock, seed, rng, listeners)
        return cls(env, load_latest(env))

    # State

    @property
    def metadata(self) -> TableMetadata:
        return self._meta

    @property
    def version(self) -> int:
        return self._meta.version

    @property
    def schema(self) -> Schema:
        return self._meta.schema

    def refresh(self) -> TableMetadata:
        self._meta = load_latest(self.env, at_least=self._meta.version)
        return self._meta

    def current_snapshot(self) -> Snapshot | None:
        return self._meta.current_snapshot()

    def snapshots(self) -> list[Snapshot]:
        return list(self._meta.snapshots)

    # Writes

    def commit(self, op: Operation, *, max_attempts: int | None = None) -> CommitResult:
        """Run any operation through the commit protocol."""
        result = run_commit(self.env, op, max_attempts=max_attempts)
        self._meta = result.metadata
        return result

    def append(
        self,
        data: pa.Table | list[dict[str, Any]],
        *,
        detail: dict[str, Any] | None = None,
        max_rows_per_file: int | None = None,
    ) -> CommitResult:
        """Append rows. ``detail`` is stored with the commit, for audit and tests."""
        data = self._rows(data)
        kw: dict[str, Any] = {"detail": detail}
        if max_rows_per_file is not None:
            kw["max_rows_per_file"] = max_rows_per_file
        return self.commit(AppendOp(data, **kw))

    def _rows(self, data: pa.Table | list[dict[str, Any]]) -> pa.Table:
        if isinstance(data, list):
            schema = self.refresh().schema
            known = set(schema.names)
            unknown = sorted({k for row in data for k in row} - known)
            if unknown:
                # pa.Table.from_pylist would silently drop these keys.
                raise SchemaError(f"columns not in table schema: {unknown}")
            return pa.Table.from_pylist(data, schema=schema.to_arrow())
        return data

    def _kw(self, max_rows_per_file: int | None) -> dict[str, Any]:
        return {} if max_rows_per_file is None else {"max_rows_per_file": max_rows_per_file}

    def delete(self, filter: Expr | str, *, max_rows_per_file: int | None = None) -> CommitResult:
        """Copy-on-write delete of every row where ``filter`` is TRUE."""
        return self.commit(delete_op(filter, **self._kw(max_rows_per_file)))

    def upsert(
        self,
        data: pa.Table | list[dict[str, Any]],
        key: str | Sequence[str],
        *,
        max_rows_per_file: int | None = None,
    ) -> CommitResult:
        """Replace rows with a matching key and insert the others, in one snapshot."""
        keys = [key] if isinstance(key, str) else list(key)
        return self.commit(upsert_op(self._rows(data), keys, **self._kw(max_rows_per_file)))

    def overwrite(
        self,
        filter: Expr | str,
        data: pa.Table | list[dict[str, Any]],
        *,
        max_rows_per_file: int | None = None,
    ) -> CommitResult:
        """Delete rows matching ``filter`` and append ``data``, in one snapshot."""
        return self.commit(overwrite_op(filter, self._rows(data), **self._kw(max_rows_per_file)))

    # Schema evolution: each call is one metadata-only commit.

    def alter(self, *steps: tuple[Any, ...]) -> CommitResult:
        """Several schema changes in one commit, e.g. ``("rename", "a", "b")``."""
        return self.commit(SchemaChangeOp(steps))

    def add_column(self, name: str, type: str) -> CommitResult:
        return self.alter(("add", name, type))

    def drop_column(self, name: str) -> CommitResult:
        return self.alter(("drop", name))

    def rename_column(self, old: str, new: str) -> CommitResult:
        return self.alter(("rename", old, new))

    def widen_column(self, name: str, type: str) -> CommitResult:
        return self.alter(("widen", name, type))

    def make_optional(self, name: str) -> CommitResult:
        return self.alter(("make_optional", name))

    def reorder_columns(self, names: Sequence[str]) -> CommitResult:
        return self.alter(("reorder", list(names)))

    # Maintenance

    def compact(
        self,
        *,
        target_file_bytes: int | None = None,
        min_input_files: int = 2,
        filter: Expr | str | None = None,
        max_rows_per_file: int | None = None,
    ) -> CommitResult | None:
        """Bin-pack small files per partition. Returns None if there was nothing to do."""
        kw: dict[str, Any] = self._kw(max_rows_per_file)
        target = target_file_bytes or self._meta.prop(
            "write.target-file-bytes", DEFAULT_TARGET_FILE_BYTES
        )
        op = CompactOp(
            target_file_bytes=target, min_input_files=min_input_files, filter=filter, **kw
        )
        try:
            return self.commit(op)
        except NothingToCommit:
            return None

    def expire_snapshots(
        self,
        *,
        older_than_ms: int | None = None,
        retain_last: int = 1,
        protect: Iterable[int] = (),
    ) -> ExpireResult | None:
        """Drop old snapshots from the metadata, then delete files only they reached.

        The current snapshot, the newest ``retain_last`` and any in ``protect``
        are kept. Readers still reading an expired snapshot may fail with
        ``NotFound`` once its files are deleted; they never see other rows.
        """
        op = ExpireSnapshotsOp(older_than_ms, retain_last, protect)
        try:
            r = self.commit(op)
        except NothingToCommit:
            return None
        deleted = delete_expired_files(self.env, op, r.metadata)
        return ExpireResult(
            r.version, r.commit_id, sorted(s.snapshot_id for s in op.expired), deleted
        )

    def remove_orphans(
        self,
        *,
        min_age_ms: int | None = None,
        keep_metadata: int | None = None,
        dry_run: bool = False,
    ) -> OrphanReport:
        """Delete unreachable files older than ``min_age_ms`` not owned by a live commit."""
        meta = self.refresh()
        return remove_orphans(
            self.env,
            min_age_ms=min_age_ms
            if min_age_ms is not None
            else meta.prop("gc.orphan.min-age-ms", DEFAULT_ORPHAN_MIN_AGE_MS),
            keep_metadata=keep_metadata
            if keep_metadata is not None
            else meta.prop("gc.metadata.keep", DEFAULT_KEEP_METADATA),
            dry_run=dry_run,
        )

    def rollback_to(self, snapshot_id: int) -> CommitResult:
        """Make an older snapshot's contents current again, as a new snapshot."""
        return self.commit(RollbackOp(snapshot_id))

    # Reads

    def scan(
        self,
        snapshot_id: int | None = None,
        as_of_ms: int | None = None,
        *,
        filter: Expr | str | None = None,
        columns: Sequence[str] | None = None,
        prune: bool = True,
        current_schema: bool = False,
    ) -> Scan:
        """A scan of the loaded version, or of an older snapshot.

        The latest snapshot is read with the current schema. An explicit older
        snapshot is read with the schema it was written under, so time travel
        returns the table as it looked then, unless ``current_schema`` asks for
        today's columns. ``filter`` is bound to the schema used.
        ``prune=False`` plans every file; the result must be the same.
        """
        meta = self._meta
        if snapshot_id is not None:
            snap = meta.snapshot_by_id(snapshot_id)
            schema = meta.schema_by_id(snap.schema_id)
        elif as_of_ms is not None:
            snap = meta.snapshot_as_of(as_of_ms)
            schema = meta.schema_by_id(snap.schema_id)
        else:
            snap = meta.current_snapshot()
            schema = meta.schema
        if current_schema:
            schema = meta.schema
        return Scan(self.env, meta, snap, schema, filter=filter, columns=columns, prune=prune)

    def to_arrow(self) -> pa.Table:
        return self.scan().to_arrow()

    def query(
        self,
        sql: str,
        *,
        filter: Expr | str | None = None,
        name: str = "t",
        snapshot_id: int | None = None,
        params: list[Any] | None = None,
    ) -> pa.Table:
        """Run DuckDB SQL over a scan registered as ``name``.

        Pass the selective part of the query as ``filter`` so the planner can
        skip files; DuckDB applies it to the planned rows before ``sql`` runs.
        """
        t = self.scan(snapshot_id, filter=filter).to_arrow()
        return run_sql({name: t}, sql, params)


class Scan:
    def __init__(
        self,
        env: Env,
        meta: TableMetadata,
        snapshot: Snapshot | None,
        schema: Schema,
        *,
        filter: Expr | str | None = None,
        columns: Sequence[str] | None = None,
        prune: bool = True,
    ):
        self.env = env
        self.metadata = meta
        self.snapshot = snapshot
        self.schema = schema
        self.filter = filter
        self.columns = list(columns) if columns is not None else None
        self.prune = prune
        self._plan: ScanPlan | None = None

    def plan(self) -> ScanPlan:
        if self._plan is None:
            self._plan = plan_scan(
                self.env, self.metadata, self.snapshot, self.schema, self.filter, prune=self.prune
            )
        return self._plan

    def plan_files(self) -> list[DataFile]:
        return self.plan().files

    @property
    def output_schema(self) -> Schema:
        return self.schema if self.columns is None else self.schema.select(self.columns)

    def to_arrow(self) -> pa.Table:
        plan = self.plan()
        out = self.output_schema
        need = {f.id for f in out.fields} | refs(plan.filter)
        read_schema = self.schema.select_ids(need)
        parts = [read_data_file(self.env, f.path, read_schema) for f in plan.files]
        t = pa.concat_tables(parts) if parts else read_schema.empty_table()
        t = filter_rows(t, plan.filter, read_schema)
        if out.fields != read_schema.fields:
            t = pa.Table.from_arrays([t.column(f.name) for f in out.fields], schema=out.to_arrow())
        return t

    def count(self) -> int:
        plan = self.plan()
        if plan.filter == TRUE:
            return sum(f.record_count for f in plan.files)
        return self.to_arrow().num_rows
