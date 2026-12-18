.PHONY: install test test-ci deep lint fmt sim mutants

install:
	uv sync

test:  ## full suite; writes results/test-report.json for the dashboard
	FLOE_REPORT=results/test-report.json uv run pytest

test-ci:  ## the CI run: larger Hypothesis profile
	HYPOTHESIS_PROFILE=ci FLOE_REPORT=results/test-report.json uv run pytest

deep:  ## long local soak: deep Hypothesis profile and 3000 seeds per simulation workload
	HYPOTHESIS_PROFILE=deep FLOE_SEEDS=3000 FLOE_REPORT=results/test-report.json uv run pytest

lint:
	uv run ruff check floe tests scripts
	uv run ruff format --check floe tests scripts

fmt:
	uv run ruff format floe tests

sim:  ## long simulation run: 3000 seeds per workload
	FLOE_SEEDS=3000 uv run pytest tests/test_concurrency.py -k "no_lost or serial"

mutants:  ## check that the simulation suite catches broken safety rules
	uv run python scripts/mutation_check.py
