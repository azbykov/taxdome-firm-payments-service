"""T17: one JSON log line per request with status, code, payer, payments, total,
transaction time and attempts; never the body or descriptions.
I-09: the idempotency outcome, never the key itself."""

import json
import logging

import psycopg.errors
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection
from sqlalchemy.exc import OperationalError

from app import service
from app.main import create_app
from app.request_log import logger as request_logger

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"
SECRET = "secret note 7f3a"
BODY = {
    "payer_firm_uuid": P,
    "payments": [
        {"amount": "100", "payee_firm_uuid": L, "description": SECRET},
        {"amount": "0.5", "payee_firm_uuid": N, "description": SECRET},
    ],
}
FIELDS = {
    "method", "path", "status", "code", "payer_firm_uuid", "payments",
    "total_cents", "attempts", "transaction_ms", "duration_ms", "idempotency",
}


@pytest.fixture
def lines(caplog):
    """The request log lines written during the test, parsed."""
    caplog.set_level(logging.INFO, logger="app.requests")

    def read() -> list[dict]:
        raw = [r.getMessage() for r in caplog.records if r.name == "app.requests"]
        assert all("\n" not in m for m in raw)  # one line each
        return [json.loads(m) for m in raw]

    return read


def deadlocks(monkeypatch, times: int | None) -> None:
    calls = []

    def hook(step: str, conn: Connection) -> None:
        if step == "insert_payments":
            calls.append(step)
            if times is None or len(calls) <= times:
                raise OperationalError("x", {}, psycopg.errors.DeadlockDetected("deadlock"))

    monkeypatch.setattr(service, "fault_hook", hook)
    monkeypatch.setattr(service, "sleep", lambda s: None)


def test_attempts_after_deadlock_retries(client: TestClient, monkeypatch: pytest.MonkeyPatch, lines):
    """TC-151 in the log: attempts = 4."""
    deadlocks(monkeypatch, 3)
    assert client.post("/bulk_payments", json=BODY).status_code == 201
    (line,) = lines()
    assert line["attempts"] == 4


def test_success_line(client: TestClient, lines):
    assert client.post("/bulk_payments", json=BODY).status_code == 201
    (line,) = lines()
    assert line.keys() == FIELDS
    assert line | {"transaction_ms": None, "duration_ms": None} == {
        "method": "POST",
        "path": "/bulk_payments",
        "status": 201,
        "code": None,
        "payer_firm_uuid": P,
        "payments": 2,
        "total_cents": 10_050,
        "attempts": 1,
        "transaction_ms": None,
        "duration_ms": None,
        "idempotency": "none",
    }
    assert 0 < line["transaction_ms"] <= line["duration_ms"]


def test_uuid_is_logged_normalised(client: TestClient, lines):
    client.post("/bulk_payments", json={**BODY, "payer_firm_uuid": P.upper()})
    assert lines()[0]["payer_firm_uuid"] == P


def test_rejected_in_transaction(client: TestClient, lines):
    body = {"payer_firm_uuid": L, "payments": [{"amount": "500.01", "payee_firm_uuid": N, "description": SECRET}]}
    assert client.post("/bulk_payments", json=body).status_code == 422
    (line,) = lines()
    assert (line["status"], line["code"], line["payer_firm_uuid"], line["payments"], line["total_cents"]) == (
        422, "insufficient_funds", L, 1, 50_001
    )
    assert line["attempts"] == 1


def test_rejected_before_the_database(client: TestClient, lines):
    body = {**BODY, "payments": [{**BODY["payments"][0], "payee_firm_uuid": P}]}
    assert client.post("/bulk_payments", json=body).status_code == 422
    (line,) = lines()
    assert (line["code"], line["payer_firm_uuid"], line["payments"], line["attempts"]) == (
        "self_payment", P, 1, None
    )


@pytest.mark.parametrize(
    ("kwargs", "status", "code"),
    [
        ({"content": json.dumps(BODY)}, 415, "unsupported_media_type"),
        ({"content": b"{", "headers": {"content-type": "application/json"}}, 400, "invalid_json"),
        ({"json": {**BODY, "extra": SECRET}}, 422, "validation_error"),
    ],
)
def test_rejected_body(client: TestClient, lines, kwargs, status, code):
    assert client.post("/bulk_payments", **kwargs).status_code == status
    (line,) = lines()
    assert (line["status"], line["code"], line["payer_firm_uuid"], line["payments"]) == (status, code, None, None)


def test_deadlock_retries_exhausted(client: TestClient, monkeypatch: pytest.MonkeyPatch, lines):
    """TC-152 in the log: 503 after 4 attempts."""
    deadlocks(monkeypatch, None)
    assert client.post("/bulk_payments", json=BODY).status_code == 503
    (line,) = lines()
    assert (line["status"], line["code"], line["attempts"]) == (503, "service_unavailable", 4)


