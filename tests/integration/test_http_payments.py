"""T11: POST /bulk_payments end to end over HTTP on a real PostgreSQL."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.invariants import Snapshot, assert_batch_applied, assert_unchanged, take_snapshot

P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"
N = "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25"
UNKNOWN = "00000000-0000-4000-8000-000000000000"

PDF_SAMPLE = {
    "payer_firm_uuid": P,
    "payments": [
        {"amount": "6250", "payee_firm_uuid": N, "description": "Overflow returns, August 2026"},
        {"amount": "5800.5", "payee_firm_uuid": N, "description": "Amended returns, August 2026"},
        {"amount": "1200.75", "payee_firm_uuid": L, "description": "Bookkeeping cleanup, 3 clients"},
    ],
}


def request(payer: str, *payments: tuple[str, str]) -> dict:
    return {
        "payer_firm_uuid": payer,
        "payments": [{"payee_firm_uuid": u, "amount": a, "description": "d"} for u, a in payments],
    }


def snapshot(engine: Engine) -> Snapshot:
    with engine.connect() as conn:
        return take_snapshot(conn)


def assert_rejected(client: TestClient, engine: Engine, body: dict, code: str) -> None:
    before = snapshot(engine)
    resp = client.post("/bulk_payments", json=body)
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == code
    assert "retry-after" not in resp.headers
    assert_unchanged(before, snapshot(engine))  # INV-3


def test_pdf_sample_returns_201_with_empty_body(client: TestClient):
    """TC-010."""
    resp = client.post("/bulk_payments", json=PDF_SAMPLE)
    assert resp.status_code == 201
    assert resp.content == b""


def test_pdf_sample_balances(client: TestClient, clean_db: Engine):
    """TC-001 over HTTP."""
    before = snapshot(clean_db)
    assert client.post("/bulk_payments", json=PDF_SAMPLE).status_code == 201
    after = snapshot(clean_db)
    assert after.balances == {1: 3_674_875, 2: 170_075, 3: 1_405_050}
    assert_batch_applied(before, after, payer_firm_id=1, n_payments=3)


def test_format_sample(client: TestClient, clean_db: Engine):
    """TC-002."""
    assert client.post("/bulk_payments", json=request(P, (L, "1200.75"), (N, "300"))).status_code == 201
    assert snapshot(clean_db).balances == {1: 4_849_925, 2: 170_075, 3: 230_000}


def test_insufficient_funds(client: TestClient, clean_db: Engine):
    """TC-020, TC-024."""
    assert_rejected(client, clean_db, request(L, (N, "500.01")), "insufficient_funds")
    error = client.post("/bulk_payments", json=request(L, (N, "500.01"))).json()["error"]
    assert error.keys() == {"code", "message"}


def test_unknown_payer(client: TestClient, clean_db: Engine):
    """TC-100."""
    assert_rejected(client, clean_db, request(UNKNOWN, (L, "1")), "unknown_firm")


def test_unknown_payee(client: TestClient, clean_db: Engine):
    """TC-101."""
    assert_rejected(client, clean_db, request(P, (L, "1"), (UNKNOWN, "1")), "unknown_firm")


def test_self_payment(client: TestClient, clean_db: Engine):
    """TC-104, TC-105."""
    assert_rejected(client, clean_db, request(P, (L, "1"), (P.upper(), "1")), "self_payment")


def test_batch_total_out_of_range(client: TestClient, clean_db: Engine):
    """TC-050: amount_out_of_range, not insufficient_funds."""
    assert_rejected(client, clean_db, request(P, (L, "15000000"), (N, "15000000")), "amount_out_of_range")


@pytest.mark.parametrize("payee", [L, N])
def test_payee_overflow(client: TestClient, clean_db: Engine, payee: str):
    """TC-124 over HTTP."""
    from sqlalchemy import text

    with clean_db.begin() as conn:
        conn.execute(text("UPDATE firms SET balance_cents = 2147483000 WHERE uuid = :u"), {"u": payee})
    assert_rejected(client, clean_db, request(P, (payee, "10")), "amount_out_of_range")


def test_same_body_twice_is_applied_twice(client: TestClient, clean_db: Engine):
    """TC-163 / TC-203: without an Idempotency-Key the second request is a new batch."""
    assert client.post("/bulk_payments", json=PDF_SAMPLE).status_code == 201
    assert client.post("/bulk_payments", json=PDF_SAMPLE).status_code == 201
    after = snapshot(clean_db)
    assert after.balances == {1: 5_000_000 - 2 * 1_325_125, 2: 50_000 + 2 * 120_075, 3: 200_000 + 2 * 1_205_050}
    assert len(after.payments) == 6


def test_validation_error_does_not_touch_the_database(client: TestClient, clean_db: Engine):
    bad = request(P, (L, "1"))
    bad["payments"][0]["amount"] = "1.234"
    assert_rejected(client, clean_db, bad, "validation_error")


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_other_methods_are_405(client: TestClient, method: str):
    """TC-083."""
    assert getattr(client, method)("/bulk_payments").status_code == 405


def test_unknown_path_is_404(client: TestClient):
    """TC-084."""
    assert client.post("/payments", json=PDF_SAMPLE).status_code == 404
