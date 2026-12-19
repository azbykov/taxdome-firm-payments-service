"""Shared fixtures.

The session gets its own disposable database (created here, dropped at the end),
migrated with Alembic. Per-test cleanup touches only that database.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import URL, Engine, text

from app.config import Settings
from app.db import make_engine
from tests import dbutil

SEED_FILE = Path(__file__).resolve().parent.parent / "scripts" / "seed.sql"


@pytest.fixture(scope="session")
def db_url() -> Iterator[URL]:
    url = dbutil.create_disposable_db()
    try:
        dbutil.upgrade(url)
        yield url
    finally:
        dbutil.drop_disposable_db(url)


@pytest.fixture(scope="session")
def engine(db_url: URL) -> Iterator[Engine]:
    eng = make_engine(Settings(database_url=db_url.render_as_string(hide_password=False)))
    yield eng
    eng.dispose()


@pytest.fixture
def clean_db(engine: Engine) -> Engine:
    """Empty every application table and load scripts/seed.sql (if present)."""
    with engine.begin() as conn:
        tables = conn.execute(
            text(
                "SELECT string_agg(format('%I', tablename), ', ') FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        ).scalar_one()
        if tables:
            conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        if SEED_FILE.exists():
            conn.exec_driver_sql(SEED_FILE.read_text())
    return engine


@pytest.fixture
def client(clean_db: Engine):
    """HTTP client for an app bound to the clean, seeded test database."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    return TestClient(create_app(engine=clean_db), raise_server_exceptions=False)
