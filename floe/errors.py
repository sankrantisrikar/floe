"""Exceptions raised by Floe.

Store errors model what an object store can do to a caller. ``Crash`` is a
``BaseException`` on purpose: it stands for the process dying, so no library
``except Exception`` cleanup path may run after it.
"""

from __future__ import annotations


class FloeError(Exception):
    """Base class for Floe errors."""


class NotFound(FloeError):
    """The object does not exist."""


class StoreError(FloeError):
    """A store operation failed."""


class TransientError(StoreError):
    """The operation did not happen. Retrying it is safe."""


class AmbiguousError(StoreError):
    """The operation may or may not have happened. The caller cannot tell."""


class Crash(BaseException):
    """Injected process death. Nothing after this point runs in the writer."""


class TableExists(FloeError):
    pass


class TableNotFound(FloeError):
    pass


class SchemaError(FloeError):
    pass


class CommitConflict(FloeError):
    """The commit could not be applied on top of the latest table version."""


class CommitFenced(FloeError):
    """The commit ran past its lease and refused to claim a version."""


class SnapshotNotFound(FloeError):
    pass


class NothingToCommit(FloeError):
    """The operation found no work to do (for example, no files to compact)."""
