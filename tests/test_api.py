"""The demo API: every endpoint answers, and its numbers agree with the library.

Skipped when the optional ``api`` dependency group is not installed.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from floe import LocalStore, Table  # noqa: E402


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    import api.app as app_module

    root = tmp_path_factory.mktemp("demo")
    old = app_module.DEMO_DIR
    app_module.DEMO_DIR = root
    try:
        c = TestClient(app_module.app)
        r = c.post("/api/demo/reset?dataset=all", json={"batches": 4, "rows": 300})
        assert r.status_code == 200, r.text
        yield c, root
    finally:
        app_module.DEMO_DIR = old


@pytest.mark.parametrize("ds", ["trips", "payments", "orders"])
def test_views_match_library(client, ds):
    c, root = client
    t = Table.load(LocalStore(root / ds))
    s = c.get(f"/api/{ds}/summary").json()
    assert s["version"] == t.version
    assert s["rows"] == t.scan().count() == 1200
    snaps = c.get(f"/api/{ds}/snapshots").json()["snapshots"]
    assert [x["snapshot_id"] for x in snaps] == [str(x.snapshot_id) for x in t.metadata.snapshots]
    files = c.get(f"/api/{ds}/files", params={"snapshot_id": snaps[0]["snapshot_id"]}).json()
    assert files["rows"] == 300
    d = c.get(
        f"/api/{ds}/diff",
        params={"from_id": snaps[0]["snapshot_id"], "to_id": snaps[-1]["snapshot_id"]},
    )
    assert d.json()["added_rows"] == 900


@pytest.mark.parametrize("ds", ["trips", "payments", "orders"])
def test_plan_counts_match_unpruned_scan(client, ds):
    c, root = client
    meta = next(x for x in c.get("/api/datasets").json() if x["name"] == ds)
    t = Table.load(LocalStore(root / ds))
    for f in meta["example_filters"]:
        p = c.get(f"/api/{ds}/plan", params={"filter": f}).json()
        assert p["matched_rows"] == t.scan(filter=f, prune=False).count(), f
        assert p["files_after_stats"] <= p["files_total"]


def _as_browser(v):
    """What JavaScript's JSON.parse does to a response: every number becomes a double."""
    if isinstance(v, dict):
        return {k: _as_browser(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_as_browser(x) for x in v]
    if isinstance(v, int) and not isinstance(v, bool):
        return int(float(v))
    return v


def test_snapshot_ids_survive_a_browser(client):
    """Snapshot ids are 62-bit. As JSON numbers a browser rounds them, and every
    time-travel, diff and rollback request then names a snapshot that does not exist."""
    c, _ = client
    body = c.get("/api/orders/snapshots").json()
    assert _as_browser(body) == body
    first, last = (body["snapshots"][i]["snapshot_id"] for i in (0, -1))
    for path in (
        f"/api/orders/files?snapshot_id={first}",
        f"/api/orders/plan?snapshot_id={first}",
        f"/api/orders/diff?from_id={first}&to_id={last}",
        "/api/orders/summary",
    ):
        r = c.get(path)
        assert r.status_code == 200, r.text
        assert _as_browser(r.json()) == r.json(), path
    r = c.post("/api/orders/rollback", json={"snapshot_id": last})
    assert r.status_code == 200, r.text
    assert _as_browser(r.json()) == r.json()


def test_bad_filter_is_a_400(client):
    c, _ = client
    r = c.get("/api/trips/plan", params={"filter": "fare >"})
    assert r.status_code == 400
    assert r.json()["error"] == "ExprError"


def test_unknown_dataset_is_a_404(client):
    c, _ = client
    assert c.get("/api/nope/summary").status_code == 404


def test_writers_and_crash(client):
    c, root = client
    before = Table.load(LocalStore(root / "orders")).scan().count()
    r = c.post("/api/orders/lab/writers", json={"writers": 4, "commits": 3, "rows": 10}).json()
    assert r["acked"] + r["failed"] == 12
    t = Table.load(LocalStore(root / "orders"))
    assert t.scan().count() == before + 10 * r["acked"]

    for after in (False, True):
        for k in range(1, 9):
            x = c.post("/api/orders/lab/crash", json={"at": k, "after": after, "rows": 5}).json()
            n0, n1 = x["rows_before"], x["rows_after"]
            assert n1 in (n0, n0 + 5), x  # old or new, never partial
            assert (x["outcome"] == "new") == (n1 == n0 + 5)


def claims(events):
    """version -> writers whose claim on it succeeded, and lost."""
    won, lost = {}, {}
    for e in events:
        if e["kind"] == "commit.success":
            won.setdefault(e["version"], []).append(e["writer"])
        elif e["kind"] == "commit.conflict":
            lost.setdefault(e["version"], []).append(e["writer"])
    return won, lost


@pytest.mark.parametrize("ds", ["trips", "payments", "orders"])
def test_race_on_one_row_keeps_exactly_one_update(client, ds):
    c, _ = client
    for _ in range(5):
        r = c.post(f"/api/{ds}/lab/race", json={"scenario": "same_row"})
        assert r.status_code == 200, r.text
        x = r.json()
        by = {v["outcome"]: (w, v) for w, v in x["writers"].items()}
        assert set(by) == {"committed", "refused"}, x["writers"]
        winner = by["committed"][0]
        assert x["version"] == x["base_version"] + 1
        assert x["row"]["after"] == [x["row"]["writes"][winner]]  # the winner's value, once
        assert "already removed" in by["refused"][1]["reason"]
        won, lost = claims(x["events"])
        v = x["base_version"] + 1
        assert won == {v: [winner]} and lost == {v: [by["refused"][0]]}
        d = c.get(
            f"/api/{ds}/row-diff",
            params={"from_id": x["base_snapshot_id"], "to_id": by["committed"][1]["snapshot_id"]},
        ).json()
        assert (d["added"], d["removed"], d["changed"]) == (0, 0, 1)
        (cell,) = d["changed_rows"][0]["cells"]
        assert cell["column"] == x["row"]["column"]
        assert (cell["before"], cell["after"]) == (x["row"]["before"], x["row"]["after"][0])


def test_race_of_appends_lands_both(client):
    c, _ = client
    x = c.post("/api/payments/lab/race", json={"scenario": "appends"}).json()
    assert {v["outcome"] for v in x["writers"].values()} == {"committed"}
    assert sorted(v["attempts"] for v in x["writers"].values()) == [1, 2]
    assert x["rows_after"] == x["rows_before"] + 200
    won, lost = claims(x["events"])
    assert all(len(w) == 1 for w in won.values()) and len(won) == 2 and len(lost) == 1


def test_writer_trace_has_one_winner_per_version(client):
    c, _ = client
    x = c.post("/api/orders/lab/writers", json={"writers": 6, "commits": 4, "rows": 5}).json()
    won, _ = claims(x["events"])
    assert sorted(won) == list(range(x["base_version"] + 1, x["version"] + 1))
    assert all(len(w) == 1 for w in won.values())


def test_row_diff_direction_is_checked(client):
    c, _ = client
    s = c.get("/api/orders/snapshots").json()["snapshots"]
    p = {"from_id": s[-1]["snapshot_id"], "to_id": s[0]["snapshot_id"]}
    assert c.get("/api/orders/row-diff", params=p).status_code == 400


def test_schema_drop_and_readd_starts_empty(client):
    c, _ = client
    r = c.post("/api/trips/schema", json={"steps": [["drop", "tip"], ["add", "tip", "double"]]})
    assert r.status_code == 200, r.text
    p = c.get("/api/trips/plan", params={"filter": "tip is not null"}).json()
    assert p["matched_rows"] == 0
    bad = c.post("/api/trips/schema", json={"steps": [["drop", "nope"]]})
    assert bad.status_code == 400


def test_compact_expire_gc(client):
    c, root = client
    # A fresh table: writers that lost races in other tests leave real orphans.
    c.post("/api/demo/reset?dataset=payments", json={"batches": 4, "rows": 300})
    rows = Table.load(LocalStore(root / "payments")).scan().count()
    assert c.post("/api/payments/compact", json={}).status_code == 200
    r = c.post("/api/payments/expire", json={"retain_last": 1}).json()
    assert r["expire"]["deleted_files"] > 0  # expiry deletes what it unreferenced
    assert r["orphans"]["deleted"] == 0  # so the sweep after it finds nothing
    assert Table.load(LocalStore(root / "payments")).scan().count() == rows


def test_results_endpoint(client):
    c, _ = client
    r = c.get("/api/results").json()
    assert "test_report" in r and "benchmarks" in r
    assert r["mutants"] and {"name", "caught", "failing_tests"} == set(r["mutants"][0])


def test_generators_follow_schema_changes(client):
    """After a rename, drop and add, the demo writers still append, mapping
    generated columns to the table by column id."""
    c, root = client
    steps = [["rename", "zone", "area"], ["drop", "dropoff_ts"], ["add", "surge", "double"]]
    assert c.post("/api/trips/schema", json={"steps": steps}).status_code == 200
    before = Table.load(LocalStore(root / "trips")).scan().count()
    assert c.post("/api/trips/append", json={"rows": 20}).status_code == 200
    assert c.post("/api/trips/upsert", json={"rows": 5}).status_code == 200
    r = c.post("/api/trips/lab/writers", json={"writers": 2, "commits": 1, "rows": 10}).json()
    assert r["failed"] == 0
    x = c.post("/api/trips/lab/crash", json={"at": 99, "rows": 7}).json()  # completes, no crash
    assert x["crashed"] is False and x["outcome"] == "new"
    t = Table.load(LocalStore(root / "trips"))
    assert t.scan().count() == before + 20 + 5 + 20 + 7
    areas = t.query("SELECT count(*) AS n FROM t WHERE area IS NULL").column("n")[0].as_py()
    assert areas == 0  # renamed column keeps receiving values


def test_event_stream_ends_when_the_page_closes():
    """The stream used to notice a closed page only on its next send. An idle
    one never ended, and stopping the server waited for it for ever."""
    import asyncio

    from api.app import ws

    class ClosedPage:
        async def accept(self):
            pass

        async def receive(self):
            return {"type": "websocket.disconnect", "code": 1001}

        async def send_json(self, data):
            pass

    asyncio.run(asyncio.wait_for(ws(ClosedPage()), timeout=2))
