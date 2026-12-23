"""Record a real run of the guided demo for the static replay site.

    uv run --group api python scripts/record_replay.py

Drives the demo API through the same calls as the guided tour
(``web/src/components/Demo.tsx``) on a throwaway table, and saves every response
the page may ask for after each step to ``web/replay/replay.json``. The writers,
races and Parquet files behind the responses are real; the static page only
plays them back, and says so. Responses are stored as the API sent them.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "web" / "replay" / "replay.json"
DS = "trips"


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    os.environ["FLOE_DEMO_DIR"] = tmp.name
    from fastapi.testclient import TestClient

    from api.app import app

    client = TestClient(app)
    bodies: list[dict[str, Any]] = []
    index: dict[str, int] = {}

    def key(path: str, **q: Any) -> str:
        """Must match ``canonical`` in web/src/api.ts: sorted, unencoded, no empty values."""
        q = {k: v for k, v in sorted(q.items()) if v not in ("", None)}
        return path + ("?" + "&".join(f"{k}={v}" for k, v in q.items()) if q else "")

    def record(gets: dict[str, int], path: str, **q: Any) -> Any:
        q = {k: v for k, v in q.items() if v not in ("", None)}
        r = client.get(path + (f"?{urlencode(q)}" if q else ""))
        body = {"status": r.status_code, "body": r.json()}
        text = json.dumps(body, sort_keys=True)
        if text not in index:
            index[text] = len(bodies)
            bodies.append(body)
        gets[key(path, **q)] = index[text]
        return body["body"]

    def capture(final: bool) -> dict[str, int]:
        gets: dict[str, int] = {}
        info = [d for d in record(gets, "/api/datasets") if d["name"] == DS]
        # Only one table is recorded, so only one is offered.
        text = json.dumps({"status": 200, "body": info}, sort_keys=True)
        if text not in index:
            index[text] = len(bodies)
            bodies.append({"status": 200, "body": info})
        gets["/api/datasets"] = index[text]
        record(gets, "/api/results")
        record(gets, f"/api/{DS}/summary")
        snaps = record(gets, f"/api/{DS}/snapshots").get("snapshots", [])
        if not snaps:
            return gets
        record(gets, f"/api/{DS}/schemas")
        ids = [None, *(s["snapshot_id"] for s in snaps)]
        filters = ["", *(info[0]["example_filters"] if final else [])]
        for sid in ids:
            record(gets, f"/api/{DS}/files", snapshot_id=sid)
            for f in filters:
                record(gets, f"/api/{DS}/plan", snapshot_id=sid, filter=f)
        for i, b in enumerate(snaps):
            for a in snaps[:i] if final else snaps[max(0, i - 1) : i]:
                record(
                    gets,
                    f"/api/{DS}/row-diff",
                    from_id=a["snapshot_id"],
                    to_id=b["snapshot_id"],
                    limit=12,
                )
        return gets

    steps: list[tuple[str, Any]] = [
        (f"/api/demo/reset?dataset={DS}", {"batches": 4, "rows": 500}),
        (f"/api/{DS}/lab/race", {"scenario": "same_row"}),
        (f"/api/{DS}/lab/writers", {"writers": 4, "commits": 3, "rows": 50}),
        (
            f"/api/{DS}/schema",
            {"steps": [["rename", "fare", "fare_usd"], ["drop", "tip"], ["add", "tip", "double"]]},
        ),
    ]
    states: list[dict[str, Any]] = []
    for path, body in steps:
        state: dict[str, Any] = {"gets": capture(final=False)}
        r = client.post(path, json=body)
        r.raise_for_status()
        state["post"] = {"key": path, "body": r.json()}
        states.append(state)
    states.append({"gets": capture(final=True)})

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(
            {
                "recorded_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "git_commit": git("rev-parse", "--short", "HEAD"),
                "bodies": bodies,
                "states": states,
            },
            separators=(",", ":"),
        )
    )
    print(f"wrote {OUT.relative_to(ROOT)}: {len(states)} states, {OUT.stat().st_size / 1e6:.2f} MB")
    tmp.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
