"""Read-only views of a table for tools and the dashboard.

Everything here is derived from the metadata files; nothing writes. The API
serializes these results as they are, so it holds no table logic of its own.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .errors import NotFound
from .log import latest_version, load_version, read_manifest, read_manifest_list
from .metadata import DataFile, Snapshot, TableMetadata
from .store.base import ObjectStore
from .table import Table


def live_entries(table: Table, snapshot: Snapshot) -> list[tuple[DataFile, int]]:
    """``(file, snapshot that added it)`` for every file in ``snapshot``."""
    env = table.env
    out = []
    for ref in read_manifest_list(env, snapshot.manifest_list).manifests:
        for e in read_manifest(env, ref.path).entries:
            out.append((e.file, e.snapshot_id))
    return out


def _snapshot(table: Table, snapshot_id: int | None) -> Snapshot | None:
    meta = table.metadata
    if snapshot_id is None:
        return meta.current_snapshot()
    return meta.snapshot_by_id(snapshot_id)


def _partition_label(f: DataFile) -> str:
    if not f.partition:
        return "(unpartitioned)"
    return "/".join(f"{k}={'null' if v is None else v}" for k, v in f.partition.items())


def file_layout(table: Table, snapshot_id: int | None = None) -> dict[str, Any]:
    """Files of a snapshot grouped by partition, with sizes and row counts."""
    snap = _snapshot(table, snapshot_id)
    if snap is None:
        return {"snapshot_id": None, "partitions": [], "files": 0, "rows": 0, "bytes": 0}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f, added_by in live_entries(table, snap):
        groups[_partition_label(f)].append(
            {
                "path": f.path,
                "rows": f.record_count,
                "bytes": f.size_bytes,
                "added_snapshot_id": added_by,
                "schema_id": f.schema_id,
            }
        )
    parts = []
    for label in sorted(groups):
        files = sorted(groups[label], key=lambda x: x["path"])
        parts.append(
            {
                "partition": label,
                "files": files,
                "rows": sum(x["rows"] for x in files),
                "bytes": sum(x["bytes"] for x in files),
            }
        )
    return {
        "snapshot_id": snap.snapshot_id,
        "partitions": parts,
        "files": sum(len(p["files"]) for p in parts),
        "rows": sum(p["rows"] for p in parts),
        "bytes": sum(p["bytes"] for p in parts),
    }


def diff(table: Table, from_id: int, to_id: int) -> dict[str, Any]:
    """Files and rows added and removed between two snapshots."""
    a = {f.path: f for f, _ in live_entries(table, table.metadata.snapshot_by_id(from_id))}
    b = {f.path: f for f, _ in live_entries(table, table.metadata.snapshot_by_id(to_id))}
    added = [b[p] for p in sorted(set(b) - set(a))]
    removed = [a[p] for p in sorted(set(a) - set(b))]
    return {
        "from": from_id,
        "to": to_id,
        "added_files": [_file_dict(f) for f in added],
        "removed_files": [_file_dict(f) for f in removed],
        "added_rows": sum(f.record_count for f in added),
        "removed_rows": sum(f.record_count for f in removed),
        "unchanged_files": len(set(a) & set(b)),
    }


def _file_dict(f: DataFile) -> dict[str, Any]:
    return {
        "path": f.path,
        "partition": _partition_label(f),
        "rows": f.record_count,
        "bytes": f.size_bytes,
    }


def snapshots(table: Table) -> list[dict[str, Any]]:
    meta = table.metadata
    return [
        {
            "snapshot_id": s.snapshot_id,
            "parent_id": s.parent_id,
            "sequence": s.sequence,
            "timestamp_ms": s.timestamp_ms,
            "operation": s.operation,
            "schema_id": s.schema_id,
            "summary": s.summary,
            "current": s.snapshot_id == meta.current_snapshot_id,
        }
        for s in meta.snapshots
    ]


def history(table: Table, limit: int = 500) -> list[dict[str, Any]]:
    """One entry per table version, newest last: what each commit did.

    Versions whose metadata file was removed by orphan cleanup are listed with
    ``"metadata": "deleted"``; their pointers stay in ``log/``.
    """
    env = table.env
    v = latest_version(env, table.version)
    out = []
    for version in range(max(1, v - limit + 1), v + 1):
        try:
            m: TableMetadata = load_version(env, version)
        except NotFound:
            out.append({"version": version, "metadata": "deleted"})
            continue
        c = m.last_commit
        out.append(
            {
                "version": version,
                "operation": c.operation,
                "commit_id": c.commit_id,
                "snapshot_id": c.snapshot_id,
                "timestamp_ms": c.timestamp_ms,
                "detail": c.detail,
                "schema_id": m.current_schema_id,
            }
        )
    return out


def schemas(table: Table) -> dict[str, Any]:
    meta = table.metadata
    return {
        "current_schema_id": meta.current_schema_id,
        "last_column_id": meta.last_column_id,
        "schemas": [s.to_dict() for s in meta.schemas],
        "log": list(meta.schema_log),
        "partition_spec": [
            {
                "name": pf.name,
                "transform": pf.transform,
                "source_id": pf.source_id,
                "source": (meta.schema.find_id(pf.source_id) or _gone(pf.source_id)).name,
            }
            for pf in meta.partition_spec.fields
        ],
    }


class _gone:
    def __init__(self, fid: int):
        self.name = f"(dropped column {fid})"


def storage(store: ObjectStore) -> dict[str, Any]:
    """Bytes and object counts under each top-level prefix."""
    out: dict[str, Any] = {}
    for prefix in ("data/", "metadata/", "log/", "inflight/"):
        objs = store.list(prefix)
        out[prefix.rstrip("/")] = {"objects": len(objs), "bytes": sum(o.size for o in objs)}
    data = out["data"]["bytes"]
    meta = out["metadata"]["bytes"] + out["log"]["bytes"]
    out["metadata_share_of_data"] = (meta / data) if data else None
    return out


def summary(table: Table) -> dict[str, Any]:
    meta = table.refresh()
    snap = meta.current_snapshot()
    return {
        "table_uuid": meta.table_uuid,
        "version": meta.version,
        "snapshots": len(meta.snapshots),
        "current_snapshot_id": meta.current_snapshot_id,
        "schema_id": meta.current_schema_id,
        "columns": meta.schema.names,
        "partition_spec": [
            f"{pf.transform}({(meta.schema.find_id(pf.source_id) or _gone(pf.source_id)).name})"
            for pf in meta.partition_spec.fields
        ],
        "files": (snap.summary.get("total_files", 0) if snap else 0),
        "rows": (snap.summary.get("total_rows", 0) if snap else 0),
        "bytes": (snap.summary.get("total_bytes", 0) if snap else 0),
        "storage": storage(table.env.raw_store),
    }
