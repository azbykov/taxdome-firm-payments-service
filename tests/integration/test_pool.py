"""Pool exhausted: a request that cannot get a connection within pool_timeout gets 503."""

import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, Engine, text

from app.config import Settings
from app.db import make_engine
from app.main import create_app
from tests.invariants import assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
BODY = {"payer_firm_uuid": P, "payments": [{"amount": "100", "payee_firm_uuid": L, "description": "x"}]}


@pytest.fixture
def one_connection_engine(db_url: URL, clean_db: Engine) -> Iterator[Engine]:
    """A pool with exactly one connection and no overflow; default timeout."""
    eng = make_engine(
        Settings(database_url=db_url.render_as_string(hide_password=False), db_pool_size=1, db_max_overflow=0)
    )
    yield eng
    eng.dispose()


def test_exhausted_pool_is_503(one_connection_engine: Engine, clean_db: Engine):
    client = TestClient(create_app(engine=one_connection_engine), raise_server_exceptions=False)
    with clean_db.connect() as conn:
        before = take_snapshot(conn)

    with one_connection_engine.connect() as held:  # takes the pool's only connection
        held.execute(text("SELECT 1"))
        started = time.monotonic()
        resp = client.post("/bulk_payments", json=BODY)
        elapsed = time.monotonic() - started

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert elapsed < 5  # the default wait is short
    with clean_db.connect() as conn:
        assert_unchanged(before, take_snapshot(conn))
    # The connection is back in the pool: the next request goes through.
    assert client.post("/bulk_payments", json=BODY).status_code == 201


def test_wait_follows_db_pool_timeout_ms(db_url: URL, clean_db: Engine, caplog):
    import json
    import logging

    eng = make_engine(
        Settings(
            database_url=db_url.render_as_string(hide_password=False),
            db_pool_size=1,
            db_max_overflow=0,
            db_pool_timeout_ms=300,
        )
    )
    attempts = []
    from sqlalchemy import event

    event.listen(
        eng, "before_cursor_execute",
        lambda c, cur, stmt, *a: attempts.append(stmt) if "FOR UPDATE" in stmt else None,
    )
    client = TestClient(create_app(engine=eng), raise_server_exceptions=False)
    caplog.set_level(logging.INFO, logger="app.requests")
    try:
        with eng.connect():
            started = time.monotonic()
            resp = client.post("/bulk_payments", json=BODY)
            elapsed = time.monotonic() - started
    finally:
        eng.dispose()

    assert resp.status_code == 503
    assert "retry-after" not in resp.headers
    assert 0.3 <= elapsed < 1.5
    assert attempts == []  # nothing reached the database, nothing retried
    (line,) = [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.requests"]
    assert (line["status"], line["code"], line["attempts"]) == (503, "service_unavailable", 1)


def test_default_pool_timeout_is_2_seconds(engine: Engine):
    assert engine.pool.timeout() == 2.0