def test_unhandled_error(client: TestClient, monkeypatch: pytest.MonkeyPatch, lines):
    def boom(step: str, conn: Connection) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(service, "fault_hook", boom)
    assert client.post("/bulk_payments", json=BODY).status_code == 500
    (line,) = lines()
    assert (line["status"], line["code"], line["attempts"]) == (500, "internal_error", 1)


def test_commit_outcome_unknown(client: TestClient, clean_db, monkeypatch: pytest.MonkeyPatch, lines):
    def broken_commit(dbapi_connection):
        raise psycopg.OperationalError("connection lost")

    monkeypatch.setattr(clean_db.dialect, "do_commit", broken_commit)
    assert client.post("/bulk_payments", json=BODY).status_code == 500
    (line,) = lines()
    assert (line["status"], line["code"], line["attempts"]) == (500, "commit_outcome_unknown", 1)


def test_body_and_descriptions_are_never_logged(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog):
    caplog.set_level(logging.DEBUG)  # every logger, every level
    client.post("/bulk_payments", json=BODY)
    client.post("/bulk_payments", json={**BODY, "extra": SECRET})
    monkeypatch.setattr(service, "fault_hook", lambda step, conn: (_ for _ in ()).throw(RuntimeError("x")))
    client.post("/bulk_payments", json=BODY)
    assert SECRET not in caplog.text
    assert "description" not in caplog.text


def test_one_line_per_request(client: TestClient, lines):
    for _ in range(3):
        client.post("/bulk_payments", json=BODY)
    client.get("/missing")
    assert [line["status"] for line in lines()] == [201, 201, 201, 404]


def test_handler_is_added_once():
    create_app()
    create_app()
    assert len(request_logger.handlers) == 1


def test_database_errors_do_not_carry_parameters(clean_db):
    """Errors are logged with tracebacks; SQLAlchemy must not append bound values to them.

    (The server's own message may quote a value it could not parse; this query fails
    for an unrelated reason, so only SQLAlchemy's "[parameters: ...]" could carry it.)
    """
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError) as exc, clean_db.connect() as conn:
        conn.execute(text("SELECT CAST(:p AS text), 1 / 0"), {"p": SECRET})
    assert SECRET not in str(exc.value)


# --- Idempotency-Key (I-09) ---------------------------------------------------------------

KEY = "key-7f3a-do-not-log"


def post_keyed(client: TestClient, body: dict = BODY, key: str = KEY):
    return client.post("/bulk_payments", json=body, headers={"Idempotency-Key": key})


def test_idempotency_new_then_replayed(client: TestClient, lines):
    assert post_keyed(client).status_code == 201
    assert post_keyed(client).status_code == 201
    first, second = lines()
    assert (first["status"], first["code"], first["idempotency"], first["attempts"]) == (201, None, "new", 1)
    assert (second["status"], second["code"], second["idempotency"], second["attempts"]) == (201, None, "replayed", 1)


def test_idempotency_conflict(client: TestClient, lines):
    post_keyed(client)
    other = {**BODY, "payments": BODY["payments"][:1]}
    assert post_keyed(client, other).status_code == 409
    line = lines()[-1]
    assert (line["status"], line["code"], line["idempotency"]) == (409, "idempotency_key_reused", "conflict")


def test_idempotency_new_on_a_rejected_request(client: TestClient, lines):
    """A key that was not committed before: processed as new; the code says how it ended."""
    body = {"payer_firm_uuid": L, "payments": [{"amount": "500.01", "payee_firm_uuid": N, "description": "x"}]}
    assert post_keyed(client, body).status_code == 422
    (line,) = lines()
    assert (line["code"], line["idempotency"]) == ("insufficient_funds", "new")


def test_idempotency_on_an_invalid_body(client: TestClient, lines):
    assert post_keyed(client, {**BODY, "extra": 1}).status_code == 422
    assert client.post("/bulk_payments", json={**BODY, "extra": 1}).status_code == 422
    with_key, without_key = lines()
    assert (with_key["code"], with_key["idempotency"]) == ("validation_error", "new")
    assert (without_key["code"], without_key["idempotency"]) == ("validation_error", "none")


def test_idempotency_is_null_before_the_body_is_parsed(client: TestClient, lines):
    assert post_keyed(client, key="a b").status_code == 400
    assert client.post("/bulk_payments", content=b"{}", headers={"Idempotency-Key": KEY}).status_code == 415
    invalid_key, wrong_type = lines()
    assert (invalid_key["code"], invalid_key["idempotency"]) == ("invalid_idempotency_key", None)
    assert (wrong_type["code"], wrong_type["idempotency"]) == ("unsupported_media_type", None)


def test_the_key_itself_is_never_logged(client: TestClient, caplog):
    caplog.set_level(logging.DEBUG)  # every logger, every level
    post_keyed(client)
    post_keyed(client)
    post_keyed(client, {**BODY, "payments": BODY["payments"][:1]})
    assert KEY not in caplog.text
