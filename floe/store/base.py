"""The object store contract.

The store is the only state shared between writers and readers. Its single
atomic primitive is ``put_if_absent``. Assumptions (see DESIGN.md section 2):
``put_if_absent`` is linearizable, and a ``get`` after a successful write sees it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..errors import TransientError


@dataclass(frozen=True)
class ObjectInfo:
    path: str
    size: int
    created_ms: int


@runtime_checkable
class ObjectStore(Protocol):
    def put(self, path: str, data: bytes) -> None:
        """Write a whole object. Readers never observe a partial object."""

    def put_if_absent(self, path: str, data: bytes) -> bool:
        """Create the object only if ``path`` does not exist. Return False if it does."""

    def get(self, path: str) -> bytes:
        """Return the object's bytes. Raise ``NotFound`` if absent."""

    def exists(self, path: str) -> bool: ...

    def list(self, prefix: str) -> list[ObjectInfo]:
        """All objects whose path starts with ``prefix``, sorted by path."""

    def delete(self, path: str) -> None:
        """Remove the object. Deleting a missing object is not an error."""


def check_path(path: str) -> str:
    if not path or path.startswith("/") or "\\" in path:
        raise ValueError(f"invalid store path: {path!r}")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError(f"invalid store path: {path!r}")
    return path


class RetryingStore:
    """Retries operations that failed with ``TransientError``.

    ``TransientError`` means the operation did not happen, so retrying is safe
    for every operation, including ``put_if_absent``. ``AmbiguousError`` is
    passed through: only the commit protocol knows how to resolve it.
    """

    def __init__(self, inner: ObjectStore, sleep, attempts: int = 6):
        self.inner = inner
        self._sleep = sleep
        self._attempts = attempts

    def _call(self, fn, *args):
        for i in range(self._attempts):
            try:
                return fn(*args)
            except TransientError:
                if i == self._attempts - 1:
                    raise
                self._sleep(0.001 * (2**i))

    def put(self, path, data):
        return self._call(self.inner.put, path, data)

    def put_if_absent(self, path, data):
        return self._call(self.inner.put_if_absent, path, data)

    def get(self, path):
        return self._call(self.inner.get, path)

    def exists(self, path):
        return self._call(self.inner.exists, path)

    def list(self, prefix):
        return self._call(self.inner.list, prefix)

    def delete(self, path):
        return self._call(self.inner.delete, path)
