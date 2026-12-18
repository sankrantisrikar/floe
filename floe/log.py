"""Finding and reading table versions (DESIGN.md section 4, step 1)."""

from __future__ import annotations

from .env import Env
from .errors import NotFound, TableNotFound
from .metadata import (
    HINT_PATH,
    Manifest,
    ManifestList,
    TableMetadata,
    VersionPointer,
    loads,
    log_path,
)


def latest_version(env: Env, at_least: int = 0) -> int:
    """The highest claimed version, or 0 if the table does not exist.

    The hint only saves probes. Versions are claimed in order and never removed,
    so probing forward from any existing version finds the latest one.
    """
    store = env.store
    v = at_least
    if v == 0:
        try:
            hint = int(store.get(HINT_PATH).decode())
        except (NotFound, ValueError):
            hint = 0
        if hint > 0 and store.exists(log_path(hint)):
            v = hint
        else:
            found = [o.path for o in store.list("log/v")]
            v = max((int(p[len("log/v") : len("log/v") + 8]) for p in found), default=0)
    while store.exists(log_path(v + 1)):
        v += 1
    return v


def read_pointer(env: Env, version: int) -> VersionPointer:
    key = log_path(version)
    hit = env.cache.get(key)
    if hit is None:
        hit = VersionPointer.from_dict(loads(env.store.get(key)))
        env.cache.put(key, hit)
    return hit


def read_metadata(env: Env, path: str) -> TableMetadata:
    hit = env.cache.get(path)
    if hit is None:
        hit = TableMetadata.from_dict(loads(env.store.get(path)))
        env.cache.put(path, hit)
    return hit


def load_version(env: Env, version: int) -> TableMetadata:
    return read_metadata(env, read_pointer(env, version).metadata)


def load_latest(env: Env, at_least: int = 0) -> TableMetadata:
    v = latest_version(env, at_least)
    if v == 0:
        raise TableNotFound(f"no table in {env.raw_store!r}")
    return load_version(env, v)


def read_manifest_list(env: Env, path: str) -> ManifestList:
    hit = env.cache.get(path)
    if hit is None:
        hit = ManifestList.from_dict(loads(env.store.get(path)))
        env.cache.put(path, hit)
    return hit


def read_manifest(env: Env, path: str) -> Manifest:
    hit = env.cache.get(path)
    if hit is None:
        hit = Manifest.from_dict(loads(env.store.get(path)))
        env.cache.put(path, hit)
    return hit
