"""The public table API."""

from __future__ import annotations

import random
from collections.abc import Iterable, Sequence
from typing import Any

import pyarrow as pa

from .clock import Clock
from .commit import CommitResult, Operation, claim, run_commit
from .env import Env, Listener
from .errors import TableExists
from .io import read_data_file
from .log import load_latest, read_manifest, read_manifest_list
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
from .ops import AppendOp, RollbackOp
from .partition import PartitionSpec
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
        if isinstance(data, list):
            data = pa.Table.from_pylist(data, schema=self.refresh().schema.to_arrow())
        kw: dict[str, Any] = {"detail": detail}
        if max_rows_per_file is not None:
            kw["max_rows_per_file"] = max_rows_per_file
        return self.commit(AppendOp(data, **kw))

    def rollback_to(self, snapshot_id: int) -> CommitResult:
        """Make an older snapshot's contents current again, as a new snapshot."""
        return self.commit(RollbackOp(snapshot_id))

    # Reads

    def scan(self, snapshot_id: int | None = None, as_of_ms: int | None = None) -> Scan:
        """A scan of the loaded version, or of an older snapshot.

        The latest snapshot is read with the current schema. An explicit older
        snapshot is read with the schema it was written under, so time travel
        returns the table as it looked then.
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
        return Scan(self.env, meta, snap, schema)

    def to_arrow(self) -> pa.Table:
        return self.scan().to_arrow()


class Scan:
    def __init__(self, env: Env, meta: TableMetadata, snapshot: Snapshot | None, schema: Schema):
        self.env = env
        self.metadata = meta
        self.snapshot = snapshot
        self.schema = schema

    def plan_files(self) -> list[DataFile]:
        if self.snapshot is None:
            return []
        files = []
        for ref in read_manifest_list(self.env, self.snapshot.manifest_list).manifests:
            files.extend(e.file for e in read_manifest(self.env, ref.path).entries)
        return files

    def to_arrow(self) -> pa.Table:
        parts = [read_data_file(self.env, f.path, self.schema) for f in self.plan_files()]
        if not parts:
            return self.schema.empty_table()
        return pa.concat_tables(parts)

    def count(self) -> int:
        return sum(f.record_count for f in self.plan_files())
