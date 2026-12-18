"""The reference model. Deliberately simple enough to be obviously right.

A table is a list of snapshots; a snapshot is a list of rows; a row is a dict
from column name to a Python value. Every operation is a direct list
manipulation. Nothing here imports ``floe``: the oracle shares no code with the
library it judges.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable
from typing import Any

Row = dict[str, Any]


class Oracle:
    def __init__(self, columns: list[str]):
        self.columns = list(columns)
        self.snapshots: list[list[Row]] = []  # index k = the k-th snapshot ever committed

    @property
    def current(self) -> list[Row]:
        return self.snapshots[-1] if self.snapshots else []

    def _commit(self, rows: list[Row]) -> int:
        self.snapshots.append([dict(r) for r in rows])
        return len(self.snapshots) - 1

    def append(self, rows: list[Row]) -> int:
        filled = [{c: r.get(c) for c in self.columns} for r in rows]
        return self._commit(self.current + filled)

    def delete(self, pred: Callable[[Row], bool]) -> int:
        return self._commit([r for r in self.current if not pred(r)])

    def compact(self) -> int:
        return self._commit(self.current)  # same rows, new snapshot

    def rollback(self, k: int) -> int:
        return self._commit(self.snapshots[k])

    # Schema changes (milestone 5) are renames of dict keys, removals, and new keys set to None.


def canon_value(v: Any) -> Any:
    if isinstance(v, float) and math.isnan(v):
        return ("nan",)  # NaN != NaN, so compare a stand-in
    return v


def canon(rows: list[Row], columns: list[str]) -> Counter:
    """Rows as an order-independent multiset, so duplicates are counted."""
    return Counter(tuple((c, canon_value(r.get(c))) for c in columns) for r in rows)
