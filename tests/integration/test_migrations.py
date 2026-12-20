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
            conn.execute(text("INSERT INTO idempotency_keys (payer_firm_id, key, request_hash) VALUES (1, 'k', decode(repeat('00', 32), 'hex'))"))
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


def test_0003_keeps_firms_and_payments_and_drops_old_keys(empty_db: URL):
    """0003: keys become (payer_firm_id, key); old keys are deleted, money data is kept."""
    dbutil.upgrade(empty_db, "0002")
    engine = create_engine(empty_db, poolclass=pool.NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO firms (id, name, balance_cents, uuid) VALUES "
                "(1, 'A', 70, '00000000-0000-4000-8000-000000000001'), "
                "(2, 'B', 30, '00000000-0000-4000-8000-000000000002')"
            ))
            conn.execute(text("INSERT INTO payments (payer_firm_id, payee_firm_id, amount_cents, description) VALUES (1, 2, 30, 'x')"))
            conn.execute(text("INSERT INTO idempotency_keys (key, request_hash) VALUES ('k', decode(repeat('00', 32), 'hex'))"))

        dbutil.upgrade(empty_db, "0003")

        with engine.connect() as conn:
            assert conn.execute(text("SELECT id, balance_cents FROM firms ORDER BY id")).all() == [(1, 70), (2, 30)]
            assert conn.execute(text("SELECT payer_firm_id, payee_firm_id, amount_cents FROM payments")).all() == [(1, 2, 30)]
            assert conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one() == 0
            pk = inspect(conn).get_pk_constraint("idempotency_keys")["constrained_columns"]
        assert pk == ["payer_firm_id", "key"]

        dbutil.downgrade(empty_db, "0002")
        with engine.connect() as conn:
            assert inspect(conn).get_pk_constraint("idempotency_keys")["constrained_columns"] == ["key"]
            checks = [c["name"] for c in inspect(conn).get_check_constraints("payments")]
            assert conn.execute(text("SELECT count(*) FROM payments")).scalar_one() == 1
        assert checks == ["payments_amount_cents_check"]
    finally:
        engine.dispose()


def test_0003_fails_on_a_stored_payment_to_self(empty_db: URL):
    """The CHECK is validated on existing rows: a bad row stops the migration instead of slipping in."""
    dbutil.upgrade(empty_db, "0002")
    engine = create_engine(empty_db, poolclass=pool.NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO firms (id, name, balance_cents, uuid) VALUES (1, 'A', 0, '00000000-0000-4000-8000-000000000001')"))
            conn.execute(text("INSERT INTO payments (payer_firm_id, payee_firm_id, amount_cents, description) VALUES (1, 1, 5, 'x')"))
        with pytest.raises(Exception, match="payments_payer_payee_check"):
            dbutil.upgrade(empty_db, "0003")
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
