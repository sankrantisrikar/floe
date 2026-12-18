"""Floe's primitive types, their Arrow mapping, and the allowed widenings.

Types are plain strings in metadata: ``long``, ``timestamp``, ``decimal(10,2)``.
Nested types are not supported (see DESIGN.md, out of scope).
"""

from __future__ import annotations

import re

import pyarrow as pa

from .errors import SchemaError

PRIMITIVES: dict[str, pa.DataType] = {
    "boolean": pa.bool_(),
    "int": pa.int32(),
    "long": pa.int64(),
    "float": pa.float32(),
    "double": pa.float64(),
    "date": pa.date32(),
    "timestamp": pa.timestamp("us"),  # no zone; values are UTC by convention
    "string": pa.string(),
    "binary": pa.binary(),
}

_DECIMAL = re.compile(r"decimal\((\d+),(\d+)\)")

FLOATING = frozenset({"float", "double"})
INTEGRAL = frozenset({"int", "long"})


def parse_decimal(t: str) -> tuple[int, int] | None:
    m = _DECIMAL.fullmatch(t.replace(" ", ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def normalize(t: str) -> str:
    t = t.strip().lower()
    if t in PRIMITIVES:
        return t
    dec = parse_decimal(t)
    if dec and 1 <= dec[0] <= 38 and 0 <= dec[1] <= dec[0]:
        return f"decimal({dec[0]},{dec[1]})"
    raise SchemaError(f"unsupported type: {t!r}")


def to_arrow(t: str) -> pa.DataType:
    if t in PRIMITIVES:
        return PRIMITIVES[t]
    dec = parse_decimal(t)
    if dec:
        return pa.decimal128(*dec)
    raise SchemaError(f"unsupported type: {t!r}")


def from_arrow(at: pa.DataType) -> str:
    if pa.types.is_boolean(at):
        return "boolean"
    if pa.types.is_int8(at) or pa.types.is_int16(at) or pa.types.is_int32(at):
        return "int"
    if pa.types.is_int64(at):
        return "long"
    if pa.types.is_float32(at):
        return "float"
    if pa.types.is_float64(at):
        return "double"
    if pa.types.is_date32(at) or pa.types.is_date64(at):
        return "date"
    if pa.types.is_timestamp(at):
        return "timestamp"
    if pa.types.is_string(at) or pa.types.is_large_string(at):
        return "string"
    if pa.types.is_binary(at) or pa.types.is_large_binary(at):
        return "binary"
    if pa.types.is_decimal(at):
        return f"decimal({at.precision},{at.scale})"
    raise SchemaError(f"unsupported Arrow type: {at}")


def can_widen(old: str, new: str) -> bool:
    """True if every value of ``old`` is a value of ``new`` with the same order."""
    if old == new:
        return True
    if (old, new) in {("int", "long"), ("float", "double")}:
        return True
    a, b = parse_decimal(old), parse_decimal(new)
    return bool(a and b and b[1] == a[1] and b[0] > a[0])


def has_order_stats(t: str) -> bool:
    """Whether min/max stats are kept for this type."""
    return t != "binary"
