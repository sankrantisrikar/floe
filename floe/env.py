"""Everything a table handle needs from the outside world, in one injectable place.

Simulation swaps the store, clock and random source to make runs reproducible.
"""

from __future__ import annotations

import os
import random
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .clock import Clock, SystemClock
from .store.base import ObjectStore, RetryingStore

Listener = Callable[[str, dict[str, Any]], None]


class ImmutableCache:
    """LRU cache for parsed metadata objects. Safe because those objects never change."""

    def __init__(self, capacity: int = 8192):
        self._data: OrderedDict[str, Any] = OrderedDict()
        self._cap = capacity
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        return None

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._cap:
                self._data.popitem(last=False)


@dataclass
class Env:
    store: ObjectStore
    clock: Clock = field(default_factory=SystemClock)
    rng: random.Random = field(default_factory=lambda: random.Random(int.from_bytes(os.urandom(8))))
    listeners: list[Listener] = field(default_factory=list)
    cache: ImmutableCache = field(default_factory=ImmutableCache)

    def __post_init__(self) -> None:
        if not isinstance(self.store, RetryingStore):
            self.raw_store = self.store
            self.store = RetryingStore(self.store, self.clock.sleep)
        else:
            self.raw_store = self.store.inner

    def new_id(self, prefix: str = "") -> str:
        return f"{prefix}{self.rng.getrandbits(64):016x}"

    def emit(self, kind: str, **data: Any) -> None:
        for listener in list(self.listeners):
            try:
                listener(kind, data)
            except Exception:  # an observer must never break a commit
                pass
