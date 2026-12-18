"""In-memory simulated store with injectable faults.

Before every operation the store calls ``hook(op, path)``. The hook may block
(the seeded scheduler uses this to interleave writers), raise, or return a
``Fault`` telling the store what to do:

- ``CRASH``: raise ``Crash`` before the operation happens.
- ``CRASH_AFTER``: apply the operation, then raise ``Crash``.
- ``TRANSIENT``: raise ``TransientError``; the operation did not happen.
- ``AMBIGUOUS``: apply the operation, then raise ``AmbiguousError``.
"""

from __future__ import annotations

import enum
import threading
from collections.abc import Callable

from ..clock import Clock, LogicalClock
from ..errors import AmbiguousError, Crash, NotFound, TransientError
from .base import ObjectInfo, check_path


class Fault(enum.Enum):
    CRASH = "crash"
    CRASH_AFTER = "crash_after"
    TRANSIENT = "transient"
    AMBIGUOUS = "ambiguous"


Hook = Callable[[str, str], "Fault | None"]

MUTATING = frozenset({"put", "put_if_absent", "delete"})


class SimStore:
    def __init__(self, clock: Clock | None = None, hook: Hook | None = None):
        self._objs: dict[str, tuple[bytes, int]] = {}
        self._lock = threading.Lock()
        self.clock = clock or LogicalClock()
        self.hook = hook
        self.op_count = 0

    def __repr__(self) -> str:
        return f"SimStore({len(self._objs)} objects)"

    def _before(self, op: str, path: str) -> Fault | None:
        with self._lock:
            self.op_count += 1
        fault = self.hook(op, path) if self.hook else None
        if fault is Fault.CRASH:
            raise Crash(f"injected crash before {op} {path}")
        if fault is Fault.TRANSIENT:
            raise TransientError(f"injected transient error on {op} {path}")
        if fault is Fault.AMBIGUOUS and op not in MUTATING:
            fault = None  # a read cannot have an unknown side effect; treat as normal
        return fault

    @staticmethod
    def _after(fault: Fault | None, op: str, path: str) -> None:
        if fault is Fault.CRASH_AFTER:
            raise Crash(f"injected crash after {op} {path}")
        if fault is Fault.AMBIGUOUS:
            raise AmbiguousError(f"injected ambiguous result on {op} {path}")

    def put(self, path: str, data: bytes) -> None:
        check_path(path)
        fault = self._before("put", path)
        with self._lock:
            self._objs[path] = (bytes(data), self.clock.now_ms())
        self._after(fault, "put", path)

    def put_if_absent(self, path: str, data: bytes) -> bool:
        check_path(path)
        fault = self._before("put_if_absent", path)
        with self._lock:
            if path in self._objs:
                created = False
            else:
                self._objs[path] = (bytes(data), self.clock.now_ms())
                created = True
        self._after(fault, "put_if_absent", path)
        return created

    def get(self, path: str) -> bytes:
        check_path(path)
        fault = self._before("get", path)
        with self._lock:
            obj = self._objs.get(path)
        self._after(fault, "get", path)
        if obj is None:
            raise NotFound(path)
        return obj[0]

    def exists(self, path: str) -> bool:
        check_path(path)
        fault = self._before("exists", path)
        with self._lock:
            found = path in self._objs
        self._after(fault, "exists", path)
        return found

    def list(self, prefix: str) -> list[ObjectInfo]:
        fault = self._before("list", prefix)
        with self._lock:
            out = [
                ObjectInfo(p, len(d), t) for p, (d, t) in self._objs.items() if p.startswith(prefix)
            ]
        self._after(fault, "list", prefix)
        out.sort(key=lambda o: o.path)
        return out

    def delete(self, path: str) -> None:
        check_path(path)
        fault = self._before("delete", path)
        with self._lock:
            self._objs.pop(path, None)
        self._after(fault, "delete", path)

    # Test helpers. These bypass the hook and do not count as operations.
    def paths(self) -> list[str]:
        with self._lock:
            return sorted(self._objs)

    def raw_size(self, prefix: str = "") -> int:
        with self._lock:
            return sum(len(d) for p, (d, _) in self._objs.items() if p.startswith(prefix))
