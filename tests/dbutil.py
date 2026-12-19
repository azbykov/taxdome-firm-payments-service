"""Disposable PostgreSQL databases for tests, with the schema built by Alembic."""

import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, create_engine, make_url, text

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://app:app@localhost:55432/payments_test"


def server_url() -> URL:
    """URL of the maintenance database (payments_test) on the test server."""
    url = make_url(os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL))
    if not (url.database or "").endswith("_test"):
        pytest.exit(f"TEST_DATABASE_URL must name a *_test database, got {url.database!r}")
    return url


def create_disposable_db() -> URL:
    """Create an empty database named <maintenance db>_<random> and return its URL."""
    base = server_url()
    name = f"{base.database}_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception as exc:
        pytest.exit(f"Test database server is unreachable ({exc}). Run `make db-up` first.")
    finally:
        admin.dispose()
    return base.set(database=name)


def drop_disposable_db(url: URL) -> None:
    base = server_url()
    # Only ever drop a database this module created next to the maintenance db.
    assert url.database and url.database.startswith(f"{base.database}_")
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
    finally:
        admin.dispose()


def alembic_config(url: URL) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False))
    return cfg


def upgrade(url: URL, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


def downgrade(url: URL, revision: str = "base") -> None:
    command.downgrade(alembic_config(url), revision)
