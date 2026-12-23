"""The ObjectStore contract, run against both stores."""

import threading

import pytest

from floe import AmbiguousError, Crash, Fault, LocalStore, NotFound, SimStore, TransientError
from floe.store import RetryingStore


def test_put_get_overwrite(store):
    store.put("a/b.txt", b"one")
    assert store.get("a/b.txt") == b"one"
    store.put("a/b.txt", b"two")
    assert store.get("a/b.txt") == b"two"


def test_get_missing_raises(store):
    with pytest.raises(NotFound):
        store.get("nope")
    assert not store.exists("nope")


def test_put_if_absent_only_first_wins(store):
    assert store.put_if_absent("log/v1", b"first") is True
    assert store.put_if_absent("log/v1", b"second") is False
    assert store.get("log/v1") == b"first"


def test_list_by_prefix_sorted(store):
    for p in ["log/v00000002.json", "log/v00000001.json", "logx", "data/x.parquet"]:
        store.put(p, b"x")
    assert [o.path for o in store.list("log/v")] == ["log/v00000001.json", "log/v00000002.json"]
    assert [o.path for o in store.list("")] == sorted(
        ["log/v00000002.json", "log/v00000001.json", "logx", "data/x.parquet"]
    )
    assert store.list("missing/") == []


def test_delete_is_idempotent(store):
    store.put("x", b"1")
    store.delete("x")
    store.delete("x")
    assert not store.exists("x")


@pytest.mark.parametrize("bad", ["", "/abs", "a/../b", "a//b", "./a"])
def test_rejects_bad_paths(store, bad):
    with pytest.raises(ValueError):
        store.put(bad, b"x")


def test_local_put_if_absent_race_has_one_winner(tmp_path):
    store = LocalStore(tmp_path)
    winners = []
    barrier = threading.Barrier(16)

    def go(i):
        barrier.wait()
        if store.put_if_absent("log/v00000001.json", str(i).encode()):
            winners.append(i)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1
    assert store.get("log/v00000001.json") == str(winners[0]).encode()


def test_local_leaves_no_temp_files(tmp_path):
    store = LocalStore(tmp_path)
    store.put("a/x", b"1")
    store.put_if_absent("a/y", b"1")
    store.put_if_absent("a/y", b"2")
    assert sorted(p.name for p in (tmp_path / "a").iterdir()) == ["x", "y"]


def test_sim_faults():
    plan = {}
    store = SimStore(hook=lambda op, path: plan.get((op, path)))

    plan[("put", "a")] = Fault.CRASH
    with pytest.raises(Crash):
        store.put("a", b"1")
    assert "a" not in store.paths()

    plan[("put", "a")] = Fault.CRASH_AFTER
    with pytest.raises(Crash):
        store.put("a", b"1")
    assert store.paths() == ["a"]

    plan[("put_if_absent", "b")] = Fault.AMBIGUOUS
    with pytest.raises(AmbiguousError):
        store.put_if_absent("b", b"1")
    assert "b" in store.paths()  # it happened, the caller just was not told

    plan[("put", "c")] = Fault.TRANSIENT
    with pytest.raises(TransientError):
        store.put("c", b"1")
    assert "c" not in store.paths()


def test_crash_is_not_an_exception():
    # Library cleanup paths catch Exception. A crash must bypass all of them.
    assert not issubclass(Crash, Exception)


def test_retrying_store_retries_transient_only():
    failures = {"n": 2}

    def hook(op, path):
        if op == "put" and failures["n"]:
            failures["n"] -= 1
            return Fault.TRANSIENT
        return None

    inner = SimStore(hook=hook)
    store = RetryingStore(inner, sleep=lambda s: None)
    store.put("a", b"1")
    assert inner.get("a") == b"1"


def test_local_put_syncs_every_directory_it_creates(tmp_path, monkeypatch):
    """A new partition directory is an entry in its parent. Unless the parent is
    synced too, a power cut can lose the directory, and with it a data file that
    an already durable version points to."""
    store = LocalStore(tmp_path / "t")
    synced = []
    real = LocalStore._fsync_dir
    monkeypatch.setattr(
        LocalStore, "_fsync_dir", lambda self, d: (synced.append(d), real(self, d))[1]
    )
    store.put("data/day=1/zone=a/x.parquet", b"x")
    for d in ("data/day=1/zone=a", "data/day=1", "data", ""):
        assert store.root / d in synced, d
    synced.clear()
    store.put("data/day=1/zone=a/y.parquet", b"y")
    assert synced == [store.root / "data/day=1/zone=a"]  # nothing new to sync above it
