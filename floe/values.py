"""Encoding of typed values in JSON metadata (stats bounds and partition values).

Encodings are chosen so the JSON stays readable: dates and timestamps are ISO
strings, decimals are strings, binary is hex.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from typing import Any

from .types import parse_decimal


def encode(t: str, v: Any) -> Any:
    if v is None:
        return None
    if t == "date":
        return v.isoformat()
    if t == "timestamp":
        return v.isoformat(timespec="microseconds")
    if t == "binary":
        return bytes(v).hex()
    if parse_decimal(t):
        return str(v)
    if t in ("float", "double"):
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return repr(f)  # "nan", "inf", "-inf": JSON has no literal for these
        return f
    return v


def decode(t: str, x: Any) -> Any:
    if x is None:
        return None
    if t == "date":
        return dt.date.fromisoformat(x)
    if t == "timestamp":
        return dt.datetime.fromisoformat(x)
    if t == "binary":
        return bytes.fromhex(x)
    if parse_decimal(t):
        return Decimal(x)
    if t in ("float", "double"):
        return float(x)
    return x
