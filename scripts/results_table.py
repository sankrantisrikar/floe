"""Write the results tables in README.md and docs/benchmarks.md from results/.

    uv run python scripts/results_table.py          # rewrite the tables
    uv run python scripts/results_table.py --check  # fail if they are out of date (CI)

Tables sit between ``<!-- results:NAME -->`` and ``<!-- /results -->`` markers.
Nothing between the markers is written by hand, so each number traces to a file.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
R = ROOT / "results"


def load(name: str) -> dict:
    return json.loads((R / name).read_text())


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def commits() -> None:
    a = load("bench-commits.json")
    paced = sorted(R.glob("bench-commits-paced-*.json"))
    b = json.loads(paced[0].read_text()) if paced else None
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


def baseline() -> None:
    b = load("bench-baseline.json")
    print(
        "**Against a plain folder of Parquet files** (`results/bench-baseline.json`; median, with the middle half of the samples in brackets)\n"
    )
    print("| Measurement | Samples | Plain folder | Floe | Floe / plain |")
    print("|---|---|---|---|---|")
    for c in b["comparisons"]:
        ratio = c["floe_ms"] / c["plain_ms"]
        (p1, p3), (f1, f3) = c["plain_quartiles_ms"], c["floe_quartiles_ms"]
        print(
            f"| {c['name']} | {c['samples']} each | {c['plain_ms']} ms ({p1} to {p3}) "
            f"| {c['floe_ms']} ms ({f1} to {f3}) | {ratio:.1f}x |"
        )
    print()


def breakdown() -> None:
    b = load("bench-breakdown.json")
    print(
        f"**Where a Floe query spends its time** (`results/bench-breakdown.json`, medians of {b['reps']})\n"
    )
    print("| Query | Files read | Open the table | Plan | Read and filter files | Run the SQL |")
    print("|---|---|---|---|---|---|")
    for q in b["queries"]:
        print(
            f"| {q['name']} | {q['files_read']} | {q['open_ms']} ms | {q['plan_ms']} ms "
            f"| {q['read_ms']} ms | {q['sql_ms']} ms |"
        )
    print()


def mutants() -> None:
    lines = (R / "mutation-check.txt").read_text().splitlines()
    rows = [re.match(r"(CAUGHT|SURVIVED)\s+(\S+): (\d+) failing", x) for x in lines]
    rows = [m for m in rows if m]
    caught = sum(m[1] == "CAUGHT" for m in rows)
    print(
        f"**Broken on purpose** (`results/mutation-check.txt`): {caught} of {len(rows)} mutants caught.\n"
    )
    print("| Mutant | Result | Failing tests |")
    print("|---|---|---|")
    for m in rows:
        print(f"| {m[2]} | {m[1].lower()} | {m[3]} |")
    print()


def environment() -> None:
    print("| File | Commit | Date | Python | pyarrow | DuckDB | Load at start |")
    print("|---|---|---|---|---|---|---|")
    lines = set()
    for f in sorted(R.glob("bench-*.json")):
        d = json.loads(f.read_text())
        lines.add(d["hardware_line"])
        v = d["versions"]
        dirty = " (dirty)" if d.get("git_dirty") else ""
        print(
            f"| `{f.name}` | {d['git_commit']}{dirty} | {d['generated_at'][:10]} "
            f"| {v['python']} | {v['pyarrow']} | {v['duckdb']} | {d.get('load_at_start', '-')} |"
        )
    print("\nMachine: " + "; ".join(sorted(lines)) + ".\n")


def summary() -> None:
    """The short table in the README."""
    t = load("test-report.json")
    mut = (R / "mutation-check.txt").read_text().splitlines()
    mut = [m for m in mut if m.startswith(("CAUGHT", "SURVIVED"))]
    caught = sum(m.startswith("CAUGHT") for m in mut)
    base = {c["name"]: c for c in load("bench-baseline.json")["comparisons"]}
    runs = load("bench-commits.json")["runs"]
    plan = load("bench-planning.json")["runs"][-1]
    skip = load("bench-skipping-payments.json")["queries"]
    merchant = next(q for q in skip if q["filter"].startswith("merchant_id"))
    pay = load("bench-compaction-payments.json")
    print("| What | Baseline | Floe |")
    print("|---|---|---|")
    for name, c in base.items():
        print(f"| {name} | plain Parquet folder: {c['plain_ms']} ms | {c['floe_ms']} ms |")
    print(
        f"| Files skipped for `{merchant['filter']}` "
        f"| no partitioning: {pct(merchant['unpartitioned']['skipped_share'])} "
        f"| bucketed by merchant: {pct(merchant['partitioned']['skipped_share'])} |"
    )
    print(
        f"| Query over {pay['files_before']:,} small files | before compaction: {pay['query_ms_before']} ms "
        f"| after, {pay['files_after']:,} files: {pay['query_ms_after']} ms |"
    )
    print(
        f"| Commits per second, back to back | {runs[0]['writers']} writer: {runs[0]['commits_per_s']} "
        f"| {runs[-1]['writers']} writers: {runs[-1]['commits_per_s']} |"
    )
    print(
        f"| Planning over {plan['files']:,} files, metadata not cached | - "
        f"| {plan['plans']['none_cold']['median_ms']} ms |"
    )
    print(
        f"\nTests: {t['totals']['passed']:,} passed and {t['totals']['failed']} failed at commit "
        f"{t['git_commit']} (`make deep`: Hypothesis profile `{t['hypothesis_profile']}`, "
        f"{t['sim_seeds']:,} seeds per simulation workload). "
        f"The suite caught {caught} of {len(mut)} versions of the library broken on purpose.\n"
    )
    print(f"Machine: {load('bench-commits.json')['hardware_line']}.\n")


BLOCKS = {
    f.__name__: f
    for f in (summary, tests, mutants, baseline, breakdown, commits, planning, skipping, compaction)
} | {"environment": environment}


def render(name: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        BLOCKS[name]()
    return out.getvalue().strip()


def main() -> int:
    check = "--check" in sys.argv[1:]
    stale = []
    for path in (ROOT / "README.md", ROOT / "docs" / "benchmarks.md"):
        old = path.read_text()
        new = re.sub(
            r"(<!-- results:(\w+) -->\n).*?(<!-- /results -->)",
            lambda m: f"{m[1]}{render(m[2])}\n{m[3]}",
            old,
            flags=re.S,
        )
        if new != old:
            stale.append(path.name)
            if not check:
                path.write_text(new)
    if stale:
        print(f"{'out of date' if check else 'updated'}: {', '.join(stale)}")
    return 1 if check and stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
