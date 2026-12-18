import datetime as dt

import pyarrow as pa
import pytest

from floe import LocalStore, LogicalClock, SimStore


@pytest.fixture(params=["local", "sim"])
def store(request, tmp_path):
    if request.param == "local":
        return LocalStore(tmp_path / "table", fsync=False)
    return SimStore(clock=LogicalClock())


TRIPS_SCHEMA = pa.schema(
    [
        pa.field("trip_id", pa.int64(), nullable=False),
        pa.field("pickup_ts", pa.timestamp("us"), nullable=False),
        pa.field("zone", pa.string()),
        pa.field("fare", pa.float64()),
    ]
)


def trips(start: int, n: int, day: int = 1) -> pa.Table:
    base = dt.datetime(2026, 3, day)
    return pa.table(
        {
            "trip_id": list(range(start, start + n)),
            "pickup_ts": [base + dt.timedelta(minutes=17 * i) for i in range(n)],
            "zone": [f"z{(start + i) % 7}" for i in range(n)],
            "fare": [round(2.5 + ((start + i) * 37 % 1000) / 10, 2) for i in range(n)],
        },
        schema=TRIPS_SCHEMA,
    )


def ids(t: pa.Table) -> list[int]:
    return sorted(t.column("trip_id").to_pylist())
