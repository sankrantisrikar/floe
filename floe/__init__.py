"""Floe: atomic tables on plain files."""

from .clock import LogicalClock, SystemClock
from .errors import (
    AmbiguousError,
    CommitConflict,
    CommitFenced,
    Crash,
    FloeError,
    NotFound,
    NothingToCommit,
    SchemaError,
    SnapshotNotFound,
    TableExists,
    TableNotFound,
    TransientError,
)
from .expr import ExprError, col, parse
from .plan import ScanPlan
from .schema import Field, Schema
from .store import Fault, LocalStore, SimStore
from .table import Scan, Table

__version__ = "0.1.0"

__all__ = [
    "AmbiguousError",
    "CommitConflict",
    "CommitFenced",
    "Crash",
    "Fault",
    "ExprError",
    "Field",
    "FloeError",
    "LocalStore",
    "LogicalClock",
    "NothingToCommit",
    "NotFound",
    "Scan",
    "ScanPlan",
    "Schema",
    "SchemaError",
    "SimStore",
    "SnapshotNotFound",
    "SystemClock",
    "Table",
    "TableExists",
    "TableNotFound",
    "TransientError",
    "col",
    "parse",
]
