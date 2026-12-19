"""T13: lock_timeout (2 s) and statement_timeout (5 s) give 503 without a retry (TC-148, TC-129)."""

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, event, text

from app import service
from tests.invariants import assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
BODY = {"payer_firm_uuid": P, "payments": [{"amount": "100", "payee_firm_uuid": L, "description": "x"}]}


@pytest.fixture
def attempts(clean_db: Engine):
    """Counts SELECT ... FOR UPDATE statements sent: one per transaction attempt."""
    sent = []

    def listener(conn, cursor, statement, *args):
        if "ORDER BY firms.id FOR UPDATE" in statement:  # the service's locking SELECT only
            sent.append(statement)

    event.listen(clean_db, "before_cursor_execute", listener)
    yield sent
    event.remove(clean_db, "before_cursor_execute", listener)


def assert_503(resp) -> None:
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert "retry-after" not in resp.headers


def test_lock_held_longer_than_lock_timeout_is_503(client: TestClient, clean_db: Engine, attempts):
    """TC-148: another transaction holds FOR UPDATE on the payer's row."""
    with clean_db.connect() as conn:
        before = take_snapshot(conn)

    with clean_db.connect() as holder:
        holder.execute(text("SELECT 1 FROM firms WHERE id = 1 FOR UPDATE"))  # its transaction stays open
        started = time.monotonic()
        resp = client.post("/bulk_payments", json=BODY)
        elapsed = time.monotonic() - started
        holder.rollback()  # releases the lock

    assert_503(resp)
    assert 1.8 <= elapsed < 4.0  # about lock_timeout, not until the lock is released
    assert len(attempts) == 1  # not retried
    with clean_db.connect() as conn:
        assert_unchanged(before, take_snapshot(conn))

    # Once the lock is gone the same request goes through.
    assert client.post("/bulk_payments", json=BODY).status_code == 201


def test_lock_on_a_payee_row_times_out_too(client: TestClient, clean_db: Engine):
    with clean_db.connect() as holder:
        holder.execute(text("SELECT 1 FROM firms WHERE id = 2 FOR UPDATE"))
        resp = client.post("/bulk_payments", json=BODY)
        holder.rollback()
    assert_503(resp)


def test_lock_released_within_lock_timeout_waits_and_succeeds(client: TestClient, clean_db: Engine):
    """A short wait is not an error: the request proceeds once the lock is released."""
    import threading

    with clean_db.connect() as holder:
        holder.execute(text("SELECT 1 FROM firms WHERE id = 1 FOR UPDATE"))
        release = threading.Timer(0.5, holder.rollback)
        release.start()
        resp = client.post("/bulk_payments", json=BODY)
        release.join()
    assert resp.status_code == 201


def test_statement_longer_than_statement_timeout_is_503(
    client: TestClient, clean_db: Engine, attempts, monkeypatch: pytest.MonkeyPatch
):
    """TC-129: a statement inside the transaction runs longer than 5 s."""

    def slow(step: str, conn: Connection) -> None:
        if step == "debit_payer":
            conn.execute(text("SELECT pg_sleep(6)"))

    monkeypatch.setattr(service, "fault_hook", slow)
    with clean_db.connect() as conn:
        before = take_snapshot(conn)

    started = time.monotonic()
    resp = client.post("/bulk_payments", json=BODY)
    elapsed = time.monotonic() - started

    assert_503(resp)
    assert 4.8 <= elapsed < 6.0  # cancelled at statement_timeout, not after the full sleep
    assert len(attempts) == 1
    with clean_db.connect() as conn:
        assert_unchanged(before, take_snapshot(conn))  # the INSERT before it is rolled back
