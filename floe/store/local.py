"""Local filesystem store.

``put`` writes a temp file, fsyncs it and renames it into place, so readers see
the old object or the new one, never a partial one.

``put_if_absent`` writes and fsyncs a temp file, then hard-links it to the
final name. ``link`` fails atomically if the name exists. An exclusive create
(``O_CREAT | O_EXCL``) followed by a write would not be enough: a reader could
open the file between the create and the write and see it empty.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from ..errors import NotFound
from .base import ObjectInfo, check_path

_TMP_PREFIX = ".tmp-"


class LocalStore:
    def __init__(self, root: str | os.PathLike, fsync: bool = True):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.fsync = fsync

    def __repr__(self) -> str:
        return f"LocalStore({str(self.root)!r})"

    def _p(self, path: str) -> Path:
        return self.root / check_path(path)

    def local_path(self, path: str) -> Path:
        """Filesystem path of an object, for readers that can open files directly."""
        return self._p(path)

    def _write_tmp(self, final: Path, data: bytes) -> Path:
        self._mkdir(final.parent)
        tmp = final.parent / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            if self.fsync:
                os.fsync(f.fileno())
        return tmp

    def _mkdir(self, d: Path) -> None:
        """Create ``d`` and any missing parents, syncing the directory each one is an entry of.

        ``put`` syncs the directory that holds the new file. A directory made
        here is itself an entry in its parent, so without this a power cut could
        lose a new partition directory that a durable version already points to.
        """
        missing = []
        while not d.is_dir():
            missing.append(d)
            d = d.parent
        for new in reversed(missing):
            new.mkdir(exist_ok=True)
            self._fsync_dir(new.parent)

    def _fsync_dir(self, d: Path) -> None:
        if not self.fsync:
            return
        try:
            fd = os.open(d, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def put(self, path: str, data: bytes) -> None:
        final = self._p(path)
        tmp = self._write_tmp(final, data)
        os.replace(tmp, final)
        self._fsync_dir(final.parent)

    def put_if_absent(self, path: str, data: bytes) -> bool:
        final = self._p(path)
        tmp = self._write_tmp(final, data)
        try:
            os.link(tmp, final)
        except FileExistsError:
            return False
        finally:
            os.unlink(tmp)
        self._fsync_dir(final.parent)
        return True

    def get(self, path: str) -> bytes:
        try:
            return self._p(path).read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise NotFound(path) from None

    def exists(self, path: str) -> bool:
        return self._p(path).is_file()

    def list(self, prefix: str) -> list[ObjectInfo]:
        # Walk the deepest directory that fully contains the prefix.
        head = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        base = self.root / head if head else self.root
        out: list[ObjectInfo] = []
        if not base.is_dir():
            return out
        for dirpath, _dirs, files in os.walk(base):
            for name in files:
                if name.startswith(_TMP_PREFIX):
                    continue
                full = Path(dirpath) / name
                rel = full.relative_to(self.root).as_posix()
                if rel.startswith(prefix):
                    try:
                        st = full.stat()
                    except FileNotFoundError:
                        continue
                    out.append(ObjectInfo(rel, st.st_size, int(st.st_mtime * 1000)))
        out.sort(key=lambda o: o.path)
        return out

    def delete(self, path: str) -> None:
        self._p(path).unlink(missing_ok=True)
