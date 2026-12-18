.PHONY: install test test-ci deep lint fmt sim mutants web api demo bench

install:
	uv sync --all-groups
	cd web && npm ci

test:  ## full suite; writes results/test-report.json for the dashboard
	FLOE_REPORT=results/test-report.json uv run pytest

test-ci:  ## the CI run: larger Hypothesis profile
	HYPOTHESIS_PROFILE=ci FLOE_REPORT=results/test-report.json uv run pytest

deep:  ## long local soak: deep Hypothesis profile and 3000 seeds per simulation workload
	HYPOTHESIS_PROFILE=deep FLOE_SEEDS=3000 FLOE_REPORT=results/test-report.json uv run pytest

lint:
	uv run ruff check floe tests scripts api bench
	uv run ruff format --check floe tests scripts api bench

fmt:
	uv run ruff format floe tests scripts api bench

sim:  ## long simulation run: 3000 seeds per workload
	FLOE_SEEDS=3000 uv run pytest tests/test_concurrency.py -k "no_lost or serial"

mutants:  ## check that the simulation suite catches broken safety rules
	uv run python scripts/mutation_check.py

web:  ## build the dashboard into web/dist
	cd web && npm ci && npm run build

api:  ## API only, with auto-reload (pair with `cd web && npm run dev` on :5173)
	uv run --group api uvicorn api.app:app --reload --host 127.0.0.1 --port 8000

demo:  ## one command: install, build the dashboard, serve everything on http://127.0.0.1:8000
	uv sync --all-groups
	cd web && npm ci && npm run build
	@echo "Floe dashboard: http://127.0.0.1:8000"
	uv run --group api uvicorn api.app:app --host 127.0.0.1 --port 8000

bench:  ## all benchmarks; each writes results/bench-*.json with the hardware it ran on
	uv run python bench/commits.py
	uv run python bench/commits.py --pause-ms 20
	uv run python bench/planning.py
	for d in trips payments orders; do uv run python bench/skipping.py --dataset $$d; done
	for d in trips payments orders; do uv run python bench/compaction.py --dataset $$d; done
