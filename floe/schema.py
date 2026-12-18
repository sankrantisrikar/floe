"""Schemas whose columns are identified by id, not by name.

Every column gets an id from the table's ``last_column_id`` counter, once, and
it is never reused. Data files store the id as a Parquet field id, and reads
match file columns to schema columns by id only (DESIGN.md section 7.1).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import pyarrow as pa

from . import types as T
from .errors import SchemaError

FIELD_ID_KEY = b"PARQUET:field_id"


@dataclass(frozen=True)
class Field:
    id: int
    name: str
    type: str
    required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "type": self.type, "required": self.required}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Field:
        return Field(int(d["id"]), d["name"], d["type"], bool(d.get("required", False)))

    def to_arrow(self) -> pa.Field:
        return pa.field(
            self.name,
            T.to_arrow(self.type),
            nullable=not self.required,
            metadata={FIELD_ID_KEY: str(self.id).encode()},
        )


@dataclass(frozen=True)
class Schema:
    schema_id: int
    fields: tuple[Field, ...]

    def __post_init__(self) -> None:
        names = [f.name for f in self.fields]
        ids = [f.id for f in self.fields]
        if len(set(names)) != len(names):
            raise SchemaError(f"duplicate column names in {names}")
        if len(set(ids)) != len(ids):
            raise SchemaError(f"duplicate column ids in {ids}")
        for f in self.fields:
            if not f.name:
                raise SchemaError("empty column name")
            T.normalize(f.type)

    @staticmethod
    def of(fields: Iterable[Field], schema_id: int = 0) -> Schema:
        return Schema(schema_id, tuple(fields))

    @property
    def names(self) -> list[str]:
        return [f.name for f in self.fields]

    @property
    def max_id(self) -> int:
        return max((f.id for f in self.fields), default=0)

    def by_id(self, fid: int) -> Field:
        for f in self.fields:
            if f.id == fid:
                return f
        raise SchemaError(f"no column with id {fid}")

    def find_id(self, fid: int) -> Field | None:
        for f in self.fields:
            if f.id == fid:
                return f
        return None

    def by_name(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise SchemaError(f"no column named {name!r}")

    def find_name(self, name: str) -> Field | None:
        for f in self.fields:
            if f.name == name:
                return f
        return None

    def to_arrow(self) -> pa.Schema:
        return pa.schema([f.to_arrow() for f in self.fields])

    def select(self, names: Iterable[str]) -> Schema:
        """The same schema id, restricted to ``names``, in the order given."""
        return Schema(self.schema_id, tuple(self.by_name(n) for n in names))

    def select_ids(self, ids: Iterable[int]) -> Schema:
        """Restricted to column ids, in schema order."""
        keep = set(ids)
        return Schema(self.schema_id, tuple(f for f in self.fields if f.id in keep))

    def empty_table(self) -> pa.Table:
        return self.to_arrow().empty_table()

    def to_dict(self) -> dict[str, Any]:
        return {"schema_id": self.schema_id, "fields": [f.to_dict() for f in self.fields]}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Schema:
        return Schema(int(d["schema_id"]), tuple(Field.from_dict(f) for f in d["fields"]))

    @staticmethod
    def from_arrow(schema: pa.Schema, schema_id: int = 0, first_id: int = 1) -> Schema:
        """Build a new schema, assigning fresh ids in column order."""
        return Schema(
            schema_id,
            tuple(
                Field(first_id + i, f.name, T.from_arrow(f.type), required=not f.nullable)
                for i, f in enumerate(schema)
            ),
        )


def field_id_of(f: pa.Field) -> int | None:
    if f.metadata and FIELD_ID_KEY in f.metadata:
        return int(f.metadata[FIELD_ID_KEY])
    return None


def conform(data: pa.Table, schema: Schema) -> pa.Table:
    """Match incoming columns to the schema by name, cast them, and attach field ids.

    Missing optional columns become nulls. Missing required columns, unknown
    columns, nulls in required columns and lossy casts are errors.
    """
    names = set(data.column_names)
    unknown = names - set(schema.names)
    if unknown:
        raise SchemaError(f"columns not in table schema: {sorted(unknown)}")
    n = data.num_rows
    arrays = []
    for f in schema.fields:
        target = T.to_arrow(f.type)
        if f.name in names:
            col = data.column(f.name)
            if col.type != target:
                try:
                    col = col.cast(target)
                except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError) as e:
                    raise SchemaError(
                        f"column {f.name!r}: cannot cast {col.type} to {target}: {e}"
                    ) from e
        else:
            if f.required:
                raise SchemaError(f"required column {f.name!r} is missing")
            col = pa.chunked_array([pa.nulls(n, target)], type=target)
        if f.required and col.null_count:
            raise SchemaError(f"required column {f.name!r} has {col.null_count} nulls")
        arrays.append(col)
    return pa.Table.from_arrays(arrays, schema=schema.to_arrow())
