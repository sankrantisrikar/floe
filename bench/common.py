"""Shared helpers for benchmarks: hardware facts and result files.

Every benchmark writes ``results/bench-<name>.json`` with the machine it ran
on, read from the system at run time (never typed in), the library versions,
the git commit and the seed.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
# One-minute load average when the benchmark started, before its own work adds to it.
LOAD_AT_START = round(os.getloadavg()[0], 1)


def _run(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False).stdout.strip()
    except OSError:
        return ""


def hardware() -> dict[str, Any]:
    info: dict[str, Any] = {
        "os": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
    }
    if sys.platform == "darwin":
        info["cpu"] = _run("sysctl", "-n", "machdep.cpu.brand_string")
        mem = _run("sysctl", "-n", "hw.memsize")
        info["memory_gb"] = round(int(mem) / 2**30) if mem.isdigit() else None
        info["os"] = f"macOS {_run('sw_vers', '-productVersion')}"
        disk = _run("diskutil", "info", "/")
        solid = "Solid State:" in disk and "Yes" in disk.split("Solid State:")[1].splitlines()[0]
        fs = ""
        for line in disk.splitlines():
            if "File System Personality:" in line:
                fs = line.split(":", 1)[1].strip()
        info["disk"] = f"{'SSD' if solid else 'disk'}, {fs or 'unknown filesystem'}"
    elif sys.platform.startswith("linux"):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                info["cpu"] = line.split(":", 1)[1].strip()
                break
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal"):
                info["memory_gb"] = round(int(line.split()[1]) / 2**20)
    return info


def hardware_line(h: dict[str, Any] | None = None) -> str:
    h = h or hardware()
    parts = [h.get("cpu") or h.get("machine"), f"{h.get('cpu_count')} cores"]
    if h.get("memory_gb"):
        parts.append(f"{h['memory_gb']} GB RAM")
    parts.append(h.get("os", ""))
    if h.get("disk"):
        parts.append(f"local {h['disk']}")
    return ", ".join(p for p in parts if p)


def versions() -> dict[str, str]:
    import duckdb
    import pyarrow

    return {
        "python": platform.python_version(),
        "pyarrow": pyarrow.__version__,
        "duckdb": duckdb.__version__,
    }


def write(
    name: str, data: dict[str, Any], *, seed: int | None = None, dataset: str | None = None
) -> Path:
    RESULTS.mkdir(exist_ok=True)
    out = {
        "benchmark": name,
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "git_commit": _run("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD") or None,
        "load_at_start": LOAD_AT_START,
        "git_dirty": bool(
            _run("git", "-C", str(ROOT), "status", "--porcelain", "--", "floe", "bench")
        ),
        "hardware": hardware(),
        "hardware_line": hardware_line(),
        "versions": versions(),
        "seed": seed,
        "dataset": dataset,
        **data,
    }
    path = RESULTS / f"bench-{name}.json"
    path.write_text(json.dumps(out, indent=2) + "\n")
    print(f"wrote {path.relative_to(ROOT)}")
    return path
