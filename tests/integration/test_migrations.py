"""The migration is reversible and produces exactly app.tables.metadata."""

from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import URL, create_engine, inspect, pool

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


def test_upgrade_downgrade_upgrade(empty_db: URL):
    dbutil.upgrade(empty_db)
    assert table_names(empty_db) == {"alembic_version", "firms", "payments"}
    dbutil.downgrade(empty_db)
    assert table_names(empty_db) == {"alembic_version"}
    dbutil.upgrade(empty_db)
    assert table_names(empty_db) == {"alembic_version", "firms", "payments"}


def test_migration_matches_metadata(empty_db: URL):
    dbutil.upgrade(empty_db)
    engine = create_engine(empty_db, poolclass=pool.NullPool)
    try:
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), metadata)
    finally:
        engine.dispose()
    assert diff == []
