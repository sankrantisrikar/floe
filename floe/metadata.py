"""The metadata model and its JSON form (DESIGN.md section 3).

Every object here is immutable once written. Values in stats and partitions are
kept in their JSON encoding (see ``values.py``) and decoded only when compared.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any

from .errors import SnapshotNotFound
from .partition import PartitionSpec
from .schema import Schema

FORMAT = "floe/1"


def dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def loads(data: bytes) -> Any:
    return json.loads(data)


# Paths ---------------------------------------------------------------------

HINT_PATH = "log/_hint"


def log_path(version: int) -> str:
    return f"log/v{version:08d}.json"


def lease_path(commit_id: str) -> str:
    return f"inflight/{commit_id}.json"


def metadata_path(version: int, commit_id: str, attempt: int) -> str:
    return f"metadata/v{version:08d}-{commit_id}-a{attempt}.metadata.json"


def manifest_list_path(snapshot_id: int, commit_id: str, attempt: int) -> str:
    return f"metadata/snap-{snapshot_id}-{commit_id}-a{attempt}.mlist.json"


def manifest_path(commit_id: str, attempt: int, n: int) -> str:
    return f"metadata/m-{commit_id}-a{attempt}-{n}.manifest.json"


# Data files and manifests -------------------------------------------------


@dataclass(frozen=True)
class ColumnStats:
    min: Any = None
    max: Any = None
    nulls: int = 0
    nans: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"nulls": self.nulls}
        if self.min is not None:
            d["min"] = self.min
        if self.max is not None:
            d["max"] = self.max
        if self.nans is not None:
            d["nans"] = self.nans
        return d

    @staticmethod
    def from_dict(d: dict[str, Any]) -> ColumnStats:
        return ColumnStats(d.get("min"), d.get("max"), int(d.get("nulls", 0)), d.get("nans"))


@dataclass(frozen=True)
class DataFile:
    path: str
    partition: dict[str, Any]
    record_count: int
    size_bytes: int
    schema_id: int
    stats: dict[int, ColumnStats] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "partition": self.partition,
            "record_count": self.record_count,
            "size_bytes": self.size_bytes,
            "schema_id": self.schema_id,
            "stats": {str(k): v.to_dict() for k, v in self.stats.items()},
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> DataFile:
        return DataFile(
            d["path"],
            dict(d["partition"]),
            int(d["record_count"]),
            int(d["size_bytes"]),
            int(d["schema_id"]),
            {int(k): ColumnStats.from_dict(v) for k, v in d.get("stats", {}).items()},
        )

    def __hash__(self) -> int:
        return hash(self.path)


ADDED = "added"
EXISTING = "existing"


@dataclass(frozen=True)
class ManifestEntry:
    status: str  # "added" by snapshot_id, or "existing" (carried forward)
    snapshot_id: int  # the snapshot that originally added the file
    file: DataFile

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "snapshot_id": self.snapshot_id, "file": self.file.to_dict()}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> ManifestEntry:
        return ManifestEntry(d["status"], int(d["snapshot_id"]), DataFile.from_dict(d["file"]))


@dataclass(frozen=True)
class Manifest:
    manifest_id: str
    entries: tuple[ManifestEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"manifest_id": self.manifest_id, "entries": [e.to_dict() for e in self.entries]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Manifest:
        return Manifest(d["manifest_id"], tuple(ManifestEntry.from_dict(e) for e in d["entries"]))


@dataclass(frozen=True)
class PartitionBound:
    field: str
    min: Any
    max: Any
    has_null: bool

    def to_dict(self) -> dict[str, Any]:
        return {"field": self.field, "min": self.min, "max": self.max, "has_null": self.has_null}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> PartitionBound:
        return PartitionBound(d["field"], d.get("min"), d.get("max"), bool(d["has_null"]))


@dataclass(frozen=True)
class ManifestRef:
    path: str
    added_snapshot_id: int  # snapshot that wrote this manifest
    file_count: int
    row_count: int
    data_bytes: int
    partition_bounds: tuple[PartitionBound, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "added_snapshot_id": self.added_snapshot_id,
            "file_count": self.file_count,
            "row_count": self.row_count,
            "data_bytes": self.data_bytes,
            "partition_bounds": [b.to_dict() for b in self.partition_bounds],
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> ManifestRef:
        return ManifestRef(
            d["path"],
            int(d["added_snapshot_id"]),
            int(d["file_count"]),
            int(d["row_count"]),
            int(d["data_bytes"]),
            tuple(PartitionBound.from_dict(b) for b in d.get("partition_bounds", [])),
        )


@dataclass(frozen=True)
class ManifestList:
    snapshot_id: int
    manifests: tuple[ManifestRef, ...]
    removed_files: tuple[str, ...] = ()  # files this snapshot removed, for diffs and conflicts

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "manifests": [m.to_dict() for m in self.manifests],
            "removed_files": list(self.removed_files),
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> ManifestList:
        return ManifestList(
            int(d["snapshot_id"]),
            tuple(ManifestRef.from_dict(m) for m in d["manifests"]),
            tuple(d.get("removed_files", ())),
        )


# Snapshots and table metadata ---------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: int
    parent_id: int | None
    sequence: int
    timestamp_ms: int
    operation: str
    schema_id: int
    manifest_list: str
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "parent_id": self.parent_id,
            "sequence": self.sequence,
            "timestamp_ms": self.timestamp_ms,
            "operation": self.operation,
            "schema_id": self.schema_id,
            "manifest_list": self.manifest_list,
            "summary": self.summary,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Snapshot:
        return Snapshot(
            int(d["snapshot_id"]),
            None if d.get("parent_id") is None else int(d["parent_id"]),
            int(d["sequence"]),
            int(d["timestamp_ms"]),
            d["operation"],
            int(d["schema_id"]),
            d["manifest_list"],
            dict(d.get("summary", {})),
        )


@dataclass(frozen=True)
class CommitInfo:
    """What the commit that produced a metadata version did."""

    operation: str
    commit_id: str
    snapshot_id: int | None
    timestamp_ms: int
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "commit_id": self.commit_id,
            "snapshot_id": self.snapshot_id,
            "timestamp_ms": self.timestamp_ms,
            "detail": self.detail,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> CommitInfo:
        return CommitInfo(
            d["operation"],
            d["commit_id"],
            d.get("snapshot_id"),
            int(d["timestamp_ms"]),
            dict(d.get("detail", {})),
        )


@dataclass(frozen=True)
class VersionPointer:
    version: int
    metadata: str
    commit_id: str
    parent_version: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "metadata": self.metadata,
            "commit_id": self.commit_id,
            "parent_version": self.parent_version,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> VersionPointer:
        return VersionPointer(
            int(d["version"]), d["metadata"], d["commit_id"], d.get("parent_version")
        )


@dataclass(frozen=True)
class TableMetadata:
    table_uuid: str
    version: int
    last_column_id: int
    current_schema_id: int
    schemas: tuple[Schema, ...]
    partition_spec: PartitionSpec
    current_snapshot_id: int | None
    snapshots: tuple[Snapshot, ...]
    snapshot_log: tuple[tuple[int, int], ...]  # (timestamp_ms, snapshot_id), in commit order
    schema_log: tuple[dict[str, Any], ...]
    properties: dict[str, str]
    last_commit: CommitInfo
    last_sequence: int = 0
    format: str = FORMAT

    # Lookups

    @property
    def schema(self) -> Schema:
        return self.schema_by_id(self.current_schema_id)

    def schema_by_id(self, schema_id: int) -> Schema:
        for s in self.schemas:
            if s.schema_id == schema_id:
                return s
        raise KeyError(f"no schema {schema_id}")

    def current_snapshot(self) -> Snapshot | None:
        if self.current_snapshot_id is None:
            return None
        return self.snapshot_by_id(self.current_snapshot_id)

    def snapshot_by_id(self, snapshot_id: int) -> Snapshot:
        for s in self.snapshots:
            if s.snapshot_id == snapshot_id:
                return s
        raise SnapshotNotFound(f"snapshot {snapshot_id} is not in table version {self.version}")

    def snapshot_as_of(self, timestamp_ms: int) -> Snapshot:
        """The snapshot that was current at ``timestamp_ms``."""
        found = None
        for ts, sid in self.snapshot_log:
            if ts <= timestamp_ms:
                found = sid
            else:
                break
        if found is None:
            raise SnapshotNotFound(f"no snapshot at or before {timestamp_ms}")
        return self.snapshot_by_id(found)

    def prop(self, key: str, default: int) -> int:
        return int(self.properties.get(key, default))

    def evolve(self, **changes: Any) -> TableMetadata:
        return replace(self, **changes)

    # JSON

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "table_uuid": self.table_uuid,
            "version": self.version,
            "last_column_id": self.last_column_id,
            "current_schema_id": self.current_schema_id,
            "schemas": [s.to_dict() for s in self.schemas],
            "partition_spec": self.partition_spec.to_dict(),
            "current_snapshot_id": self.current_snapshot_id,
            "snapshots": [s.to_dict() for s in self.snapshots],
            "snapshot_log": [{"timestamp_ms": t, "snapshot_id": s} for t, s in self.snapshot_log],
            "schema_log": list(self.schema_log),
            "properties": self.properties,
            "last_commit": self.last_commit.to_dict(),
            "last_sequence": self.last_sequence,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> TableMetadata:
        if d.get("format") != FORMAT:
            raise ValueError(f"unknown table format {d.get('format')!r}")
        return TableMetadata(
            table_uuid=d["table_uuid"],
            version=int(d["version"]),
            last_column_id=int(d["last_column_id"]),
            current_schema_id=int(d["current_schema_id"]),
            schemas=tuple(Schema.from_dict(s) for s in d["schemas"]),
            partition_spec=PartitionSpec.from_dict(d["partition_spec"]),
            current_snapshot_id=d.get("current_snapshot_id"),
            snapshots=tuple(Snapshot.from_dict(s) for s in d["snapshots"]),
            snapshot_log=tuple(
                (int(e["timestamp_ms"]), int(e["snapshot_id"])) for e in d["snapshot_log"]
            ),
            schema_log=tuple(d.get("schema_log", ())),
            properties={k: str(v) for k, v in d.get("properties", {}).items()},
            last_commit=CommitInfo.from_dict(d["last_commit"]),
            last_sequence=int(d.get("last_sequence", 0)),
        )
