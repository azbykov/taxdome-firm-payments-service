"""The migrations are reversible and produce exactly app.tables.metadata."""

from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import URL, create_engine, inspect, pool, text

from app.tables import metadata
from tests import dbutil


@pytest.fixture
def empty_db() -> Iterator[URL]:
    """A separate disposable database, so downgrades never touch the shared one."""
    url = dbutil.create_disposable_db()
    try:
        yield url
    finally:
        dbutil.drop_disposable_db(url)


def table_names(url: URL) -> set[str]:
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


ALL_TABLES = {"alembic_version", "firms", "payments", "idempotency_keys"}


def test_upgrade_downgrade_upgrade(empty_db: URL):
    dbutil.upgrade(empty_db)
    assert table_names(empty_db) == ALL_TABLES
    dbutil.downgrade(empty_db)
    assert table_names(empty_db) == {"alembic_version"}
    dbutil.upgrade(empty_db)
    assert table_names(empty_db) == ALL_TABLES


def test_0002_downgrade_drops_only_idempotency_keys(empty_db: URL):
    """I-03: 0002 can be rolled back alone; firms and payments keep their data."""
    dbutil.upgrade(empty_db)
    engine = create_engine(empty_db, poolclass=pool.NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO firms (name, balance_cents, uuid) VALUES ('A', 10, '00000000-0000-4000-8000-000000000001')"))
            conn.execute(text("INSERT INTO idempotency_keys (key, request_hash) VALUES ('k', decode(repeat('00', 32), 'hex'))"))
        dbutil.downgrade(empty_db, "0001")
        assert table_names(empty_db) == {"alembic_version", "firms", "payments"}
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM firms")).scalar_one() == 1
        dbutil.upgrade(empty_db)
        assert table_names(empty_db) == ALL_TABLES
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one() == 0
    finally:
        engine.dispose()


def test_migration_matches_metadata(empty_db: URL):
    dbutil.upgrade(empty_db)
    engine = create_engine(empty_db, poolclass=pool.NullPool)
    try:
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), metadata)
    finally:
        engine.dispose()
    assert diff == []
