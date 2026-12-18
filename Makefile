.PHONY: install test lint fmt

install:
	uv sync

test:
	uv run pytest

lint:
	uv run ruff check floe tests
	uv run ruff format --check floe tests

fmt:
	uv run ruff format floe tests
