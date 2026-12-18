"""Schema evolution by column id (DESIGN.md section 7.1).

A schema change is a metadata-only commit: it adds a schema with a new id and
makes it current. No data file is touched. Reads match file columns to the
schema by column id, so:

- ``add`` takes a fresh id from ``last_column_id``; old files read it as NULL;
- ``drop`` removes the id from the schema; its data stays in old files but no
  current read can see it, and a later ``add`` of the same name gets a new id,
  so the old values never come back;
- ``rename`` and ``reorder`` change names and order only;
- ``widen`` allows ``int -> long``, ``float -> double`` and
  ``decimal(p, s) -> decimal(p', s)`` with ``p' > p``;
- ``make_optional`` relaxes a required column.

Steps are applied to the base schema each time the commit is built, so a
rebased schema change is recomputed. A concurrent schema change is a conflict.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .. import conflicts
from .. import types as T
from ..commit import Change, ConcurrentCommit, Operation
from ..errors import SchemaError
from ..metadata import TableMetadata
from ..schema import Field, Schema

Step = tuple[Any, ...]


def apply_steps(meta: TableMetadata, steps: Sequence[Step]) -> tuple[Schema, list[str]]:
    """The schema that results from ``steps`` on ``meta``'s current schema."""
    fields = list(meta.schema.fields)
    next_id = meta.last_column_id
    notes: list[str] = []
    partition_sources = {pf.source_id for pf in meta.partition_spec.fields}

    def find(name: str) -> int:
        for i, f in enumerate(fields):
            if f.name == name:
                return i
        raise SchemaError(f"no column named {name!r}")

    def free(name: str) -> None:
        if not name or any(f.name == name for f in fields):
            raise SchemaError(f"column name {name!r} is empty or already used")

    for step in steps:
        kind = step[0]
        if kind == "add":
            _, name, ftype = step
            free(name)
            next_id += 1
            fields.append(Field(next_id, name, T.normalize(ftype), required=False))
            notes.append(f"add {name} {T.normalize(ftype)} (id {next_id})")
        elif kind == "drop":
            _, name = step
            i = find(name)
            if fields[i].id in partition_sources:
                raise SchemaError(f"cannot drop {name!r}: the partition spec uses it")
            if len(fields) == 1:
                raise SchemaError("cannot drop the last column")
            notes.append(f"drop {name} (id {fields[i].id})")
            del fields[i]
        elif kind == "rename":
            _, old, new = step
            i = find(old)
            free(new)
            f = fields[i]
            fields[i] = Field(f.id, new, f.type, f.required)
            notes.append(f"rename {old} to {new} (id {f.id})")
        elif kind == "widen":
            _, name, new_type = step
            i = find(name)
            f = fields[i]
            new_type = T.normalize(new_type)
            if not T.can_widen(f.type, new_type) or new_type == f.type:
                raise SchemaError(f"cannot change {name!r} from {f.type} to {new_type}")
            fields[i] = Field(f.id, f.name, new_type, f.required)
            notes.append(f"widen {name} {f.type} to {new_type} (id {f.id})")
        elif kind == "make_optional":
            _, name = step
            i = find(name)
            f = fields[i]
            fields[i] = Field(f.id, f.name, f.type, False)
            notes.append(f"make {name} optional (id {f.id})")
        elif kind == "reorder":
            _, names = step
            if sorted(names) != sorted(f.name for f in fields):
                raise SchemaError("reorder must list every column exactly once")
            fields = [fields[find(n)] for n in names]
            notes.append("reorder " + ", ".join(names))
        else:
            raise SchemaError(f"unknown schema change {kind!r}")
    new_id = max(s.schema_id for s in meta.schemas) + 1
    return Schema(new_id, tuple(fields)), notes


class SchemaChangeOp(Operation):
    name = "schema"

    def __init__(self, steps: Sequence[Step]):
        if not steps:
            raise SchemaError("no schema changes given")
        self.steps = [tuple(s) for s in steps]

    def validate(
        self, base: TableMetadata, latest: TableMetadata, concurrent: list[ConcurrentCommit]
    ) -> None:
        conflicts.check("schema", base=base, latest=latest, concurrent=concurrent)

    def build(self, base: TableMetadata) -> Change:
        schema, notes = apply_steps(base, self.steps)
        return Change(
            "schema",
            new_schema=schema,
            schema_changes=notes,
            creates_snapshot=False,
            detail={"changes": notes},
        )
