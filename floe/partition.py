"""Hidden partitioning: partition values are derived from source columns by transforms.

Users filter on the source column; the planner projects the predicate onto the
partition (Iceberg spec, "Partitioning" [1]). Transforms:

- ``identity``: the value itself
- ``year``: int year; ``month``: string ``YYYY-MM``; ``day``: date
- ``bucket[N]``: CRC32 of the encoded value, modulo N
- ``truncate[W]``: ints rounded down to a multiple of W; strings cut to W characters
"""

from __future__ import annotations

import datetime as dt
import json
import re
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from . import values
from .errors import SchemaError
from .schema import Schema

_ARG = re.compile(r"(bucket|truncate)\[(\d+)\]")
_TIME_TYPES = ("date", "timestamp")


def parse_transform(s: str) -> tuple[str, int | None]:
    if s in ("identity", "year", "month", "day"):
        return s, None
    m = _ARG.fullmatch(s)
    if m and int(m.group(2)) > 0:
        return m.group(1), int(m.group(2))
    raise SchemaError(f"unknown partition transform {s!r}")


def result_type(transform: str, source_type: str) -> str:
    name, _ = parse_transform(transform)
    if name == "identity" or name == "truncate":
        return source_type
    if name == "year" or name == "bucket":
        return "int"
    if name == "month":
        return "string"
    if name == "day":
        return "date"
    raise AssertionError(name)


def check_transform(transform: str, source_type: str) -> None:
    name, _ = parse_transform(transform)
    if name in ("year", "month", "day") and source_type not in _TIME_TYPES:
        raise SchemaError(f"{transform} needs a date or timestamp column, got {source_type}")
    if name == "truncate" and source_type not in ("int", "long", "string"):
        raise SchemaError(f"truncate needs an int, long or string column, got {source_type}")
    if source_type in ("float", "double") and name != "bucket":
        raise SchemaError("partitioning on floating point values is not supported")


def apply(transform: str, source_type: str, v: Any) -> Any:
    if v is None:
        return None
    name, arg = parse_transform(transform)
    if name == "identity":
        return v
    if name == "day":
        return v.date() if isinstance(v, dt.datetime) else v
    if name == "month":
        return f"{v.year:04d}-{v.month:02d}"
    if name == "year":
        return v.year
    if name == "bucket":
        canon = json.dumps(values.encode(source_type, v)).encode()
        return zlib.crc32(canon) % arg
    if name == "truncate":
        if isinstance(v, str):
            return v[:arg]
        return v - (v % arg)
    raise AssertionError(name)


@dataclass(frozen=True)
class PartitionField:
    source_id: int
    transform: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        return {"source_id": self.source_id, "transform": self.transform, "name": self.name}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> PartitionField:
        return PartitionField(int(d["source_id"]), d["transform"], d["name"])


@dataclass(frozen=True)
class PartitionSpec:
    spec_id: int
    fields: tuple[PartitionField, ...] = ()

    @property
    def is_unpartitioned(self) -> bool:
        return not self.fields

    def to_dict(self) -> dict[str, Any]:
        return {"spec_id": self.spec_id, "fields": [f.to_dict() for f in self.fields]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> PartitionSpec:
        return PartitionSpec(
            int(d["spec_id"]), tuple(PartitionField.from_dict(f) for f in d["fields"])
        )

    @staticmethod
    def build(schema: Schema, partition_by: Iterable[tuple[str, str]] | None) -> PartitionSpec:
        """``partition_by`` is a list of ``(column_name, transform)`` pairs."""
        fields = []
        for col, transform in partition_by or ():
            src = schema.by_name(col)
            check_transform(transform, src.type)
            name = col if transform == "identity" else f"{col}_{parse_transform(transform)[0]}"
            fields.append(PartitionField(src.id, transform, name))
        if len({f.name for f in fields}) != len(fields):
            raise SchemaError("duplicate partition field names")
        return PartitionSpec(0, tuple(fields))

    def field_types(self, schema: Schema) -> dict[str, str]:
        return {
            f.name: result_type(f.transform, schema.by_id(f.source_id).type) for f in self.fields
        }

    def path_for(self, partition: dict[str, Any]) -> str:
        """Directory for a partition tuple of encoded values, e.g. ``pickup_ts_day=2026-03-01``."""
        parts = []
        for f in self.fields:
            v = partition.get(f.name)
            parts.append(f"{f.name}={'__null__' if v is None else quote(str(v), safe='')}")
        return "/".join(parts)
