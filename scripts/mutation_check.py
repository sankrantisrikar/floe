"""Break one safety rule at a time and check that the simulation suite notices.

A passing concurrency suite is only evidence if it can fail. Each mutant below
disables one protection from DESIGN.md sections 4 and 5; the script runs the
seeded workloads and reports the first seed that catches it.

    uv run python scripts/mutation_check.py
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "tests")]

import test_concurrency as tc  # noqa: E402

import floe.commit as commit_mod  # noqa: E402
import floe.conflicts as conflicts_mod  # noqa: E402
from floe.errors import AmbiguousError  # noqa: E402


@contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


real_check = conflicts_mod.check


def check_without_added_files(kind, **kw):
    kw["may_match"] = lambda f: False  # never treat concurrently added rows as a conflict
    return real_check(kind, **kw)


def check_without_rollback(kind, **kw):
    kw["concurrent"] = [c for c in kw["concurrent"] if c.operation != "rollback"]
    if kind == "rollback":
        return None
    return real_check(kind, **kw)


def check_nothing(kind, **kw):
    return None


real_build = commit_mod._build_snapshot_manifests


def build_ignoring_missing(ctx, base, change, snapshot_id, attempt):
    # Drop removals of files that are no longer live instead of failing.
    live = set()
    snap = base.current_snapshot()
    if snap:
        for ref in commit_mod.read_manifest_list(ctx.env, snap.manifest_list).manifests:
            live |= {e.file.path for e in commit_mod.read_manifest(ctx.env, ref.path).entries}
    change.removed = {p for p in change.removed if p in live}
    return real_build(ctx, base, change, snapshot_id, attempt)


real_claim = commit_mod.claim


def claim_trusting_ambiguous_as_lost(env, pointer):
    try:
        return env.store.put_if_absent(
            commit_mod.log_path(pointer.version), commit_mod.dumps(pointer.to_dict())
        )
    except AmbiguousError:
        return False  # wrong: the write may have landed


MUTANTS = {
    "delete ignores rows added concurrently": [
        (conflicts_mod, "check", check_without_added_files),
    ],
    "rollback conflicts disabled": [(conflicts_mod, "check", check_without_rollback)],
    "no validation, and removing a dead file is silently skipped": [
        (conflicts_mod, "check", check_nothing),
        (commit_mod, "_build_snapshot_manifests", build_ignoring_missing),
    ],
    "ambiguous claim treated as a lost race": [
        (commit_mod, "claim", claim_trusting_ambiguous_as_lost),
    ],
}


def first_failing_seed(n_seeds: int) -> str | None:
    for seed in range(n_seeds):
        for runner, s in ((tc.run_mixed, 1_000_000 + seed), (tc.run_appenders, seed)):
            try:
                runner(s)
            except AssertionError as e:
                return f"{runner.__name__} seed {s}: {str(e).splitlines()[0][:120]}"
    return None


def main() -> int:
    survived = 0
    for name, patches in MUTANTS.items():
        stack = [patched(*p) for p in patches]
        for cm in stack:
            cm.__enter__()
        # The ops modules import `conflicts` as a module, so patching the attribute is enough.
        try:
            caught = first_failing_seed(300)
        finally:
            for cm in reversed(stack):
                cm.__exit__(None, None, None)
        print(
            f"{'CAUGHT ' if caught else 'SURVIVED'} {name}"
            + (f"\n         {caught}" if caught else "")
        )
        survived += caught is None
    return 1 if survived else 0


if __name__ == "__main__":
    raise SystemExit(main())
