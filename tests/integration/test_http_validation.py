"""T08 over HTTP: 422 validation_error with field paths (test-cases section 4)."""

import json

import pytest
from fastapi.testclient import TestClient

from sqlalchemy import text

client: TestClient


@pytest.fixture(autouse=True)
def _bind_client(client):  # noqa: F811 - the conftest fixture bound to the test database
    """The helpers below use a module-level client; bind it to the seeded test database."""
    globals()["client"] = client
P = "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41"
L = "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10"


def payment(amount="1", payee=L, description="x"):
    return {"amount": amount, "payee_firm_uuid": payee, "description": description}


def post(data):
    # Serialize explicitly: json=None would send no body at all.
    return client.post("/bulk_payments", content=json.dumps(data), headers={"content-type": "application/json"})


def assert_422(resp, code="validation_error"):
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == code
    assert "retry-after" not in resp.headers
    return resp.json()["error"]


def test_1001_payments_is_422():
    """TC-080."""
    assert_422(post({"payer_firm_uuid": P, "payments": [payment()] * 1001}))


def test_1000_payments_pass_validation():
    """TC-080a."""
    assert post({"payer_firm_uuid": P, "payments": [payment("0.01")] * 1000}).status_code == 201


@pytest.mark.parametrize("body", [[], "s", 1, None])
def test_root_not_object_is_422(body):
    """TC-062."""
    assert_422(post(body))


def test_empty_payments_is_422():
    """TC-069."""
    assert_422(post({"payer_firm_uuid": P, "payments": []}))


@pytest.mark.parametrize("amount", [1200.75, 100])
def test_amount_as_number_is_422(amount):
    """TC-035, TC-036."""
    error = assert_422(post({"payer_firm_uuid": P, "payments": [payment(amount=amount)]}))
    assert error["details"] == [{"field": "payments[0].amount", "code": "string_type"}]


@pytest.mark.parametrize("uuid", ["abc", P.replace("-", ""), "{" + P + "}", "urn:uuid:" + P])
def test_bad_uuid_is_422(uuid):
    """TC-066, TC-073."""
    assert_422(post({"payer_firm_uuid": uuid, "payments": [payment()]}))
    assert_422(post({"payer_firm_uuid": P, "payments": [payment(payee=uuid)]}))


def test_uppercase_uuids_are_normalised(clean_db):
    """TC-086."""
    resp = post({"payer_firm_uuid": P.upper(), "payments": [payment(payee=L.upper())]})
    assert resp.status_code == 201
    assert stored_payments(clean_db) == [(1, 2, 100, "x")]


def test_extra_fields_are_422():
    """TC-078."""
    error = assert_422(post({"payer_firm_uuid": P, "payments": [payment()], "note": "x"}))
    assert error["details"] == [{"field": "note", "code": "extra_forbidden"}]
    error = assert_422(post({"payer_firm_uuid": P, "payments": [dict(payment(), note="x")]}))
    assert error["details"] == [{"field": "payments[0].note", "code": "extra_forbidden"}]


def test_empty_description_passes(clean_db):
    """TC-076: stored as an empty string, not NULL."""
    assert post({"payer_firm_uuid": P, "payments": [payment(description="")]}).status_code == 201
    assert stored_payments(clean_db)[0][3] == ""


def test_description_limits():
    """TC-077, TC-077a, TC-077b."""
    assert post({"payer_firm_uuid": P, "payments": [payment(description="ж" * 1000)]}).status_code == 201
    assert_422(post({"payer_firm_uuid": P, "payments": [payment(description="ж" * 1001)]}))
    assert_422(post({"payer_firm_uuid": P, "payments": [payment(description="a\u0000b")]}))


def test_field_path_in_details():
    """TC-085."""
    error = assert_422(post({"payer_firm_uuid": P, "payments": [payment("1"), payment("1.234")]}))
    assert error["details"] == [{"field": "payments[1].amount", "code": "invalid_amount"}]


def test_amount_out_of_range_is_422():
    """TC-048, TC-049 over HTTP."""
    error = assert_422(post({"payer_firm_uuid": P, "payments": [payment("21474836.48")]}), "amount_out_of_range")
    assert error["details"] == [{"field": "payments[0].amount", "code": "amount_out_of_range"}]
    assert_422(post({"payer_firm_uuid": P, "payments": [payment("1" * 1000)]}), "amount_out_of_range")


def test_duplicate_json_keys_last_wins(clean_db):
    """TC-079: duplicate keys are resolved by json.loads, the last value wins."""
    raw = (
        '{"payer_firm_uuid": "%s", "payments": [{"amount": "abc", "amount": "2",'
        ' "payee_firm_uuid": "%s", "description": "x"}]}' % (P, L)
    )
    resp = client.post("/bulk_payments", content=raw, headers={"content-type": "application/json"})
    assert resp.status_code == 201
    assert stored_payments(clean_db)[0][2] == 200


def test_body_errors_still_come_first():
    """415 and 400 are decided before the schema."""
    body = json.dumps({"payments": []}).encode()
    assert client.post("/bulk_payments", content=body).status_code == 415
    assert client.post("/bulk_payments", content=b"{", headers={"content-type": "application/json"}).status_code == 400


def stored_payments(engine) -> list[tuple]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT payer_firm_id, payee_firm_id, amount_cents, description FROM payments ORDER BY id")
        )
        return [tuple(r) for r in rows]
