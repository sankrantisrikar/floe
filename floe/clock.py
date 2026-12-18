"""Clocks. Library code never reads wall time directly, so simulation can replace it."""

from __future__ import annotations

import threading
import time
from typing import Protocol


class Clock(Protocol):
    def now_ms(self) -> int:
        """Wall-clock milliseconds since the epoch. Used for snapshot timestamps."""

    def monotonic(self) -> float:
        """Seconds from an arbitrary origin, never decreasing. Used for leases."""

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class LogicalClock:
    """Deterministic clock for simulation. Time moves only when someone sleeps or ticks."""

    def __init__(self, start_ms: int = 1_767_225_600_000, tick_ms: int = 1):
        self._lock = threading.Lock()
        self._start_ms = start_ms
        self._t_us = 0
        self._tick_us = tick_ms * 1000

    def now_ms(self) -> int:
        with self._lock:
            self._t_us += self._tick_us
            return self._start_ms + self._t_us // 1000

    def monotonic(self) -> float:
        with self._lock:
            return self._t_us / 1_000_000

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._t_us += max(0, int(seconds * 1_000_000))
