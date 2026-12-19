"""Shared fixtures: a test database engine and a clean, seeded database per test."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, make_url, text

from app.config import Settings
from app.db import make_engine
from app.tables import metadata

DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://app:app@localhost:55432/payments_test"
SEED_FILE = Path(__file__).resolve().parent.parent / "scripts" / "seed.sql"


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    url = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    # The clean_db fixture drops the whole schema: never point it at a real database.
    if not (make_url(url).database or "").endswith("_test"):
        pytest.exit(f"TEST_DATABASE_URL must name a *_test database, got {url!r}")
    eng = make_engine(Settings(database_url=url))
    try:
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        pytest.exit(f"Test database is unreachable ({exc}). Run `make db-up` first.")
    yield eng
    eng.dispose()


@pytest.fixture
def clean_db(engine: Engine) -> Engine:
    """Recreate the schema from app.tables.metadata and load scripts/seed.sql (if present)."""
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        metadata.create_all(conn)
        if SEED_FILE.exists():
            conn.exec_driver_sql(SEED_FILE.read_text())
    return engine
