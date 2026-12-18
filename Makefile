.PHONY: install test lint fmt sim mutants

install:
	uv sync

test:
	uv run pytest

lint:
	uv run ruff check floe tests scripts
	uv run ruff format --check floe tests scripts

fmt:
	uv run ruff format floe tests

sim:  ## long simulation run: 3000 seeds per workload
	FLOE_SEEDS=3000 uv run pytest tests/test_concurrency.py -k "no_lost or serial"

mutants:  ## check that the simulation suite catches broken safety rules
	uv run python scripts/mutation_check.py
