"""T15: a failed COMMIT has an unknown outcome (500, never retried); a database that is
unreachable or drops the connection before COMMIT gives 503 (TC-122, TC-128)."""

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, event, text

from app import service
from app.config import Settings
from app.main import create_app
from tests.invariants import assert_batch_applied, assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
BODY = {"payer_firm_uuid": P, "payments": [{"amount": "100", "payee_firm_uuid": L, "description": "x"}]}


def snapshot(engine: Engine):
    with engine.connect() as conn:
        return take_snapshot(conn)


@pytest.fixture
def attempts(clean_db: Engine):
    """The service's locking SELECTs: one per transaction attempt."""
    sent = []

    def listener(conn, cursor, statement, *args):
        if "ORDER BY firms.id FOR UPDATE" in statement:
            sent.append(statement)

    event.listen(clean_db, "before_cursor_execute", listener)
    yield sent
    event.remove(clean_db, "before_cursor_execute", listener)


def assert_error(resp, status: int, code: str) -> None:
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    assert "retry-after" not in resp.headers
    assert "Traceback" not in resp.text


def terminate_backend(engine: Engine, pid: int) -> None:
    with engine.connect() as other:
        other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})


# --- COMMIT fails: outcome unknown, 500, no retry ---------------------------------


def test_connection_error_on_commit_is_commit_outcome_unknown(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    """TC-128: the driver reports a broken connection while committing."""

    def broken_commit(dbapi_connection):
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(clean_db.dialect, "do_commit", broken_commit)
    assert_error(client.post("/bulk_payments", json=BODY), 500, "commit_outcome_unknown")
    assert len(attempts) == 1  # not retried


def test_server_terminated_during_commit(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    """TC-128 with a real broken connection: the backend is killed right before COMMIT."""
    before = snapshot(clean_db)
    original = clean_db.dialect.do_commit

    def commit_on_dead_connection(dbapi_connection):
        terminate_backend(clean_db, dbapi_connection.info.backend_pid)
        original(dbapi_connection)  # raises: the server is gone

    monkeypatch.setattr(clean_db.dialect, "do_commit", commit_on_dead_connection)
    assert_error(client.post("/bulk_payments", json=BODY), 500, "commit_outcome_unknown")
    monkeypatch.undo()
    assert len(attempts) == 1
    # Here it was in fact not applied (the server rolled back) ...
    assert_unchanged(before, snapshot(clean_db))
    # ... and the pool recovers: the next request goes through.
    assert client.post("/bulk_payments", json=BODY).status_code == 201


def test_commit_applied_but_acknowledgement_lost(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    """The other side of "unknown": COMMIT went through, then the connection broke.

    The batch is applied in full, exactly once; the client is told to check, not to retry.
    """
    before = snapshot(clean_db)
    original = clean_db.dialect.do_commit

    def commit_then_fail(dbapi_connection):
        original(dbapi_connection)
        raise psycopg.OperationalError("connection lost after COMMIT")

    monkeypatch.setattr(clean_db.dialect, "do_commit", commit_then_fail)
    assert_error(client.post("/bulk_payments", json=BODY), 500, "commit_outcome_unknown")
    assert len(attempts) == 1
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)


def test_any_error_during_commit_is_outcome_unknown(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    def failing_commit(dbapi_connection):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(clean_db.dialect, "do_commit", failing_commit)
    assert_error(client.post("/bulk_payments", json=BODY), 500, "commit_outcome_unknown")
    assert len(attempts) == 1


# --- Before COMMIT: known not committed, 503 --------------------------------------------


def test_connection_lost_before_commit_is_503(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    """A.3 / D-10a: the server drops the connection in the middle of the transaction."""
    before = snapshot(clean_db)

    def kill_own_backend(step: str, conn: Connection) -> None:
        if step == "debit_payer":  # after the INSERT, before COMMIT
            conn.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    monkeypatch.setattr(service, "fault_hook", kill_own_backend)
    assert_error(client.post("/bulk_payments", json=BODY), 503, "service_unavailable")
    monkeypatch.undo()
    assert len(attempts) == 1
    assert_unchanged(before, snapshot(clean_db))
    assert client.post("/bulk_payments", json=BODY).status_code == 201


def test_database_unreachable_is_503_and_the_app_keeps_serving():
    """TC-122: nothing listens on the database port."""
    app = create_app(Settings(database_url="postgresql+psycopg://app:app@127.0.0.1:1/payments"))
    client = TestClient(app, raise_server_exceptions=False)
    for _ in range(2):  # the process is not affected by the failure
        assert_error(client.post("/bulk_payments", json=BODY), 503, "service_unavailable")
    # Requests rejected before the database stage still get their own answers.
    assert client.post("/bulk_payments", content=b"{").status_code == 415


# --- With an Idempotency-Key: the client can resend (I-06) ----------------------------------


def key_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one()


def post_with_key(client: TestClient):
    return client.post("/bulk_payments", json=BODY, headers={"Idempotency-Key": "K"})


def test_commit_applied_answer_lost_then_resend_is_a_replay(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    """AT-10: COMMIT went through, the answer was lost; the resend with the same key replays it."""
    before = snapshot(clean_db)
    original = clean_db.dialect.do_commit

    def commit_then_fail(dbapi_connection):
        original(dbapi_connection)
        raise psycopg.OperationalError("connection lost after COMMIT")

    monkeypatch.setattr(clean_db.dialect, "do_commit", commit_then_fail)
    assert_error(post_with_key(client), 500, "commit_outcome_unknown")
    monkeypatch.undo()
    assert len(attempts) == 1  # the service does not retry by itself

    resp = post_with_key(client)
    assert resp.status_code == 201
    assert resp.headers["idempotent-replayed"] == "true"
    assert len(attempts) == 1  # the replay locks no firms
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)  # exactly once
    assert key_count(clean_db) == 1


def test_commit_not_applied_then_resend_applies(
    client: TestClient, clean_db: Engine, monkeypatch: pytest.MonkeyPatch, attempts
):
    """AT-11: the backend died before COMMIT; the resend with the same key applies the batch."""
    before = snapshot(clean_db)
    original = clean_db.dialect.do_commit

    def commit_on_dead_connection(dbapi_connection):
        terminate_backend(clean_db, dbapi_connection.info.backend_pid)
        original(dbapi_connection)

    monkeypatch.setattr(clean_db.dialect, "do_commit", commit_on_dead_connection)
    assert_error(post_with_key(client), 500, "commit_outcome_unknown")
    monkeypatch.undo()
    assert_unchanged(before, snapshot(clean_db))
    assert key_count(clean_db) == 0

    resp = post_with_key(client)
    assert resp.status_code == 201
    assert "idempotent-replayed" not in resp.headers
    assert_batch_applied(before, snapshot(clean_db), payer_firm_id=1, n_payments=1)
    assert key_count(clean_db) == 1
