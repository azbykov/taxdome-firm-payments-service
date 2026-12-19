.PHONY: install test test-unit test-integration db-up db-down

install:
	uv sync --frozen

test:
	uv run --frozen pytest

test-unit:
	uv run --frozen pytest tests/unit

test-integration:
	uv run --frozen pytest tests/integration

db-up:
	docker compose up -d --wait db

db-down:
	docker compose down
