"""A seeded, deterministic scheduler for concurrency tests (DESIGN.md section 7.6).

Each logical writer runs on its own thread, but only one thread runs at a time.
Every SimStore operation is a yield point: the running thread stops, and the
scheduler uses its seeded RNG to pick which waiting thread goes next and
whether to inject a fault into the operation it is about to perform. Between
yield points a thread runs alone, so with the same seed every run makes the
same choices in the same order. A failing run is replayed from its seed.

This is the style of simulation testing described for FoundationDB (Zhou et
al., SIGMOD 2021), scaled down to one process and library code that does not
know it is being simulated.
"""

from __future__ import annotations

import random
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..clock import LogicalClock
from ..errors import Crash
from ..store.memory import Fault, SimStore


@dataclass
class FaultRates:
    """Per-operation probabilities. Each is checked independently."""

    crash: float = 0.0  # a writer dies before or after the op
    ambiguous_claim: float = 0.0  # put_if_absent applies but reports "unknown"
    transient: float = 0.0  # op fails without effect; the store wrapper retries
    max_crashes: int = 1 << 30
    crash_writers: frozenset[str] | None = None  # None: any writer may crash


@dataclass
class Task:
    name: str
    fn: Callable[[], Any]
    state: str = "new"  # new, waiting, running, done
    result: Any = None
    error: BaseException | None = None
    crashed: bool = False
    pending: tuple[str, str] | None = None
    thread: threading.Thread | None = None


@dataclass
class TraceEvent:
    step: int
    task: str
    op: str
    path: str
    fault: str | None


class DeadlockError(RuntimeError):
    pass


@dataclass
class Scheduler:
    seed: int
    rates: FaultRates = field(default_factory=FaultRates)
    clock: LogicalClock = field(default_factory=LogicalClock)
    max_step_us: int = 2000
    timeout_s: float = 60.0

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)
        self._cv = threading.Condition()
        self._local = threading.local()
        self._tasks: dict[str, Task] = {}
        self._turn: str | None = None
        self._crashes = 0
        self.steps = 0
        self.trace: list[TraceEvent] = []

    # Wiring

    def store(self) -> SimStore:
        """A SimStore whose every operation goes through this scheduler."""
        return SimStore(clock=self.clock, hook=self.hook)

    def writer_seed(self, name: str) -> int:
        """A per-writer seed derived from the run seed, for that writer's Env RNG."""
        return random.Random(f"{self.seed}:{name}").getrandbits(64)

    def spawn(self, name: str, fn: Callable[[], Any]) -> None:
        if name in self._tasks:
            raise ValueError(f"duplicate task {name}")
        self._tasks[name] = Task(name, fn)

    # Called from worker threads, by the store

    def hook(self, op: str, path: str) -> Fault | None:
        name = getattr(self._local, "name", None)
        if name is None:
            return None  # an unmanaged thread, e.g. the test checking results afterwards
        with self._cv:
            task = self._tasks[name]
            task.state = "waiting"
            task.pending = (op, path)
            self._turn = None
            self._cv.notify_all()
            while self._turn != name:
                self._cv.wait()
            task.state = "running"
            fault = self._choose_fault(name, op)
            self.trace.append(
                TraceEvent(self.steps, name, op, path, fault.value if fault else None)
            )
            if fault in (Fault.CRASH, Fault.CRASH_AFTER):
                task.crashed = True
        return fault

    def _choose_fault(self, name: str, op: str) -> Fault | None:
        r = self.rates
        roll = self.rng.random  # always draw the same number of values per step
        c, a, t, side = roll(), roll(), roll(), roll()
        can_crash = self._crashes < r.max_crashes and (
            r.crash_writers is None or name in r.crash_writers
        )
        if can_crash and c < r.crash:
            self._crashes += 1
            return Fault.CRASH if side < 0.5 else Fault.CRASH_AFTER
        if op == "put_if_absent" and a < r.ambiguous_claim:
            return Fault.AMBIGUOUS
        if t < r.transient:
            return Fault.TRANSIENT
        return None

    def _body(self, task: Task) -> None:
        self._local.name = task.name
        with self._cv:
            task.state = "waiting"
            task.pending = ("start", "")
            self._cv.notify_all()
            while self._turn != task.name:
                self._cv.wait()
            task.state = "running"
        try:
            task.result = task.fn()
        except Crash as e:
            task.crashed = True
            task.error = e
        except BaseException as e:  # recorded and inspected by the test
            task.error = e
        finally:
            with self._cv:
                task.state = "done"
                self._turn = None
                self._cv.notify_all()

    # Driving

    def run(self) -> dict[str, Task]:
        for task in self._tasks.values():
            task.thread = threading.Thread(target=self._body, args=(task,), daemon=True)
            task.thread.start()
        with self._cv:
            while True:
                ok = self._cv.wait_for(
                    lambda: (
                        self._turn is None
                        and all(t.state in ("waiting", "done") for t in self._tasks.values())
                    ),
                    timeout=self.timeout_s,
                )
                if not ok:
                    raise DeadlockError(f"seed {self.seed}: scheduler stalled at step {self.steps}")
                runnable = sorted(n for n, t in self._tasks.items() if t.state == "waiting")
                if not runnable:
                    break
                pick = self.rng.choice(runnable)
                self.clock.advance(self.rng.randint(0, self.max_step_us) / 1_000_000)
                self.steps += 1
                self._turn = pick
                self._cv.notify_all()
        for task in self._tasks.values():
            task.thread.join(timeout=self.timeout_s)
        return dict(self._tasks)

    def trace_signature(self) -> list[tuple[str, str, str, str | None]]:
        return [(e.task, e.op, e.path, e.fault) for e in self.trace]
