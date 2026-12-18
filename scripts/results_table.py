"""Print the README's results tables from the files in results/.

    uv run python scripts/results_table.py

Every number in the README's results section is copied from this output,
so each one traces to a named file.
"""

from __future__ import annotations

import json
from pathlib import Path

R = Path(__file__).resolve().parents[1] / "results"


def load(name: str) -> dict:
    return json.loads((R / name).read_text())


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def commits() -> None:
    a = load("bench-commits.json")
    paced = sorted(R.glob("bench-commits-paced-*.json"))
    b = json.loads(paced[0].read_text()) if paced else None
    print(f"Hardware: {a['hardware_line']}\n")
    print("**Commit throughput** (`results/bench-commits.json`", end="")
    print(f", `results/{paced[0].name}`)" if b else ")", end="\n\n")
    print(
        "| Writers | Back to back: commits/s | attempts per commit | busiest writer's share "
        "| 20 ms pause: commits/s | attempts per commit | busiest writer's share | gave up |"
    )
    print("|---|---|---|---|---|---|---|---|")
    pb = {r["writers"]: r for r in b["runs"]} if b else {}
    for r in a["runs"]:
        p = pb.get(r["writers"], {})
        print(
            f"| {r['writers']} | {r['commits_per_s']} | {r['mean_attempts']} | {pct(r['top_writer_share'])} "
            f"| {p.get('commits_per_s', 'n/a')} | {p.get('mean_attempts', 'n/a')} "
            f"| {pct(p.get('top_writer_share'))} | {r['gave_up']} / {p.get('gave_up', 'n/a')} |"
        )
    print()


def planning() -> None:
    p = load("bench-planning.json")
    print("**Scan planning time** (`results/bench-planning.json`, median of", p["reps"], "runs)\n")
    print(
        "| Data files | Manifests | No filter, cold | No filter, warm | One day of 100, cold | One day, warm | Files kept (one day) |"
    )
    print("|---|---|---|---|---|---|---|")
    for r in p["runs"]:
        x = r["plans"]
        print(
            f"| {r['files']:,} | {x['none_cold']['manifests_total']} | {x['none_cold']['median_ms']} ms "
            f"| {x['none_warm']['median_ms']} ms | {x['one_day_cold']['median_ms']} ms "
            f"| {x['one_day_warm']['median_ms']} ms | {x['one_day_cold']['files_planned']:,} |"
        )
    print()


def skipping() -> None:
    print(
        "**Files skipped by the planner** (`results/bench-skipping-<dataset>.json`, 200,000 rows in 40 appends)\n"
    )
    print("| Dataset | Filter | Partitioned: files skipped | Unpartitioned: files skipped |")
    print("|---|---|---|---|")
    for ds in ("trips", "payments", "orders"):
        s = load(f"bench-skipping-{ds}.json")
        for q in s["queries"]:
            a, b = q["partitioned"], q["unpartitioned"]
            print(
                f"| {ds} | `{q['filter']}` | {pct(a['skipped_share'])} of {a['files_total']} "
                f"| {pct(b['skipped_share'])} of {b['files_total']} |"
            )
    print()


def compaction() -> None:
    print(
        "**Compaction and metadata size** (`results/bench-compaction-<dataset>.json`, 100,000 rows in 400 appends)\n"
    )
    print(
        "| Dataset | Files before / after | Query before | Query after | Speed-up "
        "| Metadata / data, before compaction | after expiry and GC |"
    )
    print("|---|---|---|---|---|---|---|")
    for ds in ("trips", "payments", "orders"):
        c = load(f"bench-compaction-{ds}.json")
        print(
            f"| {ds} | {c['files_before']:,} / {c['files_after']:,} | {c['query_ms_before']} ms "
            f"| {c['query_ms_after']} ms | {c['speedup']}x "
            f"| {pct(c['storage_before_compaction']['metadata_share_of_data'])} "
            f"| {pct(c['storage_after_expire_and_gc']['metadata_share_of_data'])} |"
        )
    print()


def tests() -> None:
    t = load("test-report.json")
    print(
        f"**Tests** (`results/test-report.json`, {t['generated_at']}, commit {t['git_commit']}, "
        f"Hypothesis profile `{t['hypothesis_profile']}`, {t['sim_seeds']} seeds per simulation workload): "
        f"{t['totals']['passed']} passed, {t['totals']['failed']} failed.\n"
    )
    print("| # | Property | Tests | Passed | Generated cases / checked states |")
    print("|---|---|---|---|---|")
    for n, p in t["properties"].items():
        print(f"| {n} | {p['name']} | {p['tests']} | {p['passed']} | {p['examples']:,} |")
    print()


if __name__ == "__main__":
    tests()
    commits()
    planning()
    skipping()
    compaction()
