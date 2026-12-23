"""The Floe demo API: read-only views of the library's state, plus demo drivers.

No table logic lives here. Every endpoint calls one library function (or a
short sequence of them) and serializes the result. Tables live on the local
filesystem under ``FLOE_DEMO_DIR`` (default ``.demo/``), one per dataset.

Run with ``make demo`` (builds the dashboard and serves both on port 8000).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import os
import random
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pyarrow as pa
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from floe import (
    CommitConflict,
    CommitFenced,
    Crash,
    ExprError,
    Fault,
    FloeError,
    LocalStore,
    SchemaError,
    Table,
    TableNotFound,
    inspect,
)
from floe.datasets import DATASETS, Dataset
from floe.gc import commit_id_of
from floe.rowdiff import row_diff
from floe.schema import Schema
from floe.store import FaultyStore

ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = Path(os.environ.get("FLOE_DEMO_DIR", ROOT / ".demo"))
RESULTS_DIR = ROOT / "results"
WEB_DIST = ROOT / "web" / "dist"

app = FastAPI(title="Floe demo API", version="0.1.0")


# JSON ---------------------------------------------------------------------------


# Snapshot ids are 62-bit. JavaScript reads JSON numbers as doubles and rounds
# anything past 2**53, so ids cross the wire as strings.
ID_KEYS = {"snapshot_id", "parent_id", "current_snapshot_id", "added_snapshot_id"} | {
    "target_snapshot_id",
    "expired_snapshot_ids",
    "from",
    "to",
}


def _ids(v: Any) -> Any:
    if isinstance(v, list | tuple):
        return [_ids(x) for x in v]
    return str(v) if isinstance(v, int) else v


def jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _ids(x) if k in ID_KEYS else jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [jsonable(x) for x in v]
    if isinstance(v, dt.datetime | dt.date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, float) and not math.isfinite(v):
        return repr(v)
    return v


def ok(v: Any) -> JSONResponse:
    return JSONResponse(jsonable(v))


@app.exception_handler(FloeError)
async def floe_error(_, e: FloeError):
    code = 409 if isinstance(e, CommitConflict | CommitFenced) else 400
    if isinstance(e, TableNotFound):
        code = 404
    return JSONResponse({"error": type(e).__name__, "message": str(e)}, status_code=code)


# Events ---------------------------------------------------------------------------


class EventBus:
    """Library events (commit start, conflict, retry, success, GC) for the WebSocket."""

    def __init__(self, size: int = 2000):
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=size)
        self._seq = 0

    def listener(self, dataset: str):
        def emit(kind: str, data: dict[str, Any]) -> None:
            with self._lock:
                self._seq += 1
                self._events.append(
                    {
                        "seq": self._seq,
                        "dataset": dataset,
                        "kind": kind,
                        "ts_ms": int(time.time() * 1000),
                        "thread": threading.current_thread().name,
                        **jsonable(data),
                    }
                )

        return emit

    def since(self, seq: int) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._events if e["seq"] > seq]

    @property
    def last(self) -> int:
        with self._lock:
            return self._seq


BUS = EventBus()


# Tables ---------------------------------------------------------------------------


def dataset(name: str) -> Dataset:
    if name not in DATASETS:
        raise HTTPException(404, f"unknown dataset {name!r}")
    return DATASETS[name]


def store_for(name: str) -> LocalStore:
    return LocalStore(DEMO_DIR / name, fsync=False)


_locks = {name: threading.Lock() for name in DATASETS}
_next_key: dict[str, int] = {}


def conform(t: Table, ds: Dataset, data: pa.Table) -> pa.Table:
    """Map generated rows onto the table's current schema by column id.

    The generators always emit the dataset's original columns. After a rename,
    drop, add or widen, each current column takes the generated column with
    the same id (cast to its current type); columns added later are null.
    """
    original = {f.id: f.name for f in Schema.from_arrow(ds.schema).fields}
    target = t.schema.to_arrow()
    cols = []
    for f, af in zip(t.schema.fields, target, strict=True):
        src = original.get(f.id)
        if src is not None and src in data.column_names:
            cols.append(data.column(src).cast(af.type))
        else:
            cols.append(pa.nulls(data.num_rows, af.type))
    return pa.Table.from_arrays(cols, schema=target)


def table(name: str, **kw: Any) -> Table:
    dataset(name)
    try:
        return Table.load(store_for(name), listeners=[BUS.listener(name)], **kw)
    except TableNotFound:
        raise HTTPException(
            404, f"no {name} table yet: POST /api/demo/reset?dataset={name}"
        ) from None


def next_keys(name: str, n: int) -> int:
    """Reserve ``n`` fresh key values for generated rows."""
    with _locks[name]:
        if name not in _next_key:
            ds = DATASETS[name]
            t = table(name)
            out = t.query(f'SELECT max("{ds.key}") AS m FROM t')
            m = out.column("m")[0].as_py()
            _next_key[name] = 0 if m is None else int(m) + 1
        start = _next_key[name]
        _next_key[name] += n
        return start


def reset(name: str, batches: int, rows: int, seed: int) -> dict[str, Any]:
    ds = dataset(name)
    with _locks[name]:
        shutil.rmtree(DEMO_DIR / name, ignore_errors=True)
        t = Table.create(
            store_for(name),
            ds.schema,
            partition_by=ds.partition_by,
            properties={"write.target-file-bytes": 512 * 1024, "gc.orphan.min-age-ms": 0},
            listeners=[BUS.listener(name)],
        )
        for b in range(batches):
            t.append(ds.generate(b * rows, rows, seed=seed), detail={"source": "reset"})
        _next_key[name] = batches * rows
    return inspect.summary(t)


# Read-only views ---------------------------------------------------------------------


@app.get("/api/datasets")
def datasets():
    out = []
    for name, ds in DATASETS.items():
        out.append(
            {
                "name": name,
                "title": ds.title,
                "key": ds.key,
                "time_column": ds.time_column,
                "partition_by": [f"{t}({c})" for c, t in ds.partition_by],
                "example_filters": ds.example_filters,
                "exists": (DEMO_DIR / name / "log").exists(),
            }
        )
    return ok(out)


@app.get("/api/{name}/summary")
def summary(name: str):
    return ok(inspect.summary(table(name)))


@app.get("/api/{name}/snapshots")
def snapshots(name: str):
    t = table(name)
    return ok({"snapshots": inspect.snapshots(t), "history": inspect.history(t)})


@app.get("/api/{name}/files")
def files(name: str, snapshot_id: int | None = None):
    return ok(inspect.file_layout(table(name), snapshot_id))


@app.get("/api/{name}/diff")
def diff(name: str, from_id: int, to_id: int):
    return ok(inspect.diff(table(name), from_id, to_id))


@app.get("/api/{name}/row-diff")
def rows_changed(name: str, from_id: int, to_id: int, limit: int = 50):
    """Rows added, removed and changed between two snapshots, plus the schema change."""
    ds = dataset(name)
    t = table(name)
    # The key keeps its column id through renames; a dropped key means no pairing.
    kid = Schema.from_arrow(ds.schema).by_name(ds.key).id
    key = t.schema.find_id(kid)
    if to_id != t.metadata.current_snapshot_id:
        key = t.metadata.schema_by_id(t.metadata.snapshot_by_id(to_id).schema_id).find_id(kid)
    try:
        d = row_diff(t, from_id, to_id, [key.name] if key else [], limit=min(limit, 500))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return ok(d)


@app.get("/api/{name}/schemas")
def schemas(name: str):
    return ok(inspect.schemas(table(name)))


@app.get("/api/{name}/plan")
def plan(name: str, filter: str = "", snapshot_id: int | None = None, prune: bool = True):
    t = table(name)
    try:
        scan = t.scan(snapshot_id, filter=filter or None, prune=prune)
        p = scan.plan()
    except ExprError as e:
        return JSONResponse({"error": "ExprError", "message": str(e)}, status_code=400)
    t0 = time.perf_counter()
    rows = scan.to_arrow()
    read_ms = (time.perf_counter() - t0) * 1000
    return ok(
        {
            **p.to_dict(max_skips=100),
            "matched_rows": rows.num_rows,
            "read_ms": round(read_ms, 3),
            "sample": rows.slice(0, 20).to_pylist(),
            "columns": rows.schema.names,
        }
    )


@app.get("/api/results")
def results():
    out: dict[str, Any] = {"test_report": None, "benchmarks": {}, "mutants": []}
    report = RESULTS_DIR / "test-report.json"
    if report.exists():
        out["test_report"] = json.loads(report.read_text())
    for f in sorted(RESULTS_DIR.glob("bench-*.json")):
        out["benchmarks"][f.stem] = json.loads(f.read_text())
    mutants = RESULTS_DIR / "mutation-check.txt"
    if mutants.exists():
        out["mutants"] = [
            {"name": m[2], "caught": m[1] == "CAUGHT", "failing_tests": int(m[3])}
            for m in re.finditer(
                r"^(CAUGHT|SURVIVED)\s+(\S+): (\d+) failing", mutants.read_text(), re.M
            )
        ]
    return ok(out)


@app.get("/api/events")
def events(after: int = 0):
    return ok({"events": BUS.since(after), "last": BUS.last})


@app.websocket("/api/ws")
async def ws(socket: WebSocket):
    await socket.accept()
    seq = max(0, BUS.last - 80)  # recent history first, so a fresh page is not empty
    # The page never sends anything: a finished receive means it has gone, or the
    # server is stopping. Without this an idle stream would outlive its page.
    gone = asyncio.create_task(socket.receive())
    try:
        while not gone.done():
            new = BUS.since(seq)
            if new:
                seq = new[-1]["seq"]
                await socket.send_json({"events": new})
            await asyncio.wait([gone], timeout=0.1)
    except WebSocketDisconnect:
        pass
    finally:
        gone.cancel()


# Demo drivers --------------------------------------------------------------------


class ResetBody(BaseModel):
    batches: int = Field(8, ge=1, le=50)
    rows: int = Field(1500, ge=10, le=20000)
    seed: int = 7


@app.post("/api/demo/reset")
def demo_reset(dataset: str = "trips", body: ResetBody | None = None):
    b = body or ResetBody()
    names = list(DATASETS) if dataset == "all" else [dataset]
    return ok({n: reset(n, b.batches, b.rows, b.seed) for n in names})


class RowsBody(BaseModel):
    rows: int = Field(500, ge=1, le=50000)


@app.post("/api/{name}/append")
def append(name: str, body: RowsBody):
    ds = dataset(name)
    start = next_keys(name, body.rows)
    t = table(name)
    r = t.append(
        conform(t, ds, ds.generate(start, body.rows, seed=start)), detail={"source": "api"}
    )
    return ok({"version": r.version, "snapshot_id": r.snapshot_id, "attempts": r.attempts})


class FilterBody(BaseModel):
    filter: str


@app.post("/api/{name}/delete")
def delete(name: str, body: FilterBody):
    r = table(name).delete(body.filter)
    return ok(
        {
            "version": r.version,
            "snapshot_id": r.snapshot_id,
            "detail": r.metadata.last_commit.detail,
        }
    )


@app.post("/api/{name}/upsert")
def upsert(name: str, body: RowsBody):
    """Re-generate ``rows`` existing keys with new values, plus as many new keys."""
    ds = dataset(name)
    t = table(name)
    existing = t.query(f'SELECT "{ds.key}" AS k FROM t ORDER BY random() LIMIT {int(body.rows)}')
    keys = existing.column("k").to_pylist()
    fresh = next_keys(name, body.rows)
    old = [ds.generate(k, 1, seed=k + 1) for k in keys]
    data = conform(t, ds, pa.concat_tables([*old, ds.generate(fresh, body.rows, seed=fresh)]))
    r = t.upsert(data, ds.key)
    return ok(
        {
            "version": r.version,
            "snapshot_id": r.snapshot_id,
            "detail": r.metadata.last_commit.detail,
        }
    )


class SchemaBody(BaseModel):
    steps: list[list[Any]]


@app.post("/api/{name}/schema")
def schema(name: str, body: SchemaBody):
    try:
        r = table(name).alter(*[tuple(s) for s in body.steps])
    except SchemaError as e:
        return JSONResponse({"error": "SchemaError", "message": str(e)}, status_code=400)
    return ok({"version": r.version, "changes": r.metadata.last_commit.detail.get("changes")})


class CompactBody(BaseModel):
    target_file_bytes: int | None = None


@app.post("/api/{name}/compact")
def compact(name: str, body: CompactBody | None = None):
    r = table(name).compact(target_file_bytes=(body.target_file_bytes if body else None))
    if r is None:
        return ok({"committed": False, "reason": "nothing to compact"})
    return ok({"committed": True, "version": r.version, "detail": r.metadata.last_commit.detail})


class RollbackBody(BaseModel):
    snapshot_id: int


@app.post("/api/{name}/rollback")
def rollback(name: str, body: RollbackBody):
    r = table(name).rollback_to(body.snapshot_id)
    return ok({"version": r.version, "snapshot_id": r.snapshot_id})


class ExpireBody(BaseModel):
    retain_last: int = Field(3, ge=1)


@app.post("/api/{name}/expire")
def expire(name: str, body: ExpireBody | None = None):
    t = table(name)
    r = t.expire_snapshots(retain_last=(body or ExpireBody()).retain_last)
    o = t.remove_orphans(min_age_ms=0)
    return ok({"expire": r.to_dict() if r else None, "orphans": o.to_dict()})


class GcBody(BaseModel):
    min_age_ms: int = Field(0, ge=0)


@app.post("/api/{name}/gc")
def gc(name: str, body: GcBody | None = None):
    return ok(table(name).remove_orphans(min_age_ms=(body or GcBody()).min_age_ms).to_dict())


class Trace:
    """Commit events of one lab run, in order, with milliseconds since it began."""

    def __init__(self) -> None:
        self._t0 = time.perf_counter()
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []

    def listener(self, writer: str):
        def emit(kind: str, data: dict[str, Any]) -> None:
            with self._lock:
                ms = round((time.perf_counter() - self._t0) * 1000, 2)
                self.events.append({"writer": writer, "kind": kind, "ms": ms, **data})

        return emit


def load_traced(name: str, store: Any, trace: Trace, writer: str) -> Table:
    return Table.load(store, listeners=[BUS.listener(name), trace.listener(writer)])


class RaceBody(BaseModel):
    scenario: Literal["same_row", "appends"] = "same_row"


@app.post("/api/{name}/lab/race")
def lab_race(name: str, body: RaceBody):
    """Two real threads that build on the same version and claim the next one together.

    Each writer's store waits just before its first claim until the other writer
    is there too, so both have done their work against the same base. The store
    then decides who wins; nothing about the outcome is scripted.

    ``same_row``: both update one row to different values. The loser's update was
    computed from a row that no longer exists, so it must be refused.
    ``appends``: both add rows. The loser rebases and lands on the next version.
    """
    ds = dataset(name)
    base = table(name)
    barrier = threading.Barrier(2)
    target: dict[str, Any] | None = None

    def meet() -> Any:
        waited: list[int] = []

        def hook(op: str, path: str) -> None:
            if op == "put_if_absent" and path.startswith("log/") and not waited:
                waited.append(1)
                try:
                    barrier.wait(timeout=5)
                except threading.BrokenBarrierError:
                    pass  # the other writer failed before its claim; carry on alone
            return None

        return hook

    if body.scenario == "same_row":
        ids = Schema.from_arrow(ds.schema)
        key = base.schema.find_id(ids.by_name(ds.key).id)
        # The first column whose value can be raised: fare, amount, total, ...
        measure = next(
            (
                f
                for n in ("fare", "amount", "total")
                if (o := ids.find_name(n)) and (f := base.schema.find_id(o.id))
            ),
            None,
        )
        if key is None or measure is None:
            raise HTTPException(409, "this race needs the key and amount columns; reset the table")
        rows = base.query(
            f'SELECT * FROM t WHERE "{measure.name}" IS NOT NULL ORDER BY "{key.name}" LIMIT 1'
        ).to_pylist()
        if not rows:
            raise HTTPException(409, "the table has no rows to update; reset it")
        old = rows[0]
        target = {
            "key": {key.name: old[key.name]},
            "column": measure.name,
            "before": old[measure.name],
            "writes": {},
        }

    results: dict[str, dict[str, Any]] = {}

    def work(writer: str, i: int) -> None:
        t = load_traced(name, FaultyStore(store_for(name), meet()), trace, writer)
        try:
            if target is not None:
                new = old[target["column"]] + 10 * (i + 1)
                new = round(new, 2)
                target["writes"][writer] = new
                r = t.upsert([{**old, target["column"]: new}], key.name)
            else:
                start = next_keys(name, 100)
                r = t.append(
                    conform(t, ds, ds.generate(start, 100, seed=start)), detail={"writer": writer}
                )
            results[writer] = {
                "outcome": "committed",
                "version": r.version,
                "snapshot_id": r.snapshot_id,
                "attempts": r.attempts,
            }
        except CommitConflict as e:
            results[writer] = {"outcome": "refused", "reason": str(e)}

    rows_before = base.scan().count()
    trace = Trace()
    threads = [
        threading.Thread(target=work, args=(w, i), name=w)
        for i, w in enumerate(("writer-a", "writer-b"))
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    after = table(name)
    if target is not None:
        k, v = next(iter(target["key"].items()))
        now = after.query(f'SELECT "{target["column"]}" AS v FROM t WHERE "{k}" = {int(v)}')
        target["after"] = now.column("v").to_pylist()
    return ok(
        {
            "scenario": body.scenario,
            "base_version": base.version,
            "base_snapshot_id": str(base.metadata.current_snapshot_id),
            "version": after.version,
            "rows_before": rows_before,
            "rows_after": after.scan().count(),
            "row": target,
            "writers": results,
            "events": trace.events,
        }
    )


class WritersBody(BaseModel):
    writers: int = Field(4, ge=1, le=16)
    commits: int = Field(5, ge=1, le=50)
    rows: int = Field(50, ge=1, le=5000)


@app.post("/api/{name}/lab/writers")
def lab_writers(name: str, body: WritersBody):
    """N real threads append concurrently to the table on disk; report what happened."""
    ds = dataset(name)
    counts = {"acked": 0, "failed": 0}
    lock = threading.Lock()
    attempts: list[int] = []
    trace = Trace()
    base_version = table(name).version

    def worker(w: int) -> None:
        t = load_traced(name, store_for(name), trace, f"writer-{w}")
        for _ in range(body.commits):
            start = next_keys(name, body.rows)
            try:
                r = t.append(
                    conform(t, ds, ds.generate(start, body.rows, seed=start)), detail={"writer": w}
                )
                with lock:
                    counts["acked"] += 1
                    attempts.append(r.attempts)
            except CommitConflict:
                with lock:
                    counts["failed"] += 1

    t0 = time.perf_counter()
    threads = [
        threading.Thread(target=worker, args=(w,), name=f"writer-{w}") for w in range(body.writers)
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    elapsed = time.perf_counter() - t0
    evs = trace.events
    return ok(
        {
            **counts,
            "writers": body.writers,
            "elapsed_s": round(elapsed, 3),
            "commits_per_s": round(counts["acked"] / elapsed, 2) if elapsed else None,
            "conflicts": sum(e["kind"] == "commit.conflict" for e in evs),
            "retries": sum(e["kind"] == "commit.retry" for e in evs),
            "max_attempts": max(attempts, default=0),
            "base_version": base_version,
            "version": table(name).version,
            "events": evs,
        }
    )


class CrashBody(BaseModel):
    at: int | None = Field(None, ge=1, description="write to crash at; random if omitted")
    after: bool | None = Field(None, description="crash after the write lands; random if omitted")
    rows: int = Field(200, ge=1, le=5000)


@app.post("/api/{name}/lab/crash")
def lab_crash(name: str, body: CrashBody):
    """Kill a writer mid-commit, then show that readers see the old or the new version only."""
    ds = dataset(name)
    before = table(name)
    v0, rows0 = before.version, before.scan().count()
    start = next_keys(name, body.rows)
    data = conform(before, ds, ds.generate(start, body.rows, seed=start))

    # Kill the writer at its k-th write (put, put_if_absent or delete), either
    # just before that write reaches the store or just after it lands. Reads
    # are not counted: crashing during a read leaves nothing to show. If the
    # commit finishes before write k, nothing crashed.
    rng = random.Random()
    k = body.at or rng.randint(1, 7)
    after_write = body.after if body.after is not None else rng.random() < 0.5
    writes: list[tuple[str, str]] = []
    store = FaultyStore(store_for(name))

    def hook(op: str, path: str):
        if op not in ("put", "put_if_absent", "delete"):
            return None
        writes.append((op, path))
        if len(writes) == k:
            return Fault.CRASH_AFTER if after_write else Fault.CRASH
        return None

    store.hook = hook
    crashed = False
    try:
        Table.load(store, listeners=[BUS.listener(name)]).append(
            data, detail={"source": "crash-lab"}
        )
    except Crash:
        crashed = True
    store.hook = None
    after = table(name)
    # Files the killed writer left behind: everything carrying its commit id.
    cid = commit_id_of(writes[0][1]) if writes else None
    landed = [
        p for p in (o.path for o in store_for(name).list("")) if cid and commit_id_of(p) == cid
    ]
    committed = after.version > v0
    BUS.listener(name)(
        "lab.crash", {"at": k, "op": writes[-1][0] if writes else None, "crashed": crashed}
    )
    return ok(
        {
            "crashed": crashed,
            "crashed_at_write": k if crashed else None,
            "write_landed": after_write if crashed else None,
            "operation": list(writes[k - 1]) if crashed else None,
            "writes": [list(w) for w in writes],
            "version_before": v0,
            "version_after": after.version,
            "rows_before": rows0,
            "rows_after": after.scan().count(),
            "outcome": "new" if after.version > v0 else "old",
            "commit_id": cid,
            # After a successful claim everything but the lease belongs to the table.
            "leftover_files": sorted(
                p for p in landed if not committed or p.startswith("inflight/")
            ),
        }
    )


@app.get("/api/meta")
def meta():
    """Facts about this machine and checkout, shown next to measured numbers."""
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except OSError:
        commit = None
    return ok({"git_commit": commit or None, "demo_dir": str(DEMO_DIR)})


# The dashboard ------------------------------------------------------------------------

if WEB_DIST.exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = WEB_DIST / path
        if path and f.is_file():
            return FileResponse(f)
        return FileResponse(WEB_DIST / "index.html")
