"""Scan planning: decide which data files a filtered read must open (DESIGN.md 7.3).

The filter is bound to the scan schema and put in negation normal form, so
every leaf can be judged on its own. One evaluator answers "could any row in
this range of values make the filter TRUE?" over three kinds of input:

1. a manifest's partition bounds (from the manifest list),
2. a file's exact partition values,
3. a file's per-column min, max, null and NaN counts.

The answer is conservative: when the metadata cannot rule a file out, the file
is kept. Skipping a file is only allowed when no row in it can match; the
pruning property test (property 8) checks exactly that against the data.

For stages 1 and 2 the filter is first projected onto the partition spec: a
predicate on a source column becomes a weaker predicate on each partition
field derived from it (``pickup_ts >= 2026-03-02 10:00`` becomes
``pickup_ts_day >= 2026-03-02``). Every row that satisfies the original
satisfies the projection, so pruning on the projection is safe.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import partition as P
from . import values
from .env import Env
from .expr import (
    FALSE,
    TRUE,
    And,
    Cmp,
    Const,
    Expr,
    In,
    IsNull,
    Or,
    PartRef,
    Ref,
    bind,
    nnf,
    simplify,
)
from .log import read_manifest, read_manifest_list
from .metadata import DataFile, ManifestRef, Snapshot, TableMetadata
from .partition import PartitionSpec
from .schema import Schema

# Value ranges -----------------------------------------------------------------


@dataclass(frozen=True)
class Range:
    """What metadata says about one column (or partition field) in a file or manifest.

    ``lo`` and ``hi`` bound every non-null, non-NaN value; None means unbounded.
    ``has_values``: there may be a non-null, non-NaN value.
    """

    lo: Any = None
    hi: Any = None
    has_values: bool = True
    has_null: bool = True
    all_null: bool = False
    has_nan: bool = False


UNKNOWN = Range(has_nan=True)


def stats_range(f: DataFile, ref: Ref) -> Range:
    st = f.stats.get(ref.id)
    if st is None:
        return UNKNOWN  # no stats for this column: assume anything
    n = f.record_count
    nans = st.nans or 0
    comparable = n - st.nulls - nans
    return Range(
        lo=values.decode(ref.type, st.min),
        hi=values.decode(ref.type, st.max),
        has_values=comparable > 0,
        has_null=st.nulls > 0,
        all_null=st.nulls >= n,
        has_nan=nans > 0,
    )


def value_range(v: Any) -> Range:
    if v is None:
        return Range(has_values=False, has_null=True, all_null=True)
    return Range(lo=v, hi=v, has_values=True, has_null=False)


def bound_range(b: Any, ptype: str) -> Range:
    lo, hi = values.decode(ptype, b.min), values.decode(ptype, b.max)
    present = lo is not None
    return Range(lo=lo, hi=hi, has_values=present, has_null=b.has_null, all_null=not present)


# The evaluator ----------------------------------------------------------------

Lookup = Callable[[Any], Range]


def _fmt(v: Any) -> str:
    return str(v)


def may_match(e: Expr, lookup: Lookup) -> tuple[bool, str | None]:
    """Whether a row described by ``lookup`` could make NNF expression ``e`` TRUE.

    Returns ``(False, reason)`` only when that is impossible.
    """
    if isinstance(e, Const):
        return (True, None) if e.value else (False, "filter is always false")
    if isinstance(e, And):
        ok, why = may_match(e.a, lookup)
        if not ok:
            return ok, why
        return may_match(e.b, lookup)
    if isinstance(e, Or):
        ok1, why1 = may_match(e.a, lookup)
        if ok1:
            return True, None
        ok2, why2 = may_match(e.b, lookup)
        if ok2:
            return True, None
        return False, f"{why1}; and {why2}"
    if isinstance(e, IsNull):
        r = lookup(e.term)
        if e.negated:
            if r.all_null:
                return False, f"{e.term} is null in every row"
            return True, None
        if not r.has_null:
            return False, f"{e.term} has no nulls"
        return True, None

    r = lookup(e.term)
    name = str(e.term)
    if r.has_nan:
        return True, None  # NaN sorts above every value; stats cannot rule it out
    if not r.has_values:
        return False, f"{name} has no non-null values"
    lo, hi = r.lo, r.hi
    if isinstance(e, In):
        vals = e.values
        if e.negated:
            if lo is not None and lo == hi and lo in vals:
                return False, f"every {name} is {_fmt(lo)}, which is in the list"
            return True, None
        inside = [v for v in vals if (lo is None or lo <= v) and (hi is None or v <= hi)]
        if not inside:
            return False, f"no listed value is in {name} range [{_fmt(lo)}, {_fmt(hi)}]"
        return True, None
    assert isinstance(e, Cmp)
    v, op = e.value, e.op
    if op == "=":
        if lo is not None and v < lo:
            return False, f"{name} = {_fmt(v)} is below min {_fmt(lo)}"
        if hi is not None and v > hi:
            return False, f"{name} = {_fmt(v)} is above max {_fmt(hi)}"
    elif op == "!=":
        if lo is not None and lo == hi == v:
            return False, f"every {name} equals {_fmt(v)}"
    elif op == "<":
        if lo is not None and not lo < v:
            return False, f"min {name} {_fmt(lo)} is not < {_fmt(v)}"
    elif op == "<=":
        if lo is not None and not lo <= v:
            return False, f"min {name} {_fmt(lo)} is not <= {_fmt(v)}"
    elif op == ">":
        if hi is not None and not hi > v:
            return False, f"max {name} {_fmt(hi)} is not > {_fmt(v)}"
    elif op == ">=":
        if hi is not None and not hi >= v:
            return False, f"max {name} {_fmt(hi)} is not >= {_fmt(v)}"
    return True, None


# Projection onto partitions -----------------------------------------------------

_MONOTONE = ("year", "month", "day", "truncate")
_INCLUSIVE = {"=": "=", "<": "<=", "<=": "<=", ">": ">=", ">=": ">="}


def _project_leaf(e: Expr, pf: P.PartitionField, src_type: str, ptype: str) -> Expr | None:
    term = PartRef(pf.name, ptype)
    name, _ = P.parse_transform(pf.transform)

    def t(v: Any) -> Any:
        return P.apply(pf.transform, src_type, v)

    if isinstance(e, IsNull):
        return IsNull(term, e.negated)  # transforms map null to null and only null
    if name == "identity":
        if isinstance(e, Cmp):
            return Cmp(term, e.op, e.value)
        return In(term, e.values, e.negated)
    if isinstance(e, In):
        if e.negated:
            return None
        return In(term, tuple(dict.fromkeys(t(v) for v in e.values)))
    assert isinstance(e, Cmp)
    if name == "bucket":
        return Cmp(term, "=", t(e.value)) if e.op == "=" else None
    if name in _MONOTONE and e.op in _INCLUSIVE:
        # Non-decreasing transform: a <= b implies t(a) <= t(b), so strict
        # bounds weaken to inclusive ones on the transformed value.
        return Cmp(term, _INCLUSIVE[e.op], t(e.value))
    return None


def project(e: Expr, spec: PartitionSpec, schema: Schema) -> Expr:
    """An expression over partition fields implied by NNF expression ``e``."""
    if spec.is_unpartitioned:
        return TRUE
    if isinstance(e, Const):
        return e
    if isinstance(e, And):
        return simplify(And(project(e.a, spec, schema), project(e.b, spec, schema)))
    if isinstance(e, Or):
        return simplify(Or(project(e.a, spec, schema), project(e.b, spec, schema)))
    ref = e.term
    out: Expr = TRUE
    for pf in spec.fields:
        if pf.source_id != ref.id:
            continue
        src = schema.find_id(pf.source_id)
        if src is None:
            continue
        ptype = P.result_type(pf.transform, src.type)
        leaf = _project_leaf(e, pf, src.type, ptype)
        if leaf is not None:
            out = leaf if out == TRUE else And(out, leaf)
    return out


# The plan --------------------------------------------------------------------------


@dataclass
class Skip:
    stage: str  # "manifest", "partition" or "stats"
    path: str
    reason: str
    files: int
    rows: int
    bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "path": self.path,
            "reason": self.reason,
            "files": self.files,
            "rows": self.rows,
            "bytes": self.bytes,
        }


@dataclass
class ScanPlan:
    snapshot_id: int | None
    schema: Schema
    filter: Expr  # bound, NNF, simplified; DuckDB evaluates it on the planned files
    partition_filter: Expr
    pruning: bool
    files: list[DataFile] = field(default_factory=list)
    skipped: list[Skip] = field(default_factory=list)
    manifests_total: int = 0
    manifests_kept: int = 0
    files_total: int = 0
    files_after_manifests: int = 0
    files_after_partition: int = 0
    files_after_stats: int = 0
    rows_total: int = 0
    rows_planned: int = 0
    bytes_total: int = 0
    bytes_planned: int = 0
    planning_ms: float = 0.0

    @property
    def files_skipped(self) -> int:
        return self.files_total - self.files_after_stats

    def summary(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "filter": str(self.filter),
            "partition_filter": str(self.partition_filter),
            "pruning": self.pruning,
            "manifests_total": self.manifests_total,
            "manifests_kept": self.manifests_kept,
            "files_total": self.files_total,
            "files_after_manifests": self.files_after_manifests,
            "files_after_partition": self.files_after_partition,
            "files_after_stats": self.files_after_stats,
            "rows_total": self.rows_total,
            "rows_planned": self.rows_planned,
            "bytes_total": self.bytes_total,
            "bytes_planned": self.bytes_planned,
            "planning_ms": round(self.planning_ms, 3),
        }

    def to_dict(self, max_skips: int = 200) -> dict[str, Any]:
        d = self.summary()
        d["files"] = [f.path for f in self.files]
        d["skipped"] = [s.to_dict() for s in self.skipped[:max_skips]]
        d["skipped_truncated"] = len(self.skipped) > max_skips
        return d


def plan_scan(
    env: Env,
    meta: TableMetadata,
    snapshot: Snapshot | None,
    schema: Schema,
    filter: Expr | str | None = None,
    *,
    prune: bool = True,
) -> ScanPlan:
    t0 = time.perf_counter()
    bound = simplify(nnf(bind(filter, schema)))
    spec = meta.partition_spec
    pfilter = project(bound, spec, schema) if prune else TRUE
    plan = ScanPlan(snapshot.snapshot_id if snapshot else None, schema, bound, pfilter, prune)
    if snapshot is None:
        plan.planning_ms = (time.perf_counter() - t0) * 1000
        return plan

    ptypes: dict[str, str] = {}
    for pf in spec.fields:
        src = schema.find_id(pf.source_id)
        if src is not None:
            ptypes[pf.name] = P.result_type(pf.transform, src.type)

    def unknown(_: Any) -> Range:
        return UNKNOWN

    refs: tuple[ManifestRef, ...] = read_manifest_list(env, snapshot.manifest_list).manifests
    plan.manifests_total = len(refs)
    always_false = bound == FALSE
    for mref in refs:
        plan.files_total += mref.file_count
        plan.rows_total += mref.row_count
        plan.bytes_total += mref.data_bytes
        if prune:
            if always_false:
                ok, why = False, "filter is always false"
            else:
                bounds = {b.field: b for b in mref.partition_bounds}

                def by_bound(term: Any, bounds: dict = bounds) -> Range:
                    b = bounds.get(term.name)
                    return UNKNOWN if b is None else bound_range(b, term.type)

                ok, why = may_match(pfilter, by_bound if bounds else unknown)
            if not ok:
                plan.skipped.append(
                    Skip(
                        "manifest",
                        mref.path,
                        why or "",
                        mref.file_count,
                        mref.row_count,
                        mref.data_bytes,
                    )
                )
                continue
        plan.manifests_kept += 1
        plan.files_after_manifests += mref.file_count
        for entry in read_manifest(env, mref.path).entries:
            f = entry.file
            if prune:

                def by_value(term: Any, f: DataFile = f) -> Range:
                    if term.name not in f.partition:
                        return UNKNOWN
                    return value_range(values.decode(term.type, f.partition[term.name]))

                ok, why = (
                    may_match(pfilter, by_value) if not spec.is_unpartitioned else (True, None)
                )
                if not ok:
                    plan.skipped.append(
                        Skip("partition", f.path, why or "", 1, f.record_count, f.size_bytes)
                    )
                    continue
                plan.files_after_partition += 1

                def by_stats(term: Any, f: DataFile = f) -> Range:
                    return stats_range(f, term) if isinstance(term, Ref) else UNKNOWN

                ok, why = may_match(bound, by_stats)
                if not ok:
                    plan.skipped.append(
                        Skip("stats", f.path, why or "", 1, f.record_count, f.size_bytes)
                    )
                    continue
            else:
                plan.files_after_partition += 1
            plan.files_after_stats += 1
            plan.rows_planned += f.record_count
            plan.bytes_planned += f.size_bytes
            plan.files.append(f)
    plan.planning_ms = (time.perf_counter() - t0) * 1000
    return plan


def file_may_match(f: DataFile, e: Expr, meta: TableMetadata, schema: Schema) -> bool:
    """For conflict checks: could file ``f`` hold a row matching bound NNF ``e``?"""
    spec = meta.partition_spec
    pfilter = project(e, spec, schema)

    def by_value(term: Any) -> Range:
        if term.name not in f.partition:
            return UNKNOWN
        return value_range(values.decode(term.type, f.partition[term.name]))

    if not spec.is_unpartitioned and not may_match(pfilter, by_value)[0]:
        return False

    def by_stats(term: Any) -> Range:
        return stats_range(f, term) if isinstance(term, Ref) else UNKNOWN

    return may_match(e, by_stats)[0]


__all__ = ["ScanPlan", "Skip", "plan_scan", "file_may_match", "may_match", "project", "Range"]
