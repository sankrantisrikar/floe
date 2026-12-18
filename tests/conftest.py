import datetime as dt

import pyarrow as pa
import pytest

from floe import LocalStore, LogicalClock, SimStore


@pytest.fixture(params=["local", "sim"])
def store(request, tmp_path):
    if request.param == "local":
        return LocalStore(tmp_path / "table", fsync=False)
    return SimStore(clock=LogicalClock())


TRIPS_SCHEMA = pa.schema(
    [
        pa.field("trip_id", pa.int64(), nullable=False),
        pa.field("pickup_ts", pa.timestamp("us"), nullable=False),
        pa.field("zone", pa.string()),
        pa.field("fare", pa.float64()),
    ]
)


def trips(start: int, n: int, day: int = 1) -> pa.Table:
    base = dt.datetime(2026, 3, day)
    return pa.table(
        {
            "trip_id": list(range(start, start + n)),
            "pickup_ts": [base + dt.timedelta(minutes=17 * i) for i in range(n)],
            "zone": [f"z{(start + i) % 7}" for i in range(n)],
            "fare": [round(2.5 + ((start + i) * 37 % 1000) / 10, 2) for i in range(n)],
        },
        schema=TRIPS_SCHEMA,
    )


def ids(t: pa.Table) -> list[int]:
    return sorted(t.column("trip_id").to_pylist())


# Hypothesis profiles --------------------------------------------------------
# dev: quick local runs. ci: the GitHub Actions run. deep: long local soak.

import os  # noqa: E402

from hypothesis import HealthCheck, settings  # noqa: E402

_common = dict(
    deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large]
)
settings.register_profile("dev", max_examples=40, stateful_step_count=25, **_common)
settings.register_profile("ci", max_examples=150, stateful_step_count=40, **_common)
settings.register_profile("deep", max_examples=1000, stateful_step_count=60, **_common)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

if os.environ.get("FLOE_MUTANT"):
    import mutants

    mutants.apply(os.environ["FLOE_MUTANT"])


# Property report ------------------------------------------------------------
# Tests are tagged with @pytest.mark.prop(n, ...). When FLOE_REPORT names a
# file, the session writes per-property results there for the dashboard's
# Safety panel. Nothing in the report is typed by hand.

PROPERTIES = {
    1: "Atomicity",
    2: "Isolation",
    3: "No lost updates",
    4: "Model equivalence",
    5: "Time travel",
    6: "Schema evolution",
    7: "Compaction safety",
    8: "Pruning soundness",
    9: "Garbage collection safety",
}

_examples: dict[int, int] = {}
_results: list[dict] = []


def count_examples(prop: int, n: int = 1) -> None:
    """Count generated examples or checked states toward a property."""
    _examples[prop] = _examples.get(prop, 0) + n


def pytest_configure(config):
    config.addinivalue_line("markers", "prop(*ns): property numbers this test checks")


def pytest_runtest_logreport(report):
    if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
        _results.append(
            {
                "nodeid": report.nodeid,
                "outcome": report.outcome,
                "duration": report.duration,
                "props": list(getattr(report, "_floe_props", ())),
            }
        )


import pytest  # noqa: E402


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    props = []
    for m in item.iter_markers("prop"):
        props.extend(m.args)
    rep._floe_props = tuple(sorted(set(props)))


def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get("FLOE_REPORT")
    if not path:
        return
    import datetime as _dt
    import json
    import platform
    import subprocess
    import sys

    def git(*args):
        try:
            return subprocess.check_output(
                ["git", *args], text=True, stderr=subprocess.DEVNULL
            ).strip()
        except Exception:
            return None

    props = {}
    for n, name in PROPERTIES.items():
        rs = [r for r in _results if n in r["props"]]
        props[str(n)] = {
            "name": name,
            "tests": len(rs),
            "passed": sum(r["outcome"] == "passed" for r in rs),
            "failed": sum(r["outcome"] == "failed" for r in rs),
            "skipped": sum(r["outcome"] == "skipped" for r in rs),
            "duration_s": round(sum(r["duration"] for r in rs), 2),
            "examples": _examples.get(n, 0),
            "failures": [r["nodeid"] for r in rs if r["outcome"] == "failed"][:20],
        }
    report = {
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
        "git_commit": git("rev-parse", "--short", "HEAD"),
        "git_dirty": bool(git("status", "--porcelain")),
        "python": sys.version.split()[0],
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "hypothesis_profile": os.environ.get("HYPOTHESIS_PROFILE", "dev"),
        "sim_seeds": int(os.environ.get("FLOE_SEEDS", "150")),
        "totals": {
            "tests": len(_results),
            "passed": sum(r["outcome"] == "passed" for r in _results),
            "failed": sum(r["outcome"] == "failed" for r in _results),
            "skipped": sum(r["outcome"] == "skipped" for r in _results),
        },
        "properties": props,
        "exit_status": int(exitstatus),
    }
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(report, f, indent=2)
