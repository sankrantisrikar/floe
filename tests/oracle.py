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
    """Snapshots are stored as committed, with the column names of that moment.

    Schema changes are kept as a list of steps. The current table, or an old
    snapshot viewed with today's columns, is the stored rows with every later
    step replayed on them: ``add`` sets a new key to None, ``drop`` removes a
    key, ``rename`` moves a value to a new key, ``widen`` converts values,
    ``reorder`` does nothing to a dict. The oracle never sees a column id.
    """

    def __init__(self, columns: list[str]):
        self.columns = list(columns)
        self.snapshots: list[list[Row]] = []  # index k = the k-th snapshot ever committed
        self.snap_columns: list[list[str]] = []
        self._snap_steps: list[int] = []
        self.steps: list[tuple] = []

    # Views

    def view(self, k: int) -> list[Row]:
        """Snapshot ``k`` as it reads with the current columns."""
        rows = [dict(r) for r in self.snapshots[k]]
        for step in self.steps[self._snap_steps[k] :]:
            for r in rows:
                _replay(step, r)
        return rows

    @property
    def current(self) -> list[Row]:
        return self.view(len(self.snapshots) - 1) if self.snapshots else []

    def _commit(self, rows: list[Row]) -> int:
        self.snapshots.append([dict(r) for r in rows])
        self.snap_columns.append(list(self.columns))
        self._snap_steps.append(len(self.steps))
        return len(self.snapshots) - 1

    def _fill(self, rows: list[Row]) -> list[Row]:
        return [{c: r.get(c) for c in self.columns} for r in rows]

    # Data operations

    def append(self, rows: list[Row]) -> int:
        return self._commit(self.current + self._fill(rows))

    def delete(self, pred: Callable[[Row], bool]) -> int:
        return self._commit([r for r in self.current if not pred(r)])

    def overwrite(self, pred: Callable[[Row], bool], rows: list[Row]) -> int:
        return self._commit([r for r in self.current if not pred(r)] + self._fill(rows))

    def upsert(self, rows: list[Row], key: list[str]) -> int:
        incoming = {tuple(r[k] for k in key) for r in rows}

        def replaced(r: Row) -> bool:
            k = tuple(r.get(c) for c in key)
            return None not in k and k in incoming

        return self._commit([r for r in self.current if not replaced(r)] + self._fill(rows))

    def compact(self) -> int:
        return self._commit(self.current)  # same rows, new snapshot

    def rollback(self, k: int) -> int:
        return self._commit(self.view(k))

    # Schema changes: no snapshot, only a new current column list

    def schema(self, step: tuple) -> None:
        kind = step[0]
        if kind == "add":
            self.columns.append(step[1])
        elif kind == "drop":
            self.columns.remove(step[1])
        elif kind == "rename":
            self.columns[self.columns.index(step[1])] = step[2]
        elif kind == "reorder":
            self.columns = list(step[1])
        self.steps.append(step)


def _replay(step: tuple, r: Row) -> None:
    kind = step[0]
    if kind == "add":
        r[step[1]] = None
    elif kind == "drop":
        r.pop(step[1], None)
    elif kind == "rename":
        r[step[2]] = r.pop(step[1], None)
    elif kind == "widen" and r.get(step[1]) is not None:
        r[step[1]] = step[2](r[step[1]])


def canon_value(v: Any) -> Any:
    if isinstance(v, float) and math.isnan(v):
        return ("nan",)  # NaN != NaN, so compare a stand-in
    return v


def canon(rows: list[Row], columns: list[str]) -> Counter:
    """Rows as an order-independent multiset, so duplicates are counted."""
    return Counter(tuple((c, canon_value(r.get(c))) for c in columns) for r in rows)
