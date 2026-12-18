"""Synthetic, seeded datasets for the demo and the benchmarks.

Three shapes behind one switch, so every demo and benchmark can run on any of
them. The data is generated, not real: values come from a seeded RNG, so the
same ``(dataset, start, n, seed)`` always gives the same rows.

- ``trips``: ride trips, partitioned by pickup day
- ``payments``: card payments, partitioned by day and a merchant bucket
- ``orders``: e-commerce orders, partitioned by order month
"""

from __future__ import annotations

import datetime as dt
import random
from dataclasses import dataclass
from decimal import Decimal

import pyarrow as pa

EPOCH = dt.datetime(2026, 3, 1)


@dataclass(frozen=True)
class Dataset:
    name: str
    title: str
    schema: pa.Schema
    partition_by: list[tuple[str, str]]
    key: str
    time_column: str
    example_filters: list[str]
    seconds_per_row: float  # time step between consecutive generated rows

    def generate(self, start: int, n: int, seed: int = 0) -> pa.Table:
        return _GENERATORS[self.name](self, start, n, seed)


ZONES = [
    "Airport",
    "Downtown",
    "Harbor",
    "Midtown",
    "Old Town",
    "Riverside",
    "University",
    "Uptown",
    "West End",
    "Northgate",
]
CURRENCIES = ["USD", "EUR", "GBP", "INR", "JPY"]
COUNTRIES = ["US", "DE", "GB", "IN", "JP", "FR", "BR"]
REGIONS = ["north", "south", "east", "west", "central"]
ORDER_STATUS = ["placed", "paid", "shipped", "delivered", "returned"]


def _rng(name: str, start: int, seed: int) -> random.Random:
    return random.Random(f"{name}:{seed}:{start}")


def _trips(ds: Dataset, start: int, n: int, seed: int) -> pa.Table:
    r = _rng(ds.name, start, seed)
    rows = []
    for i in range(start, start + n):
        pickup = EPOCH + dt.timedelta(seconds=i * ds.seconds_per_row + r.randint(0, 59))
        dist = round(r.lognormvariate(1.0, 0.7), 2)
        fare = round(3.0 + dist * 1.9 + r.random() * 4, 2)
        rows.append(
            {
                "trip_id": i,
                "pickup_ts": pickup,
                "dropoff_ts": pickup + dt.timedelta(minutes=int(dist * 3 + r.randint(2, 15))),
                "zone": r.choice(ZONES),
                "distance_km": dist,
                "fare": fare,
                "tip": None if r.random() < 0.3 else round(fare * r.choice([0.1, 0.15, 0.2]), 2),
                "payment_type": r.choice(["card", "card", "card", "cash", "wallet"]),
            }
        )
    return pa.Table.from_pylist(rows, schema=ds.schema)


def _payments(ds: Dataset, start: int, n: int, seed: int) -> pa.Table:
    r = _rng(ds.name, start, seed)
    rows = []
    for i in range(start, start + n):
        amount = Decimal(int(r.lognormvariate(3.5, 1.1) * 100)) / 100
        rows.append(
            {
                "payment_id": i,
                "ts": EPOCH + dt.timedelta(seconds=i * ds.seconds_per_row + r.randint(0, 9)),
                "merchant_id": r.randint(1, 500),
                "card_bin": f"{r.choice([4, 5, 3])}{r.randint(10000, 99999)}",
                "amount": amount,
                "currency": r.choice(CURRENCIES),
                "country": r.choice(COUNTRIES),
                "status": "declined" if r.random() < 0.04 else "approved",
            }
        )
    return pa.Table.from_pylist(rows, schema=ds.schema)


def _orders(ds: Dataset, start: int, n: int, seed: int) -> pa.Table:
    r = _rng(ds.name, start, seed)
    rows = []
    for i in range(start, start + n):
        items = r.randint(1, 8)
        rows.append(
            {
                "order_id": i,
                "order_ts": EPOCH
                + dt.timedelta(seconds=i * ds.seconds_per_row + r.randint(0, 600)),
                "customer_id": r.randint(1, 20_000),
                "region": r.choice(REGIONS),
                "items": items,
                "total": Decimal(int(items * r.uniform(5, 80) * 100)) / 100,
                "status": r.choice(ORDER_STATUS),
            }
        )
    return pa.Table.from_pylist(rows, schema=ds.schema)


_GENERATORS = {"trips": _trips, "payments": _payments, "orders": _orders}

DATASETS: dict[str, Dataset] = {
    "trips": Dataset(
        name="trips",
        title="Ride trips",
        schema=pa.schema(
            [
                pa.field("trip_id", pa.int64(), nullable=False),
                pa.field("pickup_ts", pa.timestamp("us"), nullable=False),
                pa.field("dropoff_ts", pa.timestamp("us")),
                pa.field("zone", pa.string()),
                pa.field("distance_km", pa.float64()),
                pa.field("fare", pa.float64()),
                pa.field("tip", pa.float64()),
                pa.field("payment_type", pa.string()),
            ]
        ),
        partition_by=[("pickup_ts", "day")],
        key="trip_id",
        time_column="pickup_ts",
        example_filters=[
            "pickup_ts >= '2026-03-03' and pickup_ts < '2026-03-04'",
            "zone = 'Airport' and fare > 40",
            "trip_id >= 1000 and trip_id < 1200",
            "tip is null",
        ],
        seconds_per_row=20.0,
    ),
    "payments": Dataset(
        name="payments",
        title="Card payments",
        schema=pa.schema(
            [
                pa.field("payment_id", pa.int64(), nullable=False),
                pa.field("ts", pa.timestamp("us"), nullable=False),
                pa.field("merchant_id", pa.int32(), nullable=False),
                pa.field("card_bin", pa.string()),
                pa.field("amount", pa.decimal128(12, 2)),
                pa.field("currency", pa.string()),
                pa.field("country", pa.string()),
                pa.field("status", pa.string()),
            ]
        ),
        partition_by=[("ts", "day"), ("merchant_id", "bucket[8]")],
        key="payment_id",
        time_column="ts",
        example_filters=[
            "ts >= '2026-03-03' and ts < '2026-03-04'",
            "merchant_id = 42",
            "payment_id >= 5000 and payment_id < 5200",
            "amount > 500",
        ],
        seconds_per_row=30.0,
    ),
    "orders": Dataset(
        name="orders",
        title="E-commerce orders",
        schema=pa.schema(
            [
                pa.field("order_id", pa.int64(), nullable=False),
                pa.field("order_ts", pa.timestamp("us"), nullable=False),
                pa.field("customer_id", pa.int64()),
                pa.field("region", pa.string()),
                pa.field("items", pa.int32()),
                pa.field("total", pa.decimal128(12, 2)),
                pa.field("status", pa.string()),
            ]
        ),
        partition_by=[("order_ts", "month")],
        key="order_id",
        time_column="order_ts",
        example_filters=[
            "order_ts >= '2026-05-01'",
            "status = 'returned' and total > 200",
            "order_id >= 5000 and order_id < 5200",
            "customer_id = 777",
        ],
        seconds_per_row=900.0,
    ),
}


def get(name: str) -> Dataset:
    try:
        return DATASETS[name]
    except KeyError:
        raise ValueError(f"unknown dataset {name!r}; choose from {sorted(DATASETS)}") from None
