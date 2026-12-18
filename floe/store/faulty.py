"""Fault injection around any store, with the same semantics as ``SimStore``'s hook.

Used to run crash tests against the real filesystem: the operation really
happens (or does not) on disk, and the writer "dies" at the chosen point.
"""

from __future__ import annotations

from ..errors import AmbiguousError, Crash, TransientError
from .base import ObjectStore
from .memory import MUTATING, Fault, Hook


class FaultyStore:
    def __init__(self, inner: ObjectStore, hook: Hook | None = None):
        self.inner = inner
        self.hook = hook
        self.op_count = 0

    def __repr__(self) -> str:
        return f"FaultyStore({self.inner!r})"

    def _do(self, op: str, path: str, fn, *args):
        self.op_count += 1
        fault = self.hook(op, path) if self.hook else None
        if fault is Fault.AMBIGUOUS and op not in MUTATING:
            fault = None
        if fault is Fault.CRASH:
            raise Crash(f"injected crash before {op} {path}")
        if fault is Fault.TRANSIENT:
            raise TransientError(f"injected transient error on {op} {path}")
        result = fn(*args)
        if fault is Fault.CRASH_AFTER:
            raise Crash(f"injected crash after {op} {path}")
        if fault is Fault.AMBIGUOUS:
            raise AmbiguousError(f"injected ambiguous result on {op} {path}")
        return result

    def put(self, path, data):
        return self._do("put", path, self.inner.put, path, data)

    def put_if_absent(self, path, data):
        return self._do("put_if_absent", path, self.inner.put_if_absent, path, data)

    def get(self, path):
        return self._do("get", path, self.inner.get, path)

    def exists(self, path):
        return self._do("exists", path, self.inner.exists, path)

    def list(self, prefix):
        return self._do("list", prefix, self.inner.list, prefix)

    def delete(self, path):
        return self._do("delete", path, self.inner.delete, path)
