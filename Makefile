.PHONY: install test test-unit test-integration db-up db-down migrate seed reset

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

# Local database from docker compose (make db-up). DB_HOST_PORT overrides the port.
LOCAL_DATABASE_URL ?= postgresql+psycopg://app:app@localhost:$${DB_HOST_PORT:-55432}/payments

migrate:
	DATABASE_URL=$(LOCAL_DATABASE_URL) uv run --frozen alembic upgrade head

PSQL = docker compose exec -T db psql -U app -d payments -v ON_ERROR_STOP=1 -1 -q -o /dev/null

# Adds missing demo firms; keeps existing balances, payments and firms.
seed:
	$(PSQL) < scripts/seed.sql

# Deletes all firms and payments, then seeds the PDF state.
reset:
	cat scripts/reset.sql scripts/seed.sql | $(PSQL)
