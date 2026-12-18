"""Property 8: pruning soundness.

Hypothesis builds a random table (random rows, random partition spec, several
appends so there are several files and manifests) and a random filter. Then:

- a scan with pruning returns the same rows as a scan without pruning, and
  both equal the oracle's evaluation of the filter over every row;
- a scan without pruning plans every file;
- every file the planner skipped really holds no matching row (checked by
  reading the file and evaluating the filter in plain Python), whichever
  stage skipped it.

The oracle evaluator (``predicates.py``) shares no code with Floe's planner
or with DuckDB.
"""

from __future__ import annotations

import tempfile
from collections import Counter

import pytest
from hypothesis import event, given
from hypothesis import strategies as st

from floe import LocalStore, SimStore, Table
from floe.io import read_data_file
from floe.log import read_manifest, read_manifest_list

from conftest import TRIPS_SCHEMA, count_examples
from oracle import canon
from predicates import matches_py, predicates, row_values

pytestmark = pytest.mark.prop(8)

COLUMNS = ["trip_id", "pickup_ts", "zone", "fare"]

SPECS = [
    [],
    [("pickup_ts", "day")],
    [("pickup_ts", "month")],
    [("zone", "identity")],
    [("trip_id", "bucket[4]")],
    [("trip_id", "truncate[50]")],
    [("zone", "truncate[2]")],
    [("pickup_ts", "day"), ("zone", "bucket[3]")],
    [("pickup_ts", "year"), ("trip_id", "truncate[100]")],
]


def build(store, spec, batches, split):
    t = Table.create(store, TRIPS_SCHEMA, partition_by=spec, seed=7)
    rows, next_id = [], 0
    for values in batches:
        batch = []
        for v in values:
            batch.append({"trip_id": next_id, **v})
            next_id += 1
        if batch:
            t.append(batch, max_rows_per_file=split)
            rows.extend(batch)
    return t, rows


def every_file(t: Table) -> dict[str, object]:
    snap = t.current_snapshot()
    out = {}
    if snap is None:
        return out
    for ref in read_manifest_list(t.env, snap.manifest_list).manifests:
        for e in read_manifest(t.env, ref.path).entries:
            out[e.file.path] = (ref.path, e.file)
    return out


def check(t: Table, rows, pred):
    expr = pred.floe()
    expected = canon([r for r in rows if matches_py(pred, r)], COLUMNS)

    on = t.scan(filter=expr)
    off = t.scan(filter=expr, prune=False)
    got_on = canon(on.to_arrow().to_pylist(), COLUMNS)
    got_off = canon(off.to_arrow().to_pylist(), COLUMNS)
    assert got_off == expected, f"no-pruning scan disagrees with the oracle for {pred!r}"
    assert got_on == expected, f"pruned scan lost or added rows for {pred!r}"

    files = every_file(t)
    assert {f.path for f in off.plan().files} == set(files)
    plan = on.plan()
    assert plan.files_total == len(files)
    assert plan.files_after_stats == len(plan.files)
    assert (
        plan.files_total
        >= plan.files_after_manifests
        >= plan.files_after_partition
        >= plan.files_after_stats
    )

    # Every skipped file, at every stage, holds no matching row.
    kept = {f.path for f in plan.files}
    skipped_manifests = {s.path for s in plan.skipped if s.stage == "manifest"}
    skipped_files = {s.path for s in plan.skipped if s.stage != "manifest"}
    for path, (mpath, _f) in files.items():
        if path in kept:
            continue
        assert path in skipped_files or mpath in skipped_manifests
        data = read_data_file(t.env, path, t.schema).to_pylist()
        hits = [r for r in data if matches_py(pred, r)]
        assert not hits, f"planner skipped {path} but it holds {len(hits)} matching rows"
    assert all(s.reason for s in plan.skipped)

    skipped = plan.files_total - plan.files_after_stats
    event(f"files skipped: {'none' if skipped == 0 else 'all' if not plan.files else 'some'}")
    for stage in ("manifest", "partition", "stats"):
        if any(s.stage == stage for s in plan.skipped):
            event(f"skipped at {stage}")
    count_examples(8)


batches = st.lists(st.lists(row_values(), max_size=30), min_size=1, max_size=6)


@given(
    spec=st.sampled_from(SPECS),
    batches=batches,
    split=st.integers(1, 40),
    preds=st.lists(predicates(), min_size=1, max_size=8),
)
def test_pruning_is_sound_sim(spec, batches, split, preds):
    t, rows = build(SimStore(), spec, batches, split)
    for pred in preds:
        check(t, rows, pred)


@given(
    spec=st.sampled_from(SPECS),
    batches=batches,
    split=st.integers(1, 40),
    pred=predicates(),
)
def test_pruning_is_sound_local(spec, batches, split, pred):
    with tempfile.TemporaryDirectory() as d:
        t, rows = build(LocalStore(d, fsync=False), spec, batches, split)
        check(t, rows, pred)


def test_projection_weakens_strict_bounds():
    """A strict bound on a source column becomes an inclusive one on its partition."""
    import datetime as dt

    from floe import col
    from floe.expr import bind
    from floe.partition import PartitionSpec
    from floe.plan import project
    from floe.schema import Schema

    sch = Schema.from_arrow(TRIPS_SCHEMA)
    spec = PartitionSpec.build(sch, [("pickup_ts", "day"), ("trip_id", "bucket[4]")])
    e = bind(col("pickup_ts") < dt.datetime(2026, 3, 2, 10), sch)
    assert str(project(e, spec, sch)) == "pickup_ts_day <= DATE '2026-03-02'"
    assert str(project(bind(col("trip_id") > 5, sch), spec, sch)) == "TRUE"
    assert str(project(bind(col("trip_id") == 5, sch), spec, sch)).startswith("trip_id_bucket = ")


def test_pruning_matters_on_partitioned_data():
    """Not a soundness check: shows the planner does skip work when it can."""
    import datetime as dt

    from floe import col

    from conftest import trips

    t = Table.create(SimStore(), TRIPS_SCHEMA, partition_by=[("pickup_ts", "day")], seed=1)
    for d in range(1, 9):
        t.append(trips(d * 1000, 40, day=d))
    plan = t.scan(filter=col("pickup_ts") >= dt.datetime(2026, 3, 7)).plan()
    assert plan.files_total == 8
    assert plan.manifests_kept == 2 and plan.files_after_stats == 2
    assert all(s.stage == "manifest" for s in plan.skipped)

    plan = t.scan(filter=col("trip_id") == 3005).plan()  # unpartitioned column: stats only
    assert plan.files_after_partition == 8 and plan.files_after_stats == 1
    assert Counter(s.stage for s in plan.skipped) == {"stats": 7}
