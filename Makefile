.PHONY: install test test-unit

install:
	uv sync --frozen

test:
	uv run --frozen pytest

test-unit:
	uv run --frozen pytest tests/unit
