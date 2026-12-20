"""T06: domain exceptions -> HTTP status and {"error": {...}} body (architecture §6)."""

import logging

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from app import errors
from app.main import create_app


def client_raising(exc: Exception) -> TestClient:
    app = create_app()

    @app.get("/boom")
    def boom():
        raise exc

    return TestClient(app, raise_server_exceptions=False)


def test_insufficient_funds_is_422():
    resp = client_raising(errors.InsufficientFunds()).get("/boom")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "insufficient_funds"


# Exactly the table in docs/architecture.md §6.
EXPECTED = [
    (errors.UnsupportedMediaType, 415, "unsupported_media_type"),
    (errors.PayloadTooLarge, 413, "payload_too_large"),
    (errors.InvalidJson, 400, "invalid_json"),
    (errors.InvalidIdempotencyKey, 400, "invalid_idempotency_key"),
    (errors.ValidationFailed, 422, "validation_error"),
    (errors.SelfPayment, 422, "self_payment"),
    (errors.AmountOutOfRange, 422, "amount_out_of_range"),
    (errors.UnknownFirm, 422, "unknown_firm"),
    (errors.InsufficientFunds, 422, "insufficient_funds"),
    (errors.IdempotencyKeyReused, 409, "idempotency_key_reused"),
    (errors.LockTimeout, 503, "service_unavailable"),
    (errors.DeadlockRetriesExhausted, 503, "service_unavailable"),
    (errors.CommitOutcomeUnknown, 500, "commit_outcome_unknown"),
    (errors.DatabaseUnavailable, 503, "service_unavailable"),
    (errors.StatementTimeout, 503, "service_unavailable"),
    (errors.DomainError, 500, "internal_error"),
]


@pytest.mark.parametrize(("exc_class", "status", "code"), EXPECTED, ids=[e[0].__name__ for e in EXPECTED])
def test_each_error_maps_to_status_and_code(exc_class, status, code):
    resp = client_raising(exc_class()).get("/boom")
    assert resp.status_code == status
    assert resp.headers["content-type"] == "application/json"
    body = resp.json()
    assert body.keys() == {"error"}
    assert body["error"].keys() == {"code", "message"}
    assert body["error"]["code"] == code
    assert body["error"]["message"]
    assert "retry-after" not in resp.headers  # Q-API-6


def test_unhandled_exception_is_500_without_traceback(caplog):
    with caplog.at_level(logging.ERROR):
        resp = client_raising(RuntimeError("secret detail at /app/service.py")).get("/boom")
    assert resp.status_code == 500
    assert resp.json() == {"error": {"code": "internal_error", "message": "Internal error."}}
    assert "secret detail" not in resp.text
    assert "Traceback" not in resp.text
    assert "retry-after" not in resp.headers
    # The traceback is logged instead.
    assert any(r.exc_info and "secret detail" in str(r.exc_info[1]) for r in caplog.records)


@pytest.mark.parametrize("exc_class", [errors.CommitOutcomeUnknown, errors.LockTimeout])
def test_5xx_domain_error_has_no_traceback(exc_class):
    resp = client_raising(exc_class()).get("/boom")
    assert "Traceback" not in resp.text
    assert ".py" not in resp.text


def test_insufficient_funds_does_not_reveal_balances():
    """TC-024: no balance, shortfall or traceback in the body."""
    resp = client_raising(errors.InsufficientFunds()).get("/boom")
    error = resp.json()["error"]
    assert error.keys() == {"code", "message"}
    assert not any(ch.isdigit() for ch in error["message"])


def test_domain_error_with_details():
    exc = errors.ValidationFailed(details=[{"field": "payments[0].amount", "code": "amount_format"}])
    resp = client_raising(exc).get("/boom")
    assert resp.status_code == 422
    assert resp.json()["error"]["details"] == [{"field": "payments[0].amount", "code": "amount_format"}]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    amount: str


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    payments: list[Item]


def test_pydantic_validation_error_is_422_with_field_paths():
    """TC-085: details name the field, e.g. payments[1].amount."""
    app = create_app()

    @app.post("/validate")
    async def validate(request: Request):
        Batch.model_validate(await request.json())  # raises pydantic.ValidationError

    resp = TestClient(app).post("/validate", json={"payments": [{"amount": "1"}, {"amount": 5}]})
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"] == [{"field": "payments[1].amount", "code": "string_type"}]
    assert "retry-after" not in resp.headers


def test_fastapi_request_validation_error_uses_same_format():
    app = create_app()

    @app.post("/typed")
    def typed(batch: Batch):
        return {}

    resp = TestClient(app).post("/typed", json={"payments": [{"amount": "1", "extra": 1}]})
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"] == [{"field": "payments[0].extra", "code": "extra_forbidden"}]


@pytest.mark.parametrize(
    ("loc", "path"),
    [
        (("payments", 1, "amount"), "payments[1].amount"),
        (("payer_firm_uuid",), "payer_firm_uuid"),
        (("payments", 0), "payments[0]"),
        ((), ""),
    ],
)
def test_field_path(loc, path):
    assert errors.field_path(loc) == path
