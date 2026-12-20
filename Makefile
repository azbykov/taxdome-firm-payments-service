.PHONY: install test test-unit test-integration test-compose db-up db-down up down clean logs migrate seed reset sample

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

# The whole system: PostgreSQL, migrate (schema + demo firms), app1, app2, nginx.
# The service answers on http://localhost:$${APP_PORT:-8080}.
up:
	docker compose up -d --build --wait

# Stops the system; the database volume (payments, balances) is kept.
down:
	docker compose down

# Stops the system and deletes the database volume.
clean:
	docker compose down -v

logs:
	docker compose logs -f app1 app2

# Against the system started by make up. Resets its demo data first.
test-compose:
	COMPOSE_TESTS=1 uv run --frozen pytest tests/compose

# Local database from docker compose (make db-up). DB_HOST_PORT overrides the port.
LOCAL_DATABASE_URL ?= postgresql+psycopg://app:app@localhost:$${DB_HOST_PORT:-55432}/payments

migrate:
	DATABASE_URL=$(LOCAL_DATABASE_URL) uv run --frozen alembic upgrade head

PSQL = docker compose exec -T db psql -U app -d payments -v ON_ERROR_STOP=1 -1 -q -o /dev/null

# Adds missing demo firms; keeps existing balances, payments and firms.
seed:
	$(PSQL) < scripts/seed.sql

# Deletes all firms, payments and idempotency keys, then seeds the PDF state.
reset:
	cat scripts/reset.sql scripts/seed.sql | $(PSQL)

# Sends the sample request from the task to the running system (make up) and
# prints the balances. After make reset they match the table on page 4.
sample:
	examples/sample.sh
